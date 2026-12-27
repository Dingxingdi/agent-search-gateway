"""Independently measure one historical release before allowing any cleanup.

After reviewing the publication in handbook C, save target/<tag>/publication.json:
tag, control_sha and manifest_sha256 from the approved dispatch, publish_run_id
(decimal string) from that dispatch, approval="approved" from the environment
review, and release_id (integer), name, published_at, body_sha256 (SHA-256 of
the UTF-8 body, without an added newline) from the reviewed GitHub Release.
Keep retained release metadata exactly as registered in the original snapshot.
"""

from __future__ import annotations

import ast
import configparser
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

from scripts import verify_pypi_distributions as verifier

from . import history, preparation, snapshot
from .ledger import REPOSITORY, Ledger, fingerprint, github
from .manifest import Row, positive_id, preparation_manifest, reviewed_target
from .snapshot import Record, Remote

CONTROL_ROOT = Path(__file__).resolve().parents[2]


def _index(version: str) -> list[Record]:
    path = verifier._index_path(version)
    status, mime, raw = verifier._pypi_response(path)
    indexed = verifier.parse_index_response(
        status, "https://pypi.org" + path, mime, raw, verifier.NAME, version
    )
    if not indexed or len(indexed) != 2:
        raise ValueError("missing PyPI release")
    data: Record = verifier._json_object(raw)
    return list(data["urls"])


def _directory(root: Path, row: Row) -> Path:
    path = root / "target" / row.target_tag / "acceptance"
    if history.is_drill(root) or path.resolve() != path:
        raise ValueError("expected formal target directory")
    return path


def _publication(row: Row, control: str, publication: Record, run: str) -> None:
    number = publication["publish_run_id"]
    data = github(f"actions/runs/{positive_id(number)}")
    if (
        not isinstance(data, dict)
        or data["id"] != int(number)
        or number == run
        or data["path"] != preparation.WORKFLOW
        or data["head_sha"] != control
        or data["head_branch"] != "main"
        or data["repository"]["full_name"] != REPOSITORY
        or data["head_repository"]["full_name"] != REPOSITORY
        or data["event"] != "workflow_dispatch"
        or data["run_attempt"] != 1
        or data["status"] != "completed"
        or data["conclusion"] != "success"
        or data["display_title"] != f"Release {row.target_tag}"
    ):
        raise ValueError("unverified publication run")
    jobs = preparation._list(number, "jobs")
    verify = "Verify archived historical publication"
    for name, result in (
        (verify, "success"),
        ("Publish GitHub Release", "success" if row.mode == "rebuild" else "skipped"),
        ("Inspect retained release catalog", "success" if row.mode == "retain" else "skipped"),
        ("Publish to PyPI", "success"),
    ):
        (job,) = [item for item in jobs if item["name"] == name]
        if (job["status"], job["conclusion"], job["run_id"], job["run_attempt"]) != (
            "completed",
            result,
            int(number),
            1,
        ):
            raise ValueError("wrong delivery job")
        if name == verify:
            expected = f"Verified history {row.target_tag} {run} {publication['manifest_sha256']}"
            (step,) = [s for s in job["steps"] if s["name"].startswith("Verified history ")]
            if step["name"] != expected or step["conclusion"] != "success":
                raise ValueError("wrong delivery receipt")


def _identity(
    root: Path,
    stage: Path,
    review: Record,
    row: Row,
    release: Record,
    proofs: Record,
) -> Record:
    """Reconstruct the expected record from pinned sources and the two saved downloads."""
    target = stage.parent.parent
    tag = row.target_tag
    control = snapshot._git(CONTROL_ROOT, "rev-parse", "HEAD")
    source = snapshot._read(root / "source" / row.source_tag / "release.json")
    publication = snapshot._read(target / "publication.json")
    digest = publication["manifest_sha256"]
    manifest = preparation._read_manifest(target, digest)
    run = manifest["prepare_run_id"]
    origin: Record = {}
    files = snapshot._files(target / "dist", tag[1:])
    if release != snapshot._release(release) or release["tag_name"] != tag:
        raise ValueError("wrong release")
    if publication != dict(
        release_id=release["id"],
        name=release["name"],
        tag=tag,
        published_at=release["published_at"],
        control_sha=control,
        approval="approved",
        body_sha256=hashlib.sha256(release["body"].encode()).hexdigest(),
        publish_run_id=publication["publish_run_id"],
        manifest_sha256=digest,
    ):
        raise ValueError("publication does not match the reviewed release")
    positive_id(publication["publish_run_id"])
    original = source["release"]
    if row.mode == "retain":
        snapshot.retained_pair(
            target / "dist", row, original=source, release=release, provenance=proofs
        )
        if snapshot._files(root / "source" / tag / "dist", tag[1:]) != files:
            raise ValueError("changed original bytes")
        origin = preparation._origin(release, proofs, manifest["build_run_id"])
    elif (
        release["id"] == original["id"]
        or release["name"] != tag
        or not release["body"].strip()
        or datetime.fromisoformat(release["published_at"])
        <= datetime.fromisoformat(original["published_at"])
    ):
        raise ValueError("invalid reissue")
    expected = preparation_manifest(
        row, run, control, files, origin, str(manifest["artifact_id"]), manifest["artifact_sha256"]
    )
    if fingerprint(expected) != digest or proofs != snapshot._read(target / "provenance.json"):
        raise ValueError("unrecognized preparation")
    if proofs.keys() != {file["sha256"] for file in files}:
        raise ValueError("unexpected proof inventory")
    for side in ("github", "pypi"):
        if snapshot._files(stage / side, tag[1:]) != files:
            raise ValueError("unexpected downloaded pair")
        builder = preparation._verify_signatures(stage / side, files, proofs, row, control, run)
        if builder != expected["proof_run_id"]:
            raise ValueError("changed signing run")
    for file in files:
        name = file["filename"]
        (asset,) = [a for a in release["assets"] if a["name"] == name]
        if (
            type(asset["id"]) is not int
            or asset["id"] <= 0
            or type(asset["size"]) is not int
            or asset["size"] != file["size"]
            or asset["digest"] != "sha256:" + file["sha256"]
            or len(release["assets"]) != 2
            or len({a["id"] for a in release["assets"]}) != 2
        ):
            raise ValueError("wrong release assets")
        if (stage / "github" / name).samefile(stage / "pypi" / name):
            raise ValueError("shared download")
    return dict(
        phase="target",
        version=tag[1:],
        row=asdict(row),
        control_sha=control,
        history_sha256=fingerprint(review),
        manifest=expected,
        publication=publication,
        source_published_at=original["published_at"],
        release=release,
        provenance_sha256=fingerprint(proofs),
        github=files,
        pypi=files,
    )


def _measure(stage: Path, remote: Remote, row: Row, rows: tuple[Row, ...], report: Record) -> None:
    tag = row.target_tag
    if remote.refs()[tag] != (row.target_oid, row.target_commit):
        raise ValueError("changed target")
    release = preparation._release(row)
    allowed = {r.target_tag for r in rows} | {r.source_tag for r in rows}
    if snapshot._catalog(remote, allowed)[tag] != release:
        raise ValueError("conflicting release catalog")
    _downloads(stage, remote, tag, release, report)


def _downloads(stage: Path, remote: Remote, tag: str, release: Record, report: Record) -> None:
    assets = github(f"releases/{release['id']}/assets?per_page=100", paginated=True)
    if snapshot._release({**release, "assets": assets}) != release:
        raise ValueError("conflicting release catalog")
    verifier._github_assets(assets, verifier._filenames(tag[1:]))
    report["release"] = release
    report["check"] = "github"
    report["github"] = snapshot._download(remote, stage / "github", tag[1:], release["assets"])
    report["check"] = "index"
    entries = _index(tag[1:])
    report["check"] = "pypi"
    report["pypi"] = snapshot._download(remote, stage / "pypi", tag[1:], entries)
    if report["github"] != report["pypi"]:
        raise ValueError("mismatched distributions")


NAME = verifier.NAME
_MCP = f"{NAME}-mcp"
_METADATA = """
import json
from importlib.metadata import distribution
from importlib.util import find_spec

dist = distribution("agent-search-gateway")
direct = json.loads(dist.read_text("direct_url.json") or "{}")
print(json.dumps(dict(
    name=dist.metadata["Name"], version=dist.version, direct=direct.get("url"),
    scripts={p.name:p.value for p in dist.entry_points if p.group=="console_scripts"},
    mcp=find_spec("mcp") is not None,
)))
"""
_DISCOVER = """
import asyncio, json, os, sys
from pathlib import Path
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters

async def discover():
    params = StdioServerParameters(command=sys.argv[1], cwd=Path.cwd(), env=dict(os.environ))
    # Client enters by sending initialize and notifications/initialized.
    async with asyncio.timeout(25), Client(params, cache=None) as client:
        if not client.protocol_version:
            raise RuntimeError("no negotiated MCP version")
        print(json.dumps(sorted(tool.name for tool in (await client.list_tools()).tools)))
asyncio.run(discover())
"""


@dataclass(frozen=True)
class Capabilities:
    scripts: dict[str, str]
    version_flag: bool
    tools: list[str]
    template: bytes
    downloader: str

    def absent(self) -> dict[str, str]:
        missing = {}
        if "asg" not in self.scripts:
            missing["asg"] = "no asg in project.scripts or wheel entry points"
        if not self.version_flag:
            missing["version"] = "no --version in historical parser or README"
        if not self.tools:
            missing["mcp"] = "no project.optional-dependencies.mcp or MCP entry point"
        if not self.downloader:
            missing["download"] = "README documents manual template installation"
        return missing


class _EntryPoints(configparser.ConfigParser):
    def optionxform(self, optionstr: str) -> str:
        return optionstr


def _manual_template(readme: str) -> bool:
    """Recognize the ordered legacy instructions without backtracking over the README."""
    for line in readme.split("\n"):
        tail = line.partition("Create ")[2]
        tail = tail.partition("config.toml")[2]
        tail = tail.partition("from ")[2]
        if "config.example.toml" in tail:
            return True
    return False


def _capabilities(root: Path, row: Row, wheel: Path, profile: Record) -> Capabilities:
    """Use only the registered historical commit and the measured wheel."""
    repo = (
        CONTROL_ROOT
        if row.target_tag == RELEASE_TAG
        else root / "history" / row.target_tag / "checkout"
    )

    def blob(path: str) -> str:
        return history._blob(repo, row.target_commit, path)

    project = tomllib.loads(blob("pyproject.toml"))["project"]
    scripts = project["scripts"]
    mcp = "mcp" in project.get("optional-dependencies", {})
    entry = _EntryPoints(interpolation=None)
    stem = f"agent_search_gateway-{row.target_tag[1:]}"
    try:
        with zipfile.ZipFile(wheel) as archive:
            entry.read_string(archive.read(f"{stem}.dist-info/entry_points.txt").decode())
    except (zipfile.BadZipFile, configparser.Error) as exc:
        raise ValueError("invalid wheel scripts") from exc
    readme = blob("README.md")
    version_flag = "version" in profile["steps"]
    if (
        project["name"] != NAME
        or project["version"] != row.target_tag[1:]
        or scripts != profile["scripts"]
        or dict(entry["console_scripts"]) != scripts
        or NAME not in scripts
        or not scripts.keys() <= {NAME, "asg", _MCP}
        or (_MCP in scripts) != mcp
        or ("--version" in readme) != version_flag
        or "config.example.toml" not in readme
    ):
        raise ValueError("historical package and capabilities disagree")
    tools = []
    if mcp:
        smoke = blob("tests/mcp/wheel_smoke.py")
        (literal,) = re.findall(r"sorted\(tool.name for tool in tools\) == (\[[^\]]+\])", smoke)
        tools = ast.literal_eval(literal)
        if not isinstance(tools, list) or not tools or tools != sorted(set(tools)):
            raise ValueError("unknown historical MCP contract")
    examples = re.findall(r"^python3 - <<'PY'\n(.*?)\nPY$", readme, flags=re.M | re.S)
    if len(examples) > 1 or (not examples and not _manual_template(readme)):
        raise ValueError("unknown historical template instructions")
    return Capabilities(
        scripts,
        version_flag,
        tools,
        blob("config.example.toml").encode(),
        examples[0] if examples else "",
    )


def _plan(stage: Path, manifest: Record, caps: Capabilities) -> dict[str, Record]:
    paths = {f["kind"]: stage / "github" / f["filename"] for f in manifest["dist"]}
    plans = {}
    version = manifest["version"]
    for source in ("wheel", "sdist", "pypi"):
        for extra in ["base", "mcp"] if caps.tools else ["base"]:
            mcp = extra == "mcp"
            spec = NAME + ("[mcp]" if mcp else "")
            file = paths.get(source)
            requirement = f"{spec}=={version}"
            if file:
                requirement = f"{spec} @ {file.as_uri()}" if mcp else str(file)
            plans[f"{source}-{extra}"] = dict(
                requirement=requirement,
                version=version,
                scripts=caps.scripts,
                direct=file.as_uri() if file else None,
                mcp=mcp,
                name=NAME,
            )
    return plans


def _environment(home: Path) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key.lower() in {"https_proxy", "http_proxy", "all_proxy", "no_proxy", "ssl_cert_file"}
    }
    env.update(
        HOME=str(home),
        PATH=f"{home / 'bin'}{os.pathsep}{os.defpath}",
        UV_TOOL_DIR=str(home / "tools"),
        UV_TOOL_BIN_DIR=str(home / "bin"),
        UV_CACHE_DIR=str(home / "uv-cache"),
        UV_PYTHON=sys.executable,
        UV_NO_CONFIG="1",
        UV_DEFAULT_INDEX="https://pypi.org/simple",
        XDG_CACHE_HOME=str(home / "cache"),
        XDG_CONFIG_HOME=str(home / ".config"),
        XDG_RUNTIME_DIR=str(home / "run"),
        XDG_DATA_HOME=str(home / "data"),
    )
    for name in ("run", "work"):
        (home / name).mkdir(mode=0o700)
    return env


def _install(home: Path, plan: Record, caps: Capabilities, result: Record) -> None:
    env = _environment(home)
    exposed = home / "bin"
    scripts = home / "tools" / NAME / "bin"
    python = scripts / "python"
    result.update(
        home=home.name,
        python=platform.python_version(),
        platform=platform.system(),
        status="failed",
        check="dependency",
    )

    def execute(*args: str | Path) -> str:
        cmd = [str(arg) for arg in args]
        proc = subprocess.run(
            cmd,
            env=env,
            cwd=home / "work",
            text=True,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=180,
        )
        if proc.returncode:
            if re.search("timed out|failed to (fetch|download)|connection", proc.stderr, re.I):
                result["check"] = "network"
            elif "not found in the package registry" in proc.stderr or "no version" in proc.stderr:
                result["check"] = "index"
            raise ValueError("installation check failed")
        return proc.stdout

    uv = shutil.which("uv")
    if not uv:
        raise ValueError("missing uv")
    config = home / ".config/agent-search-gateway-cli/config.toml"
    if previous := result.get("previous_wheel"):
        wheel = Path(previous)
        source = f"{NAME}[mcp] @ {wheel.as_uri()}" if plan["mcp"] else previous
        execute(uv, "tool", "install", source)
        old = json.loads(execute(python, "-I", "-c", _METADATA))
        if (
            old["name"] != NAME
            or old["version"] != "12.0.0"
            or old["direct"] != wheel.as_uri()
            or old["mcp"] != plan["mcp"]
        ):
            raise ValueError("unexpected original installation")
        marker = home / ".cache/agent-search-gateway-cli/results/switch-marker"
        marker.parent.mkdir(parents=True)
        marker.write_bytes(b"original result")
        config.parent.mkdir(parents=True)
        config.write_bytes(caps.template + b"\n# original config\n")
        execute(uv, "tool", "install", "--force", plan["requirement"])
        if (
            config.is_symlink()
            or config.read_bytes() != caps.template + b"\n# original config\n"
            or marker.is_symlink()
            or marker.read_bytes() != b"original result"
        ):
            raise ValueError("lost configuration or results")
        result["switched_from"] = old["version"]
        config.unlink()  # Private test marker only. Now check a fresh tagged template.
    else:
        execute(uv, "tool", "install", plan["requirement"])
    result["check"] = "metadata"
    observed = json.loads(execute(python, "-I", "-c", _METADATA))
    if observed != {k: v for k, v in plan.items() if k != "requirement"}:
        raise ValueError("wrong installed distribution")
    result["check"] = "entry"
    for name in caps.scripts:
        command = exposed / name
        if (
            shutil.which(name, path=env["PATH"]) != str(command)
            or command.resolve() != scripts / name
        ):
            raise ValueError("unexpected executable")
        help_text = execute(command, "--help")
        if "usage:" not in help_text or NAME not in help_text:
            raise ValueError("missing help")
        if name != _MCP:
            if "start" not in help_text or ("--version" in help_text) != caps.version_flag:
                raise ValueError("wrong CLI capabilities")
            if (
                caps.version_flag
                and execute(command, "--version").strip() != f"{NAME} {plan['version']}"
            ):
                raise ValueError("unexpected CLI version")
    result["check"] = "template"
    if caps.downloader:
        execute(python, "-I", "-c", caps.downloader)
    else:
        config.parent.mkdir(parents=True, exist_ok=True)
        with config.open("xb") as output:
            output.write(caps.template)
    if config.is_symlink() or config.read_bytes() != caps.template:
        raise ValueError("wrong template")
    edited = caps.template + b"\n# local acceptance marker\n"
    config.write_bytes(edited)
    if caps.downloader:
        execute(python, "-I", "-c", caps.downloader)
    else:
        execute(exposed / NAME, "--help")
    if config.is_symlink() or config.read_bytes() != edited:
        raise ValueError("local edits lost")
    tools = []
    if plan["mcp"]:
        result["check"] = "tools/list"
        tools = json.loads(execute(python, "-I", "-c", _DISCOVER, exposed / _MCP))
        if tools != caps.tools:
            raise ValueError("wrong MCP tools")
    result.update(
        status="passed",
        check="complete",
        tools=tools,
        metadata=observed,
        checked=_checks(caps, plan),
        template_sha256=hashlib.sha256(caps.template).hexdigest(),
        preserved=True,
    )


def _installations(stage: Path, caps: Capabilities, report: Record) -> dict[str, Record]:
    plans = _plan(stage, report["manifest"], caps)
    phase = report.get("phase")
    if phase not in ("final", "release"):
        return plans
    if not caps.version_flag or not caps.tools or not caps.downloader or "asg" not in caps.scripts:
        raise ValueError("incomplete current CLI contract")
    closing = {} if phase == "final" else plans.copy()
    for extra in ("base", "mcp"):
        exact = plans[f"pypi-{extra}"]
        closing[f"default-{extra}"] = dict(exact, requirement=exact["requirement"].split("==")[0])
        if phase == "final":
            closing[f"switch-{extra}"] = exact
    return closing


def _matrix(stage: Path, caps: Capabilities, report: Record) -> None:
    plan = _installations(stage, caps, report)
    results = {
        key: dict(
            status="not-run",
            requirement=p["requirement"],
            publication_sha256=fingerprint(report["publication"]),
        )
        for key, p in plan.items()
    }
    report.update(required=list(plan), installs=results, not_applicable=caps.absent(), skipped=[])
    for key, item in plan.items():
        if key.startswith("switch-"):
            results[key]["previous_wheel"] = report["previous_wheel"]
        with tempfile.TemporaryDirectory(prefix="asg-accept-") as temp:
            _install(Path(temp).resolve(strict=True), item, caps, results[key])


def _checks(caps: Capabilities, plan: Record) -> list[str]:
    names = ["entry", "metadata", "help", "template", "preserved"]
    if caps.version_flag:
        names.append("version")
    if "asg" in caps.scripts:
        names.append("asg")
    if caps.downloader:
        names.append("download")
    if plan["mcp"]:
        names.extend(["initialize", "notifications/initialized", "tools/list"])
    return names


def _validate_matrix(stage: Path, caps: Capabilities, report: Record) -> None:
    plan = _installations(stage, caps, report)
    results = report["installs"]
    if (
        report["required"] != list(plan)
        or results.keys() != plan.keys()
        or report["not_applicable"] != caps.absent()
        or report["skipped"] != []
    ):
        raise ValueError("incomplete installation matrix")
    homes = set()
    for key, item in plan.items():
        result = results[key]
        expected = {k: v for k, v in item.items() if k != "requirement"}
        if (
            result["status"] != "passed"
            or (key.startswith("switch-") and result.get("switched_from") != "12.0.0")
            or result["check"] != "complete"
            or result["publication_sha256"] != fingerprint(report["publication"])
            or result["checked"] != _checks(caps, item)
            or result["requirement"] != item["requirement"]
            or result["metadata"] != expected
            or result["tools"] != (caps.tools if item["mcp"] else [])
            or result["template_sha256"] != hashlib.sha256(caps.template).hexdigest()
            or result["preserved"] is not True
            or not re.fullmatch(r"asg-accept-[\w-]+", result["home"])
            or not result["platform"]
            or not result["python"]
            or result["home"] in homes
        ):
            raise ValueError("unverified installation")
        homes.add(result["home"])


def verify(root: Path, rows: tuple[Row, ...], row: Row) -> Record:
    """Replay the latest complete formal result without consulting old remote refs."""
    if reviewed_target(rows, row.target_tag) != row:
        raise ValueError("unrecognized target")
    directory = _directory(root, row)
    attempts = {p.name for p in directory.iterdir()}
    if not attempts or attempts != {str(i + 1) for i in range(len(attempts))}:
        raise ValueError("incomplete acceptance history")
    stage = directory / str(len(attempts))
    report = snapshot._read(stage / "evidence.json")
    if (
        report["status"] != "passed"
        or report["check"] != "complete"
        or datetime.fromisoformat(report["at"]).tzinfo is None
    ):
        raise ValueError("target not accepted")
    review = history.history_check(root, rows, row.target_tag)
    proofs = snapshot._read(directory.parent / "provenance.json")
    identity = _identity(root, stage, review, row, report["release"], proofs)
    if any(report[key] != value for key, value in identity.items()):
        raise ValueError("mismatched evidence")
    wheel = stage / "github" / identity["github"][0]["filename"]
    caps = _capabilities(root, row, wheel, review["profile"])
    _validate_matrix(stage, caps, report)
    return report


def _dispatch(row: Row, report: Record) -> None:
    publication, manifest = report["publication"], report["manifest"]
    run, control = manifest["prepare_run_id"], manifest["control_sha"]
    if preparation._receipt(row, run, control)[1] != publication["manifest_sha256"]:
        raise ValueError("changed preparation receipt")
    _publication(row, control, publication, run)


def recheck(row: Row, report: Record, remote: Remote) -> None:
    """Measure fresh bytes and run receipts against a fully replayed acceptance."""
    release = preparation._release(row)
    if release != report["release"]:
        raise ValueError("changed target release")
    current: Record = {}
    with tempfile.TemporaryDirectory() as temp:
        _downloads(Path(temp).resolve(strict=True), remote, row.target_tag, release, current)
    if (
        current["github"] != report["github"]
        or current["pypi"] != report["pypi"]
        or fingerprint(preparation._proofs(current["github"], remote))
        != report["provenance_sha256"]
    ):
        raise ValueError("changed downloads or proofs")
    _dispatch(row, report)


def accepted(root: Path, rows: tuple[Row, ...], row: Row) -> bool:
    """Predicate for snapshot(accepted=...) when resuming after partial cleanup."""
    try:
        verify(root, rows, row)
    except (
        AttributeError,
        LookupError,
        OSError,
        TypeError,
        ValueError,
        subprocess.SubprocessError,
    ):
        return False
    return True


def accept(root: Path, rows: tuple[Row, ...], tag: str, *, remote: Remote) -> Record:
    row = reviewed_target(rows, tag)
    directory = _directory(root, row)
    with Ledger(root)._writer():
        directory.mkdir(mode=0o700, exist_ok=True)
        stage = directory / str(len(list(directory.iterdir())) + 1)
        stage.mkdir(mode=0o700)
        report: Record = {
            "phase": "target",
            "row": asdict(row),
            "check": "identity",
            "status": "failed",
        }
        try:
            _measure(stage, remote, row, rows, report)
            report["check"] = "provenance"
            proofs = preparation._proofs(report["github"], remote)
            review = history.history_check(root, rows, tag)
            report.update(_identity(root, stage, review, row, report["release"], proofs))
            report["check"] = "publication"
            _dispatch(row, report)
            report["check"] = "installs"
            caps = _capabilities(
                root, row, stage / "github" / report["github"][0]["filename"], review["profile"]
            )
            _matrix(stage, caps, report)
            _validate_matrix(stage, caps, report)
            report.update(check="complete", status="passed")
            return report
        finally:
            report["at"] = datetime.now(UTC).isoformat()
            snapshot._save(stage / "evidence.json", report)


RELEASE_TAG = "v0.29.0"


def candidate(control: str) -> Record:
    """Read the merged commit, independently of both installed and checked-out versions."""

    def blob(name: str) -> str:
        return history._blob(CONTROL_ROOT, control, name)

    version = RELEASE_TAG[1:]
    project = tomllib.loads(blob("pyproject.toml"))["project"]
    locked = [p["version"] for p in tomllib.loads(blob("uv.lock"))["package"] if p["name"] == NAME]
    template = blob("config.example.toml")
    readme = blob("README.md")
    if (
        project["name"] != NAME
        or project["version"] != version
        or blob(history.MODULE).splitlines().count(f'__version__ = "{version}"') != 1
        or locked != [version]
        or f"{NAME}_{version}" not in template
        or RELEASE_TAG not in readme
    ):
        raise ValueError("wrong main candidate")
    return dict(
        version=version,
        commit=control,
        template_sha256=hashlib.sha256(template.encode()).hexdigest(),
        readme_sha256=hashlib.sha256(readme.encode()).hexdigest(),
    )


def historical_default(
    root: Path, rows: tuple[Row, ...], target: Record, original: Record
) -> Record:
    row = Row(**target["row"])
    repo = root / "history" / row.target_tag / "checkout"
    directory = _directory(root, row)
    stage = directory / str(len(list(directory.iterdir())))
    wheel = next(f["filename"] for f in target["github"] if f["kind"] == "wheel")
    profile = history.history_check(root, rows, row.target_tag)["profile"]
    caps = _capabilities(root, row, stage / "github" / wheel, profile)
    old = next(f["filename"] for f in original["pypi"] if f["filename"].endswith(".whl"))
    template = history._blob(repo, row.target_commit, "config.example.toml").encode()
    readme = history._blob(repo, row.target_commit, "README.md").encode()
    if caps.template != template or row.target_tag != "v0.28.0" or row.source_tag != "v12.0.0":
        raise ValueError("wrong historical installer")
    report = dict(
        phase="final",
        default="0.28.0",
        manifest=target["manifest"],
        publication=target["publication"],
        previous_wheel=str(root / "source" / row.source_tag / "pypi" / old),
        template_sha256=hashlib.sha256(template).hexdigest(),
        readme_sha256=hashlib.sha256(readme).hexdigest(),
    )
    _matrix(stage, caps, report)
    _validate_matrix(stage, caps, report)
    return report


def _release_run(review: Record) -> Row:
    tag, control, oid = RELEASE_TAG, review["control_sha"], review["tag_oid"]
    number = review["publish_run_id"]
    run = github(f"actions/runs/{positive_id(number)}")
    if (
        not isinstance(run, dict)
        or run["id"] != int(number)
        or run["path"] != preparation.WORKFLOW
        or run["head_sha"] != control
        or (run["event"], run["head_branch"]) not in (("push", tag), ("workflow_dispatch", "main"))
        or run["repository"]["full_name"] != REPOSITORY
        or run["head_repository"]["full_name"] != REPOSITORY
        or (run["status"], run["conclusion"], run["run_attempt"]) != ("completed", "success", 1)
        or run["display_title"] != f"Release {tag}"
    ):
        raise ValueError("wrong release run")
    jobs = preparation._list(number, "jobs")
    for name in (
        "Verify and build distributions",
        "Attest build provenance",
        "Publish GitHub Release",
        "Publish to PyPI",
    ):
        (job,) = [j for j in jobs if j["name"] == name]
        if (job["status"], job["conclusion"], job["run_id"], job["run_attempt"]) != (
            "completed",
            "success",
            int(number),
            1,
        ):
            raise ValueError("incomplete delivery")
    # Use the signature verifier's tag-ref path for a push, main for an approved repair.
    # This identity is never added to the historical manifest.
    return Row(
        tag,
        oid,
        control,
        tag,
        oid,
        control,
        "retain" if run["event"] == "push" else "rebuild",
        False,
    )


def released(root: Path, remote: Remote, review: Record, release: Record, final: Record) -> Record:
    """Verify handbook G independently of the 31 historical targets."""
    tag, control = RELEASE_TAG, final["control_sha"]
    checks = (
        "migration",
        "omitted_enabled",
        "doctor",
        "daemon",
        "cli",
        "mcp_stdio",
        "mcp_http",
        "rollback",
    )
    if (
        review["phase"] != "release"
        or review["control_sha"] != control
        or review["tag"] != tag
        or not re.fullmatch("[0-9a-f]{40}", review["tag_oid"])
        or review["final_sha256"] != snapshot._hash(root / "final.json")
        or review["release_id"] != release["id"]
        or release["name"] != tag
        or not release["body"].strip()
        or review["body_sha256"] != hashlib.sha256(release["body"].encode()).hexdigest()
        or datetime.fromisoformat(release["published_at"]) <= datetime.fromisoformat(final["at"])
        or review["checks"] != dict.fromkeys(checks, "passed")
        or review["publisher"] != [REPOSITORY, "release.yml", "pypi"]
    ):
        raise ValueError("incomplete release review")
    row = _release_run(review)
    run = review["publish_run_id"]
    if preparation._release(row) != release:
        raise ValueError("changed release")
    report: Record = dict(phase="release", default=tag[1:], publication=review)
    # Keep downloads and signatures for independent inspection after the run.
    stage = Path(tempfile.mkdtemp(prefix="release-", dir=root))
    _downloads(stage, remote, tag, release, report)
    files = report["github"]
    if {f["filename"]: f["sha256"] for f in files} != review["dist"]:
        raise ValueError("distributions differ from the reviewed build")
    proofs = preparation._proofs(files, remote)
    snapshot._save(stage / "provenance.json", proofs)
    for side in ("github", "pypi"):
        builder = preparation._verify_signatures(stage / side, files, proofs, row, control, run)
        if builder != run:
            raise ValueError("wrong signing run")
    wheel = next(f["filename"] for f in files if f["kind"] == "wheel")
    caps = _capabilities(root, row, stage / "github" / wheel, history.profile(CONTROL_ROOT, row))
    if hashlib.sha256(caps.template).hexdigest() != final["main"]["template_sha256"]:
        raise ValueError("wrong release template")
    report.update(
        manifest=dict(version=tag[1:], dist=files),
        provenance_sha256=fingerprint(proofs),
        evidence=stage.name,
        check="complete",
    )
    _matrix(stage, caps, report)
    _validate_matrix(stage, caps, report)
    return report
