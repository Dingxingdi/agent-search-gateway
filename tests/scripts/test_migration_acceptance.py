"""Exercise one release against independent synthetic GitHub and PyPI downloads."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import zipfile
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from scripts import verify_pypi_distributions as verifier
from scripts.release_migration import __main__ as cli
from scripts.release_migration import acceptance, history, preparation, snapshot
from scripts.release_migration.snapshot import Record
from tests.scripts import test_migration_history as history_fixtures
from tests.scripts import test_migration_snapshot as snapshot_fixtures
from tests.scripts.test_migration_history import PreparationService, _archive, _preparation


def published(
    root: Path, patch: pytest.MonkeyPatch, *, retain: bool = False, fault: str = ""
) -> PreparationService:
    service = _preparation(root, patch, retain)
    patch.setattr(acceptance, "CONTROL_ROOT", service.repo)
    row = service.row
    tag = row.target_tag
    version = tag[1:]
    if not retain:
        snapshot.snapshot(root, (row,), repo=service.repo, remote=service)
    assert _archive(root, service) == 0
    if not retain:
        service.metadata.append(
            dict(
                service.metadata[0],
                id=2,
                tag_name=tag,
                name=tag,
                published_at="2026-02-01T00:00:00Z",
                assets=[],
            )
        )
    release = service.metadata[-1]
    service.pypi[version] = []
    for number, (name, data) in enumerate(service.payloads.items(), 3):
        sha = hashlib.sha256(data).hexdigest()
        if not retain:
            service.files[number] = data
            release["assets"].append(
                dict(id=number, name=name, size=len(data), digest="sha256:" + sha)
            )
        service.files[number + 10] = data
        service.pypi[version].append(
            dict(
                filename=name,
                size=len(data),
                digests={"sha256": sha},
                yanked=False,
                number=number + 10,
            )
        )
    for asset in release["assets"]:
        asset["state"] = "uploaded"
    index = dict(info=dict(name=verifier.NAME, version=version), urls=service.pypi[version])

    def response(path: str) -> tuple[int, str, bytes]:
        assert path == f"/pypi/{verifier.NAME}/{version}/json"
        return 200, "application/json", json.dumps(index).encode()

    patch.setattr(verifier, "_pypi_response", response)
    patch.setattr(cli, "Remote", lambda: service)
    patch.setattr(history, "history_check", lambda *args: {"row": asdict(row)})
    target = root / "target" / tag
    digest = snapshot._hash(target / "manifest.json")
    snapshot._save(
        target / "publication.json",
        dict(
            release_id=release["id"],
            name=tag,
            tag=tag,
            published_at=release["published_at"],
            body_sha256=hashlib.sha256(b"notes").hexdigest(),
            publish_run_id="31",
            manifest_sha256=digest,
            control_sha=service.control,
            approval="approved",
        ),
    )
    receipt = dict(name=f"Verified history {tag} 17 {digest}", conclusion="success")
    jobs = [
        dict(
            name=name,
            status="completed",
            conclusion=conclusion,
            run_id=31,
            run_attempt=1,
            steps=[receipt] if name.startswith("Verify") else [],
        )
        for name, conclusion in (
            ("Verify archived historical publication", "success"),
            ("Publish GitHub Release", "skipped" if retain else "success"),
            ("Inspect retained release catalog", "success" if retain else "skipped"),
            ("Publish to PyPI", "success"),
        )
    ]
    title = "Release v0.4.0" if fault == "wrong-run" else f"Release {tag}"
    if fault == "skipped-catalog":
        jobs[2]["conclusion"] = "skipped"
    if fault == "wrong-receipt":
        receipt["name"] = f"Verified history {tag} 19 {digest}"
    routes = {
        "actions/runs/31": dict(service.run, id=31, display_title=title),
        "actions/runs/31/jobs?per_page=100": dict(total_count=len(jobs), jobs=jobs),
        "releases/tags/" + tag: release,
        f"releases/{release['id']}/assets?per_page=100": release["assets"],
    }

    def api(path: str, **kwargs: Any) -> Any:
        return routes[path] if path in routes else service.api(path)

    patch.setattr(preparation, "github", api)
    patch.setattr(acceptance, "github", api)

    service.verified.clear()
    return service


def accept(root: Path, service: PreparationService) -> int:
    return cli.main(["accept", "--root", str(root), "--tag", service.row.target_tag])


def test_row_requires_independent_downloads_and_all_applicable_installs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = published(tmp_path, monkeypatch)
    service.files[14] += b"corrupted after indexing"
    calls = []

    def package(item: Record) -> bytes:
        calls.append(item["number"])
        return service.files[item["number"]]

    monkeypatch.setattr(service, "package", package)
    status = accept(tmp_path, service)
    assert calls == [13, 14]
    assert status == 1
    record = tmp_path / "target" / service.row.target_tag / "acceptance/1/evidence.json"
    assert snapshot._read(record)["check"] == "pypi"


@pytest.mark.parametrize("check", ["github", "index"])
def test_failed_download_records_the_active_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, check: str
) -> None:
    service = published(tmp_path, monkeypatch)
    if check == "github":
        service.files[3] += b"changed"
    else:
        service.pypi[service.row.target_tag[1:]].clear()
    assert accept(tmp_path, service) == 1
    record = tmp_path / "target" / service.row.target_tag / "acceptance/1/evidence.json"
    assert snapshot._read(record)["check"] == check


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Create your `config.toml` from the `config.example.toml` file.", True),
        ("Create config.toml\nfrom config.example.toml", False),
        ("Create config.example.toml from config.toml", False),
        pytest.param("Create config.toml from " * 10_000, False, id="long-incomplete"),
    ],
)
def test_manual_template_instructions_must_be_in_order_on_one_line(
    text: str, expected: bool
) -> None:
    assert acceptance._manual_template(text) is expected


def test_accept_rechecks_signatures_for_both_downloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, _ = installation(tmp_path, monkeypatch)
    assert accept(tmp_path, service) == 0
    assert sorted(service.verified) == sorted(list(service.payloads) * 2)


def test_linked_temp_parent_allows_install_and_independent_recheck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, _ = installation(tmp_path, monkeypatch, retain=True)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    alias = tmp_path / "linked-temp"
    alias.symlink_to(scratch, target_is_directory=True)
    monkeypatch.setattr("tempfile.tempdir", str(alias))
    assert accept(tmp_path, service) == 0
    report = acceptance.verify(tmp_path, (service.row,), service.row)
    acceptance.recheck(service.row, report, service)


def test_delivery_receipt_binds_only_validated_publication_inputs() -> None:
    workflow = Path(".github/workflows/release.yml").read_text().split("  history-verify:\n")[1]
    job = workflow.split("\n  build:")[0]
    receipt = "Verified history ${{ inputs.tag_name }} ${{ inputs.prepare_run_id }} "
    assert receipt + "${{ inputs.manifest_sha256 }}" in job
    assert job.index("release_migration.preparation delivery") < job.index(receipt)


def installation(
    root: Path, patch: pytest.MonkeyPatch, *, retain: bool = False, fault: str = ""
) -> tuple[PreparationService, list[str]]:
    name = verifier.NAME
    entries = {name: "agent_search_gateway.cli:main"}
    if not retain:
        entries["asg"] = entries[name]
        entries[name + "-mcp"] = "agent_search_gateway.mcp.__main__:main"
    original = snapshot_fixtures.packages

    def packages(version: str) -> dict[str, bytes]:
        pair = original(version)
        wheel = verifier._filenames(version)[0]
        stream = io.BytesIO(pair[wheel])
        with zipfile.ZipFile(stream, "a") as archive:
            archive.writestr(
                f"agent_search_gateway-{version}.dist-info/entry_points.txt",
                "[console_scripts]\n" + "".join(f"{k} = {v}\n" for k, v in entries.items()),
            )
        pair[wheel] = stream.getvalue()
        return pair

    patch.setattr(snapshot_fixtures, "packages", packages)
    patch.setattr(history_fixtures, "packages", packages)
    service = published(root, patch, retain=retain, fault=fault)
    tag = service.row.target_tag
    version = tag[1:]
    project = f'[project]\nname="{name}"\nversion="{version}"\n[project.scripts]\n' + "".join(
        f'{key} = "{value}"\n' for key, value in entries.items()
    )
    docs = "Create config.toml from config.example.toml\nagent-search-gateway start"
    if not retain:
        project += "[project.optional-dependencies]\nmcp=['mcp']\n"
        docs += """
agent-search-gateway --version
python3 - <<'PY'
from pathlib import Path
dest = Path.home() / ".config/agent-search-gateway-cli/config.toml"
dest.parent.mkdir(parents=True,exist_ok=True)
if not dest.exists():
    dest.write_text("# template")
PY
"""
    blobs = {
        "pyproject.toml": project,
        "README.md": docs,
        "config.example.toml": "# template",
        "tests/mcp/wheel_smoke.py": 'assert sorted(tool.name for tool in tools) == ["search"]',
    }
    patch.setattr(history, "_blob", lambda repo, commit, path: blobs[path])
    patch.setattr(
        history,
        "history_check",
        lambda *args: {
            "row": asdict(service.row),
            "profile": {"steps": {} if retain else {"version": "--version"}, "scripts": entries},
        },
    )
    calls: list[str] = []
    homes: set[Path] = set()
    actual = subprocess.run

    def run(cmd: list[str], **kwargs: Any) -> Any:
        if "install" not in cmd:
            return actual(cmd, **kwargs)
        env = kwargs["env"]
        home = Path(env["HOME"])
        assert home not in homes and not list(Path(kwargs["cwd"]).iterdir())
        homes.add(home)
        assert env["PATH"].split(os.pathsep)[0] == env["UV_TOOL_BIN_DIR"]
        for key in (
            "UV_TOOL_DIR",
            "UV_TOOL_BIN_DIR",
            "UV_CACHE_DIR",
            "XDG_CONFIG_HOME",
            "XDG_CACHE_HOME",
            "XDG_RUNTIME_DIR",
        ):
            assert Path(env[key]).is_relative_to(home)
        assert not (env.keys() & {"PYTHONPATH", "UV_INDEX_URL", "UV_CONSTRAINT", "API_SECRET"})
        assert env["UV_NO_CONFIG"] == "1" and env["UV_DEFAULT_INDEX"] == "https://pypi.org/simple"
        requirement = cmd[-1]
        calls.append(requirement)
        mcp = "[mcp]" in requirement
        location = requirement.split(" @ ")[-1]
        direct = None
        if "==" not in requirement:
            direct = location if mcp else Path(location).as_uri()
        metadata = dict(name=name, version=version, scripts=entries, mcp=mcp, direct=direct)
        scripts = Path(env["UV_TOOL_DIR"]) / name / "bin"
        scripts.mkdir(parents=True)
        exposed = Path(env["UV_TOOL_BIN_DIR"])
        exposed.mkdir(exist_ok=True)
        for command in [*entries, "python"]:
            path = scripts / command
            if command == "python":
                result = json.dumps(metadata)
                tools = json.dumps([] if fault == "empty" else ["search"])
                script = f"""
import sys
if "list_tools" in sys.argv[-2]:
    print({tools!r})
elif "metadata" in sys.argv[-1]:
    print({result!r})
else:
    import os
    os.execv({sys.executable!r},[{sys.executable!r},*sys.argv[1:]])
"""
            else:
                usage = f"usage: {name} start" + ("" if retain else " --version")
                script = f"""
import sys
print("{name} {version}" if "--version" in sys.argv else "{usage}")
"""
            path.write_text("#!" + sys.executable + "\n" + script)
            path.chmod(0o700)
            if command != "python" and (fault != "path" or command != name):
                (exposed / command).symlink_to(path)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    patch.setenv("API_SECRET", "unrelated")
    patch.setenv("UV_INDEX_URL", "unrelated")
    patch.setattr(subprocess, "run", run)
    return service, calls


def test_every_matching_download_requires_a_complete_matrix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, calls = installation(tmp_path, monkeypatch)
    assert accept(tmp_path, service) == 0
    row = service.row
    assert acceptance.accepted(tmp_path, (row,), row)
    record = tmp_path / "target" / row.target_tag / "acceptance/1/evidence.json"
    raw = record.read_bytes()
    for key in snapshot._read(record)["installs"]:
        changed = json.loads(raw)
        del changed["installs"][key]
        record.write_text(json.dumps(changed))
        assert not acceptance.accepted(tmp_path, (row,), row)
    for key in ("control_sha", "history_sha256", "phase", "provenance_sha256"):
        changed = json.loads(raw)
        changed[key] = "drill"
        record.write_text(json.dumps(changed))
        assert not acceptance.accepted(tmp_path, (row,), row)
    record.write_bytes(raw)
    service.files[14] += b"bad second read"
    assert accept(tmp_path, service) == 1
    assert not acceptance.accepted(tmp_path, (row,), row)
    assert len(calls) == 6
    assert set(calls[-2:]) == {"agent-search-gateway==0.5.0", "agent-search-gateway[mcp]==0.5.0"}


def test_missing_one_install_does_not_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service, calls = installation(tmp_path, monkeypatch)
    install = acceptance._install

    def incomplete(home: Path, plan: Record, caps: acceptance.Capabilities, result: Record) -> None:
        if plan["requirement"] != "agent-search-gateway[mcp]==0.5.0":
            install(home, plan, caps, result)

    monkeypatch.setattr(acceptance, "_install", incomplete)
    assert accept(tmp_path, service) == 1
    assert len(calls) == 5


@pytest.mark.parametrize(("fault", "check"), [("path", "entry"), ("empty", "tools/list")])
def test_old_entry_or_empty_tools_stops_matrix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str, check: str
) -> None:
    service, calls = installation(tmp_path, monkeypatch, fault=fault)
    assert accept(tmp_path, service) == 1
    record = tmp_path / "target" / service.row.target_tag / "acceptance/1/evidence.json"
    installs = snapshot._read(record)["installs"]
    assert [r["check"] for r in installs.values() if r["status"] == "failed"] == [check]
    assert installs["pypi-base"]["status"] == "not-run"
    assert len(calls) == (1 if fault == "path" else 2)


def test_original_without_version_or_mcp_uses_three_isolated_installs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, calls = installation(tmp_path, monkeypatch, retain=True)
    assert accept(tmp_path, service) == 0
    row = service.row
    checked = acceptance.verify(tmp_path, (row,), row)
    assert len(calls) == 3
    assert set(checked["not_applicable"]) == {"mcp", "version", "asg", "download"}
    assert checked["source_published_at"] == checked["release"]["published_at"]


@pytest.mark.parametrize(
    "fault",
    [
        "id",
        "name",
        "body",
        "date",
        "prerelease",
        "draft",
        "signature",
        "wrong-run",
        "wrong-receipt",
        "wrong-control",
        "proof",
        "metadata",
        "approval",
    ],
)
def test_untrusted_history_is_rejected_before_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    service, calls = installation(tmp_path, monkeypatch, fault=fault)
    row = service.row
    target = tmp_path / "target" / row.target_tag
    release = service.metadata[-1]
    if fault == "date":
        release["published_at"] = service.metadata[0]["published_at"]
    elif fault == "signature":
        service.authorized = False
    elif fault == "proof":
        (target / "provenance.json").write_text("{}")
    elif fault == "metadata":
        (target / "dist" / next(iter(service.payloads))).write_bytes(b"wrong")
    elif fault in ("approval", "wrong-control"):
        path = target / "publication.json"
        pub = snapshot._read(path)
        pub["approval" if fault == "approval" else "control_sha"] = "other"
        path.write_text(json.dumps(pub))
    elif fault not in ("wrong-run", "wrong-receipt"):
        release[fault] = True if fault in {"draft", "prerelease"} else "other"
    assert accept(tmp_path, service) == 1
    assert not calls


def test_retained_acceptance_requires_successful_catalog_inspection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, calls = installation(tmp_path, monkeypatch, retain=True, fault="skipped-catalog")
    assert accept(tmp_path, service) == 1
    assert not calls
