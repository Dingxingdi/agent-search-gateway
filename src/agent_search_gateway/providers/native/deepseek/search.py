"""DeepSeek web search."""

import logging
from collections.abc import Mapping
from dataclasses import replace

from ....contracts.inputs import BoundSearch, SearchInputs, distinct_goal, prefer_terms
from ....contracts.options import (
    OperationPolicy,
    OptionError,
    PreparedOptions,
    compose_parameters,
    prepare_options,
)
from ....contracts.results import KeywordSearchHit
from ....errors import ExecutionFailure
from ....observability import log_event
from ....observability.diagnostics import (
    CandidateCounts,
)
from ...response import ResponseContext
from ..web_common import (
    OUT_OF_BAND_ACTIONS,
    candidate_rejection_reason,
    endpoint,
    failure,
    non_empty_string,
    optional_string,
    parser_diagnostics,
    require_list,
    require_object,
)
from . import vercel
from .common import DeepSeekClient, _http_status_diagnostics, _response_object

_MAX_ORIGINAL_QUESTION_CHARS = 128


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


class DeepSeekSearch(DeepSeekClient):
    search_policy = OperationPolicy(
        validate_transport=vercel.validate_search_options,
        protected=(
            ("query",),
            ("queries",),
            ("ori_question",),
            ("need_content",),
            *OUT_OF_BAND_ACTIONS,
        ),
    )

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
            payload = await vercel.request_tool(
                self._http,
                provider=self.name,
                member_key=self._secret,
                stage="search",
                parameters=parameters,
            )
            diagnostics = vercel.payload_guard(provider=self.name, stage="search")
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
