"""Prove a narrow ruleset change and arm an independent recovery service.

Use complete ruleset projections identical to ledger.rules_fingerprint, including
parent rules. Both privileged operators must independently verify the repository
administrator role ID and authority at the site. Never infer it from an ID or name.
The operator adapters are external. No production grant or deletion client lives here.
"""

from __future__ import annotations

import json
import multiprocessing
import os
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from . import ledger, snapshot
from .ledger import Event, Intent, Ledger, fingerprint
from .snapshot import Record


@dataclass(frozen=True)
class Snapshot:
    rules: list[Record]
    admin_role: int
    revision: str

    def digest(self) -> str:
        """Match the original pinned projection. Reject ambiguous or incomplete identities."""
        indexed: dict[int, Record] = {}
        for rule in self.rules:
            number = rule["id"]
            if type(number) is not int or number <= 0 or number in indexed:
                raise ValueError("unknown protection identity")
            indexed[number] = rule
        return fingerprint(indexed)


@dataclass(frozen=True)
class Change:
    original: Snapshot
    refs: list[str]
    ids: list[int]
    run: str
    expires: float

    @property
    def actor(self) -> Record:
        return dict(
            actor_type="RepositoryRole", actor_id=self.original.admin_role, bypass_mode="always"
        )

    def effective(self) -> list[Record]:
        rules = deepcopy(self.original.rules)
        for rule in rules:
            if rule["id"] in self.ids:
                rule["bypass_actors"] = [self.actor]
        return rules

    def record(self) -> Record:
        return dict(**asdict(self), baseline=self.original.digest(), remove=self.actor)


class Operator(Protocol):
    """Conditional grant must reject stale revisions, expired leases and closed runs."""

    def inspect(self) -> Snapshot: ...
    def grant(self, change: Change) -> None: ...


class Recovery(Protocol):
    """Separately authorized, spawnable service. Use bounded requests and independent reads.

    A revoke conditionally removes only this run's specified actor on its rule IDs.
    Both adapters must fence late writes after a disconnect or deadline.
    """

    def inspect(self) -> Snapshot: ...
    def ready(self, change: Change) -> bool:
        """Confirm live authority and ability to revoke this exact change."""
        ...

    def revoke(self, change: Change) -> None: ...


def _matches(pattern: str, ref: str) -> bool:
    # Only a supported subset of ordinary single-component tag patterns. The
    # approved tags have no slashes after refs/tags/. Unknown syntax fails closed.
    if pattern == "~ALL":
        return True
    if not re.fullmatch(r"refs/tags/[a-zA-Z0-9._*/-]+", pattern) or "**" in pattern:
        raise ValueError("unsupported tag protection pattern")
    return re.fullmatch(re.escape(pattern).replace(r"\*", "[^/]*"), ref) is not None


def _rules(original: Snapshot, refs: list[str]) -> list[int]:
    """Allow one structural difference. No simulation of platform-specific glob semantics."""
    if (
        type(original.admin_role) is not int
        or original.admin_role <= 0
        or not isinstance(original.revision, str)
        or not original.revision
        or not refs
        or len(set(refs)) != len(refs)
        or not all(re.fullmatch(r"refs/tags/v[0-9]+\.[0-9]+\.[0-9]+", ref) for ref in refs)
    ):
        raise ValueError("unverified administrator or scope")
    expected = set(refs)
    covered: set[str] = set()
    protected: dict[str, set[str]] = {"creation": set(), "update": set()}
    ids = []
    for rule in original.rules:
        if rule["target"] == "branch" or rule["enforcement"] in ("disabled", "evaluate"):
            continue
        if rule["target"] != "tag" or rule["enforcement"] != "active":
            raise ValueError("unknown effective protection")
        conditions = rule["conditions"]
        match = conditions["ref_name"]
        include, exclude = match["include"], match["exclude"]
        if not isinstance(include, list) or not include or not isinstance(exclude, list):
            raise ValueError("unknown tag scope")
        applicable = {
            ref
            for ref in refs
            if not any(_matches(pattern, ref) for pattern in exclude)
            and any(_matches(pattern, ref) for pattern in include)
        }
        operations = {op["type"] for op in rule["rules"]}
        for operation in protected.keys() & operations:
            protected[operation].update(applicable)
        if not applicable or "deletion" not in operations:
            continue
        if (
            not set(include) <= expected - covered
            or len(set(include)) != len(include)
            or conditions != {"ref_name": {"include": include, "exclude": []}}
            or rule["source_type"] != "Repository"
            or rule["source"] != ledger.REPOSITORY
            or rule["rules"] != [{"type": "deletion"}]
            or rule["bypass_actors"] != []
        ):
            raise ValueError("cannot isolate administrator deletion")
        covered.update(include)
        ids.append(rule["id"])
    if covered != expected or any(scope != expected for scope in protected.values()):
        raise ValueError("missing effective tag protection")
    return ids


def _same(actual: Snapshot, original: Snapshot) -> bool:
    return (
        isinstance(actual.revision, str)
        and bool(actual.revision)
        and type(actual.admin_role) is int
        and actual.admin_role == original.admin_role
        and actual.digest() == original.digest()
    )


def _sync_directory(path: Path) -> None:
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _save(path: Path, data: Record) -> None:
    with path.open("x") as stream:
        json.dump(data, stream, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    _sync_directory(path.parent)


def _load(directory: Path, seal: str) -> Change:
    data = snapshot._read(directory / "intent.json")
    if fingerprint(data) != seal:
        raise ValueError("unverified recovery intent")
    original = Snapshot(**data["original"])
    refs = data["refs"]
    change = Change(original, refs, _rules(original, refs), directory.name, data["expires"])
    if fingerprint(change.record()) != seal:
        raise ValueError("invalid inverse change")
    return change


def _restore(directory: Path, change: Change, recovery: Recovery) -> None:
    actual = recovery.inspect()
    if any(
        rule["id"] in change.ids and change.actor in rule["bypass_actors"] for rule in actual.rules
    ):
        recovery.revoke(change)
        actual = recovery.inspect()
    _save(
        directory / "restored.json",
        dict(
            at=datetime.now(UTC).isoformat(),
            readback=asdict(actual),
            verified=_same(actual, change.original),
        ),
    )


def _watch(directory: Path, seal: str, recovery: Recovery, channel: Connection) -> None:
    # A separate process has no inherited ledger lock. It can restore even if the
    # operator is dead, disconnected, or stuck inside a request holding the lock.
    try:
        os.setsid()  # A terminal cancellation of the operator must not cancel recovery.
        change = _load(directory, seal)
        if recovery.ready(deepcopy(change)) is not True or not callable(recovery.revoke):
            raise ValueError("cannot establish independent recovery")
        current = recovery.inspect()
        if not _same(current, change.original) or current.revision != change.original.revision:
            raise ValueError("cannot verify recovery access")
        _save(directory / "ready.json", dict(seal=seal, pid=os.getpid()))
        channel.send(seal)
        # The operator closes its end on normal completion and on every failure.
        channel.poll(max(0, change.expires - time.time()))
        if (directory / "armed.json").exists():
            _restore(directory, change, recovery)
    except Exception:
        _save(directory / "alert.json", dict(next_step="restore-or-escalate"))
    finally:
        channel.close()


@dataclass(frozen=True)
class Window:
    items: tuple[Intent, ...]
    change: Change
    operator: Operator
    channel: Connection

    def active(self) -> None:
        if self.channel.poll(0) or time.time() >= self.change.expires:
            raise ValueError("restore-or-escalate")

    def check(self, *, receipt: Path | None = None) -> Snapshot:
        self.active()
        actual = self.operator.inspect()
        if receipt is not None:
            _save(receipt, asdict(actual))
        expected = Snapshot(
            self.change.effective(), self.change.original.admin_role, actual.revision
        )
        if not _same(actual, expected):
            raise ValueError("restore-or-escalate")
        self.active()
        return actual


@contextmanager
def _window(
    journal: Ledger,
    items: tuple[Intent, ...],
    operator: Operator,
    recovery: Recovery,
    seconds: int,
) -> Iterator[Window]:
    """Under the caller's ledger lock, arm and verify before yielding even one intent."""
    original = deepcopy(operator.inspect())
    baseline = journal._rules(ledger.read_live)
    if (
        baseline.state != "verified"
        or not journal.verified(baseline.intent)
        or baseline.observed != original.digest()
        or type(seconds) is not int
        or seconds <= 0
    ):
        raise ValueError("unverified original protection")
    refs = [f"refs/tags/{item.tag}" for item in items]
    change = Change(original, refs, _rules(original, refs), uuid4().hex, time.time() + seconds)
    directory = journal.path.parent / "rules" / change.run
    if directory.parent.is_symlink():
        raise ValueError("invalid recovery root")
    directory.mkdir(mode=0o700, parents=True)
    _sync_directory(directory.parent)
    _sync_directory(journal.path.parent)
    record = change.record()
    seal = fingerprint(record)
    _save(directory / "intent.json", record)
    context = multiprocessing.get_context("spawn")
    local, observer = context.Pipe()
    process = context.Process(target=_watch, args=(directory, seal, recovery, observer))
    process.start()
    observer.close()
    armed = False
    try:
        try:
            if not local.poll(min(seconds, 10)) or local.recv() != seal:
                raise ValueError("recovery unavailable")
        except EOFError:
            raise ValueError("recovery unavailable") from None
        current = operator.inspect()
        if (
            not _same(current, original)
            or current.revision != original.revision
            or _load(directory, seal) != change
        ):
            raise ValueError("protection changed")
        session = Window(items, change, operator, local)
        session.active()
        journal._append(Event(baseline.intent, "intent", "restore-or-escalate", baseline.observed))
        _save(directory / "armed.json", dict(seal=seal))
        armed = True
        session.active()
        operator.grant(deepcopy(change))
        session.check(receipt=directory / "effective.json")
        yield session
    finally:
        local.close()
        process.join(10)
        if armed:
            path = directory / "restored.json"
            if not path.is_file() or snapshot._read(path)["verified"] is not True:
                raise ValueError("restore-or-escalate")
            result = journal._rules(ledger.read_live)
            if result.state != "verified":
                raise ValueError("restore-or-escalate")
            journal._append(result)
