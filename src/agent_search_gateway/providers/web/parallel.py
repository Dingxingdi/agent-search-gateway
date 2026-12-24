"""Parallel Search and Extract adapter."""

import logging
from collections.abc import Mapping
from dataclasses import replace

from ...contracts.inputs import BoundSearch, SearchInputs, distinct_goal, require_terms
from ...contracts.options import (
    NativeOptions,
    OperationPolicy,
    OptionError,
    PreparedOptions,
    compose_parameters,
    prepare_options,
)
from ...contracts.results import KeywordSearchHit, URLFetchCandidate
from ...errors import ExecutionFailure
from ...observability import SecretValue, log_event
from ...observability.diagnostics import CandidateCounts, safe_diagnostic_fields
from ...url_normalization import NormalizedURL
from ..native.web_common import (
    OUT_OF_BAND_ACTIONS,
    JsonRequester,
    candidate_rejection_reason,
    endpoint,
    failure,
    fetch_response_diagnostics,
    non_empty_string,
    normalized_match,
    optional_string,
    parse_fetch_with_diagnostics,
    parser_diagnostics,
    require_list,
    require_object,
    require_string,
    selected_error_fields,
)
from ..response import ResponseContext


def _search_response_diagnostics(response: ResponseContext[object]) -> Mapping[str, object]:
    try:
        payload = response.payload
    except ValueError:
        return {"category": "decode", "semantic_result": "unknown"}
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        return {"category": "invalid_envelope", "semantic_result": "unknown"}
    return {"semantic_result": "success", "response_kind": "object"}


_VALID_MODES = frozenset({"turbo", "fast", "basic", "advanced"})
_FETCH_POLICY_KEYS = frozenset({"max_age_seconds", "timeout_seconds", "disable_cache_fallback"})
_MIN_MAX_AGE_SECONDS = 600
_MAX_OBJECTIVE_CHARS = 5000


def _validate_search(fields: NativeOptions) -> None:
    if "mode" in fields:
        mode = fields["mode"]
        if not isinstance(mode, str) or mode not in _VALID_MODES:
            raise OptionError("mode must be turbo, fast, basic or advanced")
    _validate_fetch_policy(fields)


def _validate_fetch_policy(fields: NativeOptions) -> None:
    settings = fields.get("advanced_settings", {})
    if not isinstance(settings, dict):
        raise OptionError("advanced_settings must be an object")
    if "fetch_policy" not in settings:
        return
    value = settings["fetch_policy"]
    if not isinstance(value, dict):
        raise OptionError("fetch_policy must be an object")
    if set(value) - _FETCH_POLICY_KEYS:
        raise OptionError("fetch_policy contains unsupported fields")

    if "max_age_seconds" in value:
        max_age_seconds = value["max_age_seconds"]
        if (
            isinstance(max_age_seconds, bool)
            or not isinstance(max_age_seconds, int)
            or max_age_seconds < _MIN_MAX_AGE_SECONDS
        ):
            raise OptionError("fetch_policy.max_age_seconds must be an integer >= 600")

    if "timeout_seconds" in value:
        timeout_seconds = value["timeout_seconds"]
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)):
            raise OptionError("fetch_policy.timeout_seconds must be numeric")

    if "disable_cache_fallback" in value and not isinstance(value["disable_cache_fallback"], bool):
        raise OptionError("fetch_policy.disable_cache_fallback must be boolean")


class ParallelAdapter:
    search_policy = OperationPolicy(
        protected=(
            ("search_queries",),
            ("search_query",),
            ("query",),
            ("queries",),
            *OUT_OF_BAND_ACTIONS,
        ),
        validate=_validate_search,
        removed_config_keys={
            "mode": "mode",
            "search_fetch_policy": "advanced_settings.fetch_policy",
        },
    )
    fetch_policy = OperationPolicy(
        protected=(
            ("urls",),
            ("url",),
            ("advanced_settings", "full_content"),
            *OUT_OF_BAND_ACTIONS,
        ),
        validate=_validate_fetch_policy,
        removed_config_keys={"extract_fetch_policy": "advanced_settings.fetch_policy"},
    )

    @staticmethod
    def bind_search(
        inputs: SearchInputs, options: PreparedOptions | None, policy: OperationPolicy | None
    ) -> BoundSearch | None:
        if options is None:
            raise OptionError("Missing Parallel search options")
        goal = distinct_goal(inputs)
        if (
            goal is not None
            and "objective" not in options.values
            and len(goal) <= _MAX_OBJECTIVE_CHARS
        ):
            options = replace(options, goal=goal, private=True)
        return require_terms(inputs, options, policy)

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
        return {"x-api-key": self._secret.reveal()}

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        core: NativeOptions = {"search_queries": [query]}
        if options.goal is not None:
            core["objective"] = options.goal
        payload = await self._http.request_json(
            "POST",
            endpoint(self._api_url, "/v1/search"),
            stage="search",
            response_diagnostics=_search_response_diagnostics,
            headers=self._headers,
            json_body=compose_parameters(core, options.values),
            private_options=options.private,
        )
        root = require_object(payload, self.name, "search", "response")
        results = require_list(root.get("results"), self.name, "search", "results")
        counts = CandidateCounts(len(results))
        hits: list[KeywordSearchHit] = []
        for item in results:
            try:
                result = require_object(item, self.name, "search", "result")
                url = non_empty_string(result.get("url"), self.name, "search", "result.url")
                title = optional_string(result.get("title"), self.name, "search", "result.title")
                excerpts = require_list(
                    result.get("excerpts"), self.name, "search", "result.excerpts"
                )
                snippet = "\n\n".join(
                    require_string(excerpt, self.name, "search", "result.excerpts[]")
                    for excerpt in excerpts
                )
                hits.append(KeywordSearchHit(url=url, title=title, snippet=snippet))
            except ExecutionFailure:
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
        self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate:
        options = effective_options or prepare_options(self.fetch_policy, {}, {})
        core = {"urls": [str(url)], "advanced_settings": {"full_content": True}}

        def parse(value: object) -> URLFetchCandidate:
            return self._parse_fetch(value, url, private=options.private)

        payload = await self._http.request_json(
            "POST",
            endpoint(self._api_url, "/v1/extract"),
            stage="fetch",
            response_diagnostics=lambda response: fetch_response_diagnostics(response, parse),
            headers=self._headers,
            json_body=compose_parameters(core, options.values),
            private_options=options.private,
        )
        with parser_diagnostics(private_options=options.private):
            return parse_fetch_with_diagnostics(payload, parse)

    def _parse_fetch(
        self, payload: object, url: NormalizedURL, *, private: bool
    ) -> URLFetchCandidate:
        root = require_object(payload, self.name, "fetch", "response")
        results = require_list(root.get("results"), self.name, "fetch", "results")
        errors = require_list(root.get("errors"), self.name, "fetch", "errors")
        for item in results:
            result = require_object(item, self.name, "fetch", "result")
            if normalized_match(result.get("url"), url, self.name, "fetch"):
                full_content = non_empty_string(
                    result.get("full_content"), self.name, "fetch", "result.full_content"
                )
                return URLFetchCandidate(
                    raw_content=full_content,
                    content=full_content,
                )
        for item in errors:
            provider_error = require_object(item, self.name, "fetch", "error")
            if normalized_match(provider_error.get("url"), url, self.name, "fetch"):
                diagnostics: dict[str, object] = {
                    "category": "provider_response",
                    "semantic_result": "error",
                }
                if not private:
                    diagnostics.update(selected_error_fields(provider_error))
                    diagnostics.update(selected_error_fields(provider_error.get("error")))
                raise failure(
                    self.name,
                    "fetch",
                    "provider reported extraction failure",
                    diagnostics=safe_diagnostic_fields(diagnostics),
                )
        raise failure(self.name, "fetch", "matching extraction result was not returned")
