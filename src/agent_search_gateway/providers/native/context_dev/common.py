"""ContextDev shared transport."""

from collections.abc import Mapping

from ....observability import SecretValue
from ..web_common import JsonRequester, selected_error_fields


def _error_fields(root: Mapping[str, object]) -> dict[str, object]:
    return {
        "category": "provider_response",
        "semantic_result": "error",
        **selected_error_fields({"code": root.get("error_code"), "message": root.get("message")}),
    }


class ContextDevClient:
    def __init__(
        self,
        *,
        name: str,
        api_url: str,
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
