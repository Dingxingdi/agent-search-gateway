"""Structured gateway events, previews and DEBUG sinks."""

import json
import logging
import re
import sys
from collections.abc import Callable, Iterable
from contextlib import suppress
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import TYPE_CHECKING, TextIO

from ..errors import ConfigFailure, ErrorCode
from ..input_limits import (
    MAX_PREVIEW_SCAN_BYTES,
    PreparedInput,
    PreviewProjector,
    PreviewScanBudgetExceeded,
)
from . import body_preview
from .context import add_context_fields
from .diagnostics import DIAGNOSTIC_TEXT_LIMITS, DiagnosticText, safe_rejection_counts
from .redaction import (
    SecretRedactor,
    SecretValue,
    diagnostic_text_for_log,
    http_endpoint_for_log,
    normalize_log_reason,
)
from .request_ids import current_request_id

LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 3

FileHandlerFactory = Callable[..., logging.Handler]

_FIELD_NAME = re.compile(r"[a-z][a-z0-9_]*\Z")
_PREFERRED_FIELD_ORDER = ("provider", "stage", "url", "event")
_EMERGENCY_MESSAGE = "agent-search-gateway debug logging sink failure\n"


def _render_field(name: str, value: object) -> str:
    if name == "rejection_counts":
        counts = safe_rejection_counts(value)
        if counts is not None:
            return json.dumps(counts, sort_keys=True, separators=(",", ":"))
    return _render_scalar(value)


def seconds_to_ms(seconds: float) -> int:
    """Convert finite durations to milliseconds, including very large rate windows."""
    if seconds >= sys.float_info.max / 1000:
        return int(seconds) * 1000
    return max(0, int(seconds * 1000))


def elapsed_ms(monotonic: Callable[[], float], started: float) -> int:
    """Convert a monotonic interval to a non-negative whole-millisecond duration."""

    return seconds_to_ms(monotonic() - started)


def _render_string(value: str) -> str:
    if (
        value
        and value.isprintable()
        and not any(character.isspace() or character in {'"', "\\"} for character in value)
    ):
        return value
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _render_scalar(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return _render_string(value)
    if type(value) in (int, float):
        return repr(value)
    return _render_string(f"<{type(value).__name__}>")


def _validated_field_name(name: str) -> str:
    if _FIELD_NAME.fullmatch(name) is None:
        raise ValueError(f"invalid log field name: {name}")
    return name


class KeyValueFormatter(logging.Formatter):
    """Render structured events as deterministic, single physical lines."""

    def __init__(self, redactor: SecretRedactor) -> None:
        super().__init__()
        self._redactor = redactor

    def redact_for_preview(self, text: str) -> str:
        return self._redactor.redact(text)

    def format(self, record: logging.LogRecord) -> str:
        event = getattr(record, "gateway_event", None)
        raw_fields = getattr(record, "gateway_fields", None)
        if isinstance(event, str) and isinstance(raw_fields, dict):
            fields = dict(raw_fields)
        else:
            event = "log"
            fields = {"message": record.getMessage()}

        values: dict[str, object] = {
            _validated_field_name(str(key)): value for key, value in fields.items()
        }
        for name, limit in DIAGNOSTIC_TEXT_LIMITS:
            value = values.get(name)
            if type(value) is int and name != "upstream_message":
                value = str(value)
            if type(value) is str:
                value = DiagnosticText(value, limit)
            if type(value) is DiagnosticText:
                safe = diagnostic_text_for_log(value.text, self._redactor)
                max_chars = min(limit, value.max_chars)
                values[name] = normalize_log_reason(safe, max_chars)
                if name == "upstream_message":
                    chars, size = value.original_size
                    values["upstream_message_chars"] = chars
                    values["upstream_message_bytes"] = size
                    values["upstream_message_truncated"] = len(safe) > max_chars
        values["event"] = event
        # A sink may format an event after its originating task has already exited.
        request_id = getattr(record, "gateway_request_id", current_request_id()) or "-"
        timestamp = datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds")
        parts = [
            record.levelname,
            f"time={timestamp.replace('+00:00', 'Z')}",
            f"request={request_id}",
        ]
        emitted: set[str] = {"time"}
        for name in _PREFERRED_FIELD_ORDER:
            if name not in values:
                continue
            parts.append(f"{name}={_render_field(name, values[name])}")
            emitted.add(name)
        for name in sorted(values.keys() - emitted):
            parts.append(f"{name}={_render_field(name, values[name])}")

        if record.exc_info:
            traceback_text = self.formatException(record.exc_info)
            parts.append(f"traceback={_render_string(traceback_text)}")
        return self._redactor.redact(" ".join(parts))


def log_event(
    logger: logging.Logger,
    level: int,
    event: str,
    *,
    exc_info: bool | BaseException = False,
    **fields: object,
) -> None:
    if not logger.isEnabledFor(level):
        return
    _validated_field_name(event)
    for name in fields:
        _validated_field_name(name)
    try:
        add_context_fields(fields)
        for name, limit in DIAGNOSTIC_TEXT_LIMITS:
            value = fields.get(name)
            if type(value) is int and name != "upstream_message":
                value = str(value)
            if type(value) is str:
                fields[name] = DiagnosticText(value, limit)
        if "rejection_counts" in fields:
            counts = safe_rejection_counts(fields["rejection_counts"])
            if counts is not None:
                fields["rejection_counts"] = counts
        logger.log(
            level,
            "",
            exc_info=exc_info,
            extra={
                "gateway_event": event,
                "gateway_fields": dict(fields),
                "gateway_request_id": current_request_id(),
            },
        )
    except Exception:
        # Logging and diagnostic preparation must not change the business result.
        pass


_BodySource = bytes | Callable[[], bytes | None] | None
_UNSAFE_PREVIEW_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_PREVIEW_LINE_BREAKS = str.maketrans({"\u0085": "\n", "\u2028": "\n", "\u2029": "\n"})


def _preview_formatters(logger: logging.Logger) -> tuple[KeyValueFormatter, ...]:
    receiving: dict[SecretRedactor, KeyValueFormatter] = {}
    current: logging.Logger | None = logger
    while current is not None:
        for handler in current.handlers:
            if handler.level > logging.DEBUG:
                continue
            while isinstance(handler, _SafeDelegatingHandler):
                handler = handler._delegate
            formatter = handler.formatter
            if isinstance(formatter, KeyValueFormatter):
                receiving.setdefault(formatter._redactor, formatter)
        current = current.parent if current.propagate else None
    return tuple(receiving.values())


def _active_scrubber(
    logger: logging.Logger, extra_redactor: SecretRedactor | None = None
) -> body_preview.BodyScrubber | None:
    formatters = _preview_formatters(logger)
    if not formatters:
        return None

    def redact(value: str) -> str:
        for formatter in formatters:
            value = formatter.redact_for_preview(value)
        return extra_redactor.redact(value) if extra_redactor is not None else value

    def spans(value: str) -> Iterable[tuple[int, int]]:
        for formatter in formatters:
            yield from formatter._redactor.sensitive_spans(value)
        if extra_redactor is not None:
            yield from extra_redactor.sensitive_spans(value)

    return body_preview.BodyScrubber(redact, spans, http_endpoint_for_log)


def make_input_preview_projector(logger: logging.Logger) -> PreviewProjector | None:
    if not logger.isEnabledFor(logging.DEBUG):
        return None
    try:
        scrubber = _active_scrubber(logger)
        return scrubber.project if scrubber else None
    except Exception:
        return None


def _preview_side(
    source: _BodySource,
    size: int | None,
    scrubber: body_preview.BodyScrubber | None,
    *,
    incomplete: bool = False,
) -> tuple[str | None, int, bool]:
    count = size if size is not None else len(source) if isinstance(source, bytes) else 0
    if count > MAX_PREVIEW_SCAN_BYTES:
        return None, count, True
    try:
        if scrubber is not None:
            raw = source() if callable(source) else source
            if raw:
                if size is None:
                    count = len(raw)
                if len(raw) > MAX_PREVIEW_SCAN_BYTES:
                    return None, count, True
                text = raw.decode("utf-8")
                if _UNSAFE_PREVIEW_CONTROL.search(text):
                    return None, count, incomplete
                if incomplete:
                    json.loads(text)
                safe = scrubber.scrub(text).translate(_PREVIEW_LINE_BREAKS)
                # Scrubbing an escaped JSON string can materialize a previously encoded control.
                if _UNSAFE_PREVIEW_CONTROL.search(safe):
                    return None, count, incomplete
                value, clipped = body_preview.limit_preview(safe, _render_string)
                # A short registered value can match inside our own replacement or a
                # JSON escape. Keep the bounded field stable for every receiving formatter.
                if next(iter(scrubber.registered_spans(_render_string(value))), None) is not None:
                    return None, count, clipped or incomplete
                return value, count, clipped or incomplete
    except PreviewScanBudgetExceeded:
        return None, count, True
    except Exception:
        pass
    return None, count, incomplete and count > 0


def log_upstream_body_preview(
    logger: logging.Logger,
    *,
    provider: str,
    stage: str,
    endpoint: str | None,
    attempt: int,
    transport: str,
    request_body: _BodySource = None,
    prepared_body: PreparedInput | None = None,
    response_body: _BodySource = None,
    request_body_sent_bytes: int | None = None,
    request_body_original_bytes: int | None = None,
    request_input_truncated: bool = False,
    response_body_bytes: int | None = None,
    response_incomplete: bool = False,
    protocol_attempt: int | None = None,
    extra_redactor: SecretRedactor | None = None,
) -> None:
    if not logger.isEnabledFor(logging.DEBUG):
        return
    try:
        scrubber = _active_scrubber(logger, extra_redactor)
        request_scan_exceeded = False
        if prepared_body is not None:
            request_body_original_bytes = prepared_body.original_bytes
            request_input_truncated = prepared_body.input_truncated
            if request_body_sent_bytes is None:
                request_body_sent_bytes = len(prepared_body.content)
            request_body = prepared_body.content if not prepared_body.input_truncated else None
            if prepared_body.preview_body is not None:
                request_body = prepared_body.preview_body.content
                request_scan_exceeded = prepared_body.preview_body.scan_budget_exceeded
        request, sent, request_clipped = _preview_side(
            request_body, request_body_sent_bytes, scrubber
        )
        response, count, response_clipped = _preview_side(
            response_body, response_body_bytes, scrubber, incomplete=response_incomplete
        )
        safe_endpoint = http_endpoint_for_log(endpoint) if endpoint is not None else None
        if scrubber is not None:
            try:
                provider = scrubber.redact(provider)
                stage = scrubber.redact(stage)
                if safe_endpoint is not None:
                    safe_endpoint = scrubber.redact(safe_endpoint)
            except Exception:
                provider = stage = "<redacted>"
                safe_endpoint = None
        log_event(
            logger,
            logging.DEBUG,
            "upstream_body_preview",
            exc_info=False,
            provider=provider,
            stage=stage,
            endpoint=safe_endpoint,
            attempt=attempt,
            transport=transport,
            request_body_preview=request,
            request_body_sent_bytes=sent,
            request_body_original_bytes=(
                request_body_original_bytes if request_body_original_bytes is not None else sent
            ),
            request_input_truncated=request_input_truncated,
            request_preview_truncated=request_clipped or request_scan_exceeded,
            response_body_preview=response,
            response_body_bytes=count,
            response_preview_truncated=response_clipped,
            **({"protocol_attempt": protocol_attempt} if protocol_attempt is not None else {}),
        )
    except Exception:
        # Logging preparation cannot change a transport outcome.
        pass


def _write_emergency(stderr: TextIO) -> None:
    try:
        stderr.write(_EMERGENCY_MESSAGE)
        stderr.flush()
    except Exception:
        pass


if TYPE_CHECKING:
    _StreamHandlerBase = logging.StreamHandler[TextIO]
else:
    _StreamHandlerBase = logging.StreamHandler


class _SafeStreamHandler(_StreamHandlerBase):
    """Report formatter/stream failures without logging's unsafe exception dump."""

    def __init__(self, stderr: TextIO) -> None:
        super().__init__(stderr)
        self._emergency_stderr = stderr

    def handleError(self, record: logging.LogRecord) -> None:  # noqa: N802
        _write_emergency(self._emergency_stderr)


class SafeRotatingFileHandler(RotatingFileHandler):
    """Rotating handler whose sink errors never escape into business code."""

    def __init__(
        self,
        filename: Path,
        *,
        stderr: TextIO,
        max_bytes: int,
        backup_count: int,
    ) -> None:
        self._emergency_stderr = stderr
        super().__init__(
            filename,
            mode="a",
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )

    def handleError(self, record: logging.LogRecord) -> None:  # noqa: N802
        _write_emergency(self._emergency_stderr)


class _SafeDelegatingHandler(logging.Handler):
    """Contain exceptions from injected handlers used by failure-path tests."""

    def __init__(self, delegate: logging.Handler, stderr: TextIO) -> None:
        super().__init__(delegate.level)
        self._delegate = delegate
        self._stderr = stderr

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._delegate.handle(record)
        except Exception:
            _write_emergency(self._stderr)

    def close(self) -> None:
        with suppress(Exception):
            self._delegate.close()
        super().close()


class DebugLoggingSession:
    """Own one debug logging configuration and restore prior logger state."""

    def __init__(
        self,
        logger: logging.Logger,
        handlers: tuple[logging.Handler, ...],
        redactor: SecretRedactor,
        *,
        previous_level: int,
        previous_propagate: bool,
    ) -> None:
        self._logger = logger
        self._handlers = handlers
        self._redactor = redactor
        self._previous_level = previous_level
        self._previous_propagate = previous_propagate
        self._closed = False

    def add_secrets(self, *secrets: SecretValue | Iterable[SecretValue]) -> None:
        collected: list[SecretValue] = []
        for item in secrets:
            if isinstance(item, SecretValue):
                collected.append(item)
            else:
                collected.extend(item)
        self._redactor.add_secrets(collected)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for handler in self._handlers:
            self._logger.removeHandler(handler)
            with suppress(Exception):
                handler.flush()
            with suppress(Exception):
                handler.close()
        self._logger.setLevel(self._previous_level)
        self._logger.propagate = self._previous_propagate


def _default_file_handler(
    log_file: Path,
    *,
    stderr: TextIO,
    max_bytes: int,
    backup_count: int,
) -> logging.Handler:
    return SafeRotatingFileHandler(
        log_file,
        stderr=stderr,
        max_bytes=max_bytes,
        backup_count=backup_count,
    )


def configure_debug_logging(
    log_file: Path,
    *,
    stderr: TextIO,
    max_bytes: int = LOG_MAX_BYTES,
    backup_count: int = LOG_BACKUP_COUNT,
    file_handler_factory: FileHandlerFactory | None = None,
) -> DebugLoggingSession:
    """Install project-only DEBUG handlers with rotation and final redaction."""

    logger = logging.getLogger("agent_search_gateway")
    previous_level = logger.level
    previous_propagate = logger.propagate
    handlers: list[logging.Handler] = []
    try:
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        if backup_count < 0:
            raise ValueError("backup_count must not be negative")
        log_file.parent.mkdir(parents=True, exist_ok=True)
        redactor = SecretRedactor()
        formatter = KeyValueFormatter(redactor)

        stderr_handler = _SafeStreamHandler(stderr)
        stderr_handler.setFormatter(formatter)
        handlers.append(stderr_handler)

        factory = file_handler_factory or _default_file_handler
        file_handler = factory(
            log_file,
            stderr=stderr,
            max_bytes=max_bytes,
            backup_count=backup_count,
        )
        if not isinstance(file_handler, logging.Handler):
            raise TypeError("file handler factory must return logging.Handler")
        file_handler.setFormatter(formatter)
        if file_handler_factory is not None:
            file_handler = _SafeDelegatingHandler(file_handler, stderr)
        handlers.append(file_handler)

        for handler in handlers:
            handler.__dict__["_agent_search_gateway_debug_owned"] = True
            logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)
        logger.propagate = False
        return DebugLoggingSession(
            logger,
            tuple(handlers),
            redactor,
            previous_level=previous_level,
            previous_propagate=previous_propagate,
        )
    except Exception as exc:
        for handler in handlers:
            logger.removeHandler(handler)
            with suppress(Exception):
                handler.close()
        logger.setLevel(previous_level)
        logger.propagate = previous_propagate
        raise ConfigFailure(ErrorCode.CONFIG_ERROR, "Failed to configure debug logging") from exc
