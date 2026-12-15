import hashlib
import io
import json
import ssl
import stat
import tarfile
import textwrap
import zipfile
from email.message import Message
from email.parser import BytesHeaderParser
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from scripts import verify_pypi_distributions as verifier
from scripts.verify_release_version import expected_package_version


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


def wheel(path: Path, data: bytes = META, *, link: bool = False) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        info = zipfile.ZipInfo(f"{STEM}.dist-info/METADATA")
        if link:
            info.external_attr = stat.S_IFLNK << 16
        archive.writestr(info, data)
        archive.writestr("setup.py", "raise AssertionError")


def sdist(path: Path, data: bytes = META, *, link: bool = False, copies: int = 1) -> None:
    with tarfile.open(path, "w:gz") as archive:
        nested = tarfile.TarInfo(f"{STEM}/src/package.egg-info/PKG-INFO")
        archive.addfile(nested)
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
                {"filename": name, "digests": {"sha256": digest}, "url": "http://invalid/secret"}
                for name, digest in files.items()
            ],
        }
    ).encode()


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


def test_fetch_uses_only_the_fixed_version_endpoint() -> None:
    with patch("http.client.HTTPSConnection", autospec=True) as connect:
        conn = connect.return_value
        reply = conn.getresponse.return_value.__enter__.return_value
        reply.status = 404
        reply.length = 0
        reply.headers.get_all.return_value = [JSON]
        reply.read.return_value = ABSENT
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
        reply.headers.get_all.return_value = types
        reply.read.return_value = body
        with pytest.raises(ValueError):
            verifier.fetch_index(VERSION)
        assert conn.request.call_count == 1


def command(source: Path, mode: str, *, build: bool = False, dest: str = "upload") -> list[str]:
    args = [mode, "--tag", f"v{VERSION}", "--directory", str(source)]
    args += ["--repository", REPO]
    if not build:
        args += ["--expected-version", VERSION, "--manifest", json.dumps(hashes(source))]
    if mode == "stage":
        args += ["--destination", str(source.parent / dest)]
    return args


REPO = f"Dingxingdi/{NAME}"
PUBLIC = {"private": False, "full_name": REPO}
RELEASE = {"id": 17, "tag_name": f"v{VERSION}", "draft": False, "assets_url": "https://invalid"}


def asset(name: str, digest: str) -> dict[str, str]:
    return {"name": name, "state": "uploaded", "digest": f"sha256:{digest}"}


def github_reply(data: object, status: int = 200) -> Mock:
    body = json.dumps(data).encode()
    headers = Message()
    headers["Content-Type"] = "application/json; charset=utf-8"
    headers["Content-Length"] = str(len(body))
    reply = Mock(status=status, length=0, headers=headers, chunked=False)
    reply.read.return_value = body
    return reply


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
            github_reply(PUBLIC),
            github_reply(RELEASE),
            github_reply([asset(name, digest) for name, digest in original.items()]),
        ]
        assert verifier.main(command(source, mode, build=build), lookup=index) != 0
        assert capsys.readouterr().err == "incompatible GitHub distributions\n"
        assert not (source.parent / "upload").exists()


@pytest.mark.parametrize("present", [None, (), (WHEEL,), (SDIST,), (WHEEL, SDIST)])
def test_compatible_github_assets_do_not_change_what_pypi_needs(
    source: Path, present: tuple[str, ...] | None
) -> None:
    expected = hashes(source)
    replies = [github_reply(PUBLIC)]
    root = f"/repos/{REPO}"
    paths = [root, f"{root}/releases/tags/v{VERSION}"]
    if present is None:
        replies.append(github_reply({"message": "Not Found", "status": "404"}, 404))
    else:
        replies.append(github_reply(RELEASE))
        replies.append(github_reply([asset(name, expected[name]) for name in present]))
        paths.append(f"{root}/releases/17/assets?per_page=100&page=1")
    with patch("http.client.HTTPSConnection", autospec=True) as connect:
        conn = connect.return_value
        conn.getresponse.return_value.__enter__.side_effect = replies
        index = Mock(return_value={WHEEL: expected[WHEEL]})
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
        replies = [github_reply(PUBLIC), github_reply(RELEASE)][:step]
        replies.append(github_reply(data, status))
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
    reply = github_reply([], failure if isinstance(failure, int) else 200)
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
            github_reply(PUBLIC),
            github_reply(RELEASE),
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
def no_public_release(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(verifier, "fetch_github", lambda repo, tag: None)


@pytest.mark.usefixtures("no_public_release")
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


@pytest.mark.parametrize("mode", ["stage", "verify", "preflight"])
@pytest.mark.parametrize("failure", ["race", "index", "version", "changed", "manifest", "unsafe"])
@pytest.mark.usefixtures("no_public_release")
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


@pytest.mark.parametrize("mode", ["stage", "verify", "upload"])
def test_no_consumer_can_skip_build_identity(source: Path, mode: str) -> None:
    lookup = Mock(return_value=hashes(source))
    assert verifier.main(command(source, mode, build=True), lookup=lookup) != 0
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
        reply = connect.return_value.getresponse.return_value.__enter__.return_value
        reply.status = 404
        reply.length = 5
        reply.headers.get_all.return_value = [JSON]
        reply.read.return_value = ABSENT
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
