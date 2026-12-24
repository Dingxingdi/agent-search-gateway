import asyncio
import json
import tomllib
from collections.abc import Mapping, Sequence
from contextlib import aclosing
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from agent_search_gateway.config.resolve import resolve_config
from agent_search_gateway.contracts import requests
from agent_search_gateway.contracts.execution import ChatMessage, LLMInvocation
from agent_search_gateway.contracts.results import PaperSearchHit, SearchRecord
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ErrorCode, ExecutionFailure, InputFailure, ParserFailure
from agent_search_gateway.models import SearchEntry, SearchRequest
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.observability.request_ids import bind_request_id
from agent_search_gateway.orchestrators.search import SearchOrchestrator
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.llm.openai_chat import OpenAIChatCompletionsClient
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime import build_bindings
from agent_search_gateway.search.execution import run_generated
from agent_search_gateway.search.plan import LLMCall, prepare_plan
from agent_search_gateway.search_request import parse_search_request
from agent_search_gateway.storage.result_writer import ResultWriter
from agent_search_gateway.storage.url_store import URLStore
from agent_search_gateway.url_normalization import normalize_url
from tests.support.agent_search import VALID_BLOCK, web_markdown
from tests.support.http import llm_text_response
from tests.support.instance_config import PROCESSOR_TOML, PUBLIC_POOL_TOML
from tests.support.llm_stages import make_llm_stages
from tests.support.logging import structured_test_logger, without_debug_body_previews


@pytest.mark.parametrize(
    "protocol,endpoint,path,owned",
    [
        ("openai", "chat_completions", "/v1/chat/completions", "messages"),
        ("openai", "responses", "/v1/responses", "instructions"),
        ("anthropic", "messages", "/v1/messages", "system"),
        ("gemini", "interactions", "/v1beta/interactions", "system_instruction"),
    ],
)
async def test_same_model_instances_use_their_own_prompt_and_parser(
    protocol: str, endpoint: str, path: str, owned: str
) -> None:
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    local = data["providers"]["local"]
    local.update(protocol=protocol, api_endpoint=endpoint)
    local["credentials"] = [
        {"api_url": f"https://member{i}.test", "api_key_env": f"KEY{i}"} for i in range(2)
    ]
    required = {"max_tokens": 256} if protocol == "anthropic" else {}
    local["instances"][0]["extra_body"] = required
    rows = [("web", "academic", 0.1), ("academic", "web", 0.2), ("alternate", "web", 0.3)]
    for name, interface, temperature in rows:
        local["instances"].append(
            {
                "name": name,
                "interface": interface,
                "enabled": True,
                "model": "same",
                "extra_body": {**required, "temperature": temperature},
            }
        )
    config = resolve_config(data, builtin_definitions(), {"KEY0": "first", "KEY1": "second"})
    sent: list[httpx.Request] = []
    replies = [web_markdown(), VALID_BLOCK, VALID_BLOCK, web_markdown(), web_markdown()]

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return llm_text_response(request, replies.pop(0))

    def factory(**kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(respond))

    question = "  Which studies?  "
    async with aclosing(await build_bindings(config, http_client_factory=factory)) as views:
        skipped = prepare_plan(requests.SearchRequest(keywords=("K",)), views.search_view)
        assert not skipped.calls
        assert [item.key.instance for item in skipped.skipped] == ["academic", "alternate", "web"]
        for field in (owned, "model"):
            bad = requests.SearchEntry(extra_body={field: "private"})
            with pytest.raises(InputFailure, match="Invalid provider options"):
                prepare_plan(
                    requests.SearchRequest(keywords=("K",), providers={"local": (bad,)}),
                    views.search_view,
                )
        assert not sent

        def select(instance: str) -> LLMCall:
            request = requests.parse_search_request(
                {
                    "question": question,
                    "providers": {"local": [{"instance": instance, "extra_body": {"top_p": 0.8}}]},
                }
            )
            (call,) = prepare_plan(request, views.search_view).require_calls()
            assert isinstance(call, LLMCall) and call.key.instance == instance
            return call

        # A valid envelope with the opposite grammar must not rotate to another member.
        for count, instance in enumerate(("web", "academic"), 1):
            with pytest.raises(ParserFailure):
                await run_generated(select(instance))
            assert len(sent) == count
        for count, (instance, interface, temperature) in enumerate(rows, 3):
            (record,) = await run_generated(select(instance))
            assert len(sent) == count and sent[-1].url.path == path
            body = json.loads(sent[-1].content)
            assert body["model"] == "same" and body["temperature"] == temperature
            assert body["top_p"] == 0.8
            if endpoint == "chat_completions":
                system, user = body["messages"]
                prompt = system["content"]
                assert user == {"role": "user", "content": question}
            else:
                prompt = body[owned]
                if endpoint == "messages":
                    assert body["max_tokens"] == 256
                    assert body["messages"] == [{"role": "user", "content": question}]
                else:
                    assert body["input"] == question
            if interface == "academic":
                assert "## Paper" in prompt and "## Result" not in prompt
                assert isinstance(record, PaperSearchHit)
                assert record.source == "llm:local" and record.url == "https://example.com/paper"
            else:
                assert "## Result" in prompt and "## Paper" not in prompt
                assert record == SearchRecord(
                    normalize_url("https://example.test/web"), "Agent result"
                )
    assert not replies


class _SearchClient:
    def __init__(
        self,
        name: str,
        text: str = "",
        *,
        failure: ExecutionFailure | None = None,
        wait_for: asyncio.Event | None = None,
        signal: asyncio.Event | None = None,
    ) -> None:
        self.name = name
        self.text = text
        self.failure = failure
        self.wait_for = wait_for
        self.signal = signal
        self.text_calls: list[LLMInvocation] = []
        self.json_calls = 0

    async def complete_text(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
    ) -> str:
        self.text_calls.append(invocation)
        if self.signal is not None:
            self.signal.set()
        if self.wait_for is not None:
            await self.wait_for.wait()
        if self.failure is not None:
            raise self.failure
        return self.text

    async def complete_json(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
    ) -> Mapping[str, object]:
        self.json_calls += 1
        return {"ok": True}

    async def aclose(self) -> None:
        return None


def _orchestrator(
    tmp_path: Path,
    invocations: tuple[LLMInvocation, ...],
    clients: dict[str, _SearchClient],
    store: URLStore | None = None,
) -> SearchOrchestrator:
    fallback = invocations[0] if invocations else LLMInvocation("unused", "model", {})
    stages = make_llm_stages(
        clients,
        judge=fallback,
        safety=fallback,
        content_clean=fallback,
        focus_summary=fallback,
    )
    return SearchOrchestrator(
        keyword_providers=(),
        llm_invocations=invocations,
        llm_protocols={item.provider: ("openai", "chat_completions") for item in invocations},
        stages=stages,
        store=store or URLStore(),
        result_writer=ResultWriter(tmp_path / "results"),
    )


@pytest.mark.parametrize(
    ("first", "second"), [("keyword", "llm"), ("llm", "agent"), ("agent", "keyword")]
)
async def test_web_searches_share_first_abstract_after_direct_fetch(
    tmp_path: Path, first: str, second: str
) -> None:
    from agent_search_gateway.contracts.execution import AgentInvocation
    from agent_search_gateway.contracts.results import KeywordSearchHit, URLFetchCandidate
    from agent_search_gateway.storage.url_store import URLRecord, URLStatus
    from tests.orchestrators.test_keyword_provider_filtering import _build as build_keyword
    from tests.orchestrators.test_url_fetch_flow import _build as build_fetch
    from tests.orchestrators.test_url_fetch_flow import _FlowClient
    from tests.support.agent_search import RecordingRunner, agent_orchestrator
    from tests.support.fakes import FakeKeywordSearchProvider, FakeURLFetchProvider

    url = normalize_url("https://example.org/shared")
    missing = normalize_url("https://example.org/missing-abstract")
    keyword_provider = FakeKeywordSearchProvider(
        "web", [KeywordSearchHit(url, snippet="keyword abstract"), KeywordSearchHit(missing)]
    )
    keyword, store, _, _ = build_keyword(tmp_path, [keyword_provider])
    invalid = web_markdown(missing, "")
    invocation = LLMInvocation("llm", "model")
    llm_client = _SearchClient("llm", web_markdown(url, "llm abstract") + invalid)
    llm = _orchestrator(tmp_path, (invocation,), {"llm": llm_client}, store)
    runner = RecordingRunner(web_markdown(url, "agent abstract") + invalid)
    agent = agent_orchestrator(tmp_path, [AgentInvocation("agent")], {"agent": runner}, store=store)

    client = _FlowClient()
    web = FakeURLFetchProvider("fetch", URLFetchCandidate(raw_content="raw", content="direct body"))
    fetch = build_fetch(store, client, [web])
    for target in (url, missing):
        assert await fetch.url_fetch(target) == "direct body"
    before = store.get(missing)
    assert before == URLRecord(missing, "raw", "direct body", "", URLStatus.READY)

    expected_abstract = f"{first} abstract"
    for source, request_id in [(first, "ac001810"), (second, "ac001811")]:
        search = {"keyword": keyword, "llm": llm, "agent": agent}[source]
        result = await search.search(SearchRequest(question="query"), request_id=request_id)
        assert json.loads(Path(result).read_text()) == {
            "type": "web",
            "url": url,
            "abstract": expected_abstract,
        }
        assert store.get(url) == URLRecord(
            url, "raw", "direct body", expected_abstract, URLStatus.READY
        )
        assert store.get(missing) is before
    assert web.calls == [url, missing]
    assert [model for model, _ in client.calls] == ["judge-model", "safety-model"] * 2


async def test_llm_search_does_not_advance_fetch_public_cursor(tmp_path: Path) -> None:
    from agent_search_gateway.config import ResolvedLLMInvocationPool
    from agent_search_gateway.llm.stages import LLMStages
    from agent_search_gateway.scheduler.llm import FetchLLMScheduler
    from tests.support.llm_stages import pooled_test_llm

    calls: list[LLMInvocation] = []
    fetch_a = LLMInvocation("a", "fetch-a")
    fetch_b = LLMInvocation("b", "fetch-b")
    search_first = LLMInvocation("a", "search", {"temperature": 0.1})
    search_duplicate = LLMInvocation("a", "search", {"temperature": 0.9})
    search_failed = LLMInvocation("b", "failed-search")
    fetch_only = LLMInvocation("c", "fetch-only")

    class Client(_SearchClient):
        async def complete_text(
            self, invocation: LLMInvocation, messages: Sequence[ChatMessage]
        ) -> str:
            calls.append(invocation)
            if invocation.model == search_failed.model:
                raise ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "Search branch failed")
            return "## Result\nURL: https://example.com/result\nAbstract: Result"

    clients = {name: pooled_test_llm(Client(name)) for name in ("a", "b", "c")}
    scheduler = FetchLLMScheduler(
        clients,
        public_pool=ResolvedLLMInvocationPool((fetch_a, fetch_b)),
        stage_pools={"judge": ResolvedLLMInvocationPool((fetch_only,))},
        request_timeout_seconds=1,
    )
    stages = LLMStages(clients, fetch_scheduler=scheduler)
    orchestrator = SearchOrchestrator(
        keyword_providers=(),
        llm_invocations=(search_first, search_failed),
        llm_protocols={
            item.provider: ("openai", "chat_completions") for item in (search_first, search_failed)
        },
        stages=stages,
        store=URLStore(),
        result_writer=ResultWriter(tmp_path / "results"),
    )

    assert await stages.content_clean("body")
    request = SearchRequest(
        question="find",
        providers={
            "a": (
                SearchEntry(interface="web"),
                SearchEntry(extra_body={"temperature": 0.9}, interface="web"),
            ),
            "b": (SearchEntry(interface="web"),),
        },
    )
    path = Path(await orchestrator.search(request, request_id="10101010"))
    assert path.read_bytes() == (
        b'{"type":"web","url":"https://example.com/result","abstract":"Result"}\n'
    )
    assert await stages.focus_summary("body", "focus")
    assert calls == [
        fetch_a,
        replace(search_first, search_prepared=True),
        replace(search_duplicate, options_supplied=True, search_prepared=True),
        replace(search_failed, search_prepared=True),
        fetch_b,
    ]
    assert calls[1] is not search_first and calls[1] is not calls[2]
    assert search_first.extra_body == {"temperature": 0.1}


async def test_llm_search_runs_independent_entries_and_isolates_pipeline_failures(
    tmp_path: Path,
) -> None:
    with pytest.raises(InputFailure) as empty:
        await _orchestrator(tmp_path, (), {}).search(
            parse_search_request({"question": "  "}), request_id="00000011"
        )
    assert empty.value.code is ErrorCode.BAD_REQUEST
    with pytest.raises(InputFailure) as missing:
        parse_search_request({})
    assert missing.value.code is ErrorCode.EMPTY_QUERY

    with pytest.raises(ExecutionFailure) as absent:
        await _orchestrator(tmp_path, (), {}).search(
            parse_search_request({"question": "find"}), request_id="00000012"
        )
    assert absent.value.code is ErrorCode.NO_SEARCH_PROVIDERS

    release_first = asyncio.Event()
    first_invocation = LLMInvocation("first", "model-1", {"entry": 1})
    parser_invocation = LLMInvocation("parser", "model-2", {"entry": 2})
    failed_invocation = LLMInvocation("failed", "model-3", {"entry": 3})
    later_invocation = LLMInvocation("later", "model-4", {"entry": 4})
    empty_invocation = LLMInvocation("empty", "model-5", {"entry": 5})
    invocations = (
        first_invocation,
        parser_invocation,
        failed_invocation,
        later_invocation,
        empty_invocation,
    )
    clients = {
        "first": _SearchClient(
            "first",
            "## Result\nURL: https://EXAMPLE.com/a\nAbstract: First\n",
            wait_for=release_first,
        ),
        "parser": _SearchClient("parser", "not restricted markdown", signal=release_first),
        "failed": _SearchClient(
            "failed",
            failure=ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "LLM failed"),
        ),
        "later": _SearchClient(
            "later",
            "## Result\nURL: https://example.com/a\nAbstract: Later duplicate\n"
            "## Result\nURL: https://example.com/b\nAbstract: B result\n",
        ),
        "empty": _SearchClient(
            "empty",
            "## Result\nURL: https://example.com/empty\nAbstract:\n",
        ),
    }
    store = URLStore()
    orchestrator = _orchestrator(tmp_path, invocations, clients, store)

    first_path = Path(
        await orchestrator.search(
            parse_search_request({"question": " find docs "}), request_id="11111111"
        )
    )
    output = [json.loads(line) for line in first_path.read_text(encoding="utf-8").splitlines()]
    assert output == [
        {"type": "web", "url": "https://example.com/a", "abstract": "First"},
        {"type": "web", "url": "https://example.com/b", "abstract": "B result"},
    ]
    assert [client.text_calls[0] for client in clients.values()] == [
        replace(item, search_prepared=True) for item in invocations
    ]
    assert all(client.json_calls == 0 for client in clients.values())
    stored_a = store.get(normalize_url("https://example.com/a"))
    assert stored_a is not None and stored_a.abstract == "First" and stored_a.raw_content == ""

    second_path = Path(
        await orchestrator.search(
            parse_search_request({"question": "find docs"}), request_id="22222222"
        )
    )
    assert second_path != first_path

    all_failed_invocations = (
        LLMInvocation("bad-one", "m1", {}),
        LLMInvocation("bad-two", "m2", {}),
    )
    all_failed_clients = {
        "bad-one": _SearchClient("bad-one", "malformed"),
        "bad-two": _SearchClient(
            "bad-two",
            failure=ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "failed"),
        ),
    }
    before = set((tmp_path / "results").glob("search-*.jsonl"))
    with pytest.raises(ExecutionFailure) as all_failed:
        await _orchestrator(tmp_path, all_failed_invocations, all_failed_clients).search(
            parse_search_request({"question": "x"}), request_id="00000013"
        )
    assert all_failed.value.code is ErrorCode.ALL_PROVIDERS_FAILED
    assert set((tmp_path / "results").glob("search-*.jsonl")) == before


async def test_llm_search_debug_events_cover_invocations_parse_failures_and_persistence(
    tmp_path: Path,
) -> None:
    logger, stream = structured_test_logger("tests.search.llm-events")
    good = LLMInvocation("good", "safe-good-model", {"temperature": 0.1})
    malformed = LLMInvocation("malformed", "safe-bad-model", {"top_p": 1})
    failed = LLMInvocation("failed", "safe-failed-model", {})
    clients = {
        "good": _SearchClient(
            "good",
            "## Result\nURL: https://example.com/good?id=42\nAbstract: Good\n",
        ),
        "malformed": _SearchClient("malformed", "MODEL_MALFORMED_SENTINEL"),
        "failed": _SearchClient(
            "failed",
            failure=ExecutionFailure(
                ErrorCode.ALL_PROVIDERS_FAILED,
                "MODEL_FAILURE_SENTINEL",
            ),
        ),
    }
    fallback = good
    stages = make_llm_stages(
        clients,
        judge=fallback,
        safety=fallback,
        content_clean=fallback,
        focus_summary=fallback,
        logger=logger,
    )
    orchestrator = SearchOrchestrator(
        keyword_providers=(),
        llm_invocations=(good, malformed, failed),
        llm_protocols={
            item.provider: ("openai", "chat_completions") for item in (good, malformed, failed)
        },
        stages=stages,
        store=URLStore(),
        result_writer=ResultWriter(tmp_path / "search-debug-results"),
        logger=logger,
    )

    with bind_request_id("deadc0de"):
        path = Path(
            await orchestrator.search(
                parse_search_request({"question": "USER_PROMPT_SENTINEL"}),
                request_id="deadc0de",
            )
        )

    assert path.name == "search-deadc0de.jsonl"
    assert [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] == [
        {"type": "web", "url": "https://example.com/good?id=42", "abstract": "Good"}
    ]
    logged = stream.getvalue()
    lines = logged.splitlines()
    assert all("request=deadc0de" in line for line in lines)
    assert any(
        "event=provider_completed" in line
        and "provider=good" in line
        and "model=safe-good-model" in line
        and "stage=llm_search" in line
        and "output_chars=" in line
        and "results=1" in line
        for line in lines
    )
    assert any(
        "event=provider_failed" in line
        and "provider=malformed" in line
        and "error_type=ParserFailure" in line
        for line in lines
    )
    assert any(
        "event=provider_failed" in line
        and "provider=failed" in line
        and "error_type=ExecutionFailure" in line
        for line in lines
    )
    assert any(
        "event=results_written" in line
        and "kind=search" in line
        and "results=1" in line
        and str(path) in line
        for line in lines
    )
    assert "https://example.com/good?id=42" not in logged
    for sentinel in (
        "USER_PROMPT_SENTINEL",
        "MODEL_MALFORMED_SENTINEL",
        "MODEL_FAILURE_SENTINEL",
    ):
        assert sentinel not in logged


@pytest.mark.parametrize("exhausted", [False, True])
async def test_protocol_retry_has_one_provider_terminal_outcome(
    tmp_path: Path, exhausted: bool
) -> None:
    logger, stream = structured_test_logger("tests.search.protocol-retry")
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        content = "## Result\nURL: https://example.com/result\nAbstract: ANSWER_SENTINEL\n"
        payload = (
            {"choices": []}
            if attempts == 1 or exhausted
            else {"choices": [{"message": {"content": content}}]}
        )
        return httpx.Response(200, json=payload, request=request)

    async def no_sleep(_delay: float) -> None:
        return None

    invocation = LLMInvocation("openai", "model", {})
    policy = RetryPolicy(2, 0.01, 0.02, 1.0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = OpenAIChatCompletionsClient(
            name="openai",
            api_url="https://llm.example.test",
            secret=SecretValue("secret"),
            executor=HttpExecutor(http_client, policy, provider_name="openai", logger=logger),
            retry_policy=policy,
            sleep=no_sleep,
            logger=logger,
        )
        stages = make_llm_stages(
            {"openai": client},
            judge=invocation,
            safety=invocation,
            content_clean=invocation,
            focus_summary=invocation,
            logger=logger,
        )
        orchestrator = SearchOrchestrator(
            keyword_providers=(),
            llm_invocations=(invocation,),
            llm_protocols={item.provider: ("openai", "chat_completions") for item in (invocation,)},
            stages=stages,
            store=URLStore(),
            result_writer=ResultWriter(tmp_path / "results"),
            logger=logger,
        )
        if exhausted:
            with pytest.raises(ExecutionFailure) as caught:
                await orchestrator.search(
                    parse_search_request({"question": "PROMPT_SENTINEL"}), request_id="aa000001"
                )
            assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
        else:
            path = Path(
                await orchestrator.search(
                    parse_search_request({"question": "PROMPT_SENTINEL"}), request_id="aa000001"
                )
            )
            assert path.is_file()
    assert attempts == 2
    logged = stream.getvalue()
    lines = logged.splitlines()
    retrying = [line for line in lines if "event=provider_retrying" in line]
    assert len(retrying) == 1
    assert "attempt=1" in retrying[0] and "next_attempt=2" in retrying[0]
    assert "retry_scope=protocol" in retrying[0] and "delay_ms=10" in retrying[0]
    completed = [line for line in lines if "event=provider_completed" in line]
    failed = [line for line in lines if "event=provider_failed" in line]
    stage_failed = [line for line in lines if "event=llm_stage_failed" in line]
    if exhausted:
        assert not completed
        assert len(failed) == 1 and "stage=llm_search" in failed[0]
        assert len(stage_failed) == 1 and "category=protocol" in stage_failed[0]
        assert "event=llm_protocol_completed" not in logged
    else:
        assert len(completed) == 1 and "stage=llm_search" in completed[0]
        assert not failed and not stage_failed
    other_events = without_debug_body_previews(logged)
    assert "PROMPT_SENTINEL" not in other_events and "ANSWER_SENTINEL" not in other_events
