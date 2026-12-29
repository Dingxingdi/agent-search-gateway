"""Offline option isolation through the real gateway and its credential pools."""

import asyncio
import json
import logging
from collections.abc import Iterator, Mapping
from copy import deepcopy
from functools import partial
from pathlib import Path
from urllib.parse import quote, quote_plus

import httpx
import pytest

from agent_search_gateway.config import resolve_config
from agent_search_gateway.contracts.requests import (
    FetchOverrides,
    SearchEntry,
    SearchRequest,
    ShutdownRequest,
    URLFetchRequest,
)
from agent_search_gateway.contracts.results import ErrorResponse, SuccessResponse
from agent_search_gateway.daemon.protocol import send_request
from agent_search_gateway.daemon.server import ForegroundDaemon
from agent_search_gateway.errors import ErrorCode, ProtocolFailure
from agent_search_gateway.observability import DiagnosticText, KeyValueFormatter, SecretRedactor
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.native.pooled import PooledWebProvider
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime import Runtime
from agent_search_gateway.runtime import resources as runtime_module
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.storage.url_store import URLStatus
from agent_search_gateway.url_normalization import normalize_url
from tests.acceptance.test_gateway_workflows import _running_daemon
from tests.acceptance.test_search_cost_arxiv_proxy_cli import _completion, _gateway
from tests.support.controlled import ControlledProvider, ManualClock

_KEY = "hidden-feature"
_VALUE = "hidden-value"
_ITEM = "hidden-item"
_QUERY = "hidden/name +%&"
_ECHO = "hidden-reflection"
_AUTH = {"FIRST": "synthetic-first", "SECOND": "synthetic-second"}


def _assert_clean(value: object) -> None:
    if isinstance(value, DiagnosticText):
        _assert_clean(value.text)
    elif isinstance(value, Mapping):
        for key, item in value.items():
            _assert_clean(key)
            _assert_clean(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _assert_clean(item)
    else:
        for marker in (
            _KEY,
            _VALUE,
            _ITEM,
            _QUERY,
            quote(_QUERY, safe=""),
            quote_plus(_QUERY),
            _ECHO,
            *_AUTH.values(),
        ):
            assert marker not in str(value)


class _Records(logging.Handler):
    """Snapshot before formatting, including values that have a redacted repr."""

    def __init__(self) -> None:
        super().__init__()
        self.setFormatter(KeyValueFormatter(SecretRedactor()))
        self.raw: list[dict[str, object]] = []
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        snapshot = vars(record).copy()
        snapshot["gateway_fields"] = deepcopy(snapshot.get("gateway_fields", {}))
        self.raw.append(snapshot)
        self.lines.append(self.format(record))

    def fields(self, event: str) -> list[dict[str, object]]:
        return [
            fields
            for record in self.raw
            if record.get("gateway_event") == event
            and isinstance(fields := record["gateway_fields"], dict)
        ]


@pytest.fixture
def records() -> Iterator[_Records]:
    logger = logging.getLogger("agent_search_gateway")
    capture = _Records()
    logger.addHandler(capture)
    try:
        yield capture
    finally:
        logger.removeHandler(capture)
        capture.close()
    assert capture.raw and len(capture.lines) == len(capture.raw)
    _assert_clean(capture.raw)
    _assert_clean(capture.lines)


@pytest.fixture
def paths(tmp_path: Path) -> RuntimePaths:
    return RuntimePaths(tmp_path / "config.toml", tmp_path / "gateway.sock", tmp_path / "results")


@pytest.mark.parametrize(
    ("defaults", "override", "expected"),
    [
        ({}, {}, {}),
        ({"limit": 10}, {}, {"limit": 10}),
        ({"limit": 10}, {"limit": 1}, {"limit": 1}),
        ({"limit": 10}, {"limit": 100}, {"limit": 100}),
    ],
)
async def test_context_search_limit_on_the_wire(
    paths: RuntimePaths,
    defaults: dict[str, object],
    override: dict[str, object],
    expected: dict[str, object],
) -> None:
    bodies: list[object] = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path == "/v1/search"
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"results": [{"url": "https://hit.test/page"}]})

    row = {
        "name": "web_search",
        "endpoint": "search",
        "interface": "web",
        "extra_body": defaults,
    }
    async with _gateway(
        paths,
        httpx.MockTransport(respond),
        web=("context_dev",),
        web_options={"context_dev": {"instances": [row]}},
    ):
        request = SearchRequest(
            keywords=("query",),
            providers={"context_dev": (SearchEntry(instance="web_search", extra_body=override),)},
        )
        assert isinstance(await send_request(paths.socket_file, request), SuccessResponse)
    assert bodies == [{"query": "query", **expected}]


@pytest.mark.parametrize("level", [logging.DEBUG, logging.WARNING], ids=["debug", "normal"])
async def test_private_retry_and_plain_sibling_do_not_share_diagnostics(
    paths: RuntimePaths,
    records: _Records,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    level: int,
) -> None:
    caplog.set_level(level, logger="agent_search_gateway")
    clock = ManualClock()
    gates = {"initial": ControlledProvider(), "sibling": ControlledProvider()}
    attempts: list[tuple[float, str, object]] = []
    native: dict[str, object] = {"nested": {_KEY: _VALUE, "items": [_ITEM, _QUERY]}}
    private = SearchRequest(
        keywords=("initial",),
        providers={"tavily": (SearchEntry(extra_body=deepcopy(native), instance="web"),)},
    )
    _assert_clean(repr(private))

    async def backoff(delay: float) -> None:
        await clock.advance_to(clock.now + delay)

    monkeypatch.setattr(
        runtime_module,
        "HttpExecutor",
        partial(HttpExecutor, monotonic=clock.monotonic, sleep=backoff),
    )

    async def respond(request: httpx.Request) -> httpx.Response:
        if str(request.url) != "https://tavily.test/search":
            pytest.fail("Unexpected upstream request")
        body = json.loads(request.content)
        auth = request.headers["Authorization"]
        attempts.append((clock.now, auth, body))
        query = body["query"]
        if query in gates and not gates[query].calls:
            await gates[query].run(None)
        if query == "initial" and auth == "Bearer synthetic-first":
            error = {"code": _ECHO, "type": _KEY, "message": str(body) + quote_plus(_QUERY)}
            return httpx.Response(503, json={"error": error})
        row = {"url": f"https://hit.test/{query}", "content": f"article-{query}"}
        return httpx.Response(200, json={"results": [row], "meta": body.get("nested")})

    credentials = [
        {
            "api_url": "https://tavily.test",
            "api_key_env": name,
            "max_concurrency": 1,
            "rate_limits": [{"requests": 10, "period_seconds": 600}],
        }
        for name in _AUTH
    ]
    retry = {"max_attempts": 2, "base_delay_seconds": 2, "max_delay_seconds": 2}
    async with _gateway(
        paths,
        httpx.MockTransport(respond),
        web=("tavily",),
        web_options={"tavily": {"credentials": credentials}},
        environ=_AUTH,
        overrides={"retry": retry},
    ) as runtime:
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            try:
                first = tasks.create_task(send_request(paths.socket_file, private))
                await gates["initial"].entered.wait()
                sibling = tasks.create_task(
                    send_request(paths.socket_file, SearchRequest(keywords=("sibling",)))
                )
                await gates["sibling"].entered.wait()
                gates["sibling"].release.set()
                plain = await sibling
                assert not first.done()
                gates["initial"].release.set()
                retried = await first
            finally:
                for gate in gates.values():
                    gate.release.set()
        last = await send_request(paths.socket_file, SearchRequest(keywords=("after",)))
        assert private.providers == {"tavily": (SearchEntry(extra_body=native, instance="web"),)}
        expected = {"query": "initial", **native}
        assert attempts == [
            (0, "Bearer synthetic-first", expected),
            (0, "Bearer synthetic-second", {"query": "sibling"}),
            (2, "Bearer synthetic-first", expected),
            (2, "Bearer synthetic-second", expected),
            (2, "Bearer synthetic-first", {"query": "after"}),
        ]
        [provider] = [b.target for b in runtime.bindings.search_view.values()]
        assert isinstance(provider, PooledWebProvider)
        for member, count in zip(provider._pool._members, (3, 2), strict=True):
            assert member.capacity is not None and member.capacity.in_use == 0
            assert member.rate is not None and len(member.rate._windows[0][1]) == count
        for query, result in (("initial", retried), ("sibling", plain), ("after", last)):
            assert isinstance(result, SuccessResponse)
            path = Path(result.text)
            _assert_clean(str(path))
            assert path.parent == paths.results_dir
            url = f"https://hit.test/{query}"
            assert json.loads(path.read_text()) == {
                "type": "web",
                "url": url,
                "abstract": f"article-{query}",
            }
            record = runtime.store.get(normalize_url(url))
            assert record is not None
            _assert_clean(repr(record))
        assert len(list(paths.results_dir.iterdir())) == 3

    [retry_event] = records.fields("http_retrying")
    assert retry_event["status"] == 503 and retry_event["attempt"] == 1
    assert retry_event["delay_ms"] == 2000 and retry_event["delay_source"] == "backoff"
    assert any("event=http_retrying" in line for line in records.lines)
    if level == logging.DEBUG:
        [fallback] = records.fields("credential_fallback")
        assert fallback["credential_index"] == 0 and fallback["reason"] == "execution_failure"
        assert len(records.fields("workflow_completed")) == 3
        previews = records.fields("upstream_body_preview")
        assert len(previews) == 5
        for row in previews[1:4]:
            assert row["request_body_preview"] is row["response_body_preview"] is None
        for query in ("sibling", "after"):
            assert any(f"article-{query}" in line for line in records.lines)
    else:
        assert not records.fields("upstream_body_preview")


def _zenrows_pool(fallback_query: str = "") -> dict[str, dict[str, object]]:
    return {
        "zenrows": {
            "credential_strategy": "fill_first",
            "credentials": [
                {
                    "api_url": f"https://{key.lower()}.test?tenant={_ITEM}{query}",
                    "api_key_env": key,
                    "max_concurrency": 1,
                    "rate_limits": [{"requests": 10, "period_seconds": 600}],
                }
                for key, query in (("FIRST", ""), ("SECOND", fallback_query))
            ],
        }
    }


async def test_zenrows_explicit_auto_survives_retry_and_fallback(
    paths: RuntimePaths,
    records: _Records,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caplog.set_level(logging.DEBUG, logger="agent_search_gateway")
    clock = ManualClock()
    gate = ControlledProvider()
    attempts: list[tuple[float, str, bytes]] = []

    async def backoff(delay: float) -> None:
        await clock.advance_to(clock.now + delay)

    monkeypatch.setattr(
        runtime_module,
        "HttpExecutor",
        partial(HttpExecutor, monotonic=clock.monotonic, sleep=backoff),
    )

    async def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET" and request.url.path == "/v1/"
        attempts.append((clock.now, request.url.host, request.url.query))
        if len(attempts) == 1:
            await gate.run(None)
            return httpx.Response(429, headers={"Retry-After": "3"}, text=str(request.url))
        if len(attempts) == 3:
            return httpx.Response(400, json={"code": _ECHO, "message": str(request.url)})
        row = {"url": "https://hit.test/", "snippet": "Genuine text"}
        return httpx.Response(200, json={"parsed": {"organic_results": [row]}})

    private = SearchRequest(
        keywords=("topic",), providers={"zenrows": (SearchEntry(extra_body={"mode": "auto"}),)}
    )
    plain = SearchRequest(keywords=("topic",))
    async with _gateway(
        paths,
        httpx.MockTransport(respond),
        web=("zenrows",),
        web_options=_zenrows_pool(),
        environ=_AUTH,
        overrides={"retry": {"max_attempts": 2}},
    ) as runtime:
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            initial = tasks.create_task(send_request(paths.socket_file, private))
            await gate.entered.wait()
            sibling = await send_request(paths.socket_file, plain)
            assert not initial.done()
            gate.release.set()
            result = await initial
        after = await send_request(paths.socket_file, plain)
        for response in (sibling, result, after):
            assert isinstance(response, SuccessResponse)
            assert json.loads(Path(response.text).read_text()) == {
                "type": "web",
                "url": "https://hit.test/",
                "abstract": "Genuine text",
            }
        [provider] = [b.target for b in runtime.bindings.search_view.values()]
        assert isinstance(provider, PooledWebProvider)
        for member, count in zip(provider._pool._members, (3, 2), strict=True):
            assert member.capacity is not None and member.capacity.in_use == 0
            assert member.rate is not None and len(member.rate._windows[0][1]) == count

    def query(key: str) -> bytes:
        return (
            f"tenant={_ITEM}&apikey={_AUTH[key]}"
            "&url=https%3A%2F%2Fwww.google.com%2Fsearch%3Fq%3Dtopic&extract=auto"
        ).encode()

    assert attempts == [
        (0, "first.test", query("FIRST") + b"&mode=auto"),
        (0, "second.test", query("SECOND")),
        (3, "first.test", query("FIRST") + b"&mode=auto"),
        (3, "second.test", query("SECOND") + b"&mode=auto"),
        (3, "first.test", query("FIRST")),
    ]
    [retry] = records.fields("http_retrying")
    assert retry["status"] == 429 and retry["delay_source"] == "retry_after"
    previews = records.fields("upstream_body_preview")
    assert len(previews) == 5
    assert all(row["endpoint"] == "fetch" and row["instance"] == "web" for row in previews)
    assert all(row["response_body_preview"] is None for row in previews)


async def test_zenrows_conflict_cannot_join_or_reuse_valid_fetch(
    paths: RuntimePaths, records: _Records, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="agent_search_gateway")
    gate = ControlledProvider()
    queries: list[bytes] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        if request.url.host == "llm.test":
            return _completion(request)
        queries.append(request.url.query)
        await gate.run(None)
        return httpx.Response(200, text="Genuine page content")

    target = "https://page.test/"
    invalid = URLFetchRequest(
        target, options={"zenrows": FetchOverrides(extra_body={"mode": "auto"})}
    )
    expected = ErrorResponse(ErrorCode.BAD_REQUEST, "Invalid provider options")
    async with _gateway(
        paths,
        httpx.MockTransport(respond),
        web=("zenrows",),
        web_options=_zenrows_pool("&js%5Frender=false"),
        environ=_AUTH,
    ) as runtime:
        fetch = runtime.fetch_orchestrator.url_fetch
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            leader = tasks.create_task(
                fetch(
                    URLFetchRequest(
                        target, options={"zenrows": FetchOverrides(extra_body={_KEY: _VALUE})}
                    )
                )
            )
            await gate.entered.wait()
            follower = tasks.create_task(
                fetch(
                    URLFetchRequest(
                        target, options={"zenrows": FetchOverrides(extra_body={_KEY: _QUERY})}
                    )
                )
            )
            while not records.fields("singleflight_joined"):
                await asyncio.sleep(0)
            pending = runtime.store.get(normalize_url(target))
            assert await send_request(paths.socket_file, invalid) == expected
            assert runtime.store.get(normalize_url(target)) is pending
            assert len(records.fields("singleflight_joined")) == 1
            assert not records.fields("llm_stage_started")
            assert not leader.done() and not follower.done()
            gate.release.set()
            assert await leader == await follower == "Genuine page content"
        ready = runtime.store.get(normalize_url(target))
        assert ready is not None and ready.status is URLStatus.READY
        assert await send_request(paths.socket_file, invalid) == expected
        assert runtime.store.get(normalize_url(target)) is ready
        assert await fetch(URLFetchRequest(target)) == "Genuine page content"
    [query] = queries
    assert query.endswith(f"&response_type=markdown&{_KEY}={_VALUE}".encode())


async def test_cancelled_zenrows_fetch_releases_member_without_replay(
    paths: RuntimePaths, records: _Records, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="agent_search_gateway")
    entered = asyncio.Event()
    attempts: list[str] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        attempts.append(request.url.host)
        assert request.url.params["mode"] == "auto"
        entered.set()
        await asyncio.Event().wait()
        pytest.fail("Cancelled request resumed")

    async with _gateway(
        paths,
        httpx.MockTransport(respond),
        web=("zenrows",),
        web_options=_zenrows_pool(),
        environ=_AUTH,
        overrides={"retry": {"max_attempts": 2}},
    ) as runtime:
        fetch = runtime.fetch_orchestrator.url_fetch
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            task = tasks.create_task(
                fetch(
                    URLFetchRequest(
                        "https://page.test/",
                        options={"zenrows": FetchOverrides(extra_body={"mode": "auto"})},
                    )
                )
            )
            await entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert attempts == ["first.test"]
        assert not runtime.fetch_orchestrator._request_singleflight._inflight
        assert not runtime.store._locks._entries
        assert not records.fields("http_retrying") and not records.fields("credential_fallback")
        assert not records.fields("llm_stage_started")
        [provider] = [b.target for b in runtime.bindings.fetch_view.values()]
        assert isinstance(provider, PooledWebProvider)
        for member, count in zip(provider._pool._members, (1, 0), strict=True):
            assert member.capacity is not None and member.capacity.in_use == 0
            assert member.rate is not None and len(member.rate._windows[0][1]) == count


async def test_config_only_query_is_private_on_rejection_malformed_reply_and_success(
    paths: RuntimePaths, records: _Records, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="agent_search_gateway")
    queries: list[bytes] = []
    defaults = {_KEY: _QUERY}
    before = deepcopy(defaults)

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.host != "brave.test":
            pytest.fail("Unexpected upstream request")
        queries.append(request.url.query)
        echo = str(request.url) + request.headers["X-Subscription-Token"]
        if len(queries) == 1:
            return httpx.Response(400, json={"error": {"message": echo}})
        if len(queries) == 2:
            return httpx.Response(200, json={"web": {"results": echo}})
        row = {"url": "https://article.test/", "description": "Useful result"}
        return httpx.Response(200, json={"web": {"results": [row]}, "extra": echo})

    async with _gateway(
        paths,
        httpx.MockTransport(respond),
        web=("brave",),
        web_options={
            "brave": {
                "instances": [
                    {
                        "name": "web",
                        "endpoint": "web_search",
                        "interface": "web",
                        "extra_body": defaults,
                    }
                ]
            }
        },
        environ={"TEST_KEY": _AUTH["FIRST"]},
    ) as runtime:
        request = SearchRequest(keywords=("topic",))
        for count in (1, 2):
            response = await send_request(paths.socket_file, request)
            assert response == ErrorResponse(
                ErrorCode.ALL_PROVIDERS_FAILED, "All search providers failed"
            )
            assert len(queries) == count
            assert not runtime.store._records and not list(paths.results_dir.iterdir())
        result = await send_request(paths.socket_file, request)
        assert isinstance(result, SuccessResponse)
        _assert_clean(result.text)
        assert json.loads(Path(result.text).read_text()) == {
            "type": "web",
            "url": "https://article.test/",
            "abstract": "Useful result",
        }
        assert defaults == before
        [provider] = [b.target for b in runtime.bindings.search_view.values()]
        assert isinstance(provider, PooledWebProvider)
        assert provider._configured == {"search": before}

    assert queries == [b"q=topic&hidden-feature=hidden%2Fname+%2B%25%26"] * 3
    assert len(records.fields("provider_failed")) == len(records.fields("workflow_failed")) == 2
    [failure] = records.fields("http_failed")
    assert failure["attempt"] == 1 and failure["status"] == 400
    diagnostics = records.fields("provider_response_diagnostic")
    assert [row["status"] for row in diagnostics] == [400, 200, 200]
    assert diagnostics[1]["category"] == "invalid_envelope"
    assert diagnostics[2]["semantic_result"] == "success"
    assert all(row["endpoint"] == "web_search" and row["instance"] == "web" for row in diagnostics)


async def test_shutdown_cancels_private_backoff_follower_and_capacity_waiter(
    paths: RuntimePaths,
    records: _Records,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caplog.set_level(logging.DEBUG, logger="agent_search_gateway")
    clock = ManualClock()
    monkeypatch.setattr(runtime_module, "HttpExecutor", partial(HttpExecutor, sleep=clock.sleep))
    config = resolve_config(
        {
            "providers": {
                "jina": {
                    "instances": [
                        {
                            "name": "reader",
                            "interface": "fetch",
                            "endpoint": "reader",
                            "enabled": True,
                        }
                    ],
                    "credentials": [{"api_url": "https://jina.test", "max_concurrency": 1}],
                },
                "chat": {
                    "type": "llm",
                    "instances": [
                        {
                            "name": "processing",
                            "protocol": "openai",
                            "endpoint": "chat_completions",
                            "interface": "processing",
                            "enabled": True,
                            "model": "offline",
                        }
                    ],
                    "credentials": [{"api_url": "https://llm.test", "api_key_env": "FIRST"}],
                },
            },
            "fetch_llm": {"providers": [{"provider": "chat", "instance": "processing"}]},
            "retry": {"max_attempts": 2, "base_delay_seconds": 5, "max_delay_seconds": 5},
        },
        builtin_definitions(),
        _AUTH,
    )
    attempts: list[object] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.host != "jina.test":
            pytest.fail("Unexpected upstream request")
        attempts.append(json.loads(request.content))
        return httpx.Response(503, text=request.content.decode())

    async def expire(tasks: tuple[asyncio.Task[object], ...], timeout: float) -> None:
        raise TimeoutError

    async def fetch(url: str, marker: str) -> None:
        request = URLFetchRequest(url, options={"jina": FetchOverrides(extra_body={_KEY: marker})})
        _assert_clean(repr(request))
        with pytest.raises(ProtocolFailure) as caught:
            await send_request(paths.socket_file, request)
        _assert_clean(str(caught.value))

    before = asyncio.all_tasks()
    runtime = await Runtime.build(
        config,
        paths,
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime, shutdown_waiter=expire)
    first, second = "https://page.test/first", "https://page.test/second"
    async with asyncio.timeout(5), _running_daemon(daemon), asyncio.TaskGroup() as tasks:
        for url, marker, event in (
            (first, _VALUE, "http_retrying"),
            (first, _ITEM, "singleflight_joined"),
            (second, _QUERY, "credential_waiting"),
        ):
            tasks.create_task(fetch(url, marker))
            while not records.fields(event):
                await asyncio.sleep(0)
        assert len(daemon._active_workflows) == len(daemon._request_ids._active) == 3
        assert len(runtime.fetch_orchestrator._request_singleflight._inflight) == 2
        assert list(clock.sleepers.values()) == [5]
        assert await send_request(paths.socket_file, ShutdownRequest()) == SuccessResponse(
            "Daemon stopped."
        )

    assert attempts == [{"url": first, _KEY: _VALUE}]
    assert not clock.sleepers and not paths.socket_file.exists()
    assert not daemon._active_workflows and not daemon._request_ids._active
    assert not runtime.fetch_orchestrator._request_singleflight._inflight
    assert not runtime.store._locks._entries
    assert len(records.fields("workflow_cancelled")) == 3
    assert not records.fields("credential_fallback") and not records.fields("llm_stage_started")
    [provider] = [b.target for b in runtime.bindings.fetch_view.values()]
    assert isinstance(provider, PooledWebProvider)
    reservation = await provider.try_reserve_fetch()
    assert reservation is not None
    await reservation.release()
    for url in (first, second):
        record = runtime.store.get(normalize_url(url))
        assert record is not None and record.status is URLStatus.NEED_FETCH
        assert (record.raw_content, record.content) == ("", "")
    assert asyncio.all_tasks() == before
