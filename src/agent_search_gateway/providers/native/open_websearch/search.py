"""OpenWebSearch search endpoint."""

import logging
from collections.abc import Mapping

from ....contracts.options import (
    NativeOptions,
    OperationPolicy,
    OptionError,
    PreparedOptions,
    compose_parameters,
    prepare_options,
)
from ....contracts.results import KeywordSearchHit
from ....errors import ExecutionFailure, InputFailure
from ....observability import log_event
from ....observability.diagnostics import CandidateCounts, safe_diagnostic_fields
from ....url_normalization import normalize_url
from ...response import ResponseContext
from ..web_common import (
    OUT_OF_BAND_ACTIONS,
    candidate_rejection_reason,
    endpoint,
    failure,
    non_empty_string,
    optional_string,
    require_object,
    require_string,
)
from .common import OpenWebSearchClient, _error_diagnostics


def _search_response_diagnostics(response: ResponseContext[object]) -> Mapping[str, object]:
    try:
        payload = response.payload
    except ValueError:
        return {"category": "decode", "semantic_result": "unknown"}
    if isinstance(payload, dict) and payload.get("status") == "error":
        return _error_diagnostics(payload)
    if not isinstance(payload, dict) or payload.get("status") != "ok":
        return {"category": "invalid_envelope", "semantic_result": "unknown"}
    data = payload.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        return {"category": "invalid_envelope", "semantic_result": "unknown"}
    fields: dict[str, object] = {
        "category": "provider_response",
        "response_kind": "object",
        "semantic_result": "success",
    }
    failures = data.get("partialFailures")
    if isinstance(failures, list) and failures:
        fields["upstream_code"] = "partial_engine_failures"
        fields["upstream_message"] = f"partial_engine_failures count={len(failures)}"
    return safe_diagnostic_fields(fields)


def _validate_search(fields: NativeOptions) -> None:
    if "engines" not in fields:
        return
    engines = fields["engines"]
    if (
        not isinstance(engines, list)
        or not engines
        or any(not isinstance(item, str) or not item.strip() for item in engines)
    ):
        raise OptionError("engines must be a non-empty list of non-blank strings")


class OpenWebSearch(OpenWebSearchClient):
    search_policy = OperationPolicy(
        protected=(("query",), ("queries",), *OUT_OF_BAND_ACTIONS),
        validate=_validate_search,
        removed_config_keys={"engines": "engines"},
    )

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        payload = await self._http.request_json(
            "POST",
            endpoint(self._api_url, "/search"),
            stage="search",
            json_body=compose_parameters({"query": query}, options.values),
            private_options=options.private,
            response_inspector=lambda response: self._inspect_response(response, "search"),
            response_diagnostics=_search_response_diagnostics,
        )
        data = self._response_data(payload, "search", private=options.private)
        results = data.get("results")
        if not isinstance(results, list):
            raise failure(
                self.name,
                "search",
                "data.results must be an array",
                diagnostics={"category": "invalid_envelope", "semantic_result": "unknown"},
            )
        hits: list[KeywordSearchHit] = []
        counts = CandidateCounts(len(results))
        for item in results:
            try:
                record = require_object(item, self.name, "search", "result")
                url = non_empty_string(record.get("url"), self.name, "search", "result.url")
                normalize_url(url)
                hits.append(
                    KeywordSearchHit(
                        url,
                        require_string(record.get("title"), self.name, "search", "result.title"),
                        optional_string(
                            record.get("description"), self.name, "search", "result.description"
                        ),
                    )
                )
            except (ExecutionFailure, InputFailure):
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
