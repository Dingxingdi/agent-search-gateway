"""Opt-in real installs. Run uv build first, with only that build in dist/."""

import os
import re
import runpy
from collections.abc import Iterator
from pathlib import Path

import pytest

from agent_search_gateway.storage.paths import RuntimePaths
from tests.support.installation_smoke import (
    NAME,
    ROOT,
    VERSION,
    Installation,
    checked_distributions,
    isolated_installation,
)
from tests.support.template_config import assert_fresh_template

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


def _template_script() -> str:
    docs = runpy.run_path(str(ROOT / "tests/docs/test_installation_template.py"))
    return str(docs["_template_script"]())


def test_official_tag_upgrade_and_uninstall(tool: Installation) -> None:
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
    assert tool.run(tool.python, "-I", "-c", _template_script()).startswith("Keeping ")
    assert config.read_bytes() == b"# private config\n"
    tool.uninstall()
    assert config.read_bytes() == b"# private config\n"
    assert result.read_bytes() == b"{}\n"
    assert not paths.socket_file.exists()


def test_official_legacy_template_is_rejected(tool: Installation) -> None:
    # Use the real tagged downloads. A network error must not satisfy this check.
    tool.install_tag("0.19.0", mcp=True)
    config = RuntimePaths.from_home(tool.home).config_file
    check = f"""
try:
    exec({_template_script()!r}, {{}})
except ValueError as exc:
    if str(exc) != "Obsolete provider settings":
        raise
else:
    raise AssertionError("accepted a legacy template")
"""
    tool.run(tool.python, "-I", "-c", check)
    assert not config.parent.exists() or not list(config.parent.iterdir())
    # A manually installed historical template must still survive uninstall.
    expected = tool.tag_template("0.19.0")
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_bytes(expected)
    tool.uninstall()
    assert config.read_bytes() == expected


def test_candidate_template_install(tool: Installation, artifacts: tuple[Path, Path]) -> None:
    wheel, _ = artifacts
    tool.install(f"{NAME} @ {wheel.as_uri()}")
    tool.check(VERSION, mcp=False)
    # This checkout can share a version number with a pre-migration release.
    # Exercise the real installed CLI and README script, serving only the two
    # candidate files locally in place of the not-yet-published GitHub responses.
    tag = re.sub(r"rc(\d+)$", r"-rc.\1", f"v{VERSION}")
    tag = re.sub(r"a(\d+)$", r"-pre.\1", tag)
    origin = f"https://raw.githubusercontent.com/Dingxingdi/{NAME}/refs/tags/{tag}"
    prelude = f"""
from io import BytesIO
from pathlib import Path
import urllib.request

pending = ["pyproject.toml", "config.example.toml"]
def candidate_response(url, *, timeout):
    name = pending.pop(0)
    assert url == {origin!r} + "/" + name
    data = (Path({str(ROOT)!r}) / name).read_bytes()
    response = BytesIO(data)
    response.headers = {{"Content-Length": str(len(data))}}
    response.status = 200
    return response

urllib.request.urlopen = candidate_response
"""
    script = prelude + _template_script() + "\nassert not pending\n"
    assert tool.run(tool.python, "-I", "-c", script).startswith("Created ")
    config = RuntimePaths.from_home(tool.home).config_file
    expected = (ROOT / "config.example.toml").read_bytes()
    assert config.read_bytes() == expected
    assert_fresh_template(config)
    tool.uninstall()
    assert config.read_bytes() == expected
