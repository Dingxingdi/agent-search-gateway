"""Single-writer journal for the private migration directory.

events.jsonl is append-only. Each line contains the full intent, state, UTC time,
observed fingerprint and safe next step. The key is (phase, service, exact_id).
A verified deletion requires a prior intent AND an authoritative absence read.
The journal is evidence, never permission to repeat a request.

After manual review call Ledger(root).pin_rules(reviewed_digest, read_live)
once. Before opening an exception, mark_window(read_live) binds the original
protection. Keep the full snapshot and inverse change in rules/<run>/.
resume(read_live, record=True) persists read-backs. The CLI only reports.
Supply the original Intent to verified() when joining a backup to its deletion.
Intent.tag is the exact tag. Git uses that tag as exact_id, PyPI omits its v,
and GitHub releases and runs use decimal IDs. Use "absent" only for confirmed
absence. Other fingerprints are SHA-256 of the projections in read_live.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import subprocess
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path


def _fingerprint(value: str) -> bool:
    return isinstance(value, str) and (
        value == "absent" or bool(re.fullmatch("[a-f0-9]{64}", value))
    )


@dataclass(frozen=True)
class Intent:
    phase: str
    service: str
    exact_id: str
    tag: str
    before: str
    expected: str

    def __post_init__(self) -> None:
        if not _fingerprint(self.before) or not _fingerprint(self.expected):
            raise ValueError("invalid fingerprint")
        if self.service == "rules":
            if (
                self.key != ("protection", "rules", "repository")
                or self.tag
                or self.before != self.expected
                or self.expected == "absent"
            ):
                raise ValueError("invalid protection baseline")
            return
        if (
            self.phase not in ("target", "cleanup", "release")
            or not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", self.tag)
            or self.service not in ("git", "release", "pypi", "run")
            or (self.service == "git" and self.exact_id != self.tag)
            or (self.service == "pypi" and self.exact_id != self.tag[1:])
            or (
                self.service in ("release", "run")
                and not re.fullmatch("[1-9][0-9]*", self.exact_id)
            )
            or self.before == self.expected
            or (self.phase == "cleanup") != (self.expected == "absent")
        ):
            raise ValueError("invalid migration intent")

    @property
    def key(self) -> tuple[str, str, str]:
        return self.phase, self.service, self.exact_id


@dataclass(frozen=True)
class Fact:
    exact_id: str
    fingerprint: str


Reader = Callable[[Intent], Fact | None]


@dataclass(frozen=True)
class Access:
    writer: bool = False
    approved: bool = False
    owner: bool = False

    def blocker(self, item: Intent) -> str | None:
        if item.service != "pypi" and not self.writer:
            return "verify-writer"
        if item.service == "pypi" and item.phase != "cleanup" and not self.approved:
            return "await-approval"
        if item.phase == "cleanup" and not self.owner:
            return "verify-owner"
        return None


@dataclass(frozen=True)
class Event:
    intent: Intent
    state: str
    next_step: str
    observed: str
    at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())


def check(intent: Intent, read: Reader, prior: Event | None) -> Event:
    """Only an exact remote observation can resolve an outstanding intent."""
    try:
        fact = read(intent)
    except (KeyError, TypeError, OSError, ValueError, subprocess.SubprocessError):
        fact = None
    if fact and not _fingerprint(fact.fingerprint):
        fact = None
    actual = fact.fingerprint if fact else "unknown"
    if intent.service == "rules":
        if fact != Fact(intent.exact_id, intent.expected):
            return Event(intent, "pending", "restore-or-escalate", actual)
    elif not fact:
        return Event(intent, "pending", "read-back", actual)
    elif fact.exact_id != intent.exact_id:
        return Event(intent, "conflict", "inspect-identity", actual)
    elif actual == intent.before and not prior:
        return Event(intent, "not-started", "check-authorization", actual)
    elif actual == intent.before and prior and prior.state != "verified":
        return Event(intent, "pending", "check-in-flight", actual)
    elif actual != intent.expected or (actual == "absent" and not prior):
        return Event(intent, "conflict", "inspect-identity", actual)
    return Event(intent, "verified", "continue-verification", actual)


class Ledger:
    def __init__(self, root: Path) -> None:
        self.path = root / "events.jsonl"

    @contextmanager
    def _writer(self) -> Iterator[None]:
        # One writer per migration root, including the preflight and the request.
        handle = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(handle)

    def _latest(self) -> dict[tuple[str, str, str], Event]:
        latest: dict[tuple[str, str, str], Event] = {}
        if self.path.is_symlink():
            raise ValueError("invalid migration journal")
        if not self.path.exists():
            return latest
        journal = self.path.read_text(encoding="utf-8")
        if not journal.endswith("\n"):
            raise ValueError("truncated migration journal")
        for line in journal.splitlines():
            try:
                data = json.loads(line)
                if not isinstance(data, dict):
                    raise ValueError("invalid journal entry")
                item = Intent(**data.pop("intent"))
                event = Event(item, **data)
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError("invalid journal entry") from exc
            previous = latest.get(item.key)
            if (
                (not latest and item.service != "rules")
                or (previous and previous.intent != item)
                or (event.state == "verified" and event.observed != item.expected)
                or (event.state == "intent" and event.observed != item.before)
                or event.state not in ("intent", "verified", "pending", "conflict")
                or (item.service != "rules" and (previous is None) != (event.state == "intent"))
            ):
                raise ValueError("missing or conflicting migration intent")
            latest[item.key] = event
        return latest

    def _append(self, event: Event) -> Event:
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(asdict(event)) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        return event

    def verified(self, item: Intent) -> bool:
        event = self._latest().get(item.key)
        return bool(event and event.intent == item and event.state == "verified")

    def pin_rules(self, fingerprint: str, read: Reader) -> None:
        """Record the manually reviewed protection baseline before any remote request."""
        with self._writer():
            item = Intent("protection", "rules", "repository", "", fingerprint, fingerprint)
            if self._latest() or check(item, read, None).state != "verified":
                raise ValueError("cannot establish protection baseline")
            self._append(Event(item, "verified", "continue-verification", fingerprint))

    def _rules(self, read: Reader) -> Event:
        previous = self._latest().get(("protection", "rules", "repository"))
        if not previous:
            raise ValueError("verify protection first")
        return check(previous.intent, read, previous)

    def mark_window(self, read: Reader) -> None:
        """Before the administrator opens an exception, persist the duty to restore it."""
        with self._writer():
            rules = self._rules(read)
            if rules.state != "verified" or not self.verified(rules.intent):
                raise ValueError("verify protection first")
            self._append(Event(rules.intent, "intent", "restore-or-escalate", rules.observed))

    def issue(
        self, item: Intent, read: Reader, request: Callable[[], None], access: Access
    ) -> Event:
        with self._writer():
            rules = self._rules(read)
            if rules.state != "verified" or not self.verified(rules.intent):
                raise ValueError("verify protection first")
            latest = self._latest()
            prior = latest.get(item.key)
            if not prior and any(
                old.intent.tag == item.tag and old.state != "verified" for old in latest.values()
            ):
                return Event(item, "not-started", "check-in-flight", "unknown")
            if prior and prior.intent != item:
                raise ValueError("changed intent")
            status = check(item, read, prior)
            if prior and prior.state != status.state:
                return self._append(status)
            if status.state != "not-started":
                return status
            if reason := access.blocker(item):
                return Event(item, "not-started", reason, item.before)
            pending = self._append(Event(item, "intent", "read-back", item.before))
            try:
                request()
            except (OSError, ValueError, subprocess.SubprocessError):
                return self._append(Event(item, "pending", "read-back", "unknown"))
            return self._append(check(item, read, pending))

    def resume(self, read: Reader, *, record: bool = False) -> list[Event]:
        """Reconcile protection first. Never call a remote writer."""
        with self._writer() if record else nullcontext():
            latest = self._latest()
            rules = self._rules(read)
            results = [rules]
            if record and latest[rules.intent.key].state != rules.state:
                self._append(rules)
            if rules.state == "verified":
                for prior in latest.values():
                    if prior.intent.service == "rules":
                        continue
                    status = check(prior.intent, read, prior)
                    results.append(status)
                    if record and status.state != prior.state:
                        self._append(status)
            return results


REPOSITORY = "Dingxingdi/agent-search-gateway"


def fingerprint(value: object) -> str:
    """Digest canonical projected metadata, excluding signed URLs and credentials."""
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def github(path: str, *, paginated: bool = False) -> object:
    """Read repo-relative JSON through the operator's current gh authorization."""
    command = ["gh", "api", "--hostname", "github.com", "--method", "GET"]
    if paginated:
        command.extend(["--paginate", "--slurp"])
    command.append(f"repos/{REPOSITORY}/{path}".rstrip("/"))
    result = subprocess.run(command, check=True, capture_output=True, text=True, timeout=30)
    data = json.loads(result.stdout)
    if not paginated:
        return data
    if not isinstance(data, list) or not data or not all(isinstance(p, list) for p in data):
        raise ValueError("incomplete GitHub response")
    return [record for page in data for record in page]


def project(data: object, fields: str) -> dict[str, object]:
    if not isinstance(data, dict) or not data.keys() >= set(fields.split()):
        raise ValueError("missing remote metadata")
    return {key: data[key] for key in fields.split()}


def rules_fingerprint() -> str:
    """Bind repository and inherited rules to a previously reviewed effective snapshot."""
    summaries = github("rulesets?includes_parents=true&per_page=100", paginated=True)
    if not isinstance(summaries, list) or not summaries:
        raise ValueError("cannot verify effective rules")
    rules: dict[int, object] = {}
    for summary in summaries:
        number = project(summary, "id")["id"]
        if type(number) is not int or number in rules:
            raise ValueError("invalid rule identity")
        detail = project(
            github(f"rulesets/{number}?includes_parents=true"),
            "id source_type source target enforcement conditions rules bypass_actors",
        )
        if detail["id"] != number or not isinstance(detail["bypass_actors"], list):
            raise ValueError("incomplete rule read-back")
        rules[number] = detail
    return fingerprint(rules)


def read_live(item: Intent) -> Fact | None:
    if item.service == "rules":
        return Fact(item.exact_id, rules_fingerprint())
    if item.service == "git":
        refs = github(f"git/matching-refs/tags/{item.tag}")
        if not isinstance(refs, list):
            raise ValueError("incomplete refs")
        exact = [ref for ref in refs if ref["ref"] == f"refs/tags/{item.tag}"]
        if not exact:
            return Fact(item.tag, "absent")
        (ref,) = exact
        oid = ref["object"]["sha"]
        if ref["object"]["type"] != "tag" or not re.fullmatch("[0-9a-f]{40}", oid):
            return Fact("wrong-type", fingerprint(ref))
        tag = project(github(f"git/tags/{oid}"), "tag sha object")
        target = project(tag["object"], "type sha")
        if tag["tag"] != item.tag or tag["sha"] != oid or target["type"] != "commit":
            return Fact("changed-tag", fingerprint(tag))
        return Fact(item.tag, fingerprint([oid, target["sha"]]))
    if item.service == "release":
        rows = github("releases?per_page=100", paginated=True)
        permissions = project(github(""), "permissions")["permissions"]
        if project(permissions, "push")["push"] is not True or not isinstance(rows, list):
            return None  # A read-only account may not see drafts.
        matches = [
            row for row in rows if str(row["id"]) == item.exact_id or row["tag_name"] == item.tag
        ]
        if not matches:
            return Fact(item.exact_id, "absent")
        if len(matches) != 1 or matches[0]["tag_name"] != item.tag:
            return Fact("changed-release", fingerprint(matches))
        row = matches[0]
        if str(row["id"]) != item.exact_id:
            return Fact(str(row["id"]), fingerprint(row))
        data = project(row, "id tag_name name body draft prerelease published_at")
        data["assets"] = [project(a, "id name size digest") for a in row["assets"]]
        return Fact(item.exact_id, fingerprint(data))
    if item.service == "pypi":
        with urllib.request.urlopen(
            "https://pypi.org/pypi/agent-search-gateway/json", timeout=30
        ) as response:
            data = json.load(response)
        releases = data["releases"]
        if data["info"]["name"] != "agent-search-gateway" or not isinstance(releases, dict):
            return None
        if not releases:
            return None
        if item.exact_id not in releases:
            return Fact(item.exact_id, "absent")
        files = releases[item.exact_id]
        if not files or not isinstance(files, list):
            return None
        records = sorted(
            [f["filename"], f["size"], f["digests"]["sha256"], f["yanked"]] for f in files
        )
        return Fact(item.exact_id, fingerprint(records))
    if item.service == "run":
        run = project(
            github(f"actions/runs/{item.exact_id}"),
            "id event head_sha path run_attempt status conclusion",
        )
        if str(run["id"]) == item.exact_id and run["status"] != "completed":
            return None
        return Fact(str(run["id"]), fingerprint(run))
    return None
