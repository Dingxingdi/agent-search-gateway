"""Ordered, immutable public Status snapshots shared across the wire."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, TypeAlias

from .execution import LLM_PROTOCOL_PAIRS
from .instances import PUBLIC_INTERFACES, PublicInterface
from .options import OptionError, strict_json_loads

PublicKind: TypeAlias = Literal["native", "llm", "agent"]


@dataclass(frozen=True, slots=True)
class PublicInstance:
    name: str
    interface: PublicInterface
    endpoint: str | None = None
    model: str | None = None
    protocol: str | None = None

    def fields(self) -> dict[str, str]:
        fields: dict[str, str] = {"interface": self.interface}
        if self.protocol is not None:
            fields["protocol"] = self.protocol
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


def _valid_fields(kind: PublicKind, fields: Mapping[str, object]) -> bool:
    if any(not isinstance(value, str) or not value.strip() for value in fields.values()):
        return False
    if fields.get("interface") not in PUBLIC_INTERFACES:
        return False
    if kind == "native":
        return fields.keys() == {"interface", "endpoint"}
    if kind == "llm":
        return (
            fields.keys() == {"interface", "protocol", "endpoint", "model"}
            and (fields["protocol"], fields["endpoint"]) in LLM_PROTOCOL_PAIRS
        )
    return kind == "agent" and fields.keys() in ({"interface"}, {"interface", "model"})


def encode_inventory(inventory: PublicInventory) -> str:
    providers: dict[str, object] = {}
    for provider in inventory:
        if provider.name in providers:
            raise ValueError("duplicate public provider")
        if not provider.name.strip() or ":" in provider.name or not provider.instances:
            raise ValueError("invalid public provider")
        instances: dict[str, dict[str, str]] = {}
        for row in provider.instances:
            if row.name in instances:
                raise ValueError("duplicate public instance")
            fields = row.fields()
            if not row.name.strip() or not _valid_fields(provider.kind, fields):
                raise ValueError("invalid public instance")
            instances[row.name] = fields
        providers[provider.name] = {"type": provider.kind, "instances": instances}
    return json.dumps({"running": True, "providers": providers}, separators=(",", ":"))


def _parse_instance(name: str, kind: PublicKind, row: object) -> PublicInstance | None:
    if not name.strip() or not isinstance(row, dict) or not _valid_fields(kind, row):
        return None
    return PublicInstance(
        name=name,
        interface=row["interface"],
        protocol=row.get("protocol"),
        endpoint=row.get("endpoint"),
        model=row.get("model"),
    )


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
