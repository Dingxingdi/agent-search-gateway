"""Valyu web and academic search."""

import logging
from collections.abc import Mapping

from ....academic.normalization import normalize_arxiv_id, normalize_doi
from ....contracts.options import (
    OperationPolicy,
    PreparedOptions,
    prepare_options,
)
from ....contracts.results import KeywordSearchHit, PaperSearchHit
from ....errors import ExecutionFailure, InputFailure
from ....observability import SecretValue, log_event
from ....observability.diagnostics import (
    CandidateCounts,
    best_effort_diagnostics,
)
from ....url_normalization import normalize_url
from ...response import ResponseContext
from ..paper_common import (
    SEARCH_RESPONSE_CONTROLS,
    AcademicHttpExecutor,
    as_list,
    as_mapping,
    map_paper_candidates,
    nonnegative_int,
    parse_iso_date,
    protocol_failure,
    string_tuple,
    text,
)
from ..web_common import (
    OUT_OF_BAND_ACTIONS,
    candidate_rejection_reason,
    failure,
    non_empty_string,
    optional_string,
    parser_diagnostics,
    require_list,
    require_object,
)
from .common import ValyuClient, _business_failure_diagnostics


def _search_response_diagnostics(response: ResponseContext[object]) -> Mapping[str, object]:
    if not response.is_success:
        return {"category": "http_status", "semantic_result": "error"}
    try:
        root = response.payload
    except ValueError:
        return {"category": "decode", "semantic_result": "unknown"}
    if isinstance(root, dict):
        if root.get("success") is False:
            return _business_failure_diagnostics(root)
        if root.get("success") is True and isinstance(root.get("results"), list):
            return {"response_kind": "object", "semantic_result": "success"}
    return {"category": "invalid_envelope", "semantic_result": "unknown"}


_SEARCH_INPUTS = (
    ("query",),
    ("queries",),
    ("search_type",),
    ("included_sources",),
    ("excluded_sources",),
    ("sources",),
)


class ValyuSearch(ValyuClient):
    search_policy = OperationPolicy(protected=(*_SEARCH_INPUTS, *OUT_OF_BAND_ACTIONS))

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        payload = await self._post(
            "/v1/search",
            stage="search",
            diagnostics=_search_response_diagnostics,
            core={"query": query, "search_type": "web"},
            options=options,
        )
        with parser_diagnostics(private_options=options.private):
            return self._parse_search(payload)

    def _parse_search(self, payload: object) -> list[KeywordSearchHit]:
        root = require_object(payload, self.name, "search", "response")
        if root.get("success") is False:
            raise failure(
                self.name,
                "search",
                "provider reported unsuccessful search",
                diagnostics=best_effort_diagnostics(lambda: _business_failure_diagnostics(root)),
            )
        if root.get("success") is not True:
            raise failure(self.name, "search", "success must be true")
        results = require_list(root.get("results"), self.name, "search", "results")
        counts = CandidateCounts(len(results))
        hits: list[KeywordSearchHit] = []
        for item in results:
            try:
                result = require_object(item, self.name, "search", "result")
                hits.append(
                    KeywordSearchHit(
                        url=non_empty_string(result.get("url"), self.name, "search", "result.url"),
                        title=optional_string(
                            result.get("title"), self.name, "search", "result.title"
                        ),
                        snippet=optional_string(
                            result.get("description"), self.name, "search", "result.description"
                        ),
                    )
                )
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


def _results(payload: object) -> list[object] | None:
    envelope = as_mapping(payload)
    if envelope is None or envelope.get("success") is not True:
        return None
    return as_list(envelope.get("results"))


def _academic_response_diagnostics(response: ResponseContext[object]) -> dict[str, object]:
    if not response.is_success:
        return {"category": "http_status", "semantic_result": "error"}
    try:
        payload = response.payload
    except ValueError:
        return {"category": "decode", "semantic_result": "unknown"}
    if isinstance(payload, dict) and payload.get("success") is False:
        return {"category": "provider_response", "semantic_result": "error"}
    if _results(payload) is None:
        return {"category": "invalid_envelope", "semantic_result": "unknown"}
    return {"response_kind": "object", "semantic_result": "success"}


class ValyuProvider(ValyuClient):
    name = "valyu"
    search_policy = OperationPolicy(protected=(*_SEARCH_INPUTS, *SEARCH_RESPONSE_CONTROLS))

    def __init__(
        self,
        executor: AcademicHttpExecutor,
        *,
        api_key: SecretValue,
        api_url: str = "https://api.valyu.ai",
    ) -> None:
        super().__init__(name=self.name, api_url=api_url, secret=api_key, http_executor=executor)

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[PaperSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        payload = await self._post(
            "/v1/search",
            stage="paper_search",
            diagnostics=_academic_response_diagnostics,
            core={"query": query, "search_type": "proprietary", "included_sources": ["academic"]},
            options=options,
        )
        results = _results(payload)
        if results is None:
            raise protocol_failure(self.name, "response search envelope was invalid")
        return map_paper_candidates(
            self.name, results, self._map_item, logger=logging.getLogger(__name__)
        )

    def _map_item(self, value: object) -> tuple[PaperSearchHit | None, str]:
        item = as_mapping(value)
        if (
            item is None
            or item.get("source_type") != "paper"
            or text(item.get("source")).casefold() == "web"
        ):
            return None, "invalid_record_shape"
        source_id = text(item.get("id"))
        title = text(item.get("title"))
        url = text(item.get("url"))
        if not source_id or not title or not url:
            return None, "missing_required_field"
        try:
            normalize_url(url)
        except InputFailure:
            return None, "invalid_url"
        publication_date = item.get("publication_date")
        published_date = parse_iso_date(publication_date)
        if published_date is not None and published_date.isoformat() != publication_date:
            published_date = None
        return PaperSearchHit(
            source=self.name,
            source_id=source_id,
            title=title,
            url=url,
            authors=string_tuple(item.get("authors")),
            abstract=text(item.get("abstract")),
            doi=normalize_doi(text(item.get("doi"))) or normalize_doi(url) or "",
            arxiv_id=normalize_arxiv_id(url) or "",
            published_date=published_date,
            citation_count=nonnegative_int(item.get("citation_count")),
        ), ""
