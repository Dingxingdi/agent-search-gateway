"""Native Apify Web Search and Web Fetch adapter."""

import logging
from collections.abc import Mapping
from functools import partial

from ...errors import ConfigFailure, ErrorCode, InputFailure
from ...observability import SecretValue
from ...url_normalization import normalize_url
from ..contracts import KeywordSearchHit
from .common import (
    JsonRequester,
    failure,
    json_search_response_diagnostics,
    keyword_hits_from_results,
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
