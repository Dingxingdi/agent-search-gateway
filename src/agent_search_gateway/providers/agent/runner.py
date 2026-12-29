"""Share one Antigravity launch window and process capacity across interfaces."""

import asyncio
import os
import time
from collections.abc import Awaitable, Callable, Sequence
from contextlib import nullcontext
from functools import partial

from ...concurrency import CapacityGate, CapacityLease, join_cleanup
from ...config.declarations import AgentProviderConfig
from ...contracts.execution import ChatMessage, FetchReservation
from ...credentials.rate_limit import SelectionBudget, make_rate_gate
from ...errors import ErrorCode, ExecutionFailure
from ...input_limits import PreparedInput
from .antigravity_cli import AgentCleanupError, prepare_agent_input, run_antigravity


class _ProcessReservation:
    """Transfer a single lease to the launcher, or release an unused reservation."""

    def __init__(self, owner: "AntigravityRunner", lease: CapacityLease | None) -> None:
        self._owner = owner
        self._available = True
        self._lease = lease
        self._cleanup: asyncio.Task[None] | None = None

    def require_owner(self, owner: "AntigravityRunner") -> None:
        if self._owner is not owner:
            raise ValueError("reservation belongs to another runner")
        self._require_available()

    def _require_available(self) -> None:
        if not self._available:
            raise RuntimeError("process reservation is no longer available")

    def consume(self) -> CapacityLease | None:
        self._require_available()
        self._available = False
        return self._lease

    async def release(self) -> None:
        if self._available:
            lease = self.consume()
            if lease is not None:
                self._cleanup = asyncio.create_task(lease.release())
        if self._cleanup is not None:
            await join_cleanup(self._cleanup)


class AntigravityRunner:
    def __init__(
        self,
        config: AgentProviderConfig,
        capacity: CapacityGate | None,
        *,
        request_timeout_seconds: float,
        prompt_max_bytes: int,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._config = config
        command = config.command
        self._command = os.path.abspath(command) if "/" in command else command
        self._capacity = capacity
        self._rate = make_rate_gate(config.rate_policy, monotonic=monotonic, sleep=sleep)
        self._timeout = request_timeout_seconds
        self._prompt_max_bytes = prompt_max_bytes
        self._monotonic = monotonic
        self._sleep = sleep

    async def try_reserve(self) -> FetchReservation | None:
        if self._rate.next_available_in_seconds() > 0:
            return None
        lease = None
        if self._capacity is not None:
            lease = await self._capacity.try_lease()
            if lease is None:
                return None
        return _ProcessReservation(self, lease)

    async def wait_available(self, budget: SelectionBudget) -> None:
        gate = self._capacity
        while True:
            delay = self._rate.next_available_in_seconds()
            if not delay and (gate is None or gate.in_use < gate.limit):
                return
            if budget.remaining_seconds <= 0:
                break
            try:
                with budget.waiting(self._monotonic):
                    if delay:
                        await self._sleep(min(delay, budget.remaining_seconds))
                    else:
                        assert gate is not None
                        async with asyncio.timeout(budget.remaining_seconds):
                            await gate.wait_until_available()
            except TimeoutError:
                break
        raise ExecutionFailure(
            ErrorCode.ALL_PROVIDERS_FAILED,
            "Agent availability wait timed out",
            reason="rate_limit_wait_timeout",
        )

    async def __call__(self, model: str | None, messages: Sequence[ChatMessage]) -> str:
        prepared = prepare_agent_input(model, messages, self._prompt_max_bytes)
        budget = SelectionBudget(self._timeout)
        while (first := await self.try_reserve()) is None:
            await self.wait_available(budget)
        return await self._run_prepared(model, prepared, self.require_reservation(first), budget)

    def require_reservation(self, first: FetchReservation) -> _ProcessReservation:
        if not isinstance(first, _ProcessReservation):
            raise TypeError("expected a process reservation")
        first.require_owner(self)
        return first

    async def run_reserved(
        self,
        model: str | None,
        messages: Sequence[ChatMessage],
        first: FetchReservation,
        budget: SelectionBudget,
    ) -> str:
        ticket = self.require_reservation(first)
        try:
            prepared = prepare_agent_input(model, messages, self._prompt_max_bytes)
        except BaseException:
            await ticket.release()
            raise
        return await self._run_prepared(model, prepared, ticket, budget)

    async def _run_prepared(
        self,
        model: str | None,
        prepared: PreparedInput,
        ticket: _ProcessReservation,
        budget: SelectionBudget,
    ) -> str:
        lease = ticket.consume()
        try:
            async with lease if lease is not None else nullcontext():
                return await run_antigravity(
                    model,
                    prepared,
                    provider_name=self._config.name,
                    command=self._command,
                    timeout_seconds=self._config.timeout_seconds,
                    pass_env=self._config.pass_env,
                    quota=None,
                    acquire_rate_permit=partial(
                        self._rate.permit, timeout_seconds=self._timeout, budget=budget
                    ),
                )
        except AgentCleanupError as exc:
            failure = exc.failure
        # Restore the safe execution failure only after leaving the reservation.
        raise failure
