"""Runtime-local HTTP clients, Agent runners and shared quota gates."""

from __future__ import annotations

import asyncio
import logging
import os
import ssl
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, TypeVar

import httpx

from ..concurrency import CapacityGate, join_cleanup, make_capacity_gate
from ..config.connections import AgentCredential, ResolvedCredential, ResolvedProvider
from ..config.declarations import ANTIGRAVITY, ResolvedInstance
from ..config.loader import ResolvedInputLimits
from ..contracts.execution import LLMAdapters, LLMPair, NativeAdapters
from ..contracts.instances import AdapterKey, EndpointBinding, NativeAdapter, NativeInterface
from ..credentials.pool import CredentialMember, CredentialPool
from ..credentials.quota import QuotaRef
from ..credentials.rate_limit import RateGate, make_rate_gate
from ..credentials.retry import RetryPolicy
from ..errors import ConfigFailure, ErrorCode
from ..observability import log_event
from ..providers.agent.runner import AgentLaunch, AntigravityRunner
from ..providers.http import HttpExecutor
from ..providers.llm.anthropic_messages import AnthropicMessagesClient
from ..providers.llm.common import ProtocolLLMClient
from ..providers.llm.gemini_interactions import GeminiInteractionsClient
from ..providers.llm.openai_chat import OpenAIChatCompletionsClient
from ..providers.llm.openai_responses import OpenAIResponsesClient
from ..providers.llm.pooled import PooledLLMClient

if TYPE_CHECKING:
    from .preflight import PreparedDependencies

HttpClientFactory = Callable[..., httpx.AsyncClient]


def _prepare_direct_ssl_context() -> ssl.SSLContext:
    ca_file = os.environ.get("SSL_CERT_FILE")
    ca_dir = os.environ.get("SSL_CERT_DIR")
    httpx_027 = httpx.__version__.startswith("0.27.")
    try:
        # HTTPX 0.27 silently skips nonregular CA files. Newer versions let
        # OpenSSL read the source, including a bundle supplied through a pipe.
        if ca_file and httpx_027 and not os.path.isfile(ca_file):
            raise ValueError
        if not ca_file and ca_dir:
            # OpenSSL resolves capath entries lazily.
            directories = [path for path in ca_dir.split(os.pathsep) if path]
            if not all(os.path.isdir(path) for path in directories):
                raise ValueError
            if os.pathsep in ca_dir and httpx_027:
                # HTTPX 0.27 falls back to certifi for a list. Seed its normal
                # TLS policy with one requested directory, then add the others.
                if not directories:
                    # An all-empty list has no trusted roots.
                    return ssl.create_default_context(capath=ca_dir)
                context = httpx.create_ssl_context(verify=directories[0], trust_env=True)
                for directory in directories[1:]:
                    context.load_verify_locations(capath=directory)
                return context
        return httpx.create_ssl_context(verify=True, trust_env=True)
    except (OSError, ValueError):
        raise ConfigFailure(
            ErrorCode.CONFIG_ERROR, "Invalid TLS CA configuration for direct HTTP providers"
        ) from None


def _create_http_client(
    factory: HttpClientFactory,
    *,
    use_proxy: bool,
    direct_ssl_context: ssl.SSLContext | None,
    label: str,
) -> httpx.AsyncClient:
    limits = httpx.Limits(max_connections=None, max_keepalive_connections=20)
    if use_proxy:
        return factory(limits=limits)
    if direct_ssl_context is None:
        raise ConfigFailure(ErrorCode.CONFIG_ERROR, f"Missing direct TLS context for {label}")
    try:
        return factory(trust_env=False, verify=direct_ssl_context, limits=limits)
    except TypeError:
        raise ConfigFailure(
            ErrorCode.CONFIG_ERROR, f"HTTP client factory failed for direct connection to {label}"
        ) from None


class RuntimeResources:
    """Owns the physical HTTP clients allocated during runtime assembly."""

    def __init__(self) -> None:
        self._clients: dict[int, httpx.AsyncClient] = {}
        self._closing: asyncio.Task[None] | None = None

    def register(self, client: httpx.AsyncClient) -> httpx.AsyncClient:
        self._clients[id(client)] = client
        return client

    @asynccontextmanager
    async def close_on_error(self) -> AsyncIterator[None]:
        """Finish cleanup before propagating the original startup failure."""
        try:
            yield
        except BaseException:
            with suppress(asyncio.CancelledError):
                await self.aclose()
            raise

    async def aclose(self) -> None:
        if self._closing is None or (self._closing.done() and self._clients):
            self._closing = asyncio.create_task(self._close_clients())
        await join_cleanup(self._closing)

    async def _close_clients(self) -> None:
        while self._clients:
            _, client = self._clients.popitem()
            try:
                await client.aclose()
            except (asyncio.CancelledError, Exception):
                # The caller waits through join_cleanup. A cancelled transport close
                # must not interrupt cleanup of the remaining clients.
                log_event(
                    logging.getLogger(__package__), logging.ERROR, "runtime_client_close_failed"
                )


def build_agent(
    provider: ResolvedProvider,
    retry: RetryPolicy,
    prompt_max_bytes: int,
    prepared: PreparedDependencies | None = None,
) -> AntigravityRunner:
    if provider.kind != "agent" or provider.name != ANTIGRAVITY:
        raise ConfigFailure(ErrorCode.CONFIG_ERROR, "Unsupported Agent harness")
    members: list[CredentialMember[AgentLaunch]] = []
    for index, credential in enumerate(provider.credentials):
        if not isinstance(credential, AgentCredential):
            raise ConfigFailure(ErrorCode.CONFIG_ERROR, "Invalid Agent credential")
        if prepared is not None:
            command = prepared.commands[provider.name, index]
        else:
            command = credential.command
            if "/" in command:
                command = os.path.abspath(command)
        launch = AgentLaunch(
            command=command,
            timeout_seconds=credential.timeout_seconds,
            pass_env=credential.pass_env,
            rate=make_rate_gate(credential.rate_policy),
        )
        capacity = make_capacity_gate(
            credential.max_concurrency, logger=logging.getLogger(__package__)
        )
        members.append(CredentialMember(adapter=launch, capacity=capacity, rate=launch.rate))
    if not members:
        raise ConfigFailure(ErrorCode.CONFIG_ERROR, "Missing Agent credentials")
    pool = CredentialPool(
        "agent",
        provider.name,
        members,
        strategy=provider.credential_strategy,
        request_timeout_seconds=retry.request_timeout_seconds,
        error_code=ErrorCode.ALL_PROVIDERS_FAILED,
    )
    return AntigravityRunner(
        pool,
        request_timeout_seconds=retry.request_timeout_seconds,
        prompt_max_bytes=prompt_max_bytes,
    )


Adapter = TypeVar("Adapter")


@dataclass(frozen=True, slots=True)
class QuotaState:
    rate: RateGate
    capacity: CapacityGate | None


@dataclass
class HTTPPoolBuilder:
    resources: RuntimeResources
    factory: HttpClientFactory
    direct_ssl_context: ssl.SSLContext | None
    retry: RetryPolicy

    _quotas: dict[QuotaRef, QuotaState] = field(default_factory=dict, init=False, repr=False)

    def _quota(self, credential: ResolvedCredential) -> QuotaState:
        state = self._quotas.get(credential.quota_ref)
        if state is None:
            state = QuotaState(
                make_rate_gate(credential.rate_policy),
                make_capacity_gate(
                    credential.max_concurrency, logger=logging.getLogger(__package__)
                ),
            )
            self._quotas[credential.quota_ref] = state
        return state

    async def build_pool(
        self,
        namespace: str,
        provider: ResolvedProvider,
        create_adapter: Callable[[ResolvedCredential, HttpExecutor], Adapter],
    ) -> tuple[CredentialPool[Adapter], Adapter]:
        error_code = (
            ErrorCode.LLM_STAGE_FAILED if namespace == "llm" else ErrorCode.ALL_PROVIDERS_FAILED
        )
        members: list[CredentialMember[Adapter]] = []
        for credential in provider.http_credentials:
            state = self._quota(credential)
            client = self.resources.register(
                _create_http_client(
                    self.factory,
                    use_proxy=provider.use_proxy,
                    direct_ssl_context=self.direct_ssl_context,
                    label=f"{namespace} provider {provider.name}",
                )
            )
            executor = HttpExecutor(
                client,
                self.retry,
                provider_name=provider.name,
                rate_gate=state.rate,
                rate_limit_error_code=error_code,
            )
            adapter = create_adapter(credential, executor)
            members.append(CredentialMember(adapter, state.capacity, state.rate))
            # Startup can be cancelled between physical allocations.
            await asyncio.sleep(0)
        if not members:
            raise ConfigFailure(
                ErrorCode.CONFIG_ERROR,
                f"Missing credentials for {namespace} provider {provider.name}",
            )
        pool = CredentialPool(
            namespace,
            provider.name,
            members,
            strategy=provider.credential_strategy,
            request_timeout_seconds=self.retry.request_timeout_seconds,
            error_code=error_code,
        )
        return pool, members[0].adapter

    async def build_llm(
        self, provider: ResolvedProvider, request_body_bytes: int
    ) -> Mapping[LLMPair, PooledLLMClient]:
        create = _llm_adapters(provider, self.retry, request_body_bytes)
        pool, first = await self.build_pool("llm", provider, create)
        return MappingProxyType({pair: PooledLLMClient(pool, pair, first) for pair in first})


def llm_adapter_key(item: ResolvedInstance) -> LLMPair:
    if not item.protocol or not item.endpoint:
        raise ConfigFailure(ErrorCode.CONFIG_ERROR, "Missing LLM protocol or endpoint")
    return item.protocol, item.endpoint


def _llm_adapters(
    provider: ResolvedProvider, retry: RetryPolicy, request_body_bytes: int
) -> Callable[[ResolvedCredential, HttpExecutor], LLMAdapters]:
    factories: dict[LLMPair, type[ProtocolLLMClient]] = {
        ("anthropic", "messages"): AnthropicMessagesClient,
        ("gemini", "interactions"): GeminiInteractionsClient,
        ("openai", "chat_completions"): OpenAIChatCompletionsClient,
        ("openai", "responses"): OpenAIResponsesClient,
    }
    active: dict[LLMPair, type[ProtocolLLMClient]] = {}
    for item in provider.instances:
        if not item.enabled:
            continue
        pair = llm_adapter_key(item)
        factory = factories.get(pair)
        if factory is None:
            raise ConfigFailure(ErrorCode.CONFIG_ERROR, "Unsupported LLM protocol and endpoint")
        active[pair] = factory
    if not active:
        raise ConfigFailure(ErrorCode.CONFIG_ERROR, "Missing active LLM instance")

    def create(credential: ResolvedCredential, executor: HttpExecutor) -> LLMAdapters:
        api_url = credential.options.get("api_url")
        if not isinstance(api_url, str) or credential.api_key is None:
            raise ConfigFailure(
                ErrorCode.CONFIG_ERROR, f"Invalid configuration for LLM provider {provider.name}"
            )
        return MappingProxyType(
            {
                pair: factory(
                    name=provider.name,
                    api_url=api_url,
                    secret=credential.api_key,
                    executor=executor,
                    request_body_bytes=request_body_bytes,
                    retry_policy=retry,
                )
                for pair, factory in active.items()
            }
        )

    return create


def native_adapter_key(item: ResolvedInstance) -> AdapterKey:
    assert item.endpoint is not None and item.interface != "processing"
    return item.endpoint, item.interface


_RUNTIME_ARGUMENTS = frozenset(
    {"name", "http_executor", "secret", "executor", "api_key", "contact_email"}
)


def _create_adapter(
    name: str,
    interface: NativeInterface,
    binding: EndpointBinding,
    credential: ResolvedCredential,
    executor: HttpExecutor,
) -> NativeAdapter:
    # Optional credentials remain runtime-owned even for anonymous members.
    if not _RUNTIME_ARGUMENTS.isdisjoint(credential.options):
        raise ConfigFailure(
            ErrorCode.CONFIG_ERROR, f"Reserved config key for {interface} provider {name}"
        )
    kwargs: dict[str, object]
    if interface in ("web", "fetch"):
        kwargs = {"name": name, "http_executor": executor}
        if credential.api_key is not None:
            kwargs["secret"] = credential.api_key
    else:
        kwargs = {"executor": executor}
        if credential.api_key is not None:
            kwargs["api_key"] = credential.api_key
    if credential.contact_email is not None:
        kwargs["contact_email"] = credential.contact_email
    try:
        return binding.factory(**kwargs, **credential.options)
    except TypeError as exc:
        raise ConfigFailure(
            ErrorCode.CONFIG_ERROR, f"Invalid configuration for {interface} provider {name}"
        ) from exc


@dataclass(frozen=True, slots=True)
class ProviderResources:
    """Share one credential pool across all enabled instances of a provider."""

    target: CredentialPool[NativeAdapters] | Mapping[LLMPair, PooledLLMClient] | AntigravityRunner
    transport_kinds: tuple[str, ...] = ()

    @classmethod
    async def build(
        cls,
        provider: ResolvedProvider,
        builder: HTTPPoolBuilder,
        limits: ResolvedInputLimits,
        prepared: PreparedDependencies | None = None,
    ) -> ProviderResources:
        if provider.kind == "llm":
            return cls(await builder.build_llm(provider, limits.llm_request_body_bytes))
        if provider.kind == "agent":
            return cls(build_agent(provider, builder.retry, limits.agent_prompt_bytes, prepared))

        bindings: dict[AdapterKey, EndpointBinding] = {}
        for item in provider.instances:
            if item.enabled:
                assert isinstance(item.binding, EndpointBinding)
                bindings[native_adapter_key(item)] = item.binding

        def create(credential: ResolvedCredential, executor: HttpExecutor) -> NativeAdapters:
            return NativeAdapters(
                endpoints={
                    key: _create_adapter(provider.name, key[1], binding, credential, executor)
                    for key, binding in bindings.items()
                }
            )

        pool, _ = await builder.build_pool("native", provider, create)
        return cls(pool, provider.transport_kinds)
