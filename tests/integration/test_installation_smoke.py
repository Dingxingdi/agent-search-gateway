"""Opt-in real installs. Run uv build first, with only that build in dist/."""

import os
import runpy
from collections.abc import Iterator
from pathlib import Path

import pytest

from agent_search_gateway.paths import RuntimePaths
from tests.support.installation_smoke import (
    NAME,
    ROOT,
    VERSION,
    Installation,
    checked_distributions,
    isolated_installation,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("ASG_RUN_INSTALLATION_SMOKE") != "1",
    reason="networked uv tool installs are opt-in",
)


@pytest.fixture
def tool() -> Iterator[Installation]:
    with isolated_installation() as installation:
        yield installation


@pytest.fixture(scope="module")
def artifacts() -> Iterator[tuple[Path, Path]]:
    with checked_distributions() as files:
        yield files


@pytest.mark.parametrize("mode", ["base", "mcp"])
def test_candidate_wheel(tool: Installation, artifacts: tuple[Path, Path], mode: str) -> None:
    wheel, _ = artifacts
    extra = "[mcp]" if mode == "mcp" else ""
    tool.install(f"{NAME}{extra} @ {wheel.as_uri()}")
    tool.check(VERSION, mcp=bool(extra))
    print(
        tool.run(
            tool.python,
            "-I",
            ROOT / "tests/mcp/wheel_smoke.py",
            "--mode",
            mode,
            "--bin-dir",
            tool.bin_dir,
        ).strip()
    )


def test_candidate_sdist(tool: Installation, artifacts: tuple[Path, Path]) -> None:
    _, sdist = artifacts
    tool.install(f"{NAME}[mcp] @ {sdist.as_uri()}")
    tool.check(VERSION, mcp=True)


def test_candidate_checkout(tool: Installation) -> None:
    checkout = tool.copy_checkout()
    tool.install(".", cwd=checkout)
    tool.check(VERSION, mcp=False)
    tool.install(".[mcp]", "--reinstall", cwd=checkout)
    tool.check(VERSION, mcp=True)


def test_official_tag_upgrade_template_and_uninstall(tool: Installation) -> None:
    paths = RuntimePaths.from_home(tool.home)
    result = paths.results_dir / "keyword-01234567.jsonl"
    result.parent.mkdir(parents=True)
    result.write_bytes(b"{}\n")
    config = paths.config_file
    config.parent.mkdir(parents=True)
    config.write_bytes(b"# private config\n")

    tool.install_tag("0.18.0", mcp=False)
    tool.upgrade()
    tool.check_tag("0.18.0", mcp=False)
    assert config.read_bytes() == b"# private config\n"
    assert result.read_bytes() == b"{}\n"

    tool.install_tag("0.19.0", mcp=True)
    script = runpy.run_path(str(ROOT / "tests/docs/test_installation_template.py"))[
        "_template_script"
    ]()
    assert tool.run(tool.python, "-I", "-c", script).startswith("Keeping ")
    assert config.read_bytes() == b"# private config\n"
    config.unlink()  # Remove only this test's sentinel to exercise first-time acquisition.
    assert tool.run(tool.python, "-I", "-c", script).startswith("Created ")
    expected = tool.tag_template("0.19.0")
    assert config.read_bytes() == expected
    tool.uninstall()
    assert config.read_bytes() == expected
    assert result.read_bytes() == b"{}\n"
    assert not paths.socket_file.exists()
