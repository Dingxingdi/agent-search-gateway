import json
import logging
from pathlib import Path

import pytest

from agent_search_gateway.observability import SecretValue
from agent_search_gateway.providers.contracts import KeywordSearchHit
from agent_search_gateway.providers.web.apify import ApifyAdapter
from agent_search_gateway.providers.web.common import JsonRequester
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
