"""Protect process arguments echoed by an Agent without hiding ordinary stdout."""

import json
from io import StringIO
from pathlib import Path

import pytest

from agent_search_gateway.errors import ExecutionFailure
from agent_search_gateway.observability import configure_debug_logging
from agent_search_gateway.providers.agent.antigravity_cli import run_antigravity
from tests.support.agent_cli import write_fake_cli


@pytest.mark.parametrize("style", ["repr", "json", "shell", "error", "success", "ordinary"])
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
        elif style == "error":
            output = json.dumps({{"status": "ERROR", "error": {{"message": repr(sys.argv)}}}})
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
            expected = "terminal_status_failure" if style == "error" else "invalid_json"
            assert failure.value.reason == expected
            assert str(command) not in repr(failure.value.diagnostics)
    finally:
        session.close()

    for logged in (stream.getvalue(), log.read_text()):
        assert str(command) not in logged and "--print-timeout" not in logged
        assert "model=configured-model" in logged
        [preview] = [line for line in logged.splitlines() if "event=upstream_body_preview" in line]
        assert "example query" in preview
        assert f"response_body_bytes={evidence.stat().st_size}" in preview
        assert "response_preview_truncated=false" in preview
        if style == "ordinary":
            assert "See --output-format" in preview
        else:
            assert "response_body_preview=null" in preview
