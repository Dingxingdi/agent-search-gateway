"""Keep the original invocation pools for the remaining legacy entry points."""

import logging
import time
from collections.abc import Callable, Mapping

from ..config import FetchLLMStage, ResolvedLLMInvocationPool
from ..contracts.execution import ReservableLLMClient
from ..fetch.processing import ProcessingCandidate, ProcessingPool, ProcessingScheduler

CandidateKey = tuple[str, str]


class FetchLLMScheduler(ProcessingScheduler[CandidateKey]):
    def __init__(
        self,
        clients: Mapping[str, ReservableLLMClient],
        *,
        public_pool: ResolvedLLMInvocationPool,
        stage_pools: Mapping[FetchLLMStage, ResolvedLLMInvocationPool],
        request_timeout_seconds: float,
        monotonic: Callable[[], float] = time.monotonic,
        logger: logging.Logger | None = None,
    ) -> None:
        def bind(pool: ResolvedLLMInvocationPool) -> ProcessingPool[CandidateKey]:
            return ProcessingPool(
                tuple(
                    ProcessingCandidate(
                        (call.provider, call.model), call, clients[call.provider], index
                    )
                    for index, call in enumerate(pool.invocations)
                ),
                pool.provider_strategy,
            )

        super().__init__(
            public_pool=bind(public_pool),
            stage_pools={stage: bind(pool) for stage, pool in stage_pools.items()},
            request_timeout_seconds=request_timeout_seconds,
            monotonic=monotonic,
            logger=logger or logging.getLogger(__name__),
        )
