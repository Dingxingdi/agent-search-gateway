"""Small Agent fixtures with real prompt, parser, store and writer boundaries."""

import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import date
from pathlib import Path

from agent_search_gateway.academic.aggregator import PaperAggregator
from agent_search_gateway.contracts.execution import (
    AcademicSearchProvider,
    AgentInvocation,
    AgentTextRunner,
    ChatMessage,
    LLMInvocation,
    OAResolver,
)
from agent_search_gateway.contracts.options import PreparedOptions
from agent_search_gateway.contracts.results import PaperSearchHit
from agent_search_gateway.orchestrators.search import SearchOrchestrator
from agent_search_gateway.storage.result_writer import ResultWriter
from agent_search_gateway.storage.url_store import URLStore
from tests.support.fakes import FakeAcademicSearchProvider
from tests.support.llm_stages import make_llm_stages

VALID_BLOCK = """## Paper
Title: Example Paper
Authors: Alice Example; Bob Example
Abstract: Example abstract.
DOI: 10.1000/EXAMPLE
arXiv: 2401.12345v2
Published: 2024-01-02
Updated: 2024-02-03
URL: https://EXAMPLE.com/paper
PDF: https://example.com/paper.pdf
Venue: ExampleConf
Topics: Machine Learning; AI
Citations: 17
Open Access: true
OA Status: gold
License: cc-by"""


def web_markdown(url: str = "https://example.test/web", abstract: str = "Agent result") -> str:
    return f"## Result\nURL: {url}\nAbstract: {abstract}\n"


def shared_paper() -> PaperSearchHit:
    return PaperSearchHit(
        source="crossref",
        source_id="10.1000/shared",
        title="Shared Paper",
        authors=("Alice Example",),
        abstract="Paper abstract",
        doi="10.1000/shared",
        published_date=date(2024, 1, 2),
        url="https://example.test/paper",
        venue="ExampleConf",
        topics=("AI",),
        citation_count=7,
    )


_SHARED_IDENTIFIERS = {
    "doi": "10.1000/shared",
    "arxiv_id": "",
    "semantic_scholar_id": "",
    "openalex_id": "",
    "dblp_key": "",
    "core_id": "",
}
SHARED_PAPER_ROW: dict[str, object] = {
    "type": "paper",
    "title": "Shared Paper",
    "authors": ["Alice Example"],
    "abstract": "Paper abstract",
    "identifiers": _SHARED_IDENTIFIERS,
    "published_date": "2024-01-02",
    "updated_date": None,
    "url": "https://example.test/paper",
    "pdf_url": None,
    "venue": "ExampleConf",
    "topics": ["AI"],
    "citation_counts": {"crossref": 7},
    "is_open_access": None,
    "oa_status": "",
    "license": "",
    "sources": ["crossref"],
}
MERGED_PAPER_ROW: dict[str, object] = {
    **SHARED_PAPER_ROW,
    "sources": ["crossref", "openalex"],
    "identifiers": {**_SHARED_IDENTIFIERS, "openalex_id": "W1"},
    "citation_counts": {"crossref": 7, "openalex": 7},
}


class WaitingAcademicProvider(FakeAcademicSearchProvider):
    def __init__(self, wait: Callable[[], Awaitable[object]]) -> None:
        super().__init__("crossref", [shared_paper()])
        self.wait = wait

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[PaperSearchHit]:
        result = await super().search(query, effective_options=effective_options)
        await self.wait()
        return result


class RecordingRunner:
    def __init__(self, text: str | None = None, *, failure: Exception | None = None) -> None:
        self.text = web_markdown() if text is None else text
        self.failure = failure
        self.calls: list[tuple[str | None, Sequence[ChatMessage]]] = []

    async def __call__(self, model: str | None, messages: Sequence[ChatMessage]) -> str:
        self.calls.append((model, tuple(messages)))
        if self.failure is not None:
            raise self.failure
        return self.text


def agent_orchestrator(
    directory: Path,
    invocations: Sequence[AgentInvocation],
    runners: Mapping[str, AgentTextRunner],
    *,
    store: URLStore | None = None,
    academic_providers: Sequence[AcademicSearchProvider] = (),
    aggregator: PaperAggregator | None = None,
    resolver: OAResolver | None = None,
    logger: logging.Logger | None = None,
) -> SearchOrchestrator:
    fallback = LLMInvocation("unused-fetch", "fetch-model")
    stages = make_llm_stages(
        {},
        judge=fallback,
        safety=fallback,
        content_clean=fallback,
        focus_summary=fallback,
        agent_runners=runners,
        logger=logger,
    )
    return SearchOrchestrator(
        keyword_providers=(),
        llm_invocations=(),
        agent_invocations=invocations,
        stages=stages,
        store=store if store is not None else URLStore(),
        result_writer=ResultWriter(directory),
        academic_providers=academic_providers,
        paper_aggregator=aggregator,
        paper_resolver=resolver,
        logger=logger,
    )
