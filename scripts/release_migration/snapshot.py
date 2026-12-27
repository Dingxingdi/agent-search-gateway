"""Archive immutable sources from the official services and verify them offline."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
import subprocess
import tempfile
import tomllib
import urllib.request
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from scripts import verify_release_version as versions
from scripts.verify_pypi_distributions import NAME, _filenames, _json_object, inspect_distributions

from .ledger import REPOSITORY, Intent, Ledger, fingerprint, github, project, pypi_releases
from .manifest import Row

Refs = dict[str, tuple[str, str]]
Record = dict[str, Any]


def git_bytes(repo: Path, *args: str, online: bool = False) -> bytes:
    """Read Git objects verbatim without filters, replacements or a borrowed object store."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        GIT_ALLOW_PROTOCOL="https" if online else "file",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_NO_LAZY_FETCH="1",
        GIT_OPTIONAL_LOCKS="0",
    )
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        env=env,
        capture_output=True,
        check=True,
        timeout=120,
    ).stdout


def _git(repo: Path, *args: str, online: bool = False) -> str:
    return git_bytes(repo, *args, online=online).decode().strip()


def _inspect_refs(repo: Path, refs: Refs) -> dict[str, str]:
    names = ["refs/tags/" + tag for tag in refs]
    fmt = "%(refname) %(objectname) %(objecttype) %(*objectname) %(*objecttype) %(tag) %(*tree)"
    trees = {}
    for line in _git(repo, "for-each-ref", "--format=" + fmt, *names).splitlines():
        name, oid, kind, commit, peeled, tag, tree = line.split()
        if (
            name != "refs/tags/" + tag
            or (kind, peeled) != ("tag", "commit")
            or refs.get(tag) != (oid, commit)
        ):
            raise ValueError("changed annotated tag")
        trees[tag] = tree
    if not refs or trees.keys() != refs.keys():
        raise ValueError("missing annotated tag")
    return trees


def _independent(repo: Path) -> None:
    objects = Path(_git(repo, "rev-parse", "--path-format=absolute", "--git-path", "objects"))
    keys = _git(repo, "config", "--local", "--name-only", "--list").lower().splitlines()
    if (
        _git(repo, "rev-parse", "--is-shallow-repository") != "false"
        or any(key.endswith((".partialclone", ".partialclonefilter", ".promisor")) for key in keys)
        or any((objects / "pack").glob("*.promisor"))
        or (objects / "info/alternates").exists()
    ):
        raise ValueError("incomplete repository")


def isolated_refs(repo: Path, refs: Refs) -> None:
    """Require a complete local repository, not a remote or the caller's enclosing repo."""
    _independent(repo)
    common = Path(_git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    if (
        repo.resolve() != repo
        or common not in (repo, repo / ".git")
        or common.is_symlink()
        or _git(repo, "remote")
    ):
        raise ValueError("expected isolated historical repository")
    _inspect_refs(repo, refs)


def check_checkout(checkout: Path, row: Row) -> None:
    if (
        checkout.resolve() != checkout
        or _git(checkout, "rev-parse", "--show-toplevel") != str(checkout)
        or _git(checkout, "rev-parse", "--verify", "HEAD") != row.target_commit
        or _git(checkout, "-c", "core.fsmonitor=false", "status", "--porcelain")
    ):
        raise ValueError(f"{row.target_tag}: unexpected historical checkout")
    _inspect_refs(checkout, target_refs((row,)))


def create_bundle(repo: Path, bundle: Path, refs: Refs) -> dict[str, str]:
    """Export only explicit annotated refs and their full ancestry."""
    if bundle.exists() or bundle.is_symlink():
        raise ValueError("bundle already exists")
    _independent(repo)
    trees = _inspect_refs(repo, refs)
    _git(repo, "bundle", "create", str(bundle.absolute()), *("refs/tags/" + t for t in refs))
    return trees


def restore_bundle(repo: Path, bundle: Path, refs: Refs) -> dict[str, str]:
    """Require a new isolated bare repository and a self-contained bundle."""
    repo.mkdir(mode=0o700)
    _git(repo, "init", "--bare", "--template=")
    path = str(bundle.absolute())
    _git(repo, "bundle", "verify", path)
    heads = _git(repo, "bundle", "list-heads", path).splitlines()
    if sorted(heads) != sorted(f"{oid} refs/tags/{tag}" for tag, (oid, _) in refs.items()):
        raise ValueError("unexpected bundle refs")
    _git(repo, "fetch", "--no-tags", path, *(f"refs/tags/{t}:refs/tags/{t}" for t in refs))
    _git(repo, "fsck", "--full", "--strict", "--no-reflogs", "--no-dangling")
    _independent(repo)
    return _inspect_refs(repo, refs)


def target_refs(rows: tuple[Row, ...]) -> Refs:
    refs = {row.target_tag: (row.target_oid, row.target_commit) for row in rows}
    if len(refs) != len(rows):
        raise ValueError("duplicate target")
    return refs


def check_parent(repo: Path, row: Row) -> None:
    if row.mode == "retain":
        if (row.source_tag, row.source_oid, row.source_commit) != (
            row.target_tag,
            row.target_oid,
            row.target_commit,
        ):
            raise ValueError(f"{row.target_tag}: changed retained tag")
        return
    # Read real headers. A shallow boundary or local graft can hide an extra parent in rev-list.
    headers = git_bytes(repo, "cat-file", "commit", row.target_commit).partition(b"\n\n")[0]
    parents = [line[7:] for line in headers.splitlines() if line.startswith(b"parent ")]
    if row.source_commit == row.target_commit or parents != [row.source_commit.encode()]:
        raise ValueError(f"{row.target_tag}: expected source as sole parent")


def restore_targets(repo: Path, bundle: Path, rows: tuple[Row, ...]) -> None:
    """Use the reviewed targets as expectations, never infer them from the archive."""
    restore_bundle(repo, bundle, target_refs(rows))
    for row in rows:
        check_parent(repo, row)


def remote_refs(url: str) -> Refs:
    records = _git(Path.cwd(), "ls-remote", "--tags", url, online=url.startswith("https:"))
    refs: dict[str, str] = {}
    for line in records.splitlines():
        oid, name = line.split()
        if not name.startswith("refs/tags/") or name in refs:
            raise ValueError("invalid remote tag")
        refs[name] = oid
    tags = {name.removesuffix("^{}") for name in refs}
    if any(name not in refs or name + "^{}" not in refs for name in tags):
        raise ValueError("missing direct or peeled remote ref")
    return {name.removeprefix("refs/tags/"): (refs[name], refs[name + "^{}"]) for name in tags}


class Remote:
    """GET-only adapters. Preserve projected metadata, never redirect URLs."""

    def refs(self) -> Refs:
        return remote_refs(f"https://github.com/{REPOSITORY}.git")

    def releases(self) -> list[Record]:
        repo = project(github(""), "full_name permissions")
        if (
            repo["full_name"] != REPOSITORY
            or project(repo["permissions"], "push")["push"] is not True
        ):
            raise ValueError("cannot check drafts")
        releases = github("releases?per_page=100", paginated=True)
        if not isinstance(releases, list):
            raise ValueError("invalid releases")
        return releases

    def index(self) -> dict[str, list[Record]]:
        return pypi_releases()

    def proof(self, digest: str) -> list[Record]:
        data = project(github(f"attestations/sha256:{digest}"), "attestations")
        entries = data["attestations"]
        if not isinstance(entries, list):
            raise ValueError("unknown provenance")
        return [entry["bundle"] for entry in entries]

    def asset(self, asset_id: int) -> bytes:
        return subprocess.run(
            [
                "gh",
                "api",
                "--hostname",
                "github.com",
                "--method",
                "GET",
                "-H",
                "Accept: application/octet-stream",
                f"repos/{REPOSITORY}/releases/assets/{asset_id}",
            ],
            capture_output=True,
            check=True,
            timeout=60,
        ).stdout

    def package(self, entry: Record) -> bytes:
        url = entry["url"]
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or parts.netloc != "files.pythonhosted.org"
            or not parts.path.endswith("/" + entry["filename"])
            or parts.query
            or parts.fragment
        ):
            raise ValueError("untrusted PyPI file")
        with urllib.request.urlopen(url, timeout=60) as response:
            if response.status != 200 or response.url != url:
                raise ValueError("unexpected PyPI response")
            return bytes(response.read(entry["size"] + 1))


def _files(directory: Path, version: str, *, allow_partial: bool = False) -> list[Record]:
    # Reject a path swap between reading archive contents and recording their sizes.
    def identity() -> dict[str, tuple[int, int, int, int]]:
        result = {}
        for path in directory.iterdir():
            info = path.lstat()
            result[path.name] = (info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns)
        return result

    try:
        before = identity()
        hashes = inspect_distributions(
            directory, expected_version=version, allow_partial=allow_partial
        )
        if before != identity():
            raise ValueError("changed distributions")
    except OSError:
        raise ValueError("missing distribution") from None
    return [
        {
            "filename": name,
            "size": before[name][2],
            "sha256": digest,
            "name": NAME,
            "version": version,
            "kind": "wheel" if name.endswith(".whl") else "sdist",
        }
        for name, digest in hashes.items()
    ]


def _has_subject(bundles: object, file: Record) -> bool:
    """Check the sealed GitHub bundle's subject. Signature verification is a separate gate."""
    if not isinstance(bundles, list):
        return False
    for bundle in bundles:
        try:
            envelope = bundle["dsseEnvelope"]
            statement = _json_object(base64.b64decode(envelope["payload"], validate=True))
            material = bundle["verificationMaterial"]
            certificate = (
                material["certificate"]
                if "certificate" in material
                else material["x509CertificateChain"]["certificates"][0]
            )
            subjects = statement["subject"]
            if (
                envelope["payloadType"] == "application/vnd.in-toto+json"
                and base64.b64decode(certificate["rawBytes"], validate=True)
                and any(base64.b64decode(s["sig"], validate=True) for s in envelope["signatures"])
                and isinstance(subjects, list)
                and any(
                    subject["name"] == file["filename"]
                    and subject["digest"]["sha256"] == file["sha256"]
                    for subject in subjects
                )
            ):
                return True
        except (IndexError, KeyError, TypeError, ValueError):
            continue
    return False


def retained_pair(
    directory: Path, row: Row, *, original: Record, release: Record, provenance: Record
) -> list[Record]:
    """Compare candidates with a sealed source record from restore_check."""
    files = _files(directory, row.target_tag[1:])
    if (
        row.mode != "retain"
        or (row.target_tag, row.target_oid, row.target_commit)
        != (row.source_tag, row.source_oid, row.source_commit)
        or original["row"] != asdict(row)
        or files != original["dist"]
        or release["tag_name"] != row.source_tag
        or type(release["id"]) is not int
        or release["id"] <= 0
        or release != original["release"]
        or provenance.keys() != {file["sha256"] for file in files}
        or provenance != original["provenance"]
        or any(not _has_subject(provenance[f["sha256"]], f) for f in files)
    ):
        raise ValueError(f"{row.target_tag}: changed retained distributions")
    return files


def rebuilt_pair(directory: Path, row: Row, *, repo: Path) -> list[Record]:
    """Bind a new pair to the independently verified target checkout."""
    if (
        row.mode != "rebuild"
        or row.target_tag == row.source_tag
        or row.target_commit == row.source_commit
        or _git(repo, "rev-parse", "--verify", "HEAD") != row.target_commit
    ):
        raise ValueError(f"{row.target_tag}: unexpected rebuild HEAD")
    _inspect_refs(repo, {row.target_tag: (row.target_oid, row.target_commit)})
    with (repo / "pyproject.toml").open("rb") as handle:
        project_data = tomllib.load(handle)["project"]
    if project_data.get("name") != NAME:
        raise ValueError(f"{row.target_tag}: unexpected rebuild project")
    versions.verify(
        row.target_tag,
        declared_project=project_data["version"],
        declared_package=versions.package_version(repo / "src/agent_search_gateway/__init__.py"),
    )
    return _files(directory, row.target_tag[1:])


def _download(
    remote: Remote,
    directory: Path,
    version: str,
    entries: list[Record],
    *,
    allow_partial: bool = False,
) -> list[Record]:
    directory.mkdir(mode=0o700, parents=True)
    pypi = directory.name == "pypi"
    expected = {}
    for entry in entries:
        name = entry["filename" if pypi else "name"]
        size = entry["size"]
        if name not in _filenames(version) or type(size) is not int or size <= 0:
            raise ValueError("unexpected distribution")
        if pypi:
            if entry["yanked"] is not False:
                raise ValueError("yanked distribution")
            data = remote.package(entry)
            digest = entry["digests"]["sha256"]
        else:
            if type(entry["id"]) is not int or entry["id"] <= 0:
                raise ValueError("invalid asset ID")
            if not isinstance(entry["digest"], str) or not entry["digest"].startswith("sha256:"):
                raise ValueError("missing distribution digest")
            data = remote.asset(entry["id"])
            digest = entry["digest"].removeprefix("sha256:")
        if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("changed distribution bytes")
        expected[name] = (size, digest)
        with (directory / name).open("xb") as handle:
            handle.write(data)
    files = _files(directory, version, allow_partial=allow_partial)
    if {f["filename"]: (f["size"], f["sha256"]) for f in files} != expected:
        raise ValueError("changed distributions after download")
    return files


def _release(data: Record) -> Record:
    # This exact projection is also used by ledger.read_live for release intents.
    record = project(data, "id tag_name name body draft prerelease published_at")
    if (
        type(record["id"]) is not int
        or record["id"] <= 0
        or record["draft"] is not False
        or record["prerelease"] is not False
        or not record["published_at"]
    ):
        raise ValueError("unexpected draft or release identity")
    record["assets"] = [project(asset, "id name size digest") for asset in data["assets"]]
    return record


def _save(path: Path, data: object) -> None:
    with path.open("x", encoding="utf-8") as handle:
        json.dump(data, handle, sort_keys=True, allow_nan=False)


def _read(path: Path) -> Record:
    if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
        raise ValueError("missing snapshot record")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("invalid snapshot record")
    return data


def _sources(rows: tuple[Row, ...]) -> Refs:
    return {row.source_tag: (row.source_oid, row.source_commit) for row in rows}


def _hash(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def check_source_registration(root: Path, row: Row) -> None:
    """Bind a formal historical check to its own snapshot, never to rehearsal evidence alone."""
    source = root / "source"
    receipt = _read(root / "source-receipt.json")
    index = _read(source / "index.json")
    record = _read(source / row.source_tag / "release.json")
    if (
        receipt["index"] != fingerprint(index)
        or index["records"][row.source_tag] != fingerprint(record)
        or record["row"] != asdict(row)
    ):
        raise ValueError("changed historical source registration")


def restore_check(root: Path, rows: tuple[Row, ...]) -> dict[str, Record]:
    """Re-read the sealed source archive independently, without network or checkout."""
    source = root / "source"
    bundle = source / "refs.bundle"
    receipt = _read(root / "source-receipt.json")
    index = _read(source / "index.json")
    if receipt["index"] != fingerprint(index):
        raise ValueError("changed source index")
    if (
        source.is_symlink()
        or bundle.is_symlink()
        or not bundle.is_file()
        or index["bundle"] != _hash(bundle)
    ):
        raise ValueError("changed source bundle")
    with tempfile.TemporaryDirectory() as temp:
        trees = restore_bundle(Path(temp) / "restored", bundle, _sources(rows))
    records = {}
    for row in rows:
        tag = row.source_tag
        path = source / tag
        record = _read(path / "release.json")
        if (
            record["row"] != asdict(row)
            or record["tree"] != trees[tag]
            or record["release"]["tag_name"] != tag
            or index["records"][tag] != fingerprint(record)
            or _files(path / "dist", tag[1:]) != record["dist"]
            or (row.old_pypi and _files(path / "pypi", tag[1:]) != record["dist"])
        ):
            raise ValueError(f"{tag}: inconsistent source snapshot")
        records[tag] = record
    return records


def _observe_targets(
    root: Path,
    rows: tuple[Row, ...],
    remote: Remote,
    refs: Refs,
    releases: dict[str, Record],
    index: dict[str, list[Record]],
    records: dict[str, Record],
    require_complete: set[str],
) -> None:
    observed = root / "observed"
    if observed.is_symlink():
        raise ValueError("unsafe observation directory")
    observed.mkdir(mode=0o700, exist_ok=True)
    run = Path(tempfile.mkdtemp(dir=observed))
    for row in rows:
        tag = row.target_tag
        version = tag[1:]
        path = run / tag
        partial = tag not in require_complete
        files = []
        pypi = []
        if row.mode == "retain":
            files = records[tag]["dist"]
        elif tag in releases:
            if tag not in refs:
                raise ValueError(f"{tag}: target missing remote ref")
            release = releases[tag]
            if release["assets"] or not partial:
                files = _download(
                    remote, path / "dist", version, release["assets"], allow_partial=partial
                )
            else:
                path.mkdir(mode=0o700)
            _save(path / "release.json", {"release": release, "dist": files})
        if version in index:
            pypi = _download(remote, path / "pypi", version, index[version], allow_partial=partial)
            _save(path / "pypi.json", pypi)
        github_files = {f["filename"]: f for f in files}
        pypi_files = {f["filename"]: f for f in pypi}
        if any(github_files[k] != pypi_files[k] for k in github_files.keys() & pypi_files.keys()):
            raise ValueError(f"{tag}: target distributions disagree")
        if files or pypi:
            path.mkdir(mode=0o700, exist_ok=True)
            expected = set(_filenames(version))
            _save(
                path / "missing.json",
                {
                    "github": sorted(expected - github_files.keys()),
                    "pypi": sorted(expected - pypi_files.keys()),
                },
            )
    _save(run / "refs.json", refs)


def cleanup_intents(row: Row, record: Record) -> dict[str, Intent]:
    """Reconstruct ledger preconditions from a verified, original source record."""
    if row.mode != "rebuild" or record["row"] != asdict(row):
        raise ValueError("unapproved cleanup")
    tag = row.source_tag
    release = record["release"]
    intents = {
        "git": Intent(
            "cleanup", "git", tag, tag, fingerprint([row.source_oid, row.source_commit]), "absent"
        ),
        "release": Intent(
            "cleanup", "release", str(release["id"]), tag, fingerprint(release), "absent"
        ),
    }
    if row.old_pypi:
        entries = sorted([f["filename"], f["size"], f["sha256"], False] for f in record["pypi"])
        intents["pypi"] = Intent("cleanup", "pypi", tag[1:], tag, fingerprint(entries), "absent")
    return intents


def _catalog(remote: Remote, allowed: set[str]) -> dict[str, Record]:
    releases: dict[str, Record] = {}
    ids: set[int] = set()
    assets: set[int] = set()
    for item in remote.releases():
        release = _release(item)
        tag = release["tag_name"]
        if tag not in allowed or tag in releases or release["id"] in ids:
            raise ValueError("conflicting GitHub release")
        for asset in release["assets"]:
            if asset["id"] in assets:
                raise ValueError("duplicate asset ID")
            assets.add(asset["id"])
        ids.add(release["id"])
        releases[tag] = release
    return releases


def _capture(
    stage: Path,
    row: Row,
    remote: Remote,
    release: Record | None,
    links: list[Record] | None,
    tree: str,
    old: Record | None,
) -> Record:
    tag = row.source_tag
    path = stage / tag
    if release is not None:
        files = _download(remote, path / "dist", tag[1:], release["assets"])
        proof = {file["sha256"]: remote.proof(file["sha256"]) for file in files}
    elif old:
        release, files, proof = old["release"], old["dist"], old["provenance"]
    else:
        raise ValueError("missing original release")
    pypi = []
    if row.old_pypi:
        if links is not None:
            pypi = _download(remote, path / "pypi", tag[1:], links)
        elif old:
            pypi = old["pypi"]
        if files != pypi:
            raise ValueError("source distributions disagree")
    record = {
        "row": asdict(row),
        "tree": tree,
        "release": release,
        "dist": files,
        "provenance": proof,
        "pypi": pypi,
    }
    if not old:
        _save(path / "release.json", record)
    elif record != old:
        raise ValueError(f"{tag}: changed original")
    return record


def snapshot(
    root: Path,
    rows: tuple[Row, ...],
    *,
    repo: Path = Path("."),
    remote: Remote | None = None,
    accepted: Callable[[Row], bool] | None = None,
) -> Path:
    """Seal once. Re-reading joins missing sources to verified cleanup and target evidence."""
    if not root.is_absolute() or root.resolve() != root:
        raise ValueError("expected absolute private migration root")
    handle = os.open(root, os.O_DIRECTORY | os.O_RDONLY)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with tempfile.TemporaryDirectory(dir=root) as temp:
            return _collect(root, Path(temp), rows, repo, remote or Remote(), accepted)
    finally:
        os.close(handle)


def _collect(
    root: Path,
    staging: Path,
    rows: tuple[Row, ...],
    repo: Path,
    remote: Remote,
    accepted: Callable[[Row], bool] | None,
) -> Path:
    source = root / "source"
    receipt = root / "source-receipt.json"
    if source.is_symlink() or receipt.is_symlink() or (receipt.exists() and not source.exists()):
        raise ValueError("missing original snapshot")
    originals = restore_check(root, rows) if source.exists() else {}
    _independent(repo)
    local = dict(
        line.split()
        for line in _git(
            repo, "for-each-ref", "--format=%(refname) %(objectname)", "refs/tags"
        ).splitlines()
    )
    refs = remote.refs()
    expected = _sources(rows)
    allowed = set(expected) | {row.target_tag for row in rows}
    releases = _catalog(remote, allowed)
    index = remote.index()
    versions = {row.target_tag[1:] for row in rows} | {
        row.source_tag[1:] for row in rows if row.old_pypi
    }
    if set(refs) - allowed or set(index) - versions:
        raise ValueError("unknown remote objects")
    require_complete: set[str] = set()
    for row in rows:
        tag, target = row.source_tag, row.target_tag
        if local.get("refs/tags/" + tag, row.source_oid) != row.source_oid:
            raise ValueError(f"{tag}: changed local tag")
        if tag in refs and refs[tag] != expected[tag]:
            raise ValueError(f"{tag}: changed remote tag")
        if local.get("refs/tags/" + target, row.target_oid) != row.target_oid or (
            target in refs and refs[target] != (row.target_oid, row.target_commit)
        ):
            raise ValueError(f"{target}: occupied target")
        missing = [
            service
            for service, absent in (
                ("git", tag not in refs),
                ("release", tag not in releases),
                ("pypi", row.old_pypi and tag[1:] not in index),
            )
            if absent
        ]
        if missing:
            if (
                row.mode != "rebuild"
                or tag not in originals
                or target not in refs
                or target not in releases
                or target[1:] not in index
                or not accepted
                or not accepted(row)
            ):
                raise ValueError(f"{tag}: unverified cleanup")
            require_complete.add(target)
            original_id = originals[tag]["release"]["id"]
            if tag not in releases and any(item["id"] == original_id for item in releases.values()):
                raise ValueError(f"{tag}: changed original release identity")
            intents = cleanup_intents(row, originals[tag])
            if not all(Ledger(root).verified(intents[key]) for key in missing):
                raise ValueError(f"{tag}: unverified cleanup")
    bundle = staging / "refs.bundle"
    trees = (
        {tag: rec["tree"] for tag, rec in originals.items()}
        if originals
        else create_bundle(repo, bundle, expected)
    )
    collected = {}
    for row in rows:
        tag = row.source_tag
        collected[tag] = _capture(
            staging,
            row,
            remote,
            releases.get(tag),
            index.get(tag[1:]),
            trees[tag],
            originals.get(tag),
        )
    _observe_targets(root, rows, remote, refs, releases, index, collected, require_complete)
    if not originals:
        hashes = {tag: fingerprint(record) for tag, record in collected.items()}
        sealed = {"bundle": _hash(bundle), "records": hashes}
        _save(staging / "index.json", sealed)
        staging.rename(source)
        _save(receipt, {"index": fingerprint(sealed), "at": datetime.now(UTC).isoformat()})
    return source
