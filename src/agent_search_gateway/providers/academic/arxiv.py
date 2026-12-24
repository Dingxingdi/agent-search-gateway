"""arXiv Atom API discovery adapter."""

from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from typing import cast

import httpx

from ...academic.normalization import normalize_arxiv_id, normalize_doi
from ...contracts.options import (
    NativeOptions,
    OperationPolicy,
    OptionError,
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
    AcademicHttpExecutor,
    parse_iso_date,
    protocol_failure,
    reject_item,
)
from ..response import ResponseContext

_ATOM = "http://www.w3.org/2005/Atom"
_ARXIV = "http://arxiv.org/schemas/atom"
_DEFAULT_API_URL = "https://export.arxiv.org/api/query"


_QUERY_TERM = re.compile(r'\s*("[^"]*"|[^\s"]+)(?=\s|$)')
# Classic API adapt_query rewrites dates and line breaks even inside quotes.
# arXiv echoes the query in the Atom feed title, so each retained literal must
# also be valid XML 1.0 text. Whitespace between terms is consumed by the tokenizer.
_UNREPRESENTABLE = re.compile(
    r"lastUpdatedDate:|submittedDate:\[[\d-]{4,14} TO [\d-]{4,14}\]"
    r"|[\r\n\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]"
)


def _query_literal(token: str) -> str:
    phrase = token.startswith('"')
    value = token[1:-1] if phrase else token
    if value != value.strip() or _UNREPRESENTABLE.search(value):
        raise protocol_failure("arxiv", "query contains an unrepresentable literal")
    if (
        phrase
        or value in {"AND", "OR", "ANDNOT", "NOT"}
        or any(c in value for c in ":()%*?")
        or "&&" in value
        or "||" in value
    ):
        # A space protects the closing quote from a trailing backslash. The
        # upstream transformer strips the space and preserves every backslash.
        padding = " " if value.endswith("\\") else ""
        return f'"{value}{padding}"'
    return value


def _compile_query(query: str, fields: tuple[str, ...]) -> str:
    query = query.strip()
    groups: list[str] = []
    position = 0
    while position < len(query):
        match = _QUERY_TERM.match(query, position)
        if match is None:
            raise protocol_failure("arxiv", "query contains an unrepresentable literal")
        position = match.end()
        token = match.group(1)
        if token == '""':
            continue
        literal = _query_literal(token)
        alternatives = " OR ".join(f"{field}:{literal}" for field in fields)
        groups.append(f"({alternatives})")

    if not groups:
        raise protocol_failure("arxiv", "query contains no searchable terms")
    return " AND ".join(groups)


def _xml_decode_failure() -> ProtocolFailure:
    return protocol_failure(
        "arxiv",
        "response was not valid Atom XML",
        diagnostics={
            "category": "decode",
            "semantic_result": "unknown",
            "response_kind": "unknown",
        },
    )


def _validate_response_root(root: ET.Element) -> None:
    if root.tag != f"{{{_ATOM}}}feed":
        raise protocol_failure(
            "arxiv",
            "response Atom envelope was invalid",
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


def _validate_search(fields: NativeOptions) -> None:
    if "max_results" in fields:
        limit = fields["max_results"]
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise OptionError("max_results must be an integer from 1 to 100")
    if "sortBy" in fields and fields["sortBy"] not in (
        "relevance",
        "submittedDate",
        "lastUpdatedDate",
    ):
        raise OptionError("sortBy must be relevance, submittedDate or lastUpdatedDate")
    if "sortOrder" in fields and fields["sortOrder"] not in ("ascending", "descending"):
        raise OptionError("sortOrder must be ascending or descending")


class ArxivProvider:
    name = "arxiv"
    search_policy = OperationPolicy(
        protected=(
            ("search_query",),
            ("query_fields",),
            ("query",),
            ("id_list",),
            ("format",),
            ("response_mode",),
            ("response_format",),
            ("output",),
            ("output_format",),
            ("callback",),
            ("callback_url",),
            ("callbackUrl",),
            ("webhook",),
            ("webhook_url",),
            ("webhookUrl",),
            ("actions",),
        ),
        validate=_validate_search,
        query_paths=((),),
        removed_config_keys={
            "max_results": "max_results",
            "sort_by": "sortBy",
            "sort_order": "sortOrder",
        },
    )

    def __init__(
        self,
        executor: AcademicHttpExecutor,
        *,
        api_url: str = _DEFAULT_API_URL,
        query_fields: Sequence[str] = ("ti", "abs"),
    ) -> None:
        self._executor = executor
        self._api_url = api_url
        self._query_fields = tuple(query_fields)

    def _search_params(self, query: str, options: PreparedOptions) -> NativeOptions:
        compiled = _compile_query(query, self._query_fields)
        return compose_parameters({"search_query": compiled}, options.values)

    def validate_query(self, operation: str, target: str, options: PreparedOptions) -> None:
        try:
            params = self._search_params(target, options)
        except ProtocolFailure:
            # A literal the compiler cannot represent remains a provider failure.
            return
        validate_query_params(self._api_url, params)

    async def _request_feed(self, query: str, options: PreparedOptions) -> ET.Element:
        try:
            return await self._executor.request_xml(
                "GET",
                self._api_url,
                stage="paper_search",
                params=self._search_params(query, options),
                private_options=options.private,
                response_diagnostics=_response_diagnostics,
            )
        except httpx.InvalidURL:
            failure = protocol_failure("arxiv", "request URL could not be constructed")
        except ET.ParseError as exc:
            failure = _xml_decode_failure()
            if not options.private:
                raise failure from exc
        # Do not retain a URL or reflected XML detail in the exception context.
        raise failure

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[PaperSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        root = await self._request_feed(query, options)
        _validate_response_root(root)
        entries = root.findall(f"{{{_ATOM}}}entry")
        counts = CandidateCounts(len(entries))
        hits: list[PaperSearchHit] = []
        for entry in entries:
            mapped = self._map_entry(entry)
            if mapped is None:
                reject_item(self.name, "missing_required_field")
                counts.reject("missing_required_field")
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

    def _map_entry(self, entry: ET.Element) -> PaperSearchHit | None:
        raw_id = self._child_text(entry, _ATOM, "id")
        source_id = normalize_arxiv_id(raw_id)
        title = self._clean(self._child_text(entry, _ATOM, "title"))
        if source_id is None or not title:
            return None

        landing_url = raw_id
        pdf_url = ""
        for link in entry.findall(f"{{{_ATOM}}}link"):
            href = (link.get("href") or "").strip()
            if not href:
                continue
            if link.get("rel") == "alternate":
                landing_url = href
            if link.get("title") == "pdf" or link.get("type") == "application/pdf":
                pdf_url = href
        if not landing_url:
            return None

        authors = tuple(
            name
            for author in entry.findall(f"{{{_ATOM}}}author")
            if (name := self._clean(self._child_text(author, _ATOM, "name")))
        )
        topics = tuple(
            term
            for category in entry.findall(f"{{{_ATOM}}}category")
            if (term := (category.get("term") or "").strip())
        )
        return PaperSearchHit(
            source=self.name,
            source_id=source_id,
            title=title,
            authors=authors,
            abstract=self._clean(self._child_text(entry, _ATOM, "summary")),
            doi=normalize_doi(self._child_text(entry, _ARXIV, "doi")) or "",
            arxiv_id=source_id,
            published_date=parse_iso_date(self._child_text(entry, _ATOM, "published")),
            updated_date=parse_iso_date(self._child_text(entry, _ATOM, "updated")),
            url=landing_url,
            pdf_url=pdf_url,
            topics=topics,
        )

    @staticmethod
    def _child_text(parent: ET.Element, namespace: str, name: str) -> str:
        child = parent.find(f"{{{namespace}}}{name}")
        return child.text if child is not None and child.text is not None else ""

    @staticmethod
    def _clean(value: str) -> str:
        return " ".join(value.split())
