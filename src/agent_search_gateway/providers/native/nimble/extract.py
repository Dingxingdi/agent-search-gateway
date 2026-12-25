"""Nimble extract endpoint."""

from collections.abc import Mapping

from ....contracts.options import (
    OperationPolicy,
    PreparedOptions,
    compose_parameters,
    prepare_options,
)
from ....contracts.results import URLFetchCandidate
from ....observability.diagnostics import best_effort_diagnostics
from ....url_normalization import NormalizedURL
from ...response import ResponseContext
from ..web_common import (
    OUT_OF_BAND_ACTIONS,
    endpoint,
    failure,
    fetch_response_diagnostics,
    non_empty_string,
    normalized_match,
    parse_fetch_with_diagnostics,
    parser_diagnostics,
    require_object,
)
from .common import NimbleClient


class NimbleExtract(NimbleClient):
    fetch_policy = OperationPolicy(
        protected=(("url",), ("urls",), ("formats",), ("browser_actions",), *OUT_OF_BAND_ACTIONS)
    )

    async def fetch(
        self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate:
        options = effective_options or prepare_options(self.fetch_policy, {}, {})

        def parse(payload: object) -> URLFetchCandidate:
            return self._parse_fetch(payload, url)

        def diagnostics(response: ResponseContext[object]) -> Mapping[str, object]:
            if not response.is_success:
                return {"category": "http_status", "semantic_result": "error"}
            return fetch_response_diagnostics(response, parse)

        payload = await self._http.request_json(
            "POST",
            endpoint(self._api_url, "/v2/extract"),
            stage="fetch",
            response_diagnostics=diagnostics,
            headers=self._headers,
            json_body=compose_parameters(
                {"url": str(url), "formats": ["markdown"]}, options.values
            ),
            private_options=options.private,
        )
        with parser_diagnostics(private_options=options.private):
            return parse_fetch_with_diagnostics(payload, parse)

    def _parse_fetch(self, payload: object, url: NormalizedURL) -> URLFetchCandidate:
        root = require_object(payload, self.name, "fetch", "response")
        status = non_empty_string(root.get("status"), self.name, "fetch", "status")
        if status != "success":
            raise failure(
                self.name,
                "fetch",
                "provider reported unsuccessful extraction",
                diagnostics=best_effort_diagnostics(
                    lambda: {
                        "category": "provider_response",
                        "semantic_result": "error",
                        "upstream_status": status,
                        "upstream_code": root.get("status_code"),
                        "upstream_message": root.get("message"),
                    }
                ),
            )
        if not normalized_match(
            root.get("url"), url, self.name, "fetch", equivalent_root_paths=True
        ):
            raise failure(self.name, "fetch", "matching extraction URL was not returned")
        data = require_object(root.get("data"), self.name, "fetch", "data")
        markdown = non_empty_string(data.get("markdown"), self.name, "fetch", "data.markdown")
        return URLFetchCandidate(raw_content=markdown, content=markdown)
