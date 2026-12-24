"""Search workflow orchestration."""

import asyncio
import logging
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Literal, TypeAlias

from ..academic.aggregator import PaperAggregator
from ..contracts.execution import (
    AcademicSearchProvider,
    AgentInvocation,
    KeywordSearchProvider,
    LLMInvocation,
    OAResolver,
)
from ..contracts.options import PreparedOptions
from ..contracts.results import KeywordSearchHit, PaperSearchHit, SearchRecord
from ..errors import ErrorCode, ExecutionFailure, InputFailure, ParserFailure
from ..llm.stages import LLMStages
from ..llm_search_parser import parse_search_markdown
from ..models import SearchRequest
from ..observability import elapsed_ms, log_event, search_invocation_context, target_url_for_log
from ..observability.diagnostics import (
    CandidateCounts,
    diagnostic_fields_from_failure,
    safe_failure_reason,
)
from ..observability.request_ids import validate_request_id
from ..paper_search_parser import parse_paper_markdown
from ..search_result_urls import InvalidSearchResultRedirect, unwrap_search_result_url
from ..storage.result_writer import ResultWriter
from ..storage.url_store import URLStore
from ..url_normalization import NormalizedURL, normalize_url
from .paper import finalize_paper_hits, run_academic_provider
from .search_plan import (
    AcademicCall,
    AgentCall,
    LLMCall,
    SearchCall,
    SearchKey,
    WebCall,
    build_catalog,
    prepare_plan,
)


@dataclass(frozen=True, slots=True, repr=False)
class _StagedKeyword:
    url: NormalizedURL
    abstract: str
    provider: str
    raw_content: str = ""
    content: str = ""


@dataclass(frozen=True, slots=True)
class WebBatch:
    key: SearchKey
    ordinal: int
    hits: tuple[_StagedKeyword, ...] = field(repr=False)


@dataclass(frozen=True, slots=True)
class PaperBatch:
    key: SearchKey
    ordinal: int
    hits: tuple[PaperSearchHit, ...] = field(repr=False)


@dataclass(frozen=True, slots=True)
class CallFailure:
    key: SearchKey
    ordinal: int
    reason: str


_CallOutcome: TypeAlias = WebBatch | PaperBatch | CallFailure


class _InvalidKeywordHit(TypeError):
    """A provider returned a hit outside the Web contract."""


def _search_failure_reason(exc: BaseException) -> str:
    return "invalid_markdown" if isinstance(exc, ParserFailure) else safe_failure_reason(exc)


def _usable_keyword_body(text: str) -> str:
    """Keep the original body only if Fetch can send it to the LLM."""
    if not text.strip():
        return ""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return ""
    return text


def _parse_text_batch(
    call: LLMCall | AgentCall, markdown: str, kind: Literal["llm", "agent"]
) -> WebBatch | PaperBatch:
    if not isinstance(markdown, str):
        raise ParserFailure("Search response must be text")
    if call.key.interface == "academic":
        papers = parse_paper_markdown(markdown, provider=call.key.provider, source_kind=kind)
        return PaperBatch(call.key, call.ordinal, tuple(papers))

    # Model URLs are normalized by the parser. Only API hits use redirect rules.
    records = parse_search_markdown(markdown)
    return WebBatch(
        call.key,
        call.ordinal,
        tuple(_StagedKeyword(row.url, row.abstract, call.key.provider) for row in records),
    )


class SearchOrchestrator:
    def __init__(
        self,
        *,
        keyword_providers: Sequence[KeywordSearchProvider],
        llm_invocations: Sequence[LLMInvocation],
        stages: LLMStages,
        store: URLStore,
        result_writer: ResultWriter,
        academic_providers: Sequence[AcademicSearchProvider] = (),
        llm_protocols: Mapping[str, tuple[str, str]] | None = None,
        agent_invocations: Sequence[AgentInvocation] = (),
        academic_llm_invocations: Sequence[LLMInvocation] = (),
        academic_agent_invocations: Sequence[AgentInvocation] = (),
        provider_order: Sequence[str] = (),
        paper_aggregator: PaperAggregator | None = None,
        paper_resolver: OAResolver | None = None,
        logger: logging.Logger | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._catalog = build_catalog(
            web_providers=keyword_providers,
            academic_providers=academic_providers,
            llm_invocations=llm_invocations,
            agent_invocations=agent_invocations,
            academic_llm_invocations=academic_llm_invocations,
            academic_agent_invocations=academic_agent_invocations,
            provider_order=provider_order,
            llm_protocols=llm_protocols,
        )
        self._stages = stages
        self._store = store
        self._result_writer = result_writer
        academic_names = tuple(key.provider for key in self._catalog.academic)
        self._paper_aggregator = paper_aggregator or PaperAggregator(academic_names)
        self._paper_resolver = paper_resolver
        self._logger = logger or logging.getLogger(__name__)
        self._monotonic = monotonic

    async def search(self, request: SearchRequest, *, request_id: str) -> str:
        """Collect a validated request before admitting hits and publishing a single file."""
        validate_request_id(request_id)
        plan = prepare_plan(request, self._catalog)
        for key, ordinal in plan.skipped:
            with search_invocation_context(key.provider, key.interface, ordinal):
                log_event(
                    self._logger,
                    logging.DEBUG,
                    "search_call_skipped",
                    reason="input_incompatible",
                    exc_info=False,
                )
        batches = await self._collect_calls(plan.require_calls())
        ordered_urls = await self._admit_web_hits(
            hit for batch in batches if isinstance(batch, WebBatch) for hit in batch.hits
        )
        paper_hits = [
            hit for batch in batches if isinstance(batch, PaperBatch) for hit in batch.hits
        ]
        papers = await finalize_paper_hits(
            paper_hits,
            aggregator=self._paper_aggregator,
            resolver=self._paper_resolver,
            store=self._store,
        )
        landings = {paper.url for paper in papers}
        records = [self._record_from_store(url) for url in ordered_urls if url not in landings]
        path = self._result_writer.write_mixed_results(records, papers, request_id=request_id)
        log_event(
            self._logger,
            logging.DEBUG,
            "results_written",
            kind="search",
            path=str(path),
            results=len(records) + len(papers),
        )
        return str(path)

    async def _admit_web_hits(self, hits: Iterable[_StagedKeyword]) -> list[NormalizedURL]:
        """A duplicate can still contribute the first usable body for Fetch."""
        ordered_urls: list[NormalizedURL] = []
        seen: set[NormalizedURL] = set()
        for staged in hits:
            if staged.raw_content or staged.content:
                await self._store.admit_candidate(
                    staged.url,
                    staged.abstract,
                    raw_content=staged.raw_content,
                    content=staged.content,
                )
            else:
                self._store.admit(staged.url, staged.abstract)
            if staged.url not in seen:
                seen.add(staged.url)
                ordered_urls.append(staged.url)
            else:
                log_event(
                    self._logger,
                    logging.DEBUG,
                    "candidate_rejected",
                    provider=staged.provider,
                    url=target_url_for_log(str(staged.url)),
                    reason="duplicate",
                )
        return ordered_urls

    async def _collect_calls(
        self, calls: Sequence[SearchCall]
    ) -> tuple[WebBatch | PaperBatch, ...]:
        """Observe defects immediately, then reduce successful batches in plan order."""
        tasks: list[asyncio.Task[_CallOutcome]] = []
        try:
            for call in calls:
                tasks.append(self._schedule_call(call))
            for completed in asyncio.as_completed(tasks):
                await completed
        except BaseException:
            for task in tasks:
                if not task.done() and not task.cancelling():
                    task.cancel()
            cleanup = asyncio.gather(*tasks, return_exceptions=True)
            while not cleanup.done():
                # A second cancellation must not interrupt provider cleanup or replace the cause.
                with suppress(asyncio.CancelledError):
                    await asyncio.shield(cleanup)
            raise

        outcomes = (task.result() for task in tasks)
        batches = tuple(outcome for outcome in outcomes if not isinstance(outcome, CallFailure))
        if not batches:
            raise ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "All search providers failed")
        return batches

    def _schedule_call(self, call: SearchCall) -> asyncio.Task[_CallOutcome]:
        # Task creation and callback registration each capture the current context.
        with search_invocation_context(call.key.provider, call.key.interface, call.ordinal):
            work = self._run_call(call)
            try:
                task = asyncio.create_task(work)
            except BaseException:
                work.close()
                raise
            task.add_done_callback(self._log_call_finished)
            return task

    def _log_call_finished(self, task: asyncio.Task[_CallOutcome]) -> None:
        # A callback also covers a task cancelled before its coroutine first runs.
        fields: dict[str, object] = {}
        if task.cancelled():
            outcome = "cancelled"
        elif task.exception() is not None:
            outcome = "failure"
            fields["reason"] = "coordinator_error"
        else:
            result = task.result()
            if isinstance(result, CallFailure):
                outcome = "failure"
                fields["reason"] = result.reason
            else:
                outcome = "success" if result.hits else "empty"
                fields["results"] = len(result.hits)
        log_event(
            self._logger,
            logging.DEBUG,
            "search_call_finished",
            exc_info=False,
            outcome=outcome,
            **fields,
        )

    async def _run_call(self, call: SearchCall) -> _CallOutcome:
        """Stage one complete invocation without admission, enrichment, or publication."""
        try:
            if isinstance(call, AcademicCall):
                papers = await run_academic_provider(
                    call.provider,
                    call.binding.query,
                    call.binding.options,
                    logger=self._logger,
                    monotonic=self._monotonic,
                )
                return PaperBatch(call.key, call.ordinal, tuple(papers))
            if isinstance(call, WebCall):
                hits = await self._run_keyword_pipeline(
                    call.provider, call.binding.query, call.binding.options
                )
                return WebBatch(call.key, call.ordinal, tuple(hits))
            return await self._run_text_pipeline(call)
        except ExecutionFailure as exc:
            return CallFailure(call.key, call.ordinal, _search_failure_reason(exc))

    async def _run_text_pipeline(self, call: LLMCall | AgentCall) -> WebBatch | PaperBatch:
        invocation = call.invocation
        kind: Literal["llm", "agent"] = "llm" if isinstance(call, LLMCall) else "agent"
        started = self._monotonic()
        log_event(
            self._logger,
            logging.DEBUG,
            "provider_started",
            provider=invocation.provider,
            stage=f"{kind}_search",
            model=invocation.diagnostic_model,
        )
        try:
            if isinstance(call, LLMCall):
                markdown = await self._stages.llm_search_markdown(
                    call.invocation, call.question, call.key.interface
                )
            else:
                markdown = await self._stages.agent_search_markdown(
                    call.invocation, call.question, call.key.interface
                )
        except (asyncio.CancelledError, ExecutionFailure) as exc:
            self._log_text_provider_failure(invocation, f"{kind}_search", started, exc)
            raise
        except Exception as exc:
            self._log_text_provider_failure(invocation, f"{kind}_search", started, exc)
            raise ExecutionFailure(
                ErrorCode.ALL_PROVIDERS_FAILED,
                f"{'LLM' if kind == 'llm' else 'Agent'} search provider "
                f"{invocation.provider} returned invalid data",
            ) from exc
        try:
            batch = _parse_text_batch(call, markdown, kind)
        except ParserFailure as exc:
            self._log_text_provider_failure(invocation, f"{kind}_search", started, exc)
            raise
        log_event(
            self._logger,
            logging.DEBUG,
            "provider_completed",
            provider=invocation.provider,
            stage=f"{kind}_search",
            model=invocation.diagnostic_model,
            output_chars=len(markdown),
            results=len(batch.hits),
            elapsed_ms=elapsed_ms(self._monotonic, started),
        )
        return batch

    def _log_text_provider_failure(
        self,
        invocation: LLMInvocation | AgentInvocation,
        stage: str,
        started: float,
        exc: BaseException,
    ) -> None:
        private = (
            invocation.private
            if isinstance(invocation, LLMInvocation)
            else invocation.model_supplied
        )
        log_event(
            self._logger,
            logging.DEBUG,
            "provider_failed",
            provider=invocation.provider,
            model=invocation.diagnostic_model,
            stage=stage,
            error_type=type(exc).__name__,
            reason=_search_failure_reason(exc),
            elapsed_ms=elapsed_ms(self._monotonic, started),
            exc_info=False,
            **diagnostic_fields_from_failure(exc, private_options=private),
        )

    async def _run_keyword_pipeline(
        self,
        provider: KeywordSearchProvider,
        query: str,
        effective_options: PreparedOptions | None,
    ) -> list[_StagedKeyword]:
        started = self._monotonic()
        log_event(
            self._logger,
            logging.DEBUG,
            "provider_started",
            provider=provider.name,
            stage="search",
        )
        private = effective_options is not None and effective_options.private
        try:
            if effective_options is None:
                hits = await provider.search(query)
            else:
                hits = await provider.search(query, effective_options=effective_options)
            if not isinstance(hits, list):
                raise TypeError("provider search result must be a list")
        except (asyncio.CancelledError, ExecutionFailure) as exc:
            self._log_provider_failure(
                provider.name, "search", started, exc, private_options=private
            )
            raise
        except Exception as exc:
            self._log_provider_failure(
                provider.name, "search", started, exc, private_options=private
            )
            raise ExecutionFailure(
                ErrorCode.ALL_PROVIDERS_FAILED,
                f"Keyword provider {provider.name} returned invalid data",
            ) from exc

        counts = CandidateCounts(len(hits))
        staged: list[_StagedKeyword] = []
        try:
            for hit in hits:
                staged_hit = self._stage_keyword_hit(hit, provider=provider.name, counts=counts)
                if staged_hit is not None:
                    counts.accept()
                    staged.append(staged_hit)
        except asyncio.CancelledError as exc:
            self._log_provider_failure(
                provider.name, "hit_staging", started, exc, private_options=private
            )
            raise
        except (_InvalidKeywordHit, InputFailure) as exc:
            self._log_provider_failure(
                provider.name, "hit_staging", started, exc, private_options=private
            )
            raise ExecutionFailure(
                ErrorCode.ALL_PROVIDERS_FAILED,
                f"Keyword provider {provider.name} returned invalid data",
            ) from exc
        finally:
            log_event(
                self._logger,
                logging.DEBUG,
                "provider_candidates_summary",
                provider=provider.name,
                phase="staging",
                exc_info=False,
                **counts.as_fields(),
            )

        log_event(
            self._logger,
            logging.DEBUG,
            "provider_completed",
            provider=provider.name,
            stage="search",
            hits=len(hits),
            results=len(staged),
            elapsed_ms=elapsed_ms(self._monotonic, started),
        )
        return staged

    def _stage_keyword_hit(
        self,
        hit: KeywordSearchHit,
        *,
        provider: str,
        counts: CandidateCounts,
    ) -> _StagedKeyword | None:
        if not isinstance(hit, KeywordSearchHit):
            counts.reject("invalid_record")
            raise _InvalidKeywordHit("keyword hit has invalid type")
        for value in (hit.url, hit.title, hit.snippet, hit.raw_content, hit.content):
            if not isinstance(value, str):
                counts.reject("invalid_record")
                raise _InvalidKeywordHit("keyword hit fields must be strings")

        try:
            result_url = unwrap_search_result_url(hit.url)
        except InvalidSearchResultRedirect:
            counts.reject("recognized_invalid_redirect")
            log_event(
                self._logger,
                logging.DEBUG,
                "candidate_rejected",
                provider=provider,
                reason="recognized_invalid_redirect",
            )
            return None
        if result_url != hit.url:
            counts.record_rewrite()
        abstract = hit.snippet.strip() or hit.title.strip()
        if not abstract:
            counts.reject("empty_abstract")
            try:
                logged_url = target_url_for_log(str(normalize_url(result_url)))
            except InputFailure:
                logged_url = target_url_for_log(result_url)
            log_event(
                self._logger,
                logging.DEBUG,
                "candidate_rejected",
                provider=provider,
                url=logged_url,
                reason="empty_abstract",
            )
            return None
        try:
            url = normalize_url(result_url)
        except InputFailure:
            counts.reject("invalid_url")
            raise
        log_event(
            self._logger,
            logging.DEBUG,
            "candidate_accepted",
            provider=provider,
            url=target_url_for_log(str(url)),
            abstract_chars=len(abstract),
        )
        return _StagedKeyword(
            url=url,
            abstract=abstract,
            provider=provider,
            raw_content=_usable_keyword_body(hit.raw_content),
            content=_usable_keyword_body(hit.content),
        )

    def _log_provider_failure(
        self,
        provider: str,
        stage: str,
        started: float,
        exc: BaseException,
        *,
        private_options: bool,
    ) -> None:
        log_event(
            self._logger,
            logging.DEBUG,
            "provider_failed",
            provider=provider,
            stage=stage,
            error_type=type(exc).__name__,
            elapsed_ms=elapsed_ms(self._monotonic, started),
            reason=safe_failure_reason(exc),
            exc_info=False,
            **diagnostic_fields_from_failure(exc, private_options=private_options),
        )

    def _record_from_store(self, url: NormalizedURL) -> SearchRecord:
        record = self._store.get(url)
        if record is None:
            raise RuntimeError("committed URL disappeared from store")
        return SearchRecord(record.url, record.abstract)
