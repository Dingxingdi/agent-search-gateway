"""Safe configuration diagnostics shared by startup and doctor."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Literal, ParamSpec, TypeVar

from ..credentials.rate_limit import ResolvedRatePolicy
from ..errors import ConfigFailure, ErrorCode

_P = ParamSpec("_P")
_T = TypeVar("_T")


def diagnostic_text(text: str) -> str:
    """Keep printable names intact and escape controls only at the display boundary."""
    return "".join(c if c.isprintable() else ascii(c)[1:-1] for c in text)


@dataclass(frozen=True, slots=True)
class AgentCommandTarget:
    """A validated entry, even if another field prevented binding its credential."""

    provider: str
    index: int
    command: str = field(repr=False)

    @property
    def path(self) -> str:
        return f"providers.{self.provider}.credentials[{self.index}].command"


@dataclass(frozen=True, slots=True)
class HTTPModeTarget:
    use_proxy: bool


DependencyTarget = HTTPModeTarget | AgentCommandTarget


@dataclass(frozen=True, slots=True)
class ConfigIssue:
    """A display-safe diagnosis. Never store arbitrary keys, values or exceptions."""

    path: str
    rule: str
    reason: str
    related: str | None = None
    hint: str | None = None

    @property
    def message(self) -> str:
        parts = [self.reason]
        if self.related and not self.reason.endswith(f" {self.related}"):
            parts.append(f"(see {self.related})")
        if self.hint:
            parts.append(self.hint)
        return diagnostic_text(" ".join(parts))


@dataclass(frozen=True, slots=True)
class InstanceNote:
    path: str
    name: str
    enabled: bool
    interface: str
    endpoint: str | None


@dataclass(frozen=True, slots=True)
class StrategyNote:
    path: str
    active: bool
    strategy: str


@dataclass(frozen=True, slots=True)
class MemberNote:
    path: str
    active: bool
    max_concurrency: int | None
    rate_policy: ResolvedRatePolicy


ConfigNote = InstanceNote | StrategyNote | MemberNote


class Validation:
    """One ordered traversal. Unknown keys are identified only by source ordinal."""

    def __init__(self, mode: Literal["first", "collect"]) -> None:
        self.mode = mode
        self.notes: list[ConfigNote] = []
        self._issues: dict[tuple[str, str, str | None, int | None], ConfigIssue] = {}
        self.explained: dict[str, set[str]] = {}

    def explain(self, table: str, key: str, reason: str) -> None:
        """Record a recognized migration or misplaced field before generic checks."""
        self.explained.setdefault(table, set()).add(key)
        self.add(ConfigIssue(f"{table}.{key}", "location", reason))

    @property
    def issue_count(self) -> int:
        return len(self._issues)

    @property
    def issues(self) -> tuple[ConfigIssue, ...]:
        return tuple(self._issues.values())

    def add(self, issue: ConfigIssue, *, position: int | None = None) -> None:
        if self.mode == "first":
            raise ConfigFailure(ErrorCode.CONFIG_ERROR, issue.message)
        self._issues.setdefault((issue.path, issue.rule, issue.related, position), issue)

    def unknown(self, path: str, position: int, allowed: Iterable[str]) -> None:
        reason = f"{path} only accepts {', '.join(sorted(allowed))}"
        self.add(ConfigIssue(path, "unknown_key", reason), position=position)

    def table_array(self, value: object, path: str) -> list[object] | None:
        if not isinstance(value, list):
            self.add(ConfigIssue(path, "array", f"{path} must be an array of tables"))
            return None
        return value

    def check(
        self, path: str, rule: str, check: Callable[_P, _T], /, *args: _P.args, **kwargs: _P.kwargs
    ) -> _T | None:
        """Adapt a first-error leaf. Only its safe configuration errors are expected."""
        try:
            return check(*args, **kwargs)
        except ConfigFailure as exc:
            issue = ConfigIssue(path, rule, exc.message)
        self.add(issue)
        return None
