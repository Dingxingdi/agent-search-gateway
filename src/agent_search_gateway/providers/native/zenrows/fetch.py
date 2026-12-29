"""ZenRows native Search Extract and Markdown Fetch adapter."""

import logging
from collections.abc import Mapping
from urllib.parse import parse_qsl, urlencode

from ....contracts.options import (
    NativeOptions,
    OperationPolicy,
    OptionError,
    PreparedOptions,
    compose_parameters,
    prepare_options,
    validate_encoded_query,
)
from ....contracts.results import KeywordSearchHit, URLFetchCandidate
from ....errors import ExecutionFailure
from ....observability import SecretValue, log_event
from ....observability.diagnostics import CandidateCounts, safe_diagnostic_fields
from ....url_normalization import NormalizedURL
from ...response import ResponseContext
from ..web_common import (
    PROXY_CONTROLS,
    HttpRequester,
    candidate_rejection_reason,
    configured_string,
    endpoint,
    failure,
    non_empty_string,
    optional_string,
    parser_diagnostics,
    query_url,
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


_OWNED_QUERY_KEYS = frozenset({"apikey", "url", "extract", "response_type"})
_MANUAL_KEYS = frozenset({"js_render", "premium_proxy"})


def _validate_mode(fields: NativeOptions) -> None:
    if "mode" not in fields:
        return
    if fields["mode"] != "auto":
        raise OptionError("Invalid ZenRows mode")
    if not _MANUAL_KEYS.isdisjoint(fields):
        raise OptionError("ZenRows auto mode conflicts with manual settings")


def _endpoint_settings(api_url: str) -> tuple[str, set[str]]:
    # Keep repeated pairs for validation only. The wire URL retains the original query.
    query = api_url.partition("#")[0].partition("?")[2]
    pairs = parse_qsl(query, keep_blank_values=True)
    keys = {key for key, _ in pairs}
    if not _OWNED_QUERY_KEYS.isdisjoint(keys):
        return "incompatible", keys
    manual = not _MANUAL_KEYS.isdisjoint(keys)
    if "mode" in keys:
        if manual or any(value != "auto" for key, value in pairs if key == "mode"):
            return "incompatible", keys
        return "automatic", keys
    return ("manual" if manual else "plain"), keys


def _validate_transport(fields: NativeOptions, kind: str) -> None:
    if (
        kind == "incompatible"
        or (kind == "automatic" and not _MANUAL_KEYS.isdisjoint(fields))
        or (kind == "manual" and "mode" in fields)
    ):
        raise OptionError("Incompatible ZenRows endpoint settings")


class _ZenRowsFetchBase:
    search_policy = OperationPolicy(
        protected=(
            ("apikey",),
            ("extract",),
            ("autoparse",),
            ("css_extractor",),
            ("json_response",),
            ("js_instructions",),
            ("jsInstructions",),
            ("screenshot",),
            ("screenshot_fullpage",),
            ("screenshot_selector",),
            *PROXY_CONTROLS,
        ),
        query_paths=((),),
        validate=_validate_mode,
        validate_transport=_validate_transport,
    )
    fetch_policy = search_policy

    @staticmethod
    def transport_kind(options: Mapping[str, object], has_api_key: bool) -> str:
        # Configuration can omit the endpoint. Only an explicit URL binds query keys.
        api_url = options.get("api_url")
        if not isinstance(api_url, str):
            return "plain"
        kind, _ = _endpoint_settings(api_url.strip())
        return kind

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

    def validate_query(self, operation: str, target: str, options: PreparedOptions) -> None:
        validate_encoded_query(self._request_url(operation, target, options))

    def _request_url(self, operation: str, target: str, options: PreparedOptions) -> str:
        if "?" in self._api_url:
            kind, keys = _endpoint_settings(self._api_url)
            if not keys.isdisjoint(options.values):
                raise OptionError("Protected provider option")
            _validate_transport(options.values, kind)

        if operation == "search":
            url = f"https://www.google.com/search?{urlencode({'q': target})}"
            output = {"extract": "auto"}
        else:
            url = target
            output = {"response_type": "markdown"}
        parameters = compose_parameters(
            {"apikey": self._secret.reveal(), "url": url, **output},
            options.values,
        )
        return query_url(endpoint(self._api_url, "/v1/"), parameters)


class ZenRowsSearch(_ZenRowsFetchBase):
    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        payload = await self._http.request_json(
            "GET",
            self._request_url("search", query, options),
            stage="search",
            private_options=options.private,
            response_diagnostics=self._search_response_diagnostics,
            preview_bodies=False,
        )
        with parser_diagnostics(private_options=options.private):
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


class ZenRowsFetch(_ZenRowsFetchBase):
    async def fetch(
        self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate:
        options = effective_options or prepare_options(self.fetch_policy, {}, {})
        markdown = await self._http.request_text(
            "GET",
            self._request_url("fetch", url, options),
            stage="fetch",
            private_options=options.private,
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
