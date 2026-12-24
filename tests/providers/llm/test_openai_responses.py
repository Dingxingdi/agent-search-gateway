import json
from collections.abc import Mapping
from operator import itemgetter
from pathlib import Path

import httpx
import pytest

from agent_search_gateway.config import resolve_config
from agent_search_gateway.contracts.execution import LLMInvocation
from agent_search_gateway.errors import ErrorCode, ProtocolFailure
from agent_search_gateway.observability import DiagnosticText
from agent_search_gateway.providers.defaults import build_default_registry
from agent_search_gateway.providers.llm.openai_responses import OpenAIResponsesClient
from agent_search_gateway.runtime import Runtime
from agent_search_gateway.storage.paths import RuntimePaths
from tests.support.native_llm import NativeContract


def _message(*parts: object, **fields: object) -> dict[str, object]:
    return {
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "content": list(parts),
        **fields,
    }


def _text(value: object) -> dict[str, object]:
    return {"type": "output_text", "text": value}


def _output(*items: object, **fields: object) -> dict[str, object]:
    return {"status": "completed", "output": list(items), **fields}


async def test_responses_sends_stateless_input_and_returns_final_text(tmp_path: Path) -> None:
    invocation = LLMInvocation("proxy", "m", {"temperature": 0.25})
    raw = {
        "providers": {
            "proxy": {
                "type": "llm",
                "protocol": "openai",
                "api_endpoint": "responses",
                "web": {"enabled": True, "model": "m"},
                "credentials": [{"api_url": "https://llm.test", "api_key_env": "TEST_TOKEN"}],
            },
        },
        "fetch_llm": {"providers": [{"provider": "proxy", "model": "m"}]},
        "retry": {"max_attempts": 1},
    }
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json=_output(
                {"type": "reasoning", "summary": "private"},
                _message(_text("commentary"), phase="commentary"),
                _message(_text("older fallback")),
                {"type": "web_search_call", "status": "completed"},
                _message(_text(" final"), _text(" "), phase="final_answer"),
                _message(_text("answer\n"), phase="final_answer"),
            ),
        )

    runtime = await Runtime.build(
        resolve_config(raw, build_default_registry(), {"TEST_TOKEN": "fixture"}),
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    try:
        result = await runtime.llm_clients["proxy"].complete_text(
            invocation, [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
        )
    finally:
        await runtime.aclose()
    assert len(requests) == 1
    request = requests[0]
    assert request.method == "POST"
    assert str(request.url) == "https://llm.test/v1/responses"
    assert request.headers["Authorization"] == "Bearer " + "fixture"
    assert json.loads(request.content) == {
        "model": "m",
        "instructions": "s",
        "input": "u",
        "store": False,
        "temperature": 0.25,
    }
    assert result == " final answer\n"


class TestResponses(NativeContract):
    client_type = OpenAIResponsesClient
    path = "/v1/responses"
    headers = {"authorization": "Bearer " + "fixture"}
    options = {"tools": [{"type": "web_search"}], "temperature": 0.25}
    fitted_user = staticmethod(itemgetter("input"))
    envelope = staticmethod(lambda text: _output(_message(_text(text))))

    @staticmethod
    def expected_body(
        model: str, system: str | None, user: str, options: Mapping[str, object]
    ) -> Mapping[str, object]:
        body: dict[str, object] = {"model": model}
        if system is not None:
            body["instructions"] = system
        return {**body, "input": user, "store": False, **options}

    @pytest.mark.parametrize(
        "field,value",
        [
            (field, None)
            for field in (
                "model",
                "input",
                "instructions",
                "conversation",
                "previous_response_id",
                "background_options",
            )
        ]
        + [
            (field, value)
            for field in ("store", "stream", "background")
            for value in (True, None, 0, "private")
        ],
    )
    async def test_invalid_options(
        self, field: str, value: object, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self.reject_before_fit(
            LLMInvocation("proxy", "m", {field: value}),
            [{"role": "user", "content": "q"}],
            monkeypatch,
        )

    @pytest.mark.parametrize(
        "payload,category",
        [
            ([], "invalid_envelope"),
            ({"output": []}, "invalid_envelope"),
            ({"status": "completed", "output_text": "SDK only"}, "invalid_envelope"),
            (_output(output={}), "invalid_envelope"),
            (_output(None), "invalid_envelope"),
            (_output({"type": []}), "invalid_envelope"),
            (_output(_message(_text("answer"), role="user")), "invalid_envelope"),
            (_output(_message(_text("answer"), status="in_progress")), "provider_response"),
            (_output(_message(content={})), "invalid_envelope"),
            (_output(_message(_text("bad"), phase=[]), _message(_text("ok"))), "invalid_envelope"),
            (_output(_message(None)), "invalid_envelope"),
            (_output(_message(_text(True))), "invalid_envelope"),
            (_output(_message(_text(" \n"))), "empty_output"),
            (_output(_message(_text("comment"), phase="commentary")), "empty_output"),
            (_output(_message(_text("partial"), {"type": "refusal"})), "provider_response"),
            (
                _output(_message(_text("partial")), error={"code": [], "message": "private"}),
                "provider_response",
            ),
            *[
                (_output(status=status), "provider_response")
                for status in ("incomplete", "failed", "in_progress", "cancelled")
            ],
            *[
                (_output(_message(_text("partial")), {"type": kind}), "provider_response")
                for kind in (
                    "function_call",
                    "custom_tool_call",
                    "computer_call",
                    "mcp_approval_request",
                    "apply_patch_call",
                    "local_shell_call",
                )
            ],
        ],
    )
    async def test_unusable_envelope_exhausts(self, payload: object, category: str) -> None:
        requests = []

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json=payload)

        async with self.client(respond, attempts=2) as client:
            with pytest.raises(ProtocolFailure) as caught:
                await client.complete_text(
                    LLMInvocation("proxy", "m", {}), [{"role": "user", "content": "q"}]
                )
        assert len(requests) == 2 and requests[0].content == requests[1].content
        assert caught.value.code == ErrorCode.PROTOCOL_ERROR
        assert caught.value.diagnostics["category"] == category
        assert "private" not in str(caught.value)
        if isinstance(payload, dict) and isinstance(payload.get("status"), str):
            upstream_status = caught.value.diagnostics["upstream_status"]
            assert isinstance(upstream_status, DiagnosticText)
            assert upstream_status.text == payload["status"]
            assert "status" not in caught.value.diagnostics

    @pytest.mark.parametrize(
        "items,usable",
        [
            ([{"type": "shell_call", "call_id": "one"}], False),
            (
                [
                    {"type": "shell_call", "call_id": "one"},
                    {"type": "shell_call_output", "call_id": "another", "status": "completed"},
                ],
                False,
            ),
            (
                [
                    {"type": "shell_call", "call_id": "one"},
                    {"type": "shell_call_output", "call_id": "one", "output": []},
                ],
                False,
            ),
            (
                [
                    {"type": "shell_call", "call_id": "one"},
                    {"type": "shell_call_output", "call_id": "one", "status": "completed"},
                ],
                True,
            ),
            (
                [
                    {"type": "shell_call", "call_id": "one"},
                    {"type": "shell_call_output", "call_id": "one", "status": "incomplete"},
                ],
                False,
            ),
            ([{"type": "tool_search_call", "execution": "client"}], False),
            ([{"type": "tool_search_call", "execution": "server"}], True),
            ([{"type": "future_metadata", "opaque": True}], True),
        ],
    )
    async def test_pending_or_hosted_tool(
        self, items: list[dict[str, object]], usable: bool
    ) -> None:
        payload = _output(*items, _message(_text("answer")))
        async with self.client(lambda _: httpx.Response(200, json=payload)) as client:
            operation = client.complete_text(
                LLMInvocation("proxy", "m"), [{"role": "user", "content": "q"}]
            )
            if usable:
                assert await operation == "answer"
            else:
                with pytest.raises(ProtocolFailure) as caught:
                    await operation
                assert caught.value.diagnostics["category"] == "provider_response"

    @pytest.mark.parametrize(
        "initial",
        [
            httpx.Response(200, text="bad-json"),
            httpx.Response(200, json=_output(status="cancelled")),
        ],
    )
    async def test_protocol_retry_then_legacy_messages(self, initial: httpx.Response) -> None:
        payload = _output(
            _message(_text(" a"), {"type": "unknown", "opaque": []}, phase=None),
            _message({"type": "output_text", "text": " b ", "annotations": {"malformed": True}}),
            error=None,
            usage=False,
        )
        responses = iter([initial, httpx.Response(200, json=payload)])
        async with self.client(lambda _: next(responses), attempts=2) as client:
            assert (
                await client.complete_text(
                    LLMInvocation("proxy", "m", {}), [{"role": "user", "content": "q"}]
                )
                == " a b "
            )
