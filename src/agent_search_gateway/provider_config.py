"""Ordered provider declarations shared by search and fetch."""

import math
import re
from collections.abc import Iterator, Mapping
from copy import deepcopy
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Literal, cast

from .errors import ConfigFailure, ErrorCode
from .models import AgentInvocation, LLMInvocation
from .provider_options import (
    NativeOptions,
    OperationPolicy,
    OptionError,
    resolve_options,
    validate_native,
)
from .providers.academic.registry import AcademicProviderRegistry, OAResolverRegistry
from .providers.agent.options import is_safe_agent_command, is_safe_agent_model
from .providers.catalog import (
    ANTIGRAVITY,
    ProviderCapability,
    ProviderCatalog,
    ProviderInterface,
    build_provider_catalog,
    validate_custom_llm,
)
from .providers.llm.options import LLM_PROTOCOL_PAIRS, search_llm_option_error
from .providers.registry import WEB_ENDPOINT_KEYS, ProviderRegistry

ProviderKind = Literal["native", "llm", "agent"]
CredentialStrategy = Literal["round_robin", "fill_first"]
FetchLLMStage = Literal["judge", "safety", "content_clean", "focus_summary"]


@dataclass(frozen=True, slots=True)
class ResolvedRateWindow:
    requests: int
    period_seconds: float


@dataclass(frozen=True, slots=True)
class ResolvedRatePolicy:
    windows: tuple[ResolvedRateWindow, ...] = ()
    min_interval_seconds: float | None = None


@dataclass(frozen=True, slots=True)
class AgentProviderConfig:
    name: str
    harness: str
    command: str
    max_concurrency: int | None
    timeout_seconds: float
    pass_env: tuple[str, ...]
    rate_policy: ResolvedRatePolicy = ResolvedRatePolicy()


@dataclass(frozen=True, slots=True)
class ResolvedLLMInvocationPool:
    invocations: tuple[LLMInvocation, ...] = ()
    provider_strategy: Literal["round_robin", "fill_first"] = "round_robin"


@dataclass(frozen=True, slots=True)
class ResolvedFetchLLM:
    public_pool: ResolvedLLMInvocationPool
    judge: ResolvedLLMInvocationPool
    safety: ResolvedLLMInvocationPool
    content_clean: ResolvedLLMInvocationPool
    focus_summary: ResolvedLLMInvocationPool

    def entries(self) -> Iterator[tuple[str, LLMInvocation]]:
        for label, pool in (
            ("fetch_llm", self.public_pool),
            ("fetch_llm.judge", self.judge),
            ("fetch_llm.safety", self.safety),
            ("fetch_llm.content_clean", self.content_clean),
            ("fetch_llm.focus_summary", self.focus_summary),
        ):
            for index, item in enumerate(pool.invocations):
                yield f"{label}.providers[{index}]", item


@dataclass(frozen=True, slots=True)
class ResolvedInterface:
    capability: ProviderCapability | None
    _defaults: NativeOptions = field(default_factory=dict, repr=False)
    invocation: LLMInvocation | AgentInvocation | None = None

    @property
    def extra_body(self) -> NativeOptions:
        """Give each consumer its own native JSON containers."""
        return deepcopy(self._defaults)


@dataclass(frozen=True, slots=True)
class ResolvedProvider:
    name: str
    kind: ProviderKind
    interfaces: Mapping[ProviderInterface, ResolvedInterface]
    use_proxy: bool
    credential_strategy: CredentialStrategy
    active: bool
    protocol: str | None = None
    api_endpoint: str | None = None
    agent: AgentProviderConfig | None = None


@dataclass(frozen=True, slots=True)
class ProviderSet:
    providers: tuple[ResolvedProvider, ...]
    fetch_order: tuple[str, ...]
    fetch_llm: ResolvedFetchLLM


def _config_error(message: str) -> ConfigFailure:
    return ConfigFailure(ErrorCode.CONFIG_ERROR, message)


def _require_mapping(value: object, label: str) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise _config_error(f"{label} must be a table")
    return value


def _enabled(table: Mapping[str, object], label: str) -> bool:
    value = table.get("enabled", False)
    if not isinstance(value, bool):
        raise _config_error(f"{label}.enabled must be a boolean")
    return value


def _resolve_use_proxy(table: Mapping[str, object], label: str) -> bool:
    value = table.get("use_proxy", True)
    if type(value) is not bool:
        raise _config_error(f"{label}.use_proxy must be a boolean")
    return value


def _resolve_credential_strategy(table: Mapping[str, object], label: str) -> CredentialStrategy:
    value = table.get("credential_strategy", "round_robin")
    if isinstance(value, str) and value in ("round_robin", "fill_first"):
        return cast(CredentialStrategy, value)
    raise _config_error(f"{label}.credential_strategy must be round_robin or fill_first")


_INTERFACES: tuple[ProviderInterface, ...] = ("web", "academic", "fetch", "resolve")


def _config_policy(policy: OperationPolicy) -> OperationPolicy:
    """Validate supplied fields even on disabled operations. Check required keys at activation."""
    return replace(policy, required_defaults=()) if policy.required_defaults else policy


def _check_keys(table: Mapping[str, object], allowed: set[str], label: str) -> None:
    for key in table:
        if key not in allowed:
            raise _config_error(f"{label}.{key} is not supported")


def _reject_removed_default_limit(table: Mapping[str, object], label: str) -> None:
    if "default_max_concurrency" in table:
        raise _config_error(
            f"{label}.default_max_concurrency was removed; configure explicit max_concurrency"
        )


def _required_string(table: Mapping[str, object], key: str, label: str) -> str:
    value = table.get(key)
    if not isinstance(value, str) or not value.strip():
        raise _config_error(f"{label}.{key} must be a non-empty string")
    return value


def _positive_int(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise _config_error(f"{label} must be a positive integer")
    return value


def _positive_float(value: object, label: str) -> float:
    if isinstance(value, int | float) and not isinstance(value, bool) and value > 0:
        try:
            if math.isfinite(value):
                return float(value)
        except OverflowError:
            pass
    raise _config_error(f"{label} must be a positive number")


def _resolve_credential_limits(
    table: Mapping[str, object], label: str
) -> tuple[int | None, ResolvedRatePolicy]:
    capacity = (
        _positive_int(table["max_concurrency"], f"{label}.max_concurrency")
        if "max_concurrency" in table
        else None
    )
    return capacity, _resolve_rate_policy(table, label)


def _resolve_rate_policy(table: Mapping[str, object], label: str) -> ResolvedRatePolicy:
    raw_windows = table.get("rate_limits", [])
    if not isinstance(raw_windows, list):
        raise _config_error(f"{label}.rate_limits must be an array of tables")
    windows: list[ResolvedRateWindow] = []
    for index, raw_window in enumerate(raw_windows):
        window_label = f"{label}.rate_limits[{index}]"
        window = _require_mapping(raw_window, window_label)
        if set(window) - {"requests", "period_seconds"}:
            raise _config_error(f"{window_label} only accepts requests and period_seconds")
        for key in ("requests", "period_seconds"):
            if key not in window:
                raise _config_error(f"{window_label}.{key} is required")
        windows.append(
            ResolvedRateWindow(
                _positive_int(window["requests"], f"{window_label}.requests"),
                _positive_float(window["period_seconds"], f"{window_label}.period_seconds"),
            )
        )
    interval = (
        _positive_float(table["min_interval_seconds"], f"{label}.min_interval_seconds")
        if "min_interval_seconds" in table
        else None
    )
    return ResolvedRatePolicy(tuple(windows), interval)


def _agent_model(entry: Mapping[str, object], path: str) -> str | None:
    if "model" not in entry:
        return None
    model = _required_string(entry, "model", path)
    if not is_safe_agent_model(model):
        raise _config_error(f"{path}.model must be a safe model argument")
    return model


def _agent_provider(name: str, table: Mapping[str, object], label: str) -> AgentProviderConfig:
    command = _required_string(table, "command", label) if "command" in table else "agy"
    if not is_safe_agent_command(command):
        raise _config_error(f"{label}.command must be one executable name or path without flags")
    timeout_value = table.get("timeout_seconds", 300)
    timeout = _positive_float(timeout_value, f"{label}.timeout_seconds")
    pass_env = table.get("pass_env", [])
    if not isinstance(pass_env, list) or not all(
        isinstance(item, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", item) for item in pass_env
    ):
        raise _config_error(f"{label}.pass_env must be an array of environment variable names")
    capacity, rate_policy = _resolve_credential_limits(table, label)
    return AgentProviderConfig(
        name=name,
        harness=ANTIGRAVITY,
        command=command,
        max_concurrency=capacity,
        rate_policy=rate_policy,
        timeout_seconds=timeout,
        pass_env=tuple(pass_env),
    )


def _llm_protocol_pair(table: Mapping[str, object], label: str) -> tuple[str, str]:
    protocol = _required_string(table, "protocol", label)
    endpoint = _required_string(table, "api_endpoint", label)
    if (protocol, endpoint) not in LLM_PROTOCOL_PAIRS:
        raise _config_error(
            f"{label}.protocol / {label}.api_endpoint: unsupported LLM provider protocol/endpoint"
        )
    return protocol, endpoint


def _llm_invocation(provider: str, entry: Mapping[str, object], path: str) -> LLMInvocation:
    model = _required_string(entry, "model", path)
    extra_body = _require_mapping(entry.get("extra_body", {}), f"{path}.extra_body")
    return LLMInvocation(provider, model, deepcopy(dict(extra_body)))


def _llm_invocations(table: Mapping[str, object], label: str) -> tuple[LLMInvocation, ...]:
    _reject_removed_default_limit(table, label)
    entries = table.get("providers", [])
    if not isinstance(entries, list):
        raise _config_error(f"{label}.providers must be an array of tables")

    invocations: list[LLMInvocation] = []
    for index, raw in enumerate(entries):
        path = f"{label}.providers[{index}]"
        entry = _require_mapping(raw, path)
        _reject_removed_default_limit(entry, path)
        provider = _required_string(entry, "provider", path)
        invocations.append(_llm_invocation(provider, entry, path))
    return tuple(invocations)


def _fetch_table(raw: object, label: str) -> Mapping[str, object]:
    table = _require_mapping(raw, label)
    for key in ("provider", "model", "extra_body"):
        if key in table:
            raise _config_error(
                f"{label}.{key} was removed; configure {label}.providers instead. "
                "See README.md#fetch-llm-configuration-migration"
            )
    return table


def _fetch_pool(table: Mapping[str, object], label: str) -> ResolvedLLMInvocationPool:
    strategy = table.get("provider_strategy", "round_robin")
    if not isinstance(strategy, str) or strategy not in ("round_robin", "fill_first"):
        raise _config_error(f"{label}.provider_strategy must be round_robin or fill_first")
    invocations = _llm_invocations(table, label)
    seen: set[tuple[str, str]] = set()
    for index, item in enumerate(invocations):
        identity = (item.provider, item.model)
        if identity in seen:
            raise _config_error(f"{label}.providers[{index}] duplicates a provider/model pair")
        seen.add(identity)
    return ResolvedLLMInvocationPool(
        invocations, cast(Literal["round_robin", "fill_first"], strategy)
    )


def _fetch_pools(data: Mapping[str, object]) -> ResolvedFetchLLM:
    fetch_table = _fetch_table(data.get("fetch_llm", {}), "fetch_llm")
    stage_tables = {
        name: _fetch_table(fetch_table.get(name, {}), f"fetch_llm.{name}")
        for name in ("judge", "safety", "content_clean", "focus_summary")
    }
    public_pool = _fetch_pool(fetch_table, "fetch_llm")
    stages = {}
    for name, stage in stage_tables.items():
        path = f"fetch_llm.{name}"
        pool = _fetch_pool(stage, path)
        if not pool.invocations and not public_pool.invocations:
            raise _config_error(
                f"{path} requires entries in {path}.providers or fetch_llm.providers"
            )
        stages[name] = pool
    return ResolvedFetchLLM(public_pool, **stages)


def _native_defaults(fields: object, policy: OperationPolicy, path: str) -> NativeOptions:
    try:
        defaults = validate_native(fields)
        resolve_options(_config_policy(policy), defaults, {})
    except OptionError:
        raise _config_error(f"Invalid provider options at {path}") from None
    return defaults


def _require_defaults(policy: OperationPolicy | None, defaults: NativeOptions, path: str) -> None:
    if policy is not None:
        missing = policy.missing_default(defaults)
        if missing is not None:
            raise _config_error(f"{path}.{missing} is required")


def _native_interface(
    entry: Mapping[str, object],
    path: str,
    capability: ProviderCapability | None,
    enabled: bool,
) -> ResolvedInterface | None:
    _check_keys(entry, {"enabled", "extra_body"}, path)
    if capability is None or capability.registration is None:
        if enabled or "extra_body" in entry:
            raise _config_error(f"{path} is not supported")
        return None
    policy = capability.registration.operation_policies.get(capability.operation)
    body_path = f"{path}.extra_body"
    defaults: NativeOptions = {}
    if "extra_body" in entry:
        if policy is None:
            raise _config_error(f"{body_path} is not supported")
        defaults = _native_defaults(entry["extra_body"], policy, body_path)
        if isinstance(defaults.get("search"), dict):
            raise _config_error(f"{body_path}.search is not supported")
    if not enabled:
        return None
    _require_defaults(policy, defaults, body_path)
    return ResolvedInterface(capability, defaults)


def _provider_kind(
    name: str, table: Mapping[str, object], catalog: ProviderCatalog
) -> ProviderKind:
    if name not in catalog or "type" in table:
        try:
            validate_custom_llm(name, table.get("type"), catalog)
        except ValueError as exc:
            raise _config_error(str(exc)) from None
        return "llm"
    return "agent" if name == ANTIGRAVITY else "native"


def _provider_keys(
    kind: ProviderKind, capabilities: Mapping[ProviderInterface, ProviderCapability]
) -> set[str]:
    allowed = set[str](_INTERFACES)
    if kind == "agent":
        allowed.update({"command", "timeout_seconds", "pass_env"})
        allowed.update({"max_concurrency", "rate_limits", "min_interval_seconds"})
    else:
        allowed.update({"use_proxy", "credential_strategy", "credentials"})
        if kind == "llm":
            allowed.update({"type", "protocol", "api_endpoint"})
        for capability in capabilities.values():
            if capability.registration is not None:
                allowed.update(capability.registration.allowed_config_keys - WEB_ENDPOINT_KEYS)
    return allowed


def _llm_interface(
    name: str,
    entry: Mapping[str, object],
    path: str,
    enabled: bool,
    pair: tuple[str, str],
) -> ResolvedInterface | None:
    _check_keys(entry, {"enabled", "model", "extra_body"}, path)
    if enabled:
        invocation = _llm_invocation(name, entry, path)
        body = invocation.extra_body
    else:
        if "model" in entry:
            _required_string(entry, "model", path)
        body = _require_mapping(entry.get("extra_body", {}), f"{path}.extra_body")
    error = search_llm_option_error(*pair, body, require_defaults=enabled)
    if error:
        raise _config_error(f"{path}.extra_body.{error}")
    if not enabled:
        return None
    return ResolvedInterface(None, invocation=invocation)


def _declaration(
    name: str, table: Mapping[str, object], catalog: ProviderCatalog
) -> ResolvedProvider:
    label = f"providers.{name}"
    kind = _provider_kind(name, table, catalog)
    capabilities = catalog.get(name, {})
    _check_keys(table, _provider_keys(kind, capabilities), label)

    pair = _llm_protocol_pair(table, label) if kind == "llm" else None
    interfaces = {}
    for key in _INTERFACES:
        if key not in table:
            continue
        path = f"{label}.{key}"
        entry = _require_mapping(table[key], path)
        enabled = _enabled(entry, path)
        if kind == "native":
            interface = _native_interface(entry, path, capabilities.get(key), enabled)
        elif key == "resolve":
            if enabled or set(entry) - {"enabled"}:
                raise _config_error(f"{path} is not supported")
            continue
        elif pair is not None:
            interface = _llm_interface(name, entry, path, enabled, pair)
        else:
            _check_keys(entry, {"enabled", "model"}, path)
            model = _agent_model(entry, path)
            if not enabled:
                continue
            interface = ResolvedInterface(
                capabilities.get(key), invocation=AgentInvocation(name, model)
            )
        if interface is not None:
            interfaces[key] = interface
    return ResolvedProvider(
        name,
        kind,
        MappingProxyType(interfaces),
        _resolve_use_proxy(table, label),
        _resolve_credential_strategy(table, label),
        active=bool(interfaces),
        protocol=pair[0] if pair else None,
        api_endpoint=pair[1] if pair else None,
        agent=_agent_provider(name, table, label) if kind == "agent" else None,
    )


def _fetch_order(
    data: Mapping[str, object], providers: tuple[ResolvedProvider, ...], catalog: ProviderCatalog
) -> tuple[str, ...]:
    fetch = _require_mapping(data.get("fetch", {}), "fetch")
    _check_keys(fetch, {"order"}, "fetch")
    order = fetch.get("order", [])
    if not isinstance(order, list):
        raise _config_error("fetch.order must be an array of provider names")
    supported = {name for name, capabilities in catalog.items() if "fetch" in capabilities}
    supported.update(p.name for p in providers if p.kind == "llm")
    remaining = dict.fromkeys(p.name for p in providers if "fetch" in p.interfaces)
    seen: set[str] = set()
    preferred = []
    for index, name in enumerate(order):
        if not isinstance(name, str) or name not in supported:
            raise _config_error(f"fetch.order[{index}] must name a Fetch provider")
        if name in seen:
            raise _config_error(f"fetch.order[{index}] duplicates a provider")
        seen.add(name)
        if name in remaining:
            preferred.append(name)
            del remaining[name]
    return (*preferred, *remaining)


def resolve_providers(
    data: Mapping[str, object],
    registry: ProviderRegistry,
    environ: Mapping[str, str],
    *,
    academic_registry: AcademicProviderRegistry,
    oa_resolver_registry: OAResolverRegistry,
) -> ProviderSet:
    """Preserve all declarations, exposing only enabled interfaces as candidates."""
    catalog = build_provider_catalog(registry, academic_registry, oa_resolver_registry)
    declarations = _require_mapping(data.get("providers", {}), "providers")
    providers = tuple(
        _declaration(name, _require_mapping(raw, f"providers.{name}"), catalog)
        for name, raw in declarations.items()
    )
    order = _fetch_order(data, providers, catalog)
    pools = _fetch_pools(data)
    llms = {p.name: p for p in providers if p.kind == "llm"}
    referenced = set()
    for path, item in pools.entries():
        llm = llms.get(item.provider)
        if llm is None or llm.protocol is None or llm.api_endpoint is None:
            raise _config_error(f"{path}.provider must reference a custom LLM")
        error = search_llm_option_error(llm.protocol, llm.api_endpoint, item.extra_body)
        if error:
            raise _config_error(f"{path}.extra_body.{error}")
        referenced.add(item.provider)
    providers = tuple(replace(p, active=True) if p.name in referenced else p for p in providers)
    return ProviderSet(providers, order, pools)
