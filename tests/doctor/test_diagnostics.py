"""Configuration diagnostics are safe on both startup and doctor paths."""

import json
from io import StringIO
from pathlib import Path

import pytest

from agent_search_gateway.config.loader import load_toml
from agent_search_gateway.config.resolve import resolve_config
from agent_search_gateway.daemon.server import ForegroundDaemon
from agent_search_gateway.doctor import render_doctor, run_doctor
from agent_search_gateway.errors import ConfigFailure, ErrorCode
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.storage.paths import RuntimePaths
from tests.doctor._support import environment_name, write_instance_config


@pytest.mark.parametrize("field", ["api_key_env", "contact_email_env"])
@pytest.mark.parametrize("present", [False, True])
async def test_unsafe_environment_names_are_looked_up_exactly_but_never_printed(
    tmp_path: Path, field: str, present: bool
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    write_instance_config(paths.config_file)
    name = "https://fixture-user:private-marker@example.test/path"
    config = paths.config_file.read_text()
    if field == "api_key_env":
        provider = "primary"
        config = config.replace(environment_name(), name)
    else:
        provider = "unpaywall"
        config += (
            '\n[[providers.unpaywall.instances]]\nname = "doi"\n'
            'interface = "resolve"\nendpoint = "doi"\nenabled = true\n'
            f'[[providers.unpaywall.credentials]]\n{field} = "{name}"\n'
        )
    paths.config_file.write_text(config)
    env = {environment_name(): "fixture"}
    if present:
        env[name] = "private-value"
    report = await run_doctor(paths, environ=env)
    output = StringIO()
    render_doctor(report, output, verbose=True)
    location = f"providers.{provider}.credentials[0].{field}"
    assert report.exit_code == int(not present)
    messages = [output.getvalue(), repr(report)]
    if present:
        resolved = resolve_config(load_toml(paths.config_file), builtin_definitions(), env)
        member = resolved.providers[-1].credentials[0]
        assert getattr(member, field) == name
        assert location in output.getvalue()
    else:
        with pytest.raises(ConfigFailure) as caught:
            await ForegroundDaemon(paths, environ=env).start()
        assert caught.value.code == ErrorCode.CONFIG_ERROR
        assert location in caught.value.message
        assert report.checks[0].message == f"configuration invalid: {caught.value.message}"
        messages.append(caught.value.message)
    for message in messages:
        for marker in ("private-marker", "private-value", "fixture-user", "example.test"):
            assert marker not in message


@pytest.mark.parametrize("fault", ["declaration", "connection", "none"])
async def test_provider_control_characters_are_escaped_only_for_diagnostics(
    tmp_path: Path, fault: str
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    write_instance_config(paths.config_file)
    name = "别名\x1b[31m\nX\u202e"
    quoted = json.dumps(name, ensure_ascii=False)
    config = paths.config_file.read_text().replace("providers.primary", f"providers.{quoted}")
    config = config.replace('"primary"', quoted)
    if fault == "declaration":
        config = config.replace('model = "test-model"', "")
    paths.config_file.write_text(config)
    env = {} if fault == "connection" else {environment_name(): "fixture"}
    report = await run_doctor(paths, environ=env)
    output = StringIO()
    render_doctor(report, output, verbose=True)
    assert report.exit_code == int(fault != "none")
    expected = r"providers.别名\x1b[31m\nX\u202e"
    if fault == "none":
        resolved = resolve_config(load_toml(paths.config_file), builtin_definitions(), env)
        assert resolved.providers[0].name == name
        assert resolved.providers[0].instances[0].key.provider == name
        assert f"{expected}.instances[0]" in output.getvalue()
        assert f"{expected}.credentials[0]" in output.getvalue()
    else:
        with pytest.raises(ConfigFailure) as caught:
            await ForegroundDaemon(paths, environ=env).start()
        assert caught.value.code == ErrorCode.CONFIG_ERROR
        assert caught.value.message.isprintable()
        assert report.checks[0].message == f"configuration invalid: {caught.value.message}"
        assert expected in output.getvalue()
    assert all(check.message.isprintable() for check in report.checks)
    assert all(line.isprintable() for line in output.getvalue().splitlines())
