import asyncio
from pathlib import Path

import httpx
import pytest

from agent_search_gateway.config import load_toml
from agent_search_gateway.doctor import checks as doctor
from agent_search_gateway.doctor.checks import run_doctor
from agent_search_gateway.runtime.assembly import Runtime
from agent_search_gateway.storage.paths import RuntimePaths
from tests.doctor._support import environment_name, write_instance_config


@pytest.fixture(autouse=True)
async def forbid_gateway_connections(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("doctor must not open a Gateway Unix socket connection")

    monkeypatch.setattr(asyncio.get_running_loop(), "create_unix_connection", forbidden)


@pytest.mark.parametrize(
    "web_provider",
    [None, "open_websearch", "langsearch"],
    ids=["unconfigured", "disabled", "langsearch"],
)
async def test_doctor_without_enabled_open_websearch_skips_runtime_and_http_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    web_provider: str | None,
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    write_instance_config(paths.config_file)
    if web_provider == "open_websearch":
        with paths.config_file.open("a") as target:
            target.write(
                "[providers.open_websearch]\n"
                '[[providers.open_websearch.instances]]\nname = "search"\n'
                'interface = "web"\nendpoint = "search"\nenabled = false\n'
                '[[providers.open_websearch.instances]]\nname = "fetch_web"\n'
                'interface = "fetch"\nendpoint = "fetch_web"\nenabled = false\n'
            )
    elif web_provider == "langsearch":
        with paths.config_file.open("a") as target:
            target.write(
                '[[providers.langsearch.instances]]\nname = "web_search"\n'
                'interface = "web"\nendpoint = "web_search"\nenabled = true\n'
                "[[providers.langsearch.credentials]]\n"
                'api_url = "https://langsearch.example.test"\n'
                'api_key_env = "TEST_LANGSEARCH"\n'
            )

    def forbidden_runtime_build(*args: object, **kwargs: object) -> Runtime:
        raise AssertionError("doctor must not build Runtime")

    class ForbiddenClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            raise AssertionError("doctor must not construct HTTP clients")

    monkeypatch.setattr(Runtime, "build", forbidden_runtime_build)
    monkeypatch.setattr(httpx, "AsyncClient", ForbiddenClient)

    langsearch_value = "synthetic-doctor-member-value"
    report = await run_doctor(
        paths,
        environ={
            environment_name(): "opaque-runtime-value-7391",
            "TEST_LANGSEARCH": langsearch_value,
        },
    )

    assert report.exit_code == 0
    if web_provider == "langsearch":
        assert "providers.langsearch.credentials[0]: configuration valid" in repr(report)
        assert langsearch_value not in repr(report)
    assert not paths.debug_log_file.exists()
    assert not paths.results_dir.exists()
    assert not paths.socket_file.exists()


async def test_doctor_agent_default_model_and_missing_command_stay_local(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    paths = RuntimePaths.from_home(tmp_path)
    write_instance_config(paths.config_file)
    with paths.config_file.open("a") as target:
        target.write(
            "[[providers.antigravity.credentials]]\n"
            'command = "/missing/agy"\n'
            '[[providers.antigravity.instances]]\nname = "web"\n'
            'interface = "web"\nenabled = true\n'
        )

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("doctor must not probe Agent, HTTP, or Runtime")

    monkeypatch.setattr(Runtime, "build", forbidden)
    monkeypatch.setattr(httpx, "AsyncClient", forbidden)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    report = await run_doctor(paths, environ={environment_name(): "[REDACTED_SECRET]"})
    assert report.exit_code == 1
    assert report.checks[0].message == "configuration valid"
    assert any("providers.antigravity.credentials[0].command" in c.message for c in report.checks)
    assert "/missing/agy" not in repr(report)
    assert not paths.socket_file.exists() and not paths.results_dir.exists()


async def test_doctor_validates_fetch_only_pools_without_any_llm_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    write_instance_config(paths.config_file)
    field = "api_" + "key_env"
    with paths.config_file.open("a") as target:
        target.write(
            '[[providers.primary.instances]]\nname = "web"\n'
            'interface = "web"\nprotocol = "openai"\n'
            'endpoint = "chat_completions"\nenabled = true\n'
            'model = "search"\n'
            '[[fetch_llm.providers]]\nprovider = "public_only"\ninstance = "processing"\n'
        )
        for stage in ("judge", "safety", "content_clean", "focus_summary"):
            target.write(
                f'[[fetch_llm.{stage}.providers]]\nprovider = "stage_only"\ninstance = "{stage}"\n'
            )
        for alias in ("public_only", "stage_only"):
            target.write(f'[providers.{alias}]\ntype = "llm"\n')
            names = (
                ("processing",)
                if alias == "public_only"
                else ("judge", "safety", "content_clean", "focus_summary")
            )
            for name in names:
                target.write(
                    f'[[providers.{alias}.instances]]\nname = "{name}"\n'
                    'protocol = "openai"\nendpoint = "chat_completions"\n'
                    f'interface = "processing"\nenabled = true\nmodel = "unknown-{name}-model"\n'
                )
            for index in range(2):
                target.write(
                    f"[[providers.{alias}.credentials]]\n"
                    'api_url = "https://not-contacted.example.test"\n'
                    f'{field} = "{alias.upper()}_{index}"\n'
                )

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("Doctor must not build Runtime or create HTTP/probe clients")

    monkeypatch.setattr(Runtime, "build", forbidden)
    monkeypatch.setattr(httpx, "AsyncClient", forbidden)
    monkeypatch.setattr(doctor, "_probe_open_websearch_health", forbidden)
    environ = {
        environment_name(): "synthetic-primary",
        **{
            f"{alias.upper()}_{index}": f"synthetic-{alias}-{index}"
            for alias in ("public_only", "stage_only")
            for index in range(2)
        },
    }

    report = await run_doctor(paths, environ=environ)

    assert report.exit_code == 0
    assert report.checks[0].message == "configuration valid"
    messages = [check.message for check in report.checks]
    for alias in ("public_only", "stage_only"):
        for index in range(2):
            assert f"providers.{alias}.credentials[{index}]: configuration valid" in messages
            assert f"environment variable {alias.upper()}_{index} is set" in messages
    assert all(value not in repr(report) for value in environ.values())
    assert not paths.results_dir.exists() and not paths.debug_log_file.exists()


async def test_doctor_disabled_and_unreferenced_credentials_stay_local(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    write_instance_config(paths.config_file)
    data = load_toml(paths.config_file)
    dormant = {
        "api_key_env": "MISSING_ENV",
        "contact_email_env": "MISSING_CONTACT",
        "api_url": "https://unused.example.test",
    }
    llm = data["providers"]
    assert isinstance(llm, dict)
    llm.update(
        {
            "open_websearch": {
                "instances": [
                    {"name": "search", "interface": "web", "endpoint": "search", "enabled": False},
                    {
                        "name": "fetch_web",
                        "interface": "fetch",
                        "endpoint": "fetch_web",
                        "enabled": False,
                    },
                ],
                "credentials": [{"api_url": "https://unused.example.test"}],
            },
            "tavily": {
                "instances": [
                    {"name": "search", "interface": "web", "endpoint": "search", "enabled": False}
                ],
                "credentials": [{"api_key_env": "MISSING_ENV"}],
            },
            "openalex": {
                "instances": [
                    {
                        "name": "works",
                        "interface": "academic",
                        "endpoint": "works",
                        "enabled": False,
                    }
                ],
                "credentials": [dormant],
            },
            "unpaywall": {
                "instances": [
                    {"name": "doi", "interface": "resolve", "endpoint": "doi", "enabled": False}
                ],
                "credentials": [
                    {
                        "contact_email_env": "MISSING_CONTACT",
                        "api_url": "https://unused.example.test",
                    }
                ],
            },
        }
    )
    llm["unused"] = {
        "type": "llm",
        "credentials": [{"api_key_env": "MISSING_ENV"}],
    }
    monkeypatch.setattr(doctor, "load_toml", lambda path: data)

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("doctor must not build Runtime or probe dormant credentials")

    monkeypatch.setattr(Runtime, "build", forbidden)
    monkeypatch.setattr(httpx, "AsyncClient", forbidden)
    report = await run_doctor(paths, environ={environment_name(): "[REDACTED_SECRET]"})
    assert report.exit_code == 0
    assert "MISSING_ENV" not in repr(report)
    assert "MISSING_CONTACT" not in repr(report)
    assert "unused.example.test" not in repr(report)
    assert "credentials[0]: configuration valid" in repr(report)
