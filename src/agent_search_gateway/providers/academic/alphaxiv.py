"""Combined academic adapter for the legacy registry until instance cutover."""

import asyncio
import logging
import time
from contextlib import nullcontext, suppress
from dataclasses import replace

from ...contracts.inputs import BoundSearch, SearchInputs
from ...contracts.options import (
    NativeOptions,
    OperationPolicy,
    OptionError,
    PreparedOptions,
)
from ...contracts.results import PaperSearchHit
from ...credentials.rate_limit import transfer_initial_rate_budget
from ...errors import ExecutionFailure, ProtocolFailure
from ...observability import log_event, seconds_to_ms
from ...observability.diagnostics import (
    best_effort_diagnostics,
    diagnostic_fields_from_failure,
    safe_failure_reason,
)
from ..native.alphaxiv.common import AlphaXivSearchClient, SearchTool
from ..native.alphaxiv.discover_papers import DiscoverPapers
from ..native.paper_common import protocol_failure

_LOGGER = logging.getLogger(__name__)


def _failure_fields(failure: ExecutionFailure) -> dict[str, object]:
    fields = diagnostic_fields_from_failure(failure, private_options=True)
    safe = best_effort_diagnostics(lambda: failure.diagnostics, private_options=True)
    if safe_failure_reason(failure) == "rate_limit_wait_timeout":
        fields["category"] = "timeout"
    else:
        fallback = "protocol" if isinstance(failure, ProtocolFailure) else "transport"
        fields["category"] = safe.get("category", fallback)
    return fields


class AlphaXivProvider(AlphaXivSearchClient):
    search_policy = DiscoverPapers.search_policy

    @staticmethod
    def bind_search(
        inputs: SearchInputs, options: PreparedOptions | None, policy: OperationPolicy | None
    ) -> BoundSearch | None:
        if options is None:
            raise OptionError("Missing alphaXiv search options")
        if inputs.terms is None:
            return None
        return BoundSearch(
            inputs.terms,
            replace(options, keywords=inputs.keywords, goal=inputs.question, private=True),
        )

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[PaperSearchHit]:
        if effective_options is None or self.search_policy.missing_default(
            effective_options.values
        ):
            raise OptionError("Missing alphaXiv search options")
        if effective_options.goal is None:
            return await self._search_branch("lookup_paper", {"query": query})
        return await self._combined(DiscoverPapers.arguments(effective_options), {"query": query})

    async def _combined(
        self, discovery: NativeOptions, lookup: NativeOptions
    ) -> list[PaperSearchHit]:
        first_permit = transfer_initial_rate_budget()

        async def settle(
            tool: SearchTool, arguments: NativeOptions
        ) -> tuple[list[PaperSearchHit] | ExecutionFailure, int]:
            start = time.monotonic()
            try:
                with first_permit if tool == "discover_papers" else nullcontext():
                    result = await self._search_branch(tool, arguments)
            except ExecutionFailure as failure:
                return failure, seconds_to_ms(time.monotonic() - start)
            return result, seconds_to_ms(time.monotonic() - start)

        tasks = {
            "discover_papers": asyncio.create_task(settle("discover_papers", discovery)),
            "lookup_paper": asyncio.create_task(settle("lookup_paper", lookup)),
        }
        try:
            for finished in asyncio.as_completed(tasks.values()):
                await finished
        except BaseException:
            for task in tasks.values():
                if not task.done() and not task.cancelling():
                    task.cancel()
            cleanup = asyncio.gather(*tasks.values(), return_exceptions=True)
            while not cleanup.done():
                with suppress(asyncio.CancelledError):
                    await asyncio.shield(cleanup)
            raise

        # Reduce in tool order. An empty list also counts as a completed branch.
        primary, _ = tasks["discover_papers"].result()
        secondary, _ = tasks["lookup_paper"].result()
        if isinstance(primary, ExecutionFailure) and isinstance(secondary, ExecutionFailure):
            raise protocol_failure(
                self.name,
                "both search tools failed",
                reason=safe_failure_reason(primary),
                diagnostics=_failure_fields(primary),
            )
        hits: list[PaperSearchHit] = []
        for branch, task in tasks.items():
            outcome, elapsed = task.result()
            if isinstance(outcome, ExecutionFailure):
                log_event(
                    _LOGGER,
                    logging.WARNING,
                    "provider_partial_failure",
                    provider=self.name,
                    stage="paper_search",
                    branch=branch,
                    reason=safe_failure_reason(outcome),
                    error_type=type(outcome).__name__,
                    elapsed_ms=elapsed,
                    exc_info=False,
                    **_failure_fields(outcome),
                )
            else:
                hits.extend(outcome)
        return hits
