"""Pure, ordered provider declarations, including disabled instances."""

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Literal, cast

from ..contracts.instances import EndpointBinding, InstanceKey, NativeInterface, ProviderDefinition
from ..contracts.options import NativeOptions, OperationPolicy
from ..provider_config import (
    _config_error,
    _enabled,
    _native_defaults,
    _require_defaults,
    _require_mapping,
)
from .migration import check_native_row, check_native_table, check_roots


@dataclass(frozen=True, slots=True)
class ResolvedInstance:
    key: InstanceKey
    endpoint: str
    interface: NativeInterface
    order: int
    enabled: bool
    path: str
    binding: EndpointBinding
    policy: OperationPolicy | None
    _defaults: NativeOptions = field(repr=False)
    kind: Literal["native"] = "native"
    model: str | None = None

    @property
    def defaults(self) -> NativeOptions:
        return deepcopy(self._defaults)


@dataclass(frozen=True, slots=True)
class ProviderDeclaration:
    name: str
    instances: tuple[ResolvedInstance, ...]
    kind: Literal["native"] = "native"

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


def parse_declarations(
    data: Mapping[str, object], catalog: Mapping[str, ProviderDefinition]
) -> tuple[ProviderDeclaration, ...]:
    check_roots(data)
    providers = _require_mapping(data.get("providers", {}), "providers")
    declarations = []
    for index, (name, raw) in enumerate(providers.items()):
        definition = catalog.get(name)
        if definition is None and name != "antigravity":
            raise _config_error(f'providers[{index}] must be a known Native provider or type "llm"')
        label = f"providers.{name}"
        table = _require_mapping(raw, label)
        if "type" in table:
            raise _config_error(f"{label} is reserved for a built-in provider")
        if definition is None:
            raise _config_error(f"Use [[{label}.instances]] for the built-in agent")
        declarations.append(_native_declaration(name, table, definition))

    for declaration in declarations:
        for instance in declaration.instances:
            if instance.enabled:
                _require_defaults(instance.policy, instance.defaults, f"{instance.path}.extra_body")
    return tuple(declarations)
