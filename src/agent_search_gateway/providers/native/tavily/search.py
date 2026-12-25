"""Tavily Search."""

import logging
from collections.abc import Mapping

from ....contracts.options import (
    OperationPolicy,
    PreparedOptions,
    compose_parameters,
    prepare_options,
)
from ....contracts.results import KeywordSearchHit
from ...response import ResponseContext
from ..web_common import (
    OUT_OF_BAND_ACTIONS,
    endpoint,
    json_search_response_diagnostics,
    keyword_hits_from_results,
    require_list,
    require_object,
)
from .common import TavilyClient


def _search_response_diagnostics(response: ResponseContext[object]) -> Mapping[str, object]:
    return json_search_response_diagnostics(
        response, results_key="results", include_invalid_results_kind=False
    )


class TavilySearch(TavilyClient):
    search_policy = OperationPolicy(protected=(("query",), ("queries",), *OUT_OF_BAND_ACTIONS))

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
            json_body=compose_parameters({"query": query}, options.values),
            private_options=options.private,
        )
        root = require_object(payload, self.name, "search", "response")
        results = require_list(root.get("results"), self.name, "search", "results")
        return keyword_hits_from_results(
            results,
            self.name,
            logger=logging.getLogger(__name__),
            snippet_key="content",
            raw_content_key="raw_content",
        )
