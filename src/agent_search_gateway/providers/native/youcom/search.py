"""You.com Search."""

import logging
from collections.abc import Mapping
from typing import cast

from ....contracts.options import (
    OperationPolicy,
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
    candidate_rejection_reason,
    endpoint,
    failure,
    non_empty_string,
    optional_string,
    parser_diagnostics,
    require_list,
    require_object,
    require_string,
)
from .common import _CONTROLS, YouComClient, _error_code, _error_diagnostics, _validate_transport


def _search_response_diagnostics(response: ResponseContext[object]) -> Mapping[str, object]:
    try:
        payload = response.payload
    except ValueError:
        return {"category": "decode", "semantic_result": "unknown"}
    code = _error_code(payload)
    if code is not None:
        return _error_diagnostics(code)
    if isinstance(payload, dict):
        results = payload.get("results")
        if isinstance(results, dict) and isinstance(results.get("web"), list):
            return {"semantic_result": "success", "response_kind": "object"}
    return {"category": "invalid_envelope", "semantic_result": "unknown"}


class YouComSearch(YouComClient):
    search_policy = OperationPolicy(
        protected=(("query",), ("queries",), ("q",), *_CONTROLS),
        validate_transport=_validate_transport,
    )

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        arguments = compose_parameters({"query": query}, options.values)
        if self._use_mcp:
            decoded = await self._call_mcp(
                "you-search",
                arguments,
                "search",
                self._parse_mcp_search,
                private_options=options.private,
            )
            if not isinstance(decoded, list) or not all(
                isinstance(hit, KeywordSearchHit) for hit in decoded
            ):
                raise failure(self.name, "search", "invalid decoded search results")
            return cast(list[KeywordSearchHit], decoded)
        payload = await self._http.request_json(
            "POST",
            endpoint(self._api_url, "/v1/search"),
            stage="search",
            headers=self._rest_headers(),
            json_body=arguments,
            private_options=options.private,
            response_inspector=lambda response: self._inspect_response(response, "search"),
            response_diagnostics=_search_response_diagnostics,
        )
        with parser_diagnostics(private_options=options.private):
            return self._parse_search(payload)

    def _parse_search(self, payload: object) -> list[KeywordSearchHit]:
        root = require_object(payload, self.name, "search", "response")
        code = _error_code(root)
        if code is not None:
            raise failure(
                self.name,
                "search",
                "provider reported failure",
                diagnostics=_error_diagnostics(code),
            )
        results = require_object(root.get("results"), self.name, "search", "results")
        web = require_list(results.get("web"), self.name, "search", "results.web")
        hits: list[KeywordSearchHit] = []
        counts = CandidateCounts(len(web))
        for item in web:
            try:
                record = require_object(item, self.name, "search", "result")
                url = non_empty_string(record.get("url"), self.name, "search", "result.url")
                normalize_url(url)
                snippets = require_list(
                    [] if record.get("snippets") is None else record["snippets"],
                    self.name,
                    "search",
                    "result.snippets",
                )
                hits.append(
                    KeywordSearchHit(
                        url=url,
                        title=optional_string(
                            record.get("title"), self.name, "search", "result.title"
                        ),
                        snippet="\n\n".join(
                            require_string(value, self.name, "search", "result.snippets[]")
                            for value in snippets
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

    def _parse_mcp_search(self, payload: object) -> list[KeywordSearchHit]:
        try:
            root = require_object(payload, self.name, "search", "response")
            results = require_object(root.get("results"), self.name, "search", "results")
            web = require_list(results.get("web"), self.name, "search", "results.web")
        except ExecutionFailure as exc:
            exc.diagnostics = safe_diagnostic_fields(
                {"category": "invalid_envelope", "semantic_result": "error"}
            )
            raise
        hits: list[KeywordSearchHit] = []
        counts = CandidateCounts(len(web))
        for item in web:
            try:
                record = require_object(item, self.name, "search", "result")
                url = non_empty_string(record.get("url"), self.name, "search", "result.url")
                normalize_url(url)
                contents_value = record.get("contents")
                contents = require_object(
                    {} if contents_value is None else contents_value,
                    self.name,
                    "search",
                    "result.contents",
                )
                # Prefer observed highlights; the output schema also permits top-level snippets.
                selected = contents.get("highlights")
                if selected is None:
                    selected = record.get("snippets")
                snippets = require_list(
                    [] if selected is None else selected,
                    self.name,
                    "search",
                    "result.snippets",
                )
                hit = KeywordSearchHit(
                    url=url,
                    title=optional_string(record.get("title"), self.name, "search", "result.title"),
                    snippet="\n\n".join(
                        require_string(value, self.name, "search", "result.snippets[]")
                        for value in snippets
                    ),
                )
                # JSON escapes can decode to lone surrogates that cannot be stored as UTF-8.
                for field in (hit.url, hit.title, hit.snippet):
                    field.encode("utf-8")
            except (ExecutionFailure, InputFailure, UnicodeEncodeError):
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
