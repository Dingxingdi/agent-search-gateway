"""ScrapeGraphAI shared transport."""

from collections.abc import Mapping

from ....observability import SecretValue
from ..web_common import (
    JsonRequester,
    configured_string,
    selected_error_fields,
)


def error_fields(root: Mapping[str, object]) -> Mapping[str, object]:
    if root.get("error") is not None:
        return selected_error_fields(root["error"])
    detail = root.get("detail")
    return selected_error_fields(detail) if isinstance(detail, str) else {}


class ScrapeGraphAIClient:
    def __init__(
        self,
        *,
        name: str,
        api_url: str,
        secret: SecretValue,
        http_executor: JsonRequester,
    ) -> None:
        self.name = name
        self._api_url = configured_string(api_url, "api_url").rstrip("/")
        self._secret = secret
        self._http = http_executor

    @property
    def _headers(self) -> dict[str, str]:
        return {"SGAI-APIKEY": self._secret.reveal()}
