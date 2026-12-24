"""DeepSeek native web search and Markdown fetch adapter."""

import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import replace
from urllib.parse import urlsplit

from ...contracts.inputs import BoundSearch, SearchInputs, distinct_goal, prefer_terms
from ...contracts.options import (
    OperationPolicy,
    OptionError,
    PreparedOptions,
    compose_parameters,
    prepare_options,
)
from ...contracts.results import KeywordSearchHit, URLFetchCandidate
from ...errors import ExecutionFailure
from ...observability import SecretValue, log_event
from ...observability.diagnostics import (
    CandidateCounts,
    best_effort_diagnostics,
    safe_diagnostic_fields,
)
from ...url_normalization import NormalizedURL
from ..native.web_common import (
    OUT_OF_BAND_ACTIONS,
    JsonRequester,
    candidate_rejection_reason,
    configured_string,
    endpoint,
    failure,
    fetch_response_diagnostics,
    non_empty_string,
    optional_string,
    parse_fetch_with_diagnostics,
    parser_diagnostics,
    require_list,
    require_object,
    require_string,
)
from ..response import ResponseContext
from . import _deepseek_vercel

_MAX_ORIGINAL_QUESTION_CHARS = 128


def _error_diagnostics(payload: object) -> dict[str, object]:
    """Select only documented scalar error metadata, without changing acceptance."""
    if not isinstance(payload, dict):
        return {}
    fields: dict[str, object] = {"response_kind": "object"}
    error = payload.get("error")
    if isinstance(error, dict):
        for name in ("code", "type"):
            value = error.get(name)
            # Retain identifiers, not free-form or percent-encoded upstream text.
            if type(value) is int or (
                type(value) is str and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value)
            ):
                fields[f"upstream_{name}"] = value
    return safe_diagnostic_fields(fields)


def _http_status_diagnostics(response: ResponseContext[object]) -> Mapping[str, object]:
    return {
        **best_effort_diagnostics(lambda: _error_diagnostics(response.payload)),
        "category": "http_status",
        "semantic_result": "error",
    }


def _response_object(payload: object, provider: str, stage: str) -> dict[str, object]:
    root = require_object(payload, provider, stage, "response")
    error = root.get("error")
    if error is not None:
        require_object(error, provider, stage, "error")
        raise failure(
            provider,
            stage,
            "provider reported failure",
            diagnostics={
                **best_effort_diagnostics(lambda: _error_diagnostics(root)),
                "category": "provider_response",
                "semantic_result": "error",
                "response_kind": "object",
            },
        )
    return root


def _search_results(payload: object, provider: str) -> list[object]:
    try:
        root = _response_object(payload, provider, "search")
        return require_list(root.get("results"), provider, "search", "results")
    except ExecutionFailure as exc:
        exc.diagnostics = {
            "category": "invalid_envelope",
            "semantic_result": "unknown",
            **exc.diagnostics,
        }
        raise


def _search_response_diagnostics(
    response: ResponseContext[object], provider: str
) -> Mapping[str, object]:
    if not response.is_success:
        return _http_status_diagnostics(response)
    try:
        _search_results(response.payload, provider)
    except ValueError:
        return {"category": "decode", "semantic_result": "unknown"}
    except ExecutionFailure as exc:
        return exc.diagnostics
    return {"semantic_result": "success", "response_kind": "object"}


def _fetch_response_diagnostics(
    response: ResponseContext[object], parse: Callable[[object], URLFetchCandidate]
) -> Mapping[str, object]:
    if not response.is_success:
        return _http_status_diagnostics(response)
    return fetch_response_diagnostics(response, parse)


class DeepSeekAdapter:
    search_policy = OperationPolicy(
        protected=(
            ("query",),
            ("queries",),
            ("ori_question",),
            ("need_content",),
            *OUT_OF_BAND_ACTIONS,
        )
    )
    fetch_policy = OperationPolicy(protected=(("url",), ("urls",), *OUT_OF_BAND_ACTIONS))

    @staticmethod
    def transport_kind(options: Mapping[str, object], has_api_key: bool) -> str:
        # Only active members reach this hook during doctor and daemon startup.
        api_url = configured_string(options.get("api_url"), "api_url")
        return "vercel" if _deepseek_vercel.uses_gateway(api_url) else "native"

    @staticmethod
    def bind_search(
        inputs: SearchInputs, options: PreparedOptions | None, policy: OperationPolicy | None
    ) -> BoundSearch | None:
        if options is None:
            raise OptionError("Missing DeepSeek search options")
        goal = distinct_goal(inputs)
        if goal is not None and len(goal) <= _MAX_ORIGINAL_QUESTION_CHARS:
            options = replace(options, goal=goal, private=True)
        return prefer_terms(inputs, options, policy)

    def __init__(
        self,
        *,
        name: str,
        api_url: str,
        secret: SecretValue,
        http_executor: JsonRequester,
    ) -> None:
        self.name = name
        self._api_url = configured_string(api_url, "api_url")
        self._use_vercel = _deepseek_vercel.uses_gateway(self._api_url)
        self._secret = secret
        self._http = http_executor

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._secret.reveal()}"}

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        if not 1 <= len(query) <= 128 or not query.strip():
            raise failure(
                self.name, "search", "query must contain 1 to 128 characters and be nonblank"
            )
        core = {"query": query}
        if options.goal is not None:
            core["ori_question"] = options.goal
        parameters = compose_parameters(core, options.values)
        payload: object
        if self._use_vercel:
            payload = await _deepseek_vercel.request_tool(
                self._http,
                provider=self.name,
                member_key=self._secret,
                stage="search",
                parameters=parameters,
            )
            diagnostics = _deepseek_vercel.payload_guard(provider=self.name, stage="search")
        else:
            payload = await self._http.request_json(
                "POST",
                endpoint(self._api_url, "/v1/tools/search"),
                stage="search",
                headers=self._headers,
                json_body=parameters,
                private_options=options.private,
                response_diagnostics=lambda response: _search_response_diagnostics(
                    response, self.name
                ),
                preview_bodies=False,
            )
            diagnostics = parser_diagnostics(private_options=options.private)
        with diagnostics:
            results = _search_results(payload, self.name)
        hits: list[KeywordSearchHit] = []
        counts = CandidateCounts(len(results))
        for item in results:
            try:
                result = require_object(item, self.name, "search", "result")
                summary = optional_string(
                    result.get("summary"), self.name, "search", "result.summary"
                )
                snippet = optional_string(
                    result.get("snippet"), self.name, "search", "result.snippet"
                )
                raw_content = optional_string(
                    result.get("content"), self.name, "search", "result.content"
                )
                abstract = summary if summary.strip() else snippet
                hit = KeywordSearchHit(
                    url=non_empty_string(result.get("url"), self.name, "search", "result.url"),
                    title=optional_string(result.get("title"), self.name, "search", "result.title"),
                    snippet=abstract if abstract.strip() else "",
                    raw_content=raw_content if raw_content.strip() else "",
                    content="",
                )
                # JSON escapes can decode to metadata that cannot be written as UTF-8.
                for field in (hit.url, hit.title, hit.snippet):
                    field.encode("utf-8")
            except (ExecutionFailure, UnicodeEncodeError):
                counts.reject(candidate_rejection_reason(item, "url"))
                continue
            hits.append(hit)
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
        target = str(url)
        if len(target) > 8192:
            raise failure(self.name, "fetch", "URL must contain at most 8192 characters")
        if "@" in urlsplit(target).netloc:
            raise failure(self.name, "fetch", "URL must not contain userinfo")
        parameters = compose_parameters({"url": target}, options.values)
        payload: object
        if self._use_vercel:
            payload = await _deepseek_vercel.request_tool(
                self._http,
                provider=self.name,
                member_key=self._secret,
                stage="fetch",
                parameters=parameters,
            )
            diagnostics = _deepseek_vercel.payload_guard(provider=self.name, stage="fetch")
        else:
            payload = await self._http.request_json(
                "POST",
                endpoint(self._api_url, "/v1/tools/fetch"),
                stage="fetch",
                headers=self._headers,
                json_body=parameters,
                private_options=options.private,
                response_diagnostics=lambda response: _fetch_response_diagnostics(
                    response, self._parse_fetch
                ),
                preview_bodies=False,
            )
            diagnostics = parser_diagnostics(private_options=options.private)
        with diagnostics:
            return parse_fetch_with_diagnostics(payload, self._parse_fetch)

    def _parse_fetch(self, payload: object) -> URLFetchCandidate:
        root = _response_object(payload, self.name, "fetch")
        markdown = require_string(root.get("content"), self.name, "fetch", "content")
        if not markdown.strip():
            raise failure(
                self.name,
                "fetch",
                "content must be non-empty",
                diagnostics={"semantic_result": "empty", "response_kind": "object"},
            )
        try:
            markdown.encode("utf-8")
        except UnicodeEncodeError:
            pass
        else:
            return URLFetchCandidate(raw_content=markdown, content=markdown)
        # Leave the encoding exception context behind so it cannot retain page text.
        raise failure(self.name, "fetch", "content must be valid UTF-8")
