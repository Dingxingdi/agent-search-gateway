import json
import logging
from pathlib import Path

import pytest

from agent_search_gateway.errors import ExecutionFailure
from agent_search_gateway.observability import DiagnosticText, SecretValue
from agent_search_gateway.providers.contracts import KeywordSearchHit, URLFetchCandidate
from agent_search_gateway.providers.web.apify import ApifyAdapter
from agent_search_gateway.providers.web.common import JsonRequester
from agent_search_gateway.url_normalization import normalize_url
from tests.support.http import RecordingJsonExecutor

_SEARCH_URL = "https://search.test/custom/path/?variant=native"
_FETCH_URL = "https://fetch.test/custom/path/"
_SEARCH_FIXTURE = Path(__file__).parents[2] / "fixtures/providers/apify/search.json"


def _adapter(executor: JsonRequester) -> ApifyAdapter:
    return ApifyAdapter(
        name="apify",
        search_api_url=_SEARCH_URL,
        fetch_api_url=_FETCH_URL,
        secret=SecretValue("member-token"),
        http_executor=executor,
    )


async def test_search_posts_query_only() -> None:
    executor = RecordingJsonExecutor([{"results": []}])
    query = "  雪，天气?! café  "
    await _adapter(executor).search(query)

    [request] = executor.requests
    assert (request.method, request.url, request.stage) == ("POST", _SEARCH_URL, "search")
    assert request.headers == {"Authorization": "Bearer member-token"}
    assert request.params is None
    assert request.json_body == {"query": query}


async def test_search_maps_only_ordered_metadata() -> None:
    payload = json.loads(_SEARCH_FIXTURE.read_text(encoding="utf-8"))
    hits = await _adapter(RecordingJsonExecutor([payload])).search("query")
    assert hits == [
        KeywordSearchHit("https://first.test/", "First", "First snippet"),
        KeywordSearchHit("https://second.test/", "Second", "Second snippet"),
    ]
    assert all(hit.content == hit.raw_content == "" for hit in hits)


@pytest.mark.parametrize(
    "metadata", [{}, {"title": None, "snippet": None}, {"title": "", "snippet": ""}]
)
async def test_search_optional_metadata(metadata: dict[str, object]) -> None:
    url = "https://result.test/"
    executor = RecordingJsonExecutor([{"results": [{"url": url, **metadata}]}])
    assert await _adapter(executor).search("q") == [KeywordSearchHit(url, "", "")]


@pytest.mark.parametrize(
    ("items", "hits", "reasons"),
    [
        ([], [], {}),
        (
            [
                {"url": "https://first.test/"},
                {},
                {"url": " "},
                {"url": 4},
                {"url": "https://bad.test/", "title": []},
                {"url": "https://bad.test/", "snippet": 0},
                False,
                {"url": "https://last.test/"},
            ],
            [
                KeywordSearchHit("https://first.test/", "", ""),
                KeywordSearchHit("https://last.test/", "", ""),
            ],
            {"missing_url": 2, "invalid_record": 4},
        ),
        ([None, {"url": None}], [], {"invalid_record": 1, "missing_url": 1}),
    ],
    ids=["empty", "mixed", "all-rejected"],
)
async def test_search_candidate_counts(
    items: list[object],
    hits: list[KeywordSearchHit],
    reasons: dict[str, int],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    executor = RecordingJsonExecutor([{"results": items}])
    assert await _adapter(executor).search("q") == hits
    assert len(executor.requests) == 1
    summaries = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "provider_candidates_summary"
    ]
    assert summaries == [
        {
            "provider": "apify",
            "stage": "search",
            "phase": "adapter",
            "received": len(items),
            "processed": len(items),
            "unprocessed": 0,
            "accepted": len(hits),
            "rejected": len(items) - len(hits),
            "rejection_counts": reasons,
            "rewritten": 0,
        }
    ]


@pytest.mark.parametrize(
    ("target", "original", "loaded", "status"),
    [
        ("https://origin.test/page", "https://origin.test/page", "https://origin.test/page", 200),
        ("https://origin.test", "https://origin.test/", "https://origin.test/", 299),
        ("https://origin.test/", "https://origin.test", "https://origin.test", 200),
        ("https://origin.test/page", "https://origin.test/page", "https://dest.test/", 200),
    ],
    ids=["normal", "root-slash", "root-no-slash", "redirect"],
)
async def test_fetch_matches_original_url(
    target: str, original: str, loaded: str, status: int
) -> None:
    payload = json.loads(_SEARCH_FIXTURE.with_name("fetch.json").read_text(encoding="utf-8"))
    payload.update(url=original, fetch={"loadedUrl": loaded, "httpStatusCode": status})
    executor = RecordingJsonExecutor([payload])
    candidate = await _adapter(executor).fetch(normalize_url(target))
    markdown = payload["markdown"]
    assert candidate == URLFetchCandidate(raw_content=markdown, content=markdown)
    [request] = executor.requests
    assert (request.method, request.url, request.stage) == ("POST", _FETCH_URL, "fetch")
    assert request.headers == {"Authorization": "Bearer member-token"}
    assert request.json_body == {"url": target, "formats": ["markdown"]}
    assert request.params is None


_TARGET = "https://origin.test/page"
_MISSING = object()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("root", []),
        ("markdown", _MISSING),
        ("markdown", None),
        ("markdown", "  "),
        ("markdown", 123),
        ("url", _MISSING),
        ("url", None),
        ("url", 4),
        ("url", " "),
        ("url", "relative/path"),
        ("url", "https://other.test/page"),
        ("fetch", _MISSING),
        ("fetch", []),
        ("fetch", {}),
        ("fetch", {"httpStatusCode": None}),
        ("fetch", {"httpStatusCode": True}),
        ("fetch", {"httpStatusCode": "200"}),
        ("fetch", {"httpStatusCode": 200.0}),
    ],
)
async def test_fetch_rejects_invalid_payload(field: str, value: object) -> None:
    root = json.loads(_SEARCH_FIXTURE.with_name("fetch.json").read_text(encoding="utf-8"))
    root["fetch"]["loadedUrl"] = _TARGET
    if value is _MISSING:
        del root[field]
    else:
        root[field] = value
    executor = RecordingJsonExecutor([value if field == "root" else root])
    with pytest.raises(ExecutionFailure) as caught:
        await _adapter(executor).fetch(normalize_url(_TARGET))
    assert caught.value.diagnostics["category"] == "invalid_envelope"
    assert len(executor.requests) == 1


@pytest.mark.parametrize("status", [199, 300, 404, 429, 503])
async def test_fetch_rejects_target_error_page(status: int) -> None:
    payload = {
        "url": _TARGET,
        "fetch": {"httpStatusCode": status},
        "markdown": "# Error page",
    }
    executor = RecordingJsonExecutor([payload])
    with pytest.raises(ExecutionFailure) as caught:
        await _adapter(executor).fetch(normalize_url(_TARGET))
    diagnostics = caught.value.diagnostics
    assert diagnostics["category"] == "provider_response"
    upstream = diagnostics["upstream_status"]
    assert isinstance(upstream, DiagnosticText) and upstream.text == str(status)
    assert len(executor.requests) == 1


async def test_fetch_vendor_error_precedes_url_validation() -> None:
    executor = RecordingJsonExecutor([{"error": {"type": "actor-error"}}])
    with pytest.raises(ExecutionFailure) as caught:
        await _adapter(executor).fetch(normalize_url(_TARGET))
    assert caught.value.diagnostics["category"] == "provider_response"
