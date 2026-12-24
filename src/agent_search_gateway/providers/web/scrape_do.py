"""Scrape.do Google Search plugin and Markdown scrape adapter."""

import logging
from functools import partial

from ...contracts.options import (
    OperationPolicy,
    PreparedOptions,
    compose_parameters,
    prepare_options,
    validate_encoded_query,
)
from ...contracts.results import KeywordSearchHit, URLFetchCandidate
from ...observability import SecretValue
from ...url_normalization import NormalizedURL
from ..native.web_common import (
    PROXY_CONTROLS,
    HttpRequester,
    configured_string,
    endpoint,
    failure,
    json_search_response_diagnostics,
    organic_search_hits,
    parser_diagnostics,
    query_url,
)


class ScrapeDoAdapter:
    search_policy = OperationPolicy(
        protected=(
            ("token",),
            ("playWithBrowser",),
            ("play_with_browser",),
            ("returnJSON",),
            ("returnJson",),
            ("setCookies",),
            *PROXY_CONTROLS,
        ),
        query_paths=((),),
    )
    fetch_policy = search_policy

    def __init__(
        self,
        *,
        name: str,
        api_url: str,
        secret: SecretValue,
        http_executor: HttpRequester,
    ) -> None:
        self.name = name
        self._api_url = endpoint(configured_string(api_url, "api_url"), "")
        self._secret = secret
        self._http = http_executor

    def _request_url(self, operation: str, target: str, options: PreparedOptions) -> str:
        if operation == "search":
            url = endpoint(self._api_url, "/plugin/google/search")
            core = {"token": self._secret.reveal(), "q": target}
        else:
            url = self._api_url
            core = {"token": self._secret.reveal(), "url": target, "output": "markdown"}
        return query_url(url, compose_parameters(core, options.values))

    def validate_query(self, operation: str, target: str, options: PreparedOptions) -> None:
        validate_encoded_query(self._request_url(operation, target, options))

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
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
            return organic_search_hits(payload, self.name, logger=logging.getLogger(__name__))

    async def fetch(
        self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate:
        options = effective_options or prepare_options(self.fetch_policy, {}, {})
        text = await self._http.request_text(
            "GET",
            self._request_url("fetch", str(url), options),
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
