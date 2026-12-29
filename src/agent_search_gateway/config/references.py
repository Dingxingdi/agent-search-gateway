"""Resolve Fetch order and processing pools against one set of declarations."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from ..contracts.instances import InstanceKey, ProviderDefinition
from .declarations import (
    ANTIGRAVITY,
    DeclarationFacts,
    InstanceFact,
    ProviderDeclaration,
    ResolvedInstance,
)
from .diagnostics import ConfigIssue, Validation
from .migration import check_fetch_reference, check_processing_fields
from .validation import _require_mapping


def parse_instance_reference(raw: object, path: str) -> InstanceKey:
    """Decode an exact reference. Capability and activation depend on the caller."""
    key = _reference(_require_mapping(raw, path), path, Validation("first"))
    assert isinstance(key, InstanceKey)
    return key


def _reference(
    row: Mapping[str, object], path: str, validation: Validation, *, allow_group: bool = False
) -> InstanceKey | str | None:
    fields = ("provider", "instance")
    explained = validation.explained.get(path, set())
    names = {}
    # Diagnose explicit fields in source order, then any required fields left out.
    missing = [field for field in fields if field not in row]
    for position, field in enumerate((*row, *missing)):
        if field in explained:
            continue
        if field not in fields:
            validation.unknown(path, position, fields)
            continue
        if field == "instance" and field in missing and (allow_group or "model" in explained):
            continue  # A removed inline model already explains the replacement reference.
        value = row.get(field)
        if isinstance(value, str) and value.strip():
            names[field] = value
        else:
            label = f"{path}.{field}"
            validation.add(ConfigIssue(label, "name", f"{label} must be a nonblank string"))
    if allow_group and "instance" not in row:
        return names.get("provider")
    if "provider" in names and "instance" in names:
        return InstanceKey(names["provider"], names["instance"])
    return None


def _target(
    key: InstanceKey, facts: DeclarationFacts
) -> ResolvedInstance | Literal["invalid"] | None:
    """Only a readable provider can establish that an exact target is missing (None)."""
    if not facts.providers_readable or key.provider in facts.unreadable_providers:
        return "invalid"
    row = facts.by_key.get(key)
    if row is None:
        return None
    return row.instance or "invalid"


def _resolved_facts(declarations: tuple[ProviderDeclaration, ...]) -> DeclarationFacts:
    """Index already validated declarations for standalone callers."""
    facts = DeclarationFacts(declarations)
    for provider in declarations:
        for item in provider.instances:
            facts.by_key[item.key] = InstanceFact(
                item.path, item.order, item.key, item.enabled, item.interface, item
            )
    return facts


def resolve_fetch_order(
    data: Mapping[str, object],
    declarations: tuple[ProviderDeclaration, ...],
    catalog: Mapping[str, ProviderDefinition],
) -> tuple[InstanceKey, ...]:
    order = validate_fetch_order(data, _resolved_facts(declarations), catalog, Validation("first"))
    assert order is not None
    return order


def _conflict(validation: Validation, path: str, first: str, offset: int | None = None) -> None:
    rule, verb = ("duplicate", "duplicates") if offset is None else ("overlap", "overlaps")
    validation.add(
        ConfigIssue(path, rule, f"{path} {verb} {first}", related=first), position=offset
    )


def validate_fetch_order(
    data: Mapping[str, object],
    facts: DeclarationFacts,
    catalog: Mapping[str, ProviderDefinition],
    validation: Validation,
) -> tuple[InstanceKey, ...] | None:
    before = validation.issue_count
    fetch = validation.check("fetch", "table", _require_mapping, data.get("fetch", {}), "fetch")
    if fetch is None:
        return None
    preferred: tuple[InstanceKey, ...] | None = None
    for position, field in enumerate(fetch):
        if field != "order":
            validation.unknown("fetch", position, {"order"})
        else:
            order = validation.table_array(fetch[field], "fetch.order")
            if order is not None:
                preferred = _fetch_preferences(order, facts, catalog, validation)
    if validation.issue_count != before:
        return None
    if preferred is None:
        return _fetch_preferences([], facts, catalog, validation)
    return preferred


def _fetch_preferences(
    order: list[object],
    facts: DeclarationFacts,
    catalog: Mapping[str, ProviderDefinition],
    validation: Validation,
) -> tuple[InstanceKey, ...]:
    groups: dict[str, list[InstanceKey]] = {
        name: []
        for name, definition in catalog.items()
        if any("fetch" in endpoint.bindings for endpoint in definition.endpoints.values())
    }
    groups[ANTIGRAVITY] = []
    enabled: dict[InstanceKey, None] = {}
    for provider in facts.providers:
        if provider.kind == "llm":
            groups[provider.name] = []
        for item in provider.instances:
            if item.enabled and item.interface == "fetch":
                groups[provider.name].append(item.key)
                enabled[item.key] = None

    seen: dict[str | InstanceKey, str] = {}
    preferred: dict[InstanceKey, str] = {}
    for index, raw in enumerate(order):
        path = f"fetch.order[{index}]"
        if isinstance(raw, str):
            validation.check(path, "removed", check_fetch_reference, raw, path)
            continue
        entry = validation.check(path, "table", _require_mapping, raw, path)
        if entry is None:
            continue
        reference = _reference(entry, path, validation, allow_group=True)
        if reference is None:
            continue
        if isinstance(reference, str):
            name = reference
            if not facts.providers_readable or name in facts.unreadable_providers:
                continue
        else:
            name = reference.provider
            if _target(reference, facts) == "invalid":
                continue
        if name not in groups:
            field = f"{path}.provider"
            validation.add(ConfigIssue(field, "provider", f"{field} must name a Fetch provider"))
            continue
        if isinstance(reference, str):
            keys = groups[name]
        elif reference in enabled:
            keys = [reference]
        else:
            field = f"{path}.instance"
            reason = f"{field} must name an enabled Fetch instance"
            validation.add(ConfigIssue(field, "instance", reason))
            continue
        if reference in seen:
            _conflict(validation, path, seen[reference])
            continue
        seen[reference] = path
        for offset, key in enumerate(keys):
            if key in preferred:
                _conflict(validation, path, preferred[key], offset)
            else:
                preferred[key] = path

    return (*preferred, *(key for key in enabled if key not in preferred))


@dataclass(frozen=True, slots=True)
class ResolvedProcessingPool:
    keys: tuple[InstanceKey, ...]
    provider_strategy: Literal["round_robin", "fill_first"] = "round_robin"


@dataclass(frozen=True, slots=True)
class ResolvedFetchLLM:
    public_pool: ResolvedProcessingPool
    judge: ResolvedProcessingPool
    safety: ResolvedProcessingPool
    content_clean: ResolvedProcessingPool
    focus_summary: ResolvedProcessingPool


_STAGES = ("judge", "safety", "content_clean", "focus_summary")


def _processing_pool(
    table: Mapping[str, object], path: str, facts: DeclarationFacts, validation: Validation
) -> ResolvedProcessingPool | None:
    before = validation.issue_count
    check_processing_fields(table, path, validation)
    allowed = {"provider_strategy", "providers"}
    if path == "fetch_llm":
        allowed.update(_STAGES)
    strategy: Literal["round_robin", "fill_first"] = "round_robin"
    keys: tuple[InstanceKey, ...] | None = ()
    for position, (field, value) in enumerate(table.items()):
        if field == "provider_strategy":
            if value == "round_robin":
                strategy = "round_robin"
            elif value == "fill_first":
                strategy = "fill_first"
            else:
                label = f"{path}.provider_strategy"
                reason = f"{label} must be round_robin or fill_first"
                validation.add(ConfigIssue(label, "strategy", reason))
        elif field == "providers":
            keys = _processing_entries(value, f"{path}.providers", facts, validation)
        elif field not in allowed and field not in validation.explained.get(path, set()):
            validation.unknown(path, position, allowed)
    if keys is None or validation.issue_count != before:
        return None
    return ResolvedProcessingPool(keys, strategy)


def _processing_entries(
    raw: object, path: str, facts: DeclarationFacts, validation: Validation
) -> tuple[InstanceKey, ...] | None:
    entries = validation.table_array(raw, path)
    if entries is None:
        return None
    valid = True
    seen: dict[InstanceKey, str] = {}
    for index, item in enumerate(entries):
        location = f"{path}[{index}]"
        entry = validation.check(location, "table", _require_mapping, item, location)
        if entry is None:
            continue
        check_processing_fields(entry, location, validation, entry=True)
        key = _reference(entry, location, validation)
        if not isinstance(key, InstanceKey):
            continue
        instance = _target(key, facts)
        if instance == "invalid":
            valid = False
            continue
        if not (
            instance
            and instance.kind == "llm"
            and instance.enabled
            and instance.interface == "processing"
        ):
            reason = f"{location} must reference an enabled LLM processing instance"
            validation.add(ConfigIssue(location, "processing", reason))
            continue
        if key in seen:
            _conflict(validation, location, seen[key])
            continue
        seen[key] = location
    return tuple(seen) if valid else None


def resolve_processing_pools(
    data: Mapping[str, object], declarations: tuple[ProviderDeclaration, ...]
) -> ResolvedFetchLLM:
    pools = validate_processing_pools(data, _resolved_facts(declarations), Validation("first"))
    assert pools is not None
    return pools


def validate_processing_pools(
    data: Mapping[str, object], facts: DeclarationFacts, validation: Validation
) -> ResolvedFetchLLM | None:
    table = validation.check(
        "fetch_llm", "table", _require_mapping, data.get("fetch_llm", {}), "fetch_llm"
    )
    if table is None:
        return None
    public_pool = _processing_pool(table, "fetch_llm", facts, validation)
    stages = {}
    for name in _STAGES:
        path = f"fetch_llm.{name}"
        stage = validation.check(path, "table", _require_mapping, table.get(name, {}), path)
        if stage is None:
            continue
        pool = _processing_pool(stage, path, facts, validation)
        if pool is None:
            continue
        if not pool.keys and public_pool is not None and not public_pool.keys:
            reason = f"{path} requires entries in {path}.providers or fetch_llm.providers"
            validation.add(ConfigIssue(path, "coverage", reason))
            continue
        stages[name] = pool
    if public_pool is None or len(stages) != len(_STAGES):
        return None
    return ResolvedFetchLLM(public_pool, **stages)
