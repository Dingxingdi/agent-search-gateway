"""Exa search."""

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
from ....observability.diagnostics import CandidateCounts
from ...response import ResponseContext
from ..web_common import (
    OUT_OF_BAND_ACTIONS,
    candidate_rejection_reason,
    endpoint,
    json_search_response_diagnostics,
    non_empty_string,
    optional_string,
    require_list,
    require_object,
)
from .common import ExaClient


def _search_response_diagnostics(response: ResponseContext[object]) -> Mapping[str, object]:
    return json_search_response_diagnostics(
        response, results_key="results", include_invalid_results_kind=False
    )


class ExaSearch(ExaClient):
    search_policy = OperationPolicy(
        protected=(
            ("query",),
            ("queries",),
            ("additionalQueries",),
            ("contents", "highlights"),
            *OUT_OF_BAND_ACTIONS,
        )
    )

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        payload = await self._http.request_json(
            "POST",
            endpoint(self._api_url, "/search"),
            stage="search",
            response_diagnostics=_search_response_diagnostics,
            headers=self._headers,
            json_body=compose_parameters(
                {"query": query, "contents": {"highlights": True}}, options.values
            ),
            private_options=options.private,
        )
        root = require_object(payload, self.name, "search", "response")
        results = require_list(root.get("results"), self.name, "search", "results")
        counts = CandidateCounts(len(results))
        hits: list[KeywordSearchHit] = []
        for item in results:
            try:
                result = require_object(item, self.name, "search", "result")
                url = non_empty_string(result.get("url"), self.name, "search", "result.url")
                title = optional_string(result.get("title"), self.name, "search", "result.title")
                text = optional_string(result.get("text"), self.name, "search", "result.text")
                snippet = self._snippet(result, title)
                hits.append(
                    KeywordSearchHit(
                        url=url,
                        title=title,
                        snippet=snippet,
                        raw_content=text,
                        content=text,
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

    def _snippet(self, result: dict[str, object], title: str) -> str:
        highlights_value = result.get("highlights")
        if highlights_value is not None:
            highlights = require_list(highlights_value, self.name, "search", "result.highlights")
            if highlights:
                first = optional_string(highlights[0], self.name, "search", "result.highlights[0]")
                if first.strip():
                    return first
        summary = optional_string(result.get("summary"), self.name, "search", "result.summary")
        return summary.strip() or title
