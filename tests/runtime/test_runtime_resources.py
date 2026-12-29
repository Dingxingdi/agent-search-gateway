import asyncio
import logging
import ssl
import sys
from contextlib import aclosing
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType
from unittest.mock import DEFAULT, AsyncMock, Mock

import httpx
import pytest

from agent_search_gateway import runtime
from agent_search_gateway.config.connections import ResolvedProvider, bind_connections
from agent_search_gateway.config.declarations import parse_declarations
from agent_search_gateway.config.resolve import resolve_config
from agent_search_gateway.contracts.execution import LLMInvocation
from agent_search_gateway.contracts.inputs import prefer_question
from agent_search_gateway.contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
)
from agent_search_gateway.contracts.results import KeywordSearchHit
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.daemon.server import ForegroundDaemon
from agent_search_gateway.errors import ConfigFailure, ErrorCode
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.llm.anthropic_messages import AnthropicMessagesClient
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime import assembly, bindings, resources
from agent_search_gateway.storage.paths import RuntimePaths
from tests.support.http import llm_text_response
from tests.support.instance_config import (
    PROCESSOR_TOML,
    PUBLIC_POOL_TOML,
    runtime_config,
    runtime_environment,
)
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


_LLM_PATHS = {
    ("openai", "responses"): "/v1/responses",
    ("anthropic", "messages"): "/v1/messages",
    ("openai", "chat_completions"): "/v1/chat/completions",
    ("gemini", "interactions"): "/v1beta/interactions",
}


def _multi_protocol_provider(*, gemini: bool = True) -> ResolvedProvider:
    rows = [
        {
            "name": endpoint,
            "interface": "web",
            "protocol": protocol,
            "endpoint": endpoint,
            "enabled": gemini or protocol != "gemini",
            "model": "same",
            "extra_body": {"max_tokens": 100} if protocol == "anthropic" else {},
        }
        for protocol, endpoint in _LLM_PATHS
    ]
    rows.append({**rows[0], "name": "another", "model": "other"})
    credentials = [
        {"api_url": f"https://{name}.test", "api_key_env": name} for name in ("FIRST", "SECOND")
    ]
    data = {"providers": {"local": {"type": "llm", "instances": rows, "credentials": credentials}}}
    declarations = parse_declarations(data, {})
    (provider,) = bind_connections(data, declarations, {}, {"FIRST": "one", "SECOND": "two"})
    return provider


@pytest.mark.parametrize("gemini", [True, False])
async def test_two_credentials_allocate_one_executor_each_for_all_active_pairs(
    monkeypatch: pytest.MonkeyPatch, gemini: bool
) -> None:
    provider = _multi_protocol_provider(gemini=gemini)
    clients: list[CountingAsyncClient] = []
    calls: list[tuple[str, str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.host, request.url.path))
        return llm_text_response(request, request.url.path)

    def factory(**kwargs: object) -> CountingAsyncClient:
        clients.append(CountingAsyncClient(respond))
        return clients[-1]

    executor_factory = Mock(wraps=HttpExecutor)
    monkeypatch.setattr(resources, "HttpExecutor", executor_factory)
    spies = []
    for name in (
        "OpenAIResponsesClient",
        "AnthropicMessagesClient",
        "OpenAIChatCompletionsClient",
        "GeminiInteractionsClient",
    ):
        spy = Mock(wraps=getattr(resources, name))
        monkeypatch.setattr(resources, name, spy)
        spies.append(spy)

    owner = resources.RuntimeResources()
    builder = resources.HTTPPoolBuilder(owner, factory, None, RetryPolicy(1, 0, 0, 1))
    pairs = [pair for pair in _LLM_PATHS if gemini or pair[0] != "gemini"]
    async with aclosing(owner):
        views = await builder.build_llm(provider, 4096)
        assert isinstance(views, MappingProxyType)
        assert list(views) == pairs
        assert len(clients) == executor_factory.call_count == 2
        assert not calls
        assert [spy.call_count for spy in spies] == [2, 2, 2, 2 if gemini else 0]
        executors = [call.kwargs["executor"] for call in spies[0].call_args_list]
        assert executors[0] is not executors[1]
        for spy in spies[1 : len(pairs)]:
            assert [call.kwargs["executor"] for call in spy.call_args_list] == executors

        order = [*pairs, *reversed(pairs)]
        for pair in order:
            view = views[pair]
            options = {"max_tokens": 100} if pair[0] == "anthropic" else {}
            reply = await view.complete_text(
                LLMInvocation("local", "same", options), [{"role": "user", "content": "question"}]
            )
            assert reply == _LLM_PATHS[pair]
        assert calls == [
            ("first.test" if index % 2 == 0 else "second.test", _LLM_PATHS[pair])
            for index, pair in enumerate(order)
        ]
        for _ in clients:
            first = await views[pairs[0]].try_reserve()
            assert first is not None
            async with first.consume() as member:
                assert isinstance(member.adapter, MappingProxyType)
                assert list(member.adapter) == pairs
    assert all(client.is_closed and client.close_calls == 1 for client in clients)


@pytest.mark.parametrize("cancel", [False, True], ids=["second-adapter", "cancel-build"])
@pytest.mark.parametrize("close_failure", [False, True], ids=["closed", "close-error"])
async def test_multi_protocol_build_closes_each_allocated_client_once(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    cancel: bool,
    close_failure: bool,
) -> None:
    provider = _multi_protocol_provider()
    clients: list[CountingAsyncClient] = []
    failure = ValueError("second member adapter failed")

    class FailingClose(CountingAsyncClient):
        async def aclose(self) -> None:
            await super().aclose()
            raise RuntimeError("private cleanup detail")

    def factory(**kwargs: object) -> CountingAsyncClient:
        # Fail on the first close, even if another member still needs releasing.
        last = cancel or bool(clients)
        clients.append(FailingClose() if close_failure and last else CountingAsyncClient())
        if cancel:
            task = asyncio.current_task()
            assert task is not None
            task.cancel("startup interrupted")
        return clients[-1]

    adapter = Mock(wraps=AnthropicMessagesClient, side_effect=[DEFAULT, failure])
    monkeypatch.setattr(resources, "AnthropicMessagesClient", adapter)
    owner = resources.RuntimeResources()
    builder = resources.HTTPPoolBuilder(owner, factory, None, RetryPolicy(1, 0, 0, 1))

    async def build() -> None:
        async with owner.close_on_error():
            await builder.build_llm(provider, 4096)

    if cancel:
        with pytest.raises(asyncio.CancelledError, match="startup interrupted"):
            await asyncio.create_task(build())
        assert len(clients) == 1
    else:
        with pytest.raises(ValueError) as caught:
            await build()
        assert caught.value is failure
        assert len(clients) == 2
    assert all(client.is_closed and client.close_calls == 1 for client in clients)
    errors = [
        record
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "runtime_client_close_failed"
    ]
    assert len(errors) == int(close_failure)
    assert all(not record.exc_info and not vars(record)["gateway_fields"] for record in errors)
    assert "private cleanup detail" not in caplog.text


@pytest.mark.parametrize("endpoint", [None, "unsupported"])
async def test_incomplete_or_unknown_pair_stops_before_http_allocation(
    endpoint: str | None,
) -> None:
    provider = _multi_protocol_provider()
    first, *rest = provider.instances
    broken = replace(provider, instances=(*rest, replace(first, endpoint=endpoint)))
    owner = resources.RuntimeResources()
    factory = Mock(wraps=CountingAsyncClient)
    builder = resources.HTTPPoolBuilder(owner, factory, None, RetryPolicy(1, 0, 0, 1))
    async with aclosing(owner):
        with pytest.raises(ConfigFailure) as caught:
            await builder.build_llm(broken, 4096)
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    factory.assert_not_called()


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
                "mock": {
                    "instances": [
                        {"name": "find", "interface": "web", "endpoint": "find", "enabled": True}
                    ],
                    "credentials": [{}, {}],
                },
                "local": {
                    "type": "llm",
                    "instances": [
                        {
                            "protocol": "openai",
                            "endpoint": "chat_completions",
                            "interface": "processing",
                            "enabled": True,
                            "model": stage,
                            "name": stage,
                        }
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
                    "instances": (
                        [
                            {
                                "protocol": "openai",
                                "endpoint": "chat_completions",
                                "interface": "web",
                                "name": "web",
                                "enabled": True,
                                "model": "search",
                            },
                            {
                                "protocol": "openai",
                                "endpoint": "chat_completions",
                                "name": "processing",
                                "interface": "processing",
                                "enabled": True,
                                "model": "public",
                            },
                        ]
                        if alias == "public_only"
                        else [
                            {
                                "protocol": "openai",
                                "endpoint": "chat_completions",
                                "interface": "processing",
                                "name": s,
                                "model": s,
                                "enabled": True,
                            }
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
        runtime_config(
            {
                provider: {
                    "instances": [
                        {
                            "name": endpoint,
                            "endpoint": endpoint,
                            "interface": {
                                "web_search": "web",
                                "reader": "fetch",
                                "paper_search": "academic",
                                "works": "academic",
                                "doi": "resolve",
                            }[endpoint],
                            "enabled": True,
                        }
                    ],
                    "credentials": [credential],
                }
            }
        ),
        builtin_definitions(),
        {**runtime_environment(), "CONTACT": "tester@example.test", "BRAVE": "fixture"},
    )
    first, *rest = config.providers
    (member,) = first.http_credentials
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


@pytest.mark.parametrize(
    ("failure", "expected_clients", "message"),
    [
        ("allocation", 1, "Failed to initialize daemon runtime"),
        ("instance", 2, "Missing instance adapter"),
        ("socket", 2, "Failed to bind daemon socket"),
        ("unexpected-socket", 2, "Failed to bind daemon socket"),
        ("cancel", 2, "cancel startup"),
    ],
)
async def test_partial_startup_keeps_the_origin_failure_and_closes_clients_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: str,
    expected_clients: int,
    message: str,
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    paths.config_file.parent.mkdir(parents=True)
    paths.config_file.write_text(
        PROCESSOR_TOML
        + PUBLIC_POOL_TOML
        + """
        [providers.open_websearch]
        use_proxy = true
        credentials = [{}]
        [[providers.open_websearch.instances]]
        name = "search"
        interface = "web"
        endpoint = "search"
        enabled = true
        """
    )
    daemon = ForegroundDaemon(paths, environ={"POST_KEY": "fixture"})
    temporary = CountingAsyncClient()
    monkeypatch.setattr(httpx, "AsyncClient", Mock(return_value=temporary))
    clients: list[CountingAsyncClient] = []

    class FailingClose(CountingAsyncClient):
        async def aclose(self) -> None:
            await super().aclose()
            raise RuntimeError("private-cleanup")

    def allocate(*args: object, **kwargs: object) -> CountingAsyncClient:
        assert temporary.is_closed
        if clients and failure == "allocation":
            raise ValueError("private-allocation")
        if clients and failure == "cancel":
            task = asyncio.current_task()
            assert task is not None
            task.cancel(message)
        clients.append(CountingAsyncClient() if clients else FailingClose())
        return clients[-1]

    monkeypatch.setattr(resources, "_create_http_client", allocate)
    if failure == "instance":
        error = ConfigFailure(ErrorCode.CONFIG_ERROR, message)
        error.__cause__ = TypeError("private-adapter")
        bind = Mock(wraps=bindings._bind_instance, side_effect=[DEFAULT, error])
        monkeypatch.setattr(bindings, "_bind_instance", bind)
    if failure in {"socket", "unexpected-socket"}:
        fault = OSError if failure == "socket" else RuntimeError
        monkeypatch.setattr(
            asyncio, "start_unix_server", AsyncMock(side_effect=fault("private-socket"))
        )

    if failure == "cancel":
        with pytest.raises(asyncio.CancelledError, match=message):
            await asyncio.wait_for(asyncio.create_task(daemon.start()), timeout=3)
    else:
        with pytest.raises(ConfigFailure, match=message) as caught:
            await asyncio.wait_for(daemon.start(), timeout=3)
        assert caught.value.code is ErrorCode.CONFIG_ERROR
        assert caught.value.__cause__ is caught.value.__context__ is None
    assert len(clients) == expected_clients
    assert all(client.is_closed and client.close_calls == 1 for client in clients)
    assert temporary.is_closed and temporary.close_calls == 1
    assert not daemon.ready.is_set()
    assert daemon._runtime is None and daemon._server is None
    assert not paths.socket_file.exists()
    assert any(
        getattr(r, "gateway_event", None) == "runtime_client_close_failed" for r in caplog.records
    )
    assert "private-" not in caplog.text
