import re
import tomllib
from hashlib import sha256
from io import StringIO
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest

from agent_search_gateway.config.loader import load_toml
from agent_search_gateway.config.resolve import collect_config, resolve_config
from agent_search_gateway.daemon.server import ForegroundDaemon
from agent_search_gateway.doctor import DoctorCheck, DoctorStatus, render_doctor
from agent_search_gateway.doctor import checks as doctor
from agent_search_gateway.doctor import run_doctor as run_cli_doctor
from agent_search_gateway.doctor.checks import run_doctor
from agent_search_gateway.errors import ConfigFailure, ErrorCode
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.storage.paths import RuntimePaths
from tests.doctor._support import environment_name, write_instance_config
from tests.support.agent_cli import fake_agent_path
from tests.support.provider_option_cases import MIGRATIONS, MigrationCase
from tests.support.template_config import stub_environment


async def test_doctor_matches_explicit_rows_without_rewriting_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    source = (Path(__file__).parents[2] / "config.example.toml").read_bytes()
    paths.config_file.parent.mkdir(parents=True)
    paths.config_file.write_bytes(source)
    before = sha256(source).digest()
    raw = load_toml(paths.config_file)
    env = stub_environment(raw)
    env["PATH"] = fake_agent_path(tmp_path)
    del env["UNPAYWALL_CONTACT_EMAIL"]
    forbidden = AsyncMock(side_effect=AssertionError("unexpected probe or runtime construction"))
    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden)
    monkeypatch.setattr(doctor, "_probe_open_websearch_health", forbidden)
    monkeypatch.setattr("asyncio.create_subprocess_exec", forbidden)
    monkeypatch.setattr("agent_search_gateway.daemon.server.Runtime.build", forbidden)

    report = await run_doctor(paths, environ=env)
    assert report.exit_code == 0
    providers = raw["providers"]
    assert isinstance(providers, dict)
    expected = [
        DoctorCheck(
            DoctorStatus.INFO,
            f"providers.{name}.instances[{index}]: name={row['name']}, "
            f"enabled={str(row['enabled']).lower()}, interface={row['interface']}"
            + (f", endpoint={row['endpoint']}" if "endpoint" in row else ""),
        )
        for name, table in providers.items()
        for index, row in enumerate(table["instances"])
    ]
    assert len(expected) == 67
    assert sum("enabled=true" in item.message for item in expected) == 35
    assert [check for check in report.checks if ".instances[" in check.message] == expected
    assert "synthetic-" not in repr(report)
    assert sha256(paths.config_file.read_bytes()).digest() == before

    # A disabled, internal resolver still has to name a supported endpoint.
    invalid = source.replace(b'endpoint = "doi"', b'endpoint = "private-marker"')
    paths.config_file.write_bytes(invalid)
    with pytest.raises(ConfigFailure) as parsed:
        resolve_config(load_toml(paths.config_file), builtin_definitions(), env)
    assert parsed.value.code is ErrorCode.CONFIG_ERROR
    message = parsed.value.message
    assert "providers.unpaywall.instances[0].endpoint" in message
    assert "private-marker" not in message
    assert paths.config_file.read_bytes() == invalid

    report = await run_doctor(paths, environ=env)
    assert report.exit_code == 1
    assert report.checks[0] == DoctorCheck(DoctorStatus.FAIL, f"configuration invalid: {message}")
    assert "private-marker" not in repr(report) and "synthetic-" not in repr(report)
    assert paths.config_file.read_bytes() == invalid

    daemon = ForegroundDaemon(paths, environ=env)
    with pytest.raises(ConfigFailure) as startup:
        await daemon.start()
    assert startup.value.code is ErrorCode.CONFIG_ERROR
    assert startup.value.message == message
    assert not daemon.ready.is_set() and daemon._runtime is None
    assert not paths.socket_file.exists()
    assert paths.config_file.read_bytes() == invalid
    forbidden.assert_not_called()


@pytest.mark.parametrize(
    ("legacy", "target"),
    [
        ("web_providers", '[[providers.<name>.instances]], interface = "web" plus fetch.order'),
        ("academic_providers", '[[providers.<name>.instances]] with interface = "academic"'),
        ("oa_resolvers", "[[providers.unpaywall.instances]]"),
        ("llm_providers", "[[providers.<name>.instances]]"),
        ("agent_providers", "[[providers.antigravity.instances]]"),
    ],
)
async def test_doctor_and_start_reject_each_legacy_root_without_rewriting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy: str, target: str
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    write_instance_config(paths.config_file)
    with paths.config_file.open("a") as config:
        config.write(f"\n[{legacy}]\n")
    before = paths.config_file.read_bytes()
    environ = {environment_name(): "private-marker"}
    build = AsyncMock(side_effect=AssertionError("unexpected runtime construction"))
    monkeypatch.setattr("agent_search_gateway.daemon.server.Runtime.build", build)

    launch = AsyncMock(side_effect=AssertionError("unexpected subprocess"))
    monkeypatch.setattr("asyncio.create_subprocess_exec", launch)
    report = await run_cli_doctor(paths, environ=environ)
    assert report.exit_code == 1
    assert report.checks[0].status is DoctorStatus.FAIL
    daemon = ForegroundDaemon(paths, environ=environ)
    with pytest.raises(ConfigFailure) as caught:
        await daemon.start()
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    for message in (report.checks[0].message, str(caught.value)):
        assert legacy in message
        assert target in message
        assert "private-marker" not in message
    assert paths.config_file.read_bytes() == before
    assert not daemon.ready.is_set()
    assert not paths.socket_file.exists()
    build.assert_not_awaited()
    launch.assert_not_awaited()


async def test_report_all_legacy_roots_before_resolving_references(tmp_path: Path) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    paths.config_file.write_text("[agent_providers]\n[web_providers]\n")
    report = await run_doctor(paths, environ={})
    assert report.exit_code == 1
    for target in ("agent_providers", "providers.antigravity", "web_providers", "fetch.order"):
        assert target in report.checks[0].message


@pytest.mark.parametrize("kind", ["llm", "agent"])
async def test_doctor_rejects_mixed_search_defaults_before_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    write_instance_config(paths.config_file)
    with paths.config_file.open("a") as target:
        target.write(
            '[[providers.primary.instances]]\nname = "web"\n'
            'interface = "web"\nprotocol = "openai"\n'
            'endpoint = "chat_completions"\nenabled = true\nmodel = "valid"\n'
            "[[providers.antigravity.credentials]]\n"
            '[[providers.antigravity.instances]]\nname = "web"\n'
            'interface = "web"\nenabled = true\n'
            f'[[search_{kind}.providers]]\nprovider = "primary"\nmodel = "private-marker"\n'
        )
    original = paths.config_file.read_bytes()
    environ = {environment_name(): "fixture", "PATH": fake_agent_path(tmp_path)}
    build = AsyncMock(side_effect=AssertionError("unexpected runtime construction"))
    monkeypatch.setattr("agent_search_gateway.daemon.server.Runtime.build", build)

    report = await run_cli_doctor(paths, environ=environ)
    assert report.exit_code == 1
    assert report.checks[0].status is DoctorStatus.FAIL
    assert all(check.status is DoctorStatus.INFO for check in report.checks[1:-3])
    assert report.checks[-3:] == tuple(
        DoctorCheck(DoctorStatus.OK, f"directory is creatable: {path}")
        for path in (paths.socket_file.parent, paths.results_dir, paths.logs_dir)
    )
    daemon = ForegroundDaemon(paths, environ=environ)
    with pytest.raises(ConfigFailure) as caught:
        await daemon.start()
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    for message in (report.checks[0].message, str(caught.value)):
        name = "<name>" if kind == "llm" else "antigravity"
        expected = f"search_{kind} was removed. Migrate to [[providers.{name}.instances]]."
        assert message.removeprefix("configuration invalid: ") == expected
        assert "private-marker" not in message
    build.assert_not_awaited()
    assert not daemon.ready.is_set()
    assert not paths.socket_file.exists()
    assert paths.config_file.read_bytes() == original


@pytest.mark.parametrize(
    ("settings", "path"),
    [
        (
            '[[providers.primary.instances]]\nname = "web"\n'
            'interface = "web"\nprotocol = "openai"\n'
            'endpoint = "chat_completions"\nenabled = true\n',
            "providers.primary.instances[2].model",
        ),
        ("[[providers.primary.web]]", "providers.primary.web"),
        (
            '[[providers.primary.instances]]\nname = "web"\n'
            'interface = "web"\nprotocol = "openai"\n'
            'endpoint = "chat_completions"\nenabled = true\nmodel = "ok"\n'
            'extra_body.model = "private-marker"',
            "providers.primary.instances[2].extra_body.model",
        ),
        (
            '[providers.messages]\ntype = "llm"\n'
            'credentials = [{api_url="https://messages.test", '
            f'api_key_env="{environment_name()}"}}]\n'
            '[[providers.messages.instances]]\nname = "web"\n'
            'interface = "web"\nprotocol = "anthropic"\n'
            'endpoint = "messages"\nenabled = true\nmodel = "ok"',
            "providers.messages.instances[0].extra_body.max_tokens",
        ),
        (
            "[[providers.antigravity.credentials]]\n"
            '[[providers.antigravity.instances]]\nname = "web"\n'
            'interface = "web"\nenabled = true\nmodel = "--private-marker"',
            "providers.antigravity.instances[0].model",
        ),
        (
            '[[providers.linkup.instances]]\nname = "search"\n'
            'interface = "web"\nendpoint = "search"\nenabled = true\n'
            '[[providers.linkup.credentials]]\napi_url = "https://linkup.example.test"\n'
            f'api_key_env = "{environment_name()}"',
            "providers.linkup.instances[0].extra_body.depth",
        ),
    ],
)
async def test_incomplete_defaults_prevent_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settings: str, path: str
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    write_instance_config(paths.config_file)
    with paths.config_file.open("a") as target:
        target.write(settings + "\n")
    original = paths.config_file.read_bytes()
    build = AsyncMock(side_effect=AssertionError("unexpected provider construction"))
    monkeypatch.setattr("agent_search_gateway.daemon.server.Runtime.build", build)
    environ = {environment_name(): "fixture", "PATH": fake_agent_path(tmp_path)}
    daemon = ForegroundDaemon(paths, environ=environ)
    with pytest.raises(ConfigFailure) as caught:
        await daemon.start()
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert path in str(caught.value)
    assert "private-marker" not in str(caught.value)
    build.assert_not_awaited()
    assert not daemon.ready.is_set()
    assert not paths.socket_file.exists()
    assert paths.config_file.read_bytes() == original

    def probe(directory: Path) -> DoctorCheck:
        return DoctorCheck(DoctorStatus.FAIL, f"synthetic directory failure: {directory}")

    report = await run_cli_doctor(paths, environ=environ, directory_probe=probe)
    assert report.exit_code == 1
    assert report.checks[0].status is DoctorStatus.FAIL
    assert path in report.checks[0].message
    assert "private-marker" not in repr(report)
    assert all(check.status is DoctorStatus.INFO for check in report.checks[1:-3])
    assert report.checks[-3:] == tuple(
        probe(directory)
        for directory in (paths.socket_file.parent, paths.results_dir, paths.logs_dir)
    )
    assert paths.config_file.read_bytes() == original


@pytest.mark.parametrize("migration", MIGRATIONS, ids=lambda row: row.legacy)
@pytest.mark.parametrize("variant", ["alone", "equal", "conflict", "disabled"])
async def test_doctor_reports_removed_provider_option(
    tmp_path: Path, migration: MigrationCase, variant: str
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    write_instance_config(paths.config_file)
    # Keep the migration error independent of processing, public capability and credentials.
    with paths.config_file.open("ab") as target:
        target.write(migration.toml(variant))
        target.write(f"\n[[{migration.provider}.credentials]]\n".encode())
        if migration.provider in ("providers.firecrawl", "providers.parallel"):
            target.write(b'api_url = "https://search.test"\napi_key_env = "SEARCH_KEY"\n')
    original = paths.config_file.read_bytes()
    env = {environment_name(): "fixture", "SEARCH_KEY": "search"}
    report = await run_doctor(paths, environ=env)

    assert report.exit_code == 1
    failures = [check.message for check in report.checks if check.status is DoctorStatus.FAIL]
    assert len(failures) == 1
    assert failures[0].count(migration.hint) == 1
    assert "private-marker" not in repr(report)
    assert migration.original not in failures[0]
    assert migration.conflict not in failures[0]
    assert paths.config_file.read_bytes() == original


async def test_missing_file_has_the_same_safe_reason_at_both_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    await _assert_file_failure(paths, monkeypatch, f"config file not found: {paths.config_file}")


async def _assert_file_failure(
    paths: RuntimePaths, monkeypatch: pytest.MonkeyPatch, reason: str, *, prefix: str = ""
) -> None:
    forbidden = Mock(side_effect=AssertionError("unexpected activity after a file error"))
    monkeypatch.setattr(httpx, "AsyncClient", forbidden)
    monkeypatch.setattr(doctor, "_probe_open_websearch_health", forbidden)
    monkeypatch.setattr("asyncio.create_subprocess_exec", forbidden)
    monkeypatch.setattr("agent_search_gateway.daemon.server.Runtime.build", forbidden)
    monkeypatch.setattr(ForegroundDaemon, "_bind_socket", forbidden)

    daemon = ForegroundDaemon(paths, environ={})
    with patch.object(Path, "open", autospec=True, side_effect=Path.open) as opened:
        report = await run_doctor(paths, environ={})
        opened.assert_called_once_with(paths.config_file, "rb")
        opened.reset_mock()
        with pytest.raises(ConfigFailure) as caught:
            await daemon.start()
        opened.assert_called_once_with(paths.config_file, "rb")

    assert caught.value.code is ErrorCode.CONFIG_ERROR
    location = r"(?: at line [1-9]\d*, column [1-9]\d*)?"
    assert re.fullmatch(re.escape(reason) + location, caught.value.message)
    assert caught.value.__context__ is caught.value.__cause__ is None
    assert report.exit_code == 1
    assert report.checks[0] == DoctorCheck(DoctorStatus.FAIL, prefix + caught.value.message)
    assert report.checks[1:] == tuple(
        DoctorCheck(DoctorStatus.OK, f"directory is creatable: {path}")
        for path in (paths.socket_file.parent, paths.results_dir, paths.logs_dir)
    )
    assert "private-marker" not in repr(report)
    assert not daemon.ready.is_set() and daemon._runtime is None
    assert not paths.socket_file.exists()
    forbidden.assert_not_called()


async def test_doctor_reports_missing_and_invalid_config_without_stopping_other_checks(
    tmp_path: Path,
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    report = await run_doctor(paths, environ={})

    assert report.exit_code == 1
    assert report.checks[0].status is DoctorStatus.FAIL
    assert "config file not found" in report.checks[0].message
    assert any("directory is creatable" in check.message for check in report.checks)
    assert report.checks[1:] == tuple(
        DoctorCheck(DoctorStatus.OK, f"directory is creatable: {path}")
        for path in (paths.socket_file.parent, paths.results_dir, paths.logs_dir)
    )

    paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    paths.config_file.write_text("not = [valid", encoding="utf-8")
    malformed = await run_doctor(paths, environ={})
    assert malformed.checks[0].status is DoctorStatus.FAIL
    assert "config parse failed" in malformed.checks[0].message
    assert malformed.checks[1:] == tuple(
        DoctorCheck(DoctorStatus.OK, f"directory is creatable: {path}")
        for path in (paths.socket_file.parent, paths.results_dir, paths.logs_dir)
    )


async def test_doctor_resolves_real_config_and_mentions_only_environment_name(
    tmp_path: Path,
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    write_instance_config(paths.config_file)
    env_name = environment_name()
    opaque = "[REDACTED_SECRET]"

    report = await run_doctor(
        paths,
        environ={env_name: opaque},
    )

    assert report.exit_code == 0
    messages = "\n".join(check.message for check in report.checks)
    assert "configuration valid" in messages
    assert f"environment variable {env_name} is set" in messages
    assert opaque not in messages
    assert opaque not in repr(report)


@pytest.mark.parametrize("invalid", [False, True])
async def test_doctor_validates_mixed_native_protocols_locally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalid: bool
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    write_instance_config(paths.config_file)
    with paths.config_file.open("a") as target:
        for protocol, endpoint in (
            ("openai", "responses"),
            ("anthropic", "messages"),
            ("gemini", "interactions"),
        ):
            target.write(
                f'[providers.{endpoint}]\ntype = "llm"\n'
                f"[[providers.{endpoint}.credentials]]\n"
                'api_url = "https://proxy.example.test"\n'
                f'api_key_env = "{environment_name()}"\n'
                f"[[providers.{endpoint}.instances]]\n"
                'name = "web"\ninterface = "web"\nenabled = true\n'
                f'protocol = "{protocol}"\nendpoint = "{endpoint}"\n'
                'model = "custom-model"\n'
            )
            if endpoint == "messages":
                budget = '"invalid-option-marker"' if invalid else "8"
                target.write(f"extra_body = {{ max_tokens = {budget} }}\n")
    send = AsyncMock(side_effect=AssertionError("unexpected HTTP request"))
    monkeypatch.setattr("httpx.AsyncClient.send", send)
    report = await run_doctor(paths, environ={environment_name(): "synthetic-value"})
    send.assert_not_awaited()
    assert report.exit_code == int(invalid)
    if invalid:
        assert report.checks[0].status is DoctorStatus.FAIL
        assert "providers.messages.instances[0].extra_body.max_tokens" in report.checks[0].message
    else:
        assert report.checks[0] == DoctorCheck(DoctorStatus.OK, "configuration valid")
    assert "invalid-option-marker" not in repr(report)
    assert "synthetic-value" not in repr(report)


async def test_doctor_resolves_config_once_and_passes_enabled_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    write_instance_config(paths.config_file)
    with paths.config_file.open("a") as target:
        target.write(
            '[[providers.open_websearch.instances]]\nname = "fetch_web"\n'
            'interface = "fetch"\nendpoint = "fetch_web"\nenabled = true\n'
            "[[providers.open_websearch.credentials]]\n"
            'api_url = "http://example.test"\n'
        )
    collect = Mock(wraps=collect_config)
    monkeypatch.setattr(doctor, "collect_config", collect)
    load = Mock(wraps=load_toml)
    monkeypatch.setattr(doctor, "load_toml", load)
    healthy = DoctorCheck(DoctorStatus.OK, "open-webSearch daemon healthy")
    probe = AsyncMock(return_value=healthy)
    monkeypatch.setattr(doctor, "_probe_open_websearch_health", probe)

    report = await run_doctor(paths, environ={environment_name(): "present"})

    load.assert_called_once_with(paths.config_file)
    collect.assert_called_once()
    probe.assert_awaited_once_with("http://example.test")
    assert report.checks[0] == DoctorCheck(DoctorStatus.OK, "configuration valid")
    assert (
        DoctorCheck(DoctorStatus.OK, f"environment variable {environment_name()} is set")
        in report.checks
    )
    assert any(
        check.status is healthy.status
        and check.message.endswith(healthy.message)
        and "providers.open_websearch.credentials[0]" in check.message
        for check in report.checks
    )


@pytest.mark.parametrize(
    ("case", "first_check"),
    [
        ("unconfigured", "configuration valid"),
        ("disabled", "configuration valid"),
        ("missing", "config file not found"),
        ("malformed", "config parse failed"),
        ("missing_env", "configuration invalid"),
        ("unknown_option", "configuration invalid"),
    ],
)
async def test_doctor_skips_health_for_missing_disabled_or_invalid_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, first_check: str
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    if case != "missing":
        write_instance_config(paths.config_file)
        with paths.config_file.open("a") as target:
            if case == "disabled":
                target.write(
                    "[providers.open_websearch]\n"
                    '[[providers.open_websearch.instances]]\nname = "search"\n'
                    'interface = "web"\nendpoint = "search"\nenabled = false\n'
                    '[[providers.open_websearch.instances]]\nname = "fetch_web"\n'
                    'interface = "fetch"\nendpoint = "fetch_web"\nenabled = false\n'
                )
            elif case != "unconfigured":
                target.write(
                    '[[providers.open_websearch.instances]]\nname = "search"\n'
                    'interface = "web"\nendpoint = "search"\nenabled = true\n'
                )
                if case == "malformed":
                    target.write("broken = [\n")
                elif case == "unknown_option":
                    target.write("unknown_option = true\n")
    probe = AsyncMock(side_effect=AssertionError("unexpected health check"))
    monkeypatch.setattr(doctor, "_probe_open_websearch_health", probe)
    environ = {} if case == "missing_env" else {environment_name(): "present"}

    report = await run_doctor(paths, environ=environ)

    probe.assert_not_awaited()
    assert report.checks[0].message.startswith(first_check)
    assert report.exit_code == (0 if first_check == "configuration valid" else 1)
    assert [check.message for check in report.checks[-3:]] == [
        f"directory is creatable: {path}"
        for path in (paths.socket_file.parent, paths.results_dir, paths.logs_dir)
    ]


@pytest.mark.parametrize(
    ("api_url", "with_key", "status", "message"),
    [
        (None, False, DoctorStatus.FAIL, "You.com REST requires an API key"),
        (None, True, DoctorStatus.OK, "configuration valid"),
        ("https://api.you.com/mcp/free", False, DoctorStatus.OK, "configuration valid"),
        ("https://api.you.com/mcp/free", True, DoctorStatus.FAIL, "free MCP does not accept"),
    ],
)
async def test_doctor_checks_youcom_protocol_credentials(
    tmp_path: Path, api_url: str | None, with_key: bool, status: DoctorStatus, message: str
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    write_instance_config(paths.config_file)
    with paths.config_file.open("a") as target:
        target.write(
            '[[providers.youcom.instances]]\nname = "search"\n'
            'interface = "web"\nendpoint = "search"\nenabled = true\n'
        )
        target.write("[[providers.youcom.credentials]]\n")
        if api_url is not None:
            target.write(f'api_url = "{api_url}"\n')
        if with_key:
            target.write('api_key_env = "[REDACTED_SECRET]"\n')

    report = await run_doctor(
        paths,
        environ={environment_name(): "x", "[REDACTED_SECRET]": "x"},
    )

    assert report.checks[0].status is status
    assert message in report.checks[0].message


@pytest.mark.parametrize("configured", [False, True])
async def test_doctor_checks_paper_effort_without_probing_new_services(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, configured: bool
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    write_instance_config(paths.config_file)
    data = load_toml(paths.config_file)
    member = {"api_url": "https://example.test/mcp/v1", "api_key_env": "KEY"}
    providers = data["providers"]
    assert isinstance(providers, dict)
    providers.update(
        {
            "alphaxiv": {
                "instances": [
                    {
                        "name": "discover_papers",
                        "interface": "academic",
                        "endpoint": "discover_papers",
                        "enabled": True,
                        "extra_body": {"difficulty": 5} if configured else {},
                    },
                    {
                        "name": "get_paper_content",
                        "interface": "fetch",
                        "endpoint": "get_paper_content",
                        "enabled": True,
                    },
                ],
                "credentials": [member],
            },
            "epochal": {
                "instances": [
                    {"name": "search", "interface": "web", "endpoint": "search", "enabled": True},
                    {"name": "fetch", "interface": "fetch", "endpoint": "fetch", "enabled": True},
                ],
                "credentials": [{"api_url": "https://example.test", "api_key_env": "KEY"}],
            },
        }
    )
    monkeypatch.setattr(doctor, "load_toml", lambda path: data)
    probe = AsyncMock(side_effect=AssertionError("unexpected network probe"))
    monkeypatch.setattr(httpx.AsyncClient, "send", probe)
    report = await run_doctor(paths, environ={environment_name(): "test", "KEY": "test"})
    probe.assert_not_awaited()
    if configured:
        assert report.exit_code == 0
        messages = [check.message for check in report.checks]
        assert (
            "providers.alphaxiv.instances[0]: name=discover_papers, enabled=true, "
            "interface=academic, endpoint=discover_papers"
        ) in messages
        assert (
            "providers.alphaxiv.instances[1]: name=get_paper_content, enabled=true, "
            "interface=fetch, endpoint=get_paper_content"
        ) in messages
        assert "providers.alphaxiv: credential_strategy=round_robin" in messages
        for key in (
            "providers.alphaxiv",
            "providers.epochal",
        ):
            assert f"{key}.credentials[0]: configuration valid" in messages
    else:
        assert report.exit_code == 1
        assert "providers.alphaxiv.instances[0].extra_body.difficulty" in report.checks[0].message


async def test_doctor_reports_missing_linkup_depth(tmp_path: Path) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    write_instance_config(paths.config_file)
    with paths.config_file.open("a") as target:
        target.write(
            '[[providers.linkup.instances]]\nname = "search"\n'
            'interface = "web"\nendpoint = "search"\nenabled = true\n'
            "[[providers.linkup.credentials]]\n"
            'api_url = "https://linkup.example.test"\napi_key_env = "KEY"\n'
        )
    report = await run_doctor(paths, environ={environment_name(): "present", "KEY": "fixture"})
    assert report.exit_code == 1
    assert report.checks[0].status is DoctorStatus.FAIL
    assert "providers.linkup.instances[0].extra_body.depth" in report.checks[0].message


async def test_doctor_surfaces_real_config_resolution_failure_safely(tmp_path: Path) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    write_instance_config(paths.config_file)

    report = await run_doctor(paths, environ={})

    assert report.exit_code == 1
    assert report.checks[0].status is DoctorStatus.FAIL
    assert environment_name() in report.checks[0].message
    assert "configuration invalid" in report.checks[0].message


@pytest.mark.parametrize(
    "model_line", ['model = ""', 'model = " "', "model = 7", "model = []", "extra_body = {}"]
)
async def test_doctor_reports_invalid_agent_configuration(tmp_path: Path, model_line: str) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    write_instance_config(paths.config_file)
    with paths.config_file.open("a") as target:
        target.write(
            "[[providers.antigravity.credentials]]\n"
            '[[providers.antigravity.instances]]\nname = "web"\n'
            'interface = "web"\nenabled = true\n' + model_line + "\n"
        )
    report = await run_doctor(
        paths,
        environ={environment_name(): "[REDACTED_SECRET]"},
    )
    assert report.exit_code == 1
    assert report.checks[0].status is DoctorStatus.FAIL
    assert "configuration invalid" in report.checks[0].message


@pytest.mark.parametrize(
    "reference", ["public", "judge", "safety", "content_clean", "focus_summary"]
)
@pytest.mark.parametrize("invalid", ["endpoint", "missing_env", "limit"])
async def test_doctor_validates_second_credential_of_every_fetch_only_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reference: str, invalid: str
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    write_instance_config(paths.config_file)
    data = load_toml(paths.config_file)
    providers = data["providers"]
    assert isinstance(providers, dict)
    fetch = data["fetch_llm"]
    assert isinstance(fetch, dict)
    primary = providers["primary"]
    members = [dict(primary["credentials"][0]), dict(primary["credentials"][0])]
    providers["fetch_only"] = {**primary, "credentials": members}
    primary["instances"] = [
        *primary["instances"],
        {
            "name": "web",
            "interface": "web",
            "protocol": "openai",
            "endpoint": "chat_completions",
            "enabled": True,
            "model": "search",
        },
    ]
    candidate = {"provider": "fetch_only", "instance": "processing"}
    if reference == "public":
        fetch["providers"].append(candidate)
    else:
        fetch[reference] = {"providers": [candidate]}
    if invalid == "endpoint":
        members[1]["api_url"] = 7
    elif invalid == "missing_env":
        members[1]["api_" + "key_env"] = "FETCH_ONLY_MISSING"
    else:
        members[1]["max_concurrency"] = 0
    monkeypatch.setattr(doctor, "load_toml", lambda path: data)
    collect = Mock(wraps=collect_config)
    monkeypatch.setattr(doctor, "collect_config", collect)

    report = await run_doctor(paths, environ={environment_name(): "synthetic-value"})

    collect.assert_called_once()
    assert report.exit_code == 1
    assert report.checks[0].status is DoctorStatus.FAIL
    assert "providers.fetch_only.credentials[1]" in report.checks[0].message
    assert all(check.status is DoctorStatus.INFO for check in report.checks[1:-3])
    assert report.checks[-3:] == tuple(
        DoctorCheck(DoctorStatus.OK, f"directory is creatable: {path}")
        for path in (paths.socket_file.parent, paths.results_dir, paths.logs_dir)
    )
    assert "synthetic-value" not in repr(report)


@pytest.mark.parametrize("invalid", ["endpoint", "missing_env"])
async def test_doctor_reports_invalid_second_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalid: str
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    write_instance_config(paths.config_file)
    data = load_toml(paths.config_file)
    providers = data["providers"]
    assert isinstance(providers, dict)
    primary = providers["primary"]
    members = primary["credentials"]
    second = dict(members[0])
    if invalid == "endpoint":
        second["api_url"] = 7
    else:
        second["api_key_env"] = environment_name() + "_MISSING"
    members.append(second)
    monkeypatch.setattr(doctor, "load_toml", lambda path: data)
    probe = AsyncMock(side_effect=AssertionError("unexpected health request"))
    monkeypatch.setattr(doctor, "_probe_open_websearch_health", probe)
    report = await run_doctor(paths, environ={environment_name(): "[REDACTED_SECRET]"})
    assert report.exit_code == 1
    assert report.checks[0].status is DoctorStatus.FAIL
    assert "providers.primary.credentials[1]" in report.checks[0].message
    assert "[REDACTED_SECRET]" not in repr(report)
    assert all(check.status is DoctorStatus.INFO for check in report.checks[1:-3])
    assert report.checks[-3:] == tuple(
        DoctorCheck(DoctorStatus.OK, f"directory is creatable: {path}")
        for path in (paths.socket_file.parent, paths.results_dir, paths.logs_dir)
    )
    probe.assert_not_awaited()


async def test_doctor_reports_members_without_merging_shared_environment_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    write_instance_config(paths.config_file)
    data = load_toml(paths.config_file)
    providers = data["providers"]
    assert isinstance(providers, dict)
    members = providers["primary"]["credentials"]
    members.append(dict(members[0]))
    providers["jina"] = {
        "instances": [
            {"name": "reader", "interface": "fetch", "endpoint": "reader", "enabled": True}
        ],
        "credentials": [{"api_url": "https://jina.test"}],
    }
    providers["arxiv"] = {
        "instances": [
            {"name": "query", "interface": "academic", "endpoint": "query", "enabled": True}
        ],
        "credentials": [{}],
    }
    providers["unpaywall"] = {
        "instances": [{"name": "doi", "interface": "resolve", "endpoint": "doi", "enabled": True}],
        "credentials": [{"contact_email_env": environment_name()}],
    }
    monkeypatch.setattr(doctor, "load_toml", lambda path: data)
    report = await run_doctor(paths, environ={environment_name(): "[REDACTED_SECRET]"})
    assert report.exit_code == 0
    messages = [check.message for check in report.checks]
    for identity in (
        "providers.jina.credentials[0]",
        "providers.arxiv.credentials[0]",
        "providers.unpaywall.credentials[0]",
        "providers.primary.credentials[0]",
        "providers.primary.credentials[1]",
    ):
        assert f"{identity}: configuration valid" in messages
    assert messages.count(f"environment variable {environment_name()} is set") == 1
    assert "[REDACTED_SECRET]" not in repr(report)


@pytest.mark.parametrize("invalid_member", [False, True])
async def test_doctor_renders_member_checks_without_authentication_values(
    tmp_path: Path,
    invalid_member: bool,
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    write_instance_config(paths.config_file)
    first = "SYNTHETIC_FIRST_MEMBER_VALUE"
    second = "SYNTHETIC_SECOND_MEMBER_VALUE"
    email = "synthetic-contact@example.test"
    second_name = "TEST_SECOND_MEMBER"
    email_name = "TEST_CONTACT_REFERENCE"
    endpoint = "https://synthetic-user:synthetic-pass@llm.example.test?opaque=private-query"
    invalid_limit = f'max_concurrency = "{second}"\n' if invalid_member else ""
    with paths.config_file.open("a", encoding="utf-8") as target:
        target.write(
            f'\n[[providers.primary.credentials]]\napi_url = "{endpoint}"\n'
            f'api_key_env = "{second_name}"\n'
            f"{invalid_limit}"
            '[[providers.unpaywall.instances]]\nname = "doi"\n'
            'interface = "resolve"\nendpoint = "doi"\nenabled = true\n'
            "[[providers.unpaywall.credentials]]\n"
            f'contact_email_env = "{email_name}"\n'
        )
    report = await run_doctor(
        paths,
        environ={environment_name(): first, second_name: second, email_name: email},
    )
    output = StringIO()
    render_doctor(report, output, verbose=True)
    rendered = output.getvalue()
    assert report.exit_code == int(invalid_member)
    assert "providers.primary.credentials[1]" in rendered
    if not invalid_member:
        assert "providers.unpaywall.credentials[0]" in rendered
        assert f"environment variable {second_name} is set" in rendered
        assert f"environment variable {email_name} is set" in rendered
    for marker in (
        first,
        second,
        email,
        endpoint,
        "synthetic-user",
        "synthetic-pass",
        "private-query",
    ):
        assert marker not in rendered
        assert marker not in repr(report)


@pytest.mark.parametrize(
    ("invalid", "detail"),
    [
        pytest.param(b"private-marker = 1\nprivate-marker = 2", "invalid TOML", id="duplicate"),
        pytest.param(b"[private-marker]\n[private-marker]\n", "invalid TOML", id="table"),
        pytest.param(b"private-marker = [", "invalid TOML", id="truncated"),
        pytest.param(b"private-marker = \xff", "invalid UTF-8", id="encoding"),
        pytest.param(
            b"private-marker = " + b"[" * 4000 + b"]" * 4000,
            "TOML nested too deeply",
            id="nested",
        ),
    ],
)
async def test_doctor_and_start_mask_unreadable_toml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalid: bytes, detail: str
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    paths.config_file.parent.mkdir(parents=True)
    paths.config_file.write_bytes(invalid)
    await _assert_file_failure(
        paths, monkeypatch, f"failed to load config: {detail}", prefix="config parse failed: "
    )
    assert paths.config_file.read_bytes() == invalid


@pytest.mark.parametrize(
    ("line", "column", "suffix"),
    [(2, 4, " at line 2, column 4"), (2, "private-marker", ""), (False, 4, ""), (2, -1, "")],
)
def test_loader_only_uses_positive_integer_parser_positions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, line: object, column: object, suffix: str
) -> None:
    path = tmp_path / "config.toml"
    path.write_text("[private-marker]\n[private-marker]\n")
    with pytest.raises(tomllib.TOMLDecodeError) as parser:
        tomllib.loads(path.read_text())
    monkeypatch.setattr(parser.value, "lineno", line, raising=False)
    monkeypatch.setattr(parser.value, "colno", column, raising=False)
    monkeypatch.setattr(tomllib, "load", Mock(side_effect=parser.value))
    with pytest.raises(ConfigFailure) as caught:
        load_toml(path)
    assert caught.value.message == "failed to load config: invalid TOML" + suffix
    assert caught.value.__context__ is caught.value.__cause__ is None


async def test_doctor_and_start_identify_conflicting_members_without_values(tmp_path: Path) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    write_instance_config(paths.config_file)
    with paths.config_file.open("a") as config:
        config.write(
            '[[providers.deepseek.instances]]\nname = "search"\n'
            'interface = "web"\nendpoint = "search"\nenabled = true\n'
            "[[providers.deepseek.credentials]]\n"
            'api_url="https://api.deepseek.com"\napi_key_env="OTHER"\nmax_concurrency=1\n'
        )
    env = {environment_name(): "private-marker", "OTHER": "private-marker"}
    report = await run_doctor(paths, environ=env)
    assert report.exit_code == 1
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(load_toml(paths.config_file), builtin_definitions(), env)
    for message in (report.checks[0].message, str(caught.value)):
        for expected in (
            "providers.primary.credentials[0]",
            "providers.deepseek.credentials[0]",
            "max_concurrency",
        ):
            assert expected in message
        assert "private-marker" not in message
    assert (await run_doctor(paths, environ={**env, "OTHER": "distinct"})).exit_code == 0


@pytest.mark.parametrize(
    ("settings", "location"),
    [
        ("[providers.tavily.web]", "[[providers.tavily.instances]]"),
        ("[providers.primary.web]", "[[providers.primary.instances]]"),
        ("[search_agent]", "[[providers.antigravity.instances]]"),
        (
            '[[providers.tavily.instances]]\nname = "search"\n'
            'interface = "web"\nendpoint = "search"\nenabled = true\n',
            "providers.tavily.credentials",
        ),
        ('[fetch]\norder = ["private-marker"]', "fetch.order[0]"),
        (
            '[fetch]\norder = [{provider = "open_websearch", instance = "private-marker"}]',
            "fetch.order[0].instance",
        ),
        (
            '[fetch]\norder = [{provider = "open_websearch", instance = "search"}]',
            "fetch.order[0].instance",
        ),
        (
            '[fetch]\norder = [{provider = "open_websearch", instance = "disabled"}]',
            "fetch.order[0].instance",
        ),
        (
            '[[fetch_llm.judge.providers]]\nprovider = "primary"\ninstance = "private-marker"',
            "fetch_llm.judge.providers[0]",
        ),
        (
            "[providers.unpaywall]\n"
            'credentials = [{contact_email_env = "CONTACT"}]\n'
            '[[providers.unpaywall.instances]]\nname = "doi"\n'
            'interface = "resolve"\nendpoint = "doi"\nenabled = true\n'
            '[[providers.unpaywall.instances]]\nname = "private-marker"\n'
            'interface = "resolve"\nendpoint = "doi"\nenabled = true\n',
            "providers.unpaywall.instances[1]",
        ),
    ],
)
async def test_invalid_instances_match_startup_without_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settings: str, location: str
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    write_instance_config(paths.config_file)
    with paths.config_file.open("a") as target:
        target.write(
            "[providers.open_websearch]\ncredentials = [{}]\n"
            '[[providers.open_websearch.instances]]\nname = "search"\n'
            'interface = "web"\nendpoint = "search"\nenabled = true\n'
            '[[providers.open_websearch.instances]]\nname = "disabled"\n'
            'interface = "fetch"\nendpoint = "fetch_web"\nenabled = false\n' + settings
        )
    before = paths.config_file.read_bytes()
    env = {environment_name(): "private-marker", "CONTACT": "reader@example.org"}
    send = Mock(side_effect=AssertionError("unexpected health request"))
    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(load_toml(paths.config_file), builtin_definitions(), env)
    report = await run_doctor(paths, environ=env)
    assert report.exit_code == 1
    assert location in caught.value.message
    assert report.checks[0] == DoctorCheck(
        DoctorStatus.FAIL, f"configuration invalid: {caught.value.message}"
    )
    assert "private-marker" not in repr(report)
    assert all(check.status is DoctorStatus.INFO for check in report.checks[1:-3])
    assert report.checks[-3:] == tuple(
        DoctorCheck(DoctorStatus.OK, f"directory is creatable: {path}")
        for path in (paths.socket_file.parent, paths.results_dir, paths.logs_dir)
    )
    assert paths.config_file.read_bytes() == before
    send.assert_not_called()
