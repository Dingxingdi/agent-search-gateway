"""ScrapeGraphAI search."""

import logging
from collections.abc import Mapping

from ....contracts.options import (
    OperationPolicy,
    PreparedOptions,
    compose_parameters,
    prepare_options,
)
from ....contracts.results import KeywordSearchHit
from ....errors import ExecutionFailure
from ....observability import log_event
from ....observability.diagnostics import CandidateCounts, best_effort_diagnostics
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
)
from .common import ScrapeGraphAIClient, error_fields


def _search_response_diagnostics(response: ResponseContext[object]) -> Mapping[str, object]:
    try:
        payload = response.payload
    except ValueError:
        return {"category": "decode", "semantic_result": "unknown"}
    if not isinstance(payload, dict):
        return {"category": "invalid_envelope", "semantic_result": "unknown"}
    if payload.get("error") is not None or payload.get("detail") is not None:
        return {
            "category": "provider_response",
            "semantic_result": "error",
            "response_kind": "object",
            **error_fields(payload),
        }
    if not isinstance(payload.get("results"), list):
        return {"category": "invalid_envelope", "semantic_result": "unknown"}
    return {"semantic_result": "success", "response_kind": "object"}


class ScrapeGraphAISearch(ScrapeGraphAIClient):
    search_policy = OperationPolicy(protected=(("query",), ("queries",), *OUT_OF_BAND_ACTIONS))

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        payload = await self._http.request_json(
            "POST",
            endpoint(self._api_url, "/api/search"),
            stage="search",
            response_diagnostics=_search_response_diagnostics,
            headers=self._headers,
            json_body=compose_parameters({"query": query}, options.values),
            private_options=options.private,
        )
        with parser_diagnostics(private_options=options.private):
            root = require_object(payload, self.name, "search", "response")
            if root.get("error") is not None or root.get("detail") is not None:
                raise failure(
                    self.name,
                    "search",
                    "provider reported failure",
                    diagnostics=best_effort_diagnostics(lambda: error_fields(root)),
                )
            results = require_list(root.get("results"), self.name, "search", "results")
        counts = CandidateCounts(len(results))
        hits: list[KeywordSearchHit] = []
        for item in results:
            try:
                result = require_object(item, self.name, "search", "result")
                content = optional_string(
                    result.get("content"), self.name, "search", "result.content"
                )
                hits.append(
                    KeywordSearchHit(
                        url=non_empty_string(result.get("url"), self.name, "search", "result.url"),
                        title=optional_string(
                            result.get("title"), self.name, "search", "result.title"
                        ),
                        snippet="",
                        raw_content=content,
                        content=content,
                    )
                )
            except ExecutionFailure:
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
