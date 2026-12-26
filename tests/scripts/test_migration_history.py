"""Historical source and migration diffs in isolated local repositories."""

from __future__ import annotations

import json
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import pytest

from scripts import verify_release_version as versions
from scripts.release_migration import __main__ as cli
from scripts.release_migration import history, snapshot
from scripts.release_migration.manifest import Row
from tests.scripts.test_migration_snapshot import Service, git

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
