"""OpenWebSearch shared transport."""

from ....observability.diagnostics import safe_diagnostic_fields
from ...http import ProviderResponseFailure
from ...response import ResponseContext
from ..web_common import JsonRequester, configured_string, failure

DEFAULT_API_URL = "http://127.0.0.1:3210"

_KNOWN_ERROR_CODES = frozenset(
    {"invalid_request", "engine_error", "browser_unavailable", "validation_failed", "fetch_failed"}
)


def _error_diagnostics(payload: dict[str, object], *, private: bool = False) -> dict[str, object]:
    error = payload.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    return safe_diagnostic_fields(
        {
            "category": "provider_response",
            "semantic_result": "error",
            "response_kind": "object",
            "upstream_code": code
            if isinstance(code, str) and code in _KNOWN_ERROR_CODES
            else "unknown",
        },
        private_options=private,
    )


class OpenWebSearchClient:
    def __init__(
        self,
        *,
        name: str,
        api_url: str = DEFAULT_API_URL,
        http_executor: JsonRequester,
    ) -> None:
        self.name = name
        self._api_url = configured_string(api_url, "api_url")
        self._http = http_executor

    def _response_data(self, payload: object, stage: str, *, private: bool) -> dict[str, object]:
        invalid = {"category": "invalid_envelope", "semantic_result": "unknown"}
        if not isinstance(payload, dict):
            raise failure(self.name, stage, "response must be an object", diagnostics=invalid)
        if payload.get("status") == "error":
            raise failure(
                self.name,
                stage,
                "provider reported failure",
                diagnostics=_error_diagnostics(payload, private=private),
            )
        if payload.get("status") != "ok":
            raise failure(self.name, stage, "response status must be ok", diagnostics=invalid)
        data = payload.get("data")
        if not isinstance(data, dict):
            raise failure(self.name, stage, "data must be an object", diagnostics=invalid)
        return data

    def _inspect_response(
        self, response: ResponseContext[object], stage: str
    ) -> ProviderResponseFailure | None:
        if response.status_code != 200:
            return None
        try:
            payload = response.payload
        except ValueError:
            return None
        if not isinstance(payload, dict) or payload.get("status") != "error":
            return None
        return ProviderResponseFailure(
            self.name,
            stage,
            status_code=response.status_code,
            retryable=False,
            safe_reason="provider reported failure",
            diagnostics=_error_diagnostics(payload),
        )
