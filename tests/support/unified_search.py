"""Event-controlled upstreams and a fresh offline runtime for four-family Search."""

import asyncio
import json
import logging
import sys
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterator
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

import httpx

from agent_search_gateway.config import ResolvedConfig, resolve_config
from agent_search_gateway.contracts.inputs import (
    BoundSearch,
    SearchInputs,
    prefer_question,
    require_terms,
)
from agent_search_gateway.contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
)
from agent_search_gateway.contracts.options import OperationPolicy, PreparedOptions
from agent_search_gateway.contracts.results import ErrorResponse, KeywordSearchHit, SuccessResponse
from agent_search_gateway.daemon.protocol import parse_response_frame
from agent_search_gateway.daemon.server import ForegroundDaemon
from agent_search_gateway.errors import ErrorCode, ExecutionFailure
from agent_search_gateway.observability.request_ids import current_request_id
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime import Runtime
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.storage.url_store import URLStatus
from agent_search_gateway.url_normalization import NormalizedURL
from tests.acceptance.test_gateway_workflows import _running_daemon
from tests.support.agent_cli import write_fake_cli
from tests.support.agent_search import web_markdown
from tests.support.alphaxiv import read_call, tool_response
from tests.support.controlled import ControlledProvider, ManualClock
from tests.support.unified_quotas import MIGRATION_ENV

QUESTION = "Which studies evaluate sampling methods for graphs?"
PAPER = "https://example.org/paper"
A = b'{"type":"web","url":"https://example.org/a","abstract":"First A"}\n'
B = b'{"type":"web","url":"https://example.org/b","abstract":"B"}\n'
C = b'{"type":"web","url":"https://example.org/c","abstract":"C"}\n'
D = b'{"type":"web","url":"https://example.org/d","abstract":"D"}\n'
PAPER_ROW = (
    b'{"type":"paper","title":"Graph sampling","authors":["A. Author"],"abstract":"Academic P",'
    b'"identifiers":{"doi":"10.1000/shared","arxiv_id":"","semantic_scholar_id":"",'
    b'"openalex_id":"W2741809807","dblp_key":"","core_id":"123456"},'
    b'"published_date":null,"updated_date":null,"url":"https://example.org/paper",'
    b'"pdf_url":"https://example.org/paper.pdf","venue":"Archive","topics":[],'
    b'"citation_counts":{"core":3},"is_open_access":true,"oa_status":"gold","license":"cc-by",'
    b'"sources":["openalex","core"]}\n'
)
UNION = A + B + C + D + PAPER_ROW
CALLS = ("first", "late", "openalex", "core", "small", "large", "antigravity")
LATE_LAST = ("first", "openalex", "core", "small", "large", "antigravity", "late")


async def cli(home: Path, executable: str, *args: str, error: bool = False) -> str:
    process = await asyncio.create_subprocess_exec(
        Path(sys.executable).with_name(executable),
        *args,
        cwd=home,
        env={"HOME": str(home)},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await process.communicate()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if error:
        assert process.returncode and not out, (out, err)
        return err.decode()
    assert (process.returncode, err) == (0, b""), (out, err)
    assert out.endswith(b"\n")
    return out[:-1].decode()


async def frame(
    paths: RuntimePaths,
    command: str,
    fields: dict[str, object],
    *,
    error: ErrorCode | None = None,
) -> str:
    reader, writer = await asyncio.open_unix_connection(paths.socket_file)
    try:
        writer.write(json.dumps({"type": command, **fields}).encode() + b"\n")
        await writer.drain()
        line = await reader.readline()
        assert line.endswith(b"\n")
        response = parse_response_frame(line[:-1])
        if error is not None:
            assert isinstance(response, ErrorResponse) and response.error is error, response
            return response.message
        assert isinstance(response, SuccessResponse), response
        return response.text
    finally:
        writer.close()
        await writer.wait_closed()


class _Web:
    """A single Search branch that can return a whole candidate pair."""

    def __init__(self, *, name: str, http_executor: HttpExecutor) -> None:
        self.name = name
        self.http = http_executor

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        assert effective_options is None
        rows = await self.http.request_json(
            "POST", f"https://{self.name}.test/search", stage="search", json_body={"query": query}
        )
        assert isinstance(rows, list)
        return [KeywordSearchHit(**row) for row in rows]


def _processing() -> list[dict[str, object]]:
    return [
        {
            "protocol": "openai",
            "endpoint": "chat_completions",
            "interface": "processing",
            "enabled": True,
            "model": stage,
            "name": stage,
        }
        for stage in ("judge", "safety", "content_clean", "focus_summary")
    ]


def _standalone(name: str) -> ProviderDefinition:
    binding = EndpointBinding(_Web, None, KeywordSearchHit, prefer_question)
    return ProviderDefinition(
        name,
        {"search": EndpointDefinition.single("web", binding)},
        authentication="none",
        allowed_config_keys=frozenset(),
        required_config_keys=frozenset(),
    )


def _config(command: Path, slots: int) -> dict[str, object]:
    def member(**options: object) -> list[dict[str, object]]:
        return [
            {
                "max_concurrency": 1,
                "rate_limits": [{"requests": 10, "period_seconds": 60}],
                **options,
            }
        ]

    return {
        "providers": {
            "first": {
                "instances": [
                    {"name": "search", "interface": "web", "endpoint": "search", "enabled": True}
                ],
                "credentials": member(),
            },
            "late": {
                "instances": [
                    {"name": "search", "interface": "web", "endpoint": "search", "enabled": True}
                ],
                "credentials": member(),
            },
            "jina": {
                "instances": [
                    {"name": "reader", "interface": "fetch", "endpoint": "reader", "enabled": True}
                ],
                "credentials": member(api_url="https://fetch.test"),
            },
            **{
                name: {
                    "instances": [
                        {
                            "name": "works" if name == "openalex" else "search_works",
                            "endpoint": "works" if name == "openalex" else "search_works",
                            "interface": "academic",
                            "enabled": True,
                        }
                    ],
                    "credentials": member(api_url=f"https://{name}.test", api_key_env=name.upper()),
                }
                for name in ("openalex", "core")
            },
            "unpaywall": {
                "instances": [
                    {"name": "doi", "interface": "resolve", "endpoint": "doi", "enabled": True}
                ],
                "credentials": member(api_url="https://oa.test", contact_email_env="CONTACT"),
            },
            "main": {
                "type": "llm",
                "credentials": member(
                    api_url="https://main.test", api_key_env="KEY", max_concurrency=slots
                ),
                "instances": [
                    *(
                        {
                            "protocol": "openai",
                            "endpoint": "chat_completions",
                            "interface": "web",
                            "name": model,
                            "enabled": True,
                            "model": model,
                        }
                        for model in ("small", "large")
                    ),
                    *_processing(),
                ],
            },
            "antigravity": {
                "credentials": [
                    {"command": str(command), "max_concurrency": 1, "timeout_seconds": 20}
                ],
                "instances": [
                    {"name": "web", "enabled": True, "interface": "web", "model": "assistant"}
                ],
            },
        },
        "fetch_llm": {
            stage: {"providers": [{"provider": "main", "instance": stage}]}
            for stage in ("judge", "safety", "content_clean", "focus_summary")
        },
        "retry": {"max_attempts": 1},
    }


class _Events(logging.Handler):
    """Observe logical completion after parsing, separately from physical sends."""

    def __init__(self) -> None:
        super().__init__()
        self.finished: list[tuple[str, str]] = []
        self.done = {name: asyncio.Event() for name in CALLS}
        self.counts: dict[str, Counter[str]] = {
            key: Counter() for key in ("quota_acquired", "quota_released", "rate_gate_acquired")
        }
        self.waiting = asyncio.Event()
        self.branches: Counter[tuple[str, str, int]] = Counter()

    def emit(self, record: logging.LogRecord) -> None:
        event = getattr(record, "gateway_event", None)
        fields = getattr(record, "gateway_fields", {})
        if event == "search_call_finished":
            name = fields["provider"]
            if name == "main":
                name = ("small", "large")[fields["ordinal"]]
            self.finished.append((name, fields["outcome"]))
            self.done[name].set()
        elif event in self.counts:
            self.counts[event][fields["provider"]] += 1
        elif event == "quota_waiting" and fields["provider"] == "main":
            self.waiting.set()
        elif event == "provider_started" and "interface" in fields:
            self.branches[(fields["interface"], fields["provider"], fields["ordinal"])] += 1


class Scenario:
    def __init__(self, home: Path, slots: int) -> None:
        self.slots = slots
        self.landing = PAPER
        self.fail_oa = False
        self.accept_large = False
        self.with_body = True
        self.home = home
        self.paths = RuntimePaths.from_home(home)
        self.runtime: Runtime
        providers = {"main": [{"instance": "small"}, {"instance": "large"}]}
        self.request: dict[str, object] = {
            "keywords": ["graph", "sampling"],
            "question": QUESTION,
            "providers": providers,
            "include_others": True,
        }
        self.argv = [
            "search",
            "--keywords",
            "graph",
            "sampling",
            "--question",
            QUESTION,
            "--providers",
            json.dumps(providers),
            "--include-others",
        ]
        self.events = _Events()
        self.calls = {name: ControlledProvider() for name in CALLS}
        self.attempts: list[str] = []
        self.model_arrived = asyncio.Event()
        self.stages: list[tuple[str, str]] = []
        self.lookups: list[str] = []
        self.retrievals: list[str] = []
        self.agent_argv: list[list[str]] = []

    async def agent(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            self.agent_argv.append(json.loads(await reader.readline()))
            await self.calls["antigravity"].run(None)
            writer.write(b"1")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def upstream(self, request: httpx.Request) -> httpx.Response:
        name = request.url.host.removesuffix(".test")
        assert request.url.host == f"{name}.test"
        if name == "oa":
            self.lookups.append(request.url.path)
            assert len(self.events.finished) == 7
            if self.fail_oa:
                return httpx.Response(503)
            location = {
                "url_for_landing_page": "https://example.org/alternate",
                "url_for_pdf": "https://example.org/alternate.pdf",
                "license": "cc-by",
            }
            return httpx.Response(
                200, json={"is_oa": True, "oa_status": "gold", "best_oa_location": location}
            )
        if name == "fetch":
            self.retrievals.append(json.loads(request.content)["url"])
            return httpx.Response(200, text="Retrieved study")
        if name == "main":
            assert request.url.path == "/v1/chat/completions"
            payload = json.loads(request.content)
            name = payload["model"]
            system, user = payload["messages"]
            if name in ("judge", "safety", "content_clean", "focus_summary"):
                self.stages.append((name, user["content"]))
                return _chat('{"ok":true}')
            assert "## Result" in system["content"] and "## Paper" not in system["content"]
            assert user == {"role": "user", "content": QUESTION}
        self.attempts.append(name)
        if name in ("first", "late"):
            assert json.loads(request.content) == {"query": QUESTION}
        elif name == "openalex":
            assert request.url.params["search"] == "graph sampling"
        elif name == "core":
            assert request.url.params["q"] == QUESTION
        else:
            assert name in ("small", "large")
            self.model_arrived.set()
        await self.calls[name].run(None)
        if name in ("first", "late"):
            if name == "first":
                rows = [
                    {"url": "https://example.org/a", "snippet": "First A"},
                    {"url": PAPER, "snippet": "Web P"},
                ]
            else:
                rows = [
                    {
                        "url": PAPER,
                        "snippet": "Later P",
                        "raw_content": "Raw study",
                        "content": "Clean study",
                    },
                    {"url": "https://example.org/b", "snippet": "B"},
                ]
                if not self.with_body:
                    del rows[0]["raw_content"], rows[0]["content"]
            return httpx.Response(200, json=rows)
        if name == "openalex":
            work = {
                "id": "https://openalex.org/W2741809807",
                "title": "Graph sampling",
                "doi": "10.1000/shared",
                "abstract_inverted_index": {"Academic": [0], "P": [1]},
                "primary_location": {
                    "landing_page_url": self.landing,
                    "pdf_url": "https://example.org/paper.pdf",
                },
            }
            return httpx.Response(200, json={"results": [work]})
        if name == "core":
            core = {
                "id": 123456,
                "title": "Graph sampling",
                "doi": "10.1000/SHARED",
                "authors": [{"name": "A. Author"}],
                "repository": {"name": "Archive"},
                "citationCount": 3,
            }
            return httpx.Response(200, json={"results": [core]})
        if name == "small":
            return _chat(
                web_markdown("https://example.org/c", "C")
                + web_markdown("https://example.org/a", "Later A")
            )
        assert name == "large"
        if self.accept_large:
            return _chat(web_markdown("https://example.org/e", "E"))
        return httpx.Response(400, json={"error": {"message": "model rejected"}})

    @property
    def selected(self) -> tuple[str, ...]:
        return CALLS if self.request["include_others"] else ("small", "large")

    async def collect(self, search: Coroutine[Any, Any, str], order: tuple[str, ...]) -> str:
        writer = self.runtime.search_orchestrator._result_writer
        async with AsyncExitStack() as stack:
            publish = stack.enter_context(
                patch.object(writer, "write_mixed_results", wraps=writer.write_mixed_results)
            )
            tasks = await stack.enter_async_context(asyncio.TaskGroup())
            request = tasks.create_task(search)
            assert Counter(order) == Counter(self.selected)
            initial = self.selected
            if self.slots == 1:
                # Whichever model holds the single slot has to finish before its peer can send.
                await self.events.waiting.wait()
                await self.model_arrived.wait()
                models = ("small", "large")
                (waiting,) = (n for n in models if not self.calls[n].entered.is_set())
                initial = tuple(n for n in self.selected if n != waiting)
                order = tuple(n for n in order if n != waiting) + (waiting,)
            await asyncio.gather(*(self.calls[name].entered.wait() for name in initial))
            self.check_attempts(initial)
            assert not self.events.finished
            for name in order:
                await self.calls[name].entered.wait()
                assert not request.done()
                publish.assert_not_called()
                assert not list(self.paths.results_dir.glob("*"))
                assert not self.runtime.store._records
                assert not (self.stages or self.lookups or self.retrievals)
                self.calls[name].release.set()
                await self.events.done[name].wait()
                failed = name == "large" and not self.accept_large
                assert self.events.finished[-1] == (name, "failure" if failed else "success")
        publish.assert_called_once()
        assert len(self.events.finished) == len(self.selected)
        return request.result()

    def check_attempts(self, selected: tuple[str, ...]) -> None:
        assert Counter(self.attempts) == Counter(n for n in selected if n != "antigravity")
        branches = [("web", "main", 0), ("web", "main", 1)]
        if "antigravity" in selected:
            branches.extend(
                [
                    ("web", "first", 0),
                    ("web", "late", 0),
                    ("academic", "openalex", 0),
                    ("academic", "core", 0),
                    ("web", "antigravity", 0),
                ]
            )
        assert self.events.branches == Counter(branches)
        if "antigravity" not in selected:
            assert not self.agent_argv
            return
        (argv,) = self.agent_argv
        assert argv[argv.index("--model") + 1] == "assistant"
        assert "## Result" in argv[1] and "## Paper" not in argv[1]
        assert argv[1].split("[USER]\n")[1] == QUESTION

    def check_cost(self, *, fetched: bool) -> None:
        self.check_attempts(self.selected)
        expected = Counter(main=2)
        if "openalex" in self.selected:
            assert self.lookups == ["/10.1000/shared"]
            expected.update(first=1, late=1, openalex=1, core=1, antigravity=1, unpaywall=1)
        else:
            assert not self.lookups
        if fetched:
            expected["main"] += 2
            if not self.with_body:
                expected["jina"] = 1
        assert self.retrievals == ([PAPER] if fetched and not self.with_body else [])
        assert self.events.counts["quota_acquired"] == expected
        assert self.events.counts["quota_released"] == expected
        assert self.events.counts["rate_gate_acquired"] == expected

    def check_result(self, result: str, expected: bytes, *, mcp: bool = False) -> None:
        (path,) = self.paths.results_dir.iterdir()
        assert path.match("search-*.jsonl")
        assert path.read_bytes() == expected
        # The writer returns the resolved path, including when /tmp is a symlink on macOS.
        assert result == (expected.decode() if mcp else str(path.resolve()))
        self.check_cost(fetched=False)
        assert self.stages == []
        records = self.runtime.store._records
        abstracts = {row["url"]: row["abstract"] for row in map(json.loads, expected.splitlines())}
        if PAPER in abstracts:
            abstracts[PAPER] = "Web P"
        assert {str(url): record.abstract for url, record in records.items()} == abstracts
        for url, record in records.items():
            if url == PAPER and self.with_body:
                assert record.status is URLStatus.NEED_JUDGE
                assert (record.raw_content, record.content) == ("Raw study", "Clean study")
            else:
                assert record.status is URLStatus.NEED_FETCH
                assert (record.raw_content, record.content) == ("", "")

    async def check_fetch(self, fetch: Callable[[], Awaitable[str]]) -> None:
        body = "Clean study" if self.with_body else "Retrieved study"
        for _ in range(2):
            assert await fetch() == body
            assert self.stages == [
                ("judge", "Candidate content:\n" + body),
                ("safety", "Final content:\n" + body),
            ]
            self.check_cost(fetched=True)
            (paper,) = (r for u, r in self.runtime.store._records.items() if u == PAPER)
            assert paper.status is URLStatus.READY and paper.content == body


def _chat(text: str) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})


@asynccontextmanager
async def unified_gateway(home: Path | None = None, *, slots: int = 2) -> AsyncIterator[Scenario]:
    async with AsyncExitStack() as stack:
        if home is None:
            # Leave room for the default gateway socket on systems with a 104-byte limit.
            home = Path(stack.enter_context(TemporaryDirectory(dir="/tmp")))
        scenario = Scenario(home, slots)
        socket = home / "agent.sock"
        resolved = _settings(home, socket, slots)
        logger = logging.getLogger("agent_search_gateway")
        stack.callback(scenario.events.close)
        stack.callback(logger.setLevel, logger.level)
        stack.callback(logger.removeHandler, scenario.events)
        logger.setLevel(logging.DEBUG)
        logger.addHandler(scenario.events)
        await stack.enter_async_context(asyncio.timeout(25))
        tasks = await stack.enter_async_context(asyncio.TaskGroup())

        def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            tasks.create_task(scenario.agent(reader, writer))

        await stack.enter_async_context(await asyncio.start_unix_server(accept, socket))
        scenario.runtime = await Runtime.build(
            resolved,
            scenario.paths,
            http_client_factory=lambda **kw: httpx.AsyncClient(
                transport=httpx.MockTransport(scenario.upstream), **kw
            ),
        )
        daemon = ForegroundDaemon(scenario.paths, runtime_factory=lambda: scenario.runtime)
        await stack.enter_async_context(_running_daemon(daemon))
        assert [
            k.provider
            for k, b in scenario.runtime.bindings.search_view.items()
            if b.resolved.interface == "academic"
        ] == ["openalex", "core"]
        try:
            yield scenario
        finally:
            for call in scenario.calls.values():
                call.release.set()


def _settings(home: Path, socket: Path, slots: int) -> ResolvedConfig:
    command = write_fake_cli(
        home,
        f"""
        import socket
        with socket.socket(socket.AF_UNIX) as peer:
            peer.connect({str(socket)!r})
            peer.sendall(json.dumps(sys.argv[1:]).encode() + b"\\n")
            assert peer.recv(1) == b"1"
        response = {web_markdown("https://example.org/d", "D")!r}
        print(json.dumps({{"status": "SUCCESS", "response": response}}))
        """,
    )
    registry = dict(builtin_definitions())
    for name in ("first", "late"):
        registry[name] = _standalone(name)
    config = resolve_config(
        _config(command, slots),
        registry,
        {
            "KEY": "offline",
            "OPENALEX": "offline-openalex",
            "CORE": "offline-core",
            "CONTACT": "test@example.org",
        },
    )
    return config


def _bind_ochre(
    inputs: SearchInputs, options: PreparedOptions | None, policy: OperationPolicy | None
) -> BoundSearch | None:
    assert options is not None
    choose = require_terms if options.values["mode"] == "index" else prefer_question
    return choose(inputs, options, policy)


class _Ochre:
    def __init__(self, *, name: str, http_executor: HttpExecutor, api_url: str) -> None:
        self.name = name
        self.http = http_executor
        self.endpoint = api_url

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        assert effective_options is not None
        fields = effective_options.values
        try:
            rows = await self.http.request_json(
                "POST",
                self.endpoint,
                stage="search",
                json_body={"query": query, **fields},
                private_options=effective_options.private,
            )
        except ExecutionFailure:
            # Mutate the actual member input, after the last same-member HTTP attempt.
            filters = fields["filters"]
            assert isinstance(filters, dict)
            filters["region"] = "corrupted"
            raise
        assert isinstance(rows, list)
        return [KeywordSearchHit(**row) for row in rows]


@asynccontextmanager
async def extension_gateway(
    home: Path, upstream: Callable[[httpx.Request], Coroutine[None, None, httpx.Response]]
) -> AsyncIterator[Runtime]:
    registry = dict(builtin_definitions())
    policy = OperationPolicy(protected=(("query",),))
    registry["ochre"] = ProviderDefinition(
        "ochre",
        {
            "search": EndpointDefinition.single(
                "web", EndpointBinding(_Ochre, policy, KeywordSearchHit, _bind_ochre)
            )
        },
        authentication="none",
    )
    registry["first"] = _standalone("first")
    credentials = [
        {
            "api_url": f"https://{member}.test/search",
            "rate_limits": [{"requests": 20, "period_seconds": 60}],
        }
        for member in ("east", "west")
    ]
    settings: dict[str, object] = {
        "providers": {
            "ochre": {
                "instances": [
                    {
                        "name": "search",
                        "interface": "web",
                        "endpoint": "search",
                        "enabled": True,
                        "extra_body": {"mode": "flexible", "filters": {"region": "all"}},
                    }
                ],
                "credentials": credentials,
            },
            "first": {
                "instances": [
                    {"name": "search", "interface": "web", "endpoint": "search", "enabled": True}
                ],
                "credentials": [{}],
            },
            "main": {
                "type": "llm",
                "instances": _processing(),
                "credentials": [{"api_url": "https://main.test", "api_key_env": "KEY"}],
            },
        },
        "fetch_llm": {
            stage: {"providers": [{"provider": "main", "instance": stage}]}
            for stage in ("judge", "safety", "content_clean", "focus_summary")
        },
        "retry": {"max_attempts": 2, "base_delay_seconds": 0.001},
    }
    async with _registered_gateway(home, settings, registry, upstream) as runtime:
        yield runtime


@asynccontextmanager
async def model_gateway(
    home: Path, command: Path, upstream: Callable[[httpx.Request], httpx.Response]
) -> AsyncIterator[Runtime]:
    settings = _config(command, 2)
    providers = settings["providers"]
    assert isinstance(providers, dict)
    settings["providers"] = {name: providers[name] for name in ("main", "antigravity")}
    providers["main"]["instances"] = [
        {
            "protocol": "openai",
            "endpoint": "chat_completions",
            "name": "private",
            "enabled": True,
            "interface": "web",
            "model": "private-model",
        },
        {
            "protocol": "openai",
            "endpoint": "chat_completions",
            "name": "web",
            "enabled": True,
            "interface": "web",
            "model": "configured-default",
        },
        *_processing(),
    ]
    providers["antigravity"]["instances"].append(
        {"name": "private", "enabled": True, "interface": "web", "model": "private-agent"}
    )
    settings["retry"] = {"max_attempts": 2, "base_delay_seconds": 0.001}
    async with _registered_gateway(
        home, settings, dict(builtin_definitions()), upstream
    ) as runtime:
        yield runtime


@asynccontextmanager
async def _registered_gateway(
    home: Path,
    settings: dict[str, object],
    registry: dict[str, ProviderDefinition],
    upstream: Callable[[httpx.Request], httpx.Response]
    | Callable[[httpx.Request], Coroutine[None, None, httpx.Response]],
    *,
    environment: dict[str, str] | None = None,
) -> AsyncIterator[Runtime]:
    paths = RuntimePaths.from_home(home)
    environment = environment or {
        "KEY": "private-credential",
        "CONTACT": "test@example.org",
        "ALPHAXIV": "offline-alphaxiv",
        "EPOCHAL": "offline-epochal",
    }
    config = resolve_config(
        settings,
        registry,
        environment,
    )
    runtime = await Runtime.build(
        config,
        paths,
        http_client_factory=lambda **kw: httpx.AsyncClient(
            transport=httpx.MockTransport(upstream), **kw
        ),
    )
    async with _running_daemon(ForegroundDaemon(paths, runtime_factory=lambda: runtime)):
        yield runtime


class InterfaceTraffic:
    """Record actual HTTP sends and process launches separately from logical calls."""

    def __init__(self, home: Path, clock: ManualClock) -> None:
        self.clock = clock
        self.http: list[tuple[str, str]] = []
        self.launches = home / "launches"
        self.launches.touch()
        self.command = write_fake_cli(
            home,
            f"""
            prompt = sys.argv[2]
            paper = "## Paper" in prompt
            assert paper != ("## Result" in prompt)
            with Path({str(self.launches)!r}).open("a") as log:
                print("academic" if paper else "web", file=log)
            response = {self._generated("agent", True)!r} if paper else (
                {self._generated("agent", False)!r}
            )
            print(json.dumps({{"status": "SUCCESS", "response": response}}))
            """,
        )

    @staticmethod
    def _generated(name: str, academic: bool) -> str:
        if not academic:
            return web_markdown(f"https://{name}.test/web", name)
        return (
            f"## Paper\nTitle: {name} paper\nAuthors: A\nAbstract: Research\nDOI:\narXiv:\n"
            f"Published:\nUpdated:\nURL: https://{name}.test/paper\nPDF:\nVenue:\nTopics:\n"
            "Citations:\nOpen Access: unknown\nOA Status:\nLicense:"
        )

    async def respond(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        # Each send takes a synthetic second, beyond the documented 0.5 s interval.
        await self.clock.advance_to(self.clock.now + 1)
        if request.url.path.endswith("/chat/completions"):
            prompt = body["messages"][0]["content"]
            academic = "## Paper" in prompt
            assert academic != ("## Result" in prompt)
            self.http.append(("deepseek_llm", "academic" if academic else "web"))
            return _chat(self._generated("llm", academic))
        if request.url.path == "/v1/tools/search":
            self.http.append(("deepseek", "web"))
            hit = {"url": "https://deepseek.test/web", "summary": "DeepSeek"}
            return httpx.Response(200, json={"results": [hit]})
        assert request.url.path == "/v1/search"
        academic = body["search_type"] == "proprietary"
        self.http.append(("valyu", "academic" if academic else "web"))
        assert body["max_num_results"] == (10 if academic else 5)
        item = (
            {
                "id": "v",
                "title": "Valyu paper",
                "url": "https://v.test/paper",
                "source_type": "paper",
            }
            if academic
            else {"url": "https://v.test/web", "description": "Valyu"}
        )
        return httpx.Response(200, json={"success": True, "results": [item]})

    def check(self, expected: tuple[tuple[str, str, int], ...]) -> None:
        assert Counter(self.http) == Counter(
            (name, kind) for name, kind, _ in expected if name != "antigravity"
        )
        assert Counter(self.launches.read_text().splitlines()) == Counter(
            kind for name, kind, _ in expected if name == "antigravity"
        )
        self.http.clear()
        self.launches.write_text("")


@asynccontextmanager
async def interface_gateway(
    home: Path, settings: dict[str, Any], traffic: InterfaceTraffic
) -> AsyncIterator[Runtime]:
    settings["providers"]["antigravity"]["credentials"][0]["command"] = str(traffic.command)
    async with _registered_gateway(
        home, settings, dict(builtin_definitions()), traffic.respond, environment=MIGRATION_ENV
    ) as runtime:
        yield runtime


@contextmanager
def gateway_events() -> Iterator[list[tuple[str | None, str, dict[str, Any]]]]:
    """Snapshot each structured event while its request context is still active."""
    events: list[tuple[str | None, str, dict[str, Any]]] = []

    class Observer(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            if event := getattr(record, "gateway_event", None):
                events.append(
                    (current_request_id(), event, deepcopy(vars(record)["gateway_fields"]))
                )

    observer = Observer()
    logger = logging.getLogger("agent_search_gateway")
    logger.addHandler(observer)
    try:
        yield events
    finally:
        logger.removeHandler(observer)
        observer.close()


ARXIV_LANDING = NormalizedURL("https://arxiv.org/abs/2401.12345v2")
ARXIV_PDF = NormalizedURL("https://arxiv.org/pdf/2401.12345v2")
ALPHAXIV_LANDING = "https://www.alphaxiv.org/abs/2402.12345"
PAPER_CALLS = ("arxiv", "lookup_paper", "discover_papers", "epochal")
_ATOM = f"""<feed xmlns="http://www.w3.org/2005/Atom"
    xmlns:arxiv="http://arxiv.org/schemas/atom">
  <entry>
    <id>{ARXIV_LANDING}</id>
    <title>Graph sampling</title>
    <author><name>A. Author</name></author>
    <summary>Résumé from arXiv</summary>
    <arxiv:doi>10.1000/SHARED</arxiv:doi>
    <link rel="alternate" href="{ARXIV_LANDING}"/>
    <link type="application/pdf" href="{ARXIV_PDF}"/>
  </entry>
</feed>"""
_LOOKUP = "[ID=1] **Shared lookup** (https://www.alphaxiv.org/abs/2401.12345)"
_DISCOVERY = (
    "1. [ID=1] **Shared discovery** (https://www.alphaxiv.org/abs/2401.12345). "
    "Published 2024-01-21 by Example · 5 votes · 123 views: Short preview\n"
    f"2. [ID=2] **Distinct paper** ({ALPHAXIV_LANDING}). "
    "Published 2024-02-01 by Example · 4 votes · 52 views: Another preview"
)


class AlphaXivScenario:
    """Four concurrent Search requests, followed only by OA enrichment or explicit Fetch."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self.paths = RuntimePaths.from_home(home)
        self.runtime: Runtime
        self.mode = "success"
        self.calls = {name: ControlledProvider() for name in PAPER_CALLS}
        self.returned = {name: asyncio.Event() for name in PAPER_CALLS}
        self.requests: list[httpx.Request] = []
        self.stages: list[tuple[str, str]] = []

    async def upstream(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        name = request.url.host.removesuffix(".test")
        if name == "oa":
            if self.mode == "oa-failure":
                return httpx.Response(503)
            location = {"url_for_pdf": "https://example.org/alternative.pdf", "license": "cc-by"}
            return httpx.Response(
                200, json={"is_oa": True, "oa_status": "gold", "best_oa_location": location}
            )
        if name == "main":
            body = json.loads(request.content)
            self.stages.append((body["model"], body["messages"][-1]["content"]))
            return _chat('{"ok":true}')
        if name == "alphaxiv":
            name = read_call(request).name
            if name == "get_paper_content":
                return tool_response(request, "PRIVATE_TOOL_FAILURE", is_error=True)
        if name == "epochal" and request.url.path == "/v1/fetch":
            return httpx.Response(200, json={"status": "success", "content": "# Retrieved study"})
        await self.calls[name].run(None)
        self.returned[name].set()
        if self.mode == "failure" or (self.mode == "empty" and name in ("arxiv", "epochal")):
            return httpx.Response(400, json={"error": "PRIVATE_ERROR"})
        if name == "arxiv":
            return httpx.Response(200, text=_ATOM)
        if name == "epochal":
            rows = [
                {"url": ARXIV_LANDING, "snippet": "Web snippet", "text": "Ignored body"},
                {"url": "https://example.org/a", "title": "Unique Web hit"},
            ]
            if self.mode == "invalid-url":
                rows.append({"url": "not an absolute URL", "snippet": "Invalid"})
            return httpx.Response(200, json={"results": rows})
        if self.mode == "empty":
            if name == "discover_papers":
                return tool_response(request, "PRIVATE_FAILURE", is_error=True)
            fixture = Path(__file__).parents[1] / "fixtures/providers/alphaxiv/lookup.json"
            return tool_response(request, json.loads(fixture.read_bytes())["no_match"])
        return tool_response(request, _LOOKUP if name == "lookup_paper" else _DISCOVERY)

    async def collect(self, search: Coroutine[Any, Any, bytes], order: tuple[str, ...]) -> bytes:
        async with asyncio.TaskGroup() as tasks:
            result = tasks.create_task(search)
            await asyncio.gather(*(call.entered.wait() for call in self.calls.values()))
            assert len(self.requests) == 4
            for name in order:
                assert not result.done()
                assert not self.runtime.store._records
                assert not list(self.paths.results_dir.glob("*"))
                self.calls[name].release.set()
                await self.returned[name].wait()
        return result.result()


@asynccontextmanager
async def alphaxiv_gateway() -> AsyncIterator[AlphaXivScenario]:
    with TemporaryDirectory(dir="/tmp") as directory:
        home = Path(directory)
        scenario = AlphaXivScenario(home)
        settings = _config(home / "unused", 2)
        providers = settings["providers"]
        assert isinstance(providers, dict)
        settings["providers"] = {
            "arxiv": {
                "instances": [
                    {"name": "query", "interface": "academic", "endpoint": "query", "enabled": True}
                ],
                "credentials": [{"api_url": "https://arxiv.test/query"}],
            },
            "alphaxiv": {
                "instances": [
                    {
                        "name": "discover_papers",
                        "interface": "academic",
                        "endpoint": "discover_papers",
                        "enabled": True,
                        "extra_body": {"difficulty": 5},
                    },
                    {
                        "name": "lookup_paper",
                        "interface": "academic",
                        "endpoint": "lookup_paper",
                        "enabled": True,
                    },
                    {
                        "name": "get_paper_content",
                        "interface": "fetch",
                        "endpoint": "get_paper_content",
                        "enabled": True,
                    },
                ],
                "credentials": [
                    {"api_url": "https://alphaxiv.test/mcp/v1", "api_key_env": "ALPHAXIV"}
                ],
            },
            "epochal": {
                "instances": [
                    {"name": "search", "interface": "web", "endpoint": "search", "enabled": True},
                    {"name": "fetch", "interface": "fetch", "endpoint": "fetch", "enabled": True},
                ],
                "credentials": [{"api_url": "https://epochal.test", "api_key_env": "EPOCHAL"}],
            },
            "unpaywall": providers["unpaywall"],
            "main": providers["main"],
        }
        async with (
            asyncio.timeout(20),
            _registered_gateway(
                home, settings, dict(builtin_definitions()), scenario.upstream
            ) as runtime,
        ):
            scenario.runtime = runtime
            try:
                yield scenario
            finally:
                for call in scenario.calls.values():
                    call.release.set()
