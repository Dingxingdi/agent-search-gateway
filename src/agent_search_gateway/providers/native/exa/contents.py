"""Exa contents."""

from collections.abc import Mapping

from ....contracts.options import (
    OperationPolicy,
    PreparedOptions,
    compose_parameters,
    prepare_options,
)
from ....contracts.results import URLFetchCandidate
from ....errors import ExecutionFailure
from ....observability.diagnostics import safe_diagnostic_fields
from ....url_normalization import NormalizedURL
from ...response import ResponseContext
from ..web_common import (
    OUT_OF_BAND_ACTIONS,
    endpoint,
    failure,
    non_empty_string,
    normalized_match,
    parser_diagnostics,
    require_list,
    require_object,
    selected_error_fields,
)
from .common import ExaClient


class ExaContents(ExaClient):
    fetch_policy = OperationPolicy(
        protected=(("urls",), ("url",), ("ids",), ("text",), *OUT_OF_BAND_ACTIONS)
    )

    async def fetch(
        self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate:
        options = effective_options or prepare_options(self.fetch_policy, {}, {})
        payload = await self._http.request_json(
            "POST",
            endpoint(self._api_url, "/contents"),
            stage="fetch",
            response_diagnostics=lambda response: self._fetch_response_diagnostics(response, url),
            headers=self._headers,
            json_body=compose_parameters({"urls": [str(url)], "text": True}, options.values),
            private_options=options.private,
        )
        with parser_diagnostics(private_options=options.private):
            return self._parse_fetch(payload, url)

    def _fetch_response_diagnostics(
        self, response: ResponseContext[object], url: NormalizedURL
    ) -> Mapping[str, object]:
        try:
            payload = response.payload
        except ValueError:
            return {"category": "decode", "semantic_result": "unknown"}
        try:
            self._parse_fetch(payload, url)
        except ExecutionFailure as exc:
            return {"category": "invalid_envelope", "semantic_result": "error", **exc.diagnostics}
        root = require_object(payload, self.name, "fetch", "response")
        return {
            "response_kind": "object",
            "semantic_result": "success",
            **self._require_success_status(root, url),
        }

    def _parse_fetch(self, payload: object, url: NormalizedURL) -> URLFetchCandidate:
        root = require_object(payload, self.name, "fetch", "response")
        self._require_success_status(root, url)
        results = require_list(root.get("results"), self.name, "fetch", "results")
        for item in results:
            result = require_object(item, self.name, "fetch", "result")
            if normalized_match(result.get("url"), url, self.name, "fetch"):
                text = non_empty_string(result.get("text"), self.name, "fetch", "result.text")
                return URLFetchCandidate(raw_content=text, content=text)
        raise failure(self.name, "fetch", "matching contents result was not returned")

    def _require_success_status(
        self, root: dict[str, object], url: NormalizedURL
    ) -> Mapping[str, object]:
        statuses = require_list(root.get("statuses"), self.name, "fetch", "statuses")
        for item in statuses:
            status = require_object(item, self.name, "fetch", "status")
            if normalized_match(status.get("id"), url, self.name, "fetch"):
                state = non_empty_string(status.get("status"), self.name, "fetch", "status.status")
                if state != "success":
                    raise failure(
                        self.name,
                        "fetch",
                        "provider reported per-URL failure",
                        diagnostics=safe_diagnostic_fields(
                            {
                                "category": "provider_response",
                                "semantic_result": "error",
                                "upstream_status": state,
                                **selected_error_fields(status.get("error")),
                            }
                        ),
                    )
                return safe_diagnostic_fields({"upstream_status": state})
        raise failure(self.name, "fetch", "matching per-URL status was not returned")
