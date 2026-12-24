from pathlib import Path

import pytest

from agent_search_gateway.config import load_toml
from agent_search_gateway.doctor import DoctorStatus
from agent_search_gateway.doctor import checks as doctor
from agent_search_gateway.doctor.checks import run_doctor
from agent_search_gateway.storage.paths import RuntimePaths
from tests.doctor._support import environment_name, write_instance_config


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
