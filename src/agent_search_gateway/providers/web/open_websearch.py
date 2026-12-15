"""open-webSearch daemon HTTP adapter."""

import logging
from collections.abc import Mapping

from ...errors import ExecutionFailure, InputFailure
from ...observability import log_event
from ...provider_options import (
    NativeOptions,
    OperationPolicy,
    OptionError,
    PreparedOptions,
    compose_parameters,
    prepare_options,
)
from ...url_normalization import NormalizedURL, normalize_url
from ..contracts import KeywordSearchHit, URLFetchCandidate
from ..diagnostics import CandidateCounts, safe_diagnostic_fields
from ..http import ProviderResponseFailure
from ..response import ResponseContext
from .common import (
    JsonRequester,
    candidate_rejection_reason,
    configured_string,
    endpoint,
    failure,
    fetch_response_diagnostics,
    non_empty_string,
    optional_string,
    parse_fetch_with_diagnostics,
    require_object,
    require_string,
)

_KNOWN_ERROR_CODES = frozenset(
    {"invalid_request", "engine_error", "browser_unavailable", "validation_failed", "fetch_failed"}
)


def _error_diagnostics(payload: dict[str, object], *, private: bool = False) -> dict[str, object]:
    error = payload.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    return safe_diagnostic_fields(
        {
            "category": "provider_response",
            "semantic_result": "error",
            "response_kind": "object",
            "upstream_code": code
            if isinstance(code, str) and code in _KNOWN_ERROR_CODES
            else "unknown",
        },
        private_options=private,
    )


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


_OUT_OF_BAND_ACTIONS = (
    ("webhook",),
    ("webhook_url",),
    ("webhookUrl",),
    ("callback",),
    ("callback_url",),
    ("callbackUrl",),
    ("actions",),
)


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
    fields.setdefault("limit", 50)


class OpenWebSearchAdapter:
    search_policy = OperationPolicy(
        protected=(("query",), ("queries",), *_OUT_OF_BAND_ACTIONS),
        validate=_validate_search,
        removed_config_keys={"engines": "engines"},
    )
    fetch_policy = OperationPolicy(protected=(("url",), ("urls",), *_OUT_OF_BAND_ACTIONS))

    def __init__(
        self,
        *,
        name: str,
        api_url: str = "http://127.0.0.1:3210",
        http_executor: JsonRequester,
    ) -> None:
        self.name = name
        self._api_url = configured_string(api_url, "api_url")
        self._http = http_executor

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

    async def fetch(
        self, target: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate:
        options = effective_options or prepare_options(self.fetch_policy, {}, {})

        def parse(value: object) -> URLFetchCandidate:
            return self._parse_fetch(value, private=options.private)

        payload = await self._http.request_json(
            "POST",
            endpoint(self._api_url, "/fetch-web"),
            stage="fetch",
            json_body=compose_parameters({"url": str(target)}, options.values),
            private_options=options.private,
            response_inspector=lambda response: self._inspect_response(response, "fetch"),
            response_diagnostics=lambda response: fetch_response_diagnostics(response, parse),
        )
        return parse_fetch_with_diagnostics(payload, parse)

    def _parse_fetch(self, payload: object, *, private: bool) -> URLFetchCandidate:
        data = self._response_data(payload, "fetch", private=private)
        content = data.get("content")
        if content is None or (isinstance(content, str) and not content.strip()):
            raise failure(
                self.name,
                "fetch",
                "data.content must be non-empty",
                diagnostics={"semantic_result": "empty"},
            )
        content = non_empty_string(content, self.name, "fetch", "data.content")
        return URLFetchCandidate(content, content)

    def _response_data(self, payload: object, stage: str, *, private: bool) -> dict[str, object]:
        invalid = {"category": "invalid_envelope", "semantic_result": "unknown"}
        if not isinstance(payload, dict):
            raise failure(self.name, stage, "response must be an object", diagnostics=invalid)
        if payload.get("status") == "error":
            raise failure(
                self.name,
                stage,
                "provider reported failure",
                diagnostics=_error_diagnostics(payload, private=private),
            )
        if payload.get("status") != "ok":
            raise failure(self.name, stage, "response status must be ok", diagnostics=invalid)
        data = payload.get("data")
        if not isinstance(data, dict):
            raise failure(self.name, stage, "data must be an object", diagnostics=invalid)
        return data

    def _inspect_response(
        self, response: ResponseContext[object], stage: str
    ) -> ProviderResponseFailure | None:
        if response.status_code != 200:
            return None
        try:
            payload = response.payload
        except ValueError:
            return None
        if not isinstance(payload, dict) or payload.get("status") != "error":
            return None
        return ProviderResponseFailure(
            self.name,
            stage,
            status_code=response.status_code,
            retryable=False,
            safe_reason="provider reported failure",
            diagnostics=_error_diagnostics(payload),
        )
