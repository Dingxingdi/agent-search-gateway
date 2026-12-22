"""Ordered provider declarations shared by search and fetch."""

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Literal, cast

from .errors import ConfigFailure, ErrorCode
from .provider_options import (
    NativeOptions,
    OperationPolicy,
    OptionError,
    resolve_options,
    validate_native,
)
from .providers.academic.registry import AcademicProviderRegistry, OAResolverRegistry
from .providers.catalog import (
    ANTIGRAVITY,
    ProviderCapability,
    ProviderCatalog,
    ProviderInterface,
    build_provider_catalog,
    validate_custom_llm,
)
from .providers.registry import WEB_ENDPOINT_KEYS, ProviderRegistry

ProviderKind = Literal["native", "llm", "agent"]
CredentialStrategy = Literal["round_robin", "fill_first"]


@dataclass(frozen=True, slots=True)
class ResolvedInterface:
    capability: ProviderCapability | None
    _defaults: NativeOptions = field(default_factory=dict, repr=False)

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


@dataclass(frozen=True, slots=True)
class ProviderSet:
    providers: tuple[ResolvedProvider, ...]
    fetch_order: tuple[str, ...]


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


def _declaration(
    name: str, table: Mapping[str, object], catalog: ProviderCatalog
) -> ResolvedProvider:
    label = f"providers.{name}"
    kind = _provider_kind(name, table, catalog)
    capabilities = catalog.get(name, {})
    _check_keys(table, _provider_keys(kind, capabilities), label)

    interfaces = {}
    for key in _INTERFACES:
        if key not in table:
            continue
        path = f"{label}.{key}"
        entry = _require_mapping(table[key], path)
        enabled = _enabled(entry, path)
        if kind == "native":
            interface = _native_interface(entry, path, capabilities.get(key), enabled)
        else:
            fields = {"enabled", "model"}
            if kind == "llm":
                fields.add("extra_body")
            _check_keys(entry, fields, path)
            if key == "resolve" and (enabled or "model" in entry or "extra_body" in entry):
                raise _config_error(f"{path} is not supported")
            interface = ResolvedInterface(capabilities.get(key)) if enabled else None
        if interface is not None:
            interfaces[key] = interface
    return ResolvedProvider(
        name,
        kind,
        MappingProxyType(interfaces),
        _resolve_use_proxy(table, label),
        _resolve_credential_strategy(table, label),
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
    return ProviderSet(providers, _fetch_order(data, providers, catalog))
