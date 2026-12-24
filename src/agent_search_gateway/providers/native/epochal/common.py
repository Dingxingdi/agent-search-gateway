"""Epochal shared transport."""

from typing import Literal

from ....contracts.options import (
    NativeOptions,
    OptionError,
    PreparedOptions,
    compose_parameters,
)
from ....observability import SecretValue
from ...http import ResponseDiagnosticExtractor, require_https_endpoint
from ..web_common import (
    PROXY_CONTROLS,
    JsonRequester,
    endpoint,
)

PROTECTED = (
    *PROXY_CONTROLS,
    ("question",),
    ("keywords",),
    ("target",),
    ("include_text",),
    ("stream",),
    ("response_mode",),
)


def check_limit(fields: NativeOptions, name: str, maximum: int) -> None:
    if name in fields:
        value = fields[name]
        if type(value) is not int or not 1 <= value <= maximum:
            raise OptionError(f"{name} must be an integer between 1 and {maximum}")


class EpochalClient:
    def __init__(
        self,
        *,
        name: str,
        api_url: str,
        secret: SecretValue,
        http_executor: JsonRequester,
    ) -> None:
        self.name = name
        require_https_endpoint(api_url)
        self._api_url = api_url
        self._secret = secret
        self._http = http_executor

    async def _post(
        self,
        stage: Literal["search", "fetch"],
        core: NativeOptions,
        options: PreparedOptions,
        diagnostics: ResponseDiagnosticExtractor,
    ) -> object:
        return await self._http.request_json(
            "POST",
            endpoint(self._api_url, f"/v1/{stage}"),
            stage=stage,
            headers={"x-api-key": self._secret.reveal()},
            json_body=compose_parameters(core, options.values),
            response_diagnostics=diagnostics,
            preview_bodies=False,
            private_options=True,
            inherit_client_defaults=False,
        )
