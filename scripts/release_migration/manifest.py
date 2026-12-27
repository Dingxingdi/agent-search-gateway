"""Validate the reviewed 0.x migration rows and route release events against local Git refs."""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Literal

from scripts.verify_pypi_distributions import _digest, package_version
from scripts.verify_release_version import expected_package_version

TARGETS = Path(__file__).with_name("targets.json")
_TABLE = TARGETS.parents[2] / "docs/designs/architectures/20261227-release-history-migration.md"
# The independent deletion allowlist in the migration error-handling guide, section 4.
OLD_PYPI = frozenset(
    {"7.2.0", "8.0.0", "9.0.0", "10.0.0", "10.1.0", "11.0.0", "11.1.0", "11.2.0", "12.0.0"}
)
_MAPPING = re.compile(
    r"\| `(v[0-9.]+)` \| `(v[0-9.]+)` \| `([0-9a-f]{40})` \| (保留并补发|重建) \| (是|—) \|"
)


@dataclass(frozen=True)
class Row:
    source_tag: str
    source_oid: str
    source_commit: str
    target_tag: str
    target_oid: str
    target_commit: str
    mode: Literal["retain", "rebuild"]
    old_pypi: bool


def _version(tag: str) -> tuple[int, ...]:
    version, prerelease = expected_package_version(tag)
    if prerelease or package_version(tag) != version:
        raise ValueError(f"expected a stable version for {tag}")
    return tuple(map(int, version.split(".")))


def _check_id(seen: dict[str, str], source: str, value: str) -> None:
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{40}", value) or value == "0" * 40:
        raise ValueError(f"{source}: expected a full nonzero Git object ID")
    if value in seen:
        raise ValueError(f"{source}: object ID reused from {seen[value]}")
    seen[value] = source


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError("duplicate migration field")
    return record


def _review_row(index: int, line: str, record: object) -> Row:
    match = _MAPPING.fullmatch(line)
    if not match:
        raise ValueError(f"invalid architecture mapping at row {index}")
    source, target, commit, action, cleanup = match.groups()
    retain = index <= 6
    if (source == target) != retain or (action == "保留并补发") != retain:
        raise ValueError(f"{source}: only the first six rows may retain original tags")

    if not isinstance(record, dict):
        raise ValueError(f"{source}: expected a migration row")
    try:
        row = Row(**record)
    except TypeError as exc:
        raise ValueError(f"{source}: invalid migration fields") from exc
    if (
        row.source_tag != source
        or row.target_tag != target
        or row.source_commit != commit
        or row.mode != ("retain" if retain else "rebuild")
        or row.old_pypi is not (cleanup == "是")
    ):
        raise ValueError(f"row {index} {source}: mapping mismatch for {row.target_tag}")
    return row


def _check_objects(rows: tuple[Row, ...], *, frozen: bool) -> None:
    seen: dict[str, str] = {}
    for row in rows:
        _check_id(seen, row.source_tag, row.source_oid)
        _check_id(seen, row.source_tag, row.source_commit)
        target = row.target_oid, row.target_commit
        if row.mode == "retain":
            if target != (row.source_oid, row.source_commit):
                raise ValueError(f"{row.source_tag}: retained tag or commit changed")
        elif frozen or target != ("", ""):
            _check_id(seen, row.source_tag, row.target_oid)
            _check_id(seen, row.source_tag, row.target_commit)


def load_manifest(path: Path = TARGETS, *, frozen: bool = True) -> tuple[Row, ...]:
    """Require the reviewed mapping. Only local preparation may omit rebuilt ID pairs."""
    section = _TABLE.read_text(encoding="utf-8").partition("### 1.1 ")[2].partition("\n## ")[0]
    reviewed = [line for line in section.splitlines() if line.startswith("|")][2:]
    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_fields)
    if len(reviewed) != 31 or not isinstance(data, list) or len(data) != 31:
        raise ValueError("expected 31 reviewed migration rows")

    rows = tuple(
        _review_row(index, line, record)
        for index, (line, record) in enumerate(zip(reviewed, data, strict=True), 1)
    )
    for tags in ([row.source_tag for row in rows], [row.target_tag for row in rows]):
        versions = [_version(tag) for tag in tags]
        if versions != sorted(set(versions)) or "v0.29.0" in tags:
            raise ValueError("expected unique, increasing historical versions")
    if {row.source_tag[1:] for row in rows if row.old_pypi} != OLD_PYPI:
        raise ValueError("unapproved PyPI cleanup list")
    _check_objects(rows, frozen=frozen)
    return rows


def bind_targets(rows: tuple[Row, ...], identities: dict[str, tuple[str, str]]) -> tuple[Row, ...]:
    """Fill only empty draft pairs. A previously recorded object is immutable."""
    if identities.keys() != {row.target_tag for row in rows}:
        raise ValueError("incomplete target registration")
    bound = []
    for row in rows:
        oid, commit = identities[row.target_tag]
        if row.target_oid and (oid, commit) != (row.target_oid, row.target_commit):
            raise ValueError(f"{row.target_tag}: changed target identity")
        bound.append(replace(row, target_oid=oid, target_commit=commit))
    result = tuple(bound)
    _check_objects(result, frozen=True)
    return result


def reviewed_target(rows: tuple[Row, ...], tag: str) -> Row:
    (row,) = [row for row in rows if row.target_tag == tag]
    if not row.target_oid or not row.target_commit:
        raise ValueError("unsealed migration target")
    return row


def positive_id(value: str) -> int:
    if not re.fullmatch("[1-9][0-9]*", value):
        raise ValueError("invalid GitHub ID")
    return int(value)


def preparation_manifest(
    row: Row,
    run: str,
    control: str,
    files: list[dict[str, Any]],
    origin: dict[str, Any],
    artifact_id: str,
    artifact_digest: str,
) -> dict[str, Any]:
    """The dispatch SHA identifies the workflow, not the historical package source."""
    positive_id(run)
    if not re.fullmatch("[a-f0-9]{40}", control) or control in (
        row.target_commit,
        row.source_commit,
    ):
        raise ValueError("invalid control commit")
    original = row.mode == "retain"
    builder = origin["run_id"] if original else run
    positive_id(builder)
    return {
        "operation": "prepare-history",
        "prepare_run_id": run,
        "row": asdict(row),
        "version": package_version(row.target_tag),
        "control_sha": control,
        "build_commit": row.target_commit,
        "workflow_sha": row.source_commit if original else control,
        "build_run_id": builder,
        "proof_run_id": builder,
        "original": origin if original else None,
        "artifact_id": positive_id(artifact_id),
        "artifact_sha256": _digest(artifact_digest),
        "dist": files,
    }


def _git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True, stderr=subprocess.PIPE).strip()


def _identity(tag: str) -> tuple[str, str]:
    oid = _git("show-ref", "--verify", "--hash", f"refs/tags/{tag}")
    return oid, _git("rev-parse", "--verify", "--end-of-options", f"{oid}^{{commit}}")


def _release_operation(env: Mapping[str, str]) -> str:
    operation = env["OPERATION"]
    run_id, digest = env["PREPARE_RUN_ID"], env["MANIFEST_SHA256"]
    if operation == "publish-history":
        if not re.fullmatch("[1-9][0-9]*", run_id) or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("expected preparation run ID and manifest digest")
    elif run_id or digest:
        raise ValueError("unexpected preparation inputs")
    return operation


def _check_history_dispatch(
    env: Mapping[str, str], control: str, row: Row, identity: tuple[str, str]
) -> None:
    repository = "Dingxingdi/agent-search-gateway"
    workflow = f"{repository}/.github/workflows/release.yml@refs/heads/main"
    if (
        env["GITHUB_REPOSITORY"] != repository
        or env["GITHUB_WORKFLOW_REF"] != workflow
        or env["GITHUB_RUN_ATTEMPT"] != "1"
        or env["ASG_RELEASE_TRANSITION"] != f"history:{control}"
    ):
        raise ValueError("history dispatch is closed")
    if identity != (row.target_oid, row.target_commit):
        raise ValueError("changed migration target")
    if _identity(row.source_tag) != (row.source_oid, row.source_commit):
        raise ValueError("changed migration source")


def release_event(env: Mapping[str, str]) -> dict[str, str]:
    """Run on a fresh main checkout. Return only validated Actions output values."""
    event = env["GITHUB_EVENT_NAME"]
    if env["PUSH_DELETED"] == "true" or (event == "push" and env["PUSH_DELETED"] != "false"):
        raise ValueError("deleted or unknown release reference")
    tag = env["TAG_NAME"]
    expected_package_version(tag)
    ref = f"refs/tags/{tag}"
    operation = _release_operation(env)
    rows = load_manifest()
    target = next((row for row in rows if tag == row.target_tag), None)
    recover = env.get("RECOVER_ARCHIVE", "false")
    if recover != "false" and not (
        recover == "true" and operation == "publish-history" and target and target.mode == "rebuild"
    ):
        raise ValueError("archive recovery requires an approved rebuild")
    oid, commit = _identity(tag)
    control = _git("rev-parse", "--verify", "HEAD^{commit}")
    if event == "push":
        if (
            env["GITHUB_REF"] != ref
            or env["GITHUB_SHA"] not in (oid, commit)
            or env["PUSH_AFTER"] not in (oid, commit)
        ):
            raise ValueError("invalid release push")
    elif (
        event != "workflow_dispatch"
        or env["GITHUB_REF"] != "refs/heads/main"
        or env["GITHUB_REF_PROTECTED"] != "true"
        or env["GITHUB_SHA"] != control
        or env["GITHUB_WORKFLOW_SHA"] != control
    ):
        raise ValueError("expected dispatch from protected main")
    if operation == "normal":
        if tag == "v0.29.0" or target or any(row.source_tag == tag for row in rows):
            raise ValueError("reserved migration tag")
    elif (
        operation in ("prepare-history", "publish-history")
        and event == "workflow_dispatch"
        and target
    ):
        _check_history_dispatch(env, control, target, (oid, commit))
    else:
        raise ValueError("unknown operation or target")
    return {
        "operation": operation,
        "mode": target.mode if target else "",
        "tag_ref": ref,
        "target_oid": oid,
        "target_commit": commit,
        "control_sha": control,
    }


if __name__ == "__main__":
    try:
        outputs = release_event(os.environ)
    except (KeyError, ValueError, OSError, subprocess.CalledProcessError):
        raise SystemExit("Invalid release request or unverified reference") from None
    for key, value in outputs.items():
        print(f"{key}={value}")
