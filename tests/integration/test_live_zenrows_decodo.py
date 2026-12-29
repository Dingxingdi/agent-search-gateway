"""Opt-in native ZenRows/Decodo operations and independently checked safe evidence."""

import asyncio
import hashlib
import io
import json
import logging
import os
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest

from agent_search_gateway.cli import commands as cli
from agent_search_gateway.cli.parser import build_parser
from agent_search_gateway.concurrency import join_cleanup
from agent_search_gateway.config.resolve import ResolvedConfig
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.results import StageDecision
from agent_search_gateway.daemon.server import ForegroundDaemon
from agent_search_gateway.errors import InputFailure
from agent_search_gateway.providers.http import _parse_retry_after
from agent_search_gateway.providers.native.json_projection import (
    parse_json_integer,
    shallow_json_projection,
)
from agent_search_gateway.runtime.assembly import Runtime
from agent_search_gateway.runtime.resources import HttpClientFactory
from agent_search_gateway.search.urls import (
    InvalidSearchResultRedirect,
    unwrap_search_result_url,
)
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.storage.url_store import URLStatus
from agent_search_gateway.url_normalization import normalize_url
from tests.integration.test_live_langsearch import _admitted, _cancel_on_shutdown, _search_argv
from tests.support.live_config import build_live_config, key_env, probe_headers_match, required_env

_BASE = {"zenrows": "https://api.zenrows.com", "decodo": "https://data.decodo.com"}
_KEYS = {provider: key_env(provider) for provider in _BASE}
_QUERY = "Python asyncio documentation"
_TARGET = str(normalize_url("https://example.org"))
_REQUEST_TIMEOUT = {"zenrows": 200, "decodo": 170}
_BUDGET = {"zenrows": 240, "decodo": 210}


@dataclass
class _Attempt:
    contract: bool = False
    status: int | None = None
    outcome: str = "no_http_response"
    shape: str | None = None
    variant: str | None = None
    received: int | None = None
    admissible: int | None = None
    body_chars: int | None = None
    body_digest: str | None = None
    vendor_status: int | None = None
    transport_failure: str | None = None
    media_type: str | None = None
    retry_after_seconds: float | None = None

    def decodo_evidence(self) -> dict[str, object]:
        # Keep all comparison digests and upstream text inside the observer.
        return {
            "contract": self.contract,
            "status": self.status,
            "outcome": self.outcome,
            "shape": self.shape,
            "variant": self.variant,
            "received": self.received,
            "admissible": self.admissible,
            "body_chars": self.body_chars,
            "vendor_status": self.vendor_status,
            "transport_failure": self.transport_failure,
            "media_type": self.media_type,
            "retry_after_seconds": self.retry_after_seconds,
        }


def _media_type(headers: httpx.Headers) -> str:
    media: str = headers.get("content-type", "").partition(";")[0].strip().lower()
    if media in {"application/json", "text/plain", "text/markdown", "text/html"}:
        return media
    return "other"


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    if len({key for key, _ in pairs}) != len(pairs):
        raise ValueError("duplicate_fields")
    return dict(pairs)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _pair_digest(url: str, abstract: str) -> str:
    return _digest(json.dumps([url, abstract], ensure_ascii=False, separators=(",", ":")))


def _observed_outline(value: object) -> str:
    """Build an independent reference for updated Search results."""
    if not isinstance(value, list):
        return ""
    fragments: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            continue
        try:
            item.encode("utf-8")
        except UnicodeEncodeError:
            continue
        fragments.append(item.strip())
    return " ".join(dict.fromkeys(fragments))


class _Probe:
    def __init__(self, provider: str, stage: str) -> None:
        if provider not in _BASE or stage not in {"search", "fetch"}:
            raise ValueError("unknown_case")
        self.provider = provider
        self.stage = stage
        self.endpoint = _BASE[provider] + (
            "/v1/" if provider == "zenrows" else "/v1/search" if stage == "search" else "/v1/scrape"
        )
        self.attempts: list[_Attempt] = []
        self.search_pairs: dict[str, str] = {}
        self.title_url_count = 0
        self.markdown_digest: str | None = None
        self.uncached_before: bool | None = None
        self.links: dict[str, int] = {}

    async def request(self, request: httpx.Request, key: str) -> None:
        """Reject unintended dispatch before transport sends it; retain no request data."""
        self.search_pairs.clear()
        self.title_url_count = 0
        self.markdown_digest = None
        self.links.clear()
        attempt = _Attempt()
        self.attempts.append(attempt)
        if len(self.attempts) != 1:
            attempt.outcome = "request_count"
            raise ValueError("request_count")
        try:
            address = urlsplit(str(request.url))
            endpoint_ok = (
                address.scheme + "://" + address.netloc + address.path == self.endpoint
                and not address.fragment
            )
            if self.provider == "zenrows":
                pairs = parse_qsl(address.query, keep_blank_values=True, errors="strict")
                expected = {"apikey": key}
                if self.stage == "search":
                    expected.update(extract="auto", mode="auto")
                else:
                    expected["response_type"] = "markdown"
                names = [name for name, _ in pairs]
                contract = (
                    endpoint_ok
                    and request.method == "GET"
                    and not request.content
                    and probe_headers_match(request)
                    and len(pairs) == len(set(names))
                    and set(names) == {*expected, "url"}
                )
                if contract:
                    fields = dict(pairs)
                    contract = all(fields[name] == value for name, value in expected.items())
                    if self.stage == "search":
                        nested = urlsplit(fields["url"])
                        contract = contract and (
                            nested.scheme == "https"
                            and nested.netloc == "www.google.com"
                            and nested.path == "/search"
                            and not nested.fragment
                            and parse_qsl(nested.query, keep_blank_values=True, errors="strict")
                            == [("q", _QUERY)]
                        )
                    else:
                        contract = contract and fields["url"] == _TARGET
            else:
                body = json.loads(request.content, object_pairs_hook=_unique_object)
                body_ok = isinstance(body, dict)
                if self.stage == "search":
                    body_ok = body_ok and set(body) == {"query"} and body["query"] == _QUERY
                else:
                    body_ok = (
                        body_ok
                        and set(body) == {"url", "markdown"}
                        and body["url"] == _TARGET
                        and body["markdown"] is True
                    )
                contract = (
                    str(request.url) == self.endpoint
                    and request.headers.get_list("host") == ["data.decodo.com"]
                    and request.method == "POST"
                    and request.headers.get_list("authorization") == [f"Bearer {key}"]
                    and body_ok
                )
        except (ValueError, TypeError, UnicodeError):
            contract = False
        attempt.contract = contract
        if not contract:
            attempt.outcome = "request_contract"
            raise ValueError("request_contract")

        async def trace(event: str, info: dict[str, Any]) -> None:
            failures = {
                "connection.connect_tcp.failed": "tcp_connect",
                "connection.start_tls.failed": "tls_handshake",
                "proxy.start_tls.failed": "proxy_tls_handshake",
                "http11.receive_response_headers.failed": "http_headers",
            }
            if event in failures:
                attempt.transport_failure = failures[event]

        request.extensions["trace"] = trace

    async def response(self, response: httpx.Response) -> None:
        """Inspect independently of the adapters; never retain raw response fields."""
        self.search_pairs.clear()
        self.title_url_count = 0
        self.markdown_digest = None
        self.links.clear()
        if not self.attempts:
            raise ValueError("response_without_request")
        attempt = self.attempts[-1]
        attempt.status = response.status_code
        if self.provider == "decodo":
            attempt.media_type = _media_type(response.headers)
            attempt.retry_after_seconds = _parse_retry_after(
                response.headers.get("retry-after"), now=time.time()
            )
        attempt.shape = attempt.variant = attempt.body_digest = None
        attempt.received = attempt.admissible = attempt.body_chars = attempt.vendor_status = None
        attempt.outcome = "response_read"
        try:
            await response.aread()
        except asyncio.CancelledError:
            attempt.outcome = "cancelled"
            raise
        except Exception:
            # A failed aread is a real transport/read failure, not a diagnostics failure.
            raise
        if not response.is_success:
            attempt.outcome = {
                401: "authentication",
                402: "credit",
                403: "access_or_quota",
                429: "rate_limit",
                422: "unprocessable",
            }.get(response.status_code, "http_error")
            return
        if (
            self.provider == "decodo"
            and self.stage == "fetch"
            and response.status_code in {202, 204}
        ):
            # Official status codes describe accepted/incomplete work, not completed Markdown.
            # help.decodo.com/docs/web-data-api-status-codes; observer only, no production change.
            attempt.outcome = "unfinished_response"
            attempt.shape = "unfinished"
            return
        if self.stage == "search":
            try:
                payload = response.json(object_pairs_hook=_unique_object)
            except ValueError:
                attempt.outcome = "search_decode"
                return
            self._search(payload, attempt)
        else:
            self._fetch(response.text, attempt)

    def _zenrows_problem(self, payload: object, attempt: _Attempt) -> bool:
        if self.provider != "zenrows" or not isinstance(payload, dict):
            return False
        code = payload.get("code")
        if not isinstance(code, str) or not code.strip():
            return False
        status = payload.get("status")
        # Fetch can itself be a JSON page. Require the documented ZenRows problem
        # type/code reference and error status, not just a page's ordinary code field.
        if self.stage == "fetch" and (
            payload.get("type") != f"https://docs.zenrows.com/api-error-codes#{code}"
            or type(status) is not int
            or not 400 <= status < 600
        ):
            return False
        attempt.outcome = "provider_error"
        attempt.shape = "problem_object"
        attempt.vendor_status = status if type(status) is int else None
        return True

    def _search(self, payload: object, attempt: _Attempt) -> None:
        attempt.outcome = "search_schema"
        if not isinstance(payload, dict):
            attempt.shape = "non_object"
            return
        attempt.shape = "object"
        if self._zenrows_problem(payload, attempt):
            return
        if self.provider == "zenrows":
            parsed = payload.get("parsed")
            if not isinstance(parsed, dict):
                return
            rows = parsed.get("organic_results")
            attempt.variant = "parsed.organic_results"
            url_field, snippet_field = "url", "snippet"
        else:
            if payload.get("status") != "done":
                if payload.get("status") == "failed":
                    attempt.outcome = "provider_error"
                return
            variant = "search_results" if "search_results" in payload else "organic"
            rows = payload.get(variant)
            attempt.variant = variant
            url_field, snippet_field = "link", "description"
        if not isinstance(rows, list):
            return
        attempt.received = len(rows)
        self.links = {
            "ordinary": 0,
            "relative_goto": 0,
            "absolute_goto": 0,
            "opaque": 0,
            "invalid_redirect": 0,
        }
        for row in rows:
            if not isinstance(row, dict):
                continue
            url = row.get(url_field)
            title, snippet = row.get("title"), row.get(snippet_field)
            if self.provider == "decodo" and attempt.variant == "search_results":
                snippet = _observed_outline(row.get("outline")) or snippet
            if (
                not isinstance(url, str)
                or not url.strip()
                or (title is not None and not isinstance(title, str))
                or (snippet is not None and not isinstance(snippet, str))
            ):
                continue
            # The adapter checks the exact original prefix, before whitespace trimming.
            relative = self.provider == "zenrows" and url.startswith("/goto?")
            if relative:
                url = "https://www.google.com" + url
            try:
                unwrapped = unwrap_search_result_url(url)
            except InvalidSearchResultRedirect:
                self.links["invalid_redirect"] += 1
                continue
            try:
                parsed_url = urlsplit(url)
                goto = (
                    parsed_url.scheme in {"http", "https"}
                    and parsed_url.hostname in {"google.com", "www.google.com"}
                    and parsed_url.path == "/goto"
                )
            except ValueError:
                goto = False
            self.links[
                "relative_goto" if relative else "absolute_goto" if goto else "ordinary"
            ] += 1
            if goto and unwrapped == url:
                self.links["opaque"] += 1
            abstract = (snippet or "").strip() or (title or "").strip()
            if not abstract:
                continue
            try:
                normalized = str(normalize_url(unwrapped))
            except InputFailure:
                # Ordinary invalid URLs with usable metadata fail provider staging.
                self.search_pairs.clear()
                self.title_url_count = 0
                attempt.outcome = "invalid_search_url"
                return
            digest = _digest(normalized)
            if digest not in self.search_pairs:
                self.search_pairs[digest] = _pair_digest(normalized, abstract)
                self.title_url_count += int(bool((title or "").strip()))
        attempt.admissible = len(self.search_pairs)
        attempt.outcome = (
            "success" if self.search_pairs else "empty_results" if not rows else "unusable_results"
        )

    def _fetch(self, text: str, attempt: _Attempt) -> None:
        attempt.outcome = "empty_markdown"
        if not text.strip():
            return
        depth_limited = False
        try:
            if not text.lstrip().startswith("{"):
                payload = None
            else:
                payload = json.loads(text, parse_int=parse_json_integer)
        except json.JSONDecodeError:
            payload = None
        except ValueError:
            attempt.outcome = "scrape_decode"
            attempt.shape = "unparsed"
            return
        except RecursionError:
            depth_limited = True
            try:
                payload = shallow_json_projection(text)
            except ValueError:
                attempt.outcome = "scrape_decode"
                attempt.shape = "unparsed"
                return
        if self._zenrows_problem(payload, attempt):
            return
        attempt.shape = "direct_text"
        if self.provider == "decodo" and isinstance(payload, dict):
            records = payload.get("results")
            # Identify the vendor metadata before validating its schema. A damaged marked
            # envelope must not become an ordinary JSON page, while unmarked JSON still can.
            # help.decodo.com/docs/web-data-api-scrape-real-time-requests.
            marked = (
                isinstance(records, list)
                and any(isinstance(row, dict) and "task_id" in row for row in records)
            ) or (isinstance(records, dict) and "task_id" in records)
            if marked:
                attempt.outcome = "scrape_schema"
                attempt.shape = "scrape_object"
                attempt.received = len(records) if isinstance(records, list) else None
                if depth_limited:
                    # A shallow projection cannot prove that native Markdown was completed.
                    return
                if not isinstance(records, list) or len(records) != 1:
                    return
                row = records[0]
                if not isinstance(row, dict):
                    return
                status, task_id = row.get("status_code"), row.get("task_id")
                attempt.vendor_status = status if type(status) is int else None
                if not isinstance(task_id, str) or not task_id.strip() or type(status) is not int:
                    return
                if status in {202, 204}:
                    attempt.outcome = "unfinished_response"
                    return
                if not 200 <= status < 300:
                    attempt.outcome = "provider_error"
                    return
                content = row.get("content")
                if not isinstance(content, str) or not content.strip():
                    return
                # Preserve the inner text byte-for-byte after JSON decoding; do not inspect
                # nested JSON examples as another vendor response.
                text = content
                attempt.shape = "scrape_markdown"
        self.markdown_digest = _digest(text)
        attempt.body_digest = self.markdown_digest
        attempt.body_chars = len(text)
        attempt.outcome = "success"

    def upstream_outcome(self) -> str:
        if not self.attempts:
            return "no_request"
        if len(self.attempts) != 1:
            return "request_count"
        attempt = self.attempts[0]
        if not attempt.contract:
            return "request_contract"
        if attempt.status is None:
            return attempt.transport_failure or attempt.outcome
        return attempt.outcome


def _verified_output(
    probe: _Probe, paths: RuntimePaths, runtime: Runtime, cli_ok: bool, stdout: str
) -> tuple[str, int]:
    outcome = probe.upstream_outcome()
    if outcome != "success":
        return outcome, 0
    if probe.stage == "fetch" and probe.uncached_before is not True:
        return "preexisting_record", 0
    if not cli_ok:
        return "cli_failure", 0
    if probe.stage == "search":
        try:
            path = Path(stdout.strip())
            count = _admitted(path, paths, runtime)
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            pairs = [
                (_digest(row["url"]), _pair_digest(row["url"], row["abstract"])) for row in rows
            ]
        except Exception:
            return "admission_mismatch", 0
        if count == 0 or pairs != list(probe.search_pairs.items()):
            return "admission_mismatch", 0
        if probe.provider == "zenrows" and not probe.title_url_count:
            return "missing_title", 0
        return "verified", count
    record = runtime.store.get(normalize_url(_TARGET))
    if record is None or record.status is not URLStatus.READY:
        return "fetch_not_ready", 0
    printed = record.content if record.content.endswith("\n") else record.content + "\n"
    if (
        record.raw_content != record.content
        or not record.content.strip()
        or _digest(record.content) != probe.markdown_digest
        or stdout != printed
    ):
        return "fetch_content_mismatch", 0
    return "verified", 1


def _resolved(provider: str, stage: str, key: str) -> ResolvedConfig:
    # Google requires adaptive access. Keep the additional cost confined to this probe.
    adaptive = provider == "zenrows" and stage == "search"
    if provider == "zenrows":
        instance = "web" if stage == "search" else "fetch"
    else:
        instance = "search" if stage == "search" else "scrape"
    return build_live_config(
        InstanceKey(provider, instance),
        {_KEYS[provider]: key},
        attempts=1,
        expected_base=_BASE[provider],
        expected_endpoint="fetch" if provider == "zenrows" else instance,
        timeout=_REQUEST_TIMEOUT[provider],
        extra_body={"mode": "auto"} if adaptive else None,
    )


@asynccontextmanager
async def _private_daemon(
    runtime: Runtime,
    paths: RuntimePaths,
    *,
    stop_deadline: float,
    deadline: float,
    on_timeout: Callable[[], None],
    on_failure: Callable[[], None],
) -> AsyncIterator[None]:
    """Observe cooperative deadlines and join owned cleanup, including startup failure."""
    transferred = False

    def hand_over() -> Runtime:
        nonlocal transferred
        transferred = True
        return runtime

    try:
        daemon = ForegroundDaemon(
            paths, runtime_factory=hand_over, environ={}, shutdown_waiter=_cancel_on_shutdown
        )
        stop, coordinate = daemon.stop_for_test, daemon._shutdown_coordinator

        async def bounded(operation: Callable[[], Awaitable[None]], until: float) -> None:
            # Record expiry even when cancellation is delayed by an owned cleanup join.
            alarm = asyncio.get_running_loop().call_at(until, on_timeout)
            try:
                async with asyncio.timeout_at(until):
                    await operation()
            except TimeoutError:
                on_timeout()
            except Exception:
                on_failure()
            finally:
                alarm.cancel()

        async def bounded_coordinator() -> None:
            try:
                # Cancel the actual task cooperatively: stop_for_test shields it.
                await bounded(coordinate, stop_deadline)
            finally:
                try:
                    active = tuple(daemon._active_workflows)
                    for task in active:
                        if not task.done():
                            task.cancel()

                    async def join_active() -> None:
                        if active:
                            await asyncio.gather(*active, return_exceptions=True)

                    await bounded(join_active, deadline)
                    # Its only asynchronous dependency is Runtime.aclose; every owned
                    # client's close already observes this same cooperative deadline.
                    server = await daemon._cleanup_before_response()
                    if server is not None:
                        await bounded(server.wait_closed, deadline)
                finally:
                    daemon._shutdown_response_ready.set()
                    daemon.stopped.set()

        async def bounded_stop() -> None:
            # Start real resource cleanup even if a stop wrapper stalls before doing so.
            shutdown = await daemon._begin_shutdown()
            try:
                await bounded(stop, stop_deadline)
            finally:
                # Cleanup records fixed flags instead of masking caller cancellation.
                await join_cleanup(shutdown)

        with (
            patch.object(daemon, "_shutdown_coordinator", bounded_coordinator),
            patch.object(daemon, "stop_for_test", bounded_stop),
        ):
            try:
                async with asyncio.TaskGroup() as group:
                    startup = group.create_task(daemon.start())
                    try:
                        await daemon.ready.wait()
                        yield
                    finally:
                        # Join startup before the outer stop: no later resource acquisition.
                        startup.cancel()
            finally:
                await daemon.stop_for_test()
    finally:
        if not transferred:
            await runtime.aclose()


def _timed_out(error: BaseException) -> bool:
    return isinstance(error, TimeoutError) or (
        isinstance(error, BaseExceptionGroup)
        and any(_timed_out(child) for child in error.exceptions)
    )


async def _run_case(
    provider: str,
    stage: str,
    env: Mapping[str, str],
    paths: RuntimePaths,
    client_factory: HttpClientFactory = httpx.AsyncClient,
    *,
    transport: httpx.MockTransport | None = None,
    budget: float | None = None,
) -> dict[str, Any]:
    """Request cooperative cancellation at deadlines, then finish all owned cleanup."""
    probe = _Probe(provider, stage)
    clients: list[httpx.AsyncClient] = []
    completed_closes: set[int] = set()
    client_closers: list[Callable[[], Awaitable[None]]] = []
    runtime: Runtime | None = None
    commands, accepted = 0, 0
    cli_ok = False
    category, phase = "unverified", "setup"
    close_failed = close_overdue = False
    deadline = asyncio.get_running_loop().time() + (
        budget if budget is not None else _BUDGET[provider]
    )
    duration = budget if budget is not None else float(_BUDGET[provider])
    work_deadline = deadline - min(5.0, duration * 0.2)
    stop_deadline = deadline - min(1.0, duration * 0.1)
    setup_deadline = min(deadline - duration * 0.75, work_deadline)
    key = env.get(_KEYS[provider], "")

    def report() -> dict[str, Any]:
        clients_closed = all(
            id(client) in completed_closes and client.is_closed for client in clients
        )
        evidence: dict[str, Any] = {
            "provider": provider,
            "stage": stage,
            "category": category,
            "commands": commands,
            "attempt_count": sum(a.contract for a in probe.attempts),
            "accepted": accepted,
            "links": probe.links,
            "cli_success": cli_ok,
            "uncached_before_fetch": probe.uncached_before,
            "llm_stages_mocked": stage == "fetch",
            "vendor_transport_mocked": transport is not None
            or client_factory is not httpx.AsyncClient,
            "cleanup": (
                not close_failed
                and not close_overdue
                and not paths.socket_file.exists()
                and clients_closed
            ),
            "clients_closed": clients_closed,
            "socket_removed": not paths.socket_file.exists(),
        }
        if provider == "decodo":
            evidence["date"] = datetime.now(UTC).date().isoformat()
            evidence["attempts"] = [a.decodo_evidence() for a in probe.attempts]
        else:
            evidence["endpoint"] = urlsplit(probe.endpoint).path
            evidence["method"] = "GET"
            evidence["title_url_count"] = probe.title_url_count
            evidence["attempts"] = [asdict(a) for a in probe.attempts]
        return evidence

    if not key.strip():
        category = "missing_key"
        print(json.dumps(report(), sort_keys=True))
        pytest.fail(f"{provider} {stage} missing_key (zero attempts)", pytrace=False)

    async def request(req: httpx.Request) -> None:
        await probe.request(req, key)

    def cleanup_timeout() -> None:
        nonlocal close_overdue
        close_overdue = True

    def cleanup_failure() -> None:
        nonlocal close_failed
        close_failed = True

    with ExitStack() as patches:
        # HTTPX logs the entire URL, including query credentials, even on success.
        patches.enter_context(patch.object(logging.getLogger("httpx"), "disabled", True))

        def factory(**kwargs: Any) -> httpx.AsyncClient:
            if transport is not None:
                kwargs["transport"] = transport
            client = client_factory(**kwargs)
            clients.append(client)
            close = client.aclose
            close_task: asyncio.Task[None] | None = None

            async def close_once() -> None:
                nonlocal close_failed, close_overdue
                alarm = asyncio.get_running_loop().call_at(deadline, cleanup_timeout)
                try:
                    # HTTPX marks is_closed before transport cleanup; never cancel that cleanup.
                    await close()
                except TimeoutError:
                    close_overdue = True
                    raise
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

            client_closers.append(join_close)
            patches.enter_context(patch.object(client, "aclose", join_close))
            client.event_hooks["request"].append(request)
            client.event_hooks["response"].append(probe.response)
            return client

        async def close_remaining() -> None:
            nonlocal close_failed
            if runtime is not None:
                await runtime.aclose()
            # Rejoin the original close even if hook installation failed or HTTPX is_closed.
            # Retain failures; a repeated HTTPX aclose could otherwise return without cleanup.
            for join_close in client_closers:
                try:
                    await join_close()
                except (asyncio.CancelledError, Exception):
                    close_failed = True

        try:
            try:
                async with asyncio.timeout_at(deadline), AsyncExitStack() as lifecycle:
                    async with asyncio.timeout_at(setup_deadline):
                        runtime = await Runtime.build(
                            _resolved(provider, stage, key), paths, http_client_factory=factory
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
                    phase = "request"
                    async with asyncio.timeout_at(work_deadline):
                        if stage == "fetch":
                            probe.uncached_before = (
                                runtime.store.get(normalize_url(_TARGET)) is None
                            )
                            if not probe.uncached_before:
                                category = "preexisting_record"
                            else:
                                for name in ("judge", "safety"):
                                    lifecycle.enter_context(
                                        patch.object(
                                            runtime.fetch_orchestrator._stages,
                                            name,
                                            AsyncMock(return_value=StageDecision(ok=True)),
                                        )
                                    )
                        if category != "preexisting_record":
                            argv = (
                                _search_argv(
                                    provider, _QUERY, "web" if provider == "zenrows" else "search"
                                )
                                if stage == "search"
                                else ["fetch", _TARGET]
                            )
                            stdout, stderr = io.StringIO(), io.StringIO()
                            commands += 1
                            code = await cli.run_command(
                                build_parser().parse_args(argv),
                                paths,
                                stdout=stdout,
                                stderr=stderr,
                            )
                            cli_ok = code == 0 and not stderr.getvalue()
                            category, accepted = _verified_output(
                                probe, paths, runtime, cli_ok, stdout.getvalue()
                            )
                    phase = "cleanup"
            finally:
                # Join only our cleanup task; never cancel or inspect unrelated processes.
                await join_cleanup(asyncio.create_task(close_remaining()))
        except asyncio.CancelledError:
            category = "cancelled"
            raise
        except TimeoutError:
            category = f"{phase}_timeout"
        except Exception as error:
            upstream = probe.upstream_outcome()
            if _timed_out(error):
                # The private daemon's TaskGroup wraps a deadline raised inside its body.
                category = f"{phase}_timeout"
            else:
                category = (
                    upstream
                    if phase == "request"
                    and upstream not in {"no_request", "success", "no_http_response"}
                    else f"{phase}_failure"
                )
        finally:
            if category != "cancelled":
                if close_overdue:
                    category = "cleanup_timeout"
                elif close_failed:
                    category = "cleanup_failure"
            evidence = report()
            print(json.dumps(evidence, sort_keys=True))
    if category != "verified" or not evidence["cleanup"]:
        pytest.fail(f"{provider} {stage} {category} cleanup={evidence['cleanup']}", pytrace=False)
    return evidence


_opt_in = pytest.mark.skipif(
    os.environ.get("WEB_SEARCH_RUN_INTEGRATION") != "1", reason="live provider tests are opt-in"
)


@_opt_in
@pytest.mark.parametrize("provider", ["zenrows", "decodo"])
async def test_live_search(provider: str, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.CRITICAL + 1)
    await _run_case(
        provider,
        "search",
        {_KEYS[provider]: required_env(os.environ, _KEYS[provider])},
        RuntimePaths(tmp_path / "config.toml", tmp_path / "daemon.sock", tmp_path / "results"),
    )


@_opt_in
@pytest.mark.parametrize("provider", ["zenrows", "decodo"])
async def test_live_fetch(provider: str, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.CRITICAL + 1)
    await _run_case(
        provider,
        "fetch",
        {_KEYS[provider]: required_env(os.environ, _KEYS[provider])},
        RuntimePaths(tmp_path / "config.toml", tmp_path / "daemon.sock", tmp_path / "results"),
    )
