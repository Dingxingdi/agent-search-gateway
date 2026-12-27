"""Pure, ordered provider declarations, including disabled instances."""

import re
from collections.abc import Iterable, Iterator, Mapping
from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import Literal, cast

from ..contracts.execution import AgentInvocation, LLMInvocation
from ..contracts.instances import (
    PUBLIC_INTERFACES,
    EndpointBinding,
    EndpointDefinition,
    InstanceKey,
    NativeInterface,
    ProviderDefinition,
)
from ..contracts.options import (
    NativeOptions,
    OperationPolicy,
    OptionError,
    resolve_options,
    validate_native,
    validate_provider_fields,
)
from ..credentials.rate_limit import ResolvedRatePolicy
from ..providers.agent.options import is_safe_agent_command, is_safe_agent_model
from ..providers.llm.options import LLM_PROTOCOL_PAIRS, llm_policy, search_llm_option_error
from .migration import (
    _check_credential_field,
    check_generated_table,
    check_llm_migration,
    check_native_migration,
    check_native_row,
    check_native_table,
    check_roots,
    check_setting_locations,
)
from .validation import (
    _CONNECTION_FIELDS,
    _LIMIT_FIELDS,
    _check_keys,
    _config_error,
    _positive_float,
    _require_mapping,
    _required_string,
    _resolve_credential_limits,
)

ANTIGRAVITY = "antigravity"
ProviderKind = Literal["native", "llm", "agent"]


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
class ResolvedInstance:
    key: InstanceKey
    endpoint: str | None
    interface: NativeInterface | Literal["processing"]
    order: int
    enabled: bool
    path: str
    binding: EndpointBinding | type[LLMInvocation] | type[AgentInvocation]
    policy: OperationPolicy | None
    _defaults: NativeOptions = field(repr=False)
    kind: ProviderKind = "native"
    model: str | None = field(default=None, repr=False)
    protocol: str | None = None

    @property
    def invocation(self) -> LLMInvocation | AgentInvocation | None:
        """Bind a fresh invocation to the configured model and owned defaults."""
        if not self.enabled:
            return None
        if self.binding is LLMInvocation:
            assert self.model is not None
            return LLMInvocation(self.key.provider, self.model, self.defaults)
        if self.binding is AgentInvocation:
            return AgentInvocation(self.key.provider, self.model)
        return None

    @property
    def defaults(self) -> NativeOptions:
        return deepcopy(self._defaults)


@dataclass(frozen=True, slots=True)
class ProviderDeclaration:
    name: str
    instances: tuple[ResolvedInstance, ...]
    kind: ProviderKind = "native"
    protocol: str | None = None
    api_endpoint: str | None = None
    agent: AgentProviderConfig | None = field(default=None, repr=False)

    @property
    def active(self) -> bool:
        return any(instance.enabled for instance in self.instances)


def _enabled(table: Mapping[str, object], label: str, *, default: bool = False) -> bool:
    value = table.get("enabled", default)
    if not isinstance(value, bool):
        raise _config_error(f"{label}.enabled must be a boolean")
    return value


def _config_policy(policy: OperationPolicy) -> OperationPolicy:
    """Validate supplied fields even on disabled operations. Check required keys at activation."""
    return replace(policy, required_defaults=()) if policy.required_defaults else policy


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


def _llm_protocol_pair(
    table: Mapping[str, object], label: str, *, endpoint_key: str = "endpoint"
) -> tuple[str, str]:
    protocol = _required_string(table, "protocol", label)
    endpoint = _required_string(table, endpoint_key, label)
    if (protocol, endpoint) not in LLM_PROTOCOL_PAIRS:
        raise _config_error(
            f"{label}.protocol / {label}.{endpoint_key}: unsupported LLM provider protocol/endpoint"
        )
    return protocol, endpoint


def _provider_kind(
    name: str, table: Mapping[str, object], catalog: Mapping[str, ProviderDefinition]
) -> ProviderKind:
    if name == ANTIGRAVITY or name in catalog:
        if "type" in table:
            raise _config_error(f"providers.{name} is reserved for a built-in provider")
        return "agent" if name == ANTIGRAVITY else "native"
    if not name.strip() or ":" in name:
        raise _config_error("Custom provider name must be non-empty and contain no colon")
    if table.get("type") != "llm":
        raise _config_error(f'providers.{name}.type must be "llm"')
    return "llm"


def _provider_settings(kind: ProviderKind) -> set[str]:
    if kind == "agent":
        return {"command", "timeout_seconds", "pass_env"} | _LIMIT_FIELDS
    allowed = _CONNECTION_FIELDS.copy()
    if kind == "llm":
        allowed.add("type")
    return allowed


def _instance_key(
    provider: str, name: object, path: str, sources: dict[InstanceKey, str]
) -> InstanceKey:
    if not isinstance(name, str) or not name.strip():
        raise _config_error(f"{path}.name must be a nonblank string")
    key = InstanceKey(provider, name)
    if key in sources:
        raise _config_error(
            f"{path} duplicates {sources[key]}. Set a unique name on one of the instances."
        )
    sources[key] = path
    return key


def _provider_tables(
    data: Mapping[str, object],
    catalog: Mapping[str, ProviderDefinition],
    *,
    explicit_instances: bool = False,
) -> Iterator[tuple[str, Mapping[str, object], ProviderKind]]:
    check_roots(data, explicit_instances=explicit_instances)
    providers = _require_mapping(data.get("providers", {}), "providers")
    for index, (name, raw) in enumerate(providers.items()):
        if (
            name not in catalog
            and name != ANTIGRAVITY
            and (not isinstance(raw, dict) or raw.get("type") != "llm")
        ):
            raise _config_error(f'providers[{index}] must be a known provider or type "llm"')
        table = _require_mapping(raw, f"providers.{name}")
        kind = _provider_kind(name, table, catalog)
        yield name, table, kind


def _instance_entries(
    table: Mapping[str, object], label: str
) -> Iterator[tuple[int, str, Mapping[str, object]]]:
    rows = table.get("instances", [])
    if not isinstance(rows, list):
        raise _config_error(f"{label}.instances must be an array. Use [[{label}.instances]].")
    for index, raw in enumerate(rows):
        path = f"{label}.instances[{index}]"
        yield index, path, _require_mapping(raw, path)


@dataclass(frozen=True, slots=True)
class _InstanceRow:
    key: InstanceKey
    interface: str
    order: int
    path: str
    enabled: bool
    fields: Mapping[str, object] = field(repr=False)


def parse_instance_tables(
    data: Mapping[str, object], catalog: Mapping[str, ProviderDefinition]
) -> tuple[ProviderDeclaration, ...]:
    """Validate every explicit declaration before checking activation requirements."""
    providers: list[ProviderDeclaration] = []
    tables = tuple(_provider_tables(data, catalog, explicit_instances=True))
    for name, table, kind in tables:
        label = f"providers.{name}"
        if kind == "native":
            check_native_migration(table, label, catalog[name])
        else:
            check_generated_table(table, label)
            if kind == "llm":
                check_llm_migration(table, label)

    for name, table, kind in tables:
        settings = _provider_settings(kind)
        if kind == "native":
            settings.update(catalog[name].allowed_config_keys)
        check_setting_locations(table, f"providers.{name}", settings, agent=kind == "agent")

    for name, table, kind in tables:
        label = f"providers.{name}"
        sources: dict[InstanceKey, str] = {}
        rows = []
        for index, path, row in _instance_entries(table, label):
            key = _instance_key(name, row.get("name"), path, sources)
            interface = _required_string(row, "interface", path)
            enabled = _enabled(row, path, default=True)
            rows.append(_InstanceRow(key, interface, index, path, enabled, row))
        agent = None
        if kind == "native":
            instances = tuple(_native_instance(entry, catalog[name]) for entry in rows)
        elif kind == "llm":
            instances = tuple(_llm_instance(entry) for entry in rows)
        else:
            agent = _agent_provider(name, table, label)
            instances = tuple(_agent_instance(entry) for entry in rows)
        providers.append(ProviderDeclaration(name, instances, kind=kind, agent=agent))
    _validate_activation(providers)
    check_unique_resolver(providers)
    return tuple(providers)


def check_unique_resolver(declarations: Iterable[ProviderDeclaration]) -> None:
    resolvers = [
        item.path
        for provider in declarations
        for item in provider.instances
        if item.enabled and item.interface == "resolve"
    ]
    if len(resolvers) > 1:
        raise _config_error(
            f"{resolvers[1]} conflicts with {resolvers[0]}. Only one OA resolver may be enabled."
        )


def _agent_instance(row: _InstanceRow) -> ResolvedInstance:
    _check_keys(row.fields, {"name", "interface", "enabled", "model"}, row.path)
    if row.interface not in PUBLIC_INTERFACES:
        raise _config_error(f"{row.path}.interface must be one of {', '.join(PUBLIC_INTERFACES)}")
    return ResolvedInstance(
        key=row.key,
        kind="agent",
        endpoint=None,
        interface=cast(NativeInterface, row.interface),
        order=row.order,
        enabled=row.enabled,
        path=row.path,
        binding=AgentInvocation,
        policy=None,
        model=_agent_model(row.fields, row.path),
        _defaults={},
    )


def _native_instance(row: _InstanceRow, definition: ProviderDefinition) -> ResolvedInstance:
    path = row.path
    _check_keys(row.fields, {"name", "interface", "enabled", "endpoint", "extra_body"}, path)
    endpoint = _required_string(row.fields, "endpoint", path)
    operation = definition.endpoints.get(endpoint)
    if operation is None:
        raise _config_error(f"{path}.endpoint must be one of {', '.join(definition.endpoints)}")
    return _bind_native(row, endpoint, operation)


def _bind_native(
    row: _InstanceRow, endpoint: str, operation: EndpointDefinition
) -> ResolvedInstance:
    path = row.path
    if row.interface not in operation.bindings:
        raise _config_error(f"{path}.interface must be one of {', '.join(operation.bindings)}")
    interface = cast(NativeInterface, row.interface)
    binding = operation.bindings[interface]
    policy = binding.policy
    defaults: NativeOptions = {}
    if "extra_body" in row.fields:
        if policy is None:
            raise _config_error(f"{path}.extra_body is not supported")
        defaults = _native_defaults(row.fields["extra_body"], policy, f"{path}.extra_body")
    return ResolvedInstance(
        key=row.key,
        endpoint=endpoint,
        interface=interface,
        order=row.order,
        enabled=row.enabled,
        path=path,
        binding=binding,
        policy=policy,
        _defaults=defaults,
    )


def _native_declaration(
    provider: str, table: Mapping[str, object], definition: ProviderDefinition
) -> ProviderDeclaration:
    label = f"providers.{provider}"
    check_native_table(table, label, definition)
    instances: list[ResolvedInstance] = []
    sources: dict[InstanceKey, str] = {}
    for endpoint, rows in table.items():
        operation = definition.endpoints.get(endpoint)
        if operation is None:
            continue  # Connection settings are resolved once per provider.
        if not isinstance(rows, list):
            raise _config_error(f"{label}.{endpoint} must be an array. Use [[{label}.{endpoint}]].")
        for index, raw in enumerate(rows):
            path = f"{label}.{endpoint}[{index}]"
            row = _require_mapping(raw, path)
            check_native_row(row, path, label, definition)
            key = _instance_key(provider, row.get("name", endpoint), path, sources)
            enabled = _enabled(row, path)
            requested = row.get("interface", operation.default_interface)
            if not isinstance(requested, str):
                raise _config_error(
                    f"{path}.interface must be one of {', '.join(operation.bindings)}"
                )
            entry = _InstanceRow(key, requested, len(instances), path, enabled, row)
            instances.append(_bind_native(entry, endpoint, operation))
    return ProviderDeclaration(provider, tuple(instances))


def _llm_defaults(row: Mapping[str, object], path: str, pair: tuple[str, str]) -> NativeOptions:
    try:
        defaults = validate_provider_fields(row.get("extra_body", {}))
    except OptionError:
        raise _config_error(f"Invalid provider options at {path}.extra_body") from None
    # Check supplied values now. Activation checks required fields after indexing every name.
    error = search_llm_option_error(*pair, defaults, require_defaults=False)
    if error:
        raise _config_error(f"{path}.extra_body.{error}")
    return defaults


def _llm_instance(row: _InstanceRow) -> ResolvedInstance:
    path = row.path
    fields = row.fields
    allowed = {"name", "interface", "enabled", "model", "protocol", "endpoint", "extra_body"}
    _check_keys(fields, allowed, path)
    interfaces = (*PUBLIC_INTERFACES, "processing")
    if row.interface not in interfaces:
        raise _config_error(f"{path}.interface must be one of {', '.join(interfaces)}")
    pair = _llm_protocol_pair(fields, path)
    model = _required_string(fields, "model", path) if "model" in fields else None
    return ResolvedInstance(
        key=row.key,
        kind="llm",
        protocol=pair[0],
        endpoint=pair[1],
        interface=cast(NativeInterface | Literal["processing"], row.interface),
        order=row.order,
        enabled=row.enabled,
        path=path,
        binding=LLMInvocation,
        policy=llm_policy(*pair),
        model=model,
        _defaults=_llm_defaults(fields, path, pair),
    )


def _generated_declaration(
    name: str, table: Mapping[str, object], kind: Literal["llm", "agent"]
) -> ProviderDeclaration:
    label = f"providers.{name}"
    check_generated_table(table, label)
    if kind == "llm":
        for field_name in table:
            _check_credential_field(field_name, label, label)
    settings = _provider_settings(kind)
    if kind == "llm":
        settings.update({"protocol", "api_endpoint"})
    _check_keys(table, settings | {"instances"}, label)
    pair = _llm_protocol_pair(table, label, endpoint_key="api_endpoint") if kind == "llm" else None
    agent = _agent_provider(name, table, label) if kind == "agent" else None
    policy = llm_policy(*pair) if pair else None
    allowed = {"name", "interface", "enabled", "model"}
    interfaces: tuple[str, ...] = PUBLIC_INTERFACES
    if pair:
        allowed.add("extra_body")
        interfaces = (*PUBLIC_INTERFACES, "processing")

    sources: dict[InstanceKey, str] = {}
    instances: list[ResolvedInstance] = []
    for index, path, row in _instance_entries(table, label):
        for field_name in row:
            if field_name in settings:
                raise _config_error(f"{path}.{field_name} belongs in {label}.")
            if pair:
                _check_credential_field(field_name, path, label)
        _check_keys(row, allowed, path)
        interface = row.get("interface", "web")
        if not isinstance(interface, str) or interface not in interfaces:
            raise _config_error(f"{path}.interface must be one of {', '.join(interfaces)}")
        key = _instance_key(name, row.get("name", interface), path, sources)
        enabled = _enabled(row, path)
        if pair:
            model = _required_string(row, "model", path) if "model" in row else None
            defaults = _llm_defaults(row, path, pair)
        else:
            model = _agent_model(row, path)
            defaults = {}
        instances.append(
            ResolvedInstance(
                key=key,
                kind=kind,
                protocol=pair[0] if pair else None,
                endpoint=pair[1] if pair else None,
                interface=cast(NativeInterface | Literal["processing"], interface),
                order=index,
                enabled=enabled,
                path=path,
                binding=LLMInvocation if pair else AgentInvocation,
                policy=policy,
                model=model,
                _defaults=defaults,
            )
        )
    return ProviderDeclaration(
        name,
        tuple(instances),
        kind,
        protocol=pair[0] if pair else None,
        api_endpoint=pair[1] if pair else None,
        agent=agent,
    )


def parse_declarations(
    data: Mapping[str, object], catalog: Mapping[str, ProviderDefinition]
) -> tuple[ProviderDeclaration, ...]:
    declarations = []
    for name, table, kind in _provider_tables(data, catalog):
        if kind == "native":
            declarations.append(_native_declaration(name, table, catalog[name]))
        else:
            declarations.append(_generated_declaration(name, table, kind))

    _validate_activation(declarations)
    return tuple(declarations)


def _validate_activation(declarations: Iterable[ProviderDeclaration]) -> None:
    for declaration in declarations:
        for instance in declaration.instances:
            if not instance.enabled:
                continue
            if instance.kind == "llm" and instance.model is None:
                raise _config_error(f"{instance.path}.model must be a non-empty string")
            _require_defaults(instance.policy, instance.defaults, f"{instance.path}.extra_body")
