"""Read-only historical preparation and archival of a single reviewed release."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import io
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

from scripts.verify_pypi_distributions import _digest, _filenames, _json_object

from . import history, snapshot
from .ledger import REPOSITORY, fingerprint, github
from .manifest import (
    Row,
    load_manifest,
    positive_id,
    preparation_manifest,
    release_event,
    reviewed_target,
)
from .snapshot import Record, Remote

WORKFLOW = ".github/workflows/release.yml"


def build(repo: Path, row: Row, rows: tuple[Row, ...]) -> None:
    """Only the unprivileged historical runner invokes project code."""
    dist = repo / "dist"
    if row.mode != "rebuild" or dist.exists() or dist.is_symlink():
        raise ValueError("expected a new historical build")
    snapshot.check_checkout(repo, row)
    steps = history.audit(repo, row, rows)["profile"]["steps"]
    for key in ("sync", "pytest", "docs", "build"):
        if key == "docs" and key not in steps:
            continue
        subprocess.run(shlex.split(steps[key]), cwd=repo, check=True)
    marker = dist / ".gitignore"
    if not dist.is_symlink() and not marker.is_symlink() and marker.is_file():
        marker.unlink()
    snapshot.rebuilt_pair(dist, row, repo=repo)


def _list(run: str, kind: str) -> list[Record]:
    data = github(f"actions/runs/{positive_id(run)}/{kind}?per_page=100")
    if (
        not isinstance(data, dict)
        or not isinstance(data[kind], list)
        or len(data[kind]) != data["total_count"]
    ):
        raise ValueError("incomplete run inventory")
    return list(data[kind])


def _artifact(entries: list[Record], run: str, kind: str, control: str) -> Record:
    (entry,) = [a for a in entries if a["name"] == f"history-{kind}-{run}"]
    if type(entry["id"]) is not int or entry["id"] <= 0 or entry["expired"] is not False:
        raise ValueError("missing or expired artifact")
    origin = entry.get("workflow_run")
    if origin is not None and (origin["id"] != int(run) or origin["head_sha"] != control):
        raise ValueError("wrong artifact run")
    return entry


def _download(entry: Record, directory: Path, names: set[str]) -> None:
    """Never extract an arbitrary artifact path or accept a historical output script."""
    blob = subprocess.run(
        [
            "gh",
            "api",
            "--hostname",
            "github.com",
            "--method",
            "GET",
            f"repos/{REPOSITORY}/actions/artifacts/{entry['id']}/zip",
        ],
        check=True,
        capture_output=True,
        timeout=120,
    ).stdout
    if entry["digest"] != "sha256:" + hashlib.sha256(blob).hexdigest():
        raise ValueError("artifact digest mismatch")
    directory.mkdir(mode=0o700, exist_ok=True)
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            if len(archive.infolist()) != len(names) or set(archive.namelist()) != names:
                raise ValueError("unexpected artifact members")
            for item in archive.infolist():
                if (
                    item.orig_filename != item.filename
                    or stat.S_IFMT(item.external_attr >> 16) not in (0, stat.S_IFREG)
                    or item.file_size > 64 * 1024**2
                ):
                    raise ValueError("unsafe artifact member")
                with (directory / item.filename).open("xb") as output:
                    output.write(archive.read(item))
    except (RuntimeError, zipfile.BadZipFile, EOFError):
        raise ValueError("invalid workflow artifact") from None


def _proofs(files: list[Record], remote: Remote) -> Record:
    return {f["sha256"]: remote.proof(f["sha256"]) for f in files}


def _verify_signatures(
    dist: Path, files: list[Record], proofs: Record, row: Row, control: str, run: str
) -> str:
    """Check actual signatures, workflow, source ref, commit and signed run identity."""
    retained = row.mode == "retain"
    ref = "refs/tags/" + row.source_tag if retained else "refs/heads/main"
    sha = row.source_commit if retained else control
    invocations = set()
    for file in files:
        candidates = []
        for bundle in proofs[file["sha256"]]:
            if not snapshot._has_subject([bundle], file):
                continue
            statement: Record = _json_object(
                base64.b64decode(bundle["dsseEnvelope"]["payload"], validate=True)
            )
            invocation = statement["predicate"]["runDetails"]["metadata"]["invocationId"]
            match = re.fullmatch(
                rf"https://github\.com/{REPOSITORY}/actions/runs/([1-9][0-9]*)/attempts/([1-9][0-9]*)",
                invocation,
            )
            if match and (retained or match.groups() == (run, "1")):
                candidates.append((match.groups(), bundle))
        (chosen,) = candidates
        identity, bundle = chosen
        invocations.add(identity)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "proof.json"
            snapshot._save(path, bundle)
            subprocess.run(
                [
                    "gh",
                    "attestation",
                    "verify",
                    str(dist / file["filename"]),
                    "--hostname",
                    "github.com",
                    "--repo",
                    REPOSITORY,
                    "--bundle",
                    str(path),
                    "--deny-self-hosted-runners",
                    "--signer-workflow",
                    f"{REPOSITORY}/{WORKFLOW}",
                    "--source-ref",
                    ref,
                    "--source-digest",
                    sha,
                    "--signer-digest",
                    sha,
                ],
                check=True,
                capture_output=True,
                timeout=90,
            )
    ((builder, _),) = invocations
    return str(builder)


def _release(row: Row) -> Record:
    response = github("releases/tags/" + row.target_tag)
    if not isinstance(response, dict) or response["tag_name"] != row.target_tag:
        raise ValueError("wrong release")
    return snapshot._release(response)


def _origin(release: Record, proofs: Record, builder: str) -> Record:
    assets = {asset["name"]: asset["id"] for asset in release["assets"]}
    if (
        len(assets) != 2
        or any(type(value) is not int or value <= 0 for value in assets.values())
        or len(set(assets.values())) != 2
    ):
        raise ValueError("invalid original asset identities")
    return {
        "asset_ids": assets,
        "release_id": release["id"],
        "release_sha256": fingerprint(release),
        "proofs_sha256": fingerprint(proofs),
        "run_id": builder,
    }


def prepare(stage: Path, row: Row, run: str, control: str, repo: Path, remote: Remote) -> None:
    """Fresh verification runner. No executable or output comes from a historical job."""
    dist = stage / "dist"
    origin: Record = {}
    version = row.target_tag[1:]
    if row.mode == "retain":
        release = _release(row)
        files = snapshot._download(remote, dist, version, release["assets"])
        proofs = _proofs(files, remote)
        origin = _origin(
            release, proofs, _verify_signatures(dist, files, proofs, row, control, run)
        )
    else:
        snapshot.check_checkout(repo, row)
        snapshot.check_parent(repo, row)
        candidate = _artifact(_list(run, "artifacts"), run, "input", control)
        _download(candidate, dist, set(_filenames(version)))
        files = snapshot.rebuilt_pair(dist, row, repo=repo)
    snapshot._save(stage / "checked.json", {"dist": files, "origin": origin})


def _blob_oids(dist: Path, version: str) -> str:
    # hash-object without -w computes identifiers only. The manifest still binds SHA-256.
    names = _filenames(version)
    oids = snapshot._git(dist, "hash-object", "--no-filters", "--", *names).splitlines()
    if len(set(oids)) != 2 or not re.fullmatch(r"[0-9a-f]{40} [0-9a-f]{40}", " ".join(oids)):
        raise ValueError("invalid recovery identifiers")
    return " ".join(oids)


def seal(stage: Path, row: Row, run: str, control: str, pair_id: str, digest: str) -> None:
    checked = snapshot._read(stage / "checked.json")
    files = snapshot._files(stage / "dist", row.target_tag[1:])
    if files != checked["dist"]:
        raise ValueError("changed prepared pair")
    data = preparation_manifest(
        row, run, control, files, checked["origin"], pair_id, digest.removeprefix("sha256:")
    )
    raw = json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    with (stage / "manifest.json").open("xb") as output:
        output.write(raw)
    if row.mode == "rebuild":
        print("blob_oids=" + _blob_oids(stage / "dist", row.target_tag[1:]))
    print("sha256=" + hashlib.sha256(raw).hexdigest())
    print(
        "hashes=" + json.dumps({f["filename"]: f["sha256"] for f in files}, separators=(",", ":"))
    )


def _receipt(row: Row, run: str, control: str) -> tuple[int, str, Record]:
    data = github(f"actions/runs/{positive_id(run)}")
    if (
        not isinstance(data, dict)
        or data["id"] != int(run)
        or data["run_attempt"] != 1
        or data["event"] != "workflow_dispatch"
        or data["path"] != WORKFLOW
        or data["repository"]["full_name"] != REPOSITORY
        or data["head_repository"]["full_name"] != REPOSITORY
        or data["head_branch"] != "main"
        or data["head_sha"] != control
        or data["status"] != "completed"
        or data["conclusion"] != "success"
    ):
        raise ValueError("wrong or incomplete preparation")
    (receipt,) = [j for j in _list(run, "jobs") if j["name"].startswith("History receipt ")]
    if (
        receipt["status"] != "completed"
        or receipt["conclusion"] != "success"
        or receipt["run_id"] != int(run)
        or receipt["run_attempt"] != 1
    ):
        raise ValueError("missing preparation receipt")
    prefix = "History receipt " + row.target_tag + " "
    if not receipt["name"].startswith(prefix):
        raise ValueError("wrong preparation receipt")
    number, digest = receipt["name"][len(prefix) :].split(" ")
    return positive_id(number), _digest(digest), receipt


def _read_manifest(stage: Path, digest: str) -> Record:
    path = stage / "manifest.json"
    if path.is_symlink() or not path.is_file():
        raise ValueError("missing prepared manifest")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("replaced preparation manifest")
    return _json_object(raw)


def _check_pair(
    stage: Path,
    row: Row,
    run: str,
    control: str,
    digest: str,
    remote: Remote,
    original: Record | None,
    *,
    existing: bool,
    recovered: Record | None = None,
) -> Record:
    manifest = recovered if recovered is not None else _read_manifest(stage, digest)
    dist = stage / "dist"
    files = snapshot._files(dist, row.target_tag[1:])
    proofs = snapshot._read(stage / "provenance.json") if existing else _proofs(files, remote)
    builder = _verify_signatures(dist, files, proofs, row, control, run)
    origin: Record = {}
    if row.mode == "retain":
        release = _release(row)
        origin = _origin(release, proofs, builder)
        if original is None and not existing and recovered is None:
            live = snapshot._download(
                remote, stage / "github", row.target_tag[1:], release["assets"]
            )
            if live != files:
                raise ValueError("changed retained distributions")
        if original is not None:
            snapshot.retained_pair(dist, row, original=original, release=release, provenance=proofs)
    expected = preparation_manifest(
        row, run, control, files, origin, str(manifest["artifact_id"]), manifest["artifact_sha256"]
    )
    if fingerprint(expected) != digest:
        raise ValueError("inconsistent historical preparation")
    if not existing:
        snapshot._save(stage / "provenance.json", proofs)
    return expected


def _restore_archive(dist: Path, version: str, job: Record) -> None:
    """Only GET the two public Git blobs named by the successful preparation."""
    (witness,) = [s for s in job["steps"] if s["name"].startswith("Recovery blobs ")]
    oids = witness["name"].removeprefix("Recovery blobs ")
    if (
        witness["conclusion"] != "success"
        or not re.fullmatch(r"[0-9a-f]{40} [0-9a-f]{40}", oids)
        or len(set(oids.split())) != 2
    ):
        raise ValueError("missing approved recovery identifiers")
    dist.mkdir(mode=0o700, parents=True)
    for name, oid in zip(_filenames(version), oids.split(), strict=True):
        blob = github(f"git/blobs/{oid}")
        if (
            not isinstance(blob, dict)
            or blob["sha"] != oid
            or blob["encoding"] != "base64"
            or type(blob["size"]) is not int
            or not 0 < blob["size"] <= 64 * 1024**2
            or not isinstance(blob["content"], str)
        ):
            raise ValueError("invalid recovery blob")
        payload = base64.b64decode(blob["content"].replace("\n", ""), validate=True)
        if len(payload) != blob["size"]:
            raise ValueError("incomplete recovery blob")
        with (dist / name).open("xb") as output:
            output.write(payload)
    if _blob_oids(dist, version) != oids:
        raise ValueError("changed recovery blobs")


def _recover_pair(
    stage: Path,
    row: Row,
    remote: Remote,
    job: Record,
    manifest_id: int,
    archives: list[Record],
    *,
    recover_archive: bool,
) -> Record:
    """Recover the exact pair. Its signatures and manifest are rechecked by _check_pair."""
    (step,) = [s for s in job["steps"] if s["name"].startswith("Verified pair ")]
    _, _, number, value = step["name"].split(" ")
    digest = _digest(value.removeprefix("sha256:"))
    pair_id = positive_id(number)
    seen: set[int] = set()
    if step["conclusion"] != "success" or pair_id == manifest_id:
        raise ValueError("unverified pair receipt")
    for item in archives:
        pair = item["name"].startswith("history-pair-")
        if (
            item["id"] != (pair_id if pair else manifest_id)
            or item["id"] in seen
            or (pair and item["digest"] != f"sha256:{digest}")
        ):
            raise ValueError("replaced expired artifact")
        seen.add(item["id"])
    version = row.target_tag[1:]
    if recover_archive:
        _restore_archive(stage / "dist", version, job)
    elif row.mode == "rebuild" and len(index := remote.index().get(version, [])) == 2:
        snapshot._download(remote, stage / "pypi", version, index)
        (stage / "pypi").rename(stage / "dist")
    else:
        release = _release(row)
        snapshot._download(remote, stage / "dist", version, release["assets"])
    return {"artifact_id": pair_id, "artifact_sha256": digest}


def download_run(
    stage: Path,
    row: Row,
    run: str,
    control: str,
    *,
    remote: Remote,
    expected_digest: str | None = None,
    original: Record | None = None,
    recover_archive: bool = False,
) -> Record:
    """Download only by IDs from the exact successful preparation. Verify before any use."""
    manifest_id, digest, job = _receipt(row, run, control)
    if expected_digest is not None and digest != expected_digest:
        raise ValueError("unapproved preparation digest")
    entries = _list(run, "artifacts")
    names = {f"history-pair-{run}", f"history-manifest-{run}"}
    archives = [a for a in entries if a["name"] in names]
    expired = all(a["expired"] is True for a in archives)
    if recover_archive and (expected_digest is None or row.mode != "rebuild" or not expired):
        raise ValueError("unexpected archive recovery")
    if expected_digest is not None and expired:
        recovered = _recover_pair(
            stage, row, remote, job, manifest_id, archives, recover_archive=recover_archive
        )
        return _check_pair(
            stage, row, run, control, digest, remote, original, existing=False, recovered=recovered
        )
    receipt = _artifact(entries, run, "manifest", control)
    if receipt["id"] != manifest_id:
        raise ValueError("replaced manifest artifact")
    _download(receipt, stage, {"manifest.json"})
    data = _read_manifest(stage, digest)
    pair = _artifact(entries, run, "pair", control)
    if pair["id"] != data["artifact_id"] or pair["digest"] != "sha256:" + data["artifact_sha256"]:
        raise ValueError("replaced pair artifact")
    _download(pair, stage / "dist", set(_filenames(row.target_tag[1:])))
    return _check_pair(stage, row, run, control, digest, remote, original, existing=False)


def archive_run(root: Path, rows: tuple[Row, ...], tag: str, run: str) -> str:
    """Promote a verified private copy once. Re-read it even if staging has expired."""
    positive_id(run)
    row = reviewed_target(rows, tag)
    if history.is_drill(root):
        raise ValueError("cannot archive in rehearsal")
    history.history_check(root, rows, tag)
    control = snapshot._git(Path(__file__).resolve().parents[2], "rev-parse", "HEAD")
    remote = Remote()
    refs = remote.refs()
    if refs[row.source_tag] != (row.source_oid, row.source_commit) or refs[tag] != (
        row.target_oid,
        row.target_commit,
    ):
        raise ValueError("changed remote identity")
    original = (
        snapshot._read(root / "source" / tag / "release.json") if row.mode == "retain" else None
    )
    target = root / "target" / tag
    if target.resolve() != target:
        raise ValueError("unsafe target directory")
    descriptor = os.open(root, os.O_DIRECTORY | os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        target.parent.mkdir(mode=0o700, exist_ok=True)
        if not target.exists():
            with tempfile.TemporaryDirectory(dir=target.parent) as temp:
                stage = Path(temp) / "prepared"
                data = download_run(stage, row, run, control, remote=remote, original=original)
                _read_manifest(stage, fingerprint(data))
                stage.rename(target)
        _, digest, _ = _receipt(row, run, control)
        _check_pair(target, row, run, control, digest, remote, original, existing=True)
        return digest
    finally:
        os.close(descriptor)


def _check_in_flight(tag: str, run: str) -> None:
    """A retry is a new dispatch. Check the workflow queue as well as the tag lock."""
    active: set[int] = set()
    for status in ("queued", "in_progress", "requested", "pending", "waiting"):
        data = github(f"actions/workflows/release.yml/runs?status={status}&per_page=100")
        if (
            not isinstance(data, dict)
            or not isinstance(data["workflow_runs"], list)
            or len(data["workflow_runs"]) != data["total_count"]
        ):
            raise ValueError("incomplete release run inventory")
        for other in data["workflow_runs"]:
            if other["display_title"] == f"Release {tag}":
                active.add(positive_id(str(other["id"])))
    if active != {positive_id(run)}:
        raise ValueError("unknown or concurrent historical publication")


def main(action: str) -> None:
    rows = load_manifest()
    row = reviewed_target(rows, os.environ["TAG_NAME"])
    stage = Path.cwd()
    repo = stage.parent / "source"
    control = os.environ["GITHUB_SHA"]
    run = os.environ["GITHUB_RUN_ID"]
    positive_id(run)
    if snapshot._git(stage, "rev-parse", "HEAD") != control:
        raise ValueError("wrong controls")
    snapshot._inspect_refs(stage, snapshot._sources((row,)) | snapshot.target_refs((row,)))
    if action == "build":
        build(repo, row, rows)
    elif action == "verify":
        prepare(stage, row, run, control, repo, Remote())
    elif action == "delivery":
        if release_event(os.environ)["operation"] != "publish-history":
            raise ValueError("expected an approved historical dispatch")
        _check_in_flight(row.target_tag, run)
        data = download_run(
            stage / "delivery",
            row,
            os.environ["PREPARE_RUN_ID"],
            control,
            remote=Remote(),
            expected_digest=os.environ["MANIFEST_SHA256"],
            recover_archive=os.environ.get("RECOVER_ARCHIVE") == "true",
        )
        hashes = {f["filename"]: f["sha256"] for f in data["dist"]}
        release_id = data["original"]["release_id"] if row.mode == "retain" else "complete"
        print("version=" + data["version"])
        print("manifest=" + json.dumps(hashes, separators=(",", ":")))
        print(f"release_id={release_id}")
        ids = data["original"]["asset_ids"] if row.mode == "retain" else {}
        print("asset_ids=" + json.dumps(ids, separators=(",", ":")))
    elif action == "seal":
        seal(stage, row, run, control, os.environ["PAIR_ID"], os.environ["PAIR_DIGEST"])
    else:
        raise ValueError("unknown preparation operation")


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except (ValueError, KeyError, TypeError, AttributeError, OSError, subprocess.SubprocessError):
        raise SystemExit(
            "Historical preparation failed. Verify the run and registered evidence."
        ) from None
