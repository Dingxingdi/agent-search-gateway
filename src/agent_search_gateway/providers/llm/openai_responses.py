"""OpenAI Responses adapter for synchronous, stateless text generation."""

from collections.abc import Mapping, Sequence

from ...models import LLMInvocation
from ..contracts import ChatMessage
from .common import NativeLLMClient


class OpenAIResponsesClient(NativeLLMClient):
    _protocol = "openai"
    _api_endpoint = "responses"
    _endpoint_suffix = "/v1/responses"

    def _headers(self) -> Mapping[str, str]:
        return {"Authorization": f"Bearer {self._secret.reveal()}"}

    def _body(
        self, invocation: LLMInvocation, messages: Sequence[ChatMessage]
    ) -> Mapping[str, object]:
        system, user = self._single_turn(messages)
        return {
            "model": invocation.model,
            **({"instructions": system} if system is not None else {}),
            "input": user,
            "store": False,
            **invocation.extra_body,
        }

    def _output_text(self, invocation: LLMInvocation, payload: Mapping[str, object]) -> str:
        status = payload.get("status")
        if status != "completed":
            category = "provider_response" if isinstance(status, str) else "invalid_envelope"
            raise self._native_failure(payload, category)

        final = []
        compatible = []
        pending_shell_calls: set[str] = set()
        for item in self._typed_items(payload.get("output"), payload):
            kind = item["type"]
            if kind in (
                "function_call",
                "custom_tool_call",
                "computer_call",
                "mcp_approval_request",
                "apply_patch_call",
                "local_shell_call",
            ) or (kind == "tool_search_call" and item.get("execution") == "client"):
                raise self._native_failure(payload, "provider_response")
            if kind == "shell_call":
                call_id = item.get("call_id")
                if not isinstance(call_id, str) or not call_id:
                    raise self._native_failure(payload)
                pending_shell_calls.add(call_id)
            if kind == "shell_call_output" and item.get("status", "completed") == "completed":
                call_id = item.get("call_id")
                if isinstance(call_id, str):
                    pending_shell_calls.discard(call_id)
            if kind == "message":
                phase = item.get("phase")
                if phase is None:
                    compatible.append(item)
                elif not isinstance(phase, str):
                    raise self._native_failure(payload)
                elif phase == "final_answer":
                    final.append(item)

        if pending_shell_calls:
            raise self._native_failure(payload, "provider_response")

        parts = []
        for message in final or compatible:
            if message.get("role") != "assistant" or not isinstance(message.get("status"), str):
                raise self._native_failure(payload)
            if message["status"] != "completed":
                raise self._native_failure(payload, "provider_response")
            for part in self._typed_items(message.get("content"), payload):
                if part["type"] == "refusal":
                    raise self._native_failure(payload, "provider_response")
                if part["type"] == "output_text":
                    value = part.get("text")
                    if not isinstance(value, str):
                        raise self._native_failure(payload)
                    parts.append(value)
        return "".join(parts)
