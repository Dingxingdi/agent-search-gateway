"""Run real uv tool operations without inheriting a user's toolchain or gateway state."""

import json
import os
import shutil
import subprocess
import sys
import tarfile
import tomllib
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from scripts.verify_pypi_distributions import NAME as NAME
from scripts.verify_pypi_distributions import inspect_distributions

ROOT = Path(__file__).resolve().parents[2]
VERSION: str = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["project"]["version"]
_REPO = "https://github.com/Dingxingdi/agent-search-gateway.git"
_COMMITS = {
    "0.18.0": "b8dc3eb1e3cceee7f7696ad640b56fe27dc770be",
    "0.19.0": "45ca4ab3c1b457ebab79199eaaa9f5b8ba00b9e3",
}
_TAG_OIDS = {
    "0.18.0": "308f3af3ea330c7536e0e64bcaa3c2f23c201716",
    "0.19.0": "8b9af6950c7ff8ec80088451f72f325f65c033d8",
}
_COMMANDS = (NAME, "asg", f"{NAME}-mcp")


@contextmanager
def checked_distributions() -> Iterator[tuple[Path, Path]]:
    """Stage exactly uv build's outputs without removing its marker from the checkout."""
    source = ROOT / "dist"
    assert not source.is_symlink()
    with TemporaryDirectory() as directory:
        stage = Path(directory).resolve()
        for path in source.iterdir():
            assert path.is_file() and not path.is_symlink()
            if path.name != ".gitignore":
                shutil.copyfile(path, stage / path.name)
        manifest = inspect_distributions(stage, expected_version=VERSION)
        print(json.dumps(manifest, sort_keys=True))
        (wheel,) = stage.glob("*.whl")
        (sdist,) = stage.glob("*.tar.gz")
        yield wheel, sdist


@contextmanager
def isolated_installation() -> Iterator["Installation"]:
    uv = shutil.which("uv")
    assert uv is not None
    with TemporaryDirectory(dir="/tmp", prefix="asg-tool-") as directory:
        yield Installation(Path(directory), Path(uv).absolute())


@dataclass(frozen=True)
class Installation:
    home: Path
    uv: Path

    @property
    def bin_dir(self) -> Path:
        return self.home / "bin"

    @property
    def python(self) -> Path:
        return self.home / "tools" / NAME / "bin/python"

    def run(
        self,
        *args: str | Path,
        cwd: Path | None = None,
        probe_failures: Mapping[int, str] | None = None,
    ) -> str:
        # Preserve only network settings. Never inherit PYTHONPATH, VIRTUAL_ENV, other
        # uv paths, provider credentials or an installed Gateway executable on PATH.
        network = {
            k: v
            for k, v in os.environ.items()
            if k.lower() in {"https_proxy", "http_proxy", "all_proxy", "no_proxy", "ssl_cert_file"}
        }
        result = subprocess.run(
            args,
            cwd=cwd or self.home,
            env={
                **network,
                "HOME": str(self.home),
                "PATH": f"{self.bin_dir}{os.pathsep}{os.defpath}",
                "UV_TOOL_DIR": str(self.home / "tools"),
                "UV_TOOL_BIN_DIR": str(self.bin_dir),
                "UV_CACHE_DIR": str(self.home / "uv-cache"),
                "UV_PYTHON": sys.executable,
                "GIT_TERMINAL_PROMPT": "0",
            },
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE if probe_failures is None else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=180,
        )
        if result.returncode:
            # A probe may expose a fixed label for an exit code, never child diagnostics.
            if probe_failures is not None and result.returncode in probe_failures:
                raise AssertionError(probe_failures[result.returncode])
            # Git/uv diagnostics can include proxy credentials.
            raise AssertionError(f"{Path(args[0]).name} exited {result.returncode}")
        return result.stdout or ""

    def copy_checkout(self) -> Path:
        # Let setuptools write any build and egg-info files only to this isolated copy.
        checkout = self.home / "checkout"
        shutil.copytree(
            ROOT / "src",
            checkout / "src",
            ignore=shutil.ignore_patterns("*.egg-info", "__pycache__"),
        )
        for filename in ("pyproject.toml", "README.md", "LICENSE"):
            shutil.copyfile(ROOT / filename, checkout / filename)
        return checkout

    def install(self, requirement: str, *options: str, cwd: Path | None = None) -> None:
        self.run(self.uv, "tool", "install", "--force", *options, requirement, cwd=cwd)

    def check(self, version: str, *, mcp: bool) -> None:
        for name in _COMMANDS:
            command = self.bin_dir / name
            assert command.samefile(self.python.parent / name)
            assert "usage:" in self.run(command, "--help")
            if name != f"{NAME}-mcp":
                assert self.run(command, "--version").strip() == f"{NAME} {version}"
                for action in ("start", "doctor", "status"):
                    assert action in self.run(command, action, "--help")
        probe = (
            "from importlib.metadata import version\n"
            "from importlib.util import find_spec\n"
            f"assert version({NAME!r}) == {version!r}\n"
            f"assert (find_spec('mcp') is not None) == {mcp!r}"
        )
        self.run(self.python, "-I", "-c", probe)

    def install_tag(self, version: str, *, mcp: bool) -> None:
        tag = f"v{version}"
        ref = f"refs/tags/{tag}"
        peeled = f"{ref}^{{}}"
        remote = self.run("git", "ls-remote", _REPO, ref, peeled)
        assert sorted(remote.splitlines()) == sorted(
            [f"{_TAG_OIDS[version]}\t{ref}", f"{_COMMITS[version]}\t{peeled}"]
        ), tag
        extra = "[mcp]" if mcp else ""
        self.install(f"{NAME}{extra} @ git+{_REPO}@{tag}")
        self.check_tag(version, mcp=mcp)

    def _direct_url(self) -> dict[str, Any]:
        probe = (
            "from importlib.metadata import distribution\n"
            f"print(distribution({NAME!r}).read_text('direct_url.json'))"
        )
        metadata = json.loads(self.run(self.python, "-I", "-c", probe))
        assert isinstance(metadata, dict)
        return metadata

    def install_candidate(self, source: Path, *, mcp: bool) -> None:
        extra = "[mcp]" if mcp else ""
        source = source.resolve()
        if source.is_dir():
            self.install(f".{extra}", cwd=source)
        else:
            self.install(f"{NAME}{extra} @ {source.as_uri()}")
        self.check(VERSION, mcp=mcp)
        metadata = self._direct_url()
        assert metadata["url"].removesuffix("/") == source.as_uri(), "wrong candidate source"
        kind = "dir_info" if source.is_dir() else "archive_info"
        assert isinstance(metadata.get(kind), dict), "wrong candidate source type"

    def check_tag(self, version: str, *, mcp: bool) -> None:
        self.check(version, mcp=mcp)
        metadata = self._direct_url()
        assert metadata["url"] == _REPO
        assert metadata["vcs_info"]["commit_id"] == _COMMITS[version]
        assert metadata["vcs_info"]["requested_revision"] == f"v{version}"

    def tag_template(self, version: str) -> bytes:
        archive = self.home / "release.tar"
        self.run(
            "git",
            "archive",
            f"--output={archive}",
            _COMMITS[version],
            "config.example.toml",
            cwd=ROOT,
        )
        with tarfile.open(archive) as release:
            stream = release.extractfile("config.example.toml")
            assert stream is not None
            return stream.read()

    def upgrade(self) -> None:
        self.run(self.uv, "tool", "upgrade", NAME)

    def uninstall(self) -> None:
        self.run(self.uv, "tool", "uninstall", NAME)
        for name in _COMMANDS:
            assert not os.path.lexists(self.bin_dir / name)
        assert not self.python.parent.parent.exists()
