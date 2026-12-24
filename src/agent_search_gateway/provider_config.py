"""Ordered provider declarations shared by search and fetch."""

import math
import re
from collections.abc import Iterator, Mapping
from copy import deepcopy
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Literal, cast
from urllib.parse import urlsplit

import httpx

from .contracts.execution import AgentInvocation, LLMInvocation
from .contracts.instances import ProviderDefinition
from .contracts.options import (
    NativeOptions,
    OperationPolicy,
    OptionError,
    prepare_options,
    resolve_options,
    validate_native,
)
from .credentials.pool import CredentialStrategy
from .credentials.quota import QuotaIndex, QuotaRef, instance_base, quota_policy
from .credentials.rate_limit import ResolvedRatePolicy, ResolvedRateWindow
from .errors import ConfigFailure, ErrorCode
from .observability import SecretValue
from .providers.academic.registry import (
    AcademicProviderRegistry,
    OAResolverRegistration,
    OAResolverRegistry,
    Requirement,
)
from .providers.agent.options import is_safe_agent_command, is_safe_agent_model
from .providers.catalog import (
    ANTIGRAVITY,
    NativeRegistration,
    ProviderCapability,
    ProviderCatalog,
    ProviderInterface,
    build_provider_catalog,
    validate_custom_llm,
)
from .providers.llm.options import LLM_PROTOCOL_PAIRS, search_llm_option_error
from .providers.registry import WEB_ENDPOINT_KEYS, ProviderRegistry, WebProviderRegistration

ProviderKind = Literal["native", "llm", "agent"]
FetchLLMStage = Literal["judge", "safety", "content_clean", "focus_summary"]


@dataclass(frozen=True, slots=True)
class ResolvedCredential:
    options: Mapping[str, object] = field(repr=False)
    api_key_env: str | None = None
    api_key: SecretValue | None = None
    contact_email_env: str | None = None
    contact_email: SecretValue | None = None
    max_concurrency: int | None = None
    rate_policy: ResolvedRatePolicy = ResolvedRatePolicy()
    quota_ref: QuotaRef = field(default_factory=QuotaRef, repr=False, compare=False)
    transport_kind: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "options", MappingProxyType(dict(self.options)))

    def options_for(
        self, registration: NativeRegistration | ProviderDefinition
    ) -> dict[str, object]:
        """Only pass settings accepted by this specific adapter factory."""
        return {k: v for k, v in self.options.items() if k in registration.allowed_config_keys}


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
    policy: OperationPolicy | None = field(default=None, repr=False)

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
    credentials: tuple[ResolvedCredential, ...] = ()
    transport_kinds: tuple[str, ...] = field(default=(), repr=False)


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
_LIMIT_FIELDS = {"max_concurrency", "min_interval_seconds", "rate_limits"}
_CREDENTIAL_FIELDS = WEB_ENDPOINT_KEYS | _LIMIT_FIELDS | {"api_key_env", "contact_email_env"}
_SECRET_FIELDS = {"api_key", "contact_email", "secret"}
# Never interpolate arbitrary user-supplied keys in a configuration error.
_DIAGNOSTIC_FIELDS = (
    _CREDENTIAL_FIELDS
    | _SECRET_FIELDS
    | set(_INTERFACES)
    | {
        "alias",
        "search",
        "enabled",
        "model",
        "extra_body",
        "credentials",
        "credential_strategy",
        "type",
        "protocol",
        "api_endpoint",
        "use_proxy",
        "command",
        "pass_env",
        "harness",
        "timeout_seconds",
        "query_fields",
        "search_zone",
        "fetch_zone",
        "order",
        "search_limit",
        "search_highlights",
        "scrape_formats",
        "scrape_parsers",
        "max_results",
        "sort_by",
        "sort_order",
    }
)


def _config_policy(policy: OperationPolicy) -> OperationPolicy:
    """Validate supplied fields even on disabled operations. Check required keys at activation."""
    return replace(policy, required_defaults=()) if policy.required_defaults else policy


def _check_keys(
    table: Mapping[str, object], allowed: set[str], label: str, *, credential: bool = False
) -> None:
    _reject_removed_default_limit(table, label)
    for key in table:
        if key in allowed:
            continue
        if credential and key not in {"api_key_env", "contact_email_env"}:
            path = f"{label}.{key}" if key in _DIAGNOSTIC_FIELDS else label
            raise _config_error(f"{path} contains an unknown credential option")
        if key in _DIAGNOSTIC_FIELDS:
            raise _config_error(f"{label}.{key} is not supported")
        raise _config_error(f"{label} contains an unknown config key")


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


def _validate_choice_list(
    value: object,
    label: str,
    choices: frozenset[str],
    *,
    allow_empty: bool = False,
) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise _config_error(f"{label} must be an array of strings")
    if not value and not allow_empty:
        raise _config_error(f"{label} must be a non-empty array")
    seen: set[str] = set()
    for index, item in enumerate(value):
        if not isinstance(item, str) or item not in choices:
            allowed = ", ".join(sorted(choices))
            raise _config_error(f"{label}[{index}] must be one of: {allowed}")
        if item in seen:
            raise _config_error(f"{label} must not contain duplicate values")
        seen.add(item)
    return tuple(value)


def _validate_http_url(value: object, label: str) -> None:
    if isinstance(value, str) and value and not any(c.isspace() for c in value):
        try:
            parsed = urlsplit(value)
            if (
                parsed.scheme in {"http", "https"}
                and parsed.hostname
                and parsed.port != 0
                and httpx.URL(value).host
            ):
                return
        except (ValueError, httpx.InvalidURL):
            pass
    raise _config_error(f"{label} must be a non-empty HTTP(S) URL")


def _resolve_environment_value(
    table: Mapping[str, object],
    *,
    key: str,
    requirement: Requirement,
    label: str,
    environ: Mapping[str, str] | None,
) -> tuple[str | None, SecretValue | None]:
    if requirement == "none":
        if key in table:
            raise _config_error(f"{label} does not accept {key}")
        return None, None
    if key not in table:
        if requirement == "required" and environ is not None:
            raise _config_error(f"{label} requires {key}")
        return None, None
    env_name = _required_string(table, key, label)
    if environ is None:
        return env_name, None
    resolved_value = environ.get(env_name)
    if not resolved_value:
        raise _config_error(f"{label}.{key}: environment variable {env_name} is required")
    return env_name, SecretValue(resolved_value)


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
    entries = table.get("providers", [])
    if not isinstance(entries, list):
        raise _config_error(f"{label}.providers must be an array of tables")

    invocations: list[LLMInvocation] = []
    for index, raw in enumerate(entries):
        path = f"{label}.providers[{index}]"
        entry = _require_mapping(raw, path)
        _check_keys(entry, {"provider", "model", "extra_body"}, path)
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
    _check_keys(fetch_table, {"provider_strategy", "providers", *stage_tables}, "fetch_llm")
    public_pool = _fetch_pool(fetch_table, "fetch_llm")
    stages = {}
    for name, stage in stage_tables.items():
        path = f"fetch_llm.{name}"
        _check_keys(stage, {"provider_strategy", "providers"}, path)
        pool = _fetch_pool(stage, path)
        if not pool.invocations and not public_pool.invocations:
            raise _config_error(
                f"{path} requires entries in {path}.providers or fetch_llm.providers"
            )
        stages[name] = pool
    return ResolvedFetchLLM(public_pool, **stages)


def bind_endpoint_queries(
    registration: NativeRegistration,
    credentials: tuple[ResolvedCredential, ...],
) -> dict[str, OperationPolicy]:
    """Reserve decoded names from every eligible endpoint without retaining URLs or values."""
    policies = dict(registration.operation_policies)
    for operation, policy in policies.items():
        if not policy.query_paths:
            continue
        for member in credentials:
            settings = member.options_for(registration)
            url = settings.get(f"{operation}_api_url", settings.get("api_url"))
            policy = policy.bind_query(url)
        policies[operation] = policy
    return policies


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
    name: str, table: Mapping[str, object], catalog: Mapping[str, object]
) -> ProviderKind:
    if name == ANTIGRAVITY:
        if "type" in table:
            raise _config_error(f"providers.{name} is reserved for a built-in provider")
        return "agent"
    if name not in catalog or "type" in table:
        try:
            validate_custom_llm(name, table.get("type"), catalog)
        except ValueError as exc:
            raise _config_error(str(exc)) from None
        return "llm"
    return "native"


def _provider_settings(kind: ProviderKind) -> set[str]:
    if kind == "agent":
        return {"command", "timeout_seconds", "pass_env"} | _LIMIT_FIELDS
    allowed = {"use_proxy", "credential_strategy", "credentials"}
    if kind == "llm":
        allowed.update({"type", "protocol", "api_endpoint"})
    return allowed


def _provider_keys(
    kind: ProviderKind, capabilities: Mapping[ProviderInterface, ProviderCapability]
) -> set[str]:
    allowed = _provider_settings(kind) | set(_INTERFACES)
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
    for key, capability in capabilities.items():
        registration = capability.registration
        if registration is None:
            continue
        policy = registration.operation_policies.get(capability.operation)
        if policy is not None:
            for legacy, target in policy.removed_config_keys.items():
                if legacy in table:
                    raise _config_error(
                        f"{label}.{legacy} was removed. "
                        f"Move it to {label}.{key}.extra_body.{target}."
                    )
    if kind != "agent":
        for field_name in table:
            if field_name in _CREDENTIAL_FIELDS:
                raise _config_error(
                    f"{label}.{field_name} was removed. Move it to "
                    f"{label}.credentials[].{field_name}."
                )
            if field_name in _SECRET_FIELDS:
                raise _config_error(
                    f"{label}.{field_name} was removed. Configure environment references "
                    f"in {label}.credentials."
                )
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


def _requirements(
    registrations: tuple[NativeRegistration, ...],
) -> tuple[Requirement, Requirement]:
    if not registrations:  # Custom LLM
        return "required", "none"
    auth: set[Requirement] = set()
    contact: set[Requirement] = set()
    for reg in registrations:
        if isinstance(reg, WebProviderRegistration):
            if reg.requires_api_key:
                auth.add("required")
            else:
                auth.add("optional" if reg.supports_optional_api_key else "none")
            contact.add("none")
        else:
            auth.add(reg.authentication)
            contact.add(reg.contact)

    def common(values: set[Requirement], field: str) -> Requirement:
        if "none" in values:
            if "required" in values:
                raise _config_error(
                    f"providers.{registrations[0].name} has conflicting requirements for {field}"
                )
            return "none"
        return "required" if "required" in values else "optional"

    return common(auth, "api_key_env"), common(contact, "contact_email_env")


def _provider_options(
    name: str,
    table: Mapping[str, object],
    registrations: tuple[NativeRegistration | ProviderDefinition, ...],
) -> dict[str, object]:
    keys = {key for reg in registrations for key in reg.allowed_config_keys} - WEB_ENDPOINT_KEYS
    options = {key: table[key] for key in keys if key in table}
    label = f"providers.{name}"
    if name == "arxiv" and "query_fields" in options:
        options["query_fields"] = _validate_choice_list(
            options["query_fields"], f"{label}.query_fields", frozenset({"ti", "abs"})
        )
    for reg in registrations:
        for key in reg.credential_option_keys & options.keys():
            _required_string(options, key, label)
    return options


def _validate_connection(
    registration: NativeRegistration | ProviderDefinition,
    member: ResolvedCredential,
    path: str,
    active: bool,
) -> str | None:
    if isinstance(registration, OAResolverRegistration):
        return None
    options = member.options_for(registration)
    authenticated = member.api_key_env is not None
    required = registration.required_config_keys
    if (
        not active
        and not required.issubset(options)
        and (not isinstance(registration, ProviderDefinition) or required.isdisjoint(options))
    ):
        return None
    try:
        if registration.validate_config is not None:
            registration.validate_config(options, authenticated)
        if (
            isinstance(registration, WebProviderRegistration | ProviderDefinition)
            and registration.transport_kind
            and (active or (isinstance(registration, ProviderDefinition) and "api_url" in options))
        ):
            kind = registration.transport_kind(options, authenticated)
            return kind if active else None
        return None
    except (ConfigFailure, ValueError) as exc:
        # Only propagate known diagnostics, outside the handler. Callback errors
        # can carry a parser exception with the original address.
        message = exc.message if isinstance(exc, ConfigFailure) else None
    if message == "api_url requires an HTTPS URL without userinfo":
        raise _config_error(f"{path}.{message}")
    if registration.name == "youcom":
        if not active and message == "You.com REST requires an API key":
            return None
        if message in {
            "You.com REST requires an API key",
            "You.com free MCP does not accept an API key",
        }:
            raise _config_error(f"{path}.api_key_env: {message}")
        if message == "Unsupported You.com MCP endpoint":
            raise _config_error(f"{path}.api_url: {message}")
    fields = sorted(registration.credential_option_keys & WEB_ENDPOINT_KEYS)
    for field_name in fields:
        if message is not None and message.startswith(f"{field_name} "):
            raise _config_error(f"{path}.{field_name} is invalid")
    fields.append("api_key_env")
    raise _config_error(f"{path} has incompatible settings for {', '.join(fields)}")


def _bind_interfaces(
    provider: ResolvedProvider,
    credentials: tuple[ResolvedCredential, ...],
    kinds: tuple[str, ...],
) -> Mapping[ProviderInterface, ResolvedInterface]:
    interfaces = dict(provider.interfaces)
    for key, interface in interfaces.items():
        capability = interface.capability
        if capability is None or capability.registration is None:
            continue
        registration = capability.registration
        defaults = interface.extra_body
        policy = registration.operation_policies.get(capability.operation)
        names: set[str] = set()
        for index, member in enumerate(credentials):
            bound = bind_endpoint_queries(registration, (member,)).get(capability.operation)
            try:
                if bound is not None:
                    transports: tuple[str, ...] = ()
                    if kinds and isinstance(registration, WebProviderRegistration):
                        transports = (kinds[index],)
                    prepare_options(bound, defaults, {}, transport_kinds=transports)
                    names.update(bound.endpoint_query_keys)
                if (
                    isinstance(registration, OAResolverRegistration)
                    and registration.validate_defaults
                    and defaults
                ):
                    registration.validate_defaults(
                        member.options_for(registration), member.contact_email, defaults
                    )
            except OptionError:
                pass
            else:
                continue
            label = f"providers.{provider.name}"
            raise _config_error(
                f"Invalid provider options at {label}.{key}.extra_body "
                f"for {label}.credentials[{index}]"
            )
        if names and policy is not None:
            policy = replace(policy, endpoint_query_keys=frozenset(names))
        interfaces[key] = replace(interface, policy=policy)
    return MappingProxyType(interfaces)


def _bind_quota(
    name: str, credential: ResolvedCredential, quotas: QuotaIndex, path: str
) -> ResolvedCredential:
    policy = quota_policy(credential.rate_policy, credential.max_concurrency)
    if credential.api_key is not None:
        ref = quotas.match(("key", credential.api_key.reveal()), policy, path)
    elif name == "open_websearch":
        # The adapter imports HTTP runtime code that depends on configuration.
        from .providers.native.open_websearch.common import DEFAULT_API_URL

        url = cast(str, credential.options.get("api_url", DEFAULT_API_URL))
        base = instance_base(url)
        if base is None:
            raise _config_error(f"{path}.api_url must be a valid HTTP(S) URL")
        ref = quotas.match(("instance", base), policy, path)
    else:
        ref = quotas.match(("public", name), policy, path)
    if isinstance(ref, str):
        raise _config_error(ref)
    return replace(credential, quota_ref=ref)


def _credential_members(
    name: str,
    active: bool,
    table: Mapping[str, object],
    registrations: tuple[NativeRegistration | ProviderDefinition, ...],
    authentication: Requirement,
    contact: Requirement,
    environ: Mapping[str, str],
    quotas: QuotaIndex,
) -> tuple[ResolvedCredential, ...]:
    label = f"providers.{name}.credentials"
    members = table.get("credentials", [])
    if not isinstance(members, list) or (active and not members):
        raise _config_error(f"{label} must be a non-empty array of tables when active")

    options = _provider_options(name, table, registrations)
    allowed = {key for reg in registrations for key in reg.credential_option_keys}
    required = {
        key
        for reg in registrations
        if not isinstance(reg, OAResolverRegistration)
        for key in reg.required_config_keys
    }
    if not registrations:
        allowed.add("api_url")
        required.add("api_url")
    fields = allowed | _LIMIT_FIELDS
    if authentication != "none":
        fields.add("api_key_env")
    if contact != "none":
        fields.add("contact_email_env")
    environment = environ if active else None
    credentials: list[ResolvedCredential] = []
    for index, raw in enumerate(members):
        path = f"{label}[{index}]"
        member = _require_mapping(raw, path)
        _check_keys(member, fields, path, credential=True)
        capacity, rate_policy = _resolve_credential_limits(member, path)
        effective = options.copy()
        for key in allowed & member.keys():
            effective[key] = _required_string(member, key, path)
            if key in WEB_ENDPOINT_KEYS:
                _validate_http_url(effective[key], f"{path}.{key}")
        if active:
            for key in sorted(required):
                _required_string(effective, key, path)
        auth_env, auth = _resolve_environment_value(
            member, key="api_key_env", requirement=authentication, label=path, environ=environment
        )
        contact_env, email = _resolve_environment_value(
            member, key="contact_email_env", requirement=contact, label=path, environ=environment
        )
        credential = ResolvedCredential(
            options=effective,
            api_key_env=auth_env,
            api_key=auth,
            contact_email_env=contact_env,
            contact_email=email,
            max_concurrency=capacity,
            rate_policy=rate_policy,
        )
        for reg in registrations:
            kind = _validate_connection(reg, credential, path, active)
            if kind is not None:
                credential = replace(credential, transport_kind=kind)
        if active:
            credentials.append(_bind_quota(name, credential, quotas, path))
    return tuple(credentials)


def _resolve_credentials(
    provider: ResolvedProvider,
    table: Mapping[str, object],
    capabilities: Mapping[ProviderInterface, ProviderCapability],
    environ: Mapping[str, str],
    quotas: QuotaIndex,
) -> ResolvedProvider:
    if provider.kind == "agent":
        return provider
    # Web and Fetch can reference one factory. Validate that factory once per member.
    registrations = tuple(
        {
            id(cap.registration): cap.registration
            for key, cap in capabilities.items()
            if cap.registration is not None and (not provider.active or key in provider.interfaces)
        }.values()
    )
    resolved = _credential_members(
        provider.name,
        provider.active,
        table,
        registrations,
        *_requirements(registrations),
        environ,
        quotas,
    )
    if not provider.active:
        return provider
    transports = tuple(c.transport_kind for c in resolved if c.transport_kind is not None)
    return replace(
        provider,
        credentials=resolved,
        transport_kinds=transports,
        interfaces=_bind_interfaces(provider, resolved, transports),
    )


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
    if "default_max_concurrency" in declarations and not isinstance(
        declarations["default_max_concurrency"], dict
    ):
        raise _config_error(
            "providers.default_max_concurrency was removed. Configure credentials individually."
        )
    providers = tuple(
        _declaration(name, _require_mapping(raw, f"providers.{name}"), catalog)
        for name, raw in declarations.items()
    )
    if sum("resolve" in provider.interfaces for provider in providers) > 1:
        raise _config_error("only one OA resolver may be enabled")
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
    with QuotaIndex() as quotas:
        resolved = tuple(
            _resolve_credentials(
                provider,
                _require_mapping(declarations[provider.name], f"providers.{provider.name}"),
                catalog.get(provider.name, {}),
                environ,
                quotas,
            )
            for provider in providers
        )
    return ProviderSet(resolved, order, pools)
