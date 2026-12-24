"""Linkup Fetch."""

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
    optional_string,
    parser_diagnostics,
    require_object,
    selected_error_fields,
)
from .common import LinkupClient


class LinkupFetch(LinkupClient):
    fetch_policy = OperationPolicy(
        protected=(("url",), ("urls",), ("includeRawContent",), *OUT_OF_BAND_ACTIONS),
    )

    async def fetch(
        self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate:
        options = effective_options or prepare_options(self.fetch_policy, {}, {})
        payload = await self._http.request_json(
            "POST",
            endpoint(self._api_url, "/v1/fetch"),
            stage="fetch",
            response_diagnostics=self._fetch_response_diagnostics,
            headers=self._headers,
            json_body=compose_parameters(
                {"url": str(url), "includeRawContent": True}, options.values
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
        markdown = optional_string(root.get("markdown"), self.name, "fetch", "markdown")
        raw_content = optional_string(root.get("rawContent"), self.name, "fetch", "rawContent")
        raw = raw_content or markdown
        if not raw.strip():
            raise failure(
                self.name,
                "fetch",
                "page body is empty",
                diagnostics=best_effort_diagnostics(
                    lambda: {
                        "category": "provider_response"
                        if root.get("error") is not None
                        else "empty_output",
                        "semantic_result": "error" if root.get("error") is not None else "empty",
                        **selected_error_fields(root.get("error")),
                    }
                ),
            )
        return URLFetchCandidate(raw_content=raw, content=markdown)
