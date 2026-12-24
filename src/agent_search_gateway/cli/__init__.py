"""Keep the installed CLI on the original wire contract until daemon cutover."""

import argparse
import asyncio
import json
import re
import sys
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import TextIO

from ..contracts.options import OptionError, strict_json_loads, validate_options_map
from ..contracts.results import Response
from ..daemon.server import ForegroundDaemon
from ..daemon.socket_probe import SocketState
from ..doctor import run_doctor
from ..errors import ErrorCode, InputFailure
from ..models import ProviderInventory, Request, ShutdownRequest, URLFetchRequest
from ..observability import configure_debug_logging
from ..protocol import send_request
from ..search_request import parse_search_request
from ..status import StatusObservation, read_status
from ..storage.paths import RuntimePaths
from ..url_normalization import normalize_url
from .commands import DaemonFactory, DoctorRunner, LoggingConfigurer, StatusRunner, _dispatch
from .output import offline_status
from .parser import _base_parser, _JSONOnce

SocketClient = Callable[[Path, Request], Awaitable[Response]]


def build_parser() -> argparse.ArgumentParser:
    parser, command = _base_parser()
    command(
        "status",
        "Show daemon status and all enabled public provider interfaces.",
        epilog=(
            "Reads the running daemon's provider names and enabled web, academic and fetch\n"
            "interfaces. Takes no arguments. Makes no upstream calls. The list does not\n"
            "indicate provider health or remaining quota."
        ),
    )

    warning = "Never include secrets. Arguments may appear in shell history and process listings."
    search = command(
        "search",
        "Find web sources and papers. Print the absolute JSONL result file path.",
        details="""Supply --keywords, --question, or both. For broad coverage, provide both for the
same information need and omit --providers. Each enabled search interface that
can use the input runs once by default. Broader searches can incur extra charges.
Read the file at the printed path for web and paper rows. An empty file means no
results. Snippets may be incomplete and generated results may be unverified.""",
        epilog=(
            f"{warning}\n\nExamples\n"
            '  asg search --keywords "graph neural networks" molecules '
            '--question "How do graph models predict molecular properties?"\n'
            "  asg search --keywords databases --providers "
            """'{"dblp":[{"interface":"academic","extra_body":{"h":5}}]}'\n\n"""
            "The second example requires an enabled dblp academic interface."
        ),
    )
    search.add_argument(
        "--keywords",
        nargs="+",
        metavar="TERM",
        help=(
            "Concise terms joined with spaces into one expression. Required by some "
            "sources such as arXiv. Use --keywords=-literal for a leading dash."
        ),
    )
    search.add_argument(
        "--question",
        help=(
            "A complete natural-language question with context and constraints. "
            "Required by LLM and Agent searches. Incompatible calls are skipped."
        ),
    )
    search.add_argument(
        "--providers",
        metavar="JSON",
        action=_JSONOnce,
        help=(
            "Map each exact provider name to an array of entries, for example "
            """'{"name":[{"interface":"web"}]}'. Use 'asg status' for actual names. """
            "Only named providers run by default with this option. Choose web or academic. "
            "Omit interface to try all enabled search interfaces for that name. "
            "Multiple entries can trigger multiple calls. Set model on an LLM or Agent "
            "entry and extra_body on a native or LLM entry where supported."
        ),
    )
    search.add_argument(
        "--include-others",
        action="store_true",
        default=None,
        help=(
            "Also run eligible providers whose names were omitted. Keep named providers "
            "limited to their selected interfaces."
        ),
    )

    fetch = command(
        "fetch",
        "Read an HTTP(S) URL directly. Print the accepted text or a focused summary.",
        epilog=(
            f"{warning}\n\nExamples\n"
            "  asg fetch https://example.org/\n"
            '  asg fetch https://example.org/ "What is this domain used for?"\n'
            """  asg fetch https://example.org/ --options '{"decodo":{"main_content":true}}'\n\n"""
            "The last example requires an enabled Decodo Fetch interface."
        ),
    )
    fetch.add_argument("url", help="Absolute HTTP or HTTPS URL. A prior search is optional.")
    fetch.add_argument(
        "focus",
        nargs="?",
        help=(
            "Optional topic or question for a model-generated summary. Omit it for the "
            "accepted page text. A URL can also return an unavailable message."
        ),
    )
    fetch.add_argument(
        "--options",
        metavar="JSON",
        action=_JSONOnce,
        help=(
            "Set native or LLM Fetch options by exact provider name. Use a map only, "
            """for example '{"name":{"field":1}}'. See 'asg status' for enabled names. """
            "The map does not select providers, change post-processing or bypass cached "
            "content. Options apply only when that provider is tried."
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


def _format_live_status(providers: ProviderInventory | None) -> str:
    lines = ["[ok] daemon running"]
    if providers is None:
        lines.append("[info] provider list unavailable")
    elif not providers:
        lines.append("Enabled providers: (none)")
    else:
        lines.append("Enabled providers:")
        for name, labels in providers:
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
                name = json.dumps(name, ensure_ascii=True)
            lines.append(f"  {name}  {', '.join(labels)}")
    return "\n".join(lines) + "\n"


async def run_status(
    socket_file: Path,
    *,
    stdout: TextIO,
    status_reader: Callable[[Path], Awaitable[StatusObservation]] = read_status,
) -> int:
    observation = await status_reader(socket_file)
    result = observation.probe
    if result.state is SocketState.LIVE:
        stdout.write(_format_live_status(observation.providers))
        return 0
    stdout.write(offline_status(result, socket_file))
    return 1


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
        return await client(paths.socket_file, _request_from_args(args))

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
