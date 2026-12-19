import tomllib
from pathlib import Path

from agent_search_gateway import __version__


def test_package_exposes_version() -> None:
    assert __version__ == "10.0.0"


def test_console_scripts_share_cli_entrypoint() -> None:
    with (Path(__file__).resolve().parents[2] / "pyproject.toml").open("rb") as project:
        scripts = tomllib.load(project)["project"]["scripts"]
    assert scripts["agent-search-gateway"] == scripts["asg"] == "agent_search_gateway.cli:main"
    assert scripts["agent-search-gateway-mcp"] == "agent_search_gateway.mcp.__main__:main"
    assert "asg-mcp" not in scripts
