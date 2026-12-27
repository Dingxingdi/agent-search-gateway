"""Opt-in DeepSeek retrieval and independently checked safe evidence.

Importing this module needs neither credentials nor Runtime construction. Synthetic
records exercise the validators only; the two opt-in tests use real vendor HTTP.
"""

import asyncio
import hashlib
import io
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AsyncExitStack, ExitStack, suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from agent_search_gateway.cli import commands as cli
from agent_search_gateway.cli.parser import build_parser
from agent_search_gateway.concurrency import join_cleanup
from agent_search_gateway.config.resolve import ResolvedConfig
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.results import StageDecision
from agent_search_gateway.errors import InputFailure
from agent_search_gateway.runtime.assembly import Runtime
from agent_search_gateway.runtime.resources import HttpClientFactory
from agent_search_gateway.search.urls import (
    InvalidSearchResultRedirect,
    unwrap_search_result_url,
)
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.storage.url_store import URLStatus, URLStore
from agent_search_gateway.url_normalization import normalize_url
from tests.integration.test_live_langsearch import _search_argv
from tests.integration.test_live_zenrows_decodo import _private_daemon, _timed_out
from tests.support.live_config import build_live_config, key_env, required_env

_BASE = "https://api.deepseek.com"
_KEY_ENV = key_env("deepseek")
_QUERY = "Python asyncio documentation"
_TARGET = "https://example.org/"
_ENDPOINTS = {stage: f"{_BASE}/v1/tools/{stage}" for stage in ("search", "fetch")}
_REQUEST_TIMEOUT = 30.0
_BUDGET = 60.0


class _Rejected(ValueError):
    """A fixed safe evidence category, never an upstream error message."""


@dataclass(frozen=True)
class _Body:
    utf8_bytes: int
    digest: str


@dataclass
class _Attempt:
    operation: str = "unobserved"
    method: str = "unobserved"
    endpoint: str = "unobserved"
    contract: bool = False
    responses: int = 0
    status: int | None = None
    outcome: str = "no_http_response"
    shape: str | None = None
    received: int | None = None
    admitted: int | None = None
    body: _Body | None = None


@dataclass(frozen=True)
class _Cleanup:
    clients: int
    completed_closes: int
    clients_closed: bool
    daemon_finished: bool
    socket_removed: bool
    failed: bool = False
    overdue: bool = False


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    if len({key for key, _ in pairs}) != len(pairs):
        raise ValueError("duplicate_fields")
    return dict(pairs)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _body(text: str) -> _Body:
    encoded = text.encode("utf-8")
    return _Body(len(encoded), hashlib.sha256(encoded).hexdigest())


def _pair_digest(url: str, abstract: str) -> str:
    return _digest(json.dumps([url, abstract], ensure_ascii=False, separators=(",", ":")))


def _http_category(status: int) -> str:
    return {
        401: "authentication_or_refusal",
        402: "insufficient_balance",
        403: "authentication_or_refusal",
        429: "throttling",
    }.get(status, "http_failure")


class _Probe:
    def __init__(self, stage: str) -> None:
        if stage not in _ENDPOINTS:
            raise _Rejected("unknown_operation")
        self.stage = stage
        self.attempts: list[_Attempt] = []
        self.search_pairs: dict[str, str] = {}
        self.search_bodies: dict[str, _Body] = {}
        self.uncached_before: bool | None = None

    async def request(self, request: httpx.Request, key: str) -> None:
        """Validate before send; retain no headers, query, target or raw JSON."""
        self.search_pairs.clear()
        self.search_bodies.clear()
        address = str(request.url)
        operation = next(
            (stage for stage, endpoint in _ENDPOINTS.items() if address == endpoint), "unrelated"
        )
        attempt = _Attempt(
            operation=operation,
            method="POST" if request.method == "POST" else "other",
            endpoint=_ENDPOINTS.get(operation, "unexpected"),
        )
        self.attempts.append(attempt)
        if len(self.attempts) != 1:
            attempt.outcome = "request_count"
            raise _Rejected("request_count")
        try:
            fields = json.loads(request.content, object_pairs_hook=_unique_object)
            expected = {"query": _QUERY} if self.stage == "search" else {"url": _TARGET}
            attempt.contract = (
                request.method == "POST"
                and address == _ENDPOINTS[self.stage]
                and request.headers.get_list("authorization") == [f"Bearer {key}"]
                and isinstance(fields, dict)
                and fields == expected
            )
        except (ValueError, TypeError, UnicodeError, RecursionError):
            attempt.contract = False
        if not attempt.contract:
            attempt.outcome = "request_contract"
            raise _Rejected("request_contract")

    async def response(self, response: httpx.Response) -> None:
        """Observe the native envelope without using the adapter's projection."""
        self.search_pairs.clear()
        self.search_bodies.clear()
        if not self.attempts:
            raise _Rejected("response_without_request")
        attempt = self.attempts[-1]
        attempt.responses += 1
        attempt.status = response.status_code
        attempt.shape = None
        attempt.received = attempt.admitted = None
        attempt.body = None
        if attempt.responses != 1:
            attempt.outcome = "response_count"
            raise _Rejected("response_count")
        attempt.outcome = "transport_failure"
        await response.aread()
        if not response.is_success:
            attempt.outcome = _http_category(response.status_code)
            return
        attempt.outcome = "schema_mismatch"
        try:
            root = json.loads(response.content, object_pairs_hook=_unique_object)
        except (ValueError, TypeError, UnicodeError, RecursionError):
            attempt.shape = "invalid_json"
            return
        if not isinstance(root, dict):
            attempt.shape = "non_object"
            return
        attempt.shape = "object"
        if root.get("error") is not None:
            if isinstance(root["error"], dict):
                attempt.shape = "error_object"
                attempt.outcome = "declared_error"
            else:
                attempt.shape = "malformed_error"
            return
        if self.stage == "search":
            self._search(root.get("results"), attempt)
        else:
            content = root.get("content")
            if not isinstance(content, str) or not content.strip():
                return
            try:
                attempt.body = _body(content)
            except UnicodeError:
                return
            attempt.shape = "markdown"
            attempt.outcome = "success"

    def _search(self, rows: object, attempt: _Attempt) -> None:
        if not isinstance(rows, list):
            return
        attempt.shape = "results"
        attempt.received = len(rows)
        for row in rows:
            if not isinstance(row, dict):
                continue
            url = row.get("url")
            text = [row.get(field) for field in ("title", "summary", "snippet", "content")]
            if (
                not isinstance(url, str)
                or not url.strip()
                or any(value is not None and not isinstance(value, str) for value in text)
            ):
                continue
            title, summary, snippet, content = (value or "" for value in text)
            selected = summary if summary.strip() else snippet
            # Check projected metadata, even a title hidden by a valid summary.
            try:
                for value in (url, title, selected if selected.strip() else ""):
                    value.encode("utf-8")
            except UnicodeError:
                continue
            try:
                unwrapped = unwrap_search_result_url(url)
            except InvalidSearchResultRedirect:
                continue
            abstract = selected.strip() or title.strip()
            if not abstract:
                continue
            try:
                normalized = str(normalize_url(unwrapped))
                url_digest = _digest(normalized)
                pair = _pair_digest(normalized, abstract)
            except (InputFailure, UnicodeError):
                # An ordinary invalid URL aborts this sole provider's staging pipeline.
                self.search_pairs.clear()
                self.search_bodies.clear()
                attempt.outcome = "schema_mismatch"
                return
            self.search_pairs.setdefault(url_digest, pair)
            if content.strip() and url_digest not in self.search_bodies:
                with suppress(UnicodeError):
                    self.search_bodies[url_digest] = _body(content)
        attempt.admitted = len(self.search_pairs)
        attempt.outcome = "success" if self.search_pairs else "no_usable_results"

    def upstream_outcome(self) -> str:
        try:
            _verify_dispatch(self)
        except _Rejected as error:
            return str(error)
        attempt = self.attempts[0]
        if attempt.status is None:
            return "transport_failure"
        if not 200 <= attempt.status < 300:
            return _http_category(attempt.status)
        if attempt.responses != 1:
            return "response_count"
        return attempt.outcome


def _verify_dispatch(probe: _Probe) -> None:
    """Accept only evidence of one intended native dispatch."""
    if not probe.attempts:
        raise _Rejected("no_native_dispatch")
    if len(probe.attempts) != 1:
        raise _Rejected("request_count")
    attempt = probe.attempts[0]
    if (
        not attempt.contract
        or attempt.operation != probe.stage
        or attempt.method != "POST"
        or attempt.endpoint != _ENDPOINTS[probe.stage]
    ):
        raise _Rejected("request_contract")


def _verify_output(
    probe: _Probe, paths: RuntimePaths, store: URLStore, code: int, stdout: str, stderr: str
) -> int:
    """Read actual gateway output independently of native observation."""
    outcome = probe.upstream_outcome()
    if outcome != "success":
        raise _Rejected(outcome)
    if code != 0 or stderr:
        raise _Rejected("cli_failure")
    attempt = probe.attempts[0]
    if probe.stage == "search":
        if (
            attempt.shape != "results"
            or not attempt.received
            or not probe.search_pairs
            or attempt.admitted != len(probe.search_pairs)
        ):
            raise _Rejected("no_usable_results")
        try:
            path = Path(stdout.removesuffix("\n"))
            if (
                stdout != f"{path}\n"
                or not path.is_absolute()
                or path.parent != paths.results_dir
                or re.fullmatch(r"search-[0-9a-f]{8}\.jsonl", path.name) is None
                or path.is_symlink()
                or path.resolve().parent != paths.results_dir.resolve()
            ):
                raise ValueError
            pairs: list[tuple[str, str]] = []
            with path.open("r", encoding="utf-8", newline="\n") as result_file:
                for line in result_file:
                    row = json.loads(line, object_pairs_hook=_unique_object)
                    if (
                        not isinstance(row, dict)
                        or set(row) != {"type", "url", "abstract"}
                        or row["type"] != "web"
                        or not all(isinstance(value, str) for value in row.values())
                        or not row["abstract"].strip()
                    ):
                        raise ValueError
                    normalized = normalize_url(row["url"])
                    if str(normalized) != row["url"]:
                        raise ValueError
                    identity = _digest(row["url"])
                    pairs.append((identity, _pair_digest(row["url"], row["abstract"])))
                    record = store.get(normalized)
                    body = probe.search_bodies.get(identity)
                    expected_status = URLStatus.NEED_JUDGE if body else URLStatus.NEED_FETCH
                    if (
                        record is None
                        or record.url != normalized
                        or record.abstract != row["abstract"]
                        or record.status is not expected_status
                        or record.content != ""
                        or (_body(record.raw_content) != body if body else record.raw_content != "")
                    ):
                        raise ValueError
            if not pairs or pairs != list(probe.search_pairs.items()):
                raise ValueError
        except (OSError, ValueError, TypeError, KeyError, InputFailure, RecursionError):
            raise _Rejected("result_file_mismatch") from None
        return len(pairs)
    if probe.uncached_before is not True:
        raise _Rejected("preexisting_record")
    if attempt.shape != "markdown" or attempt.body is None or attempt.body.utf8_bytes <= 0:
        raise _Rejected("schema_mismatch")
    record = store.get(normalize_url(_TARGET))
    if record is None or record.status is not URLStatus.READY:
        raise _Rejected("fetch_not_ready")
    try:
        matching = (
            record.url == normalize_url(_TARGET)
            and record.raw_content == record.content
            and bool(record.content.strip())
            and _body(record.content) == attempt.body
            and stdout == record.content + ("" if record.content.endswith("\n") else "\n")
        )
    except UnicodeError:
        matching = False
    if not matching:
        raise _Rejected("fetch_content_mismatch")
    return 1


def _verify_cleanup(cleanup: _Cleanup, paths: RuntimePaths) -> None:
    if cleanup.overdue:
        raise _Rejected("cleanup_timeout")
    if (
        cleanup.failed
        or cleanup.clients <= 0
        or cleanup.completed_closes != cleanup.clients
        or not cleanup.clients_closed
        or not cleanup.daemon_finished
        or not cleanup.socket_removed
        or paths.socket_file.exists()
    ):
        raise _Rejected("incomplete_cleanup")


def _verify_final(
    probe: _Probe,
    paths: RuntimePaths,
    store: URLStore,
    code: int,
    stdout: str,
    stderr: str,
    commands: int,
    cleanup: _Cleanup,
) -> int:
    _verify_cleanup(cleanup, paths)
    if commands != 1:
        raise _Rejected("command_count")
    return _verify_output(probe, paths, store, code, stdout, stderr)


def _resolved(stage: str, key: str) -> ResolvedConfig:
    return build_live_config(
        InstanceKey("deepseek", stage),
        {_KEY_ENV: key},
        attempts=1,
        timeout=_REQUEST_TIMEOUT,
    )


def _phase_timeout(_phase: str, deadline: float) -> asyncio.Timeout:
    """Expose phase scopes so offline tests can expire them after setup completes."""
    return asyncio.timeout_at(deadline)


async def _run_case(
    stage: str,
    env: Mapping[str, str],
    paths: RuntimePaths,
    client_factory: HttpClientFactory = httpx.AsyncClient,
    *,
    transport: httpx.MockTransport | None = None,
    budget: float = _BUDGET,
    monotonic: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """Run one native operation; injected transport is offline simulation only.

    Deadlines request cooperative cancellation. Every owned close task is joined,
    including after cancellation, and deadline expiry prevents positive evidence.
    """
    probe = _Probe(stage)
    clients: list[httpx.AsyncClient] = []
    completed_closes: set[int] = set()
    closers: list[Callable[[], Awaitable[None]]] = []
    runtime: Runtime | None = None
    commands = accepted = 0
    code = -1
    stdout, stderr = io.StringIO(), io.StringIO()
    category, phase = "unverified", "setup"
    close_failed = close_overdue = daemon_entered = daemon_finished = False
    clock = monotonic or asyncio.get_running_loop().time
    deadline = clock() + budget
    work_deadline = deadline - min(5.0, budget * 0.2)
    stop_deadline = deadline - min(1.0, budget * 0.1)
    setup_deadline = min(deadline - budget * 0.75, work_deadline)
    simulated = (
        transport is not None or client_factory is not httpx.AsyncClient or monotonic is not None
    )
    key = env.get(_KEY_ENV, "")

    def cleanup_record() -> _Cleanup:
        return _Cleanup(
            clients=len(clients),
            completed_closes=len(completed_closes),
            clients_closed=bool(clients) and all(client.is_closed for client in clients),
            daemon_finished=daemon_finished,
            socket_removed=not paths.socket_file.exists(),
            failed=close_failed,
            overdue=close_overdue,
        )

    def report() -> dict[str, Any]:
        cleanup = cleanup_record()
        try:
            _verify_cleanup(cleanup, paths)
            cleanup_ok = True
        except _Rejected:
            cleanup_ok = False
        return {
            "provider": "deepseek",
            "stage": stage,
            "endpoint": _ENDPOINTS[stage].removeprefix(_BASE),
            "category": category,
            "commands": commands,
            "attempts": [
                {
                    **asdict(attempt),
                    "endpoint": _ENDPOINTS.get(attempt.operation, "unexpected").removeprefix(_BASE),
                }
                for attempt in probe.attempts
            ],
            "accepted": accepted,
            "pair_digests": list(probe.search_pairs.values()),
            "cli_success": code == 0 and not stderr.getvalue(),
            "uncached_before_fetch": probe.uncached_before,
            "llm_stages_mocked": ["judge", "safety"] if stage == "fetch" else [],
            "simulated": simulated,
            "cleanup": cleanup_ok,
            "lifecycle": asdict(cleanup),
        }

    if not key.strip():
        category = "missing_key"
        print(json.dumps(report(), sort_keys=True))
        pytest.fail("deepseek missing_key (zero attempts)", pytrace=False)

    async def request(req: httpx.Request) -> None:
        await probe.request(req, key)

    def cleanup_timeout() -> None:
        nonlocal close_overdue
        close_overdue = True

    def cleanup_failure() -> None:
        nonlocal close_failed
        close_failed = True

    with ExitStack() as patches:

        def factory(**kwargs: Any) -> httpx.AsyncClient:
            # Preserve Runtime's TLS/proxy kwargs. Paid gates do not override transport.
            if transport is not None:
                kwargs["transport"] = transport
            client = client_factory(**kwargs)
            clients.append(client)
            close = client.aclose
            close_task: asyncio.Task[None] | None = None

            async def close_once() -> None:
                nonlocal close_failed
                alarm = asyncio.get_running_loop().call_at(deadline, cleanup_timeout)
                try:
                    # HTTPX marks is_closed before the underlying transport has finished.
                    await close()
                except (asyncio.CancelledError, Exception):
                    close_failed = True
                    raise
                else:
                    completed_closes.add(id(client))
                finally:
                    alarm.cancel()

            async def join_close() -> None:
                nonlocal close_task
                if close_task is None:
                    close_task = asyncio.create_task(close_once())
                await join_cleanup(close_task)

            closers.append(join_close)
            patches.enter_context(patch.object(client, "aclose", join_close))
            client.event_hooks["request"].append(request)
            client.event_hooks["response"].append(probe.response)
            return client

        async def close_remaining() -> None:
            nonlocal close_failed
            try:
                if runtime is not None:
                    await runtime.aclose()
            except (asyncio.CancelledError, Exception):
                close_failed = True
            finally:
                for join_close in closers:
                    try:
                        await join_close()
                    except (asyncio.CancelledError, Exception):
                        close_failed = True

        try:
            try:
                async with _phase_timeout("total", deadline), AsyncExitStack() as lifecycle:
                    async with _phase_timeout("setup", setup_deadline):
                        runtime = await Runtime.build(
                            _resolved(stage, key), paths, http_client_factory=factory
                        )
                        await lifecycle.enter_async_context(
                            _private_daemon(
                                runtime,
                                paths,
                                stop_deadline=stop_deadline,
                                deadline=deadline,
                                on_timeout=cleanup_timeout,
                                on_failure=cleanup_failure,
                            )
                        )
                        daemon_entered = True
                    phase = "request"
                    async with _phase_timeout("request", work_deadline):
                        if stage == "fetch":
                            for name in ("judge", "safety"):
                                lifecycle.enter_context(
                                    patch.object(
                                        runtime.fetch_orchestrator._stages,
                                        name,
                                        AsyncMock(return_value=StageDecision(ok=True)),
                                    )
                                )
                        argv = (
                            _search_argv("deepseek", _QUERY, "search")
                            if stage == "search"
                            else ["fetch", _TARGET]
                        )
                        args = build_parser().parse_args(argv)
                        if stage == "fetch":
                            # Immediately before dispatch, on the actual fresh URLStore.
                            probe.uncached_before = (
                                runtime.store.get(normalize_url(_TARGET)) is None
                            )
                            if not probe.uncached_before:
                                raise _Rejected("preexisting_record")
                        commands += 1
                        code = await cli.run_command(args, paths, stdout=stdout, stderr=stderr)
                    phase = "cleanup"
            finally:
                # The reused context has completed its startup/workflow/server joins.
                daemon_finished = daemon_entered
                await join_cleanup(asyncio.create_task(close_remaining()))
        except asyncio.CancelledError:
            category = "cancelled"
            raise
        except _Rejected as error:
            category = str(error)
        except Exception as error:
            if _timed_out(error):
                category = f"{phase}_timeout"
                if phase == "cleanup":
                    cleanup_timeout()
            else:
                outcome = probe.upstream_outcome()
                category = (
                    outcome
                    if outcome not in {"success", "no_native_dispatch"}
                    else f"{phase}_failure"
                )
        else:
            try:
                if runtime is None:
                    raise _Rejected("setup_failure")
                count = _verify_final(
                    probe,
                    paths,
                    runtime.store,
                    code,
                    stdout.getvalue(),
                    stderr.getvalue(),
                    commands,
                    cleanup_record(),
                )
                # Synchronous output validation can outlast the exited timeout context.
                if clock() >= deadline:
                    raise _Rejected("verification_timeout")
                accepted = count
                category = "verified"
            except _Rejected as error:
                category = str(error)
        finally:
            if category != "cancelled":
                if close_overdue:
                    category = "cleanup_timeout"
                elif close_failed:
                    category = "incomplete_cleanup"
            evidence = report()
            print(json.dumps(evidence, sort_keys=True))
    if category != "verified" or not evidence["cleanup"]:
        pytest.fail(f"deepseek {stage} {category} cleanup={evidence['cleanup']}", pytrace=False)
    return evidence


_opt_in = pytest.mark.skipif(
    os.environ.get("WEB_SEARCH_RUN_INTEGRATION") != "1", reason="live provider tests are opt-in"
)


@_opt_in
async def test_live_deepseek_search(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.CRITICAL + 1)
    evidence = await _run_case(
        "search",
        {_KEY_ENV: required_env(os.environ, _KEY_ENV)},
        RuntimePaths(tmp_path / "config.toml", tmp_path / "daemon.sock", tmp_path / "results"),
    )
    if evidence["simulated"] is not False:
        pytest.fail("deepseek simulated_evidence is not a native live gate", pytrace=False)


@_opt_in
async def test_live_deepseek_fetch(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.CRITICAL + 1)
    evidence = await _run_case(
        "fetch",
        {_KEY_ENV: required_env(os.environ, _KEY_ENV)},
        RuntimePaths(tmp_path / "config.toml", tmp_path / "daemon.sock", tmp_path / "results"),
    )
    if evidence["simulated"] is not False:
        pytest.fail("deepseek simulated_evidence is not a native live gate", pytrace=False)
