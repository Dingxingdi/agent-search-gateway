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

For an existing Release, bind its metadata without assets, SHA-256 of the
[annotated OID, peeled commit] projection, and both archived files in Delivery.
Seal existing GitHub asset IDs and indexed filenames in its original fields.
Use Ledger.deliver with the same intent after interruptions. Its idle callback
must freshly confirm that this tag has no outstanding runs or approvals.
The request receives only the missing GitHub and PyPI names, respectively.
"""

from __future__ import annotations

import fcntl
import hashlib
import http.client
import json
import os
import re
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from scripts import verify_pypi_distributions as verifier


def _fingerprint(value: str) -> bool:
    return isinstance(value, str) and (
        value == "absent" or bool(re.fullmatch("[a-f0-9]{64}", value))
    )


@dataclass(frozen=True)
class Delivery:
    """Reviewed tag, release metadata (without assets), and an archived distribution pair."""

    tag_digest: str
    release_digest: str
    digests: dict[str, str]
    sizes: dict[str, int]
    original_assets: dict[str, int] = field(default_factory=dict)
    original_index: list[str] = field(default_factory=list)

    def progress(self, assets: dict[str, int], indexed: list[str]) -> str:
        # New asset IDs are assigned during upload. Pin them separately at each read-back.
        return fingerprint([self.digests, self.sizes, sorted(assets), sorted(indexed)])

    def validate(self, item: Intent) -> None:
        version = item.tag[1:]
        verifier._digest(self.tag_digest)
        verifier._digest(self.release_digest)
        if (
            verifier._manifest_version(self.digests) != version
            or self.sizes.keys() != self.digests.keys()
            or any(type(size) is not int or size <= 0 for size in self.sizes.values())
            or item.phase not in ("target", "release")
            or item.before != self.progress(self.original_assets, self.original_index)
            or item.expected != self.progress(self.sizes, list(self.sizes))
            or not self.valid_files(self.original_assets, self.original_index)
        ):
            raise ValueError("invalid delivery binding")

    def valid_files(self, assets: dict[str, int], indexed: list[str]) -> bool:
        return (
            assets.keys() <= self.sizes.keys()
            and all(type(number) is int and number > 0 for number in assets.values())
            and len(set(assets.values())) == len(assets)
            and set(indexed) <= self.sizes.keys()
            and len(set(indexed)) == len(indexed)
        )

    def intent(self, phase: str, tag: str, release_id: str) -> Intent:
        return Intent(
            phase,
            "delivery",
            release_id,
            tag,
            self.progress(self.original_assets, self.original_index),
            self.progress(self.sizes, list(self.sizes)),
            self,
        )


@dataclass(frozen=True)
class Intent:
    phase: str
    service: str
    exact_id: str
    tag: str
    before: str
    expected: str
    delivery: Delivery | None = None

    def __post_init__(self) -> None:
        if not _fingerprint(self.before) or not _fingerprint(self.expected):
            raise ValueError("invalid fingerprint")
        if (self.service == "delivery") != (self.delivery is not None):
            raise ValueError("missing or unexpected delivery binding")
        if self.delivery:
            self.delivery.validate(self)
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
            or self.service not in ("git", "release", "pypi", "run", "delivery")
            or (self.service == "git" and self.exact_id != self.tag)
            or (self.service == "pypi" and self.exact_id != self.tag[1:])
            or (
                self.service in ("release", "run", "delivery")
                and not re.fullmatch("[1-9][0-9]*", self.exact_id)
            )
            or (self.before == self.expected and self.delivery is None)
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
    assets: tuple[tuple[str, int], ...] = ()
    indexed: tuple[str, ...] = ()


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
    assets: dict[str, int] = field(default_factory=dict)
    indexed: list[str] = field(default_factory=list)
    recovery: str = ""

    def validate_progress(self, previous: Event | None) -> None:
        if self.state == "retry" and (
            self.intent.phase != "cleanup"
            or self.intent.service != "git"
            or self.observed != self.intent.before
            or previous is None
            or previous.state not in ("intent", "pending", "retry")
        ):
            raise ValueError("invalid tag retry")
        if self.recovery and (
            self.intent.service != "rules"
            or self.state not in ("intent", "pending", "verified")
            or not re.fullmatch("[0-9a-f]{32}:[0-9a-f]{64}", self.recovery)
        ):
            raise ValueError("invalid recovery intent")
        plan = self.intent.delivery
        if plan is None:
            if self.state == "supplement" or self.assets or self.indexed:
                raise ValueError("unexpected delivery evidence")
            return
        assets = previous.assets if previous else plan.original_assets
        indexed = previous.indexed if previous else plan.original_index
        if (
            not plan.valid_files(self.assets, self.indexed)
            or not assets.items() <= self.assets.items()
            or not set(indexed) <= set(self.indexed)
            or (
                self.state in ("intent", "supplement", "verified")
                and self.observed != plan.progress(self.assets, self.indexed)
            )
            or (self.state == "supplement" and (not previous or previous.state != "pending"))
        ):
            raise ValueError("invalid delivery evidence")


def _check_delivery(
    intent: Intent, plan: Delivery, fact: Fact | None, prior: Event | None
) -> Event:
    # A failed observation must not erase the IDs pinned by a previous read-back.
    old = prior.assets if prior else plan.original_assets
    indexed = prior.indexed if prior else plan.original_index
    if fact is None:
        return Event(intent, "pending", "read-back", "unknown", assets=old, indexed=indexed)
    assets = dict(fact.assets)
    files = list(fact.indexed)
    if (
        fact.exact_id != intent.exact_id
        or not plan.valid_files(assets, files)
        or not old.items() <= assets.items()
        or not set(indexed) <= set(files)
        or fact.fingerprint != plan.progress(assets, files)
    ):
        return Event(
            intent, "conflict", "inspect-identity", fact.fingerprint, assets=old, indexed=indexed
        )
    if fact.fingerprint == intent.expected:
        state, step = "verified", "continue-verification"
    elif not prior and fact.fingerprint != intent.before:
        state, step = "conflict", "inspect-identity"
    elif prior:
        state, step = "pending", "check-in-flight"
    else:
        state, step = "not-started", "check-authorization"
    return Event(intent, state, step, fact.fingerprint, assets=assets, indexed=files)


def check(intent: Intent, read: Reader, prior: Event | None) -> Event:
    """Only an exact remote observation can resolve an outstanding intent."""
    try:
        fact = read(intent)
    except (
        KeyError,
        TypeError,
        OSError,
        ValueError,
        subprocess.SubprocessError,
        http.client.HTTPException,
    ):
        fact = None
    if fact and not _fingerprint(fact.fingerprint):
        fact = None
    if intent.delivery:
        return _check_delivery(intent, intent.delivery, fact, prior)
    actual = fact.fingerprint if fact else "unknown"
    if (
        intent.phase == "cleanup"
        and intent.service == "git"
        and prior
        and prior.state == "conflict"
    ):
        return prior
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
                spec = data.pop("intent")
                if spec.get("delivery") is not None:
                    spec["delivery"] = Delivery(**spec["delivery"])
                item = Intent(**spec)
                event = Event(item, **data)
                event.validate_progress(latest.get(item.key))
            except (AttributeError, KeyError, TypeError, ValueError) as exc:
                raise ValueError("invalid journal entry") from exc
            previous = latest.get(item.key)
            if (
                (not latest and item.service != "rules")
                or (previous and previous.intent != item)
                or (event.state == "verified" and event.observed != item.expected)
                or (event.state == "intent" and event.observed != item.before)
                or event.state
                not in ("intent", "verified", "pending", "conflict", "supplement", "retry")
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
        result = check(previous.intent, read, previous)
        if previous.recovery:
            from .protection import confirmed

            result = replace(result, recovery=previous.recovery)
            if result.state != "verified" or not confirmed(self.path.parent, previous):
                return replace(result, state="pending", next_step="restore-or-escalate")
        return result

    def mark_window(self, read: Reader) -> None:
        """Before the administrator opens an exception, persist the duty to restore it."""
        with self._writer():
            rules = self._rules(read)
            if rules.state != "verified" or not self.verified(rules.intent):
                raise ValueError("verify protection first")
            self._append(Event(rules.intent, "intent", "restore-or-escalate", rules.observed))

    def deliver(
        self,
        item: Intent,
        read: Reader,
        request: Callable[[tuple[str, ...], tuple[str, ...]], None],
        access: Access,
        *,
        idle: Callable[[str], bool | None],
    ) -> Event:
        """Explicitly dispatch only missing files, after a fresh two-service read."""
        plan = item.delivery
        if plan is None:
            raise ValueError("unbound delivery")
        plan.validate(item)
        with self._writer():
            # Check for a finishing run before reading files, not after calculating gaps.
            def inspect(candidate: Intent) -> Fact | None:
                if candidate == item and idle(item.tag) is not True:
                    return None
                return read(candidate)

            prior, status = self._preflight(item, inspect)
            if prior and status != replace(prior, at=status.at):
                self._append(status)
            if status.next_step not in ("check-authorization", "check-in-flight"):
                return status
            if status.observed == "unknown":
                return status
            github = tuple(sorted(plan.digests.keys() - status.assets.keys()))
            pypi = tuple(sorted(plan.digests.keys() - set(status.indexed)))
            if github and not access.writer:
                return replace(status, next_step="verify-writer")
            if pypi and not access.approved:
                return replace(status, next_step="await-approval")
            try:
                ready = idle(item.tag)
            except (OSError, ValueError, subprocess.SubprocessError, http.client.HTTPException):
                ready = None
            if ready is not True:
                return replace(status, next_step="check-in-flight")
            pending = self._append(
                replace(status, state="supplement" if prior else "intent", next_step="read-back")
            )
            try:
                request(github, pypi)
            except (OSError, ValueError, subprocess.SubprocessError, http.client.HTTPException):
                return self._append(replace(pending, state="pending", observed="unknown"))
            return self._append(check(item, read, pending))

    def _preflight(self, item: Intent, read: Reader) -> tuple[Event | None, Event]:
        rules = self._rules(read)
        if rules.state != "verified" or not self.verified(rules.intent):
            raise ValueError("verify protection first")
        latest = self._latest()
        prior = latest.get(item.key)
        if prior and prior.intent != item:
            raise ValueError("changed intent")
        if any(
            old.intent.key != item.key and old.intent.tag == item.tag and old.state != "verified"
            for old in latest.values()
        ):
            return None, Event(item, "not-started", "check-in-flight", "unknown")
        return prior, check(item, read, prior)

    def issue(
        self, item: Intent, read: Reader, request: Callable[[], None], access: Access
    ) -> Event:
        if item.phase == "cleanup" and item.service == "git":
            raise ValueError("old tags require a supervised protection window")
        if item.delivery:
            raise ValueError("use deliver for a bound delivery")
        with self._writer():
            prior, status = self._preflight(item, read)
            if status.next_step == "check-in-flight" and not prior:
                return status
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
                    # Never let a transient outage erase proof of a completed deletion.
                    if (
                        prior.intent.phase == "cleanup"
                        and prior.intent.service == "git"
                        and prior.state == "verified"
                        and status.state == "pending"
                    ):
                        continue
                    if record and status != replace(prior, at=status.at):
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


def pypi_releases() -> dict[str, list[dict[str, Any]]]:
    """Reject ambiguous transport and malformed catalog entries before inferring absence."""
    status, mime, body = verifier._pypi_response(f"/pypi/{verifier.NAME}/json")
    if status != 200 or mime.partition(";")[0].strip().lower() != "application/json":
        raise ValueError("unverified PyPI index response")
    data = verifier._json_object(body)
    info = project(data.get("info"), "name version")
    releases = data.get("releases")
    if (
        info["name"] != verifier.NAME
        or not isinstance(releases, dict)
        or not isinstance(info["version"], str)
        or info["version"] not in releases
    ):
        raise ValueError("invalid PyPI project")
    for version, entries in releases.items():
        allowed = set(verifier._filenames(version))
        if not entries or not isinstance(entries, list):
            raise ValueError("invalid PyPI index")
        for entry in entries:
            if (
                entry["filename"] not in allowed
                or type(entry["size"]) is not int
                or entry["size"] <= 0
                or type(entry["yanked"]) is not bool
            ):
                raise ValueError("invalid PyPI file")
            allowed.remove(entry["filename"])
            verifier._digest(entry["digests"]["sha256"])
    return releases


def _delivery_fact(
    item: Intent, plan: Delivery, release: dict[str, object], entries: list[dict[str, Any]]
) -> Fact | None:
    tag = Intent(item.phase, "git", item.tag, item.tag, "absent", plan.tag_digest)
    ref = read_live(tag)
    if ref is None:
        return None
    conflict = Fact("changed-delivery", fingerprint(release))
    if (
        ref != Fact(item.tag, plan.tag_digest)
        or fingerprint(release) != plan.release_digest
        or release["draft"] is not False
        or release["prerelease"] is not False
        or not release["published_at"]
        or type(release["id"]) is not int
    ):
        return conflict

    version = item.tag[1:]
    inventory = github(f"releases/{item.exact_id}/assets?per_page=100", paginated=True)
    if not isinstance(inventory, list) or not isinstance(entries, list):
        return None
    fields = "id name size digest state"
    if [project(a, fields) for a in inventory] != [project(a, fields) for a in entries]:
        return None
    github_files = verifier._github_assets(entries, verifier._filenames(version))
    assets = {a["name"]: a["id"] for a in entries}
    index = pypi_releases().get(version)
    pypi = verifier.fetch_index(version)
    if pypi != (
        {f["filename"]: f["digests"]["sha256"] for f in index} if index is not None else None
    ):
        return None
    indexed = sorted(pypi or {})
    if (
        not github_files.items() <= plan.digests.items()
        or not (pypi or {}).items() <= plan.digests.items()
        or any(type(a["size"]) is not int or a["size"] != plan.sizes[a["name"]] for a in entries)
        or any(
            f["size"] != plan.sizes[f["filename"]] or f["yanked"] is not False for f in index or []
        )
    ):
        return conflict
    return Fact(
        item.exact_id, plan.progress(assets, indexed), tuple(assets.items()), tuple(indexed)
    )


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
    if item.service in ("delivery", "release"):
        rows = github("releases?per_page=100", paginated=True)
        repo = github("")
        if item.delivery and project(repo, "full_name")["full_name"] != REPOSITORY:
            return None
        permissions = project(repo, "permissions")["permissions"]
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
        if item.delivery:
            return _delivery_fact(item, item.delivery, data, row["assets"])
        data["assets"] = [project(a, "id name size digest") for a in row["assets"]]
        return Fact(item.exact_id, fingerprint(data))
    if item.service == "pypi":
        try:
            releases = pypi_releases()
            if item.exact_id not in releases:
                # Confirm the catalog omission independently at the exact-version endpoint.
                if verifier.fetch_index(item.exact_id) is not None:
                    return None
                return Fact(item.exact_id, "absent")
            files = releases[item.exact_id]
        except (
            AttributeError,
            KeyError,
            TypeError,
            ValueError,
            OSError,
            http.client.HTTPException,
        ):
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
