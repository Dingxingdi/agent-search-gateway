"""CLI syntax and strict construction of wire requests."""

import argparse
import sys
from collections.abc import Callable, Sequence
from typing import Any, Never

from .. import __version__
from ..contracts.options import OptionError, strict_json_loads
from ..contracts.requests import Request, ShutdownRequest, parse_fetch_request, parse_search_request
from ..errors import ErrorCode, InputFailure
from ..url_normalization import normalize_url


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


def _base_parser() -> tuple[argparse.ArgumentParser, Callable[..., argparse.ArgumentParser]]:
    parser = _ArgumentParser(
        prog="agent-search-gateway",
        allow_abbrev=False,
        description=(
            "Search the web and academic literature, fetch a URL, or inspect the local gateway."
        ),
        epilog=(
            "Search and Fetch require a running daemon. "
            "Use 'asg COMMAND --help' for examples and options."
        ),
    )
    parser.add_argument("-v", "--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    def command(
        name: str, summary: str, *, details: str = "", epilog: str | None = None
    ) -> argparse.ArgumentParser:
        return subparsers.add_parser(
            name,
            allow_abbrev=False,
            help=summary,
            description=f"{summary}\n\n{details}" if details else summary,
            epilog=epilog,
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )

    start = command("start", "Run the gateway daemon in the foreground.")
    start.add_argument(
        "--debug",
        action="store_true",
        help="Enable debug logging for this daemon. Keep diagnostic output private.",
    )
    command(
        "stop",
        "Stop the local gateway daemon.",
        epilog="An already stopped daemon also counts as success.",
    )
    doctor = command(
        "doctor",
        "Check configuration, required settings and local dependencies.",
        epilog=(
            "Checks the current configuration independently of daemon status.\n"
            "An enabled open-webSearch dependency may receive a health check.\n"
            "Use 'asg status' to inspect the running daemon."
        ),
    )
    doctor.add_argument(
        "--verbose",
        action="store_true",
        help="Show all checks and configuration details. The default shows failures and a summary.",
    )
    return parser, command


def build_parser() -> argparse.ArgumentParser:
    parser, command = _base_parser()
    command(
        "status",
        "Show daemon status and enabled public instances.",
        epilog=(
            "Read-only snapshot of this daemon. Takes no arguments. Makes no upstream calls.\n"
            "The list does not indicate provider health or remaining quota.\n"
            "Copy exact, case-sensitive provider and instance names. Use web or academic\n"
            "instances for Search. Omitting instance may trigger multiple paid calls.\n"
            "Use fetch instances only for Fetch options, which cannot change priority.\n"
            "Type, interface, protocol, endpoint and model are display fields only.\n"
            "Check older Agent settings before restart. Instances now default to enabled.\n"
            "Set enabled = false to keep an instance off. After changes, restart the daemon\n"
            "and run 'asg status' again."
        ),
    )

    warning = "Never include secrets. Arguments may appear in shell history and process listings."
    search = command(
        "search",
        "Find web sources and papers. Print the absolute JSONL result file path.",
        details="""Supply --keywords, --question, or both for the same information need.
Without --providers, each enabled web or academic instance is selected once.
Missing required input skips a call. If none can run or all fail, the command
reports an error on stderr. An empty file means no results. Check sources before
relying on incomplete snippets or unverified generated results.""",
        epilog=(
            f"{warning}\n\nExamples\n"
            '  asg search --keywords "graph neural networks" molecules '
            '--question "How do graph models predict molecular properties?"\n'
            '  asg search --question "Which studies evaluate retrieval?" --providers '
            """'{"tavily":[{"instance":"deep","extra_body":{"max_results":5}}]}'\n\n"""
            "The second example selects only tavily's deep instance once. Check 'asg status'\n"
            "first. Repeated entries run independently. Each call or retry can incur\n"
            "extra charges."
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
            "Map each exact provider name from 'asg status' to a nonempty JSON array. "
            "Names are case-sensitive. Only named providers run by default. Each entry accepts "
            "instance (a web or academic instance name) and extra_body (native or LLM overrides "
            "for this call, merged over the instance defaults). "
            "Omit instance, e.g. {}, to select all enabled search instances of that provider. "
            "Every target must accept the override before any call runs. "
            "Type, interface, protocol, endpoint and model are display fields only."
        ),
    )
    search.add_argument(
        "--include-others",
        action="store_true",
        default=None,
        help=(
            "Also select all search instances of unlisted providers. Never adds other "
            "instances of a named provider."
        ),
    )

    fetch = command(
        "fetch",
        "Read an HTTP(S) URL directly. Print the accepted text or a focused summary.",
        details="""Use 'asg status' for exact provider and instance names with interface fetch.
Names are case-sensitive. Type, protocol, endpoint and model describe the instance.
Options do not force a request. An earlier candidate may succeed, cached content
can be reused for the URL, and requests with the same URL and focus may share
in-flight work even with different options. An explicit unavailable message means
the page was rejected. A dependency failure reports an error on stderr.""",
        epilog=(
            f"{warning}\n\nExamples\n"
            "  asg fetch https://example.org/\n"
            '  asg fetch https://example.org/ "What is this domain used for?"\n'
            "  asg fetch https://example.org/article --options "
            """'{"tavily":{"extra_body":{"format":"markdown"},"instances":"""
            """{"advanced":{"extra_body":{"format":"text"}}}}}'\n\n"""
            "If tried, tavily's advanced instance gets text. Omit the provider-level\n"
            "extra_body to leave all other instances at their configured defaults."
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
            "JSON map by exact provider name. For supported native or LLM parameters, "
            "start with each instance's defaults, apply extra_body to all its provider's "
            "fetch instances, then apply instances.<name>.extra_body to that instance only. "
            "Objects merge recursively. Arrays and scalars replace earlier values. "
            "Each target must accept its overrides, even on cache hits. The map does not "
            "select providers, change priority or configure post-processing."
        ),
    )
    return parser


def _json_argument(value: str, option: str) -> object:
    try:
        return strict_json_loads(value)
    except OptionError:
        pass
    raise InputFailure(ErrorCode.BAD_REQUEST, f"Invalid {option} JSON")


def request_from_args(args: argparse.Namespace) -> Request:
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
            fields["providers"] = _json_argument(args.providers, "--providers")
        return parse_search_request(fields)
    if args.command == "fetch":
        fields = {"url": normalize_url(args.url), "focus": (args.focus or "").strip() or None}
        if args.options is not None:
            fields["options"] = _json_argument(args.options, "--options")
        return parse_fetch_request(fields)
    raise InputFailure(ErrorCode.BAD_REQUEST, "Unknown command")
