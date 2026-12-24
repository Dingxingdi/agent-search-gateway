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
from agent_search_gateway.providers.llm.gemini_interactions import GeminiInteractionsClient
from agent_search_gateway.runtime import Runtime
from agent_search_gateway.storage.paths import RuntimePaths
from tests.support.native_llm import NativeContract


def _text(value: object) -> dict[str, object]:
    return {"type": "text", "text": value}


def _model_output(*blocks: object, **fields: object) -> dict[str, object]:
    return {"type": "model_output", "content": list(blocks), **fields}


def _interaction(*steps: object, **fields: object) -> dict[str, object]:
    return {"status": "completed", "steps": list(steps), **fields}


async def test_interactions_returns_last_contiguous_model_output(tmp_path: Path) -> None:
    options = {"tools": [{"type": "google_search"}]}
    provider = {"provider": "proxy", "model": "m", "extra_body": options}
    config = resolve_config(
        {
            "providers": {
                "proxy": {
                    "type": "llm",
                    "protocol": "gemini",
                    "api_endpoint": "interactions",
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
            json=_interaction(
                {"type": "user_input", "content": [_text("user")]},
                _model_output(_text("preliminary")),
                {"type": "thought", "summary": [_text("reasoning")]},
                {"type": "google_search_call", "id": "search", "arguments": {"queries": ["q"]}},
                {
                    "type": "google_search_result",
                    "call_id": "search",
                    "result": {"search_suggestions": "<div>source</div>"},
                },
                _model_output(_text(" first"), _text(" part ")),
                _model_output(
                    {"type": "text", "text": "second\n", "annotations": []}, status="done"
                ),
                {"type": "opaque", "data": "trailing metadata"},
            ),
        )

    runtime = await Runtime.build(
        config,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    try:
        result = await runtime.llm_clients["proxy"].complete_text(
            LLMInvocation("proxy", "m", options),
            [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}],
        )
    finally:
        await runtime.aclose()

    assert result == " first part second\n"
    (request,) = requests
    assert request.method == "POST"
    assert str(request.url) == "https://llm.test/v1beta/interactions"
    assert request.headers["x-goog-api-key"] == "fixture"
    assert request.headers["Api-Revision"] == "2026-05-20"
    assert json.loads(request.content) == {
        "model": "m",
        "system_instruction": "s",
        "input": "u",
        "store": False,
        "tools": [{"type": "google_search"}],
    }


class TestInteractions(NativeContract):
    client_type = GeminiInteractionsClient
    path = "/v1beta/interactions"
    headers = {"x-goog-api-key": "fixture", "api-revision": "2026-05-20"}
    options = {
        "tools": [{"type": "google_search"}],
        "store": False,
        "stream": False,
        "background": False,
    }
    fitted_user = staticmethod(lambda body: body["input"])
    envelope = staticmethod(lambda value: _interaction(_model_output(_text(value))))

    @staticmethod
    def expected_body(
        model: str, system: str | None, user: str, options: Mapping[str, object]
    ) -> Mapping[str, object]:
        body: dict[str, object] = {"model": model}
        if system is not None:
            body["system_instruction"] = system
        return {**body, "input": user, "store": False, **options}

    @pytest.mark.parametrize(
        "options",
        [
            *({key: None} for key in ("model", "input", "system_instruction")),
            *({key: None} for key in ("agent", "previous_interaction_id", "continuation_token")),
            {"continuation_token": "resume"},
            *(
                {key: value}
                for key in ("store", "stream", "background")
                for value in (True, None, 0, "private")
            ),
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
            (_interaction(error=False), "provider_response"),
            (_interaction(error={"type": [], "message": {}}), "provider_response"),
            ({"steps": [_model_output(_text("partial"))]}, "invalid_envelope"),
            *(
                (_interaction(_model_output(_text("partial")), status=status), "invalid_envelope")
                for status in (None, ["completed"], 3)
            ),
            *(
                (_interaction(_model_output(_text("partial")), status=status), "provider_response")
                for status in (
                    "requires_action",
                    "in_progress",
                    "failed",
                    "cancelled",
                    "incomplete",
                    "unknown",
                )
            ),
            ({"status": "completed", "outputs": [_text("legacy")]}, "invalid_envelope"),
            ({"status": "completed", "candidates": [_text("legacy")]}, "invalid_envelope"),
            (_interaction(steps={}), "invalid_envelope"),
            (_interaction({"type": []}), "invalid_envelope"),
            (_interaction(_model_output(_text("partial")), None), "invalid_envelope"),
            (_interaction(_model_output(content={})), "invalid_envelope"),
            (_interaction(_model_output(None)), "invalid_envelope"),
            (_interaction(_model_output({"type": []})), "invalid_envelope"),
            (_interaction(_model_output({"type": "text"})), "invalid_envelope"),
            (_interaction(_model_output(_text(10))), "invalid_envelope"),
            *(
                (
                    _interaction(_model_output(_text("partial"), status=status), _model_output()),
                    category,
                )
                for status, category in (
                    (None, "invalid_envelope"),
                    ([], "invalid_envelope"),
                    ("in_progress", "provider_response"),
                    ("completed", "provider_response"),
                )
            ),
            (
                _interaction({"type": "function_call"}, _model_output(_text("partial"))),
                "provider_response",
            ),
            (
                _interaction(_model_output(_text("partial")), {"type": "function_call"}),
                "provider_response",
            ),
            *(
                (
                    _interaction(
                        _model_output(_text("preliminary")), *({"type": kind} for kind in later)
                    ),
                    "empty_output",
                )
                for later in (
                    ("google_search_call",),
                    ("google_search_result",),
                    ("google_search_call", "google_search_result", "opaque"),
                    ("thought",),
                    ("user_input",),
                )
            ),
            (_interaction(), "empty_output"),
            (_interaction({"type": "user_input", "content": [_text("user")]}), "empty_output"),
            *(
                (
                    _interaction(
                        _model_output(_text("preliminary")), {"type": "thought"}, terminal
                    ),
                    "empty_output",
                )
                for terminal in (
                    _model_output(),
                    _model_output(_text(" ")),
                    _model_output({"type": "image", "data": "private"}),
                )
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
        if isinstance(payload, dict) and isinstance(payload.get("status"), str):
            status = caught.value.diagnostics["upstream_status"]
            assert isinstance(status, DiagnosticText) and status.text == payload["status"]
            assert "status" not in caught.value.diagnostics

    @pytest.mark.parametrize(
        "initial",
        [
            httpx.Response(200, text="{"),
            httpx.Response(200, json=_interaction(status="requires_action")),
        ],
    )
    async def test_retry_recovers(self, initial: httpx.Response) -> None:
        payload = _interaction(
            _model_output(content=None, status="in_progress"),
            {"type": "thought"},
            _model_output(
                {"type": "opaque"}, {"type": "text", "text": " answer ", "annotations": 3}
            ),
            {"type": "opaque", "data": "trailing metadata"},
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
