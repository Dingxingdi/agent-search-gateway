"""ScrapeGraphAI scrape."""

from collections.abc import Mapping

from ....contracts.options import (
    OperationPolicy,
    PreparedOptions,
    compose_parameters,
    prepare_options,
)
from ....contracts.results import URLFetchCandidate
from ....errors import ExecutionFailure
from ....observability.diagnostics import best_effort_diagnostics
from ....url_normalization import NormalizedURL
from ...response import ResponseContext
from ..web_common import (
    OUT_OF_BAND_ACTIONS,
    endpoint,
    failure,
    non_empty_string,
    parser_diagnostics,
    require_list,
    require_object,
)
from .common import ScrapeGraphAIClient, error_fields


class ScrapeGraphAIScrape(ScrapeGraphAIClient):
    fetch_policy = OperationPolicy(
        protected=(("url",), ("urls",), ("formats",), *OUT_OF_BAND_ACTIONS)
    )

    async def fetch(
        self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate:
        options = effective_options or prepare_options(self.fetch_policy, {}, {})
        payload = await self._http.request_json(
            "POST",
            endpoint(self._api_url, "/api/scrape"),
            stage="fetch",
            response_diagnostics=self._fetch_response_diagnostics,
            headers=self._headers,
            json_body=compose_parameters(
                {"url": str(url), "formats": [{"type": "markdown"}]}, options.values
            ),
            private_options=options.private,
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
        if root.get("error") is not None or root.get("detail") is not None:
            raise failure(
                self.name,
                "fetch",
                "provider reported failure",
                diagnostics=best_effort_diagnostics(
                    lambda: {
                        "category": "provider_response",
                        "semantic_result": "error",
                        **error_fields(root),
                    }
                ),
            )
        results = require_object(root.get("results"), self.name, "fetch", "results")
        markdown = require_object(results.get("markdown"), self.name, "fetch", "results.markdown")
        data = require_list(markdown.get("data"), self.name, "fetch", "results.markdown.data")
        if not data:
            raise failure(
                self.name,
                "fetch",
                "page body is empty",
                diagnostics={"semantic_result": "empty", "response_kind": "object"},
            )
        try:
            text = non_empty_string(data[0], self.name, "fetch", "results.markdown.data[0]")
        except ExecutionFailure as exc:
            if isinstance(data[0], str) and not data[0].strip():
                exc.diagnostics = {
                    **exc.diagnostics,
                    "semantic_result": "empty",
                    "response_kind": "object",
                }
            raise
        return URLFetchCandidate(text, text)
