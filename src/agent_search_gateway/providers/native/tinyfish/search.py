"""TinyFish Search."""

import logging
from collections.abc import Mapping
from dataclasses import replace

from ....contracts.inputs import BoundSearch, SearchInputs, distinct_goal, prefer_terms
from ....contracts.options import (
    OperationPolicy,
    OptionError,
    PreparedOptions,
    compose_parameters,
    prepare_options,
    validate_encoded_query,
)
from ....contracts.results import KeywordSearchHit
from ...response import ResponseContext
from ..web_common import (
    OUT_OF_BAND_ACTIONS,
    keyword_hits_from_results,
    parser_diagnostics,
    query_url,
    require_list,
    require_object,
)
from .common import TinyFishClient

_MAX_PURPOSE_CHARS = 2_000


def _search_response_diagnostics(response: ResponseContext[object]) -> Mapping[str, object]:
    try:
        payload = response.payload
    except ValueError:
        return {"category": "decode", "semantic_result": "unknown"}
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        return {"category": "invalid_envelope", "semantic_result": "unknown"}
    return {"semantic_result": "success", "response_kind": "object"}


def bind_search(
    inputs: SearchInputs, options: PreparedOptions | None, policy: OperationPolicy | None
) -> BoundSearch | None:
    if options is None or policy is None:
        raise OptionError("Missing TinyFish search options")
    goal = distinct_goal(inputs)
    if (
        goal is not None
        and len(goal) <= _MAX_PURPOSE_CHARS
        and "purpose" not in options.values
        and "purpose" not in policy.endpoint_query_keys
    ):
        options = replace(options, goal=goal, private=True)
    return prefer_terms(inputs, options, policy)


class TinyFishSearch(TinyFishClient):
    search_policy = OperationPolicy(
        protected=(
            ("query",),
            ("queries",),
            ("q",),
            ("format",),
            ("output",),
            *OUT_OF_BAND_ACTIONS,
        ),
        query_paths=((),),
    )

    def _search_url(self, query: str, options: PreparedOptions) -> str:
        core = {"query": query}
        if options.goal is not None:
            core["purpose"] = options.goal
        return query_url(self._search_api_url, compose_parameters(core, options.values))

    def validate_query(self, operation: str, target: str, options: PreparedOptions) -> None:
        validate_encoded_query(self._search_url(target, options))

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        payload = await self._http.request_json(
            "GET",
            self._search_url(query, options),
            stage="search",
            private_options=options.private,
            response_diagnostics=_search_response_diagnostics,
            headers=self._headers,
        )
        with parser_diagnostics(private_options=options.private):
            root = require_object(payload, self.name, "search", "response")
            results = require_list(root.get("results"), self.name, "search", "results")
            return keyword_hits_from_results(results, self.name, logger=logging.getLogger(__name__))
