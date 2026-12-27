import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.verify_release_version import (
    expected_package_version,
    package_version,
    verify,
    verify_tag_commit,
)


@pytest.mark.parametrize(
    ("tag", "expected", "prerelease"),
    [
        ("v0.1.0", "0.1.0", False),
        ("v0.28.0", "0.28.0", False),
        ("v0.29.0", "0.29.0", False),
        ("v12.34.56", "12.34.56", False),
        ("v1.0.0-rc.1", "1.0.0rc1", True),
        ("v1.0.0-pre.2", "1.0.0a2", True),
    ],
)
def test_expected_package_version_maps_semver_to_pep440(
    tag: str, expected: str, prerelease: bool
) -> None:
    assert expected_package_version(tag) == (expected, prerelease)


@pytest.mark.parametrize(
    "tag",
    [
        "0.1.0",
        "v01.0.0",
        "v1.0",
        "v1.0.0-beta.1",
        "v1.0.0-rc",
        "v1.0.0-rc.01",
        "v1.0.0+build",
    ],
)
def test_expected_package_version_rejects_unsupported_tags(tag: str) -> None:
    with pytest.raises(ValueError):
        expected_package_version(tag)


def test_verify_accepts_matching_declarations() -> None:
    assert not verify("v0.1.0", declared_project="0.1.0", declared_package="0.1.0")


def test_verify_rejects_mismatched_declarations() -> None:
    with pytest.raises(ValueError, match="version mismatch"):
        verify("v0.1.0", declared_project="0.1.0", declared_package="0.1.1")


def test_package_version_reads_static_assignment(tmp_path: Path) -> None:
    module = tmp_path / "version.py"
    module.write_text('__version__ = "2.3.4"\n', encoding="utf-8")

    assert package_version(module) == "2.3.4"


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def create_release_repo(root: Path) -> None:
    git(root, "init", "-b", "main")
    git(root, "config", "user.name", "Release Test")
    git(root, "config", "user.email", "release@example.invalid")
    git(root, "config", "commit.gpgsign", "false")
    git(root, "config", "tag.gpgsign", "false")
    git(root, "commit", "--allow-empty", "-m", "initial")


def test_cli_requires_an_existing_tag_even_if_versions_match(tmp_path: Path) -> None:
    create_release_repo(tmp_path)
    git(tmp_path, "branch", "v1.2.3")
    script = tmp_path / "scripts/verify_release_version.py"
    script.parent.mkdir()
    shutil.copyfile(Path(__file__).resolve().parents[2] / "scripts" / script.name, script)
    package = tmp_path / "src/agent_search_gateway"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text('__version__ = "1.2.3"\n', encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "1.2.3"\n', encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(script), "v1.2.3"], capture_output=True, text=True, cwd=tmp_path
    )
    assert result.returncode != 0
    assert "refs/tags/v1.2.3" in result.stderr


@pytest.mark.parametrize("annotated", [False, True])
def test_verify_tag_commit_peels_tag_despite_same_named_branch(
    tmp_path: Path, annotated: bool
) -> None:
    create_release_repo(tmp_path)
    tag = "v1.2.3-rc.1"
    git(tmp_path, "branch", tag)
    git(tmp_path, "commit", "--allow-empty", "-m", "release")
    options = ["-a", "-m", "release"] if annotated else []
    git(tmp_path, "tag", *options, tag)

    assert verify_tag_commit(tag, root=tmp_path) == git(tmp_path, "rev-parse", "HEAD")


def test_verify_tag_commit_rejects_stale_tag_even_if_branch_matches(tmp_path: Path) -> None:
    create_release_repo(tmp_path)
    tag = "v1.2.3-pre.0"
    git(tmp_path, "tag", tag)
    git(tmp_path, "commit", "--allow-empty", "-m", "later")
    git(tmp_path, "branch", tag)

    with pytest.raises(ValueError, match="does not match HEAD"):
        verify_tag_commit(tag, root=tmp_path)


def test_verify_tag_commit_validates_syntax_before_git(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="release tag must be"):
        verify_tag_commit("v1.2.3^{commit}", root=tmp_path / "absent")
