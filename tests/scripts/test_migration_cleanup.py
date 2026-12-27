"""Exercise the cleanup boundary with 31 independent synthetic acceptance records."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from scripts.release_migration import __main__ as cli
from scripts.release_migration import (
    acceptance,
    cleanup,
    history,
    ledger,
    manifest,
    preparation,
    snapshot,
)
from scripts.release_migration.ledger import Fact, Intent, Ledger, fingerprint
from scripts.release_migration.manifest import Row
from scripts.release_migration.snapshot import Record, Remote
from tests.scripts.test_migration_snapshot import Service

CONTROL = "f" * 40
RULES = "a" * 64


def _write(path: Path, data: Record) -> None:
    path.write_text(json.dumps(data))


class Services(Service):
    def __init__(self, root: Path, patch: pytest.MonkeyPatch) -> None:
        draft = manifest.load_manifest(frozen=False)
        self.rows = manifest.bind_targets(
            draft,
            {
                r.target_tag: (r.target_oid or f"{i:040x}", r.target_commit or f"{i + 100:040x}")
                for i, r in enumerate(draft, 1)
            },
        )
        super().__init__(
            root,
            tuple(replace(r, old_pypi=True) if r.mode == "retain" else r for r in self.rows)
            + tuple(
                replace(r, source_tag=r.target_tag, old_pypi=True)
                for r in self.rows
                if r.mode == "rebuild"
            ),
        )
        self.writes: Counter[str] = Counter()
        self.calls: list[str] = []
        self.tags = snapshot._sources(self.rows) | snapshot.target_refs(self.rows)
        self.originals: dict[str, Record] = {}
        self.evidence: dict[str, Path] = {}
        self.caps = acceptance.Capabilities(
            {"asg": "main"}, True, ["tool"], b"template", "download"
        )
        patch.setattr(cli, "load_manifest", lambda: self.rows)
        patch.setattr(manifest, "load_manifest", lambda: self.rows)
        patch.setattr(cli, "Remote", lambda: self)
        patch.setattr(snapshot, "_git", lambda *args: CONTROL)
        patch.setattr(history, "history_check", lambda *args: dict(profile={}))
        patch.setattr(acceptance, "_capabilities", lambda *args: self.caps)
        patch.setattr(acceptance, "_install", self.install)
        patch.setattr(acceptance, "_identity", self.identity)
        patch.setattr(snapshot, "restore_check", lambda *args: self.originals)
        patch.setattr(ledger, "read_live", self.read)
        self.rules = RULES
        Ledger(root).pin_rules(RULES, self.read)
        self.calls.clear()
        for row in self.rows:
            tag = row.target_tag
            source = self.release(row.source_tag)
            self.originals[row.source_tag] = dict(
                row=asdict(row),
                release=source,
                pypi=[
                    dict(filename=a["name"], size=a["size"], sha256=a["digest"][7:])
                    for a in source["assets"]
                ],
            )
            stage = root / "target" / tag / "acceptance" / "1"
            stage.mkdir(parents=True)
            release = self.release(tag)
            files = snapshot._download(self, stage / "github", tag[1:], release["assets"])
            proofs = preparation._proofs(files, self)
            snapshot._save(stage.parent.parent / "provenance.json", proofs)
            report = self.identity(root, stage, {}, row, release, proofs)
            report.update(status="passed", check="complete", at=datetime.now(UTC).isoformat())
            acceptance._matrix(stage, self.caps, report)
            self.evidence[tag] = stage / "evidence.json"
            _write(self.evidence[tag], report)

        self.prepare_gate(patch)

    def prepare_gate(self, patch: pytest.MonkeyPatch) -> None:
        self.variables: list[Record] = []
        self.active = ""
        self.admin = True
        self.main = CONTROL
        self.verify_result = "success"
        patch.setattr(ledger, "github", self.api)
        patch.setattr(acceptance, "github", self.api)
        patch.setattr(preparation, "github", self.api)
        patch.setattr(acceptance, "_index", lambda v: self.pypi[v])
        patch.setattr(acceptance, "_publication", lambda *args: None)
        patch.setattr(preparation, "_receipt", self.receipt)
        for release in self.metadata:
            for asset in release["assets"]:
                asset["state"] = "uploaded"
        self.reviews()

    def receipt(self, row: Row, run: str, control: str) -> tuple[int, str, Record]:
        report = snapshot._read(self.evidence[row.target_tag])
        return 1, report["publication"]["manifest_sha256"], {}

    def api(self, path: str, *, paginated: bool = False) -> Any:
        self.calls.append(path)
        if not path:
            return dict(
                full_name=ledger.REPOSITORY,
                default_branch="main",
                permissions=dict(admin=self.admin),
            )
        if path == "commits/main":
            return dict(sha=self.main)
        if path == "actions/runs/111":
            return dict(
                id=111,
                path=".github/workflows/ci.yml",
                head_sha=self.main,
                head_branch="main",
                repository=dict(full_name=ledger.REPOSITORY),
                event="push",
                status="completed",
                conclusion="success",
            )
        if path == "actions/runs/111/jobs?per_page=100":
            return dict(
                total_count=1,
                jobs=[
                    dict(
                        name="verify", run_id=111, status="completed", conclusion=self.verify_result
                    )
                ],
            )
        if path == "actions/variables?per_page=100":
            return dict(total_count=len(self.variables), variables=self.variables)
        if path.startswith("actions/workflows/release.yml/runs?status="):
            count = int(bool(self.active) and f"status={self.active}&" in path)
            return dict(total_count=count, workflow_runs=[{}] * count)
        if path.startswith("releases/tags/"):
            return self.release(path.split("/")[-1])
        if path.startswith("releases/") and "assets?" in path:
            return next(r["assets"] for r in self.metadata if str(r["id"]) == path.split("/")[1])
        raise AssertionError(path)

    def reviews(self) -> None:
        names = [
            "test_candidate_wheel[base]",
            "test_candidate_wheel[mcp]",
            "test_candidate_sdist[base]",
            "test_candidate_sdist[mcp]",
            "test_candidate_checkout[base]",
            "test_candidate_checkout[mcp]",
            "test_candidate_template_install",
            "test_official_tag_upgrade_and_uninstall",
            "test_official_legacy_template_is_rejected",
        ]
        body = "".join(
            f'<testcase classname="tests.integration.test_installation_smoke" name="{name}"/>'
            for name in names
        )
        (self.repo / "installation.xml").write_text(
            f'<testsuites><testsuite tests="{len(names)}" failures="0" errors="0" skipped="0">'
            f"{body}</testsuite></testsuites>"
        )
        modules = [
            "unit.test_instance_order",
            "acceptance.test_unified_search",
            "acceptance.test_instance_fetch",
            "acceptance.test_llm_provider_failover",
            "status.test_status",
        ]
        cases = "".join(
            f'<testcase classname="tests.{m}" name="test_{i}"/>' for i, m in enumerate(modules)
        )
        for file in ("drill", "baseline"):
            (self.repo / (file + ".xml")).write_text(
                f'<testsuites><testsuite name="{file}" tests="5" failures="0"'
                f' errors="0" skipped="0">{cases}</testsuite></testsuites>'
            )
        last = self.rows[-1]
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
        _write(
            self.repo / "baseline.json",
            dict(
                phase="target",
                control_sha=CONTROL,
                row=asdict(last),
                drill_sha256=snapshot._hash(self.repo / "drill.xml"),
                live_sha256=snapshot._hash(self.repo / "baseline.xml"),
                comparisons={k: "passed" for k in checks},
                unexpected=[],
            ),
        )
        _write(
            self.repo / "gate.json",
            dict(
                phase="target",
                control_sha=CONTROL,
                verify_run_id="111",
                quality="passed",
                pins={
                    row.target_tag: [row.target_oid, row.target_commit]
                    for row in self.rows
                    if row.target_tag in ("v0.18.0", "v0.19.0")
                },
                installation_sha256=snapshot._hash(self.repo / "installation.xml"),
                baseline_sha256=snapshot._hash(self.repo / "baseline.json"),
            ),
        )
        now = datetime.now(UTC)
        _write(
            self.repo / "owner.json",
            dict(
                project=acceptance.NAME,
                role="Owner",
                control_sha=CONTROL,
                verified_at=now.isoformat(),
                expires_at=(now + timedelta(hours=1)).isoformat(),
                publisher=[ledger.REPOSITORY, "release.yml", "pypi"],
            ),
        )

    def refs(self) -> snapshot.Refs:
        return self.tags.copy()

    def release(self, tag: str) -> Record:
        return snapshot._release(next(r for r in self.metadata if r["tag_name"] == tag))

    def read(self, item: Intent) -> Fact:
        self.calls.append(item.service)
        if item.service == "rules":
            return Fact(item.exact_id, self.rules)
        if item.service == "pypi":
            files = self.pypi.get(item.exact_id)
            if files is None:
                return Fact(item.exact_id, "absent")
            return Fact(
                item.exact_id,
                fingerprint(
                    sorted(
                        [f["filename"], f["size"], f["digests"]["sha256"], f["yanked"]]
                        for f in files
                    )
                ),
            )
        assert item.service == "release"
        matches = [r for r in self.metadata if r["tag_name"] == item.tag]
        if not matches:
            return Fact(item.exact_id, "absent")
        release = snapshot._release(matches[0])
        return Fact(str(release["id"]), fingerprint(release))

    def install(
        self, home: Path, plan: Record, caps: acceptance.Capabilities, result: Record
    ) -> None:
        if "previous_wheel" in result:
            result["switched_from"] = "12.0.0"
        result.update(
            status="passed",
            check="complete",
            checked=acceptance._checks(caps, plan),
            metadata={k: v for k, v in plan.items() if k != "requirement"},
            tools=caps.tools if plan["mcp"] else [],
            template_sha256=hashlib.sha256(caps.template).hexdigest(),
            preserved=True,
            home=home.name,
            platform="linux",
            python="3.12",
        )

    def identity(
        self, root: Path, stage: Path, review: Record, row: Row, release: Record, proofs: Record
    ) -> Record:
        version = row.target_tag[1:]
        files = snapshot._files(stage / "github", version)
        return dict(
            phase="target",
            row=asdict(row),
            control_sha=CONTROL,
            release=self.release(row.target_tag),
            publication=dict(manifest_sha256=fingerprint(files)),
            manifest=dict(
                version=version, dist=files, prepare_run_id=str(release["id"]), control_sha=CONTROL
            ),
            provenance_sha256=fingerprint(proofs),
            github=files,
            pypi=files,
        )

    def remove(self, release_id: str) -> None:
        self.writes["release"] += 1
        self.metadata.remove(next(r for r in self.metadata if str(r["id"]) == release_id))


def test_one_missing_install_blocks_every_cleanup_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    remote = Services(tmp_path, monkeypatch)
    path = remote.evidence["v0.28.0"]
    report = snapshot._read(path)
    del report["installs"]["pypi-base"]
    _write(path, report)
    status = cli.main(["gate", "--root", str(tmp_path)])
    output = capsys.readouterr()
    assert "v0.28.0" in output.out and "acceptance" in output.out
    assert status == 1
    with pytest.raises(cleanup.Blocked, match="acceptance/v0.28.0"):
        cleanup.issue_release(tmp_path, "7", remote.remove, remote=remote)
    assert [remote.writes[s] for s in ("release", "rules", "git", "pypi")] == [0] * 4


@pytest.fixture
def service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Services:
    return Services(tmp_path, monkeypatch)


@pytest.mark.parametrize("fault", ["missing", "duplicate", "digest", "drill"])
def test_exact_formal_rows_required(service: Services, fault: str) -> None:
    path = service.evidence["v0.28.0"]
    record = snapshot._read(path)
    if fault == "missing":
        path.unlink()
    else:
        if fault == "duplicate":
            record = snapshot._read(service.evidence["v0.27.0"])
        elif fault == "digest":
            record["pypi"][-1]["sha256"] = "1" * 64
        else:
            record["phase"] = "drill"
        _write(path, record)
    with pytest.raises(cleanup.Blocked, match="acceptance/v0.28.0"):
        cleanup.gate(service.repo, remote=service)
    assert not service.writes


def test_real_regression_cannot_be_omitted(service: Services) -> None:
    (service.repo / "baseline.json").unlink()
    with pytest.raises(cleanup.Blocked, match="baseline"):
        cleanup.gate(service.repo, remote=service)
    assert not service.writes


@pytest.mark.parametrize("source", ["sdist", "checkout"])
def test_old_unparameterized_installation_cannot_replace_base(
    service: Services, source: str
) -> None:
    report = service.repo / "installation.xml"
    name = f"test_candidate_{source}"
    report.write_text(report.read_text().replace(f"{name}[base]", name))
    gate = snapshot._read(service.repo / "gate.json")
    gate["installation_sha256"] = snapshot._hash(report)
    _write(service.repo / "gate.json", gate)
    with pytest.raises(cleanup.Blocked, match="installation"):
        cleanup.gate(service.repo, remote=service)
    assert not service.writes


@pytest.mark.parametrize(
    "fault", ["filtered", "skip", "pin", "drill", "stale", "wrong-tag", "failed"]
)
def test_installation_and_replay_are_bound_to_real_tags(service: Services, fault: str) -> None:
    root = service.repo
    gate = snapshot._read(root / "gate.json")
    baseline = snapshot._read(root / "baseline.json")
    if fault in ("filtered", "skip"):
        path = root / "installation.xml"
        content = path.read_text()
        if fault == "filtered":
            content = content.replace("test_official_legacy_template_is_rejected", "candidate")
        else:
            content = content.replace("/>", "><skipped/></testcase>", 1)
        path.write_text(content)
        gate["installation_sha256"] = snapshot._hash(path)
    elif fault == "pin":
        gate["pins"]["v0.18.0"][1] = "c" * 40
    elif fault == "drill":
        (root / "baseline.xml").write_bytes((root / "drill.xml").read_bytes())
        baseline["live_sha256"] = baseline["drill_sha256"]
    elif fault == "stale":
        baseline["control_sha"] = "c" * 40
    elif fault == "wrong-tag":
        baseline["row"]["target_oid"] = "a" * 40
    else:
        baseline["comparisons"]["failover"] = "failed"
    _write(root / "baseline.json", baseline)
    gate["baseline_sha256"] = snapshot._hash(root / "baseline.json")
    _write(root / "gate.json", gate)
    with pytest.raises(cleanup.Blocked, match="installation|baseline"):
        cleanup.gate(root, remote=service)


@pytest.mark.parametrize("phase", ["history", "release", "", "invalid"])
def test_any_remaining_transition_blocks_cleanup(service: Services, phase: str) -> None:
    service.variables = [dict(name="asg_release_transition", value=f"{phase}:{CONTROL}")]
    with pytest.raises(cleanup.Blocked, match="close-history-dispatch"):
        cleanup.gate(service.repo, remote=service)
    assert not service.writes


@pytest.mark.parametrize("endpoint", ["variables", "runs"])
def test_unknown_transition_inventory_never_counts_as_closed(
    service: Services, monkeypatch: pytest.MonkeyPatch, endpoint: str
) -> None:
    def ambiguous(path: str, *, paginated: bool = False) -> object:
        result = service.api(path, paginated=paginated)
        if path.startswith(
            "actions/variables" if endpoint == "variables" else "actions/workflows/"
        ):
            result["total_count"] = False
        return result

    monkeypatch.setattr(ledger, "github", ambiguous)
    with pytest.raises(cleanup.Blocked, match="close-history-dispatch"):
        cleanup.gate(service.repo, remote=service)
    assert not service.writes


@pytest.mark.parametrize("status", ["queued", "waiting", "in_progress", "pending", "requested"])
def test_in_flight_blocks_cleanup(service: Services, status: str) -> None:
    service.active = status
    with pytest.raises(cleanup.Blocked, match="dispat"):
        cleanup.gate(service.repo, remote=service)
    assert not service.writes


@pytest.mark.parametrize(
    "fault,check",
    [
        ("admin", "admin"),
        ("main", "control"),
        ("verify", "control"),
        ("variable", "dispatch"),
        ("rules", "restore"),
    ],
)
def test_external_controls_are_current(service: Services, fault: str, check: str) -> None:
    if fault == "admin":
        service.admin = False
    elif fault == "main":
        service.main = "d" * 40
    elif fault == "verify":
        service.verify_result = "cancelled"
    elif fault == "rules":
        service.rules = "e" * 64
    else:
        service.variables = [dict(name="ASG_RELEASE_TRANSITION")]
    with pytest.raises(cleanup.Blocked, match=check):
        cleanup.gate(service.repo, remote=service)
    if fault == "rules":
        assert service.calls == ["rules"]


def test_draft_blocks_all_cleanup(service: Services) -> None:
    service.metadata.append(dict(service.metadata[-1], id=88, draft=True))
    with pytest.raises(cleanup.Blocked, match="catalog"):
        cleanup.gate(service.repo, remote=service)


@pytest.mark.parametrize(
    "fault",
    [
        "missing-ref",
        "unexpected-ref",
        "unexpected-index",
        "release",
        "index",
        "digest",
        "proof",
        "receipt",
    ],
)
def test_live_targets_are_rechecked(
    service: Services, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    if fault == "missing-ref":
        service.tags.pop("v0.28.0")
    elif fault == "unexpected-ref":
        service.tags["v0.29.0"] = ("c" * 40, "b" * 40)
    elif fault == "unexpected-index":
        service.pypi["0.29.0"] = []
    elif fault == "release":
        service.metadata[-1]["body"] = "edited"
    elif fault == "index":
        service.pypi["0.28.0"].pop()
    elif fault == "digest":
        service.files[service.metadata[-1]["assets"][-1]["id"]] += b"tampered"
    elif fault == "proof":
        monkeypatch.setattr(service, "proof", lambda _: [])
    else:
        monkeypatch.setattr(preparation, "_receipt", lambda *args: (1, "00", {}))
    with pytest.raises(cleanup.Blocked, match="acceptance|catalog|live/"):
        cleanup.gate(service.repo, remote=service)
    assert not service.writes


def test_owner_session_expiry_pauses_without_a_plan(service: Services) -> None:
    path = service.repo / "owner.json"
    record = snapshot._read(path)
    record["expires_at"] = datetime.now(UTC).isoformat()
    _write(path, record)
    with pytest.raises(cleanup.Blocked, match="verify-owner"):
        cleanup.gate(service.repo, remote=service)


def test_gate_returns_only_remaining_service_ids(
    service: Services, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["gate", "--root", str(service.repo)]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["next_step"] == "release"
    assert plan["remaining"] == {
        "release": [str(i) for i in range(7, 32)],
        "git": [r.source_tag for r in service.rows[6:]],
        "pypi": [r.source_tag[1:] for r in service.rows if r.old_pypi],
    }
    assert not service.writes


@pytest.mark.parametrize("fault", ["release", "tag", "index", "identity", "new-id", "same-commit"])
def test_partial_cleanup_or_drift_requires_exact_journal(service: Services, fault: str) -> None:
    row = service.rows[-1]
    if fault == "release":
        service.metadata.pop(30)
    elif fault == "tag":
        service.tags.pop(row.source_tag)
    elif fault == "index":
        service.pypi.pop(row.source_tag[1:])
    elif fault == "identity":
        service.metadata[30]["body"] = "other"
    elif fault == "new-id":
        service.metadata[30]["id"] = 917
    else:
        service.tags[row.source_tag] = ("9" * 40, row.source_commit)
    with pytest.raises(cleanup.Blocked, match="v12.0.0"):
        cleanup.gate(service.repo, remote=service)
    assert not service.writes


def test_single_release_is_recorded_before_removal_and_keeps_tag(
    service: Services, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = service.repo
    scratch = root / "scratch"
    scratch.mkdir()
    alias = root / "linked-temp"
    alias.symlink_to(scratch, target_is_directory=True)
    monkeypatch.setattr("tempfile.tempdir", str(alias))
    before = service.refs()

    def request(release_id: str) -> None:
        item = Ledger(root)._latest().get(("cleanup", "release", release_id))
        assert item is not None
        assert item.state == "intent" and item.intent.tag == service.rows[6].source_tag
        service.remove(release_id)

    cleanup.issue_release(root, "7", request, remote=service)
    remaining = cleanup.gate(root, remote=service)["remaining"]
    assert remaining["release"] == [str(i) for i in range(8, 32)]
    assert service.refs() == before
    assert service.writes == {"release": 1}
    for stale in ("7", "1", "100"):
        with pytest.raises(cleanup.Blocked):
            cleanup.issue_release(root, stale, request, remote=service)
    assert service.writes == {"release": 1}


@pytest.mark.parametrize("fault", ["timeout", "replaced", "retained", "tag"])
def test_ambiguous_release_stops_later_writes_and_the_tag_window(
    service: Services, fault: str
) -> None:
    root = service.repo

    def interrupt(release_id: str) -> None:
        if fault == "timeout":
            raise TimeoutError()
        if fault == "replaced":
            service.metadata[6]["id"] = 700
        if fault == "tag":
            service.remove(release_id)
            service.tags.pop(service.rows[6].source_tag)

    with pytest.raises(cleanup.Blocked):
        cleanup.issue_release(root, "7", interrupt, remote=service)
    with pytest.raises(cleanup.Blocked):
        cleanup.issue_release(root, "8", service.remove, remote=service)
    with pytest.raises(cleanup.Blocked):
        cleanup.gate(root, remote=service)
    assert service.writes["release"] == int(fault == "tag")
    assert not (service.writes["git"] or service.writes["rules"] or service.writes["pypi"])


def test_remote_success_after_timeout_is_reconciled_once_after_rules(service: Services) -> None:
    root = service.repo

    def timeout(release_id: str) -> None:
        service.remove(release_id)
        raise TimeoutError("private details")

    with pytest.raises(cleanup.Blocked):
        cleanup.issue_release(root, "7", timeout, remote=service)
    service.calls.clear()
    service.rules = "e" * 64
    with pytest.raises(cleanup.Blocked, match="restore"):
        cleanup.gate(root, remote=service)
    assert service.calls == ["rules"]
    service.rules = RULES
    assert "7" not in cleanup.gate(root, remote=service)["remaining"]["release"]
    assert Ledger(root)._latest()[("cleanup", "release", "7")].state == "verified"
    with pytest.raises(cleanup.Blocked):
        cleanup.issue_release(root, "7", service.remove, remote=service)
    assert service.writes == {"release": 1}


def test_an_extra_local_target_cannot_join_the_formal_set(service: Services) -> None:
    (service.repo / "target" / "v0.29.0").mkdir()
    with pytest.raises(cleanup.Blocked, match="target"):
        cleanup.gate(service.repo, remote=service)


def test_in_flight_or_mutated_catalog_after_download_stops_a_request(
    service: Services, monkeypatch: pytest.MonkeyPatch
) -> None:
    download = service.package

    def changed(entry: Record) -> bytes:
        service.metadata[6]["body"] = "changed during verification"
        return download(entry)

    monkeypatch.setattr(service, "package", changed)
    with pytest.raises(cleanup.Blocked, match="recheck-catalog"):
        cleanup.issue_release(service.repo, "7", service.remove, remote=service)
    assert not service.writes


def test_snapshot_cli_joins_the_verified_acceptance_after_cleanup(
    service: Services, monkeypatch: pytest.MonkeyPatch
) -> None:
    def resumed(
        root: Path, rows: tuple[Row, ...], *, remote: Remote, accepted: Callable[[Row], bool]
    ) -> None:
        assert root == service.repo and remote is service
        assert accepted(rows[-1])
        service.evidence[rows[-1].target_tag].unlink()
        assert not accepted(rows[-1])

    monkeypatch.setattr(cli, "snapshot", resumed)
    assert cli.main(["snapshot", "--root", str(service.repo)]) == 0


def test_original_assets_are_downloaded_before_the_authorized_request(service: Services) -> None:
    service.files[service.metadata[6]["assets"][0]["id"]] += b"tamper"
    with pytest.raises(cleanup.Blocked, match="v1.0.0"):
        cleanup.issue_release(service.repo, "7", service.remove, remote=service)
    assert not service.writes


@pytest.fixture
def restored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Services:
    from tests.scripts.test_migration_protection import Admin, _all_tags

    service, admin = _all_tags(tmp_path, monkeypatch)
    cleanup.issue_tags(
        tmp_path,
        admin,
        Admin(tmp_path),
        lambda item, _: fingerprint(service.tags.pop(item.tag)) == item.before,
        remote=service,
    )
    service.writes.clear()
    return service


def test_yanked_version_is_still_pending_and_stops_following_deletes(restored: Services) -> None:
    service = restored
    root = service.repo
    journal = Ledger(root)
    row = next(r for r in service.rows if r.source_tag == "v7.2.0")
    item = snapshot.cleanup_intents(row, service.originals[row.source_tag])["pypi"]
    journal._append(ledger.Event(item, "intent", "read-back", item.before))
    for file in service.pypi["7.2.0"]:
        file["yanked"] = True
    with pytest.raises(cleanup.Blocked, match="read-back/pypi"):
        cleanup.gate(root, remote=service)
    # A subsequent public omission cannot override the Owner's last observation.
    service.pypi.pop("7.2.0")
    journal.resume(ledger.read_live, record=True)
    with pytest.raises(cleanup.Blocked, match="read-back/pypi"):
        cleanup.gate(root, remote=service)
    assert ("cleanup", "pypi", "8.0.0") not in journal._latest()
    assert not service.writes


def test_single_owner_checklist_requires_concordant_readback(
    restored: Services, capsys: pytest.CaptureFixture[str]
) -> None:
    root = restored.repo
    assert cli.main(["gate", "--root", str(root)]) == 0
    assert json.loads(capsys.readouterr().out).get("review") == "pypi-review"
    args = ["pypi-review", "--root", str(root), "--version", "7.2.0"]
    assert cli.main(args) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["project"] == acceptance.NAME and plan["version"] == "7.2.0"
    assert plan["files"] == restored.originals["v7.2.0"]["pypi"]
    assert plan["target"] == "v0.20.0" and plan["status"] == "manual-review"
    assert Ledger(root)._latest()["cleanup", "pypi", "7.2.0"].state == "intent"
    for version in ("7.2.0", "8.0.0", "0.28.0", "12.0.0", "7.2.1"):
        assert cli.main([*args[:-1], version]) == 1
    for state in ("absent", "unknown", "yanked"):
        assert cli.main([*args, "--owner-status", state]) == 1
    restored.pypi.pop("7.2.0")
    assert cli.main([*args, "--owner-status", "unknown"]) == 1
    assert cli.main([*args, "--owner-status", "absent"]) == 0
    assert Ledger(root)._latest()["cleanup", "pypi", "7.2.0"].state == "verified"
    assert cli.main(args) == 1
    assert cli.main([*args[:-1], "8.0.0"]) == 0
    assert not restored.writes


def test_interrupted_owner_review_stays_on_original_version(restored: Services) -> None:
    root = restored.repo
    cleanup.pypi_review(root, "7.2.0", "", remote=restored)
    restored.pypi.pop("7.2.0")
    record = snapshot._read(root / "owner.json")
    _write(root / "owner.json", dict(record, expires_at=datetime.now(UTC).isoformat()))
    with pytest.raises(cleanup.Blocked, match="owner"):
        cleanup.pypi_review(root, "7.2.0", "absent", remote=restored)
    _write(root / "owner.json", record)
    with pytest.raises(cleanup.Blocked):
        cleanup.pypi_review(root, "8.0.0", "", remote=restored)
    cleanup.pypi_review(root, "7.2.0", "absent", remote=restored)
    assert cleanup.gate(root, remote=restored)["remaining"]["pypi"][0] == "8.0.0"
    assert not restored.writes


@pytest.fixture
def finished(restored: Services, monkeypatch: pytest.MonkeyPatch) -> Services:
    root = restored.repo
    journal = Ledger(root)
    for row in restored.rows:
        if row.old_pypi:
            item = snapshot.cleanup_intents(row, restored.originals[row.source_tag])["pypi"]
            journal._append(ledger.Event(item, "intent", "read-back", item.before))
            restored.pypi.pop(item.exact_id)
            snapshot._save(root / f"owner-{item.exact_id}.json", cleanup._confirmation(item))
            journal._append(ledger.Event(item, "verified", "continue-verification", "absent"))
    main = {
        "pyproject.toml": '[project]\nname = "agent-search-gateway"\nversion = "0.29.0"',
        history.MODULE: '__version__ = "0.29.0"',
        "uv.lock": '[[package]]\nname = "agent-search-gateway"\nversion = "0.29.0"',
        "config.example.toml": 'app = "agent-search-gateway_0.29.0"',
        "README.md": "Install v0.29.0",
    }
    history_files = {"README.md": "Install v0.28.0", "config.example.toml": "template"}

    def blob(repo: Path, commit: str, name: str) -> str:
        if repo == acceptance.CONTROL_ROOT:
            assert commit == CONTROL
            return main[name]
        assert commit == restored.rows[-1].target_commit
        return history_files[name]

    monkeypatch.setattr(history, "_blob", blob)
    return restored


def test_historical_default_and_main_are_distinct_and_reachable(
    finished: Services, capsys: pytest.CaptureFixture[str]
) -> None:
    root = finished.repo
    assert cleanup.gate(root, remote=finished)["next_step"] == "final"
    assert cli.main(["final", "--root", str(root)]) == 0
    assert json.loads(capsys.readouterr().out)["phase"] == "final"
    path = root / "final.json"
    assert path.exists(), "31 measured rows and 59 confirmations must yield a sealed history"
    report = snapshot._read(path)
    assert report["phase"] == "final" and report["status"] == "verified"
    assert report["main"]["version"] == "0.29.0" and report["default"] == "0.28.0"
    assert len(report["rows"]) == 31 and len(report["affected"]) == 59
    assert report["restored_at"] and not report["pending"]
    assert set(report["installs"]) == {"default-base", "default-mcp", "switch-base", "switch-mcp"}
    assert report["installs"]["default-mcp"]["requirement"] == acceptance.NAME + "[mcp]"
    assert not finished.writes


@pytest.mark.parametrize(
    "fault",
    [
        "overwrite",
        "mirror",
        "missing",
        "extra",
        "premature",
        "main-template",
        "late-change",
        "switch",
        "publisher",
        "in-flight",
    ],
)
def test_final_never_promotes_incomplete_results(
    finished: Services,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = finished.repo
    if fault == "missing":
        finished.pypi["0.28.0"].pop()
    elif fault in {"extra", "premature"}:
        finished.pypi["0.29.0" if fault == "premature" else "10.2.0"] = []
    elif fault == "publisher":
        record = snapshot._read(root / "owner.json")
        _write(root / "owner.json", dict(record, publisher=[]))
    elif fault == "in-flight":
        finished.active = "queued"
    else:

        def install(
            home: Path, plan: Record, caps: acceptance.Capabilities, result: Record
        ) -> None:
            finished.install(home, plan, caps, result)
            if fault == "overwrite":
                result["preserved"] = False
            if fault == "mirror":
                result["metadata"]["version"] = "12.0.0"
            if fault == "main-template":
                result["template_sha256"] = acceptance.candidate(CONTROL)["template_sha256"]
            if fault == "late-change":
                finished.tags["v0.29.0"] = ("c" * 40, CONTROL)
            if fault == "switch":
                result["switched_from"] = "0.28.0"

        monkeypatch.setattr(acceptance, "_install", install)
    assert cli.main(["final", "--root", str(root)]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "pending"
    assert not (root / "final.json").exists() and not finished.writes


def test_offline_final_cannot_report_a_formal_pass(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "drill").mkdir()
    assert cli.main(["final", "--root", str(tmp_path)]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "offline"
    assert not (tmp_path / "final.json").exists()


def _publish(finished: Services, patch: pytest.MonkeyPatch) -> Record:
    root = finished.repo
    history_report = cleanup.final(root, remote=finished)
    tag = "v0.29.0"
    oid = "b" * 40
    row = Row(tag, oid, CONTROL, tag, oid, CONTROL, "retain", True)
    dist = Service(root, (row,))
    release = dist.metadata[0]
    release.update(id=120, published_at=datetime.now(UTC).isoformat())
    finished.metadata.append(release)
    finished.tags[tag] = (oid, CONTROL)
    finished.pypi.update(dist.pypi)
    checksums = {}
    for asset, entry in zip(release["assets"], dist.pypi["0.29.0"], strict=True):
        n = asset["id"] + 500
        finished.files[n] = dist.files[asset["id"]]
        asset.update(id=n, state="uploaded")
        entry["number"] = n
        checksums[entry["filename"]] = entry["digests"]["sha256"]
    review = dict(
        phase="release",
        control_sha=CONTROL,
        tag=tag,
        tag_oid=oid,
        publish_run_id="333",
        release_id=120,
        body_sha256=hashlib.sha256(b"notes").hexdigest(),
        publisher=[ledger.REPOSITORY, "release.yml", "pypi"],
        dist=checksums,
        final_sha256=snapshot._hash(root / "final.json"),
        checks=dict.fromkeys(
            (
                "migration",
                "omitted_enabled",
                "doctor",
                "daemon",
                "cli",
                "mcp_stdio",
                "mcp_http",
                "rollback",
            ),
            "passed",
        ),
    )
    _write(root / "release-review.json", review)

    def api(path: str, *, paginated: bool = False) -> Any:
        if path == "actions/runs/333":
            return dict(
                id=333,
                path=preparation.WORKFLOW,
                event="push",
                head_branch=tag,
                head_sha=CONTROL,
                repository=dict(full_name=ledger.REPOSITORY),
                head_repository=dict(full_name=ledger.REPOSITORY),
                run_attempt=1,
                status="completed",
                conclusion="success",
                display_title="Release " + tag,
            )
        if path == "actions/runs/333/jobs?per_page=100":
            jobs = [
                dict(name=name, run_id=333, status="completed", conclusion="success", run_attempt=1)
                for name in (
                    "Verify and build distributions",
                    "Attest build provenance",
                    "Publish GitHub Release",
                    "Publish to PyPI",
                )
            ]
            return dict(jobs=jobs, total_count=len(jobs))
        return finished.api(path, paginated=paginated)

    patch.setattr(acceptance, "github", api)
    patch.setattr(preparation, "github", api)
    patch.setattr(history, "profile", lambda *args: {})
    patch.setattr(preparation, "_verify_signatures", lambda *args: "333")
    patch.setattr(
        acceptance,
        "_capabilities",
        lambda root, row, *args: (
            replace(finished.caps, template=b'app = "agent-search-gateway_0.29.0"')
            if row.target_tag == tag
            else finished.caps
        ),
    )
    return history_report


def test_release_seal_is_independent_and_rechecks_original_history(
    finished: Services, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = finished.repo
    archived = _publish(finished, monkeypatch)
    before = (root / "final.json").read_bytes()
    assert cli.main(["release", "--root", str(root)]) == 0
    assert (root / "release.json").exists(), "32nd version requires an independent result"
    report = snapshot._read(root / "release.json")
    assert report["phase"] == "release" and report["default"] == "0.29.0"
    assert report["rows"].keys() == {*archived["rows"], "v0.29.0"}
    assert report["installs"]["pypi-base"]["requirement"] == acceptance.NAME + "==0.29.0"
    assert len(report["installs"]) == 8
    assert (root / "final.json").read_bytes() == before and not finished.writes


@pytest.mark.parametrize(
    "fault", ["mirror", "stale", "status", "proof", "artifact", "old", "binding", "in-flight"]
)
def test_release_interruption_preserves_the_history(
    finished: Services, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    root = finished.repo
    _publish(finished, monkeypatch)
    before = (root / "final.json").read_bytes()
    journal = Ledger(root).path.read_bytes()
    path = root / "release-review.json"
    review = snapshot._read(path)
    if fault == "mirror":

        def stale(home: Path, plan: Record, caps: acceptance.Capabilities, result: Record) -> None:
            finished.install(home, plan, caps, result)
            if plan["requirement"] == acceptance.NAME:
                result["metadata"]["version"] = "0.28.0"

        monkeypatch.setattr(acceptance, "_install", stale)
    elif fault == "stale":
        review["final_sha256"] = "d" * 64
    elif fault == "status":
        review["checks"]["mcp_stdio"] = "pending"
    elif fault == "proof":
        monkeypatch.setattr(preparation, "_verify_signatures", lambda *args: "334")
    elif fault == "artifact":
        review["dist"] = {}
    elif fault == "old":
        finished.pypi["0.28.0"].pop()
    elif fault == "binding":
        review["publisher"] = []
    else:
        finished.active = "in_progress"
    _write(path, review)
    for _ in range(2):
        with pytest.raises(cleanup.Blocked):
            cleanup.release(root, remote=finished)
        assert not (root / "release.json").exists()
        assert Ledger(root).path.read_bytes() == journal
        assert (root / "final.json").read_bytes() == before and not finished.writes


def test_resume_does_not_report_public_omission_as_owner_verification(
    restored: Services, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "read_live", ledger.read_live)
    root = restored.repo
    cleanup.pypi_review(root, "7.2.0", "", remote=restored)
    restored.pypi.pop("7.2.0")
    assert cli.main(["resume", "--root", str(root)]) == 1
    row = json.loads(capsys.readouterr().out)[-1]
    assert row["state"] == "pending" and row["next_step"] == "review-owner"
