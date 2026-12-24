"""Epochal search."""

import logging
from collections.abc import Mapping

from ....contracts.options import (
    NativeOptions,
    OperationPolicy,
    PreparedOptions,
    prepare_options,
)
from ....contracts.results import KeywordSearchHit
from ...response import ResponseContext
from ..web_common import (
    failure,
    json_search_response_diagnostics,
    keyword_hits_from_results,
    require_list,
    require_object,
)
from .common import PROTECTED, EpochalClient, check_limit


def _validate_search(fields: NativeOptions) -> None:
    check_limit(fields, "num_results", 20)
    check_limit(fields, "max_snippet_characters", 10_000)


def _metadata_row(row: object) -> object:
    # An escaped lone surrogate survives JSON decoding but cannot be stored as UTF-8.
    if isinstance(row, dict):
        for field in ("url", "title", "snippet"):
            value = row.get(field)
            if isinstance(value, str):
                try:
                    value.encode("utf-8")
                except UnicodeEncodeError:
                    return None  # Count one malformed row in the shared mapper.
    return row


def _search_diagnostics(response: ResponseContext[object]) -> Mapping[str, object]:
    try:
        payload = response.payload
    except ValueError:
        return {"category": "decode", "semantic_result": "unknown"}
    if isinstance(payload, dict) and payload.get("status") == "error":
        return {"category": "provider_response", "semantic_result": "error"}
    return json_search_response_diagnostics(response, results_key="results")


class EpochalSearch(EpochalClient):
    search_policy = OperationPolicy(protected=PROTECTED, validate=_validate_search)

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        if not query.strip() or len(query) > 1000:
            raise failure(self.name, "search", "query must contain 1 to 1000 characters")
        options = effective_options or prepare_options(self.search_policy, {}, {})
        payload = await self._post("search", {"query": query}, options, _search_diagnostics)
        root = require_object(payload, self.name, "search", "response")
        if root.get("error") is not None or root.get("status") == "error":
            raise failure(
                self.name,
                "search",
                "provider reported failure",
                diagnostics={"category": "provider_response", "semantic_result": "error"},
            )
        results = require_list(root.get("results"), self.name, "search", "results")
        return keyword_hits_from_results(
            [_metadata_row(row) for row in results], self.name, logger=logging.getLogger(__name__)
        )
