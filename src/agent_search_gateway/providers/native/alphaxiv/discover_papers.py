"""Discover papers from a keyword list and the original question."""

from dataclasses import replace
from datetime import date

from ....contracts.inputs import BoundSearch, SearchInputs
from ....contracts.options import (
    NativeOptions,
    OperationPolicy,
    OptionError,
    PreparedOptions,
    compose_parameters,
    resolve_options,
)
from ....contracts.results import PaperSearchHit
from ..paper_common import SEARCH_RESPONSE_CONTROLS, parse_iso_date
from .common import AlphaXivSearchClient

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


class DiscoverPapers(AlphaXivSearchClient):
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
        if inputs.terms is None or not inputs.keywords or inputs.question is None:
            return None
        return BoundSearch(
            inputs.terms,
            replace(options, keywords=inputs.keywords, goal=inputs.question, private=True),
        )

    @classmethod
    def arguments(cls, options: PreparedOptions) -> NativeOptions:
        if not options.keywords or options.goal is None:
            raise OptionError("Missing alphaXiv discovery inputs")
        return compose_parameters(
            {"keywords": list(options.keywords), "question": options.goal},
            resolve_options(cls.search_policy, options.values, {}),
        )

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[PaperSearchHit]:
        if effective_options is None:
            raise OptionError("Missing alphaXiv search options")
        return await self._search_branch("discover_papers", self.arguments(effective_options))
