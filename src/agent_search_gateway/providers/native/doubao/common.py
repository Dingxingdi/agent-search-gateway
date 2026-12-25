"""Doubao shared transport."""

from ....observability import SecretValue
from ....observability.diagnostics import safe_diagnostic_fields
from ...http import ProviderResponseFailure
from ...response import ResponseContext
from ..web_common import JsonRequester

_KNOWN_ERROR_CODES = frozenset(
    {
        "10400",
        "10401",
        "10402",
        "10403",
        "10406",
        "10407",
        "10408",
        "10409",
        "10410",
        "10412",
        "10413",
        "10500",
        "10502",
        "700429",
    }
)


def _metadata_error(payload: object) -> object:
    if not isinstance(payload, dict):
        return None
    metadata = payload.get("ResponseMetadata")
    return metadata.get("Error") if isinstance(metadata, dict) else None


def _error_diagnostics(error: object) -> dict[str, object]:
    code = _error_code(error)
    return safe_diagnostic_fields(
        {
            "category": "provider_response",
            "semantic_result": "error",
            "response_kind": "object",
            "upstream_code": code if code in _KNOWN_ERROR_CODES else "unknown",
        }
    )


def _error_code(error: object) -> str:
    if not isinstance(error, dict):
        return "unknown"
    code = error.get("Code")
    number = error.get("CodeN")
    if "Code" in error and (not isinstance(code, str) or not code.isascii() or not code.isdigit()):
        return "unknown"
    if "CodeN" in error and type(number) is not int:
        return "unknown"
    if "Code" in error and "CodeN" in error and code != str(number):
        return "unknown"
    if isinstance(code, str):
        return code
    return str(number) if type(number) is int else "unknown"


class DoubaoClient:
    def __init__(
        self,
        *,
        name: str,
        api_url: str = "https://open.feedcoopapi.com/search_api",
        secret: SecretValue,
        http_executor: JsonRequester,
    ) -> None:
        self.name = name
        self._api_url = api_url
        self._secret = secret
        self._http = http_executor

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._secret.reveal()}"}

    def _inspect_response(
        self, response: ResponseContext[object], stage: str, retryable_codes: frozenset[str]
    ) -> ProviderResponseFailure | None:
        if response.status_code != 200:
            return None
        try:
            payload = response.payload
        except ValueError:
            return None
        error = _metadata_error(payload)
        if error is None:
            return None
        return ProviderResponseFailure(
            self.name,
            stage,
            status_code=200,
            retryable=_error_code(error) in retryable_codes,
            safe_reason="provider_reported_failure",
            diagnostics=_error_diagnostics(error),
        )
