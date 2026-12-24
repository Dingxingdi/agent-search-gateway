import json
from collections.abc import Mapping
from pathlib import Path

import httpx
import pytest

from agent_search_gateway.config import resolve_config
from agent_search_gateway.contracts.execution import LLMInvocation
from agent_search_gateway.errors import ErrorCode, ProtocolFailure
from agent_search_gateway.observability import DiagnosticText
from agent_search_gateway.providers.defaults import build_default_registry
from agent_search_gateway.providers.llm.anthropic_messages import AnthropicMessagesClient
from agent_search_gateway.runtime import Runtime
from agent_search_gateway.storage.paths import RuntimePaths
from tests.support.native_llm import NativeContract


def _text(value: object) -> dict[str, object]:
    return {"type": "text", "text": value}


def _message(*blocks: object, **fields: object) -> dict[str, object]:
    return {
        "type": "message",
        "role": "assistant",
        "stop_reason": "end_turn",
        "content": list(blocks),
        **fields,
    }


async def test_messages_sends_version_and_parses_final_json_after_search(tmp_path: Path) -> None:
    options = {"max_tokens": 64, "tools": [{"type": "web_search_20250305", "name": "web_search"}]}
    provider = {"provider": "proxy", "model": "m", "extra_body": options}
    config = resolve_config(
        {
            "providers": {
                "proxy": {
                    "type": "llm",
                    "protocol": "anthropic",
                    "api_endpoint": "messages",
                    "web": {"enabled": True, "model": "m", "extra_body": options},
                    "credentials": [{"api_url": "https://llm.test", "api_key_env": "TEST_TOKEN"}],
                }
            },
            "fetch_llm": {"providers": [provider]},
            "retry": {"max_attempts": 1},
        },
        build_default_registry(),
        {"TEST_TOKEN": "fixture"},
    )
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json=_message(
                _text("I will search for that."),
                {"type": "thinking", "thinking": "private"},
                {"type": "server_tool_use", "id": "search", "name": "web_search"},
                {"type": "web_search_tool_result", "tool_use_id": "search", "content": []},
                _text('{"answer":"first '),
                {"type": "redacted_thinking", "data": "private"},
                _text('second"}'),
            ),
        )

    runtime = await Runtime.build(
        config,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    try:
        result = await runtime.llm_clients["proxy"].complete_json(
            LLMInvocation("proxy", "m", options),
            [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}],
        )
    finally:
        await runtime.aclose()
    assert result == {"answer": "first second"}
    (request,) = requests
    assert request.method == "POST"
    assert str(request.url) == "https://llm.test/v1/messages"
    assert request.headers["x-api-key"] == "fixture"
    assert request.headers["anthropic-version"] == "2023-06-01"
    assert json.loads(request.content) == {
        "model": "m",
        "system": "s",
        "messages": [{"role": "user", "content": "u"}],
        "max_tokens": 64,
        "tools": [{"type": "web_search_20250305", "name": "web_search"}],
    }


class TestMessages(NativeContract):
    client_type = AnthropicMessagesClient
    path = "/v1/messages"
    headers = {"x-api-key": "fixture", "anthropic-version": "2023-06-01"}
    options = {"max_tokens": 64, "tools": [{"type": "web_search_20250305", "name": "web_search"}]}
    fitted_user = staticmethod(lambda body: body["messages"][0]["content"])
    envelope = staticmethod(lambda text: _message(_text(text)))

    @staticmethod
    def expected_body(
        model: str, system: str | None, user: str, options: Mapping[str, object]
    ) -> Mapping[str, object]:
        body: dict[str, object] = {"model": model}
        if system is not None:
            body["system"] = system
        return {**body, "messages": [{"role": "user", "content": user}], **options}

    @pytest.mark.parametrize(
        "options",
        [
            {},
            *({"max_tokens": v} for v in (None, 0, -1, True, False, 1.0, "private")),
            *({"max_tokens": 1, k: None} for k in ("model", "system", "messages")),
            *({"max_tokens": 1, "stream": v} for v in (True, None, 0, "private")),
        ],
    )
    async def test_invalid_options(
        self, options: dict[str, object], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self.reject_before_fit(
            LLMInvocation("proxy", "m", options), [{"role": "user", "content": "q"}], monkeypatch
        )

    @pytest.mark.parametrize(
        "payload,category",
        [
            ([], "invalid_envelope"),
            ({"type": "error", "error": {"type": "bad_input"}}, "provider_response"),
            (_message(_text("partial"), type="error", error=None), "provider_response"),
            (_message(_text("partial"), error=False), "provider_response"),
            (_message(_text("partial"), type="other"), "invalid_envelope"),
            (_message(_text("partial"), role="user"), "invalid_envelope"),
            (_message(_text("partial"), stop_reason=None), "invalid_envelope"),
            (
                {k: v for k, v in _message(_text("partial")).items() if k != "stop_reason"},
                "invalid_envelope",
            ),
            *(
                (_message(_text("partial"), stop_reason=reason), "provider_response")
                for reason in (
                    "max_tokens",
                    "model_context_window_exceeded",
                    "refusal",
                    "tool_use",
                    "pause_turn",
                    "unknown",
                )
            ),
            (_message(content={}), "invalid_envelope"),
            (_message(_text("partial"), None), "invalid_envelope"),
            (_message(_text("partial"), {"type": []}), "invalid_envelope"),
            (_message(_text("partial"), {"type": "text"}), "invalid_envelope"),
            (_message(_text("partial"), _text(12)), "invalid_envelope"),
            (_message(_text("partial"), {"type": "tool_use"}), "provider_response"),
            (_message(_text("partial"), {"type": "refusal"}), "provider_response"),
            (_message({"type": "thinking", "thinking": "private"}), "empty_output"),
            (_message(_text(" ")), "empty_output"),
            *(
                (_message(_text("Searching."), {"type": block_type}, _text(" ")), "empty_output")
                for block_type in ("server_tool_use", "web_search_tool_result")
            ),
        ],
    )
    async def test_invalid_response(self, payload: object, category: str) -> None:
        requests: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json=payload)

        async with self.client(respond, attempts=2) as client:
            with pytest.raises(ProtocolFailure) as caught:
                await client.complete_text(
                    LLMInvocation("proxy", "m", self.options), [{"role": "user", "content": "q"}]
                )
        assert len(requests) == 2 and requests[0].content == requests[1].content
        assert caught.value.code == ErrorCode.PROTOCOL_ERROR
        assert caught.value.diagnostics["category"] == category
        if isinstance(payload, dict) and isinstance(payload.get("stop_reason"), str):
            status = caught.value.diagnostics["upstream_status"]
            assert isinstance(status, DiagnosticText) and status.text == payload["stop_reason"]
            assert "status" not in caught.value.diagnostics

    @pytest.mark.parametrize(
        "initial",
        [
            httpx.Response(200, text="{"),
            httpx.Response(200, json=_message(stop_reason="pause_turn")),
        ],
    )
    async def test_retry_recovers(self, initial: httpx.Response) -> None:
        payload = _message(
            {"type": "opaque", "value": "private"},
            {"type": "text", "text": " answer ", "citations": False},
            error=None,
            usage=False,
        )
        responses = iter([initial, httpx.Response(200, json=payload)])
        async with self.client(lambda _: next(responses), attempts=2) as client:
            assert (
                await client.complete_text(
                    LLMInvocation("proxy", "m", self.options), [{"role": "user", "content": "q"}]
                )
                == " answer "
            )

    @pytest.mark.parametrize(
        "invalid",
        [
            {},
            {"stop_sequences": []},
            {"stop_sequences": [""]},
            {"stop_sequences": "STOP"},
            {"stop_sequences": [None]},
        ],
    )
    async def test_stop_sequences_belong_to_current_invocation(
        self, invalid: dict[str, object]
    ) -> None:
        payload = _message(_text(" answer "), stop_reason="stop_sequence", stop_sequence="STOP")
        messages = [{"role": "user", "content": "q"}]
        async with self.client(lambda _: httpx.Response(200, json=payload)) as client:
            accepted = LLMInvocation("proxy", "m", {**self.options, "stop_sequences": ["STOP"]})
            assert await client.complete_text(accepted, messages) == " answer "
            rejected = LLMInvocation("proxy", "m", {**self.options, **invalid})
            with pytest.raises(ProtocolFailure) as caught:
                await client.complete_text(rejected, messages)
        assert caught.value.diagnostics["category"] == "provider_response"

    async def test_configured_sequence_requires_output(self) -> None:
        payload = _message(_text(" "), stop_reason="stop_sequence")
        async with self.client(lambda _: httpx.Response(200, json=payload)) as client:
            with pytest.raises(ProtocolFailure) as caught:
                await client.complete_text(
                    LLMInvocation("proxy", "m", {**self.options, "stop_sequences": ["STOP"]}),
                    [{"role": "user", "content": "q"}],
                )
        assert caught.value.diagnostics["category"] == "empty_output"
