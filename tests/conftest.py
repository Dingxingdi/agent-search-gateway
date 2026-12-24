"""Shared pytest configuration for agent-search-gateway."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    """Keep Unix-socket test paths below ``sockaddr_un.sun_path`` limits."""
    if os.name != "posix" or config.option.basetemp is not None:
        return

    temp_root = tempfile.TemporaryDirectory(dir="/tmp", prefix="agw-")
    config.add_cleanup(temp_root.cleanup)
    # Pytest can delete basetemp before creating it. Give it an unused child.
    config.option.basetemp = Path(temp_root.name) / "t"
