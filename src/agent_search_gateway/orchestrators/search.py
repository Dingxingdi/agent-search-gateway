"""Search workflow orchestration."""

import logging
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager

from ..academic.aggregator import PaperAggregator
from ..academic.pipeline import run_academic_provider
from ..contracts.execution import (
    AcademicSearchProvider,
    AgentInvocation,
    KeywordSearchProvider,
    LLMInvocation,
    OAResolver,
)
from ..errors import ExecutionFailure
from ..llm.stages import LLMStages
from ..models import SearchRequest
from ..observability import log_event, search_invocation_context
from ..observability.request_ids import validate_request_id
from ..search.execution import (
    CallFailure,
    CallOutcome,
    PaperBatch,
    SearchPipeline,
    WebBatch,
    generate_records,
    generated_batch,
    search_failure_reason,
)
from ..storage.result_writer import ResultWriter
from ..storage.url_store import URLStore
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


class SearchOrchestrator(SearchPipeline[SearchCall, SearchKey]):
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
        academic_names = tuple(key.provider for key in self._catalog.academic)
        super().__init__(
            store=store,
            result_writer=result_writer,
            paper_aggregator=paper_aggregator or PaperAggregator(academic_names),
            paper_resolver=paper_resolver,
            logger=logger or logging.getLogger(__name__),
            monotonic=monotonic,
        )

    def _call_context(self, call: SearchCall) -> AbstractContextManager[None]:
        return search_invocation_context(call.key.provider, call.key.interface, call.ordinal)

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
        return await self._publish(batches, request_id=request_id)

    async def _run_call(self, call: SearchCall) -> CallOutcome[SearchKey]:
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
            return CallFailure(call.key, call.ordinal, search_failure_reason(exc))

    async def _run_text_pipeline(
        self, call: LLMCall | AgentCall
    ) -> WebBatch[SearchKey] | PaperBatch[SearchKey]:
        async def generate() -> str:
            if isinstance(call, LLMCall):
                return await self._stages.llm_search_markdown(
                    call.invocation, call.question, call.key.interface
                )
            return await self._stages.agent_search_markdown(
                call.invocation, call.question, call.key.interface
            )

        records = await generate_records(
            call.invocation,
            call.key.interface,
            generate,
            logger=self._logger,
            monotonic=self._monotonic,
        )
        return generated_batch(
            call.key, call.ordinal, call.key.provider, call.key.interface, records
        )
