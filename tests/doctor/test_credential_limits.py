from io import StringIO
from pathlib import Path

import pytest

from agent_search_gateway.config import load_toml
from agent_search_gateway.doctor import DoctorStatus, render_doctor
from agent_search_gateway.doctor import checks as doctor
from agent_search_gateway.doctor.checks import run_doctor
from agent_search_gateway.storage.paths import RuntimePaths
from tests.doctor._support import environment_name, write_instance_config
from tests.support.agent_cli import fake_agent_path


@pytest.mark.parametrize("invalid", [False, True])
async def test_verbose_preserves_valid_inactive_and_partial_declarations(
    tmp_path: Path, invalid: bool
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    write_instance_config(paths.config_file)
    with paths.config_file.open("a") as target:
        target.write(
            "[providers.antigravity]\n"
            'credential_strategy = "fill_first"\n'
            "[[providers.antigravity.credentials]]\n"
            'command = "private-command"\npass_env = ["PRIVATE_ENV"]\n'
            "max_concurrency = 3\nmin_interval_seconds = 0.125\n"
        )
        if invalid:
            target.write(
                "[[providers.antigravity.credentials]]\nmax_concurrency = 0\n"
                '[[providers.antigravity.instances]]\nname = "broken"\n'
                'interface = "invalid"\nenabled = false\n'
            )
        target.write(
            "[[providers.antigravity.credentials]]\n"
            "rate_limits = [{requests = 5, period_seconds = 12}]\n"
            '[[providers.antigravity.instances]]\nname = "off\\nline"\n'
            'interface = "web"\nenabled = false\n'
            '[[providers.context_dev.instances]]\nname = "web_search"\n'
            'interface = "web"\nendpoint = "search"\nenabled = false\n'
            "[[providers.context_dev.credentials]]\nmax_concurrency = 4\n"
        )
    report = await run_doctor(
        paths, environ={environment_name(): "private-value", "PRIVATE_ENV": "secret", "PATH": ""}
    )
    assert report.exit_code == int(invalid)
    output = StringIO()
    render_doctor(report, output, verbose=True)
    details = output.getvalue()
    assert "[info] providers.primary.instances[1]: name=doctor-web, enabled=true" in details
    assert "providers.antigravity: credential_strategy=fill_first (inactive)" in details
    index = int(invalid)
    assert (
        f"[info] providers.antigravity.instances[{index}]: "
        r"name=off\nline, enabled=false, interface=web"
    ) in details.splitlines()
    assert (
        "[info] providers.context_dev.instances[0]: name=web_search, enabled=false, "
        "interface=web, endpoint=search"
    ) in details.splitlines()
    assert "[info] providers.context_dev.credentials[0]: max_concurrency=4" in details
    assert "[ok] providers.context_dev" not in details
    assert "[ok] providers.antigravity" not in details
    assert "providers.antigravity.credentials[0]: max_concurrency=3" in details
    assert "min_interval_seconds=0.125 (inactive)" in details
    assert (
        f"providers.antigravity.credentials[{index + 1}]: max_concurrency=unlimited, "
        "rate_limits=[5 requests/12.0s]"
    ) in details
    if invalid:
        assert "providers.antigravity.credentials[1].max_concurrency" in details
        assert "[info] providers.antigravity.credentials[1]" not in details
        assert "[info] providers.antigravity.instances[0]" not in details
    for marker in ("private-command", "PRIVATE_ENV", "secret", "private-value", "test-model"):
        assert marker not in details
        assert marker not in repr(report)


async def test_doctor_reports_configured_and_unlimited_credential_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    write_instance_config(paths.config_file)
    data = load_toml(paths.config_file)
    providers = data["providers"]
    assert isinstance(providers, dict)
    members = providers["primary"]["credentials"]
    members.append(dict(members[0], api_key_env="OTHER"))
    members[0].update(
        {
            "max_concurrency": 2,
            "rate_limits": [
                {"requests": 3, "period_seconds": 2},
                {"requests": 10, "period_seconds": 60},
            ],
            "min_interval_seconds": 0.5,
        }
    )
    monkeypatch.setattr(doctor, "load_toml", lambda path: data)

    report = await run_doctor(
        paths, environ={environment_name(): "present", "OTHER": "independent"}
    )

    assert report.exit_code == 0
    details = [check.message for check in report.checks if check.status is DoctorStatus.INFO]
    assert (
        "providers.primary.credentials[0]: max_concurrency=2, "
        "rate_limits=[3 requests/2.0s, 10 requests/60.0s], min_interval_seconds=0.5"
    ) in details
    assert (
        "providers.primary.credentials[1]: max_concurrency=unlimited, "
        "rate_limits=none, min_interval_seconds=none"
    ) in details


@pytest.mark.parametrize("provider", ["arxiv", "antigravity"])
@pytest.mark.parametrize("field", ["max_concurrency", "requests"])
async def test_doctor_bounds_oversized_credential_counts(
    tmp_path: Path, provider: str, field: str
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    write_instance_config(paths.config_file)
    huge = "0x" + "f" * 3600
    capacity = huge if field == "max_concurrency" else "2"
    requests = huge if field == "requests" else "3"
    instance = (
        'interface = "academic"\nendpoint = "query"' if provider == "arxiv" else 'interface = "web"'
    )
    with paths.config_file.open("a", encoding="utf-8") as target:
        target.write(
            f"\n[[providers.{provider}.instances]]\n"
            f'name = "sample"\nenabled = true\n{instance}\n'
            f"[[providers.{provider}.credentials]]\n"
            f"max_concurrency = {capacity}\n"
            f"rate_limits = [{{ requests = {requests}, period_seconds = 2 }}]\n"
        )

    env = {environment_name(): "present", "PATH": fake_agent_path(tmp_path)}
    report = await run_doctor(paths, environ=env)

    assert report.exit_code == 0
    shown_capacity = "<too large to display>" if field == "max_concurrency" else "2"
    shown_requests = "<too large to display>" if field == "requests" else "3"
    expected = (
        f"providers.{provider}.credentials[0]: max_concurrency={shown_capacity}, "
        f"rate_limits=[{shown_requests} requests/2.0s], min_interval_seconds=none"
    )
    details = [check.message for check in report.checks if check.status is DoctorStatus.INFO]
    assert expected in details


@pytest.mark.parametrize("enabled", [True, False])
def test_member_limits_collect_explicit_fields_in_order(enabled: bool) -> None:
    import tomllib

    from agent_search_gateway.config.resolve import collect_config
    from agent_search_gateway.providers.native.registry import builtin_definitions
    from tests.support.instance_config import EXAMPLE_ENV, EXAMPLE_TOML

    data = tomllib.loads(EXAMPLE_TOML)
    data["providers"]["deepseek"] = {
        "instances": [{"name": "a", "endpoint": "search", "interface": "web", "enabled": enabled}],
        "credential_strategy": "PRIVATE",
        "use_proxy": 1,
        "credentials": [
            {
                "min_interval_seconds": float("inf"),
                "api_url": "PRIVATE",
                "PRIVATE": 0,
                "max_concurrency": False,
                "rate_limits": [
                    False,
                    {"period_seconds": 10**400, "requests": False},
                    {"PRIVATE": 1, "SECOND_PRIVATE": 2},
                    {"requests": 0},
                ],
                "api_key_env": "   ",
            },
            {"api_key_env": "TAVILY_KEY", "api_url": "https://two.test", "rate_limits": {}},
        ],
    }
    result = collect_config(data, builtin_definitions(), EXAMPLE_ENV)
    assert result.config is None
    p = "providers.deepseek"
    m = f"{p}.credentials[0]"
    assert [i.path for i in result.issues] == [
        f"{p}.credential_strategy",
        f"{p}.use_proxy",
        f"{m}.min_interval_seconds",
        f"{m}.api_url",
        m,
        f"{m}.max_concurrency",
        f"{m}.rate_limits[0]",
        f"{m}.rate_limits[1].period_seconds",
        f"{m}.rate_limits[1].requests",
        f"{m}.rate_limits[2]",
        f"{m}.rate_limits[2]",
        f"{m}.rate_limits[2].requests",
        f"{m}.rate_limits[2].period_seconds",
        f"{m}.rate_limits[3].requests",
        f"{m}.rate_limits[3].period_seconds",
        f"{m}.api_key_env",
        f"{p}.credentials[1].rate_limits",
    ]
    assert "PRIVATE" not in repr(result)
