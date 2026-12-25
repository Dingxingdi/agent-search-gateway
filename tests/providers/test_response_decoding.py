"""Count actual HTTP response decodes independently of the adapter's result."""

import asyncio
import json
import logging

import httpx
import pytest

from agent_search_gateway.contracts.results import KeywordSearchHit
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ErrorCode, ProtocolFailure
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.providers.http import HttpExecutor, HttpStatusFailure
from agent_search_gateway.providers.native.tavily.search import TavilySearch
from agent_search_gateway.providers.response import ResponseContext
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
        adapter = TavilySearch(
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


@pytest.mark.parametrize("broken", [False, True])
async def test_xml_diagnostic_receives_the_returned_root(
    broken: bool, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    response = httpx.Response(200, text="<feed><entry /></feed>")
    roots: list[object] = []

    def diagnose(context: ResponseContext[object]) -> dict[str, object]:
        roots.append(context.payload)
        if broken:
            raise RuntimeError("PRIVATE_DIAGNOSTIC_FAILURE")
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
    fields, _ = assert_safe_response_diagnostic(caplog, "success")
    assert fields["response_kind"] == ("text" if broken else "xml")


@pytest.mark.parametrize("recursive", [False, True], ids=["syntax", "recursion"])
async def test_diagnostic_decode_error_keeps_original_cause_and_mapping(
    recursive: bool, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    caplog.set_level(logging.DEBUG)
    response = httpx.Response(200, text="[]" if recursive else "PRIVATE_SYNTAX_ERROR")
    if recursive:
        # Interpreter nesting limits vary. Fail after delegating to the real HTTPX parser.
        decode = httpx.Response.json

        def recursive_decode(raw: httpx.Response) -> object:
            decode(raw)
            raise RecursionError("PRIVATE_PARSER_DETAIL")

        monkeypatch.setattr(httpx.Response, "json", recursive_decode)
    observed: list[Exception] = []

    def diagnose(context: ResponseContext[object]) -> dict[str, object]:
        try:
            _ = context.payload
        except (ValueError, RecursionError) as exc:
            observed.append(exc)
            raise
        pytest.fail("invalid fixture unexpectedly decoded")

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
        executor = HttpExecutor(client, RetryPolicy(3, 0, 0, 5), provider_name="test")
        with (
            wire_decode_counts(response) as counts,
            pytest.raises(RecursionError if recursive else ProtocolFailure) as caught,
        ):
            await executor.request_json(
                "GET",
                "https://api.example.org",
                stage="search",
                response_diagnostics=diagnose,
                preview_bodies=False,
            )
    assert counts == [1]
    [error] = observed
    if recursive:
        assert caught.value is error
    else:
        assert isinstance(error, json.JSONDecodeError)
        assert isinstance(caught.value, ProtocolFailure)
        assert caught.value.__cause__ is error
        assert caught.value.code is ErrorCode.PROTOCOL_ERROR
        assert caught.value.message == "test/search: response was not valid JSON"
        assert "category" not in caught.value.diagnostics
    events = [getattr(record, "gateway_event", None) for record in caplog.records]
    assert events.count("provider_response_diagnostic") == 1
    assert events.count("http_failed") == int(not recursive)
    assert "http_retrying" not in events
    assert "PRIVATE_SYNTAX_ERROR" not in caplog.text and str(error) not in caplog.text


@pytest.mark.parametrize("status", [200, 403])
async def test_metadata_callbacks_do_not_force_json_before_acceptance(status: int) -> None:
    response = httpx.Response(status, json={"ok": True})
    before: list[int] = []

    def inspect(context: ResponseContext[object]) -> None:
        before.append(counts[0])

    def diagnose(context: ResponseContext[object]) -> dict[str, object]:
        before.append(counts[0])
        return {"http_status": context.status_code}

    async with provider_response("test", response) as executor:
        with wire_decode_counts(response) as counts:
            call = executor.request_json(
                "GET",
                "https://api.example.org",
                stage="search",
                response_inspector=inspect,
                response_diagnostics=diagnose,
            )
            if status == 200:
                assert await call == {"ok": True}
            else:
                with pytest.raises(HttpStatusFailure) as caught:
                    await call
                assert caught.value.status_code == 403
    assert before == [0, 0]
    assert counts == [int(status == 200)]


@pytest.mark.parametrize("recover", [True, False])
async def test_retry_does_not_reuse_an_earlier_decode_outcome(recover: bool) -> None:
    first, second = ("invalid", "null") if recover else ('{"code":"limited"}', "invalid")
    responses = [httpx.Response(429, text=first), httpx.Response(200, text=second)]
    replies = iter(responses)
    values: list[object] = []

    def diagnose(context: ResponseContext[object]) -> dict[str, object]:
        values.append(context.payload)
        return {"upstream_code": "limited"} if not context.is_success else {}

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: next(replies))) as client:
        executor = HttpExecutor(client, RetryPolicy(3, 0, 0, 5), provider_name="test")
        with wire_decode_counts(*responses) as counts:
            call = executor.request_json(
                "GET", "https://api.example.org", stage="search", response_diagnostics=diagnose
            )
            if recover:
                assert await call is None
                assert values == [None]
            else:
                with pytest.raises(ProtocolFailure) as caught:
                    await call
                assert isinstance(caught.value.__cause__, json.JSONDecodeError)
                assert "upstream_code" not in caught.value.diagnostics
                assert values == [{"code": "limited"}]
    assert counts == [1, 1]


async def test_same_raw_response_gets_a_new_payload_on_each_retry() -> None:
    response = httpx.Response(503, json={"error": "busy"})
    sends: list[httpx.Request] = []
    values: list[object] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sends.append(request)
        return response

    def diagnose(context: ResponseContext[object]) -> dict[str, object]:
        values.append(context.payload)
        return {}

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        executor = HttpExecutor(client, RetryPolicy(2, 0, 0, 5), provider_name="test")
        with wire_decode_counts(response) as counts, pytest.raises(HttpStatusFailure) as caught:
            await executor.request_json(
                "GET", "https://api.example.org", stage="search", response_diagnostics=diagnose
            )
    assert caught.value.status_code == 503
    assert len(sends) == 2 and counts == [2]
    assert values == [{"error": "busy"}] * 2
    assert values[0] is not values[1]


async def test_concurrent_calls_do_not_share_payload_or_failure_metadata() -> None:
    suspended = asyncio.Event()
    resume = asyncio.Event()
    failed = httpx.Response(503, json={"code": "busy"})
    success = httpx.Response(200, json={"ok": True})
    terminal = httpx.Response(403, text="invalid")
    errors = iter([failed, terminal])

    async def pause(delay: float) -> None:
        suspended.set()
        await resume.wait()

    def respond(request: httpx.Request) -> httpx.Response:
        return success if request.url.path == "/ok" else next(errors)

    def diagnose(context: ResponseContext[object]) -> dict[str, object]:
        body = context.payload
        assert isinstance(body, dict)
        return {"upstream_code": body.get("code", "other_request")}

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        executor = HttpExecutor(client, RetryPolicy(2, 0, 0, 5), provider_name="test", sleep=pause)

        async def request(path: str) -> object:
            return await executor.request_json(
                "GET",
                f"https://api.example.org/{path}",
                stage="search",
                response_diagnostics=diagnose,
            )

        with wire_decode_counts(failed, success, terminal) as counts:
            pending = asyncio.create_task(request("retry"))
            try:
                await asyncio.wait_for(suspended.wait(), timeout=1)
                assert await request("ok") == {"ok": True}
            finally:
                resume.set()
                with pytest.raises(HttpStatusFailure) as caught:
                    await pending
    assert caught.value.status_code == 403
    assert caught.value.diagnostics["http_status"] == 403
    assert "upstream_code" not in caught.value.diagnostics
    assert counts == [1, 1, 1]
