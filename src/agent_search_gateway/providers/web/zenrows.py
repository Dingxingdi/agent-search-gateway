"""ZenRows native Search Extract and Markdown Fetch adapter."""

import logging
from collections.abc import Mapping
from urllib.parse import urlencode

from ...errors import ExecutionFailure
from ...observability import SecretValue, log_event
from ...providers.contracts import KeywordSearchHit, URLFetchCandidate
from ...url_normalization import NormalizedURL
from ..diagnostics import CandidateCounts, safe_diagnostic_fields
from ..response import ResponseContext
from .common import (
    HttpRequester,
    candidate_rejection_reason,
    configured_string,
    endpoint,
    failure,
    non_empty_string,
    optional_string,
    require_list,
    require_object,
    require_string,
)

_LOGGER = logging.getLogger(__name__)


def _search_results(payload: object, provider: str) -> list[object]:
    root = require_object(payload, provider, "search", "response")
    # The documented problem+json envelope identifies failures with a string code.
    code = root.get("code")
    if isinstance(code, str) and code.strip():
        status = root.get("status")
        raise failure(
            provider,
            "search",
            "provider reported failure",
            diagnostics=safe_diagnostic_fields(
                {
                    "category": "provider_response",
                    "semantic_result": "error",
                    "response_kind": "object",
                    "upstream_code": code,
                    "upstream_status": status if type(status) is int else None,
                }
            ),
        )
    parsed = require_object(root.get("parsed"), provider, "search", "parsed")
    return require_list(parsed.get("organic_results"), provider, "search", "parsed.organic_results")


class ZenRowsAdapter:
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

    async def search(self, query: str) -> list[KeywordSearchHit]:
        google_url = f"https://www.google.com/search?{urlencode({'q': query})}"
        payload = await self._http.request_json(
            "GET",
            self._request_url(google_url, extract="auto"),
            stage="search",
            response_diagnostics=self._search_response_diagnostics,
            preview_bodies=False,
        )
        results = _search_results(payload, self.name)
        counts = CandidateCounts(len(results))
        hits: list[KeywordSearchHit] = []
        for item in results:
            try:
                result = require_object(item, self.name, "search", "result")
                url = non_empty_string(result.get("url"), self.name, "search", "result.url")
                was_relative_goto = url.startswith("/goto?")
                if was_relative_goto:
                    url = f"https://www.google.com{url}"
                title = optional_string(result.get("title"), self.name, "search", "result.title")
                snippet = optional_string(
                    result.get("snippet"), self.name, "search", "result.snippet"
                )
                hits.append(KeywordSearchHit(url=url, title=title, snippet=snippet))
            except ExecutionFailure:
                counts.reject(candidate_rejection_reason(item, "url"))
                continue
            counts.accept(rewritten=was_relative_goto)
        log_event(
            _LOGGER,
            logging.DEBUG,
            "provider_candidates_summary",
            provider=self.name,
            stage="search",
            phase="adapter",
            exc_info=False,
            **counts.as_fields(),
        )
        return hits

    async def fetch(self, url: NormalizedURL) -> URLFetchCandidate:
        markdown = await self._http.request_text(
            "GET",
            self._request_url(str(url), response_type="markdown"),
            stage="fetch",
        )
        text = require_string(markdown, self.name, "fetch", "page body")
        if not text.strip():
            raise failure(
                self.name,
                "fetch",
                "page body is empty",
                diagnostics={"semantic_result": "empty", "response_kind": "text"},
            )
        return URLFetchCandidate(text, text)

    def _search_response_diagnostics(
        self, response: ResponseContext[object]
    ) -> Mapping[str, object]:
        try:
            payload = response.payload
        except ValueError:
            return {"category": "decode", "semantic_result": "unknown"}
        try:
            _search_results(payload, self.name)
        except ExecutionFailure as exc:
            return {
                "category": "invalid_envelope",
                "semantic_result": "unknown",
                **exc.diagnostics,
            }
        return {"semantic_result": "success", "response_kind": "object"}

    def _request_url(self, url: str, **options: str) -> str:
        params = urlencode(
            {
                "apikey": self._secret.reveal(),
                "url": url,
                "mode": "auto",
                **options,
            }
        )
        return f"{endpoint(self._api_url, '/v1/')}?{params}"
