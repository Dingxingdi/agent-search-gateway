"""The first startup error must be the first issue reported by doctor."""

import tomllib
from pathlib import Path

import pytest

from agent_search_gateway.config.resolve import collect_config, resolve_config
from agent_search_gateway.daemon.server import ForegroundDaemon
from agent_search_gateway.doctor import DoctorStatus, run_doctor
from agent_search_gateway.errors import ConfigFailure, ErrorCode
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.storage.paths import RuntimePaths
from tests.support.instance_config import EXAMPLE_ENV, EXAMPLE_TOML


async def _failures(tmp_path: Path, source: str) -> list[str]:
    paths = RuntimePaths.from_home(tmp_path)
    paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    paths.config_file.write_text(source)
    report = await run_doctor(paths, environ=EXAMPLE_ENV)
    assert report.exit_code == 1
    failures = [
        check.message.removeprefix("configuration invalid: ")
        for check in report.checks
        if check.status is DoctorStatus.FAIL
    ]
    result = collect_config(tomllib.loads(source), builtin_definitions(), EXAMPLE_ENV)
    assert result.config is None
    assert [issue.message for issue in result.issues] == failures
    daemon = ForegroundDaemon(paths, environ=EXAMPLE_ENV)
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
