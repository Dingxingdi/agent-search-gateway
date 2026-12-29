"""Offline DeepSeek CLI workflows through the production runtime and private daemon."""

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from agent_search_gateway.contracts.requests import SearchEntry, SearchRequest, URLFetchRequest
from agent_search_gateway.contracts.results import ErrorResponse, SuccessResponse
from agent_search_gateway.daemon.protocol import send_request
from agent_search_gateway.errors import UNAVAILABLE_MESSAGE, ErrorCode
from agent_search_gateway.fetch import workflow as fetch_module
from agent_search_gateway.runtime import Runtime
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.storage.url_store import URLRecord, URLStatus
from agent_search_gateway.url_normalization import normalize_url
from tests.acceptance.test_gateway_workflows import _filtering_cli, _successful_path
from tests.acceptance.test_search_cost_arxiv_proxy_cli import (
    _CHAT,
    _chat_models,
    _completion,
    _gateway,
    web_fetch_instances,
)

_SEARCH = "https://deepseek.test/v1/tools/search"
_FETCH = "https://deepseek.test/v1/tools/fetch"
_BACKUP_SEARCH = "https://deepseek-backup.test/v1/tools/search"
_BACKUP_FETCH = "https://deepseek-backup.test/v1/tools/fetch"
_PEER_SEARCH = "https://firecrawl.test/v2/search"
_PEER_FETCH = "https://firecrawl.test/v2/scrape"
_TARGET = "https://article.test/page"
_QUERY = 'article "sources"  -draft'
_ABSTRACT = "Article abstract"
_BODY = "\n# Article\n\nOriginal Markdown from the native Fetch endpoint.\n"
_NATURAL = " \n<h1>Article</h1><p>Natural Search body.</p>\n"
_CLEAN = "# Clean article\n\nReadable natural Search body."
_SAFE = {"judge": '{"ok":true}', "safety": '{"ok":true}'}


@pytest.fixture
def paths(tmp_path: Path) -> RuntimePaths:
    return RuntimePaths.from_home(tmp_path)


def _search_response(*rows: dict[str, object]) -> httpx.Response:
    # Escaped JSON lets malformed Unicode reach the adapter instead of failing in HTTPX.
    return httpx.Response(
        200,
        content=json.dumps({"results": rows}, ensure_ascii=True).encode("ascii"),
        headers={"Content-Type": "application/json"},
    )


def _fetch_response(body: str = _BODY) -> httpx.Response:
    # The documented native envelope has no returned URL.
    return httpx.Response(200, json={"title": "Article", "content": body})


def _peer_response(*rows: dict[str, object]) -> httpx.Response:
    return httpx.Response(200, json={"success": True, "data": {"web": rows}})


def _transport(
    calls: list[httpx.Request],
    responses: dict[str, httpx.Response],
    *,
    replies: dict[str, str] | None = None,
) -> httpx.MockTransport:
    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.method == "POST"
        endpoint = str(request.url)
        if endpoint == _CHAT:
            model = json.loads(request.content)["model"]
            assert replies is not None and model in replies
            return _completion(request, replies[model])
        assert endpoint in responses
        return responses[endpoint]

    return httpx.MockTransport(respond)


def _routes(calls: list[httpx.Request]) -> list[tuple[str, str]]:
    return [(request.method, str(request.url)) for request in calls]


def _record(runtime: Runtime, url: str = _TARGET) -> URLRecord:
    record = runtime.store.get(normalize_url(url))
    assert record is not None
    return record


async def _search_rows(
    paths: RuntimePaths, *options: str, query: str = _QUERY
) -> list[dict[str, str]]:
    path = _successful_path(await _filtering_cli(paths, ["search", "--keywords", query, *options]))
    assert path.parent == paths.results_dir
    text = path.read_bytes().decode("utf-8")
    rows = [json.loads(line) for line in text.splitlines()]
    assert all(set(row) == {"type", "url", "abstract"} for row in rows)
    return rows


def _member_options() -> dict[str, dict[str, object]]:
    return {
        "deepseek": {
            "credential_strategy": "fill_first",
            "credentials": [
                {"api_url": origin, "api_key_env": key, "max_concurrency": 1}
                for origin, key in (
                    ("https://deepseek.test", "PRIMARY"),
                    ("https://deepseek-backup.test", "BACKUP"),
                )
            ],
        }
    }


def _peer_fetch_response(body: str) -> httpx.Response:
    return httpx.Response(200, json={"success": True, "data": {"markdown": body}})


def _user_prompt(request: httpx.Request) -> str:
    prompt = json.loads(request.content)["messages"][-1]["content"]
    assert isinstance(prompt, str)
    return prompt


async def test_selected_search_only_dispatches_deepseek(paths: RuntimePaths) -> None:
    other = "https://article.test/snippet"
    titled = "https://article.test/title"
    calls: list[httpx.Request] = []
    upstream = _transport(
        calls,
        {
            _SEARCH: _search_response(
                {
                    "url": _TARGET,
                    "title": "Unused title",
                    "summary": f"  {_ABSTRACT}  ",
                    "snippet": "Shorter unused snippet",
                },
                {"url": other, "summary": " \t ", "snippet": "  Short abstract  "},
                {"url": titled, "summary": "", "snippet": " ", "title": "  Title fallback  "},
            )
        },
    )
    async with _gateway(paths, upstream, web=("firecrawl", "deepseek")) as runtime:
        results = await _search_rows(
            paths, "--providers", '{"deepseek":[{"instance":"web"}]}', query=f"  {_QUERY} \t"
        )
        assert results == [
            {"type": "web", "url": _TARGET, "abstract": _ABSTRACT},
            {"type": "web", "url": other, "abstract": "Short abstract"},
            {"type": "web", "url": titled, "abstract": "Title fallback"},
        ]
        assert _routes(calls) == [("POST", _SEARCH)]
        assert json.loads(calls[0].content) == {"query": _QUERY}
        for result in results:
            assert _record(runtime, result["url"]) == URLRecord(
                normalize_url(result["url"]), abstract=result["abstract"]
            )


@pytest.mark.parametrize(
    "web",
    [("deepseek", "firecrawl"), ("firecrawl", "deepseek")],
    ids=["deepseek-first", "peer-first"],
)
@pytest.mark.parametrize("failure", [None, "deepseek", "firecrawl"])
async def test_default_search_preserves_configured_order_and_partial_success(
    paths: RuntimePaths, web: tuple[str, ...], failure: str | None
) -> None:
    deepseek_url = "https://article.test/deepseek"
    peer_url = "https://article.test/peer"
    responses = {
        _SEARCH: _search_response(
            {"url": " HTTPS://ARTICLE.test/page ", "summary": "DeepSeek shared"},
            {"url": deepseek_url, "summary": "DeepSeek only"},
        ),
        _PEER_SEARCH: _peer_response(
            {"url": _TARGET, "description": "Peer shared"},
            {"url": peer_url, "description": "Peer only"},
        ),
    }
    if failure is not None:
        endpoint = _SEARCH if failure == "deepseek" else _PEER_SEARCH
        responses[endpoint] = httpx.Response(401, json={"error": {"code": "unauthorized"}})
    calls: list[httpx.Request] = []
    barrier = asyncio.Barrier(2)

    async def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.method == "POST"
        assert str(request.url) in responses
        # A provider cannot finish until its enabled peer has also dispatched.
        await asyncio.wait_for(barrier.wait(), timeout=5)
        return responses[str(request.url)]

    async with _gateway(paths, httpx.MockTransport(respond), web=web) as runtime:
        results = await _search_rows(paths)
        assert sorted(_routes(calls)) == sorted([("POST", _SEARCH), ("POST", _PEER_SEARCH)])
        by_endpoint = {str(request.url): json.loads(request.content) for request in calls}
        assert by_endpoint[_SEARCH] == {"query": _QUERY}
        assert by_endpoint[_PEER_SEARCH] == {
            "query": _QUERY,
            "sources": ["web"],
        }
        successful = [name for name in web if name != failure]
        first_abstract = "DeepSeek shared" if successful[0] == "deepseek" else "Peer shared"
        unique_rows = {
            "deepseek": {"type": "web", "url": deepseek_url, "abstract": "DeepSeek only"},
            "firecrawl": {"type": "web", "url": peer_url, "abstract": "Peer only"},
        }
        expected = [{"type": "web", "url": _TARGET, "abstract": first_abstract}]
        expected.extend(unique_rows[name] for name in successful)
        assert results == expected
        for result in expected:
            assert _record(runtime, result["url"]) == URLRecord(
                normalize_url(result["url"]), abstract=result["abstract"]
            )
        if failure is not None:
            assert runtime.store.get(normalize_url(unique_rows[failure]["url"])) is None


async def test_metadata_search_then_native_fetch_keeps_markdown_pair(paths: RuntimePaths) -> None:
    calls: list[httpx.Request] = []
    upstream = _transport(
        calls,
        {
            _SEARCH: _search_response({"url": _TARGET, "summary": _ABSTRACT}),
            _FETCH: _fetch_response(),
        },
        replies=_SAFE,
    )
    async with _gateway(paths, upstream, web=("deepseek",)) as runtime:
        assert await _search_rows(paths) == [{"type": "web", "url": _TARGET, "abstract": _ABSTRACT}]
        assert _record(runtime) == URLRecord(normalize_url(_TARGET), abstract=_ABSTRACT)
        assert _routes(calls) == [("POST", _SEARCH)]

        outcome = await _filtering_cli(paths, ["fetch", " HTTPS://ARTICLE.test/page "])
        assert outcome == (0, _BODY, "")
        assert _routes(calls) == [
            ("POST", _SEARCH),
            ("POST", _FETCH),
            ("POST", _CHAT),
            ("POST", _CHAT),
        ]
        assert json.loads(calls[1].content) == {"url": _TARGET}
        assert _chat_models(calls) == ["judge", "safety"]
        assert _record(runtime) == URLRecord(
            normalize_url(_TARGET),
            raw_content=_BODY,
            content=_BODY,
            abstract=_ABSTRACT,
            status=URLStatus.READY,
        )


async def test_natural_search_body_is_judged_cleaned_and_cached_without_fetch(
    paths: RuntimePaths,
) -> None:
    calls: list[httpx.Request] = []
    upstream = _transport(
        calls,
        {_SEARCH: _search_response({"url": _TARGET, "summary": _ABSTRACT, "content": _NATURAL})},
        replies={**_SAFE, "content_clean": _CLEAN},
    )
    async with _gateway(paths, upstream, web=("deepseek",)) as runtime:
        assert await _search_rows(paths) == [{"type": "web", "url": _TARGET, "abstract": _ABSTRACT}]
        assert _routes(calls) == [("POST", _SEARCH)]
        assert _record(runtime) == URLRecord(
            normalize_url(_TARGET),
            raw_content=_NATURAL,
            abstract=_ABSTRACT,
            status=URLStatus.NEED_JUDGE,
        )
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, f"{_CLEAN}\n", "")
        assert _routes(calls) == [("POST", _SEARCH)] + [("POST", _CHAT)] * 3
        assert _chat_models(calls) == ["judge", "content_clean", "safety"]
        assert json.loads(calls[1].content)["messages"][-1]["content"] == (
            f"Candidate content:\n{_NATURAL}"
        )
        assert json.loads(calls[2].content)["messages"][-1]["content"] == _NATURAL
        assert (
            json.loads(calls[3].content)["messages"][-1]["content"] == f"Final content:\n{_CLEAN}"
        )
        assert _record(runtime) == URLRecord(
            normalize_url(_TARGET),
            raw_content=_NATURAL,
            content=_CLEAN,
            abstract=_ABSTRACT,
            status=URLStatus.READY,
        )


async def test_duplicate_search_keeps_first_natural_pair_and_first_abstract(
    paths: RuntimePaths,
) -> None:
    replacement = "<p>Later Search must not replace the first cached body.</p>"
    updated_query = "updated article"
    calls: list[httpx.Request] = []
    replies = {**_SAFE, "content_clean": _CLEAN}

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.method == "POST"
        if str(request.url) == _SEARCH:
            query = json.loads(request.content)
            if query == {"query": _QUERY}:
                return _search_response(
                    {"url": _TARGET, "summary": _ABSTRACT, "content": _NATURAL},
                    {
                        "url": " HTTPS://ARTICLE.test/page ",
                        "summary": "Later duplicate abstract",
                        "content": replacement,
                    },
                )
            assert query == {"query": updated_query}
            return _search_response(
                {"url": _TARGET, "summary": "Updated abstract", "content": replacement}
            )
        assert str(request.url) == _CHAT
        model = json.loads(request.content)["model"]
        assert model in replies
        return _completion(request, replies[model])

    async with _gateway(paths, httpx.MockTransport(respond), web=("deepseek",)) as runtime:
        assert await _search_rows(paths) == [{"type": "web", "url": _TARGET, "abstract": _ABSTRACT}]
        admitted = URLRecord(
            normalize_url(_TARGET),
            raw_content=_NATURAL,
            abstract=_ABSTRACT,
            status=URLStatus.NEED_JUDGE,
        )
        assert _record(runtime) == admitted
        assert await _search_rows(paths, query=updated_query) == [
            {"type": "web", "url": _TARGET, "abstract": _ABSTRACT}
        ]
        assert _record(runtime) == admitted

        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, f"{_CLEAN}\n", "")
        ready = URLRecord(
            normalize_url(_TARGET),
            raw_content=_NATURAL,
            content=_CLEAN,
            abstract=_ABSTRACT,
            status=URLStatus.READY,
        )
        assert _record(runtime) == ready
        assert await _search_rows(paths, query=updated_query) == [
            {"type": "web", "url": _TARGET, "abstract": _ABSTRACT}
        ]
        assert _record(runtime) == ready
        assert _routes(calls) == [
            ("POST", _SEARCH),
            ("POST", _SEARCH),
            ("POST", _CHAT),
            ("POST", _CHAT),
            ("POST", _CHAT),
            ("POST", _SEARCH),
        ]
        assert _chat_models(calls) == ["judge", "content_clean", "safety"]
        assert json.loads(calls[2].content)["messages"][-1]["content"] == (
            f"Candidate content:\n{_NATURAL}"
        )


async def test_cached_cheap_check_fault_injection_discards_pair_before_native_fetch(
    paths: RuntimePaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Real Cheap Check only rejects blank text, which Search already drops. Inject a
    # cached-only predicate rejection to exercise recovery; the scheduler's check stays real.
    checks: list[str] = []

    def reject_cached(candidate: str) -> bool:
        checks.append(candidate)
        return False

    monkeypatch.setattr(fetch_module, "cheap_check", reject_cached)
    calls: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.method == "POST"
        endpoint = str(request.url)
        if endpoint == _SEARCH:
            return _search_response({"url": _TARGET, "summary": _ABSTRACT, "content": _NATURAL})
        if endpoint == _FETCH:
            assert _record(runtime) == URLRecord(normalize_url(_TARGET), abstract=_ABSTRACT)
            assert json.loads(request.content) == {"url": _TARGET}
            return _fetch_response()
        assert endpoint == _CHAT
        model = json.loads(request.content)["model"]
        assert model in _SAFE
        assert _NATURAL not in json.loads(request.content)["messages"][-1]["content"]
        return _completion(request, _SAFE[model])

    async with _gateway(paths, httpx.MockTransport(respond), web=("deepseek",)) as runtime:
        assert await _search_rows(paths) == [{"type": "web", "url": _TARGET, "abstract": _ABSTRACT}]
        assert _record(runtime) == URLRecord(
            normalize_url(_TARGET),
            raw_content=_NATURAL,
            abstract=_ABSTRACT,
            status=URLStatus.NEED_JUDGE,
        )
        assert checks == []
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, _BODY, "")
        assert checks == [_NATURAL]
        assert _routes(calls) == [
            ("POST", _SEARCH),
            ("POST", _FETCH),
            ("POST", _CHAT),
            ("POST", _CHAT),
        ]
        assert _chat_models(calls) == ["judge", "safety"]
        assert _record(runtime) == URLRecord(
            normalize_url(_TARGET),
            raw_content=_BODY,
            content=_BODY,
            abstract=_ABSTRACT,
            status=URLStatus.READY,
        )


async def test_natural_judge_rejection_discards_pair_before_native_fetch(
    paths: RuntimePaths,
) -> None:
    calls: list[httpx.Request] = []
    judged: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.method == "POST"
        endpoint = str(request.url)
        if endpoint == _SEARCH:
            return _search_response({"url": _TARGET, "summary": _ABSTRACT, "content": _NATURAL})
        if endpoint == _FETCH:
            assert _record(runtime) == URLRecord(normalize_url(_TARGET), abstract=_ABSTRACT)
            assert json.loads(request.content) == {"url": _TARGET}
            return _fetch_response()
        assert endpoint == _CHAT
        payload = json.loads(request.content)
        if payload["model"] == "judge":
            candidate = payload["messages"][-1]["content"]
            judged.append(candidate)
            if candidate == f"Candidate content:\n{_NATURAL}":
                assert _record(runtime).status is URLStatus.NEED_JUDGE
                return _completion(request, '{"ok":false,"reason":"not main content"}')
            assert candidate == f"Candidate content:\n{_BODY}"
            return _completion(request, '{"ok":true}')
        assert payload["model"] == "safety"
        assert payload["messages"][-1]["content"] == f"Final content:\n{_BODY}"
        return _completion(request, '{"ok":true}')

    async with _gateway(paths, httpx.MockTransport(respond), web=("deepseek",)) as runtime:
        assert await _search_rows(paths) == [{"type": "web", "url": _TARGET, "abstract": _ABSTRACT}]
        assert _record(runtime) == URLRecord(
            normalize_url(_TARGET),
            raw_content=_NATURAL,
            abstract=_ABSTRACT,
            status=URLStatus.NEED_JUDGE,
        )
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, _BODY, "")
        assert _routes(calls) == [
            ("POST", _SEARCH),
            ("POST", _CHAT),
            ("POST", _FETCH),
            ("POST", _CHAT),
            ("POST", _CHAT),
        ]
        assert judged == [f"Candidate content:\n{_NATURAL}", f"Candidate content:\n{_BODY}"]
        assert _chat_models(calls) == ["judge", "judge", "safety"]
        assert _record(runtime) == URLRecord(
            normalize_url(_TARGET),
            raw_content=_BODY,
            content=_BODY,
            abstract=_ABSTRACT,
            status=URLStatus.READY,
        )


@pytest.mark.parametrize("body", [" \t\n ", chr(0xD800)], ids=["blank", "unencodable"])
async def test_unusable_natural_body_keeps_metadata_and_requires_fetch(
    paths: RuntimePaths,
    body: str,
) -> None:
    calls: list[httpx.Request] = []
    upstream = _transport(
        calls,
        {
            _SEARCH: _search_response({"url": _TARGET, "summary": _ABSTRACT, "content": body}),
            _FETCH: _fetch_response(),
        },
        replies=_SAFE,
    )
    async with _gateway(paths, upstream, web=("deepseek",)) as runtime:
        assert await _search_rows(paths) == [{"type": "web", "url": _TARGET, "abstract": _ABSTRACT}]
        assert _record(runtime) == URLRecord(normalize_url(_TARGET), abstract=_ABSTRACT)
        assert _routes(calls) == [("POST", _SEARCH)]
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, _BODY, "")
        assert _routes(calls) == [
            ("POST", _SEARCH),
            ("POST", _FETCH),
            ("POST", _CHAT),
            ("POST", _CHAT),
        ]
        assert json.loads(calls[1].content) == {"url": _TARGET}
        assert _chat_models(calls) == ["judge", "safety"]
        assert _record(runtime) == URLRecord(
            normalize_url(_TARGET),
            raw_content=_BODY,
            content=_BODY,
            abstract=_ABSTRACT,
            status=URLStatus.READY,
        )


async def test_direct_fetch_creates_record_and_ready_fetch_reuses_it(paths: RuntimePaths) -> None:
    calls: list[httpx.Request] = []
    upstream = _transport(calls, {_FETCH: _fetch_response()}, replies=_SAFE)
    async with _gateway(paths, upstream, web=("deepseek",)) as runtime:
        assert runtime.store.get(normalize_url(_TARGET)) is None
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, _BODY, "")
        assert _routes(calls) == [("POST", _FETCH), ("POST", _CHAT), ("POST", _CHAT)]
        assert json.loads(calls[0].content) == {"url": _TARGET}
        assert _chat_models(calls) == ["judge", "safety"]
        ready = URLRecord(
            normalize_url(_TARGET),
            raw_content=_BODY,
            content=_BODY,
            status=URLStatus.READY,
        )
        assert _record(runtime) == ready

        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, _BODY, "")
        assert _routes(calls) == [("POST", _FETCH), ("POST", _CHAT), ("POST", _CHAT)]
        assert _record(runtime) == ready


async def test_focus_uses_cached_safe_content_without_replacing_full_body(
    paths: RuntimePaths,
) -> None:
    focused = "The article's main conclusion."
    calls: list[httpx.Request] = []
    upstream = _transport(
        calls,
        {_FETCH: _fetch_response()},
        replies={**_SAFE, "focus_summary": focused},
    )
    async with _gateway(paths, upstream, web=("deepseek",)) as runtime:
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, _BODY, "")
        ready = URLRecord(
            normalize_url(_TARGET),
            raw_content=_BODY,
            content=_BODY,
            status=URLStatus.READY,
        )
        assert _record(runtime) == ready
        assert await _filtering_cli(paths, ["fetch", _TARGET, "  main conclusion  "]) == (
            0,
            f"{focused}\n",
            "",
        )
        assert _routes(calls) == [
            ("POST", _FETCH),
            ("POST", _CHAT),
            ("POST", _CHAT),
            ("POST", _CHAT),
        ]
        assert _chat_models(calls) == ["judge", "safety", "focus_summary"]
        assert json.loads(calls[-1].content)["messages"][-1]["content"] == (
            f"Focus: main conclusion\n\nPage content:\n{_BODY}"
        )
        assert _record(runtime) == ready
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, _BODY, "")
        assert len(calls) == 4
        assert _record(runtime) == ready


async def test_search_rewrites_absolute_wrapper_and_individually_rejects_bad_wrapper(
    paths: RuntimePaths,
) -> None:
    wrapper = "https://www.google.com/goto?url=https%3A%2F%2FARTICLE.test%2Fpage"
    invalid = "https://google.com/goto?url=not-a-valid-destination"
    sibling = "https://article.test/sibling"
    calls: list[httpx.Request] = []
    upstream = _transport(
        calls,
        {
            _SEARCH: _search_response(
                {"url": wrapper, "summary": _ABSTRACT},
                {"url": invalid, "summary": "Rejected wrapper"},
                {"url": sibling, "title": "Sibling title"},
            )
        },
    )
    async with _gateway(paths, upstream, web=("deepseek",)) as runtime:
        assert await _search_rows(paths) == [
            {"type": "web", "url": _TARGET, "abstract": _ABSTRACT},
            {"type": "web", "url": sibling, "abstract": "Sibling title"},
        ]
        assert _routes(calls) == [("POST", _SEARCH)]
        assert json.loads(calls[0].content) == {"query": _QUERY}
        assert _record(runtime) == URLRecord(normalize_url(_TARGET), abstract=_ABSTRACT)
        assert _record(runtime, sibling) == URLRecord(
            normalize_url(sibling), abstract="Sibling title"
        )
        assert runtime.store.get(normalize_url(wrapper)) is None
        assert runtime.store.get(normalize_url(invalid)) is None


@pytest.mark.parametrize("invalid_url", ["/relative/page", "https:///missing-host"])
async def test_search_ordinary_invalid_url_fails_whole_pipeline_but_keeps_peer(
    paths: RuntimePaths,
    invalid_url: str,
) -> None:
    later = "https://article.test/later"
    peer = "https://article.test/peer"
    calls: list[httpx.Request] = []
    upstream = _transport(
        calls,
        {
            _SEARCH: _search_response(
                {"url": _TARGET, "summary": _ABSTRACT, "content": _NATURAL},
                {"url": invalid_url, "summary": "Nonempty abstract reaches normalization"},
                {"url": later, "summary": "Later valid sibling"},
            ),
            _PEER_SEARCH: _peer_response({"url": peer, "description": "Independent peer result"}),
        },
    )
    async with _gateway(paths, upstream, web=("deepseek", "firecrawl")) as runtime:
        assert await _search_rows(paths) == [
            {"type": "web", "url": peer, "abstract": "Independent peer result"}
        ]
        assert sorted(_routes(calls)) == sorted([("POST", _SEARCH), ("POST", _PEER_SEARCH)])
        assert runtime.store.get(normalize_url(_TARGET)) is None
        assert runtime.store.get(normalize_url(later)) is None
        assert _record(runtime, peer) == URLRecord(
            normalize_url(peer), abstract="Independent peer result"
        )


@pytest.mark.parametrize("field", ["url", "title", "summary", "snippet"])
async def test_search_rejects_unencodable_projected_metadata_and_writes_valid_utf8(
    paths: RuntimePaths,
    field: str,
) -> None:
    rejected_url = "https://article.test/rejected"
    bad: dict[str, object] = {"url": rejected_url, "title": "Bad", "summary": "Bad abstract"}
    if field == "url":
        rejected_url += chr(0xD800)
        bad[field] = rejected_url
    else:
        bad[field] = chr(0xD800)
    if field == "snippet":
        bad["summary"] = ""
    sibling = "https://article.test/unicode"
    calls: list[httpx.Request] = []
    upstream = _transport(
        calls,
        {
            _SEARCH: _search_response(
                # Only projected metadata is validated; the selected summary is usable.
                {"url": _TARGET, "summary": "  有效摘要 résumé  ", "snippet": chr(0xD800)},
                bad,
                {"url": sibling, "title": "  Τίτλος  "},
            )
        },
    )
    async with _gateway(paths, upstream, web=("deepseek",)) as runtime:
        assert await _search_rows(paths) == [
            {"type": "web", "url": _TARGET, "abstract": "有效摘要 résumé"},
            {"type": "web", "url": sibling, "abstract": "Τίτλος"},
        ]
        assert _routes(calls) == [("POST", _SEARCH)]
        assert _record(runtime) == URLRecord(normalize_url(_TARGET), abstract="有效摘要 résumé")
        assert _record(runtime, sibling) == URLRecord(normalize_url(sibling), abstract="Τίτλος")
        assert runtime.store.get(normalize_url(rejected_url)) is None


async def test_selection_search_only_does_not_enable_native_fetch(paths: RuntimePaths) -> None:
    calls: list[httpx.Request] = []
    upstream = _transport(
        calls,
        {_SEARCH: _search_response({"url": _TARGET, "summary": _ABSTRACT})},
    )
    async with _gateway(
        paths,
        upstream,
        web=("deepseek",),
        web_options={
            "deepseek": {"instances": web_fetch_instances("search", "fetch", fetch=False)}
        },
    ) as runtime:
        assert await _search_rows(paths, "--providers", '{"deepseek":[{"instance":"web"}]}') == [
            {"type": "web", "url": _TARGET, "abstract": _ABSTRACT}
        ]
        error = ErrorResponse(
            ErrorCode.NO_URL_FETCH_PROVIDERS, "No fetch provider supports this URL"
        )
        assert await send_request(paths.socket_file, URLFetchRequest(_TARGET, None)) == error
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (1, "", f"{error.message}\n")
        assert _routes(calls) == [("POST", _SEARCH)]
        assert _record(runtime) == URLRecord(normalize_url(_TARGET), abstract=_ABSTRACT)


async def test_selection_fetch_only_does_not_enable_search(paths: RuntimePaths) -> None:
    calls: list[httpx.Request] = []
    upstream = _transport(calls, {_FETCH: _fetch_response()}, replies=_SAFE)
    async with _gateway(
        paths,
        upstream,
        web=("deepseek",),
        web_options={"deepseek": {"instances": web_fetch_instances("search", "fetch", web=False)}},
    ) as runtime:
        error = ErrorResponse(ErrorCode.BAD_REQUEST, "Search selector has no enabled match")
        assert await _filtering_cli(
            paths,
            ["search", "--keywords", _QUERY, "--providers", '{"deepseek":[{"instance":"web"}]}'],
        ) == (1, "", f"{error.message} Use 'asg status' to check instance names.\n")
        assert (
            await send_request(
                paths.socket_file,
                SearchRequest(
                    keywords=(_QUERY,), providers={"deepseek": (SearchEntry(instance="web"),)}
                ),
            )
            == error
        )
        assert calls == []
        assert runtime.store.get(normalize_url(_TARGET)) is None

        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, _BODY, "")
        assert _routes(calls) == [("POST", _FETCH), ("POST", _CHAT), ("POST", _CHAT)]
        assert json.loads(calls[0].content) == {"url": _TARGET}
        assert _chat_models(calls) == ["judge", "safety"]
        assert _record(runtime) == URLRecord(
            normalize_url(_TARGET),
            raw_content=_BODY,
            content=_BODY,
            status=URLStatus.READY,
        )


async def test_selection_both_disabled_dispatches_neither_stage(paths: RuntimePaths) -> None:
    calls: list[httpx.Request] = []
    async with _gateway(
        paths,
        _transport(calls, {}),
        web=("deepseek",),
        include_chat_web=True,
        web_options={
            "deepseek": {
                "instances": web_fetch_instances("search", "fetch", web=False, fetch=False)
            }
        },
    ) as runtime:
        assert await send_request(
            paths.socket_file, SearchRequest(keywords=(_QUERY,))
        ) == ErrorResponse(
            ErrorCode.NO_SEARCH_PROVIDERS,
            "No enabled search provider can use the supplied inputs and selection.",
        )
        assert await send_request(
            paths.socket_file, URLFetchRequest(_TARGET, None)
        ) == ErrorResponse(ErrorCode.NO_URL_FETCH_PROVIDERS, "No fetch provider supports this URL")
        assert calls == []
        assert _record(runtime) == URLRecord(normalize_url(_TARGET))
        assert not tuple(paths.results_dir.glob("*.jsonl"))


async def test_selection_explicit_disabled_deepseek_does_not_query_enabled_peer(
    paths: RuntimePaths,
) -> None:
    calls: list[httpx.Request] = []
    upstream = _transport(
        calls,
        {_PEER_SEARCH: _peer_response({"url": _TARGET, "description": "Peer abstract"})},
    )
    async with _gateway(
        paths,
        upstream,
        web=("deepseek", "firecrawl"),
        web_options={"deepseek": {"instances": web_fetch_instances("search", "fetch", web=False)}},
    ) as runtime:
        error = ErrorResponse(ErrorCode.BAD_REQUEST, "Search selector has no enabled match")
        assert await _filtering_cli(
            paths,
            ["search", "--keywords", _QUERY, "--providers", '{"deepseek":[{"instance":"web"}]}'],
        ) == (1, "", f"{error.message} Use 'asg status' to check instance names.\n")
        assert (
            await send_request(
                paths.socket_file,
                SearchRequest(
                    keywords=(_QUERY,), providers={"deepseek": (SearchEntry(instance="web"),)}
                ),
            )
            == error
        )
        assert calls == []
        assert runtime.store.get(normalize_url(_TARGET)) is None

        assert await _search_rows(paths) == [
            {"type": "web", "url": _TARGET, "abstract": "Peer abstract"}
        ]
        assert _routes(calls) == [("POST", _PEER_SEARCH)]
        assert _record(runtime) == URLRecord(normalize_url(_TARGET), abstract="Peer abstract")


@pytest.mark.parametrize("query", ["", " \t\n "], ids=["empty", "whitespace"])
async def test_selection_blank_search_input_never_dispatches(
    paths: RuntimePaths, query: str
) -> None:
    calls: list[httpx.Request] = []
    async with _gateway(
        paths,
        _transport(calls, {}),
        web=("deepseek", "firecrawl"),
    ) as runtime:
        error = ErrorResponse(ErrorCode.BAD_REQUEST, "Search text must be a nonblank UTF-8 string")
        assert await _filtering_cli(
            paths,
            ["search", "--keywords", query, "--providers", '{"deepseek":[{"instance":"web"}]}'],
        ) == (
            1,
            "",
            f"{error.message}\n",
        )
        assert (
            await send_request(
                paths.socket_file,
                SearchRequest(
                    keywords=(query,), providers={"deepseek": (SearchEntry(instance="web"),)}
                ),
            )
            == error
        )
        assert calls == []
        assert runtime.store.get(normalize_url(_TARGET)) is None
        assert not tuple(paths.results_dir.glob("*.jsonl"))


@pytest.mark.parametrize("url", ["", " \t\n "], ids=["empty", "whitespace"])
async def test_selection_blank_fetch_input_never_dispatches(paths: RuntimePaths, url: str) -> None:
    calls: list[httpx.Request] = []
    async with _gateway(
        paths,
        _transport(calls, {}),
        web=("deepseek", "firecrawl"),
    ) as runtime:
        error = ErrorResponse(ErrorCode.INVALID_URL, "URL must be a valid HTTP or HTTPS URL")
        assert await _filtering_cli(paths, ["fetch", url]) == (1, "", f"{error.message}\n")
        assert await send_request(paths.socket_file, URLFetchRequest(url, None)) == error
        assert calls == []
        assert runtime.store.get(normalize_url(_TARGET)) is None
        assert not tuple(paths.results_dir.glob("*.jsonl"))


@pytest.mark.parametrize("selected", [False, True], ids=["default", "explicit"])
async def test_selection_overlong_deepseek_only_query_fails_before_http(
    paths: RuntimePaths,
    selected: bool,
) -> None:
    query = "x" * 129
    calls: list[httpx.Request] = []
    async with _gateway(paths, _transport(calls, {}), web=("deepseek",)) as runtime:
        args = ["search", "--keywords", query]
        if selected:
            args.extend(["--providers", '{"deepseek":[{"instance":"web"}]}'])
        error = ErrorResponse(ErrorCode.ALL_PROVIDERS_FAILED, "All search providers failed")
        assert await _filtering_cli(paths, args) == (1, "", f"{error.message}\n")
        assert (
            await send_request(
                paths.socket_file,
                SearchRequest(
                    keywords=(query,),
                    providers={"deepseek": (SearchEntry(instance="web"),)} if selected else None,
                ),
            )
            == error
        )
        assert calls == []
        assert runtime.store.get(normalize_url(_TARGET)) is None
        assert not tuple(paths.results_dir.glob("*.jsonl"))


@pytest.mark.parametrize("selected_peer", [False, True], ids=["fanout", "selected-peer"])
async def test_selection_overlong_query_leaves_enabled_peer_usable(
    paths: RuntimePaths,
    selected_peer: bool,
) -> None:
    query = "x" * 129
    calls: list[httpx.Request] = []
    upstream = _transport(
        calls,
        {_PEER_SEARCH: _peer_response({"url": _TARGET, "description": "Peer abstract"})},
    )
    async with _gateway(paths, upstream, web=("deepseek", "firecrawl")) as runtime:
        options = ["--providers", '{"firecrawl":[{"instance":"web"}]}'] if selected_peer else []
        assert await _search_rows(paths, *options, query=query) == [
            {"type": "web", "url": _TARGET, "abstract": "Peer abstract"}
        ]
        assert _routes(calls) == [("POST", _PEER_SEARCH)]
        assert json.loads(calls[0].content) == {
            "query": query,
            "sources": ["web"],
        }
        assert _record(runtime) == URLRecord(normalize_url(_TARGET), abstract="Peer abstract")


@pytest.mark.parametrize("failure", ["http", "error-envelope", "malformed-envelope"])
async def test_search_member_fallback_admits_only_successful_data(
    paths: RuntimePaths, failure: str
) -> None:
    failed_url = "https://article.test/failed-member"
    failed_row = {"url": failed_url, "summary": "Failed abstract", "content": "Failed body"}
    primary = {
        "http": httpx.Response(401, json={"results": [failed_row]}),
        "error-envelope": httpx.Response(
            200, json={"results": [failed_row], "error": {"code": "invalid_api_key"}}
        ),
        "malformed-envelope": httpx.Response(200, json={"results": {"row": failed_row}}),
    }[failure]
    calls: list[httpx.Request] = []
    upstream = _transport(
        calls,
        {
            _SEARCH: primary,
            _BACKUP_SEARCH: _search_response(
                {"url": _TARGET, "summary": _ABSTRACT, "content": _NATURAL}
            ),
        },
    )
    async with _gateway(
        paths,
        upstream,
        web=("deepseek",),
        environ={"PRIMARY": "first", "BACKUP": "second"},
        web_options=_member_options(),
    ) as runtime:
        assert await _search_rows(paths, "--providers", '{"deepseek":[{"instance":"web"}]}') == [
            {"type": "web", "url": _TARGET, "abstract": _ABSTRACT}
        ]
        assert _routes(calls) == [("POST", _SEARCH), ("POST", _BACKUP_SEARCH)]
        assert [json.loads(request.content) for request in calls] == [{"query": _QUERY}] * 2
        assert [request.headers["authorization"] for request in calls] == [
            "Bearer first",
            "Bearer second",
        ]
        assert _chat_models(calls) == []
        assert runtime.store.get(normalize_url(failed_url)) is None
        assert _record(runtime) == URLRecord(
            normalize_url(_TARGET),
            raw_content=_NATURAL,
            abstract=_ABSTRACT,
            status=URLStatus.NEED_JUDGE,
        )


@pytest.mark.parametrize("failure", ["http", "error-envelope", "malformed-envelope"])
async def test_fetch_member_fallback_precedes_eligible_peer(
    paths: RuntimePaths, failure: str
) -> None:
    failed_body = "# Failed member body must stay out"
    primary = {
        "http": httpx.Response(401, json={"content": failed_body}),
        "error-envelope": httpx.Response(
            200, json={"content": failed_body, "error": {"code": "invalid_api_key"}}
        ),
        "malformed-envelope": httpx.Response(200, json={"content": [failed_body]}),
    }[failure]
    calls: list[httpx.Request] = []
    upstream = _transport(
        calls,
        {
            _FETCH: primary,
            _BACKUP_FETCH: _fetch_response(),
            _PEER_FETCH: _peer_fetch_response("# Unused peer body"),
        },
        replies=_SAFE,
    )
    async with _gateway(
        paths,
        upstream,
        web=("firecrawl", "deepseek"),
        environ={"PRIMARY": "first", "BACKUP": "second"},
        web_options=_member_options(),
        fetch_order=["deepseek", "firecrawl"],
    ) as runtime:
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, _BODY, "")
        assert _routes(calls) == [
            ("POST", _FETCH),
            ("POST", _BACKUP_FETCH),
            ("POST", _CHAT),
            ("POST", _CHAT),
        ]
        assert [json.loads(request.content) for request in calls[:2]] == [{"url": _TARGET}] * 2
        assert [request.headers["authorization"] for request in calls[:2]] == [
            "Bearer first",
            "Bearer second",
        ]
        assert _chat_models(calls) == ["judge", "safety"]
        assert [_user_prompt(request) for request in calls[2:]] == [
            f"Candidate content:\n{_BODY}",
            f"Final content:\n{_BODY}",
        ]
        assert _record(runtime) == URLRecord(
            normalize_url(_TARGET), raw_content=_BODY, content=_BODY, status=URLStatus.READY
        )


@pytest.mark.parametrize("outcome", ["empty", "partial", "all-rejected"])
async def test_successful_search_does_not_rotate_members(paths: RuntimePaths, outcome: str) -> None:
    rejected_url = "https://article.test/malformed"
    sibling = "https://article.test/sibling"
    backup_url = "https://article.test/backup"
    rows: list[dict[str, object]] = []
    if outcome != "empty":
        rows = [
            {"title": "Missing URL"},
            {"url": rejected_url, "summary": 42},
            {"url": " \t ", "summary": "Blank URL"},
        ]
    if outcome == "partial":
        rows.insert(0, {"url": _TARGET, "summary": _ABSTRACT})
        rows.append({"url": sibling, "title": "Surviving sibling"})
    calls: list[httpx.Request] = []
    upstream = _transport(
        calls,
        {
            _SEARCH: _search_response(*rows),
            _BACKUP_SEARCH: _search_response({"url": backup_url, "summary": "Unused backup"}),
        },
    )
    async with _gateway(
        paths,
        upstream,
        web=("deepseek",),
        environ={"PRIMARY": "first", "BACKUP": "second"},
        web_options=_member_options(),
    ) as runtime:
        expected = (
            [
                {"type": "web", "url": _TARGET, "abstract": _ABSTRACT},
                {"type": "web", "url": sibling, "abstract": "Surviving sibling"},
            ]
            if outcome == "partial"
            else []
        )
        assert (
            await _search_rows(paths, "--providers", '{"deepseek":[{"instance":"web"}]}')
            == expected
        )
        assert _routes(calls) == [("POST", _SEARCH)]
        assert json.loads(calls[0].content) == {"query": _QUERY}
        assert calls[0].headers["authorization"] == "Bearer first"
        for result in expected:
            assert _record(runtime, result["url"]) == URLRecord(
                normalize_url(result["url"]), abstract=result["abstract"]
            )
        if outcome != "partial":
            assert runtime.store.get(normalize_url(_TARGET)) is None
            assert runtime.store.get(normalize_url(sibling)) is None
        assert runtime.store.get(normalize_url(rejected_url)) is None
        assert runtime.store.get(normalize_url(backup_url)) is None


@pytest.mark.parametrize(
    "failure", ["forbidden", "not-found", "blank", "malformed", "judge-rejection"]
)
async def test_fetch_provider_fallback_keeps_url_retryable_until_peer_succeeds(
    paths: RuntimePaths, failure: str
) -> None:
    failed_body = "# Rejected DeepSeek article"
    accepted_body = "# Accepted peer article\n\nReadable Markdown from Firecrawl."
    primary = {
        "forbidden": httpx.Response(403, json={"content": failed_body}),
        "not-found": httpx.Response(404, json={"content": failed_body}),
        "blank": _fetch_response(" \t\n "),
        "malformed": httpx.Response(200, json={"content": [failed_body]}),
        "judge-rejection": _fetch_response(failed_body),
    }[failure]
    calls: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.method == "POST"
        endpoint = str(request.url)
        if endpoint == _FETCH:
            return primary
        if endpoint == _PEER_FETCH:
            assert _record(runtime) == URLRecord(normalize_url(_TARGET))
            return _peer_fetch_response(accepted_body)
        assert endpoint == _CHAT
        model = json.loads(request.content)["model"]
        prompt = _user_prompt(request)
        if model == "judge":
            if failure == "judge-rejection" and prompt == f"Candidate content:\n{failed_body}":
                return _completion(request, '{"ok":false}')
            assert prompt == f"Candidate content:\n{accepted_body}"
        else:
            assert model == "safety"
            assert prompt == f"Final content:\n{accepted_body}"
        return _completion(request, _SAFE[model])

    async with _gateway(
        paths,
        httpx.MockTransport(respond),
        web=("firecrawl", "deepseek"),
        environ={"PRIMARY": "first", "BACKUP": "second"},
        web_options=_member_options() if failure == "judge-rejection" else None,
        fetch_order=["deepseek", "firecrawl"],
    ) as runtime:
        assert [key.provider for key in runtime.bindings.fetch_view] == [
            "deepseek",
            "firecrawl",
        ]
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (
            0,
            f"{accepted_body}\n",
            "",
        )
        rejected = failure == "judge-rejection"
        assert _routes(calls) == (
            [("POST", _FETCH)]
            + ([("POST", _CHAT)] if rejected else [])
            + [("POST", _PEER_FETCH), ("POST", _CHAT), ("POST", _CHAT)]
        )
        web_calls = [request for request in calls if str(request.url) != _CHAT]
        assert [json.loads(request.content) for request in web_calls] == [
            {"url": _TARGET},
            {"url": _TARGET},
        ]
        assert _chat_models(calls) == (["judge"] if rejected else []) + ["judge", "safety"]
        assert _record(runtime) == URLRecord(
            normalize_url(_TARGET),
            raw_content=accepted_body,
            content=accepted_body,
            status=URLStatus.READY,
        )


@pytest.mark.parametrize("failure", ["http", "blank", "malformed"])
async def test_fetch_execution_exhaustion_preserves_need_fetch_for_retry(
    paths: RuntimePaths, failure: str
) -> None:
    responses = {
        "http": {
            _FETCH: httpx.Response(403, json={"content": "Rejected DeepSeek body"}),
            _PEER_FETCH: httpx.Response(
                401, json={"success": True, "data": {"markdown": "Rejected peer body"}}
            ),
        },
        "blank": {_FETCH: _fetch_response(" \t\n "), _PEER_FETCH: _peer_fetch_response(" \t\n ")},
        "malformed": {
            _FETCH: httpx.Response(200, json={"content": []}),
            _PEER_FETCH: httpx.Response(200, json={"success": True, "data": []}),
        },
    }[failure]
    calls: list[httpx.Request] = []
    error = ErrorResponse(ErrorCode.ALL_PROVIDERS_FAILED, "All URL fetch provider pipelines failed")
    async with _gateway(
        paths,
        _transport(calls, responses),
        web=("firecrawl", "deepseek"),
        fetch_order=["deepseek", "firecrawl"],
    ) as runtime:
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (1, "", f"{error.message}\n")
        assert _routes(calls) == [("POST", _FETCH), ("POST", _PEER_FETCH)]
        assert _record(runtime) == URLRecord(normalize_url(_TARGET))

        assert await send_request(paths.socket_file, URLFetchRequest(_TARGET)) == error
        assert _routes(calls) == [("POST", _FETCH), ("POST", _PEER_FETCH)] * 2
        assert [json.loads(request.content) for request in calls] == [
            {"url": _TARGET},
            {"url": _TARGET},
        ] * 2
        assert _chat_models(calls) == []
        assert _record(runtime) == URLRecord(normalize_url(_TARGET))


@pytest.mark.parametrize("peer_outcome", ["rejected", "execution-failure"])
async def test_fetch_semantic_exhaustion_caches_unavailable(
    paths: RuntimePaths, peer_outcome: str
) -> None:
    rejected_body = "# Rejected DeepSeek candidate"
    peer_body = "# Rejected peer candidate"
    calls: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.method == "POST"
        endpoint = str(request.url)
        if endpoint == _FETCH:
            return _fetch_response(rejected_body)
        if endpoint == _PEER_FETCH:
            assert _record(runtime) == URLRecord(normalize_url(_TARGET))
            if peer_outcome == "execution-failure":
                return httpx.Response(401, json={"error": "peer failure"})
            return _peer_fetch_response(peer_body)
        assert endpoint == _CHAT
        assert json.loads(request.content)["model"] == "judge"
        assert _user_prompt(request) in {
            f"Candidate content:\n{rejected_body}",
            f"Candidate content:\n{peer_body}",
        }
        return _completion(request, '{"ok":false}')

    async with _gateway(
        paths,
        httpx.MockTransport(respond),
        web=("firecrawl", "deepseek"),
        environ={"PRIMARY": "first", "BACKUP": "second"},
        web_options=_member_options(),
        fetch_order=["deepseek", "firecrawl"],
    ) as runtime:
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (
            0,
            f"{UNAVAILABLE_MESSAGE}\n",
            "",
        )
        peer_rejected = peer_outcome == "rejected"
        expected_routes = [("POST", _FETCH), ("POST", _CHAT), ("POST", _PEER_FETCH)]
        if peer_rejected:
            expected_routes.append(("POST", _CHAT))
        assert _routes(calls) == expected_routes
        assert json.loads(calls[0].content) == {"url": _TARGET}
        assert json.loads(calls[2].content) == {"url": _TARGET}
        assert _chat_models(calls) == ["judge"] * (2 if peer_rejected else 1)
        assert _user_prompt(calls[1]) == f"Candidate content:\n{rejected_body}"
        if peer_rejected:
            assert _user_prompt(calls[3]) == f"Candidate content:\n{peer_body}"
        unavailable = URLRecord(normalize_url(_TARGET), status=URLStatus.UNAVAILABLE)
        assert _record(runtime) == unavailable

        assert await send_request(paths.socket_file, URLFetchRequest(_TARGET)) == SuccessResponse(
            UNAVAILABLE_MESSAGE
        )
        for options in ([], ["main conclusion"]):
            assert await _filtering_cli(paths, ["fetch", _TARGET, *options]) == (
                0,
                f"{UNAVAILABLE_MESSAGE}\n",
                "",
            )
        assert _routes(calls) == expected_routes
        assert _record(runtime) == unavailable


@pytest.mark.parametrize("failure", ["execution", "protocol"])
async def test_judge_failure_stops_member_and_provider_fallback(
    paths: RuntimePaths, failure: str
) -> None:
    calls: list[httpx.Request] = []
    responses = {
        _FETCH: _fetch_response(),
        _BACKUP_FETCH: _fetch_response("# Unused backup member"),
        _PEER_FETCH: _peer_fetch_response("# Unused peer"),
    }

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.method == "POST"
        endpoint = str(request.url)
        if endpoint != _CHAT:
            return responses[endpoint]
        assert json.loads(request.content)["model"] == "judge"
        assert _user_prompt(request) == f"Candidate content:\n{_BODY}"
        if failure == "execution":
            return httpx.Response(503, json={"error": {"code": "busy"}})
        return _completion(request, "invalid JSON")

    error = (
        ErrorResponse(ErrorCode.ALL_PROVIDERS_FAILED, "chat/llm: HTTP status 503")
        if failure == "execution"
        else ErrorResponse(ErrorCode.PROTOCOL_ERROR, "chat/llm: content was not valid JSON")
    )
    async with _gateway(
        paths,
        httpx.MockTransport(respond),
        web=("firecrawl", "deepseek"),
        environ={"PRIMARY": "first", "BACKUP": "second"},
        web_options=_member_options(),
        fetch_order=["deepseek", "firecrawl"],
    ) as runtime:
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (1, "", f"{error.message}\n")
        assert _routes(calls) == [("POST", _FETCH), ("POST", _CHAT)]
        assert _record(runtime) == URLRecord(normalize_url(_TARGET))

        assert await send_request(paths.socket_file, URLFetchRequest(_TARGET)) == error
        assert _routes(calls) == [("POST", _FETCH), ("POST", _CHAT)] * 2
        assert [json.loads(calls[index].content) for index in (0, 2)] == [{"url": _TARGET}] * 2
        assert _chat_models(calls) == ["judge", "judge"]
        assert _record(runtime) == URLRecord(normalize_url(_TARGET))
