"""Keenable search endpoint."""

import logging
from collections.abc import Mapping

from ....contracts.options import (
    OperationPolicy,
    PreparedOptions,
    compose_parameters,
    prepare_options,
)
from ....contracts.results import KeywordSearchHit
from ....errors import ExecutionFailure, InputFailure
from ....observability import log_event
from ....observability.diagnostics import CandidateCounts
from ....url_normalization import normalize_url
from ...response import ResponseContext
from ..web_common import (
    OUT_OF_BAND_ACTIONS,
    candidate_rejection_reason,
    endpoint,
    failure,
    non_empty_string,
    optional_string,
    parser_diagnostics,
    require_list,
    require_object,
    require_string,
)
from .common import KeenableClient, _error_code, _error_diagnostics


def _search_response_diagnostics(response: ResponseContext[object]) -> Mapping[str, object]:
    try:
        payload = response.payload
    except ValueError:
        return {"category": "decode", "semantic_result": "unknown"}
    code = _error_code(payload)
    if code is not None:
        return _error_diagnostics(code)
    if isinstance(payload, dict) and isinstance(payload.get("results"), list):
        return {"semantic_result": "success", "response_kind": "object"}
    return {"category": "invalid_envelope", "semantic_result": "unknown"}


class KeenableSearch(KeenableClient):
    search_policy = OperationPolicy(
        protected=(
            ("query",),
            ("queries",),
            ("q",),
            ("format",),
            ("output",),
            *OUT_OF_BAND_ACTIONS,
        ),
    )

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        payload = await self._http.request_json(
            "POST",
            endpoint(self._api_url, "/v1/search"),
            stage="search",
            private_options=options.private,
            headers=self._headers,
            json_body=compose_parameters({"query": query}, options.values),
            response_inspector=lambda response: self._inspect_response(response, "search"),
            response_diagnostics=_search_response_diagnostics,
        )
        with parser_diagnostics(private_options=options.private):
            return self._parse_search(payload)

    def _parse_search(self, payload: object) -> list[KeywordSearchHit]:
        root = require_object(payload, self.name, "search", "response")
        code = _error_code(root)
        if code is not None:
            raise failure(
                self.name,
                "search",
                "provider reported failure",
                diagnostics=_error_diagnostics(code),
            )
        results = require_list(root.get("results"), self.name, "search", "results")
        hits: list[KeywordSearchHit] = []
        counts = CandidateCounts(len(results))
        for item in results:
            try:
                record = require_object(item, self.name, "search", "result")
                url = non_empty_string(record.get("url"), self.name, "search", "result.url")
                normalize_url(url)
                hits.append(
                    KeywordSearchHit(
                        url,
                        require_string(record.get("title"), self.name, "search", "result.title"),
                        optional_string(
                            record.get("snippet"), self.name, "search", "result.snippet"
                        ),
                    )
                )
            except (ExecutionFailure, InputFailure):
                counts.reject(candidate_rejection_reason(item, "url"))
                continue
            counts.accept()
        log_event(
            logging.getLogger(__name__),
            logging.DEBUG,
            "provider_candidates_summary",
            provider=self.name,
            stage="search",
            phase="adapter",
            exc_info=False,
            **counts.as_fields(),
        )
        return hits
