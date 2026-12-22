"""Resolved runtime assembly for the foreground daemon."""

import asyncio
import logging
import os
import ssl
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from functools import partial
from typing import TypeVar, cast

import httpx

from .academic.aggregator import PaperAggregator
from .academic.cached_resolver import CachedOAResolver
from .concurrency import CapacityGate, ProviderQuotaManager, join_cleanup, make_capacity_gate
from .config import (
    LLMProviderConfig,
    ResolvedAcademicProviderConfig,
    ResolvedConfig,
    ResolvedCredential,
    ResolvedOAResolverConfig,
    ResolvedWebProviderConfig,
    bind_endpoint_queries,
)
from .credential_pool import CredentialMember, CredentialPool
from .errors import ConfigFailure, ErrorCode
from .llm.stages import LLMStages
from .models import RetryPolicy
from .observability import log_event
from .orchestrators.fetch import FetchOrchestrator
from .orchestrators.search import SearchOrchestrator
from .orchestrators.search_plan import SearchKey
from .paths import RuntimePaths
from .provider_config import ResolvedProvider
from .provider_options import prepare_options
from .providers.academic.defaults import (
    build_default_academic_registry,
    build_default_oa_resolver_registry,
)
from .providers.academic.registry import (
    AcademicProviderRegistration,
    AcademicProviderRegistry,
    OAResolverRegistration,
    OAResolverRegistry,
)
from .providers.agent.antigravity_cli import run_antigravity
from .providers.contracts import (
    AcademicSearchProvider,
    AgentTextRunner,
    KeywordSearchProvider,
    LLMClient,
    NativeAdapters,
    OAResolver,
    OAResolverMember,
    PreparedLLMClient,
    ReservableFetchProvider,
    ReservableLLMClient,
    WebAdapter,
)
from .providers.defaults import build_default_registry
from .providers.http import HttpExecutor
from .providers.llm.anthropic_messages import AnthropicMessagesClient
from .providers.llm.common import ProtocolLLMClient
from .providers.llm.gemini_interactions import GeminiInteractionsClient
from .providers.llm.openai_chat import OpenAIChatCompletionsClient
from .providers.llm.openai_responses import OpenAIResponsesClient
from .providers.pooled import (
    PooledAcademicProvider,
    PooledLLMClient,
    PooledOAResolver,
    PooledWebProvider,
)
from .providers.registry import ProviderRegistry, WebProviderRegistration
from .quota import QuotaRef
from .rate_limit import RateGate, make_rate_gate
from .result_writer import ResultWriter
from .scheduler.fetch import FetchScheduler
from .scheduler.llm import FetchLLMScheduler
from .url_store import URLStore

HttpClientFactory = Callable[..., httpx.AsyncClient]
_RESERVED_WEB_ADAPTER_KWARGS = frozenset({"name", "http_executor", "secret"})
_RESERVED_ACADEMIC_ADAPTER_KWARGS = frozenset({"name", "executor", "api_key", "contact_email"})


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


class _RuntimeResources:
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
                log_event(logging.getLogger(__name__), logging.ERROR, "runtime_client_close_failed")


ProviderConfig = (
    ResolvedWebProviderConfig
    | ResolvedAcademicProviderConfig
    | ResolvedOAResolverConfig
    | LLMProviderConfig
    | ResolvedProvider
)
Adapter = TypeVar("Adapter")


@dataclass(frozen=True, slots=True)
class QuotaState:
    rate: RateGate
    capacity: CapacityGate | None


@dataclass
class _HTTPViews:
    web: dict[str, PooledWebProvider] = field(default_factory=dict)
    fetch: dict[str, PooledWebProvider] = field(default_factory=dict)
    academic: dict[str, PooledAcademicProvider] = field(default_factory=dict)
    resolve: OAResolver | None = None
    llm: dict[str, ReservableLLMClient] = field(default_factory=dict)


@dataclass
class _HTTPAssembly:
    resources: _RuntimeResources
    factory: HttpClientFactory
    direct_ssl_context: ssl.SSLContext | None
    retry: RetryPolicy

    _quotas: dict[QuotaRef, QuotaState] = field(default_factory=dict, init=False, repr=False)

    def _quota(self, credential: ResolvedCredential) -> QuotaState:
        state = self._quotas.get(credential.quota_ref)
        if state is None:
            state = QuotaState(
                make_rate_gate(credential.rate_policy),
                make_capacity_gate(credential.max_concurrency, logger=logging.getLogger(__name__)),
            )
            self._quotas[credential.quota_ref] = state
        return state

    async def build_views(
        self, providers: tuple[ResolvedProvider, ...], *, request_body_bytes: int
    ) -> _HTTPViews:
        async with self.resources.close_on_error():
            views = _HTTPViews()
            for provider in providers:
                if not provider.active or provider.kind == "agent":
                    continue
                if provider.kind == "llm":
                    views.llm[provider.name] = await self.build_llm(provider, request_body_bytes)
                else:
                    factories = _NativeFactories.from_provider(provider)
                    pool, _ = await self.build_pool("native", provider, factories.create)
                    factories.bind(provider, pool, views)
            return views

    async def build_llm(
        self, provider: LLMProviderConfig | ResolvedProvider, request_body_bytes: int
    ) -> PooledLLMClient:
        create = _llm_adapter(provider, self.retry, request_body_bytes)
        pool, first = await self.build_pool("llm", provider, create)
        return PooledLLMClient(pool, first.prepare_request)

    async def build_pool(
        self,
        namespace: str,
        provider: ProviderConfig,
        create_adapter: Callable[[ResolvedCredential, HttpExecutor], Adapter],
    ) -> tuple[CredentialPool[Adapter], Adapter]:
        error_code = (
            ErrorCode.LLM_STAGE_FAILED if namespace == "llm" else ErrorCode.ALL_PROVIDERS_FAILED
        )
        members: list[CredentialMember[Adapter]] = []
        for credential in provider.credentials:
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


def _vendor_adapter(
    factory: Callable[..., object],
    label: str,
    options: Mapping[str, object],
    reserved: frozenset[str],
    **kwargs: object,
) -> object:
    conflicts = reserved.intersection(options)
    if conflicts:
        raise ConfigFailure(
            ErrorCode.CONFIG_ERROR,
            f"Reserved config key(s) for {label}: {', '.join(sorted(conflicts))}",
        )
    try:
        return factory(**kwargs, **options)
    except TypeError as exc:
        raise ConfigFailure(ErrorCode.CONFIG_ERROR, f"Invalid configuration for {label}") from exc


def _web_adapter(
    registration: WebProviderRegistration,
    credential: ResolvedCredential,
    executor: HttpExecutor,
) -> WebAdapter:
    kwargs: dict[str, object] = {"name": registration.name, "http_executor": executor}
    if credential.api_key is not None and (
        registration.requires_api_key or registration.supports_optional_api_key
    ):
        kwargs["secret"] = credential.api_key
    elif registration.requires_api_key:
        raise ConfigFailure(
            ErrorCode.CONFIG_ERROR, f"Invalid enabled web provider: {registration.name}"
        )
    return cast(
        WebAdapter,
        _vendor_adapter(
            registration.factory,
            f"web provider {registration.name}",
            credential.options_for(registration),
            _RESERVED_WEB_ADAPTER_KWARGS,
            **kwargs,
        ),
    )


def _llm_adapter(
    provider: LLMProviderConfig | ResolvedProvider, retry: RetryPolicy, request_body_bytes: int
) -> Callable[[ResolvedCredential, HttpExecutor], PreparedLLMClient]:
    factories: dict[tuple[str, str], type[ProtocolLLMClient]] = {
        ("anthropic", "messages"): AnthropicMessagesClient,
        ("gemini", "interactions"): GeminiInteractionsClient,
        ("openai", "chat_completions"): OpenAIChatCompletionsClient,
        ("openai", "responses"): OpenAIResponsesClient,
    }
    if provider.protocol is None or provider.api_endpoint is None:
        raise ConfigFailure(ErrorCode.CONFIG_ERROR, "Missing LLM protocol or endpoint")
    factory = factories.get((provider.protocol, provider.api_endpoint))
    if factory is None:
        raise ConfigFailure(ErrorCode.CONFIG_ERROR, "Unsupported LLM protocol and endpoint")

    def create(credential: ResolvedCredential, executor: HttpExecutor) -> PreparedLLMClient:
        api_url = credential.options.get("api_url")
        if not isinstance(api_url, str) or credential.api_key is None:
            raise ConfigFailure(
                ErrorCode.CONFIG_ERROR, f"Invalid configuration for LLM provider {provider.name}"
            )
        return factory(
            name=provider.name,
            api_url=api_url,
            secret=credential.api_key,
            executor=executor,
            request_body_bytes=request_body_bytes,
            retry_policy=retry,
        )

    return create


def _academic_adapter(
    registration: AcademicProviderRegistration | OAResolverRegistration,
    label: str,
    credential: ResolvedCredential,
    executor: HttpExecutor,
) -> object:
    kwargs: dict[str, object] = {"executor": executor}
    if credential.api_key is not None:
        kwargs["api_key"] = credential.api_key
    if credential.contact_email is not None:
        kwargs["contact_email"] = credential.contact_email
    return _vendor_adapter(
        registration.factory,
        label,
        credential.options_for(registration),
        _RESERVED_ACADEMIC_ADAPTER_KWARGS,
        **kwargs,
    )


@dataclass(frozen=True, slots=True)
class _NativeFactories:
    web: WebProviderRegistration | None = None
    academic: AcademicProviderRegistration | None = None
    resolve: OAResolverRegistration | None = None

    @classmethod
    def from_provider(cls, provider: ResolvedProvider) -> "_NativeFactories":
        web = academic = resolve = None
        for interface in provider.interfaces.values():
            capability = interface.capability
            registration = capability.registration if capability else None
            if isinstance(registration, WebProviderRegistration):
                web = registration
            elif isinstance(registration, AcademicProviderRegistration):
                academic = registration
            elif isinstance(registration, OAResolverRegistration):
                resolve = registration
            else:
                raise ConfigFailure(
                    ErrorCode.CONFIG_ERROR, f"Missing registration for {provider.name}"
                )
        return cls(web, academic, resolve)

    def create(self, credential: ResolvedCredential, executor: HttpExecutor) -> NativeAdapters:
        web = _web_adapter(self.web, credential, executor) if self.web else None
        academic = None
        if self.academic:
            academic = cast(
                AcademicSearchProvider,
                _academic_adapter(
                    self.academic, f"academic provider {self.academic.name}", credential, executor
                ),
            )
        resolver = None
        if self.resolve:
            resolver = cast(
                OAResolverMember,
                _academic_adapter(
                    self.resolve, f"OA resolver {self.resolve.name}", credential, executor
                ),
            )
        return NativeAdapters(web, academic, resolver)

    def bind(
        self, provider: ResolvedProvider, pool: CredentialPool[NativeAdapters], views: _HTTPViews
    ) -> None:
        interfaces = provider.interfaces
        if self.web:
            operations = {"search": interfaces.get("web"), "fetch": interfaces.get("fetch")}
            facade = PooledWebProvider(
                pool,
                policies={
                    op: item.policy for op, item in operations.items() if item and item.policy
                },
                extra_body={op: item.extra_body for op, item in operations.items() if item},
                bind_search=self.web.bind_search,
                supports_url=self.web.supports_url,
                transport_kinds=provider.transport_kinds,
            )
            if "web" in interfaces:
                views.web[provider.name] = facade
            if "fetch" in interfaces:
                views.fetch[provider.name] = facade
        if self.academic:
            search = interfaces["academic"]
            views.academic[provider.name] = PooledAcademicProvider(
                pool,
                policies={"search": search.policy} if search.policy else {},
                extra_body={"search": search.extra_body},
                bind_search=self.academic.bind_search,
            )
        if self.resolve:
            resolver = interfaces["resolve"]
            options = (
                prepare_options(resolver.policy, resolver.extra_body, {})
                if resolver.policy
                else None
            )
            views.resolve = CachedOAResolver(PooledOAResolver(pool, effective_options=options))


@dataclass(frozen=True, slots=True, repr=False)
class OptionPrivacy:
    """Which enabled operations can use private configuration, without their values."""

    search: frozenset[SearchKey] = frozenset()
    fetch: bool = False

    @classmethod
    def from_config(cls, config: ResolvedConfig) -> "OptionPrivacy":
        private = {
            SearchKey("web", item.name)
            for item in config.web.providers
            if item.enable_search and item.extra_body.get("search")
        }
        resolve = config.oa_resolver and config.oa_resolver.extra_body.get("resolve")
        private.update(
            SearchKey("academic", item.name)
            for item in config.academic.providers
            if item.enabled and (resolve or item.extra_body.get("search"))
        )
        private.update(SearchKey("llm", item.provider) for item in config.llm.search_invocations)
        private.update(
            SearchKey("agent", item.provider) for item in config.agent.search_invocations
        )
        return cls(
            search=frozenset(private),
            fetch=any(p.enable_fetch and p.extra_body.get("fetch") for p in config.web.providers),
        )


class Runtime:
    """Owns one in-memory gateway runtime and its transport clients."""

    def __init__(
        self,
        *,
        quotas: ProviderQuotaManager,
        web_search_providers: tuple[KeywordSearchProvider, ...],
        web_fetch_providers: tuple[ReservableFetchProvider, ...],
        academic_search_providers: tuple[AcademicSearchProvider, ...],
        oa_resolver: OAResolver | None,
        llm_clients: Mapping[str, LLMClient],
        store: URLStore,
        search_orchestrator: SearchOrchestrator,
        fetch_orchestrator: FetchOrchestrator,
        resources: _RuntimeResources,
        option_privacy: OptionPrivacy,
    ) -> None:
        self.option_privacy = option_privacy
        self.quotas = quotas
        self.web_search_providers = web_search_providers
        self.web_fetch_providers = web_fetch_providers
        self.academic_search_providers = academic_search_providers
        self.oa_resolver = oa_resolver
        self.llm_clients = dict(llm_clients)
        self.store = store
        self.search_orchestrator = search_orchestrator
        self.fetch_orchestrator = fetch_orchestrator
        self._resources = resources

    @classmethod
    async def build(
        cls,
        config: ResolvedConfig,
        paths: RuntimePaths,
        *,
        registry: ProviderRegistry | None = None,
        academic_registry: AcademicProviderRegistry | None = None,
        oa_resolver_registry: OAResolverRegistry | None = None,
        http_client_factory: HttpClientFactory = httpx.AsyncClient,
    ) -> "Runtime":
        provider_registry = registry or build_default_registry()
        academic_provider_registry = academic_registry or build_default_academic_registry()
        resolver_registry = oa_resolver_registry or build_default_oa_resolver_registry()
        enabled_web = tuple(
            item for item in config.web.providers if item.enable_search or item.enable_fetch
        )
        enabled_academic = tuple(item for item in config.academic.providers if item.enabled)
        needs_direct = (
            any(not item.use_proxy for item in enabled_web)
            or any(not item.use_proxy for item in enabled_academic)
            or (config.oa_resolver is not None and not config.oa_resolver.use_proxy)
            or any(not item.use_proxy for item in config.llm.providers)
        )
        direct_ssl_context = _prepare_direct_ssl_context() if needs_direct else None
        quotas = ProviderQuotaManager(
            agent_limits={item.name: item.max_concurrency for item in config.agent.providers},
        )
        resources = _RuntimeResources()
        assembly = _HTTPAssembly(resources, http_client_factory, direct_ssl_context, config.retry)
        async with resources.close_on_error():
            agent_runners = cls._build_agent_runners(config, quotas)
            web_search, web_fetch = await cls._build_web_providers(
                enabled_web, provider_registry, config.web.fetch_order, assembly
            )
            academic_search = await cls._build_academic_providers(
                enabled_academic, academic_provider_registry, assembly
            )
            oa_resolver = await cls._build_oa_resolver(
                config.oa_resolver, resolver_registry, assembly
            )
            llm_clients = await cls._build_llm_clients(config, assembly)
            stages = LLMStages(
                llm_clients,
                fetch_scheduler=FetchLLMScheduler(
                    llm_clients,
                    public_pool=config.llm.public_pool,
                    stage_pools={
                        "judge": config.llm.judge,
                        "safety": config.llm.safety,
                        "content_clean": config.llm.content_clean,
                        "focus_summary": config.llm.focus_summary,
                    },
                    request_timeout_seconds=config.retry.request_timeout_seconds,
                ),
                agent_runners=agent_runners,
            )
            store = URLStore()
            result_writer = ResultWriter(paths.results_dir)
            paper_aggregator = PaperAggregator(provider.name for provider in academic_search)
            search_orchestrator = SearchOrchestrator(
                keyword_providers=web_search,
                academic_providers=academic_search,
                llm_invocations=config.llm.search_invocations,
                llm_protocols={
                    item.name: (item.protocol, item.api_endpoint) for item in config.llm.providers
                },
                agent_invocations=config.agent.search_invocations,
                stages=stages,
                store=store,
                result_writer=result_writer,
                paper_aggregator=paper_aggregator,
                paper_resolver=oa_resolver,
            )
            fetch_orchestrator = FetchOrchestrator(
                store=store,
                scheduler=FetchScheduler(
                    web_fetch,
                    stages,
                    request_timeout_seconds=config.retry.request_timeout_seconds,
                ),
                stages=stages,
            )
            runtime = cls(
                quotas=quotas,
                web_search_providers=web_search,
                web_fetch_providers=web_fetch,
                academic_search_providers=academic_search,
                oa_resolver=oa_resolver,
                llm_clients=llm_clients,
                store=store,
                search_orchestrator=search_orchestrator,
                fetch_orchestrator=fetch_orchestrator,
                resources=resources,
                option_privacy=OptionPrivacy.from_config(config),
            )
            log_event(
                logging.getLogger(__name__),
                logging.DEBUG,
                "runtime_built",
                web_use_proxy=",".join(
                    f"{item.name}:{str(item.use_proxy).lower()}" for item in enabled_web
                )
                or "-",
                academic_use_proxy=",".join(
                    f"{item.name}:{str(item.use_proxy).lower()}" for item in enabled_academic
                )
                or "-",
                oa_use_proxy=(
                    f"{config.oa_resolver.name}:{str(config.oa_resolver.use_proxy).lower()}"
                    if config.oa_resolver is not None
                    else "-"
                ),
                llm_use_proxy=",".join(
                    f"{item.name}:{str(item.use_proxy).lower()}" for item in config.llm.providers
                )
                or "-",
                web_providers=",".join(item.name for item in enabled_web) or "-",
                web_provider_count=len(enabled_web),
                llm_providers=",".join(item.name for item in config.llm.providers) or "-",
                llm_provider_count=len(config.llm.providers),
                academic_providers=",".join(item.name for item in enabled_academic) or "-",
                academic_provider_count=len(enabled_academic),
                oa_resolver=config.oa_resolver.name if config.oa_resolver is not None else "-",
            )
            return runtime

    @staticmethod
    async def _build_web_providers(
        providers: tuple[ResolvedWebProviderConfig, ...],
        registry: ProviderRegistry,
        fetch_order: tuple[str, ...],
        assembly: _HTTPAssembly,
    ) -> tuple[tuple[KeywordSearchProvider, ...], tuple[ReservableFetchProvider, ...]]:
        search: list[KeywordSearchProvider] = []
        fetch: dict[str, ReservableFetchProvider] = {}
        for provider in providers:
            registration = registry.get(provider.name)
            if registration is None:
                raise ConfigFailure(
                    ErrorCode.CONFIG_ERROR, f"Invalid enabled web provider: {provider.name}"
                )

            pool, _ = await assembly.build_pool(
                "web", provider, _NativeFactories(web=registration).create
            )
            facade = PooledWebProvider(
                pool,
                policies=bind_endpoint_queries(registration, provider.credentials),
                bind_search=registration.bind_search,
                extra_body=provider.extra_body,
                transport_kinds=provider.transport_kinds,
                supports_url=registration.supports_url,
            )
            if provider.enable_search and registration.capabilities.search:
                search.append(facade)
            if provider.enable_fetch and registration.capabilities.fetch:
                fetch[provider.name] = facade
        ordered = dict.fromkeys((*fetch_order, *fetch))
        return tuple(search), tuple(fetch[name] for name in ordered if name in fetch)

    @staticmethod
    async def _build_academic_providers(
        providers: tuple[ResolvedAcademicProviderConfig, ...],
        registry: AcademicProviderRegistry,
        assembly: _HTTPAssembly,
    ) -> tuple[AcademicSearchProvider, ...]:
        search: list[AcademicSearchProvider] = []
        for provider in providers:
            registration = registry.get(provider.name)
            if registration is None:
                raise ConfigFailure(
                    ErrorCode.CONFIG_ERROR, f"Invalid enabled academic provider: {provider.name}"
                )
            pool, _ = await assembly.build_pool(
                "academic", provider, _NativeFactories(academic=registration).create
            )
            search.append(
                PooledAcademicProvider(
                    pool,
                    policies=bind_endpoint_queries(registration, provider.credentials),
                    bind_search=registration.bind_search,
                    extra_body=provider.extra_body,
                )
            )
        return tuple(search)

    @staticmethod
    async def _build_oa_resolver(
        provider: ResolvedOAResolverConfig | None,
        registry: OAResolverRegistry,
        assembly: _HTTPAssembly,
    ) -> OAResolver | None:
        if provider is None:
            return None
        registration = registry.get(provider.name)
        if registration is None:
            raise ConfigFailure(
                ErrorCode.CONFIG_ERROR, f"Invalid enabled OA resolver: {provider.name}"
            )
        pool, _ = await assembly.build_pool(
            "oa", provider, _NativeFactories(resolve=registration).create
        )
        policy = bind_endpoint_queries(registration, provider.credentials).get("resolve")
        options = (
            prepare_options(policy, provider.extra_body.get("resolve", {}), {})
            if policy is not None
            else None
        )
        return CachedOAResolver(PooledOAResolver(pool, effective_options=options))

    @staticmethod
    def _build_agent_runners(
        config: ResolvedConfig,
        quotas: ProviderQuotaManager,
    ) -> dict[str, AgentTextRunner]:
        runners: dict[str, AgentTextRunner] = {}
        for provider in config.agent.providers:
            if provider.harness != "antigravity":
                raise ConfigFailure(ErrorCode.CONFIG_ERROR, "Unsupported Agent harness")
            command = provider.command
            if "/" in command:
                command = os.path.abspath(command)
            rate = make_rate_gate(provider.rate_policy)
            runners[provider.name] = partial(
                run_antigravity,
                provider_name=provider.name,
                command=command,
                timeout_seconds=provider.timeout_seconds,
                pass_env=provider.pass_env,
                quota=quotas.get_agent(provider.name),
                acquire_rate_permit=(
                    partial(rate.permit, timeout_seconds=config.retry.request_timeout_seconds)
                    if rate is not None
                    else None
                ),
                prompt_max_bytes=config.input_limits.agent_prompt_bytes,
            )
        return runners

    @staticmethod
    async def _build_llm_clients(
        config: ResolvedConfig, assembly: _HTTPAssembly
    ) -> dict[str, ReservableLLMClient]:
        clients: dict[str, ReservableLLMClient] = {}
        for provider in config.llm.providers:
            clients[provider.name] = await assembly.build_llm(
                provider, config.input_limits.llm_request_body_bytes
            )
        return clients

    async def aclose(self) -> None:
        await self._resources.aclose()

    def __repr__(self) -> str:
        resolver_name = self.oa_resolver.name if self.oa_resolver is not None else "-"
        return (
            "Runtime("
            f"web_search={len(self.web_search_providers)}, "
            f"web_fetch={len(self.web_fetch_providers)}, "
            f"academic_search={len(self.academic_search_providers)}, "
            f"oa_resolver={resolver_name}, "
            f"llm_clients={len(self.llm_clients)}"
            ")"
        )
