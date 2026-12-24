"""Resolve Fetch order and processing pools against one set of declarations."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from ..contracts.instances import InstanceKey, ProviderDefinition
from ..provider_config import _config_error, _require_mapping
from ..providers.catalog import ANTIGRAVITY
from .declarations import ProviderDeclaration
from .migration import check_fetch_reference, check_processing_fields


def _reference_name(value: object, path: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _config_error(f"{path} must be a nonblank string")
    return value


def parse_instance_reference(raw: object, path: str) -> InstanceKey:
    """Decode an exact reference. Capability and activation depend on the caller."""
    row = _require_mapping(raw, path)
    if row.keys() - {"provider", "instance"}:
        raise _config_error(f"{path} only accepts provider and instance")
    return InstanceKey(
        _reference_name(row.get("provider"), f"{path}.provider"),
        _reference_name(row.get("instance"), f"{path}.instance"),
    )


def resolve_fetch_order(
    data: Mapping[str, object],
    declarations: tuple[ProviderDeclaration, ...],
    catalog: Mapping[str, ProviderDefinition],
) -> tuple[InstanceKey, ...]:
    fetch = _require_mapping(data.get("fetch", {}), "fetch")
    if fetch.keys() - {"order"}:
        raise _config_error("fetch only accepts order")
    order = fetch.get("order", [])
    if not isinstance(order, list):
        raise _config_error("fetch.order must be an array of tables")

    groups: dict[str, list[InstanceKey]] = {
        name: []
        for name, definition in catalog.items()
        if any("fetch" in endpoint.bindings for endpoint in definition.endpoints.values())
    }
    groups[ANTIGRAVITY] = []
    enabled: dict[InstanceKey, None] = {}
    for provider in declarations:
        if provider.kind == "llm":
            groups[provider.name] = []
        for item in provider.instances:
            if item.enabled and item.interface == "fetch":
                groups[provider.name].append(item.key)
                enabled[item.key] = None

    seen_groups: dict[str, str] = {}
    preferred: dict[InstanceKey, str] = {}
    for index, raw in enumerate(order):
        path = f"fetch.order[{index}]"
        check_fetch_reference(raw, path)
        if isinstance(raw, dict) and raw.keys() == {"provider"}:
            name = _reference_name(raw["provider"], f"{path}.provider")
            if name not in groups:
                raise _config_error(f"{path}.provider must name a Fetch provider")
            if name in seen_groups:
                raise _config_error(f"{path} duplicates {seen_groups[name]}")
            seen_groups[name] = path
            keys = groups[name]
        else:
            key = parse_instance_reference(raw, path)
            if key.provider not in groups:
                raise _config_error(f"{path}.provider must name a Fetch provider")
            if key not in enabled:
                raise _config_error(f"{path}.instance must name an enabled Fetch instance")
            keys = [key]
        for key in keys:
            if key in preferred:
                raise _config_error(f"{path} overlaps {preferred[key]}")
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
    table: Mapping[str, object], path: str, enabled: set[InstanceKey]
) -> ResolvedProcessingPool:
    check_processing_fields(table, path)
    allowed = {"provider_strategy", "providers"}
    if path == "fetch_llm":
        allowed.update(_STAGES)
    if table.keys() - allowed:
        raise _config_error(f"{path} only accepts {', '.join(sorted(allowed))}")
    strategy = table.get("provider_strategy", "round_robin")
    if strategy not in ("round_robin", "fill_first"):
        raise _config_error(f"{path}.provider_strategy must be round_robin or fill_first")
    entries = table.get("providers", [])
    if not isinstance(entries, list):
        raise _config_error(f"{path}.providers must be an array of tables")
    seen: dict[InstanceKey, str] = {}
    for index, entry in enumerate(entries):
        location = f"{path}.providers[{index}]"
        check_processing_fields(entry, location, entry=True)
        key = parse_instance_reference(entry, location)
        if key not in enabled:
            raise _config_error(f"{location} must reference an enabled LLM processing instance")
        if key in seen:
            raise _config_error(f"{location} duplicates {seen[key]}")
        seen[key] = location
    return ResolvedProcessingPool(tuple(seen), strategy)


def resolve_processing_pools(
    data: Mapping[str, object], declarations: tuple[ProviderDeclaration, ...]
) -> ResolvedFetchLLM:
    enabled = {
        item.key
        for provider in declarations
        if provider.kind == "llm"
        for item in provider.instances
        if item.enabled and item.interface == "processing"
    }
    table = _require_mapping(data.get("fetch_llm", {}), "fetch_llm")
    public_pool = _processing_pool(table, "fetch_llm", enabled)
    stages = {}
    for name in _STAGES:
        path = f"fetch_llm.{name}"
        stage = _require_mapping(table.get(name, {}), path)
        pool = _processing_pool(stage, path, enabled)
        if not pool.keys and not public_pool.keys:
            raise _config_error(
                f"{path} requires entries in {path}.providers or fetch_llm.providers"
            )
        stages[name] = pool
    return ResolvedFetchLLM(public_pool, **stages)
