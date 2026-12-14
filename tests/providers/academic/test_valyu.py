import asyncio
import json
import logging
from datetime import date
from pathlib import Path

import httpx
import pytest

from agent_search_gateway.academic.aggregator import PaperAggregator
from agent_search_gateway.errors import ErrorCode, ProtocolFailure
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.providers.academic import valyu
from agent_search_gateway.providers.academic.valyu import ValyuProvider
from agent_search_gateway.providers.contracts import PaperSearchHit
from agent_search_gateway.providers.response import ResponseContext
from tests.support.academic_diagnostics import (
    academic_response,
    assert_candidate_counts,
    assert_private_payload_absent,
    assert_response_classification,
    event_fields,
)
from tests.support.http import RecordedRequest, RecordingJsonExecutor

FIXTURE = Path(__file__).parents[2] / "fixtures/providers/valyu/paper_search.json"
PAPER_URL = "https://doi.org/10.1000/valyu.example"
API_KEY = SecretValue("test-value")


async def test_valyu_paper_search_posts_academic_only_request() -> None:
    executor = RecordingJsonExecutor([json.loads(FIXTURE.read_text())])
    query = "  scholarly naïve search  "
    provider = ValyuProvider(
        executor=executor, api_key=API_KEY, api_url="https://example.test/proxy/"
    )
    hits = await provider.search(query)

    assert executor.requests == [
        RecordedRequest(
            method="POST",
            url="https://example.test/proxy/v1/search",
            stage="paper_search",
            headers={"X-API-Key": API_KEY.reveal()},
            params=None,
            json_body={
                "query": query,
                "search_type": "proprietary",
                "included_sources": ["academic"],
                "max_num_results": 10,
                "response_length": 1000,
            },
            response_mode="json",
        )
    ]
    assert hits == [
        PaperSearchHit(
            source="valyu",
            source_id=PAPER_URL,
            title="An illustrative paper",
            doi="10.1000/valyu.example",
            url=PAPER_URL,
        )
    ]
    (record,) = PaperAggregator(["valyu"]).aggregate(hits)
    assert record.title == hits[0].title


@pytest.mark.parametrize(
    "item",
    [
        None,
        {},
        {"source_type": None},
        {"source_type": "book"},
        {"source_type": "patent"},
        {"source_type": "financial"},
        {"source_type": "web"},
        {"source_type": "paper", "source": "web"},
    ],
)
async def test_requires_paper_classification(
    caplog: pytest.LogCaptureFixture, item: object
) -> None:
    caplog.set_level(logging.DEBUG)
    if isinstance(item, dict):
        item = {"id": PAPER_URL, "title": "A work", "url": PAPER_URL, **item}
    executor = RecordingJsonExecutor([{"success": True, "results": [item]}])
    assert await ValyuProvider(executor, api_key=API_KEY).search("query") == []
    assert_candidate_counts(caplog.records, "valyu", 1, 0, {"invalid_record_shape": 1})


@pytest.mark.parametrize(
    "payload",
    [
        [],
        None,
        {"results": []},
        {"success": False, "results": []},
        {"success": "true", "results": []},
        {"success": 1, "results": []},
        {"success": True},
        {"success": True, "results": {}},
        {"success": True, "results": None},
    ],
)
async def test_invalid_envelope_is_protocol_failure(payload: object) -> None:
    executor = RecordingJsonExecutor([payload])
    with pytest.raises(ProtocolFailure) as caught:
        await ValyuProvider(executor, api_key=API_KEY).search("query")
    assert caught.value.code is ErrorCode.PROTOCOL_ERROR


@pytest.mark.parametrize("field", ["id", "title", "url"])
@pytest.mark.parametrize("bad_value", [None, "  ", 123])
async def test_no_fallback_for_required_fields(
    caplog: pytest.LogCaptureFixture, field: str, bad_value: object
) -> None:
    caplog.set_level(logging.DEBUG)
    item: dict[str, object] = {
        "id": PAPER_URL,
        "url": PAPER_URL,
        "title": "Paper",
        "source_type": "paper",
        "doi": "10.1000/valyu.example",
    }
    if bad_value is None:
        item.pop(field)
    else:
        item[field] = bad_value
    payload = {"success": True, "results": [item], "tx_id": "transaction-only"}
    executor = RecordingJsonExecutor([payload])
    assert await ValyuProvider(executor, api_key=API_KEY).search("query") == []
    assert_candidate_counts(caplog.records, "valyu", 1, 0, {"missing_required_field": 1})


@pytest.mark.parametrize(
    "url", ["file:///paper", "https:///missing-host", "https://paper.test:65536/work"]
)
async def test_invalid_landing_url(caplog: pytest.LogCaptureFixture, url: str) -> None:
    caplog.set_level(logging.DEBUG)
    item = {"id": PAPER_URL, "title": "Paper", "url": url, "source_type": "paper"}
    executor = RecordingJsonExecutor([{"success": True, "results": [item]}])
    assert await ValyuProvider(executor, api_key=API_KEY).search("query") == []
    assert_candidate_counts(caplog.records, "valyu", 1, 0, {"invalid_url": 1})


@pytest.mark.parametrize(
    "case,payload",
    [
        ("success", {"success": True, "results": [], "warnings": ["PRIVATE_WARNING"]}),
        ("business", {"success": False, "results": [], "error": {"message": "PRIVATE_NESTED"}}),
        ("numeric", {"success": 1, "results": []}),
        ("shape", {"success": True, "results": {"private": "PRIVATE_RECORD"}}),
        ("decode", None),
    ],
)
async def test_response_diagnostics_classify_envelope_safely(
    caplog: pytest.LogCaptureFixture, case: str, payload: object
) -> None:
    caplog.set_level(logging.DEBUG)
    response = (
        httpx.Response(
            200, content=b"PRIVATE_INVALID_JSON", headers={"content-type": "application/json"}
        )
        if case == "decode"
        else httpx.Response(200, json=payload)
    )
    async with academic_response("valyu", response=response) as executor:
        provider = ValyuProvider(executor, api_key=API_KEY)
        if case == "success":
            assert await provider.search("query") == []
        else:
            with pytest.raises(ProtocolFailure):
                await provider.search("query")
    if case == "business":
        (diagnostic,) = event_fields(caplog.records, "provider_response_diagnostic")
        assert diagnostic["category"] == "provider_response"
        assert diagnostic["semantic_result"] == "error"
        assert "upstream_message" not in diagnostic
        records = [r for r in caplog.records if getattr(r, "gateway_event", None)]
    else:
        records = assert_response_classification(caplog, response, case)
    assert_private_payload_absent(records)


async def test_partial_success_keeps_order_and_native_ids(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    paper = {"source_type": "paper", "id": PAPER_URL, "title": "PRIVATE_TITLE", "url": PAPER_URL}
    items = [
        paper,
        None,
        {**paper, "id": " "},
        {**paper, "url": "invalid"},
        {**paper, "id": "opaque-native-value", "url": "https://papers.test/second"},
    ]
    response = httpx.Response(
        206,
        json={
            "success": True,
            "warnings": ["PRIVATE_WARNING"],
            "error": "PRIVATE_PERMISSION",
            "results": items,
        },
    )
    async with academic_response("valyu", response=response) as executor:
        hits = await ValyuProvider(executor, api_key=API_KEY).search("query")
    assert [hit.source_id for hit in hits] == [PAPER_URL, "opaque-native-value"]
    assert_candidate_counts(
        caplog.records,
        "valyu",
        5,
        2,
        {"invalid_record_shape": 1, "missing_required_field": 1, "invalid_url": 1},
    )
    (diagnostic,) = event_fields(caplog.records, "provider_response_diagnostic")
    assert diagnostic["http_status"] == 206
    assert diagnostic["semantic_result"] == "success"
    assert_private_payload_absent([r for r in caplog.records if getattr(r, "gateway_event", None)])


async def _search_paper(**fields: object) -> PaperSearchHit:
    paper = {
        "source_type": "paper",
        "id": "native-id",
        "title": "Paper",
        "url": PAPER_URL,
        **fields,
    }
    executor = RecordingJsonExecutor([{"success": True, "results": [paper]}])
    (hit,) = await ValyuProvider(executor, api_key=API_KEY).search("query")
    assert len(executor.requests) == 1
    return hit


async def test_valyu_paper_search_maps_explicit_bibliographic_fields() -> None:
    hit = await _search_paper(
        url="https://arxiv.org/abs/2401.01234v2",
        authors=[" Ada Scholar ", "Bo Researcher"],
        abstract=" An explicit abstract. ",
        content="Generic body",
        doi="doi:10.1234/EXAMPLE",
        publication_date="2024-02-29",
        citation_count=7,
    )
    assert hit == PaperSearchHit(
        source="valyu",
        source_id="native-id",
        title="Paper",
        url="https://arxiv.org/abs/2401.01234v2",
        authors=("Ada Scholar", "Bo Researcher"),
        abstract="An explicit abstract.",
        doi="10.1234/example",
        arxiv_id="2401.01234",
        published_date=date(2024, 2, 29),
        citation_count=7,
    )
    (record,) = PaperAggregator(["valyu"]).aggregate([hit])
    assert record.identifiers.doi == hit.doi
    assert record.identifiers.arxiv_id == hit.arxiv_id
    assert record.citation_counts == {"valyu": 7}


@pytest.mark.parametrize(
    ("url", "explicit_doi", "doi", "arxiv_id"),
    [
        ("https://dx.doi.org/10.1234/MIXED", None, "10.1234/mixed", ""),
        (PAPER_URL, "bad DOI", "10.1000/valyu.example", ""),
        (PAPER_URL, "10.1234/EXPLICIT", "10.1234/explicit", ""),
        ("https://arxiv.org/abs/2401.01234v4", None, "", "2401.01234"),
        ("https://arxiv.org/abs/not-an-id", "bad DOI", "", ""),
        ("https://doi.org/not-a-doi", 123, "", ""),
        ("https://doi.org/10.1234/example?mode=view", None, "", ""),
        ("https://arxiv.org/abs/2401.01234#metadata", None, "", ""),
        ("https://papers.test/abs/2401.01234", None, "", ""),
        ("https://papers.test/10.1234/example", None, "", ""),
    ],
)
async def test_identifiers_only_from_supported_metadata_or_url(
    url: str, explicit_doi: object, doi: str, arxiv_id: str
) -> None:
    hit = await _search_paper(url=url, doi=explicit_doi)
    assert (hit.doi, hit.arxiv_id) == (doi, arxiv_id)
    (record,) = PaperAggregator(["valyu"]).aggregate([hit])
    assert (record.identifiers.doi, record.identifiers.arxiv_id) == (doi, arxiv_id)


@pytest.mark.parametrize(
    ("fields", "authors", "citations"),
    [
        ({"authors": [" Ada ", None, 3, " "], "citation_count": 0}, ("Ada",), 0),
        ({"authors": "Ada", "publication_date": "2023-02-29", "citation_count": -1}, (), None),
        ({"authors": None, "publication_date": 2024, "citation_count": "7"}, (), None),
        (
            {"abstract": {"text": "body"}, "publication_date": None, "citation_count": True},
            (),
            None,
        ),
        ({"abstract": None, "citation_count": None}, (), None),
    ],
)
async def test_invalid_optional_fields_preserve_the_paper(
    fields: dict[str, object], authors: tuple[str, ...], citations: int | None
) -> None:
    hit = await _search_paper(content="Article body", description="Snippet", **fields)
    assert hit.authors == authors
    assert hit.abstract == ""
    assert hit.published_date is None
    assert hit.citation_count == citations
    (record,) = PaperAggregator(["valyu"]).aggregate([hit])
    assert record.title == hit.title


@pytest.mark.parametrize(
    ("publication_date", "expected"),
    [
        ("2024-02-29", date(2024, 2, 29)),
        ("2023-02-29", None),
        ("2024-03-17garbage", None),
        ("2024-03-17T12:00:00Z", None),
        ("2024-W12-7", None),
        ("20240317", None),
        ("2024-03-17 ", None),
        ("", None),
    ],
)
async def test_publication_date_requires_complete_calendar_date(
    publication_date: str, expected: date | None
) -> None:
    hit = await _search_paper(publication_date=publication_date)
    assert hit.published_date == expected
    (record,) = PaperAggregator(["valyu"]).aggregate([hit])
    assert record.title == hit.title


@pytest.mark.parametrize("exception_type", [ValueError, asyncio.CancelledError])
async def test_diagnostic_extractor_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    exception_type: type[BaseException],
) -> None:
    def broken_extractor(response: ResponseContext[object]) -> dict[str, object]:
        raise exception_type("PRIVATE_EXCEPTION")

    monkeypatch.setattr(valyu, "_response_diagnostics", broken_extractor)
    caplog.set_level(logging.DEBUG)
    paper = {"source_type": "paper", "id": "native-id", "url": PAPER_URL, "title": "PRIVATE_TITLE"}
    async with academic_response(
        "valyu",
        payload={"success": True, "results": [paper]},
        expected_decodes=0 if exception_type is asyncio.CancelledError else 1,
    ) as executor:
        provider = ValyuProvider(executor, api_key=API_KEY)
        if exception_type is asyncio.CancelledError:
            with pytest.raises(asyncio.CancelledError):
                await provider.search("query")
            assert_candidate_counts(caplog.records, "valyu", 0, 0, {}, summary_expected=False)
        else:
            (hit,) = await provider.search("query")
            assert hit.source_id == "native-id"
            assert_candidate_counts(caplog.records, "valyu", 1, 1, {})
    (diagnostic,) = event_fields(caplog.records, "provider_response_diagnostic")
    assert diagnostic["http_status"] == 200
    assert_private_payload_absent([r for r in caplog.records if getattr(r, "gateway_event", None)])
