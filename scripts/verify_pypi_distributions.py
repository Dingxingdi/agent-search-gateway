"""Check release distributions using only the standard library, including under python -I -c."""

from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import http.client
import io
import json
import os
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


def inspect_distributions(
    directory: Path, *, expected_version: str, allow_partial: bool = False
) -> dict[str, str]:
    """Inspect a full pair except when archiving a partial remote observation."""
    wheel, sdist = _filenames(expected_version)
    stem = sdist.removesuffix(".tar.gz")
    try:
        _check_directory(directory)
        names = {p.name for p in directory.iterdir()}
        if not names or not names <= {wheel, sdist} or (not allow_partial and len(names) != 2):
            raise ValueError("unexpected distributions")
        if not all(stat.S_ISREG((directory / name).lstat().st_mode) for name in names):
            raise ValueError("non-regular distribution")
        manifest = {}
        for name, read_metadata, target in (
            (wheel, _wheel_metadata, f"{stem}.dist-info/METADATA"),
            (sdist, _sdist_metadata, f"{stem}/PKG-INFO"),
        ):
            if name not in names:
                continue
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
            or entry.get("yanked") is not False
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


def _response_body(reply: http.client.HTTPResponse) -> bytes:
    lengths = reply.headers.get_all("Content-Length", [])
    encodings = reply.headers.get_all("Transfer-Encoding", [])
    body = reply.read(LIMIT + 1)
    if (
        len(body) > LIMIT
        or (not reply.chunked and reply.length != 0)
        or (reply.chunked and (lengths or [v.lower() for v in encodings] != ["chunked"]))
        or (not reply.chunked and (encodings or lengths != [str(len(body))]))
    ):
        raise ValueError("incomplete or ambiguous response")
    return body


def _pypi_response(path: str) -> tuple[int, str, bytes]:
    # One HTTPS request with default certificate verification. No redirect handling.
    try:
        with closing(http.client.HTTPSConnection("pypi.org", timeout=10)) as conn:
            conn.request("GET", path)
            with conn.getresponse() as reply:
                (mime,) = reply.headers.get_all("Content-Type", [])
                if "Link" in reply.headers or "Content-Range" in reply.headers:
                    raise ValueError("unexpected partial PyPI response")
                return reply.status, mime, _response_body(reply)
    except (http.client.HTTPException, OSError):
        raise ValueError("PyPI lookup failed") from None


def fetch_index(version: str) -> dict[str, str] | None:
    path = _index_path(version)
    status, mime, body = _pypi_response(path)
    return parse_index_response(status, f"https://pypi.org{path}", mime, body, NAME, version)


def _github_get(
    path: str, token: str | None, *, catalog: bool = False
) -> tuple[int, object, str | None]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "agent-search-gateway-release",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token is not None:
        if not re.fullmatch(r"[!-~]+", token):
            raise ValueError("missing GitHub credentials")
        headers["Authorization"] = f"Bearer {token}"
    try:
        with closing(http.client.HTTPSConnection("api.github.com", timeout=10)) as conn:
            conn.request("GET", path, headers=headers)
            with conn.getresponse() as reply:
                (mime,) = reply.headers.get_all("Content-Type", [])
                if (
                    reply.status not in (200, 404)
                    or mime.partition(";")[0].strip().lower() != "application/json"
                    or (not catalog and "Link" in reply.headers)
                    or len(reply.headers.get_all("Link", [])) > 1
                ):
                    raise ValueError("unverified GitHub response")
                return reply.status, _parse_json(_response_body(reply)), reply.headers.get("Link")
    except (http.client.HTTPException, OSError):
        raise ValueError("GitHub lookup failed") from None


def _check_target(repository: str, tag: str, target: str, token: str | None) -> None:
    """Read the exact ref and peel one annotated tag immediately before staging."""
    if not re.fullmatch(r"[0-9a-f]{40}:[0-9a-f]{40}", target):
        raise ValueError("invalid release target")
    oid, commit = target.split(":")
    root = f"/repos/{repository}/git"
    status, ref, _ = _github_get(f"{root}/ref/tags/{tag}", token)
    obj = ref.get("object") if isinstance(ref, dict) else None
    if (
        status != 200
        or not isinstance(ref, dict)
        or ref.get("ref") != f"refs/tags/{tag}"
        or not isinstance(obj, dict)
        or obj.get("sha") != oid
        or obj.get("type") != ("commit" if oid == commit else "tag")
    ):
        raise ValueError("changed release reference")
    if oid == commit:
        return  # Regular releases may use lightweight tags.
    status, annotation, _ = _github_get(f"{root}/tags/{oid}", token)
    obj = annotation.get("object") if isinstance(annotation, dict) else None
    if (
        status != 200
        or not isinstance(annotation, dict)
        or annotation.get("sha") != oid
        or annotation.get("tag") != tag
        or not isinstance(obj, dict)
        or obj.get("type") != "commit"
        or obj.get("sha") != commit
    ):
        raise ValueError("changed release commit")


def _catalog_links(header: str | None, root: str, repo_id: object) -> dict[str, int]:
    # GitHub may spell the same repository with its numeric ID. Never request a returned URL.
    links: dict[str, int] = {}
    if header is None:
        return links
    roots = {root}
    if type(repo_id) is int and repo_id > 0:
        roots.add(f"/repositories/{repo_id}")
    for part in header.split(","):
        match = re.fullmatch(
            r"<https://api\.github\.com(/[^?]+)/releases\?"
            r"(?:per_page=10&page=([1-9][0-9]*)|page=([1-9][0-9]*)&per_page=10)>;"
            r' *rel="(prev|first|next|last)"',
            part.strip(),
        )
        if not match or match[1] not in roots or match[4] in links:
            raise ValueError("invalid GitHub pagination")
        links[match[4]] = int(match[2] or match[3])
    return links


def _check_catalog(
    root: str, repo_id: object, token: str, tag: str, release_id: int | None
) -> None:
    # Each page must agree with the initial page count. A full first page with no
    # pagination metadata cannot establish absence.
    seen: set[int] = set()
    matches: list[int] = []
    last = 1
    page = 1
    while page <= last:
        status, records, header = _github_get(
            f"{root}/releases?per_page=10&page={page}", token, catalog=True
        )
        if status != 200 or not isinstance(records, list) or len(records) > 10:
            raise ValueError("unverified release catalog")
        links = _catalog_links(header, root, repo_id)
        if page == 1:
            last = links.get("last", 1)
        if (
            last > 100
            or (page == 1 and ("prev" in links or "first" in links))
            or (page > 1 and (links.get("prev") != page - 1 or not records))
            or links.get("first", 1) != 1
            or links.get("last", last) != last
            or links.get("next") != (page + 1 if page < last else None)
            or (page < last and len(records) != 10)
            or (last == 1 and (header is not None or len(records) == 10))
        ):
            raise ValueError("inconsistent GitHub pagination")
        for record in records:
            if (
                not isinstance(record, dict)
                or not isinstance(record.get("tag_name"), str)
                or type(record.get("id")) is not int
                or record["id"] <= 0
                or record["id"] in seen
                or type(record.get("draft")) is not bool
            ):
                raise ValueError("invalid release record")
            seen.add(record["id"])
            if record["tag_name"] == tag:
                if record["draft"]:
                    raise ValueError("conflicting draft")
                matches.append(record["id"])
        page += 1
    if matches != ([] if release_id is None else [release_id]):
        raise ValueError("inconsistent release identity")


def _actions_can_push(repository: str, token: str) -> bool:
    """Check the job token by requesting only Git's write-service advertisement."""
    if (
        os.getenv("GITHUB_ACTIONS") != "true"
        or repository != "Dingxingdi/agent-search-gateway"
        or os.getenv("GITHUB_REPOSITORY") != repository
        or not token
        or token != os.getenv("GH_TOKEN")
    ):
        return False
    # An installation token can have contents:write while REST reports push=false.
    # Use the same job identity. No redirect, Git command, pack or ref update.
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
    headers = {"Authorization": f"Basic {basic}", "User-Agent": "agent-search-gateway-release"}
    path = f"/{repository}.git/info/refs?service=git-receive-pack"
    try:
        with closing(http.client.HTTPSConnection("github.com", timeout=10)) as conn:
            conn.request("GET", path, headers=headers)
            with conn.getresponse() as reply:
                if (
                    reply.status != 200
                    or reply.headers.get_all("Content-Type", [])
                    != ["application/x-git-receive-pack-advertisement"]
                    or "Content-Range" in reply.headers
                ):
                    return False
                body = _response_body(reply)
    except (http.client.HTTPException, OSError, ValueError):
        return False
    return (
        body.startswith(b"001f# service=git-receive-pack\n0000")
        and body.endswith(b"0000")
        and re.search(rb"[0-9a-f]{40} refs/heads/main[\x00\n]", body) is not None
    )


def fetch_github(
    repository: str,
    tag: str,
    *,
    preflight: bool = False,
    token: str | None = None,
    required_id: str | None = None,
    required_assets: dict[str, object] | None = None,
) -> dict[str, str] | None:
    """Check public assets. Writes also need an authenticated inventory including drafts."""
    allowed = _filenames(package_version(tag))
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_-][A-Za-z0-9_.-]*", repository):
        raise ValueError("invalid GitHub repository")
    root = f"/repos/{repository}"
    # GitHub may also return 404 for an inaccessible repository.
    status, repo, _ = _github_get(root, token)
    if (
        status != 200
        or not isinstance(repo, dict)
        or repo.get("full_name") != repository
        or repo.get("private") is not False
    ):
        raise ValueError("expected a public GitHub repository")

    if token is not None:
        permissions = repo.get("permissions")
        push = permissions.get("push") if isinstance(permissions, dict) else None
        if push is not True and not (push is False and _actions_can_push(repository, token)):
            raise ValueError("cannot verify draft visibility")

    status, release, _ = _github_get(f"{root}/releases/tags/{quote(tag, safe='')}", token)
    if not isinstance(release, dict):
        raise ValueError("invalid GitHub release")
    if status == 404:
        if (
            release.get("message") != "Not Found"
            or release.get("status", "404") != "404"
            or (
                "documentation_url" in release
                and release["documentation_url"]
                != "https://docs.github.com/rest/releases/releases#get-a-release-by-tag-name"
            )
            or release.keys() - {"message", "status", "documentation_url"}
        ):
            raise ValueError("ambiguous release absence")
        if preflight:
            # No public conflicts. This says nothing about hidden drafts.
            return {}
        if token is None:
            raise ValueError("unconfirmed GitHub absence")
        _check_catalog(root, repo.get("id"), token, tag, None)
        return None
    release_id = release.get("id")
    if (
        release.get("tag_name") != tag
        or release.get("draft") is not False
        or type(release_id) is not int
        or release_id <= 0
        or (required_id is not None and required_id != str(release_id))
    ):
        raise ValueError("invalid GitHub release identity")

    if token is not None:
        _check_catalog(root, repo.get("id"), token, tag, release_id)
    status, assets, _ = _github_get(
        f"{root}/releases/{release_id}/assets?per_page=100&page=1", token
    )
    if status != 200:
        raise ValueError("GitHub asset lookup failed")
    result = _github_assets(assets, allowed, required_assets)
    if (required_assets is not None or "assets" in release) and (
        _github_assets(release.get("assets"), allowed, required_assets) != result
    ):
        raise ValueError("inconsistent GitHub assets")
    return result


def _github_assets(
    assets: object, allowed: tuple[str, str], required: dict[str, object] | None = None
) -> dict[str, str]:
    if not isinstance(assets, list):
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
        if required is not None and (
            type(asset.get("id")) is not int or asset["id"] != required.get(name)
        ):
            raise ValueError("changed original asset identity")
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
    parser.add_argument(
        "mode", choices=("preflight", "stage", "verify", "stage-github", "verify-github", "catalog")
    )
    parser.add_argument("--tag", required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--directory", type=Path)
    parser.add_argument("--expected-version")
    parser.add_argument("--manifest")
    parser.add_argument("--destination", type=Path)
    parser.add_argument("--require-github")
    parser.add_argument("--target")
    parser.add_argument("--asset-ids")

    failure = "invalid verifier arguments"
    try:
        args = parser.parse_args(argv)
        version = package_version(args.tag)
        staging = args.mode in ("stage", "stage-github")
        required = args.require_github
        if required is not None and (
            args.mode not in ("stage", "catalog")
            or not re.fullmatch("complete|[1-9][0-9]*", required)
        ):
            raise ValueError(failure)
        ids = _json_object((args.asset_ids or "{}").encode())
        retained = required is not None and required != "complete"
        if retained:
            if (
                set(ids) != set(_filenames(version))
                or any(type(value) is not int or value <= 0 for value in ids.values())
                or len(set(ids.values())) != 2
            ):
                raise ValueError(failure)
        elif ids:
            raise ValueError(failure)
        if staging != (args.destination is not None) or (args.target is not None and not staging):
            raise ValueError(failure)

        if args.mode == "catalog":
            if not retained or args.directory is not None or not args.manifest:
                raise ValueError(failure)
            failure = "unverified retained release catalog"
            approved = _json_object(args.manifest.encode())
            published = fetch_github(
                args.repository,
                args.tag,
                token=os.getenv("GH_TOKEN", ""),
                required_id=required,
                required_assets=ids,
            )
            if not published or set(published) != set(ids) or published != approved:
                raise ValueError(failure)
            return 0

        if args.directory is None:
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

        token = os.getenv("GH_TOKEN", "") if args.mode == "stage-github" else None
        if args.mode != "verify":
            failure = "GitHub release lookup failed"
            published = fetch_github(
                args.repository,
                args.tag,
                preflight=args.mode == "preflight",
                required_id=required if retained else None,
                required_assets=ids if retained else None,
                token=token,
            )
            failure = "incompatible GitHub distributions"
            github_missing = missing_distributions(expected, published)
            if required is not None and github_missing:
                failure = "incomplete GitHub release"
                raise ValueError(failure)

        if args.mode != "verify-github":
            failure = "PyPI lookup failed"
            existing = lookup(version)
            failure = "incompatible PyPI distributions"
            pypi_missing = missing_distributions(expected, existing)

        github = args.mode in ("stage-github", "verify-github")
        missing = github_missing if github else pypi_missing
        if staging:
            if args.target is not None:
                failure = "GitHub target mismatch"
                _check_target(args.repository, args.tag, args.target, token)
            failure = "could not stage verified distributions"
            stage_missing(args.directory, args.destination, expected=expected, missing=missing)
        elif args.mode in ("verify", "verify-github") and missing:
            failure = "incomplete GitHub release" if github else "incomplete PyPI release"
            raise ValueError(failure)
    except (ValueError, OSError):
        print(failure, file=sys.stderr)
        return 1
    result = dict(
        version=version, manifest=expected, missing_files=missing, has_missing=bool(missing)
    )
    if args.mode == "stage-github":
        result["release_missing"] = published is None
    print(json.dumps(result, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
