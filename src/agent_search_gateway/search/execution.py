"""Execute one prepared search generation and parse it outside credential retries."""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Literal, TypeAlias

from ..contracts.execution import AgentInvocation, LLMInvocation
from ..contracts.results import PaperSearchHit, SearchRecord
from ..errors import ErrorCode, ExecutionFailure, ParserFailure
from ..llm.stages import agent_search_markdown, llm_search_markdown
from ..observability import elapsed_ms, log_event
from ..observability.diagnostics import diagnostic_fields_from_failure, safe_failure_reason
from .paper_parser import parse_paper_markdown
from .plan import AgentCall, LLMCall
from .web_parser import parse_search_markdown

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
