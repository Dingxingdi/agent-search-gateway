import asyncio
import json
import logging
import os
import signal
import socket
from collections.abc import Callable
from copy import deepcopy
from io import StringIO
from pathlib import Path

import pytest
from _pytest.logging import LogCaptureFixture

from agent_search_gateway.contracts.inventory import PublicInstance, PublicInventory, PublicProvider
from agent_search_gateway.contracts.requests import (
    FetchOverrides,
    SearchEntry,
    SearchRequest,
    ShutdownRequest,
    StatusRequest,
    URLFetchRequest,
)
from agent_search_gateway.contracts.results import ErrorResponse, SuccessResponse
from agent_search_gateway.daemon.protocol import (
    _MAX_RESPONSE_FRAME_BYTES,
    encode_request,
    encode_response,
    parse_response_frame,
    send_request,
)
from agent_search_gateway.daemon.server import ForegroundDaemon
from agent_search_gateway.errors import ConfigFailure, ErrorCode, ExecutionFailure, InputFailure
from agent_search_gateway.observability.request_ids import current_request_id
from agent_search_gateway.runtime.privacy import OptionPrivacy
from agent_search_gateway.search.selection import SelectionIndex
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.url_normalization import normalize_url


async def test_production_start_serves_instance_config_and_rejects_legacy_wire(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import AsyncMock

    import httpx

    from tests.support.agent_cli import fake_agent_path
    from tests.support.http import recording_response_transport
    from tests.support.instance_config import EXAMPLE_ENV, EXAMPLE_TOML

    monkeypatch.setenv("HOME", str(tmp_path))
    paths = RuntimePaths.default()
    paths.config_file.parent.mkdir(parents=True)
    transport, requests = recording_response_transport(
        200, b'{"results":[{"url":"https://example.org/article","content":"snippet"}]}'
    )
    monkeypatch.setattr(
        httpx.AsyncHTTPTransport, "handle_async_request", transport.handle_async_request
    )
    spawn = AsyncMock(side_effect=AssertionError("unexpected Agent launch"))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)

    broken = EXAMPLE_TOML.replace('instance = "processor"', 'instance = "missing"')
    paths.config_file.write_text(broken, encoding="utf-8")
    invalid = ForegroundDaemon(paths, environ=EXAMPLE_ENV)
    with pytest.raises(ConfigFailure) as failure:
        async with asyncio.timeout(3):
            await invalid.start()
    assert failure.value.code == ErrorCode.CONFIG_ERROR
    assert not invalid.ready.is_set()
    assert not paths.socket_file.exists()
    assert not requests
    spawn.assert_not_called()

    paths.config_file.write_text(EXAMPLE_TOML, encoding="utf-8")
    env = {**EXAMPLE_ENV, "PATH": fake_agent_path(tmp_path)}
    daemon = ForegroundDaemon(paths, environ=env)
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        tasks.create_task(daemon.start())
        await daemon.ready.wait()
        assert "fetch_llm.providers[0]" in failure.value.message
        reader, writer = await asyncio.open_unix_connection(paths.socket_file)
        try:
            writer.write(
                b'{"type":"search","question":"old","providers":{"tavily":[{"interface":"web"}]}}\n'
            )
            await writer.drain()
            rejected = parse_response_frame(await reader.readline())
            assert isinstance(rejected, ErrorResponse)
            assert rejected.error == ErrorCode.BAD_REQUEST
            assert not requests
            assert not list(paths.results_dir.iterdir())

            writer.write(
                b'{"type":"search","question":"Which studies evaluate retrieval?",'
                b'"providers":{"tavily":[{"instance":"deep","extra_body":{"max_results":5}}]}}\n'
            )
            await writer.drain()
            response = parse_response_frame(await reader.readline())
            assert isinstance(response, SuccessResponse)
        finally:
            writer.close()
            await writer.wait_closed()
        await daemon.stop_for_test()

    assert not paths.socket_file.exists()
    spawn.assert_not_called()
    assert [(r.method, str(r.url)) for r in requests] == [("POST", "https://tavily.test/search")]
    assert json.loads(requests[0].content) == {
        "query": "Which studies evaluate retrieval?",
        "search_depth": "advanced",
        "max_results": 5,
    }
    assert list(paths.results_dir.iterdir()) == [Path(response.text)]
    assert json.loads(Path(response.text).read_text(encoding="utf-8")) == {
        "type": "web",
        "url": "https://example.org/article",
        "abstract": "snippet",
    }


class _FakeSearch:
    def __init__(self) -> None:
        self.calls: list[tuple[SearchRequest, str]] = []
        self.children: list[str | None] = []

    async def search(self, request: SearchRequest, *, request_id: str) -> str:
        self.calls.append((deepcopy(request), request_id))

        async def child() -> None:
            self.children.append(current_request_id())

        await asyncio.gather(child(), child())
        if request.keywords == ("typed-failure",):
            raise ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "typed failure")
        if request.question == "no-config":
            raise ExecutionFailure(ErrorCode.NO_SEARCH_PROVIDERS, "No enabled search providers")
        if request.question == "bad-filter":
            raise InputFailure(ErrorCode.BAD_REQUEST, "Search selector has no enabled match")
        if request.question == "unexpected":
            raise RuntimeError("sensitive unexpected detail")
        return f"/results/search-{request_id}.jsonl"


async def test_daemon_dispatches_agent_request_with_selectors_and_reserved_id(
    tmp_path: Path,
) -> None:
    from tests.support.logging import structured_test_logger

    paths = RuntimePaths.from_home(tmp_path)
    paths.results_dir.mkdir(parents=True)
    collision = paths.results_dir / "search-11111111.jsonl"
    collision.write_text("existing\n")
    runtime = _FakeRuntime()
    ids = iter(["11111111", "22222222", "33333333", "44444444", "55555555", "66666666"])
    logger, stream = structured_test_logger("test.agent.dispatch")
    daemon = ForegroundDaemon(
        paths,
        runtime_factory=lambda: runtime,
        request_id_factory=ids.__next__,
        logger=logger,
    )
    task = asyncio.create_task(daemon.start())
    try:
        async with asyncio.timeout(2):
            await daemon.ready.wait()
            one = SearchRequest(question="one", providers={"a": (SearchEntry("m"),)})
            two = SearchRequest(question="two", providers={"b": (SearchEntry("web"),)})
            three = SearchRequest(question="three")
            results = await asyncio.gather(
                send_request(paths.socket_file, one),
                send_request(paths.socket_file, two),
            )
            assert list(results) == [
                SuccessResponse("/results/search-22222222.jsonl"),
                SuccessResponse("/results/search-33333333.jsonl"),
            ]
            assert await send_request(paths.socket_file, three) == SuccessResponse(
                "/results/search-44444444.jsonl"
            )
            assert await send_request(
                paths.socket_file, SearchRequest(question="no-config")
            ) == ErrorResponse(ErrorCode.NO_SEARCH_PROVIDERS, "No enabled search providers")
            assert await send_request(
                paths.socket_file,
                SearchRequest(question="bad-filter", providers={"missing": (SearchEntry("web"),)}),
            ) == ErrorResponse(ErrorCode.BAD_REQUEST, "Search selector has no enabled match")
        assert runtime.search_orchestrator.calls[:3] == [
            (one, "22222222"),
            (two, "33333333"),
            (three, "44444444"),
        ]
        assert len(runtime.search_orchestrator.calls) == 5
        assert collision.read_text() == "existing\n"
        assert "command=search" in stream.getvalue()
    finally:
        await daemon.stop_for_test()
        await task
    assert runtime.close_calls == 1


class _FakeFetch:
    def __init__(self) -> None:
        self.requests: list[URLFetchRequest] = []

    async def url_fetch(self, request: URLFetchRequest) -> str:
        self.requests.append(deepcopy(request))
        return f"fetch:{request.url}:{request.focus or '-'}"


class _FakeRuntime:
    public_providers: PublicInventory = ()
    option_privacy = OptionPrivacy(SelectionIndex.from_view({}), frozenset(), False)

    def __init__(self) -> None:
        self.search_orchestrator = _FakeSearch()
        self.fetch_orchestrator = _FakeFetch()
        self.close_calls = 0

    async def aclose(self) -> None:
        self.close_calls += 1


@pytest.mark.parametrize("terminate", [False, True], ids=["stop", "sigterm"])
async def test_shutdown_finishes_with_idle_and_backpressured_connections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, terminate: bool
) -> None:
    from agent_search_gateway.cli.commands import run_command
    from agent_search_gateway.cli.parser import build_parser

    paths = RuntimePaths.from_home(tmp_path)
    runtime = _FakeRuntime()
    large = "x" * (4 << 20)

    async def fetch(request: URLFetchRequest) -> str:
        runtime.fetch_orchestrator.requests.append(request)
        return large

    monkeypatch.setattr(runtime.fetch_orchestrator, "url_fetch", fetch)
    daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime)
    loop = asyncio.get_running_loop()
    handlers: dict[int, Callable[[], None]] = {}
    monkeypatch.setattr(loop, "add_signal_handler", handlers.__setitem__)
    monkeypatch.setattr(loop, "remove_signal_handler", handlers.pop)
    task = asyncio.create_task(
        run_command(
            build_parser().parse_args(["start"]),
            paths,
            daemon_factory=lambda *args, **kwargs: daemon,
            stdout=StringIO(),
            stderr=StringIO(),
        )
    )
    await asyncio.wait_for(daemon.ready.wait(), timeout=2)
    idle, idle_writer = await asyncio.open_unix_connection(paths.socket_file)
    blocked, blocked_writer = await asyncio.open_unix_connection(paths.socket_file)
    request = URLFetchRequest("https://example.org/")
    try:
        async with asyncio.timeout(3):
            idle_writer.write(encode_request(StatusRequest()))
            assert parse_response_frame(await idle.readline()) == SuccessResponse(
                '{"running":true,"providers":{}}'
            )
            blocked_writer.write(encode_request(request))
            assert await blocked.readexactly(1) == b"{"
            if terminate:
                handlers[signal.SIGTERM]()
            else:
                assert await send_request(paths.socket_file, ShutdownRequest()) == SuccessResponse(
                    "Daemon stopped."
                )
            await daemon.stopped.wait()
            assert await idle.read() == b""
            assert not paths.socket_file.exists()
    finally:
        for writer in (idle_writer, blocked_writer):
            writer.close()
            await writer.wait_closed()
        await daemon.stop_for_test()
        assert await task == (128 + signal.SIGTERM if terminate else 0)
    assert not handlers
    assert not daemon._connections and not daemon._idle_writers
    assert runtime.fetch_orchestrator.requests == [request]
    assert runtime.close_calls == 1


async def test_status_returns_public_instances_without_a_request_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    runtime = _FakeRuntime()

    def read_snapshot(self: _FakeRuntime) -> PublicInventory:
        assert daemon._state_lock.locked()
        return (
            PublicProvider(
                "valyu",
                "native",
                (
                    PublicInstance("general", "web", endpoint="search"),
                    PublicInstance("papers", "academic", endpoint="search"),
                ),
            ),
        )

    def unexpected_id() -> str:
        pytest.fail("status allocated a request ID")

    daemon = ForegroundDaemon(
        paths, runtime_factory=lambda: runtime, request_id_factory=unexpected_id
    )
    monkeypatch.setattr(_FakeRuntime, "public_providers", property(read_snapshot))
    task = asyncio.create_task(daemon.start())
    try:
        async with asyncio.timeout(2):
            await daemon.ready.wait()
            response = await send_request(paths.socket_file, StatusRequest())
            assert isinstance(response, SuccessResponse)
            assert json.loads(response.text) == {
                "running": True,
                "providers": {
                    "valyu": {
                        "type": "native",
                        "instances": {
                            "general": {"interface": "web", "endpoint": "search"},
                            "papers": {"interface": "academic", "endpoint": "search"},
                        },
                    }
                },
            }
            assert not daemon.shutting_down
            assert not daemon._active_workflows
            assert not runtime.search_orchestrator.calls
            assert not runtime.fetch_orchestrator.requests
            assert not list(paths.results_dir.iterdir())
    finally:
        await daemon.stop_for_test()
        await task


@pytest.mark.parametrize("excess", [0, 1])
async def test_status_limits_the_twice_escaped_response(tmp_path: Path, excess: int) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    runtime = _FakeRuntime()
    prefix = "public-别名"
    provider = {"type": "agent", "instances": {"general": {"interface": "web"}}}
    base = SuccessResponse(
        json.dumps({"running": True, "providers": {prefix: provider}}, separators=(",", ":"))
    )
    # Each backslash occupies four bytes after the inner and outer JSON encodings.
    space = _MAX_RESPONSE_FRAME_BYTES - len(encode_response(base).removesuffix(b"\n"))
    count, padding = divmod(space, 4)
    alias = prefix + "\\" * count + "x" * (padding + excess)
    runtime.public_providers = (
        PublicProvider(alias, "agent", (PublicInstance("general", "web"),)),
    )
    daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime)
    task = asyncio.create_task(daemon.start())
    try:
        async with asyncio.timeout(5):
            await daemon.ready.wait()
            reader, writer = await asyncio.open_unix_connection(paths.socket_file)
            try:
                writer.write(encode_request(StatusRequest()))
                writer.write_eof()
                frame = await reader.read()
            finally:
                writer.close()
                await writer.wait_closed()
            assert frame.endswith(b"\n") and frame.count(b"\n") == 1
            if excess:
                error = ErrorResponse(
                    ErrorCode.PROTOCOL_ERROR, "Status response frame is too large"
                )
                assert frame == encode_response(error)
            else:
                assert len(frame) - 1 == _MAX_RESPONSE_FRAME_BYTES
                response = parse_response_frame(frame[:-1])
                assert isinstance(response, SuccessResponse)
                assert json.loads(response.text) == {
                    "running": True,
                    "providers": {alias: provider},
                }
    finally:
        await daemon.stop_for_test()
        await task


@pytest.mark.parametrize("excess", [0, 1])
async def test_outbound_fetch_frame_limit_preserves_next_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, excess: int
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    runtime = _FakeRuntime()
    prefix = "文\n"
    size = _MAX_RESPONSE_FRAME_BYTES - len(encode_response(SuccessResponse(prefix))) + 1
    text = prefix + "x" * (size + excess)

    async def fetch(request: URLFetchRequest) -> str:
        runtime.fetch_orchestrator.requests.append(request)
        return text

    monkeypatch.setattr(runtime.fetch_orchestrator, "url_fetch", fetch)
    daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime)
    request = URLFetchRequest("https://example.org/")
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        tasks.create_task(daemon.start())
        await daemon.ready.wait()
        reader, writer = await asyncio.open_unix_connection(
            paths.socket_file, limit=_MAX_RESPONSE_FRAME_BYTES + 1
        )
        try:
            writer.write(encode_request(request) + encode_request(StatusRequest()))
            await writer.drain()
            frame = await reader.readline()
            if excess:
                assert len(frame) < 128
                assert parse_response_frame(frame) == ErrorResponse(
                    ErrorCode.PROTOCOL_ERROR, "Daemon response frame is too large"
                )
            else:
                assert len(frame) == _MAX_RESPONSE_FRAME_BYTES + 1
                assert parse_response_frame(frame) == SuccessResponse(text)
            assert parse_response_frame(await reader.readline()) == SuccessResponse(
                '{"running":true,"providers":{}}'
            )
        finally:
            writer.close()
            await writer.wait_closed()
        await daemon.stop_for_test()
    assert runtime.fetch_orchestrator.requests == [request]


async def test_one_search_frame_owns_one_id_and_one_workflow(tmp_path: Path) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    runtime = _FakeRuntime()
    daemon = ForegroundDaemon(
        paths, runtime_factory=lambda: runtime, request_id_factory=lambda: "ba5eba11"
    )
    request = SearchRequest(
        keywords=("one", "two"),
        question="compare",
        providers={
            "web_main": (SearchEntry(extra_body={"nested": [1]}),),
            "main": (SearchEntry("first"), SearchEntry("second")),
        },
        include_others=True,
    )
    task = asyncio.create_task(daemon.start())
    try:
        async with asyncio.timeout(3):
            await daemon.ready.wait()
            assert await send_request(paths.socket_file, request) == SuccessResponse(
                "/results/search-ba5eba11.jsonl"
            )
            assert runtime.search_orchestrator.calls == [(request, "ba5eba11")]
            assert runtime.search_orchestrator.children == ["ba5eba11", "ba5eba11"]
            assert not daemon._active_workflows and not daemon._request_ids._active

            failure = SearchRequest(question="unexpected")
            assert await send_request(paths.socket_file, failure) == ErrorResponse(
                ErrorCode.PROTOCOL_ERROR, "Internal daemon error"
            )
            assert runtime.search_orchestrator.calls[-1] == (failure, "ba5eba11")
            assert not daemon._active_workflows and not daemon._request_ids._active
    finally:
        await daemon.stop_for_test()
        await task


async def test_daemon_forwards_canonical_options_only_to_the_matching_workflow(
    tmp_path: Path,
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    runtime = _FakeRuntime()
    daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime)
    task = asyncio.create_task(daemon.start())
    requests = (
        SearchRequest(
            ("one",),
            providers={"p": (SearchEntry(extra_body={"objective": "find"}),)},
        ),
        SearchRequest(
            ("two",),
            providers={"arxiv": (SearchEntry(extra_body={"order": "newest"}),)},
        ),
        SearchRequest(
            question="three",
            providers={"llm": (SearchEntry("m", {"top_p": 0.8}),)},
        ),
        SearchRequest(("default",)),
    )
    fetch = URLFetchRequest(
        "https://example.com", options={"p": FetchOverrides(extra_body={"p": {"list": [True]}})}
    )
    try:
        async with asyncio.timeout(3):
            await daemon.ready.wait()
            for item in (*requests, fetch):
                assert isinstance(await send_request(paths.socket_file, item), SuccessResponse)
        assert [request for request, _ in runtime.search_orchestrator.calls] == list(requests)
        assert runtime.fetch_orchestrator.requests == [fetch]
    finally:
        await daemon.stop_for_test()
        await task


async def test_daemon_forwards_selectors_and_defaults_over_socket(tmp_path: Path) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    runtime = _FakeRuntime()
    ids = iter(f"{index:08x}" for index in range(1, 9))
    daemon = ForegroundDaemon(
        paths, runtime_factory=lambda: runtime, request_id_factory=ids.__next__
    )
    task = asyncio.create_task(daemon.start())
    requests = [
        SearchRequest(("query",), providers={"exa": (SearchEntry("web"),)}),
        SearchRequest(("query",)),
        SearchRequest(("query",), providers={"arxiv": (SearchEntry("query"),)}),
        SearchRequest(("query",), include_others=False),
        SearchRequest(question="prompt", providers={"openai_main": (SearchEntry("web"),)}),
        SearchRequest(question="prompt", providers={"openai_main": (SearchEntry(),)}),
        SearchRequest(question="prompt", providers={"openai_main": (SearchEntry("mini"),)}),
        SearchRequest(question="prompt"),
    ]
    try:
        await asyncio.wait_for(daemon.ready.wait(), timeout=1)
        for request in requests:
            response = await asyncio.wait_for(send_request(paths.socket_file, request), timeout=1)
            assert isinstance(response, SuccessResponse)
        assert runtime.search_orchestrator.calls == [
            (request, f"{index:08x}") for index, request in enumerate(requests, 1)
        ]
    finally:
        await daemon.stop_for_test()
        await asyncio.wait_for(task, timeout=1)
    assert runtime.close_calls == 1


async def test_daemon_concurrent_llm_selectors_keep_request_identity(tmp_path: Path) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    runtime = _FakeRuntime()
    ids = iter(f"{index:08x}" for index in range(1, 5))
    daemon = ForegroundDaemon(
        paths, runtime_factory=lambda: runtime, request_id_factory=ids.__next__
    )
    task = asyncio.create_task(daemon.start())
    requests = [
        SearchRequest(question="provider-only", providers={"openai_main": (SearchEntry(),)}),
        SearchRequest(question="instance", providers={"openai_main": (SearchEntry("mini"),)}),
        SearchRequest(
            question="both", providers={"azure_main": (SearchEntry("mini", {"top_p": 0.8}),)}
        ),
        SearchRequest(question="default"),
    ]
    try:
        await asyncio.wait_for(daemon.ready.wait(), timeout=1)
        responses = await asyncio.wait_for(
            asyncio.gather(*(send_request(paths.socket_file, request) for request in requests)),
            timeout=1,
        )
        assert all(isinstance(response, SuccessResponse) for response in responses)
        calls = runtime.search_orchestrator.calls
        assert len(calls) == len(requests)
        assert {request_id for _, request_id in calls} == {f"{index:08x}" for index in range(1, 5)}
        assert {item.question: item for item, _ in calls} == {
            item.question: item for item in requests
        }
    finally:
        await daemon.stop_for_test()
        await asyncio.wait_for(task, timeout=1)
    assert runtime.close_calls == 1


async def test_daemon_loads_runtime_binds_socket_and_dispatches_typed_requests(
    tmp_path: Path,
    caplog: LogCaptureFixture,
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    runtime = _FakeRuntime()
    caplog.set_level(logging.ERROR)
    daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime)
    daemon_task = asyncio.create_task(daemon.start())
    await daemon.ready.wait()

    assert paths.socket_file.exists()
    assert paths.results_dir.exists()
    for request in (
        SearchRequest(("hello",)),
        SearchRequest(question="find"),
        SearchRequest(("papers",), providers={"arxiv": (SearchEntry("query"),)}),
    ):
        response = await send_request(paths.socket_file, request)
        assert isinstance(response, SuccessResponse)
        request_id = runtime.search_orchestrator.calls[-1][1]
        assert len(request_id) == 8
        assert response.text == f"/results/search-{request_id}.jsonl"
    assert await send_request(
        paths.socket_file,
        URLFetchRequest("https://example.com", "topic"),
    ) == SuccessResponse("fetch:https://example.com:topic")
    assert await send_request(
        paths.socket_file,
        SearchRequest(("typed-failure",)),
    ) == ErrorResponse(ErrorCode.ALL_PROVIDERS_FAILED, "typed failure")
    unexpected = await send_request(
        paths.socket_file,
        SearchRequest(question="unexpected"),
    )
    assert unexpected == ErrorResponse(ErrorCode.PROTOCOL_ERROR, "Internal daemon error")
    assert "sensitive unexpected detail" not in caplog.text

    reader, writer = await asyncio.open_unix_connection(path=paths.socket_file)
    writer.write(b'not-json\n{"type":"unknown"}\n')
    await writer.drain()
    first = await reader.readline()
    second = await reader.readline()
    writer.close()
    await writer.wait_closed()
    assert b'"error":"bad_request"' in first
    assert b'"error":"bad_request"' in second

    await daemon.stop_for_test()
    await daemon_task
    assert runtime.close_calls == 1
    assert not paths.socket_file.exists()


async def test_restart_discards_mixed_search_admissions_and_keeps_results(tmp_path: Path) -> None:
    from tests.support.acceptance import (
        build_acceptance_runtime,
        build_filtering_acceptance_runtime,
    )

    paths = RuntimePaths.from_home(tmp_path)
    first = build_acceptance_runtime(paths)
    daemon = ForegroundDaemon(
        paths, runtime_factory=lambda: first, request_id_factory=lambda: "11111111"
    )
    task = asyncio.create_task(daemon.start())
    path = paths.results_dir / "search-11111111.jsonl"
    url = normalize_url("https://example.com/article")
    try:
        async with asyncio.timeout(3):
            await daemon.ready.wait()
            request = SearchRequest(("term",), question="compare")
            assert await send_request(paths.socket_file, request) == SuccessResponse(str(path))
            assert first.store.get(url) is not None
            assert [p.calls for p in first.academic_providers] == [["term"]] * 3
            assert first.oa_resolver.calls == ["10.1000/acceptance-shared"]
            saved = path.read_bytes()
            assert b"https://example.com/llm" in saved
    finally:
        await daemon.stop_for_test()
        await task

    fresh = build_filtering_acceptance_runtime(paths)
    ids = iter(["11111111", "22222222"])
    restarted = ForegroundDaemon(
        paths, runtime_factory=lambda: fresh, request_id_factory=ids.__next__
    )
    task = asyncio.create_task(restarted.start())
    try:
        async with asyncio.timeout(3):
            await restarted.ready.wait()
            assert fresh.store.get(url) is None
            repeated = SearchRequest(
                question="compare",
                providers={
                    "openai_main": (
                        SearchEntry("web"),
                        SearchEntry("mini"),
                    )
                },
            )
            assert await send_request(paths.socket_file, repeated) == SuccessResponse(
                str(paths.results_dir / "search-22222222.jsonl")
            )
            calls = fresh.llm_clients["openai_main"].text_calls
            assert [invocation.model for invocation, _ in calls] == ["gpt-5", "gpt-5-mini"]
            assert path.read_bytes() == saved
    finally:
        await restarted.stop_for_test()
        await task
    assert first.close_calls == fresh.close_calls == 1


@pytest.mark.parametrize("failure", ["results_file", "socket_directory", "stale_socket"])
async def test_start_reports_filesystem_failure_without_taking_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from agent_search_gateway.cli.commands import run_command
    from agent_search_gateway.cli.parser import build_parser

    paths = RuntimePaths(tmp_path / "config", tmp_path / "run" / "daemon.sock", tmp_path / "out")
    if failure == "socket_directory":
        paths.socket_file.parent.write_text("keep")
    else:
        paths.socket_file.parent.mkdir()
    if failure == "results_file":
        paths.results_dir.write_text("keep")
    if failure == "stale_socket":
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stale:
            stale.bind(str(paths.socket_file))
        original = paths.socket_file.lstat()
        lstat = Path.lstat
        calls = 0

        def fail_second_inspection(path: Path) -> os.stat_result:
            nonlocal calls
            if path == paths.socket_file:
                calls += 1
                if calls == 2:
                    raise PermissionError("private diagnostic")
            return lstat(path)

        monkeypatch.setattr(Path, "lstat", fail_second_inspection)

    stdout = StringIO()
    stderr = StringIO()
    result = await run_command(
        build_parser().parse_args(["start"]), paths, stdout=stdout, stderr=stderr
    )
    assert result == 1 and not stdout.getvalue()
    error = stderr.getvalue()
    assert "private diagnostic" not in error and "Traceback" not in error
    if failure == "stale_socket":
        assert "inspect daemon socket" in error and calls == 2
        assert paths.socket_file.lstat().st_ino == original.st_ino
    else:
        assert "directory" in error
        target = paths.results_dir if failure == "results_file" else paths.socket_file.parent
        assert target.read_text() == "keep"
        assert not paths.socket_file.exists()


async def test_daemon_rejects_live_socket_and_recovers_stale_socket(tmp_path: Path) -> None:
    live_paths = RuntimePaths(
        config_file=tmp_path / "live.toml",
        socket_file=tmp_path / "live.sock",
        results_dir=tmp_path / "live-results",
    )
    live_runtime = _FakeRuntime()
    live_daemon = ForegroundDaemon(
        live_paths, runtime_factory=lambda: live_runtime, request_id_factory=lambda: "11111111"
    )
    live_task = asyncio.create_task(live_daemon.start())
    await asyncio.wait_for(live_daemon.ready.wait(), timeout=1.0)

    duplicate_runtime = _FakeRuntime()
    duplicate = ForegroundDaemon(live_paths, runtime_factory=lambda: duplicate_runtime)
    try:
        with pytest.raises(ConfigFailure, match="already running"):
            await duplicate.start()
        assert duplicate_runtime.close_calls == 0
        assert await send_request(
            live_paths.socket_file,
            SearchRequest(("still-live",)),
        ) == SuccessResponse("/results/search-11111111.jsonl")
    finally:
        await live_daemon.stop_for_test()
        await live_task

    stale_paths = RuntimePaths(
        config_file=tmp_path / "stale.toml",
        socket_file=tmp_path / "stale.sock",
        results_dir=tmp_path / "stale-results",
    )
    stale_paths.socket_file.parent.mkdir(parents=True, exist_ok=True)
    stale_socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale_socket.bind(str(stale_paths.socket_file))
    stale_socket.close()

    stale_runtime = _FakeRuntime()
    stale_daemon = ForegroundDaemon(stale_paths, runtime_factory=lambda: stale_runtime)
    stale_task = asyncio.create_task(stale_daemon.start())
    await asyncio.wait_for(stale_daemon.ready.wait(), timeout=1.0)
    await stale_daemon.stop_for_test()
    await stale_task
    assert stale_runtime.close_calls == 1
    assert not stale_paths.socket_file.exists()


async def test_daemon_socket_probe_timeout_preserves_existing_socket(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = RuntimePaths(
        config_file=tmp_path / "probe-timeout.toml",
        socket_file=tmp_path / "probe-timeout.sock",
        results_dir=tmp_path / "probe-timeout-results",
    )
    paths.socket_file.parent.mkdir(parents=True, exist_ok=True)
    existing_socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    existing_socket.bind(str(paths.socket_file))
    existing_socket.listen(1)

    async def blocked_probe(*args: object, **kwargs: object) -> tuple[object, object]:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    monkeypatch.setattr(asyncio, "open_unix_connection", blocked_probe)
    monkeypatch.setattr("agent_search_gateway.daemon.server._SOCKET_PROBE_TIMEOUT_SECONDS", 0.01)
    runtime = _FakeRuntime()
    daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime)

    try:
        with pytest.raises(ConfigFailure, match="did not respond in time"):
            await daemon.start()
        assert paths.socket_file.exists()
        assert runtime.close_calls == 0
    finally:
        existing_socket.close()
        paths.socket_file.unlink(missing_ok=True)


async def test_daemon_cancellation_cleans_up_runtime_and_socket(tmp_path: Path) -> None:
    paths = RuntimePaths(
        config_file=tmp_path / "cancel.toml",
        socket_file=tmp_path / "cancel.sock",
        results_dir=tmp_path / "cancel-results",
    )
    runtime = _FakeRuntime()
    daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime)
    task = asyncio.create_task(daemon.start())
    await asyncio.wait_for(daemon.ready.wait(), timeout=1.0)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert runtime.close_calls == 1
    assert not paths.socket_file.exists()


async def test_startup_preserves_listener_created_after_probe(tmp_path: Path) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    runtime = _FakeRuntime()
    with socket.socket(socket.AF_UNIX) as competitor:

        def occupy_path() -> _FakeRuntime:
            competitor.bind(str(paths.socket_file))
            competitor.listen(1)
            return runtime

        daemon = ForegroundDaemon(paths, runtime_factory=occupy_path)
        with pytest.raises(ConfigFailure, match="Failed to bind"):
            async with asyncio.timeout(1):
                await daemon.start()
        assert not daemon.ready.is_set()
        assert runtime.close_calls == 1
        assert paths.socket_file.is_socket()
        with socket.socket(socket.AF_UNIX) as probe:
            probe.connect(str(paths.socket_file))
            competitor.settimeout(1)
            peer, _ = competitor.accept()
            peer.close()


async def test_shutdown_leaves_replacement_symlink_untouched(tmp_path: Path) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    daemon = ForegroundDaemon(paths, runtime_factory=_FakeRuntime)
    moved = tmp_path / "moved.sock"
    async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
        tasks.create_task(daemon.start())
        await daemon.ready.wait()
        paths.socket_file.rename(moved)
        paths.socket_file.symlink_to(moved)
        await daemon.stop_for_test()
    assert paths.socket_file.is_symlink()
    assert moved.is_socket()


async def test_dispatch_failure_before_binding_does_not_leak_or_break_next_frame(
    tmp_path: Path, caplog: LogCaptureFixture
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    runtime = _FakeRuntime()

    def unavailable_id() -> str:
        raise RuntimeError("private failure context")

    daemon = ForegroundDaemon(
        paths, runtime_factory=lambda: runtime, request_id_factory=unavailable_id, debug=True
    )
    async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
        tasks.create_task(daemon.start())
        await daemon.ready.wait()
        reader, writer = await asyncio.open_unix_connection(paths.socket_file)
        try:
            writer.write(encode_request(SearchRequest(question="private query")))
            writer.write(encode_request(StatusRequest()))
            await writer.drain()
            assert parse_response_frame(await reader.readline()) == ErrorResponse(
                ErrorCode.PROTOCOL_ERROR, "Internal daemon error"
            )
            assert parse_response_frame(await reader.readline()) == SuccessResponse(
                '{"running":true,"providers":{}}'
            )
        finally:
            writer.close()
            await writer.wait_closed()
        await daemon.stop_for_test()
    assert "private failure context" not in caplog.text
    assert "private query" not in caplog.text
    assert not runtime.search_orchestrator.calls
    assert not daemon._request_ids._active
