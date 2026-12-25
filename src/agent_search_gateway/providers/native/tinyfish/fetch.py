"""TinyFish Fetch."""

from collections.abc import Mapping

from ....contracts.options import (
    OperationPolicy,
    PreparedOptions,
    compose_parameters,
    prepare_options,
)
from ....contracts.results import URLFetchCandidate
from ....observability.diagnostics import safe_diagnostic_fields
from ....url_normalization import NormalizedURL
from ...response import ResponseContext
from ..web_common import (
    OUT_OF_BAND_ACTIONS,
    failure,
    fetch_response_diagnostics,
    non_empty_string,
    normalized_match,
    parse_fetch_with_diagnostics,
    parser_diagnostics,
    require_list,
    require_object,
    selected_error_fields,
)
from .common import TinyFishClient


class TinyFishFetch(TinyFishClient):
    fetch_policy = OperationPolicy(
        protected=(
            ("url",),
            ("urls",),
            ("format",),
            ("formats",),
            ("links",),
            ("image_links",),
            *OUT_OF_BAND_ACTIONS,
        ),
    )

    async def fetch(
        self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate:
        options = effective_options or prepare_options(self.fetch_policy, {}, {})
        payload = await self._http.request_json(
            "POST",
            self._fetch_api_url,
            stage="fetch",
            private_options=options.private,
            response_diagnostics=lambda response: self._fetch_response_diagnostics(response, url),
            headers=self._headers,
            json_body=compose_parameters(
                {
                    "urls": [str(url)],
                    "format": "markdown",
                    "links": False,
                    "image_links": False,
                },
                options.values,
            ),
        )
        with parser_diagnostics(private_options=options.private):
            return parse_fetch_with_diagnostics(
                payload, lambda value: self._parse_fetch(value, url)
            )

    def _fetch_response_diagnostics(
        self, response: ResponseContext[object], url: NormalizedURL
    ) -> Mapping[str, object]:
        return fetch_response_diagnostics(response, lambda value: self._parse_fetch(value, url))

    def _parse_fetch(self, payload: object, url: NormalizedURL) -> URLFetchCandidate:
        root = require_object(payload, self.name, "fetch", "response")
        results = require_list(root.get("results"), self.name, "fetch", "results")
        for item in results:
            result = require_object(item, self.name, "fetch", "result")
            if normalized_match(result.get("url"), url, self.name, "fetch"):
                text = non_empty_string(result.get("text"), self.name, "fetch", "result.text")
                return URLFetchCandidate(raw_content=text, content=text)

        errors_value = root.get("errors", [])
        errors = require_list(errors_value, self.name, "fetch", "errors")
        for item in errors:
            error = require_object(item, self.name, "fetch", "error")
            if normalized_match(error.get("url"), url, self.name, "fetch"):
                raise failure(
                    self.name,
                    "fetch",
                    "provider reported per-URL failure",
                    diagnostics=safe_diagnostic_fields(
                        {
                            "category": "provider_response",
                            "semantic_result": "error",
                            **selected_error_fields(error),
                            **selected_error_fields(error.get("error")),
                        }
                    ),
                )
        raise failure(self.name, "fetch", "matching fetch result was not returned")
