import asyncio
import json
import tomllib
from collections.abc import Mapping, Sequence
from contextlib import aclosing

import httpx
import pytest

from agent_search_gateway.concurrency import CapacityGate
from agent_search_gateway.config.resolve import resolve_config
from agent_search_gateway.contracts.execution import (
    ChatMessage,
    LLMInvocation,
)
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.options import OperationPolicy, PreparedOptions
from agent_search_gateway.contracts.requests import (
    FetchOverrides,
    URLFetchRequest,
    parse_fetch_request,
)
from agent_search_gateway.contracts.results import URLFetchCandidate
from agent_search_gateway.errors import (
    UNAVAILABLE_MESSAGE,
    ErrorCode,
    ExecutionFailure,
    InputFailure,
)
from agent_search_gateway.fetch.sources import FetchOutcome, FetchScheduler
from agent_search_gateway.fetch.workflow import FetchWorkflow
from agent_search_gateway.llm.stages import LLMStages
from agent_search_gateway.providers.native.pooled import PooledWebProvider
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime.bindings import build_bindings
from agent_search_gateway.storage.url_store import URLStatus, URLStore
from agent_search_gateway.url_normalization import NormalizedURL, normalize_url
from tests.support.controlled import ControlledProvider
from tests.support.fakes import FakeURLFetchProvider, pooled_web
from tests.support.fetch_view import fetch_workflow
from tests.support.instance_config import PROCESSOR_TOML, PUBLIC_POOL_TOML
from tests.support.llm_stages import make_llm_stages


class _CachedPathClient:
    name = "llm"

    def __init__(self) -> None:
        self.reject_body: str | None = None
        self.fail_model: str | None = None
        self.json_calls: list[tuple[LLMInvocation, tuple[ChatMessage, ...]]] = []
        self.text_calls: list[tuple[LLMInvocation, tuple[ChatMessage, ...]]] = []

    async def complete_json(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
    ) -> Mapping[str, object]:
        self.json_calls.append((invocation, tuple(messages)))
        if invocation.model == self.fail_model:
            raise ExecutionFailure(ErrorCode.LLM_STAGE_FAILED, "stage failed")
        if self.reject_body and self.reject_body in messages[-1]["content"]:
            return {"ok": False, "reason": "rejected"}
        return {"ok": True}

    async def complete_text(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
    ) -> str:
        self.text_calls.append((invocation, tuple(messages)))
        if invocation.model == "clean-model":
            return "cleaned from cached raw"
        return "summary"

    async def aclose(self) -> None:
        return None


def _stages(client: _CachedPathClient) -> LLMStages:
    judge = LLMInvocation("llm", "judge-model", {})
    safety = LLMInvocation("llm", "safety-model", {})
    clean = LLMInvocation("llm", "clean-model", {})
    focus = LLMInvocation("llm", "focus-model", {})
    return make_llm_stages(
        {"llm": client},
        judge=judge,
        safety=safety,
        content_clean=clean,
        focus_summary=focus,
    )


def _build(
    store: URLStore, client: _CachedPathClient, *providers: PooledWebProvider
) -> FetchWorkflow:
    return fetch_workflow(store, _stages(client), *providers)


async def test_encoded_fetch_target_is_checked_before_singleflight_without_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    data["providers"]["zenrows"] = {
        "credentials": [{"api_url": "https://native.test", "api_key_env": "KEY"}],
        "instances": [
            {"interface": "fetch", "endpoint": "scrape", "name": "reader", "enabled": True}
        ],
    }
    config = resolve_config(data, builtin_definitions(), {"POST_KEY": "post", "KEY": "test"})
    store = URLStore()
    stages = _stages(_CachedPathClient())
    async with aclosing(await build_bindings(config)) as bindings:
        flow = FetchWorkflow(
            store=store,
            scheduler=FetchScheduler(bindings.fetch_view, stages),
            stages=stages,
            fetch_view=bindings.fetch_view,
        )
        monkeypatch.setattr(flow, "_run", lambda *_: pytest.fail("reached singleflight"))
        url = "https://example.com/" + "!" * 22_000
        with pytest.raises(InputFailure) as caught:
            await flow.url_fetch(URLFetchRequest(url))
        assert caught.value.code is ErrorCode.BAD_REQUEST
        assert caught.value.__context__ is None and "!" not in str(caught.value)
        assert store.get(normalize_url(url)) is None


async def test_invalid_tail_override_cannot_join_an_existing_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    data["providers"]["tavily"] = {
        "credentials": [{"api_url": "https://native.test", "api_key_env": "KEY"}],
        "instances": [
            {"interface": "web", "endpoint": "search", "name": "search", "enabled": True},
            {"interface": "fetch", "endpoint": "extract", "name": "basic", "enabled": True},
            {"interface": "fetch", "endpoint": "extract", "name": "tail", "enabled": True},
            {"interface": "fetch", "endpoint": "extract", "name": "off", "enabled": False},
        ],
    }
    config = resolve_config(data, builtin_definitions(), {"POST_KEY": "post", "KEY": "test"})
    sent: list[object] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return await source.run(
            httpx.Response(200, json={"results": [{"url": url, "raw_content": "body"}]})
        )

    def factory(**kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(respond))

    store = URLStore()
    source = ControlledProvider()
    client = _CachedPathClient()
    url = normalize_url("https://example.com/page")
    first, tail = InstanceKey("tavily", "basic"), InstanceKey("tavily", "tail")

    class Sources(FetchScheduler):
        async def fetch_until_accepted(
            self, url: NormalizedURL, *, prepared: Mapping[InstanceKey, PreparedOptions]
        ) -> FetchOutcome:
            assert list(prepared) == [first, tail]
            assert prepared[first].values == {} and prepared[tail].values == {"format": "text"}
            return await super().fetch_until_accepted(url, prepared=prepared)

    def request(options: object) -> URLFetchRequest:
        return parse_fetch_request({"url": str(url), "focus": "topic", "options": options})

    async with aclosing(await build_bindings(config, http_client_factory=factory)) as bindings:
        assert tuple(bindings.fetch_view) == (first, tail)

        stages = _stages(client)
        flow = FetchWorkflow(
            store=store,
            scheduler=Sources(bindings.fetch_view, stages),
            stages=stages,
            fetch_view=bindings.fetch_view,
        )
        bad = {"tavily": {"instances": {"tail": {"extra_body": {"urls": ["private"]}}}}}

        too_deep: object = "leaf"
        for _ in range(33):
            too_deep = {"nested": too_deep}
        bad_options = [
            bad,
            {"unknown": {}},
            {"tavily": {"format": "text"}},
            {"tavily": {"extra_body": too_deep}},
            *({"tavily": {"instances": {name: {}}}} for name in ("tail ", "off", "search")),
        ]
        with pytest.raises(InputFailure) as invalid:
            await flow.url_fetch(
                URLFetchRequest("ftp://example.com", " topic ", request(bad).options)
            )
        assert invalid.value.code is ErrorCode.INVALID_URL

        async def reject() -> None:
            with monkeypatch.context() as patch:
                patch.setattr(store, "serialization", lambda _: pytest.fail("reached URL lock"))
                patch.setattr(store, "get_or_create", lambda _: pytest.fail("reached store"))
                for options in bad_options:
                    with pytest.raises(InputFailure) as caught:
                        async with asyncio.timeout(0):
                            await flow.url_fetch(request(options))
                    assert caught.value.code is ErrorCode.BAD_REQUEST
                    assert caught.value.__context__ is None and "private" not in str(caught.value)

        await reject()
        assert store.get(url) is None and not source.calls
        valid = request({"tavily": {"instances": {"tail": {"extra_body": {"format": "text"}}}}})
        leader = asyncio.create_task(flow.url_fetch(valid))
        try:
            async with asyncio.timeout(3):
                await source.entered.wait()
            await reject()
            assert source.calls == source.active == 1 and not leader.done()
        finally:
            source.release.set()
            result = await leader
        assert result == "summary"
        snapshot = store.get(url)
        assert snapshot is not None and snapshot.status is URLStatus.READY
        await reject()
        assert source.calls == 1 and store.get(url) is snapshot
        assert [call.model for call, _ in client.json_calls] == ["judge-model", "safety-model"]
        assert [call.model for call, _ in client.text_calls] == ["clean-model", "focus-model"]
    assert sent == [{"urls": [url]}]


@pytest.mark.parametrize(
    "url", ["", "   ", "not-a-url", "ftp://example.com", "https:///x", "https://a:bad"]
)
async def test_invalid_url_fails_before_store_creation_or_upstream_calls(
    url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = URLStore()
    client = _CachedPathClient()
    orchestrator = _build(store, client)
    monkeypatch.setattr(store, "get_or_create", lambda _: pytest.fail("invalid URL reached store"))
    with pytest.raises(InputFailure) as invalid:
        await orchestrator.url_fetch(URLFetchRequest(url, options={"missing": FetchOverrides()}))
    assert invalid.value.code is ErrorCode.INVALID_URL
    assert client.json_calls == client.text_calls == []


async def test_direct_url_without_fetch_providers_remains_retryable() -> None:
    store = URLStore()
    client = _CachedPathClient()
    orchestrator = _build(store, client)
    url = normalize_url("https://example.com/missing")

    with pytest.raises(ExecutionFailure) as failure:
        await orchestrator.url_fetch(URLFetchRequest(str(url)))
    assert failure.value.code is ErrorCode.NO_URL_FETCH_PROVIDERS
    snapshot = store.get(url)
    assert snapshot is not None and snapshot.status is URLStatus.NEED_FETCH
    assert snapshot.raw_content == snapshot.content == snapshot.abstract == ""
    assert client.json_calls == client.text_calls == []


async def test_declining_provider_leaves_miss_retryable_and_warm_urls_untouched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = URLStore()
    client = _CachedPathClient()
    adapter = FakeURLFetchProvider("paper")
    provider = pooled_web(
        adapter,
        adapter_key=("fetch", "fetch"),
        policies={"fetch": OperationPolicy(protected=(("url",),))},
    )
    checked: list[str] = []

    def decline(url: str) -> bool:
        checked.append(url)
        return False

    monkeypatch.setattr(provider, "supports_url", decline)
    fetch = _build(store, client, provider)
    url = normalize_url("https://example.com/page")
    with pytest.raises(InputFailure) as bad:
        await fetch.url_fetch(
            URLFetchRequest(url, options={"paper": FetchOverrides(extra_body={"url": "override"})})
        )
    assert bad.value.code is ErrorCode.BAD_REQUEST
    assert store.get(url) is None and not checked
    for _ in range(2):
        with pytest.raises(ExecutionFailure) as failure:
            await fetch.url_fetch(URLFetchRequest(url))
        assert failure.value.code is ErrorCode.NO_URL_FETCH_PROVIDERS
        record = store.get(url)
        assert record is not None and record.status is URLStatus.NEED_FETCH
    assert not client.json_calls and not client.text_calls
    await store.admit_candidate(url, "known", content="already available")
    assert await fetch.url_fetch(URLFetchRequest(url)) == "already available"
    assert await fetch.url_fetch(URLFetchRequest(url)) == "already available"
    unavailable = normalize_url("https://example.com/no")
    store.admit(unavailable, "known")
    async with store.serialization(unavailable):
        store.mark_unavailable(unavailable)
    assert await fetch.url_fetch(URLFetchRequest(unavailable)) == UNAVAILABLE_MESSAGE
    assert checked == [url, url]
    assert not adapter.calls


async def test_url_fetch_uses_admitted_cached_fields() -> None:
    store = URLStore()
    client = _CachedPathClient()
    orchestrator = _build(store, client)

    unavailable_url = normalize_url("https://example.com/unavailable")
    store.admit(unavailable_url, "known")
    async with store.serialization(unavailable_url):
        store.mark_unavailable(unavailable_url)
    assert (
        await orchestrator.url_fetch(URLFetchRequest(str(unavailable_url))) == UNAVAILABLE_MESSAGE
    )
    assert client.json_calls == []
    assert client.text_calls == []

    content_url = normalize_url("https://example.com/content")
    await store.admit_candidate(content_url, "known", raw_content="raw", content="cached content")
    assert (
        await orchestrator.url_fetch(URLFetchRequest(str(content_url), options={}))
        == "cached content"
    )
    with pytest.raises(InputFailure) as invalid:
        await orchestrator.url_fetch(
            URLFetchRequest(str(content_url), options={"missing": FetchOverrides()})
        )
    assert invalid.value.code is ErrorCode.BAD_REQUEST
    assert [call[0].model for call in client.json_calls] == ["judge-model", "safety-model"]
    assert client.text_calls == []

    raw_url = normalize_url("https://example.com/raw")
    await store.admit_candidate(raw_url, "known", raw_content="cached raw")
    assert await orchestrator.url_fetch(URLFetchRequest(str(raw_url))) == "cleaned from cached raw"
    raw_snapshot = store.get(raw_url)
    assert raw_snapshot is not None
    assert raw_snapshot.raw_content == "cached raw"
    assert raw_snapshot.content == "cleaned from cached raw"
    assert [call[0].model for call in client.text_calls] == ["clean-model"]
    assert [call[0].model for call in client.json_calls] == ["judge-model", "safety-model"] * 2

    no_body_url = normalize_url("https://example.com/no-body")
    store.admit(no_body_url, "known")
    with pytest.raises(ExecutionFailure) as no_provider:
        await orchestrator.url_fetch(URLFetchRequest(str(no_body_url)))
    assert no_provider.value.code is ErrorCode.NO_URL_FETCH_PROVIDERS

    snapshot = store.get(no_body_url)
    assert snapshot is not None and snapshot.status is URLStatus.NEED_FETCH


async def test_bad_last_fetch_option_is_rejected_before_any_store_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = URLStore()
    client = _CachedPathClient()
    first, last = FakeURLFetchProvider("first"), FakeURLFetchProvider("last")
    gate = CapacityGate(1)
    policies = {"fetch": OperationPolicy(protected=(("advanced", "fixed"),))}
    fetch = _build(
        store,
        client,
        pooled_web(first, gate, policies=policies, adapter_key=("fetch", "fetch")),
        pooled_web(last, gate, policies=policies, adapter_key=("fetch", "fetch")),
    )
    url = normalize_url("https://example.com/unknown")
    monkeypatch.setattr(store, "serialization", lambda _: pytest.fail("reached URL lock"))
    with pytest.raises(InputFailure) as bad:
        await fetch.url_fetch(
            URLFetchRequest(
                str(url),
                options={
                    "first": FetchOverrides(extra_body={"marker": 1}),
                    "last": FetchOverrides(extra_body={"advanced": {"fixed": "private"}}),
                },
            )
        )
    assert bad.value.code is ErrorCode.BAD_REQUEST and "private" not in str(bad.value)
    assert store.get(url) is None and gate.max_observed_in_use == 0
    assert first.calls == last.calls == []
    assert client.json_calls == client.text_calls == []


async def test_fetch_options_only_apply_when_cached_body_needs_replacement() -> None:
    store = URLStore()
    client = _CachedPathClient()
    client.reject_body = "rejected article"
    adapter = FakeURLFetchProvider("p", URLFetchCandidate("raw", "replacement"))
    provider = pooled_web(
        adapter, policies={"fetch": OperationPolicy()}, adapter_key=("fetch", "fetch")
    )
    fetch = _build(store, client, provider)
    cached = normalize_url("https://example.com/cached")
    await store.admit_candidate(cached, "known", content="cached body")
    assert (
        await fetch.url_fetch(
            URLFetchRequest(str(cached), options={"p": FetchOverrides(extra_body={"a": "marker1"})})
        )
        == "cached body"
    )
    ready = store.get(cached)
    assert (
        await fetch.url_fetch(
            URLFetchRequest(str(cached), options={"p": FetchOverrides(extra_body={"b": "marker2"})})
        )
        == "cached body"
    )
    assert store.get(cached) is ready and adapter.calls == []
    assert [call[0].model for call in client.json_calls] == ["judge-model", "safety-model"]

    rejected = normalize_url("https://example.com/rejected")
    await store.admit_candidate(rejected, "known", content="rejected article")
    assert (
        await fetch.url_fetch(
            URLFetchRequest(
                str(rejected), options={"p": FetchOverrides(extra_body={"c": "marker3"})}
            )
        )
        == "replacement"
    )
    assert adapter.calls == [rejected]
    assert adapter.options_calls == [PreparedOptions({"c": "marker3"}, private=True)]
    assert [call[0].model for call in client.json_calls[2:]] == [
        "judge-model",
        "judge-model",
        "safety-model",
    ]
    assert "marker" not in repr((client.json_calls, client.text_calls, ready, store.get(rejected)))


@pytest.mark.parametrize("reason", ["execution", "cheap", "judge", "dependency", "safety"])
async def test_fetch_with_options_preserves_failure_precedence_and_cache_state(reason: str) -> None:
    store = URLStore()
    client = _CachedPathClient()
    url = normalize_url("https://example.com/failure")
    failure = ExecutionFailure(ErrorCode.PROTOCOL_ERROR, "offline")
    client.reject_body = {"judge": "raw", "safety": "cleaned"}.get(reason)
    if reason == "dependency":
        client.fail_model = "judge-model"
    first = FakeURLFetchProvider(
        "a",
        URLFetchCandidate("  " if reason == "cheap" else "raw"),
        failure=failure if reason == "execution" else None,
    )
    last = FakeURLFetchProvider("b", failure=failure)
    policies = {"fetch": OperationPolicy()}
    fetch = _build(
        store,
        client,
        pooled_web(first, policies=policies, adapter_key=("fetch", "fetch")),
        pooled_web(last, policies=policies, adapter_key=("fetch", "fetch")),
    )
    request = fetch.url_fetch(
        URLFetchRequest(
            str(url),
            options={
                "a": FetchOverrides(extra_body={"x": 1}),
                "b": FetchOverrides(extra_body={"y": 2}),
            },
        )
    )
    if reason in {"execution", "dependency"}:
        with pytest.raises(ExecutionFailure) as error:
            await request
        assert error.value.code is (
            ErrorCode.ALL_PROVIDERS_FAILED if reason == "execution" else ErrorCode.LLM_STAGE_FAILED
        )
        record = store.get(url)
        assert record is not None and record.status is URLStatus.NEED_FETCH
    else:
        assert await request == UNAVAILABLE_MESSAGE
        record = store.get(url)
        assert record is not None and record.status is URLStatus.UNAVAILABLE
        assert (
            await fetch.url_fetch(
                URLFetchRequest(str(url), options={"a": FetchOverrides(extra_body={"x": 3})})
            )
            == UNAVAILABLE_MESSAGE
        )
        assert store.get(url) is record
    assert first.options_calls == [PreparedOptions({"x": 1}, private=True)]
    assert last.options_calls == (
        [] if reason in {"dependency", "safety"} else [PreparedOptions({"y": 2}, private=True)]
    )


async def test_direct_url_creation_waits_for_store_serialization() -> None:
    store = URLStore()
    url = normalize_url("https://example.com/awaiting-admission")
    client = _CachedPathClient()
    orchestrator = _build(store, client)

    async with store.serialization(url):
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0):
                await orchestrator.url_fetch(URLFetchRequest(str(url)))
        assert store.get(url) is None
        store.admit(url, "now admitted")

    with pytest.raises(ExecutionFailure) as no_provider:
        await orchestrator.url_fetch(URLFetchRequest(str(url)))
    assert no_provider.value.code is ErrorCode.NO_URL_FETCH_PROVIDERS
    assert client.json_calls == client.text_calls == []
