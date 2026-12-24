"""URL eligibility and full-text contracts for alphaXiv paper Fetch."""

import json
import logging
from pathlib import Path

import httpx
import pytest

from agent_search_gateway.concurrency import CapacityGate
from agent_search_gateway.contracts.execution import URLFetchProvider
from agent_search_gateway.contracts.options import OptionError, prepare_options
from agent_search_gateway.contracts.results import URLFetchCandidate
from agent_search_gateway.credentials.pool import CredentialMember, CredentialPool
from agent_search_gateway.credentials.rate_limit import (
    RateGate,
    ResolvedRatePolicy,
    ResolvedRateWindow,
)
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ExecutionFailure
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.native.alphaxiv.get_paper_content import AlphaXivFetchAdapter
from agent_search_gateway.providers.native.alphaxiv.urls import paper_id
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.url_normalization import normalize_url
from tests.support.alphaxiv import AlphaXivRecorder, ToolCall, read_call, tool_response
from tests.support.controlled import ManualClock
from tests.support.web_diagnostics import assert_safe_response_diagnostic

_FIXTURE = Path(__file__).parents[2] / "fixtures" / "providers" / "alphaxiv" / "content.json"
_PDF = "https://arxiv.org/pdf/1706.03762v2.pdf"


def test_accepts_versioned_pdf_without_losing_the_version() -> None:
    url = normalize_url(_PDF)
    assert AlphaXivFetchAdapter.supports_url(url)
    assert str(url) == _PDF
    assert paper_id(_PDF) == "1706.03762"
    assert paper_id(_PDF, landing_only=True) is None


def test_search_landing_identity_excludes_untrusted_urls() -> None:
    assert paper_id("https://WWW.ALPHAXIV.ORG/abs/1706.03762v2", landing_only=True) == "1706.03762"
    assert paper_id("https://[invalid/abs/1706.03762") is None
    assert paper_id("https://arxiv.or\ng/abs/1706.03762") is None


@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize("prefix", ["", "www."])
@pytest.mark.parametrize(
    "paper",
    [
        "ARXIV.org/abs/1706.03762",
        "arxiv.org/abs/0704.0001v12",
        "arxiv.org/pdf/1706.03762",
        "arxiv.org/pdf/1412.1234.pdf",
        "arxiv.org/pdf/1501.00001v1",
        "arxiv.org/pdf/1706.03762v2.pdf",
        "alphaxiv.org/abs/1706.03762",
        "alphaxiv.org/abs/1706.03762v2",
    ],
)
def test_supported_paper_routes(scheme: str, prefix: str, paper: str) -> None:
    assert AlphaXivFetchAdapter.supports_url(normalize_url(f"{scheme}://{prefix}{paper}"))


@pytest.mark.parametrize(
    "target",
    [
        "example.test/pdf/1706.03762.pdf",
        "doi.org/10.1234/1706.03762",
        "example.test/",
        "arxiv.org.example.test/abs/1706.03762",
        "papers.arxiv.org/abs/1706.03762",
        "alphaxiv.org./abs/1706.03762",
        "example.test@alphaxiv.org/abs/1706.03762",
        "arxiv.org@other.test/abs/1706.03762",
        "arxiv.org:8181/abs/1706.03762",
        "arxiv.org/abs/1706.03762?query=sensitive",
        "arxiv.org/abs/1706.03762#fragment",
        "alphaxiv.org/pdf/1706.03762",
        "arxiv.org/abs/1706.03762.pdf",
        "arxiv.org/html/1706.03762",
        "arxiv.org/abs/",
        "arxiv.org/abs/1706.03762/",
        "arxiv.org/pdf/1706.03762.pdf/extra",
        "arxiv.org/abs%2F1706.03762",
        "arxiv.org/abs/1706.03762%2Fextra",
        "alphaxiv.org/abs/arxiv:1706.03762",
        "arxiv.org/abs/1706.03762v0",
        "arxiv.org/abs/1706.03762v",
        "arxiv.org/abs/1706.0376",
        "arxiv.org/abs/1706.00000",
        "arxiv.org/abs/1713.03762",
        "arxiv.org/abs/0703.0001",
        "arxiv.org/abs/1412.00001",
        "arxiv.org/abs/１７０６.03762",
    ],
)
def test_unsupported_targets(target: str) -> None:
    assert not AlphaXivFetchAdapter.supports_url(normalize_url(f"https://{target}"))


def _adapter(client: httpx.AsyncClient) -> AlphaXivFetchAdapter:
    return AlphaXivFetchAdapter(
        name="alphaxiv",
        api_url="https://paper.example.test/mcp/v1",
        secret=SecretValue("PRIVATE_KEY"),
        http_executor=HttpExecutor(client, RetryPolicy(2, 0, 0, 5), provider_name="alphaxiv"),
    )


async def test_fetch_uses_only_url_and_boolean_full_text() -> None:
    text = json.loads(_FIXTURE.read_text())["paper"]
    recorder = AlphaXivRecorder({"get_paper_content": text})
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder)) as client:
        options = prepare_options(AlphaXivFetchAdapter.fetch_policy, {}, {})
        result = await _adapter(client).fetch(normalize_url(_PDF), effective_options=options)

    (call,) = recorder.calls
    assert call.name == "get_paper_content"
    assert call.arguments == {"url": _PDF, "fullText": True}
    assert call.arguments["fullText"] is True
    assert result == URLFetchCandidate(text, text)


@pytest.mark.parametrize(
    "fields",
    [
        {"fullText": True},
        {"fullText": False},
        {"url": _PDF},
        {"method": "other"},
        {"params": {"arguments": {}}},
        {"id": 7},
        {"jsonrpc": "2.0"},
        {"tool": "discover_papers"},
        {"unrecognized": 1},
    ],
)
def test_fetch_rejects_nonempty_config_and_overrides(fields: dict[str, object]) -> None:
    policy = AlphaXivFetchAdapter.fetch_policy
    with pytest.raises(OptionError):
        prepare_options(policy, fields, {})
    with pytest.raises(OptionError):
        prepare_options(policy, {}, fields)


async def test_direct_call_rejects_non_paper_without_sending() -> None:
    recorder = AlphaXivRecorder()
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder)) as client:
        with pytest.raises(ExecutionFailure):
            await _adapter(client).fetch(normalize_url("https://example.test/other"))
    assert recorder.calls == []


@pytest.mark.parametrize("case", ["one_line", "quoted_notice"])
async def test_keeps_legitimate_paper_prose(case: str) -> None:
    text = json.loads(_FIXTURE.read_text())[case]
    recorder = AlphaXivRecorder({"get_paper_content": text})
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder)) as client:
        url = normalize_url("https://arxiv.org/abs/2402.54321")
        assert await _adapter(client).fetch(url) == URLFetchCandidate(text, text)
    assert len(recorder.calls) == 1


@pytest.mark.parametrize("case", ["blank", "invalid_utf8", "tool_error"])
async def test_missing_text_fails_without_requesting_a_report(
    case: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    calls: list[httpx.Request] = []

    def reply(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if case == "invalid_utf8":
            return httpx.Response(
                200, content=b"\xff", headers={"Content-Type": "application/json"}
            )
        if case == "tool_error":
            return tool_response(request, "PRIVATE_NOTICE", is_error=True)
        return tool_response(request, " \n\t ")

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        with pytest.raises(ExecutionFailure) as caught:
            await _adapter(client).fetch(normalize_url(_PDF))
    assert len(calls) == 1
    exc = caught.value
    assert exc.__context__ is exc.__cause__ is None
    assert "PRIVATE_" not in repr((exc.args, exc.diagnostics))
    fields, _ = assert_safe_response_diagnostic(caplog, "error")
    assert fields.get("upstream_body_preview") is None


async def test_verified_missing_paper_message_is_never_a_candidate() -> None:
    text = json.loads(_FIXTURE.read_text())["missing_paper"]
    recorder = AlphaXivRecorder({"get_paper_content": text})
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder)) as client:
        with pytest.raises(ExecutionFailure) as caught:
            await _adapter(client).fetch(normalize_url("https://arxiv.org/abs/2402.54321"))
    assert caught.value.reason == "no_matching_result"
    assert text not in repr(caught.value)
    assert len(recorder.calls) == 1


async def test_full_text_retry_then_member_failover_preserves_request_and_privacy(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    clock = ManualClock()
    calls: list[tuple[ToolCall, float]] = []
    gates: list[RateGate] = []
    capacity = CapacityGate(1)

    async def sleep(delay: float) -> None:
        await clock.advance_to(clock.now + delay)

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append((read_call(request), clock.now))
        if len(calls) == 1:
            return httpx.Response(
                429,
                headers={"Retry-After": "3", "X-Diagnostic": "PRIVATE_HEADER"},
                text="PRIVATE_RETRY",
            )
        if len(calls) == 2:
            return tool_response(request, "PRIVATE_RPC", is_error=True)
        return tool_response(request, "PRIVATE_BODY")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        members = []
        for key, attempts in (("PRIVATE_KEY1", 2), ("PRIVATE_KEY2", 1)):
            gate = RateGate(
                ResolvedRatePolicy(windows=(ResolvedRateWindow(attempts, 60),)),
                monotonic=clock.monotonic,
                sleep=sleep,
            )
            gates.append(gate)
            executor = HttpExecutor(
                client,
                RetryPolicy(2, 1, 1, 5),
                provider_name="alphaxiv",
                rate_gate=gate,
                monotonic=clock.monotonic,
                sleep=sleep,
            )
            adapter = AlphaXivFetchAdapter(
                name="alphaxiv",
                api_url="https://papers.test/mcp",
                secret=SecretValue(key),
                http_executor=executor,
            )
            members.append(CredentialMember(adapter, capacity, gate))
        pool = CredentialPool("web", "alphaxiv", members)
        result = await pool.invoke(lambda member: member.fetch(normalize_url(_PDF)))

    assert result == URLFetchCandidate("PRIVATE_BODY", "PRIVATE_BODY")
    assert [time for _, time in calls] == [0, 3, 3]
    assert [gate.next_available_in_seconds() for gate in gates] == [57, 60]
    assert capacity.in_use == 0
    assert [call.request.headers["Authorization"] for call, _ in calls] == [
        "Bearer PRIVATE_KEY1",
        "Bearer PRIVATE_KEY1",
        "Bearer PRIVATE_KEY2",
    ]
    for call, _ in calls:
        assert call.name == "get_paper_content"
        assert call.arguments == {"url": _PDF, "fullText": True}
        assert call.arguments["fullText"] is True
    events = [r for r in caplog.records if hasattr(r, "gateway_event")]
    assert sum(r.gateway_event == "credential_selected" for r in events) == 2
    assert sum(r.gateway_event == "http_attempt_started" for r in events) == 3
    assert all(vars(r)["gateway_fields"].get("upstream_body_preview") is None for r in events)
    assert "PRIVATE_" not in repr([vars(r) for r in events]) + caplog.text


async def test_native_content_binding_skips_web_and_fetches_one_paper() -> None:
    endpoints = builtin_definitions()["alphaxiv"].endpoints
    assert "get_paper_content" in endpoints
    binding = endpoints["get_paper_content"].bindings["fetch"]
    assert binding.result_type is URLFetchCandidate
    assert binding.policy is AlphaXivFetchAdapter.fetch_policy
    assert binding.supports_url is AlphaXivFetchAdapter.supports_url
    assert binding.bind_search is None
    recorder = AlphaXivRecorder()
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder)) as client:
        adapter = binding.factory(
            name="alphaxiv",
            api_url="https://paper.example.test/mcp",
            secret=SecretValue("key"),
            http_executor=HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="alphaxiv"),
        )
        assert isinstance(adapter, URLFetchProvider)
        assert not binding.supports_url(normalize_url("https://example.test"))
        assert binding.supports_url(normalize_url(_PDF))
        result = await adapter.fetch(normalize_url(_PDF))
    assert result == URLFetchCandidate("Synthetic paper text.", "Synthetic paper text.")
    [call] = recorder.calls
    assert call.name == "get_paper_content"
    assert call.arguments == {"url": _PDF, "fullText": True}
    assert call.arguments["fullText"] is True
