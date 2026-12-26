"""Validate the reviewed 0.x migration rows without consulting Git or the network."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from scripts.verify_pypi_distributions import package_version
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
