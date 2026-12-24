"""Execute independent search calls concurrently, admitting complete batches in plan order."""

import asyncio
import logging
import time
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager, suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Generic, Literal, TypeAlias, TypeVar, cast

from ..academic.aggregator import PaperAggregator
from ..academic.pipeline import finalize_paper_hits, run_academic_provider
from ..contracts.execution import AgentInvocation, KeywordSearchProvider, LLMInvocation, OAResolver
from ..contracts.instances import InstanceKey
from ..contracts.options import PreparedOptions
from ..contracts.requests import SearchRequest
from ..contracts.results import KeywordSearchHit, PaperSearchHit, SearchRecord
from ..errors import ErrorCode, ExecutionFailure, InputFailure, ParserFailure
from ..llm.stages import agent_search_markdown, llm_search_markdown
from ..observability import elapsed_ms, log_event, search_invocation_context, target_url_for_log
from ..observability.diagnostics import (
    CandidateCounts,
    diagnostic_fields_from_failure,
    safe_failure_reason,
)
from ..observability.request_ids import bind_request_id
from ..storage.result_writer import ResultWriter
from ..storage.url_store import URLStore
from ..url_normalization import NormalizedURL, normalize_url
from .paper_parser import parse_paper_markdown
from .plan import (
    AcademicCall,
    AgentCall,
    LLMCall,
    SearchCall,
    SearchPosition,
    WebCall,
    prepare_plan,
)
from .urls import InvalidSearchResultRedirect, unwrap_search_result_url
from .web_parser import parse_search_markdown

if TYPE_CHECKING:
    from ..runtime.bindings import BoundInstance

KeyT = TypeVar("KeyT")
CallT = TypeVar("CallT")
_LOGGER = logging.getLogger(__name__)
GeneratedRecords: TypeAlias = tuple[SearchRecord, ...] | tuple[PaperSearchHit, ...]


def search_failure_reason(exc: BaseException) -> str:
    return "invalid_markdown" if isinstance(exc, ParserFailure) else safe_failure_reason(exc)


async def run_generated(
    call: LLMCall | AgentCall,
    *,
    logger: logging.Logger = _LOGGER,
    monotonic: Callable[[], float] = time.monotonic,
) -> GeneratedRecords:
    """Use only the target, model and interface bound by the plan."""

    async def generate() -> str:
        if isinstance(call, AgentCall):
            return await agent_search_markdown(
                call.runner, call.invocation, call.question, call.interface
            )
        return await llm_search_markdown(
            call.client,
            call.invocation,
            call.question,
            call.interface,
            logger=logger,
            monotonic=monotonic,
        )

    return await generate_records(
        call.invocation, call.interface, generate, logger=logger, monotonic=monotonic
    )


async def generate_records(
    invocation: LLMInvocation | AgentInvocation,
    interface: Literal["web", "academic"],
    generate: Callable[[], Awaitable[str]],
    *,
    logger: logging.Logger,
    monotonic: Callable[[], float],
) -> GeneratedRecords:
    kind: Literal["llm", "agent"] = "llm" if isinstance(invocation, LLMInvocation) else "agent"
    started = monotonic()
    fields = {
        "provider": invocation.provider,
        "stage": f"{kind}_search",
        "model": invocation.diagnostic_model,
    }

    def failed(exc: BaseException) -> None:
        private = (
            invocation.private
            if isinstance(invocation, LLMInvocation)
            else invocation.model_supplied
        )
        log_event(
            logger,
            logging.DEBUG,
            "provider_failed",
            **fields,
            error_type=type(exc).__name__,
            reason=search_failure_reason(exc),
            elapsed_ms=elapsed_ms(monotonic, started),
            exc_info=False,
            **diagnostic_fields_from_failure(exc, private_options=private),
        )

    log_event(logger, logging.DEBUG, "provider_started", exc_info=False, **fields)
    try:
        markdown = await generate()
    except (asyncio.CancelledError, ExecutionFailure) as exc:
        failed(exc)
        raise
    except Exception as exc:
        failed(exc)
        raise ExecutionFailure(
            ErrorCode.ALL_PROVIDERS_FAILED,
            f"{'LLM' if kind == 'llm' else 'Agent'} search provider "
            f"{invocation.provider} returned invalid data",
        ) from exc

    # Parser defects must escape to the coordinator. Only bad Markdown is item-local.
    records: GeneratedRecords
    try:
        if not isinstance(markdown, str):
            raise ParserFailure("Search response must be text")
        if interface == "academic":
            records = tuple(
                parse_paper_markdown(markdown, provider=invocation.provider, source_kind=kind)
            )
        else:
            records = tuple(parse_search_markdown(markdown))
    except ParserFailure as exc:
        failed(exc)
        raise
    log_event(
        logger,
        logging.DEBUG,
        "provider_completed",
        exc_info=False,
        **fields,
        output_chars=len(markdown),
        results=len(records),
        elapsed_ms=elapsed_ms(monotonic, started),
    )
    return records


@dataclass(frozen=True, slots=True, repr=False)
class StagedKeyword:
    url: NormalizedURL
    abstract: str
    provider: str
    raw_content: str = ""
    content: str = ""


@dataclass(frozen=True, slots=True)
class WebBatch(Generic[KeyT]):
    key: KeyT
    ordinal: int
    hits: tuple[StagedKeyword, ...] = field(repr=False)
    position: int | None = None


@dataclass(frozen=True, slots=True)
class PaperBatch(Generic[KeyT]):
    key: KeyT
    ordinal: int
    hits: tuple[PaperSearchHit, ...] = field(repr=False)
    position: int | None = None


@dataclass(frozen=True, slots=True)
class CallFailure(Generic[KeyT]):
    key: KeyT
    ordinal: int
    reason: str
    position: int | None = None


CallOutcome: TypeAlias = WebBatch[KeyT] | PaperBatch[KeyT] | CallFailure[KeyT]


def generated_batch(
    key: KeyT,
    ordinal: int,
    provider: str,
    interface: Literal["web", "academic"],
    records: GeneratedRecords,
    *,
    position: int | None = None,
) -> WebBatch[KeyT] | PaperBatch[KeyT]:
    """Preserve the parser selected for this call, even for an empty batch."""
    if interface == "academic":
        return PaperBatch(key, ordinal, cast(tuple[PaperSearchHit, ...], records), position)
    # Generated URLs are already normalized and do not use native redirect rules.
    web = cast(tuple[SearchRecord, ...], records)
    return WebBatch(
        key,
        ordinal,
        tuple(StagedKeyword(row.url, row.abstract, provider) for row in web),
        position,
    )


class _InvalidKeywordHit(TypeError):
    """A provider returned a hit outside the Web contract."""


def _usable_keyword_body(text: str) -> str:
    """Keep the original body only if Fetch can send it to the LLM."""
    if not text.strip():
        return ""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return ""
    return text


class SearchPipeline(ABC, Generic[CallT, KeyT]):
    """Share staging, dispatch, cleanup and publication across both planning entry points."""

    def __init__(
        self,
        *,
        store: URLStore,
        result_writer: ResultWriter,
        paper_aggregator: PaperAggregator,
        paper_resolver: OAResolver | None,
        logger: logging.Logger,
        monotonic: Callable[[], float],
    ) -> None:
        self._store = store
        self._result_writer = result_writer
        self._paper_aggregator = paper_aggregator
        self._paper_resolver = paper_resolver
        self._logger = logger
        self._monotonic = monotonic

    @abstractmethod
    def _call_context(self, call: CallT) -> AbstractContextManager[None]: ...

    @abstractmethod
    async def _run_call(self, call: CallT) -> CallOutcome[KeyT]: ...

    async def _publish(
        self, batches: Sequence[WebBatch[KeyT] | PaperBatch[KeyT]], *, request_id: str
    ) -> str:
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

    async def _admit_web_hits(self, hits: Iterable[StagedKeyword]) -> list[NormalizedURL]:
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
        self, calls: Sequence[CallT]
    ) -> tuple[WebBatch[KeyT] | PaperBatch[KeyT], ...]:
        """Observe defects immediately, then reduce successful batches in plan order."""
        tasks: list[asyncio.Task[CallOutcome[KeyT]]] = []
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

    def _schedule_call(self, call: CallT) -> asyncio.Task[CallOutcome[KeyT]]:
        # Task creation and callback registration each capture the current context.
        with self._call_context(call):
            work = self._run_call(call)
            try:
                task = asyncio.create_task(work)
            except BaseException:
                work.close()
                raise
            task.add_done_callback(self._log_call_finished)
            return task

    def _log_call_finished(self, task: asyncio.Task[CallOutcome[KeyT]]) -> None:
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

    async def _run_keyword_pipeline(
        self,
        provider: KeywordSearchProvider,
        query: str,
        effective_options: PreparedOptions | None,
    ) -> list[StagedKeyword]:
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
        staged: list[StagedKeyword] = []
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
    ) -> StagedKeyword | None:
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
        return StagedKeyword(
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


class SearchExecutor(SearchPipeline[SearchCall, InstanceKey]):
    """Run eligible calls against their bound targets and publish one result file."""

    def __init__(
        self,
        *,
        search_view: Mapping[InstanceKey, "BoundInstance"],
        store: URLStore,
        result_writer: ResultWriter,
        paper_aggregator: PaperAggregator | None = None,
        paper_resolver: OAResolver | None = None,
        logger: logging.Logger = _LOGGER,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._search_view = search_view
        academic_names = tuple(
            key.provider
            for key, bound in search_view.items()
            if bound.resolved.interface == "academic"
        )
        super().__init__(
            store=store,
            result_writer=result_writer,
            paper_aggregator=paper_aggregator or PaperAggregator(academic_names),
            paper_resolver=paper_resolver,
            logger=logger,
            monotonic=monotonic,
        )

    def _call_context(self, call: SearchPosition) -> AbstractContextManager[None]:
        return search_invocation_context(
            call.key.provider,
            call.interface,
            call.ordinal,
            instance=call.key.instance,
            position=call.position,
            endpoint=self._search_view[call.key].resolved.endpoint,
        )

    async def search(self, request: SearchRequest, *, request_id: str) -> str:
        with bind_request_id(request_id):
            try:
                plan = prepare_plan(request, self._search_view)
            except InputFailure:
                log_event(
                    self._logger,
                    logging.DEBUG,
                    "search_preflight_rejected",
                    reason="bad_request",
                )
                raise
            for item in plan.skipped:
                with self._call_context(item):
                    log_event(
                        self._logger,
                        logging.DEBUG,
                        "search_call_skipped",
                        reason="input_incompatible",
                    )
            batches = await self._collect_calls(plan.require_calls())
            return await self._publish(batches, request_id=request_id)

    async def _run_call(self, call: SearchCall) -> CallOutcome[InstanceKey]:
        """Only expected provider failures are isolated from sibling invocations."""
        identity = (call.key, call.ordinal)
        try:
            if isinstance(call, WebCall):
                hits = await self._run_keyword_pipeline(
                    call.provider, call.binding.query, call.binding.options
                )
                return WebBatch(*identity, tuple(hits), call.position)
            if isinstance(call, AcademicCall):
                papers = await run_academic_provider(
                    call.provider,
                    call.binding.query,
                    call.binding.options,
                    logger=self._logger,
                    monotonic=self._monotonic,
                )
                return PaperBatch(*identity, tuple(papers), call.position)
            records = await run_generated(call, logger=self._logger, monotonic=self._monotonic)
        except ExecutionFailure as exc:
            return CallFailure(*identity, search_failure_reason(exc), call.position)
        return generated_batch(
            call.key,
            call.ordinal,
            call.key.provider,
            call.interface,
            records,
            position=call.position,
        )
