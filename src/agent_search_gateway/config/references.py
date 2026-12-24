"""Expand fetch preferences against declared instances without activating providers."""

from collections.abc import Mapping

from ..contracts.instances import InstanceKey, ProviderDefinition
from ..provider_config import _config_error, _require_mapping
from ..providers.catalog import ANTIGRAVITY
from .declarations import ProviderDeclaration
from .migration import check_fetch_reference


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
