"""Opt-in Apify checks through the CLI, plus offline checks for the evidence criteria."""

import asyncio
import hashlib
import io
import json
import logging
import os
from contextlib import ExitStack, suppress
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from agent_search_gateway import cli
from agent_search_gateway.config import resolve_config
from agent_search_gateway.errors import InputFailure
from agent_search_gateway.models import StageDecision, URLStatus
from agent_search_gateway.paths import RuntimePaths
from agent_search_gateway.providers.defaults import build_default_registry
from agent_search_gateway.runtime import Runtime
from agent_search_gateway.url_normalization import normalize_url
from tests.integration._live_nimble_context_valyu import _private_daemon, opt_in
from tests.integration.test_live_langsearch import _admitted, _search_argv
from tests.runtime.test_new_web_runtime_assembly import _config

_KEY = "APIFY_API_TOKEN"
_ENDPOINTS = {"search": "https://web-search.apify.actor", "fetch": "https://web-fetch.apify.actor"}
_QUERY = "Python asyncio documentation"
_TARGET = "https://example.org/"


@pytest.mark.parametrize(
    ("stage", "request_count", "payload", "verified"),
    [
        ("search", 1, {"results": [{"url": _TARGET}]}, True),
        ("search", 2, {"results": [{"url": _TARGET}]}, False),
        ("search", 1, {"results": []}, False),
        ("search", 0, {"results": [{"url": _TARGET}]}, False),
        ("fetch", 1, {"url": _TARGET, "fetch": {"httpStatusCode": 200}, "markdown": "ok"}, True),
        ("fetch", 2, {"url": _TARGET, "fetch": {"httpStatusCode": 200}, "markdown": "ok"}, False),
        (
            "fetch",
            1,
            {
                "url": "https://other.test/",
                "fetch": {"httpStatusCode": 200, "loadedUrl": _TARGET},
                "markdown": "ok",
            },
            False,
        ),
        ("fetch", 1, {"url": _TARGET, "fetch": {}, "markdown": "ok"}, False),
        (
            "fetch",
            1,
            {"url": _TARGET, "fetch": {"httpStatusCode": 403}, "markdown": "ok"},
            False,
        ),
        (
            "fetch",
            1,
            {"url": _TARGET, "fetch": {"httpStatusCode": 200}, "markdown": "  "},
            False,
        ),
    ],
    ids=[
        "search",
        "duplicate-search",
        "empty",
        "no-request",
        "fetch",
        "duplicate-fetch",
        "identity",
        "missing-status",
        "bad-status",
        "empty-markdown",
    ],
)
async def test_evidence_criteria(
    stage: str, request_count: int, payload: dict[str, object], verified: bool
) -> None:
    probe = _Probe(stage)
    for _ in range(request_count):
        body = {"query": _QUERY} if stage == "search" else {"url": _TARGET, "formats": ["markdown"]}
        await probe.request(
            httpx.Request(
                "POST", _ENDPOINTS[stage], headers={"Authorization": "Bearer fixture"}, json=body
            ),
            "fixture",
        )
        await probe.response(httpx.Response(200, json=payload))
    assert (probe.upstream_outcome() == "success") is verified


@dataclass
class _Attempt:
    contract: bool = False
    outer_status: int | None = None
    transport_failure: str | None = None
    hits: int | None = None
    root_matches: bool = False
    target_status: int | None = None
    has_markdown: bool = False


class _Probe:
    def __init__(self, stage: str) -> None:
        self.stage = stage
        self.attempts: list[_Attempt] = []
        self.search_calls = 0
        self.fetch_calls = 0
        # Only a digest is needed to compare the live body with the store and CLI.
        self.markdown_digest: bytes | None = None

    async def request(self, request: httpx.Request, token: str) -> None:
        endpoint = str(request.url)
        self.search_calls += int(endpoint == _ENDPOINTS["search"])
        self.fetch_calls += int(endpoint == _ENDPOINTS["fetch"])
        attempt = _Attempt()
        self.attempts.append(attempt)
        self.markdown_digest = None
        expected = (
            {"query": _QUERY}
            if self.stage == "search"
            else {"url": _TARGET, "formats": ["markdown"]}
        )
        attempt.contract = (
            request.method == "POST"
            and endpoint == _ENDPOINTS[self.stage]
            and request.headers.get("Authorization") == f"Bearer {token}"
            and json.loads(request.content) == expected
        )

        async def trace(event: str, info: dict[str, Any]) -> None:
            failed = {
                "connection.connect_tcp.failed": "tcp_connect",
                "connection.start_tls.failed": "tls_handshake",
                "proxy.start_tls.failed": "proxy_tls_handshake",
                "http11.receive_response_headers.failed": "http_headers",
            }
            if event in failed:
                attempt.transport_failure = failed[event]

        request.extensions["trace"] = trace
        if not attempt.contract:
            raise ValueError("unexpected request")

    async def response(self, response: httpx.Response) -> None:
        attempt = self.attempts[-1]
        attempt.outer_status = response.status_code
        if not response.is_success:
            return
        await response.aread()
        try:
            root = response.json()
        except ValueError:
            return
        if not isinstance(root, dict) or root.get("error") is not None:
            return
        if self.stage == "search":
            results = root.get("results")
            if isinstance(results, list):
                attempt.hits = len(results)
            return
        identity = root.get("url")
        if isinstance(identity, str):
            with suppress(InputFailure):
                attempt.root_matches = normalize_url(identity) in {
                    _TARGET,
                    _TARGET.removesuffix("/"),
                }
        fetch = root.get("fetch")
        status = fetch.get("httpStatusCode") if isinstance(fetch, dict) else None
        if type(status) is int:
            attempt.target_status = status
        body = root.get("markdown")
        if isinstance(body, str) and body.strip():
            attempt.has_markdown = True
            self.markdown_digest = _digest(body)

    def upstream_outcome(self) -> str:
        if not self.attempts:
            return "no_request"
        expected_calls = (1, 0) if self.stage == "search" else (0, 1)
        if (self.search_calls, self.fetch_calls) != expected_calls:
            return "request_count"
        if not all(attempt.contract for attempt in self.attempts):
            return "request_contract"
        a = self.attempts[0]
        if a.outer_status is None:
            return a.transport_failure or "no_http_response"
        if not 200 <= a.outer_status < 300:
            return f"http_{a.outer_status}"
        if self.stage == "search":
            if a.hits is None:
                return "search_schema"
            return "success" if a.hits else "empty_results"
        if not a.root_matches:
            return "root_identity"
        if a.target_status is None:
            return "missing_target_status"
        if not 200 <= a.target_status < 300:
            return "target_status"
        return "success" if a.has_markdown else "empty_markdown"


def _digest(body: str) -> bytes:
    return hashlib.sha256(body.encode()).digest()


def _verified_output(
    probe: _Probe, paths: RuntimePaths, runtime: Runtime, cli_ok: bool, stdout: str
) -> tuple[str, int]:
    outcome = probe.upstream_outcome()
    if outcome != "success":
        return outcome, 0
    if not cli_ok:
        return "cli_failure", 0
    if probe.stage == "search":
        count = _admitted(Path(stdout.strip()), paths, runtime)
        hits = probe.attempts[0].hits
        return (
            "verified" if hits is not None and 0 < count <= hits else "admission_mismatch"
        ), count
    record = runtime.store.get(normalize_url(_TARGET))
    if record is None or record.status is not URLStatus.READY:
        return "fetch_not_ready", 0
    printed = record.content if record.content.endswith("\n") else record.content + "\n"
    if (
        record.content != record.raw_content
        or _digest(record.content) != probe.markdown_digest
        or stdout != printed
    ):
        return "fetch_content_mismatch", 0
    return "verified", 1


async def _live(stage: str, tmp_path: Path, transport: httpx.MockTransport | None = None) -> None:
    token = os.environ.get(_KEY, "")
    if not token.strip():
        pytest.skip(f"{_KEY} is unset (zero attempts)")
    paths = RuntimePaths(tmp_path / "config.toml", tmp_path / "daemon.sock", tmp_path / "results")
    probe = _Probe(stage)
    clients: list[httpx.AsyncClient] = []

    async def request(req: httpx.Request) -> None:
        await probe.request(req, token)

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        if transport is not None:
            kwargs["transport"] = transport
        client = httpx.AsyncClient(
            **kwargs, event_hooks={"request": [request], "response": [probe.response]}
        )
        clients.append(client)
        return client

    raw = _config(
        {
            "apify": {
                "web": {"enabled": stage == "search"},
                "fetch": {"enabled": stage == "fetch"},
                "credentials": [
                    {
                        "api_key_env": _KEY,
                        "search_api_url": _ENDPOINTS["search"],
                        "fetch_api_url": _ENDPOINTS["fetch"],
                    }
                ],
            },
        }
    )
    providers = raw["providers"]
    assert isinstance(providers, dict)
    providers.pop("secondary")
    raw["retry"] = {"max_attempts": 1, "request_timeout_seconds": 45}
    count = 0
    empty_before = False
    cli_ok = False
    commands = 0
    category = "workflow"
    start = datetime.now(UTC).isoformat(timespec="seconds")
    try:
        config = resolve_config(raw, build_default_registry(), {_KEY: token, "TEST_LLM": "fixture"})
        runtime = await Runtime.build(config, paths, http_client_factory=factory)
        async with _private_daemon(runtime, paths), asyncio.timeout(70):
            with ExitStack() as stack:
                if stage == "fetch":
                    empty_before = runtime.store.get(normalize_url(_TARGET)) is None
                    if not empty_before:
                        raise ValueError("preexisting fetch record")
                    for name in ("judge", "safety"):
                        stack.enter_context(
                            patch.object(
                                runtime.fetch_orchestrator._stages,
                                name,
                                AsyncMock(return_value=StageDecision(ok=True)),
                            )
                        )
                    argv = ["fetch", _TARGET]
                else:
                    argv = _search_argv("apify", _QUERY)
                stdout, stderr = io.StringIO(), io.StringIO()
                commands += 1
                code = await cli.run_command(
                    cli.build_parser().parse_args(argv), paths, stdout=stdout, stderr=stderr
                )
                cli_ok = code == 0 and not stderr.getvalue()
                category, count = _verified_output(probe, paths, runtime, cli_ok, stdout.getvalue())
    except Exception:
        # Provider/CLI errors and assertions may contain response bodies or credentials.
        category = "workflow"

    cleanup = not paths.socket_file.exists() and all(c.is_closed for c in clients)
    print(
        json.dumps(
            {
                "stage": stage,
                "started_utc": start,
                "commands": commands,
                "category": category,
                "attempts": [asdict(a) for a in probe.attempts],
                "search_calls": probe.search_calls,
                "fetch_calls": probe.fetch_calls,
                "empty_before_fetch": empty_before if stage == "fetch" else None,
                "cli_success": cli_ok,
                "accepted": count,
                "cleanup": cleanup,
            },
            sort_keys=True,
        )
    )
    if category != "verified" or not cleanup:
        pytest.fail(f"Apify {stage} {category}, cleanup={cleanup}", pytrace=False)


@opt_in
async def test_live_apify_search(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.CRITICAL + 1)
    await _live("search", tmp_path)


@opt_in
async def test_live_apify_fetch(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.CRITICAL + 1)
    await _live("fetch", tmp_path)


@pytest.mark.parametrize("stage", ["search", "fetch"])
async def test_private_workflow_evidence(
    stage: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_KEY, "fixture")

    def reply(request: httpx.Request) -> httpx.Response:
        if stage == "search":
            return httpx.Response(200, json={"results": [{"url": _TARGET, "title": "Example"}]})
        return httpx.Response(
            200, json={"url": _TARGET, "fetch": {"httpStatusCode": 200}, "markdown": "# Example\n"}
        )

    with patch.object(cli, "run_command", wraps=cli.run_command) as command:
        await _live(stage, tmp_path, httpx.MockTransport(reply))
    command.assert_awaited_once()
    assert command.await_args is not None
    args = command.await_args.args[0]
    assert args.command == stage
    if stage == "search":
        assert json.loads(args.providers) == {"apify": [{"interface": "web"}]}
        assert args.keywords == [_QUERY] and args.question is args.include_others is None
