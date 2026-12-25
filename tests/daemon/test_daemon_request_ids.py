import asyncio
from pathlib import Path

from agent_search_gateway.contracts.inventory import PublicInventory
from agent_search_gateway.contracts.requests import (
    SearchRequest,
    ShutdownRequest,
    StatusRequest,
    URLFetchRequest,
)
from agent_search_gateway.contracts.results import SuccessResponse
from agent_search_gateway.daemon.protocol import send_request
from agent_search_gateway.daemon.server import ForegroundDaemon
from agent_search_gateway.observability.request_ids import current_request_id
from agent_search_gateway.runtime.privacy import OptionPrivacy
from agent_search_gateway.search.selection import SelectionIndex
from agent_search_gateway.storage.paths import RuntimePaths


class _RecordingSearch:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str | None]] = []

    async def search(self, request: SearchRequest, *, request_id: str) -> str:
        self.calls.append(("search", request_id, current_request_id()))
        return f"search-{request_id}.jsonl"


class _RecordingFetch:
    def __init__(self) -> None:
        self.calls: list[str | None] = []

    async def url_fetch(self, request: URLFetchRequest) -> str:
        self.calls.append(current_request_id())
        return request.url


class _Runtime:
    public_providers: PublicInventory = ()
    option_privacy = OptionPrivacy(SelectionIndex.from_view({}), frozenset(), False)

    def __init__(self) -> None:
        self.search_orchestrator = _RecordingSearch()
        self.fetch_orchestrator = _RecordingFetch()

    async def aclose(self) -> None:
        return None


async def test_daemon_allocates_one_id_per_business_request_and_binds_context(
    tmp_path: Path,
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    runtime = _Runtime()
    paths.results_dir.mkdir(parents=True, exist_ok=True)
    (paths.results_dir / "search-00000000.jsonl").touch()
    ids = iter(["00000000", "11111111", "22222222", "33333333"])
    daemon = ForegroundDaemon(
        paths,
        runtime_factory=lambda: runtime,
        request_id_factory=ids.__next__,
    )
    daemon_task = asyncio.create_task(daemon.start())
    await daemon.ready.wait()

    assert await send_request(paths.socket_file, SearchRequest(("one",))) == SuccessResponse(
        "search-11111111.jsonl"
    )
    # A legacy liveness probe disconnects without sending a frame.
    reader, writer = await asyncio.open_unix_connection(paths.socket_file)
    try:
        writer.write_eof()
        assert await asyncio.wait_for(reader.read(), timeout=2) == b""
    finally:
        writer.close()
        await writer.wait_closed()
    assert await send_request(paths.socket_file, StatusRequest()) == SuccessResponse(
        '{"running":true,"providers":{}}'
    )
    assert await send_request(paths.socket_file, SearchRequest(question="two")) == SuccessResponse(
        "search-22222222.jsonl"
    )
    assert await send_request(
        paths.socket_file,
        URLFetchRequest("https://example.com", None),
    ) == SuccessResponse("https://example.com")

    assert runtime.search_orchestrator.calls == [
        ("search", "11111111", "11111111"),
        ("search", "22222222", "22222222"),
    ]
    assert runtime.fetch_orchestrator.calls == ["33333333"]
    assert current_request_id() is None

    await daemon.stop_for_test()
    await daemon_task


async def test_shutdown_does_not_consume_request_id(tmp_path: Path) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    runtime = _Runtime()
    ids = iter(["aaaaaaaa"])
    daemon = ForegroundDaemon(
        paths,
        runtime_factory=lambda: runtime,
        request_id_factory=ids.__next__,
    )
    daemon_task = asyncio.create_task(daemon.start())
    await daemon.ready.wait()

    assert await send_request(paths.socket_file, ShutdownRequest()) == SuccessResponse(
        "Daemon stopped."
    )
    await daemon_task

    assert next(ids) == "aaaaaaaa"
