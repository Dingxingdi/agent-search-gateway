"""TOML and environment configuration resolution."""

import copy
import math
import re
import tomllib
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import Literal, cast
from urllib.parse import parse_qsl, urlsplit

from .errors import ConfigFailure, ErrorCode
from .models import AgentInvocation, LLMInvocation, RetryPolicy
from .observability import SecretValue
from .provider_options import (
    NativeOptions,
    OperationPolicy,
    OptionError,
    prepare_options,
    resolve_options,
    validate_native,
)
from .providers.academic.registry import (
    AcademicProviderRegistration,
    AcademicProviderRegistry,
    OAResolverRegistration,
    OAResolverRegistry,
    Requirement,
)
from .providers.agent.options import is_safe_agent_model
from .providers.llm.options import LLM_PROTOCOL_PAIRS, search_llm_option_error
from .providers.llm.options import native_llm_option_error as native_llm_option_error
from .providers.registry import WEB_ENDPOINT_KEYS, ProviderRegistry, WebProviderRegistration

_WEB_PROVIDER_KEYS = frozenset(
    {
        "use_proxy",
        "enable_search",
        "enable_fetch",
        "credentials",
        "credential_strategy",
        "extra_body",
    }
)
_WEB_CREDENTIAL_KEYS = frozenset(
    {"api_key_env", "max_concurrency", "rate_limits", "min_interval_seconds"}
)
_ACADEMIC_SHARED_KEYS = frozenset(
    {"use_proxy", "enabled", "credentials", "credential_strategy", "extra_body"}
)
_ACADEMIC_CREDENTIAL_KEYS = _WEB_CREDENTIAL_KEYS | {"contact_email_env"}
_ACADEMIC_LEGACY_KEYS = _ACADEMIC_CREDENTIAL_KEYS | {"api_url", "default_max_concurrency"}
_ACADEMIC_RESERVED_OPTIONS = frozenset({"executor", "api_key", "contact_email", "name"})


@dataclass(frozen=True, slots=True)
class ResolvedRateWindow:
    requests: int
    period_seconds: float


@dataclass(frozen=True, slots=True)
class ResolvedRatePolicy:
    windows: tuple[ResolvedRateWindow, ...] = ()
    min_interval_seconds: float | None = None


CredentialStrategy = Literal["round_robin", "fill_first"]


@dataclass(frozen=True, slots=True)
class ResolvedCredential:
    options: Mapping[str, object] = field(repr=False)
    api_key_env: str | None = None
    api_key: SecretValue | None = None
    contact_email_env: str | None = None
    contact_email: SecretValue | None = None
    max_concurrency: int | None = None
    rate_policy: ResolvedRatePolicy = ResolvedRatePolicy()

    def __post_init__(self) -> None:
        object.__setattr__(self, "options", MappingProxyType(dict(self.options)))


def _resolve_credential_strategy(table: Mapping[str, object], label: str) -> CredentialStrategy:
    value = table.get("credential_strategy", "round_robin")
    if isinstance(value, str) and value in ("round_robin", "fill_first"):
        return cast(CredentialStrategy, value)
    raise _config_error(f"{label}.credential_strategy must be round_robin or fill_first")


def _resolve_credential_limits(
    table: Mapping[str, object], label: str
) -> tuple[int | None, ResolvedRatePolicy]:
    capacity = (
        _positive_int(table["max_concurrency"], f"{label}.max_concurrency")
        if "max_concurrency" in table
        else None
    )
    return capacity, _resolve_rate_policy(table, label)


def _positive_rate_seconds(value: object, label: str) -> float:
    try:
        return _positive_float(value, label)
    except OverflowError:
        raise _config_error(f"{label} must be a positive number") from None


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
                _positive_rate_seconds(window["period_seconds"], f"{window_label}.period_seconds"),
            )
        )
    interval = (
        _positive_rate_seconds(table["min_interval_seconds"], f"{label}.min_interval_seconds")
        if "min_interval_seconds" in table
        else None
    )
    return ResolvedRatePolicy(tuple(windows), interval)


@dataclass(frozen=True, slots=True)
class ResolvedWebProviderConfig:
    name: str
    enable_search: bool
    enable_fetch: bool
    options: Mapping[str, object]
    credentials: tuple[ResolvedCredential, ...]
    credential_strategy: CredentialStrategy = "round_robin"
    use_proxy: bool = True
    transport_kinds: tuple[str, ...] = field(default=(), repr=False)
    extra_body: Mapping[str, NativeOptions] = field(default_factory=dict, repr=False)


@dataclass(frozen=True, slots=True)
class ResolvedWebProviderGroup:
    providers: tuple[ResolvedWebProviderConfig, ...]
    fetch_order: tuple[str, ...] = ()


def _config_error(message: str) -> ConfigFailure:
    return ConfigFailure(ErrorCode.CONFIG_ERROR, message)


def _require_mapping(value: object, label: str) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise _config_error(f"{label} must be a table")
    return value


def _positive_int(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise _config_error(f"{label} must be a positive integer")
    return value


def _optional_bool(table: Mapping[str, object], key: str) -> bool:
    value = table.get(key, False)
    if not isinstance(value, bool):
        raise _config_error(f"{key} must be a boolean")
    return value


def _resolve_use_proxy(table: Mapping[str, object], label: str) -> bool:
    value = table.get("use_proxy", True)
    if type(value) is not bool:
        raise _config_error(f"{label}.use_proxy must be a boolean")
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


def _validate_options(
    registration: WebProviderRegistration,
    options: dict[str, object],
) -> None:
    unknown = set(options) - registration.allowed_config_keys
    if unknown:
        names = ", ".join(sorted(unknown))
        raise _config_error(f"unknown config key(s) for {registration.name}: {names}")


def _resolve_web_credentials(
    name: str,
    table: Mapping[str, object],
    registration: WebProviderRegistration | None,
    options: Mapping[str, object],
    environ: Mapping[str, str],
    *,
    enabled: bool,
) -> tuple[tuple[ResolvedCredential, ...], tuple[str, ...]]:
    label = f"web_providers.{name}.credentials"
    raw_members = table.get("credentials", [])
    if not isinstance(raw_members, list) or (enabled and not raw_members):
        raise _config_error(f"{label} must be a non-empty array of tables when enabled")
    credentials: list[ResolvedCredential] = []
    transport_kinds: list[str] = []
    for index, raw_member in enumerate(raw_members):
        member_label = f"{label}[{index}]"
        member = _require_mapping(raw_member, member_label)
        overrides = {key: value for key, value in member.items() if key not in _WEB_CREDENTIAL_KEYS}
        if "extra_body" in member:
            raise _config_error("Web credentials cannot set extra_body")
        if registration and set(overrides) - registration.credential_option_keys:
            raise _config_error(f"{member_label} contains an unknown credential option")
        capacity, rate_policy = _resolve_credential_limits(member, member_label)
        if not enabled or registration is None:
            continue

        requirement: Requirement = "none"
        if registration.requires_api_key:
            requirement = "required"
        elif registration.supports_optional_api_key:
            requirement = "optional"
        env_name, auth = _resolve_environment_value(
            member, key="api_key_env", requirement=requirement, label=member_label, environ=environ
        )
        effective = {**options, **overrides}
        for key in registration.credential_option_keys & effective.keys():
            _required_string(effective, key, member_label)
        try:
            if registration.validate_config is not None:
                registration.validate_config(effective, auth is not None)
            if registration.transport_kind is not None:
                transport_kinds.append(registration.transport_kind(effective, auth is not None))
        except ConfigFailure as exc:
            raise _config_error(f"{member_label}: {exc.message}") from exc
        credentials.append(
            ResolvedCredential(
                options=effective,
                api_key_env=env_name,
                api_key=auth,
                max_concurrency=capacity,
                rate_policy=rate_policy,
            )
        )
    return tuple(credentials), tuple(transport_kinds)


def _config_policy(policy: OperationPolicy) -> OperationPolicy:
    """Validate supplied fields even on disabled operations. Check required keys at activation."""
    return replace(policy, required_defaults=()) if policy.required_defaults else policy


def _resolve_extra_body(
    table: Mapping[str, object],
    label: str,
    registration: WebProviderRegistration | AcademicProviderRegistration | OAResolverRegistration,
) -> Mapping[str, NativeOptions]:
    policies = registration.operation_policies
    for operation, policy in policies.items():
        for old, replacement in policy.removed_config_keys.items():
            if old in table:
                raise _config_error(
                    f"{label}.{old} was removed. "
                    f"Move it to {label}.extra_body.{operation}.{replacement}."
                )
    if "extra_body" not in table:
        return {}
    path = f"{label}.extra_body"
    raw = _require_mapping(table["extra_body"], path)
    if isinstance(registration, WebProviderRegistration):
        supported = set()
        if registration.capabilities.search:
            supported.add("search")
        if registration.capabilities.fetch:
            supported.add("fetch")
    elif isinstance(registration, AcademicProviderRegistration):
        supported = {"search"}
    else:
        supported = {"resolve"}
    allowed = supported.intersection(policies)
    if not allowed or set(raw) - allowed:
        raise _config_error(f"{path} contains an unsupported operation")
    configured = {}
    for operation, fields in raw.items():
        try:
            configured[operation] = validate_native(fields)
            resolve_options(_config_policy(policies[operation]), configured[operation], {})
        except OptionError:
            raise _config_error(f"Invalid provider options at {path}.{operation}") from None
    return MappingProxyType(configured)


def _require_search_defaults(
    label: str, policy: OperationPolicy | None, extra_body: Mapping[str, NativeOptions]
) -> None:
    if policy is not None:
        missing = policy.missing_default(extra_body.get("search", {}))
        if missing is not None:
            raise _config_error(f"{label}.extra_body.search.{missing} is required")


def bind_endpoint_queries(
    registration: WebProviderRegistration | AcademicProviderRegistration | OAResolverRegistration,
    credentials: tuple[ResolvedCredential, ...],
) -> dict[str, OperationPolicy]:
    """Reserve decoded names from every eligible endpoint without retaining URLs or values."""
    policies = dict(registration.operation_policies)
    for operation, policy in policies.items():
        if not policy.query_paths:
            continue
        names: set[str] = set()
        for member in credentials:
            settings = member.options
            url = settings.get(f"{operation}_api_url", settings.get("api_url"))
            if isinstance(url, str):
                query = url.partition("#")[0].partition("?")[2]
                names.update(key for key, _ in parse_qsl(query, keep_blank_values=True))
        if names:
            policies[operation] = replace(policy, endpoint_query_keys=frozenset(names))
    return policies


def _validate_transports(
    label: str,
    policies: Mapping[str, OperationPolicy],
    extra_body: Mapping[str, NativeOptions],
    kinds: tuple[str, ...] = (),
) -> None:
    for operation, policy in policies.items():
        if not policy.endpoint_query_keys and not (kinds and policy.validate_transport):
            continue
        try:
            prepare_options(
                _config_policy(policy), extra_body.get(operation, {}), {}, transport_kinds=kinds
            )
        except OptionError:
            path = f"{label}.extra_body.{operation}"
            raise _config_error(f"Invalid provider options at {path}") from None


def _resolve_one_web_provider(
    name: str,
    table: Mapping[str, object],
    registry: ProviderRegistry,
    environ: Mapping[str, str],
) -> ResolvedWebProviderConfig:
    label = f"web_providers.{name}"
    for key in table:
        if key in _WEB_CREDENTIAL_KEYS or key in WEB_ENDPOINT_KEYS:
            raise _config_error(f"{label}.{key} was removed; move it into credentials")
    use_proxy = _resolve_use_proxy(table, label)
    enable_search = _optional_bool(table, "enable_search")
    enable_fetch = _optional_bool(table, "enable_fetch")
    enabled = enable_search or enable_fetch
    options = {key: value for key, value in table.items() if key not in _WEB_PROVIDER_KEYS}
    registration = registry.get(name)
    extra_body: Mapping[str, NativeOptions] = {}
    if registration is not None:
        extra_body = _resolve_extra_body(table, label, registration)
        if enable_search:
            _require_search_defaults(
                label, registration.operation_policies.get("search"), extra_body
            )
        _validate_options(registration, options)
        if enable_search and not registration.capabilities.search:
            raise _config_error(f"web provider {name} does not support search")
        if enable_fetch and not registration.capabilities.fetch:
            raise _config_error(f"web provider {name} does not support fetch")
    elif enabled:
        raise _config_error("unknown enabled web provider")
    elif "extra_body" in table:
        raise _config_error("Unknown web provider cannot set extra_body")

    strategy = _resolve_credential_strategy(table, label)
    credentials, transport_kinds = _resolve_web_credentials(
        name, table, registration, options, environ, enabled=enabled
    )
    if registration is not None and credentials:
        _validate_transports(
            label, bind_endpoint_queries(registration, credentials), extra_body, transport_kinds
        )
    return ResolvedWebProviderConfig(
        name=name,
        enable_search=enable_search,
        enable_fetch=enable_fetch,
        options=MappingProxyType(options),
        credential_strategy=strategy,
        credentials=credentials,
        use_proxy=use_proxy,
        transport_kinds=transport_kinds,
        extra_body=extra_body,
    )


def resolve_web_provider_config(
    data: Mapping[str, object],
    registry: ProviderRegistry,
    environ: Mapping[str, str],
) -> ResolvedWebProviderGroup:
    web_table = _require_mapping(data.get("web_providers", {}), "web_providers")
    if "default_max_concurrency" in web_table:
        raise _config_error(
            "web_providers.default_max_concurrency was removed; set max_concurrency in credentials"
        )
    fetch_order = _validate_choice_list(
        web_table.get("fetch_order", []),
        "web_providers.fetch_order",
        frozenset(item.name for item in registry.for_stage("fetch")),
        allow_empty=True,
    )
    providers: list[ResolvedWebProviderConfig] = []
    for name, value in web_table.items():
        if name == "fetch_order":
            continue
        provider_table = _require_mapping(value, f"web_providers.{name}")
        providers.append(_resolve_one_web_provider(name, provider_table, registry, environ))
    return ResolvedWebProviderGroup(tuple(providers), fetch_order)


@dataclass(frozen=True, slots=True)
class ResolvedAcademicProviderConfig:
    name: str
    enabled: bool
    options: Mapping[str, object]
    credentials: tuple[ResolvedCredential, ...]
    credential_strategy: CredentialStrategy = "round_robin"
    use_proxy: bool = True
    extra_body: Mapping[str, NativeOptions] = field(default_factory=dict, repr=False)


@dataclass(frozen=True, slots=True)
class ResolvedAcademicProviderGroup:
    providers: tuple[ResolvedAcademicProviderConfig, ...] = ()


@dataclass(frozen=True, slots=True)
class ResolvedOAResolverConfig:
    name: str
    options: Mapping[str, object]
    credentials: tuple[ResolvedCredential, ...]
    credential_strategy: CredentialStrategy = "round_robin"
    use_proxy: bool = True
    extra_body: Mapping[str, NativeOptions] = field(default_factory=dict, repr=False)


def _enabled(table: Mapping[str, object], label: str) -> bool:
    value = table.get("enabled", False)
    if not isinstance(value, bool):
        raise _config_error(f"{label}.enabled must be a boolean")
    return value


def _validate_http_url(value: object, label: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise _config_error(f"{label} must be a non-empty HTTP(S) URL")
    try:
        parsed = urlsplit(value)
    except ValueError as exc:
        raise _config_error(f"{label} must be a non-empty HTTP(S) URL") from exc
    if parsed.scheme not in {"http", "https"} or parsed.hostname is None:
        raise _config_error(f"{label} must be a non-empty HTTP(S) URL")


def _validate_academic_options(
    name: str,
    registration: AcademicProviderRegistration | OAResolverRegistration,
    options: dict[str, object],
    *,
    label: str | None = None,
) -> None:
    label = label or name
    reserved = set(options) & _ACADEMIC_RESERVED_OPTIONS
    if reserved:
        names = ", ".join(sorted(reserved))
        raise _config_error(f"reserved config key(s) for {name}: {names}")
    unknown = set(options) - registration.allowed_config_keys
    if unknown:
        names = ", ".join(sorted(unknown))
        raise _config_error(f"unknown config key(s) for {name}: {names}")
    if "api_url" in options:
        _validate_http_url(options["api_url"], f"{label}.api_url")
    if (
        isinstance(registration, AcademicProviderRegistration)
        and name == "arxiv"
        and "query_fields" in options
    ):
        options["query_fields"] = _validate_choice_list(
            options["query_fields"], f"{label}.query_fields", frozenset({"ti", "abs"})
        )


def _resolve_environment_value(
    table: Mapping[str, object],
    *,
    key: str,
    requirement: Requirement,
    label: str,
    environ: Mapping[str, str],
) -> tuple[str | None, SecretValue | None]:
    if requirement == "none":
        if key in table:
            raise _config_error(f"{label} does not accept {key}")
        return None, None
    if key not in table:
        if requirement == "required":
            raise _config_error(f"{label} requires {key}")
        return None, None
    env_name = table[key]
    if not isinstance(env_name, str) or not env_name.strip():
        raise _config_error(f"{label}.{key} must be a non-empty string")
    resolved_value = environ.get(env_name)
    if not resolved_value:
        raise _config_error(f"{label}.{key}: environment variable {env_name} is required")
    return env_name, SecretValue(resolved_value)


def _resolve_academic_credentials(
    table: Mapping[str, object],
    registration: AcademicProviderRegistration | OAResolverRegistration,
    options: Mapping[str, object],
    environ: Mapping[str, str],
    *,
    label: str,
    enabled: bool,
) -> tuple[ResolvedCredential, ...]:
    raw_members = table.get("credentials", [])
    if not isinstance(raw_members, list) or (enabled and not raw_members):
        raise _config_error(f"{label}.credentials must be a non-empty array of tables when enabled")
    credentials: list[ResolvedCredential] = []
    for index, raw_member in enumerate(raw_members):
        member_label = f"{label}.credentials[{index}]"
        member = _require_mapping(raw_member, member_label)
        overrides = {
            key: value for key, value in member.items() if key not in _ACADEMIC_CREDENTIAL_KEYS
        }
        if set(overrides) - registration.credential_option_keys:
            raise _config_error(f"{member_label} contains an unknown credential option")
        capacity, rate_policy = _resolve_credential_limits(member, member_label)
        effective = {**options, **overrides}
        _validate_academic_options(registration.name, registration, effective, label=member_label)
        values: dict[str, tuple[str | None, SecretValue | None]] = {}
        for key, requirement in (
            ("api_key_env", registration.authentication),
            ("contact_email_env", registration.contact),
        ):
            if enabled:
                values[key] = _resolve_environment_value(
                    member, key=key, requirement=requirement, label=member_label, environ=environ
                )
            elif key in member:
                if requirement == "none":
                    raise _config_error(f"{member_label} does not accept {key}")
                _required_string(member, key, member_label)
        if not enabled:
            continue
        auth_env, auth_value = values["api_key_env"]
        if isinstance(registration, AcademicProviderRegistration) and registration.validate_config:
            try:
                registration.validate_config(effective, auth_value is not None)
            except ConfigFailure as exc:
                raise _config_error(f"{member_label}: {exc.message}") from exc
        contact_env, contact_value = values["contact_email_env"]
        credentials.append(
            ResolvedCredential(
                options=effective,
                api_key_env=auth_env,
                api_key=auth_value,
                contact_email_env=contact_env,
                contact_email=contact_value,
                max_concurrency=capacity,
                rate_policy=rate_policy,
            )
        )
    return tuple(credentials)


def _resolve_academic_entry(
    table: Mapping[str, object],
    registration: AcademicProviderRegistration | OAResolverRegistration,
    environ: Mapping[str, str],
    label: str,
) -> tuple[
    bool,
    bool,
    dict[str, object],
    tuple[ResolvedCredential, ...],
    CredentialStrategy,
    Mapping[str, NativeOptions],
]:
    for key in table:
        if key in _ACADEMIC_LEGACY_KEYS:
            raise _config_error(f"{label}.{key} was removed; move it into credentials")
    enabled = _enabled(table, label)
    use_proxy = _resolve_use_proxy(table, label)
    strategy = _resolve_credential_strategy(table, label)
    extra_body = _resolve_extra_body(table, label, registration)
    if enabled and isinstance(registration, AcademicProviderRegistration):
        _require_search_defaults(label, registration.operation_policies.get("search"), extra_body)
    raw_options = {key: value for key, value in table.items() if key not in _ACADEMIC_SHARED_KEYS}
    options = dict(raw_options)
    _validate_academic_options(registration.name, registration, options, label=label)
    credentials = _resolve_academic_credentials(
        table, registration, raw_options, environ, label=label, enabled=enabled
    )
    _validate_transports(label, bind_endpoint_queries(registration, credentials), extra_body)
    return enabled, use_proxy, options, credentials, strategy, extra_body


def _reject_academic_default_limit(group: Mapping[str, object], label: str) -> None:
    if "default_max_concurrency" in group:
        raise _config_error(
            f"{label}.default_max_concurrency was removed; set max_concurrency in credentials"
        )


def resolve_academic_provider_config(
    data: Mapping[str, object],
    registry: AcademicProviderRegistry,
    environ: Mapping[str, str],
) -> ResolvedAcademicProviderGroup:
    group = _require_mapping(data.get("academic_providers", {}), "academic_providers")
    _reject_academic_default_limit(group, "academic_providers")
    providers: list[ResolvedAcademicProviderConfig] = []
    for name, raw_value in group.items():
        label = f"academic_providers.{name}"
        table = _require_mapping(raw_value, label)
        registration = registry.get(name)
        if registration is None:
            raise _config_error("unknown academic provider")
        enabled, use_proxy, options, credentials, strategy, extra_body = _resolve_academic_entry(
            table, registration, environ, label
        )
        providers.append(
            ResolvedAcademicProviderConfig(
                name=name,
                enabled=enabled,
                options=MappingProxyType(options),
                credentials=credentials,
                credential_strategy=strategy,
                use_proxy=use_proxy,
                extra_body=extra_body,
            )
        )
    return ResolvedAcademicProviderGroup(tuple(providers))


def resolve_oa_resolver_config(
    data: Mapping[str, object],
    registry: OAResolverRegistry,
    environ: Mapping[str, str],
) -> ResolvedOAResolverConfig | None:
    group = _require_mapping(data.get("oa_resolvers", {}), "oa_resolvers")
    _reject_academic_default_limit(group, "oa_resolvers")
    resolved: ResolvedOAResolverConfig | None = None
    for name, raw_value in group.items():
        label = f"oa_resolvers.{name}"
        table = _require_mapping(raw_value, label)
        registration = registry.get(name)
        if registration is None:
            raise _config_error("unknown OA resolver")
        enabled, use_proxy, options, credentials, strategy, extra_body = _resolve_academic_entry(
            table, registration, environ, label
        )
        if not enabled:
            continue
        if resolved is not None:
            raise _config_error("only one OA resolver may be enabled")
        defaults = extra_body.get("resolve")
        if defaults and registration.validate_defaults is not None:
            try:
                for member in credentials:
                    registration.validate_defaults(member.options, member.contact_email, defaults)
            except OptionError:
                raise _config_error(
                    f"Invalid provider options at {label}.extra_body.resolve"
                ) from None
        resolved = ResolvedOAResolverConfig(
            name=name,
            options=MappingProxyType(options),
            credentials=credentials,
            credential_strategy=strategy,
            use_proxy=use_proxy,
            extra_body=extra_body,
        )
    return resolved


@dataclass(frozen=True, slots=True)
class LLMProviderConfig:
    name: str
    protocol: str
    api_endpoint: str
    credentials: tuple[ResolvedCredential, ...]
    credential_strategy: CredentialStrategy = "round_robin"
    use_proxy: bool = True


FetchLLMStage = Literal["judge", "safety", "content_clean", "focus_summary"]


@dataclass(frozen=True, slots=True)
class ResolvedLLMInvocationPool:
    invocations: tuple[LLMInvocation, ...] = ()
    provider_strategy: Literal["round_robin", "fill_first"] = "round_robin"


@dataclass(frozen=True, slots=True)
class ResolvedLLMConfig:
    providers: tuple[LLMProviderConfig, ...]
    search_invocations: tuple[LLMInvocation, ...]
    public_pool: ResolvedLLMInvocationPool
    judge: ResolvedLLMInvocationPool
    safety: ResolvedLLMInvocationPool
    content_clean: ResolvedLLMInvocationPool
    focus_summary: ResolvedLLMInvocationPool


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
class ResolvedAgentConfig:
    providers: tuple[AgentProviderConfig, ...] = ()
    search_invocations: tuple[AgentInvocation, ...] = ()


@dataclass(frozen=True, slots=True)
class ResolvedInputLimits:
    llm_request_body_bytes: int = 131072
    agent_prompt_bytes: int = 98304


@dataclass(frozen=True, slots=True)
class ResolvedConfig:
    web: ResolvedWebProviderGroup
    llm: ResolvedLLMConfig
    retry: RetryPolicy
    academic: ResolvedAcademicProviderGroup = field(default_factory=ResolvedAcademicProviderGroup)
    oa_resolver: ResolvedOAResolverConfig | None = None
    agent: ResolvedAgentConfig = field(default_factory=ResolvedAgentConfig)
    input_limits: ResolvedInputLimits = ResolvedInputLimits()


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


def _search_aliases(
    data: Mapping[str, object], group: str
) -> Iterator[tuple[str, Mapping[str, object]]]:
    """Read only participating aliases, preserving their order and exact names."""
    providers = _require_mapping(data.get(group, {}), group)
    for name, table in providers.items():
        if isinstance(table, Mapping) and "search" in table:
            if not isinstance(name, str) or not name.strip():
                raise _config_error(f"{group} requires a non-empty provider name")
            yield name, table


def _llm_protocol_pair(table: Mapping[str, object], label: str) -> tuple[str, str]:
    protocol = _required_string(table, "protocol", label)
    endpoint = _required_string(table, "api_endpoint", label)
    if (protocol, endpoint) not in LLM_PROTOCOL_PAIRS:
        raise _config_error(f"{label}: unsupported LLM provider protocol/endpoint")
    return protocol, endpoint


def _llm_invocation(provider: str, entry: Mapping[str, object], path: str) -> LLMInvocation:
    model = _required_string(entry, "model", path)
    extra_body = _require_mapping(entry.get("extra_body", {}), f"{path}.extra_body")
    return LLMInvocation(provider, model, copy.deepcopy(dict(extra_body)))


def _llm_search_invocations(data: Mapping[str, object]) -> tuple[LLMInvocation, ...]:
    invocations: list[LLMInvocation] = []
    for name, table in _search_aliases(data, "llm_providers"):
        label = f"llm_providers.{name}"
        path = f"{label}.search"
        entry = _require_mapping(table["search"], path)
        _reject_removed_default_limit(entry, path)
        if set(entry) - {"model", "extra_body"}:
            raise _config_error(f"{path} contains unsupported fields")
        item = _llm_invocation(name, entry, path)
        protocol, endpoint = _llm_protocol_pair(table, label)
        error = search_llm_option_error(protocol, endpoint, item.extra_body)
        if error is not None:
            raise _config_error(f"{path}.extra_body.{error}")
        invocations.append(item)
    return tuple(invocations)


def _agent_harness(table: Mapping[str, object], label: str) -> str:
    harness = _required_string(table, "harness", label)
    if harness != "antigravity":
        raise _config_error(f"{label}.harness must be antigravity")
    return harness


def _agent_search_model(entry: Mapping[str, object], path: str) -> str | None:
    if "model" not in entry:
        return None
    model = _required_string(entry, "model", path)
    if not is_safe_agent_model(model):
        raise _config_error(f"{path}.model must be a safe model argument")
    return model


def _agent_search_invocations(data: Mapping[str, object]) -> tuple[AgentInvocation, ...]:
    invocations: list[AgentInvocation] = []
    for name, table in _search_aliases(data, "agent_providers"):
        label = f"agent_providers.{name}"
        path = f"{label}.search"
        entry = _require_mapping(table["search"], path)
        _reject_removed_default_limit(entry, path)
        if set(entry) - {"model"}:
            raise _config_error(f"{path} contains unsupported fields")
        _agent_harness(table, label)
        invocations.append(AgentInvocation(name, _agent_search_model(entry, path)))
    return tuple(invocations)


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


def _resolve_referenced_llm_providers(
    llm_table: Mapping[str, object],
    referenced: Mapping[str, str],
    environ: Mapping[str, str],
) -> tuple[LLMProviderConfig, ...]:
    providers: list[LLMProviderConfig] = []
    for name, raw_value in llm_table.items():
        label = f"llm_providers.{name}"
        if isinstance(raw_value, Mapping):
            for key in raw_value:
                if key in _ACADEMIC_LEGACY_KEYS | {"api_key", "contact_email", "secret"}:
                    raise _config_error(f"{label}.{key} was removed; move it into credentials")
        if name not in referenced:
            continue
        table = _require_mapping(raw_value, f"llm_providers.{name}")
        if set(table) - {
            "protocol",
            "api_endpoint",
            "search",
            "use_proxy",
            "credentials",
            "credential_strategy",
        }:
            raise _config_error(f"{label} contains an unknown provider option")
        use_proxy = _resolve_use_proxy(table, f"llm_providers.{name}")
        protocol, endpoint = _llm_protocol_pair(table, label)
        raw_members = table.get("credentials")
        if not isinstance(raw_members, list) or not raw_members:
            raise _config_error(
                f"llm_providers.{name}.credentials must be a non-empty array of tables"
            )
        credentials: list[ResolvedCredential] = []
        for index, raw_member in enumerate(raw_members):
            label = f"llm_providers.{name}.credentials[{index}]"
            member = _require_mapping(raw_member, label)
            _reject_removed_default_limit(member, label)
            if set(member) - (_WEB_CREDENTIAL_KEYS | {"api_url"}):
                raise _config_error(f"{label} contains an unknown credential option")
            api_url = _required_string(member, "api_url", label)
            auth_env, auth_value = _resolve_environment_value(
                member, key="api_key_env", requirement="required", label=label, environ=environ
            )
            capacity, rate_policy = _resolve_credential_limits(member, label)
            credentials.append(
                ResolvedCredential(
                    options={"api_url": api_url},
                    api_key_env=auth_env,
                    api_key=auth_value,
                    max_concurrency=capacity,
                    rate_policy=rate_policy,
                )
            )
        providers.append(
            LLMProviderConfig(
                name=name,
                protocol=protocol,
                api_endpoint=endpoint,
                credentials=tuple(credentials),
                credential_strategy=_resolve_credential_strategy(table, f"llm_providers.{name}"),
                use_proxy=use_proxy,
            )
        )

    configured = {provider.name for provider in providers}
    for name, path in referenced.items():
        if name not in configured:
            raise _config_error(f"{path}: unknown referenced LLM provider")
    return tuple(providers)


def _reject_legacy_search(data: Mapping[str, object], family: str) -> None:
    key = f"search_{family}"
    if key in data:
        raise _config_error(
            f"{key}.providers was removed. Choose one complete default per alias in "
            f"{family}_providers.<alias>.search and request multiple invocations explicitly."
        )


def resolve_llm_config(
    data: Mapping[str, object],
    environ: Mapping[str, str],
) -> ResolvedLLMConfig:
    if "global_default_llm" in data:
        raise _config_error(
            "global_default_llm was removed; use llm_providers.<alias>.search and "
            "fetch_llm pools. See README.md#fetch-llm-configuration-migration"
        )
    _reject_legacy_search(data, "llm")
    llm_table = _require_mapping(data.get("llm_providers", {}), "llm_providers")
    if "default_max_concurrency" in llm_table:
        raise _config_error(
            "llm_providers.default_max_concurrency was removed; set max_concurrency in credentials"
        )
    fetch_table = _fetch_table(data.get("fetch_llm", {}), "fetch_llm")
    stage_tables = {
        name: _fetch_table(fetch_table.get(name, {}), f"fetch_llm.{name}")
        for name in ("judge", "safety", "content_clean", "focus_summary")
    }
    search_invocations = _llm_search_invocations(data)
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
    invocations_by_path = {
        "fetch_llm": public_pool.invocations,
        **{f"fetch_llm.{name}": pool.invocations for name, pool in stages.items()},
    }
    referenced = {
        item.provider: f"{path}.providers[{index}].provider"
        for path, entries in invocations_by_path.items()
        for index, item in enumerate(entries)
    }
    for item in search_invocations:
        referenced[item.provider] = f"llm_providers.{item.provider}.search"
    providers = _resolve_referenced_llm_providers(llm_table, referenced, environ)
    by_name = {provider.name: provider for provider in providers}
    for path, entries in invocations_by_path.items():
        for index, item in enumerate(entries):
            provider = by_name[item.provider]
            error = native_llm_option_error(
                provider.protocol, provider.api_endpoint, item.extra_body
            )
            if error is not None:
                raise _config_error(f"{path}.providers[{index}].extra_body.{error}")
    return ResolvedLLMConfig(
        providers=providers,
        search_invocations=search_invocations,
        public_pool=public_pool,
        judge=stages["judge"],
        safety=stages["safety"],
        content_clean=stages["content_clean"],
        focus_summary=stages["focus_summary"],
    )


def _positive_float(value: object, label: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not math.isfinite(value)
        or value <= 0
    ):
        raise _config_error(f"{label} must be a positive number")
    return float(value)


def resolve_agent_config(data: Mapping[str, object]) -> ResolvedAgentConfig:
    _reject_legacy_search(data, "agent")
    group = _require_mapping(data.get("agent_providers", {}), "agent_providers")
    if "default_max_concurrency" in group:
        raise _config_error(
            "agent_providers.default_max_concurrency was removed; set max_concurrency on each alias"
        )
    invocations = _agent_search_invocations(data)
    referenced = {invocation.provider for invocation in invocations}
    providers: list[AgentProviderConfig] = []
    for name, raw_table in group.items():
        label = f"agent_providers.{name}"
        if isinstance(raw_table, Mapping):
            if "default_max_concurrency" in raw_table:
                raise _config_error(
                    f"{label}.default_max_concurrency was removed; set max_concurrency on the alias"
                )
            for key in raw_table:
                if key in {
                    "credentials",
                    "credential_strategy",
                    "api_url",
                    "api_key_env",
                    "api_key",
                    "contact_email_env",
                    "contact_email",
                    "secret",
                }:
                    raise _config_error(f"{label}.{key} is not supported for CLI Agent providers")
        if name not in referenced:
            continue
        table = _require_mapping(raw_table, label)
        if set(table) - {
            "harness",
            "search",
            "command",
            "max_concurrency",
            "rate_limits",
            "min_interval_seconds",
            "timeout_seconds",
            "pass_env",
        }:
            raise _config_error(f"{label} contains unsupported fields")
        harness = _agent_harness(table, label)
        command = _required_string(table, "command", label) if "command" in table else "agy"
        if (
            command != command.strip()
            or any(ord(character) < 32 or ord(character) == 127 for character in command)
            or any(character in command for character in "|&;<>`$()")
            or re.search(r"(?:^|\s)-", command)
            or ("/" not in command and any(character.isspace() for character in command))
        ):
            raise _config_error(
                f"{label}.command must be one executable name or path without flags"
            )
        timeout_value = table.get("timeout_seconds", 300)
        timeout = _positive_float(timeout_value, f"{label}.timeout_seconds")
        pass_env = table.get("pass_env", [])
        if not isinstance(pass_env, list) or not all(
            isinstance(item, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", item)
            for item in pass_env
        ):
            raise _config_error(f"{label}.pass_env must be an array of environment variable names")
        capacity, rate_policy = _resolve_credential_limits(table, label)
        providers.append(
            AgentProviderConfig(
                name=name,
                harness=harness,
                command=command,
                max_concurrency=capacity,
                rate_policy=rate_policy,
                timeout_seconds=timeout,
                pass_env=tuple(pass_env),
            )
        )
    return ResolvedAgentConfig(tuple(providers), invocations)


def resolve_retry_policy(data: Mapping[str, object]) -> RetryPolicy:
    retry_table = _require_mapping(data.get("retry", {}), "retry")
    return RetryPolicy(
        max_attempts=_positive_int(retry_table.get("max_attempts", 3), "retry.max_attempts"),
        base_delay_seconds=_positive_float(
            retry_table.get("base_delay_seconds", 0.25),
            "retry.base_delay_seconds",
        ),
        max_delay_seconds=_positive_float(
            retry_table.get("max_delay_seconds", 2.0),
            "retry.max_delay_seconds",
        ),
        request_timeout_seconds=_positive_float(
            retry_table.get("request_timeout_seconds", 30.0),
            "retry.request_timeout_seconds",
        ),
    )


def _resolve_input_limits(data: Mapping[str, object]) -> ResolvedInputLimits:
    table = _require_mapping(data.get("input_limits", {}), "input_limits")
    if set(table) - {"llm_request_body_bytes", "agent_prompt_bytes"}:
        raise _config_error(
            "input_limits only accepts llm_request_body_bytes and agent_prompt_bytes"
        )
    return ResolvedInputLimits(
        llm_request_body_bytes=_positive_int(
            table.get("llm_request_body_bytes", 131072), "input_limits.llm_request_body_bytes"
        ),
        agent_prompt_bytes=_positive_int(
            table.get("agent_prompt_bytes", 98304), "input_limits.agent_prompt_bytes"
        ),
    )


def resolve_config(
    data: Mapping[str, object],
    registry: ProviderRegistry,
    environ: Mapping[str, str],
    *,
    academic_registry: AcademicProviderRegistry | None = None,
    oa_resolver_registry: OAResolverRegistry | None = None,
) -> ResolvedConfig:
    academic = (
        resolve_academic_provider_config(data, academic_registry, environ)
        if academic_registry is not None
        else ResolvedAcademicProviderGroup()
    )
    oa_resolver = (
        resolve_oa_resolver_config(data, oa_resolver_registry, environ)
        if oa_resolver_registry is not None
        else None
    )
    return ResolvedConfig(
        web=resolve_web_provider_config(data, registry, environ),
        llm=resolve_llm_config(data, environ),
        retry=resolve_retry_policy(data),
        academic=academic,
        oa_resolver=oa_resolver,
        agent=resolve_agent_config(data),
        input_limits=_resolve_input_limits(data),
    )


def load_toml(path: Path) -> dict[str, object]:
    try:
        with path.open("rb") as handle:
            return tomllib.load(handle)
    except (OSError, ValueError, RecursionError):
        # Parser exceptions may include raw TOML or invalid UTF-8 bytes.
        pass
    raise _config_error("failed to load config")
