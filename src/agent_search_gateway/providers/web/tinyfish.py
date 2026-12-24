"""TinyFish search and fetch adapter using separate public endpoints."""

import logging
from collections.abc import Mapping
from dataclasses import replace

from ...contracts.inputs import BoundSearch, SearchInputs, distinct_goal, prefer_terms
from ...contracts.options import (
    OperationPolicy,
    OptionError,
    PreparedOptions,
    compose_parameters,
    prepare_options,
    validate_encoded_query,
)
from ...contracts.results import KeywordSearchHit, URLFetchCandidate
from ...observability import SecretValue
from ...observability.diagnostics import safe_diagnostic_fields
from ...url_normalization import NormalizedURL
from ..native.web_common import (
    OUT_OF_BAND_ACTIONS,
    JsonRequester,
    endpoint,
    failure,
    fetch_response_diagnostics,
    keyword_hits_from_results,
    non_empty_string,
    normalized_match,
    parse_fetch_with_diagnostics,
    parser_diagnostics,
    query_url,
    require_list,
    require_object,
    selected_error_fields,
)
from ..response import ResponseContext

_MAX_PURPOSE_CHARS = 2_000


def _search_response_diagnostics(response: ResponseContext[object]) -> Mapping[str, object]:
    try:
        payload = response.payload
    except ValueError:
        return {"category": "decode", "semantic_result": "unknown"}
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        return {"category": "invalid_envelope", "semantic_result": "unknown"}
    return {"semantic_result": "success", "response_kind": "object"}


class TinyFishAdapter:
    search_policy = OperationPolicy(
        protected=(
            ("query",),
            ("queries",),
            ("q",),
            ("format",),
            ("output",),
            *OUT_OF_BAND_ACTIONS,
        ),
        query_paths=((),),
    )

    fetch_policy = OperationPolicy(
        protected=(
            ("url",),
            ("urls",),
            ("format",),
            ("formats",),
            ("links",),
            ("image_links",),
            *OUT_OF_BAND_ACTIONS,
        ),
    )

    @staticmethod
    def bind_search(
        inputs: SearchInputs, options: PreparedOptions | None, policy: OperationPolicy | None
    ) -> BoundSearch | None:
        if options is None or policy is None:
            raise OptionError("Missing TinyFish search options")
        goal = distinct_goal(inputs)
        if (
            goal is not None
            and len(goal) <= _MAX_PURPOSE_CHARS
            and "purpose" not in options.values
            and "purpose" not in policy.endpoint_query_keys
        ):
            options = replace(options, goal=goal, private=True)
        return prefer_terms(inputs, options, policy)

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
        self._search_api_url = endpoint(search_api_url, "")
        self._fetch_api_url = fetch_api_url.rstrip("/")
        self._secret = secret
        self._http = http_executor

    @property
    def _headers(self) -> dict[str, str]:
        return {"X-API-Key": self._secret.reveal()}

    def _search_url(self, query: str, options: PreparedOptions) -> str:
        core = {"query": query}
        if options.goal is not None:
            core["purpose"] = options.goal
        return query_url(self._search_api_url, compose_parameters(core, options.values))

    def validate_query(self, operation: str, target: str, options: PreparedOptions) -> None:
        validate_encoded_query(self._search_url(target, options))

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        payload = await self._http.request_json(
            "GET",
            self._search_url(query, options),
            stage="search",
            private_options=options.private,
            response_diagnostics=_search_response_diagnostics,
            headers=self._headers,
        )
        with parser_diagnostics(private_options=options.private):
            root = require_object(payload, self.name, "search", "response")
            results = require_list(root.get("results"), self.name, "search", "results")
            return keyword_hits_from_results(results, self.name, logger=logging.getLogger(__name__))

    async def fetch(
        self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate:
        options = effective_options or prepare_options(self.fetch_policy, {}, {})
        payload = await self._http.request_json(
            "POST",
            self._fetch_api_url,
            stage="fetch",
            private_options=options.private,
            response_diagnostics=lambda response: self._fetch_response_diagnostics(response, url),
            headers=self._headers,
            json_body=compose_parameters(
                {
                    "urls": [str(url)],
                    "format": "markdown",
                    "links": False,
                    "image_links": False,
                },
                options.values,
            ),
        )
        with parser_diagnostics(private_options=options.private):
            return parse_fetch_with_diagnostics(
                payload, lambda value: self._parse_fetch(value, url)
            )

    def _fetch_response_diagnostics(
        self, response: ResponseContext[object], url: NormalizedURL
    ) -> Mapping[str, object]:
        return fetch_response_diagnostics(response, lambda value: self._parse_fetch(value, url))

    def _parse_fetch(self, payload: object, url: NormalizedURL) -> URLFetchCandidate:
        root = require_object(payload, self.name, "fetch", "response")
        results = require_list(root.get("results"), self.name, "fetch", "results")
        for item in results:
            result = require_object(item, self.name, "fetch", "result")
            if normalized_match(result.get("url"), url, self.name, "fetch"):
                text = non_empty_string(result.get("text"), self.name, "fetch", "result.text")
                return URLFetchCandidate(raw_content=text, content=text)

        errors_value = root.get("errors", [])
        errors = require_list(errors_value, self.name, "fetch", "errors")
        for item in errors:
            error = require_object(item, self.name, "fetch", "error")
            if normalized_match(error.get("url"), url, self.name, "fetch"):
                raise failure(
                    self.name,
                    "fetch",
                    "provider reported per-URL failure",
                    diagnostics=safe_diagnostic_fields(
                        {
                            "category": "provider_response",
                            "semantic_result": "error",
                            **selected_error_fields(error),
                            **selected_error_fields(error.get("error")),
                        }
                    ),
                )
        raise failure(self.name, "fetch", "matching fetch result was not returned")
