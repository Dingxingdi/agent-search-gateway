"""Semantic Scholar Graph API discovery adapter."""

from __future__ import annotations

import logging
from collections.abc import Mapping

from ....contracts.options import (
    OperationPolicy,
    PreparedOptions,
    compose_parameters,
    prepare_options,
)
from ....contracts.results import PaperSearchHit
from ....observability import SecretValue
from ....observability.diagnostics import (
    best_effort_diagnostics,
    safe_diagnostic_fields,
)
from ...http import validate_query_params
from ...response import ResponseContext
from ..paper_common import (
    SEARCH_RESPONSE_CONTROLS,
    AcademicHttpExecutor,
    as_list,
    as_mapping,
    join_url,
    map_paper_candidates,
    nonnegative_int,
    parse_iso_date,
    protocol_failure,
    text,
)

_DEFAULT_API_URL = "https://api.semanticscholar.org/graph/v1"
_FIELDS = (
    "title,abstract,citationCount,authors,url,publicationDate,"
    "externalIds,fieldsOfStudy,openAccessPdf"
)


def _response_diagnostics(response: ResponseContext[object]) -> Mapping[str, object]:
    try:
        payload = response.payload
    except ValueError:
        return {"category": "decode", "semantic_result": "unknown"}
    return _payload_diagnostics(payload)


def _payload_diagnostics(payload: object) -> Mapping[str, object]:
    envelope = as_mapping(payload)
    data = as_list(envelope.get("data")) if envelope is not None else None
    if data is not None:
        return {"semantic_result": "success", "response_kind": "object"}
    error = envelope.get("error") if envelope is not None else None
    if isinstance(error, str):
        return safe_diagnostic_fields(
            {
                "category": "provider_response",
                "semantic_result": "error",
                "response_kind": "object",
                "upstream_message": error,
            }
        )
    return {"category": "invalid_envelope", "semantic_result": "unknown"}


class SemanticScholarProvider:
    name = "semantic_scholar"
    search_policy = OperationPolicy(
        protected=(("query",), ("fields",), *SEARCH_RESPONSE_CONTROLS),
        query_paths=((),),
    )

    def __init__(
        self,
        executor: AcademicHttpExecutor,
        *,
        api_url: str = _DEFAULT_API_URL,
        api_key: SecretValue | None = None,
    ) -> None:
        self._executor = executor
        self._api_url = api_url
        self._credential = api_key

    def _search_params(self, query: str, options: PreparedOptions) -> tuple[str, dict[str, object]]:
        params = compose_parameters({"query": query, "fields": _FIELDS}, options.values)
        return join_url(self._api_url, "paper/search"), params

    def validate_query(self, operation: str, target: str, options: PreparedOptions) -> None:
        validate_query_params(*self._search_params(target, options))

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[PaperSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        url, params = self._search_params(query, options)
        payload = await self._executor.request_json(
            "GET",
            url,
            stage="paper_search",
            headers=self._request_headers(),
            params=params,
            private_options=options.private,
            response_diagnostics=_response_diagnostics,
        )
        envelope = as_mapping(payload)
        data = as_list(envelope.get("data")) if envelope is not None else None
        if data is None:
            reason = (
                "missing_data_envelope"
                if envelope is not None and "data" not in envelope
                else "invalid_data_envelope"
            )
            raise protocol_failure(
                self.name,
                reason,
                reason=reason,
                diagnostics=best_effort_diagnostics(
                    lambda: _payload_diagnostics(payload), private_options=options.private
                ),
            )
        return map_paper_candidates(
            self.name, data, self._map_item, logger=logging.getLogger(__name__)
        )

    def _request_headers(self) -> dict[str, str] | None:
        if self._credential is None:
            return None
        reveal = self._credential.reveal
        return {"x-api-key": reveal()}

    def _map_item(self, value: object) -> tuple[PaperSearchHit | None, str]:
        item = as_mapping(value)
        if item is None:
            return None, "invalid_record_shape"
        paper_id = text(item.get("paperId"))
        title = text(item.get("title"))
        url = text(item.get("url"))
        if not paper_id or not title or not url:
            return None, "missing_required_field"
        external = as_mapping(item.get("externalIds")) or {}
        authors_raw = as_list(item.get("authors")) or []
        authors = tuple(
            name
            for author in authors_raw
            if (mapping := as_mapping(author)) is not None and (name := text(mapping.get("name")))
        )
        topics = tuple(
            topic
            for raw_topic in (as_list(item.get("fieldsOfStudy")) or [])
            if (topic := text(raw_topic))
        )
        oa = as_mapping(item.get("openAccessPdf"))
        pdf_url = text(oa.get("url")) if oa is not None else ""
        return PaperSearchHit(
            source=self.name,
            source_id=paper_id,
            title=title,
            authors=authors,
            abstract=text(item.get("abstract")),
            doi=text(external.get("DOI")),
            arxiv_id=text(external.get("ArXiv")),
            published_date=parse_iso_date(item.get("publicationDate")),
            url=url,
            pdf_url=pdf_url,
            topics=topics,
            citation_count=nonnegative_int(item.get("citationCount")),
            is_open_access=True if pdf_url else None,
        ), ""
