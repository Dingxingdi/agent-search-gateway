"""Check release distributions using only the standard library, including under python -I -c."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import http.client
import io
import json
import re
import shutil
import stat
import sys
import tarfile
import zipfile
from collections.abc import Callable
from contextlib import closing
from email.parser import BytesHeaderParser
from pathlib import Path
from typing import Never
from urllib.parse import quote

NAME = "agent-search-gateway"
LIMIT = 1_048_576
NUMBER = r"(?:0|[1-9][0-9]*)"
BASE = rf"{NUMBER}\.{NUMBER}\.{NUMBER}"


def package_version(tag: str) -> str:
    match = re.fullmatch(rf"v({BASE})(?:-(rc|pre)\.({NUMBER}))?", tag)
    if not match:
        raise ValueError("invalid release tag")
    base, kind, number = match.groups()
    if kind is None:
        return str(base)
    return f"{base}{'rc' if kind == 'rc' else 'a'}{number}"


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _filenames(version: str) -> tuple[str, str]:
    if not re.fullmatch(rf"{BASE}(?:(?:rc|a){NUMBER})?", version):
        raise ValueError("invalid package version")
    stem = f"agent_search_gateway-{version}"
    return f"{stem}-py3-none-any.whl", f"{stem}.tar.gz"


def _check_member(name: str, seen: set[str]) -> None:
    path = name.removesuffix("/")
    if "\\" in path or path in seen or any(part in ("", ".", "..") for part in path.split("/")):
        raise ValueError("unsafe archive member")
    seen.add(path)


def _wheel_metadata(snapshot: bytes, target: str) -> bytes:
    with zipfile.ZipFile(io.BytesIO(snapshot)) as wheel:
        seen: set[str] = set()
        for item in wheel.infolist():
            _check_member(item.filename, seen)
            mode = stat.S_IFMT(item.external_attr >> 16)
            if item.orig_filename != item.filename or mode not in (
                0,
                stat.S_IFDIR if item.is_dir() else stat.S_IFREG,
            ):
                raise ValueError("invalid wheel member")
        (member,) = [
            item for item in wheel.infolist() if item.filename.endswith(".dist-info/METADATA")
        ]
        if member.filename != target or member.file_size > LIMIT or wheel.testzip() is not None:
            raise ValueError("invalid wheel metadata")
        return wheel.read(member)


def _sdist_metadata(snapshot: bytes, target: str) -> bytes:
    # A nested egg-info/PKG-INFO is not the package's top-level metadata.
    with (
        gzip.GzipFile(fileobj=io.BytesIO(snapshot), mode="rb") as compressed,
        tarfile.open(fileobj=compressed, mode="r:") as sdist,
    ):
        root = target.partition("/")[0]
        seen: set[str] = set()
        for item in sdist:
            _check_member(item.name, seen)
            if item.name.partition("/")[0] != root or not (item.isfile() or item.isdir()):
                raise ValueError("invalid sdist member")
        # Tar readers can stop at a zero block without verifying the gzip footer.
        while padding := compressed.read(LIMIT):
            if padding.strip(b"\0"):
                raise ValueError("unexpected trailing sdist data")
        member = sdist.getmember(target)
        if not member.isfile() or not 0 <= member.size <= LIMIT:
            raise ValueError("invalid sdist metadata")
        stream = sdist.extractfile(member)
        if stream is None:
            raise ValueError("missing sdist metadata")
        with stream:
            return stream.read(LIMIT + 1)


def _check_directory(path: Path) -> None:
    if ".." in path.parts or any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError("unsafe distribution directory")


def inspect_distributions(directory: Path, *, expected_version: str) -> dict[str, str]:
    wheel, sdist = _filenames(expected_version)
    stem = sdist.removesuffix(".tar.gz")
    try:
        _check_directory(directory)
        if {p.name for p in directory.iterdir()} != {wheel, sdist}:
            raise ValueError("unexpected distributions")
        if not all(stat.S_ISREG((directory / name).lstat().st_mode) for name in (wheel, sdist)):
            raise ValueError("non-regular distribution")
        manifest = {}
        for name, read_metadata, target in (
            (wheel, _wheel_metadata, f"{stem}.dist-info/METADATA"),
            (sdist, _sdist_metadata, f"{stem}/PKG-INFO"),
        ):
            # Never reopen a validated path to hash potentially different bytes.
            snapshot = (directory / name).read_bytes()
            headers = BytesHeaderParser().parsebytes(read_metadata(snapshot, target))
            if (
                headers.defects
                or headers.get_all("Name") != [NAME]
                or headers.get_all("Version") != [expected_version]
            ):
                raise ValueError("metadata mismatch")
            manifest[name] = hashlib.sha256(snapshot).hexdigest()
        return manifest
    except Exception:
        # Archive readers may include attacker-controlled member names in exceptions.
        raise ValueError("invalid local distributions") from None


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


def _invalid_constant(value: str) -> Never:
    raise ValueError("invalid JSON constant")


def _parse_json(body: bytes) -> object:
    if len(body) > LIMIT:
        raise ValueError("oversized JSON")
    try:
        return json.loads(
            body.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_invalid_constant
        )
    except (ValueError, RecursionError):
        raise ValueError("invalid JSON") from None


def _json_object(body: bytes) -> dict[str, object]:
    obj = _parse_json(body)
    if not isinstance(obj, dict):
        raise ValueError("expected JSON object")
    return obj


def _digest(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
        raise ValueError("invalid SHA-256")
    return value


def _index_path(version: str) -> str:
    _filenames(version)
    return f"/pypi/{NAME}/{version}/json"


def parse_index_response(
    status: int,
    final_url: str,
    content_type: str,
    body: bytes,
    expected_name: str,
    expected_version: str,
) -> dict[str, str] | None:
    allowed = _filenames(expected_version)
    if (
        expected_name != NAME
        or final_url != f"https://pypi.org{_index_path(expected_version)}"
        or content_type.partition(";")[0].strip().lower() != "application/json"
        or status not in (200, 404)
    ):
        raise ValueError("unverified PyPI response")
    obj = _json_object(body)
    if status == 404:
        if obj != {"message": "Not Found"}:
            raise ValueError("ambiguous PyPI absence")
        return None

    info, urls = obj.get("info"), obj.get("urls")
    if (
        not isinstance(info, dict)
        or info.get("name") != NAME
        or info.get("version") != expected_version
        or not isinstance(urls, list)
    ):
        raise ValueError("invalid PyPI metadata")
    result: dict[str, str] = {}
    for entry in urls:
        if not isinstance(entry, dict):
            raise ValueError("invalid PyPI file")
        name, digests = entry.get("filename"), entry.get("digests")
        if (
            not isinstance(name, str)
            or name not in allowed
            or name in result
            or not isinstance(digests, dict)
        ):
            raise ValueError("invalid PyPI file identity")
        result[name] = _digest(digests.get("sha256"))
    return result


def _manifest_version(expected: dict[str, str]) -> str:
    (sdist,) = [name for name in expected if name.endswith(".tar.gz")]
    version = sdist.removeprefix("agent_search_gateway-").removesuffix(".tar.gz")
    if set(expected) != set(_filenames(version)):
        raise ValueError("invalid expected filenames")
    for digest in expected.values():
        _digest(digest)
    return version


def missing_distributions(
    expected: dict[str, str], existing: dict[str, str] | None
) -> tuple[str, ...]:
    _manifest_version(expected)
    if existing is None:
        existing = {}
    if not existing.items() <= expected.items():
        raise ValueError("incompatible distribution")
    return tuple(sorted(expected.keys() - existing.keys()))


def stage_missing(
    source: Path,
    destination: Path,
    *,
    expected: dict[str, str],
    missing: tuple[str, ...],
) -> None:
    version = _manifest_version(expected)
    if inspect_distributions(source, expected_version=version) != expected:
        raise ValueError("changed distribution identity")
    if len(set(missing)) != len(missing) or not set(missing) <= expected.keys():
        raise ValueError("invalid files to stage")
    _check_directory(destination)
    if destination.resolve().is_relative_to(source.resolve()):
        raise ValueError("invalid upload directory")
    try:
        destination.mkdir(mode=0o700)
        for name in missing:
            target = destination / name
            shutil.copyfile(source / name, target)
            if _sha256(target) != expected[name]:
                raise ValueError("changed staged distribution")
    except OSError:
        raise ValueError("could not stage distributions") from None


def fetch_index(version: str) -> dict[str, str] | None:
    # One HTTPS request with default certificate verification. No redirect handling.
    path = _index_path(version)
    try:
        with closing(http.client.HTTPSConnection("pypi.org", timeout=10)) as conn:
            conn.request("GET", path)
            with conn.getresponse() as reply:
                (mime,) = reply.headers.get_all("Content-Type", [])
                body = reply.read(LIMIT + 1)
                if reply.length:
                    raise ValueError("incomplete PyPI response")
                return parse_index_response(
                    reply.status, f"https://pypi.org{path}", mime, body, NAME, version
                )
    except (http.client.HTTPException, OSError):
        raise ValueError("PyPI lookup failed") from None


def _github_get(path: str) -> tuple[int, object]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "agent-search-gateway-release",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    try:
        with closing(http.client.HTTPSConnection("api.github.com", timeout=10)) as conn:
            conn.request("GET", path, headers=headers)
            with conn.getresponse() as reply:
                (mime,) = reply.headers.get_all("Content-Type", [])
                if (
                    reply.status not in (200, 404)
                    or mime.partition(";")[0].strip().lower() != "application/json"
                    or "Link" in reply.headers
                ):
                    raise ValueError("unverified GitHub response")
                body = reply.read(LIMIT + 1)
                if reply.length or (reply.length is None and not reply.chunked):
                    raise ValueError("incomplete GitHub response")
                return reply.status, _parse_json(body)
    except (http.client.HTTPException, OSError):
        raise ValueError("GitHub lookup failed") from None


def fetch_github(repository: str, tag: str) -> dict[str, str] | None:
    """Inspect public releases only. Never follow asset, pagination or download URLs."""
    allowed = _filenames(package_version(tag))
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_-][A-Za-z0-9_.-]*", repository):
        raise ValueError("invalid GitHub repository")
    root = f"/repos/{repository}"
    # GitHub may also return 404 for an inaccessible repository.
    status, repo = _github_get(root)
    if (
        status != 200
        or not isinstance(repo, dict)
        or repo.get("full_name") != repository
        or repo.get("private") is not False
    ):
        raise ValueError("expected a public GitHub repository")

    status, release = _github_get(f"{root}/releases/tags/{quote(tag, safe='')}")
    if not isinstance(release, dict):
        raise ValueError("invalid GitHub release")
    if status == 404:
        if (
            release.get("message") != "Not Found"
            or release.get("status", "404") != "404"
            or release.keys() - {"message", "status", "documentation_url"}
        ):
            raise ValueError("ambiguous release absence")
        return None
    release_id = release.get("id")
    if (
        release.get("tag_name") != tag
        or release.get("draft") is not False
        or type(release_id) is not int
        or release_id <= 0
    ):
        raise ValueError("invalid GitHub release identity")

    status, assets = _github_get(f"{root}/releases/{release_id}/assets?per_page=100&page=1")
    if status != 200 or not isinstance(assets, list):
        raise ValueError("invalid GitHub assets")
    result: dict[str, str] = {}
    for asset in assets:
        if not isinstance(asset, dict) or asset.get("state") != "uploaded":
            raise ValueError("invalid GitHub asset state")
        name, digest = asset.get("name"), asset.get("digest")
        if (
            not isinstance(name, str)
            or name not in allowed
            or name in result
            or not isinstance(digest, str)
            or not digest.startswith("sha256:")
        ):
            raise ValueError("invalid GitHub asset identity")
        result[name] = _digest(digest.removeprefix("sha256:"))
    return result


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        # argparse's default error message echoes untrusted argv.
        raise ValueError("invalid verifier arguments")


def main(
    argv: list[str] | None = None,
    *,
    lookup: Callable[[str], dict[str, str] | None] = fetch_index,
) -> int:
    parser = _Parser(allow_abbrev=False, add_help=False)
    parser.add_argument("mode", choices=("preflight", "stage", "verify"))
    parser.add_argument("--tag", required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--expected-version")
    parser.add_argument("--manifest")
    parser.add_argument("--destination", type=Path)

    failure = "invalid verifier arguments"
    try:
        args = parser.parse_args(argv)
        version = package_version(args.tag)
        if (args.mode == "stage") != (args.destination is not None):
            raise ValueError(failure)

        failure = "invalid local distributions"
        expected = inspect_distributions(args.directory, expected_version=version)
        # Only the build's first preflight establishes a new identity.
        if (
            args.mode != "preflight"
            or args.expected_version is not None
            or args.manifest is not None
        ):
            failure = "build identity mismatch"
            if (
                version != args.expected_version
                or args.manifest is None
                or _json_object(args.manifest.encode()) != expected
            ):
                raise ValueError(failure)

        if args.mode != "verify":
            failure = "GitHub release lookup failed"
            published = fetch_github(args.repository, args.tag)
            failure = "incompatible GitHub distributions"
            missing_distributions(expected, published)

        failure = "PyPI lookup failed"
        existing = lookup(version)
        failure = "incompatible PyPI distributions"
        missing = missing_distributions(expected, existing)
        if args.mode == "stage":
            failure = "could not stage verified distributions"
            stage_missing(args.directory, args.destination, expected=expected, missing=missing)
        elif args.mode == "verify" and missing:
            failure = "incomplete PyPI release"
            raise ValueError(failure)
    except (ValueError, OSError):
        print(failure, file=sys.stderr)
        return 1
    result = dict(
        version=version, manifest=expected, missing_files=missing, has_missing=bool(missing)
    )
    print(json.dumps(result, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
