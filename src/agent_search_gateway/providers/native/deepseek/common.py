"""DeepSeek member credentials, transport selection and shared responses."""

import re
from collections.abc import Mapping

from ....observability import SecretValue
from ....observability.diagnostics import (
    best_effort_diagnostics,
    safe_diagnostic_fields,
)
from ...response import ResponseContext
from ..web_common import (
    JsonRequester,
    configured_string,
    failure,
    require_object,
)
from . import vercel


def _error_diagnostics(payload: object) -> dict[str, object]:
    """Select only documented scalar error metadata, without changing acceptance."""
    if not isinstance(payload, dict):
        return {}
    fields: dict[str, object] = {"response_kind": "object"}
    error = payload.get("error")
    if isinstance(error, dict):
        for name in ("code", "type"):
            value = error.get(name)
            # Retain identifiers, not free-form or percent-encoded upstream text.
            if type(value) is int or (
                type(value) is str and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value)
            ):
                fields[f"upstream_{name}"] = value
    return safe_diagnostic_fields(fields)


def _http_status_diagnostics(response: ResponseContext[object]) -> Mapping[str, object]:
    return {
        **best_effort_diagnostics(lambda: _error_diagnostics(response.payload)),
        "category": "http_status",
        "semantic_result": "error",
    }


def _response_object(payload: object, provider: str, stage: str) -> dict[str, object]:
    root = require_object(payload, provider, stage, "response")
    error = root.get("error")
    if error is not None:
        require_object(error, provider, stage, "error")
        raise failure(
            provider,
            stage,
            "provider reported failure",
            diagnostics={
                **best_effort_diagnostics(lambda: _error_diagnostics(root)),
                "category": "provider_response",
                "semantic_result": "error",
                "response_kind": "object",
            },
        )
    return root


class DeepSeekClient:
    @staticmethod
    def transport_kind(options: Mapping[str, object], has_api_key: bool) -> str:
        # Only active members reach this hook during doctor and daemon startup.
        api_url = configured_string(options.get("api_url"), "api_url")
        return "vercel" if vercel.uses_gateway(api_url) else "native"

    def __init__(
        self,
        *,
        name: str,
        api_url: str,
        secret: SecretValue,
        http_executor: JsonRequester,
    ) -> None:
        self.name = name
        self._api_url = configured_string(api_url, "api_url")
        self._use_vercel = vercel.uses_gateway(self._api_url)
        self._secret = secret
        self._http = http_executor

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._secret.reveal()}"}
