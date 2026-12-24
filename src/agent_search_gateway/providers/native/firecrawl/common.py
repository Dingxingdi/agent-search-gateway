"""Firecrawl shared transport."""

from ....observability import SecretValue
from ....observability.diagnostics import best_effort_diagnostics
from ..web_common import (
    JsonRequester,
    endpoint,
    failure,
    require_object,
    selected_error_fields,
)


def v2_endpoint(api_url: str, suffix: str) -> str:
    base = api_url.rstrip("/")
    if base.endswith("/v2"):
        return endpoint(base, suffix)
    return endpoint(base, f"/v2/{suffix.lstrip('/')}")


class FirecrawlClient:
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

    def _successful_root(self, payload: object, stage: str, *, private: bool) -> dict[str, object]:
        root = require_object(payload, self.name, stage, "response")
        if root.get("success") is not True:
            raise failure(
                self.name,
                stage,
                "provider reported failure",
                diagnostics=best_effort_diagnostics(
                    lambda: {
                        "category": "provider_response",
                        "semantic_result": "error",
                        **selected_error_fields(root.get("error")),
                    },
                    private_options=private,
                ),
            )
        return root
