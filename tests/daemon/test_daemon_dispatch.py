import asyncio
import json
import logging
import socket
from copy import deepcopy
from pathlib import Path

import pytest
from _pytest.logging import LogCaptureFixture

from agent_search_gateway.contracts.options import OptionsMap
from agent_search_gateway.contracts.results import ErrorResponse, SuccessResponse
from agent_search_gateway.daemon.protocol import (
    _MAX_RESPONSE_FRAME_BYTES,
    encode_response,
    parse_response_frame,
)
from agent_search_gateway.daemon.server import ForegroundDaemon
from agent_search_gateway.errors import ConfigFailure, ErrorCode, ExecutionFailure, InputFailure
from agent_search_gateway.models import (
    ProviderInventory,
    SearchEntry,
    SearchRequest,
    StatusRequest,
    URLFetchRequest,
)
from agent_search_gateway.observability.request_ids import current_request_id
from agent_search_gateway.protocol import encode_request, send_request
from agent_search_gateway.runtime import OptionPrivacy
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.url_normalization import normalize_url
from tests.support.acceptance import build_acceptance_runtime, build_filtering_acceptance_runtime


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
            one = SearchRequest(
                question="one", providers={"a": (SearchEntry("m", interface="web"),)}
            )
            two = SearchRequest(question="two", providers={"b": (SearchEntry(interface="web"),)})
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
                SearchRequest(
                    question="bad-filter", providers={"missing": (SearchEntry(interface="web"),)}
                ),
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
        self.options: list[OptionsMap | None] = []

    async def url_fetch(
        self, url: str, focus: str | None = None, *, options: OptionsMap | None = None
    ) -> str:
        self.options.append(deepcopy(options))
        return f"fetch:{url}:{focus or '-'}"


class _FakeRuntime:
    public_providers: ProviderInventory = ()
    option_privacy = OptionPrivacy()

    def __init__(self) -> None:
        self.search_orchestrator = _FakeSearch()
        self.fetch_orchestrator = _FakeFetch()
        self.close_calls = 0

    async def aclose(self) -> None:
        self.close_calls += 1


async def test_status_returns_public_interfaces_without_a_request_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    runtime = _FakeRuntime()

    def read_snapshot(self: _FakeRuntime) -> ProviderInventory:
        assert daemon._state_lock.locked()
        return (("valyu", ("web", "academic")),)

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
                "providers": {"valyu": ["web", "academic"]},
            }
            assert not daemon.shutting_down
            assert not daemon._active_workflows
            assert not runtime.search_orchestrator.calls
            assert not runtime.fetch_orchestrator.options
            assert not list(paths.results_dir.iterdir())
    finally:
        await daemon.stop_for_test()
        await task


@pytest.mark.parametrize("excess", [0, 1])
async def test_status_limits_the_twice_escaped_response(tmp_path: Path, excess: int) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    runtime = _FakeRuntime()
    prefix = "public-别名"
    base = SuccessResponse('{"running":true,"providers":{"' + prefix + '":["web"]}}')
    # Each backslash occupies four bytes after the inner and outer JSON encodings.
    space = _MAX_RESPONSE_FRAME_BYTES - len(encode_response(base).removesuffix(b"\n"))
    count, padding = divmod(space, 4)
    alias = prefix + "\\" * count + "x" * (padding + excess)
    runtime.public_providers = ((alias, ("web",)),)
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
                assert json.loads(response.text) == {"running": True, "providers": {alias: ["web"]}}
    finally:
        await daemon.stop_for_test()
        await task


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
            "web_main": (SearchEntry(extra_body={"nested": [1]}, interface="web"),),
            "main": (SearchEntry("first", interface="web"), SearchEntry("second", interface="web")),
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
            providers={"p": (SearchEntry(extra_body={"objective": "find"}, interface="web"),)},
        ),
        SearchRequest(
            ("two",),
            providers={
                "arxiv": (SearchEntry(extra_body={"order": "newest"}, interface="academic"),)
            },
        ),
        SearchRequest(
            question="three",
            providers={"llm": (SearchEntry("m", {"top_p": 0.8}, interface="web"),)},
        ),
        SearchRequest(("default",)),
    )
    fetch = URLFetchRequest("https://example.com", options={"p": {"p": {"list": [True]}}})
    try:
        async with asyncio.timeout(3):
            await daemon.ready.wait()
            for item in (*requests, fetch):
                assert isinstance(await send_request(paths.socket_file, item), SuccessResponse)
        assert [request for request, _ in runtime.search_orchestrator.calls] == list(requests)
        assert runtime.fetch_orchestrator.options == [{"p": {"p": {"list": [True]}}}]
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
        SearchRequest(("query",), providers={"exa": (SearchEntry(interface="web"),)}),
        SearchRequest(("query",)),
        SearchRequest(("query",), providers={"arxiv": (SearchEntry(interface="academic"),)}),
        SearchRequest(("query",), include_others=False),
        SearchRequest(
            question="prompt", providers={"openai_main": (SearchEntry(interface="web"),)}
        ),
        SearchRequest(question="prompt", providers={"openai_main": (SearchEntry("gpt-5"),)}),
        SearchRequest(
            question="prompt", providers={"openai_main": (SearchEntry("gpt-5", interface="web"),)}
        ),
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
        SearchRequest(
            question="provider-only", providers={"openai_main": (SearchEntry(interface="web"),)}
        ),
        SearchRequest(
            question="model", providers={"openai_main": (SearchEntry("gpt-5", interface="web"),)}
        ),
        SearchRequest(
            question="both", providers={"azure_main": (SearchEntry("gpt-5", interface="web"),)}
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
        SearchRequest(("papers",), providers={"arxiv": (SearchEntry(interface="academic"),)}),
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
            assert [p.calls for p in first.academic_providers] == [["compare"]] * 3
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
                        SearchEntry(interface="web"),
                        SearchEntry("gpt-5-mini", interface="web"),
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
