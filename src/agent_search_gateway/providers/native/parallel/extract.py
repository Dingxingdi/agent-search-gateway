"""Parallel Extract."""

from ....contracts.options import (
    OperationPolicy,
    PreparedOptions,
    compose_parameters,
    prepare_options,
)
from ....contracts.results import URLFetchCandidate
from ....observability.diagnostics import safe_diagnostic_fields
from ....url_normalization import NormalizedURL
from ..web_common import (
    OUT_OF_BAND_ACTIONS,
    endpoint,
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
from .common import ParallelClient, _validate_fetch_policy


class ParallelExtract(ParallelClient):
    fetch_policy = OperationPolicy(
        protected=(
            ("urls",),
            ("url",),
            ("advanced_settings", "full_content"),
            *OUT_OF_BAND_ACTIONS,
        ),
        validate=_validate_fetch_policy,
        removed_config_keys={"extract_fetch_policy": "advanced_settings.fetch_policy"},
    )

    async def fetch(
        self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate:
        options = effective_options or prepare_options(self.fetch_policy, {}, {})
        core = {"urls": [str(url)], "advanced_settings": {"full_content": True}}

        def parse(value: object) -> URLFetchCandidate:
            return self._parse_fetch(value, url, private=options.private)

        payload = await self._http.request_json(
            "POST",
            endpoint(self._api_url, "/v1/extract"),
            stage="fetch",
            response_diagnostics=lambda response: fetch_response_diagnostics(response, parse),
            headers=self._headers,
            json_body=compose_parameters(core, options.values),
            private_options=options.private,
        )
        with parser_diagnostics(private_options=options.private):
            return parse_fetch_with_diagnostics(payload, parse)

    def _parse_fetch(
        self, payload: object, url: NormalizedURL, *, private: bool
    ) -> URLFetchCandidate:
        root = require_object(payload, self.name, "fetch", "response")
        results = require_list(root.get("results"), self.name, "fetch", "results")
        errors = require_list(root.get("errors"), self.name, "fetch", "errors")
        for item in results:
            result = require_object(item, self.name, "fetch", "result")
            if normalized_match(result.get("url"), url, self.name, "fetch"):
                full_content = non_empty_string(
                    result.get("full_content"), self.name, "fetch", "result.full_content"
                )
                return URLFetchCandidate(
                    raw_content=full_content,
                    content=full_content,
                )
        for item in errors:
            provider_error = require_object(item, self.name, "fetch", "error")
            if normalized_match(provider_error.get("url"), url, self.name, "fetch"):
                diagnostics: dict[str, object] = {
                    "category": "provider_response",
                    "semantic_result": "error",
                }
                if not private:
                    diagnostics.update(selected_error_fields(provider_error))
                    diagnostics.update(selected_error_fields(provider_error.get("error")))
                raise failure(
                    self.name,
                    "fetch",
                    "provider reported extraction failure",
                    diagnostics=safe_diagnostic_fields(diagnostics),
                )
        raise failure(self.name, "fetch", "matching extraction result was not returned")
