"""Keenable shared transport."""

from ....observability import SecretValue
from ....observability.diagnostics import safe_diagnostic_fields
from ...http import ProviderResponseFailure
from ...response import ResponseContext
from ..web_common import JsonRequester

_KNOWN_ERROR_CODES = frozenset(
    {
        "invalid_json",
        "invalid_parameter",
        "invalid_request",
        "missing_parameter",
        "unknown_parameter",
        "query_rejected",
        "search_rejected_upstream",
        "missing_api_key",
        "invalid_api_key",
        "invalid_authorization_header",
        "api_key_required",
        "insufficient_credits",
        "credentials_forbidden",
        "forbidden",
        "search_failed_upstream",
        "search_rate_limited",
        "rate_limited",
        "internal_error",
        "search_upstream_error",
        "search_overloaded",
        "content_not_extracted",
        "target_timeout",
    }
)


def _error_code(payload: object) -> str | None:
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    if error is None or error is False or error == "":
        return None
    code = payload.get("code")
    return code if isinstance(code, str) and code in _KNOWN_ERROR_CODES else "unknown"


def _error_diagnostics(code: str) -> dict[str, object]:
    return safe_diagnostic_fields(
        {
            "category": "provider_response",
            "semantic_result": "error",
            "response_kind": "object",
            "upstream_code": code,
        }
    )


class KeenableClient:
    def __init__(
        self,
        *,
        name: str,
        api_url: str = "https://api.keenable.ai",
        secret: SecretValue,
        http_executor: JsonRequester,
    ) -> None:
        self.name = name
        self._api_url = api_url
        self._secret = secret
        self._http = http_executor

    @property
    def _headers(self) -> dict[str, str]:
        return {"X-API-Key": self._secret.reveal()}

    def _inspect_response(
        self, response: ResponseContext[object], stage: str
    ) -> ProviderResponseFailure | None:
        if response.status_code != 200:
            return None
        try:
            payload = response.payload
        except ValueError:
            return None
        code = _error_code(payload)
        if code is None:
            return None
        return ProviderResponseFailure(
            self.name,
            stage,
            status_code=response.status_code,
            retryable=False,
            safe_reason="provider reported failure",
            diagnostics=_error_diagnostics(code),
        )
