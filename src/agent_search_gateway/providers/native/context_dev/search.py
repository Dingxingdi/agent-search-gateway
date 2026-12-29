"""ContextDev Search endpoint."""

import logging
from collections.abc import Mapping

from ....contracts.options import (
    OperationPolicy,
    OptionError,
    PreparedOptions,
    compose_parameters,
    prepare_options,
)
from ....contracts.results import KeywordSearchHit
from ....observability.diagnostics import best_effort_diagnostics
from ...response import ResponseContext
from ..web_common import (
    OUT_OF_BAND_ACTIONS,
    endpoint,
    failure,
    keyword_hits_from_results,
    parser_diagnostics,
    require_list,
    require_object,
)
from .common import ContextDevClient, _error_fields


def valid_search_limit(value: object) -> bool:
    return type(value) is int and 1 <= value <= 100


def _validate_search_layer(fields: Mapping[str, object]) -> None:
    if "numResults" in fields:
        raise OptionError("Use limit instead of numResults")
    if "limit" in fields and not valid_search_limit(fields["limit"]):
        raise OptionError("limit must be an integer between 1 and 100")


def _search_response_diagnostics(response: ResponseContext[object]) -> Mapping[str, object]:
    if not response.is_success:
        return {"category": "http_status", "semantic_result": "error"}
    try:
        root = response.payload
    except ValueError:
        return {"category": "decode", "semantic_result": "unknown"}
    if isinstance(root, dict):
        if root.get("error_code") is not None:
            return {"response_kind": "object", **_error_fields(root)}
        if isinstance(root.get("results"), list):
            return {"response_kind": "object", "semantic_result": "success"}
    return {"category": "invalid_envelope", "semantic_result": "unknown"}


class ContextDevWebSearch(ContextDevClient):
    search_policy = OperationPolicy(
        protected=(("query",), ("queries",), *OUT_OF_BAND_ACTIONS),
        validate_layer=_validate_search_layer,
    )

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        if not 1 <= len(query) <= 500:
            raise failure(self.name, "search", "query must contain between 1 and 500 characters")
        payload = await self._http.request_json(
            "POST",
            endpoint(self._api_url, "/v1/search"),
            stage="search",
            response_diagnostics=_search_response_diagnostics,
            headers=self._headers,
            json_body=compose_parameters({"query": query}, options.values),
            private_options=options.private,
        )
        with parser_diagnostics(private_options=options.private):
            return self._parse_search(payload)

    def _parse_search(self, payload: object) -> list[KeywordSearchHit]:
        root = require_object(payload, self.name, "search", "response")
        if root.get("error_code") is not None:
            raise failure(
                self.name,
                "search",
                "provider reported failure",
                diagnostics=best_effort_diagnostics(lambda: _error_fields(root)),
            )
        results = require_list(root.get("results"), self.name, "search", "results")
        return keyword_hits_from_results(
            results, self.name, logger=logging.getLogger(__name__), snippet_key="description"
        )
