"""Pure, ordered provider declarations, including disabled instances."""

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Literal, cast

from ..contracts.execution import AgentInvocation, LLMInvocation
from ..contracts.instances import (
    PUBLIC_INTERFACES,
    EndpointBinding,
    InstanceKey,
    NativeInterface,
    ProviderDefinition,
)
from ..contracts.options import (
    NativeOptions,
    OperationPolicy,
    OptionError,
    validate_provider_fields,
)
from ..provider_config import (
    AgentProviderConfig,
    ProviderKind,
    _agent_model,
    _agent_provider,
    _check_keys,
    _config_error,
    _enabled,
    _llm_protocol_pair,
    _native_defaults,
    _provider_kind,
    _provider_settings,
    _require_defaults,
    _require_mapping,
    _required_string,
)
from ..providers.catalog import ANTIGRAVITY
from ..providers.llm.options import llm_policy, search_llm_option_error
from .migration import _check_credential_field, check_native_row, check_native_table, check_roots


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
            if not isinstance(requested, str) or requested not in operation.bindings:
                raise _config_error(
                    f"{path}.interface must be one of {', '.join(operation.bindings)}"
                )
            interface = cast(NativeInterface, requested)
            binding = operation.bindings[interface]
            policy = binding.policy
            defaults: NativeOptions = {}
            if "extra_body" in row:
                if policy is None:
                    raise _config_error(f"{path}.extra_body is not supported")
                defaults = _native_defaults(row["extra_body"], policy, f"{path}.extra_body")
            instances.append(
                ResolvedInstance(
                    key=key,
                    endpoint=endpoint,
                    interface=interface,
                    order=len(instances),
                    enabled=enabled,
                    path=path,
                    binding=binding,
                    policy=policy,
                    _defaults=defaults,
                )
            )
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


def _generated_declaration(
    name: str, table: Mapping[str, object], kind: Literal["llm", "agent"]
) -> ProviderDeclaration:
    label = f"providers.{name}"
    for old in (*PUBLIC_INTERFACES, "resolve", "processing", "model", "extra_body"):
        if old in table:
            raise _config_error(f"{label}.{old} was removed. Use [[{label}.instances]].")
    if kind == "llm":
        for field_name in table:
            _check_credential_field(field_name, label, label)
    settings = _provider_settings(kind)
    _check_keys(table, settings | {"instances"}, label)
    pair = _llm_protocol_pair(table, label) if kind == "llm" else None
    agent = _agent_provider(name, table, label) if kind == "agent" else None
    policy = llm_policy(*pair) if pair else None
    allowed = {"name", "interface", "enabled", "model"}
    interfaces: tuple[str, ...] = PUBLIC_INTERFACES
    if pair:
        allowed.add("extra_body")
        interfaces = (*PUBLIC_INTERFACES, "processing")

    rows = table.get("instances", [])
    if not isinstance(rows, list):
        raise _config_error(f"{label}.instances must be an array. Use [[{label}.instances]].")
    sources: dict[InstanceKey, str] = {}
    instances: list[ResolvedInstance] = []
    for index, raw in enumerate(rows):
        path = f"{label}.instances[{index}]"
        row = _require_mapping(raw, path)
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
                endpoint=None,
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
    check_roots(data)
    providers = _require_mapping(data.get("providers", {}), "providers")
    declarations = []
    for index, (name, raw) in enumerate(providers.items()):
        if (
            name not in catalog
            and name != ANTIGRAVITY
            and (not isinstance(raw, dict) or raw.get("type") != "llm")
        ):
            raise _config_error(f'providers[{index}] must be a known provider or type "llm"')
        table = _require_mapping(raw, f"providers.{name}")
        kind = _provider_kind(name, table, catalog)
        if kind == "native":
            declarations.append(_native_declaration(name, table, catalog[name]))
        else:
            declarations.append(_generated_declaration(name, table, kind))

    for declaration in declarations:
        for instance in declaration.instances:
            if instance.enabled:
                if instance.kind == "llm" and instance.model is None:
                    raise _config_error(f"{instance.path}.model must be a non-empty string")
                _require_defaults(instance.policy, instance.defaults, f"{instance.path}.extra_body")
    return tuple(declarations)
