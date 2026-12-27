"""Historical source and migration diffs in isolated local repositories."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import subprocess
import zipfile
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import pytest

from scripts import verify_release_version as versions
from scripts.release_migration import __main__ as cli
from scripts.release_migration import history, preparation, snapshot
from scripts.release_migration.ledger import REPOSITORY
from scripts.release_migration.manifest import Row
from tests.scripts.test_migration_snapshot import Service, git, packages

MODULE = "src/agent_search_gateway/__init__.py"


def write(repo: Path, name: str, content: str) -> None:
    path = repo / name
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(content, encoding="utf-8")


def project(repo: Path, version: str, dependency: str) -> None:
    package = f'name = "agent-search-gateway"\nversion = "{version}"\n'
    write(repo, "pyproject.toml", "[project]\n" + package + 'requires-python = ">=3.11"\n')
    write(repo, MODULE, f'__version__ = "{version}"\n')
    write(repo, "tests/unit/test_package_metadata.py", f'assert __version__ == "{version}"\n')
    write(
        repo,
        "uv.lock",
        "[[package]]\n" + package + 'source = { editable = "." }\n'
        f'[[package]]\nname = "dep"\nversion = "{dependency}"\n',
    )


def migration(repo: Path, *, dependency: str = "1.0.0") -> Row:
    repo.mkdir(parents=True)
    git(repo, "init", "--template=", "-b", "main")
    project(repo, "1.0.0", "1.0.0")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "old")
    git(repo, "tag", "-a", "v1.0.0", "-m", "old")
    project(repo, "0.5.0", dependency)
    git(repo, "commit", "-am", "rebuild")
    git(repo, "tag", "-a", "v0.5.0", "-m", "new")
    return Row(
        "v1.0.0",
        git(repo, "rev-parse", "v1.0.0"),
        git(repo, "rev-parse", "v1.0.0^{}"),
        "v0.5.0",
        git(repo, "rev-parse", "v0.5.0"),
        git(repo, "rev-parse", "HEAD"),
        "rebuild",
        False,
    )


def test_rebuild_rejects_dependency_edit_inside_allowed_lockfile(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    row = migration(repo, dependency="1.0.1")
    assert versions.verify_tag_commit(row.target_tag, root=repo) == row.target_commit
    with pytest.raises(ValueError, match="uv.lock"):
        history.audit(repo, row, (row,))


def test_rebuild_rejects_unexpected_functionality(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    row = migration(repo)
    write(repo, MODULE, '__version__ = "0.5.0"\nimport sys\n')
    git(repo, "commit", "--amend", "-am", "unreviewed")
    row = replace(row, target_commit=git(repo, "rev-parse", "HEAD"))
    with pytest.raises(ValueError, match="__init__"):
        history.audit(repo, row, (row,))


def test_expected_edits_preserve_non_project_versions_and_disable_release(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    row = migration(repo)
    previous = replace(
        row,
        source_tag="v7.1.0",
        target_tag="v0.19.0",
        source_commit="7" * 40,
        target_commit="9" * 40,
    )
    write(
        repo,
        "README.md",
        "# agent-search-gateway\n\nv1.0.0 agent_search_gateway-1.0.0.tar.gz\n127.0.0.1\n",
    )
    write(repo, "CHANGELOG.md", "## [1.0.0] - 2026-11-20\n/spec/v1.0.0.html\npytest==1.0.0\n")
    write(repo, "config.example.toml", 'extra_body.app = "agent-search-gateway_1.0.0"\n')
    write(repo, "tests/docs/test_installation_template.py", '("1.0.0", "v1.0.0")\n"1.0.0b1"\n')
    write(
        repo, "tests/support/installation_smoke.py", f'    "7.1.0": "{previous.source_commit}",\n'
    )
    write(
        repo,
        ".github/workflows/release.yml",
        "jobs:\n  build:\n    runs-on: ubuntu-latest\n  publish:\n    needs: build\n",
    )
    # The extra files are part of the original snapshot here.
    project(repo, "1.0.0", "1.0.0")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "extended original")
    row = replace(row, source_commit=git(repo, "rev-parse", "HEAD"))
    edits = history.expected_edits(repo, row, (previous, row))
    assert edits["README.md"].endswith("v0.5.0 agent_search_gateway-0.5.0.tar.gz\n127.0.0.1\n")
    assert "original v1.0.0" in edits["README.md"]
    assert edits["CHANGELOG.md"] == "## [0.5.0] - 2026-11-20\n/spec/v1.0.0.html\npytest==1.0.0\n"
    assert edits["config.example.toml"] == 'extra_body.app = "agent-search-gateway_0.5.0"\n'
    assert edits["tests/docs/test_installation_template.py"] == '("0.5.0", "v0.5.0")\n"1.0.0b1"\n'
    assert edits["tests/support/installation_smoke.py"] == f'    "0.19.0": "{"9" * 40}",\n'
    assert "    if: ${{ false }}\n" in edits[".github/workflows/release.yml"]


def test_old_checkout_needs_real_tests_and_no_mcp(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    row = migration(repo)
    details = history.audit(repo, row, (row,))
    assert "pytest" in details.get("profile", {}).get("steps", {})
    assert "mcp" in details["profile"]["not_applicable"]
    assert all("mcp" not in command for command in details["profile"]["steps"].values())


def record(repo: Path, row: Row) -> dict[str, Any]:
    commands = history.profile(repo, row)["steps"]

    def evidence(commit: str) -> dict[str, Any]:
        steps: dict[str, Any] = {
            name: {"command": command, "status": "passed"} for name, command in commands.items()
        }
        steps["pytest"].update(passed=5, skipped=1, failed=0, reason="integration disabled")
        return {
            "commit": commit,
            "environment": {"python": "3.12.1", "uv": "0.9.11", "platform": "linux"},
            "steps": steps,
        }

    return {
        "target_oid": row.target_oid,
        "target_commit": row.target_commit,
        "source": evidence(row.source_commit),
        "target": evidence(row.target_commit),
    }


@pytest.mark.parametrize(
    ("side", "change"),
    [
        ("target", {"passed": 0}),
        ("source", {"failed": 1, "status": "failed", "reason": "baseline failure"}),
        ("target", {"reason": ""}),
        ("target", {"status": "skipped"}),
        ("target", {"command": "true"}),
        ("target", {"passed": 4}),
    ],
)
def test_block_unverified_history(tmp_path: Path, side: str, change: dict[str, object]) -> None:
    repo = tmp_path / "repo"
    row = migration(repo)
    evidence = record(repo, row)
    evidence[side]["steps"]["pytest"].update(change)
    with pytest.raises(ValueError, match=side):
        history.review(repo, row, (row,), evidence)


def registered(root: Path) -> tuple[Path, Row]:
    drill = root / "drill"
    repo = drill / "repo"
    row = migration(repo)
    directory = drill / row.target_tag
    directory.mkdir()
    git(repo, "worktree", "add", "--detach", str(directory / "checkout"), row.target_commit)
    write(directory, "record.json", json.dumps(record(repo, row)))
    return repo, row


def test_drill_cli_freezes_only_reviewed_targets_and_restores_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, row = registered(tmp_path)
    draft = replace(row, target_oid="", target_commit="")
    monkeypatch.setattr(cli, "load_manifest", lambda *, frozen=True: (row if frozen else draft,))
    root = ["--root", str(tmp_path)]
    drill = tmp_path / "drill"
    assert cli.main(["history-check", *root, "--tag", row.target_tag]) == 0
    assert not (drill / "targets.bundle").exists()
    assert cli.main(["freeze", *root]) == 0
    assert json.loads((drill / "targets.json").read_text()) == [asdict(row)]
    assert cli.main(["freeze", *root]) == 1
    repo.rename(tmp_path / "unavailable")
    assert cli.main(["restore-check", *root, "--drill"]) == 0
    assert cli.main(["restore-check", *root]) == 1
    (restored,) = drill.glob("restore-*/repo")
    assert git(restored, "tag") == row.target_tag
    assert git(restored, "rev-parse", row.target_tag) == row.target_oid
    (drill / "targets.bundle.sha256").write_text("wrong")
    assert cli.main(["restore-check", *root, "--drill"]) == 1


@pytest.mark.parametrize("fault", ["missing", "drift", "other-head", "dirty", "no-tests"])
def test_history_check_prevents_freeze_on_identity_or_review_drift(
    tmp_path: Path, fault: str
) -> None:
    repo, row = registered(tmp_path)
    drill = tmp_path / "drill"
    path = drill / row.target_tag
    if fault == "missing":
        (path / "record.json").rename(path / "misplaced")
    elif fault == "drift":
        git(repo, "tag", "-fa", row.target_tag, "-m", "recreated")
    elif fault == "other-head":
        git(path / "checkout", "checkout", "--detach", row.source_commit)
    elif fault == "dirty":
        write(path / "checkout", MODULE, "# changed")
    else:
        data = record(repo, row)
        data["source"]["steps"] = {}
        write(path, "record.json", json.dumps(data))
    with pytest.raises(ValueError):
        history.history_check(tmp_path, (row,), row.target_tag)
    with pytest.raises(ValueError):
        history.freeze(tmp_path, (row,))
    assert not (drill / "targets.bundle").exists()


def test_formal_review_requires_own_source_control_and_recovery_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rehearsal, formal = tmp_path / "D", tmp_path / "M"
    repo, row = registered(rehearsal)
    formal.mkdir()
    rows = (row,)
    history.freeze(rehearsal, rows)
    restored = history.restore_drill(rehearsal, rows)
    snapshot.snapshot(formal, rows, repo=repo, remote=Service(repo, rows))
    checkout = formal / "history" / row.target_tag / "checkout"
    checkout.parent.mkdir(parents=True)
    git(restored, "worktree", "add", "--detach", str(checkout), row.target_commit)
    monkeypatch.setattr(history, "__file__", str(repo / "scripts/release_migration/history.py"))
    drill = rehearsal / "drill"
    registration = {
        "repository": str(restored),
        "bundle_sha256": snapshot._hash(drill / "targets.bundle"),
        "review_sha256": snapshot._hash(drill / "review.json"),
        "control_commit": git(repo, "rev-parse", "HEAD"),
    }
    write(formal, "history.json", json.dumps(registration))
    with pytest.raises(ValueError, match="control"):
        history.history_check(formal, rows, row.target_tag)
    git(repo, "commit", "--allow-empty", "-m", "separate control")
    registration["control_commit"] = git(repo, "rev-parse", "HEAD")
    write(formal, "history.json", json.dumps(registration))
    assert history.history_check(formal, rows, row.target_tag)["row"] == asdict(row)
    alias = tmp_path / "alias"
    alias.symlink_to(rehearsal, target_is_directory=True)
    linked = alias / restored.relative_to(rehearsal)
    write(formal, "history.json", json.dumps(dict(registration, repository=str(linked))))
    with pytest.raises(history.HistoryError, match="recovery registration"):
        history.history_check(formal, rows, row.target_tag)
    registration["control_commit"] = "b" * 40
    write(formal, "history.json", json.dumps(registration))
    with pytest.raises(ValueError, match="control"):
        history.history_check(formal, rows, row.target_tag)
    with pytest.raises(ValueError, match="rehearsal"):
        history.freeze(formal, rows)


def test_test_environment_must_match_historical_python(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    row = migration(repo)
    evidence = record(repo, row)
    for side in ("source", "target"):
        evidence[side]["environment"]["python"] = "3.10.8"
    with pytest.raises(ValueError, match="environment"):
        history.review(repo, row, (row,), evidence)


def test_unexpected_publication_workflow_blocks_rebuild(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    row = migration(repo)
    write(repo, ".github/workflows/bypass.yml", "on: push\npermissions: write-all\n")
    project(repo, "1.0.0", "1.0.0")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "unexpected publishing path")
    row = replace(row, source_commit=git(repo, "rev-parse", "HEAD"))
    with pytest.raises(ValueError, match="workflow"):
        history.expected_edits(repo, row, (row,))


def test_retained_original_keeps_annotated_identity_without_changes(tmp_path: Path) -> None:
    repo = tmp_path / "drill" / "repo"
    source = migration(repo)
    row = replace(
        source,
        mode="retain",
        target_tag=source.source_tag,
        target_oid=source.source_oid,
        target_commit=source.source_commit,
    )
    directory = repo.parent / row.target_tag
    directory.mkdir()
    git(repo, "worktree", "add", "--detach", str(directory / "checkout"), row.target_commit)
    write(directory, "record.json", json.dumps(record(repo, row)))
    assert history.history_check(tmp_path, (row,), row.target_tag)["differences"] == {}
    history.freeze(tmp_path, (row,))
    restored = history.restore_drill(tmp_path, (row,))
    assert git(restored, "rev-parse", row.target_tag) == source.source_oid
    with pytest.raises(ValueError, match="retained"):
        history.audit(repo, replace(source, mode="retain"), (source,))


def test_later_era_checks_both_wheels_and_candidate_suite(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    row = migration(repo)
    with (repo / "pyproject.toml").open("a") as handle:
        handle.write('[project.optional-dependencies]\nmcp = ["mcp"]\n')
    write(repo, "tests/mcp/wheel_smoke.py", "# wheel\n")
    write(repo, "tests/integration/test_installation_smoke.py", "# candidate\n")
    write(repo, ".github/workflows/ci.yml", "        run: uv sync --locked --extra mcp\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "MCP era")
    row = replace(row, source_commit=git(repo, "rev-parse", "HEAD"))
    profile = history.profile(repo, row)
    assert "uv sync --locked --extra mcp" in profile["ci"]
    assert "--extra mcp" in profile["steps"]["pytest"]
    assert "--mode base" in profile["steps"]["base"]
    assert "--mode mcp" in profile["steps"]["mcp"]
    assert "-k test_candidate" in profile["steps"]["candidate"]


def test_historical_build_tests_the_exact_tree_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "source"
    row = migration(repo)

    commands: list[list[str]] = []
    real_run = subprocess.run

    def invoke(command: list[str], **kwargs: Any) -> Any:
        if command[0] != "uv":
            return real_run(command, **kwargs)
        assert kwargs["cwd"] == repo and kwargs["check"]
        commands.append(command)
        if command == ["uv", "build"]:
            dist = repo / "dist"
            dist.mkdir()
            for name, data in packages("0.5.0").items():
                (dist / name).write_bytes(data)
            (dist / ".gitignore").write_text("*")

    monkeypatch.setattr(subprocess, "run", invoke)
    preparation.build(repo, row, (row,))
    assert commands == [
        ["uv", "sync", "--locked", "--all-groups"],
        ["uv", "run", "--locked", "pytest", "-q", "-rs"],
        ["uv", "build"],
    ]
    assert len(list((repo / "dist").iterdir())) == 2
    with pytest.raises(ValueError):
        preparation.build(repo, replace(row, mode="retain"), (row,))
    with pytest.raises(ValueError):
        preparation.build(repo, row, (row,))
    assert len(commands) == 3


def test_archive_run_requires_a_verified_preparation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit):
        cli.main(["archive-run", "--help"])
    help_text = capsys.readouterr().out
    assert all(option in help_text for option in ("archive-run", "--root", "--tag", "--run"))
    for invalid in ("-1", "001", "1/other"):
        assert (
            cli.main(["archive-run", "--root", str(tmp_path), "--tag", "v0.1.0", "--run", invalid])
            == 1
        )
    assert not (tmp_path / "target").exists()


def _zip(entries: dict[str, bytes]) -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for name, payload in entries.items():
            archive.writestr(name, payload)
    return stream.getvalue()


class PreparationService(Service):
    """Local REST responses with immutable preparation IDs and a synthetic signing witness."""

    def __init__(self, repo: Path, row: Row, control: str) -> None:
        super().__init__(repo, (row,))
        self.row = row
        self.control = control
        self.original = row.mode == "retain"
        self.payloads = (
            {a["name"]: self.files[a["id"]] for a in self.metadata[0]["assets"]}
            if self.original
            else packages(row.target_tag[1:])
        )
        repository = {"full_name": REPOSITORY}
        self.run: dict[str, Any] = dict(
            id=17,
            head_branch="main",
            head_sha=control,
            path=".github/workflows/release.yml",
            repository=repository,
            head_repository=repository,
            status="completed",
            conclusion="success",
            event="workflow_dispatch",
            run_attempt=1,
        )
        self.artifacts: list[dict[str, Any]] = []
        self.jobs: list[dict[str, Any]] = []
        self.blobs: dict[int, bytes] = {}
        self.invocation = "9" if self.original else "17"
        self.verified: list[str] = []
        self.authorized = True

    def refs(self) -> dict[str, tuple[str, str]]:
        tags = {self.row.source_tag, self.row.target_tag}
        return {name: pair for name, pair in super().refs().items() if name in tags}

    def upload(self, kind: str, number: int, entries: dict[str, bytes]) -> str:
        blob = _zip(entries)
        self.blobs[number] = blob
        digest = hashlib.sha256(blob).hexdigest()
        self.artifacts.append(
            dict(
                id=number,
                name=f"history-{kind}-17",
                expired=False,
                digest="sha256:" + digest,
                workflow_run={"id": 17, "head_sha": self.control},
            )
        )
        return digest

    def api(self, path: str) -> Any:
        routes = {
            "actions/runs/17": self.run,
            "actions/runs/17/jobs?per_page=100": dict(total_count=len(self.jobs), jobs=self.jobs),
            "actions/runs/17/artifacts?per_page=100": dict(
                total_count=len(self.artifacts), artifacts=self.artifacts
            ),
            "releases/tags/" + self.row.target_tag: self.metadata[0],
        }
        return routes[path]

    def proof(self, digest: str) -> list[dict[str, Any]]:
        def encoded(data: bytes) -> str:
            return base64.b64encode(data).decode()

        subjects = [
            {"name": name, "digest": {"sha256": hashlib.sha256(data).hexdigest()}}
            for name, data in self.payloads.items()
        ]
        invocation = f"https://github.com/{REPOSITORY}/actions/runs/{self.invocation}/attempts/1"
        statement = dict(
            subject=subjects, predicate={"runDetails": {"metadata": {"invocationId": invocation}}}
        )
        return [
            {
                "dsseEnvelope": {
                    "payload": encoded(json.dumps(statement).encode()),
                    "payloadType": "application/vnd.in-toto+json",
                    "signatures": [{"sig": encoded(b"signature")}],
                },
                "verificationMaterial": {"certificate": {"rawBytes": encoded(b"certificate")}},
            }
        ]

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(preparation, "github", self.api)
        monkeypatch.setattr(preparation, "Remote", lambda: self)
        monkeypatch.setattr(cli, "load_manifest", lambda: (self.row,))
        monkeypatch.setattr(history, "history_check", lambda *args: None)
        monkeypatch.setattr(
            preparation, "__file__", str(self.repo / "scripts/release_migration/preparation.py")
        )
        real_run = subprocess.run

        def invoke(cmd: list[str], **kwargs: Any) -> Any:
            if cmd[0] != "gh":
                return real_run(cmd, **kwargs)
            if cmd[1] == "api":
                assert cmd[cmd.index("--method") + 1] == "GET"
                assert cmd[-1].startswith(f"repos/{REPOSITORY}/actions/artifacts/")
                return subprocess.CompletedProcess(cmd, 0, self.blobs[int(cmd[-1].split("/")[-2])])
            assert cmd[1:3] == ["attestation", "verify"]
            assert kwargs["check"] and kwargs["capture_output"]
            expected = self.row.source_commit if self.original else self.control
            ref = "refs/tags/" + self.row.source_tag if self.original else "refs/heads/main"
            assert cmd[cmd.index("--source-ref") + 1] == ref
            assert cmd[cmd.index("--source-digest") + 1] == expected
            assert cmd[cmd.index("--signer-digest") + 1] == expected
            assert cmd[cmd.index("--signer-workflow") + 1] == (
                f"{REPOSITORY}/.github/workflows/release.yml"
            )
            assert json.loads(Path(cmd[cmd.index("--bundle") + 1]).read_text()) == self.proof("")[0]
            assert Path(cmd[3]).read_bytes() == self.payloads[Path(cmd[3]).name]
            if not self.authorized:
                raise subprocess.CalledProcessError(1, cmd)
            self.verified.append(Path(cmd[3]).name)
            return subprocess.CompletedProcess(cmd, 0, b"")

        monkeypatch.setattr(subprocess, "run", invoke)


def _preparation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, original: bool
) -> PreparationService:
    repo = tmp_path / "source-tree"
    row = migration(repo)
    if original:
        row = replace(
            row,
            mode="retain",
            target_tag=row.source_tag,
            target_oid=row.source_oid,
            target_commit=row.source_commit,
        )
    git(repo, "commit", "--allow-empty", "-m", "control")
    control = git(repo, "rev-parse", "HEAD")
    service = PreparationService(repo, row, control)
    checkout = tmp_path / "checkout"
    git(repo, "worktree", "add", "--detach", str(checkout), row.target_commit)
    service.install(monkeypatch)
    if original:
        snapshot.snapshot(tmp_path, (row,), repo=repo, remote=service)
    else:
        service.upload("input", 10, service.payloads)
    stage = tmp_path / "runner"
    stage.mkdir()
    preparation.prepare(stage, row, "17", control, checkout, service)
    pair = {p.name: p.read_bytes() for p in (stage / "dist").iterdir()}
    assert pair == service.payloads
    digest = service.upload("pair", 11, pair)
    preparation.seal(stage, row, "17", control, "11", digest)
    raw = (stage / "manifest.json").read_bytes()
    service.upload("manifest", 12, {"manifest.json": raw})
    name = f"History receipt {row.target_tag} 12 {hashlib.sha256(raw).hexdigest()}"
    service.jobs = [
        dict(name=name, status="completed", conclusion="success", run_id=17, run_attempt=1)
    ]
    return service


def _archive(root: Path, service: PreparationService) -> int:
    return cli.main(
        ["archive-run", "--root", str(root), "--tag", service.row.target_tag, "--run", "17"]
    )


@pytest.mark.parametrize("original", [False, True])
def test_archive_run_recovers_the_prepared_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, original: bool
) -> None:
    service = _preparation(tmp_path, monkeypatch, original)
    assert len(service.verified) == (2 if original else 0)
    assert _archive(tmp_path, service) == 0
    assert sorted(service.verified) == sorted(list(service.payloads) * (3 if original else 2))
    sealed = tmp_path / "target" / service.row.target_tag
    raw = (sealed / "manifest.json").read_bytes()
    assert raw == (tmp_path / "runner/manifest.json").read_bytes()
    data = json.loads(raw)
    assert data["row"] == asdict(service.row)
    assert data["control_sha"] == service.control
    assert data["artifact_id"] == 11 and data["prepare_run_id"] == "17"
    assert data["build_run_id"] == data["proof_run_id"] == service.invocation
    assert {p.name: p.read_bytes() for p in (sealed / "dist").iterdir()} == service.payloads
    assert set(json.loads((sealed / "provenance.json").read_text())) == {
        hashlib.sha256(payload).hexdigest() for payload in service.payloads.values()
    }
    service.artifacts.clear()
    assert _archive(tmp_path, service) == 0
    next((sealed / "dist").iterdir()).write_bytes(b"tampered")
    assert _archive(tmp_path, service) == 1
    assert (sealed / "manifest.json").read_bytes() == raw


@pytest.mark.parametrize(
    "fault",
    [
        "replace-pair",
        "replace-manifest",
        "incomplete",
        "wrong-workflow",
        "wrong-sha",
        "unapproved",
        "missing",
        "cancelled",
        "expired",
        "wrong-branch",
        "wrong-repository",
        "wrong-event",
        "replayed",
        "wrong-tag",
        "wrong-signature",
        "wrong-invocation",
        "wrong-digest",
        "wrong-artifact-head",
        "duplicate",
        "original-signature",
        "original-release",
        "original-asset",
        "old-run-failed",
    ],
)
def test_archive_run_rejects_untrusted_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    service = _preparation(tmp_path, monkeypatch, fault.startswith("original"))
    pair, manifest = service.artifacts[-2:]
    if fault == "replace-pair":
        service.blobs[99] = service.blobs[11]
        pair["id"] = 99
    elif fault == "replace-manifest":
        service.blobs[98] = service.blobs[12]
        manifest["id"] = 98
    elif fault == "incomplete":
        service.run.update(status="in_progress")
    elif fault == "wrong-workflow":
        service.run.update(path=".github/workflows/pr.yml")
    elif fault == "wrong-sha":
        service.run.update(head_sha=service.row.target_commit)
    elif fault == "unapproved":
        service.jobs.clear()
    elif fault == "missing":
        service.blobs[11] = _zip(dict(list(service.payloads.items())[:1]))
    elif fault == "cancelled":
        service.run.update(conclusion="cancelled")
    elif fault == "expired":
        pair["expired"] = True
    elif fault == "wrong-branch":
        service.run.update(head_branch=service.row.target_tag)
    elif fault == "wrong-repository":
        service.run.update(head_repository={"full_name": "other/fork"})
    elif fault == "wrong-event":
        service.run.update(event="push")
    elif fault == "replayed":
        service.run.update(run_attempt=2)
    elif fault == "wrong-tag":
        job = service.jobs[0]
        job["name"] = job["name"].replace(service.row.target_tag, "v0.28.0")
    elif fault in ("wrong-signature", "original-signature"):
        service.authorized = False
    elif fault == "wrong-invocation":
        service.invocation = "16"
    elif fault == "wrong-digest":
        service.jobs[0]["name"] = service.jobs[0]["name"][:-64] + "7" * 64
    elif fault == "wrong-artifact-head":
        pair["workflow_run"]["head_sha"] = service.row.target_commit
    elif fault == "duplicate":
        service.artifacts.append(dict(pair))
    elif fault == "original-release":
        service.metadata[0]["id"] += 1
    elif fault == "original-asset":
        service.metadata[0]["assets"][0]["id"] += 10
    else:
        service.jobs[0]["conclusion"] = "failure"
    assert _archive(tmp_path, service) == 1
    assert not (tmp_path / "target" / service.row.target_tag).exists()


@pytest.mark.parametrize("fault", ["script", "output", "missing", "traversal", "symlink"])
def test_preparation_rejects_untrusted_runner_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    service = _preparation(tmp_path, monkeypatch, False)
    payloads = service.payloads.copy()
    if fault == "missing":
        payloads.popitem()
    elif fault == "output":
        payloads["manifest.json"] = b"new_output=malicious"
    elif fault == "script":
        payloads[".hidden.py"] = b"raise SystemExit(1)"
    elif fault == "traversal":
        payloads["../runner.py"] = b"raise SystemExit(1)"
    service.artifacts.clear()
    service.upload("input", 18, payloads)
    if fault == "symlink":
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            for name, data in payloads.items():
                node = zipfile.ZipInfo(name)
                node.external_attr = 0o120777 << 16
                archive.writestr(node, data)
        service.blobs[18] = stream.getvalue()
        service.artifacts[0]["digest"] = "sha256:" + hashlib.sha256(service.blobs[18]).hexdigest()
    stage = tmp_path / "verify"
    stage.mkdir()
    with pytest.raises(ValueError, match="artifact"):
        preparation.prepare(
            stage, service.row, "17", service.control, tmp_path / "checkout", service
        )
    assert not (stage / "checked.json").exists()
    assert not (tmp_path / "runner.py").exists()


def test_preparation_receipt_fixes_the_git_blob_ids_without_writing_objects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    service = _preparation(tmp_path, monkeypatch, False)
    output = capsys.readouterr().out.splitlines()
    names = sorted(service.payloads)
    assert names[0].endswith(".whl")
    expected = [
        git(service.repo, "hash-object", "--no-filters", str(tmp_path / "runner/dist" / name))
        for name in names
    ]
    assert "blob_oids=" + " ".join(expected) in output
