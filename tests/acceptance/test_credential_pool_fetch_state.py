"""Offline credential scheduling and URL states through the production socket API."""

import asyncio
import json
from functools import partial
from pathlib import Path

import httpx
import pytest

from agent_search_gateway.contracts.requests import URLFetchRequest
from agent_search_gateway.contracts.results import ErrorResponse, SuccessResponse
from agent_search_gateway.credentials.pool import CredentialPool
from agent_search_gateway.credentials.rate_limit import make_rate_gate
from agent_search_gateway.daemon.protocol import send_request
from agent_search_gateway.errors import UNAVAILABLE_MESSAGE, ErrorCode
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.runtime import resources as runtime_module
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.storage.url_store import URLRecord, URLStatus
from agent_search_gateway.url_normalization import NormalizedURL, normalize_url
from tests.acceptance.test_gateway_workflows import _filtering_cli, _successful_path
from tests.acceptance.test_search_cost_arxiv_proxy_cli import (
    _CHAT,
    _EXTRACT,
    _SCRAPE,
    _SEARCH,
    _TARGET,
    _completion,
    _gateway,
    _keyword,
    _metadata,
    web_fetch_instances,
)
from tests.doctor._support import environment_name, write_instance_config
from tests.support.agent_search import web_markdown
from tests.support.controlled import ManualClock


@pytest.fixture
def paths(tmp_path: Path) -> RuntimePaths:
    return RuntimePaths(tmp_path / "config.toml", tmp_path / "daemon.sock", tmp_path / "results")


_RETRY = {"max_attempts": 2, "base_delay_seconds": 0.001, "max_delay_seconds": 0.001}


@pytest.mark.parametrize(
    "provider_args", [[], ["--providers", '{"langsearch":[{"instance":"web"}]}']]
)
async def test_langsearch_search_requires_explicit_fetch(
    paths: RuntimePaths, provider_args: list[str]
) -> None:
    search_url = "https://langsearch.test/v1/web-search"
    fetch_url = "https://jina.test"
    body = "Fetched article"
    calls: list[httpx.Request] = []
    stages: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.method == "POST"
        endpoint = str(request.url)
        if endpoint == search_url:
            assert json.loads(request.content) == {"query": "article"}
            row = {
                "url": _TARGET,
                "name": "Article",
                "snippet": "Abstract",
                "text": "Ignored search text",
                "content": "Ignored search content",
            }
            return httpx.Response(200, json={"code": 200, "data": {"webPages": {"value": [row]}}})
        if endpoint == fetch_url:
            assert json.loads(request.content) == {"url": _TARGET}
            return httpx.Response(200, text=body)
        assert endpoint == _CHAT
        stages.append(json.loads(request.content)["model"])
        return _completion(request)

    async with _gateway(
        paths,
        httpx.MockTransport(respond),
        web=("langsearch", "jina"),
        web_options={
            "jina": {"credentials": [{"api_url": fetch_url}]},
        },
    ) as runtime:
        path = _successful_path(
            await _filtering_cli(paths, ["search", "--keywords", "article", *provider_args])
        )
        assert json.loads(path.read_text()) == {
            "type": "web",
            "url": _TARGET,
            "abstract": "Abstract",
        }
        record = runtime.store.get(normalize_url(_TARGET))
        assert record is not None and record.status is URLStatus.NEED_FETCH
        assert (record.raw_content, record.content) == ("", "")
        assert [key.provider for key in runtime.bindings.fetch_view] == ["jina"]
        assert [str(request.url) for request in calls] == [search_url]
        assert stages == []

        fetch_args = ["fetch", _TARGET]
        assert await _filtering_cli(paths, fetch_args) == (0, body + "\n", "")
        ready = runtime.store.get(normalize_url(_TARGET))
        assert ready is not None and ready.status is URLStatus.READY
        assert (ready.raw_content, ready.content) == (body, body)
        assert stages == ["judge", "safety"]
        assert [str(request.url) for request in calls] == [search_url, fetch_url, _CHAT, _CHAT]

        completed_calls = list(calls)
        assert await _filtering_cli(paths, fetch_args) == (0, body + "\n", "")
        assert calls == completed_calls
        assert runtime.store.get(normalize_url(_TARGET)) == ready


async def test_ordered_fetch_exhausts_member_retry_before_fallback(paths: RuntimePaths) -> None:
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        endpoint = str(request.url)
        calls.append(endpoint)
        if endpoint == _SEARCH:
            return _metadata()
        if request.url.host == "first.test":
            return httpx.Response(503)
        if request.url.host == "second.test":
            assert json.loads(request.content) == {"url": _TARGET}
            return httpx.Response(200, text="Second member article")
        assert endpoint == _CHAT
        return _completion(request)

    options = {
        "jina": {
            "credentials": [{"api_url": f"https://{label}.test"} for label in ("first", "second")],
        }
    }
    async with _gateway(
        paths,
        httpx.MockTransport(respond),
        web=("firecrawl", "jina"),
        web_options=options,
        fetch_order=["jina", "firecrawl"],
        overrides={"retry": _RETRY},
    ) as runtime:
        await _keyword(paths, "firecrawl")
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (
            0,
            "Second member article\n",
            "",
        )
        record = runtime.store.get(normalize_url(_TARGET))
        assert record is not None and record.status is URLStatus.READY
    assert calls == [
        _SEARCH,
        "https://first.test",
        "https://first.test",
        "https://second.test",
        _CHAT,
        _CHAT,
    ]


async def test_omitted_limits_allow_independent_searches_to_enter_together(
    paths: RuntimePaths,
) -> None:
    count = 12
    entered: set[str] = set()
    all_entered, release = asyncio.Event(), asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == _SEARCH
        entered.add(json.loads(request.content)["query"])
        if len(entered) == count:
            all_entered.set()
        await release.wait()
        return _metadata()

    async with _gateway(paths, httpx.MockTransport(respond), web=("firecrawl",)):
        tasks = [
            asyncio.create_task(_filtering_cli(paths, ["search", "--keywords", f"query-{index}"]))
            for index in range(count)
        ]
        try:
            await asyncio.wait_for(all_entered.wait(), timeout=5)
        finally:
            release.set()
            results = await asyncio.gather(*tasks)
        assert all(code == 0 and not stderr for code, _, stderr in results)
        assert len({stdout for _, stdout, _ in results}) == count


@pytest.mark.parametrize(
    ("strategy", "initial"),
    [("round_robin", ["a", "b", "a", "b"]), ("fill_first", ["a", "a", "b", "b"])],
)
async def test_independent_member_windows_count_physical_retries(
    paths: RuntimePaths, strategy: str, initial: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = ManualClock()
    waiting = asyncio.Event()
    period = 10

    async def window_sleep(seconds: float) -> None:
        waiting.set()
        await clock.sleep(seconds)

    async def retry_sleep(seconds: float) -> None:
        await clock.advance_to(clock.now + seconds)

    monkeypatch.setattr(
        runtime_module,
        "make_rate_gate",
        partial(make_rate_gate, monotonic=clock.monotonic, sleep=window_sleep),
    )
    monkeypatch.setattr(
        runtime_module,
        "CredentialPool",
        partial(CredentialPool, monotonic=clock.monotonic, sleep=window_sleep),
    )
    monkeypatch.setattr(
        runtime_module,
        "HttpExecutor",
        partial(HttpExecutor, monotonic=clock.monotonic, sleep=retry_sleep),
    )
    urls = [f"{_TARGET}/{index}" for index in range(6)]
    sends: list[str] = []
    attempts: list[str] = []
    sent_at: list[float] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if str(request.url) == _SEARCH:
            rows = [{"url": url, "description": "Abstract"} for url in urls]
            return httpx.Response(200, json={"success": True, "data": {"web": rows}})
        if str(request.url) == _CHAT:
            return _completion(request)
        sent_at.append(clock.now)
        sends.append(request.url.host.split(".")[0])
        assert request.headers["Authorization"] == f"Bearer offline-{sends[-1]}"
        attempts.append(json.loads(request.content)["url"])
        if attempts == [*urls[:4], urls[4]]:
            return httpx.Response(503)
        return httpx.Response(200, json={"content": "Article"})

    credentials = [
        {
            "api_url": f"https://{name}.test",
            "api_key_env": name.upper(),
            "rate_limits": [{"requests": 2, "period_seconds": period}],
        }
        for name in ("a", "b")
    ]
    async with _gateway(
        paths,
        httpx.MockTransport(respond),
        web=("firecrawl", "deepseek"),
        web_options={
            "firecrawl": {"instances": web_fetch_instances("search", "scrape", fetch=False)},
            "deepseek": {
                "instances": web_fetch_instances("search", "fetch", web=False),
                "credentials": credentials,
                "credential_strategy": strategy,
            },
        },
        environ={"A": "offline-a", "B": "offline-b"},
        overrides={"retry": _RETRY},
    ):
        code, _, stderr = await _filtering_cli(paths, ["search", "--keywords", "articles"])
        assert (code, stderr) == (0, "")
        for url in urls[:4]:
            assert await _filtering_cli(paths, ["fetch", url]) == (0, "Article\n", "")
        pending = asyncio.create_task(_filtering_cli(paths, ["fetch", urls[4]]))
        try:
            await asyncio.wait_for(waiting.wait(), timeout=2)
            await clock.advance_to(period - 1)
            assert sends == initial and not pending.done()
            await clock.advance_to(period)
            assert await pending == (0, "Article\n", "")
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        assert await _filtering_cli(paths, ["fetch", urls[5]]) == (0, "Article\n", "")
    retried_at = period + _RETRY["base_delay_seconds"]
    assert sent_at == [0, 0, 0, 0, period, retried_at, retried_at]
    assert sends == [*initial, "a", "a", "b"]
    assert attempts == [*urls[:5], urls[4], urls[5]]


@pytest.mark.parametrize("candidate_first", [False, True], ids=["metadata-first", "body-first"])
@pytest.mark.parametrize("failed", [False, True], ids=["ready", "retryable"])
async def test_metadata_and_candidate_arrive_during_direct_fetch(
    paths: RuntimePaths, monkeypatch: pytest.MonkeyPatch, candidate_first: bool, failed: bool
) -> None:
    entered, release, admitting = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls: list[str] = []
    url = normalize_url(_TARGET)
    body = "Search candidate"

    async def respond(request: httpx.Request) -> httpx.Response:
        endpoint = str(request.url)
        if endpoint == _EXTRACT:
            calls.append("fetch")
            entered.set()
            await release.wait()
            if failed:
                return httpx.Response(503)
            hit = {"url": _TARGET, "raw_content": "Direct raw"}
            return httpx.Response(200, json={"results": [hit]})
        if endpoint == _SEARCH:
            calls.append("metadata")
            return _metadata()
        if endpoint == "https://exa.test/search":
            calls.append("body")
            row = {"url": _TARGET, "highlights": ["Body abstract"], "text": body}
            return httpx.Response(200, json={"results": [row]})
        assert endpoint == _CHAT
        calls.append(json.loads(request.content)["model"])
        return _completion(request)

    async with (
        asyncio.timeout(5),
        _gateway(
            paths,
            httpx.MockTransport(respond),
            web=("firecrawl", "exa", "tavily"),
            web_options={
                "firecrawl": {"instances": web_fetch_instances("search", "scrape", fetch=False)},
                "exa": {"instances": web_fetch_instances("search", "contents", fetch=False)},
                "tavily": {"instances": web_fetch_instances("search", "extract", web=False)},
            },
        ) as runtime,
        asyncio.TaskGroup() as tasks,
    ):
        admit = runtime.store.admit_candidate

        async def observe(
            target: NormalizedURL, abstract: str, *, raw_content: str = "", content: str = ""
        ) -> URLRecord:
            admitting.set()
            return await admit(target, abstract, raw_content=raw_content, content=content)

        monkeypatch.setattr(runtime.store, "admit_candidate", observe)
        direct = tasks.create_task(send_request(paths.socket_file, URLFetchRequest(_TARGET, None)))
        await entered.wait()
        if not candidate_first:
            await _keyword(paths, "firecrawl")
        candidate = tasks.create_task(_keyword(paths, "exa"))
        await admitting.wait()
        if candidate_first:
            assert runtime.store.get(url) == URLRecord(url)
            await _keyword(paths, "firecrawl")
        assert not candidate.done() and not direct.done()
        assert runtime.store.get(url) == URLRecord(url, abstract="Abstract")
        order = ["body", "metadata"] if candidate_first else ["metadata", "body"]
        assert calls == ["fetch", *order]
        release.set()
        await candidate
        result = await direct
        if failed:
            assert result == ErrorResponse(
                ErrorCode.ALL_PROVIDERS_FAILED, "All URL fetch provider pipelines failed"
            )
            assert runtime.store.get(url) == URLRecord(
                url, body, body, "Abstract", URLStatus.NEED_JUDGE
            )
            assert calls == ["fetch", *order]
            raw, clean = body, body
            stages = ["judge", "safety"]
        else:
            raw, clean = "Direct raw", "Clean article"
            assert result == SuccessResponse(clean)
            assert runtime.store.get(url) == URLRecord(url, raw, clean, "Abstract", URLStatus.READY)
            stages = ["judge", "content_clean", "safety"]
            assert calls == ["fetch", *order, *stages]

        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, clean + "\n", "")
        assert calls == ["fetch", *order, *stages]
        assert runtime.store.get(url) == URLRecord(url, raw, clean, "Abstract", URLStatus.READY)


@pytest.mark.parametrize("search_first", [False, True], ids=["direct", "after-search"])
async def test_semantic_rejection_then_execution_failure_caches_unavailable(
    paths: RuntimePaths, search_first: bool
) -> None:
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        endpoint = str(request.url)
        calls.append(endpoint)
        if endpoint == _SEARCH:
            return _metadata()
        if endpoint == _EXTRACT:
            hit = {"url": _TARGET, "raw_content": "Rejected page"}
            return httpx.Response(200, json={"results": [hit]})
        if endpoint == _CHAT:
            payload = json.loads(request.content)
            assert payload["model"] == "judge"
            assert payload["messages"][-1]["content"].endswith("Rejected page")
            return _completion(request, '{"ok":false}')
        assert endpoint == _SCRAPE
        return httpx.Response(503)

    async with _gateway(
        paths,
        httpx.MockTransport(respond),
        web=("tavily", "firecrawl"),
        fetch_order=["tavily", "firecrawl"],
    ) as runtime:
        if search_first:
            await _keyword(paths, "firecrawl")
        result = await send_request(paths.socket_file, URLFetchRequest(_TARGET, None))
        assert result == SuccessResponse(UNAVAILABLE_MESSAGE)
        url = normalize_url(_TARGET)
        record = runtime.store.get(url)
        assert record is not None and record.status is URLStatus.UNAVAILABLE
        assert record.raw_content == record.content == ""
        repeat = await _filtering_cli(paths, ["fetch", _TARGET])
        assert repeat == (0, UNAVAILABLE_MESSAGE + "\n", "")
        assert runtime.store.get(url) is record
        prefix = [_SEARCH] if search_first else []
        assert calls == [*prefix, _EXTRACT, _CHAT, _SCRAPE]


async def test_search_candidate_has_request_local_focus_and_ready_fulltext(
    paths: RuntimePaths,
) -> None:
    models: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if str(request.url) == _CHAT:
            models.append(json.loads(request.content)["model"])
            if models[-1] == "focus_summary" and models.count("focus_summary") == 1:
                return httpx.Response(503, text="Clean article")
            return _completion(request)
        assert request.url.path == "/search"
        row = {"url": _TARGET, "content": "Abstract", "raw_content": "Natural article"}
        return httpx.Response(200, json={"results": [row]})

    async with _gateway(paths, httpx.MockTransport(respond), web=("tavily",)) as runtime:
        await _keyword(paths, "tavily")
        record = runtime.store.get(normalize_url(_TARGET))
        assert record is not None and record.status is URLStatus.NEED_JUDGE
        assert not models
        fetch = ["fetch", _TARGET]
        assert await _filtering_cli(paths, fetch) == (0, "Clean article\n", "")
        fulltext_stages = ["judge", "content_clean", "safety"]
        assert models == fulltext_stages
        ready = runtime.store.get(normalize_url(_TARGET))
        assert ready is not None and ready.status is URLStatus.READY
        assert (ready.raw_content, ready.content) == ("Natural article", "Clean article")
        assert await _filtering_cli(paths, fetch) == (0, "Clean article\n", "")
        assert models == fulltext_stages
        error = await send_request(paths.socket_file, URLFetchRequest(_TARGET, "topic"))
        assert error == ErrorResponse(ErrorCode.LLM_STAGE_FAILED, "Focus-summary LLM stage failed")
        assert "Clean article" not in repr(error)
        assert runtime.store.get(normalize_url(_TARGET)) is ready
        assert await _filtering_cli(paths, [*fetch, "topic"]) == (0, "Focused summary\n", "")
        assert await _filtering_cli(paths, fetch) == (0, "Clean article\n", "")
        assert models == [*fulltext_stages, "focus_summary", "focus_summary"]
        assert runtime.store.get(normalize_url(_TARGET)) == ready


@pytest.mark.parametrize("fail_fetch", [False, True])
async def test_cached_rejection_clears_both_fields_before_actual_fetch(
    paths: RuntimePaths, fail_fetch: bool
) -> None:
    stages: list[str] = []
    snapshots: list[tuple[URLStatus, str, str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/search":
            row = {"url": _TARGET, "highlights": ["Abstract"], "text": "Old rejected article"}
            return httpx.Response(200, json={"results": [row]})
        if str(request.url) == _CHAT:
            payload = json.loads(request.content)
            stages.append(payload["model"])
            if stages == ["judge"]:
                assert "Old rejected article" in payload["messages"][-1]["content"]
                return _completion(request, '{"ok":false}')
            assert "Old rejected article" not in payload["messages"][-1]["content"]
            return _completion(request)
        assert request.url.host == "jina.test"
        record = runtime.store.get(normalize_url(_TARGET))
        assert record is not None
        snapshots.append((record.status, record.raw_content, record.content))
        return (
            httpx.Response(503) if fail_fetch else httpx.Response(200, text="Replacement article")
        )

    async with _gateway(
        paths,
        httpx.MockTransport(respond),
        web=("exa", "jina"),
        web_options={
            "exa": {"instances": web_fetch_instances("search", "contents", fetch=False)},
            "jina": {"credentials": [{"api_url": "https://jina.test"}]},
        },
    ) as runtime:
        await _keyword(paths, "exa")
        cached = runtime.store.get(normalize_url(_TARGET))
        assert cached is not None and cached.status is URLStatus.NEED_JUDGE
        assert cached.raw_content == cached.content == "Old rejected article"
        code, stdout, stderr = await _filtering_cli(paths, ["fetch", _TARGET])
        record = runtime.store.get(normalize_url(_TARGET))
        assert record is not None
        assert snapshots == [(URLStatus.NEED_FETCH, "", "")]
        if fail_fetch:
            assert (code, stdout, stderr) == (1, "", "All URL fetch provider pipelines failed\n")
            assert (record.status, record.raw_content, record.content) == snapshots[0]
            assert stages == ["judge"]
        else:
            assert (code, stdout, stderr) == (0, "Replacement article\n", "")
            assert (record.status, record.raw_content, record.content) == (
                URLStatus.READY,
                "Replacement article",
                "Replacement article",
            )
            assert stages == ["judge", "judge", "safety"]


async def test_four_provider_pools_and_selected_llm_alias_share_actual_sends(
    paths: RuntimePaths,
) -> None:
    calls: list[tuple[str, str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host == "tavily.test":
            calls.append(("web", host))
            row = {"url": _TARGET, "content": "Abstract", "raw_content": "Natural article"}
            return httpx.Response(200, json={"results": [row]})
        if host.startswith("crossref-"):
            calls.append(("academic", host))
            item = {"DOI": doi, "title": ["Example paper"]}
            return httpx.Response(200, json={"message": {"items": [item]}})
        if host.startswith("oa-"):
            assert request.url.path.endswith(doi)
            calls.append(("resolver", host))
            return httpx.Response(200, json={"is_oa": True, "oa_status": "gold"})
        member_index = host.split(".")[0].split("-")[-1]
        assert request.headers["Authorization"] == f"Bearer offline-member-{member_index}"
        model = json.loads(request.content)["model"]
        calls.append((model, host))
        return _completion(request, web_markdown() if model == "lookup" else None)

    def endpoints(prefix: str) -> list[dict[str, str]]:
        return [{"api_url": f"https://{prefix}-{n}.test"} for n in (1, 2)]

    academic: dict[str, object] = {
        "crossref": {
            "instances": [{"name": "academic", "interface": "academic", "endpoint": "works"}],
            "credentials": endpoints("crossref"),
        }
    }
    llm = {
        "type": "llm",
        "instances": [
            {
                "name": "web",
                "protocol": "openai",
                "endpoint": "chat_completions",
                "interface": "web",
                "model": "other",
                "enabled": True,
            },
            {
                "protocol": "openai",
                "endpoint": "chat_completions",
                "name": "lookup",
                "interface": "web",
                "model": "lookup",
                "enabled": True,
            },
        ],
        "credentials": [
            dict(member, api_key_env=f"MEMBER_{index}")
            for index, member in enumerate(endpoints("chat"), start=1)
        ],
    }
    oa = {
        "instances": [{"name": "doi", "interface": "resolve", "endpoint": "doi", "enabled": True}],
        "credentials": [dict(member, contact_email_env="CONTACT") for member in endpoints("oa")],
    }
    overrides = {
        "providers": {"unpaywall": oa, "chat": llm},
    }
    async with _gateway(
        paths,
        httpx.MockTransport(respond),
        web=("tavily",),
        academic=academic,
        overrides=overrides,
        environ={
            "CONTACT": "reader@example.test",
            "MEMBER_1": "offline-member-1",
            "MEMBER_2": "offline-member-2",
        },
    ):
        await _keyword(paths, "tavily")
        # A cache hit must not consume the next resolver credential.
        for doi in ("10.1000/example", "10.1000/example", "10.1000/other"):
            path = _successful_path(
                await _filtering_cli(
                    paths,
                    [
                        "search",
                        "--keywords",
                        "papers",
                        "--providers",
                        '{"crossref":[{"instance":"academic"}]}',
                    ],
                )
            )
            paper = json.loads(path.read_text())
            assert paper["type"] == "paper"
            assert paper["identifiers"]["doi"] == doi
            assert (paper["sources"], paper["is_open_access"]) == (["crossref"], True)
        path = _successful_path(
            await _filtering_cli(
                paths,
                [
                    "search",
                    "--question",
                    "find",
                    "--providers",
                    '{"chat":[{"instance":"lookup"}]}',
                ],
            )
        )
        assert json.loads(path.read_text()) == {
            "type": "web",
            "url": "https://example.test/web",
            "abstract": "Agent result",
        }
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, "Clean article\n", "")
    assert calls == [
        ("web", "tavily.test"),
        ("academic", "crossref-1.test"),
        ("resolver", "oa-1.test"),
        ("academic", "crossref-2.test"),
        ("academic", "crossref-1.test"),
        ("resolver", "oa-2.test"),
        ("lookup", "chat-1.test"),
        ("judge", "chat-2.test"),
        ("content_clean", "chat-1.test"),
        ("safety", "chat-2.test"),
    ]


async def test_stop_releases_retry_lease_and_pending_fetch_selection(
    paths: RuntimePaths, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agent_search_gateway.daemon.server._SHUTDOWN_GRACE_SECONDS", 0.01)
    caplog.set_level("DEBUG", logger="agent_search_gateway")
    urls = [f"{_TARGET}/{index}" for index in range(2)]
    sends: list[str] = []
    recovering = False

    def respond(request: httpx.Request) -> httpx.Response:
        if str(request.url) == _SEARCH:
            rows = [{"url": url, "description": "Abstract"} for url in urls]
            return httpx.Response(200, json={"success": True, "data": {"web": rows}})
        if str(request.url) == _CHAT:
            return _completion(request)
        sends.append(json.loads(request.content)["url"])
        return httpx.Response(200, text="Recovered") if recovering else httpx.Response(503)

    options: dict[str, dict[str, object]] = {
        "firecrawl": {"instances": web_fetch_instances("search", "scrape", fetch=False)},
        "jina": {
            "credentials": [{"api_url": "https://jina.test", "max_concurrency": 1}],
        },
    }
    retry = {"max_attempts": 2, "base_delay_seconds": 30, "max_delay_seconds": 30}

    async def wait_event(name: str) -> None:
        async with asyncio.timeout(2):
            while not any(getattr(r, "gateway_event", None) == name for r in caplog.records):
                await asyncio.sleep(0)

    async with _gateway(
        paths,
        httpx.MockTransport(respond),
        web=("firecrawl", "jina"),
        web_options=options,
        overrides={"retry": retry},
    ) as runtime:
        _successful_path(await _filtering_cli(paths, ["search", "--keywords", "articles"]))
        first = asyncio.create_task(_filtering_cli(paths, ["fetch", urls[0]]))
        await wait_event("http_retrying")
        second = asyncio.create_task(_filtering_cli(paths, ["fetch", urls[1]]))
        await wait_event("scheduler_waiting")
        assert await _filtering_cli(paths, ["stop"]) == (0, "Daemon stopped.\n", "")
        for code, stdout, stderr in await asyncio.gather(first, second):
            assert code != 0 and not stdout and stderr
        assert sends == urls[:1]
        reservation = (
            await next(iter(runtime.bindings.fetch_view.values()))
            .fetch_provider()
            .try_reserve_fetch()
        )
        assert reservation is not None
        await reservation.release()
        for url in urls:
            record = runtime.store.get(normalize_url(url))
            assert record is not None and record.status is URLStatus.NEED_FETCH

    recovering = True
    async with _gateway(
        paths, httpx.MockTransport(respond), web=("firecrawl", "jina"), web_options=options
    ):
        _successful_path(await _filtering_cli(paths, ["search", "--keywords", "articles"]))
        assert await _filtering_cli(paths, ["fetch", urls[1]]) == (0, "Recovered\n", "")
    assert sends == urls


async def test_cancelled_safety_resumes_from_its_stage_on_the_next_request(
    paths: RuntimePaths,
) -> None:
    stages: list[str] = []
    entered, cancelled = asyncio.Event(), asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/search":
            row = {"url": _TARGET, "content": "Abstract", "raw_content": "Natural article"}
            return httpx.Response(200, json={"results": [row]})
        model = json.loads(request.content)["model"]
        stages.append(model)
        if model == "safety" and not entered.is_set():
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        return _completion(request)

    async with _gateway(paths, httpx.MockTransport(respond), web=("tavily",)) as runtime:
        await _keyword(paths, "tavily")
        leader = asyncio.create_task(runtime.fetch_orchestrator.url_fetch(URLFetchRequest(_TARGET)))
        try:
            await asyncio.wait_for(entered.wait(), 2)
        finally:
            leader.cancel()
            with pytest.raises(asyncio.CancelledError):
                await leader
        assert cancelled.is_set()
        record = runtime.store.get(normalize_url(_TARGET))
        assert record is not None and record.status is URLStatus.NEED_SAFETY
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, "Clean article\n", "")
        assert stages == ["judge", "content_clean", "safety", "safety"]


async def test_doctor_reports_each_member_and_rejects_legacy_schema(
    paths: RuntimePaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    sentinel = "offline-diagnostic-value"
    monkeypatch.setenv(environment_name(), sentinel)
    write_instance_config(paths.config_file)
    valid = paths.config_file.read_text() + (
        "\n[[providers.jina.instances]]\nname = 'reader'\n"
        "interface = 'fetch'\nendpoint = 'reader'\nenabled = true\n"
        "[[providers.jina.credentials]]\napi_url = 'https://member-one.test'\n"
        "[[providers.jina.credentials]]\napi_url = 'https://member-two.test'\n"
    )
    paths.config_file.write_text(valid)
    code, stdout, stderr = await _filtering_cli(paths, ["doctor", "--verbose"])
    assert (code, stderr) == (0, "")
    for label in (
        "providers.jina.credentials[0]",
        "providers.jina.credentials[1]",
        "providers.primary.credentials[0]",
    ):
        assert f"{label}: configuration valid" in stdout
    assert sentinel not in stdout
    paths.config_file.write_text(valid.replace("[[providers.primary.credentials]]\n", ""))
    code, stdout, stderr = await _filtering_cli(paths, ["doctor"])
    assert code != 0 and stderr == ""
    assert "providers.primary" in stdout and "credentials" in stdout
    assert sentinel not in stdout


@pytest.mark.parametrize("retry_directly", [False, True], ids=["search-candidate", "direct"])
async def test_unavailable_text_and_error_envelope_keep_page_content_private(
    paths: RuntimePaths,
    retry_directly: bool,
) -> None:
    sentinel = "offline-unsafe-page-body"
    stages: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/extract":
            stages.append("fetch")
            if len(stages) == 1:
                return httpx.Response(503, text=sentinel)
            assert retry_directly
            return httpx.Response(
                200, json={"results": [{"url": _TARGET, "raw_content": sentinel}]}
            )
        if request.url.path == "/search":
            row = {"url": _TARGET, "content": "Abstract", "raw_content": sentinel}
            return httpx.Response(200, json={"results": [row]})
        model = json.loads(request.content)["model"]
        stages.append(model)
        if model == "content_clean":
            return _completion(request, sentinel)
        return _completion(request, '{"ok":false}' if model == "safety" else None)

    async with _gateway(paths, httpx.MockTransport(respond), web=("tavily",)) as runtime:
        response = await send_request(paths.socket_file, URLFetchRequest(_TARGET, None))
        assert response == ErrorResponse(
            ErrorCode.ALL_PROVIDERS_FAILED, "All URL fetch provider pipelines failed"
        )
        assert sentinel not in repr(response)
        assert stages == ["fetch"]
        pending = runtime.store.get(normalize_url(_TARGET))
        assert pending is not None and pending.status is URLStatus.NEED_FETCH
        if not retry_directly:
            await _keyword(paths, "tavily")
        for focus_args in ([], ["topic"]):
            assert await _filtering_cli(paths, ["fetch", _TARGET, *focus_args]) == (
                0,
                UNAVAILABLE_MESSAGE + "\n",
                "",
            )
        record = runtime.store.get(normalize_url(_TARGET))
        assert record is not None and record.status is URLStatus.UNAVAILABLE
        assert (record.raw_content, record.content) == (sentinel, sentinel)
        fetch_calls = ["fetch", "fetch"] if retry_directly else ["fetch"]
        assert stages == [*fetch_calls, "judge", "content_clean", "safety"]
