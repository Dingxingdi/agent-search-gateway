import asyncio
import json
import logging
from collections.abc import AsyncIterator, Mapping, Sequence
from copy import deepcopy
from pathlib import Path
from time import monotonic
from unittest.mock import Mock, create_autospec

import httpx
import pytest

from agent_search_gateway.concurrency import CapacityGate
from agent_search_gateway.config import resolve_config
from agent_search_gateway.contracts.execution import (
    AcademicSearchProvider,
    ChatMessage,
    FetchLLMStage,
    KeywordSearchProvider,
    LLMClient,
    LLMInvocation,
    NativeAdapters,
    OAResolver,
    PreparedLLMClient,
    ReservableLLMClient,
)
from agent_search_gateway.contracts.instances import AdapterKey, InstanceKey
from agent_search_gateway.contracts.options import PreparedOptions
from agent_search_gateway.contracts.requests import SearchEntry, SearchRequest
from agent_search_gateway.contracts.results import (
    KeywordSearchHit,
    OAResolution,
    PaperSearchHit,
    StageDecision,
    URLFetchCandidate,
)
from agent_search_gateway.credentials.pool import (
    CredentialMember,
    CredentialPool,
    CredentialReservation,
)
from agent_search_gateway.credentials.rate_limit import (
    RateGate,
    ResolvedRatePolicy,
    ResolvedRateWindow,
    SelectionBudget,
    consume_initial_rate_budget,
)
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ErrorCode, ExecutionFailure, InputFailure
from agent_search_gateway.fetch.processing import ProcessingScheduler
from agent_search_gateway.input_limits import TRUNCATION_MARKER, PreparedInput, TruncatableMessage
from agent_search_gateway.llm.prompts import focus_summary_messages
from agent_search_gateway.llm.stages import LLMStages, llm_search_markdown
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.llm.anthropic_messages import AnthropicMessagesClient
from agent_search_gateway.providers.llm.common import ProtocolLLMClient
from agent_search_gateway.providers.llm.gemini_interactions import GeminiInteractionsClient
from agent_search_gateway.providers.llm.openai_chat import OpenAIChatCompletionsClient
from agent_search_gateway.providers.llm.openai_responses import OpenAIResponsesClient
from agent_search_gateway.providers.llm.options import prepare_llm_invocation
from agent_search_gateway.providers.llm.pooled import PooledLLMClient
from agent_search_gateway.providers.native.apify.web_fetch import ApifyWebFetch
from agent_search_gateway.providers.native.apify.web_search import ApifyWebSearch
from agent_search_gateway.providers.native.deepseek.fetch import DeepSeekFetch
from agent_search_gateway.providers.native.deepseek.search import DeepSeekSearch
from agent_search_gateway.providers.native.langsearch.web_search import LangSearchAdapter
from agent_search_gateway.providers.native.pooled import (
    PooledAcademicProvider,
    PooledOAResolver,
    PooledWebProvider,
)
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime import Runtime
from agent_search_gateway.runtime.bindings import BoundInstance
from agent_search_gateway.search.execution import SearchExecutor, WebBatch
from agent_search_gateway.search.plan import LLMCall, prepare_plan
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.storage.result_writer import ResultWriter
from agent_search_gateway.storage.url_store import URLStore
from agent_search_gateway.url_normalization import NormalizedURL, normalize_url
from tests.scheduler.test_llm import execute_text
from tests.support.controlled import ControlledProvider, ManualClock
from tests.support.instance_config import declare
from tests.support.llm_stages import make_llm_stages, processing_pool
from tests.support.logging import structured_test_logger


@pytest.mark.parametrize("limit", ["capacity", "rate"])
async def test_web_search_and_fetch_share_one_pool(limit: str) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    rate = RateGate(ResolvedRatePolicy((), 60.0)) if limit == "rate" else None

    class Web:
        name = "web"

        def __init__(self, account: str) -> None:
            self.account = account

        async def search(
            self, query: str, *, effective_options: PreparedOptions | None = None
        ) -> list[KeywordSearchHit]:
            if rate is not None:
                await rate.permit(timeout_seconds=1)
            entered.set()
            await release.wait()
            return []

        async def fetch(
            self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
        ) -> URLFetchCandidate:
            return URLFetchCandidate(self.account)

    first, second = Web("A"), Web("B")
    pool = CredentialPool[NativeAdapters](
        "web",
        "web",
        [
            CredentialMember(
                NativeAdapters({("search", "web"): first, ("fetch", "fetch"): first}),
                CapacityGate(1) if limit == "capacity" else None,
                rate,
            ),
            CredentialMember(
                NativeAdapters({("search", "web"): second, ("fetch", "fetch"): second})
            ),
        ],
        strategy="fill_first",
    )
    search = PooledWebProvider(
        pool, key=InstanceKey("web", "search"), adapter_key=("search", "web")
    )
    fetch = PooledWebProvider(pool, key=InstanceKey("web", "fetch"), adapter_key=("fetch", "fetch"))
    async with asyncio.timeout(2), asyncio.TaskGroup() as group:
        group.create_task(search.search("query"))
        await entered.wait()
        try:
            result = await fetch.fetch(normalize_url("https://example.test/"))
        finally:
            release.set()
    assert result.raw_content == "B"


@pytest.mark.parametrize("consume", [True, False])
async def test_shared_fetch_pool_rejects_another_instances_reservation(consume: bool) -> None:
    class Fetcher:
        name = "web"

        async def fetch(
            self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
        ) -> URLFetchCandidate:
            return URLFetchCandidate("body")

    gate = CapacityGate(1)
    pool = CredentialPool[NativeAdapters](
        "web", "web", [CredentialMember(NativeAdapters({("fetch", "fetch"): Fetcher()}), gate)]
    )
    owner = PooledWebProvider(pool, key=InstanceKey("web", "owner"), adapter_key=("fetch", "fetch"))
    other = PooledWebProvider(pool, key=InstanceKey("web", "other"), adapter_key=("fetch", "fetch"))
    url = normalize_url("https://example.test/")
    first = await owner.try_reserve_fetch()
    assert first is not None
    try:
        with pytest.raises(ValueError, match="another instance"):
            await other.fetch_reserved(url, first, SelectionBudget(1))
        assert gate.in_use == 1
        if consume:
            result = await owner.fetch_reserved(url, first, SelectionBudget(1))
            assert result.raw_content == "body"
    finally:
        await first.release()
    assert gate.in_use == 0


async def test_web_fetch_consumes_first_reservation_and_budget() -> None:
    budget = SelectionBudget(0.5)
    rate = RateGate(ResolvedRatePolicy((), 1.0))

    class Fetcher:
        name = "web"

        def __init__(self, account: str) -> None:
            self.account = account

        async def fetch(
            self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
        ) -> URLFetchCandidate:
            assert consume_initial_rate_budget(rate) is budget
            return URLFetchCandidate(self.account)

    gate = CapacityGate(1)
    pool = CredentialPool[NativeAdapters](
        "web",
        "web",
        [
            CredentialMember(NativeAdapters({("fetch", "fetch"): Fetcher("A")}), gate, rate),
            CredentialMember(NativeAdapters({("fetch", "fetch"): Fetcher("B")})),
        ],
    )
    provider = PooledWebProvider(
        pool, key=InstanceKey("web", "fetch"), adapter_key=("fetch", "fetch")
    )
    await provider.wait_fetch_available(budget)
    first = await provider.try_reserve_fetch()
    assert first is not None and gate.in_use == 1
    try:
        async with asyncio.timeout(2):
            result = await provider.fetch_reserved(
                normalize_url("https://example.test/"), first, budget
            )
        assert result.raw_content == "A"
        assert gate.in_use == 0
    finally:
        await first.release()


@pytest.mark.parametrize("mode, expected", [("text", "answer"), ("json", {"ok": True})])
async def test_reserved_llm_call_consumes_first_reservation_and_same_budget(
    mode: str, expected: object, caplog: pytest.LogCaptureFixture
) -> None:
    logger = logging.getLogger(__name__)
    caplog.set_level(logging.DEBUG, logger=logger.name)
    gate = CapacityGate(1, logger=logger)
    rate = RateGate(ResolvedRatePolicy((), 1.0))
    budget = SelectionBudget(1.0)
    budget.charge_wait(0.75)
    invocation = LLMInvocation("logical", "model")
    messages = [{"role": "user", "content": "question"}]
    prepared = PreparedInput(b"{}", 2, False)

    def complete(
        actual_invocation: LLMInvocation,
        actual_messages: Sequence[ChatMessage],
        actual_prepared: PreparedInput,
    ) -> object:
        assert actual_invocation is invocation
        assert actual_messages is messages
        assert actual_prepared is prepared
        assert gate.in_use == 1
        assert consume_initial_rate_budget(rate) is budget
        assert budget.remaining_seconds == 0.25
        return expected

    member = create_autospec(PreparedLLMClient, instance=True)
    getattr(member, f"complete_{mode}_prepared").side_effect = complete
    prepare = Mock(return_value=prepared)
    pool = CredentialPool[PreparedLLMClient](
        "llm", "logical", [CredentialMember(member, gate, rate)]
    )
    provider: ReservableLLMClient = PooledLLMClient(pool, prepare)
    await provider.wait_available(budget)
    first = await provider.try_reserve()
    assert first is not None and gate.in_use == 1
    try:
        with pytest.raises(ExecutionFailure) as caught:
            await provider.wait_available(SelectionBudget(0))
        assert caught.value.reason == "rate_limit_wait_timeout"
        body = provider.prepare_request(invocation, messages)
        async with asyncio.timeout(2):
            result = await getattr(provider, f"complete_{mode}_reserved")(
                invocation, messages, body, first=first, budget=budget
            )
        assert result == expected
        assert gate.in_use == 0
        assert [getattr(record, "gateway_event", None) for record in caplog.records].count(
            "quota_acquired"
        ) == 1
        prepare.assert_called_once_with(invocation, messages)
    finally:
        await first.release()


@pytest.mark.parametrize("mode", ["text", "json"])
async def test_reserved_llm_call_preserves_final_credential_failure(mode: str) -> None:
    cause = ValueError("malformed upstream response")
    failure = ExecutionFailure(
        ErrorCode.PROTOCOL_ERROR,
        "invalid response",
        reason="invalid_shape",
        diagnostics={"status": 200},
    )
    failure.__cause__ = cause
    members = [create_autospec(PreparedLLMClient, instance=True) for _ in range(2)]
    for member, error in zip(
        members, [ExecutionFailure(ErrorCode.LLM_STAGE_FAILED, "first"), failure], strict=True
    ):
        getattr(member, f"complete_{mode}_prepared").side_effect = error
    gates = [CapacityGate(1), CapacityGate(1)]
    pool = CredentialPool[PreparedLLMClient](
        "llm",
        "logical",
        [CredentialMember(m, g) for m, g in zip(members, gates, strict=True)],
    )
    provider = PooledLLMClient(pool, Mock(return_value=PreparedInput(b"{}", 2, False)))
    first = await provider.try_reserve()
    assert first is not None
    try:
        invocation = LLMInvocation("logical", "model")
        messages = [{"role": "user", "content": "question"}]
        prepared = provider.prepare_request(invocation, messages)
        with pytest.raises(ExecutionFailure) as caught:
            await getattr(provider, f"complete_{mode}_reserved")(
                invocation, messages, prepared, first=first, budget=SelectionBudget(1)
            )
        assert caught.value is failure
        assert caught.value.code is ErrorCode.PROTOCOL_ERROR
        assert caught.value.reason == "invalid_shape"
        assert caught.value.__cause__ is cause
        assert caught.value.diagnostics == {"status": 200}
        assert [gate.in_use for gate in gates] == [0, 0]
    finally:
        await first.release()


@pytest.mark.parametrize(
    "kind, contract, operation, empty, value",
    [
        ("web", KeywordSearchProvider, "search", [], [KeywordSearchHit("https://example.test/")]),
        ("academic", AcademicSearchProvider, "search", [], [PaperSearchHit("academic", "id", "t")]),
        ("oa", OAResolver, "resolve", None, OAResolution(None, None, True)),
        ("llm", OpenAIChatCompletionsClient, "complete_json", {}, {"ok": True}),
    ],
)
@pytest.mark.parametrize("outcome", ["empty", "value", "fallback", "failure"])
async def test_typed_facades_preserve_success_and_failure_contracts(
    kind: str, contract: type[object], operation: str, empty: object, value: object, outcome: str
) -> None:
    code = ErrorCode.LLM_STAGE_FAILED if kind == "llm" else ErrorCode.ALL_PROVIDERS_FAILED
    failures = [ExecutionFailure(code, message) for message in ("first", "last")]
    physical = [create_autospec(contract, instance=True) for _ in range(2)]
    prepared = PreparedInput(b"{}", 2, False)
    prepare = Mock(return_value=prepared)
    args = (LLMInvocation("logical", "model"), ()) if kind == "llm" else ("query",)
    member_operation = operation + "_prepared" if kind == "llm" else operation
    calls = [getattr(member, member_operation) for member in physical]
    for index, (member, call) in enumerate(zip(physical, calls, strict=True)):
        member.name = "logical"
        call.return_value = empty if outcome == "empty" else value
        if outcome == "failure" or (outcome == "fallback" and index == 0):
            call.side_effect = failures[index]
    if kind == "llm":
        llm_pool = CredentialPool[PreparedLLMClient](
            kind, "logical", [CredentialMember(member) for member in physical], error_code=code
        )
        provider = PooledLLMClient(llm_pool, prepare)
        assert isinstance(provider, LLMClient)
    else:
        keys: dict[str, AdapterKey] = {
            "web": ("search", "web"),
            "academic": ("papers", "academic"),
            "oa": ("doi", "resolve"),
        }
        adapter_key = keys[kind]
        adapters = [NativeAdapters({adapter_key: member}) for member in physical]
        pool = CredentialPool(
            kind, "logical", [CredentialMember(member) for member in adapters], error_code=code
        )
        provider = {
            "web": PooledWebProvider,
            "academic": PooledAcademicProvider,
            "oa": PooledOAResolver,
        }[kind](pool, key=InstanceKey("logical", adapter_key[0]), adapter_key=adapter_key)
    assert provider.name == "logical"
    if outcome == "failure":
        with pytest.raises(ExecutionFailure) as caught:
            await getattr(provider, operation)(*args)
        assert caught.value is failures[1]
    else:
        assert await getattr(provider, operation)(*args) == (empty if outcome == "empty" else value)
    expected_args = (*args, prepared) if kind == "llm" else args
    calls[0].assert_awaited_once_with(*expected_args)
    if outcome in ("failure", "fallback"):
        calls[1].assert_awaited_once_with(*expected_args)
    else:
        calls[1].assert_not_awaited()
    if kind == "llm":
        prepare.assert_called_once_with(*args)


_APIFY_PAGE = "https://article.test/page"


@pytest.mark.parametrize(
    "stage, first_status, first_payload, expected_hosts, expected_hits",
    [
        pytest.param("search", 200, {"results": []}, ["a.test"], [], id="empty"),
        pytest.param(
            "search",
            200,
            {"results": [None, {"url": _APIFY_PAGE}]},
            ["a.test"],
            [KeywordSearchHit(_APIFY_PAGE)],
            id="mixed",
        ),
        pytest.param("search", 200, {"results": [{}, None]}, ["a.test"], [], id="all-rejected"),
        pytest.param(
            "search",
            200,
            {"error": "unavailable"},
            ["a.test", "b.test"],
            [KeywordSearchHit(_APIFY_PAGE)],
            id="business-error",
        ),
        pytest.param(
            "search",
            503,
            {},
            ["a.test", "a.test", "b.test"],
            [KeywordSearchHit(_APIFY_PAGE)],
            id="outer-retries-exhausted",
        ),
        pytest.param(
            "fetch",
            200,
            {"url": _APIFY_PAGE, "fetch": {"httpStatusCode": 429}, "markdown": "blocked"},
            ["a.test", "b.test"],
            [],
            id="inner-429",
        ),
    ],
)
async def test_apify_pool_fallback(
    stage: str,
    first_status: int,
    first_payload: dict[str, object],
    expected_hosts: list[str],
    expected_hits: list[KeywordSearchHit],
) -> None:
    hosts = ("a.test", "b.test")
    sends: list[str] = []
    capacities = {host: CapacityGate(1) for host in hosts}
    rates = {host: _window(expected_hosts.count(host) + 1) for host in hosts}

    def respond(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        sends.append(host)
        assert capacities[host].in_use == 1
        assert request.url.path == f"/{stage}"
        if host == "a.test":
            return httpx.Response(first_status, json=first_payload)
        if stage == "fetch":
            return httpx.Response(
                200, json={"url": _APIFY_PAGE, "fetch": {"httpStatusCode": 200}, "markdown": "body"}
            )
        return httpx.Response(200, json={"results": [{"url": _APIFY_PAGE}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        members: list[CredentialMember[NativeAdapters]] = []
        key: AdapterKey = ("web_search", "web") if stage == "search" else ("web_fetch", "fetch")
        for host in hosts:
            executor = HttpExecutor(
                http, RetryPolicy(2, 0, 0, 1), provider_name="apify", rate_gate=rates[host]
            )
            adapter_type = ApifyWebSearch if stage == "search" else ApifyWebFetch
            adapter = adapter_type(
                name="apify",
                search_api_url=f"https://{host}/search",
                fetch_api_url=f"https://{host}/fetch",
                secret=SecretValue(f"fixture-{host}"),
                http_executor=executor,
            )
            members.append(
                CredentialMember(NativeAdapters({key: adapter}), capacities[host], rates[host])
            )
        pool = CredentialPool("web", "apify", members, strategy="fill_first")
        provider = PooledWebProvider(pool, key=InstanceKey("apify", key[0]), adapter_key=key)
        if stage == "search":
            assert await provider.search("query") == expected_hits
        else:
            first = await provider.try_reserve_fetch()
            assert first is not None
            result = await provider.fetch_reserved(
                normalize_url(_APIFY_PAGE), first, SelectionBudget(1)
            )
            assert result == URLFetchCandidate(raw_content="body", content="body")
    assert sends == expected_hosts
    for host in hosts:
        assert capacities[host].in_use == 0
        # Exactly one spare permit remains after the expected physical requests.
        assert rates[host].next_available_in_seconds() == 0
        await rates[host].permit(timeout_seconds=0)
        assert rates[host].next_available_in_seconds() == 60


_DEEPSEEK_PAGE = "https://article.test/deepseek"


def _deepseek_pool(
    http: httpx.AsyncClient,
    capacities: Mapping[str, CapacityGate],
    rates: Mapping[str, RateGate],
) -> tuple[PooledWebProvider, PooledWebProvider]:
    members: list[CredentialMember[NativeAdapters]] = []
    for host in capacities:
        executor = HttpExecutor(
            http, RetryPolicy(2, 0, 0, 1), provider_name="deepseek", rate_gate=rates[host]
        )
        secret = SecretValue(f"fixture-{host}")
        search = DeepSeekSearch(
            name="deepseek",
            api_url=f"https://{host}",
            secret=secret,
            http_executor=executor,
        )
        fetch = DeepSeekFetch(
            name="deepseek",
            api_url=f"https://{host}",
            secret=secret,
            http_executor=executor,
        )
        adapters = NativeAdapters({("search", "web"): search, ("fetch", "fetch"): fetch})
        members.append(CredentialMember(adapters, capacities[host], rates[host]))
    pool = CredentialPool("web", "deepseek", members, strategy="fill_first")
    return (
        PooledWebProvider(
            pool, key=InstanceKey("deepseek", "search"), adapter_key=("search", "web")
        ),
        PooledWebProvider(
            pool, key=InstanceKey("deepseek", "fetch"), adapter_key=("fetch", "fetch")
        ),
    )


@pytest.mark.parametrize(
    "payload, expected_hits",
    [
        pytest.param({"results": []}, [], id="empty"),
        pytest.param({"results": [None, {}]}, [], id="all-rejected"),
        pytest.param(
            {
                "results": [
                    None,
                    {
                        "url": "https://first-result.test/page",
                        "title": "First",
                        "summary": "First summary",
                        "snippet": "Unused snippet",
                        "content": "# Search body",
                    },
                    {"url": ""},
                    {
                        "url": "https://second-result.test/page",
                        "summary": " ",
                        "snippet": "Second snippet",
                    },
                ]
            },
            [
                KeywordSearchHit(
                    "https://first-result.test/page",
                    title="First",
                    snippet="First summary",
                    raw_content="# Search body",
                ),
                KeywordSearchHit("https://second-result.test/page", snippet="Second snippet"),
            ],
            id="partial-preserves-order",
        ),
    ],
)
async def test_deepseek_pool_preserves_successful_empty_and_partial_search(
    payload: dict[str, object], expected_hits: list[KeywordSearchHit]
) -> None:
    hosts = ("a.test", "b.test")
    sends: list[str] = []
    capacities = {host: CapacityGate(1) for host in hosts}
    rates = {host: _window(2 if host == "a.test" else 1) for host in hosts}

    def respond(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        sends.append(host)
        assert host == "a.test"
        assert capacities[host].in_use == 1
        assert request.method == "POST"
        assert request.url.path == "/v1/tools/search"
        assert request.headers["Authorization"] == "Bearer fixture-a.test"
        assert json.loads(request.content) == {"query": "fixture query"}
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        provider, _ = _deepseek_pool(http, capacities, rates)
        assert await provider.search("fixture query") == expected_hits
    assert sends == ["a.test"]
    for host in hosts:
        assert capacities[host].in_use == 0
        assert capacities[host].max_observed_in_use == int(host == "a.test")
        assert rates[host].next_available_in_seconds() == 0
        await rates[host].permit(timeout_seconds=0)
        assert rates[host].next_available_in_seconds() == 60


@pytest.mark.parametrize(
    "stage, first_status, first_payload, expected_hosts",
    [
        pytest.param("search", 200, {}, ["a.test", "b.test"], id="missing-results"),
        pytest.param(
            "search",
            200,
            {"error": {"code": "failed"}, "results": [{"url": "https://failed.test/page"}]},
            ["a.test", "b.test"],
            id="search-error-with-results",
        ),
        pytest.param(
            "search",
            401,
            {"results": [{"url": "https://failed.test/page"}]},
            ["a.test", "b.test"],
            id="http-401",
        ),
        pytest.param(
            "search",
            402,
            {"results": [{"url": "https://failed.test/page"}]},
            ["a.test", "b.test"],
            id="http-402",
        ),
        pytest.param(
            "fetch", 403, {"content": "Rejected body"}, ["a.test", "b.test"], id="http-403"
        ),
        pytest.param(
            "fetch", 404, {"content": "Rejected body"}, ["a.test", "b.test"], id="http-404"
        ),
        pytest.param(
            "search",
            429,
            {"results": [{"url": "https://failed.test/page"}]},
            ["a.test", "a.test", "b.test"],
            id="http-429-retries-exhausted",
        ),
        pytest.param(
            "fetch",
            503,
            {"content": "Rejected body"},
            ["a.test", "a.test", "b.test"],
            id="http-503-retries-exhausted",
        ),
        pytest.param("fetch", 200, {"content": " \n\t"}, ["a.test", "b.test"], id="blank-fetch"),
        pytest.param(
            "fetch",
            200,
            {"content": ["Rejected body"]},
            ["a.test", "b.test"],
            id="malformed-fetch",
        ),
        pytest.param(
            "fetch",
            200,
            {"error": {"code": "failed"}, "content": "Rejected body"},
            ["a.test", "b.test"],
            id="fetch-error-with-content",
        ),
    ],
)
async def test_deepseek_pool_falls_back_after_terminal_failure(
    stage: str,
    first_status: int,
    first_payload: object,
    expected_hosts: list[str],
) -> None:
    hosts = ("a.test", "b.test")
    sends: list[str] = []
    capacities = {host: CapacityGate(1) for host in hosts}
    rates = {host: _window(expected_hosts.count(host) + 1) for host in hosts}

    def respond(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        sends.append(host)
        assert capacities[host].in_use == 1
        assert request.method == "POST"
        assert request.url.path == f"/v1/tools/{stage}"
        assert request.headers["Authorization"] == f"Bearer fixture-{host}"
        assert json.loads(request.content) == (
            {"query": "fixture query"} if stage == "search" else {"url": _DEEPSEEK_PAGE}
        )
        if host == "a.test":
            return httpx.Response(first_status, json=first_payload)
        assert host == "b.test"
        if stage == "fetch":
            return httpx.Response(200, json={"content": "# Backup body\n\nFetched."})
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "url": "https://backup-result.test/page",
                        "title": "Backup",
                        "summary": "Accepted summary",
                        "content": "# Accepted search body",
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        search, fetch = _deepseek_pool(http, capacities, rates)
        if stage == "search":
            assert await search.search("fixture query") == [
                KeywordSearchHit(
                    "https://backup-result.test/page",
                    title="Backup",
                    snippet="Accepted summary",
                    raw_content="# Accepted search body",
                )
            ]
        else:
            first = await fetch.try_reserve_fetch()
            assert first is not None
            assert capacities["a.test"].in_use == 1
            result = await fetch.fetch_reserved(
                normalize_url(_DEEPSEEK_PAGE), first, SelectionBudget(1)
            )
            assert result == URLFetchCandidate(
                raw_content="# Backup body\n\nFetched.", content="# Backup body\n\nFetched."
            )
    assert sends == expected_hosts
    for host in hosts:
        assert capacities[host].in_use == 0
        assert capacities[host].max_observed_in_use == 1
        # Initial selection and every physical send leave exactly one spare permit.
        assert rates[host].next_available_in_seconds() == 0
        await rates[host].permit(timeout_seconds=0)
        assert rates[host].next_available_in_seconds() == 60


async def test_deepseek_search_fetch_and_retry_share_physical_permits() -> None:
    capacity, rate = CapacityGate(1), _window(4)
    sends: list[tuple[str, str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sends.append((request.url.host, request.url.path))
        assert capacity.in_use == 1
        assert request.method == "POST"
        assert request.headers["Authorization"] == "Bearer fixture-a.test"
        if request.url.path == "/v1/tools/search":
            assert json.loads(request.content) == {"query": "fixture query"}
            if len(sends) == 1:
                return httpx.Response(503, json={"results": [{"url": "https://failed.test/page"}]})
            return httpx.Response(
                200, json={"results": [{"url": _DEEPSEEK_PAGE, "summary": "Accepted summary"}]}
            )
        assert request.url.path == "/v1/tools/fetch"
        assert json.loads(request.content) == {"url": _DEEPSEEK_PAGE}
        return httpx.Response(200, json={"content": "# Fetched body"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        search, fetch = _deepseek_pool(http, {"a.test": capacity}, {"a.test": rate})
        assert await search.search("fixture query") == [
            KeywordSearchHit(_DEEPSEEK_PAGE, snippet="Accepted summary")
        ]
        assert capacity.in_use == 0
        assert rate.next_available_in_seconds() == 0
        first = await fetch.try_reserve_fetch()
        assert first is not None
        assert capacity.in_use == 1
        result = await fetch.fetch_reserved(
            normalize_url(_DEEPSEEK_PAGE), first, SelectionBudget(1)
        )
        assert result == URLFetchCandidate(raw_content="# Fetched body", content="# Fetched body")
        assert sends == [
            ("a.test", "/v1/tools/search"),
            ("a.test", "/v1/tools/search"),
            ("a.test", "/v1/tools/fetch"),
        ]
        assert capacity.in_use == 0
        assert capacity.max_observed_in_use == 1
        # Three sends consume three permits; selection does not double-charge either stage.
        assert rate.next_available_in_seconds() == 0
        await rate.permit(timeout_seconds=0)
        assert rate.next_available_in_seconds() == 60
        assert await fetch.try_reserve_fetch() is None
        assert capacity.in_use == 0


def _langsearch_pages(*items: object) -> dict[str, object]:
    return {"code": 200, "data": {"webPages": {"value": items}}}


@pytest.mark.parametrize(
    "first_status, first_payload, expected_hosts, expected_hits",
    [
        pytest.param(200, _langsearch_pages(), ["a.test"], [], id="empty"),
        pytest.param(
            200,
            _langsearch_pages({}, {"url": "https://first.test/page", "name": "First"}),
            ["a.test"],
            [KeywordSearchHit("https://first.test/page", title="First")],
            id="mixed",
        ),
        pytest.param(200, _langsearch_pages({}, None), ["a.test"], [], id="all-rejected"),
        pytest.param(
            503,
            {},
            ["a.test", "a.test", "b.test"],
            [KeywordSearchHit("https://second.test/page")],
            id="http-retry-exhausted",
        ),
        pytest.param(
            200,
            {"code": 401},
            ["a.test", "b.test"],
            [KeywordSearchHit("https://second.test/page")],
            id="failed-business-envelope",
        ),
    ],
)
async def test_langsearch_pool_falls_back_only_after_member_failure(
    first_status: int,
    first_payload: dict[str, object],
    expected_hosts: list[str],
    expected_hits: list[KeywordSearchHit],
) -> None:
    hosts: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if request.url.host == "a.test":
            return httpx.Response(first_status, json=first_payload)
        assert request.url.host == "b.test"
        return httpx.Response(200, json=_langsearch_pages({"url": "https://second.test/page"}))

    retry = RetryPolicy(2, 0.01, 0.02, 1.0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        members: list[CredentialMember[NativeAdapters]] = [
            CredentialMember(
                NativeAdapters(
                    {
                        ("web_search", "web"): LangSearchAdapter(
                            name="langsearch",
                            api_url=f"https://{host}",
                            secret=SecretValue("fixture"),
                            http_executor=HttpExecutor(http, retry, provider_name="langsearch"),
                        )
                    }
                )
            )
            for host in ("a.test", "b.test")
        ]
        pool = CredentialPool[NativeAdapters]("web", "langsearch", members, strategy="fill_first")
        provider = PooledWebProvider(
            pool, key=InstanceKey("langsearch", "web_search"), adapter_key=("web_search", "web")
        )
        assert await provider.search("fixture query") == expected_hits
    assert hosts == expected_hosts


@pytest.mark.parametrize(
    "case, expected_hosts, count",
    [
        ("empty", ["first.test"], 0),
        ("partial", ["first.test"], 1),
        ("rejected", ["first.test"], 0),
        ("http", ["first.test", "second.test"], 1),
        ("business", ["first.test", "second.test"], 1),
        ("retry", ["first.test", "first.test"], 1),
    ],
)
async def test_valyu_member_fallback_and_physical_retry(
    case: str, expected_hosts: list[str], count: int
) -> None:
    from agent_search_gateway.credentials.rate_limit import ResolvedRateWindow
    from agent_search_gateway.providers.native.valyu.search import ValyuSearch

    async def unexpected_rate_wait(delay: float) -> None:
        pytest.fail(f"unexpected rate-gate wait of {delay} seconds")

    hosts: list[str] = []
    policy = ResolvedRatePolicy((ResolvedRateWindow(2, 600),))
    gates = [RateGate(policy, monotonic=lambda: 0.0, sleep=unexpected_rate_wait) for _ in range(2)]
    valid = {"url": "https://article.test", "title": "Article"}

    def respond(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if request.url.host == "first.test":
            if case == "http":
                return httpx.Response(401)
            if case == "business":
                return httpx.Response(200, json={"success": False})
            if case == "retry" and len(hosts) == 1:
                return httpx.Response(429)
            if case in {"empty", "partial", "rejected"}:
                rows = {"empty": [], "partial": [None, valid], "rejected": [None, {}]}[case]
                return httpx.Response(206, json={"success": True, "results": rows})
        return httpx.Response(200, json={"success": True, "results": [valid]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        members: list[CredentialMember[NativeAdapters]] = []
        for host, gate in zip(("first.test", "second.test"), gates, strict=True):
            executor = HttpExecutor(
                client, RetryPolicy(2, 0.01, 0.02, 1.0), provider_name="valyu", rate_gate=gate
            )
            adapter = ValyuSearch(
                name="valyu",
                api_url=f"https://{host}",
                secret=SecretValue("fixture"),
                http_executor=executor,
            )
            members.append(
                CredentialMember(NativeAdapters({("search", "web"): adapter}), rate=gate)
            )
        pool = CredentialPool("web", "valyu", members, strategy="fill_first")
        provider = PooledWebProvider(
            pool, key=InstanceKey("valyu", "search"), adapter_key=("search", "web")
        )
        hits = await provider.search("topic")
        assert hits == [KeywordSearchHit(valid["url"], title="Article")] * count
        assert hosts == expected_hosts
        if case == "retry":
            assert gates[0].next_available_in_seconds() == 600
            assert gates[1].next_available_in_seconds() == 0


def _physical_client(
    http: httpx.AsyncClient,
    host: str,
    *,
    alias: str = "logical",
    attempts: int = 1,
    request_body_bytes: int = 512,
    rate_gate: RateGate | None = None,
) -> OpenAIChatCompletionsClient:
    policy = RetryPolicy(attempts, 0.01, 0.02, 1.0)
    return OpenAIChatCompletionsClient(
        name=alias,
        api_url=f"https://{host}.example.test",
        secret=SecretValue(f"fixture-{host}"),
        executor=HttpExecutor(http, policy, provider_name=alias, rate_gate=rate_gate),
        retry_policy=policy,
        request_body_bytes=request_body_bytes,
    )


def _alias_client(
    http: httpx.AsyncClient,
    alias: str,
    *,
    capacity: CapacityGate | None = None,
    rate: RateGate | None = None,
    request_body_bytes: int = 512,
    timeout: float = 1,
) -> PooledLLMClient:
    adapter = _physical_client(
        http, alias.lower(), alias=alias, rate_gate=rate, request_body_bytes=request_body_bytes
    )
    credentials = CredentialPool[PreparedLLMClient](
        "llm",
        alias,
        [CredentialMember(adapter, capacity, rate)],
        request_timeout_seconds=timeout,
        error_code=ErrorCode.LLM_STAGE_FAILED,
    )
    return PooledLLMClient(credentials, adapter.prepare_request)


def _window(permits: int) -> RateGate:
    return RateGate(ResolvedRatePolicy((ResolvedRateWindow(permits, 60),)), monotonic=lambda: 0.0)


class _HeldCompletion:
    def __init__(self, model: str) -> None:
        self.model = model
        self.hold = ControlledProvider()
        self.sent: list[tuple[str, str]] = []

    async def respond(self, request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        self.sent.append((request.url.host, model))
        if model == self.model:
            await self.hold.run(model)
        return _completion(model)


async def _fetch_text(
    router: ProcessingScheduler[InstanceKey], stage: FetchLLMStage = "content_clean"
) -> str:
    return await router.run_stage(stage, (), execute_text, str.strip, input_chars=0)


async def test_fetch_pool_skips_alias_occupied_by_search_using_real_gate() -> None:
    gate, rate_a, rate_b = CapacityGate(1), _window(2), _window(1)
    upstream = _HeldCompletion("search")

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream.respond)) as http:
        primary = _alias_client(http, "A", capacity=gate, rate=rate_a)
        clients = {"A": primary, "B": _alias_client(http, "B", rate=rate_b)}
        router = ProcessingScheduler(
            stage_pools={
                "content_clean": processing_pool(clients, ("clean", LLMInvocation("A", "clean")))
            },
            public_pool=processing_pool(clients, ("backup", LLMInvocation("B", "backup"))),
            request_timeout_seconds=1,
        )
        async with asyncio.timeout(2), asyncio.TaskGroup() as group:
            search = group.create_task(primary.complete_text(LLMInvocation("A", "search"), ()))
            await upstream.hold.entered.wait()
            try:
                assert await _fetch_text(router) == "backup"
                assert gate.in_use == 1
                assert rate_a.next_available_in_seconds() == 0
                assert rate_b.next_available_in_seconds() == 60
            finally:
                upstream.hold.release.set()
            assert await search == "search"
            assert await _fetch_text(router) == "clean"
        assert gate.in_use == 0
        assert rate_a.next_available_in_seconds() == 60
    assert upstream.sent == [
        ("a.example.test", "search"),
        ("b.example.test", "backup"),
        ("a.example.test", "clean"),
    ]


async def test_fetch_holds_shared_alias_while_search_keeps_its_own_selection() -> None:
    gate = CapacityGate(1)
    upstream = _HeldCompletion("stage-a")

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream.respond)) as http:
        primary = _alias_client(http, "A", capacity=gate, timeout=0)
        clients = {"A": primary, "B": _alias_client(http, "B")}
        router = ProcessingScheduler(
            stage_pools={},
            public_pool=processing_pool(
                clients,
                ("stage-a", LLMInvocation("A", "stage-a")),
                ("stage-b", LLMInvocation("B", "stage-b")),
            ),
            request_timeout_seconds=1,
        )
        async with asyncio.timeout(2), asyncio.TaskGroup() as group:
            fetch = group.create_task(_fetch_text(router))
            await upstream.hold.entered.wait()
            try:
                with pytest.raises(ExecutionFailure) as caught:
                    await primary.complete_text(LLMInvocation("A", "search"), ())
                assert (caught.value.code, caught.value.reason) == (
                    ErrorCode.LLM_STAGE_FAILED,
                    "rate_limit_wait_timeout",
                )
                assert upstream.sent == [("a.example.test", "stage-a")]
            finally:
                upstream.hold.release.set()
            assert await fetch == "stage-a"
            assert await primary.complete_text(LLMInvocation("A", "search"), ()) == "search"
            assert await _fetch_text(router, "focus_summary") == "stage-b"
    assert upstream.sent == [
        ("a.example.test", "stage-a"),
        ("a.example.test", "search"),
        ("b.example.test", "stage-b"),
    ]


@pytest.mark.parametrize("limited", [True, False], ids=["shared-cap", "unlimited"])
async def test_models_across_stage_and_public_use_same_alias_capacity(limited: bool) -> None:
    upstream = _HeldCompletion("stage-model")

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream.respond)) as http:
        primary = _alias_client(http, "A", capacity=CapacityGate(1) if limited else None)
        clients = {"A": primary, "B": _alias_client(http, "B")}
        router = ProcessingScheduler(
            stage_pools={
                "content_clean": processing_pool(
                    clients, ("stage-model", LLMInvocation("A", "stage-model"))
                )
            },
            public_pool=processing_pool(
                clients,
                ("public", LLMInvocation("A", "public-model")),
                ("backup", LLMInvocation("B", "backup")),
                strategy="fill_first",
            ),
            request_timeout_seconds=1,
        )
        async with asyncio.timeout(2), asyncio.TaskGroup() as group:
            clean = group.create_task(_fetch_text(router))
            await upstream.hold.entered.wait()
            try:
                assert await _fetch_text(router, "focus_summary") == (
                    "backup" if limited else "public-model"
                )
                assert not clean.done()
            finally:
                upstream.hold.release.set()
            assert await clean == "stage-model"
            assert await _fetch_text(router, "focus_summary") == "public-model"
    assert upstream.sent == [
        ("a.example.test", "stage-model"),
        ("b.example.test", "backup") if limited else ("a.example.test", "public-model"),
        ("a.example.test", "public-model"),
    ]


@pytest.mark.parametrize("backup_cap", [640, 4096], ids=["truncated", "full"])
async def test_fallback_prepares_original_focus_messages_for_each_invocation(
    backup_cap: int,
) -> None:
    body, focus = "資料🌍" * 100, "哪些地区？"
    messages = focus_summary_messages(body, focus)
    primary = LLMInvocation("A", "primary-" * 10, {"vendor_padding": "x" * 72})
    backup = LLMInvocation("B", "b", {"temperature": 0.2})
    sent: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return (
            httpx.Response(404) if request.url.host == "a.example.test" else _completion("summary")
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        clients = {
            "A": _alias_client(http, "A", request_body_bytes=512),
            "B": _alias_client(http, "B", request_body_bytes=backup_cap),
        }
        router = ProcessingScheduler(
            public_pool=processing_pool(clients, ("backup", backup)),
            stage_pools={"focus_summary": processing_pool(clients, ("primary", primary))},
            request_timeout_seconds=1,
        )
        assert (
            await router.run_stage(
                "focus_summary",
                messages,
                execute_text,
                str.strip,
                input_chars=len(body),
                focus_chars=len(focus),
            )
            == "summary"
        )
    a, b = sent
    assert (a.url.host, b.url.host) == ("a.example.test", "b.example.test")
    assert len(a.content) <= 512 and len(b.content) <= backup_cap
    contents = []
    for request, invocation in ((a, primary), (b, backup)):
        payload = json.loads(request.content.decode("utf-8"))
        system, user = payload.pop("messages")
        assert payload == {"model": invocation.model, **invocation.extra_body}
        assert system == messages[0]
        assert user["role"] == "user"
        prefix = f"Focus: {focus}\n\nPage content:\n"
        assert user["content"].startswith(prefix)
        contents.append(user["content"].removeprefix(prefix))
    short, long = contents
    assert TRUNCATION_MARKER in short
    assert len(short.encode()) < len(long.encode())
    if backup_cap == 640:
        head, tail = long.split(TRUNCATION_MARKER)
        assert head and tail and body.startswith(head) and body.endswith(tail)
    else:
        assert long == body


async def test_native_fetch_preflight_releases_lease_without_permit_or_fallback() -> None:
    primary_gate, backup_gate = CapacityGate(1), CapacityGate(1)
    rate = _window(1)
    marker = "private-option-fixture"
    invalid = LLMInvocation("A", "primary", {"store": marker})

    def unexpected_send(_: httpx.Request) -> httpx.Response:
        pytest.fail("preflight sent a request")

    async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected_send)) as http:
        policy = RetryPolicy(2, 0, 0, 1)
        adapter = OpenAIResponsesClient(
            name="A",
            api_url="https://a.example.test",
            secret=SecretValue("fixture"),
            executor=HttpExecutor(http, policy, provider_name="A", rate_gate=rate),
            retry_policy=policy,
        )
        primary = CredentialPool[PreparedLLMClient](
            "llm", "A", [CredentialMember(adapter, primary_gate, rate)]
        )
        client = PooledLLMClient(primary, adapter.prepare_request)
        logger, stream = structured_test_logger("tests.native-preflight")
        clients = {"A": client, "B": _alias_client(http, "B", capacity=backup_gate)}
        router = ProcessingScheduler(
            stage_pools={"content_clean": processing_pool(clients, ("invalid", invalid))},
            public_pool=processing_pool(clients, ("backup", LLMInvocation("B", "backup"))),
            request_timeout_seconds=1,
            logger=logger,
        )
        with pytest.raises(ExecutionFailure) as caught:
            await router.run_stage(
                "content_clean",
                [{"role": "user", "content": "q"}],
                execute_text,
                str.strip,
                input_chars=1,
            )
        assert caught.value.code is ErrorCode.LLM_STAGE_FAILED
        assert "store" in caught.value.message
        assert marker not in caught.value.message and marker not in stream.getvalue()
        assert primary_gate.max_observed_in_use == 1 and primary_gate.in_use == 0
        assert backup_gate.max_observed_in_use == 0 and rate.next_available_in_seconds() == 0
        reservation = await client.try_reserve()
        assert reservation is not None
        await reservation.release()


async def test_unsent_fetch_does_not_spend_a_real_permit() -> None:
    gate, rate = CapacityGate(1), _window(1)

    def unexpected_send(request: httpx.Request) -> httpx.Response:
        pytest.fail(f"Unexpected request to {request.url.host}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected_send)) as http:
        client = _alias_client(http, "A", capacity=gate, rate=rate)
        clients = {"A": client}
        router = ProcessingScheduler(
            public_pool=processing_pool(
                clients, ("oversize", LLMInvocation("A", "oversize" * 100))
            ),
            stage_pools={},
            request_timeout_seconds=0,
        )
        async with gate.lease():
            with pytest.raises(ExecutionFailure) as blocked:
                await _fetch_text(router)
            assert blocked.value.reason == "rate_limit_wait_timeout"
            assert rate.next_available_in_seconds() == 0
        with pytest.raises(ExecutionFailure, match="input_budget_unfit"):
            await _fetch_text(router)
        assert gate.in_use == 0 and rate.next_available_in_seconds() == 0


async def test_cancelling_fetch_after_send_releases_capacity_and_preserves_rate_charge() -> None:
    gate, rate = CapacityGate(1), _window(1)
    upstream = _HeldCompletion("clean")

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream.respond)) as http:
        clients = {
            "A": _alias_client(http, "A", capacity=gate, rate=rate),
            "B": _alias_client(http, "B"),
        }
        router = ProcessingScheduler(
            public_pool=processing_pool(clients, ("backup", LLMInvocation("B", "backup"))),
            stage_pools={
                "content_clean": processing_pool(clients, ("clean", LLMInvocation("A", "clean")))
            },
            request_timeout_seconds=1,
        )
        async with asyncio.timeout(2), asyncio.TaskGroup() as group:
            fetch = group.create_task(_fetch_text(router))
            await upstream.hold.entered.wait()
            assert gate.in_use == 1 and rate.next_available_in_seconds() == 60
            fetch.cancel()
            with pytest.raises(asyncio.CancelledError):
                await fetch
        assert gate.in_use == 0 and rate.next_available_in_seconds() == 60
        assert upstream.sent == [("a.example.test", "clean")]
        assert await _fetch_text(router) == "backup"
    assert upstream.sent == [("a.example.test", "clean"), ("b.example.test", "backup")]


def _decision_router(
    http: httpx.AsyncClient,
    gates: Mapping[str, CapacityGate],
    rates: Mapping[str, RateGate] | None = None,
) -> ProcessingScheduler[InstanceKey]:
    clients = {}
    rates = rates or {}
    for alias, hosts in (("A", ("a1", "a2")), ("B", ("b1",))):
        physical = [
            _physical_client(http, host, alias=alias, attempts=2, rate_gate=rates.get(host))
            for host in hosts
        ]
        pool = CredentialPool[PreparedLLMClient](
            "llm",
            alias,
            [
                CredentialMember(c, gates[h], rates.get(h))
                for c, h in zip(physical, hosts, strict=True)
            ],
            strategy="fill_first",
        )
        clients[alias] = PooledLLMClient(pool, physical[0].prepare_request)
    stage_pool = processing_pool(clients, ("primary", LLMInvocation("A", "primary")))
    return ProcessingScheduler(
        public_pool=processing_pool(clients, ("backup", LLMInvocation("B", "backup"))),
        stage_pools={"judge": stage_pool, "safety": stage_pool},
        request_timeout_seconds=1,
    )


async def _execute_json(
    client: ReservableLLMClient,
    invocation: LLMInvocation,
    messages: Sequence[ChatMessage],
    prepared: PreparedInput,
    first: CredentialReservation[PreparedLLMClient],
    budget: SelectionBudget,
) -> Mapping[str, object]:
    return await client.complete_json_reserved(
        invocation, messages, prepared, first=first, budget=budget
    )


def _completion(content: str) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


@pytest.mark.parametrize(
    "failure, failures, expected",
    [
        (429, 1, ["a1", "a1"]),
        ("transport_timeout", 1, ["a1", "a1"]),
        (503, 1, ["a1", "a1"]),
        (503, 2, ["a1", "a1", "a2"]),
        (503, 4, ["a1", "a1", "a2", "a2", "b1"]),
        (404, 2, ["a1", "a2", "b1"]),
        ("envelope", 4, ["a1", "a1", "a2", "a2", "b1"]),
        ("empty_content", 4, ["a1", "a1", "a2", "a2", "b1"]),
        ("json_decode", 4, ["a1", "a1", "a2", "a2", "b1"]),
        ("non_object", 4, ["a1", "a1", "a2", "a2", "b1"]),
    ],
)
async def test_decision_finishes_physical_retries_before_switching_candidate(
    failure: int | str, failures: int, expected: list[str]
) -> None:
    calls = []
    gates = {h: CapacityGate(1) for h in ("a1", "a2", "b1")}

    def respond(request: httpx.Request) -> httpx.Response:
        host = request.url.host.split(".")[0]
        calls.append(host)
        assert request.headers["Authorization"] == f"Bearer fixture-{host}"
        assert json.loads(request.content)["model"] == ("backup" if host == "b1" else "primary")
        assert gates[host].in_use == 1
        if len(calls) > failures:
            return _completion('{"ok":true}')
        if isinstance(failure, int):
            return httpx.Response(failure)
        if failure == "transport_timeout":
            raise httpx.ReadTimeout("upstream timeout", request=request)
        if failure == "empty_content":
            return _completion("   ")
        if failure == "envelope":
            return httpx.Response(200, json={"choices": []})
        return _completion("[" if failure == "json_decode" else "[]")

    # Each credential has exactly enough permits for its expected physical sends.
    rates = {host: _window(max(1, expected.count(host))) for host in gates}
    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http,
        asyncio.timeout(2),
    ):
        router = _decision_router(http, gates, rates)
        decision = await router.run_stage(
            "judge", (), _execute_json, LLMStages._parse_decision, input_chars=0
        )
        assert decision.ok
    assert calls == expected
    for host, gate in rates.items():
        assert gate.next_available_in_seconds() == (60 if host in expected else 0)


async def test_newly_available_backup_does_not_preempt_active_credential_pool() -> None:
    gates = {host: CapacityGate(1) for host in ("a1", "a2", "b1")}
    entered, finish = asyncio.Event(), asyncio.Event()
    sends = []

    async def respond(request: httpx.Request) -> httpx.Response:
        host = request.url.host.split(".")[0]
        sends.append(host)
        if host == "a1":
            entered.set()
            await finish.wait()
            return httpx.Response(503)
        return _completion('{"ok":true}')

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        router = _decision_router(http, gates)
        async with asyncio.timeout(2), gates["b1"].lease() as backup, asyncio.TaskGroup() as group:
            fetch = group.create_task(
                router.run_stage(
                    "judge", (), _execute_json, LLMStages._parse_decision, input_chars=0
                )
            )
            await entered.wait()
            try:
                await backup.release()
                assert gates["a1"].in_use == 1 and gates["b1"].in_use == 0
            finally:
                finish.set()
            assert (await fetch).ok
    assert sends == ["a1", "a1", "a2"]
    assert all(gate.in_use == 0 for gate in gates.values())


@pytest.mark.parametrize("stage", ["judge", "safety"])
@pytest.mark.parametrize(
    "primary, accepted",
    [
        ({}, None),
        ({"ok": "true"}, None),
        ({"ok": 1}, None),
        ({"ok": None}, None),
        ({"ok": False, "reason": 1}, None),
        ({"ok": True}, StageDecision(True, "")),
        ({"ok": False, "reason": "  denied  "}, StageDecision(False, "denied")),
    ],
)
async def test_decision_schema_validated_once_after_credential_release(
    stage: FetchLLMStage, primary: dict[str, object], accepted: StageDecision | None
) -> None:
    calls = []
    gates = {h: CapacityGate(1) for h in ("a1", "a2", "b1")}

    def respond(request: httpx.Request) -> httpx.Response:
        host = request.url.host.split(".")[0]
        calls.append(host)
        assert len(calls) <= 2
        payload = {"ok": True, "reason": "backup"} if host == "b1" else primary
        return _completion(json.dumps(payload))

    def validate(payload: Mapping[str, object]) -> StageDecision:
        assert all(gate.in_use == 0 for gate in gates.values())
        return LLMStages._parse_decision(payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        router = _decision_router(http, gates)
        result = await router.run_stage(stage, (), _execute_json, validate, input_chars=0)
    assert result == (accepted if accepted is not None else StageDecision(True, "backup"))
    assert calls == (["a1"] if accepted is not None else ["a1", "b1"])


_INVALID_LLM_INVOCATIONS = [
    (LLMInvocation("other", "model"), "does not match"),
    (LLMInvocation("logical", "model", {"messages": []}), "cannot override"),
    (LLMInvocation("logical", "m" * 1024), "input_budget_unfit"),
]


@pytest.mark.parametrize("invalid, reason", _INVALID_LLM_INVOCATIONS)
async def test_reserved_llm_preflight_failure_leaves_permit_and_lease_available(
    invalid: LLMInvocation, reason: str
) -> None:
    gate = CapacityGate(1)
    rate = RateGate(ResolvedRatePolicy((), 60.0), monotonic=lambda: 0.0)

    def unexpected_send(request: httpx.Request) -> httpx.Response:
        pytest.fail(f"Unexpected request to {request.url.host}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected_send)) as http:
        client = _physical_client(http, "a", rate_gate=rate)
        pool = CredentialPool[PreparedLLMClient](
            "llm", "logical", [CredentialMember(client, gate, rate)]
        )
        provider = PooledLLMClient(pool, client.prepare_request)
        first = await provider.try_reserve()
        assert first is not None and gate.in_use == 1
        try:
            with pytest.raises(ExecutionFailure, match=reason) as caught:
                provider.prepare_request(invalid, [{"role": "user", "content": "short"}])
            assert caught.value.code is ErrorCode.LLM_STAGE_FAILED
            assert rate.next_available_in_seconds() == 0
        finally:
            await first.release()
        assert gate.in_use == 0
        next_reservation = await provider.try_reserve()
        assert next_reservation is not None
        await next_reservation.release()


@pytest.mark.parametrize("operation", ["complete_text", "complete_json"])
@pytest.mark.parametrize("invalid, reason", _INVALID_LLM_INVOCATIONS)
async def test_llm_prepare_failure_never_selects_credential(
    invalid: LLMInvocation, reason: str, operation: str
) -> None:
    hosts = []
    gates = [CapacityGate(1), CapacityGate(1)]

    def respond(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        assert gates[0].in_use == 1
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok":true}'}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        clients = [_physical_client(http, host) for host in ("a", "b")]
        pool = CredentialPool[PreparedLLMClient](
            "llm",
            "logical",
            [CredentialMember(c, g) for c, g in zip(clients, gates, strict=True)],
            error_code=ErrorCode.LLM_STAGE_FAILED,
            request_timeout_seconds=1.0,
        )
        provider = PooledLLMClient(pool, clients[0].prepare_request)
        messages = [{"role": "user", "content": "short"}]
        complete = getattr(provider, operation)
        with pytest.raises(ExecutionFailure, match=reason) as caught:
            await complete(invalid, messages)
        assert caught.value.code is ErrorCode.LLM_STAGE_FAILED
        assert hosts == []
        assert [gate.max_observed_in_use for gate in gates] == [0, 0]
        async with asyncio.timeout(2):
            value = await complete(LLMInvocation("logical", "model"), messages)
        assert value == ('{"ok":true}' if operation == "complete_text" else {"ok": True})
        assert hosts == ["a.example.test"]
        assert gates[0].in_use == 0


@pytest.mark.parametrize(
    ("protocol", "endpoint", "client_type", "auth_header"),
    [
        ("openai", "chat_completions", OpenAIChatCompletionsClient, "authorization"),
        ("openai", "responses", OpenAIResponsesClient, "authorization"),
        ("anthropic", "messages", AnthropicMessagesClient, "x-api-key"),
        ("gemini", "interactions", GeminiInteractionsClient, "x-goog-api-key"),
    ],
)
async def test_private_llm_byte_budget_and_retry_body(
    protocol: str, endpoint: str, client_type: type[ProtocolLLMClient], auth_header: str
) -> None:
    marker = 'private-value中"\n'
    plain = LLMInvocation("main", "m", {"max_tokens": 64, "vendor": {"keep": 1}})

    def override(value: str) -> LLMInvocation:
        return prepare_llm_invocation(
            plain, protocol, endpoint, {"vendor": {"private-feature": value}}
        )

    def expected(user: str, *, private: bool = True) -> bytes:
        body: dict[str, object] = {"model": "m"}
        if endpoint in {"responses", "interactions"}:
            body.update(input=user, store=False)
        else:
            body["messages"] = [{"role": "user", "content": user}]
        vendor: dict[str, object] = {"keep": 1}
        if private:
            vendor["private-feature"] = marker
        body.update(max_tokens=64, vendor=vendor)
        return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()

    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.host == "a.test":
            status = 503 if len(requests) == 1 else 200
            error = {"code": "private-code", "message": marker}
            return httpx.Response(status, json={"error": error})
        if endpoint == "chat_completions":
            return _completion("ok")
        block = {"type": "text", "text": "ok"}
        if endpoint == "messages":
            return httpx.Response(
                200,
                json={
                    "type": "message",
                    "role": "assistant",
                    "stop_reason": "end_turn",
                    "content": [block],
                },
            )
        if endpoint == "interactions":
            step = {"type": "model_output", "content": [block]}
            return httpx.Response(200, json={"status": "completed", "steps": [step]})
        message = {
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": "ok"}],
        }
        return httpx.Response(200, json={"status": "completed", "output": [message]})

    policy = RetryPolicy(2, 0, 0, 1)
    logger, stream = structured_test_logger(f"tests.private.llm.{endpoint}")
    gates = [CapacityGate(1), CapacityGate(1)]
    limit = len(expected(TRUNCATION_MARKER))
    exact = "x" * len(TRUNCATION_MARKER)
    messages = (TruncatableMessage("", exact + "x"),)
    private = override(marker)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        clients = [
            client_type(
                name="main",
                api_url=f"https://{member}.test",
                secret=SecretValue(f"fixture-{member}"),
                executor=HttpExecutor(http, policy, provider_name="main", logger=logger),
                retry_policy=policy,
                request_body_bytes=limit,
                logger=logger,
            )
            for member in ("a", "b")
        ]
        pool = CredentialPool[PreparedLLMClient](
            "llm", "main", [CredentialMember(c, g) for c, g in zip(clients, gates, strict=True)]
        )
        provider = PooledLLMClient(pool, clients[0].prepare_request)
        plain_input = provider.prepare_request(plain, messages)
        assert plain_input.content == expected(exact + "x", private=False)
        assert not plain_input.input_truncated
        exact_input = provider.prepare_request(private, (TruncatableMessage("", exact),))
        assert exact_input.content == expected(exact)
        assert not exact_input.input_truncated
        fitted = provider.prepare_request(private, messages)
        assert fitted.original_bytes == limit + 1
        assert fitted.content == expected(TRUNCATION_MARKER)
        assert fitted.input_truncated and fitted.preview_body is None
        with pytest.raises(ExecutionFailure) as caught:
            await provider.complete_text(override(marker + "x"), messages)
        assert caught.value.code is ErrorCode.LLM_STAGE_FAILED
        assert caught.value.reason == "input_budget_unfit"
        assert not requests and all(gate.max_observed_in_use == 0 for gate in gates)
        async with asyncio.timeout(2):
            assert await provider.complete_text(private, messages) == "ok"

    for request, member in zip(requests, "aaab", strict=True):
        assert request.content == fitted.content
        assert request.url.host == f"{member}.test"
        prefix = "Bearer " if auth_header == "authorization" else ""
        assert request.headers[auth_header] == f"{prefix}fixture-{member}"
    assert all(gate.in_use == 0 for gate in gates)
    logged = stream.getvalue()
    assert "private-" not in logged
    assert logged.count("request_body_preview=null") == 4
    assert logged.count("response_body_preview=null") == 4
    assert logged.count("event=http_retrying") == logged.count("event=provider_retrying") == 1


async def test_runtime_llm_options_do_not_reach_shared_fetch_stages(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    processing = ("judge", "content_clean", "safety", "focus_summary")

    def instance(model: str) -> dict[str, object]:
        return {
            "name": model,
            "interface": "web" if model == "search" else "processing",
            "enabled": True,
            "model": model,
            "extra_body": {"vendor": {"default": model}},
        }

    raw = {
        "providers": {
            "main": {
                "type": "llm",
                "protocol": "openai",
                "api_endpoint": "chat_completions",
                "instances": [instance(name) for name in ("search", *processing)],
                "credentials": [{"api_url": "https://llm.test", "api_key_env": "FIXTURE"}],
            },
            "last": {
                "type": "llm",
                "protocol": "anthropic",
                "api_endpoint": "messages",
                "instances": [
                    {
                        "enabled": True,
                        "name": "other",
                        "interface": "web",
                        "model": "alt",
                        "extra_body": {"max_tokens": 64},
                    }
                ],
                "credentials": [{"api_url": "https://last.test", "api_key_env": "FIXTURE"}],
            },
        },
        "fetch_llm": {
            stage: {"providers": [{"provider": "main", "instance": stage}]} for stage in processing
        },
        "retry": {"max_attempts": 1},
    }
    config = resolve_config(raw, builtin_definitions(), {"FIXTURE": "test"})
    entered = {name: asyncio.Event() for name in ("first", "second")}
    release = {name: asyncio.Event() for name in ("first", "second")}
    calls: list[tuple[str, object]] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        model, vendor = payload["model"], payload["vendor"]
        calls.append((model, vendor))
        if model == "search":
            name = vendor.get("name")
            if name is not None:
                entered[name].set()
                await release[name].wait()
            return _completion("## Result\nURL: https://example.com/web\nAbstract: text")
        return _completion('{"ok": true}' if model in {"judge", "safety"} else model)

    runtime = await Runtime.build(
        config,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    search = runtime.search_orchestrator.search
    stages = runtime.fetch_orchestrator._stages
    try:
        with (
            caplog.at_level(logging.DEBUG, logger="agent_search_gateway.credentials.pool"),
            pytest.raises(InputFailure) as rejected,
        ):
            await search(
                SearchRequest(
                    question="prompt",
                    providers={
                        "main": (SearchEntry(extra_body={"temperature": 0.5}, instance="search"),),
                        "last": (
                            SearchEntry(extra_body={"system": "forbidden"}, instance="other"),
                        ),
                    },
                ),
                request_id="00000000",
            )
        assert rejected.value.code is ErrorCode.BAD_REQUEST
        assert not calls
        assert not any(
            vars(record).get("gateway_event") == "credential_selected" for record in caplog.records
        )

        async with asyncio.timeout(3), asyncio.TaskGroup() as group:
            tasks = {}
            for name, request_id in (("first", "11111111"), ("second", "22222222")):
                tasks[name] = group.create_task(
                    search(
                        SearchRequest(
                            question="prompt",
                            providers={
                                "main": (
                                    SearchEntry(
                                        instance="search",
                                        extra_body={"vendor": {"name": name}},
                                    ),
                                ),
                            },
                        ),
                        request_id=request_id,
                    )
                )
                await entered[name].wait()
            try:
                assert (await stages.judge("candidate")).ok
                assert await stages.content_clean("candidate") == "content_clean"
                assert (await stages.safety("clean")).ok
                assert await stages.focus_summary("clean", "question") == "focus_summary"
                release["second"].set()
                await tasks["second"]
                assert not tasks["first"].done()
            finally:
                for event in release.values():
                    event.set()
        await search(
            SearchRequest(question="plain", providers={"main": (SearchEntry(instance="search"),)}),
            request_id="33333333",
        )
    finally:
        await runtime.aclose()

    assert calls == [
        ("search", {"default": "search", "name": "first"}),
        ("search", {"default": "search", "name": "second"}),
        ("judge", {"default": "judge"}),
        ("content_clean", {"default": "content_clean"}),
        ("safety", {"default": "safety"}),
        ("focus_summary", {"default": "focus_summary"}),
        ("search", {"default": "search"}),
    ]


async def test_all_llm_stages_share_alias_pool_and_keep_model_selection() -> None:
    calls = []
    search_started, finish_search = asyncio.Event(), asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        calls.append((model, request.url.host))
        if model == "search":
            search_started.set()
            await finish_search.wait()
        content = '{"ok": true}' if model in {"judge", "safety"} else model
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    def invocation(model: str) -> LLMInvocation:
        return LLMInvocation("logical", model)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        clients = [_physical_client(http, host, request_body_bytes=65536) for host in ("a", "b")]
        pool = CredentialPool[PreparedLLMClient](
            "llm",
            "logical",
            [CredentialMember(c, CapacityGate(1)) for c in clients],
            strategy="fill_first",
            error_code=ErrorCode.LLM_STAGE_FAILED,
            request_timeout_seconds=1,
        )
        provider = PooledLLMClient(pool, clients[0].prepare_request)
        stages = make_llm_stages(
            {"logical": provider},
            judge=invocation("judge"),
            safety=invocation("safety"),
            content_clean=invocation("clean"),
            focus_summary=invocation("focus"),
        )
        async with asyncio.timeout(2), asyncio.TaskGroup() as group:
            search = group.create_task(
                llm_search_markdown(
                    provider,
                    invocation("search"),
                    "query",
                    "web",
                    logger=logging.getLogger(__name__),
                    monotonic=monotonic,
                )
            )
            await search_started.wait()
            try:
                assert (await stages.judge("candidate")).ok
                assert await stages.content_clean("candidate") == "clean"
                assert (await stages.safety("clean")).ok
                assert await stages.focus_summary("clean", "question") == "focus"
            finally:
                finish_search.set()
        assert search.result() == "search"
    assert calls == [
        ("search", "a.example.test"),
        ("judge", "b.example.test"),
        ("clean", "b.example.test"),
        ("safety", "b.example.test"),
        ("focus", "b.example.test"),
    ]


def _search_view(
    clients: Mapping[str, PooledLLMClient],
    models: Mapping[str, Mapping[str, str]],
    *,
    endpoint: str = "chat_completions",
    defaults: dict[str, object] | None = None,
) -> dict[InstanceKey, BoundInstance]:
    providers = {
        name: {
            "type": "llm",
            "protocol": "openai",
            "api_endpoint": endpoint,
            "instances": [
                {
                    "name": instance,
                    "interface": "web",
                    "model": model,
                    "enabled": True,
                    "extra_body": defaults or {},
                }
                for instance, model in entries.items()
            ],
        }
        for name, entries in models.items()
    }
    return {
        item.key: BoundInstance(item, clients[provider.name], "openai", endpoint)
        for provider in declare({"providers": providers})
        for item in provider.instances
    }


async def test_search_model_and_messages_isolated_across_member_fallback() -> None:
    defaults: dict[str, object] = {"vendor": {"keep": [1], "replace": [2]}}
    entry = SearchEntry("alternate", {"vendor": {"replace": [3], "nullable": None}})
    messages = [{"role": "user", "content": "original"}]
    prepared = PreparedInput(b"{}", 2, False)
    prepare = Mock(return_value=prepared)
    seen: list[tuple[LLMInvocation, Sequence[ChatMessage]]] = []

    async def complete(
        actual: LLMInvocation, turn: Sequence[ChatMessage], body: PreparedInput
    ) -> str:
        assert body is prepared
        seen.append(deepcopy((actual, turn)))
        if len(seen) == 1:
            vendor = actual.extra_body["vendor"]
            assert isinstance(vendor, dict) and isinstance(turn[0], dict)
            vendor["keep"].append(9)
            vendor["replace"].append(9)
            turn[0]["content"] = "changed"
            raise ExecutionFailure(ErrorCode.LLM_STAGE_FAILED, "unavailable")
        return "success"

    members = [create_autospec(PreparedLLMClient, instance=True) for _ in range(2)]
    for member in members:
        member.complete_text_prepared.side_effect = complete
    pool = CredentialPool[PreparedLLMClient](
        "llm", "main", [CredentialMember(member) for member in members]
    )
    client = PooledLLMClient(pool, prepare)
    view = _search_view(
        {"main": client},
        {"main": {"alternate": "new", "original": "configured"}},
        endpoint="responses",
        defaults=defaults,
    )
    request = SearchRequest(question="q", providers={"main": (entry, SearchEntry("original"))})
    first, second = prepare_plan(request, view).require_calls()
    assert isinstance(first, LLMCall) and isinstance(second, LLMCall)
    assert first.key == InstanceKey("main", "alternate")
    assert second.key == InstanceKey("main", "original")
    call, sibling = first.invocation, second.invocation
    assert await first.client.complete_text(call, messages) == "success"
    prepare.assert_called_once_with(call, messages)
    assert len(seen) == 2
    for invocation, turn in [*seen, (call, messages)]:
        assert (
            invocation.model == "new" and invocation.search_prepared and invocation.options_supplied
        )
        assert invocation.extra_body == {"vendor": {"keep": [1], "replace": [3], "nullable": None}}
        assert turn == [{"role": "user", "content": "original"}]
    assert entry.extra_body == {"vendor": {"replace": [3], "nullable": None}}
    assert sibling.model == "configured"
    assert call.private and sibling.private
    assert not sibling.options_supplied
    assert defaults == sibling.extra_body == {"vendor": {"keep": [1], "replace": [2]}}


@pytest.mark.parametrize("slots", [1, 2])
async def test_collector_shares_alias_capacity_without_blocking_other_aliases(
    slots: int,
) -> None:
    gate = CapacityGate(slots)
    first, second, other = ControlledProvider(), ControlledProvider(), ControlledProvider()
    holds = {"first": first, "second": second, "other": other}

    async def respond(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        return await holds[model].run(
            _completion(f"## Result\nURL: https://{model}.test/\nAbstract: {model}")
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        clients = {
            "A": _alias_client(http, "A", capacity=gate, request_body_bytes=65536),
            "B": _alias_client(http, "B", request_body_bytes=65536),
        }
        view = _search_view(
            clients, {"A": {"first": "first", "second": "second"}, "B": {"other": "other"}}
        )
        collector = SearchExecutor(
            search_view=view,
            store=URLStore(),
            result_writer=Mock(spec=ResultWriter),
        )
        calls = prepare_plan(
            SearchRequest(
                question="q",
                providers={
                    "A": (
                        SearchEntry("first"),
                        SearchEntry("second"),
                    ),
                    "B": (SearchEntry("other"),),
                },
            ),
            view,
        ).require_calls()
        async with asyncio.timeout(3), asyncio.TaskGroup() as group:
            owner = group.create_task(collector._collect_calls(calls))
            await first.entered.wait()
            await other.entered.wait()
            other.release.set()
            if slots == 1:
                assert not second.entered.is_set()
                first.release.set()
            await second.entered.wait()
            assert gate.in_use == slots
            second.release.set()
            first.release.set()
    assert gate.max_observed_in_use == slots and gate.in_use == 0
    assert [hold.calls for hold in holds.values()] == [1, 1, 1]
    batches = owner.result()
    assert all(isinstance(batch, WebBatch) for batch in batches)
    assert [
        (batch.key, batch.ordinal, batch.hits[0].url)
        for batch in batches
        if isinstance(batch, WebBatch)
    ] == [
        (InstanceKey("A", "first"), 0, "https://first.test/"),
        (InstanceKey("A", "second"), 1, "https://second.test/"),
        (InstanceKey("B", "other"), 0, "https://other.test/"),
    ]


async def test_collector_cancel_during_stream_drains_waiter_and_preserves_spend() -> None:
    clock, gate = ManualClock(), CapacityGate(1)
    rate = RateGate(
        ResolvedRatePolicy((ResolvedRateWindow(1, 60),)),
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    streaming, closed = ControlledProvider(), asyncio.Event()
    sent: list[str] = []

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"{"
            yield await streaming.run(b"}")

        async def aclose(self) -> None:
            closed.set()

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content)["model"])
        if len(sent) == 1:
            return httpx.Response(200, stream=Stream())
        return _completion("## Result\nURL: https://ok.test/\nAbstract: ok")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = _alias_client(http, "A", capacity=gate, rate=rate, request_body_bytes=65536)
        view = _search_view({"A": client}, {"A": {"first": "first", "second": "second"}})
        collector = SearchExecutor(
            search_view=view,
            store=URLStore(),
            result_writer=Mock(spec=ResultWriter),
        )
        calls = prepare_plan(
            SearchRequest(
                question="q",
                providers={
                    "A": (
                        SearchEntry("first"),
                        SearchEntry("second"),
                    )
                },
            ),
            view,
        ).require_calls()
        async with asyncio.timeout(3), asyncio.TaskGroup() as group:
            owner = group.create_task(collector._collect_calls(calls))
            await streaming.entered.wait()
            assert gate.in_use == 1
            owner.cancel()
            with pytest.raises(asyncio.CancelledError):
                await owner
            assert closed.is_set() and streaming.active == 0
            assert sent == ["first"] and gate.in_use == 0
            assert rate.next_available_in_seconds() == 60
            await clock.advance_to(60)
            (batch,) = await collector._collect_calls(calls[1:])
            assert isinstance(batch, WebBatch) and batch.key == InstanceKey("A", "second")
            assert batch.ordinal == 1 and batch.hits[0].url == "https://ok.test/"
            assert sent == ["first", "second"] and gate.in_use == 0
            assert rate.next_available_in_seconds() == 60
