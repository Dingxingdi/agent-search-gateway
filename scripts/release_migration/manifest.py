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


# The first release was dispatched from the workflow repair in PR #64. Its first
# attempt signed both files. Only the publication job needed a second attempt.
_FIRST_TAG = "v0.1.0"
_FIRST_OID = "9454718cb57f4001410046d615c90420c356c4b3"
_FIRST_COMMIT = "8d03e3894049fa7c392f999d6345db534d5c8a36"
_FIRST_ROW = Row(
    _FIRST_TAG, _FIRST_OID, _FIRST_COMMIT, _FIRST_TAG, _FIRST_OID, _FIRST_COMMIT, "retain", False
)
_FIRST_RUN = "33609939987"
_FIRST_WHEEL = "agent_search_gateway-0.1.0-py3-none-any.whl"
_FIRST_SDIST = "agent_search_gateway-0.1.0.tar.gz"
_FIRST_DIGESTS = {
    _FIRST_WHEEL: "22d2212d3a163b4ed3688820d8e66eea67a327abb9e7b17eb0108877bece9afa",
    _FIRST_SDIST: "8ef75fcbebcf5c9e73a07189c3aafedde4a67fa60804a228cb88d3c3c13220db",
}
_FIRST_ORIGIN = {
    "run_id": _FIRST_RUN,
    "release_id": 381093489,
    "asset_ids": {_FIRST_WHEEL: 540880193, _FIRST_SDIST: 540880182},
    "release_sha256": "9ef0b1e2e115558bb718cddeec129233de2e60a0e78872c9d8884a6f2de10db6",
    "proofs_sha256": "80f7682f67cddaadc777247d28447756423fe7108249ea6d12ca5f98b1ebbc8c",
}


@dataclass(frozen=True)
class Signer:
    ref: str
    commit: str
    invocation: tuple[str, str] | None


def expected_signer(row: Row, files: list[dict[str, Any]], control: str, run: str) -> Signer:
    """Select the reviewed signer before reading any claims from a signature."""
    if _FIRST_TAG in (row.source_tag, row.target_tag):
        if (
            row != _FIRST_ROW
            or len(files) != 2
            or {f["filename"]: f["sha256"] for f in files} != _FIRST_DIGESTS
        ):
            raise ValueError("unexpected original v0.1.0 source or distributions")
        return Signer(
            "refs/heads/main", "f650a4599568f274b081a3f298df79d097e05b7e", (_FIRST_RUN, "1")
        )
    if row.mode == "retain":
        return Signer("refs/tags/" + row.source_tag, row.source_commit, None)
    return Signer("refs/heads/main", control, (run, "1"))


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
    signer = expected_signer(row, files, control, run)
    if row == _FIRST_ROW and origin != _FIRST_ORIGIN:
        raise ValueError("unexpected original v0.1.0 release or provenance")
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
        "workflow_sha": signer.commit,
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


def _check_transition(env: Mapping[str, str], control: str, phase: str) -> None:
    _check_id({}, "release control", control)
    repository = "Dingxingdi/agent-search-gateway"
    workflow = f"{repository}/.github/workflows/release.yml@{env['GITHUB_REF']}"
    if (
        env["GITHUB_REPOSITORY"] != repository
        or env["GITHUB_REF_PROTECTED"] != "true"
        or env["GITHUB_WORKFLOW_REF"] != workflow
        or env["GITHUB_WORKFLOW_SHA"] != control
        or env["GITHUB_RUN_ATTEMPT"] != "1"
        or env["ASG_RELEASE_TRANSITION"] != f"{phase}:{control}"
    ):
        raise ValueError("release transition is closed")


def _check_history_dispatch(
    env: Mapping[str, str], control: str, row: Row, identity: tuple[str, str]
) -> None:
    _check_transition(env, control, "history")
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
        if target or any(row.source_tag == tag for row in rows):
            raise ValueError("reserved migration tag")
        if tag == "v0.29.0":
            _check_transition(env, control, "release")
            if commit != control or oid == commit:
                raise ValueError("expected an annotated candidate at the approved commit")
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


def _candidate_runs(control: str) -> dict[int, dict[str, Any]]:
    """Read the complete control-SHA inventory, including failed or cancelled attempts."""
    from .ledger import github

    runs: dict[int, dict[str, Any]] = {}
    page = 1
    total = None
    while True:
        data = github(
            f"actions/workflows/release.yml/runs?head_sha={control}&per_page=100&page={page}"
        )
        if (
            not isinstance(data, dict)
            or type(data["total_count"]) is not int
            or not isinstance(data["workflow_runs"], list)
            or not data["workflow_runs"]
            or (total is not None and data["total_count"] != total)
        ):
            raise ValueError("incomplete release run inventory")
        total = data["total_count"]
        for run in data["workflow_runs"]:
            number = positive_id(str(run["id"]))
            if number in runs or run["head_sha"] != control:
                raise ValueError("inconsistent release run inventory")
            runs[number] = run
        if len(runs) == total:
            return runs
        if len(runs) > total or len(data["workflow_runs"]) != 100:
            raise ValueError("truncated release run inventory")
        page += 1


def _first_candidate_pair(number: int, oid: str) -> str | None:
    from .ledger import github

    # A rerun must neither replace nor hide an earlier successful build.
    data = github(f"actions/runs/{number}/attempts/1/jobs?per_page=100")
    if (
        not isinstance(data, dict)
        or not isinstance(data["jobs"], list)
        or type(data["total_count"]) is not int
        or len(data["jobs"]) != data["total_count"]
    ):
        raise ValueError("incomplete candidate job inventory")
    jobs = data["jobs"]
    if any((j["run_id"], j["run_attempt"], j["status"]) != (number, 1, "completed") for j in jobs):
        raise ValueError("unexpected candidate job identity")
    (build,) = [j for j in jobs if j["name"] == "Verify and build distributions"]
    (proof,) = [j for j in jobs if j["name"] == "Attest build provenance"]
    if build["conclusion"] in ("cancelled", "skipped", "failure", "timed_out"):
        if proof["conclusion"] != "skipped":
            raise ValueError("unexpected attestation without a candidate")
        return None
    if build["conclusion"] != "success":
        raise ValueError("unknown candidate build result")
    prefix = f"Attest build provenance {oid} "
    (digest,) = [s["name"][len(prefix) :] for s in proof["steps"] if s["name"].startswith(prefix)]
    return _digest(digest)


def _candidate_artifact(number: int, control: str) -> int | None:
    """Allow fallback only on confirmed absence or expiration of the verified archive."""
    from .ledger import github

    data = github(f"actions/runs/{number}/artifacts?name=distributions&per_page=100")
    if (
        not isinstance(data, dict)
        or type(data.get("total_count")) is not int
        or not isinstance(data.get("artifacts"), list)
        or data["total_count"] != len(data["artifacts"])
        or data["total_count"] > 1
    ):
        raise ValueError("inconsistent candidate artifact inventory")
    if not data["artifacts"]:
        return None
    (item,) = data["artifacts"]
    if (
        not isinstance(item, dict)
        or item.get("name") != "distributions"
        or type(item.get("id")) is not int
        or item["id"] <= 0
        or type(item.get("expired")) is not bool
    ):
        raise ValueError("invalid candidate artifact")
    origin = item.get("workflow_run")
    if origin is not None and (
        not isinstance(origin, dict)
        or type(origin.get("id")) is not int
        or origin["id"] != number
        or origin.get("head_sha") != control
    ):
        raise ValueError("candidate artifact origin mismatch")
    return None if item["expired"] else int(item["id"])


def candidate_receipt(run_id: str, control: str, oid: str) -> tuple[str, str, str]:
    """Return the approved manifest digest, run ID and artifact ID for a byte-exact retry."""
    from scripts import verify_pypi_distributions as verifier

    from .ledger import REPOSITORY

    current = positive_id(run_id)
    runs = _candidate_runs(control)
    title = "Release v0.29.0"
    if current not in runs or runs[current]["display_title"] != title:
        raise ValueError("missing current candidate run")
    receipts: dict[int, str] = {}
    for number, run in runs.items():
        if run["display_title"] != title:
            continue
        if (
            run["path"] != ".github/workflows/release.yml"
            or run["repository"]["full_name"] != REPOSITORY
            or run["head_repository"]["full_name"] != REPOSITORY
            or (run["event"], run["head_branch"])
            not in (("push", "v0.29.0"), ("workflow_dispatch", "main"))
            or run["status"] != ("in_progress" if number == current else "completed")
        ):
            raise ValueError("untrusted or concurrent candidate run")
        if number != current and (digest := _first_candidate_pair(number, oid)):
            receipts[number] = digest
    if receipts:
        if runs[current]["event"] != "workflow_dispatch":
            raise ValueError("recover the existing candidate from protected main")
        (approved,) = set(receipts.values())
        for number in sorted(receipts, reverse=True):
            artifact = _candidate_artifact(number, control)
            if artifact is not None:
                return approved, str(number), str(artifact)
        raise ValueError("no unexpired distributions artifact for the approved candidate")
    if (
        verifier.fetch_github(REPOSITORY, "v0.29.0", preflight=True)
        or verifier.fetch_index("0.29.0") is not None
    ):
        raise ValueError("existing candidate lacks its original build receipt")
    return "initial", "", ""


if __name__ == "__main__":
    try:
        outputs = release_event(os.environ)
    except (KeyError, ValueError, OSError, subprocess.CalledProcessError):
        raise SystemExit("Invalid release request or unverified reference") from None
    for key, value in outputs.items():
        print(f"{key}={value}")
