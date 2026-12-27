import base64
import hashlib
import io
import json
import ssl
import stat
import subprocess
import tarfile
import textwrap
import zipfile
from copy import deepcopy
from dataclasses import asdict, replace
from email.message import Message
from email.parser import BytesHeaderParser
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from scripts import verify_pypi_distributions as verifier
from scripts.release_migration import manifest, preparation, snapshot
from scripts.release_migration.manifest import Row
from scripts.verify_release_version import expected_package_version
from tests.scripts.test_migration_history import PreparationService, _archive, _preparation


@pytest.mark.parametrize(
    "tag",
    [
        "v0.1.0",
        "v12.34.56-rc.0",
        "v7.1.0-pre.12",
        "v1.0.0+build",
        "v1.0.0-rc.01",
        "v01.0.0",
        "v1.0.0-rc",
        "v1.0.0-beta.1",
        "v1.0",
        "1.0.0",
        "v1.0.0\n",
        "v1.0.0;$(secret)",
        "v1.0.١",
    ],
)
def test_tag_mapping_matches_release_gate(tag: str) -> None:
    try:
        version, _ = expected_package_version(tag)
    except ValueError:
        with pytest.raises(ValueError):
            verifier.package_version(tag)
    else:
        assert verifier.package_version(tag) == version


NAME = "agent-search-gateway"
VERSION = "7.1.0"
STEM = f"agent_search_gateway-{VERSION}"
WHEEL = f"{STEM}-py3-none-any.whl"
SDIST = f"{STEM}.tar.gz"
META = f"Name: {NAME}\nVersion: {VERSION}\n".encode()


def wheel(
    path: Path, data: bytes = META, *, link: bool = False, payload: str = "raise AssertionError"
) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        info = zipfile.ZipInfo(f"{STEM}.dist-info/METADATA")
        if link:
            info.external_attr = stat.S_IFLNK << 16
        archive.writestr(info, data)
        archive.writestr("setup.py", payload)


def sdist(
    path: Path, data: bytes = META, *, link: bool = False, copies: int = 1, nested_data: bytes = b""
) -> None:
    with tarfile.open(path, "w:gz") as archive:
        nested = tarfile.TarInfo(f"{STEM}/src/package.egg-info/PKG-INFO")
        nested.size = len(nested_data)
        archive.addfile(nested, io.BytesIO(nested_data))
        for _ in range(copies):
            info = tarfile.TarInfo(f"{STEM}/PKG-INFO")
            if link:
                info.type = tarfile.SYMTYPE
                info.linkname = nested.name
            else:
                info.size = len(data)
            archive.addfile(info, io.BytesIO(data))


@pytest.fixture
def source(tmp_path: Path) -> Path:
    directory = tmp_path / "dist"
    directory.mkdir()
    wheel(directory / WHEEL)
    sdist(directory / SDIST)
    return directory


def hashes(source: Path) -> dict[str, str]:
    return {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in source.iterdir()}


TAG = f"v{VERSION}"
RETAIN = Row(TAG, "a" * 40, "b" * 40, TAG, "a" * 40, "b" * 40, "retain", False)


def attestation(digest: str, filename: str = WHEEL) -> snapshot.Record:
    statement = {"subject": [{"name": filename, "digest": {"sha256": digest}}]}
    return {
        "verificationMaterial": {"certificate": {"rawBytes": "Y2VydA=="}},
        "dsseEnvelope": {
            "payloadType": "application/vnd.in-toto+json",
            "payload": base64.b64encode(json.dumps(statement).encode()).decode(),
            "signatures": [{"sig": "c2ln"}],
        },
    }


def original_record(source: Path) -> snapshot.Record:
    files = snapshot._files(source, VERSION)
    return {
        "row": asdict(RETAIN),
        "dist": files,
        "release": {"id": 17, "tag_name": TAG},
        "provenance": {f["sha256"]: [attestation(f["sha256"], f["filename"])] for f in files},
    }


@pytest.mark.parametrize("invalid", [[], [{}], [attestation("a" * 64)]])
def test_retained_pair_needs_proof_for_each_digest(source: Path, invalid: object) -> None:
    original = original_record(source)
    original["provenance"][original["dist"][1]["sha256"]] = invalid
    with pytest.raises(ValueError, match="retained"):
        snapshot.retained_pair(
            source,
            RETAIN,
            original=original,
            release=original["release"],
            provenance=original["provenance"],
        )


@pytest.mark.parametrize("invalid", ["subject-name", "signature", "certificate", "payload-type"])
def test_retained_provenance_needs_bound_signed_subject(source: Path, invalid: str) -> None:
    original = original_record(source)
    digest = original["dist"][1]["sha256"]
    [bundle] = original["provenance"][digest]
    if invalid == "subject-name":
        original["provenance"][digest] = [attestation(digest, "wrong.tar.gz")]
    elif invalid == "signature":
        bundle["dsseEnvelope"]["signatures"] = [{"sig": "!"}]
    elif invalid == "certificate":
        bundle["verificationMaterial"] = {"certificate": {}}
    elif invalid == "payload-type":
        del bundle["dsseEnvelope"]["payloadType"]
    with pytest.raises(ValueError, match="retained"):
        snapshot.retained_pair(
            source,
            RETAIN,
            original=original,
            release=original["release"],
            provenance=original["provenance"],
        )


@pytest.mark.parametrize("changed", ["id", "tag", "size", "source", "proof"])
def test_retained_pair_requires_original_release(source: Path, changed: str) -> None:
    original = original_record(source)
    observed = deepcopy(original)
    if changed == "id":
        observed["release"]["id"] += 1
    elif changed == "tag":
        observed["release"]["tag_name"] = "v1.2.3"
    elif changed == "size":
        original["dist"][0]["size"] += 1
    elif changed == "source":
        original["row"]["source_commit"] = "f" * 40
    else:
        observed["provenance"].clear()
    with pytest.raises(ValueError, match="retained"):
        snapshot.retained_pair(
            source,
            RETAIN,
            original=original,
            release=observed["release"],
            provenance=observed["provenance"],
        )


@pytest.mark.parametrize("filename", [WHEEL, SDIST])
def test_retained_pair_rejects_repacked_archive_with_same_metadata(
    source: Path, filename: str
) -> None:
    original = original_record(source)

    def check() -> list[snapshot.Record]:
        return snapshot.retained_pair(
            source,
            RETAIN,
            original=original,
            release=original["release"],
            provenance=original["provenance"],
        )

    assert check() == original["dist"]
    if filename == WHEEL:
        # Keep the same length and METADATA, but change another member.
        wheel(source / WHEEL, payload="raise Exception(123)")
        assert (source / WHEEL).stat().st_size == original["dist"][0]["size"]
    else:
        sdist(source / SDIST, nested_data=b"changed")
    assert verifier.inspect_distributions(source, expected_version=VERSION) == hashes(source)
    assert hashes(source) != {f["filename"]: f["sha256"] for f in original["dist"]}
    with pytest.raises(ValueError, match="retained"):
        check()


def test_inspection_rejects_second_wheel_metadata_root(source: Path) -> None:
    with zipfile.ZipFile(source / WHEEL, "a") as archive:
        archive.writestr("different-1.dist-info/METADATA", META)
    with pytest.raises(ValueError, match="invalid local"):
        verifier.inspect_distributions(source, expected_version=VERSION)


@pytest.mark.parametrize("filename", [WHEEL, SDIST])
def test_inspection_rejects_unsafe_non_metadata_members(source: Path, filename: str) -> None:
    if filename == WHEEL:
        with zipfile.ZipFile(source / WHEEL, "a") as wheel_file:
            member = zipfile.ZipInfo("package/link")
            member.external_attr = stat.S_IFLNK << 16
            wheel_file.writestr(member, b"setup.py")
    else:
        with tarfile.open(source / SDIST, "w:gz") as tar:
            metadata = tarfile.TarInfo(f"{STEM}/PKG-INFO")
            metadata.size = len(META)
            tar.addfile(metadata, io.BytesIO(META))
            other = tarfile.TarInfo(f"{STEM}/link")
            other.type = tarfile.LNKTYPE
            other.linkname = metadata.name
            tar.addfile(other)
    with pytest.raises(ValueError, match="invalid local"):
        verifier.inspect_distributions(source, expected_version=VERSION)


@pytest.mark.parametrize("filename", [WHEEL, SDIST])
def test_inspection_rejects_damage_outside_package_metadata(source: Path, filename: str) -> None:
    path = source / filename
    data = path.read_bytes()
    if filename == WHEEL:
        data = data.replace(b"raise AssertionError", b"raise AssertionErroR")
    else:
        data = data[:-8]  # Remove gzip checksum and length.
    path.write_bytes(data)
    with pytest.raises(ValueError, match="invalid local"):
        verifier.inspect_distributions(source, expected_version=VERSION)


def test_migration_rejects_path_replacement_between_inspection_and_size_check(source: Path) -> None:
    replacement = source.parent / WHEEL
    wheel(replacement, payload="raise Exception(123)")
    original = original_record(source)
    assert replacement.stat().st_size == (source / WHEEL).stat().st_size

    def swap_after_read(data: bytes) -> Message:
        if replacement.exists():
            replacement.replace(source / WHEEL)
        return BytesHeaderParser().parsebytes(data)

    with patch.object(verifier, "BytesHeaderParser") as parser_factory:
        parser_factory.return_value.parsebytes.side_effect = swap_after_read
        with pytest.raises(ValueError, match="changed"):
            snapshot.retained_pair(
                source,
                RETAIN,
                original=original,
                release=original["release"],
                provenance=original["provenance"],
            )


@pytest.fixture
def target_checkout(tmp_path: Path) -> tuple[Path, Row]:
    repo = tmp_path / "checkout"
    module = repo / "src/agent_search_gateway/__init__.py"
    module.parent.mkdir(parents=True)
    module.write_text(f'__version__ = "{VERSION}"\n')
    (repo / "pyproject.toml").write_text(f'[project]\nname = "{NAME}"\nversion = "{VERSION}"\n')
    snapshot._git(repo, "init", "--template=")
    snapshot._git(repo, "config", "user.name", "test")
    snapshot._git(repo, "config", "user.email", "test@example.invalid")
    snapshot._git(repo, "add", "pyproject.toml", "src")
    snapshot._git(repo, "commit", "-m", "target")
    snapshot._git(repo, "tag", "-a", TAG, "-m", "target")
    oid = snapshot._git(repo, "rev-parse", f"refs/tags/{TAG}")
    head = snapshot._git(repo, "rev-parse", "HEAD")
    return repo, Row("v8.0.0", "c" * 40, "d" * 40, TAG, oid, head, "rebuild", True)


def test_rebuilt_pair_requires_the_tagged_head(
    source: Path, target_checkout: tuple[Path, Row]
) -> None:
    repo, row = target_checkout
    assert snapshot.rebuilt_pair(source, row, repo=repo) == snapshot._files(source, VERSION)
    snapshot._git(repo, "commit", "--allow-empty", "-m", "unrelated")
    assert snapshot._git(repo, "rev-parse", "HEAD") != row.target_commit
    with pytest.raises(ValueError, match="HEAD"):
        snapshot.rebuilt_pair(source, row, repo=repo)


@pytest.mark.parametrize("change", ["module", "project", "name", "renamed", "tag", "retain"])
def test_rebuilt_pair_rejects_mismatched_declarations(
    source: Path, target_checkout: tuple[Path, Row], change: str
) -> None:
    repo, row = target_checkout
    if change == "module":
        (repo / "src/agent_search_gateway/__init__.py").write_text('__version__ = "8.0.0"')
    elif change in ("project", "name"):
        project = repo / "pyproject.toml"
        old = VERSION if change == "project" else NAME
        project.write_text(project.read_text().replace(old, "8.0.0"))
    elif change == "renamed":
        # Both filenames claim the new version, but the enclosed metadata still says 8.0.0.
        bad = META.replace(VERSION.encode(), b"8.0.0")
        wheel(source / WHEEL, bad)
        sdist(source / SDIST, bad)
    elif change == "tag":
        row = replace(row, target_oid="1" * 40)
    else:
        row = replace(row, mode="retain")
    with pytest.raises(ValueError):
        snapshot.rebuilt_pair(source, row, repo=repo)


def test_second_download_cannot_replace_the_verified_first_asset(source: Path) -> None:
    received = source.parent / "originals"
    entries = [
        {"id": i, "name": name, "size": (source / name).stat().st_size, "digest": f"sha256:{sha}"}
        for i, (name, sha) in enumerate(sorted(hashes(source).items()), 1)
    ]

    def fetch(asset_id: int) -> bytes:
        if asset_id == 2:
            wheel(received / WHEEL, payload="raise Exception(123)")
        return (source / (WHEEL if asset_id == 1 else SDIST)).read_bytes()

    remote = Mock(spec=snapshot.Remote)
    remote.asset.side_effect = fetch
    with pytest.raises(ValueError, match="changed"):
        snapshot._download(remote, received, VERSION, entries)


def test_inspect_reads_exact_members_and_hashes_original_archives(source: Path) -> None:
    assert verifier.inspect_distributions(source, expected_version=VERSION) == hashes(source)


@pytest.mark.parametrize("filename", [WHEEL, SDIST])
def test_replacement_after_metadata_read_cannot_change_validated_digest(
    source: Path, filename: str
) -> None:
    target = source / filename
    replacement = source.parent / filename
    build = wheel if filename == WHEEL else sdist
    build(target, META + b"Summary: replace this archive\n")
    original = hashes(source)
    build(replacement, META.replace(VERSION.encode(), b"9.9.9"))

    def parse_then_replace(data: bytes) -> Message:
        headers = BytesHeaderParser().parsebytes(data)
        if headers.get("Summary") == "replace this archive":
            replacement.replace(target)
        return headers

    with patch.object(verifier, "BytesHeaderParser") as parser_factory:
        parser_factory.return_value.parsebytes.side_effect = parse_then_replace
        manifest = verifier.inspect_distributions(source, expected_version=VERSION)

    assert hashes(source) != original
    assert manifest == original
    with pytest.raises(ValueError):
        verifier.stage_missing(source, source.parent / "upload", expected=manifest, missing=())


@pytest.mark.parametrize("filename", [WHEEL, SDIST])
@pytest.mark.parametrize(
    "damage",
    [
        "absent",
        "extra",
        "symlink",
        "malformed",
        "wrong_name",
        "wrong_version",
        "no_metadata",
        "corrupt",
        "duplicate",
        "link",
        "duplicate_header",
        "oversize",
        "duplicate_version",
        "directory",
        "version_mismatch",
        "hidden",
        "bad_header",
    ],
)
def test_inspection_rejects_invalid_artifacts(source: Path, filename: str, damage: str) -> None:
    target = source / filename
    version = VERSION
    if damage == "absent":
        target.unlink()
    elif damage == "extra":
        (source / "$(secret)").touch()
    elif damage == "hidden":
        (source / ".gitignore").touch()
    elif damage == "symlink":
        target.symlink_to(target.rename(source.parent / filename))
    elif damage == "directory":
        target.unlink()
        target.mkdir()
    elif damage == "malformed":
        target.rename(source / filename.replace(VERSION, "1.0"))
    elif damage == "version_mismatch":
        version = "7.1.0a1"
    elif damage == "corrupt":
        target.write_bytes(b"secret")
    elif filename == WHEEL and damage == "duplicate":
        with zipfile.ZipFile(target, "a") as archive, pytest.warns(UserWarning):
            archive.writestr(f"{STEM}.dist-info/METADATA", META)
    elif filename == WHEEL and damage == "no_metadata":
        with zipfile.ZipFile(target, "w") as archive:
            archive.writestr("wrong.dist-info/METADATA", META)
    else:
        data = {
            "wrong_name": META.replace(NAME.encode(), b"secret"),
            "wrong_version": META.replace(VERSION.encode(), b"1.0"),
            "duplicate_header": META + b"name: agent-search-gateway\n",
            "duplicate_version": META + b"Version: 1.0\n",
            "oversize": META + b"\n" + b"x" * 2_000_000,
            "bad_header": META + b"invalid\n",
        }.get(damage, META)
        if filename == WHEEL:
            wheel(target, data, link=damage == "link")
        else:
            copies = {"duplicate": 2, "no_metadata": 0}.get(damage, 1)
            sdist(target, data, link=damage == "link", copies=copies)
    with pytest.raises(ValueError) as exc:
        verifier.inspect_distributions(source, expected_version=version)
    assert "secret" not in str(exc.value)


URL = f"https://pypi.org/pypi/{NAME}/{VERSION}/json"
JSON = "application/json"
ABSENT = b'{"message":"Not Found"}'
EXPECTED = {WHEEL: "a" * 64, SDIST: "b" * 64}


def response(files: dict[str, str]) -> bytes:
    return json.dumps(
        {
            "info": {"name": NAME, "version": VERSION},
            "urls": [
                {
                    "filename": name,
                    "digests": {"sha256": digest},
                    "url": "http://invalid/secret",
                    "yanked": False,
                }
                for name, digest in files.items()
            ],
        }
    ).encode()


@pytest.mark.parametrize("status", [True, None, 0, "false", "missing"])
def test_pypi_rejects_yanked_or_unknown_file_status(status: object) -> None:
    data = json.loads(response(EXPECTED))
    if status == "missing":
        del data["urls"][1]["yanked"]
    else:
        data["urls"][1]["yanked"] = status
    with pytest.raises(ValueError, match="PyPI"):
        verifier.parse_index_response(200, URL, JSON, json.dumps(data).encode(), NAME, VERSION)


@pytest.mark.parametrize("files", [None, {}, {WHEEL: EXPECTED[WHEEL]}, EXPECTED])
def test_read_index_identity(files: dict[str, str] | None) -> None:
    status, body = (404, ABSENT) if files is None else (200, response(files))
    assert verifier.parse_index_response(status, URL, JSON, body, NAME, VERSION) == files


@pytest.mark.parametrize(
    ("status", "url", "mime", "body"),
    [
        *((status, URL, JSON, ABSENT) for status in (301, 302, 307, 308, 401, 403, 429, 500, 503)),
        (404, URL + "?x", JSON, ABSENT),
        (404, URL, "text/html", ABSENT),
        (404, URL, JSON, b"<html>secret</html>"),
        (404, URL, JSON, b'{"message":"not found"}'),
        (404, URL, JSON, b'{"message":"Not Found","other":1}'),
        (404, URL, JSON, b'{"message":"secret","message":"Not Found"}'),
        (200, URL.replace("https", "http"), JSON, response(EXPECTED)),
        (200, URL, "text/plain", response(EXPECTED)),
        (200, URL, JSON, ABSENT),
        (200, URL, JSON, b"[]"),
        (200, URL, JSON, b"{"),
        (200, URL, JSON, b"\xff"),
        (200, URL, JSON, response({}).replace(b"[]", b"{}")),
        (200, URL, JSON, response({}).replace(b"[]", b"[null]")),
        (200, URL, JSON, response({}).replace(b"[]", b"[NaN]")),
        (200, URL, JSON, response({}).replace(NAME.encode(), b"secret")),
        (200, URL, JSON, response({}).replace(VERSION.encode(), b"0.0.1")),
        (200, URL, JSON, response(EXPECTED).replace(SDIST.encode(), WHEEL.encode())),
        (200, URL, JSON, response(EXPECTED).replace(b"sha256", b"md5")),
        (200, URL, JSON, response(EXPECTED).replace(b"digests", b"hashes")),
        (200, URL, JSON, response({"../$(secret)": "a" * 64})),
        *(
            (200, URL, JSON, response({WHEEL: digest}))
            for digest in (
                "a" * 63,
                "a" * 65,
                "A" * 64,
                "z" * 64,
                "a" * 64 + "\n",
            )
        ),
    ],
)
def test_ambiguous_or_invalid_index_fails_closed(
    status: int, url: str, mime: str, body: bytes
) -> None:
    with pytest.raises(ValueError) as exc:
        verifier.parse_index_response(status, url, mime, body, NAME, VERSION)
    assert "secret" not in str(exc.value)


@pytest.mark.parametrize("present", [None, (), (WHEEL,), (SDIST,), (WHEEL, SDIST)])
def test_only_missing_files_are_eligible(present: tuple[str, ...] | None) -> None:
    files = None if present is None else {name: EXPECTED[name] for name in present}
    assert verifier.missing_distributions(EXPECTED, files) == tuple(
        sorted(set(EXPECTED).difference(present or ()))
    )


@pytest.mark.parametrize("existing", [{WHEEL: "c" * 64}, {"../bad": "a" * 64}])
def test_incompatible_retry_requires_original_bytes(existing: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        verifier.missing_distributions(EXPECTED, existing)


@pytest.mark.parametrize("missing", [(), (WHEEL,), (SDIST,), (WHEEL, SDIST)])
def test_stage_preserves_only_missing_bytes(source: Path, missing: tuple[str, ...]) -> None:
    dest = source.parent / "upload"
    expected = hashes(source)
    verifier.stage_missing(source, dest, expected=expected, missing=missing)
    assert hashes(dest) == {name: expected[name] for name in missing}


@pytest.mark.parametrize(
    "damage",
    [
        "changed",
        "existing",
        "duplicate",
        "traversal",
        "unsafe_manifest",
        "corrupt_copy",
        "symlink",
        "inside_source",
        "partial_manifest",
        "bad_digest",
    ],
)
def test_stage_rejects_changed_or_untrusted_inputs(
    source: Path, damage: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = source.parent / "upload"
    expected = hashes(source)
    missing: tuple[str, ...] = (WHEEL,)
    if damage == "changed":
        sdist(source / SDIST, META + b"\nchanged")
    elif damage == "existing":
        dest.mkdir()
        (dest / "secret").touch()
    elif damage == "symlink":
        dest.symlink_to(source)
    elif damage == "inside_source":
        dest = source / "stage"
    elif damage == "duplicate":
        missing = (WHEEL, WHEEL)
    elif damage == "traversal":
        missing = ("../secret",)
    elif damage == "unsafe_manifest":
        expected["../secret"] = expected.pop(WHEEL)
    elif damage == "partial_manifest":
        expected.pop(SDIST)
    elif damage == "bad_digest":
        expected[SDIST] = "a"
    elif damage == "corrupt_copy":

        def corrupt(src: Path, dst: Path) -> None:
            dst.write_bytes(b"wrong")

        monkeypatch.setattr("shutil.copyfile", corrupt)
    with pytest.raises(ValueError):
        verifier.stage_missing(source, dest, expected=expected, missing=missing)
    if damage == "existing":
        assert (dest / "secret").exists()


def test_partial_exact_version_response_cannot_confirm_absence() -> None:
    with patch("http.client.HTTPSConnection", autospec=True) as connect:
        reply = json_reply({"message": "Not Found"}, 404)
        reply.headers["Content-Range"] = "bytes 0-20/100"
        connect.return_value.getresponse.return_value.__enter__.return_value = reply
        with pytest.raises(ValueError):
            verifier.fetch_index(VERSION)


def test_fetch_uses_only_the_fixed_version_endpoint() -> None:
    with patch("http.client.HTTPSConnection", autospec=True) as connect:
        conn = connect.return_value
        reply = json_reply({"message": "Not Found"}, 404)
        conn.getresponse.return_value.__enter__.return_value = reply
        assert verifier.fetch_index(VERSION) is None
        connect.assert_called_once_with("pypi.org", timeout=10)
        conn.request.assert_called_once_with("GET", f"/pypi/{NAME}/{VERSION}/json")
        reply.read.assert_called_once_with(1_048_577)


@pytest.mark.parametrize("failure", [TimeoutError, ssl.SSLError, ConnectionError])
def test_fetch_network_error_is_not_absence(failure: type[OSError]) -> None:
    with patch("http.client.HTTPSConnection", autospec=True) as connect:
        connect.return_value.request.side_effect = failure("secret")
        with pytest.raises(ValueError) as exc:
            verifier.fetch_index(VERSION)
        assert "secret" not in str(exc.value)


@pytest.mark.parametrize(
    ("status", "types", "body"),
    [
        (302, [JSON], ABSENT),
        (404, [JSON, JSON], ABSENT),
        (404, [JSON], ABSENT + b" " * 1_048_576),
    ],
)
def test_fetch_refuses_redirects_ambiguous_headers_and_oversize(
    status: int,
    types: list[str],
    body: bytes,
) -> None:
    with patch("http.client.HTTPSConnection", autospec=True) as connect:
        conn = connect.return_value
        reply = conn.getresponse.return_value.__enter__.return_value
        reply.status = status
        reply.length = 0
        reply.chunked = False
        reply.headers = Message()
        reply.headers["Content-Length"] = str(len(body))
        for mime in types:
            reply.headers["Content-Type"] = mime
        reply.read.return_value = body
        with pytest.raises(ValueError):
            verifier.fetch_index(VERSION)
        assert conn.request.call_count == 1


def command(source: Path, mode: str, *, build: bool = False, dest: str = "upload") -> list[str]:
    args = [mode, "--tag", f"v{VERSION}", "--directory", str(source)]
    args += ["--repository", REPO]
    if not build:
        args += ["--expected-version", VERSION, "--manifest", json.dumps(hashes(source))]
    if mode in ("stage", "stage-github"):
        args += ["--destination", str(source.parent / dest)]
    return args


REPO = f"Dingxingdi/{NAME}"
PUBLIC = {"private": False, "full_name": REPO}
WRITE_REPO = PUBLIC | {"permissions": {"push": True}}
RELEASE = {"id": 17, "tag_name": f"v{VERSION}", "draft": False, "assets_url": "https://invalid"}


def asset(name: str, digest: str) -> dict[str, str]:
    return {"name": name, "state": "uploaded", "digest": f"sha256:{digest}"}


def json_reply(data: object, status: int = 200) -> Mock:
    body = json.dumps(data).encode()
    headers = Message()
    headers["Content-Type"] = "application/json; charset=utf-8"
    headers["Content-Length"] = str(len(body))
    reply = Mock(status=status, length=0, headers=headers, chunked=False)
    reply.read.return_value = body
    return reply


def _git_discovery() -> Mock:
    body = b"001f# service=git-receive-pack\n0000" + b"003d" + b"a" * 40 + b" refs/heads/main\n0000"
    reply = json_reply(None)
    reply.headers.replace_header("Content-Type", "application/x-git-receive-pack-advertisement")
    reply.headers.replace_header("Content-Length", str(len(body)))
    reply.read.return_value = body
    return reply


@pytest.mark.parametrize("draft", [True, False])
def test_actions_job_can_check_catalog_with_git_write_access(
    monkeypatch: pytest.MonkeyPatch, draft: bool
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setenv("GH_TOKEN", "test-token")
    catalog = [RELEASE, dict(RELEASE, id=18, draft=True)] if draft else [RELEASE]
    with patch("http.client.HTTPSConnection", autospec=True) as connect:
        conn = connect.return_value
        conn.getresponse.return_value.__enter__.side_effect = [
            json_reply(PUBLIC | {"permissions": {"push": False}}),
            _git_discovery(),
            json_reply(RELEASE),
            json_reply(catalog),
            json_reply([]),
        ]
        if draft:
            with pytest.raises(ValueError, match="conflicting draft"):
                verifier.fetch_github(REPO, f"v{VERSION}", token="test-token")
        else:
            assert verifier.fetch_github(REPO, f"v{VERSION}", token="test-token") == {}
        assert connect.call_args_list[1].args == ("github.com",)
        assert all(item.args[0] == "GET" for item in conn.request.call_args_list)
        discovery = conn.request.call_args_list[1]
        assert discovery.args[1] == f"/{REPO}.git/info/refs?service=git-receive-pack"
        auth = discovery.kwargs["headers"]["Authorization"]
        assert auth == "Basic " + base64.b64encode(b"x-access-token:test-token").decode()


@pytest.mark.parametrize(
    "fault",
    ["read", "redirect", "html", "partial", "short", "other", "timeout", "repo", "job", "token"],
)
def test_actions_jobs_cannot_assume_write_access(
    monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "false" if fault == "job" else "true")
    monkeypatch.setenv("GITHUB_REPOSITORY", "other/project" if fault == "repo" else REPO)
    monkeypatch.setenv("GH_TOKEN", "different" if fault == "token" else "test-token")
    ad = _git_discovery()
    if fault in ("read", "redirect"):
        ad.status = 403 if fault == "read" else 302
    elif fault == "html":
        ad.headers.replace_header("Content-Type", "text/html")
    elif fault == "partial":
        ad.headers["Content-Range"] = "bytes 0-44/120"
    elif fault == "short":
        ad.length = 3
    elif fault == "other":
        ad.read.return_value = ad.read.return_value.replace(b"main", b"test")
    elif fault == "timeout":
        ad.read.side_effect = TimeoutError
    with patch("http.client.HTTPSConnection", autospec=True) as connect:
        conn = connect.return_value
        conn.getresponse.return_value.__enter__.side_effect = [
            json_reply(PUBLIC | {"permissions": {"push": False}}),
            ad,
        ]
        with pytest.raises(ValueError, match="draft visibility"):
            verifier.fetch_github(REPO, f"v{VERSION}", token="test-token")
        assert conn.request.call_count == (1 if fault in ("job", "repo", "token") else 2)


def test_github_stage_keeps_matching_wheel_and_only_returns_missing_sdist(
    source: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    expected = hashes(source)
    index = Mock(return_value={SDIST: expected[SDIST]})
    monkeypatch.setenv("GH_TOKEN", "test-token")
    with patch("http.client.HTTPSConnection", autospec=True) as connect:
        assets = [asset(WHEEL, expected[WHEEL])]
        connect.return_value.getresponse.return_value.__enter__.side_effect = [
            json_reply(PUBLIC),
            json_reply(RELEASE),
            json_reply(assets),
            json_reply(WRITE_REPO),
            json_reply(RELEASE),
            json_reply([RELEASE]),
            json_reply(assets),
        ]
        for mode, missing in (("stage", WHEEL), ("stage-github", SDIST)):
            assert verifier.main(command(source, mode, dest=mode), lookup=index) == 0
            result = json.loads(capsys.readouterr().out)
            assert result["missing_files"] == [missing] and result["has_missing"] is True
            assert hashes(source.parent / mode) == {missing: expected[missing]}
            if mode == "stage-github":
                assert result["release_missing"] is False
    assert index.call_count == 2


@pytest.mark.parametrize("present", [(WHEEL, SDIST), (WHEEL,), (SDIST,), ()])
def test_verify_github_requires_complete_release_without_waiting_for_pypi(
    source: Path, present: tuple[str, ...], capsys: pytest.CaptureFixture[str]
) -> None:
    manifest = hashes(source)
    index = Mock(side_effect=TimeoutError("index lag"))
    with patch("http.client.HTTPSConnection", autospec=True) as connect:
        connect.return_value.getresponse.return_value.__enter__.side_effect = [
            json_reply(PUBLIC),
            json_reply(RELEASE),
            json_reply([asset(name, manifest[name]) for name in present]),
        ]
        result = verifier.main(command(source, "verify-github"), lookup=index)
    index.assert_not_called()
    out, err = capsys.readouterr()
    if set(present) == set(manifest):
        assert result == 0 and json.loads(out)["missing_files"] == [] and not err
    else:
        assert result != 0 and not out and err == "incomplete GitHub release\n"


@pytest.mark.parametrize("mode", ["stage-github", "stage"])
def test_unknown_draft_visibility_cannot_authorize_staging(
    source: Path, monkeypatch: pytest.MonkeyPatch, mode: str, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("GH_TOKEN", raising=False)
    with patch("http.client.HTTPSConnection", autospec=True) as connect:
        connect.return_value.getresponse.return_value.__enter__.side_effect = [
            json_reply(PUBLIC),
            json_reply({"message": "Not Found"}, 404),
        ]
        assert verifier.main(command(source, mode), lookup=Mock(return_value=None)) != 0
    assert not (source.parent / "upload").exists()
    assert capsys.readouterr().err == "GitHub release lookup failed\n"


def test_github_creation_requires_authenticated_release_inventory(
    source: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GH_TOKEN", "test-token")
    with patch("http.client.HTTPSConnection", autospec=True) as connect:
        conn = connect.return_value
        conn.getresponse.return_value.__enter__.side_effect = [
            json_reply(WRITE_REPO),
            json_reply({"message": "Not Found"}, 404),
            json_reply([]),
        ]
        assert verifier.main(command(source, "stage-github"), lookup=Mock(return_value=None)) == 0
        assert [call.args for call in conn.request.call_args_list] == [
            ("GET", f"/repos/{REPO}"),
            ("GET", f"/repos/{REPO}/releases/tags/{TAG}"),
            ("GET", f"/repos/{REPO}/releases?per_page=10&page=1"),
        ]
        for call in conn.request.call_args_list:
            assert call.kwargs["headers"]["Authorization"] == "Bearer test-token"
    assert hashes(source.parent / "upload") == hashes(source)
    result = json.loads(capsys.readouterr().out)
    assert result["release_missing"] is True and result["missing_files"] == sorted(hashes(source))


def catalog_page(number: int, *, draft: bool = False) -> Mock:
    records = [RELEASE | {"id": i, "tag_name": f"v1.2.{i}"} for i in range(1, 11)]
    reply = json_reply(records if number == 1 else [RELEASE | {"draft": draft}])
    links = {"next": 2, "last": 2} if number == 1 else {"prev": 1, "first": 1}
    reply.headers["Link"] = ", ".join(
        f'<https://api.github.com/repositories/101/releases?per_page=10&page={page}>; rel="{rel}"'
        for rel, page in links.items()
    )
    return reply


def test_github_inventory_follows_only_expected_pages(
    source: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GH_TOKEN", "test-token")
    with patch("http.client.HTTPSConnection", autospec=True) as connect:
        conn = connect.return_value
        conn.getresponse.return_value.__enter__.side_effect = [
            json_reply(WRITE_REPO | {"id": 101}),
            json_reply(RELEASE),
            catalog_page(1),
            catalog_page(2),
            json_reply([]),
        ]
        assert verifier.main(command(source, "stage-github"), lookup=Mock(return_value=None)) == 0
        assert [call.args for call in conn.request.call_args_list][2:] == [
            ("GET", f"/repos/{REPO}/releases?per_page=10&page=1"),
            ("GET", f"/repos/{REPO}/releases?per_page=10&page=2"),
            ("GET", f"/repos/{REPO}/releases/17/assets?per_page=100&page=1"),
        ]
    assert hashes(source.parent / "upload") == hashes(source)


@pytest.mark.parametrize("github_full", [False, True])
@pytest.mark.parametrize("pypi_full", [False, True])
def test_stages_are_independent_for_empty_or_complete_services(
    source: Path, monkeypatch: pytest.MonkeyPatch, github_full: bool, pypi_full: bool
) -> None:
    expected = hashes(source)
    monkeypatch.setenv("GH_TOKEN", "test-token")
    assets = [asset(n, d) for n, d in expected.items()] if github_full else []
    index = Mock(return_value=expected if pypi_full else None)
    with patch("http.client.HTTPSConnection", autospec=True) as connect:
        connect.return_value.getresponse.return_value.__enter__.side_effect = [
            json_reply(WRITE_REPO),
            json_reply(RELEASE),
            json_reply([RELEASE]),
            json_reply(assets),
            json_reply(PUBLIC),
            json_reply(RELEASE),
            json_reply(assets),
        ]
        for mode, full in (("stage-github", github_full), ("stage", pypi_full)):
            assert verifier.main(command(source, mode, dest=mode), lookup=index) == 0
            assert hashes(source.parent / mode) == ({} if full else expected)


@pytest.mark.parametrize("mode", ["stage-github", "stage"])
@pytest.mark.parametrize(
    "failure", ["extra", "digest", "timeout", "index-extra", "index-digest", "index-timeout"]
)
def test_conflict_or_unknown_on_either_platform_never_stages(
    source: Path, monkeypatch: pytest.MonkeyPatch, mode: str, failure: str
) -> None:
    monkeypatch.setenv("GH_TOKEN", "test-token")
    index = Mock(return_value={})
    assets = json_reply([])
    if failure == "extra":
        assets = json_reply([asset("extra", "a" * 64)])
    elif failure == "digest":
        assets = json_reply([asset(WHEEL, "a" * 64)])
    elif failure == "timeout":
        assets.read.side_effect = TimeoutError()
    elif failure == "index-extra":
        index.return_value = {"extra": "a" * 64}
    elif failure == "index-digest":
        index.return_value = {WHEEL: "a" * 64}
    else:
        index.side_effect = TimeoutError()
    with patch("http.client.HTTPSConnection", autospec=True) as connect:
        replies = [json_reply(WRITE_REPO), json_reply(RELEASE)]
        if mode == "stage-github":
            replies.append(json_reply([RELEASE]))
        connect.return_value.getresponse.return_value.__enter__.side_effect = [*replies, assets]
        assert verifier.main(command(source, mode), lookup=index) != 0
        assert all(call.args[0] == "GET" for call in connect.return_value.request.call_args_list)
    assert not (source.parent / "upload").exists()


@pytest.mark.parametrize(
    "failure",
    ["push", "draft", "duplicate", "id", "redirect", "missing-link", "loop", "stale", "short"],
)
def test_bad_inventory_blocks_creation_and_update(
    source: Path, failure: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # This checks the local REST-only path even when pytest itself runs in Actions.
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("GH_TOKEN", "test-token")
    first, second = catalog_page(1), catalog_page(2, draft=failure == "draft")
    repo = PUBLIC | {"permissions": {"push": failure != "push"}, "id": 101}
    target = json_reply(RELEASE)
    if failure == "duplicate":
        second.read.return_value = json.dumps([RELEASE, RELEASE]).encode()
        second.headers.replace_header("Content-Length", str(len(second.read.return_value)))
    elif failure == "id":
        target = json_reply(RELEASE | {"id": 1729})
    elif failure == "redirect":
        first.headers.replace_header(
            "Link", first.headers["Link"].replace("api.github.com", "evil")
        )
    elif failure == "missing-link":
        del first.headers["Link"]
    elif failure == "loop":
        first.headers.replace_header("Link", first.headers["Link"].replace("page=2", "page=1"))
    elif failure == "stale":
        target = json_reply({"message": "Not Found"}, 404)
    elif failure == "short":
        second.length = 7
    with patch("http.client.HTTPSConnection", autospec=True) as connect:
        conn = connect.return_value
        conn.getresponse.return_value.__enter__.side_effect = [
            json_reply(repo),
            target,
            first,
            second,
            json_reply([]),
        ]
        assert verifier.main(command(source, "stage-github"), lookup=Mock(return_value=None)) != 0
        assert all(
            call.args[1].startswith(f"/repos/{REPO}") for call in conn.request.call_args_list
        )
    assert not (source.parent / "upload").exists()
    assert capsys.readouterr().err == "GitHub release lookup failed\n"


@pytest.mark.parametrize(
    "failure", ["unframed", "pagination", "duplicate-length", "unknown-length"]
)
def test_pypi_ambiguous_transport_cannot_confirm_404(failure: str) -> None:
    reply = json_reply({"message": "Not Found"}, 404)
    if failure == "unframed":
        reply.length = None
        del reply.headers["Content-Length"]
    elif failure == "unknown-length":
        reply.length = None
    elif failure == "pagination":
        reply.headers["Link"] = '<https://invalid/>; rel="next"'
    else:
        reply.headers["Content-Length"] = "0"
    with patch("http.client.HTTPSConnection", autospec=True) as connect:
        connect.return_value.getresponse.return_value.__enter__.return_value = reply
        with pytest.raises(ValueError):
            verifier.fetch_index(VERSION)


def test_github_release_and_asset_listing_must_agree(source: Path) -> None:
    release = RELEASE | {"assets": [asset(WHEEL, hashes(source)[WHEEL])]}
    with patch("http.client.HTTPSConnection", autospec=True) as connect:
        connect.return_value.getresponse.return_value.__enter__.side_effect = [
            json_reply(PUBLIC),
            json_reply(release),
            json_reply([]),
        ]
        assert verifier.main(command(source, "stage"), lookup=Mock(return_value=None)) != 0
    assert not (source.parent / "upload").exists()


def test_unrelated_not_found_response_does_not_authorize_github_creation(
    source: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GH_TOKEN", "test-token")
    with patch("http.client.HTTPSConnection", autospec=True) as connect:
        connect.return_value.getresponse.return_value.__enter__.side_effect = [
            json_reply(WRITE_REPO),
            json_reply({"message": "Not Found", "documentation_url": "secret"}, 404),
            json_reply([]),
        ]
        assert verifier.main(command(source, "stage-github"), lookup=Mock(return_value=None)) != 0
    assert not (source.parent / "upload").exists()


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize(
    ("mode", "build"), [("preflight", True), ("preflight", False), ("stage", False)]
)
def test_github_release_blocks_changed_rebuild_even_if_pypi_lacks_sdist(
    source: Path, partial: bool, mode: str, build: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    original = hashes(source)
    sdist(source / SDIST, META + b"\nchanged")
    assert hashes(source)[SDIST] != original[SDIST]
    index = Mock(return_value={WHEEL: original[WHEEL]} if partial else None)
    with patch("http.client.HTTPSConnection", autospec=True) as connect:
        connect.return_value.getresponse.return_value.__enter__.side_effect = [
            json_reply(PUBLIC),
            json_reply(RELEASE),
            json_reply([asset(name, digest) for name, digest in original.items()]),
        ]
        assert verifier.main(command(source, mode, build=build), lookup=index) != 0
        assert capsys.readouterr().err == "incompatible GitHub distributions\n"
        assert not (source.parent / "upload").exists()


@pytest.mark.parametrize("present", [None, (), (WHEEL,), (SDIST,), (WHEEL, SDIST)])
def test_compatible_github_assets_do_not_change_what_pypi_needs(
    source: Path, present: tuple[str, ...] | None
) -> None:
    expected = hashes(source)
    replies = [json_reply(PUBLIC)]
    root = f"/repos/{REPO}"
    paths = [root, f"{root}/releases/tags/v{VERSION}"]
    if present is None:
        replies.append(json_reply({"message": "Not Found", "status": "404"}, 404))
    else:
        replies.append(json_reply(RELEASE))
        replies.append(json_reply([asset(name, expected[name]) for name in present]))
        paths.append(f"{root}/releases/17/assets?per_page=100&page=1")
    with patch("http.client.HTTPSConnection", autospec=True) as connect:
        conn = connect.return_value
        conn.getresponse.return_value.__enter__.side_effect = replies
        index = Mock(return_value={WHEEL: expected[WHEEL]})
        if present is None:
            # Public 404 permits a read-only conflict check, never a staging decision.
            assert verifier.main(command(source, "preflight"), lookup=index) == 0
            index.assert_called_once_with(VERSION)
        else:
            assert verifier.main(command(source, "stage"), lookup=index) == 0
            assert hashes(source.parent / "upload") == {SDIST: expected[SDIST]}
        assert [call.args for call in conn.request.call_args_list] == [("GET", p) for p in paths]
        for call in conn.request.call_args_list:
            assert call.kwargs["headers"] == {
                "Accept": "application/vnd.github+json",
                "User-Agent": "agent-search-gateway-release",
                "X-GitHub-Api-Version": "2022-11-28",
            }
        assert len(connect.call_args_list) == len(paths)
        for call in connect.call_args_list:
            assert call.args == ("api.github.com",) and call.kwargs == {"timeout": 10}
        for reply in replies:
            reply.read.assert_called_once_with(1_048_577)


_VALID = asset(WHEEL, EXPECTED[WHEEL])


@pytest.mark.parametrize(
    ("step", "data", "status"),
    [
        (0, {"message": "Not Found"}, 404),
        (0, PUBLIC | {"private": True}, 200),
        (0, PUBLIC | {"full_name": "other/repo"}, 200),
        (1, {"message": "unavailable"}, 404),
        (1, {"message": "Not Found", "status": "403"}, 404),
        (1, RELEASE | {"tag_name": "v1.0.0"}, 200),
        (1, RELEASE | {"id": True}, 200),
        (1, RELEASE | {"id": 0}, 200),
        (1, RELEASE | {"id": "../secret"}, 200),
        (1, RELEASE | {"draft": True}, 200),
        (2, {"message": "Not Found"}, 404),
        (2, {}, 200),
        (2, [None], 200),
        (2, [_VALID, _VALID], 200),
        (2, [_VALID, asset("../secret", "a" * 64)], 200),
        (2, [_VALID | {"state": "starter"}], 200),
        (2, [{"name": WHEEL, "state": "uploaded"}], 200),
        (2, [_VALID | {"digest": None}], 200),
        (2, [_VALID | {"digest": "sha512:" + "a" * 64}], 200),
        (2, [asset(WHEEL, "a" * 63)], 200),
        (2, [asset(WHEEL, "A" * 64)], 200),
    ],
)
def test_github_refuses_unverified_release_or_asset(step: int, data: object, status: int) -> None:
    with patch("http.client.HTTPSConnection", autospec=True) as connect:
        replies = [json_reply(PUBLIC), json_reply(RELEASE)][:step]
        replies.append(json_reply(data, status))
        connect.return_value.getresponse.return_value.__enter__.side_effect = replies
        with pytest.raises(ValueError):
            verifier.fetch_github(REPO, f"v{VERSION}")


@pytest.mark.parametrize(
    "failure",
    [301, 401, 403, 429, 503, "link", "timeout", "tls", "short", "type", "large", "duplicate"],
)
def test_github_lookup_failures_never_stage_or_disclose_input(
    source: Path, failure: int | str, capsys: pytest.CaptureFixture[str]
) -> None:
    reply = json_reply([], failure if isinstance(failure, int) else 200)
    if failure == "link":
        reply.headers["Link"] = '<https://secret/>; rel="next"'
    elif failure == "timeout":
        reply.read.side_effect = TimeoutError("secret")
    elif failure == "tls":
        reply.read.side_effect = ssl.SSLError("secret")
    elif failure == "short":
        reply.length = 1
    elif failure == "type":
        reply.headers.replace_header("Content-Type", "text/html")
    elif failure == "large":
        reply.read.return_value = b"[]" + b" " * 1_048_576
    elif failure == "duplicate":
        reply.read.return_value = b'[{"name":"secret","name":"other"}]'
    with patch("http.client.HTTPSConnection", autospec=True) as connect:
        conn = connect.return_value
        conn.getresponse.return_value.__enter__.side_effect = [
            json_reply(PUBLIC),
            json_reply(RELEASE),
            reply,
        ]
        assert verifier.main(command(source, "stage"), lookup=Mock(return_value=None)) != 0
        assert conn.request.call_count == 3
    out, err = capsys.readouterr()
    assert not out and err == "GitHub release lookup failed\n"
    assert not (source.parent / "upload").exists()


@pytest.mark.parametrize("repository", ["", "org", "a/..", "../x", "x/y?z", "x/y%2F", "a/b/c"])
def test_github_rejects_unsafe_repository_before_any_request(repository: str) -> None:
    with patch("http.client.HTTPSConnection") as connect, pytest.raises(ValueError):
        verifier.fetch_github(repository, f"v{VERSION}")
    connect.assert_not_called()


@pytest.fixture
def empty_public_release(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(verifier, "fetch_github", lambda repo, tag, **kwargs: {})


@pytest.mark.usefixtures("empty_public_release")
def test_partial_publisher_failure_and_fresh_retry(
    source: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest = hashes(source)
    partial = {WHEEL: manifest[WHEEL]}
    index = Mock(side_effect=[None, None, None, partial, partial, manifest, manifest, manifest])

    def run(args: list[str], missing: list[str]) -> None:
        assert verifier.main(args, lookup=index) == 0
        out, err = capsys.readouterr()
        assert not err and len(out.splitlines()) == 1
        assert json.loads(out) == {
            "version": VERSION,
            "manifest": manifest,
            "missing_files": missing,
            "has_missing": bool(missing),
        }

    run(command(source, "preflight", build=True), sorted(manifest))
    run(command(source, "preflight"), sorted(manifest))  # GitHub compatibility before PyPI.
    run(command(source, "stage"), sorted(manifest))
    # First publisher stopped after the wheel. The current release cannot be declared complete.
    assert verifier.main(command(source, "verify"), lookup=index) != 0
    assert not capsys.readouterr().out
    run(command(source, "stage", dest="retry"), [SDIST])
    assert hashes(source.parent / "retry") == {SDIST: manifest[SDIST]}
    run(command(source, "verify"), [])
    run(command(source, "stage", dest="complete"), [])
    assert hashes(source.parent / "complete") == {}
    run(command(source, "verify"), [])
    assert index.call_count == 8


@pytest.mark.parametrize("mode", ["stage", "verify", "preflight", "stage-github"])
@pytest.mark.parametrize("failure", ["race", "index", "version", "changed", "manifest", "unsafe"])
@pytest.mark.usefixtures("empty_public_release")
def test_consumers_fail_closed_without_leaking_input(
    source: Path, mode: str, failure: str, capsys: pytest.CaptureFixture[str]
) -> None:
    args = command(source, mode)
    manifest = hashes(source)
    index = Mock(return_value=manifest)
    if failure == "race":
        assert verifier.main(command(source, "preflight", build=True), lookup=index) == 0
        capsys.readouterr()
        index.return_value = {SDIST: "f" * 64}
    elif failure == "index":
        index.side_effect = ValueError("secret")
    elif failure == "version":
        args[args.index("--expected-version") + 1] = "7.1.1"
    elif failure == "changed":
        sdist(source / SDIST, META + b"\nchanged")
        index.return_value = None
    elif failure == "manifest":
        args[args.index("--manifest") + 1] = '{"secret":1}'
    elif failure == "unsafe":
        args[args.index("--tag") + 1] = "--secret=$(echo foo)"
    assert verifier.main(args, lookup=index) != 0
    out, err = capsys.readouterr()
    assert not out and err and "secret" not in err
    assert not (source.parent / "upload").exists()


@pytest.mark.parametrize("mode", ["stage", "verify", "stage-github", "verify-github", "upload"])
def test_no_consumer_can_skip_build_identity(source: Path, mode: str) -> None:
    lookup = Mock(return_value=hashes(source))
    with patch.object(verifier, "fetch_github") as github:
        assert verifier.main(command(source, mode, build=True), lookup=lookup) != 0
    github.assert_not_called()
    lookup.assert_not_called()


@pytest.mark.parametrize(
    "invalid",
    [{}, {WHEEL: "a" * 64}, EXPECTED | {WHEEL: "bad"}, EXPECTED | {"../secret": "a" * 64}],
)
def test_comparison_validates_expected_identity_even_if_index_absent(
    invalid: dict[str, str],
) -> None:
    with pytest.raises(ValueError):
        verifier.missing_distributions(invalid, None)


@pytest.mark.parametrize("path_kind", ["ancestor_link", "parent", "linked_dest"])
def test_unsafe_paths_are_rejected(source: Path, path_kind: str) -> None:
    alias = source.parent / "alias"
    alias.symlink_to(source.parent)
    expected = hashes(source)
    if path_kind == "linked_dest":
        with pytest.raises(ValueError):
            verifier.stage_missing(source, alias / "upload", expected=expected, missing=(WHEEL,))
    else:
        path = alias / "dist" if path_kind == "ancestor_link" else source / ".." / "dist"
        with pytest.raises(ValueError):
            verifier.inspect_distributions(path, expected_version=VERSION)


def test_truncated_response_is_not_definitive_absence() -> None:
    with patch("http.client.HTTPSConnection", autospec=True) as connect:
        reply = json_reply({"message": "Not Found"}, 404)
        reply.length = 5
        connect.return_value.getresponse.return_value.__enter__.return_value = reply
        with pytest.raises(ValueError):
            verifier.fetch_index(VERSION)


def test_release_workflow_embeds_the_exact_standalone_verifier() -> None:
    root = Path(__file__).resolve().parents[2]
    workflow = (root / ".github/workflows/release.yml").read_text(encoding="utf-8")
    marker = "  PYPI_VERIFIER_SOURCE: |\n"
    assert workflow.count("PYPI_VERIFIER_SOURCE:") == 1
    block = workflow.partition(marker)[2].partition("\njobs:\n")[0]
    assert "${{" not in block
    assert textwrap.dedent(block) == Path(verifier.__file__).read_text(encoding="utf-8")


def test_publication_rechecks_retained_bytes_even_with_a_matching_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _preparation(tmp_path, monkeypatch, True)
    digest = snapshot._hash(tmp_path / "runner" / "manifest.json")
    service.files[service.metadata[0]["assets"][0]["id"]] = b"changed"
    with pytest.raises(ValueError, match="distribution"):
        preparation.download_run(
            tmp_path / "delivery",
            service.row,
            "17",
            service.control,
            remote=service,
            expected_digest=digest,
        )


@pytest.mark.parametrize("endpoint", ["retain", "github", "pypi"])
def test_expired_preparation_requires_original_receipt_and_signed_public_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, endpoint: str
) -> None:
    service = _preparation(tmp_path, monkeypatch, endpoint == "retain")
    version = service.row.target_tag[1:]
    sealed = tmp_path / "runner" / "manifest.json"
    sha = snapshot._hash(sealed)
    pair_digest = json.loads(sealed.read_bytes())["artifact_sha256"]
    service.jobs[0]["steps"] = [
        {"name": f"Verified pair 11 {pair_digest}", "conclusion": "success"}
    ]
    service.artifacts.clear()
    if endpoint != "retain":
        record = service.metadata[0]
        record.update(tag_name=service.row.target_tag, assets=[])
        for number, (name, payload) in enumerate(service.payloads.items(), 1):
            service.files[number] = payload
            digest = hashlib.sha256(payload).hexdigest()
            if endpoint == "pypi":
                service.pypi.setdefault(version, []).append(
                    dict(
                        filename=name,
                        size=len(payload),
                        digests={"sha256": digest},
                        yanked=False,
                        number=number,
                    )
                )
            else:
                record["assets"].append(
                    dict(id=number, name=name, size=len(payload), digest="sha256:" + digest)
                )

    def recover(stage: Path) -> snapshot.Record:
        return preparation.download_run(
            stage, service.row, "17", service.control, remote=service, expected_digest=sha
        )

    recovered = tmp_path / "recovered"
    assert recover(recovered) == json.loads(sealed.read_bytes())
    assert {p.name: p.read_bytes() for p in (recovered / "dist").iterdir()} == service.payloads
    service.jobs[0]["steps"][0]["name"] = f"Verified pair 99 {pair_digest}"
    with pytest.raises(ValueError):
        recover(tmp_path / "replaced")
    service.jobs[0]["steps"].clear()
    with pytest.raises(ValueError):
        recover(tmp_path / "unauthorized")


@pytest.mark.parametrize("required", ["17", "complete"])
def test_pypi_release_waits_for_complete_matching_github_identity(
    source: Path, capsys: pytest.CaptureFixture[str], required: str
) -> None:
    ids = {WHEEL: 101, SDIST: 102}
    assets: list[dict[str, object]] = [
        dict(asset(n, digest), id=ids[n]) for n, digest in hashes(source).items()
    ]
    args = command(source, "stage") + ["--require-github", required]
    if required == "17":
        args.extend(["--asset-ids", json.dumps(ids)])
    with patch("http.client.HTTPSConnection", autospec=True) as connect:

        def stage(number: int, files: list[dict[str, object]]) -> int:
            connect.return_value.getresponse.return_value.__enter__.side_effect = [
                json_reply(PUBLIC),
                json_reply(RELEASE | {"id": number, "assets": files}),
                json_reply(files),
            ]
            return verifier.main(args, lookup=Mock(return_value=None))

        assert stage(17, assets[:1]) != 0
        assert capsys.readouterr().err == "incomplete GitHub release\n"
        if required == "17":
            assert stage(18, assets) != 0
            assert stage(17, [dict(assets[0], id=48), assets[1]]) != 0
        assert not (source.parent / "upload").exists()
        assert stage(17, assets) == 0
        assert hashes(source.parent / "upload") == hashes(source)


def _delivery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> PreparationService:
    service = _preparation(tmp_path, monkeypatch, mode == "retain")
    monkeypatch.chdir(service.repo)
    rows = (service.row,)
    monkeypatch.setattr(preparation, "load_manifest", lambda: rows)
    monkeypatch.setattr(manifest, "load_manifest", lambda: rows)
    repository = "Dingxingdi/agent-search-gateway"
    digest = snapshot._hash(tmp_path / "runner" / "manifest.json")
    tag = service.row.target_tag
    for name, value in dict(
        OPERATION="publish-history",
        TAG_NAME=tag,
        GITHUB_RUN_ID="36",
        PREPARE_RUN_ID="17",
        GITHUB_REPOSITORY=repository,
        GITHUB_RUN_ATTEMPT="1",
        GITHUB_EVENT_NAME="workflow_dispatch",
        GITHUB_WORKFLOW_REF=f"{repository}/.github/workflows/release.yml@refs/heads/main",
        GITHUB_WORKFLOW_SHA=service.control,
        GITHUB_REF_PROTECTED="true",
        GITHUB_SHA=service.control,
        GITHUB_REF="refs/heads/main",
        PUSH_DELETED="",
        ASG_RELEASE_TRANSITION=f"history:{service.control}",
        MANIFEST_SHA256=("a" * 64 if mode == "unapproved" else digest),
    ).items():
        monkeypatch.setenv(name, value)

    def read(path: str) -> object:
        if not path.startswith("actions/workflows/release.yml/runs?"):
            return service.api(path)
        runs = []
        if "status=in_progress" in path:
            runs.append({"id": 36, "display_title": f"Release {tag}"})
        if mode == "concurrent" and "status=waiting" in path:
            runs.append({"id": 33, "display_title": f"Release {tag}"})
        return dict(total_count=len(runs), workflow_runs=runs)

    monkeypatch.setattr(preparation, "github", read)
    return service


@pytest.mark.parametrize("mode", ["concurrent", "stale", "unapproved", "retain", "rebuild"])
def test_delivery_rechecks_the_dispatch_and_in_flight_runs_before_transfer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str
) -> None:
    service = _delivery(tmp_path, monkeypatch, mode)
    tag = service.row.target_tag
    capsys.readouterr()
    if mode == "stale":
        monkeypatch.setenv("ASG_RELEASE_TRANSITION", "")
    if mode in {"concurrent", "stale", "unapproved"}:
        with pytest.raises(ValueError):
            preparation.main("delivery")
        assert not capsys.readouterr().out and not (service.repo / "delivery").exists()
        return

    preparation.main("delivery")
    outputs = dict(line.split("=", 1) for line in capsys.readouterr().out.splitlines())
    assert outputs["version"] == tag[1:]
    assert json.loads(outputs["manifest"]) == hashes(service.repo / "delivery" / "dist")
    assert outputs["release_id"] == ("1" if mode == "retain" else "complete")
    assets = service.metadata[0]["assets"] if mode == "retain" else []
    assert json.loads(outputs["asset_ids"]) == {a["name"]: a["id"] for a in assets}


@pytest.mark.parametrize("mode", ["stage", "stage-github"])
@pytest.mark.parametrize("drift", ["oid", "commit", "name", "nested", "deleted", "none"])
def test_write_boundaries_reject_a_moved_or_unknown_tag(
    source: Path, mode: str, drift: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    oid, commit = RETAIN.target_oid, RETAIN.target_commit
    monkeypatch.setenv("GH_TOKEN", "test-token")
    monkeypatch.setattr(verifier, "fetch_github", lambda *args, **kwargs: hashes(source))
    args = command(source, mode) + ["--target", f"{oid}:{commit}"]
    ref = {"type": "tag", "sha": "c" * 40 if drift == "oid" else oid}
    obj = {
        "type": "tag" if drift == "nested" else "commit",
        "sha": "d" * 40 if drift == "commit" else commit,
    }
    tag = "another" if drift == "name" else TAG
    with patch("http.client.HTTPSConnection", autospec=True) as connect:
        conn = connect.return_value
        conn.getresponse.return_value.__enter__.side_effect = [
            json_reply(
                dict(ref=f"refs/tags/{TAG}", object=ref), 404 if drift == "deleted" else 200
            ),
            json_reply(dict(sha=oid, tag=tag, object=obj)),
        ]
        result = verifier.main(args, lookup=lambda version: None)
    if drift == "none":
        assert result == 0
        assert [call.args for call in conn.request.call_args_list] == [
            ("GET", f"/repos/{REPO}/git/ref/tags/{TAG}"),
            ("GET", f"/repos/{REPO}/git/tags/{oid}"),
        ]
        for call in conn.request.call_args_list:
            assert ("Authorization" in call.kwargs["headers"]) == (mode == "stage-github")
    else:
        assert result != 0 and not (source.parent / "upload").exists()
        assert conn.request.called


@pytest.mark.parametrize("fault", ["none", "draft", "visibility", "release-id", "asset-id", "hash"])
def test_retained_catalog_gets_only_the_approved_public_pair_and_checks_drafts(
    source: Path, fault: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GH_TOKEN", "test-token")
    ids = {WHEEL: 101, SDIST: 102}
    expected = hashes(source)
    assets = [dict(asset(n, digest), id=ids[n]) for n, digest in expected.items()]
    public = dict(RELEASE, assets=assets)
    inventory = [public]
    if fault == "draft":
        inventory.append(dict(public, id=42, draft=True))
    elif fault == "release-id":
        public["id"] = 61
    elif fault == "asset-id":
        assets[0]["id"] = 201
    elif fault == "hash":
        expected[SDIST] = "e" * 64
    args = ["catalog", "--tag", TAG, "--repository", REPO, "--require-github", "17"]
    args += ["--asset-ids", json.dumps(ids), "--manifest", json.dumps(expected)]
    with patch("http.client.HTTPSConnection", autospec=True) as connect:
        conn = connect.return_value
        conn.getresponse.return_value.__enter__.side_effect = [
            json_reply(PUBLIC if fault == "visibility" else WRITE_REPO),
            json_reply(public),
            json_reply(inventory),
            json_reply(assets),
        ]
        result = verifier.main(args, lookup=Mock(side_effect=AssertionError))
    assert (result == 0) == (fault == "none")
    assert conn.request.called
    for call in conn.request.call_args_list:
        assert call.args[0] == "GET" and call.args[1].startswith(f"/repos/{REPO}")
        assert call.kwargs["headers"]["Authorization"] == "Bearer test-token"


@pytest.mark.parametrize(
    "fault",
    [
        "none",
        "not-expired",
        "no-approval",
        "missing-receipt",
        "wrong-receipt",
        "wrong-archive",
        "wrong-oid",
        "untrusted-path",
        "changed-bytes",
        "wrong-run",
        "signature",
    ],
)
def test_only_the_archived_pair_can_resume_a_single_wheel_after_expiry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fault: str,
) -> None:
    service = _delivery(tmp_path, monkeypatch, "rebuild")
    assert _archive(tmp_path, service) == 0
    sealed = tmp_path / "target" / service.row.target_tag
    data = snapshot._read(sealed / "manifest.json")
    outputs = capsys.readouterr().out.splitlines()
    (oids,) = [line.split("=", 1)[1] for line in outputs if line.startswith("blob_oids=")]
    pair = dict(zip(oids.split(), data["dist"], strict=True))
    wheel, sdist = data["dist"]
    service.metadata[0].update(
        tag_name=service.row.target_tag,
        assets=[
            dict(
                id=101,
                name=wheel["filename"],
                digest="sha256:" + wheel["sha256"],
                size=wheel["size"],
            )
        ],
    )
    service.files[101] = (sealed / "dist" / wheel["filename"]).read_bytes()
    witness = dict(name=f"Recovery blobs {oids}", conclusion="success")
    service.jobs[0]["steps"] = [
        dict(name=f"Verified pair 11 {data['artifact_sha256']}", conclusion="success"),
        witness,
    ]
    if fault != "not-expired":
        service.artifacts.clear()
    monkeypatch.setenv("RECOVER_ARCHIVE", "false" if fault == "no-approval" else "true")
    if fault == "missing-receipt":
        service.jobs[0]["steps"].pop()
    if fault == "wrong-receipt":
        witness["conclusion"] = "skipped"
    if fault == "wrong-archive":
        service.jobs[0]["steps"][0]["name"] = f"Verified pair 12 {data['artifact_sha256']}"
    if fault == "untrusted-path":
        witness["name"] = "Recovery blobs https://example.invalid " + "d" * 40
    if fault == "signature":
        service.authorized = False
    if fault == "wrong-run":
        service.invocation = "42"

    read = service.api
    requests: list[str] = []

    def github(path: str) -> object:
        if not path.startswith("git/blobs/"):
            return read(path)
        oid = path.removeprefix("git/blobs/")
        requests.append(oid)
        file = pair[oid]
        payload = (sealed / "dist" / file["filename"]).read_bytes()
        if fault == "changed-bytes":
            payload += b"changed"
        return dict(
            sha="0" * 40 if fault == "wrong-oid" else oid,
            encoding="base64",
            size=len(payload),
            content=base64.encodebytes(payload).decode(),
        )

    monkeypatch.setattr(service, "api", github)
    service.verified.clear()
    if fault != "none":
        with pytest.raises((ValueError, subprocess.CalledProcessError)):
            preparation.main("delivery")
        assert not capsys.readouterr().out
        if fault not in ("wrong-run", "signature", "wrong-oid", "changed-bytes"):
            assert not requests
        return

    preparation.main("delivery")
    assert requests == list(pair)
    dist = service.repo / "delivery" / "dist"
    assert sorted(service.verified) == sorted(service.payloads)
    assert {p.name: p.read_bytes() for p in dist.iterdir()} == service.payloads
    existing = {wheel["filename"]: hashlib.sha256(service.files[101]).hexdigest()}
    assert verifier.missing_distributions(hashes(dist), existing) == (sdist["filename"],)
