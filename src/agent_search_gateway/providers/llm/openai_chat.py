"""OpenAI-compatible chat-completions LLM adapter."""

from collections.abc import Mapping, Sequence

from ...errors import ErrorCode, ExecutionFailure
from ...models import LLMInvocation
from ..contracts import ChatMessage
from ..diagnostics import best_effort_diagnostics
from ..response import ResponseContext
from .common import ProtocolLLMClient

_RESERVED_EXTRA_BODY_KEYS = frozenset({"model", "messages"})


def _payload_diagnostics(payload: object) -> Mapping[str, object]:
    if not isinstance(payload, dict):
        return {"category": "invalid_envelope", "semantic_result": "unknown"}
    error = payload.get("error")
    if isinstance(error, dict):
        return {
            "category": "provider_response",
            "semantic_result": "error",
            "response_kind": "object",
            "upstream_code": error.get("code"),
            "upstream_type": error.get("type"),
            "upstream_message": error.get("message"),
        }
    choices = payload.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        message = choices[0].get("message")
        if isinstance(message, dict):
            content = message.get("content")
            if isinstance(content, str) and content.strip():
                return {"semantic_result": "success", "response_kind": "object"}
    return {"category": "invalid_envelope", "semantic_result": "unknown", "response_kind": "object"}


def _response_diagnostics(response: ResponseContext[object]) -> Mapping[str, object]:
    try:
        payload = response.payload
    except ValueError:
        return {"category": "decode", "semantic_result": "unknown"}
    return _payload_diagnostics(payload)


class OpenAIChatCompletionsClient(ProtocolLLMClient):
    _endpoint_suffix = "/v1/chat/completions"

    def _headers(self) -> Mapping[str, str]:
        return {"Authorization": f"Bearer {self._secret.reveal()}"}

    def _validate_request(self, invocation: LLMInvocation, messages: Sequence[ChatMessage]) -> None:
        if invocation.provider != self.name:
            raise ExecutionFailure(
                ErrorCode.LLM_STAGE_FAILED,
                f"LLM invocation provider {invocation.provider} does not match {self.name}",
            )
        collisions = _RESERVED_EXTRA_BODY_KEYS.intersection(invocation.extra_body)
        if collisions:
            raise ExecutionFailure(
                ErrorCode.LLM_STAGE_FAILED,
                f"LLM extra_body cannot override: {', '.join(sorted(collisions))}",
            )

    def _body(
        self, invocation: LLMInvocation, messages: Sequence[ChatMessage]
    ) -> Mapping[str, object]:
        return {
            "model": invocation.model,
            "messages": [dict(message) for message in messages],
            **invocation.extra_body,
        }

    def _response_diagnostics(
        self, invocation: LLMInvocation, response: ResponseContext[object]
    ) -> Mapping[str, object]:
        return _response_diagnostics(response)

    def _extract_content(self, invocation: LLMInvocation, payload: object) -> str:
        diagnostics = best_effort_diagnostics(lambda: _payload_diagnostics(payload))
        if not isinstance(payload, dict):
            raise self._protocol_failure("response must be an object", diagnostics=diagnostics)
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices:
            raise self._protocol_failure("response choices are missing", diagnostics=diagnostics)
        first = choices[0]
        if not isinstance(first, dict):
            raise self._protocol_failure("response choice is invalid", diagnostics=diagnostics)
        message = first.get("message")
        if not isinstance(message, dict):
            raise self._protocol_failure("response message is missing", diagnostics=diagnostics)
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            raise self._protocol_failure("response content is empty", diagnostics=diagnostics)
        return content
