"""Evidence from the real CLI and a private daemon. Only Fetch's LLM decisions are faked."""

import asyncio
import io
import json
import os
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from agent_search_gateway import cli
from agent_search_gateway.config import ResolvedConfig, resolve_config
from agent_search_gateway.daemon import ForegroundDaemon
from agent_search_gateway.errors import InputFailure
from agent_search_gateway.models import ErrorResponse, Request, Response, StageDecision, URLStatus
from agent_search_gateway.paths import RuntimePaths
from agent_search_gateway.protocol import send_request
from agent_search_gateway.providers.academic.defaults import build_default_academic_registry
from agent_search_gateway.providers.defaults import build_default_registry
from agent_search_gateway.runtime import HttpClientFactory, Runtime
from agent_search_gateway.url_normalization import normalize_url
from tests.acceptance.test_nimble_context_valyu import _FETCH, _SEARCH
from tests.integration.test_live_langsearch import _admitted, _cancel_on_shutdown
from tests.runtime.test_new_web_runtime_assembly import _config

opt_in = pytest.mark.skipif(
    os.environ.get("WEB_SEARCH_RUN_INTEGRATION") != "1", reason="live provider tests are opt-in"
)

_TARGET = "https://www.iana.org/help/example-domains"
_QUERIES = ("Python asyncio documentation", "NASA Mars exploration")
_PAPER_QUERIES = (
    "Attention Is All You Need transformer architecture",
    "BERT pre-training of deep bidirectional transformers for language understanding",
)
_BASE = {
    "nimble": "https://sdk.nimbleway.com",
    "context_dev": "https://api.context.dev",
    "valyu": "https://api.valyu.ai",
}


@dataclass(frozen=True)
class AcceptedWork:
    native: str
    doi: str | None
    arxiv_id: str | None

    def matches_repeat(self, other: "AcceptedWork") -> bool:
        return (
            self.native == other.native
            and not (self.doi and other.doi and self.doi != other.doi)
            and not (self.arxiv_id and other.arxiv_id and self.arxiv_id != other.arxiv_id)
        )


@dataclass(frozen=True)
class Case:
    label: str
    provider: str
    operation: str
    extract: Callable[[dict[str, Any]], tuple[str, str]] | None = None
    papers: (
        Callable[[Path, RuntimePaths, list[Any]], tuple[int, dict[str, int], set[AcceptedWork]]]
        | None
    ) = None


def _contract(provider: str, operation: str, query: str) -> tuple[str, dict[str, object]]:
    if operation == "url-fetch":
        endpoint, original = _FETCH[provider]
        if not isinstance(original, dict):
            raise TypeError("invalid Fetch fixture")
        return endpoint, {
            **original,
            **({"urls": [_TARGET]} if provider == "valyu" else {"url": _TARGET}),
        }
    endpoint, original = _SEARCH[provider]
    if not isinstance(original, dict):
        raise TypeError("invalid Search fixture")
    body = {**original, "query": query}
    if operation == "paper-search":
        body.update(search_type="proprietary", included_sources=["academic"])
    return endpoint, body


def _resolved(provider: str, operation: str, base: str, ref: str, key: str) -> ResolvedConfig:
    members = [{"api_key_env": ref, "api_url": base}]
    raw = _config({})
    # The config resolves one inert LLM for the required Fetch stages.
    raw.pop("search_llm")
    llms = raw["llm_providers"]
    if isinstance(llms, dict):
        llms.pop("secondary")
    if operation == "paper-search":
        raw["academic_providers"] = {provider: {"enabled": True, "credentials": members}}
    else:
        raw["web_providers"] = {
            provider: {
                "enable_fetch": operation == "url-fetch",
                "enable_search": operation == "keyword-search",
                "credentials": members,
            }
        }
    raw["retry"] = {
        "max_attempts": 2,
        "base_delay_seconds": 0.25,
        "max_delay_seconds": 2,
        "request_timeout_seconds": 15,
    }
    return resolve_config(
        raw,
        build_default_registry(),
        {ref: key, "TEST_LLM": "fixture"},
        academic_registry=build_default_academic_registry(),
    )


@dataclass
class Attempt:
    status: int | None = None
    outcome: str = "network"
    received: int | None = None


@dataclass
class Evidence:
    label: str
    provider: str
    operation: str
    endpoint: str
    method: str = "POST"
    category: str = "workflow"
    attempts: list[Attempt] = field(default_factory=list)
    commands: int = 0
    accepted: int = 0
    empty_bodies: bool = False
    title_url_count: int = 0
    matched_markdown: bool = False
    quality: dict[str, int] = field(default_factory=dict)
    control_error: str | None = None
    cleanup: bool = False


def matches(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return normalize_url(value) == _TARGET
    except InputFailure:
        return False


def markdown(value: object) -> tuple[str, str]:
    if not isinstance(value, str):
        return "schema", ""
    return ("success", value) if value.strip() else ("empty_content", "")


class Probe:
    def __init__(self, case: Case, evidence: Evidence, base: str, key: str) -> None:
        self.case = case
        self.key = key
        self.report = evidence
        self.base = base
        self.query = ""
        self.extracted = ""
        self.items: list[Any] = []
        self.unexpected = False

    async def request(self, request: httpx.Request) -> None:
        e = self.report
        endpoint, body = _contract(e.provider, e.operation, self.query)
        try:
            # JSON tokens distinguish true and 1 (Python dictionary equality does not).
            credential_ok = (
                request.headers.get("x-api-key") == self.key
                if e.provider == "valyu"
                else request.headers.get("authorization") == f"Bearer {self.key}"
            )
            valid = (
                credential_ok
                and request.method == "POST"
                and str(request.url) == self.base + endpoint
                and json.dumps(json.loads(request.content), sort_keys=True)
                == json.dumps(body, sort_keys=True)
            )
        except (ValueError, TypeError):
            valid = False
        if not valid or self.unexpected:
            self.unexpected = True
            raise ValueError("unexpected provider request")
        self.items = []
        self.extracted = ""
        e.attempts.append(Attempt())

    async def response(self, response: httpx.Response) -> None:
        attempt = self.report.attempts[-1]
        attempt.status = response.status_code
        if not response.is_success:
            attempt.outcome = {
                401: "authentication",
                402: "credit",
                403: "access_or_quota",
                429: "rate_limit",
                422: "unprocessable",
            }.get(response.status_code, "http_error")
            return
        attempt.outcome = "schema"
        try:
            await response.aread()
            obj = response.json()
            if not isinstance(obj, dict):
                return
            if self.report.provider == "valyu" and obj.get("success") is not True:
                if obj.get("success") is False:
                    attempt.outcome = "business_failure"
                return
            if self.report.provider == "context_dev" and obj.get("error_code") is not None:
                attempt.outcome = "business_failure"
                return
            if self.report.operation == "url-fetch":
                if self.case.extract is None:
                    return
                attempt.outcome, self.extracted = self.case.extract(obj)
                attempt.received = int(bool(self.extracted))
            elif isinstance(obj.get("results"), list):
                if self.report.provider == "valyu":
                    self.items = obj["results"]
                attempt.received = len(obj["results"])
                attempt.outcome = "success"
        except httpx.TransportError:
            # aread() is the actual body transfer. The executor owns transport retries.
            attempt.outcome = "network"
            raise
        except Exception:
            # Collection is diagnostic only. Cancellation must still propagate.
            return


@asynccontextmanager
async def _private_daemon(runtime: Runtime, paths: RuntimePaths) -> AsyncIterator[None]:
    transferred = False

    def hand_over() -> Runtime:
        nonlocal transferred
        transferred = True
        return runtime

    try:
        daemon = ForegroundDaemon(
            paths, runtime_factory=hand_over, environ={}, shutdown_waiter=_cancel_on_shutdown
        )
        async with asyncio.TaskGroup() as group:
            group.create_task(daemon.start())
            await daemon.ready.wait()
            try:
                yield
            finally:
                await daemon.stop_for_test()
    finally:
        if not transferred:
            await runtime.aclose()


async def _command(paths: RuntimePaths, e: Evidence, arg: str) -> tuple[int, str]:
    async def observed(socket: Path, request: Request) -> Response:
        response = await send_request(socket, request)
        if isinstance(response, ErrorResponse):
            e.control_error = response.error.value
        return response

    argv = [e.operation, arg]
    if e.operation != "url-fetch":
        argv.extend(["--provider", e.provider])
    output = io.StringIO()
    e.commands += 1
    e.control_error = None
    code = await cli.run_command(
        cli.build_parser().parse_args(argv),
        paths,
        client=observed,
        stdout=output,
        stderr=io.StringIO(),
    )
    return code, output.getvalue()


async def _successful_command(probe: Probe, paths: RuntimePaths, query: str) -> str | None:
    e = probe.report
    probe.query = query
    before = len(e.attempts)
    code, stdout = await _command(paths, e, query)
    if probe.unexpected:
        e.category = "unexpected_request"
        return None
    if len(e.attempts) == before:
        e.category = "no_provider_request"
        return None
    last = e.attempts[-1]
    if code or last.outcome != "success":
        e.category = last.outcome if last.outcome != "success" else "unusable_results"
        return None
    return stdout


async def _exercise_papers(probe: Probe, paths: RuntimePaths) -> None:
    e = probe.report
    papers = probe.case.papers
    if papers is None:
        raise ValueError("missing paper validator")
    for query in _PAPER_QUERIES:
        stdout = await _successful_command(probe, paths, query)
        if stdout is None:
            return
        e.accepted, e.quality, proven = papers(Path(stdout.strip()), paths, probe.items)
        if e.accepted:
            break
        if e.attempts[-1].received != 0:
            e.category = "unusable_results"
            return
    else:
        e.category = "empty_results"
        return

    if not proven:
        e.category = "identity_granularity"
        return
    stdout = await _successful_command(probe, paths, query)
    if stdout is None:
        return
    _, _, repeated = papers(Path(stdout.strip()), paths, probe.items)
    stable = {
        first.native for first in proven if any(first.matches_repeat(other) for other in repeated)
    }
    e.quality["stable"] = len(stable)
    e.category = "verified" if stable else "identity_stability"


async def _exercise(probe: Probe, runtime: Runtime, paths: RuntimePaths) -> None:
    e = probe.report
    if e.operation == "paper-search":
        await _exercise_papers(probe, paths)
        return
    fetch = e.operation == "url-fetch"
    if fetch:
        target = normalize_url(_TARGET)
        if runtime.store.get(target) is not None:
            e.category = "preexisting_record"
            return
        runtime.store.admit(target, "IANA example domains")
    for query in (_TARGET,) if fetch else _QUERIES:
        stdout = await _successful_command(probe, paths, query)
        if stdout is None:
            return
        last = e.attempts[-1]
        if fetch:
            record = runtime.store.get(normalize_url(_TARGET))
            if (
                record is not None
                and record.status is URLStatus.READY
                and probe.extracted
                and record.raw_content == record.content == probe.extracted
                and stdout.removesuffix("\n") == probe.extracted.removesuffix("\n")
            ):
                e.matched_markdown = True
                e.accepted = 1
                e.category = "verified"
            else:
                e.category = "unverified_extraction"
            return
        e.accepted = _admitted(Path(stdout.strip()), paths, runtime)
        if e.accepted:
            if last.received is None or e.accepted > last.received:
                e.category = "count_mismatch"
                return
            e.empty_bodies = True
            if e.provider == "valyu":
                titled_urls = set()
                for item in probe.items:
                    if not isinstance(item, dict) or not isinstance(item.get("url"), str):
                        continue
                    title = item.get("title")
                    if isinstance(title, str) and title.strip():
                        try:
                            url = normalize_url(item["url"])
                        except InputFailure:
                            continue
                        if runtime.store.get(url) is not None:
                            titled_urls.add(url)
                e.title_url_count = len(titled_urls)
                if not titled_urls:
                    e.category = "missing_title"
                    return
            e.category = "verified"
            return
        e.category = "empty_results" if last.received == 0 else "unusable_results"
        if last.received != 0:
            return


async def _run(
    case: Case,
    env: Mapping[str, str],
    paths: RuntimePaths,
    client_factory: HttpClientFactory = httpx.AsyncClient,
    *,
    budget: float = 90.0,
    base: str | None = None,
) -> None:
    label, provider, operation = case.label, case.provider, case.operation
    ref = provider.upper() + "_API_KEY"
    base = base or _BASE[provider]
    e = Evidence(label, provider, operation, _contract(provider, operation, "")[0])
    if not env.get(ref, "").strip():
        pytest.skip(f"{label} missing_key {ref} (0 attempts)")
    probe = Probe(case, e, base, env[ref])
    clients: list[httpx.AsyncClient] = []
    close_overdue = False

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        client = client_factory(**kwargs)
        clients.append(client)
        close = client.aclose

        async def close_by_deadline() -> None:
            nonlocal close_overdue
            try:
                # Runtime shields its owned cleanup task from caller cancellation.
                async with asyncio.timeout_at(deadline):
                    await close()
            except TimeoutError:
                close_overdue = True
                raise

        stack.enter_context(patch.object(client, "aclose", close_by_deadline))
        client.event_hooks["request"].append(probe.request)
        client.event_hooks["response"].append(probe.response)
        return client

    deadline = asyncio.get_running_loop().time() + budget
    try:
        async with AsyncExitStack() as stack, asyncio.timeout_at(deadline):
            runtime = await Runtime.build(
                _resolved(provider, operation, base, ref, env[ref]),
                paths=paths,
                http_client_factory=factory,
            )
            async with _private_daemon(runtime, paths):
                if operation == "url-fetch":
                    for name in ("judge", "safety"):
                        stack.enter_context(
                            patch.object(
                                runtime.fetch_orchestrator._stages,
                                name,
                                AsyncMock(return_value=StageDecision(ok=True)),
                            )
                        )
                try:
                    # Reserve part of the same wall clock for joining this daemon's workflows.
                    async with asyncio.timeout_at(deadline - min(2.0, budget * 0.2)):
                        await _exercise(probe, runtime, paths)
                except TimeoutError:
                    e.category = "deadline"
    except TimeoutError:
        e.category = "deadline"
    except Exception:
        e.category = "workflow"
    if close_overdue:
        e.category = "deadline"
    e.cleanup = (
        not close_overdue
        and not paths.socket_file.exists()
        and all(client.is_closed for client in clients)
    )
    report = {**asdict(e), "attempt_count": len(e.attempts)}
    if base == _BASE[provider]:
        report["endpoint"] = base + e.endpoint
    print(json.dumps(report, sort_keys=True))
    if e.category != "verified" or not e.cleanup:
        pytest.fail(f"{label} {e.category} cleanup={e.cleanup}", pytrace=False)


async def live(case: Case, directory: Path) -> None:
    paths = RuntimePaths(
        directory / "config.toml", directory / "daemon.sock", directory / "results"
    )
    await _run(case, os.environ, paths)
