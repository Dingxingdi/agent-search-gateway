"""Anthropic Messages adapter for a single text turn."""

from collections.abc import Mapping, Sequence

from ...models import LLMInvocation
from ..contracts import ChatMessage
from .common import NativeLLMClient


class AnthropicMessagesClient(NativeLLMClient):
    _protocol = "anthropic"
    _api_endpoint = "messages"
    _endpoint_suffix = "/v1/messages"
    _status_field = "stop_reason"

    def _headers(self) -> Mapping[str, str]:
        return {"x-api-key": self._secret.reveal(), "anthropic-version": "2023-06-01"}

    def _body(
        self, invocation: LLMInvocation, messages: Sequence[ChatMessage]
    ) -> Mapping[str, object]:
        system, user = self._single_turn(messages)
        return {
            "model": invocation.model,
            **({"system": system} if system is not None else {}),
            "messages": [{"role": "user", "content": user}],
            **invocation.extra_body,
        }

    def _output_text(self, invocation: LLMInvocation, payload: Mapping[str, object]) -> str:
        if payload.get("type") == "error":
            raise self._native_failure(payload, "provider_response")
        if payload.get("type") != "message" or payload.get("role") != "assistant":
            raise self._native_failure(payload)
        reason = payload.get("stop_reason")
        if not isinstance(reason, str):
            raise self._native_failure(payload)
        if reason == "stop_sequence":
            sequences = invocation.extra_body.get("stop_sequences")
            if not (
                isinstance(sequences, list)
                and sequences
                and all(isinstance(sequence, str) and sequence for sequence in sequences)
            ):
                raise self._native_failure(payload, "provider_response")
        elif reason != "end_turn":
            raise self._native_failure(payload, "provider_response")

        parts: list[str] = []
        for block in self._typed_items(payload.get("content"), payload):
            block_type = block["type"]
            if block_type in ("tool_use", "refusal"):
                raise self._native_failure(payload, "provider_response")
            if block_type == "server_tool_use" or (
                isinstance(block_type, str) and block_type.endswith("_tool_result")
            ):
                # Text before a hosted tool finishes can be a preamble to the final answer.
                parts.clear()
            elif block_type == "text":
                value = block.get("text")
                if not isinstance(value, str):
                    raise self._native_failure(payload)
                parts.append(value)
        return "".join(parts)
