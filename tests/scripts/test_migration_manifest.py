import json
import re
from pathlib import Path

import pytest

from scripts.release_migration import manifest
from scripts.release_migration.manifest import load_manifest
from scripts.verify_pypi_distributions import package_version
from scripts.verify_release_version import expected_package_version

ROOT = Path(__file__).resolve().parents[2]
TABLE = ROOT / "docs/designs/architectures/20261227-release-history-migration.md"
TARGETS = ROOT / "scripts/release_migration/targets.json"


def test_mapping_preserves_patch_and_excludes_future_release(tmp_path: Path) -> None:
    expected = re.findall(
        r"^\| `(v[\d.]+)` \| `(v[\d.]+)` \| `([0-9a-f]{40})` \|",
        TABLE.read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    assert len(expected) == 31
    assert TARGETS.is_file(), "missing migration mapping"

    rows = load_manifest(frozen=False)
    assert [(row.source_tag, row.target_tag, row.source_commit) for row in rows] == expected
    for row in rows:
        assert row.target_tag != "v0.29.0"
        assert expected_package_version(row.target_tag) == (row.target_tag[1:], False)
        assert package_version(row.target_tag) == row.target_tag[1:]

    data = json.loads(TARGETS.read_text(encoding="utf-8"))
    patch = next(item for item in data if item["source_tag"] == "v6.0.1")
    patch["target_tag"] = "v0.18.0"
    with pytest.raises(ValueError, match=r"v6\.0\.1.*v0\.18\.0"):
        load_manifest(_copy(tmp_path, data), frozen=False)


@pytest.mark.parametrize(
    ("source", "target", "mode", "cleanup"),
    [
        ("v0.4.0", "v0.4.0", "retain", False),
        ("v1.0.0", "v0.5.0", "rebuild", False),
        ("v6.0.1", "v0.17.1", "rebuild", False),
        ("v7.2.0", "v0.20.0", "rebuild", True),
        ("v12.0.0", "v0.28.0", "rebuild", True),
    ],
)
def test_reviewed_boundary(source: str, target: str, mode: str, cleanup: bool) -> None:
    rows = load_manifest(frozen=False)
    (row,) = [item for item in rows if item.source_tag == source]
    assert (row.target_tag, row.mode, row.old_pypi) == (target, mode, cleanup)


def _copy(tmp_path: Path, data: object) -> Path:
    copy = tmp_path / "targets.json"
    copy.write_text(json.dumps(data), encoding="utf-8")
    return copy


def test_retained_release_must_keep_annotated_tag_identity(tmp_path: Path) -> None:
    data = json.loads(TARGETS.read_text(encoding="utf-8"))
    data[5]["target_oid"] = "f" * 40
    with pytest.raises(ValueError, match=r"v0\.4\.0"):
        load_manifest(_copy(tmp_path, data), frozen=False)


@pytest.mark.parametrize("invalid", ["", "a" * 39, "a" * 41, "0" * 40, "g" * 40, None])
def test_source_ids_are_required_even_during_preparation(tmp_path: Path, invalid: object) -> None:
    data = json.loads(TARGETS.read_text(encoding="utf-8"))
    data[6]["source_oid"] = invalid
    with pytest.raises(ValueError, match=r"v1\.0\.0"):
        load_manifest(_copy(tmp_path, data), frozen=False)


def _frozen() -> list[dict[str, object]]:
    data: list[dict[str, object]] = json.loads(TARGETS.read_text(encoding="utf-8"))
    for i, row in enumerate(data, 1):
        if row["mode"] == "rebuild":
            row.update(target_oid=f"{i:040x}", target_commit=f"{100 + i:040x}")
    return data


def test_preparation_requires_both_ids_or_neither(tmp_path: Path) -> None:
    data = _frozen()
    assert len(load_manifest(_copy(tmp_path, data))) == 31
    data[6].update(target_oid="", target_commit="")
    copy = _copy(tmp_path, data)
    assert len(load_manifest(copy, frozen=False)) == 31
    with pytest.raises(ValueError, match=r"v1\.0\.0"):
        load_manifest(copy)

    data[6]["target_oid"] = "a" * 40
    with pytest.raises(ValueError, match=r"v1\.0\.0"):
        load_manifest(_copy(tmp_path, data), frozen=False)


@pytest.mark.parametrize(
    ("field", "other_index", "other_field"),
    [
        ("target_oid", 6, "target_oid"),
        ("target_commit", 6, "target_commit"),
        ("target_commit", 7, "source_commit"),
        ("target_oid", 8, "source_oid"),
        ("source_oid", 6, "source_oid"),
        ("target_oid", 7, "target_commit"),
    ],
)
def test_rebuilds_cannot_reuse_any_object(
    tmp_path: Path, field: str, other_index: int, other_field: str
) -> None:
    data = _frozen()
    data[7][field] = data[other_index][other_field]
    with pytest.raises(ValueError, match=r"v1\.1\.0"):
        load_manifest(_copy(tmp_path, data))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("source_tag", "v1.0.0"),
        ("source_tag", "v1.1.0-rc.1"),
        ("target_tag", "v0.29.0"),
        ("target_tag", "v0.6.00"),
        ("target_tag", "v0.6.1"),
        ("source_commit", "d" * 40),
        ("old_pypi", 0),
        ("old_pypi", True),
        ("mode", "retain"),
        ("target_commit", "a" * 39),
        ("target_oid", None),
        ("status", "verified"),
    ],
)
def test_only_exact_reviewed_fields_allowed(tmp_path: Path, field: str, value: object) -> None:
    data = _frozen()
    data[7][field] = value
    with pytest.raises(ValueError, match=r"v1\.1\.0"):
        load_manifest(_copy(tmp_path, data))


@pytest.mark.parametrize("delta", [-1, 1])
def test_exact_row_count(tmp_path: Path, delta: int) -> None:
    data = _frozen()
    with pytest.raises(ValueError, match="31"):
        load_manifest(_copy(tmp_path, (data + data)[: 31 + delta]))


def test_no_duplicate_object_fields(tmp_path: Path) -> None:
    text = json.dumps(_frozen()).replace('"source_tag":', '"source_tag":"v0.29.0","source_tag":', 1)
    path = tmp_path / "targets.json"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate"):
        load_manifest(path)


def test_cleanup_cannot_be_expanded_even_if_table_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _frozen()
    data[6]["old_pypi"] = True
    table = tmp_path / "architecture.md"
    table.write_text(
        TABLE.read_text(encoding="utf-8").replace("重建 | —", "重建 | 是", 1),
        encoding="utf-8",
    )
    monkeypatch.setattr(manifest, "_TABLE", table)
    with pytest.raises(ValueError, match="PyPI"):
        load_manifest(_copy(tmp_path, data))
