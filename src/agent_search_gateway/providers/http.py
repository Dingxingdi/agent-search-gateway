"""Shared HTTP execution boundary for provider adapters."""

import asyncio
import logging
import math
import random
import re
import time
import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import suppress
from datetime import UTC
from email.utils import parsedate_to_datetime
from typing import Any, Literal, cast

import httpx

from ..concurrency import join_cleanup
from ..contracts.options import validate_encoded_query
from ..credentials.rate_limit import RateGate, RateLimitWaitTimeout, consume_initial_rate_budget
from ..credentials.retry import RetryPolicy, retry_async
from ..errors import ConfigFailure, ErrorCode, ExecutionFailure, ProtocolFailure
from ..input_limits import PreparedInput, PreviewProjector
from ..observability.diagnostics import (
    best_effort_diagnostics,
    diagnostic_fields_from_failure,
    safe_diagnostic_fields,
    safe_failure_reason,
)
from ..observability.logging import (
    elapsed_ms,
    log_event,
    log_upstream_body_preview,
    make_input_preview_projector,
    seconds_to_ms,
)
from ..observability.redaction import http_endpoint_for_log
from .response import ResponseContext


def require_https_endpoint(value: object) -> None:
    """Validate with the same URL parser used to send the credential."""
    if isinstance(value, str) and value == value.strip():
        try:
            endpoint = httpx.URL(value)
        except (httpx.InvalidURL, UnicodeError, ValueError):
            pass
        else:
            if endpoint.scheme == "https" and endpoint.raw_host and not endpoint.userinfo:
                return
    raise ConfigFailure(ErrorCode.CONFIG_ERROR, "api_url requires an HTTPS URL without userinfo")


def validate_https_config(options: Mapping[str, object], has_api_key: bool) -> None:
    require_https_endpoint(options.get("api_url"))


def join_endpoint(base: str, suffix: str) -> str:
    """Add a provider path without appending it to a credential's query or fragment."""
    url, hash_mark, fragment = base.partition("#")
    path, question_mark, query = url.partition("?")
    path = path.rstrip("/")
    if suffix:
        path += "/" + suffix.lstrip("/")
    return path + question_mark + query + hash_mark + fragment


def append_query(url: str, encoded: str) -> str:
    """Preserve static pairs verbatim, including repeated and blank values."""
    base, hash_mark, fragment = url.partition("#")
    separator = "?" if "?" not in base else "&" if base.partition("?")[2] else ""
    return base + separator + encoded + hash_mark + fragment


def _request_query(
    url: str, params: Mapping[str, Any] | None
) -> tuple[str, Mapping[str, Any] | None]:
    if params and "?" in url:
        # HTTPX 0.28 replaces an existing query when given params. Keep its
        # normal scalar encoding and append the new fields exactly once.
        return append_query(url, str(httpx.QueryParams(params))), None
    return url, params


def validate_query_params(url: str, params: Mapping[str, object]) -> None:
    """Measure the same string that HTTPX will check when building this request."""
    request_url, separate = _request_query(url, params)
    validate_encoded_query(request_url if separate is None else str(httpx.QueryParams(separate)))


def is_retryable_http_status(status_code: int) -> bool:
    """Return whether the shared HTTP policy retries this response status."""
    return status_code in {408, 429} or status_code >= 500


_HTTP_DATE_PATTERN = re.compile(
    r"(?:(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun), [0-9]{2} [A-Za-z]{3} [0-9]{4} "
    r"|(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday), "
    r"[0-9]{2}-[A-Za-z]{3}-[0-9]{2} )"
    r"[0-9]{2}:[0-9]{2}:[0-9]{2} (?:GMT|UTC|[+-][0-9]{4})"
    r"|(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) [A-Za-z]{3} (?: [0-9]|[0-9]{2}) "
    r"[0-9]{2}:[0-9]{2}:[0-9]{2} [0-9]{4}"
)


def _parse_retry_after(value: str | None, *, now: float) -> float | None:
    if value is None:
        return None
    value = value.strip(" \t")
    if value.isascii() and value.isdecimal():
        seconds = float(value)
    else:
        # email.utils also accepts incomplete dates and ignores trailing tokens.
        if _HTTP_DATE_PATTERN.fullmatch(value) is None:
            return None
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=UTC)
            seconds = date.timestamp() - now
        except (TypeError, ValueError, OverflowError, OSError):
            return None
    return max(0.0, seconds) if math.isfinite(seconds) else None


class _OwnedStream(httpx.AsyncByteStream):
    """Finish transport cleanup even when HTTPX closes the stream inside aread()."""

    def __init__(self, stream: httpx.AsyncByteStream) -> None:
        self._stream = stream

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self._stream:
            yield chunk

    async def aclose(self) -> None:
        failure: Exception | None = None

        async def close() -> None:
            nonlocal failure
            try:
                await self._stream.aclose()
            except Exception as exc:
                failure = exc

        # Preserve caller cancellation even if cleanup fails at the same time.
        await join_cleanup(asyncio.create_task(close()))
        if failure is not None:
            raise failure


class _RetryableStatus(Exception):
    def __init__(
        self,
        status_code: int,
        diagnostics: Mapping[str, object],
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(str(status_code))
        self.status_code = status_code
        self.diagnostics = dict(diagnostics)
        self.retry_after_seconds = retry_after_seconds


class HttpStatusFailure(ExecutionFailure):
    """Internal HTTP failure with a machine-readable terminal status code."""

    def __init__(
        self,
        provider_name: str,
        stage: str,
        status_code: int,
        *,
        diagnostics: Mapping[str, object] | None = None,
    ) -> None:
        super().__init__(
            ErrorCode.ALL_PROVIDERS_FAILED,
            f"{provider_name}/{stage}: HTTP status {status_code}",
            diagnostics=diagnostics,
        )
        self.status_code = status_code


class ProviderResponseFailure(ExecutionFailure):
    """Provider-declared failure containing only inspector-approved safe diagnostics."""

    def __init__(
        self,
        provider_name: str,
        stage: str,
        *,
        status_code: int,
        retryable: bool,
        safe_reason: str,
        diagnostics: Mapping[str, object],
    ) -> None:
        super().__init__(
            ErrorCode.ALL_PROVIDERS_FAILED,
            f"{provider_name}/{stage}: provider response failure: {safe_reason}",
            diagnostics=diagnostics,
        )
        self.status_code = status_code
        self.retryable = retryable
        self.safe_reason = safe_reason


RequestHeaders = Mapping[str, str] | Callable[[], Mapping[str, str]]
ResponseDecoder = Callable[[httpx.Response], object]
ResponseInspector = Callable[[ResponseContext[object]], ProviderResponseFailure | None]
ResponseDiagnosticExtractor = Callable[[ResponseContext[object]], Mapping[str, object]]

_ResponseMode = Literal["json", "xml", "text", "custom"]


def _standard_decoder(response: httpx.Response, mode: _ResponseMode) -> Callable[[], object] | None:
    if mode == "json":
        return response.json
    if mode == "xml":
        return lambda: ET.fromstring(response.text)
    if mode == "text":
        return lambda: response.text
    return None


def _text_diagnostics(
    response: httpx.Response,
    response_context: ResponseContext[object],
    extract: ResponseDiagnosticExtractor | None,
    *,
    private_options: bool,
) -> Mapping[str, object]:
    # XML retains the same HTTP/text defaults before its provider-specific overlay.
    fields: dict[str, object] = {
        "response_kind": "text",
        "semantic_result": (
            "error" if not response.is_success else "success" if response.text.strip() else "empty"
        ),
    }
    if extract is not None:
        fields.update(
            best_effort_diagnostics(
                lambda: extract(response_context), private_options=private_options
            )
        )
    return fields


class HttpExecutor:
    """Execute JSON, XML or text HTTP requests with one retry and logging policy."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        retry_policy: RetryPolicy,
        *,
        provider_name: str,
        rate_gate: RateGate | None = None,
        rate_limit_error_code: ErrorCode = ErrorCode.ALL_PROVIDERS_FAILED,
        logger: logging.Logger | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = client
        self._rate_gate = rate_gate
        self._rate_limit_error_code = rate_limit_error_code
        self._retry_policy = retry_policy
        self._provider_name = provider_name
        self._logger = logger or logging.getLogger(__name__)
        self._sleep = sleep
        self._monotonic = monotonic

    def input_preview_projector(self) -> PreviewProjector | None:
        """Prepare input previews with the same redactor that will log the transport."""
        return make_input_preview_projector(self._logger)

    async def request_json(
        self,
        method: str,
        url: str,
        *,
        stage: str,
        headers: RequestHeaders | None = None,
        params: Mapping[str, Any] | None = None,
        json_body: object | None = None,
        prepared_body: PreparedInput | None = None,
        protocol_attempt: int | None = None,
        response_inspector: ResponseInspector | None = None,
        response_diagnostics: ResponseDiagnosticExtractor | None = None,
        response_decoder: ResponseDecoder | None = None,
        max_response_bytes: int | None = None,
        preview_bodies: bool = True,
        private_options: bool = False,
        inherit_client_defaults: bool = True,
    ) -> object:
        """Request JSON, optionally limiting successful response bytes before decoding.

        With ``max_response_bytes``, callers must keep the injected client's response
        hooks empty from each attempt's preflight through completion, including in
        request hooks and concurrent users of the client. The preflight rejects
        response hooks present at the start; it cannot prevent later mutation.
        Stable request-only hooks are supported.

        Incremental enforcement requires a streaming transport. Already-buffered
        successful bodies are size-checked before decoding, but allocations made by
        a supplied transport or hook before the executor receives the response cannot
        be undone. This is not an unconditional memory bound on injected client code.
        """
        (
            response,
            response_context,
            attempt,
            attempt_started,
            diagnostics,
        ) = await self._request_response(
            method,
            url,
            stage=stage,
            headers=headers,
            params=params,
            json_body=json_body,
            prepared_body=prepared_body,
            protocol_attempt=protocol_attempt,
            max_response_bytes=max_response_bytes,
            preview_bodies=preview_bodies,
            private_options=private_options,
            inherit_client_defaults=inherit_client_defaults,
            mode="custom" if response_decoder is not None else "json",
            response_inspector=response_inspector,
            response_diagnostics=response_diagnostics,
        )
        failure: ExecutionFailure | None
        try:
            if response_decoder is None:
                return response_context.payload
            decoded = response_decoder(response)
        except (ValueError, RecursionError) as exc:
            # Only the standard LLM envelope treats decoder depth as a protocol retry.
            if isinstance(exc, RecursionError) and (stage != "llm" or response_decoder is not None):
                raise
            failure = ProtocolFailure(
                ErrorCode.PROTOCOL_ERROR,
                f"{self._provider_name}/{stage}: response was not valid JSON",
                diagnostics={"category": "decode"},
            )
            if not private_options:
                failure.__cause__ = exc
        except ExecutionFailure as exc:
            failure = (
                self._private_failure(stage, response.status_code, exc) if private_options else exc
            )
        else:
            failure = None

        endpoint = None if private_options else http_endpoint_for_log(url)
        if response_decoder is not None:
            fields = (
                best_effort_diagnostics(
                    lambda: response_diagnostics(response_context), private_options=private_options
                )
                if response_diagnostics is not None
                else {}
            )
            if failure is not None:
                fields.update(safe_diagnostic_fields(failure.diagnostics))
                fields.setdefault(
                    "category",
                    "protocol" if isinstance(failure, ProtocolFailure) else "provider_response",
                )
                if fields.get("semantic_result") in (None, "success", "accepted"):
                    fields["semantic_result"] = "error"
            else:
                fields.setdefault("semantic_result", "success")
            for name in ("status", "http_status", "response_bytes", "content_type"):
                fields.pop(name, None)
            diagnostics = {**fields, **diagnostics}
            self._log_response_diagnostic(
                stage, endpoint, attempt, attempt_started, diagnostics, protocol_attempt
            )
        if failure is not None:
            failure.diagnostics = diagnostics
            self._log_failed(
                stage,
                endpoint,
                attempt,
                attempt_started,
                str(diagnostics.get("category", "decode"))
                if response_decoder is not None
                else "decode",
                protocol_attempt=protocol_attempt,
                diagnostics=diagnostics,
            )
            raise failure
        return decoded

    async def request_text(
        self,
        method: str,
        url: str,
        *,
        stage: str,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, Any] | None = None,
        json_body: object | None = None,
        prepared_body: PreparedInput | None = None,
        protocol_attempt: int | None = None,
        response_diagnostics: ResponseDiagnosticExtractor | None = None,
        preview_bodies: bool = True,
        private_options: bool = False,
    ) -> str:
        _, response_context, _, _, _ = await self._request_response(
            method,
            url,
            stage=stage,
            headers=headers,
            params=params,
            json_body=json_body,
            prepared_body=prepared_body,
            protocol_attempt=protocol_attempt,
            preview_bodies=preview_bodies,
            private_options=private_options,
            mode="text",
            response_diagnostics=response_diagnostics,
        )
        return cast(str, response_context.payload)

    async def request_xml(
        self,
        method: str,
        url: str,
        *,
        stage: str,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, object] | None = None,
        json_body: object | None = None,
        prepared_body: PreparedInput | None = None,
        protocol_attempt: int | None = None,
        response_diagnostics: ResponseDiagnosticExtractor | None = None,
        preview_bodies: bool = True,
        private_options: bool = False,
    ) -> ET.Element:
        _, response_context, _, _, _ = await self._request_response(
            method,
            url,
            stage=stage,
            headers=headers,
            params=params,
            json_body=json_body,
            prepared_body=prepared_body,
            protocol_attempt=protocol_attempt,
            preview_bodies=preview_bodies,
            private_options=private_options,
            mode="xml",
            response_diagnostics=response_diagnostics,
        )
        return cast(ET.Element, response_context.payload)

    async def _request_response(
        self,
        method: str,
        url: str,
        *,
        stage: str,
        mode: _ResponseMode,
        headers: RequestHeaders | None,
        params: Mapping[str, Any] | None,
        json_body: object | None,
        prepared_body: PreparedInput | None = None,
        protocol_attempt: int | None = None,
        response_inspector: ResponseInspector | None = None,
        response_diagnostics: ResponseDiagnosticExtractor | None = None,
        max_response_bytes: int | None = None,
        preview_bodies: bool = True,
        private_options: bool = False,
        inherit_client_defaults: bool = True,
    ) -> tuple[httpx.Response, ResponseContext[object], int, float, dict[str, object]]:
        preview_bodies = preview_bodies and not private_options
        defer_diagnostic = mode == "custom"
        if max_response_bytes is not None and (
            type(max_response_bytes) is not int or max_response_bytes <= 0
        ):
            raise ValueError("max_response_bytes must be a positive integer")
        if json_body is not None and prepared_body is not None:
            raise ValueError("json_body and prepared_body are mutually exclusive")
        attempt = 0
        attempt_started = self._monotonic()
        log_endpoint = None if private_options else http_endpoint_for_log(url)
        url, params = _request_query(url, params)
        protocol_fields = (
            {"protocol_attempt": protocol_attempt} if protocol_attempt is not None else {}
        )
        response_fields: dict[str, object] = {}

        def before_attempt(current_attempt: int) -> None:
            nonlocal attempt
            attempt = current_attempt

        def on_retry(current_attempt: int, exc: BaseException, delay: float) -> None:
            delay_ms = seconds_to_ms(delay)
            attempt_elapsed_ms = elapsed_ms(self._monotonic, attempt_started)
            if isinstance(exc, ProviderResponseFailure):
                details = dict(response_fields)
                details.pop("category", None)
                details.update(reason=exc.safe_reason, retryable=exc.retryable)
                log_event(
                    self._logger,
                    logging.DEBUG,
                    "http_retrying",
                    provider=self._provider_name,
                    stage=stage,
                    endpoint=log_endpoint,
                    attempt=current_attempt,
                    **protocol_fields,
                    delay_ms=delay_ms,
                    delay_source="backoff",
                    elapsed_ms=attempt_elapsed_ms,
                    category="provider_header",
                    retry_scheduled=True,
                    exc_info=False,
                    **details,
                )
                return
            if isinstance(exc, _RetryableStatus):
                details = safe_diagnostic_fields(exc.diagnostics)
                details.pop("category", None)
                log_event(
                    self._logger,
                    logging.WARNING,
                    "http_retrying",
                    provider=self._provider_name,
                    stage=stage,
                    endpoint=log_endpoint,
                    attempt=current_attempt,
                    **protocol_fields,
                    delay_ms=delay_ms,
                    delay_source=(
                        "retry_after" if exc.retry_after_seconds is not None else "backoff"
                    ),
                    elapsed_ms=attempt_elapsed_ms,
                    category="status",
                    exc_info=False,
                    **details,
                )
                return
            log_event(
                self._logger,
                logging.WARNING,
                "http_retrying",
                provider=self._provider_name,
                stage=stage,
                endpoint=log_endpoint,
                attempt=current_attempt,
                **protocol_fields,
                delay_ms=delay_ms,
                delay_source="backoff",
                elapsed_ms=attempt_elapsed_ms,
                category="transport",
                exc_info=False,
                **({} if private_options else {"transport_type": type(exc).__name__}),
            )

        async def operation() -> tuple[httpx.Response, ResponseContext[object]]:
            nonlocal attempt_started, response_fields
            response_fields = {}
            retry_after_seconds = None
            timeout = self._retry_policy.request_timeout_seconds
            build_request = self._client.build_request if inherit_client_defaults else httpx.Request
            auth = httpx.USE_CLIENT_DEFAULT if inherit_client_defaults else None
            request = build_request(
                method,
                url,
                headers=None if callable(headers) else headers,
                params=params,
                json=json_body,
                content=prepared_body.content if prepared_body is not None else None,
                extensions={"timeout": httpx.Timeout(timeout).as_dict()},
            )

            def start_attempt() -> None:
                nonlocal attempt_started
                if callable(headers):
                    request.headers.update(headers())
                if max_response_bytes is not None:
                    # HTTPX runs response hooks before giving us the stream to bound.
                    if self._client.event_hooks.get("response"):
                        raise ValueError("Bounded requests do not support HTTPX response hooks")
                    request.headers["Accept-Encoding"] = "identity"
                if prepared_body is not None:
                    request.headers["Content-Type"] = "application/json"
                log_event(
                    self._logger,
                    logging.DEBUG,
                    "http_attempt_started",
                    provider=self._provider_name,
                    stage=stage,
                    endpoint=log_endpoint,
                    attempt=attempt,
                    exc_info=False,
                    **protocol_fields,
                )
                attempt_started = self._monotonic()

            if self._rate_gate is None:
                start_attempt()
            else:
                await self._wait_for_rate(self._rate_gate, stage, attempt, start_attempt)
            response = None
            bounded_response: httpx.Response | None = None
            read_failure: ProtocolFailure | None = None
            received_bytes = 0
            body_complete = False
            incomplete_category: str | None = None
            try:
                if max_response_bytes is None:
                    response = await self._client.send(
                        request, auth=auth, follow_redirects=False, stream=True
                    )
                    try:
                        retry_after_seconds = self._on_response_headers(response)
                        if not response.is_closed and isinstance(
                            response.stream, httpx.AsyncByteStream
                        ):
                            response.stream = _OwnedStream(response.stream)
                        received_bytes = len(await response.aread())
                    except BaseException:
                        if not response.is_closed:
                            with suppress(Exception):
                                await response.aclose()
                        raise
                    body_complete = True
                else:
                    try:
                        loop = asyncio.get_running_loop()
                        deadline = loop.time() + timeout
                        async with asyncio.timeout_at(deadline):
                            response = await self._client.send(
                                request, auth=auth, follow_redirects=False, stream=True
                            )
                        retry_after_seconds = self._on_response_headers(response)
                        bounded_response = await self._read_bounded_response(
                            response, max_response_bytes, stage, deadline
                        )
                        # Synchronous reads and cleanup may never yield to the timeout callback.
                        if bounded_response.is_success and loop.time() >= deadline:
                            raise TimeoutError
                        response = bounded_response
                        body_complete = response.is_success
                    except ProtocolFailure as exc:
                        if response is None:
                            raise
                        read_failure = exc
                    except TimeoutError as exc:
                        raise httpx.ReadTimeout(
                            "Response deadline exceeded", request=request
                        ) from exc
            except httpx.TransportError:
                incomplete_category = "transport"
                raise
            except asyncio.CancelledError:
                incomplete_category = "cancelled"
                raise
            finally:
                transport_finished = self._monotonic()
                if response is not None and response.is_success and max_response_bytes is not None:
                    if bounded_response is not None:
                        received_bytes = len(bounded_response.content)
                    elif read_failure is not None:
                        count = read_failure.diagnostics.get("response_bytes")
                        received_bytes = count if isinstance(count, int) else 0
                    else:
                        received_bytes = response.num_bytes_downloaded
                attempt_elapsed_ms = elapsed_ms(lambda: transport_finished, attempt_started)
                if self._logger.isEnabledFor(logging.DEBUG):
                    with suppress(Exception):
                        log_upstream_body_preview(
                            self._logger,
                            provider=self._provider_name,
                            stage=stage,
                            endpoint=log_endpoint,
                            attempt=attempt,
                            transport="http",
                            protocol_attempt=protocol_attempt,
                            request_body=(lambda: request.content) if preview_bodies else None,
                            prepared_body=prepared_body if preview_bodies else None,
                            request_body_sent_bytes=len(request.content),
                            request_body_original_bytes=(
                                prepared_body.original_bytes if prepared_body is not None else None
                            ),
                            request_input_truncated=(
                                prepared_body.input_truncated
                                if prepared_body is not None
                                else False
                            ),
                            response_body=(lambda: response.content)
                            if preview_bodies and body_complete and response is not None
                            else None,
                            response_body_bytes=received_bytes,
                            response_incomplete=not body_complete,
                        )
                    # Exclude preview work from later failure/retry/decode timings,
                    # while retaining the existing response-processing duration.
                    attempt_started += self._monotonic() - transport_finished
                if response is not None:
                    response_fields = safe_diagnostic_fields(
                        {
                            "status": response.status_code,
                            "http_status": response.status_code,
                            "response_bytes": received_bytes,
                            "content_type": response.headers.get("content-type"),
                        },
                        private_options=private_options,
                    )
                    if max_response_bytes is not None and incomplete_category is not None:
                        response_fields.update(
                            category=incomplete_category,
                            semantic_result=(
                                "unknown" if incomplete_category == "cancelled" else "error"
                            ),
                        )
                        self._log_response_diagnostic(
                            stage,
                            log_endpoint,
                            attempt,
                            attempt_started,
                            response_fields,
                            protocol_attempt,
                        )
            context: dict[str, object] = {
                **response_fields,
                **protocol_fields,
                "provider": self._provider_name,
                "stage": stage,
                "endpoint": log_endpoint,
                "attempt": attempt,
                "elapsed_ms": attempt_elapsed_ms,
            }
            log_event(
                self._logger, logging.DEBUG, "http_attempt_completed", exc_info=False, **context
            )
            if read_failure is not None:
                response_fields.update(category="protocol", semantic_result="error")
                read_failure.diagnostics = response_fields
                self._log_response_diagnostic(
                    stage, log_endpoint, attempt, attempt_started, response_fields, protocol_attempt
                )
                self._log_failed(
                    stage,
                    log_endpoint,
                    attempt,
                    attempt_started,
                    "protocol",
                    protocol_attempt=protocol_attempt,
                    diagnostics=response_fields,
                )
                raise read_failure
            response_context = ResponseContext[object](
                status_code=response.status_code,
                is_success=response.is_success,
                headers=response.headers,
                buffered_body_size=lambda: received_bytes if body_complete else None,
                decode=_standard_decoder(response, mode) if body_complete else None,
            )
            failure: ProviderResponseFailure | None = None
            try:
                if response_inspector is not None and (
                    max_response_bytes is None or response.is_success
                ):
                    try:
                        failure = response_inspector(response_context)
                    except ProviderResponseFailure as exc:
                        if not private_options:
                            raise
                        failure = exc
                    if failure is not None and private_options:
                        failure = self._private_inspection(stage, response.status_code, failure)
            finally:
                if not (defer_diagnostic and response.is_success and failure is None):
                    extracted: dict[str, object] = {}
                    try:
                        if mode in ("text", "xml"):
                            extracted = best_effort_diagnostics(
                                lambda: _text_diagnostics(
                                    response,
                                    response_context,
                                    response_diagnostics,
                                    private_options=private_options,
                                )
                            )
                        elif response_diagnostics is not None:
                            extracted = best_effort_diagnostics(
                                lambda: response_diagnostics(response_context),
                                private_options=private_options,
                            )
                    finally:
                        inspector_fields = (
                            self._provider_response_fields(failure) if failure is not None else {}
                        )
                        selected = {**extracted, **inspector_fields}
                        for name in ("status", "http_status", "response_bytes", "content_type"):
                            selected.pop(name, None)
                        response_fields = {**selected, **response_fields}
                        if max_response_bytes is not None and not response.is_success:
                            response_fields.update(category="http_status", semantic_result="error")
                        elif failure is not None:
                            response_fields.update(
                                category="provider_response", semantic_result="error"
                            )
                        elif (
                            not response.is_success
                            and response_fields.get("semantic_result") == "success"
                        ):
                            response_fields.update(category="http_status", semantic_result="error")
                        diagnostic_context = {**response_fields, **context}
                        log_event(
                            self._logger,
                            logging.DEBUG,
                            "provider_response_diagnostic",
                            exc_info=False,
                            **diagnostic_context,
                        )
            if failure is not None:
                raise failure
            if is_retryable_http_status(response.status_code):
                raise _RetryableStatus(response.status_code, response_fields, retry_after_seconds)
            return response, response_context

        terminal_error: ExecutionFailure | None = None
        try:
            response, response_context = await retry_async(
                self._retry_policy,
                operation,
                is_retryable=self._is_retryable,
                sleep=self._sleep,
                before_attempt=before_attempt,
                on_retry=on_retry,
                adjust_delay=self._adjust_retry_delay,
            )
        except ProviderResponseFailure as exc:
            terminal = ProviderResponseFailure(
                self._provider_name,
                stage,
                status_code=exc.status_code,
                retryable=exc.retryable,
                safe_reason=exc.safe_reason,
                diagnostics=response_fields,
            )
            if not private_options:
                terminal.code, terminal.message, terminal.reason = exc.code, exc.message, exc.reason
                terminal.args = exc.args
            self._log_failed(
                stage,
                log_endpoint,
                attempt,
                attempt_started,
                "provider_header",
                protocol_attempt=protocol_attempt,
                provider_failure=terminal,
            )
            if not private_options:
                raise terminal from exc
            terminal_error = terminal
        except _RetryableStatus as exc:
            self._log_failed(
                stage,
                log_endpoint,
                attempt,
                attempt_started,
                "status",
                protocol_attempt=protocol_attempt,
                diagnostics=exc.diagnostics,
            )
            terminal_error = self._status_failure(stage, exc.status_code, exc.diagnostics)
            if not private_options:
                raise terminal_error from exc
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            self._log_failed(
                stage,
                log_endpoint,
                attempt,
                attempt_started,
                "transport",
                protocol_attempt=protocol_attempt,
                transport_type=None if private_options else type(exc).__name__,
                diagnostics=response_fields,
            )
            terminal_error = self._execution_failure(stage, "HTTP transport failure")
            terminal_error.diagnostics = response_fields
            if not private_options:
                raise terminal_error from exc

        # Raising inside an except block retains the reflected URL in __context__,
        # even when the traceback is suppressed with "from None".
        if terminal_error is not None:
            raise terminal_error

        if response.status_code < 200 or response.status_code >= 300:
            self._log_failed(
                stage,
                log_endpoint,
                attempt,
                attempt_started,
                "status",
                protocol_attempt=protocol_attempt,
                diagnostics=response_fields,
            )
            raise self._status_failure(stage, response.status_code, response_fields)
        return response, response_context, attempt, attempt_started, response_fields

    def _on_response_headers(self, response: httpx.Response) -> float | None:
        """Publish a 429 before body I/O and reuse the same delay for this attempt."""
        if not is_retryable_http_status(response.status_code):
            return None
        received_at = self._monotonic()
        delay = _parse_retry_after(response.headers.get("Retry-After"), now=time.time())
        if response.status_code == 429 and delay is not None and self._rate_gate is not None:
            self._rate_gate.defer_until(received_at + delay)
        return delay

    def _private_inspection(
        self, stage: str, status: int, failure: ProviderResponseFailure
    ) -> ProviderResponseFailure:
        return ProviderResponseFailure(
            self._provider_name,
            stage,
            status_code=status,
            retryable=failure.retryable,
            safe_reason="provider_response",
            diagnostics=safe_diagnostic_fields(failure.diagnostics, private_options=True),
        )

    def _private_failure(
        self, stage: str, status: int, failure: ExecutionFailure
    ) -> ExecutionFailure:
        """Rebuild decoder failures without messages, arbitrary args or exception chains."""
        if isinstance(failure, ProviderResponseFailure):
            return self._private_inspection(stage, status, failure)
        fields = safe_diagnostic_fields(failure.diagnostics, private_options=True)
        if isinstance(failure, HttpStatusFailure):
            return self._status_failure(stage, status, fields)
        kind = ProtocolFailure if isinstance(failure, ProtocolFailure) else ExecutionFailure
        return kind(
            failure.code,
            f"{self._provider_name}/{stage}: response decoding failed",
            reason=safe_failure_reason(failure) if failure.reason is not None else None,
            diagnostics=fields,
        )

    async def _read_bounded_response(
        self, response: httpx.Response, limit: int, stage: str, deadline: float
    ) -> httpx.Response:
        def check_size(received: int) -> None:
            if received > limit:
                raise ProtocolFailure(
                    ErrorCode.PROTOCOL_ERROR,
                    f"{self._provider_name}/{stage}: response exceeded byte limit",
                    diagnostics={"response_bytes": received},
                )

        close_deadline = deadline
        try:
            async with asyncio.timeout_at(deadline):
                if not response.is_success:
                    return response
                encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
                if encoding != "identity":
                    raise ProtocolFailure(
                        ErrorCode.PROTOCOL_ERROR,
                        f"{self._provider_name}/{stage}: unsupported content encoding",
                    )
                if response.is_stream_consumed:
                    check_size(len(response.content))
                    return response
                body = bytearray()
                async for chunk in response.aiter_raw():
                    check_size(len(body) + len(chunk))
                    body.extend(chunk)
                return httpx.Response(
                    response.status_code,
                    headers=response.headers,
                    content=bytes(body),
                    request=response.request,
                )
        except asyncio.CancelledError:
            # Attempt immediate cleanup without delaying the caller's cancellation.
            close_deadline = 0
            raise
        finally:
            # HTTPX closes a fully consumed stream. Close the other paths within budget.
            if not response.is_closed:
                with suppress(Exception):
                    async with asyncio.timeout_at(close_deadline):
                        await response.aclose()

    async def _wait_for_rate(
        self, gate: RateGate, stage: str, attempt: int, start_attempt: Callable[[], None]
    ) -> None:
        context = {"provider": self._provider_name, "stage": stage, "attempt": attempt}
        initial = consume_initial_rate_budget(gate)
        timeout = (
            self._retry_policy.request_timeout_seconds
            if initial is None
            else initial.remaining_seconds
        )
        previous_wait = 0.0 if initial is None else initial.waited_seconds
        estimate = gate.next_available_in_seconds()
        if estimate > 0:
            log_event(
                self._logger,
                logging.DEBUG,
                "rate_limit_waiting",
                estimated_wait_ms=seconds_to_ms(estimate),
                exc_info=False,
                **context,
            )

        def before_reserve(waited: float) -> None:
            log_event(
                self._logger,
                logging.DEBUG,
                "rate_limit_acquired",
                waited_ms=seconds_to_ms(previous_wait + waited),
                exc_info=False,
                **context,
            )
            start_attempt()

        try:
            await gate.permit(
                timeout_seconds=timeout, before_reserve=before_reserve, budget=initial
            )
        except RateLimitWaitTimeout as exc:
            reason = "rate_limit_wait_timeout"
            log_event(
                self._logger,
                logging.DEBUG,
                reason,
                elapsed_ms=seconds_to_ms(previous_wait + exc.waited_seconds),
                reason=reason,
                exc_info=False,
                **context,
            )
            raise ExecutionFailure(
                self._rate_limit_error_code,
                f"{self._provider_name}/{stage}: {reason}",
                reason=reason,
            ) from exc

    def _log_response_diagnostic(
        self,
        stage: str,
        endpoint: str | None,
        attempt: int,
        started: float,
        diagnostics: Mapping[str, object],
        protocol_attempt: int | None,
    ) -> None:
        log_event(
            self._logger,
            logging.DEBUG,
            "provider_response_diagnostic",
            provider=self._provider_name,
            stage=stage,
            endpoint=endpoint,
            attempt=attempt,
            elapsed_ms=elapsed_ms(self._monotonic, started),
            exc_info=False,
            **diagnostics,
            **({"protocol_attempt": protocol_attempt} if protocol_attempt is not None else {}),
        )

    def _log_failed(
        self,
        stage: str,
        endpoint: str | None,
        attempt: int,
        started: float,
        category: str,
        *,
        protocol_attempt: int | None = None,
        transport_type: str | None = None,
        provider_failure: ProviderResponseFailure | None = None,
        diagnostics: Mapping[str, object] | None = None,
    ) -> None:
        attempt_elapsed_ms = elapsed_ms(self._monotonic, started)
        details = safe_diagnostic_fields(diagnostics or {})
        details.pop("category", None)
        if provider_failure is not None:
            details.update(self._provider_failure_details(provider_failure))
            details["retry_scheduled"] = False
            details["terminal_reason"] = (
                "exhausted" if provider_failure.retryable else "non_retryable"
            )
        if protocol_attempt is not None:
            details["protocol_attempt"] = protocol_attempt
        if transport_type is not None:
            details["transport_type"] = transport_type
        log_event(
            self._logger,
            logging.DEBUG,
            "http_failed",
            provider=self._provider_name,
            stage=stage,
            endpoint=endpoint,
            attempt=attempt,
            category=category,
            elapsed_ms=attempt_elapsed_ms,
            exc_info=False,
            **details,
        )

    @staticmethod
    def _provider_response_fields(failure: ProviderResponseFailure) -> dict[str, object]:
        details = safe_diagnostic_fields(failure.diagnostics)
        # The existing Bright Data inspector has already selected these legacy scalars.
        status = failure.diagnostics.get("brightdata_status")
        if type(status) is int and 100 <= status <= 599:
            details["brightdata_status"] = status
        code = failure.diagnostics.get("brightdata_error_code")
        if type(code) is str and code in {
            "captcha",
            "timeout",
            "expect_element",
            "expect_body",
            "missing",
            "invalid",
            "unknown",
        }:
            details["brightdata_error_code"] = code
        return details

    @classmethod
    def _provider_failure_details(cls, failure: ProviderResponseFailure) -> dict[str, object]:
        details = diagnostic_fields_from_failure(failure)
        legacy = cls._provider_response_fields(failure)
        for name in ("brightdata_status", "brightdata_error_code"):
            if name in legacy:
                details[name] = legacy[name]
        details.update(
            status=details.get("status", failure.status_code),
            reason=failure.safe_reason,
            retryable=failure.retryable,
        )
        return details

    async def aclose(self) -> None:
        await self._client.aclose()

    @staticmethod
    def _adjust_retry_delay(exc: BaseException, delay: float) -> float:
        if isinstance(exc, _RetryableStatus) and exc.retry_after_seconds is not None:
            return exc.retry_after_seconds
        if isinstance(exc, ProviderResponseFailure) and exc.retryable:
            return delay * random.uniform(0.8, 1.0)
        return delay

    @staticmethod
    def _is_retryable(exc: BaseException) -> bool:
        if isinstance(exc, ProviderResponseFailure):
            return exc.retryable
        return isinstance(
            exc,
            _RetryableStatus | httpx.TimeoutException | httpx.TransportError,
        )

    def _status_failure(
        self,
        stage: str,
        status_code: int,
        diagnostics: Mapping[str, object],
    ) -> HttpStatusFailure:
        return HttpStatusFailure(self._provider_name, stage, status_code, diagnostics=diagnostics)

    def _execution_failure(self, stage: str, reason: str) -> ExecutionFailure:
        return ExecutionFailure(
            ErrorCode.ALL_PROVIDERS_FAILED,
            f"{self._provider_name}/{stage}: {reason}",
        )
