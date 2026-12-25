"""Ordered, immutable public Status snapshots shared across the wire."""

import json
from dataclasses import dataclass
from typing import Literal, TypeAlias

from .instances import PUBLIC_INTERFACES, PublicInterface
from .options import OptionError, strict_json_loads

PublicKind: TypeAlias = Literal["native", "llm", "agent"]


@dataclass(frozen=True, slots=True)
class PublicInstance:
    name: str
    interface: PublicInterface
    endpoint: str | None = None
    model: str | None = None

    def fields(self) -> dict[str, str]:
        fields: dict[str, str] = {"interface": self.interface}
        if self.endpoint is not None:
            fields["endpoint"] = self.endpoint
        if self.model is not None:
            fields["model"] = self.model
        return fields


@dataclass(frozen=True, slots=True)
class PublicProvider:
    name: str
    kind: PublicKind
    instances: tuple[PublicInstance, ...]


PublicInventory: TypeAlias = tuple[PublicProvider, ...]


def encode_inventory(inventory: PublicInventory) -> str:
    providers = {
        provider.name: {
            "type": provider.kind,
            "instances": {row.name: row.fields() for row in provider.instances},
        }
        for provider in inventory
    }
    return json.dumps({"running": True, "providers": providers}, separators=(",", ":"))


def _parse_instance(name: str, kind: PublicKind, row: object) -> PublicInstance | None:
    if not name.strip() or not isinstance(row, dict):
        return None
    interface = row.get("interface")
    if not isinstance(interface, str) or interface not in PUBLIC_INTERFACES:
        return None
    if kind == "agent" and row.keys() == {"interface"}:
        return PublicInstance(name, interface)
    required = "endpoint" if kind == "native" else "model"
    if row.keys() != {"interface", required}:
        return None
    value = row[required]
    if not isinstance(value, str) or not value.strip():
        return None
    return PublicInstance(name, interface, endpoint=row.get("endpoint"), model=row.get("model"))


def parse_inventory(text: str) -> PublicInventory | None:
    """Validate a complete daemon reply. An empty tuple is live, None is unavailable."""
    try:
        payload = strict_json_loads(text)
    except OptionError:
        return None
    if not isinstance(payload, dict) or payload.keys() != {"running", "providers"}:
        return None
    providers = payload["providers"]
    if payload["running"] is not True or not isinstance(providers, dict):
        return None

    result = []
    for name, provider in providers.items():
        if not name.strip() or ":" in name or not isinstance(provider, dict):
            return None
        if provider.keys() != {"type", "instances"}:
            return None
        kind = provider["type"]
        if kind not in ("native", "llm", "agent"):
            return None
        instances = provider["instances"]
        if not isinstance(instances, dict) or not instances:
            return None
        rows = []
        for instance, row in instances.items():
            parsed = _parse_instance(instance, kind, row)
            if parsed is None:
                return None
            rows.append(parsed)
        result.append(PublicProvider(name, kind, tuple(rows)))
    return tuple(result)
