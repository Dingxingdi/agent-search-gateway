import asyncio
import logging
import ssl
import sys
from contextlib import aclosing
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from agent_search_gateway import runtime
from agent_search_gateway.config.resolve import resolve_config
from agent_search_gateway.contracts.inputs import prefer_question
from agent_search_gateway.contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
)
from agent_search_gateway.contracts.results import KeywordSearchHit
from agent_search_gateway.daemon.server import ForegroundDaemon
from agent_search_gateway.errors import ConfigFailure, ErrorCode
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime import assembly, resources
from agent_search_gateway.storage.paths import RuntimePaths
from tests.support.instance_config import runtime_config, runtime_environment
from tests.support.instance_gateway import CountingAsyncClient


@pytest.mark.parametrize("use_proxy", [False, True], ids=["direct", "environment-proxy"])
async def test_http_client_factory_has_unlimited_active_connections(
    use_proxy: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("https_proxy", "HTTPS_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:3128")
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    context = resources._prepare_direct_ssl_context()
    factory = Mock(wraps=httpx.AsyncClient)
    async with resources._create_http_client(
        factory, use_proxy=use_proxy, direct_ssl_context=context, label="example"
    ) as client:
        kwargs = factory.call_args.kwargs
        limits = kwargs["limits"]
        assert isinstance(limits, httpx.Limits)
        assert limits.max_connections is None
        assert limits.max_keepalive_connections == 20
        assert client.trust_env is use_proxy
        if not use_proxy:
            assert kwargs["trust_env"] is False
            assert kwargs["verify"] is context
            assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname

        # Inspect the selected real transport, including the environment-proxy mount.
        transport = client._transport_for_url(httpx.URL("https://gateway.example.test"))
        assert isinstance(transport, httpx.AsyncHTTPTransport)
        assert (transport is not client._transport) is use_proxy
        # httpcore represents an unlimited active connection count with sys.maxsize.
        assert transport._pool._max_connections == sys.maxsize
        assert transport._pool._max_keepalive_connections == 20


@pytest.mark.parametrize("use_proxy", [False, True])
def test_http_client_factory_never_retries_without_limits(use_proxy: bool) -> None:
    factory = Mock(side_effect=TypeError("constructor failure"))
    with pytest.raises((ConfigFailure, TypeError)):
        resources._create_http_client(
            factory,
            use_proxy=use_proxy,
            direct_ssl_context=ssl.create_default_context(),
            label="example",
        )
    factory.assert_called_once()
    assert "limits" in factory.call_args.kwargs


async def test_resource_owner_closes_registered_clients_once() -> None:
    owner = resources.RuntimeResources()
    first, second = (AsyncMock(spec=httpx.AsyncClient) for _ in range(2))
    assert owner.register(first) is first
    owner.register(second)
    owner.register(first)

    await owner.aclose()
    await owner.aclose()

    first.aclose.assert_awaited_once_with()
    second.aclose.assert_awaited_once_with()


async def test_resource_owner_continues_after_close_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    owner = resources.RuntimeResources()
    clients = [AsyncMock(spec=httpx.AsyncClient) for _ in range(3)]
    clients[1].aclose.side_effect = RuntimeError("secret-token-in-close-error")
    for client in clients:
        owner.register(client)

    with caplog.at_level(logging.WARNING, logger=runtime.__name__):
        await owner.aclose()
        await owner.aclose()

    for client in clients:
        client.aclose.assert_awaited_once_with()
    assert len(caplog.records) == 1
    assert caplog.records[0].__dict__["gateway_event"] == "runtime_client_close_failed"
    assert caplog.records[0].__dict__["gateway_fields"] == {}
    assert "secret-token" not in caplog.text
    assert not caplog.records[0].exc_info


async def test_resource_owner_preserves_primary_error_if_logging_fails(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    owner = resources.RuntimeResources()
    clients = [AsyncMock(spec=httpx.AsyncClient) for _ in range(3)]
    clients[1].aclose.side_effect = RuntimeError("close failure")
    for client in clients:
        owner.register(client)
    failing_emit = Mock(side_effect=OSError("log failure"))
    monkeypatch.setattr(caplog.handler, "emit", failing_emit)

    original = ValueError("startup failure")
    with pytest.raises(ValueError) as caught:
        try:
            raise original
        finally:
            await owner.aclose()

    failing_emit.assert_called_once()
    assert caught.value is original
    for client in clients:
        client.aclose.assert_awaited_once_with()


@pytest.mark.parametrize(
    "failure",
    [
        "second-adapter",
        "second-client",
        "llm-client",
        "close-failure",
        "cancelled-close",
        "cancel-build",
        "bind-failure",
        "success",
    ],
)
async def test_partial_build_and_startup_error_resources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    clients: list[AsyncMock] = []
    primary = ValueError("synthetic constructor failure")

    def adapter(**kwargs: object) -> Mock:
        if len(clients) == 2 and failure in {"second-adapter", "close-failure", "cancelled-close"}:
            raise primary
        if len(clients) == 1 and failure == "cancel-build":
            task = asyncio.current_task()
            assert task is not None
            task.cancel()
        return Mock(name="adapter")

    def make_client(**kwargs: object) -> httpx.AsyncClient:
        if (len(clients), failure) in {(1, "second-client"), (2, "llm-client")}:
            raise primary
        client = AsyncMock(spec=httpx.AsyncClient)
        if failure == "close-failure":
            client.aclose.side_effect = RuntimeError("synthetic close failure")
        if len(clients) == 1 and failure == "cancelled-close":
            client.aclose.side_effect = asyncio.CancelledError()
        clients.append(client)
        return client

    definition = ProviderDefinition(
        "mock",
        {
            "find": EndpointDefinition.single(
                "web", EndpointBinding(adapter, None, KeywordSearchHit, bind_search=prefer_question)
            )
        },
        authentication="none",
        required_config_keys=frozenset(),
    )
    stages = ("judge", "safety", "content_clean", "focus_summary")
    config = resolve_config(
        {
            "providers": {
                "mock": {"find": [{"enabled": True}], "credentials": [{}, {}]},
                "local": {
                    "type": "llm",
                    "protocol": "openai",
                    "api_endpoint": "chat_completions",
                    "instances": [
                        {"interface": "processing", "enabled": True, "model": stage, "name": stage}
                        for stage in stages
                    ],
                    "credentials": [{"api_url": "https://example.test", "api_key_env": "ENV_D"}],
                },
            },
            "fetch_llm": {
                stage: {"providers": [{"provider": "local", "instance": stage}]} for stage in stages
            },
        },
        {"mock": definition},
        {"ENV_D": "example"},
    )
    paths = RuntimePaths.from_home(tmp_path)

    async def build() -> assembly.Runtime:
        return await assembly.Runtime.build(config, paths, http_client_factory=make_client)

    if failure in {"bind-failure", "success"}:
        built = await build()
        if failure == "bind-failure":
            daemon = ForegroundDaemon(paths, runtime_factory=Mock(return_value=built))
            monkeypatch.setattr(
                asyncio, "start_unix_server", AsyncMock(side_effect=OSError("synthetic bind error"))
            )
            with pytest.raises(ConfigFailure, match="Failed to bind"):
                await daemon.start()
            assert not daemon.ready.is_set()
            assert not paths.socket_file.exists()
            assert daemon._runtime is None
            for client in clients:
                client.aclose.assert_awaited_once_with()
        await built.aclose()
        await built.aclose()
        assert len(clients) == 3
    elif failure == "cancel-build":
        with pytest.raises(asyncio.CancelledError):
            await asyncio.create_task(build())
        assert len(clients) == 1
    else:
        with pytest.raises(ValueError) as exc:
            await build()
        assert exc.value is primary
        assert len(clients) == (1 if failure == "second-client" else 2)
    for client in clients:
        client.aclose.assert_awaited_once_with()


@pytest.mark.parametrize(
    "failure",
    [
        "last-client",
        "LLMStages",
        "SearchExecutor",
        "FetchWorkflow",
        "public_inventory",
        "build-cancel",
        "startup-cancel",
        "shutdown",
    ],
)
async def test_fetch_only_pool_resources_close_once_at_every_runtime_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    pending_before = asyncio.all_tasks()
    field = "api_" + "key_env"
    stages = ("judge", "safety", "content_clean", "focus_summary")
    config = resolve_config(
        {
            "providers": {
                alias: {
                    "type": "llm",
                    "protocol": "openai",
                    "api_endpoint": "chat_completions",
                    "instances": (
                        [
                            {"enabled": True, "model": "search"},
                            {"interface": "processing", "enabled": True, "model": "public"},
                        ]
                        if alias == "public_only"
                        else [
                            {"interface": "processing", "name": s, "model": s, "enabled": True}
                            for s in stages
                        ]
                    ),
                    "credentials": [
                        {"api_url": f"https://{alias}-{index}.example.test", field: "SYNTHETIC"}
                        for index in range(2)
                    ],
                }
                for alias in ("public_only", "stage_only")
            },
            "fetch_llm": {
                "providers": [{"provider": "public_only", "instance": "processing"}],
                **{
                    stage: {"providers": [{"provider": "stage_only", "instance": stage}]}
                    for stage in stages
                },
            },
        },
        builtin_definitions(),
        {"SYNTHETIC": "synthetic-value"},
    )
    clients: list[httpx.AsyncClient] = []
    close_counts: list[int] = []
    primary = ValueError("synthetic assembly failure")

    class Client(httpx.AsyncClient):
        def __init__(self) -> None:
            super().__init__(transport=httpx.MockTransport(lambda request: httpx.Response(500)))
            self.index = len(clients)
            close_counts.append(0)

        async def aclose(self) -> None:
            close_counts[self.index] += 1
            await super().aclose()

    def factory(**kwargs: object) -> httpx.AsyncClient:
        if len(clients) == 3 and failure == "last-client":
            raise primary
        client = Client()
        clients.append(client)
        return client

    assembly_steps = {"LLMStages", "SearchExecutor", "FetchWorkflow", "public_inventory"}
    with monkeypatch.context() as patch:
        if failure == "build-cancel":
            patch.setattr(assembly, "LLMStages", Mock(side_effect=asyncio.CancelledError()))
        elif failure in assembly_steps:
            patch.setattr(assembly, failure, Mock(side_effect=primary))
        paths = RuntimePaths.from_home(tmp_path)

        async def build() -> assembly.Runtime:
            return await assembly.Runtime.build(config, paths, http_client_factory=factory)

        if failure == "last-client" or failure in assembly_steps:
            with pytest.raises(ValueError) as caught:
                await build()
            assert caught.value is primary
        elif failure == "build-cancel":
            with pytest.raises(asyncio.CancelledError):
                await asyncio.create_task(build())
        else:
            built = await build()
            if failure == "startup-cancel":
                daemon = ForegroundDaemon(paths, runtime_factory=Mock(return_value=built))
                patch.setattr(
                    asyncio, "start_unix_server", AsyncMock(side_effect=asyncio.CancelledError())
                )
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.create_task(daemon.start())
                assert not daemon.ready.is_set()
                assert not paths.socket_file.exists()
            await built.aclose()
            await built.aclose()

    assert len(clients) == (3 if failure == "last-client" else 4)
    assert close_counts == [1] * len(clients)
    assert all(client.is_closed for client in clients)
    async with aclosing(
        await assembly.Runtime.build(config, paths, http_client_factory=CountingAsyncClient)
    ) as rebuilt:
        assert len(rebuilt.bindings.directory) == 6
        assert [p.name for p in rebuilt.public_providers] == ["public_only"]
    assert close_counts == [1] * len(clients)
    assert asyncio.all_tasks() == pending_before


async def test_resource_owner_joins_close_during_repeated_cancellation() -> None:
    owner = resources.RuntimeResources()
    started, resume = asyncio.Event(), asyncio.Event()
    finished = []

    async def close() -> None:
        started.set()
        await resume.wait()
        finished.append(True)

    client = AsyncMock(spec=httpx.AsyncClient)
    client.aclose.side_effect = close
    owner.register(client)
    task = asyncio.create_task(owner.aclose())
    await started.wait()
    other = asyncio.create_task(owner.aclose())
    for _ in range(2):
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    assert not other.done()
    resume.set()
    await other
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished == [True]
    client.aclose.assert_awaited_once()


@pytest.mark.parametrize(
    ("provider", "endpoint", "reserved_key"),
    [
        ("brave", "web_search", "name"),
        ("jina", "reader", "http_executor"),
        ("jina", "reader", "secret"),
        ("semantic_scholar", "paper_search", "api_key"),
        ("crossref", "works", "contact_email"),
        ("unpaywall", "doi", "executor"),
        ("unpaywall", "doi", "contact_email"),
    ],
)
async def test_native_options_cannot_replace_runtime_arguments(
    tmp_path: Path, provider: str, endpoint: str, reserved_key: str
) -> None:
    # Guard optional parameters even when an anonymous member omits them.
    credential: dict[str, object] = {"api_url": "https://native.test"}
    if provider == "unpaywall":
        credential["contact_email_env"] = "CONTACT"
    if provider == "brave":
        credential["api_key_env"] = "BRAVE"
    config = resolve_config(
        runtime_config({provider: {endpoint: [{"enabled": True}], "credentials": [credential]}}),
        builtin_definitions(),
        {**runtime_environment(), "CONTACT": "tester@example.test", "BRAVE": "fixture"},
    )
    first, *rest = config.providers
    (member,) = first.credentials
    options = {**member.options, reserved_key: "PRIVATE_OVERRIDE"}
    broken = replace(first, credentials=(replace(member, options=options),))
    client = CountingAsyncClient()
    with pytest.raises(ConfigFailure, match="Reserved config key") as caught:
        await assembly.Runtime.build(
            replace(config, providers=(broken, *rest)),
            RuntimePaths.from_home(tmp_path),
            http_client_factory=lambda **_: client,
        )
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert "PRIVATE_OVERRIDE" not in str(caught.value)
    assert client.is_closed and client.close_calls == 1
