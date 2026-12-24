"""Registered secrets and safe URL and diagnostic rendering."""

import json
import logging
import re
from collections.abc import Iterable
from urllib.parse import urlsplit, urlunsplit


class SecretValue:
    """A secret whose implicit string representations are always redacted."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "<redacted>"

    def __str__(self) -> str:
        return "<redacted>"


class SecretRedactor:
    """Redact configured secrets from fully rendered logging output."""

    def __init__(self, secrets: Iterable[SecretValue] = ()) -> None:
        self._secrets: set[str] = set()
        self._ordered_secrets: tuple[str, ...] = ()
        self.add_secrets(secrets)

    def add_secrets(self, secrets: Iterable[SecretValue]) -> None:
        for secret in secrets:
            value = secret.reveal()
            if not value:
                continue
            self._secrets.add(value)
            escaped = json.dumps(value, ensure_ascii=False)[1:-1]
            if escaped:
                self._secrets.add(escaped)
        self._ordered_secrets = tuple(sorted(self._secrets, key=len, reverse=True))

    def sensitive_spans(self, text: str) -> list[tuple[int, int]]:
        """Original ranges for each registered value with overlapping occurrences combined."""
        spans = []
        for value in self._ordered_secrets:
            start = text.find(value)
            while start >= 0:
                left, right = start, start + len(value)
                while (start := text.find(value, start + 1)) >= 0 and start < right:
                    right = start + len(value)
                spans.append((left, right))
        return spans

    def redact(self, rendered: str) -> str:
        for secret in self._ordered_secrets:
            rendered = rendered.replace(secret, "<redacted>")
        return rendered


class SecretRedactingFilter(logging.Filter):
    """Compatibility filter for existing provider tests and ad-hoc handlers."""

    def __init__(self, secrets: Iterable[SecretValue]) -> None:
        super().__init__()
        self._redactor = SecretRedactor(secrets)

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = self._redactor.redact(record.getMessage())
        record.args = ()
        return True


def normalize_log_reason(value: str, max_chars: int = 160) -> str:
    if max_chars <= 0:
        raise ValueError("max_chars must be positive")
    normalized = " ".join(value.split())
    if len(normalized) <= max_chars:
        return normalized
    if max_chars == 1:
        return "…"
    return f"{normalized[: max_chars - 1]}…"


def target_url_for_log(value: str) -> str:
    """Render a target path without userinfo, query, or fragment."""

    return _url_for_log(value, keep_query=False, keep_fragment=False)


def http_endpoint_for_log(value: str) -> str:
    """Render an HTTP endpoint without userinfo or request-specific query data."""

    rendered = _url_for_log(value, keep_query=False, keep_fragment=False)
    parsed = urlsplit(rendered)
    # Reader-style endpoints can embed a complete target URL in the path.
    if re.search(r"https?:(?:/|%2f){2}", parsed.path, re.IGNORECASE):
        return urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))
    return rendered


def _url_for_log(value: str, *, keep_query: bool, keep_fragment: bool) -> str:
    try:
        parsed = urlsplit(value)
    except (ValueError, UnicodeError):
        return "<invalid-url>"
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return "<invalid-url>"
    _, separator, hostport = parsed.netloc.rpartition("@")
    netloc = hostport if separator else parsed.netloc
    return urlunsplit(
        (
            parsed.scheme,
            netloc,
            parsed.path,
            parsed.query if keep_query else "",
            parsed.fragment if keep_fragment else "",
        )
    )


_DIAGNOSTIC_URL = re.compile(
    r"https?(?::|%3a)(?:/|\\+/|%2f){2}(?:<redacted>|[^\s<>\"'])+", re.IGNORECASE
)
_DIAGNOSTIC_AUTH = re.compile(
    r"\b(?:authorization|proxy-authorization|cookie|set-cookie)[\"']?\s*[:=][^\r\n]*"
    r"|\b(?:bearer|basic)\s+[^\s,;]+"
    r"|\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|token|password|secret|signature)"
    r"[\"']?\s*[:=]\s*(?:\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[^\s,;]+)",
    re.IGNORECASE,
)


def diagnostic_text_for_log(value: str, redactor: SecretRedactor) -> str:
    # Never decode/unescape URLs here: that could create a secret after redaction.
    value = redactor.redact(value)
    # Provider-supplied URLs can carry unregistered secrets in any component.
    value = _DIAGNOSTIC_URL.sub("<redacted-url>", value)
    value = _DIAGNOSTIC_AUTH.sub("<redacted>", value)
    value = "".join(character if character.isprintable() else " " for character in value)
    return " ".join(value.split())
