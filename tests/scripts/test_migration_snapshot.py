"""End-to-end recovery from a synthetic repository and a local release service."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import tarfile
import zipfile
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from scripts.release_migration.manifest import Row
from scripts.release_migration.snapshot import (
    Remote,
    create_bundle,
    remote_refs,
    restore_check,
    restore_targets,
    snapshot,
)
from scripts.verify_release_version import verify_tag_commit


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "tag.gpgSign=false",
            "-c",
            "commit.gpgSign=false",
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def packages(version: str) -> dict[str, bytes]:
    metadata = f"Name: agent-search-gateway\nVersion: {version}\n".encode()
    stem = "agent_search_gateway-" + version
    wheel, sdist = io.BytesIO(), io.BytesIO()
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr(f"{stem}.dist-info/METADATA", metadata)
    with tarfile.open(fileobj=sdist, mode="w:gz") as tar:
        info = tarfile.TarInfo(f"{stem}/PKG-INFO")
        info.size = len(metadata)
        tar.addfile(info, io.BytesIO(metadata))
    return {f"{stem}-py3-none-any.whl": wheel.getvalue(), f"{stem}.tar.gz": sdist.getvalue()}


def setup_source(tmp_path: Path) -> tuple[Path, Path, Row]:
    repo, remote = tmp_path / "local", tmp_path / "remote"
    repo.mkdir()
    git(repo, "init", "--template=", "-b", "main")
    (repo / "source").write_text("original")
    git(repo, "add", "source")
    git(repo, "commit", "-m", "original")
    tag = "v7.2.0"
    git(repo, "tag", "-a", tag, "-m", "original")
    git(repo, "branch", tag)
    git(repo, "clone", "--no-local", ".", str(remote))
    row = Row(
        tag,
        git(repo, "rev-parse", "refs/tags/" + tag),
        git(repo, "rev-parse", "HEAD"),
        "v0.9.0",
        "c" * 40,
        "d" * 40,
        "rebuild",
        True,
    )
    return repo, remote, row


class Service(Remote):
    def __init__(self, repo: Path, rows: tuple[Row, ...]) -> None:
        self.repo = repo
        self.files: dict[int, bytes] = {}
        self.metadata: list[dict[str, Any]] = []
        self.pypi: dict[str, list[dict[str, Any]]] = {}
        for index, row in enumerate(rows, 1):
            assets = []
            links = []
            for name, data in packages(row.source_tag[1:]).items():
                number = len(self.files) + 1
                self.files[number] = data
                sha = hashlib.sha256(data).hexdigest()
                assets.append(
                    {"id": number, "name": name, "size": len(data), "digest": "sha256:" + sha}
                )
                links.append(
                    {
                        "filename": name,
                        "size": len(data),
                        "digests": {"sha256": sha},
                        "yanked": False,
                        "url": "temporary-link",
                        "number": number,
                    }
                )
            self.metadata.append(
                {
                    "id": index,
                    "tag_name": row.source_tag,
                    "name": row.source_tag,
                    "body": "notes",
                    "draft": False,
                    "prerelease": False,
                    "published_at": "2026-01-01T00:00:00Z",
                    "assets": assets,
                }
            )
            if row.old_pypi:
                self.pypi[row.source_tag[1:]] = links

    def refs(self) -> dict[str, tuple[str, str]]:
        return remote_refs(str(self.repo))

    def releases(self) -> list[dict[str, Any]]:
        return self.metadata

    def index(self) -> dict[str, list[dict[str, Any]]]:
        return self.pypi

    def proof(self, digest: str) -> list[dict[str, Any]]:
        return [{"subject": digest}]

    def package(self, entry: dict[str, Any]) -> bytes:
        return self.files[entry["number"]]

    def asset(self, asset_id: int) -> bytes:
        return self.files[asset_id]


def test_restore_detects_recreated_annotated_tag_at_same_commit(tmp_path: Path) -> None:
    repo, remote, row = setup_source(tmp_path)
    service = Service(remote, (row,))
    source = snapshot(tmp_path, (row,), repo=repo, remote=service)
    receipt = source / row.source_tag / "release.json"
    before = receipt.read_bytes()
    assert b"temporary-link" not in before
    git(remote, "tag", "-f", "-a", row.source_tag, "-m", "recreated")
    assert git(remote, "rev-parse", "refs/tags/" + row.source_tag) != row.source_oid
    assert verify_tag_commit(row.source_tag, root=remote) == row.source_commit
    with pytest.raises(ValueError, match="changed remote tag"):
        snapshot(tmp_path, (row,), repo=repo, remote=service)
    assert receipt.read_bytes() == before
    restored = restore_check(tmp_path, (row,))[row.source_tag]
    assert restored["release"]["body"] == "notes"
    assert restored["dist"] == restored["pypi"]
    assert len(restored["provenance"]) == 2


def test_moved_tag(tmp_path: Path) -> None:
    repo, remote, row = setup_source(tmp_path)
    git(remote, "commit", "--allow-empty", "-m", "new")
    git(remote, "tag", "-f", "-a", row.source_tag, "-m", "moved")
    with pytest.raises(ValueError, match="changed remote tag"):
        snapshot(tmp_path, (row,), repo=repo, remote=Service(remote, (row,)))
    assert not (tmp_path / "source").exists()


def test_partial_clone_offline(tmp_path: Path) -> None:
    repo, remote, row = setup_source(tmp_path)
    git(repo, "config", "remote.origin.promisor", "true")
    git(repo, "config", "remote.origin.url", "file:///not/a/remote")
    with pytest.raises(ValueError, match="incomplete repository"):
        snapshot(tmp_path, (row,), repo=repo, remote=Service(remote, (row,)))
    assert not (tmp_path / "source").exists()


def test_missing_backup(tmp_path: Path) -> None:
    repo, remote, row = setup_source(tmp_path)
    source = snapshot(tmp_path, (row,), repo=repo, remote=Service(remote, (row,)))
    (source / "refs.bundle").unlink()
    with pytest.raises((ValueError, FileNotFoundError)):
        restore_check(tmp_path, (row,))


def test_branch_with_same_name_cannot_supply_tag(tmp_path: Path) -> None:
    repo, remote, row = setup_source(tmp_path)
    git(repo, "tag", "-d", row.source_tag)
    with pytest.raises(ValueError, match="missing annotated tag"):
        snapshot(tmp_path, (row,), repo=repo, remote=Service(remote, (row,)))


def test_occupied_target(tmp_path: Path) -> None:
    repo, remote, row = setup_source(tmp_path)
    git(remote, "tag", "-a", row.target_tag, "-m", "occupied")
    with pytest.raises(ValueError, match="occupied target"):
        snapshot(tmp_path, (row,), repo=repo, remote=Service(remote, (row,)))


def test_rate_limit_is_unknown_and_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from scripts.release_migration import __main__ as cli

    repo, remote, row = setup_source(tmp_path)
    service = Service(remote, (row,))

    def limited() -> list[dict[str, Any]]:
        raise OSError("rate limit ?signature=SECRET")

    monkeypatch.chdir(repo)
    monkeypatch.setattr(service, "releases", limited)
    monkeypatch.setattr(cli, "load_manifest", lambda: (row,))
    monkeypatch.setattr(cli, "Remote", lambda: service)
    assert cli.main(["snapshot", "--root", str(tmp_path)]) == 1
    output = capsys.readouterr()
    assert "SECRET" not in output.err + output.out
    assert not (tmp_path / "source").exists()


def test_61_original_assets_cannot_pass_restore(tmp_path: Path) -> None:
    repo, _, first = setup_source(tmp_path)
    rows = [first]
    for number in range(1, 31):
        tag = f"v9.0.{number}"
        git(repo, "commit", "--allow-empty", "-m", tag)
        git(repo, "tag", "-a", tag, "-m", tag)
        rows.append(
            Row(
                tag,
                git(repo, "rev-parse", "refs/tags/" + tag),
                git(repo, "rev-parse", "HEAD"),
                f"v0.1.{number}",
                "f" * 40,
                "e" * 40,
                "rebuild",
                number <= 8,
            )
        )
    service = Service(repo, tuple(rows))
    source = snapshot(tmp_path, tuple(rows), repo=repo, remote=service)
    assert len(list(source.glob("*/dist/*"))) == 62
    assert len(list(source.glob("*/pypi/*"))) == 18
    assert len(restore_check(tmp_path, tuple(rows))) == 31
    next((source / rows[-1].source_tag / "dist").iterdir()).unlink()
    with pytest.raises(ValueError, match="invalid local distributions"):
        restore_check(tmp_path, tuple(rows))


def test_duplicate_draft_is_not_a_second_source(tmp_path: Path) -> None:
    repo, remote, row = setup_source(tmp_path)
    service = Service(remote, (row,))
    service.metadata.append(dict(service.metadata[0], id=7, draft=True))
    with pytest.raises(ValueError, match="draft"):
        snapshot(tmp_path, (row,), repo=repo, remote=service)


def test_repeated_read_rejects_changed_release(tmp_path: Path) -> None:
    repo, remote, row = setup_source(tmp_path)
    service = Service(remote, (row,))
    source = snapshot(tmp_path, (row,), repo=repo, remote=service)
    receipt = source / row.source_tag / "release.json"
    before = receipt.read_bytes()
    service.metadata[0]["id"] += 100
    with pytest.raises(ValueError, match="changed original"):
        snapshot(tmp_path, (row,), repo=repo, remote=service)
    assert receipt.read_bytes() == before


def deployed_target(tmp_path: Path) -> tuple[Path, Row, Service]:
    repo, remote, row = setup_source(tmp_path)
    git(remote, "commit", "--allow-empty", "-m", row.target_tag)
    git(remote, "tag", "-a", row.target_tag, "-m", row.target_tag)
    row = replace(
        row,
        target_oid=git(remote, "rev-parse", "refs/tags/" + row.target_tag),
        target_commit=git(remote, "rev-parse", "HEAD"),
    )
    service = Service(remote, (row, replace(row, source_tag=row.target_tag)))
    return repo, row, service


@pytest.mark.parametrize(("github", "pypi"), [(0, None), (None, 1), (0, 1), (1, 1)])
def test_partial_target_keeps_each_sides_verified_bytes(
    tmp_path: Path, github: int | None, pypi: int | None
) -> None:
    repo, row, service = deployed_target(tmp_path)
    version = row.target_tag[1:]
    if github is not None:
        service.metadata[1]["assets"].pop(github)
    if pypi is not None:
        service.pypi[version].pop(pypi)
    snapshot(tmp_path, (row,), repo=repo, remote=service)
    [observed] = (tmp_path / "observed").iterdir()
    target = observed / row.target_tag
    files = json.loads((target / "release.json").read_text())["dist"]
    index = json.loads((target / "pypi.json").read_text())
    missing_by_service = json.loads((target / "missing.json").read_text())
    for folder, records, missing in (("dist", files, github), ("pypi", index, pypi)):
        expected = set(packages(version))
        recorded = {f["filename"] for f in records}
        service_name = "github" if folder == "dist" else "pypi"
        assert missing_by_service[service_name] == sorted(expected - recorded)
        assert len(records) == (2 if missing is None else 1)
        for record in records:
            data = (target / folder / record["filename"]).read_bytes()
            assert hashlib.sha256(data).hexdigest() == record["sha256"]
    assert len(restore_check(tmp_path, (row,))[row.source_tag]["dist"]) == 2


@pytest.mark.parametrize("empty", ["github", "pypi", "empty-release"])
def test_single_remote_file_is_a_partial_observation(tmp_path: Path, empty: str) -> None:
    repo, row, service = deployed_target(tmp_path)
    version = row.target_tag[1:]
    if empty == "pypi":
        del service.pypi[version]
        service.metadata[1]["assets"].pop()
    else:
        service.pypi[version].pop()
        if empty == "github":
            service.metadata.pop()
        else:
            service.metadata[1]["assets"].clear()
    snapshot(tmp_path, (row,), repo=repo, remote=service)
    [observed] = (tmp_path / "observed").iterdir()
    target = observed / row.target_tag
    missing = json.loads((target / "missing.json").read_text())
    assert len(missing["github"]) == (1 if empty == "pypi" else 2)
    assert len(missing["pypi"]) == (2 if empty == "pypi" else 1)
    folder = "dist" if empty == "pypi" else "pypi"
    [archive] = (target / folder).iterdir()
    assert archive.read_bytes() == service.files[3]


def test_partial_target_does_not_relax_original_pair(tmp_path: Path) -> None:
    repo, row, service = deployed_target(tmp_path)
    service.metadata[0]["assets"].pop()
    with pytest.raises(ValueError, match="invalid local distributions"):
        snapshot(tmp_path, (row,), repo=repo, remote=service)


def test_partial_target_still_checks_archive_identity(tmp_path: Path) -> None:
    repo, row, service = deployed_target(tmp_path)
    assets = service.metadata[1]["assets"]
    assets.pop()
    data = service.files[1]
    service.files[assets[0]["id"]] = data
    assets[0].update(size=len(data), digest="sha256:" + hashlib.sha256(data).hexdigest())
    with pytest.raises(ValueError, match="invalid local distributions"):
        snapshot(tmp_path, (row,), repo=repo, remote=service)


def test_existing_target_is_separate(tmp_path: Path) -> None:
    repo, row, service = deployed_target(tmp_path)
    source = snapshot(tmp_path, (row,), repo=repo, remote=service)
    assert not (source / row.target_tag).exists()
    observed = tmp_path / "observed"
    assert len(list(observed.glob(f"*/{row.target_tag}/dist/*"))) == 2
    assert len(list(observed.glob(f"*/{row.target_tag}/pypi/*"))) == 2
    snapshot(tmp_path, (row,), repo=repo, remote=service)
    assert len(list(observed.glob(f"*/{row.target_tag}/pypi/*"))) == 4


def test_partial_cleanup_needs_original_intent_and_target(tmp_path: Path) -> None:
    from scripts.release_migration.ledger import Access, Fact, Intent, Ledger, fingerprint

    repo, row, service = deployed_target(tmp_path)
    source = snapshot(tmp_path, (row,), repo=repo, remote=service)
    original = (source / "index.json").read_bytes()
    release = service.metadata.pop(0)
    with pytest.raises(ValueError, match="unverified cleanup"):
        snapshot(tmp_path, (row,), repo=repo, remote=service)
    ledger = Ledger(tmp_path)
    ledger.pin_rules("a" * 64, lambda item: Fact(item.exact_id, item.before))
    intent = Intent("cleanup", "release", "1", row.source_tag, fingerprint(release), "absent")
    service.metadata.insert(0, release)

    def read(item: Intent) -> Fact:
        present = item.service == "rules" or release in service.metadata
        return Fact(item.exact_id, item.before if present else "absent")

    ledger.issue(intent, read, lambda: service.metadata.remove(release), Access(True, True, True))
    assert ledger.verified(intent)
    with pytest.raises(ValueError, match="unverified cleanup"):
        snapshot(tmp_path, (row,), repo=repo, remote=service)
    snapshot(
        tmp_path, (row,), repo=repo, remote=service, accepted=lambda candidate: candidate == row
    )
    assert (source / "index.json").read_bytes() == original
    service.pypi[row.target_tag[1:]].pop()
    with pytest.raises(ValueError, match="invalid local distributions"):
        snapshot(tmp_path, (row,), repo=repo, remote=service, accepted=lambda _: True)


def test_occupied_local_target(tmp_path: Path) -> None:
    repo, remote, row = setup_source(tmp_path)
    git(repo, "tag", "-a", row.target_tag, "-m", "occupied")
    with pytest.raises(ValueError, match="occupied target"):
        snapshot(tmp_path, (row,), repo=repo, remote=Service(remote, (row,)))


def test_previous_receipt_prevents_resealing_lost_backup(tmp_path: Path) -> None:
    repo, remote, row = setup_source(tmp_path)
    service = Service(remote, (row,))
    source = snapshot(tmp_path, (row,), repo=repo, remote=service)
    source.rename(tmp_path / "misplaced")
    with pytest.raises(ValueError, match="missing original snapshot"):
        snapshot(tmp_path, (row,), repo=repo, remote=service)
    assert not source.exists()


def test_cli_recovers_with_no_network_or_original_repository(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts.release_migration import __main__ as cli

    repo, remote, row = setup_source(tmp_path)
    service = Service(remote, (row,))
    monkeypatch.chdir(repo)
    monkeypatch.setattr(cli, "load_manifest", lambda: (row,))
    monkeypatch.setattr(cli, "Remote", lambda: service)
    assert cli.main(["snapshot", "--root", str(tmp_path)]) == 0
    monkeypatch.chdir(tmp_path)
    git(repo, "tag", "-d", row.source_tag)
    monkeypatch.setattr(cli, "Remote", lambda: pytest.fail("unexpected service"))
    assert cli.main(["restore-check", "--root", str(tmp_path)]) == 0
    path = tmp_path / "source" / row.source_tag / "release.json"
    path.write_bytes(path.read_bytes().replace(b"notes", b"edited"))
    assert cli.main(["restore-check", "--root", str(tmp_path)]) == 1


@pytest.mark.parametrize("field", ["digest", "name", "size"])
def test_corrupt_asset_is_never_sealed(tmp_path: Path, field: str) -> None:
    repo, remote, row = setup_source(tmp_path)
    service = Service(remote, (row,))
    service.metadata[0]["assets"][0][field] = {"digest": "bad", "name": "../escape", "size": 1}[
        field
    ]
    with pytest.raises(ValueError, match="distribution"):
        snapshot(tmp_path, (row,), repo=repo, remote=service)
    assert not (tmp_path / "source").exists()


def test_drill_restore_requires_every_frozen_tag_object(tmp_path: Path) -> None:
    repo, _, row = setup_source(tmp_path)
    git(repo, "commit", "--allow-empty", "-m", "target")
    git(repo, "tag", "-a", row.target_tag, "-m", "target")
    frozen = replace(
        row,
        target_commit=git(repo, "rev-parse", "HEAD"),
        target_oid=git(repo, "rev-parse", row.target_tag),
    )
    git(repo, "tag", "-a", "-f", row.target_tag, "-m", "retagged")
    assert verify_tag_commit(row.target_tag, root=repo) == frozen.target_commit
    drift = git(repo, "rev-parse", row.target_tag)
    assert drift != frozen.target_oid
    bundle = tmp_path / "targets.bundle"
    refs = {row.target_tag: (drift, frozen.target_commit)}
    create_bundle(repo, bundle, refs)
    with pytest.raises(ValueError, match="unexpected bundle refs"):
        restore_targets(tmp_path / "empty", bundle, (frozen,))


@pytest.mark.parametrize("fault", ["wrong-parent", "reused", "missing"])
def test_drill_restore_checks_frozen_ancestry(tmp_path: Path, fault: str) -> None:
    repo, _, row = setup_source(tmp_path)
    if fault == "wrong-parent":
        git(repo, "commit", "--allow-empty", "-m", "wrong parent")
    if fault != "reused":
        git(repo, "commit", "--allow-empty", "-m", "target")
    git(repo, "tag", "-a", row.target_tag, "-m", "target")
    frozen = replace(
        row,
        target_commit=git(repo, "rev-parse", "HEAD"),
        target_oid=git(repo, "rev-parse", row.target_tag),
    )
    bundle = tmp_path / "targets.bundle"
    create_bundle(repo, bundle, {row.target_tag: (frozen.target_oid, frozen.target_commit)})
    rows = (frozen, replace(row, target_tag="v0.10.0")) if fault == "missing" else (frozen,)
    error = "unexpected bundle refs" if fault == "missing" else "parent"
    with pytest.raises(ValueError, match=error):
        restore_targets(tmp_path / "empty", bundle, rows)
