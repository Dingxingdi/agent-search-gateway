import asyncio
import logging
import re
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock

import httpx
import pytest

from agent_search_gateway.config import AgentCredential, resolve_config
from agent_search_gateway.config.connections import ResolvedCredential
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.inventory import PublicInventory
from agent_search_gateway.contracts.options import PreparedOptions
from agent_search_gateway.contracts.requests import (
    FetchOverrides,
    SearchEntry,
    SearchRequest,
    StatusRequest,
    URLFetchRequest,
)
from agent_search_gateway.contracts.results import ErrorResponse, SuccessResponse
from agent_search_gateway.credentials.pool import CredentialPool
from agent_search_gateway.credentials.rate_limit import RateGate
from agent_search_gateway.daemon.protocol import encode_request, parse_response_frame, send_request
from agent_search_gateway.daemon.server import ForegroundDaemon
from agent_search_gateway.errors import ConfigFailure, ErrorCode, ExecutionFailure
from agent_search_gateway.observability import SecretValue, configure_debug_logging, log_event
from agent_search_gateway.providers.native.pooled import PooledWebProvider
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime import Runtime
from agent_search_gateway.runtime.preflight import PreparedDependencies
from agent_search_gateway.runtime.privacy import OptionPrivacy
from agent_search_gateway.search.selection import SelectionIndex
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.url_normalization import normalize_url
from tests.runtime.test_academic_runtime_assembly import build_oa_runtime
from tests.runtime.test_provider_options import _config
from tests.support.agent_cli import fake_agent_path


class _Search:
    async def search(self, request: SearchRequest, *, request_id: str) -> str:
        return "result"


class _Fetch:
    async def url_fetch(self, request: URLFetchRequest) -> str:
        return request.url


class _Runtime:
    public_providers: PublicInventory = ()
    option_privacy = OptionPrivacy(SelectionIndex.from_view({}), frozenset(), False)

    def __init__(self) -> None:
        self.search_orchestrator = _Search()
        self.fetch_orchestrator = _Fetch()
        self.close_calls = 0

    async def aclose(self) -> None:
        self.close_calls += 1


async def _run_debug_daemon(paths: RuntimePaths) -> str:
    stderr = StringIO()
    session = configure_debug_logging(paths.debug_log_file, stderr=stderr)
    runtime = _Runtime()
    try:
        daemon = ForegroundDaemon(
            paths,
            runtime_factory=lambda: runtime,
            debug=True,
            logging_session=session,
        )
        task = asyncio.create_task(daemon.start())
        await daemon.ready.wait()
        await daemon.stop_for_test()
        await task
        assert runtime.close_calls == 1
        return paths.debug_log_file.read_text(encoding="utf-8")
    finally:
        session.close()


async def test_debug_daemon_writes_exact_session_markers_and_appends(tmp_path: Path) -> None:
    paths = RuntimePaths.from_home(tmp_path)

    first = await _run_debug_daemon(paths)
    assert first.count("event=session_started") == 1
    assert first.count("event=session_stopped") == 1
    assert "debug=true" in first
    assert "pid=" in first

    second = await _run_debug_daemon(paths)
    assert second.count("event=session_started") == 2
    assert second.count("event=session_stopped") == 2
    assert all(
        re.match(
            r"INFO time=\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z request=- ",
            line,
        )
        for line in second.splitlines()
    )


async def test_normal_daemon_does_not_create_debug_log(tmp_path: Path) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    runtime = _Runtime()
    daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime)
    task = asyncio.create_task(daemon.start())
    await daemon.ready.wait()
    await daemon.stop_for_test()
    await task

    assert not paths.debug_log_file.exists()


@pytest.mark.parametrize("unexpected", [False, True])
async def test_runtime_failure_before_bind_has_no_successful_session_marker(
    tmp_path: Path, unexpected: bool
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    session = configure_debug_logging(paths.debug_log_file, stderr=StringIO())

    def fail_runtime() -> _Runtime:
        if unexpected:
            raise RuntimeError("private-runtime")
        raise ConfigFailure(ErrorCode.CONFIG_ERROR, "runtime failed") from OSError("private-cause")

    daemon = ForegroundDaemon(
        paths,
        runtime_factory=fail_runtime,
        debug=True,
        logging_session=session,
    )
    try:
        expected = "Failed to initialize daemon runtime" if unexpected else "runtime failed"
        with pytest.raises(ConfigFailure, match=expected) as caught:
            await daemon.start()
        assert caught.value.__cause__ is caught.value.__context__ is None
    finally:
        session.close()

    text = paths.debug_log_file.read_text(encoding="utf-8")
    assert "private-" not in text
    assert "event=session_started" not in text
    assert "event=session_stopped" not in text


async def test_default_runtime_registers_resolved_secrets_before_runtime_build(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    first_secret = SecretValue("web-secret-value")
    second_secret = SecretValue("llm-secret-value")
    third_secret = SecretValue("academic-secret-value")
    fourth_secret = SecretValue("contact-secret-value")

    def member(
        key: SecretValue | None = None, email: SecretValue | None = None
    ) -> ResolvedCredential:
        return ResolvedCredential({}, api_key=key, contact_email=email)

    def http_provider(*credentials: ResolvedCredential) -> SimpleNamespace:
        return SimpleNamespace(active=True, kind="native", use_proxy=True, credentials=credentials)

    command_path = fake_agent_path(tmp_path)
    config = SimpleNamespace(
        providers=(
            http_provider(member(), member(first_secret), member()),
            SimpleNamespace(
                active=True,
                kind="agent",
                name="antigravity",
                credentials=(AgentCredential(), AgentCredential()),
            ),
            http_provider(member(), member(second_secret)),
            http_provider(member(), member(third_secret)),
            http_provider(member(), member(), member(email=fourth_secret)),
        ),
    )
    registry = object()
    runtime = _Runtime()

    monkeypatch.setattr("agent_search_gateway.daemon.server.builtin_definitions", lambda: registry)
    monkeypatch.setattr("agent_search_gateway.daemon.server.load_toml", lambda path: {})

    def fake_resolve(
        data: object,
        received_registry: object,
        environ: object,
    ) -> object:
        assert received_registry is registry
        return config

    monkeypatch.setattr("agent_search_gateway.daemon.server.resolve_config", fake_resolve)

    async def fake_build(
        config_value: object,
        runtime_paths: RuntimePaths,
        *,
        prepared: PreparedDependencies,
    ) -> _Runtime:
        assert config_value is config and runtime_paths is paths
        assert prepared.commands == {
            ("antigravity", index): str(Path(command_path) / "agy") for index in (0, 1)
        }
        log_event(
            logging.getLogger("agent_search_gateway.runtime"),
            logging.DEBUG,
            "runtime_probe",
            detail=(
                f"{first_secret.reveal()} {second_secret.reveal()} "
                f"{third_secret.reveal()} {fourth_secret.reveal()}"
            ),
        )
        return runtime

    monkeypatch.setattr(Runtime, "build", staticmethod(fake_build))
    session = configure_debug_logging(paths.debug_log_file, stderr=StringIO())
    daemon = ForegroundDaemon(
        paths, debug=True, logging_session=session, environ={"PATH": command_path}
    )
    try:
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            group.create_task(daemon.start())
            await daemon.ready.wait()
            await daemon.stop_for_test()
    finally:
        session.close()

    text = paths.debug_log_file.read_text(encoding="utf-8")
    assert "web-secret-value" not in text
    assert "llm-secret-value" not in text
    assert third_secret.reveal() not in text
    assert fourth_secret.reveal() not in text
    assert 'detail="<redacted> <redacted> <redacted> <redacted>"' in text


async def _option_runtime(
    paths: RuntimePaths, configured: dict[str, object], calls: list[httpx.Request]
) -> Runtime:
    raw = _config()
    providers = raw["providers"]
    assert isinstance(providers, dict)
    raw["providers"] = {
        **providers,
        "tavily": {
            "instances": [
                {
                    "name": "search",
                    "interface": "web",
                    "endpoint": "search",
                    "enabled": True,
                    "extra_body": configured,
                },
                {"name": "extract", "interface": "fetch", "endpoint": "extract", "enabled": True},
            ],
            "credentials": [{"api_url": "https://web.test", "api_key_env": "WEB"}],
        },
    }
    config = resolve_config(raw, builtin_definitions(), {"WEB": "web", "LLM": "llm"})

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"results": []})

    return await Runtime.build(
        config,
        paths,
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )


async def test_status_never_touches_business_state_or_logs_payloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    calls: list[httpx.Request] = []
    runtime = await _option_runtime(paths, {"tenant": "PRIVATE_OPTION"}, calls)
    record = runtime.store.admit(normalize_url("https://page.test"), "PRIVATE_ABSTRACT")
    reserve = Mock(side_effect=AssertionError("unexpected credential selection"))
    permit = Mock(side_effect=AssertionError("unexpected rate permit"))
    monkeypatch.setattr(CredentialPool, "try_reserve", reserve)
    monkeypatch.setattr(RateGate, "permit", permit)
    stderr = StringIO()
    session = configure_debug_logging(paths.debug_log_file, stderr=stderr)
    daemon = ForegroundDaemon(
        paths, runtime_factory=lambda: runtime, debug=True, logging_session=session
    )
    task = asyncio.create_task(daemon.start())
    try:
        async with asyncio.timeout(3):
            await daemon.ready.wait()
            assert await send_request(paths.socket_file, StatusRequest()) == SuccessResponse(
                '{"running":true,"providers":{"tavily":{"type":"native","instances":{'
                '"search":{"interface":"web","endpoint":"search"},'
                '"extract":{"interface":"fetch","endpoint":"extract"}}}}}'
            )
            reader, writer = await asyncio.open_unix_connection(paths.socket_file)
            try:
                writer.write(b'{"type":"status","extra":"PRIVATE_INPUT"}\n')
                await writer.drain()
                assert parse_response_frame(await reader.readline()) == ErrorResponse(
                    ErrorCode.BAD_REQUEST, "Request fields do not match schema"
                )
            finally:
                writer.close()
                await writer.wait_closed()
            assert runtime.store._records == {record.url: record}
            reserve.assert_not_called()
            permit.assert_not_called()
            assert not calls and not list(paths.results_dir.iterdir())
            assert not daemon._active_workflows and not daemon._request_ids._active
            assert not daemon.shutting_down
    finally:
        await daemon.stop_for_test()
        await task
        session.close()
    log = paths.debug_log_file.read_text(encoding="utf-8") + stderr.getvalue()
    assert "event=session_started" in log
    assert "event=workflow_" not in log
    assert "tavily" not in log
    assert "PRIVATE_" not in log


async def test_socket_policy_failures_keep_error_precedence_and_release_ids(
    tmp_path: Path,
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    calls: list[httpx.Request] = []
    runtime = await _option_runtime(paths, {}, calls)
    daemon = ForegroundDaemon(
        paths, runtime_factory=lambda: runtime, request_id_factory=lambda: "ba5eba11"
    )
    task = asyncio.create_task(daemon.start())
    foreign = {"PRIVATE_ALIAS": FetchOverrides()}
    missing = {"PRIVATE_ALIAS": (SearchEntry(instance="web"),)}
    protected = SearchEntry(extra_body={"query": "PRIVATE_QUERY"})
    failures = (
        (SearchRequest(providers=missing), ErrorCode.EMPTY_QUERY),
        (SearchRequest(("q",), providers=missing), ErrorCode.BAD_REQUEST),
        (
            SearchRequest(
                ("q",), providers={"tavily": (SearchEntry(instance="search"),), **missing}
            ),
            ErrorCode.BAD_REQUEST,
        ),
        (SearchRequest(("q",), providers={"tavily": (protected,)}), ErrorCode.BAD_REQUEST),
        (
            SearchRequest(("q",), providers={"PRIVATE_ALIAS": (SearchEntry(instance="academic"),)}),
            ErrorCode.BAD_REQUEST,
        ),
        (
            SearchRequest(
                question="q", providers={"PRIVATE_ALIAS": (SearchEntry(instance="web"),)}
            ),
            ErrorCode.BAD_REQUEST,
        ),
        (URLFetchRequest("invalid", options=foreign), ErrorCode.INVALID_URL),
        (URLFetchRequest("https://page.test", options=foreign), ErrorCode.BAD_REQUEST),
    )
    try:
        async with asyncio.timeout(5):
            await daemon.ready.wait()
            reader, writer = await asyncio.open_unix_connection(paths.socket_file)
            try:
                for item, code in failures:
                    writer.write(encode_request(item))
                    await writer.drain()
                    response = parse_response_frame(await reader.readline())
                    assert isinstance(response, ErrorResponse)
                    assert response.error is code
                    assert "PRIVATE_" not in response.message
                    assert not daemon._active_workflows and not daemon._request_ids._active
                assert not calls and not list(paths.results_dir.iterdir())

                writer.write(b"x" * (1 << 20))
                await writer.drain()
                writer.write(b'x\n{"type":"shutdown","options":{}}\n')
                writer.write(encode_request(SearchRequest(("good",))))
                await writer.drain()
                assert parse_response_frame(await reader.readline()) == ErrorResponse(
                    ErrorCode.BAD_REQUEST, "Request frame is too large"
                )
                assert parse_response_frame(await reader.readline()) == ErrorResponse(
                    ErrorCode.BAD_REQUEST, "Request fields do not match schema"
                )
                assert parse_response_frame(await reader.readline()) == SuccessResponse(
                    str(paths.results_dir / "search-ba5eba11.jsonl")
                )
                assert not daemon._active_workflows and not daemon._request_ids._active
                assert len(calls) == 1
            finally:
                writer.close()
                await writer.wait_closed()
    finally:
        await daemon.stop_for_test()
        await task


@pytest.mark.parametrize("configured", [False, True], ids=["request", "config"])
async def test_debug_preflight_failure_keeps_private_options_out_of_tracebacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, configured: bool
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    calls: list[httpx.Request] = []
    native: dict[str, object] = {"PRIVATE_NAME": {"nested": ["PRIVATE_VALUE"]}}
    runtime = await _option_runtime(paths, native if configured else {}, calls)
    entry = SearchEntry(extra_body=None if configured else native)
    provider = runtime.bindings.search_view[InstanceKey("tavily", "search")].target
    assert isinstance(provider, PooledWebProvider)
    prepare = provider.prepare_options

    def broken_preflight(operation: str, override: dict[str, object]) -> PreparedOptions:
        prepared = prepare(operation, override)
        raise RuntimeError(f"preflight failed: {prepared.values}")

    stderr = StringIO()
    session = configure_debug_logging(paths.debug_log_file, stderr=stderr)
    daemon = ForegroundDaemon(
        paths,
        runtime_factory=lambda: runtime,
        request_id_factory=lambda: "12345678",
        debug=True,
        logging_session=session,
    )
    task = asyncio.create_task(daemon.start())
    try:
        async with asyncio.timeout(3):
            await daemon.ready.wait()
            with monkeypatch.context() as patch:
                patch.setattr(provider, "prepare_options", broken_preflight)
                response = await send_request(
                    paths.socket_file, SearchRequest(("query",), providers={"tavily": (entry,)})
                )
            assert response == ErrorResponse(ErrorCode.PROTOCOL_ERROR, "Internal daemon error")
            assert not calls and not daemon._active_workflows and not daemon._request_ids._active
            result = await send_request(paths.socket_file, SearchRequest(("again",)))
            assert result == SuccessResponse(str(paths.results_dir / "search-12345678.jsonl"))
            assert len(calls) == 1
    finally:
        await daemon.stop_for_test()
        await task
        session.close()
    log = paths.debug_log_file.read_text(encoding="utf-8") + stderr.getvalue()
    assert "event=workflow_failed" in log
    assert "PRIVATE_NAME" not in log and "PRIVATE_VALUE" not in log
    assert "traceback=" not in log


@pytest.mark.parametrize("include_others", [False, True])
def test_private_defaults_respect_selected_instance_and_claimed_names(
    include_others: bool,
) -> None:
    public = InstanceKey("valyu", "web")
    papers = InstanceKey("valyu", "academic")
    other = InstanceKey("other", "web")
    index = SelectionIndex(
        {"valyu": (public, papers), "other": (other,)}, frozenset({public, papers, other})
    )
    defaults = OptionPrivacy(index, frozenset({papers}), False)

    def private(name: str, *entries: SearchEntry) -> bool:
        return defaults.is_private(
            SearchRequest(("q",), providers={name: entries}, include_others=include_others)
        )

    web = SearchEntry(instance="web")
    assert not private("valyu", web)
    assert private("valyu", web, SearchEntry())
    assert private("valyu", SearchEntry(instance="academic"))
    assert private("other", web) is include_others


async def test_failed_plan_hides_model_and_oa_defaults_before_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = RuntimePaths.from_home(tmp_path)

    def unexpected(request: httpx.Request) -> httpx.Response:
        raise AssertionError("preflight must run before any I/O")

    runtime = await build_oa_runtime(
        paths,
        httpx.MockTransport(unexpected),
        credentials=[{}],
        command=tmp_path / "unused",
        resolve_defaults={"fixture_filter": "PRIVATE_OA"},
    )

    def fail_plan(*args: object) -> None:
        raise RuntimeError("PRIVATE_CONTENT") from ValueError("PRIVATE_CHAIN")

    monkeypatch.setattr("agent_search_gateway.search.execution.prepare_plan", fail_plan)
    stderr = StringIO()
    session = configure_debug_logging(paths.debug_log_file, stderr=stderr)
    daemon = ForegroundDaemon(
        paths, runtime_factory=lambda: runtime, debug=True, logging_session=session
    )
    task = asyncio.create_task(daemon.start())
    requests = (
        SearchRequest(question="implicit"),
        SearchRequest(("q",), providers={"openalex": (SearchEntry(instance="works"),)}),
        SearchRequest(question="agent", providers={"antigravity": (SearchEntry(instance="web"),)}),
        SearchRequest(question="llm", providers={"secondary": (SearchEntry(instance="web"),)}),
        SearchRequest(question="all", providers={"missing": (SearchEntry(),)}, include_others=True),
        SearchRequest(question="late", providers={"missing": (SearchEntry(), SearchEntry("x"))}),
    )
    try:
        async with asyncio.timeout(3):
            await daemon.ready.wait()
            for request in requests:
                assert await send_request(paths.socket_file, request) == ErrorResponse(
                    ErrorCode.PROTOCOL_ERROR, "Internal daemon error"
                )
    finally:
        await daemon.stop_for_test()
        await task
        session.close()
    for log in (paths.debug_log_file.read_text(encoding="utf-8"), stderr.getvalue()):
        assert log.count("event=workflow_failed") == len(requests)
        assert "PRIVATE_" not in log and "traceback=" not in log


async def test_debug_workflow_lifecycle_logs_are_correlated_and_payload_safe(
    tmp_path: Path,
) -> None:
    class LifecycleSearch:
        async def search(self, request: SearchRequest, *, request_id: str) -> str:
            if request.keywords == ("typed",):
                raise ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "typed failure")
            if request.keywords == ("boom",):
                raise RuntimeError("PRIVATE_ERROR") from ValueError("PRIVATE_CHAIN")
            return "result"

    paths = RuntimePaths.from_home(tmp_path)
    runtime = _Runtime()
    runtime.search_orchestrator = cast(_Search, LifecycleSearch())
    session = configure_debug_logging(paths.debug_log_file, stderr=StringIO())
    ids = iter(["11111111", "22222222", "33333333"])
    daemon = ForegroundDaemon(
        paths,
        runtime_factory=lambda: runtime,
        request_id_factory=ids.__next__,
        debug=True,
        logging_session=session,
    )
    task = asyncio.create_task(daemon.start())
    await daemon.ready.wait()

    assert await send_request(
        paths.socket_file,
        SearchRequest(("QUERY_BODY_SENTINEL",)),
    ) == SuccessResponse("result")
    assert await send_request(paths.socket_file, SearchRequest(("typed",))) == ErrorResponse(
        ErrorCode.ALL_PROVIDERS_FAILED,
        "typed failure",
    )
    assert await send_request(paths.socket_file, SearchRequest(("boom",))) == ErrorResponse(
        ErrorCode.PROTOCOL_ERROR,
        "Internal daemon error",
    )

    await daemon.stop_for_test()
    await task
    session.close()

    text = paths.debug_log_file.read_text(encoding="utf-8")
    assert "QUERY_BODY_SENTINEL" not in text
    assert "PRIVATE_" not in text
    assert all(
        re.match(
            r"[A-Z]+ time=\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z request=(?:[0-9a-f]{8}|-) ",
            line,
        )
        for line in text.splitlines()
    )
    first = [line for line in text.splitlines() if "request=11111111" in line]
    second = [line for line in text.splitlines() if "request=22222222" in line]
    third = [line for line in text.splitlines() if "request=33333333" in line]
    assert any("event=workflow_started" in line for line in first)
    assert any("event=workflow_completed" in line and "elapsed_ms=" in line for line in first)
    assert any(
        "event=workflow_failed" in line and "error_code=all_providers_failed" in line
        for line in second
    )
    assert all("traceback=" not in line for line in second)
    assert any(
        "event=workflow_failed" in line and "error_type=RuntimeError" in line for line in third
    )
    assert any("traceback=" in line for line in third)
