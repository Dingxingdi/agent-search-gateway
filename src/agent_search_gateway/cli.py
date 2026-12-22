"""Thin command-line client for the local foreground gateway daemon."""

import argparse
import asyncio
import os
import signal
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Never, Protocol, TextIO

from . import __version__
from .daemon import ForegroundDaemon
from .doctor import DoctorReport, render_doctor, run_doctor
from .errors import DaemonUnavailable, ErrorCode, GatewayError, InputFailure
from .models import (
    ErrorResponse,
    Request,
    Response,
    ShutdownRequest,
    SuccessResponse,
    URLFetchRequest,
)
from .observability import DebugLoggingSession, configure_debug_logging
from .paths import RuntimePaths
from .protocol import send_request
from .provider_options import OptionError, strict_json_loads, validate_options_map
from .search_request import parse_search_request
from .status import run_status
from .url_normalization import normalize_url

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


class _ArgumentParser(argparse.ArgumentParser):
    def parse_args(self, args: Sequence[str] | None = None, namespace: Any = None) -> Any:
        argv = sys.argv[1:] if args is None else list(args)
        # argparse skips optional focus when a flag separates it from the URL.
        if len(argv) >= 4 and argv[0] == "fetch" and not argv[1].startswith("-"):
            url, flag = argv[1:3]
            if flag == "--options":
                argv[1:4] = [flag, argv[3], url]
            elif flag.startswith("--options="):
                argv[1:3] = [flag, url]

        return super().parse_args(argv, namespace)

    def error(self, message: str) -> Never:
        # Both root and subparser diagnostics can contain private argv values.
        super().error("Invalid arguments. See --help for usage.")


class _JSONOnce(argparse.Action):
    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: object,
        option_string: str | None = None,
    ) -> None:
        if getattr(namespace, self.dest) is not None:
            parser.error(f"{option_string} may only be supplied once")
        setattr(namespace, self.dest, values)


def build_parser() -> argparse.ArgumentParser:
    parser = _ArgumentParser(prog="agent-search-gateway", allow_abbrev=False)
    parser.add_argument("-v", "--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)
    start = subparsers.add_parser("start", allow_abbrev=False)
    start.add_argument("--debug", action="store_true")
    subparsers.add_parser("stop", allow_abbrev=False)
    subparsers.add_parser("doctor", allow_abbrev=False)
    subparsers.add_parser("status", allow_abbrev=False)

    warning = "Never include secrets. Arguments may appear in shell history and process listings."
    search = subparsers.add_parser(
        "search", allow_abbrev=False, description="Supply keywords, a question, or both."
    )
    search.add_argument(
        "--keywords",
        nargs="+",
        metavar="TERM",
        help="Terms for one expression. Use --keywords=-literal for a leading dash.",
    )
    search.add_argument("--question", help="Question to send to eligible providers")
    search.add_argument(
        "--providers",
        metavar="JSON",
        action=_JSONOnce,
        help=(
            """Map each exact provider name to entries, e.g. '{"name":[{"interface":"web"}]}'. """
            "Omit interface to try all enabled search interfaces (web, academic). "
            "Multiple calls may incur extra charges. "
            "Each call can specify extra_body or a model where supported. " + warning
        ),
    )
    search.add_argument(
        "--include-others",
        action="store_true",
        default=None,
        help="Also run eligible providers whose names were omitted",
    )

    fetch = subparsers.add_parser("fetch", allow_abbrev=False)
    fetch.add_argument("url")
    fetch.add_argument("focus", nargs="?")
    fetch.add_argument(
        "--options",
        metavar="JSON",
        action=_JSONOnce,
        help=(
            "Set options for a native or LLM Fetch interface by exact provider name. "
            """Fetch accepts a map only, e.g. '{"name":{"field":1}}'. """
            "The map does not select providers or change post-processing. " + warning
        ),
    )
    return parser


def _request_from_args(args: argparse.Namespace) -> Request:
    if args.command == "stop":
        return ShutdownRequest()
    if args.command == "search":
        fields: dict[str, object] = {}
        if args.keywords is not None:
            fields["keywords"] = args.keywords
        if args.question is not None:
            fields["question"] = args.question
        if args.include_others is not None:
            fields["include_others"] = args.include_others
        if args.providers is not None:
            try:
                fields["providers"] = strict_json_loads(args.providers)
            except OptionError:
                raise InputFailure(ErrorCode.BAD_REQUEST, "Invalid --providers JSON") from None
        return parse_search_request(fields)
    if args.command == "fetch":
        url = normalize_url(args.url)
        focus = args.focus.strip() if args.focus is not None and args.focus.strip() else None
        if args.options is None:
            return URLFetchRequest(str(url), focus)
        try:
            options = validate_options_map(strict_json_loads(args.options))
        except OptionError as exc:
            raise InputFailure(ErrorCode.BAD_REQUEST, f"Invalid --options: {exc}") from None
        return URLFetchRequest(str(url), focus, options=options)
    raise InputFailure(ErrorCode.BAD_REQUEST, "Unknown command")


def _write_text(stream: TextIO, text: str) -> None:
    stream.write(text)
    if not text.endswith("\n"):
        stream.write("\n")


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
            _write_text(stderr, exc.message)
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
            _write_text(stderr, "[fail] doctor internal error")
            return EXIT_ERROR
        render_doctor(report, stdout)
        return report.exit_code

    if args.command == "status":
        try:
            return await status_runner(paths.socket_file, stdout=stdout)
        except Exception:
            _write_text(stderr, "[fail] status internal error")
            return EXIT_ERROR

    try:
        request = _request_from_args(args)
    except GatewayError as exc:
        _write_text(stderr, exc.message)
        return EXIT_ERROR

    try:
        response = await client(paths.socket_file, request)
    except DaemonUnavailable:
        if isinstance(request, ShutdownRequest):
            _write_text(stdout, "Daemon is not running.")
            return EXIT_OK
        _write_text(stderr, _START_INSTRUCTION)
        return EXIT_ERROR
    except GatewayError as exc:
        _write_text(stderr, exc.message)
        return EXIT_ERROR

    if isinstance(response, SuccessResponse):
        _write_text(stdout, response.text)
        return EXIT_OK
    if isinstance(response, ErrorResponse):
        _write_text(stderr, response.message)
        return EXIT_ERROR
    _write_text(stderr, "Invalid daemon response")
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
