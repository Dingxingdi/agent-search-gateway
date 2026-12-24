"""Apify Web Search."""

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
from ...response import ResponseContext
from ..web_common import (
    keyword_hits_from_results,
    parser_diagnostics,
    require_list,
)
from .common import _ACTOR_CONTROLS, ApifyClient


class ApifyWebSearch(ApifyClient):
    search_policy = OperationPolicy(protected=(("query",), ("queries",), *_ACTOR_CONTROLS))

    def _search_results(self, payload: object) -> list[object]:
        try:
            root = self._response_root(payload, "search")
            return require_list(root.get("results"), self.name, "search", "results")
        except ExecutionFailure as exc:
            exc.diagnostics = {
                "category": "invalid_envelope",
                "semantic_result": "error",
                **exc.diagnostics,
            }
            raise

    def _search_response_diagnostics(
        self, response: ResponseContext[object]
    ) -> Mapping[str, object]:
        try:
            self._search_results(response.payload)
        except ValueError:
            return {"category": "decode", "semantic_result": "unknown"}
        except ExecutionFailure as exc:
            return exc.diagnostics
        return {"response_kind": "object", "semantic_result": "success"}

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        payload = await self._http.request_json(
            "POST",
            self._search_api_url,
            stage="search",
            headers=self._headers,
            json_body=compose_parameters({"query": query}, options.values),
            private_options=options.private,
            preview_bodies=False,
            response_diagnostics=self._search_response_diagnostics,
        )
        with parser_diagnostics(private_options=options.private):
            results = self._search_results(payload)
        return keyword_hits_from_results(results, self.name, logger=logging.getLogger(__name__))
