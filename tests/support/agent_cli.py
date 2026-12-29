"""Executable fake harnesses for offline process and socket acceptance tests."""

import asyncio
import json
import sys
import textwrap
from dataclasses import dataclass
from pathlib import Path


def write_fake_cli(directory: Path, body: str, *, name: str = "agy") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / name
    target.write_text(
        f"#!{sys.executable}\n"
        "import json, os, signal, subprocess, sys, time\nfrom pathlib import Path\n"
        + textwrap.dedent(body),
        encoding="utf-8",
    )
    target.chmod(0o700)
    return target


def fake_agent_path(home: Path) -> str:
    """Supply only a test-owned default entry to configuration and startup checks."""
    command = write_fake_cli(home / "bin", 'raise AssertionError("unexpected Agent launch")')
    return str(command.parent)


async def wait_for_json(path: Path) -> dict[str, object]:
    last_error: FileNotFoundError | json.JSONDecodeError | None = None
    try:
        async with asyncio.timeout(3):
            while True:
                try:
                    value = json.loads(path.read_text())
                    break
                except (FileNotFoundError, json.JSONDecodeError) as exc:
                    # The child may have created the file but not finished writing it.
                    last_error = exc
                    await asyncio.sleep(0.005)
    except TimeoutError:
        if isinstance(last_error, json.JSONDecodeError):
            raise last_error from None
        raise
    assert isinstance(value, dict)
    return value


def process_is_alive(pid: int) -> bool:
    import os
    import subprocess

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    state = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    return bool(state) and not state.startswith("Z")


def force_cleanup(state: dict[str, object]) -> None:
    import os
    import signal
    from contextlib import suppress

    pid = state.get("pid")
    if isinstance(pid, int):
        with suppress(ProcessLookupError):
            os.killpg(pid, signal.SIGKILL)


def write_recording_cli(
    directory: Path, name: str, responses: dict[str, str], markers: tuple[str, ...]
) -> Path:
    """Record only launch options and marker presence, never prompt or environment values."""
    body = f"""
        directory = Path(__file__).parent
        model = sys.argv[-1] if "--model" in sys.argv else ""
        responses = {responses!r}
        flags = [k for k in {markers!r} if k in os.environ]

        def record(event):
            row = [event, os.getpid(), Path(__file__).name, sys.argv[5:], flags]
            with (directory / "events").open("a") as log:
                log.write(json.dumps(row) + "\\n")

        record("start")
        name = Path(__file__).name
        if (directory / ("hold-" + name)).exists():
            deadline = time.monotonic() + 10
            while not (directory / str(os.getpid())).exists():
                if time.monotonic() >= deadline:
                    raise TimeoutError("test did not release CLI")
                time.sleep(0.005)
        if (directory / ("fail-" + name)).exists():
            record("end")
            sys.exit(1)
        print(json.dumps({{"status": "SUCCESS", "response": responses[model]}}))
        record("end")
    """
    return write_fake_cli(directory, body, name=name)


@dataclass
class CLIEvent:
    kind: str
    pid: int
    command: str
    options: list[str]
    flags: list[str]


def read_cli_events(directory: Path) -> list[CLIEvent]:
    log = directory / "events"
    if not log.exists():
        return []
    return [CLIEvent(*json.loads(line)) for line in log.read_text().splitlines()]


async def wait_for_cli_start(directory: Path, number: int) -> CLIEvent:
    async with asyncio.timeout(4):
        while True:
            starts = [event for event in read_cli_events(directory) if event.kind == "start"]
            if len(starts) >= number:
                return starts[number - 1]
            await asyncio.sleep(0.005)
