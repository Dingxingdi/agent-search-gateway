"""Pure, ordered provider declarations, including disabled instances."""

import re
from collections.abc import Iterator, Mapping
from copy import deepcopy
from dataclasses import dataclass, field, replace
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
    resolve_options,
    validate_provider_fields,
)
from ..credentials.rate_limit import ResolvedRatePolicy
from ..providers.agent.options import is_safe_agent_command, is_safe_agent_model
from ..providers.llm.options import LLM_PROTOCOL_PAIRS, llm_policy, search_llm_option_error
from ..providers.native.context_dev.search import valid_search_limit
from .diagnostics import ConfigIssue, Validation
from .migration import (
    check_generated_table,
    check_native_migration,
    check_removed_roots,
    check_setting_locations,
    check_unknown_roots,
    endpoint_replacement,
    is_context_search,
)
from .validation import (
    _CONNECTION_FIELDS,
    _LIMIT_FIELDS,
    _NATIVE_INSTANCE_FIELDS,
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
    agent: AgentProviderConfig | None = field(default=None, repr=False)

    @property
    def active(self) -> bool:
        return any(instance.enabled for instance in self.instances)


def _enabled(table: Mapping[str, object], label: str) -> bool:
    value = table.get("enabled", True)
    if not isinstance(value, bool):
        raise _config_error(f"{label}.enabled must be a boolean")
    return value


def _config_policy(policy: OperationPolicy) -> OperationPolicy:
    """Validate supplied fields even on disabled operations. Check required keys at activation."""
    return replace(policy, required_defaults=()) if policy.required_defaults else policy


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


def _provider_settings(kind: ProviderKind, definition: ProviderDefinition | None) -> set[str]:
    if kind == "agent":
        return {"command", "timeout_seconds", "pass_env"} | _LIMIT_FIELDS
    allowed = _CONNECTION_FIELDS.copy()
    if kind == "llm":
        allowed.add("type")
    elif definition is not None:
        allowed.update(definition.allowed_config_keys)
    return allowed


@dataclass(slots=True)
class InstanceFact:
    """Keep independently known fields, even when a row cannot be bound."""

    path: str
    order: int
    key: InstanceKey | None = None
    enabled: bool | None = None
    interface: NativeInterface | Literal["processing"] | None = None
    instance: ResolvedInstance | None = None


@dataclass(slots=True)
class DeclarationFacts:
    """Use by_key for exact references only after checking the parent was readable."""

    providers: tuple[ProviderDeclaration, ...] = ()
    rows: list[InstanceFact] = field(default_factory=list)
    # An enabled row can still require credentials even if its options prevent binding.
    enabled_providers: set[str] = field(default_factory=set)
    by_key: dict[InstanceKey, InstanceFact] = field(default_factory=dict)
    unreadable_providers: set[str] = field(default_factory=set, repr=False)
    providers_readable: bool = True


def _provider_kind(
    name: str, table: object, catalog: Mapping[str, ProviderDefinition]
) -> ProviderKind | None:
    if name == ANTIGRAVITY:
        return "agent"
    if name in catalog:
        return "native"
    if isinstance(table, dict) and table.get("type") == "llm" and name.strip() and ":" not in name:
        return "llm"
    return None


def check_migrations(
    data: Mapping[str, object],
    catalog: Mapping[str, ProviderDefinition],
    validation: Validation,
) -> dict[str, ProviderKind]:
    """Identify providers and diagnose migrations before ordinary configuration checks."""
    check_removed_roots(data, validation)
    providers = data.get("providers")
    kinds: dict[str, ProviderKind] = {}
    if isinstance(providers, dict):
        for name, raw in providers.items():
            kind = _provider_kind(name, raw, catalog)
            if kind is None:
                continue
            kinds[name] = kind
            if kind != "llm" and isinstance(raw, dict) and "type" in raw:
                label = f"providers.{name}"
                validation.explain(label, "type", f"{label} is reserved for a built-in provider")

        for name, kind in kinds.items():
            table = providers[name]
            if not isinstance(table, dict):
                continue
            label = f"providers.{name}"
            if kind == "native":
                check_native_migration(table, label, catalog[name], validation)
            else:
                check_generated_table(table, label, validation, llm=kind == "llm")
            settings = _provider_settings(kind, catalog.get(name))
            check_setting_locations(table, label, settings, validation, agent=kind == "agent")
    check_unknown_roots(data, validation)
    return kinds


def _provider_tables(
    data: Mapping[str, object],
    catalog: Mapping[str, ProviderDefinition],
    validation: Validation,
    facts: DeclarationFacts,
    kinds: Mapping[str, ProviderKind],
) -> Iterator[tuple[str, Mapping[str, object], ProviderKind]]:
    providers = validation.check(
        "providers", "table", _require_mapping, data.get("providers", {}), "providers"
    )
    if providers is None:
        facts.providers_readable = False
        return
    for index, (name, raw) in enumerate(providers.items()):
        if name == "default_max_concurrency" and not isinstance(raw, dict):
            continue  # Already diagnosed during root migration.
        label = f"providers.{name}"
        kind = kinds.get(name)
        if kind is None:
            path = f"providers[{index}]"
            if isinstance(raw, dict) and raw.get("type") == "llm":
                reason = "Custom provider name must be non-empty and contain no colon"
                validation.add(ConfigIssue(path, "provider_name", reason))
            else:
                reason = f'{path} must be a known provider or type "llm"'
                validation.add(ConfigIssue(path, "provider", reason))
            facts.unreadable_providers.add(name)
            continue
        table = validation.check(label, "table", _require_mapping, raw, label)
        if table is None:
            facts.unreadable_providers.add(name)
            continue
        settings = _provider_settings(kind, catalog.get(name))
        _check_keys(table, settings | {"instances"}, label, validation=validation)
        yield name, table, kind


def parse_declarations(
    data: Mapping[str, object], catalog: Mapping[str, ProviderDefinition]
) -> tuple[ProviderDeclaration, ...]:
    return validate_declarations(data, catalog, Validation("first")).providers


def validate_declarations(
    data: Mapping[str, object],
    catalog: Mapping[str, ProviderDefinition],
    validation: Validation,
) -> DeclarationFacts:
    kinds = check_migrations(data, catalog, validation)
    return validate_provider_tables(data, catalog, validation, kinds)


def validate_provider_tables(
    data: Mapping[str, object],
    catalog: Mapping[str, ProviderDefinition],
    validation: Validation,
    kinds: Mapping[str, ProviderKind],
) -> DeclarationFacts:
    """Validate explicit declarations after the migration scan."""
    facts = DeclarationFacts()
    providers = []
    for name, table, kind in _provider_tables(data, catalog, validation, facts, kinds):
        label = f"providers.{name}"
        agent = None
        if kind == "agent":
            agent = validation.check(label, "agent", _agent_provider, name, table, label)
        provider = ProviderDeclaration(name, (), kind, agent)
        providers.append(provider)
        rows = table.get("instances", [])
        if not isinstance(rows, list):
            reason = f"{label}.instances must be an array. Use [[{label}.instances]]."
            validation.add(ConfigIssue(f"{label}.instances", "array", reason))
            facts.unreadable_providers.add(name)
            continue
        for order, raw in enumerate(rows):
            path = f"{label}.instances[{order}]"
            row = InstanceFact(path, order)
            facts.rows.append(row)
            fields = validation.check(path, "table", _require_mapping, raw, path)
            if fields is not None:
                _validate_row(row, fields, provider, catalog.get(name), facts, validation)
                if row.enabled:
                    facts.enabled_providers.add(name)

    valid = _validate_activation(facts.rows, validation)
    facts.providers = tuple(
        replace(provider, instances=tuple(valid.get(provider.name, ()))) for provider in providers
    )
    return facts


def validate_public_capability(facts: DeclarationFacts, validation: Validation) -> None:
    """Only a complete gateway needs a public instance. Keep uncertain rows inconclusive."""
    if not facts.providers_readable or facts.unreadable_providers:
        return
    for row in facts.rows:
        if row.enabled is not False and (
            row.interface is None or row.interface in PUBLIC_INTERFACES
        ):
            return
    reason = "providers must include at least one enabled public instance (web, academic or fetch)"
    validation.add(ConfigIssue("providers", "public_instance", reason))


def _register_name(
    row: InstanceFact,
    name: object,
    provider: str,
    facts: DeclarationFacts,
    validation: Validation,
) -> None:
    path = f"{row.path}.name"
    if not isinstance(name, str) or not name.strip():
        validation.add(ConfigIssue(path, "name", f"{path} must be a nonblank string"))
        return
    row.key = InstanceKey(provider, name)
    first = facts.by_key.setdefault(row.key, row)
    if first is not row:
        first.instance = None
        validation.add(
            ConfigIssue(
                path,
                "duplicate",
                f"{row.path} duplicates an earlier instance",
                related=first.path,
                hint="Set a unique name on one of the instances.",
            )
        )


def _interface(
    value: object, path: str, allowed: tuple[str, ...], validation: Validation
) -> NativeInterface | Literal["processing"] | None:
    if not isinstance(value, str) or value not in allowed:
        reason = f"{path}.interface must be one of {', '.join(allowed)}"
        validation.add(ConfigIssue(f"{path}.interface", "interface", reason))
        return None
    return cast(NativeInterface | Literal["processing"], value)


def _llm_pair(
    fields: Mapping[str, object], label: str, path: str, validation: Validation
) -> tuple[str, str] | None:
    removed = validation.explained.get(label, set())
    protocol = endpoint = None
    if "protocol" in fields or "protocol" not in removed:
        protocol = validation.check(
            f"{path}.protocol", "protocol", _required_string, fields, "protocol", path
        )
    if "endpoint" in fields or (
        "api_endpoint" not in removed
        and "api_endpoint" not in validation.explained.get(path, set())
    ):
        endpoint = validation.check(
            f"{path}.endpoint", "endpoint", _required_string, fields, "endpoint", path
        )
    if protocol is None or endpoint is None:
        return None
    if (protocol, endpoint) not in LLM_PROTOCOL_PAIRS:
        reason = f"{path}.protocol / {path}.endpoint: unsupported LLM provider protocol/endpoint"
        validation.add(ConfigIssue(f"{path}.protocol", "protocol_pair", reason))
        return None
    return protocol, endpoint


def _native_binding(
    row: InstanceFact,
    fields: Mapping[str, object],
    definition: ProviderDefinition,
    validation: Validation,
) -> tuple[str, EndpointBinding] | None:
    endpoint = fields.get("endpoint")
    if not isinstance(endpoint, str) or endpoint not in definition.endpoints:
        if "endpoint" not in validation.explained.get(row.path, set()):
            path = f"{row.path}.endpoint"
            reason = f"{path} must be one of {', '.join(definition.endpoints)}"
            validation.add(ConfigIssue(path, "endpoint", reason))
        row.interface = _interface(
            fields.get("interface"), row.path, (*PUBLIC_INTERFACES, "resolve"), validation
        )
        return None
    bindings = definition.endpoints[endpoint].bindings
    interface = _interface(fields.get("interface"), row.path, tuple(bindings), validation)
    if interface is None:
        return None
    row.interface = interface
    return endpoint, bindings[cast(NativeInterface, interface)]


def _diagnostic_binding(
    fields: Mapping[str, object], definition: ProviderDefinition
) -> EndpointBinding | None:
    """Check options on an invalid row only when the intended operation is clear."""
    endpoint = fields.get("endpoint")
    if not isinstance(endpoint, str):
        return None
    target = endpoint_replacement(definition.name, endpoint) or endpoint
    operation = definition.endpoints.get(target)
    if operation is None:
        return None
    if len(operation.bindings) == 1:
        return operation.bindings[operation.default_interface]
    interface = fields.get("interface")
    for name, binding in operation.bindings.items():
        if name == interface:
            return binding
    return None


def _defaults(
    raw: object,
    path: str,
    policy: OperationPolicy | None,
    pair: tuple[str, str] | None,
    validation: Validation,
) -> NativeOptions:
    explained = validation.explained.get(path)
    if explained and isinstance(raw, dict):
        raw = {key: value for key, value in raw.items() if key not in explained}
    try:
        defaults = validate_provider_fields(raw)
        if pair is not None:
            error = search_llm_option_error(*pair, defaults, require_defaults=False)
            if error:
                validation.add(ConfigIssue(path, "llm_options", f"{path}.{error}"))
        elif policy is not None:
            resolve_options(_config_policy(policy), defaults, {})
        return defaults
    except OptionError:
        pass
    validation.add(ConfigIssue(path, "options", f"Invalid provider options at {path}"))
    return {}


def _validate_row(
    row: InstanceFact,
    fields: Mapping[str, object],
    provider: ProviderDeclaration,
    definition: ProviderDefinition | None,
    facts: DeclarationFacts,
    validation: Validation,
) -> None:
    path = row.path
    before = validation.issue_count
    _register_name(row, fields.get("name"), provider.name, facts, validation)
    row.enabled = validation.check(f"{path}.enabled", "enabled", _enabled, fields, path)
    binding: EndpointBinding | type[AgentInvocation] | type[LLMInvocation] | None = None
    endpoint = model = protocol = None
    policy = pair = None
    if provider.kind == "native":
        assert definition is not None
        _check_keys(fields, _NATIVE_INSTANCE_FIELDS, path, validation=validation)
        native = _native_binding(row, fields, definition, validation)
        if native is not None:
            endpoint, binding = native
            policy = binding.policy
    elif provider.kind == "agent":
        allowed = {"name", "interface", "enabled", "model"}
        _check_keys(fields, allowed, path, validation=validation)
        row.interface = _interface(fields.get("interface"), path, PUBLIC_INTERFACES, validation)
        model = validation.check(f"{path}.model", "model", _agent_model, fields, path)
        binding = AgentInvocation
    else:
        allowed = _NATIVE_INSTANCE_FIELDS | {"model", "protocol"}
        _check_keys(fields, allowed, path, validation=validation)
        row.interface = _interface(
            fields.get("interface"), path, (*PUBLIC_INTERFACES, "processing"), validation
        )
        pair = _llm_pair(fields, f"providers.{provider.name}", path, validation)
        if pair is not None:
            protocol, endpoint = pair
            policy = llm_policy(*pair)
            binding = LLMInvocation
        if "model" in fields:
            model = validation.check(
                f"{path}.model", "model", _required_string, fields, "model", path
            )

    defaults: NativeOptions = {}
    body = f"{path}.extra_body"
    if provider.kind != "agent" and "extra_body" in fields:
        option_binding = binding
        if provider.kind == "native" and binding is None:
            assert definition is not None
            option_binding = _diagnostic_binding(fields, definition)
            if option_binding is not None:
                policy = option_binding.policy
        if option_binding is not None and policy is None:
            validation.add(ConfigIssue(body, "unsupported", f"{body} is not supported"))
        else:
            raw = fields["extra_body"]
            if (
                provider.kind == "native"
                and is_context_search(provider.name, fields)
                and isinstance(raw, dict)
                and "limit" in raw
                and not valid_search_limit(raw["limit"])
            ):
                limit = f"{body}.limit"
                reason = f"{limit} must be an integer between 1 and 100"
                validation.add(ConfigIssue(limit, "options", reason))
                validation.explained.setdefault(body, set()).add("limit")
            defaults = _defaults(raw, body, policy, pair, validation)
    # Migration diagnostics were recorded before this row's local checks.
    if path in validation.explained or body in validation.explained:
        return
    if validation.issue_count != before:
        return
    if row.key is None or row.enabled is None or row.interface is None or binding is None:
        return
    row.instance = ResolvedInstance(
        key=row.key,
        kind=provider.kind,
        protocol=protocol,
        endpoint=endpoint,
        interface=row.interface,
        order=row.order,
        enabled=row.enabled,
        path=path,
        binding=binding,
        policy=policy,
        model=model,
        _defaults=defaults,
    )


def _validate_activation(
    rows: list[InstanceFact], validation: Validation
) -> dict[str, list[ResolvedInstance]]:
    """Defer required values until all explicit declarations have been checked."""
    valid: dict[str, list[ResolvedInstance]] = {}
    resolver = None
    for row in rows:
        instance = row.instance
        if instance is None:
            continue
        before = validation.issue_count
        if instance.enabled:
            if instance.kind == "llm" and instance.model is None:
                path = f"{row.path}.model"
                validation.add(ConfigIssue(path, "required", f"{path} must be a non-empty string"))
            if instance.policy is not None and instance.policy.required_defaults:
                defaults = instance.defaults
                for key in instance.policy.required_defaults:
                    if key not in defaults:
                        path = f"{row.path}.extra_body.{key}"
                        validation.add(ConfigIssue(path, "required", f"{path} is required"))
            if instance.interface == "resolve":
                if resolver is None:
                    resolver = row.path
                else:
                    reason = (
                        f"{row.path} conflicts with another resolver. "
                        "Only one OA resolver may be enabled."
                    )
                    validation.add(ConfigIssue(row.path, "resolver", reason, related=resolver))
        if validation.issue_count != before:
            row.instance = None
        else:
            valid.setdefault(instance.key.provider, []).append(instance)
    return valid
