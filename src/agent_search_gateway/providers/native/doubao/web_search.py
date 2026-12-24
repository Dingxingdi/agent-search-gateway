"""Doubao web search endpoint."""

import logging
from collections.abc import Mapping

from ....contracts.options import (
    OperationPolicy,
    PreparedOptions,
    compose_parameters,
    prepare_options,
)
from ....contracts.results import KeywordSearchHit
from ....errors import ExecutionFailure, InputFailure
from ....observability import log_event
from ....observability.diagnostics import CandidateCounts
from ....url_normalization import normalize_url
from ...http import ProviderResponseFailure
from ...response import ResponseContext
from ..web_common import (
    OUT_OF_BAND_ACTIONS,
    endpoint,
    failure,
    non_empty_string,
    optional_string,
    parser_diagnostics,
    require_list,
    require_object,
)
from .common import DoubaoClient, _error_diagnostics, _metadata_error

_SEARCH_RETRYABLE_CODES = frozenset({"700429", "10500"})


def _search_response_diagnostics(response: ResponseContext[object]) -> Mapping[str, object]:
    try:
        payload = response.payload
    except ValueError:
        return {"category": "decode", "semantic_result": "unknown"}
    error = _metadata_error(payload)
    if error is not None:
        return _error_diagnostics(error)
    if isinstance(payload, dict):
        metadata_valid = "ResponseMetadata" not in payload or isinstance(
            payload["ResponseMetadata"], dict
        )
        result = payload.get("Result")
        if (
            metadata_valid
            and isinstance(result, dict)
            and isinstance(result.get("WebResults"), list)
        ):
            return {"semantic_result": "success", "response_kind": "object"}
    return {"category": "invalid_envelope", "semantic_result": "unknown", "response_kind": "object"}


def _rejection_reason(item: object) -> str:
    if isinstance(item, dict):
        url = item.get("Url")
        if url is None or (isinstance(url, str) and not url.strip()):
            return "missing_url"
    return "invalid_record"


class DoubaoWebSearch(DoubaoClient):
    search_policy = OperationPolicy(
        protected=(
            ("Query",),
            ("Queries",),
            ("query",),
            ("queries",),
            ("SearchType",),
            ("search_type",),
            *OUT_OF_BAND_ACTIONS,
        )
    )

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        payload = await self._http.request_json(
            "POST",
            endpoint(self._api_url, "/web_search"),
            stage="search",
            headers=self._headers,
            json_body=compose_parameters({"Query": query, "SearchType": "web"}, options.values),
            private_options=options.private,
            response_inspector=self._inspect_search_response,
            response_diagnostics=_search_response_diagnostics,
        )
        with parser_diagnostics(private_options=options.private):
            return self._parse_search(payload)

    def _parse_search(self, payload: object) -> list[KeywordSearchHit]:
        root = require_object(payload, self.name, "search", "response")
        if "ResponseMetadata" in root:
            require_object(root["ResponseMetadata"], self.name, "search", "ResponseMetadata")
        error = _metadata_error(root)
        if error is not None:
            raise failure(
                self.name,
                "search",
                "provider reported failure",
                diagnostics=_error_diagnostics(error),
            )
        result = require_object(root.get("Result"), self.name, "search", "Result")
        results = require_list(result.get("WebResults"), self.name, "search", "WebResults")
        hits: list[KeywordSearchHit] = []
        counts = CandidateCounts(len(results))
        for item in results:
            try:
                record = require_object(item, self.name, "search", "result")
                url = non_empty_string(record.get("Url"), self.name, "search", "Url")
                normalize_url(url)
                summary = optional_string(record.get("Summary"), self.name, "search", "Summary")
                snippet = (
                    summary
                    if summary.strip()
                    else optional_string(record.get("Snippet"), self.name, "search", "Snippet")
                )
                hits.append(
                    KeywordSearchHit(
                        url,
                        optional_string(record.get("Title"), self.name, "search", "Title"),
                        snippet,
                    )
                )
            except (ExecutionFailure, InputFailure):
                counts.reject(_rejection_reason(item))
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

    def _inspect_search_response(
        self, response: ResponseContext[object]
    ) -> ProviderResponseFailure | None:
        return self._inspect_response(response, "search", _SEARCH_RETRYABLE_CODES)
