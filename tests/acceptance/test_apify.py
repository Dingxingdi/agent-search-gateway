"""Run Apify Search and Fetch through the CLI and a private production daemon."""

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from agent_search_gateway.contracts.requests import URLFetchRequest
from agent_search_gateway.contracts.results import ErrorResponse
from agent_search_gateway.daemon.protocol import send_request
from agent_search_gateway.errors import UNAVAILABLE_MESSAGE, ErrorCode
from agent_search_gateway.runtime import Runtime
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.storage.url_store import URLStatus
from agent_search_gateway.url_normalization import normalize_url
from tests.acceptance.test_gateway_workflows import _filtering_cli, _successful_path
from tests.acceptance.test_search_cost_arxiv_proxy_cli import (
    _CHAT,
    _SCRAPE,
    _chat_models,
    _completion,
    _gateway,
    _transport,
    web_fetch_instances,
)

_SEARCH = "https://search.apify.test/v2/web-search"
_FETCH = "https://fetch.apify.test/v2/markdown/"
_FIRECRAWL = "https://firecrawl.test/v2/search"
_TARGET = "https://article.test/page"
_REDIRECT = "https://publisher.test/final"
_BODY = "# Article\n\nReadable Markdown from Apify."
_QUERY = "article sources"
_OPTIONS: dict[str, dict[str, object]] = {
    "apify": {
        "credentials": [
            {"search_api_url": _SEARCH, "fetch_api_url": _FETCH, "api_key_env": "TEST_KEY"}
        ]
    }
}


@pytest.fixture
def paths(tmp_path: Path) -> RuntimePaths:
    return RuntimePaths.from_home(tmp_path)


def _fetch_response(
    *, url: str = _TARGET, loaded_url: str = _TARGET, status: int = 200, markdown: str = _BODY
) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "url": url,
            "fetch": {"loadedUrl": loaded_url, "httpStatusCode": status},
            "markdown": markdown,
        },
    )


def _endpoints(calls: list[httpx.Request]) -> list[str]:
    return [str(request.url) for request in calls]


def _assert_record(runtime: Runtime, status: URLStatus, body: str = "") -> None:
    record = runtime.store.get(normalize_url(_TARGET))
    assert record is not None
    assert (record.status, record.raw_content, record.content) == (status, body, body)


def _judge_transport(calls: list[httpx.Request], reply: str) -> httpx.MockTransport:
    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if str(request.url) == _FETCH:
            return _fetch_response()
        assert str(request.url) == _CHAT
        assert json.loads(request.content)["model"] == "judge"
        return _completion(request, reply)

    return httpx.MockTransport(respond)


async def _assert_retryable_fetch_error(
    paths: RuntimePaths,
    runtime: Runtime,
    calls: list[httpx.Request],
    endpoints: list[str],
    error: ErrorResponse,
) -> None:
    assert await _filtering_cli(paths, ["fetch", _TARGET]) == (1, "", f"{error.message}\n")
    assert _endpoints(calls) == endpoints
    _assert_record(runtime, URLStatus.NEED_FETCH)

    assert await send_request(paths.socket_file, URLFetchRequest(_TARGET, None)) == error
    assert _endpoints(calls) == endpoints * 2
    _assert_record(runtime, URLStatus.NEED_FETCH)


async def _search_rows(paths: RuntimePaths, *options: str) -> list[dict[str, str]]:
    path = _successful_path(await _filtering_cli(paths, ["search", "--keywords", _QUERY, *options]))
    assert path.parent == paths.results_dir
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


async def _fetch_and_check_cache(
    paths: RuntimePaths, runtime: Runtime, calls: list[httpx.Request]
) -> None:
    before = len(calls)
    args = ["fetch", _TARGET]
    assert await _filtering_cli(paths, args) == (0, f"{_BODY}\n", "")
    stages = calls[before:]
    assert [(r.method, str(r.url)) for r in stages] == [
        ("POST", _FETCH),
        ("POST", _CHAT),
        ("POST", _CHAT),
    ]
    assert json.loads(stages[0].content) == {"url": _TARGET, "formats": ["markdown"]}
    assert _chat_models(stages) == ["judge", "safety"]
    _assert_record(runtime, URLStatus.READY, _BODY)

    assert await _filtering_cli(paths, args) == (0, f"{_BODY}\n", "")
    assert calls[before:] == stages


async def test_explicit_search_then_fetch(paths: RuntimePaths) -> None:
    rows = [
        {"url": _TARGET, "title": "Title", "snippet": "  Article abstract  ", "content": "Ignored"},
        {"url": _TARGET, "title": "Duplicate"},
        {"url": "https://article.test/other", "title": "Fallback title"},
    ]
    calls: list[httpx.Request] = []
    upstream = _transport(
        calls, {_SEARCH: httpx.Response(200, json={"results": rows}), _FETCH: _fetch_response()}
    )
    async with _gateway(
        paths, upstream, web=("firecrawl", "apify"), web_options=_OPTIONS, fetch_order=["apify"]
    ) as runtime:
        results = await _search_rows(paths, "--providers", '{"apify":[{"instance":"web"}]}')
        assert results == [
            {"type": "web", "url": _TARGET, "abstract": "Article abstract"},
            {"type": "web", "url": "https://article.test/other", "abstract": "Fallback title"},
        ]
        for result in results:
            row = runtime.store.get(normalize_url(result["url"]))
            assert row is not None and row.status is URLStatus.NEED_FETCH
            assert (row.abstract, row.raw_content, row.content) == (result["abstract"], "", "")
        assert [(r.method, str(r.url)) for r in calls] == [("POST", _SEARCH)]
        assert json.loads(calls[0].content) == {"query": _QUERY}
        await _fetch_and_check_cache(paths, runtime, calls)


@pytest.mark.parametrize("failure", [None, _SEARCH, _FIRECRAWL], ids=["both", "apify", "firecrawl"])
async def test_default_search(paths: RuntimePaths, failure: str | None) -> None:
    apify_url = "https://article.test/apify"
    firecrawl_url = "https://article.test/firecrawl"
    apify_rows = [
        {"url": _TARGET, "snippet": "Shared"},
        {"url": apify_url, "snippet": "Apify only"},
    ]
    firecrawl_rows = [
        {"url": _TARGET, "description": "Shared"},
        {"url": firecrawl_url, "description": "Firecrawl only"},
    ]
    responses = {
        _SEARCH: httpx.Response(200, json={"results": apify_rows}),
        _FIRECRAWL: httpx.Response(200, json={"success": True, "data": {"web": firecrawl_rows}}),
    }
    if failure is not None:
        responses[failure] = httpx.Response(401, json={"error": "Unauthorized"})
    calls: list[str] = []
    barrier = asyncio.Barrier(2)

    async def respond(request: httpx.Request) -> httpx.Response:
        endpoint = str(request.url)
        calls.append(endpoint)
        assert request.method == "POST"
        response = responses[endpoint]
        # Neither provider can finish until its peer has entered the transport.
        await asyncio.wait_for(barrier.wait(), timeout=5)
        return response

    async with _gateway(
        paths, httpx.MockTransport(respond), web=("firecrawl", "apify"), web_options=_OPTIONS
    ) as runtime:
        results = await _search_rows(paths)
        assert sorted(calls) == sorted([_SEARCH, _FIRECRAWL])
        expected = {_TARGET: "Shared"}
        if failure != _SEARCH:
            expected[apify_url] = "Apify only"
        if failure != _FIRECRAWL:
            expected[firecrawl_url] = "Firecrawl only"
        assert len(results) == len(expected)
        assert {row["url"]: row["abstract"] for row in results} == expected
        for url in (_TARGET, apify_url, firecrawl_url):
            record = runtime.store.get(normalize_url(url))
            if url in expected:
                assert record is not None and record.status is URLStatus.NEED_FETCH
                assert record.abstract == expected[url]
                assert (record.raw_content, record.content) == ("", "")
            else:
                assert record is None


async def test_direct_fetch(paths: RuntimePaths) -> None:
    calls: list[httpx.Request] = []
    upstream = _transport(calls, {_FETCH: _fetch_response(loaded_url=_REDIRECT)})
    async with _gateway(paths, upstream, web=("apify",), web_options=_OPTIONS) as runtime:
        assert runtime.store.get(normalize_url(_TARGET)) is None
        await _fetch_and_check_cache(paths, runtime, calls)
        assert runtime.store.get(normalize_url(_REDIRECT)) is None


@pytest.mark.parametrize(
    ("response_url", "status"),
    [("https://unrelated.test/article", 200), (_TARGET, 404)],
    ids=["mismatched-url", "target-404"],
)
async def test_failed_fetch_does_not_commit_body(
    paths: RuntimePaths, response_url: str, status: int
) -> None:
    invalid_body = "Article from the failed response"
    rejected = _fetch_response(
        url=response_url,
        loaded_url=_REDIRECT,
        status=status,
        markdown=invalid_body,
    )
    body = "# Replacement article from Firecrawl"
    calls: list[httpx.Request] = []
    upstream = _transport(
        calls,
        {
            _FETCH: rejected,
            _SCRAPE: httpx.Response(200, json={"success": True, "data": {"markdown": body}}),
        },
    )
    async with _gateway(
        paths,
        upstream,
        web=("apify", "firecrawl"),
        web_options=_OPTIONS,
        fetch_order=["apify", "firecrawl"],
    ) as runtime:
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, f"{body}\n", "")
        assert _endpoints(calls) == [_FETCH, _SCRAPE, _CHAT, _CHAT]
        assert _chat_models(calls) == ["judge", "safety"]
        for request in calls[2:]:
            prompt = json.loads(request.content)["messages"][-1]["content"]
            assert body in prompt and invalid_body not in prompt
        _assert_record(runtime, URLStatus.READY, body)
        if response_url != _TARGET:
            assert runtime.store.get(normalize_url(response_url)) is None
        assert runtime.store.get(normalize_url(_REDIRECT)) is None


async def test_fetch_execution_failures_stay_retryable(paths: RuntimePaths) -> None:
    calls: list[httpx.Request] = []
    upstream = _transport(
        calls, {_FETCH: _fetch_response(status=404), _SCRAPE: httpx.Response(503)}
    )
    async with _gateway(
        paths,
        upstream,
        web=("apify", "firecrawl"),
        web_options=_OPTIONS,
        fetch_order=["apify", "firecrawl"],
    ) as runtime:
        await _assert_retryable_fetch_error(
            paths,
            runtime,
            calls,
            [_FETCH, _SCRAPE],
            ErrorResponse(
                ErrorCode.ALL_PROVIDERS_FAILED, "All URL fetch provider pipelines failed"
            ),
        )


async def test_judge_rejection_makes_url_unavailable(paths: RuntimePaths) -> None:
    calls: list[httpx.Request] = []
    upstream = _judge_transport(calls, '{"ok":false}')
    async with _gateway(paths, upstream, web=("apify",), web_options=_OPTIONS) as runtime:
        fetch = ["fetch", _TARGET]
        for args in (fetch, [*fetch, "topic"]):
            assert await _filtering_cli(paths, args) == (0, f"{UNAVAILABLE_MESSAGE}\n", "")
            _assert_record(runtime, URLStatus.UNAVAILABLE)
            assert _endpoints(calls) == [_FETCH, _CHAT]


async def test_judge_failure_preserves_llm_error_and_stops_fetch_fallback(
    paths: RuntimePaths,
) -> None:
    calls: list[httpx.Request] = []
    upstream = _judge_transport(calls, "invalid JSON")
    async with _gateway(
        paths,
        upstream,
        web=("apify", "firecrawl"),
        web_options=_OPTIONS,
        fetch_order=["apify", "firecrawl"],
    ) as runtime:
        await _assert_retryable_fetch_error(
            paths,
            runtime,
            calls,
            [_FETCH, _CHAT],
            ErrorResponse(ErrorCode.PROTOCOL_ERROR, "chat/llm: content was not valid JSON"),
        )


async def test_focus_after_safety_preserves_full_text(paths: RuntimePaths) -> None:
    calls: list[httpx.Request] = []
    upstream = _transport(calls, {_FETCH: _fetch_response()})
    async with _gateway(paths, upstream, web=("apify",), web_options=_OPTIONS) as runtime:
        focus = "关注点"
        fetch = ["fetch", _TARGET]
        assert await _filtering_cli(paths, [*fetch, focus]) == (0, "Focused summary\n", "")
        assert _endpoints(calls) == [_FETCH, _CHAT, _CHAT, _CHAT]
        assert _chat_models(calls) == ["judge", "safety", "focus_summary"]
        prompt = json.loads(calls[-1].content)["messages"][-1]["content"]
        assert focus in prompt and _BODY in prompt
        _assert_record(runtime, URLStatus.READY, _BODY)

        assert await _filtering_cli(paths, fetch) == (0, f"{_BODY}\n", "")
        assert len(calls) == 4


@pytest.mark.parametrize("enabled", [False, True], ids=["disabled-search", "unselected-search"])
async def test_only_selected_search_runs(paths: RuntimePaths, enabled: bool) -> None:
    calls: list[httpx.Request] = []
    item = {"url": _TARGET, "description": "Firecrawl abstract"}
    upstream = _transport(
        calls, {_FIRECRAWL: httpx.Response(200, json={"success": True, "data": {"web": [item]}})}
    )
    options = {
        "apify": {
            **_OPTIONS["apify"],
            "instances": web_fetch_instances("web_search", "web_fetch", web=enabled),
        }
    }
    async with _gateway(
        paths, upstream, web=("apify", "firecrawl"), web_options=options
    ) as runtime:
        selector = ["--providers", '{"firecrawl":[{"instance":"web"}]}'] if enabled else []
        assert await _search_rows(paths, *selector) == [
            {"type": "web", "url": _TARGET, "abstract": "Firecrawl abstract"}
        ]
        assert _endpoints(calls) == [_FIRECRAWL]
        _assert_record(runtime, URLStatus.NEED_FETCH)


async def test_disabled_fetch_makes_no_requests(paths: RuntimePaths) -> None:
    calls: list[httpx.Request] = []
    options = {
        "apify": {
            **_OPTIONS["apify"],
            "instances": web_fetch_instances("web_search", "web_fetch", fetch=False),
        }
    }
    async with _gateway(
        paths, _transport(calls, {}), web=("apify",), web_options=options
    ) as runtime:
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (
            1,
            "",
            "No fetch provider supports this URL\n",
        )
        _assert_record(runtime, URLStatus.NEED_FETCH)
        assert calls == []


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["search", "--keywords", "   "], "Search text must be a nonblank UTF-8 string"),
        (["fetch", "relative/path"], "URL must be a valid HTTP or HTTPS URL"),
    ],
    ids=["empty-query", "invalid-url"],
)
async def test_invalid_input_makes_no_requests(
    paths: RuntimePaths, args: list[str], message: str
) -> None:
    calls: list[httpx.Request] = []
    async with _gateway(paths, _transport(calls, {}), web=("apify",), web_options=_OPTIONS):
        assert await _filtering_cli(paths, args) == (1, "", f"{message}\n")
        assert calls == []
