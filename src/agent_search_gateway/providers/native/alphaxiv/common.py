"""Shared alphaXiv paper list parsing and mapping."""

import logging
import re
from dataclasses import dataclass
from datetime import date
from typing import Literal

from ....contracts.options import NativeOptions
from ....contracts.results import PaperSearchHit
from ....observability import SecretValue
from ...http import HttpExecutor
from ..paper_common import map_paper_candidates, parse_iso_date, protocol_failure
from .transport import call_tool
from .urls import paper_id

_LOGGER = logging.getLogger(__name__)
SearchTool = Literal["discover_papers", "lookup_paper"]
_NO_LOOKUP_MATCH = (
    "No candidates found in the alphaXiv index. Supply a full title or a paper URL; "
    "the paper may not be indexed."
)
_ROW = re.compile(r"^(?:[1-9][0-9]*\.[ \t]+)?\[ID=[^\]\s]+\][ \t]+", re.MULTILINE)
_HEADING = re.compile(r"\*\*(.*?)\*\* \(([^()\s]*)\)", re.DOTALL)
_PUBLICATION = re.compile(r"\. Published ([0-9]{4}-[0-9]{2}-[0-9]{2})\b")
_BAD_QUERY = re.compile(r"[^A-Za-z0-9._~!$&'*+,;=:@/?%-]|%(?![0-9a-fA-F]{2})")
_OPAQUE_LANDING = re.compile(r"https?://(?:www\.)?alphaxiv\.org/abs/([A-Za-z0-9_-]*)")


@dataclass(frozen=True)
class _Paper:
    title: str
    url: str
    published: date | None = None


def _papers(tool: SearchTool, text: str) -> list[object]:
    if tool == "lookup_paper" and text == _NO_LOOKUP_MATCH:
        return []

    # Split on handles, not newlines. Both titles and organization lists can wrap.
    prefix, *rows = _ROW.split(text.strip())
    if prefix:
        intro = prefix.strip()
        known = intro.startswith("No exact title match.") or (
            intro.startswith("Candidates ") and "Exact title matches are " in intro
        )
        if tool != "lookup_paper" or not known or len(intro.splitlines()) != 1:
            raise protocol_failure(
                "alphaxiv", "unknown paper list", reason="invalid_results_envelope"
            )

    # A recognized list can consist entirely of rejected rows. A handle alone
    # is insufficient evidence that an unknown response is a result list.
    if not rows or not (prefix or any(row.startswith("**") for row in rows)):
        raise protocol_failure("alphaxiv", "invalid paper list", reason="invalid_results_envelope")

    entries: list[object] = []
    for row in rows:
        heading = _HEADING.match(row)
        if not heading:
            entries.append(None)
            continue
        suffix = row[heading.end() :].strip()
        published = None
        if tool == "discover_papers":
            # Only the date is bibliographic. The rest is organizations, votes, views and preview.
            publication = _PUBLICATION.match(suffix)
            if not publication:
                entries.append(None)
                continue
            published = parse_iso_date(publication[1])
        elif suffix not in ("", "— exact title match"):
            entries.append(None)
            continue
        title = " ".join(heading[1].split())
        entries.append(_Paper(title, heading[2], published))
    return entries


def _map_paper(item: object) -> tuple[PaperSearchHit | None, str]:
    if not isinstance(item, _Paper):
        return None, "invalid_record_shape"
    if not item.title:
        return None, "missing_title"
    # Discovery links carry query metadata. Only the landing path identifies the paper.
    landing, separator, query = item.url.partition("?")
    if "#" in item.url or (separator and (not query or _BAD_QUERY.search(query))):
        return None, "invalid_url"
    arxiv_id = paper_id(landing, landing_only=True)
    if arxiv_id:
        identity = arxiv_id
    else:
        # An alphaXiv-only link can supply a source ID, never an arXiv identity.
        match = _OPAQUE_LANDING.fullmatch(landing)
        if not match:
            return None, "invalid_url"
        identity = match[1]
        if not any(char.isalpha() for char in identity):
            return None, "missing_source_id"
    return PaperSearchHit(
        source="alphaxiv",
        source_id=identity,
        title=item.title,
        url=item.url,
        arxiv_id=arxiv_id or "",
        published_date=item.published,
    ), ""


class AlphaXivSearchClient:
    name = "alphaxiv"

    def __init__(self, executor: HttpExecutor, *, api_url: str, api_key: SecretValue) -> None:
        self._executor = executor
        self._api_url = api_url
        self._secret = api_key

    async def _search_branch(
        self, tool: SearchTool, arguments: NativeOptions
    ) -> list[PaperSearchHit]:
        text = await call_tool(
            self._executor,
            api_url=self._api_url,
            secret=self._secret,
            stage="paper_search",
            tool=tool,
            arguments=arguments,
        )
        entries = _papers(tool, text)
        return map_paper_candidates(self.name, entries, _map_paper, logger=_LOGGER)
