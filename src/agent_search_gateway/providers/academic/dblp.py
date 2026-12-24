"""dblp publication search API adapter."""

from __future__ import annotations

import logging
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from datetime import date
from typing import cast

from ...academic.normalization import normalize_dblp_key, normalize_doi
from ...contracts.options import (
    OperationPolicy,
    PreparedOptions,
    compose_parameters,
    prepare_options,
)
from ...contracts.results import PaperSearchHit
from ...errors import ProtocolFailure
from ...observability import log_event
from ...observability.diagnostics import CandidateCounts
from ..http import validate_query_params
from ..native.paper_common import (
    SEARCH_RESPONSE_CONTROLS,
    AcademicHttpExecutor,
    protocol_failure,
    reject_item,
)
from ..response import ResponseContext

_DEFAULT_API_URL = "https://api.dblp.org/v1/search/publ/api"


def _xml_decode_failure() -> ProtocolFailure:
    return protocol_failure(
        "dblp",
        "response was not valid XML",
        diagnostics={
            "category": "decode",
            "semantic_result": "unknown",
            "response_kind": "unknown",
        },
    )


def _validate_response_root(root: ET.Element) -> None:
    if root.tag != "result" or root.find("hits") is None:
        raise protocol_failure(
            "dblp",
            "response XML envelope was invalid",
            diagnostics={
                "category": "invalid_envelope",
                "semantic_result": "unknown",
                "response_kind": "xml",
            },
        )


def _response_diagnostics(response: ResponseContext[object]) -> Mapping[str, object]:
    try:
        _validate_response_root(cast(ET.Element, response.payload))
    except ET.ParseError:
        return _xml_decode_failure().diagnostics
    except ProtocolFailure as exc:
        return exc.diagnostics
    return {"semantic_result": "success", "response_kind": "xml"}


class DblpProvider:
    name = "dblp"
    search_policy = OperationPolicy(
        protected=(("q",), ("jsonp",), *SEARCH_RESPONSE_CONTROLS),
        query_paths=((),),
    )

    def __init__(
        self,
        executor: AcademicHttpExecutor,
        *,
        api_url: str = _DEFAULT_API_URL,
    ) -> None:
        self._executor = executor
        self._api_url = api_url

    def _search_params(self, query: str, options: PreparedOptions) -> tuple[str, dict[str, object]]:
        return self._api_url, compose_parameters({"q": query, "format": "xml"}, options.values)

    def validate_query(self, operation: str, target: str, options: PreparedOptions) -> None:
        validate_query_params(*self._search_params(target, options))

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[PaperSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        url, params = self._search_params(query, options)
        try:
            root = await self._executor.request_xml(
                "GET",
                url,
                stage="paper_search",
                params=params,
                private_options=options.private,
                response_diagnostics=_response_diagnostics,
            )
        except ET.ParseError as exc:
            if not options.private:
                raise _xml_decode_failure() from exc
        else:
            return self._parse_result(root)
        raise _xml_decode_failure()

    def _parse_result(self, root: ET.Element) -> list[PaperSearchHit]:
        _validate_response_root(root)
        entries = root.findall("./hits/hit")
        counts = CandidateCounts(len(entries))
        hits: list[PaperSearchHit] = []
        for hit in entries:
            mapped, reason = self._map_hit(hit)
            if mapped is None:
                reject_item(self.name, reason)
                counts.reject(reason)
            else:
                hits.append(mapped)
                counts.accept()
        log_event(
            logging.getLogger(__name__),
            logging.DEBUG,
            "provider_candidates_summary",
            provider=self.name,
            stage="paper_search",
            phase="adapter",
            exc_info=False,
            **counts.as_fields(),
        )
        return hits

    def _map_hit(self, hit: ET.Element) -> tuple[PaperSearchHit | None, str]:
        info = hit.find("info")
        if info is None:
            return None, "invalid_record_shape"
        title_element = info.find("title")
        title = self._element_text(title_element)
        url = self._child_text(info, "url")
        source_id = normalize_dblp_key((info.get("key") or "").strip())
        if source_id is None:
            source_id = normalize_dblp_key(url)
        if source_id is None or not title or not url:
            return None, "missing_required_field"
        authors = tuple(
            author
            for element in info.findall("./authors/author")
            if (author := self._element_text(element))
        )
        doi = ""
        for edition in info.findall("ee"):
            candidate = normalize_doi(self._element_text(edition))
            if candidate is not None:
                doi = candidate
                break
        published_date = self._year_date(self._child_text(info, "year"))
        return PaperSearchHit(
            source=self.name,
            source_id=source_id,
            title=title,
            authors=authors,
            doi=doi,
            published_date=published_date,
            url=url,
            venue=self._child_text(info, "venue"),
        ), ""

    @staticmethod
    def _element_text(element: ET.Element | None) -> str:
        if element is None:
            return ""
        return " ".join("".join(element.itertext()).split())

    @classmethod
    def _child_text(cls, parent: ET.Element, name: str) -> str:
        return cls._element_text(parent.find(name))

    @staticmethod
    def _year_date(raw_year: str) -> date | None:
        try:
            year = int(raw_year)
            if year < 1:
                return None
            return date(year, 1, 1)
        except (TypeError, ValueError):
            return None
