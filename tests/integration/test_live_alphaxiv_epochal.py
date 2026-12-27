"""Opt-in native probes with isolated in-process runtimes and safe evidence."""

import asyncio
import hashlib
import json
import logging
import multiprocessing
import os
import re
import time
from collections.abc import Mapping
from contextlib import ExitStack, suppress
from dataclasses import asdict, dataclass, field
from multiprocessing.connection import Connection
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from agent_search_gateway.config.resolve import ResolvedConfig
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.options import NativeOptions
from agent_search_gateway.contracts.requests import SearchRequest, URLFetchRequest
from agent_search_gateway.contracts.results import PaperSearchHit, StageDecision
from agent_search_gateway.errors import UNAVAILABLE_MESSAGE, InputFailure
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.native.alphaxiv import transport as mcp
from agent_search_gateway.providers.native.alphaxiv.common import AlphaXivSearchClient
from agent_search_gateway.runtime.assembly import Runtime
from agent_search_gateway.search.urls import (
    InvalidSearchResultRedirect,
    unwrap_search_result_url,
)
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.storage.url_store import URLStatus
from agent_search_gateway.url_normalization import normalize_url
from tests.support.live_config import build_live_config, key_env, required_env

_ALPHA = "https://api.alphaxiv.org/mcp/v1"
_EPOCH = "https://api.epochal.com"
_PAPER = "https://arxiv.org/abs/1706.03762"
_PAGE = "https://docs.python.org/3/library/asyncio.html"
_METHOD = "DDPM"
_QUESTION = "Which papers introduced DDPM for image generation?"
_QUERY = "Python asyncio documentation"
_ARGUMENTS = {
    "lookup_paper": {"query": _METHOD},
    "discover_papers": {"keywords": [_METHOD], "question": _QUESTION, "difficulty": 3},
    "get_paper_content": {"url": _PAPER, "fullText": True},
    "search": {"query": _QUERY, "num_results": 3},
    "fetch": {"url": _PAGE},
}

_OPERATIONS = {
    "alphaxiv_search": ("lookup_paper", "discover_papers"),
    "alphaxiv_fetch": ("get_paper_content",),
    "epochal_search": ("search",),
    "epochal_fetch": ("fetch",),
}


@dataclass
class _Attempt:
    status: str = "no_response"
    outcome: str = "transport_failure"
    hits: int = 0
    body_chars: int = 0
    source: str = ""
    elapsed_ms: int = 0
    media: str = ""
    shape: dict[str, int] = field(default_factory=dict)
    layout: tuple[str, ...] = ()


@dataclass
class _Report:
    case: str
    simulated: bool
    attempts: dict[str, _Attempt] = field(default_factory=dict)
    admitted: int = 0
    cleanup: bool = False
    failure: str = ""

    def category(self) -> str:
        if self.failure:
            return self.failure
        if not self.cleanup:
            return "incomplete_cleanup"
        if self.attempts.keys() != set(_OPERATIONS[self.case]):
            return "dispatch_count"
        for name, attempt in self.attempts.items():
            if attempt.outcome != "success":
                return f"{name}/{attempt.outcome}"
            if attempt.status != "2xx":
                return f"{name}/bad_status"
            if self.case.endswith("search") and not attempt.hits:
                return f"{name}/zero_hits"
            if self.case.endswith("fetch") and not attempt.body_chars:
                return f"{name}/no_body"
        if not self.admitted:
            return "not_admitted"
        return "simulation_passed" if self.simulated else "verified"


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    if len(dict(pairs)) != len(pairs):
        raise ValueError
    return dict(pairs)


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode()).digest()


def _inspect_layout(attempt: _Attempt, text: str) -> None:
    """Expose only counts and fixed local tokens, including for unknown layouts."""
    attempt.shape.update(
        lines=text.count("\n") + 1,
        id_markers=text.count("[ID="),
        paper_links=text.count("/abs/"),
        bold_pairs=text.count("**") // 2,
    )
    markers = {
        "id": r"\[ID=[^\]]+\]",
        "ordinal": r"^\s*\d+\.",
        "heading": r"^#+",
        "bold": r"\*\*[^*]+\*\*",
        "link": r"\(https?://[^)]+\)",
        "url": r"https?://\S+",
        "publication": r"Published \d{4}-\d{2}-\d{2}",
        "preview": r"views?:",
        "title": r"Title:",
    }
    pattern = re.compile("|".join(f"(?P<{name}>{rule})" for name, rule in markers.items()))
    attempt.layout = tuple(
        " ".join(match.lastgroup or "" for match in pattern.finditer(line))[:72]
        or ("text" if line.strip() else "blank")
        for line in text[:2000].splitlines()[:8]
    )


class _Probe:
    def __init__(self, case: str, *, simulated: bool) -> None:
        self.report = _Report(case, simulated)
        self.operation = _OPERATIONS[case][0]
        self.ids: set[bytes] = set()
        self.metadata: set[bytes] = set()
        self.body: bytes | None = None

    def guard(self, request: httpx.Request, key: str) -> _Attempt:
        """Fail closed before any unrelated, malformed or repeated send."""
        name = self.operation
        if name in self.report.attempts:
            self.report.failure = "duplicate_send"
            raise ValueError("duplicate_send")
        valid = False
        with suppress(ValueError, TypeError, KeyError, RecursionError):
            valid = (
                name in _OPERATIONS[self.report.case]
                and request.method == "POST"
                and request.headers.get_list("content-type") == ["application/json"]
                and self._matches(request, name, key)
            )
        if not valid:
            self.report.failure = "request_contract"
            raise ValueError("request_contract")
        attempt = self.report.attempts[name] = _Attempt()
        return attempt

    def _matches(self, request: httpx.Request, name: str, key: str) -> bool:
        body = json.loads(request.content, object_pairs_hook=_unique)
        expected: object = _ARGUMENTS[name]
        headers = request.headers
        if self.report.case.startswith("alphaxiv"):
            rpc_id = body["id"]
            if (
                not isinstance(rpc_id, str)
                or not rpc_id.strip()
                or _digest(rpc_id) in self.ids
                or str(request.url) != _ALPHA
                or headers.get_list("authorization") != [f"Bearer {key}"]
                or headers.get_list("mcp-protocol-version") != ["2025-11-25"]
                or headers.get_list("accept") != ["application/json, text/event-stream"]
                or headers.get_list("accept-encoding") != ["identity"]
                or "x-api-key" in headers
            ):
                return False
            self.ids.add(_digest(rpc_id))
            expected = {
                "jsonrpc": "2.0",
                "method": "tools/call",
                "id": rpc_id,
                "params": {"name": name, "arguments": expected},
            }
        elif (
            str(request.url) != f"{_EPOCH}/v1/{name}"
            or headers.get_list("x-api-key") != [key]
            or "authorization" in headers
        ):
            return False
        # Structural equality alone would silently accept fullText=1.
        return json.dumps(body, sort_keys=True) == json.dumps(expected, sort_keys=True)

    def decoded(self, value: object) -> None:
        name = self.operation
        attempt = self.report.attempts[name]
        if name in ("lookup_paper", "discover_papers") and isinstance(value, str):
            _inspect_layout(attempt, value)
            attempt.outcome = "unrecognized_layout"
            return
        if name == "search" and isinstance(value, dict):
            rows = value.get("results")
            if not isinstance(rows, list) or value.get("error") is not None:
                return
            attempt.shape["results"] = len(rows)
            for row in rows:
                if not isinstance(row, dict) or not isinstance(row.get("url"), str):
                    continue
                try:
                    for key in ("url", "title", "snippet"):
                        field_value = row.get(key)
                        if isinstance(field_value, str):
                            field_value.encode("utf-8")
                    url = normalize_url(unwrap_search_result_url(row["url"].strip()))
                except (InputFailure, InvalidSearchResultRedirect, UnicodeEncodeError):
                    continue
                for field_name in ("snippet", "title"):
                    text = row.get(field_name)
                    if isinstance(text, str) and text.strip():
                        self.metadata.add(_digest(url + "\0" + text.strip()))
                        break
            attempt.hits = len(self.metadata)
            attempt.outcome = "success" if self.metadata else "zero_hits"
            return
        if name == "fetch" and isinstance(value, dict):
            if (
                value.get("status") != "success"
                or value.get("page_error") is not None
                or value.get("error") is not None
            ):
                attempt.outcome = "page_error"
                return
            source = value.get("source")
            if source not in ("live", "cached", "stale"):
                attempt.outcome = "unknown_source"
                return
            attempt.source = source
            value = value.get("content")
        if not isinstance(value, str):
            return
        attempt.body_chars = len(value)
        # This known paper has multi-head attention sections and a bibliography.
        words = re.sub("[^a-z]", "", value.lower())
        if (
            not value.strip()
            or value.strip() == UNAVAILABLE_MESSAGE
            or (
                name == "fetch"
                and (len(value) < 400 or "asyncio" not in words or "concurrent" not in words)
            )
            or (
                name == "get_paper_content"
                and (
                    len(value) < 5000
                    or "multiheadattention" not in words
                    or "references" not in words
                )
            )
        ):
            attempt.outcome = "insufficient_text"
            return
        try:
            self.body = _digest(value)
        except UnicodeEncodeError:
            attempt.outcome = "invalid_text"
            return
        attempt.outcome = "success"


class _Client(httpx.AsyncClient):
    """Transparent HTTP observation. Leave bounded response streams to HttpExecutor."""

    def __init__(self, probe: _Probe, key: str, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.probe = probe
        self._key = key
        self.closed_ok = False

    async def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        attempt = self.probe.guard(request, self._key)
        kwargs["follow_redirects"] = False
        try:
            response = await super().send(request, **kwargs)
        except httpx.TimeoutException:
            attempt.outcome = "transport_timeout"
            raise
        if response.extensions.get("network_stream") is None:
            self.probe.report.simulated = True
        attempt.status = f"{response.status_code // 100}xx"
        media = response.headers.get("content-type", "").partition(";")[0].strip().lower()
        attempt.media = {"text/event-stream": "sse", "application/json": "json"}.get(media, "other")
        attempt.outcome = {
            401: "authentication",
            402: "insufficient_balance",
            403: "refused",
            429: "rate_limited",
        }.get(response.status_code, "schema_mismatch" if response.is_success else "http_failure")
        return response

    async def aclose(self) -> None:
        await super().aclose()
        self.closed_ok = True


def _observe(stack: ExitStack, probe: _Probe) -> None:
    """Observe the original decoder and branch projection without reading the stream."""
    original_request = HttpExecutor.request_json
    original_text = mcp._tool_text
    original_branch = AlphaXivSearchClient._search_branch

    def tool_text(reply: Mapping[str, object]) -> str | None:
        attempt = probe.report.attempts[probe.operation]
        result = reply.get("result")
        if isinstance(result, dict) and isinstance(result.get("content"), list):
            attempt.shape["blocks"] = len(result["content"])
        value = original_text(reply)
        if value is None:
            attempt.outcome = "rpc_error" if "error" in reply else "tool_error"
        return value

    async def request(executor: HttpExecutor, *args: Any, **kwargs: Any) -> object:
        started = time.monotonic()
        try:
            value = await original_request(executor, *args, **kwargs)
            probe.decoded(value)
            return value
        finally:
            attempt = probe.report.attempts.get(probe.operation)
            if attempt is not None:
                attempt.elapsed_ms = round((time.monotonic() - started) * 1000)

    async def branch(
        provider: AlphaXivSearchClient,
        tool: Literal["lookup_paper", "discover_papers"],
        arguments: NativeOptions,
    ) -> list[PaperSearchHit]:
        # Validate the request against the selected operation, independent of the adapter.
        hits = await original_branch(provider, tool, arguments)
        attempt = probe.report.attempts[probe.operation]
        attempt.hits = sum(
            bool(hit.source_id.strip() and hit.title.strip() and hit.url.strip()) for hit in hits
        )
        attempt.outcome = "success" if attempt.hits else "zero_hits"
        return hits

    stack.enter_context(patch.object(HttpExecutor, "request_json", request))
    if probe.report.case.startswith("alphaxiv"):
        stack.enter_context(patch.object(mcp, "_tool_text", tool_text))
    if probe.report.case == "alphaxiv_search":
        stack.enter_context(patch.object(AlphaXivSearchClient, "_search_branch", branch))


def _resolved(case: str, key: str, operation: str) -> ResolvedConfig:
    provider = case.split("_")[0]
    assert operation in _OPERATIONS[case]
    options = {"difficulty": 3} if operation == "discover_papers" else {"num_results": 3}
    return build_live_config(
        InstanceKey(provider, operation),
        {key_env(provider): key},
        attempts=1,
        timeout=90,
        extra_body=options if operation in ("discover_papers", "search") else None,
    )


async def _search(runtime: Runtime, paths: RuntimePaths, probe: _Probe) -> int:
    academic = probe.report.case == "alphaxiv_search"
    query = (
        SearchRequest(keywords=(_METHOD,), question=_QUESTION)
        if academic
        else SearchRequest(question=_QUERY)
    )
    path = Path(await runtime.search_orchestrator.search(query, request_id="0123abcd"))
    if path != paths.results_dir / "search-0123abcd.jsonl" or path.is_symlink():
        return 0
    count = 0
    with path.open(encoding="utf-8") as output:
        for line in output:
            row = json.loads(line, object_pairs_hook=_unique)
            url = normalize_url(row["url"])
            record = runtime.store.get(url)
            if academic:
                if (
                    row["type"] != "paper"
                    or row["sources"] != ["alphaxiv"]
                    or not row["title"].strip()
                ):
                    return 0
                text = row["abstract"] or row["title"]
            else:
                text = row["abstract"]
                if row["type"] != "web" or _digest(url + "\0" + text) not in probe.metadata:
                    return 0
            if (
                record is None
                or record.status is not URLStatus.NEED_FETCH
                or record.abstract != text
                or record.raw_content
                or record.content
            ):
                return 0
            count += 1
    return count


async def _fetch(runtime: Runtime, probe: _Probe) -> int:
    url = normalize_url(_PAPER if probe.report.case == "alphaxiv_fetch" else _PAGE)
    if runtime.store.get(url) is not None:
        probe.report.failure = "preexisting_record"
        return 0
    stages = runtime.fetch_orchestrator._stages
    with (
        patch.object(stages, "judge", AsyncMock(return_value=StageDecision(ok=True))) as judge,
        patch.object(stages, "safety", AsyncMock(return_value=StageDecision(ok=True))) as safety,
    ):
        text = await runtime.fetch_orchestrator.url_fetch(URLFetchRequest(url))
    record = runtime.store.get(url)
    return int(
        record is not None
        and record.status is URLStatus.READY
        and record.raw_content == record.content == text
        and text != UNAVAILABLE_MESSAGE
        and probe.body == _digest(text)
        and judge.await_count == safety.await_count == 1
    )


async def _run(
    case: str, env: Mapping[str, str], tmp_path: Path, transport: httpx.MockTransport | None = None
) -> _Report:
    probe = _Probe(case, simulated=transport is not None)
    report = probe.report
    if transport is None and env.get("WEB_SEARCH_RUN_INTEGRATION") != "1":
        report.failure = "not_opted_in"
        return report
    key = env.get(key_env(case.split("_")[0]), "")
    if not key.strip():
        report.failure = "missing_key"
        return report
    clients: list[_Client] = []
    previous = asyncio.all_tasks()

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        client = _Client(probe, key, transport=transport, **kwargs)
        clients.append(client)
        return client

    # Exercise production orchestration and URL state, without binding any daemon socket.
    with TemporaryDirectory(dir=tmp_path) as home, ExitStack() as stack:
        phase = "setup"
        runtime_closed = False
        try:
            async with asyncio.timeout(105):
                _observe(stack, probe)
                # A missing or invalid second endpoint must not spend the first call.
                configs = {name: _resolved(case, key, name) for name in _OPERATIONS[case]}
                for operation, config in configs.items():
                    probe.operation = operation
                    paths = RuntimePaths.from_home(Path(home) / operation)
                    phase = "setup"
                    runtime_closed = False
                    runtime = await Runtime.build(config, paths, http_client_factory=factory)
                    admitted = 0
                    try:
                        phase = "operation"
                        if case.endswith("search"):
                            admitted = await _search(runtime, paths, probe)
                        else:
                            admitted = await _fetch(runtime, probe)
                        report.admitted += admitted
                    finally:
                        # Decoding can succeed even if result publication or validation fails.
                        attempt = report.attempts.get(operation)
                        if not admitted and attempt is not None and attempt.outcome == "success":
                            attempt.outcome = "not_admitted"
                        await runtime.aclose()
                        runtime_closed = True
        except TimeoutError:
            report.failure = "timeout"
        except Exception:
            if not report.failure and not report.attempts:
                report.failure = f"{phase}_failure"
        report.cleanup = (
            runtime_closed
            and bool(clients)
            and all(client.closed_ok and client.is_closed for client in clients)
            and not any(Path(home).rglob("*.sock"))
            and not asyncio.all_tasks().difference(previous)
        )
    return report


def _worker(case: str, tmp_path: Path, output: Connection) -> None:
    logging.disable(logging.CRITICAL)
    with output:
        output.send(asyncio.run(_run(case, os.environ, tmp_path)))


def _run_live(case: str, tmp_path: Path, *, timeout: float = 110) -> _Report:
    # Runtime cleanup deliberately shields client close. A process boundary also
    # bounds a stuck close without changing the daemon's cancellation semantics.
    context = multiprocessing.get_context("spawn")
    reader, writer = context.Pipe(duplex=False)
    with reader, writer:
        worker = context.Process(target=_worker, args=(case, tmp_path, writer))
        worker.start()
        try:
            writer.close()
            worker.join(timeout)
            if worker.is_alive():
                return _Report(case, simulated=False, failure="timeout")
            if worker.exitcode == 0 and reader.poll():
                with suppress(EOFError):
                    report = reader.recv()
                    if isinstance(report, _Report) and report.case == case:
                        return report
            return _Report(case, simulated=False, failure="worker_failure")
        finally:
            if worker.is_alive():
                worker.kill()
            worker.join()
            worker.close()


def _live(case: str, tmp_path: Path) -> None:
    required_env(os.environ, key_env(case.split("_")[0]))
    report = _run_live(case, tmp_path)
    category = report.category()
    print(
        json.dumps(
            {
                **asdict(report),
                "category": category,
                "sends": len(report.attempts),
                "controlled_stages": ["judge", "safety"] if case.endswith("fetch") else [],
            },
            sort_keys=True,
        )
    )
    if category != "verified":
        pytest.fail(f"{case} {category}", pytrace=False)


_opt_in = pytest.mark.skipif(
    os.environ.get("WEB_SEARCH_RUN_INTEGRATION") != "1", reason="live provider tests are opt-in"
)


@_opt_in
def test_live_alphaxiv_search(tmp_path: Path) -> None:
    _live("alphaxiv_search", tmp_path)


@_opt_in
def test_live_alphaxiv_fetch(tmp_path: Path) -> None:
    _live("alphaxiv_fetch", tmp_path)


@_opt_in
def test_live_epochal_search(tmp_path: Path) -> None:
    _live("epochal_search", tmp_path)


@_opt_in
def test_live_epochal_fetch(tmp_path: Path) -> None:
    _live("epochal_fetch", tmp_path)
