"""alphaXiv academic Search with independent lookup and discovery tools."""

import asyncio
import logging
import re
import time
from contextlib import nullcontext, suppress
from dataclasses import dataclass, replace
from datetime import date
from typing import Literal

from ...contracts.inputs import BoundSearch, SearchInputs
from ...contracts.options import (
    NativeOptions,
    OperationPolicy,
    OptionError,
    PreparedOptions,
    compose_parameters,
)
from ...contracts.results import PaperSearchHit
from ...credentials.rate_limit import transfer_initial_rate_budget
from ...errors import ExecutionFailure, ProtocolFailure
from ...observability import SecretValue, log_event, seconds_to_ms
from ...observability.diagnostics import (
    best_effort_diagnostics,
    diagnostic_fields_from_failure,
    safe_failure_reason,
)
from .._alphaxiv_mcp import call_tool
from .._alphaxiv_url import paper_id
from ..http import HttpExecutor
from ..native.paper_common import (
    SEARCH_RESPONSE_CONTROLS,
    map_paper_candidates,
    parse_iso_date,
    protocol_failure,
)

_LOGGER = logging.getLogger(__name__)
_SearchTool = Literal["discover_papers", "lookup_paper"]
_NO_LOOKUP_MATCH = (
    "No candidates found in the alphaXiv index. Supply a full title or a paper URL; "
    "the paper may not be indexed."
)
_ROW = re.compile(r"^(?:[1-9][0-9]*\.[ \t]+)?\[ID=[^\]\s]+\][ \t]+", re.MULTILINE)
_HEADING = re.compile(r"\*\*(.*?)\*\* \(([^()\s]*)\)", re.DOTALL)
_PUBLICATION = re.compile(r"\. Published ([0-9]{4}-[0-9]{2}-[0-9]{2})\b")
_BAD_QUERY = re.compile(r"[^A-Za-z0-9._~!$&'*+,;=:@/?%-]|%(?![0-9a-fA-F]{2})")
_OPAQUE_LANDING = re.compile(r"https?://(?:www\.)?alphaxiv\.org/abs/([A-Za-z0-9_-]*)")

# Compare only control names canonically. Native discovery arguments retain their spelling.
_CONTROLS = frozenset(
    {
        "query",
        "queries",
        "keywords",
        "question",
        "url",
        "fulltext",
        "tool",
        "tools",
        "toolname",
        "toolchoice",
        "name",
        "arguments",
        "lookuppaper",
        "discoverpapers",
        "getpapercontent",
        "jsonrpc",
        "id",
        "method",
        "params",
        "result",
        "error",
        "meta",
        "protocol",
        "protocolversion",
        "session",
        "sessionid",
        "accept",
        "contenttype",
        "mcpprotocolversion",
        "mcpsessionid",
        "mcpmethod",
        "mcpname",
    }
)


def _bound(fields: NativeOptions, key: str) -> date | None:
    if key not in fields:
        return None
    value = fields[key]
    parsed = parse_iso_date(value)
    if parsed is None or parsed.isoformat() != value:
        raise OptionError("Expected a publication date in YYYY-MM-DD format")
    return parsed


def _validate_discovery(fields: NativeOptions) -> None:
    for field in fields:
        if "".join(char for char in field.casefold() if char.isalnum()) in _CONTROLS:
            raise OptionError("Protected alphaXiv option")
    if "difficulty" in fields:
        effort = fields["difficulty"]
        if isinstance(effort, bool) or not isinstance(effort, int | float) or not 1 <= effort <= 10:
            raise OptionError("Expected a difficulty between 1 and 10")
    if "prioritize" in fields and fields["prioritize"] not in (
        "default",
        "historical",
        "recency",
        "popular",
    ):
        raise OptionError("Invalid alphaXiv priority")
    after = _bound(fields, "published_after")
    before = _bound(fields, "published_before")
    if after and before and after > before:
        raise OptionError("Reversed publication range")


@dataclass(frozen=True)
class _Paper:
    title: str
    url: str
    published: date | None = None


def _papers(tool: _SearchTool, text: str) -> list[object]:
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


def _failure_fields(failure: ExecutionFailure) -> dict[str, object]:
    fields = diagnostic_fields_from_failure(failure, private_options=True)
    safe = best_effort_diagnostics(lambda: failure.diagnostics, private_options=True)
    if safe_failure_reason(failure) == "rate_limit_wait_timeout":
        fields["category"] = "timeout"
    else:
        fallback = "protocol" if isinstance(failure, ProtocolFailure) else "transport"
        fields["category"] = safe.get("category", fallback)
    return fields


class AlphaXivProvider:
    name = "alphaxiv"
    search_policy = OperationPolicy(
        protected=SEARCH_RESPONSE_CONTROLS,
        validate=_validate_discovery,
        required_defaults=("difficulty",),
    )

    @staticmethod
    def bind_search(
        inputs: SearchInputs, options: PreparedOptions | None, policy: OperationPolicy | None
    ) -> BoundSearch | None:
        if options is None:
            raise OptionError("Missing alphaXiv search options")
        if inputs.terms is None:
            return None
        return BoundSearch(
            inputs.terms,
            replace(options, keywords=inputs.keywords, goal=inputs.question, private=True),
        )

    def __init__(self, executor: HttpExecutor, *, api_url: str, api_key: SecretValue) -> None:
        self._executor = executor
        self._api_url = api_url
        self._secret = api_key

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[PaperSearchHit]:
        if effective_options is None or self.search_policy.missing_default(
            effective_options.values
        ):
            raise OptionError("Missing alphaXiv search options")
        if effective_options.goal is None:
            return await self._search_branch("lookup_paper", {"query": query})
        if not effective_options.keywords:
            raise OptionError("Missing alphaXiv discovery keywords")
        discovery = compose_parameters(
            {"keywords": list(effective_options.keywords), "question": effective_options.goal},
            effective_options.values,
        )
        return await self._combined(discovery, {"query": query})

    async def _combined(
        self, discovery: NativeOptions, lookup: NativeOptions
    ) -> list[PaperSearchHit]:
        first_permit = transfer_initial_rate_budget()

        async def settle(
            tool: _SearchTool, arguments: NativeOptions
        ) -> tuple[list[PaperSearchHit] | ExecutionFailure, int]:
            start = time.monotonic()
            try:
                with first_permit if tool == "discover_papers" else nullcontext():
                    result = await self._search_branch(tool, arguments)
            except ExecutionFailure as failure:
                return failure, seconds_to_ms(time.monotonic() - start)
            return result, seconds_to_ms(time.monotonic() - start)

        tasks = {
            "discover_papers": asyncio.create_task(settle("discover_papers", discovery)),
            "lookup_paper": asyncio.create_task(settle("lookup_paper", lookup)),
        }
        try:
            for finished in asyncio.as_completed(tasks.values()):
                await finished
        except BaseException:
            for task in tasks.values():
                if not task.done() and not task.cancelling():
                    task.cancel()
            cleanup = asyncio.gather(*tasks.values(), return_exceptions=True)
            while not cleanup.done():
                with suppress(asyncio.CancelledError):
                    await asyncio.shield(cleanup)
            raise

        # Reduce in tool order. An empty list also counts as a completed branch.
        primary, _ = tasks["discover_papers"].result()
        secondary, _ = tasks["lookup_paper"].result()
        if isinstance(primary, ExecutionFailure) and isinstance(secondary, ExecutionFailure):
            raise protocol_failure(
                self.name,
                "both search tools failed",
                reason=safe_failure_reason(primary),
                diagnostics=_failure_fields(primary),
            )
        hits: list[PaperSearchHit] = []
        for branch, task in tasks.items():
            outcome, elapsed = task.result()
            if isinstance(outcome, ExecutionFailure):
                log_event(
                    _LOGGER,
                    logging.WARNING,
                    "provider_partial_failure",
                    provider=self.name,
                    stage="paper_search",
                    branch=branch,
                    reason=safe_failure_reason(outcome),
                    error_type=type(outcome).__name__,
                    elapsed_ms=elapsed,
                    exc_info=False,
                    **_failure_fields(outcome),
                )
            else:
                hits.extend(outcome)
        return hits

    async def _search_branch(
        self, tool: _SearchTool, arguments: NativeOptions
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
