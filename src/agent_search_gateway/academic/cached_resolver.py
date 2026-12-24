"""Completed DOI results for an open-access resolver."""

import asyncio
from collections import OrderedDict
from contextlib import suppress
from dataclasses import dataclass

from ..contracts.execution import OAResolver
from ..contracts.instances import InstanceKey
from ..contracts.results import OAResolution
from .normalization import normalize_doi


@dataclass(slots=True)
class _Lookup:
    task: asyncio.Task[OAResolution | None]
    waiters: int = 0

    async def cancel_and_wait(self) -> None:
        """The final waiter must drain the request even under repeated cancellation."""
        self.task.cancel()
        cleanup = asyncio.gather(self.task, return_exceptions=True)
        while not cleanup.done():
            with suppress(asyncio.CancelledError):
                await asyncio.shield(cleanup)


class CachedOAResolver:
    """Share in-flight OA lookups and reuse completed resolutions until eviction."""

    def __init__(
        self,
        resolver: OAResolver,
        *,
        capacity: int = 10_000,
        key: InstanceKey | None = None,
        private_options: bool = False,
    ) -> None:
        if capacity <= 0:
            raise ValueError("cache capacity must be positive")
        self.name = resolver.name
        self.key = key
        self.private_options = private_options
        self._resolver = resolver
        self._capacity = capacity
        self._results: OrderedDict[str, OAResolution | None] = OrderedDict()
        self._inflight: dict[str, _Lookup] = {}

    async def resolve(self, doi: str) -> OAResolution | None:
        canonical = normalize_doi(doi)
        if canonical is None:
            return await self._resolver.resolve(doi)
        if canonical in self._results:
            self._results.move_to_end(canonical)
            return self._results[canonical]

        # Register each waiter before yielding. No caller owns the shared request.
        lookup = self._inflight.get(canonical)
        if lookup is None:
            lookup = _Lookup(asyncio.create_task(self._resolver.resolve(canonical)))
            self._inflight[canonical] = lookup
        lookup.waiters += 1
        try:
            result = await asyncio.shield(lookup.task)
            if result is not None and not isinstance(result, OAResolution):
                raise TypeError("OA resolver returned an invalid resolution")
            # Commit once, even if more waiters wake after this entry has been evicted.
            if self._inflight.get(canonical) is lookup:
                del self._inflight[canonical]
                self._results[canonical] = result
                if len(self._results) > self._capacity:
                    self._results.popitem(last=False)
            return result
        finally:
            lookup.waiters -= 1
            if not lookup.waiters and self._inflight.get(canonical) is lookup:
                del self._inflight[canonical]
                if not lookup.task.done():
                    await lookup.cancel_and_wait()
