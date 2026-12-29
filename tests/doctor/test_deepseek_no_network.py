import asyncio
import socket
from pathlib import Path

import httpx
import pytest

from agent_search_gateway.config import load_toml
from agent_search_gateway.doctor import checks as doctor
from agent_search_gateway.doctor.checks import run_doctor
from agent_search_gateway.runtime.assembly import Runtime
from agent_search_gateway.storage.paths import RuntimePaths
from tests.doctor._support import environment_name, write_instance_config


async def test_enabled_deepseek_doctor_stays_local(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    write_instance_config(paths.config_file)
    data = load_toml(paths.config_file)
    providers = data["providers"]
    assert isinstance(providers, dict)
    primary = providers["primary"]
    assert isinstance(primary, dict)
    credentials = primary["credentials"]
    assert isinstance(credentials, list)
    (primary_credential,) = credentials
    assert isinstance(primary_credential, dict)
    member = {**primary_credential, "api_url": "https://deepseek.example.test/gateway"}
    providers = data["providers"]
    assert isinstance(providers, dict)
    providers.update(
        {
            "deepseek": {
                "instances": [
                    {"name": "search", "interface": "web", "endpoint": "search", "enabled": True},
                    {"name": "fetch", "interface": "fetch", "endpoint": "fetch", "enabled": True},
                ],
                "credentials": [member],
            }
        }
    )
    monkeypatch.setattr(doctor, "load_toml", lambda path: data)

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("DeepSeek doctor must not build Runtime or open network connections")

    monkeypatch.setattr(Runtime, "build", forbidden)
    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(doctor, "_probe_open_websearch_health", forbidden)
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "create_unix_connection", forbidden)
    monkeypatch.setattr(loop, "create_connection", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    environment = {environment_name(): "[REDACTED_SECRET]"}

    report = await run_doctor(paths, environ=environment)

    assert report.exit_code == 0
    assert report.checks[0].message == "configuration valid"
    messages = [check.message for check in report.checks]
    assert "providers.deepseek.credentials[0]: configuration valid" in messages
    assert f"environment variable {environment_name()} is set" in messages
    assert all(value not in repr(report) for value in environment.values())
    assert not paths.debug_log_file.exists()
    assert not paths.results_dir.exists()
    assert not paths.socket_file.exists()
