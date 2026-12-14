"""Count actual HTTP response decodes independently of the adapter's result."""

import json
import logging

import httpx
import pytest

from agent_search_gateway.models import RetryPolicy
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.providers.contracts import KeywordSearchHit
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.response import ResponseContext
from agent_search_gateway.providers.web.tavily import TavilyAdapter
from tests.support.http import provider_response
from tests.support.response_decoding import wire_decode_counts
from tests.support.web_diagnostics import assert_safe_response_diagnostic


async def test_standard_json_diagnostics_and_result_share_one_decode(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    url = "https://example.org/article"
    response = httpx.Response(200, json={"results": [{"url": url, "content": "Summary"}]})
    transport = httpx.MockTransport(lambda request: response)
    async with httpx.AsyncClient(transport=transport) as client:
        adapter = TavilyAdapter(
            name="tavily",
            api_url="https://api.example.org",
            secret=SecretValue("PRIVATE_AUTH"),
            http_executor=HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="tavily"),
        )
        with wire_decode_counts(response) as counts:
            hits = await adapter.search("graph")

    assert hits == [KeywordSearchHit(url, snippet="Summary")]
    fields, _ = assert_safe_response_diagnostic(caplog, "success")
    assert fields["response_kind"] == "object"
    assert fields["response_bytes"] == len(response.content)
    assert fields["http_status"] == 200
    assert counts == [1]


@pytest.mark.parametrize("value", [None, False, 0, "", [], {}, 7, {"items": [1]}])
async def test_inspector_diagnostics_and_result_share_json_payload(value: object) -> None:
    response = httpx.Response(200, content=json.dumps(value))
    seen: list[tuple[str, object]] = []

    def inspect(context: ResponseContext[object]) -> None:
        seen.append(("inspect", context.payload))

    def diagnose(context: ResponseContext[object]) -> dict[str, object]:
        seen.append(("diagnose", context.payload))
        return {"semantic_result": "success"}

    transport = httpx.MockTransport(lambda request: response)
    async with httpx.AsyncClient(transport=transport) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="test")
        with wire_decode_counts(response) as counts:
            result = await executor.request_json(
                "GET",
                "https://api.example.org",
                stage="search",
                response_inspector=inspect,
                response_diagnostics=diagnose,
            )

    assert result == value and type(result) is type(value)
    assert seen == [("inspect", value), ("diagnose", value)]
    assert counts == [1]
    assert all(payload is result for _, payload in seen)


async def test_xml_diagnostic_receives_the_returned_root() -> None:
    response = httpx.Response(200, text="<feed><entry /></feed>")
    roots: list[object] = []

    def diagnose(context: ResponseContext[object]) -> dict[str, object]:
        roots.append(context.payload)
        return {"response_kind": "xml"}

    async with provider_response("test", response) as executor:
        with wire_decode_counts(response) as counts:
            root = await executor.request_xml(
                "GET",
                "https://api.example.org",
                stage="paper_search",
                response_diagnostics=diagnose,
            )
    assert root.tag == "feed" and root[0].tag == "entry"
    [observed] = roots
    assert observed is root
    assert counts == [1]
