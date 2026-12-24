"""Command execution and exit codes for the local gateway."""

import argparse
import asyncio
import os
import signal
import sys
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Protocol, TextIO

from ..contracts.requests import Request
from ..contracts.results import ErrorResponse, Response, SuccessResponse
from ..daemon.protocol import send_request
from ..daemon.server import ForegroundDaemon
from ..daemon.socket_probe import SocketState
from ..daemon.status import StatusObservation, read_status
from ..doctor.checks import run_doctor
from ..doctor.report import DoctorReport, render_doctor
from ..errors import DaemonUnavailable, ErrorCode, GatewayError, ProtocolFailure
from ..observability import DebugLoggingSession, configure_debug_logging
from ..storage.paths import RuntimePaths
from .output import live_status, offline_status, write_text
from .parser import build_parser, request_from_args

EXIT_OK = 0
EXIT_ERROR = 1
_START_INSTRUCTION = "Start the daemon with: agent-search-gateway start"

SocketClient = Callable[[Path, Request], Awaitable[Response]]


class DaemonLike(Protocol):
    async def start(self) -> None: ...


DaemonFactory = Callable[..., DaemonLike]
LoggingConfigurer = Callable[..., DebugLoggingSession]
DoctorRunner = Callable[..., Awaitable[DoctorReport]]
StatusRunner = Callable[..., Awaitable[int]]


async def run_status(
    socket_file: Path,
    *,
    stdout: TextIO,
    status_reader: Callable[[Path], Awaitable[StatusObservation]] = read_status,
) -> int:
    observation = await status_reader(socket_file)
    result = observation.probe
    if result.state is SocketState.LIVE:
        stdout.write(live_status(observation.providers))
        return 0
    stdout.write(offline_status(result, socket_file))
    return EXIT_ERROR


async def run_command(
    args: argparse.Namespace,
    paths: RuntimePaths,
    *,
    client: SocketClient = send_request,
    daemon_factory: DaemonFactory = ForegroundDaemon,
    logging_configurer: LoggingConfigurer = configure_debug_logging,
    doctor_runner: DoctorRunner = run_doctor,
    status_runner: StatusRunner = run_status,
    environ: Mapping[str, str] | None = None,
    stdout: TextIO,
    stderr: TextIO,
) -> int:
    async def send() -> Response:
        request = request_from_args(args)
        response = await client(paths.socket_file, request)
        if isinstance(response, SuccessResponse) and args.command == "search":
            path = response.text
            if not Path(path).is_absolute() or not path.isprintable():
                raise ProtocolFailure(ErrorCode.PROTOCOL_ERROR, "Invalid daemon response")
        if (
            isinstance(response, ErrorResponse)
            and response.error is ErrorCode.BAD_REQUEST
            and (
                (args.command == "search" and args.providers is not None)
                or (args.command == "fetch" and args.options is not None)
            )
            and "asg status" not in response.message
        ):
            return ErrorResponse(
                response.error, f"{response.message} Use 'asg status' to check instance names."
            )
        return response

    return await _dispatch(
        args,
        paths,
        send,
        daemon_factory,
        logging_configurer,
        doctor_runner,
        status_runner,
        environ,
        stdout,
        stderr,
    )


async def _dispatch(
    args: argparse.Namespace,
    paths: RuntimePaths,
    send: Callable[[], Awaitable[Response]],
    daemon_factory: DaemonFactory,
    logging_configurer: LoggingConfigurer,
    doctor_runner: DoctorRunner,
    status_runner: StatusRunner,
    environ: Mapping[str, str] | None,
    stdout: TextIO,
    stderr: TextIO,
) -> int:
    if args.command == "start":
        loop = asyncio.get_running_loop()
        current_task = asyncio.current_task()
        terminated = False
        signal_handler_installed = False
        logging_session: DebugLoggingSession | None = None

        def cancel_for_sigterm() -> None:
            nonlocal terminated
            terminated = True
            if current_task is not None:
                current_task.cancel()

        try:
            if args.debug:
                logging_session = logging_configurer(paths.debug_log_file, stderr=stderr)
            daemon = daemon_factory(
                paths,
                debug=args.debug,
                logging_session=logging_session,
            )
            try:
                loop.add_signal_handler(signal.SIGTERM, cancel_for_sigterm)
                signal_handler_installed = True
            except (NotImplementedError, RuntimeError, ValueError):
                pass
            await daemon.start()
        except asyncio.CancelledError:
            if terminated:
                return 128 + signal.SIGTERM
            raise
        except GatewayError as exc:
            write_text(stderr, exc.message)
            return EXIT_ERROR
        finally:
            if signal_handler_installed:
                loop.remove_signal_handler(signal.SIGTERM)
            if logging_session is not None:
                logging_session.close()
        return EXIT_OK

    if args.command == "doctor":
        try:
            report = await doctor_runner(
                paths,
                environ=os.environ if environ is None else environ,
            )
        except Exception:
            write_text(stderr, "[fail] doctor internal error")
            return EXIT_ERROR
        render_doctor(report, stdout)
        return report.exit_code

    if args.command == "status":
        try:
            return await status_runner(paths.socket_file, stdout=stdout)
        except Exception:
            write_text(stderr, "[fail] status internal error")
            return EXIT_ERROR

    try:
        response = await send()
    except DaemonUnavailable:
        if args.command == "stop":
            write_text(stdout, "Daemon is not running.")
            return EXIT_OK
        write_text(stderr, _START_INSTRUCTION)
        return EXIT_ERROR
    except GatewayError as exc:
        write_text(stderr, exc.message)
        return EXIT_ERROR
    except OSError:
        write_text(stderr, "Unable to communicate with the daemon.")
        return EXIT_ERROR

    if isinstance(response, SuccessResponse):
        write_text(stdout, response.text)
        return EXIT_OK
    if isinstance(response, ErrorResponse):
        write_text(stderr, response.message)
        return EXIT_ERROR
    write_text(stderr, "Invalid daemon response")
    return EXIT_ERROR


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return asyncio.run(
        run_command(
            args,
            RuntimePaths.default(),
            stdout=sys.stdout,
            stderr=sys.stderr,
        )
    )
