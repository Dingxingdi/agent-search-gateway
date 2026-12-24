"""Opaque quota identities scoped to one configuration resolution."""

from types import TracebackType
from typing import Self

import httpx

from .rate_limit import ResolvedRatePolicy


def instance_base(url: str) -> str | None:
    """Match HTTPX's encoded request prefix without changing the configured endpoint."""
    # Like join_endpoint, strip trailing slashes before resolving dot segments.
    # Appending the operation first preserves significant empty path segments.
    base = url.partition("#")[0].partition("?")[0].rstrip("/")
    try:
        parsed = httpx.URL(f"{base}/search")
    except (httpx.InvalidURL, ValueError):
        return None
    host = parsed.raw_host.decode("ascii").lower()
    if ":" in host:
        host = f"[{host}]"
    port = parsed.port
    if port is not None and port != {"http": 80, "https": 443}[parsed.scheme]:
        host += f":{port}"
    prefix = parsed.raw_path.removesuffix(b"/search").decode("ascii")
    return f"{parsed.scheme}://{host}{prefix}"


class QuotaRef:
    __slots__ = ()

    def __repr__(self) -> str:
        return "QuotaRef()"


QuotaPolicy = tuple[tuple[tuple[int, float], ...], float | None, int | None]
_FIELDS = ("rate_limits", "min_interval_seconds", "max_concurrency")


def quota_policy(rate: ResolvedRatePolicy, concurrency: int | None) -> QuotaPolicy:
    """Compare windows independent of declaration order, retaining repeated limits."""
    windows = tuple(sorted((w.requests, w.period_seconds) for w in rate.windows))
    return windows, rate.min_interval_seconds, concurrency


class QuotaIndex:
    def __init__(self) -> None:
        self._entries: dict[tuple[str, str], tuple[QuotaRef, QuotaPolicy, str]] = {}

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.clear()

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
