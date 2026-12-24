"""Firecrawl search."""

import logging
from collections.abc import Mapping

from ....contracts.options import (
    NativeOptions,
    OperationPolicy,
    OptionError,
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
    non_empty_string,
    optional_string,
    require_list,
    require_object,
    selected_error_fields,
)
from .common import FirecrawlClient, v2_endpoint


def _search_response_diagnostics(response: ResponseContext[object]) -> Mapping[str, object]:
    try:
        payload = response.payload
    except ValueError:
        return {"category": "decode", "semantic_result": "unknown"}
    if not isinstance(payload, dict):
        return {"category": "invalid_envelope", "semantic_result": "unknown"}
    if payload.get("success") is not True:
        return {
            "category": "provider_response",
            "semantic_result": "error",
            "response_kind": "object",
            **selected_error_fields(payload.get("error")),
        }
    data = payload.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("web"), list):
        return {"category": "invalid_envelope", "semantic_result": "unknown"}
    return {"semantic_result": "success", "response_kind": "object"}


def _validate_search(fields: NativeOptions) -> None:
    if "limit" in fields:
        limit = fields["limit"]
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise OptionError("limit must be an integer from 1 to 100")
    if "highlights" in fields and not isinstance(fields["highlights"], bool):
        raise OptionError("highlights must be boolean")


class FirecrawlSearch(FirecrawlClient):
    search_policy = OperationPolicy(
        protected=(
            ("query",),
            ("queries",),
            ("sources",),
            ("scrapeOptions",),
            ("scrape_options",),
            ("scrape",),
            ("fetchPageContent",),
            ("formats",),
            ("parsers",),
            *OUT_OF_BAND_ACTIONS,
        ),
        validate=_validate_search,
        removed_config_keys={"search_limit": "limit", "search_highlights": "highlights"},
    )

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        payload = await self._http.request_json(
            "POST",
            v2_endpoint(self._api_url, "search"),
            stage="search",
            response_diagnostics=_search_response_diagnostics,
            headers=self._headers,
            json_body=compose_parameters({"query": query, "sources": ["web"]}, options.values),
            private_options=options.private,
        )
        root = self._successful_root(payload, "search", private=options.private)
        data = require_object(root.get("data"), self.name, "search", "data")
        web = require_list(data.get("web"), self.name, "search", "data.web")
        counts = CandidateCounts(len(web))
        hits: list[KeywordSearchHit] = []
        for item in web:
            try:
                result = require_object(item, self.name, "search", "result")
                url = non_empty_string(result.get("url"), self.name, "search", "result.url")
                hits.append(
                    KeywordSearchHit(
                        url=url,
                        title=optional_string(
                            result.get("title"), self.name, "search", "result.title"
                        ),
                        snippet=optional_string(
                            result.get("description"),
                            self.name,
                            "search",
                            "result.description",
                        ),
                        raw_content="",
                        content="",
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
