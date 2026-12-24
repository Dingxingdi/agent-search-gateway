import asyncio
import logging
from dataclasses import replace

import pytest

from agent_search_gateway.academic.cached_resolver import CachedOAResolver
from agent_search_gateway.academic.enrichment import enrich_paper_records
from agent_search_gateway.contracts.results import OAResolution
from tests.academic.test_cached_oa_resolver import _GatedResolver, _watch_followers
from tests.academic.test_oa_enrichment import _record

_FIRST = "10.1000/z"
_SECOND = "10.1000/a"
_THIRD = "10.1000/b"


async def test_distinct_lookups_overlap_and_map_independent_outcomes_in_input_order() -> None:
    keys = [_FIRST, _SECOND, _THIRD]
    entered = {key: asyncio.Event() for key in keys}
    release = {key: asyncio.Event() for key in keys}
    settled = {key: asyncio.Event() for key in keys}
    calls: list[str] = []

    class Resolver:
        name = "gated"

        async def resolve(self, doi: str) -> OAResolution:
            calls.append(doi)
            entered[doi].set()
            try:
                await release[doi].wait()
                if doi == _SECOND and calls.count(doi) == 1:
                    raise RuntimeError("temporary failure")
                return OAResolution(None, None, doi == _FIRST)
            finally:
                settled[doi].set()

    first, second, third = [_record(doi=key) for key in keys]
    duplicate = _record(doi="doi:10.1000/A")
    resolver = Resolver()
    records = [first, second, third, duplicate]
    task = asyncio.create_task(enrich_paper_records(records, resolver))
    try:
        async with asyncio.timeout(3):
            for key in keys:
                await entered[key].wait()
            assert calls == keys
            for key in reversed(keys):
                release[key].set()
                await settled[key].wait()
            assert await task == [
                replace(first, is_open_access=True),
                second,
                replace(third, is_open_access=False),
                duplicate,
            ]
            assert calls == keys
            assert await enrich_paper_records([second], resolver) == [
                replace(second, is_open_access=False)
            ]
            assert calls == [*keys, _SECOND]
    finally:
        for gate in release.values():
            gate.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)


class _AbortBatch(BaseException):
    """Unexpected non-resolver failure that must unwind the batch."""


@pytest.mark.parametrize("origin", ["parent", "resolver", "unexpected"])
async def test_batch_exit_joins_siblings_and_preserves_original_error(origin: str) -> None:
    started = asyncio.Event()
    cleaning = asyncio.Event()
    release = asyncio.Event()
    cleaned = asyncio.Event()
    children: list[asyncio.Task[object]] = []

    class Resolver:
        name = "gated"

        async def resolve(self, doi: str) -> None:
            child = asyncio.current_task()
            assert child is not None
            children.append(child)
            if doi == _FIRST:
                await started.wait()
                if origin == "unexpected":
                    raise _AbortBatch("first")
                if origin == "resolver":
                    raise asyncio.CancelledError("first")
                await release.wait()
            else:
                started.set()
                try:
                    await release.wait()
                finally:
                    cleaning.set()
                    await release.wait()
                    cleaned.set()

    records = [_record(doi=_FIRST), _record(doi=_SECOND)]
    task = asyncio.create_task(enrich_paper_records(records, Resolver()))
    try:
        async with asyncio.timeout(3):
            await started.wait()
            if origin == "parent":
                task.cancel("first")
            await cleaning.wait()
            assert not task.done()
            if origin != "unexpected":
                task.cancel("second")
            release.set()
            expected = _AbortBatch if origin == "unexpected" else asyncio.CancelledError
            with pytest.raises(expected) as caught:
                await task
            assert caught.value.args == ("first",)
            assert cleaned.is_set()
            assert len(children) == 2
            assert all(child.done() for child in children)
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(task, *children, return_exceptions=True), 3)


@pytest.mark.parametrize("cancel_leader", [True, False])
async def test_cancellation_stays_local_across_enrichments(
    cancel_leader: bool, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    underlying = _GatedResolver()
    shared, other = underlying.gates[_FIRST], underlying.gates[_SECOND]
    resolver = CachedOAResolver(underlying)
    joined = _watch_followers(resolver, monkeypatch)
    first, second = _record(doi=_FIRST), _record(doi=_SECOND)
    duplicate = _record(doi="doi:10.1000/Z")
    caplog.set_level(logging.DEBUG)
    leader = asyncio.create_task(enrich_paper_records([first], resolver))
    tasks = [leader]
    try:
        async with asyncio.timeout(3):
            await shared.entered.wait()
            follower = asyncio.create_task(enrich_paper_records([duplicate, second], resolver))
            tasks.append(follower)
            await joined.wait()
            await other.entered.wait()

            cancelled, live = (leader, follower) if cancel_leader else (follower, leader)
            cancelled.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cancelled
            assert not live.done()
            assert shared.calls == other.calls == 1
            assert shared.active == 1
            assert other.active == (1 if cancel_leader else 0)

            shared.release.set()
            other.release.set()
            if cancel_leader:
                assert await live == [
                    replace(duplicate, is_open_access=True),
                    replace(second, is_open_access=True),
                ]
            else:
                assert await live == [replace(first, is_open_access=True)]

            assert not resolver._inflight
            assert await enrich_paper_records([first, second], resolver) == [
                replace(first, is_open_access=True),
                replace(second, is_open_access=True),
            ]
            assert shared.calls == 1
            assert other.calls == (1 if cancel_leader else 2)
            events = [getattr(record, "gateway_event", "") for record in caplog.records]
            assert "paper_enrichment_failed" not in events
            assert "http_attempt_completed" not in events
    finally:
        shared.release.set()
        other.release.set()
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 3)
