"""Completed DOI results for an open-access resolver."""

import asyncio
from collections import OrderedDict

from ..concurrency import SingleflightGroup
from ..contracts.execution import OAResolver
from ..contracts.results import OAResolution
from .normalization import normalize_doi


class _SharedOALookupCancelled(RuntimeError):
    """Another caller cancelled the lookup shared with a live follower."""


class CachedOAResolver:
    """Share in-flight OA lookups and reuse completed resolutions until eviction."""

    def __init__(self, resolver: OAResolver, *, capacity: int = 10_000) -> None:
        if capacity <= 0:
            raise ValueError("cache capacity must be positive")
        self.name = resolver.name
        self._resolver = resolver
        self._capacity = capacity
        self._results: OrderedDict[str, OAResolution | None] = OrderedDict()
        self._singleflight = SingleflightGroup[str, OAResolution | None]()

    async def resolve(self, doi: str) -> OAResolution | None:
        canonical = normalize_doi(doi)
        if canonical is None:
            return await self._resolver.resolve(doi)
        if canonical in self._results:
            self._results.move_to_end(canonical)
            return self._results[canonical]

        role = "unknown"

        def on_leader() -> None:
            nonlocal role
            role = "leader"

        def on_follower() -> None:
            nonlocal role
            role = "follower"

        try:
            return await self._singleflight.do(
                canonical,
                lambda: self._resolve_leader(canonical),
                on_leader=on_leader,
                on_follower=on_follower,
            )
        except asyncio.CancelledError:
            # A shielded follower can also wake because the leader cancelled its future.
            task = asyncio.current_task()
            if role == "follower" and task is not None and task.cancelling() == 0:
                raise _SharedOALookupCancelled("Shared OA lookup was cancelled") from None
            raise

    async def _resolve_leader(self, canonical: str) -> OAResolution | None:
        # A prior leader may have committed since the caller's initial miss.
        if canonical in self._results:
            self._results.move_to_end(canonical)
            return self._results[canonical]

        result = await self._resolver.resolve(canonical)
        self._results[canonical] = result
        self._results.move_to_end(canonical)
        if len(self._results) > self._capacity:
            self._results.popitem(last=False)
        return result
