"""Run Apify Search and Fetch through the CLI and a private production daemon."""

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from agent_search_gateway.models import URLStatus
from agent_search_gateway.paths import RuntimePaths
from agent_search_gateway.runtime import Runtime
from agent_search_gateway.url_normalization import normalize_url
from tests.acceptance.test_gateway_workflows import _filtering_cli, _successful_path
from tests.acceptance.test_search_cost_arxiv_proxy_cli import (
    _CHAT,
    _chat_models,
    _gateway,
    _transport,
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


async def _search_rows(paths: RuntimePaths, *options: str) -> list[dict[str, str]]:
    path = _successful_path(await _filtering_cli(paths, ["keyword-search", _QUERY, *options]))
    assert path.parent == paths.results_dir
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


async def _fetch_and_check_cache(
    paths: RuntimePaths, runtime: Runtime, calls: list[httpx.Request]
) -> None:
    before = len(calls)
    args = ["url-fetch", _TARGET]
    assert await _filtering_cli(paths, args) == (0, f"{_BODY}\n", "")
    stages = calls[before:]
    assert [(r.method, str(r.url)) for r in stages] == [
        ("POST", _FETCH),
        ("POST", _CHAT),
        ("POST", _CHAT),
    ]
    assert json.loads(stages[0].content) == {"url": _TARGET, "formats": ["markdown"]}
    assert _chat_models(stages) == ["judge", "safety"]
    row = runtime.store.get(normalize_url(_TARGET))
    assert row is not None and row.status is URLStatus.READY
    assert (row.raw_content, row.content) == (_BODY, _BODY)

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
        results = await _search_rows(paths, "--provider", "apify")
        assert results == [
            {"url": _TARGET, "abstract": "Article abstract"},
            {"url": "https://article.test/other", "abstract": "Fallback title"},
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
        await asyncio.wait_for(barrier.wait(), timeout=1)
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
