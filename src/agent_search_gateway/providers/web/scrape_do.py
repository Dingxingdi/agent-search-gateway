"""Scrape.do Google Search plugin and Markdown scrape adapter."""

import logging
from functools import partial
from urllib.parse import urlencode

from ...observability import SecretValue
from ...provider_options import (
    OperationPolicy,
    PreparedOptions,
    compose_parameters,
    prepare_options,
    validate_query_scalars,
)
from ...providers.contracts import KeywordSearchHit, URLFetchCandidate
from ...url_normalization import NormalizedURL
from .common import (
    PROXY_CONTROLS,
    HttpRequester,
    configured_string,
    endpoint,
    failure,
    json_search_response_diagnostics,
    organic_search_hits,
    parser_diagnostics,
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
        validate=validate_query_scalars,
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
        self._api_url = configured_string(api_url, "api_url").rstrip("/")
        self._secret = secret
        self._http = http_executor

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        parameters = compose_parameters(
            {"token": self._secret.reveal(), "q": query}, options.values
        )
        url = endpoint(self._api_url, "/plugin/google/search")
        payload = await self._http.request_json(
            "GET",
            f"{url}?{urlencode(parameters)}",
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
        parameters = compose_parameters(
            {"token": self._secret.reveal(), "url": str(url), "output": "markdown"},
            options.values,
        )
        text = await self._http.request_text(
            "GET",
            f"{self._api_url}?{urlencode(parameters)}",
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
