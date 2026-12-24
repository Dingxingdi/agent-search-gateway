"""Shared Valyu transport and response diagnostics."""

from collections.abc import Mapping

from ....contracts.options import PreparedOptions, compose_parameters
from ....observability import SecretValue
from ...http import ResponseDiagnosticExtractor, join_endpoint
from ..paper_common import AcademicHttpExecutor
from ..web_common import JsonRequester, selected_error_fields


def _business_failure_diagnostics(root: Mapping[str, object]) -> dict[str, object]:
    return {
        "category": "provider_response",
        "semantic_result": "error",
        **selected_error_fields({"message": root.get("error")}),
    }


class ValyuClient:
    def __init__(
        self,
        *,
        name: str,
        api_url: str,
        secret: SecretValue,
        http_executor: JsonRequester | AcademicHttpExecutor,
    ) -> None:
        self.name = name
        self._api_url = api_url
        self._secret = secret
        self._http = http_executor

    async def _post(
        self,
        path: str,
        *,
        stage: str,
        core: Mapping[str, object],
        options: PreparedOptions,
        diagnostics: ResponseDiagnosticExtractor,
    ) -> object:
        return await self._http.request_json(
            "POST",
            join_endpoint(self._api_url, path),
            stage=stage,
            response_diagnostics=diagnostics,
            headers={"X-API-Key": self._secret.reveal()},
            json_body=compose_parameters(core, options.values),
            private_options=options.private,
        )
