"""Valyu web search and synchronous Contents adapter."""

import logging
from collections.abc import Mapping

from ...errors import ExecutionFailure
from ...observability import SecretValue, log_event
from ...provider_options import (
    OperationPolicy,
    PreparedOptions,
    compose_parameters,
    prepare_options,
)
from ...url_normalization import NormalizedURL
from ..contracts import KeywordSearchHit, URLFetchCandidate
from ..diagnostics import CandidateCounts, best_effort_diagnostics, safe_diagnostic_fields
from ..response import ResponseContext
from .common import (
    OUT_OF_BAND_ACTIONS,
    JsonRequester,
    candidate_rejection_reason,
    endpoint,
    failure,
    fetch_response_diagnostics,
    non_empty_string,
    normalized_match,
    optional_string,
    parse_fetch_with_diagnostics,
    parser_diagnostics,
    require_list,
    require_object,
    selected_error_fields,
)


def _business_failure_diagnostics(root: Mapping[str, object]) -> dict[str, object]:
    return {
        "category": "provider_response",
        "semantic_result": "error",
        **selected_error_fields({"message": root.get("error")}),
    }


def _search_response_diagnostics(response: ResponseContext[object]) -> Mapping[str, object]:
    if not response.is_success:
        return {"category": "http_status", "semantic_result": "error"}
    try:
        root = response.payload
    except ValueError:
        return {"category": "decode", "semantic_result": "unknown"}
    if isinstance(root, dict):
        if root.get("success") is False:
            return _business_failure_diagnostics(root)
        if root.get("success") is True and isinstance(root.get("results"), list):
            return {"response_kind": "object", "semantic_result": "success"}
    return {"category": "invalid_envelope", "semantic_result": "unknown"}


class ValyuAdapter:
    search_policy = OperationPolicy(
        defaults={"max_num_results": 10, "response_length": 1000},
        protected=(
            ("query",),
            ("queries",),
            ("search_type",),
            ("included_sources",),
            ("excluded_sources",),
            ("sources",),
            *OUT_OF_BAND_ACTIONS,
        ),
    )
    fetch_policy = OperationPolicy(
        defaults={"extract_effort": "normal", "response_length": "short"},
        protected=(
            ("urls",),
            ("url",),
            ("async",),
            ("summary",),
            ("screenshot",),
            *OUT_OF_BAND_ACTIONS,
        ),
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

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        payload = await self._http.request_json(
            "POST",
            endpoint(self._api_url, "/v1/search"),
            stage="search",
            response_diagnostics=_search_response_diagnostics,
            headers={"X-API-Key": self._secret.reveal()},
            json_body=compose_parameters({"query": query, "search_type": "web"}, options.values),
            private_options=options.private,
        )
        with parser_diagnostics(private_options=options.private):
            return self._parse_search(payload)

    def _parse_search(self, payload: object) -> list[KeywordSearchHit]:
        root = require_object(payload, self.name, "search", "response")
        if root.get("success") is False:
            raise failure(
                self.name,
                "search",
                "provider reported unsuccessful search",
                diagnostics=best_effort_diagnostics(lambda: _business_failure_diagnostics(root)),
            )
        if root.get("success") is not True:
            raise failure(self.name, "search", "success must be true")
        results = require_list(root.get("results"), self.name, "search", "results")
        counts = CandidateCounts(len(results))
        hits: list[KeywordSearchHit] = []
        for item in results:
            try:
                result = require_object(item, self.name, "search", "result")
                hits.append(
                    KeywordSearchHit(
                        url=non_empty_string(result.get("url"), self.name, "search", "result.url"),
                        title=optional_string(
                            result.get("title"), self.name, "search", "result.title"
                        ),
                        snippet=optional_string(
                            result.get("description"), self.name, "search", "result.description"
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

    async def fetch(
        self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate:
        options = effective_options or prepare_options(self.fetch_policy, {}, {})

        def parse(payload: object) -> URLFetchCandidate:
            return self._parse_fetch(payload, url)

        def diagnostics(response: ResponseContext[object]) -> Mapping[str, object]:
            if not response.is_success:
                return {"category": "http_status", "semantic_result": "error"}
            return fetch_response_diagnostics(response, parse)

        payload = await self._http.request_json(
            "POST",
            endpoint(self._api_url, "/v1/contents"),
            stage="fetch",
            response_diagnostics=diagnostics,
            headers={"X-API-Key": self._secret.reveal()},
            json_body=compose_parameters(
                {"urls": [str(url)], "summary": False, "screenshot": False, "async": False},
                options.values,
            ),
            private_options=options.private,
        )
        with parser_diagnostics(private_options=options.private):
            return parse_fetch_with_diagnostics(payload, parse)

    def _parse_fetch(self, payload: object, url: NormalizedURL) -> URLFetchCandidate:
        root = require_object(payload, self.name, "fetch", "response")
        if root.get("success") is False:
            raise failure(
                self.name,
                "fetch",
                "provider reported unsuccessful contents",
                diagnostics=best_effort_diagnostics(lambda: _business_failure_diagnostics(root)),
            )
        if root.get("success") is not True:
            raise failure(self.name, "fetch", "success must be true")
        results = require_list(root.get("results"), self.name, "fetch", "results")
        for item in results:
            try:
                result = require_object(item, self.name, "fetch", "result")
                matches = normalized_match(
                    result.get("url"), url, self.name, "fetch", equivalent_root_paths=True
                )
            except ExecutionFailure:
                continue
            if matches:
                break
        else:
            raise failure(self.name, "fetch", "matching contents URL was not returned")
        if result.get("status") in ("failed", "not_found"):
            raise failure(
                self.name,
                "fetch",
                "provider reported unsuccessful contents result",
                diagnostics=best_effort_diagnostics(
                    lambda: {
                        **_business_failure_diagnostics(result),
                        **safe_diagnostic_fields({"upstream_status": result["status"]}),
                    }
                ),
            )
        if result.get("status") != "success":
            raise failure(self.name, "fetch", "result.status must be success")
        if "final_url" in result and not normalized_match(
            result["final_url"], url, self.name, "fetch", equivalent_root_paths=True
        ):
            raise failure(self.name, "fetch", "final contents URL is incompatible")
        content = non_empty_string(result.get("content"), self.name, "fetch", "result.content")
        return URLFetchCandidate(raw_content=content, content=content)
