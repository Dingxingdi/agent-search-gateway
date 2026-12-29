"""Protect process arguments echoed by an Agent without hiding ordinary stdout."""

import json
from io import StringIO
from pathlib import Path

import pytest

from agent_search_gateway.credentials.rate_limit import RateLimitWaitTimeout
from agent_search_gateway.errors import ExecutionFailure
from agent_search_gateway.observability import agent_model_context, configure_debug_logging
from agent_search_gateway.providers.agent.antigravity_cli import run_antigravity
from tests.support.agent_cli import write_fake_cli


@pytest.mark.parametrize(
    "style", ["repr", "json", "shell", "error", "success", "timeout", "command", "ordinary"]
)
async def test_agent_debug_preview_excludes_echoed_argv(tmp_path: Path, style: str) -> None:
    evidence = tmp_path / "stdout"
    command = write_fake_cli(
        tmp_path,
        f"""
        import shlex

        style = {style!r}
        if style == "repr":
            output = repr(sys.argv)
        elif style == "json":
            output = json.dumps(sys.argv)
        elif style == "shell":
            output = shlex.join(sys.argv)
        elif style in ("error", "timeout", "command"):
            message = {{
                "error": repr(sys.argv),
                "timeout": " ".join(sys.argv[5:7]),
                "command": "Cannot use " + sys.argv[0],
            }}[style]
            output = json.dumps({{"status": "ERROR", "error": {{"message": message}}}})
        else:
            response = repr(sys.argv) if style == "success" else "See --output-format"
            output = json.dumps({{"status": "SUCCESS", "response": response}})
        Path({str(evidence)!r}).write_text(output)
        sys.stdout.write(output)
        """,
    )
    stream = StringIO()
    log = tmp_path / "debug.log"
    session = configure_debug_logging(log, stderr=stream)
    try:
        work = run_antigravity(
            "configured-model",
            [{"role": "user", "content": "example query"}],
            provider_name="agent",
            command=str(command),
            timeout_seconds=5,
            pass_env=(),
            quota=None,
        )
        if style in ("success", "ordinary"):
            assert await work == json.loads(evidence.read_text())["response"]
        else:
            with pytest.raises(ExecutionFailure) as failure:
                await work
            invalid = style in ("repr", "json", "shell")
            expected = "invalid_json" if invalid else "terminal_status_failure"
            assert failure.value.reason == expected
            if failure.value.__cause__ is not None or failure.value.__context__ is not None:
                pytest.fail("Agent failure retained an exception chain", pytrace=False)
            for field in failure.value.diagnostics.values():
                text = getattr(field, "text", "")
                if str(command) in text or "--print-timeout" in text:
                    pytest.fail("Agent argument in failure diagnostics", pytrace=False)
    finally:
        session.close()

    for logged in (stream.getvalue(), log.read_text()):
        if str(command) in logged or "--print-timeout" in logged:
            pytest.fail("Agent argument in debug log", pytrace=False)
        assert "model=configured-model" in logged
        [preview] = [line for line in logged.splitlines() if "event=upstream_body_preview" in line]
        assert "example query" in preview
        assert f"response_body_bytes={evidence.stat().st_size}" in preview
        assert "response_preview_truncated=false" in preview
        if style == "ordinary":
            assert "See --output-format" in preview
        elif style == "command":
            assert "Cannot use <redacted>" in preview
        else:
            assert "response_body_preview=null" in preview


@pytest.mark.parametrize("reason", ["rate_limit_wait_timeout", "spawn_failure", "invalid_json"])
async def test_private_launch_discards_implicit_and_explicit_error_chains(
    tmp_path: Path, reason: str
) -> None:
    async def unavailable() -> float:
        raise RateLimitWaitTimeout(0.1) from OSError("sensitive-detail")

    command = tmp_path / "sensitive-command"
    if reason == "invalid_json":
        write_fake_cli(tmp_path, 'print("sensitive-output")', name=command.name)
    stream = StringIO()
    log = tmp_path / "debug.log"
    session = configure_debug_logging(log, stderr=stream)
    try:
        with agent_model_context(supplied=True), pytest.raises(ExecutionFailure) as caught:
            await run_antigravity(
                "sensitive-model",
                [{"role": "user", "content": "sensitive-prompt"}],
                provider_name="antigravity",
                command=str(command),
                timeout_seconds=5,
                pass_env=(),
                quota=None,
                acquire_rate_permit=unavailable if reason == "rate_limit_wait_timeout" else None,
            )
    finally:
        session.close()
    error = caught.value
    assert error.reason == reason
    if error.__cause__ is not None or error.__context__ is not None:
        pytest.fail("Private launch retained an exception chain", pytrace=False)
    for channel in (str(error), repr(error.diagnostics), stream.getvalue(), log.read_text()):
        if "sensitive-" in channel:
            pytest.fail("Leaked a private Agent setting", pytrace=False)
