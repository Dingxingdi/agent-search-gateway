"""Gemini Interactions adapter for the 2026-05-20 steps schema."""

from collections.abc import Mapping, Sequence
from typing import cast

from ...models import LLMInvocation
from ..contracts import ChatMessage
from .common import NativeLLMClient


class GeminiInteractionsClient(NativeLLMClient):
    _protocol = "gemini"
    _api_endpoint = "interactions"
    _endpoint_suffix = "/v1beta/interactions"

    def _headers(self) -> Mapping[str, str]:
        return {"x-goog-api-key": self._secret.reveal(), "Api-Revision": "2026-05-20"}

    def _body(
        self, invocation: LLMInvocation, messages: Sequence[ChatMessage]
    ) -> Mapping[str, object]:
        system, user = self._single_turn(messages)
        return {
            "model": invocation.model,
            **({"system_instruction": system} if system is not None else {}),
            "input": user,
            "store": False,
            **invocation.extra_body,
        }

    def _output_text(self, invocation: LLMInvocation, payload: Mapping[str, object]) -> str:
        status = payload.get("status")
        if not isinstance(status, str):
            raise self._native_failure(payload)
        if status != "completed":
            raise self._native_failure(payload, "provider_response")

        segment: list[Mapping[str, object]] = []
        previous_output = False
        for step in self._typed_items(payload.get("steps"), payload):
            step_type = cast(str, step["type"])
            if step_type == "function_call":
                raise self._native_failure(payload, "provider_response")
            is_output = step_type == "model_output"
            if is_output:
                if not previous_output:
                    segment.clear()
                segment.append(step)
            elif step_type in ("user_input", "thought") or step_type.endswith(("_call", "_result")):
                # A later input, reasoning step, or tool exchange supersedes the preceding output.
                segment.clear()
            previous_output = is_output

        parts = []
        for step in segment:
            step_status = step.get("status", "done")
            if not isinstance(step_status, str):
                raise self._native_failure(payload)
            if step_status != "done":
                raise self._native_failure(payload, "provider_response")
            for block in self._typed_items(step.get("content"), payload):
                if block["type"] == "text":
                    value = block.get("text")
                    if not isinstance(value, str):
                        raise self._native_failure(payload)
                    parts.append(value)
        return "".join(parts)
