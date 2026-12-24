"""Decodo shared transport."""

from ....contracts.options import OperationPolicy
from ....observability import SecretValue
from ..web_common import (
    PROXY_CONTROLS,
    HttpRequester,
    configured_string,
)

POLICY = OperationPolicy(
    protected=(
        ("markdown",),
        ("target",),
        ("parse",),
        ("parser_type",),
        ("http_method",),
        ("payload",),
        ("js_instructions",),
        ("jsInstructions",),
        ("browser_actions",),
        ("browserActions",),
        *PROXY_CONTROLS,
    ),
)


class DecodoClient:
    def __init__(
        self,
        *,
        name: str,
        api_url: str,
        secret: SecretValue,
        http_executor: HttpRequester,
    ) -> None:
        self.name = name
        self._api_url = configured_string(api_url, "api_url").rstrip("/")
        self._secret = secret
        self._http = http_executor

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._secret.reveal()}"}
