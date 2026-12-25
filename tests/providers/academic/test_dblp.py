import logging
import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path

import httpx
import pytest

from agent_search_gateway.academic.aggregator import PaperAggregator
from agent_search_gateway.contracts.options import prepare_options
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ErrorCode, ExecutionFailure, ProtocolFailure
from agent_search_gateway.providers.http import HttpExecutor, HttpStatusFailure
from agent_search_gateway.providers.native.dblp import search_publ as dblp
from agent_search_gateway.providers.native.dblp.search_publ import DblpProvider
from agent_search_gateway.providers.response import ResponseContext
from tests.support.academic_diagnostics import (
    academic_response,
    assert_candidate_counts,
    assert_private_payload_absent,
    assert_response_classification,
    event_fields,
)
from tests.support.http import RecordingJsonExecutor

FIXTURES = Path(__file__).parents[2] / "fixtures" / "providers" / "academic" / "dblp"


async def test_dblp_maps_publication_xml_and_uses_stable_key() -> None:
    executor = RecordingJsonExecutor([(FIXTURES / "search.xml").read_text()])
    hits = await DblpProvider(executor).search("structured search")

    assert len(hits) == 1
    hit = hits[0]
    assert hit.source_id == "conf/example/Author24"
    assert hit.title == "A Structured DBLP Paper"
    assert hit.authors == ("Alice Example", "Bob Example")
    assert hit.venue == "ExampleConf"
    assert hit.published_date == date(2024, 1, 1)
    assert hit.url == "https://dblp.org/rec/conf/example/Author24"
    assert hit.doi == "10.1000/dblp.example"
    assert hit.abstract == ""

    [request] = executor.requests
    assert request.method == "GET"
    assert request.url == "https://api.dblp.org/v1/search/publ/api"
    assert request.response_mode == "xml"
    assert request.params == {"q": "structured search", "format": "xml"}

    [paper] = PaperAggregator(("dblp",)).aggregate(hits)
    assert paper.identifiers.dblp_key == "conf/example/Author24"
    assert paper.url == "https://dblp.org/rec/conf/example/Author24"


@pytest.mark.parametrize("valid_metadata", [True, False])
async def test_dblp_recovers_key_and_tolerates_optional_xml_metadata(valid_metadata: bool) -> None:
    root = ET.fromstring((FIXTURES / "search.xml").read_text())
    info = root.find("./hits/hit/info")
    assert info is not None
    del info.attrib["key"]
    ET.SubElement(info, "author").text = "outside authors"
    info.insert(0, ET.fromstring("<ee>https://publisher.example.test/paper</ee>"))
    if valid_metadata:
        ET.SubElement(info, "ee").text = "https://doi.org/10.1000/later"
    else:
        for field in ("authors", "venue", "ee"):
            for element in info.findall(field):
                info.remove(element)
        ET.SubElement(info, "authors").append(ET.Element("author"))
        ET.SubElement(info, "ee").text = "not a DOI"
        year = info.find("year")
        assert year is not None
        year.text = "10000"
    executor = RecordingJsonExecutor([ET.tostring(root, encoding="unicode")])

    [hit] = await DblpProvider(executor).search("query")
    assert hit.source_id == "conf/example/Author24"
    assert hit.url == "https://dblp.org/rec/conf/example/Author24"
    if valid_metadata:
        assert hit.doi == "10.1000/dblp.example"
        assert hit.authors == ("Alice Example", "Bob Example")
        assert hit.published_date == date(2024, 1, 1)
        assert hit.venue == "ExampleConf"
    else:
        assert hit.doi == ""
        assert hit.authors == ()
        assert hit.published_date is None
        assert hit.venue == ""

    [paper] = PaperAggregator(("dblp",)).aggregate([hit])
    assert paper.identifiers.dblp_key == hit.source_id
    assert paper.url == hit.url


@pytest.mark.parametrize("missing", ["title", "link", "identity"])
async def test_dblp_rejects_rows_missing_required_fields(
    caplog: pytest.LogCaptureFixture, missing: str
) -> None:
    caplog.set_level(logging.DEBUG, logger="agent_search_gateway")
    key = ' key="conf/example/Author24"' if missing != "identity" else ""
    title = "<title>Example paper</title>" if missing != "title" else ""
    link = "<url>https://publisher.example.test/paper</url>" if missing != "link" else ""
    executor = RecordingJsonExecutor(
        [f"<result><hits><hit><info{key}>{title}{link}</info></hit></hits></result>"]
    )

    assert await DblpProvider(executor).search("query") == []
    assert_candidate_counts(caplog.records, "dblp", 1, 0, {"missing_required_field": 1})


async def test_dblp_malformed_xml_is_protocol_failure() -> None:
    executor = RecordingJsonExecutor([(FIXTURES / "malformed.xml").read_text()])
    with pytest.raises(ProtocolFailure) as caught:
        await DblpProvider(executor).search("query")
    assert caught.value.code is ErrorCode.PROTOCOL_ERROR


async def test_dblp_failure_does_not_trigger_html_fallback() -> None:
    executor = RecordingJsonExecutor([ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "failed")])
    with pytest.raises(ExecutionFailure):
        await DblpProvider(executor).search("query")
    assert len(executor.requests) == 1


@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "mixed",
        "all_invalid",
        "empty",
        "empty_body",
        "decode",
        "html",
        "wrong_root",
        "wrong_namespace",
        "missing_hits",
        "nested_hits",
        "missing_info",
    ],
)
async def test_xml_provider_reports_response_and_candidate_diagnostics(
    caplog: pytest.LogCaptureFixture, case: str
) -> None:
    caplog.set_level(logging.DEBUG, logger="agent_search_gateway")
    body = (FIXTURES / "search.xml").read_text().replace("ExampleConf", "PRIVATE_XML_BODY café")
    root = ET.fromstring(body)
    container = root.find("hits")
    assert container is not None
    entries = container.findall("hit")
    if case == "valid":
        container.remove(entries[1])
    elif case == "all_invalid":
        container.remove(entries[0])
    elif case == "empty":
        for entry in entries:
            container.remove(entry)
    elif case == "missing_info":
        container.remove(entries[0])
        entries[1].clear()
    body = {
        "empty_body": "",
        "decode": (FIXTURES / "malformed.xml").read_text() + "PRIVATE_XML_BODY",
        "html": "<html><body>PRIVATE_HTML_BODY captcha validation</body></html>",
        "wrong_root": "<response><hits>PRIVATE_XML_BODY</hits></response>",
        "wrong_namespace": '<result xmlns="urn:wrong"><hits>PRIVATE_XML_BODY</hits></result>',
        "missing_hits": "<result>PRIVATE_XML_BODY</result>",
        "nested_hits": "<result><wrapper><hits>PRIVATE_XML_BODY</hits></wrapper></result>",
    }.get(case, ET.tostring(root, encoding="unicode"))
    decode_failure = case in ("empty_body", "decode")
    invalid_envelope = decode_failure or case in (
        "html",
        "wrong_root",
        "wrong_namespace",
        "missing_hits",
        "nested_hits",
    )
    received = {"valid": 1, "mixed": 2, "all_invalid": 1, "missing_info": 1}.get(case, 0)
    accepted = int(case in ("valid", "mixed"))
    rejected = received - accepted
    expected_reason = "invalid_record_shape" if case == "missing_info" else "missing_required_field"
    media_type = "text/html" if case == "html" else "application/xml"
    response = httpx.Response(
        200,
        content=body.encode("utf-16") if body else b"",
        headers={"content-type": f"{media_type}; charset=utf-16"},
    )
    async with academic_response("dblp", response=response) as executor:
        provider = DblpProvider(executor)
        if invalid_envelope:
            with pytest.raises(ProtocolFailure) as caught:
                await provider.search("query")
            assert caught.value.code is ErrorCode.PROTOCOL_ERROR
            assert caught.value.message == (
                "dblp/paper_search: response was not valid XML"
                if decode_failure
                else "dblp/paper_search: response XML envelope was invalid"
            )
        else:
            assert len(await provider.search("query")) == accepted

    records = assert_response_classification(
        caplog,
        response,
        "decode" if decode_failure else case,
        response_kind="unknown" if decode_failure else "xml",
        invalid_envelope=invalid_envelope,
        content_type=media_type,
    )
    assert_candidate_counts(
        records,
        "dblp",
        received,
        accepted,
        {expected_reason: rejected} if rejected else {},
        summary_expected=not invalid_envelope,
    )
    assert_private_payload_absent(records)


@pytest.mark.parametrize(
    ("statuses", "retry_after", "expected_delay", "delay_source"),
    [
        pytest.param((403,), "3", None, None, id="terminal-403"),
        pytest.param((429, 200), "3", 3.0, "retry_after", id="429-recovers"),
        pytest.param((429, 429), "PRIVATE_RETRY_AFTER", 0.25, "backoff", id="429-exhausted"),
    ],
)
async def test_dblp_http_status_takes_precedence_over_html(
    caplog: pytest.LogCaptureFixture,
    statuses: tuple[int, ...],
    retry_after: str,
    expected_delay: float | None,
    delay_source: str | None,
) -> None:
    caplog.set_level(logging.DEBUG, logger="agent_search_gateway")
    endpoint = "https://papers.example.test/PRIVATE_ENDPOINT"
    requests: list[httpx.Request] = []
    delays: list[float] = []
    send_times: list[float] = []

    def respond(request: httpx.Request) -> httpx.Response:
        status = statuses[len(requests)]
        requests.append(request)
        send_times.append(sum(delays))
        if status == 200:
            return httpx.Response(200, text="<result><hits /></result>")
        return httpx.Response(
            status,
            text="<html><body>PRIVATE_HTML_BODY",
            headers={
                "Content-Type": "text/html",
                "Retry-After": retry_after,
                "X-Upstream-Error": "PRIVATE_NATIVE_ERROR",
            },
        )

    async def sleep(delay: float) -> None:
        delays.append(delay)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        executor = HttpExecutor(
            client,
            RetryPolicy(2, 0.25, 1, 5),
            provider_name="dblp",
            sleep=sleep,
            monotonic=lambda: sum(delays),
        )
        provider = DblpProvider(executor, api_url=endpoint)
        options = prepare_options(provider.search_policy, {"app": "PRIVATE_OPTION"}, {})
        if statuses[-1] == 200:
            assert await provider.search("PRIVATE_QUERY", effective_options=options) == []
        else:
            with pytest.raises(HttpStatusFailure) as caught:
                await provider.search("PRIVATE_QUERY", effective_options=options)
            assert caught.value.status_code == statuses[-1]
            assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
            assert caught.value.diagnostics["http_status"] == statuses[-1]
            assert "PRIVATE_" not in str(caught.value)

    assert delays == ([] if expected_delay is None else [expected_delay])
    assert send_times == ([0] if expected_delay is None else [0, expected_delay])
    assert [str(request.url) for request in requests] == [
        endpoint + "?q=PRIVATE_QUERY&format=xml&app=PRIVATE_OPTION"
    ] * len(statuses)
    assert [
        fields["http_status"]
        for fields in event_fields(caplog.records, "provider_response_diagnostic")
    ] == list(statuses)
    retries = event_fields(caplog.records, "http_retrying")
    if delay_source is None:
        assert retries == []
    else:
        [retry] = retries
        assert (retry["category"], retry["http_status"], retry["delay_source"]) == (
            "status",
            429,
            delay_source,
        )
    terminal = event_fields(caplog.records, "http_failed")
    if statuses[-1] == 200:
        assert terminal == []
        assert_candidate_counts(caplog.records, "dblp", 0, 0, {})
    else:
        [failure] = terminal
        assert (failure["category"], failure["http_status"]) == ("status", statuses[-1])
        assert_candidate_counts(caplog.records, "dblp", 0, 0, {}, summary_expected=False)
    assert_private_payload_absent(caplog.records)


async def test_dblp_diagnostic_callback_failure_preserves_result_and_attempt_count(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    caplog.set_level(logging.DEBUG, logger="agent_search_gateway")
    requests: list[httpx.Request] = []
    diagnostic_statuses: list[int] = []
    body = (FIXTURES / "search.xml").read_text().replace("ExampleConf", "PRIVATE_XML_BODY")

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, text=body)

    def fail_diagnostic(response: ResponseContext[object]) -> dict[str, object]:
        diagnostic_statuses.append(response.status_code)
        raise RuntimeError("PRIVATE_DIAGNOSTIC_ERROR")

    monkeypatch.setattr(dblp, "_response_diagnostics", fail_diagnostic)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), headers={"Authorization": "Bearer PRIVATE_KEY"}
    ) as client:
        executor = HttpExecutor(client, RetryPolicy(2, 0, 0, 5), provider_name="dblp")
        provider = DblpProvider(executor, api_url="https://papers.example.test/PRIVATE_ENDPOINT")
        options = prepare_options(provider.search_policy, {"app": "PRIVATE_OPTION"}, {})
        [hit] = await provider.search("PRIVATE_QUERY", effective_options=options)

    assert hit.source_id == "conf/example/Author24"
    assert hit.venue == "PRIVATE_XML_BODY"
    assert diagnostic_statuses == [200]
    [request] = requests
    assert request.headers["authorization"] == "Bearer PRIVATE_KEY"
    assert request.url.params["app"] == "PRIVATE_OPTION"
    [preview] = event_fields(caplog.records, "upstream_body_preview")
    assert preview.get("response_body_preview") is None
    assert event_fields(caplog.records, "http_retrying") == []
    assert event_fields(caplog.records, "http_failed") == []
    assert_candidate_counts(caplog.records, "dblp", 2, 1, {"missing_required_field": 1})
    assert_private_payload_absent(caplog.records)
