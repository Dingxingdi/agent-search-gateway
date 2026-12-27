"""Read-only, fail-closed inventory for handbook D–G. No remote deletion command."""

from __future__ import annotations

import http.client
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from xml.etree import ElementTree

from . import acceptance, history, ledger, manifest, preparation, protection, snapshot
from .ledger import Event, Fact, Intent, Ledger, fingerprint
from .manifest import Row
from .snapshot import Record, Remote


class Blocked(ValueError):
    """Only allow operator-facing check names and reviewed IDs in diagnostics."""


@contextmanager
def _checking(name: str) -> Iterator[None]:
    try:
        yield
    except Blocked:
        raise
    except (
        ElementTree.ParseError,
        AttributeError,
        LookupError,
        TypeError,
        ValueError,
        OSError,
        http.client.HTTPException,
        subprocess.SubprocessError,
    ):
        raise Blocked(name) from None


def _protection(journal: Ledger) -> None:
    with _checking("verify-protection"):
        rules = journal._rules(ledger.read_live)
        if rules.state != "verified" or not journal.verified(rules.intent):
            raise Blocked("restore-or-escalate")


def _results(path: Path, digest: str) -> set[tuple[str, str]]:
    if path.is_symlink() or not path.is_file() or snapshot._hash(path) != digest:
        raise ValueError("unsealed report")
    tree = ElementTree.parse(path)
    (suite,) = tree.findall("testsuite")
    cases = suite.findall("testcase")
    names = {(c.attrib["classname"], c.attrib["name"]) for c in cases}
    if (
        not cases
        or len(names) != len(cases)
        or len(names) != int(suite.attrib["tests"])
        or any(suite.attrib[k] != "0" for k in ("skipped", "failures", "errors"))
        or any(len(c) for c in cases)
    ):
        raise ValueError("incomplete test run")
    return names


def _regressions(root: Path, rows: tuple[Row, ...], control: str) -> str:
    with _checking("installation"):
        review = snapshot._read(root / "gate.json")
        pins = {
            r.target_tag: [r.target_oid, r.target_commit]
            for r in rows
            if r.target_tag in ("v0.18.0", "v0.19.0")
        }
        required = {
            "test_candidate_wheel[base]",
            "test_candidate_wheel[mcp]",
            "test_candidate_sdist[base]",
            "test_candidate_sdist[mcp]",
            "test_candidate_checkout[base]",
            "test_candidate_checkout[mcp]",
            "test_candidate_template_install",
            "test_official_tag_upgrade_and_uninstall",
            "test_official_legacy_template_is_rejected",
        }
        if (
            review["phase"] != "target"
            or review["control_sha"] != control
            or review["quality"] != "passed"
            or review["pins"] != pins
            or _results(root / "installation.xml", review["installation_sha256"])
            != {("tests.integration.test_installation_smoke", test) for test in required}
        ):
            raise Blocked("installation")
        run = review["verify_run_id"]
        manifest.positive_id(run)

    with _checking("baseline/v0.28.0"):
        baseline = snapshot._read(root / "baseline.json")
        checks = (
            "order",
            "options",
            "references",
            "search",
            "fetch",
            "processing",
            "failover",
            "status",
            "candidate",
        )
        expected = _results(root / "drill.xml", baseline["drill_sha256"])
        modules = {m for m, _ in expected}
        if (
            snapshot._hash(root / "baseline.json") != review["baseline_sha256"]
            or baseline["phase"] != "target"
            or baseline["control_sha"] != control
            or baseline["row"] != asdict(manifest.reviewed_target(rows, "v0.28.0"))
            or baseline["comparisons"] != dict.fromkeys(checks, "passed")
            or baseline["unexpected"] != []
            or not {
                "tests.unit.test_instance_order",
                "tests.acceptance.test_unified_search",
                "tests.acceptance.test_instance_fetch",
                "tests.acceptance.test_llm_provider_failover",
            }
            <= modules
            or not any(m.startswith("tests.status.") for m in modules)
            or _results(root / "baseline.xml", baseline["live_sha256"]) != expected
            or (root / "drill.xml").samefile(root / "baseline.xml")
            or baseline["drill_sha256"] == baseline["live_sha256"]
        ):
            raise Blocked("baseline/v0.28.0")
    return str(run)


def _control(control: str, run: str) -> None:
    with _checking("verify-admin"):
        repo = ledger.project(ledger.github(""), "full_name default_branch permissions")
        if (
            repo["full_name"] != ledger.REPOSITORY
            or repo["default_branch"] != "main"
            or ledger.project(repo["permissions"], "admin")["admin"] is not True
        ):
            raise Blocked("verify-admin")
    with _checking("verify-control"):
        ci = ledger.github(f"actions/runs/{run}")
        if (
            ledger.project(ledger.github("commits/main"), "sha")["sha"] != control
            or not isinstance(ci, dict)
            or ci["id"] != int(run)
            or ci["path"] != ".github/workflows/ci.yml"
            or ci["event"] != "push"
            or ci["head_sha"] != control
            or ci["head_branch"] != "main"
            or ci["repository"]["full_name"] != ledger.REPOSITORY
            or ci["status"] != "completed"
            or ci["conclusion"] != "success"
        ):
            raise Blocked("verify-control")
        (verify,) = [j for j in preparation._list(run, "jobs") if j["name"] == "verify"]
        if (verify["run_id"], verify["status"], verify["conclusion"]) != (
            int(run),
            "completed",
            "success",
        ):
            raise Blocked("verify-control")
    with _checking("close-history-dispatch"):
        settings = ledger.github("actions/variables?per_page=100")
        if (
            not isinstance(settings, dict)
            or not isinstance(settings["variables"], list)
            or type(settings["total_count"]) is not int
            or settings["total_count"] != len(settings["variables"])
            or any(x["name"].upper() == "ASG_RELEASE_TRANSITION" for x in settings["variables"])
        ):
            raise Blocked("close-history-dispatch")
        for status in ("queued", "waiting", "requested", "pending", "in_progress"):
            page = ledger.github(f"actions/workflows/release.yml/runs?status={status}&per_page=100")
            if (
                not isinstance(page, dict)
                or type(page["total_count"]) is not int
                or page["total_count"] != 0
                or page["workflow_runs"] != []
            ):
                raise Blocked("close-history-dispatch")


@dataclass(frozen=True)
class _Catalog:
    refs: snapshot.Refs
    releases: dict[str, Record]
    index: dict[str, str]

    @classmethod
    def collect(cls, remote: Remote, rows: tuple[Row, ...], *, release: bool = False) -> _Catalog:
        tags = {r.target_tag for r in rows} | {r.source_tag for r in rows}
        versions = {r.target_tag[1:] for r in rows} | manifest.OLD_PYPI
        if release:
            tags.add(acceptance.RELEASE_TAG)
            versions.add(acceptance.RELEASE_TAG[1:])
        refs = remote.refs()
        releases = snapshot._catalog(remote, tags)
        indexed = remote.index()
        if not refs.keys() <= tags or not indexed.keys() <= versions:
            raise Blocked("unexpected-catalog")
        digests = {
            version: fingerprint(
                sorted(
                    [f["filename"], f["size"], f["digests"]["sha256"], f["yanked"]] for f in files
                )
            )
            for version, files in indexed.items()
        }
        return cls(refs, releases, digests)

    def target(self, row: Row, report: Record) -> None:
        tag = row.target_tag
        files = report["github"]
        expected = fingerprint(
            sorted([f["filename"], f["size"], f["sha256"], False] for f in files)
        )
        if (
            self.refs.get(tag) != (row.target_oid, row.target_commit)
            or self.releases.get(tag) != report["release"]
            or self.index.get(tag[1:]) != expected
        ):
            raise Blocked(f"catalog/{tag}")

    def original(self, item: Intent) -> str:
        if item.service == "git":
            return fingerprint(self.refs[item.tag]) if item.tag in self.refs else "absent"
        if item.service == "pypi":
            return self.index.get(item.exact_id, "absent")
        if item.tag in self.releases:
            return fingerprint(self.releases[item.tag])
        if any(str(r["id"]) == item.exact_id for r in self.releases.values()):
            raise Blocked(f"release/{item.tag}")
        return "absent"


def _remaining(
    rows: tuple[Row, ...],
    originals: dict[str, Record],
    catalog: _Catalog,
    journal: Ledger,
    retry_idle: Callable[[Intent], bool] | None,
    review: str,
) -> dict[str, list[Intent]]:
    expected: dict[str, list[Intent]] = {"release": [], "git": [], "pypi": []}
    for row in rows:
        if row.mode == "rebuild":
            for service, intent in snapshot.cleanup_intents(row, originals[row.source_tag]).items():
                expected[service].append(intent)
    latest = journal._latest()
    allowed = {intent.key: intent for group in expected.values() for intent in group}
    if (
        len(allowed) != 59
        or len(expected["release"]) != 25
        or len(expected["git"]) != 25
        or {item.exact_id for item in expected["pypi"]} != manifest.OLD_PYPI
    ):
        raise Blocked("verify-cleanup-list")
    for key, event in latest.items():
        intent = event.intent
        if intent.service == "rules":
            continue
        if intent.phase == "target":
            if (
                intent.tag not in snapshot.target_refs(rows)
                or event.state != "verified"
                or ledger.check(intent, ledger.read_live, event).state != "verified"
            ):
                raise Blocked("check-in-flight")
        elif allowed.get(key) != intent:
            raise Blocked("unrecognized-intent")

    remaining: dict[str, list[Intent]] = {}
    sources = snapshot._sources(rows)
    for service, items in expected.items():
        earlier_pending = any(remaining.values())
        remaining[service] = []
        for item in items:
            prior = latest.get(item.key)
            with _checking(f"{service}/{item.tag}"):
                observed = catalog.original(item)
                if prior is None:
                    if observed != item.before:
                        raise Blocked(f"{service}/{item.tag}")
                    remaining[service].append(item)
                    continue
                if (
                    not earlier_pending
                    and service == "git"
                    and observed == item.before
                    and prior.state in ("intent", "retry", "pending")
                    and retry_idle is not None
                    and ledger.read_live(item) == Fact(item.tag, item.before)
                    and retry_idle(item) is True
                ):
                    remaining[service].append(item)
                    continue
                if service == "pypi" and item.exact_id == review and not earlier_pending:
                    # Only the named pending item may reach the two-sided read-back.
                    remaining[service].append(item)
                    continue
                if earlier_pending or observed != "absent" or prior.state == "conflict":
                    raise Blocked(f"read-back/{service}/{item.tag}")
                # Only after recovery, confirm catalog absence independently by exact ID.
                if prior.state != "verified":
                    if service == "pypi" or (
                        service == "release" and catalog.refs.get(item.tag) != sources[item.tag]
                    ):
                        raise Blocked(f"read-back/{service}/{item.tag}")
                    result = ledger.check(item, ledger.read_live, prior)
                    if result.state != "verified":
                        raise Blocked(f"read-back/{service}/{item.tag}")
                    journal._append(result)
                if service == "pypi":
                    with _checking(f"read-back/pypi/{item.tag}"):
                        if (
                            not owner_confirmed(journal.path.parent, item)
                            or ledger.check(item, ledger.read_live, prior).state != "verified"
                        ):
                            raise Blocked(f"read-back/pypi/{item.tag}")
    return remaining


def _confirmation(item: Intent) -> Record:
    # An index-only Ledger.resume cannot attest what the Owner saw.
    return dict(project=acceptance.NAME, intent=asdict(item), management="absent")


def owner_confirmed(root: Path, item: Intent) -> bool:
    try:
        return snapshot._read(root / f"owner-{item.exact_id}.json") == _confirmation(item)
    except (OSError, ValueError):
        return False


def _owner(root: Path, control: str) -> None:
    # Operator confirmation of an interactive session, never a saved credential.
    with _checking("verify-owner"):
        review = snapshot._read(root / "owner.json")
        if (
            review["project"] != acceptance.NAME
            or review["role"] != "Owner"
            or review["control_sha"] != control
            or review["publisher"] != [ledger.REPOSITORY, "release.yml", "pypi"]
            or not datetime.fromisoformat(review["verified_at"])
            <= datetime.now(UTC)
            < datetime.fromisoformat(review["expires_at"])
        ):
            raise Blocked("verify-owner")


@dataclass(frozen=True)
class _Plan:
    control: str
    run: str
    remaining: dict[str, list[Intent]]
    reports: dict[str, Record]
    originals: dict[str, Record]
    catalog: _Catalog


def _inspect(
    root: Path,
    remote: Remote,
    journal: Ledger,
    retry_idle: Callable[[Intent], bool] | None = None,
    *,
    review: str = "",
    release: bool = False,
) -> _Plan:
    _protection(journal)
    with _checking("verify-frozen-targets"):
        rows = manifest.load_manifest()
        if {path.name for path in (root / "target").iterdir()} != snapshot.target_refs(rows).keys():
            raise Blocked("verify-frozen-targets")
        if history.is_drill(root):
            raise Blocked("use-formal-directory")
    with _checking("restore-source"):
        originals = snapshot.restore_check(root, rows)
    reports = {}
    for row in rows:
        with _checking(f"acceptance/{row.target_tag}"):
            reports[row.target_tag] = acceptance.verify(root, rows, row)
    with _checking("verify-control"):
        control = snapshot._git(acceptance.CONTROL_ROOT, "rev-parse", "HEAD")
    run = _regressions(root, rows, control)
    _control(control, run)
    with _checking("catalog"):
        catalog = _Catalog.collect(remote, rows, release=release)
    for row in rows:
        with _checking(f"live/{row.target_tag}"):
            report = reports[row.target_tag]
            catalog.target(row, report)
            acceptance.recheck(row, report, remote)
    with _checking("recheck-catalog"):
        if _Catalog.collect(remote, rows, release=release) != catalog:
            raise Blocked("recheck-catalog")
    _protection(journal)
    _control(control, run)
    if not release:
        _owner(root, control)
    with _checking("verify-cleanup"):
        remaining = _remaining(rows, originals, catalog, journal, retry_idle, review)
    return _Plan(control, run, remaining, reports, originals, catalog)


def gate(root: Path, *, remote: Remote) -> Record:
    """Only return a remaining set after all authoritative checks have passed."""
    journal = Ledger(root)
    with journal._writer():
        remaining = _inspect(root, remote, journal).remaining
        step = next((key for key, items in remaining.items() if items), "final")
        return dict(
            phase="cleanup",
            status="verified",
            next_step=step,
            **({"review": "pypi-review"} if step == "pypi" else {}),
            remaining={key: [item.exact_id for item in items] for key, items in remaining.items()},
        )


def _review_release(item: Intent, remote: Remote) -> None:
    data = ledger.github(f"releases/tags/{item.tag}")
    assets = ledger.github(f"releases/{item.exact_id}/assets?per_page=100", paginated=True)
    if (
        not isinstance(data, dict)
        or not isinstance(assets, list)
        or fingerprint(snapshot._release({**data, "assets": assets})) != item.before
    ):
        raise Blocked(f"release/{item.tag}")
    with tempfile.TemporaryDirectory() as temp:
        stage = Path(temp).resolve(strict=True)
        snapshot._download(remote, stage / "github", item.tag[1:], assets)


def issue_release(
    root: Path, release_id: str, request: Callable[[str], None], *, remote: Remote
) -> None:
    """Journal one authorized operator action. The only request argument is an old ID."""
    journal = Ledger(root)
    with journal._writer():
        plan = _inspect(root, remote, journal)
        with _checking("select-remaining-release"):
            (item,) = [i for i in plan.remaining["release"] if i.exact_id == release_id]
            (tag,) = [i for i in plan.remaining["git"] if i.tag == item.tag]
            reviewed = journal._latest()

    sent = False

    def read(candidate: Intent) -> Fact | None:
        if candidate == item:
            if not sent:
                if journal._latest() != reviewed:
                    return None
                _review_release(item, remote)
                _control(plan.control, plan.run)
                _owner(root, plan.control)
            if fingerprint(remote.refs().get(tag.tag)) != tag.before:
                return None
        return ledger.read_live(candidate)

    def once() -> None:
        nonlocal sent
        sent = True
        request(item.exact_id)

    with _checking(f"read-back/release/{item.tag}"):
        result = journal.issue(item, read, once, ledger.Access(writer=True, owner=True))
        if not sent or result.state != "verified":
            raise Blocked(f"read-back/release/{item.tag}")


@contextmanager
def tag_window(
    root: Path,
    operator: protection.Operator,
    recovery: protection.Recovery,
    *,
    remote: Remote,
    seconds: int = 60,
    retry_idle: Callable[[Intent], bool] | None = None,
) -> Iterator[protection.Window]:
    """Constrain a supervised administrator session to the remaining approved tags."""
    journal = Ledger(root)
    with journal._writer():
        plan = _inspect(root, remote, journal, retry_idle)
        if plan.remaining["release"] or not plan.remaining["git"]:
            raise Blocked("verify-remaining-tags")
        with (
            _checking("restore-or-escalate"),
            protection._window(
                journal, tuple(plan.remaining["git"]), operator, recovery, seconds
            ) as session,
        ):
            yield session


def issue_tags(
    root: Path,
    operator: protection.Operator,
    recovery: protection.Recovery,
    request: Callable[[Intent, protection.Change], bool],
    *,
    remote: Remote,
    seconds: int = 60,
    retry_idle: Callable[[Intent], bool] | None = None,
) -> None:
    """Supervise one window. No automatic retries, login or other work inside.

    The administrator's bounded request must fence the run and deadline, require
    the exact original tag object and commit, and acknowledge only a single deletion.
    Acknowledgement is not evidence of completion. Reconcile only after recovery.
    Supply retry_idle only for an explicit administrator review confirming that
    the earlier request failed and is no longer in flight, before a new window.
    """
    journal = Ledger(root)
    with tag_window(
        root, operator, recovery, remote=remote, seconds=seconds, retry_idle=retry_idle
    ) as session:
        prior = journal._latest()
        expected = {
            tag: fingerprint(pair)
            for tag, pair in snapshot.target_refs(manifest.load_manifest()).items()
        }
        expected.update((item.tag, item.before) for item in session.items)
        for item in session.items:
            session.check()
            actual = {tag: fingerprint(pair) for tag, pair in remote.refs().items()}
            if actual != expected or ledger.read_live(item) != Fact(item.tag, item.before):
                raise Blocked(f"read-back/git/{item.tag}")
            action = "retry" if item.key in prior else "intent"
            journal._append(Event(item, action, "read-back", item.before))
            session.active()
            if request(item, deepcopy(session.change)) is not True:
                raise Blocked(f"read-back/git/{item.tag}")
            del expected[item.tag]
    if gate(root, remote=remote)["remaining"]["git"]:
        raise Blocked("verify-remaining-tags")


def _restored(journal: Ledger) -> str:
    with _checking("verify-recovery"):
        event = journal._latest()["protection", "rules", "repository"]
        if not event.recovery or not protection.confirmed(journal.path.parent, event):
            raise Blocked("verify-recovery")
        run = event.recovery.split(":")[0]
        receipt = snapshot._read(journal.path.parent / "rules" / run / "restored.json")
        at = datetime.fromisoformat(receipt["at"])
        if at > datetime.now(UTC):
            raise Blocked("verify-recovery")
        return at.isoformat()


def pypi_review(root: Path, version: str, status: str, *, remote: Remote) -> Record:
    """Prepare one manual checklist or reconcile one Owner observation. Never click."""
    journal = Ledger(root)
    with journal._writer(), _checking("review-pypi"):
        if version not in manifest.OLD_PYPI:
            raise Blocked("select-remaining-pypi")
        plan = _inspect(root, remote, journal, review=version if status else "")
        _restored(journal)
        pending = plan.remaining["pypi"]
        if (
            plan.remaining["release"]
            or plan.remaining["git"]
            or not pending
            or pending[0].exact_id != version
        ):
            raise Blocked("select-remaining-pypi")
        item = pending[0]
        previous = journal._latest().get(item.key)
        path = root / f"owner-{version}.json"
        failure = f"read-back/pypi/{item.tag}"
        if (previous is None) != (not status) or path.is_symlink():
            raise Blocked(failure)
        if path.exists() and (status != "absent" or not owner_confirmed(root, item)):
            raise Blocked(failure)
        if status not in ("", "unchanged", "absent"):
            if previous and previous.state != "verified":
                journal._append(Event(item, "pending", "read-back", "unknown"))
            raise Blocked(failure)
        expected = "absent" if status == "absent" else item.before
        if plan.catalog.original(item) != expected or ledger.read_live(item) != Fact(
            version, expected
        ):
            raise Blocked(failure)
        _owner(root, plan.control)
        if status == "absent":
            if not path.exists():
                protection._save(path, _confirmation(item))
            if previous and previous.state != "verified":
                journal._append(Event(item, "verified", "continue-verification", "absent"))
            return dict(phase="cleanup", version=version, status="verified")
        if previous and previous.state not in ("intent", "pending"):
            raise Blocked(failure)
        original = plan.originals[item.tag]
        if not previous:
            journal._append(Event(item, "intent", "read-back", item.before))
        return dict(
            phase="cleanup",
            status="manual-review",
            project=acceptance.NAME,
            version=version,
            target=original["row"]["target_tag"],
            files=original["pypi"],
        )


def _receipt(path: Path, phase: str) -> Record:
    report = snapshot._read(path)
    digest = report.pop("seal")
    if (
        digest != fingerprint(report)
        or report["phase"] != phase
        or report["status"] != "verified"
        or report["pending"] != []
    ):
        raise Blocked(f"verify-{phase}-seal")
    return report


def _seal(root: Path, report: Record) -> Record:
    report.update(status="verified", at=datetime.now(UTC).isoformat(), pending=[])
    protection._save(root / (report["phase"] + ".json"), dict(report, seal=fingerprint(report)))
    return report


def final(root: Path, *, remote: Remote) -> Record:
    """Seal 31 measured rows before a new tag exists. A rehearsal can never qualify."""
    journal = Ledger(root)
    with journal._writer(), _checking("verify-history"):
        if history.is_drill(root):
            return dict(phase="drill", status="offline", next_step="verify-formal-targets")
        if (root / "final.json").exists():
            return _receipt(root / "final.json", "final")
        plan = _inspect(root, remote, journal)
        if any(plan.remaining.values()):
            raise Blocked("finish-cleanup")
        restored = _restored(journal)
        with _checking("verify-main"):
            main = acceptance.candidate(plan.control)
        rows = manifest.load_manifest()
        with _checking("verify-default/v0.28.0"):
            report = acceptance.historical_default(
                root, rows, plan.reports["v0.28.0"], plan.originals["v12.0.0"]
            )
        # Re-read after all isolated installations. Never seal over a racing publication.
        _protection(journal)
        _control(plan.control, plan.run)
        _owner(root, plan.control)
        if _Catalog.collect(remote, rows) != plan.catalog:
            raise Blocked("recheck-catalog")
        report.update(
            control_sha=plan.control,
            main=main,
            rows=plan.reports,
            restored_at=restored,
            verify_run_id=plan.run,
            baseline_sha256=snapshot._hash(root / "baseline.json"),
            affected=[asdict(e) for e in journal._latest().values() if e.intent.phase == "cleanup"],
            publisher=snapshot._read(root / "owner.json")["publisher"],
        )
        return _seal(root, report)


def release(root: Path, *, remote: Remote) -> Record:
    """Seal a separate 32-row result. Never re-open the historical cleanup."""
    journal = Ledger(root)
    tag = acceptance.RELEASE_TAG
    with journal._writer(), _checking("verify-release"):
        archive = _receipt(root / "final.json", "final")
        if (root / "release.json").exists():
            return _receipt(root / "release.json", "release")
        review = snapshot._read(root / "release-review.json")
        if any(
            e.state != "verified" for e in journal._latest().values() if e.intent.phase == "cleanup"
        ):
            raise Blocked("verify-cleanup-history")
        plan = _inspect(root, remote, journal, release=True)
        if (
            any(plan.remaining.values())
            or plan.reports != archive["rows"]
            or plan.control != archive["control_sha"]
            or acceptance.candidate(plan.control) != archive["main"]
            or _restored(journal) != archive["restored_at"]
            or plan.catalog.refs.get(tag) != (review["tag_oid"], plan.control)
        ):
            raise Blocked("verify-release-history")
        with _checking("verify-release/v0.29.0"):
            report = acceptance.released(root, remote, review, plan.catalog.releases[tag], archive)
            plan.catalog.target(
                Row(
                    tag,
                    review["tag_oid"],
                    plan.control,
                    tag,
                    review["tag_oid"],
                    plan.control,
                    "retain",
                    False,
                ),
                report,
            )
        _protection(journal)
        _control(plan.control, plan.run)
        if _Catalog.collect(remote, manifest.load_manifest(), release=True) != plan.catalog:
            raise Blocked("recheck-catalog")
        report.update(
            control_sha=plan.control,
            restored_at=archive["restored_at"],
            rows={
                **plan.reports,
                tag: {
                    k: report[k]
                    for k in (
                        "github",
                        "pypi",
                        "release",
                        "publication",
                        "provenance_sha256",
                        "installs",
                    )
                },
            },
        )
        return _seal(root, report)
