"""Brave web search adapter."""

import logging
from collections.abc import Mapping

from ...errors import ExecutionFailure
from ...observability import SecretValue, log_event
from ...provider_options import (
    OperationPolicy,
    PreparedOptions,
    compose_parameters,
    prepare_options,
    validate_encoded_query,
)
from ...providers.contracts import KeywordSearchHit
from ..diagnostics import CandidateCounts
from ..response import ResponseContext
from .common import (
    OUT_OF_BAND_ACTIONS,
    JsonRequester,
    candidate_rejection_reason,
    endpoint,
    non_empty_string,
    optional_string,
    parser_diagnostics,
    query_url,
    require_list,
    require_object,
)


def _search_response_diagnostics(response: ResponseContext[object]) -> Mapping[str, object]:
    try:
        payload = response.payload
    except ValueError:
        return {"category": "decode", "semantic_result": "unknown"}
    if not isinstance(payload, dict):
        return {"category": "invalid_envelope", "semantic_result": "unknown"}
    web = payload.get("web")
    if web is None:
        return {"category": "unknown", "semantic_result": "unknown", "response_kind": "object"}
    if not isinstance(web, dict) or (
        web.get("results") is not None and not isinstance(web["results"], list)
    ):
        return {
            "category": "invalid_envelope",
            "semantic_result": "unknown",
            "response_kind": "object",
        }
    return {"semantic_result": "success", "response_kind": "object"}


class BraveAdapter:
    search_policy = OperationPolicy(
        defaults={"count": 10},
        protected=(
            ("q",),
            ("query",),
            ("queries",),
            ("result_filter",),
            ("format",),
            ("output",),
            *OUT_OF_BAND_ACTIONS,
        ),
        query_paths=((),),
    )

    def __init__(
        self,
        *,
        name: str,
        api_url: str,
        secret: SecretValue,
        http_executor: JsonRequester,
    ) -> None:
        self.name = name
        self._api_url = api_url
        self._secret = secret
        self._http = http_executor

    def _search_url(self, query: str, options: PreparedOptions) -> str:
        base = endpoint(self._api_url, "/res/v1/web/search")
        parameters = compose_parameters({"q": query}, options.values)
        return query_url(base, parameters)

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
            headers={"X-Subscription-Token": self._secret.reveal()},
        )
        with parser_diagnostics(private_options=options.private):
            return self._parse_search(payload)

    def _parse_search(self, payload: object) -> list[KeywordSearchHit]:
        root = require_object(payload, self.name, "search", "response")
        web_value = root.get("web")
        results: list[object] = []
        if web_value is not None:
            web = require_object(web_value, self.name, "search", "web")
            results_value = web.get("results")
            if results_value is not None:
                results = require_list(results_value, self.name, "search", "web.results")
        counts = CandidateCounts(len(results))
        hits: list[KeywordSearchHit] = []
        for item in results:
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
