"""Nimble web search and Markdown extraction adapter."""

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
from ..diagnostics import CandidateCounts, best_effort_diagnostics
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
)


def _search_response_diagnostics(response: ResponseContext[object]) -> Mapping[str, object]:
    if not response.is_success:
        return {"category": "http_status", "semantic_result": "error"}
    try:
        root = response.payload
    except ValueError:
        return {"category": "decode", "semantic_result": "unknown"}
    if isinstance(root, dict) and isinstance(root.get("results"), list):
        return {"response_kind": "object", "semantic_result": "success"}
    return {"category": "invalid_envelope", "semantic_result": "unknown"}


class NimbleAdapter:
    search_policy = OperationPolicy(
        defaults={"max_results": 10, "search_depth": "lite"},
        protected=(
            ("query",),
            ("queries",),
            ("full_content",),
            ("include_answer",),
            *OUT_OF_BAND_ACTIONS,
        ),
    )
    fetch_policy = OperationPolicy(
        protected=(("url",), ("urls",), ("formats",), ("browser_actions",), *OUT_OF_BAND_ACTIONS)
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

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._secret.reveal()}"}

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        payload = await self._http.request_json(
            "POST",
            endpoint(self._api_url, "/v2/search"),
            stage="search",
            response_diagnostics=_search_response_diagnostics,
            headers=self._headers,
            json_body=compose_parameters(
                {"query": query, "full_content": False, "include_answer": False}, options.values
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
            endpoint(self._api_url, "/v2/extract"),
            stage="fetch",
            response_diagnostics=diagnostics,
            headers=self._headers,
            json_body=compose_parameters(
                {"url": str(url), "formats": ["markdown"]}, options.values
            ),
            private_options=options.private,
        )
        with parser_diagnostics(private_options=options.private):
            return parse_fetch_with_diagnostics(payload, parse)

    def _parse_fetch(self, payload: object, url: NormalizedURL) -> URLFetchCandidate:
        root = require_object(payload, self.name, "fetch", "response")
        status = non_empty_string(root.get("status"), self.name, "fetch", "status")
        if status != "success":
            raise failure(
                self.name,
                "fetch",
                "provider reported unsuccessful extraction",
                diagnostics=best_effort_diagnostics(
                    lambda: {
                        "category": "provider_response",
                        "semantic_result": "error",
                        "upstream_status": status,
                        "upstream_code": root.get("status_code"),
                        "upstream_message": root.get("message"),
                    }
                ),
            )
        if not normalized_match(
            root.get("url"), url, self.name, "fetch", equivalent_root_paths=True
        ):
            raise failure(self.name, "fetch", "matching extraction URL was not returned")
        data = require_object(root.get("data"), self.name, "fetch", "data")
        markdown = non_empty_string(data.get("markdown"), self.name, "fetch", "data.markdown")
        return URLFetchCandidate(raw_content=markdown, content=markdown)
