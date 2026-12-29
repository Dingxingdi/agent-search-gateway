"""Run prepared Antigravity requests against one provider's shared credential pool."""

from collections.abc import Sequence
from dataclasses import dataclass
from functools import partial

from ...contracts.execution import ChatMessage, FetchReservation
from ...credentials.pool import CredentialPool, CredentialReservation
from ...credentials.rate_limit import RateGate, SelectionBudget
from .antigravity_cli import AgentCleanupError, prepare_agent_input, run_antigravity


@dataclass(frozen=True, slots=True, repr=False)
class AgentLaunch:
    command: str
    timeout_seconds: float
    pass_env: tuple[str, ...]
    rate: RateGate


class AntigravityRunner:
    def __init__(
        self,
        pool: CredentialPool[AgentLaunch],
        *,
        request_timeout_seconds: float,
        prompt_max_bytes: int,
    ) -> None:
        self._pool = pool
        self._timeout = request_timeout_seconds
        self._prompt_max_bytes = prompt_max_bytes

    async def try_reserve(self) -> CredentialReservation[AgentLaunch] | None:
        return await self._pool.try_reserve(set())

    async def wait_available(self, budget: SelectionBudget) -> None:
        await self._pool.wait_available(set(), budget)

    def require_reservation(self, first: FetchReservation) -> CredentialReservation[AgentLaunch]:
        return self._pool.require_reservation(first)

    async def __call__(self, model: str | None, messages: Sequence[ChatMessage]) -> str:
        return await self._invoke(model, messages, None, SelectionBudget(self._timeout))

    async def run_reserved(
        self,
        model: str | None,
        messages: Sequence[ChatMessage],
        first: FetchReservation,
        budget: SelectionBudget,
    ) -> str:
        return await self._invoke(model, messages, self.require_reservation(first), budget)

    async def _invoke(
        self,
        model: str | None,
        messages: Sequence[ChatMessage],
        first: CredentialReservation[AgentLaunch] | None,
        budget: SelectionBudget,
    ) -> str:
        try:
            prepared = prepare_agent_input(model, messages, self._prompt_max_bytes)
        except BaseException:
            if first is not None:
                await first.release()
            raise

        async def operation(launch: AgentLaunch) -> str:
            return await run_antigravity(
                model,
                prepared,
                provider_name=self._pool.name,
                command=launch.command,
                timeout_seconds=launch.timeout_seconds,
                pass_env=launch.pass_env,
                quota=None,
                acquire_rate_permit=partial(
                    launch.rate.permit, timeout_seconds=self._timeout, budget=budget
                ),
            )

        try:
            return await self._pool.invoke(operation, first=first, budget=budget)
        except AgentCleanupError as exc:
            failure = exc.failure
        # Restore the safe execution failure only after leaving the pool's fallback loop.
        raise failure
