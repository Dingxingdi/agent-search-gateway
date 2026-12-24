import asyncio
import logging
import time
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

import httpx
import pytest

from agent_search_gateway.academic.cached_resolver import CachedOAResolver, _SharedOALookupCancelled
from agent_search_gateway.contracts.execution import NativeAdapters
from agent_search_gateway.contracts.options import PreparedOptions
from agent_search_gateway.contracts.results import OAResolution
from agent_search_gateway.credentials.pool import CredentialMember, CredentialPool
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ErrorCode, ExecutionFailure, ProtocolFailure
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.providers.http import HttpExecutor, HttpStatusFailure
from agent_search_gateway.providers.native.pooled import PooledOAResolver
from agent_search_gateway.providers.native.unpaywall.doi import UnpaywallResolver
from tests.support.controlled import ControlledProvider, ManualClock


async def test_fixed_options_are_owned_per_member_attempt_and_cache_miss() -> None:
    calls: list[tuple[str, object, bool]] = []

    class MutatingResolver:
        name = "recording"

        async def resolve(
            self, doi: str, *, effective_options: PreparedOptions | None = None
        ) -> OAResolution | None:
            assert effective_options is not None
            calls.append((doi, effective_options.values.pop("fixture"), effective_options.private))
            if len(calls) == 1:
                raise ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "try another member")
            return None

    members = [CredentialMember(NativeAdapters(resolve=MutatingResolver())) for _ in range(2)]
    options = PreparedOptions({"fixture": "original"}, private=True)
    pool = CredentialPool("oa", "recording", members)
    resolver = CachedOAResolver(PooledOAResolver(pool, effective_options=options))
    options.values.clear()

    assert await resolver.resolve("10.1000/ONE") is None
    assert await resolver.resolve("10.1000/one") is None
    assert await resolver.resolve("10.1000/two") is None
    assert calls == [
        ("10.1000/one", "original", True),
        ("10.1000/one", "original", True),
        ("10.1000/two", "original", True),
    ]


class RecordingResolver:
    name = "recording"

    def __init__(self, response: OAResolution | None = None) -> None:
        self.response = response
        self.calls: list[str] = []

    async def resolve(self, doi: str) -> OAResolution | None:
        self.calls.append(doi)
        return self.response


async def test_canonical_doi_variants_reuse_the_exact_closed_resolution() -> None:
    closed = OAResolution(landing_url=None, pdf_url=None, is_open_access=False)
    underlying = RecordingResolver(closed)
    resolver = CachedOAResolver(underlying)

    assert resolver.name == underlying.name
    assert await resolver.resolve(" DOI:10.1000/EXAMPLE ") is closed

    underlying.response = None
    assert await resolver.resolve("10.1000/example") is closed
    assert await resolver.resolve("https://doi.org/10.1000/Example") is closed
    assert await resolver.resolve("https://doi.org/10.1000%2FExample") is closed
    assert underlying.calls == ["10.1000/example"]


@pytest.mark.parametrize(
    "response", [OAResolution(None, None, True), None], ids=["found", "missing"]
)
async def test_hits_refresh_lru_order(response: OAResolution | None) -> None:
    underlying = RecordingResolver(response)
    resolver = CachedOAResolver(underlying, capacity=2)
    a, b, c = "10.1000/a", "10.1000/b", "10.1000/c"

    for doi in (a, b, a, c, a, c, b):
        assert await resolver.resolve(doi) is response

    assert underlying.calls == [a, b, c, b]


async def test_default_capacity_evicts_only_after_ten_thousand_entries() -> None:
    underlying = RecordingResolver()
    resolver = CachedOAResolver(underlying)
    for index in range(10_000):
        await resolver.resolve(f"10.1000/{index}")

    await resolver.resolve("10.1000/0")
    assert len(underlying.calls) == 10_000

    await resolver.resolve("10.1000/10000")
    await resolver.resolve("10.1000/0")
    await resolver.resolve("10.1000/1")
    assert len(underlying.calls) == 10_002
    assert underlying.calls[-2:] == ["10.1000/10000", "10.1000/1"]


@pytest.mark.parametrize("capacity", [0, -1])
def test_capacity_must_be_positive(capacity: int) -> None:
    with pytest.raises(ValueError, match="capacity must be positive"):
        CachedOAResolver(RecordingResolver(), capacity=capacity)


async def test_resolver_instances_cache_independently() -> None:
    response = OAResolution(None, None, True)
    underlying = RecordingResolver(response)
    first = CachedOAResolver(underlying)
    doi = "10.1000/example"
    assert await first.resolve(doi) is response

    underlying.response = None
    second = CachedOAResolver(underlying)
    assert await second.resolve(doi) is None
    assert await first.resolve(doi) is response
    assert underlying.calls == [doi, doi]


@pytest.mark.parametrize(
    "response", [OAResolution(None, None, True), None], ids=["found", "missing"]
)
async def test_completed_result_has_no_time_expiry(
    monkeypatch: pytest.MonkeyPatch, response: OAResolution | None
) -> None:
    clock = ManualClock()
    monkeypatch.setattr(time, "time", clock.monotonic)
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    underlying = RecordingResolver(response)
    resolver = CachedOAResolver(underlying)
    doi = "10.1000/example"

    assert await resolver.resolve(doi) is response
    await clock.advance_to(365 * 24 * 60 * 60)
    assert await resolver.resolve(doi) is response
    assert underlying.calls == [doi]


async def test_invalid_doi_bypasses_cache_with_original_input() -> None:
    underlying = RecordingResolver()
    resolver = CachedOAResolver(underlying)
    invalid = " DOI:invalid "
    assert await resolver.resolve(invalid) is None

    underlying.response = OAResolution(None, None, True)
    assert await resolver.resolve(invalid) is underlying.response
    assert underlying.calls == [invalid, invalid]


def _pooled_unpaywall(client: httpx.AsyncClient, *, attempts: int = 1) -> PooledOAResolver:
    members: list[CredentialMember[NativeAdapters]] = [
        CredentialMember(
            NativeAdapters(
                resolve=UnpaywallResolver(
                    HttpExecutor(client, RetryPolicy(attempts, 0, 0, 5), provider_name="unpaywall"),
                    contact_email=SecretValue(f"member{index}@example.test"),
                )
            )
        )
        for index in (1, 2)
    ]
    return PooledOAResolver(CredentialPool("oa", "unpaywall", members))


async def test_pooled_unpaywall_reuses_404_and_closed_results(
    caplog: pytest.LogCaptureFixture,
) -> None:
    requests: list[tuple[str, str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append((request.url.path, request.url.params["email"]))
        if request.url.path.endswith("/missing"):
            return httpx.Response(404, text="not found")
        return httpx.Response(
            200,
            json={"is_oa": False, "oa_status": "closed", "oa_locations": []},
        )

    caplog.set_level(logging.DEBUG)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        resolver = CachedOAResolver(_pooled_unpaywall(client))
        assert await resolver.resolve("10.1000/missing") is None
        assert await resolver.resolve("doi:10.1000/MISSING") is None
        assert requests == [("/v2/10.1000/missing", "member1@example.test")]

        closed = await resolver.resolve("10.1000/closed")
        assert closed == OAResolution(None, None, False, oa_status="closed")
        assert await resolver.resolve("https://doi.org/10.1000/CLOSED") is closed

    assert requests == [
        ("/v2/10.1000/missing", "member1@example.test"),
        ("/v2/10.1000/closed", "member2@example.test"),
    ]
    selections = [
        record
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "credential_selected"
    ]
    assert len(selections) == 2


@pytest.mark.parametrize(
    ("status", "failure_type", "failed_attempts"),
    [
        (401, HttpStatusFailure, 2),
        (403, HttpStatusFailure, 2),
        (429, HttpStatusFailure, 4),
        (503, HttpStatusFailure, 4),
        (200, ProtocolFailure, 2),
    ],
    ids=["unauthorized", "forbidden", "rate-limited", "unavailable", "invalid-envelope"],
)
async def test_pooled_unpaywall_terminal_failure_is_retried_on_later_lookup(
    status: int,
    failure_type: type[ExecutionFailure],
    failed_attempts: int,
) -> None:
    requests: list[str] = []
    recovered = False

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.params["email"])
        if recovered:
            return httpx.Response(
                200, json={"is_oa": True, "oa_status": "green", "oa_locations": []}
            )
        return httpx.Response(status, json={"error": "unavailable"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        resolver = CachedOAResolver(_pooled_unpaywall(client, attempts=2))
        doi = "10.1000/recoverable"
        with pytest.raises(failure_type) as caught:
            await resolver.resolve(doi)
        if isinstance(caught.value, HttpStatusFailure):
            assert caught.value.status_code == status
        else:
            assert caught.value.diagnostics["category"] == "invalid_envelope"
        assert len(requests) == failed_attempts
        assert set(requests) == {"member1@example.test", "member2@example.test"}

        recovered = True
        result = await resolver.resolve(doi)
        assert result == OAResolution(None, None, True, oa_status="green")
        assert await resolver.resolve(doi) is result
        assert len(requests) == failed_attempts + 1


async def test_invalid_doi_preserves_native_unpaywall_protocol_failure() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        pytest.fail("Invalid DOI reached HTTP transport")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        resolver = CachedOAResolver(_pooled_unpaywall(client))
        with pytest.raises(ProtocolFailure, match="invalid DOI supplied to resolver") as caught:
            await resolver.resolve(" DOI:invalid ")

    assert caught.value.code is ErrorCode.PROTOCOL_ERROR


@pytest.mark.parametrize("outcome", ["found", "missing", "invalid"])
async def test_singleflight_shares_one_pooled_lookup_for_equal_keys(
    outcome: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    requests: list[str] = []
    doi = "10.1000/example"

    async def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        entered.set()
        await release.wait()
        if outcome == "invalid":
            return httpx.Response(200, json={"error": "invalid envelope"})
        if outcome == "missing":
            return httpx.Response(404)
        return httpx.Response(200, json={"is_oa": True, "oa_status": "green", "oa_locations": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        resolver = CachedOAResolver(_pooled_unpaywall(client))
        joined = _watch_followers(resolver, monkeypatch)

        tasks = [asyncio.create_task(resolver.resolve(doi))]
        try:
            async with asyncio.timeout(3):
                await entered.wait()
                tasks.append(asyncio.create_task(resolver.resolve("doi:10.1000/EXAMPLE")))
                await joined.wait()
                release.set()
                first, second = await asyncio.gather(*tasks, return_exceptions=True)
                if outcome == "invalid":
                    # One failed logical lookup tries both credential members.
                    assert requests == [f"/v2/{doi}"] * 2
                    assert isinstance(first, ProtocolFailure)
                    assert second is first
                    outcome = "found"
                    assert await resolver.resolve(doi) is not None
                    assert requests == [f"/v2/{doi}"] * 3
                else:
                    expected = OAResolution(None, None, True, oa_status="green")
                    assert first == (expected if outcome == "found" else None)
                    assert second is first
                    assert await resolver.resolve(doi) is first
                    assert requests == [f"/v2/{doi}"]
        finally:
            release.set()
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 3)


_DOI = "10.1000/equal"
_OTHER = "10.1000/other"


class _GatedResolver:
    name = "gated"

    def __init__(self) -> None:
        self.gates: defaultdict[str, ControlledProvider] = defaultdict(ControlledProvider)
        self.response: OAResolution | None = OAResolution(None, None, True)

    async def resolve(self, doi: str) -> OAResolution | None:
        return await self.gates[doi].run(self.response)


@asynccontextmanager
async def _lookups(
    underlying: _GatedResolver, resolver: CachedOAResolver
) -> AsyncIterator[Callable[[str], asyncio.Task[OAResolution | None]]]:
    tasks: list[asyncio.Task[OAResolution | None]] = []

    def start(doi: str) -> asyncio.Task[OAResolution | None]:
        task = asyncio.create_task(resolver.resolve(doi))
        tasks.append(task)
        return task

    try:
        async with asyncio.timeout(3):
            yield start
    finally:
        for gate in underlying.gates.values():
            gate.release.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 3)


@pytest.mark.parametrize("response", [OAResolution(None, None, False), None])
async def test_new_leader_rechecks_cache_after_previous_leader_commits(
    monkeypatch: pytest.MonkeyPatch, response: OAResolution | None
) -> None:
    underlying = _GatedResolver()
    underlying.response = response
    gate = underlying.gates[_DOI]
    resolver = CachedOAResolver(underlying)
    do = resolver._singleflight.do
    missed = asyncio.Event()
    resume = asyncio.Event()
    leaders = 0

    async def pause_after_miss(
        key: str,
        factory: Callable[[], Awaitable[OAResolution | None]],
        *,
        on_leader: Callable[[], None] | None = None,
        on_follower: Callable[[], None] | None = None,
    ) -> OAResolution | None:
        def record_leader() -> None:
            nonlocal leaders
            leaders += 1
            if on_leader:
                on_leader()

        if leaders:
            missed.set()
            await resume.wait()
        return await do(key, factory, on_leader=record_leader, on_follower=on_follower)

    monkeypatch.setattr(resolver._singleflight, "do", pause_after_miss)
    async with _lookups(underlying, resolver) as start:
        first = start(_DOI)
        await gate.entered.wait()
        second = start(_DOI)
        try:
            await missed.wait()
            gate.release.set()
            assert await first is response
            assert not resolver._singleflight._inflight
        finally:
            resume.set()
        assert await second is response
        assert leaders == 2
        assert gate.calls == 1


def _watch_followers(resolver: CachedOAResolver, monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    joined = asyncio.Event()
    do = resolver._singleflight.do

    async def observe(
        key: str,
        factory: Callable[[], Awaitable[OAResolution | None]],
        *,
        on_leader: Callable[[], None] | None = None,
        on_follower: Callable[[], None] | None = None,
    ) -> OAResolution | None:
        def record_follower() -> None:
            if on_follower:
                on_follower()
            joined.set()

        return await do(key, factory, on_leader=on_leader, on_follower=record_follower)

    monkeypatch.setattr(resolver._singleflight, "do", observe)
    return joined


async def test_leader_cancellation_fails_only_the_shared_lookup_for_live_follower(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    underlying = _GatedResolver()
    gate, other = underlying.gates[_DOI], underlying.gates[_OTHER]
    resolver = CachedOAResolver(underlying)
    joined = _watch_followers(resolver, monkeypatch)
    async with _lookups(underlying, resolver) as start:
        leader = start(_DOI)
        await gate.entered.wait()
        follower = start(_DOI)
        await joined.wait()
        independent = start(_OTHER)
        await other.entered.wait()

        leader.cancel("caller detail")
        with pytest.raises(asyncio.CancelledError):
            await leader
        with pytest.raises(
            _SharedOALookupCancelled, match="^Shared OA lookup was cancelled$"
        ) as caught:
            await follower
        assert isinstance(caught.value, RuntimeError)
        assert caught.value.__suppress_context__
        assert not follower.cancelled()
        assert gate.active == 0
        assert gate.calls == 1
        assert _DOI not in resolver._singleflight._inflight
        assert not independent.done()
        other.release.set()
        assert await independent is underlying.response

        gate.release.set()
        assert await resolver.resolve(_DOI) is underlying.response
        assert gate.calls == 2
        assert not resolver._singleflight._inflight


async def test_follower_cancellation_spares_other_callers_and_completed_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    underlying = _GatedResolver()
    gate, other = underlying.gates[_DOI], underlying.gates[_OTHER]
    completed = "10.1000/completed"
    underlying.gates[completed].release.set()
    resolver = CachedOAResolver(underlying)
    joined = _watch_followers(resolver, monkeypatch)
    async with _lookups(underlying, resolver) as start:
        leader = start(_DOI)
        await gate.entered.wait()
        survivor = start(_DOI)
        await joined.wait()
        joined.clear()
        follower = start(_DOI)
        await joined.wait()
        pending = start(_OTHER)
        await other.entered.wait()
        finished = start(completed)
        assert await finished is underlying.response

        owner = asyncio.gather(follower, pending, finished, return_exceptions=True)
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner
        assert follower.cancelled() and pending.cancelled()
        assert other.active == 0
        assert gate.active == 1
        assert not leader.done() and not survivor.done()
        gate.release.set()
        assert await leader is underlying.response
        assert await survivor is underlying.response
        assert await resolver.resolve(_DOI) is underlying.response
        assert gate.calls == 1
        assert await resolver.resolve(completed) is underlying.response
        assert underlying.gates[completed].calls == 1
        other.release.set()
        assert await resolver.resolve(_OTHER) is underlying.response
        assert other.calls == 2
        assert not resolver._singleflight._inflight


async def test_own_follower_cancellation_wins_race_with_shared_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    underlying = _GatedResolver()
    gate = underlying.gates[_DOI]
    resolver = CachedOAResolver(underlying)
    joined = _watch_followers(resolver, monkeypatch)
    async with _lookups(underlying, resolver) as start:
        leader = start(_DOI)
        await gate.entered.wait()
        follower = start(_DOI)
        await joined.wait()
        # Run after the shared future is cancelled, before the shielded waiter resumes.
        shared = resolver._singleflight._inflight[_DOI]
        shared.add_done_callback(lambda _: follower.cancel())
        leader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await leader
        with pytest.raises(asyncio.CancelledError):
            await follower
        assert shared.cancelled()
        assert follower.cancelling() == 1
        assert not resolver._singleflight._inflight
        assert gate.active == 0
        gate.release.set()
        assert await resolver.resolve(_DOI) is underlying.response
        assert gate.calls == 2
