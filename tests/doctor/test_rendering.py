from functools import partial
from io import StringIO
from pathlib import Path
from unittest.mock import AsyncMock, Mock, call

import pytest

from agent_search_gateway.cli.commands import run_command
from agent_search_gateway.cli.parser import build_parser
from agent_search_gateway.config.loader import load_toml
from agent_search_gateway.config.resolve import collect_config
from agent_search_gateway.doctor import (
    DoctorCheck,
    DoctorReport,
    DoctorStatus,
    checks,
    probe_directory_writable,
    render_doctor,
    run_doctor,
)
from agent_search_gateway.runtime.preflight import prepare_local
from agent_search_gateway.storage.paths import RuntimePaths
from tests.doctor._support import environment_name, write_instance_config


def test_doctor_report_exit_code_and_rendering_are_deterministic() -> None:
    healthy = DoctorReport(
        (
            DoctorCheck(DoctorStatus.OK, "configuration valid"),
            DoctorCheck(DoctorStatus.INFO, "synthetic configuration note"),
        )
    )
    stream = StringIO()
    render_doctor(healthy, stream, verbose=True)

    assert healthy.exit_code == 0
    assert stream.getvalue().splitlines() == [
        "[ok] configuration valid",
        "[info] synthetic configuration note",
        "[ok] all checks passed",
    ]

    failing = DoctorReport(
        (
            DoctorCheck(DoctorStatus.OK, "first"),
            DoctorCheck(DoctorStatus.FAIL, "broken\nwith\ttabs"),
        )
    )
    stream = StringIO()
    render_doctor(failing, stream)

    assert failing.exit_code == 1
    assert stream.getvalue() == "[fail] broken with tabs\n[info] 1 check failed\n"
    assert len(stream.getvalue().splitlines()) == 2


def test_default_prints_only_failures_and_one_uncounted_summary() -> None:
    checks = (
        DoctorCheck(DoctorStatus.OK, "first"),
        DoctorCheck(DoctorStatus.FAIL, "second"),
        DoctorCheck(DoctorStatus.INFO, "third"),
        DoctorCheck(DoctorStatus.FAIL, "fourth"),
    )
    report = DoctorReport(checks)
    normal, verbose = StringIO(), StringIO()
    render_doctor(report, normal)
    assert normal.getvalue().splitlines() == [
        "[fail] second",
        "[fail] fourth",
        "[info] 2 checks failed",
    ]
    render_doctor(report, verbose, verbose=True)
    assert verbose.getvalue().splitlines() == [
        "[ok] first",
        "[fail] second",
        "[info] third",
        "[fail] fourth",
        "[info] 2 checks failed",
    ]
    assert report.checks == checks
    assert report.exit_code == 1
    healthy = DoctorReport(checks[::2])
    success = StringIO()
    render_doctor(healthy, success)
    assert success.getvalue() == "[ok] all checks passed\n"
    assert healthy.exit_code == 0


@pytest.mark.parametrize("healthy", [True, False])
async def test_verbose_changes_only_rendering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, healthy: bool
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    write_instance_config(paths.config_file)
    with paths.config_file.open("a") as target:
        target.write(
            '[[providers.open_websearch.instances]]\nname = "sample"\n'
            'interface = "web"\nendpoint = "search"\n'
            "[[providers.open_websearch.credentials]]\n"
        )
    load = Mock(wraps=load_toml)
    collect = Mock(wraps=collect_config)
    prepare = AsyncMock(wraps=prepare_local)
    directories = Mock(wraps=probe_directory_writable)
    status = DoctorStatus.OK if healthy else DoctorStatus.FAIL
    health = AsyncMock(return_value=DoctorCheck(status, "health result"))
    monkeypatch.setattr(checks, "load_toml", load)
    monkeypatch.setattr(checks, "collect_config", collect)
    monkeypatch.setattr(checks, "prepare_local", prepare)
    monkeypatch.setattr(checks, "_probe_open_websearch_health", health)
    parser = build_parser()
    for flags in ([], ["--verbose"]):
        stdout, stderr = StringIO(), StringIO()
        code = await run_command(
            parser.parse_args(["doctor", *flags]),
            paths,
            environ={environment_name(): "private-value"},
            doctor_runner=partial(run_doctor, directory_probe=directories),
            stdout=stdout,
            stderr=stderr,
        )
        assert code == int(not healthy)
        assert not stderr.getvalue()
        load.assert_called_once_with(paths.config_file)
        collect.assert_called_once()
        prepare.assert_awaited_once()
        assert directories.call_args_list == [
            call(paths.socket_file.parent),
            call(paths.results_dir),
            call(paths.logs_dir),
        ]
        health.assert_awaited_once_with("http://127.0.0.1:3210")
        for spy in (load, collect, prepare, directories, health):
            spy.reset_mock()
        lines = stdout.getvalue().splitlines()
        summary = "[ok] all checks passed" if healthy else "[info] 1 check failed"
        assert lines[-1] == summary
        assert lines.count(summary) == 1
        assert sum(line.startswith("[fail]") for line in lines) == code
        if flags:
            assert "[ok] configuration valid" in lines
            assert any("health result" in line for line in lines)
        else:
            assert len(lines) == 1 + code
