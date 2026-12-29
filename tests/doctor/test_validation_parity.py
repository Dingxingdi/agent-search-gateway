"""The first startup error must be the first issue reported by doctor."""

import asyncio
import tomllib
from functools import partial
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
import pytest

from agent_search_gateway.cli.commands import run_command
from agent_search_gateway.cli.parser import build_parser
from agent_search_gateway.config.resolve import collect_config, resolve_config
from agent_search_gateway.daemon import server
from agent_search_gateway.daemon.server import ForegroundDaemon
from agent_search_gateway.doctor import DoctorCheck, DoctorStatus, checks, run_doctor
from agent_search_gateway.doctor.filesystem import probe_directory_writable
from agent_search_gateway.errors import ConfigFailure, ErrorCode
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime import Runtime
from agent_search_gateway.storage.paths import RuntimePaths
from tests.support.agent_cli import fake_agent_path
from tests.support.instance_config import EXAMPLE_ENV, EXAMPLE_TOML

_DISK_CONFIG = """
[providers.local]
type = "llm"
use_proxy = false
credentials = [
    {api_url = "https://first.test", api_key_env = "POST_KEY"},
    {api_url = "https://second.test", api_key_env = "SECOND_KEY"},
]
instances = [
    {name="A", interface="processing", protocol="openai", endpoint="responses", model="ok"},
    {name="B", interface="processing", protocol="openai", endpoint="responses", model="other"},
]

[providers.zenrows]
use_proxy = false
credentials = [{api_url="https://zen.test", api_key_env="ZEN_KEY"}]
instances = [{name="page", interface="fetch", endpoint="fetch"}]

[providers.context_dev]
use_proxy = false
credentials = [{api_url="https://context.test", api_key_env="CONTEXT_KEY"}]
instances = [{name="web_search", interface="web", endpoint="search", enabled=true}]

[providers.antigravity]
credentials = [{}, {command="./bin/agy"}]
instances = [
    {name="papers", interface="academic", model="chosen"},
    {name="article", interface="fetch"},
]

[fetch]
order = [
    {provider="zenrows", instance="page"},
    {provider="antigravity", instance="article"},
]

[fetch_llm]
providers = [{provider="local", instance="A"}]

[retry]
request_timeout_seconds = 5
"""

# Each edit fixes only the first remaining shared failure in validation order.
_REPAIRS = (
    ('endpoint="scrape"', 'endpoint="fetch"', "providers.zenrows.instances[0].endpoint"),
    ("request_timout_seconds", "request_timeout_seconds", "retry"),
    ("enabled=123", "enabled=true", "providers.context_dev.instances[0].enabled"),
    (
        'endpoint="responses"}',
        'endpoint="responses", model="other"}',
        "providers.local.instances[1].model",
    ),
    ('instance="absent"', 'instance="article"', "fetch.order[1].instance"),
    ('instance="missing"', 'instance="A"', "fetch_llm.providers[0]"),
    ("NOT_SET", "SECOND_KEY", "providers.local.credentials[1].api_key_env"),
    ("./private-entry", "./bin/agy", "providers.antigravity.credentials[1].command"),
)


def _disk_environment(home: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    monkeypatch.chdir(home)
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    return {
        "HOME": str(home),
        "PATH": fake_agent_path(home),
        "POST_KEY": "synthetic-post",
        "SECOND_KEY": "synthetic-second",
        "ZEN_KEY": "synthetic-zen",
        "CONTEXT_KEY": "synthetic-context",
    }


async def test_one_pass_reports_only_independent_causes_in_source_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = RuntimePaths(tmp_path / "config.toml", tmp_path / "s", tmp_path / "results")
    env = _disk_environment(tmp_path, monkeypatch)
    source = _DISK_CONFIG
    for broken, fixed, _ in _REPAIRS:
        assert source.count(fixed) == 1
        source = source.replace(fixed, broken)
    probes: list[Path] = []
    blocked = True

    def probe(path: Path) -> DoctorCheck:
        probes.append(path)
        if blocked and path == paths.results_dir:
            return DoctorCheck(DoctorStatus.FAIL, "directory probe write failed: permission denied")
        return probe_directory_writable(path)

    async def check(*args: str) -> list[str]:
        before = paths.config_file.read_bytes()
        stdout, stderr = StringIO(), StringIO()
        code = await run_command(
            build_parser().parse_args(["doctor", *args]),
            paths,
            environ=env,
            doctor_runner=partial(run_doctor, directory_probe=probe),
            stdout=stdout,
            stderr=stderr,
        )
        assert paths.config_file.read_bytes() == before
        assert stderr.getvalue() == ""
        assert probes == [paths.socket_file.parent, paths.results_dir, paths.logs_dir]
        probes.clear()
        lines = stdout.getvalue().splitlines()
        failures = [line.removeprefix("[fail] ") for line in lines if line.startswith("[fail] ")]
        assert code == int(bool(failures))
        count = len(failures)
        if count:
            noun = "check" if count == 1 else "checks"
            assert lines[-1] == f"[info] {count} {noun} failed"
        else:
            assert lines[-1] == "[ok] all checks passed"
        if not args:
            assert len(lines) == count + 1
        return failures

    with (
        patch.object(checks, "collect_config", wraps=collect_config) as collect,
        patch.object(server, "resolve_config", wraps=resolve_config) as resolve,
        patch.object(Runtime, "build", side_effect=AssertionError) as build,
        patch.object(checks, "_probe_open_websearch_health", side_effect=AssertionError) as health,
        patch.object(httpx.AsyncClient, "send", side_effect=AssertionError) as send,
        patch("subprocess.Popen", side_effect=AssertionError) as launch,
    ):
        for index, (broken, fixed, _) in enumerate(_REPAIRS):
            paths.config_file.write_text(source)
            failures = await check()
            assert await check("--verbose") == failures
            assert failures[-1] == "directory probe write failed: permission denied"
            shared = [msg.removeprefix("configuration invalid: ") for msg in failures[:-1]]
            assert [msg.split()[0].rstrip(":") for msg in shared] == [
                path for _, _, path in _REPAIRS[index:]
            ]
            if index == 0:
                assert 'must change from "scrape" to "fetch"' in shared[0]
                assert "request_timeout_seconds" in shared[1]
            before = paths.config_file.read_bytes()
            stdout, stderr = StringIO(), StringIO()
            daemon = ForegroundDaemon(paths, environ=env)
            async with asyncio.timeout(5):
                result = await run_command(
                    build_parser().parse_args(["start"]),
                    paths,
                    daemon_factory=Mock(return_value=daemon),
                    stdout=stdout,
                    stderr=stderr,
                )
            assert (result, stdout.getvalue(), stderr.getvalue()) == (1, "", shared[0] + "\n")
            assert paths.config_file.read_bytes() == before
            assert not daemon.ready.is_set() and daemon._runtime is None
            assert not paths.socket_file.exists() and not (tmp_path / ".s.lock").exists()
            assert collect.call_count == 2 * (index + 1) and resolve.call_count == index + 1
            source = source.replace(broken, fixed)

        assert source == _DISK_CONFIG
        paths.config_file.write_text(source)
        assert (
            await check()
            == await check("--verbose")
            == ["directory probe write failed: permission denied"]
        )
        blocked = False
        assert await check() == await check("--verbose") == []
        assert collect.call_count == 2 * (len(_REPAIRS) + 2)
        build.assert_not_called()
        health.assert_not_called()
        send.assert_not_called()
        launch.assert_not_called()


async def _failures(tmp_path: Path, source: str) -> list[str]:
    paths = RuntimePaths.from_home(tmp_path)
    paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    paths.config_file.write_text(source)
    env = {**EXAMPLE_ENV, "PATH": fake_agent_path(tmp_path)}
    report = await run_doctor(paths, environ=env)
    assert report.exit_code == 1
    failures = [
        check.message.removeprefix("configuration invalid: ")
        for check in report.checks
        if check.status is DoctorStatus.FAIL
    ]
    result = collect_config(tomllib.loads(source), builtin_definitions(), env)
    assert result.config is None
    assert [issue.message for issue in result.issues] == failures
    daemon = ForegroundDaemon(paths, environ=env)
    with pytest.raises(ConfigFailure) as failure:
        await daemon.start()
    assert failure.value.code is ErrorCode.CONFIG_ERROR
    assert failure.value.message == failures[0]
    assert not paths.socket_file.exists()
    return failures


async def test_retry_typo_never_falls_back_to_defaults(tmp_path: Path) -> None:
    failures = await _failures(
        tmp_path,
        EXAMPLE_TOML
        + '\n[retry]\nrequest_timout_seconds = "private-marker"\n'
        + "[input_limits]\nagent_prompt_bytes = false\n",
    )
    assert "retry" in failures[0] and "request_timeout_seconds" in failures[0]
    assert len(failures) == 2 and "input_limits.agent_prompt_bytes" in failures[1]
    assert "request_timout_seconds" not in repr(failures)
    assert "private-marker" not in repr(failures)

    config = resolve_config(tomllib.loads(EXAMPLE_TOML), builtin_definitions(), EXAMPLE_ENV)
    assert config.retry.max_attempts == 3
    assert config.retry.base_delay_seconds == 0.25
    assert config.retry.max_delay_seconds == 2.0
    assert config.retry.request_timeout_seconds == 30.0
    assert config.input_limits.llm_request_body_bytes == 131072
    assert config.input_limits.agent_prompt_bytes == 98304


async def test_removed_roots_precede_unknowns_without_duplicate_reports(tmp_path: Path) -> None:
    failures = await _failures(
        tmp_path,
        EXAMPLE_TOML
        + "\n[PRIVATE_ROOT]\n[web_providers]\n[agent_providers]\n[ANOTHER_PRIVATE_ROOT]\n"
        + "[retry]\nPRIVATE_RETRY = 0\nSECOND_PRIVATE_RETRY = 0\n"
        + "[input_limits]\nPRIVATE_LIMIT = 0\n",
    )
    assert "web_providers" in failures[0] and "fetch.order" in failures[0]
    assert "agent_providers" in failures[0] and "providers.antigravity" in failures[0]
    assert len(failures) == 6
    for message in failures[1:3]:
        assert "root" in message and "providers" in message and "fetch_llm" in message
    for message in failures[3:5]:
        assert "retry" in message and "max_attempts" in message
    assert "input_limits" in failures[5] and "llm_request_body_bytes" in failures[5]
    assert "PRIVATE" not in repr(failures)


async def test_provider_migrations_precede_root_and_global_errors(tmp_path: Path) -> None:
    failures = await _failures(
        tmp_path,
        EXAMPLE_TOML
        + """
        [retry]
        request_timout_seconds = 1
        [PRIVATE_ROOT]
        [providers.legacy]
        type = "llm"
        protocol = "openai"
        PRIVATE_KEY = 2
        [providers.deepseek]
        api_key = "PRIVATE"
        [providers.linkup.web]
        """,
    )
    assert [message.split()[0] for message in failures] == [
        "providers.legacy.protocol",
        "providers.deepseek.api_key",
        "providers.linkup.web",
        "root",
        "retry",
        "providers.legacy",
    ]
    assert "PRIVATE" not in repr(failures)


async def test_invalid_table_skips_only_its_own_children(tmp_path: Path) -> None:
    failures = await _failures(tmp_path, "retry = false\ninput_limits = []\n" + EXAMPLE_TOML)
    assert failures == ["retry must be a table", "input_limits must be a table"]


@pytest.mark.parametrize("reverse", [False, True])
async def test_independent_bad_numbers_keep_declaration_order(
    tmp_path: Path, reverse: bool
) -> None:
    retry = {
        "max_attempts": "true",
        "base_delay_seconds": "nan",
        "max_delay_seconds": "+inf",
        "request_timeout_seconds": "1" + "0" * 400,
    }
    limits = {"llm_request_body_bytes": "0", "agent_prompt_bytes": "-3"}
    tables = [("retry", retry), ("input_limits", limits)]
    if reverse:
        tables = [(key, dict(reversed(fields.items()))) for key, fields in reversed(tables)]
    source = EXAMPLE_TOML
    expected = []
    for table, fields in tables:
        source += f"\n[{table}]\n"
        for key, value in fields.items():
            source += f"{key} = {value}\n"
            expected.append(f"{table}.{key}")
    failures = await _failures(tmp_path, source)
    assert [message.split()[0] for message in failures] == expected
    assert "0" * 40 not in repr(failures)


async def test_invalid_row_does_not_renumber_later_instances(tmp_path: Path) -> None:
    failures = await _failures(
        tmp_path,
        EXAMPLE_TOML
        + """
        [providers.linkup]
        instances = [
            false,
            {name="held", endpoint="PRIVATE", interface="web", enabled=false},
            {name="held", endpoint="search", interface="web", enabled="false"},
        ]

        [providers.another]
        type = "llm"
        [[providers.another.instances]]
        name = "independent"
        interface = "web"
        protocol = "openai"
        endpoint = "messages"
        enabled = false
        """,
    )
    rows = "providers.linkup.instances"
    assert len(failures) == 5
    assert failures[0] == f"{rows}[0] must be a table"
    assert f"{rows}[1].endpoint" in failures[1] and "search" in failures[1]
    assert f"{rows}[2]" in failures[2] and f"{rows}[1]" in failures[2]
    assert f"{rows}[2].enabled" in failures[3]
    assert "providers.another.instances[0].protocol" in failures[4]
    assert "endpoint" in failures[4]
    assert "PRIVATE" not in repr(failures)


async def test_declaration_migrations_explain_only_their_own_fields(tmp_path: Path) -> None:
    failures = await _failures(
        tmp_path,
        EXAMPLE_TOML
        + """
        [providers.legacy]
        type = "llm"
        protocol = "openai"
        [[providers.legacy.instances]]
        api_endpoint = "PRIVATE"
        interface = "PRIVATE"
        name = "  "
        enabled = false
        credential_strategy = "PRIVATE"
        PRIVATE_KEY = true
        SECOND_PRIVATE_KEY = true
        """,
    )
    row = "providers.legacy.instances[0]"
    assert len(failures) == 7
    assert "providers.legacy.protocol was removed" in failures[0]
    assert f"{row}.api_endpoint was removed" in failures[1]
    assert f"{row}.credential_strategy belongs in providers.legacy" in failures[2]
    assert any(f"{row}.name" in message for message in failures)
    assert any(f"{row}.interface" in message for message in failures)
    assert sum("unknown config key" in message for message in failures) == 2
    assert "PRIVATE" not in repr(failures)


async def test_disabled_rows_still_validate_explicit_values(tmp_path: Path) -> None:
    oversized = "x" * 65536
    failures = await _failures(
        tmp_path,
        EXAMPLE_TOML
        + f"""
        [providers.brave]
        type = "llm"

        [[providers.linkup.instances]]
        name = "one"
        endpoint = "fetch"
        interface = "web"
        enabled = false
        extra_body = false

        [[providers.linkup.instances]]
        name = "two"
        endpoint = "search"
        interface = "web"
        enabled = false
        extra_body.q = "PRIVATE"

        [[providers.antigravity.instances]]
        name = "more"
        interface = "processing"
        model = "--PRIVATE"
        enabled = false

        [[providers.scrapingant.instances]]
        name = "huge"
        interface = "fetch"
        endpoint = "markdown"
        enabled = false
        extra_body.option = "{oversized}"
        """,
    )
    assert "providers.brave is reserved" in failures[0]
    assert len(failures) == 7
    assert any("linkup.instances[0].interface must be one of fetch" in s for s in failures)
    assert any("linkup.instances[0].extra_body" in s for s in failures)
    assert any("linkup.instances[1].extra_body" in s for s in failures)
    assert any("antigravity.instances[1].interface" in s for s in failures)
    assert any("antigravity.instances[1].model" in s for s in failures)
    assert any("scrapingant.instances[0].extra_body" in s for s in failures)
    assert "PRIVATE" not in repr(failures)
    assert "x" * 40 not in repr(failures)


async def test_invalid_identity_suppresses_only_its_dependent_reference(tmp_path: Path) -> None:
    source = (
        EXAMPLE_TOML.replace('endpoint = "extract"', 'endpoint = "PRIVATE"', 1)
        .replace('instance = "advanced"', 'instance = "missing"')
        .replace('instance = "processor"', 'instance = "missing"')
    )
    failures = await _failures(
        tmp_path, source + '\n[fetch_llm.safety]\nprovider_strategy = "PRIVATE"\n'
    )
    assert [message.split()[0] for message in failures] == [
        "providers.tavily.instances[2].endpoint",
        "fetch.order[2].instance",
        "fetch_llm.providers[0]",
        "fetch_llm.safety.provider_strategy",
    ]
    assert "PRIVATE" not in repr(failures)


async def test_bad_reference_parents_skip_only_dependent_targets(tmp_path: Path) -> None:
    failures = await _failures(
        tmp_path,
        """
        providers = false
        [fetch]
        order = [
            {provider="local", instance="missing"},
            {provider="local"},
            {provider=false, instance=0, PRIVATE="PRIVATE"},
            {provider="local", PRIVATE="PRIVATE"},
        ]
        PRIVATE = 1
        [fetch_llm]
        providers = [{provider="local", instance="missing"}]
        judge = 1
        content_clean.providers = {}
        """,
    )
    assert [message.split()[0] for message in failures] == [
        "providers",
        "fetch.order[2].provider",
        "fetch.order[2].instance",
        "fetch.order[2]",
        "fetch.order[3]",
        "fetch",
        "fetch_llm.judge",
        "fetch_llm.content_clean.providers",
    ]
    assert "PRIVATE" not in repr(failures)


async def test_invalid_fetch_tables_do_not_imply_empty_pools(tmp_path: Path) -> None:
    source = "fetch = false\nfetch_llm = false\n" + EXAMPLE_TOML.split("[fetch]")[0]
    failures = await _failures(tmp_path, source)
    assert failures == ["fetch must be a table", "fetch_llm must be a table"]


async def test_independent_member_failures_keep_their_declared_indices(tmp_path: Path) -> None:
    failures = await _failures(
        tmp_path,
        EXAMPLE_TOML
        + """
        [providers.deepseek]
        instances = [{name="a", endpoint="search", interface="web"}]
        credentials = [
            false,
        {api_url="https://a",rate_limits=[{requests=true,period_seconds=2}],api_key_env="MISSING"},
            {api_url="PRIVATE", api_key_env="TAVILY_KEY"},
        ]

        [providers.crossref]
        instances = [{name="b", endpoint="works", interface="academic"}]
        credentials = [{contact_email_env="PRIVATE@example.test"}]
        """,
    )
    members = "providers.deepseek.credentials"
    assert failures == [
        f"{members}[0] must be a table",
        f"{members}[1].rate_limits[0].requests must be a positive integer",
        f"{members}[1].api_key_env: environment variable MISSING is required",
        f"{members}[2].api_url must be a non-empty HTTP(S) URL",
        "providers.crossref.credentials[0].contact_email_env: environment variable is required",
    ]


def test_only_active_members_need_credentials_and_explicit_references() -> None:
    data = tomllib.loads(EXAMPLE_TOML)
    providers = data["providers"]
    providers["semantic_scholar"] = {
        "instances": [{"name": "a", "endpoint": "paper_search", "interface": "academic"}],
        "credentials": [{}, {"api_key_env": "EMPTY"}],
    }
    providers["unpaywall"] = {
        "instances": [{"name": "b", "endpoint": "doi", "interface": "resolve"}],
        "credentials": [{}, {"contact_email_env": "EMPTY"}],
    }
    providers["tinyfish"] = {
        "instances": [{"name": "c", "endpoint": "search", "interface": "web"}],
        "credentials": [{}, {}],
    }
    providers["deepseek"] = {
        "instances": [{"name": "d", "endpoint": "search", "interface": "web"}],
    }
    catalog = builtin_definitions()
    result = collect_config(data, catalog, {**EXAMPLE_ENV, "EMPTY": ""})
    assert [issue.path for issue in result.issues] == [
        "providers.semantic_scholar.credentials[1].api_key_env",
        "providers.unpaywall.credentials[0].contact_email_env",
        "providers.unpaywall.credentials[1].contact_email_env",
        "providers.tinyfish.credentials[0].fetch_api_url",
        "providers.tinyfish.credentials[0].search_api_url",
        "providers.tinyfish.credentials[0].api_key_env",
        "providers.tinyfish.credentials[1].fetch_api_url",
        "providers.tinyfish.credentials[1].search_api_url",
        "providers.tinyfish.credentials[1].api_key_env",
        "providers.deepseek.credentials",
    ]
    for name in ("semantic_scholar", "unpaywall", "tinyfish", "deepseek"):
        providers[name]["instances"][0]["enabled"] = False
    resolved = resolve_config(data, catalog, EXAMPLE_ENV)
    assert all(not provider.credentials for provider in resolved.providers[-4:])


@pytest.mark.parametrize("enabled", [True, False, "invalid"])
def test_invalid_row_keeps_independently_known_http_requirements(enabled: bool | str) -> None:
    data = tomllib.loads(EXAMPLE_TOML)
    data["providers"]["deepseek"] = {
        "use_proxy": False,
        "instances": [
            {
                "name": "search",
                "endpoint": "search",
                "interface": "web",
                "extra_body": False,
                "enabled": enabled,
            }
        ],
        "credentials": [{"api_url": "https://a", "api_key_env": "MISSING"}],
    }
    result = collect_config(data, builtin_definitions(), EXAMPLE_ENV)
    assert result.config is None
    row = "providers.deepseek.instances[0]"
    expected = [f"{row}.extra_body"]
    if enabled is True:
        expected.append("providers.deepseek.credentials[0].api_key_env")
    elif enabled == "invalid":
        expected.insert(0, f"{row}.enabled")
    assert [issue.path for issue in result.issues] == expected
    assert result.targets.http_modes == ((True, False) if enabled is True else (True,))


def test_dependency_targets_require_a_known_active_http_mode() -> None:
    data = tomllib.loads(EXAMPLE_TOML)
    providers = data["providers"]
    for name in ("tavily", "valyu", "jina", "openai_main"):
        providers[name]["use_proxy"] = False
    providers["deepseek"] = {"use_proxy": True}
    catalog = builtin_definitions()
    result = collect_config(data, catalog, EXAMPLE_ENV)
    assert result.config is not None
    assert result.targets.http_modes == (False,)

    providers["openai_main"]["use_proxy"] = True
    providers["openai_main"]["credentials"] = []
    result = collect_config(data, catalog, EXAMPLE_ENV)
    assert result.config is None
    assert result.targets.http_modes == (False, True)
    providers["openai_main"]["use_proxy"] = "PRIVATE"
    assert collect_config(data, catalog, EXAMPLE_ENV).targets.http_modes == (False,)


async def test_invalid_member_locations_are_explained_once(tmp_path: Path) -> None:
    failures = await _failures(
        tmp_path,
        EXAMPLE_TOML
        + """
        [providers.apify]
        [[providers.apify.credentials]]
        credential_strategy = "PRIVATE"
        fetch_api_url = "https://PRIVATE.test/#bad"
        search_api_url = "https://PRIVATE.test/#bad"
        api_key_env = "NOT_SET"
        """,
    )
    member = "providers.apify.credentials[0]"
    assert failures == [
        f"{member}.credential_strategy belongs in providers.apify.",
        f"{member}.fetch_api_url is invalid",
        f"{member}.search_api_url is invalid",
    ]


@pytest.mark.parametrize(
    ("key", "email"),
    [
        ("api_key_env", "contact_email_env"),
        ("api_key", "contact_email"),
        ("secret", "contact_email"),
    ],
)
async def test_misplaced_references_do_not_create_missing_member_errors(
    tmp_path: Path, key: str, email: str
) -> None:
    failures = await _failures(
        tmp_path,
        EXAMPLE_TOML
        + f"""
        [providers.openalex]
        instances = [{{name="a", endpoint="works", interface="academic"}}]
        {key} = "PRIVATE"
        credentials = [{{}}, {{contact_email_env="MISSING"}}]

        [providers.unpaywall]
        instances = [{{name="b", endpoint="doi", interface="resolve"}}]
        {email} = "PRIVATE"
        credentials = [{{}}]
        """,
    )
    assert [message.split()[0] for message in failures] == [
        f"providers.openalex.{key}",
        f"providers.unpaywall.{email}",
        "providers.openalex.credentials[1].contact_email_env:",
    ]
    assert "PRIVATE" not in repr(failures)


async def test_legacy_member_references_only_explain_their_own_missing_values(
    tmp_path: Path,
) -> None:
    failures = await _failures(
        tmp_path,
        EXAMPLE_TOML
        + """
        [providers.openalex]
        instances = [{name="a", endpoint="works", interface="academic"}]
        credentials = [{api_key="PRIVATE"}, {secret="PRIVATE", api_key_env="MISSING"}, {}]

        [providers.unpaywall]
        instances = [{name="b", endpoint="doi", interface="resolve"}]
        credentials = [{contact_email="PRIVATE"}, {}]
        """,
    )
    keys = "providers.openalex.credentials"
    contacts = "providers.unpaywall.credentials"
    assert [message.split()[0] for message in failures] == [
        f"{keys}[0].api_key",
        f"{keys}[1].secret",
        f"{contacts}[0].contact_email",
        f"{keys}[1].api_key_env:",
        f"{keys}[2]",
        f"{contacts}[1]",
    ]
    assert "api_key_env" in failures[0] and "api_key_env" in failures[1]
    assert "contact_email_env" in failures[2]
    assert "PRIVATE" not in repr(failures)
