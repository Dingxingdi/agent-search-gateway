"""Native Apify Web Search and Web Fetch adapter."""

import logging
from collections.abc import Mapping
from functools import partial

import httpx

from ...contracts.options import (
    OperationPolicy,
    PreparedOptions,
    compose_parameters,
    prepare_options,
)
from ...contracts.results import KeywordSearchHit, URLFetchCandidate
from ...errors import ConfigFailure, ErrorCode, ExecutionFailure, InputFailure
from ...observability import SecretValue
from ...observability.diagnostics import safe_diagnostic_fields
from ...url_normalization import NormalizedURL, normalize_url
from ..native.web_common import (
    OUT_OF_BAND_ACTIONS,
    JsonRequester,
    failure,
    fetch_response_diagnostics,
    keyword_hits_from_results,
    non_empty_string,
    normalized_match,
    parse_fetch_with_diagnostics,
    parser_diagnostics,
    require_list,
    require_object,
)
from ..response import ResponseContext

_ACTOR_CONTROLS = (
    ("actor",),
    ("actorId",),
    ("actor_id",),
    ("unwrap",),
    ("webhooks",),
    *OUT_OF_BAND_ACTIONS,
)


class ApifyAdapter:
    search_policy = OperationPolicy(protected=(("query",), ("queries",), *_ACTOR_CONTROLS))
    fetch_policy = OperationPolicy(protected=(("url",), ("urls",), ("formats",), *_ACTOR_CONTROLS))

    @staticmethod
    def validate_config(options: Mapping[str, object], has_api_key: bool) -> None:
        for field in ("search_api_url", "fetch_api_url"):
            value = options.get(field)
            message = f"{field} requires an absolute HTTP(S) URL"
            if not isinstance(value, str) or value != value.strip():
                raise ConfigFailure(ErrorCode.CONFIG_ERROR, message)
            try:
                normalize_url(value)
                endpoint = httpx.URL(value)
            except (InputFailure, httpx.InvalidURL, UnicodeError):
                raise ConfigFailure(ErrorCode.CONFIG_ERROR, message) from None
            if endpoint.scheme not in {"http", "https"} or not endpoint.raw_host:
                raise ConfigFailure(ErrorCode.CONFIG_ERROR, message)
            if endpoint.userinfo:
                raise ConfigFailure(ErrorCode.CONFIG_ERROR, f"{field} must not contain userinfo")
            if endpoint.fragment:
                raise ConfigFailure(ErrorCode.CONFIG_ERROR, f"{field} must not contain a fragment")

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

    def _response_root(self, payload: object, stage: str) -> dict[str, object]:
        root = require_object(payload, self.name, stage, "response")
        error = root.get("error")
        if error is not None:
            raise failure(
                self.name,
                stage,
                "provider reported failure",
                diagnostics=safe_diagnostic_fields(
                    {
                        "category": "provider_response",
                        "semantic_result": "error",
                        "upstream_code": root.get("code"),
                        "upstream_message": error,
                    }
                ),
            )
        return root

    def _search_results(self, payload: object) -> list[object]:
        try:
            root = self._response_root(payload, "search")
            return require_list(root.get("results"), self.name, "search", "results")
        except ExecutionFailure as exc:
            exc.diagnostics = {
                "category": "invalid_envelope",
                "semantic_result": "error",
                **exc.diagnostics,
            }
            raise

    def _search_response_diagnostics(
        self, response: ResponseContext[object]
    ) -> Mapping[str, object]:
        try:
            self._search_results(response.payload)
        except ValueError:
            return {"category": "decode", "semantic_result": "unknown"}
        except ExecutionFailure as exc:
            return exc.diagnostics
        return {"response_kind": "object", "semantic_result": "success"}

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        payload = await self._http.request_json(
            "POST",
            self._search_api_url,
            stage="search",
            headers=self._headers,
            json_body=compose_parameters({"query": query}, options.values),
            private_options=options.private,
            preview_bodies=False,
            response_diagnostics=self._search_response_diagnostics,
        )
        with parser_diagnostics(private_options=options.private):
            results = self._search_results(payload)
        return keyword_hits_from_results(results, self.name, logger=logging.getLogger(__name__))

    async def fetch(
        self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate:
        options = effective_options or prepare_options(self.fetch_policy, {}, {})

        def parse(payload: object) -> URLFetchCandidate:
            root = self._response_root(payload, "fetch")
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
            json_body=compose_parameters(
                {"url": str(url), "formats": ["markdown"]}, options.values
            ),
            private_options=options.private,
            preview_bodies=False,
            response_diagnostics=partial(fetch_response_diagnostics, parse=parse),
        )
        with parser_diagnostics(private_options=options.private):
            return parse_fetch_with_diagnostics(payload, parse)
