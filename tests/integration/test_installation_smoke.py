"""Opt-in real installs. Run uv build first, with only that build in dist/."""

import os
import re
import runpy
from collections.abc import Iterator
from hashlib import sha256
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


def _check_candidate(tool: Installation, source: Path, mode: str) -> None:
    tool.install_candidate(source, mcp=mode == "mcp")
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


@pytest.mark.parametrize("mode", ["base", "mcp"])
def test_candidate_wheel(tool: Installation, artifacts: tuple[Path, Path], mode: str) -> None:
    wheel, _ = artifacts
    _check_candidate(tool, wheel, mode)


@pytest.mark.parametrize("mode", ["base", "mcp"])
def test_candidate_sdist(tool: Installation, artifacts: tuple[Path, Path], mode: str) -> None:
    _, sdist = artifacts
    _check_candidate(tool, sdist, mode)


@pytest.mark.parametrize("mode", ["base", "mcp"])
def test_candidate_checkout(tool: Installation, mode: str) -> None:
    _check_candidate(tool, tool.copy_checkout(), mode)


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


def _official_template_script(version: str, expected: bytes) -> str:
    # Observe the README's actual requests and reads in the installed interpreter.
    origin = f"https://raw.githubusercontent.com/Dingxingdi/{NAME}/refs/tags/v{version}"
    return f"""
from contextlib import contextmanager
from hashlib import sha256
from unittest.mock import patch
from urllib.request import urlopen

received = []
files = ["pyproject.toml", "config.example.toml"]

@contextmanager
def checked_download(url, *, timeout):
    assert len(received) < len(files)
    name = files[len(received)]
    assert url == {origin!r} + "/" + name
    with urlopen(url, timeout=timeout) as response:
        read = response.read
        data = None

        def checked_read():
            nonlocal data
            assert data is None
            data = read()
            return data

        with patch.object(response, "read", checked_read):
            yield response
    assert data is not None
    if name == "config.example.toml":
        assert sha256(data).hexdigest() == {sha256(expected).hexdigest()!r}, name
    received.append(name)

with patch("urllib.request.urlopen", checked_download):
    try:
        exec({_template_script()!r}, {{}})
    except ValueError as exc:
        if type(exc) is not ValueError or exc.args != ("Obsolete provider settings",):
            raise
        assert received == files
    else:
        raise AssertionError("accepted a legacy template")
"""


def _run_official_template_probe(tool: Installation, version: str, script: str) -> None:
    # Keep the exact exception assertions in the probe. Only a fixed exit code
    # crosses the installed interpreter boundary when a check fails.
    project_error = f"v{version} does not declare {NAME} {version}"
    wrapper = f"""
from http.client import HTTPException
from urllib.error import HTTPError
try:
    exec({script!r}, {{}})
except HTTPError as exc:
    raise SystemExit(41 if exc.code in (404, 410) else 42)
except (HTTPException, OSError):
    raise SystemExit(42)
except AssertionError as exc:
    raise SystemExit(44 if exc.args == ("accepted a legacy template",) else 43)
except ValueError as exc:
    if str(exc).startswith("Incomplete download: "):
        raise SystemExit(42)
    raise SystemExit(43 if exc.args == ({project_error!r},) else 44)
"""
    labels = {41: "missing object", 42: "network", 43: "identity", 44: "format"}
    tool.run(
        tool.python,
        "-I",
        "-c",
        wrapper,
        probe_failures={
            code: f"official template v{version}: {label}" for code, label in labels.items()
        },
    )


def test_official_legacy_template_is_rejected() -> None:
    for version, mcp in (("0.18.0", False), ("0.19.0", True)):
        with isolated_installation() as tool:
            tool.install_tag(version, mcp=mcp)
            config = RuntimePaths.from_home(tool.home).config_file
            expected = tool.tag_template(version)
            script = _official_template_script(version, expected)
            _run_official_template_probe(tool, version, script)
            assert not config.parent.exists() or not list(config.parent.iterdir())
            # A manually installed historical template must still survive uninstall.
            config.parent.mkdir(parents=True, exist_ok=True)
            config.write_bytes(expected)
            tool.uninstall()
            assert config.read_bytes() == expected


def test_candidate_template_install(tool: Installation, artifacts: tuple[Path, Path]) -> None:
    wheel, _ = artifacts
    tool.install_candidate(wheel, mcp=False)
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
