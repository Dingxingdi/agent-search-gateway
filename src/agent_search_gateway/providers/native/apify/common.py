"""Shared Apify actor configuration, authentication and responses."""

from collections.abc import Mapping

import httpx

from ....errors import ConfigFailure, ErrorCode, InputFailure
from ....observability import SecretValue
from ....observability.diagnostics import safe_diagnostic_fields
from ....url_normalization import normalize_url
from ..web_common import (
    OUT_OF_BAND_ACTIONS,
    JsonRequester,
    failure,
    require_object,
)

_ACTOR_CONTROLS = (
    ("actor",),
    ("actorId",),
    ("actor_id",),
    ("unwrap",),
    ("webhooks",),
    *OUT_OF_BAND_ACTIONS,
)


def _validate_address(field: str, value: object) -> None:
    message = f"{field} requires an absolute HTTP(S) URL"
    if not isinstance(value, str) or value != value.strip():
        raise ConfigFailure(ErrorCode.CONFIG_ERROR, message)
    try:
        normalize_url(value)
        endpoint = httpx.URL(value)
    except (InputFailure, httpx.InvalidURL, UnicodeError):
        raise ConfigFailure(ErrorCode.CONFIG_ERROR, message) from None
    if endpoint.scheme not in {"http", "https"} or not endpoint.raw_host:
        raise ConfigFailure(ErrorCode.CONFIG_ERROR, message)
    if endpoint.userinfo:
        raise ConfigFailure(ErrorCode.CONFIG_ERROR, f"{field} must not contain userinfo")
    if endpoint.fragment:
        raise ConfigFailure(ErrorCode.CONFIG_ERROR, f"{field} must not contain a fragment")


def validate_supplied_addresses(options: Mapping[str, object], has_api_key: bool) -> None:
    """The instance binder enforces both required keys only when active."""
    for field in ("search_api_url", "fetch_api_url"):
        if field in options:
            _validate_address(field, options[field])


class ApifyClient:
    @staticmethod
    def validate_config(options: Mapping[str, object], has_api_key: bool) -> None:
        for field in ("search_api_url", "fetch_api_url"):
            _validate_address(field, options.get(field))

    def __init__(
        self,
        *,
        name: str,
        search_api_url: str,
        fetch_api_url: str,
        secret: SecretValue,
        http_executor: JsonRequester,
    ) -> None:
        self.name = name
        self._search_api_url = search_api_url
        self._fetch_api_url = fetch_api_url
        self._secret = secret
        self._http = http_executor

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._secret.reveal()}"}

    def _response_root(self, payload: object, stage: str) -> dict[str, object]:
        root = require_object(payload, self.name, stage, "response")
        error = root.get("error")
        if error is not None:
            raise failure(
                self.name,
                stage,
                "provider reported failure",
                diagnostics=safe_diagnostic_fields(
                    {
                        "category": "provider_response",
                        "semantic_result": "error",
                        "upstream_code": root.get("code"),
                        "upstream_message": error,
                    }
                ),
            )
        return root
