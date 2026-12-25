"""Shared transport for synchronous Google search and plain-text scrape proxies."""

import logging
from abc import ABC, abstractmethod
from functools import partial

from ...contracts.options import PreparedOptions, compose_parameters, validate_encoded_query
from ...contracts.results import KeywordSearchHit, URLFetchCandidate
from ...observability import SecretValue
from .web_common import (
    HttpRequester,
    configured_string,
    endpoint,
    failure,
    json_search_response_diagnostics,
    organic_search_hits,
    parser_diagnostics,
    query_url,
)


class ProxyClient(ABC):
    def __init__(
        self,
        *,
        name: str,
        api_url: str,
        secret: SecretValue,
        http_executor: HttpRequester,
    ) -> None:
        self.name = name
        self._api_url = configured_string(api_url, "api_url")
        self._secret = secret
        self._http = http_executor

    @abstractmethod
    def _target(self, operation: str, target: str) -> tuple[str, dict[str, str]]:
        """Return the provider path and fixed query fields for this operation."""

    def _request_url(self, operation: str, target: str, options: PreparedOptions) -> str:
        path, core = self._target(operation, target)
        return query_url(endpoint(self._api_url, path), compose_parameters(core, options.values))

    def validate_query(self, operation: str, target: str, options: PreparedOptions) -> None:
        validate_encoded_query(self._request_url(operation, target, options))

    async def _organic_results(
        self, query: str, options: PreparedOptions, logger: logging.Logger
    ) -> list[KeywordSearchHit]:
        payload = await self._http.request_json(
            "GET",
            self._request_url("search", query, options),
            stage="search",
            private_options=options.private,
            response_diagnostics=partial(
                json_search_response_diagnostics, results_key="organic_results"
            ),
        )
        with parser_diagnostics(private_options=options.private):
            return organic_search_hits(payload, self.name, logger=logger)

    async def _page_text(self, url: str, options: PreparedOptions) -> URLFetchCandidate:
        text = await self._http.request_text(
            "GET",
            self._request_url("fetch", url, options),
            stage="fetch",
            private_options=options.private,
        )
        if not text.strip():
            raise failure(
                self.name,
                "fetch",
                "page body is empty",
                diagnostics={"semantic_result": "empty", "response_kind": "text"},
            )
        return URLFetchCandidate(text, text)
