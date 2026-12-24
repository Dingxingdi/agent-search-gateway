"""Select ready processing instances for Fetch stages."""

import asyncio
import logging
import time
from collections.abc import Callable, Hashable, Iterator, Mapping, Sequence
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass, replace
from typing import Generic, Literal, TypeVar

from ..concurrency import join_cleanup
from ..contracts.execution import (
    ChatMessage,
    FetchLLMStage,
    LLMInvocation,
    PreparedLLMClient,
    ReservableLLMClient,
    StageExecutor,
)
from ..contracts.instances import InstanceKey
from ..contracts.results import StageDecision
from ..credentials.pool import CredentialReservation
from ..credentials.rate_limit import SelectionBudget
from ..errors import ErrorCode, ExecutionFailure, ProtocolFailure
from ..observability import credential_context, elapsed_ms, fetch_stage_context, log_event
from ..observability.context import instance_context
from ..observability.diagnostics import diagnostic_fields_from_failure, safe_failure_reason

KeyT = TypeVar("KeyT", bound=Hashable)
RawT = TypeVar("RawT")
ResultT = TypeVar("ResultT")


def _availability_timeout() -> ExecutionFailure:
    return ExecutionFailure(
        ErrorCode.LLM_STAGE_FAILED,
        "LLM availability wait timed out",
        reason="rate_limit_wait_timeout",
    )


def _private_stage_failure(stage: FetchLLMStage, exc: Exception) -> Exception:
    """Keep typed failures distinct from defects for the fresh and cached Judge paths."""
    if not isinstance(exc, ExecutionFailure):
        return RuntimeError("Processing stage failed")
    failure_type = ProtocolFailure if isinstance(exc, ProtocolFailure) else ExecutionFailure
    reason = safe_failure_reason(exc) if exc.reason else None
    message = (
        "Invalid judge reply"
        if stage == "judge" and exc.code == ErrorCode.PROTOCOL_ERROR
        else "Processing stage failed"
    )
    return failure_type(
        exc.code,
        message,
        reason=reason,
        diagnostics=diagnostic_fields_from_failure(exc, private_options=True),
    )


def _log_cleanup_failure(stage: FetchLLMStage, invocation: LLMInvocation, reason: str) -> None:
    # Even a broken diagnostic sink must leave the primary exception intact.
    with suppress(Exception):
        log_event(
            logging.getLogger(__name__),
            logging.WARNING,
            "llm_cleanup_failed",
            stage=stage,
            provider=invocation.provider,
            model=invocation.diagnostic_model,
            reason=reason,
        )


@dataclass(frozen=True, slots=True)
class ProcessingCandidate(Generic[KeyT]):
    key: KeyT
    invocation: LLMInvocation
    client: ReservableLLMClient
    index: int

    def identity(self, *, specific: bool) -> dict[str, str]:
        fields = {
            "provider": self.invocation.provider,
            "model": self.invocation.diagnostic_model,
            "pool_tier": "stage" if specific else "public",
        }
        if isinstance(self.key, InstanceKey):
            fields.update(instance=self.key.instance, interface="processing")
        return fields

    def new_invocation(self) -> LLMInvocation:
        return replace(self.invocation, extra_body=deepcopy(dict(self.invocation.extra_body)))


@dataclass(slots=True)
class ProcessingPool(Generic[KeyT]):
    entries: tuple[ProcessingCandidate[KeyT], ...] = ()
    provider_strategy: Literal["round_robin", "fill_first"] = "round_robin"
    cursor: int = 0

    def candidates(self, excluded: set[KeyT]) -> Iterator[ProcessingCandidate[KeyT]]:
        for offset in range(len(self.entries)):
            entry = self.entries[(self.cursor + offset) % len(self.entries)]
            if entry.key not in excluded:
                yield entry

    def reserved(self, index: int) -> None:
        if self.provider_strategy == "round_robin":
            self.cursor = (index + 1) % len(self.entries)


class ProcessingScheduler(Generic[KeyT]):
    def __init__(
        self,
        *,
        public_pool: ProcessingPool[KeyT],
        stage_pools: Mapping[FetchLLMStage, ProcessingPool[KeyT]],
        request_timeout_seconds: float,
        monotonic: Callable[[], float] = time.monotonic,
        logger: logging.Logger | None = None,
    ) -> None:
        self._public_pool = public_pool
        self._stage_pools = dict(stage_pools)
        self._selection_lock = asyncio.Lock()
        self._request_timeout_seconds = request_timeout_seconds
        self._monotonic = monotonic
        self._logger = logger or logging.getLogger(__name__)

    async def run_stage(
        self,
        stage: FetchLLMStage,
        messages: Sequence[ChatMessage],
        execute: StageExecutor[RawT],
        validate: Callable[[RawT], ResultT],
        *,
        input_chars: int,
        focus_chars: int = 0,
    ) -> ResultT:
        with fetch_stage_context(stage), credential_context(None):
            return await self._run_stage(
                stage, messages, execute, validate, input_chars=input_chars, focus_chars=focus_chars
            )

    async def _run_stage(
        self,
        stage: FetchLLMStage,
        messages: Sequence[ChatMessage],
        execute: StageExecutor[RawT],
        validate: Callable[[RawT], ResultT],
        *,
        input_chars: int,
        focus_chars: int,
    ) -> ResultT:
        stage_pool = self._stage_pools.get(stage)
        specific = stage_pool.entries if stage_pool else ()
        stage_keys = {candidate.key for candidate in specific}
        attempted: set[KeyT] = set()
        timed_out: set[KeyT] = set()
        # Register each instance once in declaration order, regardless of cursor position.
        candidates = {candidate.key: candidate for candidate in specific}
        for entry in self._public_pool.entries:
            candidates.setdefault(entry.key, entry)
        budgets = {key: SelectionBudget(self._request_timeout_seconds) for key in candidates}

        task = asyncio.current_task()
        last_execution_failure: ExecutionFailure | None = None
        started = self._monotonic()
        identity: dict[str, str] = {}
        last_identity: dict[str, str] = {}
        last_private = private = False
        last_phase = phase = "availability"
        try:
            while True:
                identity = {}
                private = False
                phase = "availability"
                await asyncio.sleep(0)
                first = None
                primary: BaseException | None = None
                try:
                    async with self._selection_lock:
                        excluded = attempted | timed_out
                        for pool, skipped in (
                            (stage_pool, excluded),
                            (self._public_pool, excluded | stage_keys),
                        ):
                            if pool is None:
                                continue
                            for candidate in pool.candidates(skipped):
                                key = candidate.key
                                client = candidate.client
                                invocation = candidate.invocation
                                private = invocation.private
                                with instance_context(key, "processing"):
                                    first = await client.try_reserve()
                                if first is not None:
                                    pool.reserved(candidate.index)
                                    attempted.add(key)
                                    break
                                # A synchronous probe may have requested cancellation.
                                if task is not None and task.cancelling():
                                    await asyncio.sleep(0)
                            if first is not None:
                                break
                    if first is None:
                        private = False
                        remaining = {
                            key: budget for key, budget in budgets.items() if key not in excluded
                        }
                        if remaining:
                            self._event(
                                "llm_stage_waiting", stage, {}, remaining_count=len(remaining)
                            )
                            expired = await self._wait_available(
                                stage, candidates, remaining, last_execution_failure
                            )
                            timed_out.update(expired)
                            for expired_key in remaining:
                                if expired_key not in expired:
                                    continue
                                self._event(
                                    "llm_candidate_wait_timed_out",
                                    stage,
                                    candidates[expired_key].identity(
                                        specific=expired_key in stage_keys
                                    ),
                                    reason="rate_limit_wait_timeout",
                                )
                            continue
                        if last_execution_failure is not None:
                            raise last_execution_failure
                        raise _availability_timeout()
                    identity = candidate.identity(specific=pool is stage_pool)
                    invocation_started = self._monotonic()
                    self._event(
                        "llm_stage_started",
                        stage,
                        identity,
                        input_chars=input_chars,
                        focus_chars=focus_chars,
                        focus_present=focus_chars > 0,
                    )
                    await asyncio.sleep(0)
                    phase = "preflight"
                    # Local request-preparation failures terminate the stage.
                    with instance_context(key, "processing"):
                        invocation = candidate.new_invocation()
                        prepared = client.prepare_request(invocation, messages)
                    await asyncio.sleep(0)
                    try:
                        phase = "execution"
                        with instance_context(key, "processing"):
                            raw = await execute(
                                client, invocation, messages, prepared, first, budgets[key]
                            )
                            # The credential operation has already released its capacity lease.
                            phase = "validation"
                            result = validate(raw)
                    except ExecutionFailure as failure:
                        if task is not None and task.cancelling():
                            await asyncio.sleep(0)
                        primary = failure
                        # A reserved candidate can still time out before the first send.
                        if (
                            last_execution_failure is None
                            or failure.reason != "rate_limit_wait_timeout"
                        ):
                            last_execution_failure = failure
                            last_identity, last_phase, last_private = identity, phase, private
                        self._failure_event(
                            "llm_invocation_failed",
                            stage,
                            identity,
                            failure,
                            phase,
                            started=invocation_started,
                            private=private,
                        )
                        continue
                except BaseException as exc:
                    primary = exc
                    raise
                finally:
                    if first is not None:
                        with instance_context(key, "processing"):
                            await self._release(first, stage, invocation, primary)
                await asyncio.sleep(0)
                fields: dict[str, object] = {}
                if isinstance(result, StageDecision):
                    fields.update(ok=result.ok, reason_present=bool(result.reason))
                elif isinstance(result, str):
                    fields["output_chars"] = len(result)
                self._event(
                    "llm_stage_completed",
                    stage,
                    identity,
                    elapsed_ms=elapsed_ms(self._monotonic, invocation_started),
                    **fields,
                )
                # A synchronous diagnostic handler can request cancellation.
                if task is not None and task.cancelling():
                    await asyncio.sleep(0)
                return result
        except asyncio.CancelledError:
            self._event(
                "llm_stage_cancelled",
                stage,
                identity,
                elapsed_ms=elapsed_ms(self._monotonic, started),
            )
            raise
        except Exception as exc:
            if exc is last_execution_failure:
                identity, phase, private = last_identity, last_phase, last_private
            self._failure_event(
                "llm_stage_failed",
                stage,
                identity,
                exc,
                phase,
                started=started,
                private=private,
                attempted_count=len(attempted),
                wait_timeout_count=len(timed_out),
            )
            if task is not None and task.cancelling():
                try:
                    await asyncio.sleep(0)
                except asyncio.CancelledError:
                    self._event(
                        "llm_stage_cancelled",
                        stage,
                        identity,
                        elapsed_ms=elapsed_ms(self._monotonic, started),
                    )
                    raise
            if not private:
                raise
            safe_failure = _private_stage_failure(stage, exc)
        # Do not chain the original exception, including a failed local validation.
        raise safe_failure

    def _event(
        self, name: str, stage: FetchLLMStage, identity: Mapping[str, str], **fields: object
    ) -> None:
        # Logical invocation events have no physical credential of their own.
        with suppress(Exception), credential_context(None):
            log_event(
                self._logger, logging.DEBUG, name, exc_info=False, stage=stage, **identity, **fields
            )

    def _failure_event(
        self,
        name: str,
        stage: FetchLLMStage,
        identity: Mapping[str, str],
        exc: Exception,
        phase: str,
        *,
        started: float,
        private: bool,
        **counts: int,
    ) -> None:
        self._event(
            name,
            stage,
            identity,
            error_type="ExecutionFailure" if private else type(exc).__name__,
            failure_phase=phase,
            reason=safe_failure_reason(exc),
            category="protocol" if isinstance(exc, ProtocolFailure) else "execution_failure",
            elapsed_ms=elapsed_ms(self._monotonic, started),
            **counts,
            **diagnostic_fields_from_failure(exc, private_options=private),
        )

    @staticmethod
    async def _release(
        first: CredentialReservation[PreparedLLMClient],
        stage: FetchLLMStage,
        invocation: LLMInvocation,
        primary: BaseException | None,
    ) -> None:
        outcome: asyncio.Future[Exception | None] = asyncio.get_running_loop().create_future()

        async def release() -> None:
            try:
                await first.release()
            except Exception as exc:
                outcome.set_result(exc)
                _log_cleanup_failure(stage, invocation, "reservation_release")
            else:
                outcome.set_result(None)

        # Joining the cleanup independently preserves a cancellation arriving during release.
        await join_cleanup(asyncio.create_task(release()))
        cleanup_error = outcome.result()
        if cleanup_error is not None:
            raise primary if primary is not None else cleanup_error

    async def _wait_available(
        self,
        stage: FetchLLMStage,
        candidates: Mapping[KeyT, ProcessingCandidate[KeyT]],
        remaining: Mapping[KeyT, SelectionBudget],
        last_execution_failure: ExecutionFailure | None,
    ) -> set[KeyT]:
        started = self._monotonic()
        initial_budgets = {
            key: (budget.remaining_seconds, budget.waited_seconds)
            for key, budget in remaining.items()
        }
        observers = {
            key: asyncio.create_task(self._observe(candidates[key], budget, started))
            for key, budget in remaining.items()
        }
        cancelled_here = set()
        cleanup_errors: dict[KeyT, BaseException] = {}
        try:
            await asyncio.wait(observers.values(), return_when=asyncio.FIRST_COMPLETED)
        finally:
            for key, observer in observers.items():
                if not observer.cancelling() and observer.cancel():
                    cancelled_here.add(key)
            await join_cleanup(
                asyncio.create_task(
                    self._join_observers(stage, candidates, observers, cleanup_errors)
                )
            )
        elapsed = self._monotonic() - started
        expired = set()
        for key, budget in remaining.items():
            available, waited_before = initial_budgets[key]
            # Registration and pool waits already charge this same interval. Add only
            # the remainder, including mandatory observer cleanup before the rescan.
            charged = budget.waited_seconds - waited_before
            budget.charge_wait(max(0.0, elapsed - charged))
            if elapsed > available:
                expired.add(key)
        for key, observer in observers.items():
            if key in cleanup_errors:
                continue
            try:
                observer.result()
            except asyncio.CancelledError as cancelled:
                if key not in cancelled_here or observer.cancelling() != 1:
                    raise
                # Our cancellation can interrupt a waiter failure during pool cleanup.
                interrupted = cancelled.__context__
            except ExecutionFailure as failure:
                if failure.reason != "rate_limit_wait_timeout":
                    raise
                expired.add(key)
                continue
            else:
                continue
            if interrupted is not None:
                if not (
                    isinstance(interrupted, ExecutionFailure)
                    and interrupted.reason == "rate_limit_wait_timeout"
                ):
                    raise interrupted
                expired.add(key)
            elif remaining[key].past_deadline:
                expired.add(key)
        if cleanup_errors:
            raise last_execution_failure or next(iter(cleanup_errors.values()))
        return expired

    async def _observe(
        self, candidate: ProcessingCandidate[KeyT], budget: SelectionBudget, started: float
    ) -> None:
        # The coordinator is already waiting before this observer gets its first turn.
        elapsed = self._monotonic() - started
        remaining = budget.remaining_seconds
        budget.charge_wait(elapsed)
        if elapsed > remaining:
            raise _availability_timeout()
        with instance_context(candidate.key, "processing"):
            await candidate.client.wait_available(budget)

    @staticmethod
    async def _join_observers(
        stage: FetchLLMStage,
        candidates: Mapping[KeyT, ProcessingCandidate[KeyT]],
        observers: Mapping[KeyT, asyncio.Task[None]],
        cleanup_errors: dict[KeyT, BaseException],
    ) -> None:
        await asyncio.gather(*observers.values(), return_exceptions=True)
        for key, observer in observers.items():
            if observer.cancelling() and not observer.cancelled():
                failure = observer.exception()
                if failure and not (
                    isinstance(failure, ExecutionFailure)
                    and failure.reason == "rate_limit_wait_timeout"
                ):
                    cleanup_errors[key] = failure
                    with instance_context(key, "processing"):
                        _log_cleanup_failure(stage, candidates[key].invocation, "observer_cleanup")
