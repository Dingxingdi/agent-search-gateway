"""Request preparation and execution shared by the LLM protocol adapters."""

import asyncio
import json
import logging
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from functools import partial
from typing import TypeVar

import httpx

from ...config.loader import ResolvedInputLimits
from ...contracts.execution import ChatMessage, LLMInvocation
from ...credentials.retry import RetryPolicy, retry_async
from ...errors import ErrorCode, ExecutionFailure, ProtocolFailure
from ...input_limits import InputBudgetUnfit, PreparedInput, fit_messages_to_budget
from ...observability import SecretValue, log_event
from ...observability.diagnostics import (
    best_effort_diagnostics,
    diagnostic_fields_from_failure,
    safe_diagnostic_fields,
)
from ..http import HttpExecutor, join_endpoint
from ..response import ResponseContext
from .options import native_llm_option_error

_Result = TypeVar("_Result")


class ProtocolLLMClient(ABC):
    """Execute and fit a physical LLM request using the adapter's wire format."""

    _endpoint_suffix: str

    def __init__(
        self,
        *,
        name: str,
        api_url: str,
        secret: SecretValue,
        executor: HttpExecutor,
        retry_policy: RetryPolicy,
        request_body_bytes: int = ResolvedInputLimits().llm_request_body_bytes,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        logger: logging.Logger | None = None,
    ) -> None:
        self.name = name
        self._endpoint = join_endpoint(api_url, self._endpoint_suffix)
        self._secret = secret
        self._executor = executor
        self._retry_policy = retry_policy
        self._request_body_bytes = request_body_bytes
        self._sleep = sleep
        self._logger = logger or logging.getLogger(type(self).__module__)

    @abstractmethod
    def _headers(self) -> Mapping[str, str]: ...

    @abstractmethod
    def _validate_request(
        self, invocation: LLMInvocation, messages: Sequence[ChatMessage]
    ) -> None: ...

    @abstractmethod
    def _body(
        self, invocation: LLMInvocation, messages: Sequence[ChatMessage]
    ) -> Mapping[str, object]: ...

    @abstractmethod
    def _extract_content(self, invocation: LLMInvocation, payload: object) -> str: ...

    @abstractmethod
    def _response_diagnostics(
        self, invocation: LLMInvocation, response: ResponseContext[object]
    ) -> Mapping[str, object]: ...

    async def complete_text(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
    ) -> str:
        prepared = self.prepare_request(invocation, messages)
        return await self.complete_text_prepared(invocation, messages, prepared)

    async def complete_text_prepared(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
        prepared: PreparedInput,
    ) -> str:
        text = await self._run_prepared(invocation, messages, prepared, lambda content: content)
        self._log_protocol_completed(invocation, messages, output_chars=len(text))
        return text

    async def complete_json(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
    ) -> Mapping[str, object]:
        prepared = self.prepare_request(invocation, messages)
        return await self.complete_json_prepared(invocation, messages, prepared)

    async def complete_json_prepared(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
        prepared: PreparedInput,
    ) -> Mapping[str, object]:
        result = await self._run_prepared(invocation, messages, prepared, self._decode_json_object)
        output_chars = len(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        self._log_protocol_completed(invocation, messages, output_chars=output_chars)
        return result

    async def _run_prepared(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
        prepared: PreparedInput,
        decode: Callable[[str], _Result],
    ) -> _Result:
        protocol_attempt = 0

        def before_attempt(attempt: int) -> None:
            nonlocal protocol_attempt
            protocol_attempt = attempt
            self._log_protocol_attempt(invocation, messages, attempt)

        async def operation() -> _Result:
            payload = await self._executor.request_json(
                "POST",
                self._endpoint,
                stage="llm",
                headers=self._headers(),
                prepared_body=prepared,
                private_options=invocation.private,
                protocol_attempt=protocol_attempt,
                response_diagnostics=partial(self._response_diagnostics, invocation),
            )
            try:
                return decode(self._extract_content(invocation, payload))
            except ProtocolFailure as exc:
                if not invocation.private:
                    raise
                fields = safe_diagnostic_fields(exc.diagnostics, private_options=True)
            # Drop upstream echoes and decoder exception chains before retry and stage logging.
            raise self._protocol_failure("unusable LLM response", diagnostics=fields)

        return await retry_async(
            self._retry_policy,
            operation,
            is_retryable=lambda exc: isinstance(exc, ProtocolFailure),
            sleep=self._sleep,
            before_attempt=before_attempt,
            on_retry=lambda attempt, exc, delay: self._log_protocol_retry(
                invocation,
                messages,
                attempt,
                exc,
                delay,
            ),
        )

    def _decode_json_object(self, content: str) -> Mapping[str, object]:
        try:
            decoded = json.loads(content)
        except (ValueError, RecursionError) as exc:
            raise self._protocol_failure(
                "content was not valid JSON",
                diagnostics={
                    "category": "invalid_json",
                    "semantic_result": "unknown",
                    "response_kind": "object",
                },
            ) from exc
        if not isinstance(decoded, dict):
            raise self._protocol_failure(
                "JSON content must be an object",
                diagnostics={
                    "category": "invalid_envelope",
                    "semantic_result": "unknown",
                    "response_kind": "object",
                },
            )
        return decoded

    def _log_protocol_attempt(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
        attempt: int,
    ) -> None:
        message_count, input_chars, extra_body_keys = self._protocol_metadata(invocation, messages)
        log_event(
            self._logger,
            logging.DEBUG,
            "llm_protocol_attempt_started",
            provider=self.name,
            stage="llm",
            model=invocation.diagnostic_model,
            message_count=message_count,
            input_chars=input_chars,
            extra_body_keys=extra_body_keys,
            attempt=attempt,
        )

    def _log_protocol_retry(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
        attempt: int,
        exc: BaseException,
        delay: float,
    ) -> None:
        message_count, input_chars, extra_body_keys = self._protocol_metadata(invocation, messages)
        log_event(
            self._logger,
            logging.DEBUG,
            "provider_retrying",
            provider=self.name,
            stage="llm",
            model=invocation.diagnostic_model,
            message_count=message_count,
            input_chars=input_chars,
            extra_body_keys=extra_body_keys,
            attempt=attempt,
            error_type=type(exc).__name__,
            delay_ms=max(0, int(delay * 1000)),
            reason="protocol_retry",
            next_attempt=attempt + 1,
            retry_scope="protocol",
            exc_info=False,
            **diagnostic_fields_from_failure(exc, private_options=invocation.private),
        )

    def _log_protocol_completed(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
        *,
        output_chars: int,
    ) -> None:
        message_count, input_chars, extra_body_keys = self._protocol_metadata(invocation, messages)
        log_event(
            self._logger,
            logging.DEBUG,
            "llm_protocol_completed",
            provider=self.name,
            stage="llm",
            model=invocation.diagnostic_model,
            message_count=message_count,
            input_chars=input_chars,
            extra_body_keys=extra_body_keys,
            output_chars=output_chars,
        )

    @staticmethod
    def _protocol_metadata(
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
    ) -> tuple[int, int, str]:
        return (
            len(messages),
            sum(len(value) for message in messages for value in message.values()),
            "-" if invocation.private else ",".join(sorted(invocation.extra_body)) or "-",
        )

    async def aclose(self) -> None:
        await self._executor.aclose()

    def prepare_request(
        self, invocation: LLMInvocation, messages: Sequence[ChatMessage]
    ) -> PreparedInput:
        """Validate and fit one request for all physical clients of this alias."""
        self._validate_request(invocation, messages)

        original_bytes: int | None = None

        def encode(candidate: Sequence[ChatMessage]) -> bytes:
            nonlocal original_bytes
            body = self._body(invocation, candidate)
            content = httpx.Request("POST", self._endpoint, json=body).content
            if original_bytes is None:
                original_bytes = len(content)
            return content

        try:
            return fit_messages_to_budget(
                messages,
                max_bytes=self._request_body_bytes,
                encode=encode,
                preview_projector=(
                    None if invocation.private else self._executor.input_preview_projector()
                ),
            )
        except InputBudgetUnfit:
            sizes = {"limit_bytes": self._request_body_bytes}
            if original_bytes is not None:
                sizes["request_body_original_bytes"] = original_bytes
            log_event(
                self._logger,
                logging.DEBUG,
                "input_rejected",
                exc_info=False,
                reason="input_budget_unfit",
                **sizes,
            )
        raise ExecutionFailure(
            ErrorCode.LLM_STAGE_FAILED, "input_budget_unfit", reason="input_budget_unfit"
        )

    def _protocol_failure(
        self, reason: str, *, diagnostics: Mapping[str, object] | None = None
    ) -> ProtocolFailure:
        return ProtocolFailure(
            ErrorCode.PROTOCOL_ERROR, f"{self.name}/llm: {reason}", diagnostics=diagnostics
        )


class NativeLLMClient(ProtocolLLMClient):
    """Map a single text turn and classify failures using only consumed REST fields."""

    _protocol: str
    _api_endpoint: str
    _status_field = "status"

    def _validate_request(self, invocation: LLMInvocation, messages: Sequence[ChatMessage]) -> None:
        if invocation.provider != self.name:
            raise ExecutionFailure(ErrorCode.LLM_STAGE_FAILED, "LLM provider mismatch")
        option_error = native_llm_option_error(
            self._protocol, self._api_endpoint, invocation.extra_body
        )
        if option_error:
            raise ExecutionFailure(ErrorCode.LLM_STAGE_FAILED, option_error)
        self._single_turn(messages)

    @staticmethod
    def _single_turn(messages: Sequence[ChatMessage]) -> tuple[str | None, str]:
        roles = ("system", "user") if len(messages) == 2 else ("user",)
        if len(messages) != len(roles) or any(
            not isinstance(message, Mapping)
            or message.get("role") != role
            or not isinstance(message.get("content"), str)
            for message, role in zip(messages, roles, strict=True)
        ):
            raise ExecutionFailure(ErrorCode.LLM_STAGE_FAILED, "Expected a single text turn")
        return (messages[0]["content"] if len(messages) == 2 else None), messages[-1]["content"]

    @abstractmethod
    def _output_text(self, invocation: LLMInvocation, payload: Mapping[str, object]) -> str: ...

    def _diagnostics(self, payload: object, category: str | None) -> Mapping[str, object]:
        fields: dict[str, object] = {"semantic_result": "success"}
        if category:
            fields.update(
                category=category,
                semantic_result={"provider_response": "error", "empty_output": "empty"}.get(
                    category, "unknown"
                ),
            )
        if isinstance(payload, dict):
            fields["response_kind"] = "object"
            fields["upstream_status"] = payload.get(self._status_field)
            error = payload.get("error")
            if isinstance(error, dict):
                fields.update(
                    upstream_code=error.get("code"),
                    upstream_type=error.get("type"),
                    upstream_message=error.get("message"),
                )
        elif isinstance(payload, list):
            fields["response_kind"] = "array"
        return fields

    def _native_failure(
        self, payload: object, category: str = "invalid_envelope"
    ) -> ProtocolFailure:
        return self._protocol_failure(
            "unusable native LLM response",
            diagnostics=best_effort_diagnostics(lambda: self._diagnostics(payload, category)),
        )

    def _typed_items(self, items: object, payload: object) -> Iterator[Mapping[str, object]]:
        if not isinstance(items, list):
            raise self._native_failure(payload)
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("type"), str):
                raise self._native_failure(payload)
            yield item

    def _extract_content(self, invocation: LLMInvocation, payload: object) -> str:
        if not isinstance(payload, dict):
            raise self._native_failure(payload)
        if payload.get("error") is not None:
            raise self._native_failure(payload, "provider_response")
        text = self._output_text(invocation, payload)
        if not text.strip():
            raise self._native_failure(payload, "empty_output")
        return text

    def _response_diagnostics(
        self, invocation: LLMInvocation, response: ResponseContext[object]
    ) -> Mapping[str, object]:
        try:
            payload = response.payload
        except (ValueError, RecursionError):
            return {"category": "decode", "semantic_result": "unknown"}
        try:
            self._extract_content(invocation, payload)
        except ProtocolFailure as exc:
            return exc.diagnostics
        return best_effort_diagnostics(lambda: self._diagnostics(payload, None))
