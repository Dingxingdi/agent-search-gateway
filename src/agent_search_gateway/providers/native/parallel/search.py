"""Parallel Search."""

import logging
from collections.abc import Mapping
from dataclasses import replace

from ....contracts.inputs import BoundSearch, SearchInputs, distinct_goal, require_terms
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
    endpoint,
    non_empty_string,
    optional_string,
    require_list,
    require_object,
    require_string,
)
from .common import ParallelClient, _validate_fetch_policy


def _search_response_diagnostics(response: ResponseContext[object]) -> Mapping[str, object]:
    try:
        payload = response.payload
    except ValueError:
        return {"category": "decode", "semantic_result": "unknown"}
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        return {"category": "invalid_envelope", "semantic_result": "unknown"}
    return {"semantic_result": "success", "response_kind": "object"}


_VALID_MODES = frozenset({"turbo", "fast", "basic", "advanced"})
_MAX_OBJECTIVE_CHARS = 5000


def _validate_search(fields: NativeOptions) -> None:
    if "mode" in fields:
        mode = fields["mode"]
        if not isinstance(mode, str) or mode not in _VALID_MODES:
            raise OptionError("mode must be turbo, fast, basic or advanced")
    _validate_fetch_policy(fields)


def bind_search(
    inputs: SearchInputs, options: PreparedOptions | None, policy: OperationPolicy | None
) -> BoundSearch | None:
    if options is None:
        raise OptionError("Missing Parallel search options")
    goal = distinct_goal(inputs)
    if goal is not None and "objective" not in options.values and len(goal) <= _MAX_OBJECTIVE_CHARS:
        options = replace(options, goal=goal, private=True)
    return require_terms(inputs, options, policy)


class ParallelSearch(ParallelClient):
    search_policy = OperationPolicy(
        protected=(
            ("search_queries",),
            ("search_query",),
            ("query",),
            ("queries",),
            *OUT_OF_BAND_ACTIONS,
        ),
        validate=_validate_search,
        removed_config_keys={
            "mode": "mode",
            "search_fetch_policy": "advanced_settings.fetch_policy",
        },
    )

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        core: NativeOptions = {"search_queries": [query]}
        if options.goal is not None:
            core["objective"] = options.goal
        payload = await self._http.request_json(
            "POST",
            endpoint(self._api_url, "/v1/search"),
            stage="search",
            response_diagnostics=_search_response_diagnostics,
            headers=self._headers,
            json_body=compose_parameters(core, options.values),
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
                excerpts = require_list(
                    result.get("excerpts"), self.name, "search", "result.excerpts"
                )
                snippet = "\n\n".join(
                    require_string(excerpt, self.name, "search", "result.excerpts[]")
                    for excerpt in excerpts
                )
                hits.append(KeywordSearchHit(url=url, title=title, snippet=snippet))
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
