from agent_search_gateway import __version__


def test_package_exposes_version() -> None:
    assert __version__ == "0.11.0"
