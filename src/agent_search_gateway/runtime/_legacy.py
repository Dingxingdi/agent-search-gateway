"""Resolved runtime assembly for the foreground daemon."""

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Literal, TypeVar, cast

import httpx

from ..academic.aggregator import PaperAggregator
from ..academic.cached_resolver import CachedOAResolver
from ..concurrency import ProviderQuotaManager
from ..config import ResolvedConfig, ResolvedCredential, ResolvedLLMInvocationPool
from ..contracts.execution import (
    AcademicSearchProvider,
    AgentInvocation,
    KeywordSearchProvider,
    LLMClient,
    LLMInvocation,
    NativeAdapters,
    OAResolver,
    OAResolverMember,
    PreparedLLMClient,
    ReservableFetchProvider,
    ReservableLLMClient,
    WebAdapter,
)
from ..contracts.instances import PUBLIC_INTERFACES
from ..contracts.options import prepare_options
from ..credentials.pool import CredentialPool
from ..credentials.retry import RetryPolicy
from ..errors import ConfigFailure, ErrorCode
from ..llm.stages import LLMStages
from ..models import ProviderInventory
from ..observability import log_event
from ..orchestrators.fetch import FetchOrchestrator
from ..orchestrators.search import SearchOrchestrator
from ..orchestrators.search_plan import SearchKey
from ..provider_config import ResolvedProvider
from ..providers.academic.registry import (
    AcademicProviderRegistration,
    AcademicProviderRegistry,
    OAResolverRegistration,
    OAResolverRegistry,
)
from ..providers.agent.runner import AntigravityRunner
from ..providers.generated_fetch import AgentFetchProvider, LLMFetchProvider
from ..providers.http import HttpExecutor
from ..providers.llm.anthropic_messages import AnthropicMessagesClient
from ..providers.llm.common import ProtocolLLMClient
from ..providers.llm.gemini_interactions import GeminiInteractionsClient
from ..providers.llm.openai_chat import OpenAIChatCompletionsClient
from ..providers.llm.openai_responses import OpenAIResponsesClient
from ..providers.native.pooled import PooledAcademicProvider, PooledOAResolver, PooledWebProvider
from ..providers.pooled import PooledLLMClient
from ..providers.registry import ProviderRegistry, WebProviderRegistration
from ..scheduler.fetch import FetchScheduler
from ..scheduler.llm import FetchLLMScheduler
from ..storage.paths import RuntimePaths
from ..storage.result_writer import ResultWriter
from ..storage.url_store import URLStore
from .resources import (
    HttpClientFactory,
    HTTPPoolBuilder,
    RuntimeResources,
    _prepare_direct_ssl_context,
)

_RESERVED_WEB_ADAPTER_KWARGS = frozenset({"name", "http_executor", "secret"})
_RESERVED_ACADEMIC_ADAPTER_KWARGS = frozenset({"name", "executor", "api_key", "contact_email"})


@dataclass
class _HTTPViews:
    web: dict[str, PooledWebProvider] = field(default_factory=dict)
    fetch: dict[str, PooledWebProvider] = field(default_factory=dict)
    academic: dict[str, PooledAcademicProvider] = field(default_factory=dict)
    resolve: OAResolver | None = None
    llm: dict[str, ReservableLLMClient] = field(default_factory=dict)


@dataclass
class _HTTPAssembly(HTTPPoolBuilder):
    registry: ProviderRegistry | None = None
    academic_registry: AcademicProviderRegistry | None = None
    oa_resolver_registry: OAResolverRegistry | None = None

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
                    factories = _NativeFactories.from_provider(provider, self)
                    pool, _ = await self.build_pool("native", provider, factories.create)
                    factories.bind(provider, pool, views)
            return views

    async def build_llm(
        self, provider: ResolvedProvider, request_body_bytes: int
    ) -> PooledLLMClient:
        create = _llm_adapter(provider, self.retry, request_body_bytes)
        pool, first = await self.build_pool("llm", provider, create)
        return PooledLLMClient(pool, first.prepare_request)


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
    provider: ResolvedProvider, retry: RetryPolicy, request_body_bytes: int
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
    def from_provider(
        cls, provider: ResolvedProvider, assembly: _HTTPAssembly
    ) -> "_NativeFactories":
        web = academic = resolve = None
        for interface in provider.interfaces.values():
            capability = interface.capability
            registration = capability.registration if capability else None
            if isinstance(registration, WebProviderRegistration) and assembly.registry is not None:
                registration = assembly.registry.get(provider.name)
            elif (
                isinstance(registration, AcademicProviderRegistration)
                and assembly.academic_registry is not None
            ):
                registration = assembly.academic_registry.get(provider.name)
            elif (
                isinstance(registration, OAResolverRegistration)
                and assembly.oa_resolver_registry is not None
            ):
                registration = assembly.oa_resolver_registry.get(provider.name)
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
        resolve = any(
            p.interfaces["resolve"].extra_body
            for p in config.providers
            if "resolve" in p.interfaces
        )
        private = set[SearchKey]()
        fetch = any(item.private or item.extra_body for _, item in config.fetch_llm.entries())
        for provider in config.providers:
            for key, interface in provider.interfaces.items():
                if key == "resolve":
                    continue
                if interface.invocation or interface.extra_body or (key == "academic" and resolve):
                    if key == "fetch":
                        fetch = True
                    else:
                        private.add(SearchKey(provider.name, key))
        return cls(search=frozenset(private), fetch=fetch)


def _stage_pool(pool: ResolvedLLMInvocationPool) -> ResolvedLLMInvocationPool:
    """Bind stage defaults without changing the resolved configuration."""
    return replace(
        pool,
        invocations=tuple(
            replace(item, options_supplied=True) if item.extra_body else item
            for item in pool.invocations
        ),
    )


def _ordered_fetch(
    config: ResolvedConfig,
    views: _HTTPViews,
    runners: Mapping[str, AntigravityRunner],
    protocols: Mapping[str, tuple[str, str]],
) -> tuple[ReservableFetchProvider, ...]:
    candidates: dict[str, ReservableFetchProvider] = dict(views.fetch)
    for provider in config.providers:
        interface = provider.interfaces.get("fetch")
        if interface is None:
            continue
        name = provider.name
        invocation = interface.invocation
        if isinstance(invocation, LLMInvocation):
            protocol, endpoint = protocols[name]
            candidates[name] = LLMFetchProvider(
                views.llm[name], invocation, protocol=protocol, api_endpoint=endpoint
            )
        elif isinstance(invocation, AgentInvocation):
            candidates[name] = AgentFetchProvider(runners[name], invocation)
    return tuple(candidates[name] for name in config.fetch_order)


Invocation = TypeVar("Invocation", LLMInvocation, AgentInvocation)


def _search_invocations(
    providers: tuple[ResolvedProvider, ...],
    key: Literal["web", "academic"],
    kind: type[Invocation],
) -> tuple[Invocation, ...]:
    return tuple(
        interface.invocation
        for provider in providers
        if (interface := provider.interfaces.get(key)) and isinstance(interface.invocation, kind)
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
        resources: RuntimeResources,
        option_privacy: OptionPrivacy,
        public_providers: ProviderInventory,
    ) -> None:
        self._public_providers = public_providers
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

    @property
    def public_providers(self) -> ProviderInventory:
        return self._public_providers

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
        active = tuple(p for p in config.providers if p.active)
        needs_direct = any(p.credentials and not p.use_proxy for p in active)
        direct_ssl_context = _prepare_direct_ssl_context() if needs_direct else None
        quotas = ProviderQuotaManager(
            agent_limits={p.name: p.agent.max_concurrency for p in active if p.agent is not None},
        )
        resources = RuntimeResources()
        assembly = _HTTPAssembly(
            resources,
            http_client_factory,
            direct_ssl_context,
            config.retry,
            registry,
            academic_registry,
            oa_resolver_registry,
        )
        async with resources.close_on_error():
            agent_runners = cls._build_agent_runners(config, quotas)
            views = await assembly.build_views(
                active, request_body_bytes=config.input_limits.llm_request_body_bytes
            )
            protocols = {
                p.name: (p.protocol, p.api_endpoint)
                for p in active
                if p.protocol is not None and p.api_endpoint is not None
            }
            web_search = tuple(views.web.values())
            web_fetch = _ordered_fetch(config, views, agent_runners, protocols)
            academic_search = tuple(views.academic.values())
            oa_resolver = views.resolve
            llm_clients = views.llm
            stages = LLMStages(
                llm_clients,
                fetch_scheduler=FetchLLMScheduler(
                    llm_clients,
                    public_pool=_stage_pool(config.fetch_llm.public_pool),
                    stage_pools={
                        "judge": _stage_pool(config.fetch_llm.judge),
                        "safety": _stage_pool(config.fetch_llm.safety),
                        "content_clean": _stage_pool(config.fetch_llm.content_clean),
                        "focus_summary": _stage_pool(config.fetch_llm.focus_summary),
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
                llm_invocations=_search_invocations(active, "web", LLMInvocation),
                academic_llm_invocations=_search_invocations(active, "academic", LLMInvocation),
                agent_invocations=_search_invocations(active, "web", AgentInvocation),
                academic_agent_invocations=_search_invocations(active, "academic", AgentInvocation),
                provider_order=tuple(p.name for p in active),
                llm_protocols=protocols,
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
            public_providers = []
            for provider in config.providers:
                labels = tuple(key for key in PUBLIC_INTERFACES if key in provider.interfaces)
                if labels:
                    public_providers.append((provider.name, labels))
            runtime = cls(
                public_providers=tuple(public_providers),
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
            enabled_web = tuple(p for p in active if p.name in views.web or p.name in views.fetch)
            enabled_academic = tuple(p for p in active if p.name in views.academic)
            resolver = next((p for p in active if "resolve" in p.interfaces), None)
            log_event(
                logging.getLogger(__package__),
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
                    f"{resolver.name}:{str(resolver.use_proxy).lower()}"
                    if resolver is not None
                    else "-"
                ),
                llm_use_proxy=",".join(
                    f"{item.name}:{str(item.use_proxy).lower()}"
                    for item in active
                    if item.name in views.llm
                )
                or "-",
                web_providers=",".join(item.name for item in enabled_web) or "-",
                web_provider_count=len(enabled_web),
                llm_providers=",".join(views.llm) or "-",
                llm_provider_count=len(views.llm),
                academic_providers=",".join(item.name for item in enabled_academic) or "-",
                academic_provider_count=len(enabled_academic),
                oa_resolver=resolver.name if resolver is not None else "-",
            )
            return runtime

    @staticmethod
    def _build_agent_runners(
        config: ResolvedConfig,
        quotas: ProviderQuotaManager,
    ) -> dict[str, AntigravityRunner]:
        runners: dict[str, AntigravityRunner] = {}
        for item in config.providers:
            provider = item.agent
            if not item.active or provider is None:
                continue
            if provider.harness != "antigravity":
                raise ConfigFailure(ErrorCode.CONFIG_ERROR, "Unsupported Agent harness")
            runners[provider.name] = AntigravityRunner(
                provider,
                quotas.get_agent(provider.name),
                request_timeout_seconds=config.retry.request_timeout_seconds,
                prompt_max_bytes=config.input_limits.agent_prompt_bytes,
            )
        return runners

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
