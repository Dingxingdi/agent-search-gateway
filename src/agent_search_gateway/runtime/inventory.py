"""Project the bound directory without retaining resources or invocation settings."""

from collections.abc import Mapping

from ..contracts.instances import PUBLIC_INTERFACES, InstanceKey
from ..contracts.inventory import PublicInstance, PublicInventory, PublicKind, PublicProvider
from .bindings import BoundInstance


def public_inventory(directory: Mapping[InstanceKey, BoundInstance]) -> PublicInventory:
    providers: dict[str, tuple[PublicKind, list[PublicInstance]]] = {}
    for key, bound in directory.items():
        item = bound.resolved
        if not item.enabled or item.interface not in PUBLIC_INTERFACES:
            continue
        _, rows = providers.setdefault(key.provider, (item.kind, []))
        rows.append(
            PublicInstance(
                name=key.instance,
                interface=item.interface,
                protocol=item.protocol if item.kind == "llm" else None,
                endpoint=item.endpoint if item.kind != "agent" else None,
                model=item.model if item.kind != "native" else None,
            )
        )
    return tuple(
        PublicProvider(name, kind, tuple(rows)) for name, (kind, rows) in providers.items()
    )
