"""ScrapingAnt v2 Markdown fetch adapter."""

from collections.abc import Mapping

from ....contracts.options import (
    OperationPolicy,
    PreparedOptions,
    compose_parameters,
    prepare_options,
    validate_encoded_query,
)
from ....contracts.results import URLFetchCandidate
from ....errors import ExecutionFailure
from ....observability import SecretValue
from ....observability.diagnostics import best_effort_diagnostics
from ....url_normalization import NormalizedURL
from ...response import ResponseContext
from ..web_common import (
    PROXY_CONTROLS,
    JsonRequester,
    configured_string,
    endpoint,
    failure,
    non_empty_string,
    parser_diagnostics,
    query_url,
    require_object,
    selected_error_fields,
)


class ScrapingAntAdapter:
    fetch_policy = OperationPolicy(
        protected=(
            ("x-api-key",),
            ("js_snippet",),
            ("jsSnippet",),
            ("return_page_source",),
            ("returnPageSource",),
            *PROXY_CONTROLS,
        ),
        query_paths=((),),
    )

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
        self._secret = secret
        self._http = http_executor

    def _fetch_url(self, url: str, options: PreparedOptions) -> str:
        parameters = compose_parameters(
            {"url": str(url), "x-api-key": self._secret.reveal()}, options.values
        )
        return query_url(endpoint(self._api_url, "/v2/markdown"), parameters)

    def validate_query(self, operation: str, target: str, options: PreparedOptions) -> None:
        validate_encoded_query(self._fetch_url(target, options))

    async def fetch(
        self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate:
        options = effective_options or prepare_options(self.fetch_policy, {}, {})
        payload = await self._http.request_json(
            "GET",
            self._fetch_url(url, options),
            stage="fetch",
            private_options=options.private,
            response_diagnostics=self._fetch_response_diagnostics,
        )
        with parser_diagnostics(private_options=options.private):
            return self._parse_fetch(payload)

    def _fetch_response_diagnostics(
        self, response: ResponseContext[object]
    ) -> Mapping[str, object]:
        try:
            payload = response.payload
        except ValueError:
            return {"category": "decode", "semantic_result": "unknown"}
        try:
            self._parse_fetch(payload)
        except ExecutionFailure as exc:
            return {"category": "invalid_envelope", "semantic_result": "error", **exc.diagnostics}
        return {"response_kind": "object", "semantic_result": "success"}

    def _parse_fetch(self, payload: object) -> URLFetchCandidate:
        root = require_object(payload, self.name, "fetch", "response")
        if root.get("error") is not None:
            raise failure(
                self.name,
                "fetch",
                "provider reported failure",
                diagnostics=best_effort_diagnostics(
                    lambda: {
                        "category": "provider_response",
                        "semantic_result": "error",
                        **selected_error_fields(root.get("error")),
                    }
                ),
            )
        try:
            markdown = non_empty_string(root.get("markdown"), self.name, "fetch", "markdown")
        except ExecutionFailure as exc:
            value = root.get("markdown")
            if isinstance(value, str) and not value.strip():
                exc.diagnostics = {
                    **exc.diagnostics,
                    "semantic_result": "empty",
                    "response_kind": "object",
                }
            raise
        return URLFetchCandidate(markdown, markdown)
