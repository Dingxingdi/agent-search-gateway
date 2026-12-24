"""Linkup Search."""

import logging
from collections.abc import Mapping

from ....contracts.inputs import BoundSearch, SearchInputs, prefer_question, require_terms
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
    require_list,
    require_object,
)
from .common import LinkupClient


def _search_response_diagnostics(response: ResponseContext[object]) -> Mapping[str, object]:
    try:
        payload = response.payload
    except ValueError:
        return {"category": "decode", "semantic_result": "unknown"}
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        return {"category": "invalid_envelope", "semantic_result": "unknown"}
    return {"semantic_result": "success", "response_kind": "object"}


_TERMS_ONLY_DEPTHS = ("flash", "fast")


def _validate_search(fields: NativeOptions) -> None:
    if "depth" in fields and fields["depth"] not in (*_TERMS_ONLY_DEPTHS, "standard", "deep"):
        raise OptionError("Invalid Linkup search depth")


def bind_search(
    inputs: SearchInputs, options: PreparedOptions | None, policy: OperationPolicy | None
) -> BoundSearch | None:
    if options is None:
        raise OptionError("Missing Linkup search options")
    if options.values["depth"] in _TERMS_ONLY_DEPTHS:
        return require_terms(inputs, options, policy)
    return prefer_question(inputs, options, policy)


class LinkupSearch(LinkupClient):
    search_policy = OperationPolicy(
        required_defaults=("depth",),
        validate=_validate_search,
        protected=(("q",), ("query",), ("queries",), ("outputType",), *OUT_OF_BAND_ACTIONS),
    )

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        payload = await self._http.request_json(
            "POST",
            endpoint(self._api_url, "/v1/search"),
            stage="search",
            response_diagnostics=_search_response_diagnostics,
            headers=self._headers,
            json_body=compose_parameters(
                {"q": query, "outputType": "searchResults"}, options.values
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
                hits.append(
                    KeywordSearchHit(
                        url=non_empty_string(result.get("url"), self.name, "search", "result.url"),
                        title=non_empty_string(
                            result.get("name"), self.name, "search", "result.name"
                        ),
                        snippet=non_empty_string(
                            result.get("content"), self.name, "search", "result.content"
                        ),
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
