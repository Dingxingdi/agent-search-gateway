"""Resolved prompt-level LLM stages."""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Literal

from ..contracts.execution import (
    AgentInvocation,
    AgentTextRunner,
    ChatMessage,
    LLMClient,
    LLMInvocation,
    PreparedLLMClient,
    ReservableLLMClient,
)
from ..contracts.results import StageDecision
from ..credentials.pool import CredentialReservation
from ..credentials.rate_limit import SelectionBudget
from ..errors import ErrorCode, ExecutionFailure, ProtocolFailure
from ..input_limits import PreparedInput
from ..observability import agent_model_context, elapsed_ms, log_event
from ..observability.diagnostics import diagnostic_fields_from_failure
from ..scheduler.llm import FetchLLMScheduler
from .prompts import (
    content_clean_messages,
    focus_summary_messages,
    judge_messages,
    llm_paper_search_messages,
    llm_search_messages,
    safety_messages,
)


async def _execute_json(
    client: ReservableLLMClient,
    invocation: LLMInvocation,
    messages: Sequence[ChatMessage],
    prepared: PreparedInput,
    first: CredentialReservation[PreparedLLMClient],
    budget: SelectionBudget,
) -> Mapping[str, object]:
    return await client.complete_json_reserved(
        invocation, messages, prepared, first=first, budget=budget
    )


async def _execute_text(
    client: ReservableLLMClient,
    invocation: LLMInvocation,
    messages: Sequence[ChatMessage],
    prepared: PreparedInput,
    first: CredentialReservation[PreparedLLMClient],
    budget: SelectionBudget,
) -> str:
    return await client.complete_text_reserved(
        invocation, messages, prepared, first=first, budget=budget
    )


def cheap_check(candidate: str) -> bool:
    return bool(candidate.strip())


def _search_messages(prompt: str, interface: Literal["web", "academic"]) -> tuple[ChatMessage, ...]:
    if interface == "academic":
        return llm_paper_search_messages(prompt)
    return llm_search_messages(prompt)


class LLMStages:
    def __init__(
        self,
        clients: Mapping[str, LLMClient],
        *,
        fetch_scheduler: FetchLLMScheduler,
        agent_runners: Mapping[str, AgentTextRunner] | None = None,
        logger: logging.Logger | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clients = dict(clients)
        self._agent_runners = dict(agent_runners or {})
        self._fetch_scheduler = fetch_scheduler
        self._logger = logger or logging.getLogger(__name__)
        self._monotonic = monotonic

    async def judge(self, candidate: str) -> StageDecision:
        return await self._fetch_scheduler.run_stage(
            "judge",
            judge_messages(candidate),
            _execute_json,
            self._parse_decision,
            input_chars=len(candidate),
        )

    async def safety(self, content: str) -> StageDecision:
        return await self._fetch_scheduler.run_stage(
            "safety",
            safety_messages(content),
            _execute_json,
            self._parse_decision,
            input_chars=len(content),
        )

    async def content_clean(self, raw_content: str) -> str:
        return await self._fetch_scheduler.run_stage(
            "content_clean",
            content_clean_messages(raw_content),
            _execute_text,
            lambda text: self._require_non_empty(text, "content-clean"),
            input_chars=len(raw_content),
        )

    async def focus_summary(self, content: str, focus: str) -> str:
        normalized_focus = focus.strip()
        if not normalized_focus:
            raise ExecutionFailure(ErrorCode.LLM_STAGE_FAILED, "focus must be non-empty")
        return await self._fetch_scheduler.run_stage(
            "focus_summary",
            focus_summary_messages(content, normalized_focus),
            _execute_text,
            lambda text: self._require_non_empty(text, "focus-summary"),
            input_chars=len(content),
            focus_chars=len(normalized_focus),
        )

    async def llm_search_markdown(
        self,
        invocation: LLMInvocation,
        prompt: str,
        interface: Literal["web", "academic"] = "web",
    ) -> str:
        return await self._run_text_stage(
            invocation,
            "llm_search",
            input_chars=len(prompt),
            operation=lambda: self._client(invocation.provider).complete_text(
                invocation,
                _search_messages(prompt, interface),
            ),
        )

    async def agent_search_markdown(
        self,
        invocation: AgentInvocation,
        prompt: str,
        interface: Literal["web", "academic"] = "web",
    ) -> str:
        return await self._agent_markdown(invocation, _search_messages(prompt, interface))

    async def _agent_markdown(
        self, invocation: AgentInvocation, messages: Sequence[ChatMessage]
    ) -> str:
        runner = self._agent_runners.get(invocation.provider)
        if runner is None:
            raise ExecutionFailure(
                ErrorCode.ALL_PROVIDERS_FAILED,
                "Agent provider is not initialized",
                reason="execution_failure",
            )
        with agent_model_context(supplied=invocation.model_supplied):
            text = await runner(invocation.model, messages)
        if not isinstance(text, str) or not text.strip():
            raise ExecutionFailure(
                ErrorCode.ALL_PROVIDERS_FAILED, "Agent returned empty text", reason="empty_response"
            )
        return text.strip()

    async def _run_text_stage(
        self,
        invocation: LLMInvocation,
        stage: str,
        *,
        input_chars: int,
        operation: Callable[[], Awaitable[str]],
        focus_chars: int = 0,
    ) -> str:
        started = self._stage_started(
            invocation,
            stage,
            input_chars=input_chars,
            focus_chars=focus_chars,
        )
        try:
            text = self._require_non_empty(await operation(), stage.replace("_", "-"))
        except asyncio.CancelledError:
            self._stage_cancelled(invocation, stage, started)
            raise
        except Exception as exc:
            self._stage_failed(invocation, stage, started, exc)
            raise
        log_event(
            self._logger,
            logging.DEBUG,
            "llm_stage_completed",
            provider=invocation.provider,
            stage=stage,
            model=invocation.diagnostic_model,
            output_chars=len(text),
            elapsed_ms=elapsed_ms(self._monotonic, started),
        )
        return text

    def _stage_started(
        self,
        invocation: LLMInvocation,
        stage: str,
        *,
        input_chars: int,
        focus_chars: int = 0,
    ) -> float:
        started = self._monotonic()
        log_event(
            self._logger,
            logging.DEBUG,
            "llm_stage_started",
            provider=invocation.provider,
            stage=stage,
            model=invocation.diagnostic_model,
            input_chars=input_chars,
            focus_present=focus_chars > 0,
            focus_chars=focus_chars,
        )
        return started

    def _stage_failed(
        self,
        invocation: LLMInvocation,
        stage: str,
        started: float,
        exc: Exception,
    ) -> None:
        log_event(
            self._logger,
            logging.DEBUG,
            "llm_stage_failed",
            provider=invocation.provider,
            stage=stage,
            model=invocation.diagnostic_model,
            error_type=type(exc).__name__,
            category="protocol" if isinstance(exc, ProtocolFailure) else "execution_failure",
            elapsed_ms=elapsed_ms(self._monotonic, started),
            exc_info=False,
            **diagnostic_fields_from_failure(exc, private_options=invocation.private),
        )

    def _stage_cancelled(self, invocation: LLMInvocation, stage: str, started: float) -> None:
        log_event(
            self._logger,
            logging.DEBUG,
            "llm_stage_cancelled",
            provider=invocation.provider,
            stage=stage,
            model=invocation.diagnostic_model,
            elapsed_ms=elapsed_ms(self._monotonic, started),
        )

    def _client(self, provider: str) -> LLMClient:
        client = self._clients.get(provider)
        if client is None:
            raise ExecutionFailure(
                ErrorCode.LLM_STAGE_FAILED,
                f"LLM provider is not initialized: {provider}",
            )
        return client

    @staticmethod
    def _require_non_empty(text: str, stage: str) -> str:
        normalized = text.strip()
        if not normalized:
            raise ExecutionFailure(
                ErrorCode.LLM_STAGE_FAILED,
                f"{stage} returned empty text",
            )
        return normalized

    @staticmethod
    def _parse_decision(payload: Mapping[str, object]) -> StageDecision:
        ok = payload.get("ok")
        if not isinstance(ok, bool):
            raise ExecutionFailure(
                ErrorCode.LLM_STAGE_FAILED,
                "LLM decision response requires boolean ok",
            )
        reason = payload.get("reason", "")
        if not isinstance(reason, str):
            raise ExecutionFailure(
                ErrorCode.LLM_STAGE_FAILED,
                "LLM decision reason must be a string",
            )
        return StageDecision(ok=ok, reason=reason.strip())
