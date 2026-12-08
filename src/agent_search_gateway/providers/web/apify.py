"""Native Apify Web Search and Web Fetch adapter."""

import logging
from collections.abc import Mapping
from functools import partial

from ...errors import ConfigFailure, ErrorCode, InputFailure
from ...observability import SecretValue
from ...url_normalization import NormalizedURL, normalize_url
from ..contracts import KeywordSearchHit, URLFetchCandidate
from .common import (
    JsonRequester,
    failure,
    fetch_response_diagnostics,
    json_search_response_diagnostics,
    keyword_hits_from_results,
    non_empty_string,
    normalized_match,
    parse_fetch_with_diagnostics,
    require_list,
    require_object,
)


class ApifyAdapter:
    @staticmethod
    def validate_config(options: Mapping[str, object], has_api_key: bool) -> None:
        for field in ("search_api_url", "fetch_api_url"):
            value = options.get(field)
            if not isinstance(value, str):
                raise ConfigFailure(ErrorCode.CONFIG_ERROR, f"{field} requires an HTTP(S) URL")
            try:
                normalize_url(value)
            except InputFailure:
                raise ConfigFailure(
                    ErrorCode.CONFIG_ERROR, f"{field} requires an HTTP(S) URL"
                ) from None

    def __init__(
        self,
        *,
        name: str,
        search_api_url: str,
        fetch_api_url: str,
        secret: SecretValue,
        http_executor: JsonRequester,
    ) -> None:
        self.name = name
        self._search_api_url = search_api_url
        self._fetch_api_url = fetch_api_url
        self._secret = secret
        self._http = http_executor

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._secret.reveal()}"}

    async def search(self, query: str) -> list[KeywordSearchHit]:
        payload = await self._http.request_json(
            "POST",
            self._search_api_url,
            stage="search",
            headers=self._headers,
            json_body={"query": query},
            response_diagnostics=partial(json_search_response_diagnostics, results_key="results"),
        )
        root = require_object(payload, self.name, "search", "response")
        if root.get("error") is not None:
            raise failure(self.name, "search", "provider reported failure")
        results = require_list(root.get("results"), self.name, "search", "results")
        return keyword_hits_from_results(results, self.name, logger=logging.getLogger(__name__))

    async def fetch(self, url: NormalizedURL) -> URLFetchCandidate:
        def parse(payload: object) -> URLFetchCandidate:
            root = require_object(payload, self.name, "fetch", "response")
            if root.get("error") is not None:
                raise failure(
                    self.name,
                    "fetch",
                    "provider reported failure",
                    diagnostics={"category": "provider_response"},
                )
            if not normalized_match(
                root.get("url"), url, self.name, "fetch", equivalent_root_paths=True
            ):
                raise failure(self.name, "fetch", "matching fetch URL was not returned")
            fetch = require_object(root.get("fetch"), self.name, "fetch", "fetch")
            status = fetch.get("httpStatusCode")
            if type(status) is not int:
                raise failure(self.name, "fetch", "fetch.httpStatusCode must be an integer")
            if not 200 <= status < 300:
                raise failure(
                    self.name,
                    "fetch",
                    "target returned an unsuccessful status",
                    diagnostics={"category": "provider_response", "upstream_status": status},
                )
            markdown = non_empty_string(root.get("markdown"), self.name, "fetch", "markdown")
            return URLFetchCandidate(raw_content=markdown, content=markdown)

        payload = await self._http.request_json(
            "POST",
            self._fetch_api_url,
            stage="fetch",
            headers=self._headers,
            json_body={"url": str(url), "formats": ["markdown"]},
            response_diagnostics=partial(fetch_response_diagnostics, parse=parse),
        )
        return parse_fetch_with_diagnostics(payload, parse)
