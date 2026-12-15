"""Valyu academic search adapter."""

import logging

from ...academic.normalization import normalize_arxiv_id, normalize_doi
from ...errors import InputFailure
from ...observability import SecretValue
from ...provider_options import (
    OperationPolicy,
    PreparedOptions,
    compose_parameters,
    prepare_options,
)
from ...url_normalization import normalize_url
from ..contracts import PaperSearchHit
from ..response import ResponseContext
from .common import (
    SEARCH_RESPONSE_CONTROLS,
    AcademicHttpExecutor,
    as_list,
    as_mapping,
    join_url,
    map_paper_candidates,
    nonnegative_int,
    parse_iso_date,
    protocol_failure,
    string_tuple,
    text,
)


def _results(payload: object) -> list[object] | None:
    envelope = as_mapping(payload)
    if envelope is None or envelope.get("success") is not True:
        return None
    return as_list(envelope.get("results"))


def _response_diagnostics(response: ResponseContext[object]) -> dict[str, object]:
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


class ValyuProvider:
    name = "valyu"
    search_policy = OperationPolicy(
        defaults={"max_num_results": 10, "response_length": 1000},
        protected=(
            ("query",),
            ("queries",),
            ("search_type",),
            ("included_sources",),
            ("excluded_sources",),
            ("sources",),
            *SEARCH_RESPONSE_CONTROLS,
        ),
    )

    def __init__(
        self,
        executor: AcademicHttpExecutor,
        *,
        api_key: SecretValue,
        api_url: str = "https://api.valyu.ai",
    ) -> None:
        self._executor = executor
        self._credential = api_key
        self._api_url = api_url

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[PaperSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        reveal = self._credential.reveal
        payload = await self._executor.request_json(
            "POST",
            join_url(self._api_url, "v1/search"),
            stage="paper_search",
            private_options=options.private,
            response_diagnostics=_response_diagnostics,
            headers={"X-API-Key": reveal()},
            json_body=compose_parameters(
                {
                    "query": query,
                    "search_type": "proprietary",
                    "included_sources": ["academic"],
                },
                options.values,
            ),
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
