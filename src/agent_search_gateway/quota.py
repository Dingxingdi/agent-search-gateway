"""Opaque quota identities scoped to one configuration resolution."""

from urllib.parse import urlsplit


def instance_base(url: str) -> str:
    """Normalize a validated service URL for local quota matching only."""
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if ":" in host:
        host = f"[{host}]"
    port = parsed.port
    if port is not None and port != {"http": 80, "https": 443}[parsed.scheme]:
        host += f":{port}"
    return f"{parsed.scheme}://{host}{parsed.path.rstrip('/')}"


class QuotaRef:
    __slots__ = ()

    def __repr__(self) -> str:
        return "QuotaRef()"


QuotaPolicy = tuple[tuple[tuple[int, float], ...], float | None, int | None]
_FIELDS = ("rate_limits", "min_interval_seconds", "max_concurrency")


class QuotaIndex:
    def __init__(self) -> None:
        self._entries: dict[tuple[str, str], tuple[QuotaRef, QuotaPolicy, str]] = {}

    def match(self, identity: tuple[str, str], policy: QuotaPolicy, path: str) -> QuotaRef | str:
        """Return a shared reference or a safe conflict description."""
        try:
            entry = self._entries.get(identity)
            if entry is None:
                ref = QuotaRef()
                self._entries[identity] = ref, policy, path
                return ref
            ref, previous, first_path = entry
            differences = [
                name
                for name, left, right in zip(_FIELDS, previous, policy, strict=True)
                if left != right
            ]
            if differences:
                return f"{first_path} and {path} disagree on {', '.join(differences)}"
            return ref
        finally:
            del identity

    def clear(self) -> None:
        self._entries.clear()
