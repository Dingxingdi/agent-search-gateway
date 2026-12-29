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
