"""Context.dev web search and Markdown scraping adapter."""

import logging
from collections.abc import Mapping

from ...observability import SecretValue
from ...provider_options import (
    OperationPolicy,
    PreparedOptions,
    compose_parameters,
    prepare_options,
)
from ...url_normalization import NormalizedURL
from ..contracts import KeywordSearchHit, URLFetchCandidate
from ..diagnostics import best_effort_diagnostics
from ..response import ResponseContext
from .common import (
    OUT_OF_BAND_ACTIONS,
    JsonRequester,
    endpoint,
    failure,
    fetch_response_diagnostics,
    keyword_hits_from_results,
    non_empty_string,
    normalized_match,
    parse_fetch_with_diagnostics,
    parser_diagnostics,
    require_list,
    require_object,
    selected_error_fields,
)


def _error_fields(root: Mapping[str, object]) -> dict[str, object]:
    return {
        "category": "provider_response",
        "semantic_result": "error",
        **selected_error_fields({"code": root.get("error_code"), "message": root.get("message")}),
    }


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


class ContextDevAdapter:
    search_policy = OperationPolicy(
        defaults={"numResults": 10},
        protected=(("query",), ("queries",), *OUT_OF_BAND_ACTIONS),
    )
    fetch_policy = OperationPolicy(
        defaults={"sharedParams": {"mainContentOnly": True}},
        protected=(
            ("url",),
            ("urls",),
            ("formats", "markdown"),
            ("sharedParams", "actions"),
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

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._secret.reveal()}"}

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        if not 1 <= len(query) <= 500:
            raise failure(self.name, "search", "query must contain between 1 and 500 characters")
        payload = await self._http.request_json(
            "POST",
            endpoint(self._api_url, "/v1/web/search"),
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
        metadata = [
            {"url": item.get("url"), "title": item.get("title"), "snippet": item.get("description")}
            if isinstance(item, dict)
            else item
            for item in results
        ]
        return keyword_hits_from_results(metadata, self.name, logger=logging.getLogger(__name__))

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
            endpoint(self._api_url, "/v1/web/scrape"),
            stage="fetch",
            response_diagnostics=diagnostics,
            headers=self._headers,
            json_body=compose_parameters(
                {"url": str(url), "formats": {"markdown": True}}, options.values
            ),
            private_options=options.private,
        )
        with parser_diagnostics(private_options=options.private):
            return parse_fetch_with_diagnostics(payload, parse)

    def _parse_fetch(self, payload: object, url: NormalizedURL) -> URLFetchCandidate:
        root = require_object(payload, self.name, "fetch", "response")
        if root.get("error_code") is not None:
            raise failure(
                self.name,
                "fetch",
                "provider reported failure",
                diagnostics=best_effort_diagnostics(lambda: _error_fields(root)),
            )
        if not normalized_match(
            root.get("url"), url, self.name, "fetch", equivalent_root_paths=True
        ):
            raise failure(self.name, "fetch", "matching scrape URL was not returned")
        markdown = require_object(root.get("markdown"), self.name, "fetch", "markdown")
        success = markdown.get("success")
        if success is False:
            raise failure(
                self.name,
                "fetch",
                "provider reported unsuccessful Markdown scrape",
                diagnostics=best_effort_diagnostics(lambda: _error_fields(markdown)),
            )
        if success is not True:
            raise failure(self.name, "fetch", "markdown.success must be true")
        data = non_empty_string(markdown.get("data"), self.name, "fetch", "markdown.data")
        return URLFetchCandidate(raw_content=data, content=data)
