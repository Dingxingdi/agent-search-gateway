"""Epochal Live Web Search and Fetch."""

import logging
from collections.abc import Mapping
from typing import Literal

from ...contracts.options import (
    NativeOptions,
    OperationPolicy,
    OptionError,
    PreparedOptions,
    compose_parameters,
    prepare_options,
)
from ...contracts.results import KeywordSearchHit, URLFetchCandidate
from ...observability import SecretValue
from ...url_normalization import NormalizedURL
from ..http import ResponseDiagnosticExtractor, require_https_endpoint
from ..native.web_common import (
    PROXY_CONTROLS,
    JsonRequester,
    endpoint,
    failure,
    fetch_response_diagnostics,
    json_search_response_diagnostics,
    keyword_hits_from_results,
    non_empty_string,
    parse_fetch_with_diagnostics,
    require_list,
    require_object,
)
from ..response import ResponseContext

_PROTECTED = (
    *PROXY_CONTROLS,
    ("question",),
    ("keywords",),
    ("target",),
    ("include_text",),
    ("stream",),
    ("response_mode",),
)


def _check_limit(fields: NativeOptions, name: str, maximum: int) -> None:
    if name in fields:
        value = fields[name]
        if type(value) is not int or not 1 <= value <= maximum:
            raise OptionError(f"{name} must be an integer between 1 and {maximum}")


def _validate_search(fields: NativeOptions) -> None:
    _check_limit(fields, "num_results", 20)
    _check_limit(fields, "max_snippet_characters", 10_000)


def _validate_fetch(fields: NativeOptions) -> None:
    _check_limit(fields, "max_characters", 1_000_000)


def _metadata_row(row: object) -> object:
    # An escaped lone surrogate survives JSON decoding but cannot be stored as UTF-8.
    if isinstance(row, dict):
        for field in ("url", "title", "snippet"):
            value = row.get(field)
            if isinstance(value, str):
                try:
                    value.encode("utf-8")
                except UnicodeEncodeError:
                    return None  # Count one malformed row in the shared mapper.
    return row


def _search_diagnostics(response: ResponseContext[object]) -> Mapping[str, object]:
    try:
        payload = response.payload
    except ValueError:
        return {"category": "decode", "semantic_result": "unknown"}
    if isinstance(payload, dict) and payload.get("status") == "error":
        return {"category": "provider_response", "semantic_result": "error"}
    return json_search_response_diagnostics(response, results_key="results")


class EpochalAdapter:
    search_policy = OperationPolicy(protected=_PROTECTED, validate=_validate_search)
    fetch_policy = OperationPolicy(protected=_PROTECTED, validate=_validate_fetch)

    def __init__(
        self,
        *,
        name: str,
        api_url: str,
        secret: SecretValue,
        http_executor: JsonRequester,
    ) -> None:
        self.name = name
        require_https_endpoint(api_url)
        self._api_url = api_url
        self._secret = secret
        self._http = http_executor

    async def _post(
        self,
        stage: Literal["search", "fetch"],
        core: NativeOptions,
        options: PreparedOptions,
        diagnostics: ResponseDiagnosticExtractor,
    ) -> object:
        return await self._http.request_json(
            "POST",
            endpoint(self._api_url, f"/v1/{stage}"),
            stage=stage,
            headers={"x-api-key": self._secret.reveal()},
            json_body=compose_parameters(core, options.values),
            response_diagnostics=diagnostics,
            preview_bodies=False,
            private_options=True,
            inherit_client_defaults=False,
        )

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        if not query.strip() or len(query) > 1000:
            raise failure(self.name, "search", "query must contain 1 to 1000 characters")
        options = effective_options or prepare_options(self.search_policy, {}, {})
        payload = await self._post("search", {"query": query}, options, _search_diagnostics)
        root = require_object(payload, self.name, "search", "response")
        if root.get("error") is not None or root.get("status") == "error":
            raise failure(
                self.name,
                "search",
                "provider reported failure",
                diagnostics={"category": "provider_response", "semantic_result": "error"},
            )
        results = require_list(root.get("results"), self.name, "search", "results")
        return keyword_hits_from_results(
            [_metadata_row(row) for row in results], self.name, logger=logging.getLogger(__name__)
        )

    async def fetch(
        self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate:
        options = effective_options or prepare_options(self.fetch_policy, {}, {})
        payload = await self._post(
            "fetch",
            {"url": str(url)},
            options,
            lambda response: fetch_response_diagnostics(response, self._parse_fetch),
        )
        return parse_fetch_with_diagnostics(payload, self._parse_fetch)

    def _parse_fetch(self, payload: object) -> URLFetchCandidate:
        root = require_object(payload, self.name, "fetch", "response")
        if root.get("error") is not None or root.get("page_error") is not None:
            raise failure(
                self.name,
                "fetch",
                "provider reported failure",
                diagnostics={"category": "provider_response", "semantic_result": "error"},
            )
        if root.get("status") != "success":
            raise failure(self.name, "fetch", "missing successful page status")
        content = non_empty_string(root.get("content"), self.name, "fetch", "content")
        try:
            content.encode("utf-8")
        except UnicodeEncodeError:
            # Do not chain the invalid page text into the execution failure.
            pass
        else:
            return URLFetchCandidate(raw_content=content, content=content)
        raise failure(self.name, "fetch", "invalid Markdown", reason_code="invalid_markdown")
