"""Review historical trees and test records without executing historical code.

Under D/drill put the independent source/target repository in repo and, per target tag,
a clean checkout plus record.json. Register target_oid, target_commit, source and target.
Each run records commit, environment (python, uv, platform) and steps keyed by profile().
Each step records its command and status. Test steps give passed, failed and skipped counts
and a reason for any skips. Keep failed attempts separately when retrying.

For formal checks put the restored repository path (repository), control_commit, review_sha256
and bundle_sha256 in M/history.json. Each M/history/<target_tag>/checkout must match that tag.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import tempfile
import tomllib
from dataclasses import asdict
from pathlib import Path

from scripts.verify_pypi_distributions import NAME

from . import snapshot
from .ledger import fingerprint
from .manifest import Row, bind_targets
from .snapshot import Record, check_parent, git_bytes


class HistoryError(ValueError):
    """A safe diagnostic referring only to known migration fields."""


MODULE = "src/agent_search_gateway/__init__.py"
METADATA = "tests/unit/test_package_metadata.py"
RELEASE = ".github/workflows/release.yml"
CI = ".github/workflows/ci.yml"


def _blob(repo: Path, commit: str, path: str) -> str:
    return git_bytes(repo, "cat-file", "blob", f"{commit}:{path}").decode()


def _lock(source: str, row: Row) -> str:
    own = [item for item in tomllib.loads(source)["package"] if item["name"] == NAME]
    old, new = row.source_tag[1:], row.target_tag[1:]
    header = f'[[package]]\nname = "{NAME}"\nversion = "{old}"\n'
    if (
        len(own) != 1
        or own[0]["version"] != old
        or own[0]["source"] != {"editable": "."}
        or source.count(header) != 1
    ):
        raise ValueError("unexpected project entry in uv.lock")
    return source.replace(header, header.replace(old, new))


def _tree(repo: Path, commit: str) -> dict[str, str]:
    tree = git_bytes(repo, "ls-tree", "-rz", commit)
    result = {}
    for line in tree.decode().split("\0")[:-1]:
        entry, path = line.split("\t", 1)
        result[path] = entry
    return result


def _project(source: str, row: Row) -> str:
    project = tomllib.loads(source)["project"]
    old = row.source_tag[1:]
    header = f'[project]\nname = "{NAME}"\nversion = "{old}"\n'
    if project["name"] != NAME or project["version"] != old or source.count(header) != 1:
        raise ValueError("unexpected project metadata")
    return source.replace(header, header.replace(old, row.target_tag[1:]))


_REFERENCES = {
    "README.md",
    "RELEASING.md",
    "CHANGELOG.md",
    "docs/public-interface.md",
    "docs/site/index.html",
    "config.example.toml",
    "tests/docs/test_installation_contract.py",
    "tests/docs/test_installation_template.py",
    "tests/docs/test_open_source_contract.py",
    "tests/docs/test_documented_config.py",
    "tests/support/installation_smoke.py",
    "tests/integration/test_installation_smoke.py",
    RELEASE,
}
_GUARD = "    if: ${{ false }}\n"


def _block_publish(source: str) -> str:
    # The reviewed release workflows all have one build and downstream success dependencies.
    jobs = source.partition("jobs:\n")[2]
    parts = re.split(r"^  ([\w-]+):\n", jobs, flags=re.M)
    if parts[1:2] != ["build"] or parts[0] or re.search(r"^    if:", jobs, re.M):
        raise ValueError("unreviewed release workflow")
    for job in parts[4::2]:
        if not re.search(r"^    needs: (build|\[build, provenance\])$", job, re.M):
            raise ValueError("publication bypasses build")
    return source.replace("jobs:\n  build:\n", "jobs:\n  build:\n" + _GUARD, 1)


def _references(path: str, text: str, rows: tuple[Row, ...]) -> str:
    if path == RELEASE:
        return _block_publish(text)
    if path.endswith("test_open_source_contract.py"):
        text = text.replace(
            'assert "if:" not in build',
            r'assert build.startswith("    if: ${{ false }}\n") and build.count("if:") == 1',
        )
    for item in rows:
        if item.mode == "retain":
            continue
        old, new = item.source_tag[1:], item.target_tag[1:]
        if path.endswith("support/installation_smoke.py"):
            pin = f'"{old}": "{item.source_commit}"'
            if pin in text:
                if not item.target_commit or item == rows[-1]:
                    raise ValueError("installation target must already be frozen")
                text = text.replace(pin, f'"{new}": "{item.target_commit}"')
        elif path.endswith("test_installation_smoke.py"):
            text = text.replace(f'"{old}"', f'"{new}"')
        elif path.endswith("test_installation_template.py"):
            # Only successful examples and exact legacy fixtures. Leave malformed inputs intact.
            text = text.replace(f'"{old}"', f'"{new}"').replace(f'"v{old}"', f'"v{new}"')
            text = text.replace(f"/v{old}/", f"/v{new}/")
            text = text.replace(f"agent-search-gateway {old}\\n", f"agent-search-gateway {new}\\n")
        elif path == "config.example.toml":
            text = text.replace(f'app = "{NAME}_{old}"', f'app = "{NAME}_{new}"')
        else:
            text = text.replace(f"## [{old}]", f"## [{new}]")
            if path.endswith(("test_documented_config.py", "test_open_source_contract.py")):
                continue
            # Match project links, tagged guidance and distribution stems. In particular
            # keep SemVer specification URLs, API versions, addresses and dependency text.
            text = re.sub(
                r"((?<![/\w])v|/blob/v|agent_search_gateway-|agent-search-gateway_)"
                + re.escape(old)
                + r"(?![\w]|\.\d)",
                rf"\g<1>{new}",
                text,
            )
            text = text.replace("`" + old + "` always selects", "`" + new + "` always selects")
    row = rows[-1]
    note = (
        f"This archive maps the original {row.source_tag} to {row.target_tag}. "
        "Dates and compatibility commitments refer to the original release series."
    )
    if path == "RELEASING.md":
        note += " Publication is disabled in this historical tree."
    if path.endswith(".md") and text.startswith("# "):
        text = text.replace("\n\n", f"\n\n> {note}\n\n", 1)
    if path == "docs/site/index.html":
        text = text.replace("<body>\n", f"<body>\n  <p>{note}</p>\n", 1)
    return text


def expected_edits(repo: Path, row: Row, rows: tuple[Row, ...]) -> dict[str, str]:
    """Return exact replacements from the original commit, without touching a checkout."""
    source = row.source_commit
    old, new = row.source_tag[1:], row.target_tag[1:]
    module = _blob(repo, source, MODULE)
    version = f'__version__ = "{old}"'
    if module.splitlines().count(version) != 1:
        raise ValueError("unexpected module version")
    edits = {
        "pyproject.toml": _project(_blob(repo, source, "pyproject.toml"), row),
        MODULE: module.replace(version, f'__version__ = "{new}"', 1),
        "uv.lock": _lock(_blob(repo, source, "uv.lock"), row),
        METADATA: _blob(repo, source, METADATA).replace(
            f'assert __version__ == "{old}"', f'assert __version__ == "{new}"'
        ),
    }
    if row.mode == "retain":
        return {}
    sequence = rows[: [item.target_tag for item in rows].index(row.target_tag) + 1]
    files = _tree(repo, source)
    for path in files:
        if not path.startswith(".github/workflows/") or path == RELEASE:
            continue
        workflow = _blob(repo, source, path)
        if path == CI and ": write" not in workflow:
            continue
        if (
            path == ".github/workflows/pages.yml"
            and "  push:\n    branches:\n      - main\n  workflow_dispatch:" in workflow
            and "contents: write" not in workflow
        ):
            continue
        raise HistoryError("unreviewed historical workflow")
    for path in sorted(files.keys() & _REFERENCES):
        original = _blob(repo, source, path)
        revised = _references(path, original, sequence)
        if revised != original:
            edits[path] = revised
    return edits


def profile(repo: Path, row: Row) -> Record:
    """Inventory the original tree. Templates use clean $BASE / $MCP venvs and one $WHEEL."""
    commit = row.source_commit
    files = _tree(repo, commit)
    project = tomllib.loads(_blob(repo, commit, "pyproject.toml"))["project"]
    scripts = project.get("scripts", {})
    mcp = "mcp" in project.get("optional-dependencies", {})
    extra = " --extra mcp" if mcp else ""
    run = "uv run --locked" + extra
    steps = {
        "sync": "uv sync --locked --all-groups" + extra,
        "pytest": f"{run} pytest -q -rs",
    }
    absent = {}
    if "scripts/build_docs.py" in files:
        steps["docs"] = f"{run} --group docs python scripts/build_docs.py"
    else:
        absent["docs"] = "no scripts/build_docs.py"
    steps["build"] = "uv build"
    steps["base_env"] = 'uv venv "$BASE"'
    steps["base_install"] = 'uv pip install --python "$BASE/bin/python" "$WHEEL"'
    steps["help"] = '"$BASE/bin/agent-search-gateway" --help'
    steps["start"] = '"$BASE/bin/agent-search-gateway" start --help'
    parsers = {"src/agent_search_gateway/cli.py", "src/agent_search_gateway/cli/parser.py"}
    if any('"--version"' in _blob(repo, commit, p) for p in parsers & files.keys()):
        steps["version"] = '"$BASE/bin/agent-search-gateway" --version'
    else:
        absent["version"] = "no --version in historical CLI"
    if "asg" in scripts:
        steps["alias"] = '"$BASE/bin/asg" --version'
    if mcp:
        if "tests/mcp/wheel_smoke.py" not in files:
            raise ValueError("missing historical wheel smoke test")
        steps["mcp_env"] = 'uv venv "$MCP"'
        steps["mcp_install"] = 'uv pip install --python "$MCP/bin/python" "$WHEEL[mcp]"'
        for mode in ("base", "mcp"):
            home = "$" + mode.upper()
            steps[mode] = (
                f'"{home}/bin/python" tests/mcp/wheel_smoke.py --mode {mode} --bin-dir "{home}/bin"'
            )
    else:
        absent["mcp"] = "no project.optional-dependencies.mcp"
    smoke = "tests/integration/test_installation_smoke.py"
    if smoke in files:
        steps["candidate"] = (
            f"ASG_RUN_INSTALLATION_SMOKE=1 {run} pytest -q -rs {smoke} -k test_candidate"
        )
    else:
        absent["candidate"] = f"no {smoke}"
    ci = _blob(repo, commit, CI) if CI in files else ""
    return {
        "files": sorted(files),
        "workflows": {k: v for k, v in files.items() if k.startswith(".github/workflows/")},
        "ci": re.findall(r"^        run: (.*(?:\n          .*)*)", ci, flags=re.M),
        "python": project["requires-python"],
        "scripts": scripts,
        "steps": steps,
        "not_applicable": absent,
    }


def audit(repo: Path, row: Row, rows: tuple[Row, ...]) -> Record:
    """Compare every mode and blob, including files outside the version edits."""
    check_parent(repo, row)
    before, after = (_tree(repo, commit) for commit in (row.source_commit, row.target_commit))
    edits = expected_edits(repo, row, rows)
    changed = {p for p in before.keys() | after.keys() if before.get(p) != after.get(p)}
    if changed != edits.keys():
        raise ValueError(f"unexpected changed path set: {sorted(changed ^ edits.keys())}")
    differences = {}
    for path, expected in edits.items():
        if (
            before[path].split()[0] != after[path].split()[0]
            or _blob(repo, row.target_commit, path) != expected
        ):
            raise HistoryError(f"unexpected change in {path}")
        original = _blob(repo, row.source_commit, path)
        differences[path] = "".join(
            difflib.unified_diff(
                original.splitlines(True), expected.splitlines(True), path, path, n=1
            )
        )
    return {"profile": profile(repo, row), "differences": differences}


def _passed(step: Record, command: str, *, tests: bool) -> bool:
    if step.get("command") != command or step.get("status") != "passed":
        return False
    if not tests and not (step.keys() & {"passed", "failed", "skipped"}):
        return True
    if not all(type(step.get(key)) is int for key in ("passed", "failed", "skipped")):
        return False
    if step["passed"] < 1 or step["failed"] or step["skipped"] < 0:
        return False
    reason = step.get("reason")
    return not step["skipped"] or (isinstance(reason, str) and bool(reason.strip()))


def review(repo: Path, row: Row, rows: tuple[Row, ...], record: Record) -> Record:
    details = audit(repo, row, rows)
    if (record["target_oid"], record["target_commit"]) != (row.target_oid, row.target_commit):
        raise HistoryError("unbound historical test results")
    commands = details["profile"]["steps"]
    for side, commit in (("source", row.source_commit), ("target", row.target_commit)):
        run = record[side]
        env = run["environment"]
        if run["commit"] != commit or not all(
            isinstance(env.get(k), str) and env[k].strip() for k in ("python", "platform", "uv")
        ):
            raise HistoryError(f"{side}: mismatched commit or missing environment")
        # All reviewed historical pyprojects use the same Python floor.
        python = re.fullmatch(r"(?:Python )?3\.(\d+)(?:\.\d+)?", env["python"])
        if details["profile"]["python"] != ">=3.11" or not python or int(python[1]) < 11:
            raise HistoryError(f"{side}: incompatible historical Python environment")
        steps = run["steps"]
        if steps.keys() != commands.keys():
            raise HistoryError(f"{side}: incomplete historical checks")
        for name, command in commands.items():
            if not _passed(steps[name], command, tests=name in {"pytest", "candidate"}):
                raise HistoryError(f"{side}: unverified historical {name}")
    baseline, target = record["source"], record["target"]
    if baseline["environment"] != target["environment"]:
        raise HistoryError("target environment differs from baseline")
    for name in commands.keys() & {"pytest", "candidate"}:
        for key in ("passed", "skipped"):
            if baseline["steps"][name][key] != target["steps"][name][key]:
                raise HistoryError(f"target {name}: {key} count differs from baseline")
    return {"row": asdict(row), "record": record, **details}


def is_drill(root: Path) -> bool:
    if not root.is_absolute() or root.resolve() != root:
        raise HistoryError("expected absolute private root")
    drill = root / "drill"
    if drill.is_symlink() or (
        drill.exists()
        and ((root / "history.json").exists() or (root / "source-receipt.json").exists())
    ):
        raise HistoryError("mixed or invalid rehearsal directory")
    return drill.is_dir()


def _registered(drill: Path, rows: tuple[Row, ...]) -> tuple[tuple[Row, ...], Record]:
    records = {
        row.target_tag: snapshot._read(drill / row.target_tag / "record.json") for row in rows
    }
    bound = bind_targets(
        rows,
        {tag: (data["target_oid"], data["target_commit"]) for tag, data in records.items()},
    )
    snapshot.isolated_refs(drill / "repo", snapshot._sources(bound) | snapshot.target_refs(bound))
    return bound, records


def _local(drill: Path, rows: tuple[Row, ...], row: Row, record: Record) -> Record:
    snapshot.check_checkout(drill / row.target_tag / "checkout", row)
    return review(drill / "repo", row, rows, record)


def history_check(root: Path, rows: tuple[Row, ...], tag: str) -> Record:
    """Review a rehearsal prefix or recheck a restored target in the formal execution."""
    index = [row.target_tag for row in rows].index(tag)
    drill = root / "drill"
    if is_drill(root):
        bound, records = _registered(drill, rows[: index + 1])
        return _local(drill, bound, bound[-1], records[tag])
    row = rows[index]
    snapshot.check_source_registration(root, row)
    registration = snapshot._read(root / "history.json")
    repo = Path(registration["repository"])
    restored = repo.parent
    control = snapshot._git(Path(__file__).resolve().parents[2], "rev-parse", "HEAD")
    if (
        registration["control_commit"] != control
        or any(control in (r.source_commit, r.target_commit) for r in rows)
        or not repo.is_absolute()
        or repo.name != "repo"
        or restored.parent.name != "drill"
        or not restored.name.startswith("restore-")
        or repo.resolve() != repo
    ):
        raise HistoryError("invalid control or recovery registration")
    report = snapshot._read(restored / "result.json")
    checked = _sealed(restored.parent, rows)
    if (
        registration["review_sha256"] != snapshot._hash(restored.parent / "review.json")
        or registration["bundle_sha256"] != checked["bundle_sha256"]
        or report != _result(checked)
    ):
        raise HistoryError("recovery receipt mismatch")
    snapshot.isolated_refs(repo, snapshot.target_refs(rows))
    snapshot.check_checkout(root / "history" / tag / "checkout", row)
    return _replay(repo, row, rows, checked["rows"][tag])


def _replay(repo: Path, row: Row, rows: tuple[Row, ...], saved: Record) -> Record:
    current = review(repo, row, rows, saved["record"])
    if current != saved:
        raise HistoryError("recorded review differs from restored objects")
    return current


def freeze(root: Path, rows: tuple[Row, ...]) -> None:
    """Seal the complete reviewed mapping and only its explicit target refs, once."""
    if not is_drill(root):
        raise HistoryError("freeze requires a rehearsal")
    drill = root / "drill"
    outputs = ("targets.bundle", "targets.bundle.sha256", "targets.json", "review.json")
    if any((drill / f).exists() or (drill / f).is_symlink() for f in outputs):
        raise HistoryError("rehearsal already sealed or incomplete")
    bound, records = _registered(drill, rows)
    checks = {row.target_tag: _local(drill, bound, row, records[row.target_tag]) for row in bound}
    with tempfile.TemporaryDirectory(dir=drill) as directory:
        stage = Path(directory)
        bundle = stage / "targets.bundle"
        snapshot.create_bundle(drill / "repo", bundle, snapshot.target_refs(bound))
        snapshot.restore_targets(stage / "independent", bundle, bound)
        digest = snapshot._hash(bundle)
        (stage / "targets.bundle.sha256").write_text(f"{digest}  targets.bundle\n")
        snapshot._save(stage / "targets.json", [asdict(row) for row in bound])
        snapshot._save(
            stage / "review.json",
            {"phase": "drill", "bundle_sha256": digest, "rows": checks, "restored": True},
        )
        for name in outputs:
            os.link(stage / name, drill / name)


def _sealed(drill: Path, rows: tuple[Row, ...]) -> Record:
    bundle = drill / "targets.bundle"
    checksum = drill / "targets.bundle.sha256"
    draft = drill / "targets.json"
    if any(path.is_symlink() or not path.is_file() for path in (bundle, checksum, draft)):
        raise HistoryError("missing rehearsal files")
    report = snapshot._read(drill / "review.json")
    digest = snapshot._hash(bundle)
    if (
        checksum.read_text() != f"{digest}  targets.bundle\n"
        or report["bundle_sha256"] != digest
        or report["phase"] != "drill"
        or report["restored"] is not True
        or report["rows"].keys() != snapshot.target_refs(rows).keys()
        or json.loads(draft.read_text()) != [asdict(row) for row in rows]
    ):
        raise HistoryError("rehearsal differs from frozen manifest or checksum")
    return report


def _result(report: Record) -> Record:
    return {
        "phase": "drill",
        "bundle_sha256": report["bundle_sha256"],
        "rows": len(report["rows"]),
        "review": fingerprint(report),
    }


def restore_drill(root: Path, rows: tuple[Row, ...]) -> Path:
    """Recheck all identities, parents, differences and test records in a new bare repo."""
    if not is_drill(root):
        raise HistoryError("missing rehearsal")
    drill = root / "drill"
    report = _sealed(drill, rows)
    restored = Path(tempfile.mkdtemp(prefix="restore-", dir=drill))
    repo = restored / "repo"
    snapshot.restore_targets(repo, drill / "targets.bundle", rows)
    for row in rows:
        _replay(repo, row, rows, report["rows"][row.target_tag])
    snapshot._save(restored / "result.json", _result(report))
    return repo
