"""Opt-in, bounded live checks; output contains only fixed classifications and counts."""

import json
import os
import time
from dataclasses import dataclass, field

import httpx
import pytest

from agent_search_gateway.contracts.execution import KeywordSearchProvider, URLFetchProvider
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.errors import ExecutionFailure, ProtocolFailure
from agent_search_gateway.observability import DiagnosticText
from agent_search_gateway.providers.http import (
    HttpStatusFailure,
    ProviderResponseFailure,
)
from agent_search_gateway.url_normalization import normalize_url
from tests.support.live_config import build_live_config, direct_adapters, direct_client

pytestmark = pytest.mark.skipif(
    os.environ.get("WEB_SEARCH_RUN_INTEGRATION") != "1",
    reason="live provider integration tests are opt-in",
)

_PROVIDERS = {
    "doubao": {"search": "web_search", "fetch": "fetch"},
    "youcom": {"search": "search", "fetch": "contents"},
    "keenable": {"search": "search", "fetch": "fetch"},
    "open_websearch": {"search": "search", "fetch": "fetch_web"},
}
_ENGINES = ("bing", "duckduckgo")
_KNOWN_CODES = frozenset(
    {
        "10400",
        "10401",
        "10402",
        "10403",
        "10406",
        "10407",
        "10408",
        "10409",
        "10410",
        "10412",
        "10413",
        "10500",
        "10502",
        "700429",
        "unauthorized",
        "payment_required",
        "forbidden",
        "invalid_request",
        "spend_cap_exceeded",
        "invalid_json",
        "invalid_parameter",
        "missing_parameter",
        "unknown_parameter",
        "query_rejected",
        "search_rejected_upstream",
        "missing_api_key",
        "invalid_api_key",
        "invalid_authorization_header",
        "api_key_required",
        "insufficient_credits",
        "credentials_forbidden",
        "search_failed_upstream",
        "search_rate_limited",
        "rate_limited",
        "internal_error",
        "search_upstream_error",
        "search_overloaded",
        "content_not_extracted",
        "target_timeout",
        "engine_error",
        "browser_unavailable",
        "validation_failed",
        "fetch_failed",
        "partial_engine_failures",
        "unknown",
    }
)


@dataclass
class _Observation:
    attempts: int = 0
    status: int | None = None
    effective_list_matches: bool = False
    partial_failure_count: int | None = None
    hit_engines: list[str] = field(default_factory=list)

    async def request(self, request: httpx.Request) -> None:
        self.attempts += 1

    async def response(self, response: httpx.Response) -> None:
        self.status = response.status_code
        await response.aread()
        try:
            payload = response.json()
        except ValueError:
            return
        if not isinstance(payload, dict):
            return
        data = payload.get("data")
        if not isinstance(data, dict):
            return
        # This is the parsed/filtered request list, never a success list.
        self.effective_list_matches = data.get("engines") == list(_ENGINES)
        failures = data.get("partialFailures", [])
        if isinstance(failures, list):
            self.partial_failure_count = len(failures)
        results = data.get("results")
        if isinstance(results, list):
            self.hit_engines = [
                engine
                for engine in _ENGINES
                if any(isinstance(row, dict) and row.get("engine") == engine for row in results)
            ]


def _failure_fields(exc: Exception) -> tuple[str, str | None]:
    if isinstance(exc, HttpStatusFailure):
        category = "http_status"
    elif isinstance(exc, ProtocolFailure):
        category = "decode"
    elif isinstance(exc, httpx.TransportError) or isinstance(exc.__cause__, httpx.TransportError):
        category = "transport"
    elif isinstance(exc, ExecutionFailure):
        category = "provider_or_schema"
    else:
        category = "unexpected"
    code = exc.diagnostics.get("upstream_code") if isinstance(exc, ExecutionFailure) else None
    if isinstance(code, DiagnosticText):
        code = code.text
    return category, code if isinstance(code, str) and code in _KNOWN_CODES else None


async def _run(provider: str, stage: str) -> None:
    # Explicit local endpoint remains mandatory for the self-hosted service.
    credential = None
    extra = None
    if provider == "open_websearch":
        root = os.environ.get("OPEN_WEBSEARCH_API_URL")
        if not root:
            pytest.skip("OPEN_WEBSEARCH_API_URL is not set")
        credential = {"api_url": root}
        if stage == "search":
            extra = {"engines": list(_ENGINES)}
    endpoint = _PROVIDERS[provider][stage]
    config = build_live_config(
        InstanceKey(provider, endpoint),
        os.environ,
        timeout=30,
        credential=credential,
        extra_body=extra,
    )
    observed = _Observation()
    metrics: dict[str, object] = {
        "provider": provider,
        "stage": stage,
        "category": "success",
        "known_code": None,
        "shape_passed": False,
    }
    started = time.monotonic()
    failed = False
    try:
        async with direct_client(
            config,
            event_hooks={"request": [observed.request], "response": [observed.response]},
        ) as client:
            adapters, options = direct_adapters(config, client)
            adapter = adapters.require_web((endpoint, "web" if stage == "search" else "fetch"))
            if stage == "search":
                if not isinstance(adapter, KeywordSearchProvider):
                    raise TypeError("Expected a search adapter")
                query = "Python programming language official documentation"
                hits = await adapter.search(query, effective_options=options)
                metrics["hits"] = len(hits)
                valid = bool(hits) and all(
                    isinstance(hit.url, str)
                    and str(normalize_url(hit.url)).startswith(("http://", "https://"))
                    and isinstance(hit.title, str)
                    and isinstance(hit.snippet, str)
                    for hit in hits
                )
                if provider == "open_websearch":
                    valid = valid and observed.effective_list_matches
            else:
                if not isinstance(adapter, URLFetchProvider):
                    raise TypeError("Expected a fetch adapter")
                candidate = await adapter.fetch(
                    normalize_url("https://www.python.org/about/"), effective_options=options
                )
                metrics["content_length"] = len(candidate.raw_content)
                valid = (
                    bool(candidate.raw_content.strip())
                    and candidate.content == candidate.raw_content
                )
            if not valid:
                metrics["category"] = "response_contract"
                failed = True
            else:
                metrics["shape_passed"] = True
    except Exception as exc:
        # Never render exception text, request objects, or raw payloads.
        metrics["category"], metrics["known_code"] = _failure_fields(exc)
        failed = True
    metrics.update(
        attempts=observed.attempts,
        http_status=observed.status,
        elapsed_ms=round((time.monotonic() - started) * 1000),
    )
    if provider == "open_websearch" and stage == "search":
        metrics.update(
            effective_list_matches=observed.effective_list_matches,
            partial_failure_count=observed.partial_failure_count,
            hit_engines=observed.hit_engines,
        )
    print(json.dumps(metrics, sort_keys=True))
    if failed:
        pytest.fail(f"{provider}/{stage}: {metrics['category']}", pytrace=False)


@pytest.mark.parametrize("provider", _PROVIDERS, ids=list(_PROVIDERS))
async def test_live_search_returns_valid_urls(provider: str) -> None:
    await _run(provider, "search")


@pytest.mark.parametrize("provider", _PROVIDERS, ids=list(_PROVIDERS))
async def test_live_fetch_returns_nonempty_content(provider: str) -> None:
    await _run(provider, "fetch")


_MCP_ENDPOINT = "https://api.you.com/mcp/free"
_MCP_VERSION = "2026-07-28"


class _McpRequestRejected(Exception):
    """The outgoing request violated the live smoke contract."""


def _mcp_failure_category(exc: Exception) -> str:
    if isinstance(exc, _McpRequestRejected):
        return "request_guard"
    if isinstance(exc, HttpStatusFailure) and exc.status_code == 429:
        return "rate_limited"
    if isinstance(exc, ProviderResponseFailure):
        code = exc.diagnostics.get("upstream_code")
        if isinstance(code, DiagnosticText):
            code = code.text
        return "tool_error" if code == "tool_error" else "rpc_error"
    if isinstance(exc, ExecutionFailure):
        semantic = exc.diagnostics.get("semantic_result")
        if isinstance(semantic, str) and semantic in {"empty", "no_match"}:
            return semantic
        category = exc.diagnostics.get("category")
        if isinstance(category, str) and category in {"decode", "invalid_envelope", "protocol"}:
            return category
    return _failure_fields(exc)[0]


async def _run_youcom_mcp(query: str, transport: httpx.AsyncBaseTransport | None = None) -> bool:
    stage = "search"
    count = 0
    started = time.monotonic()

    async def guard(request: httpx.Request) -> None:
        nonlocal count
        expected = {
            "host": "api.you.com",
            "content-type": "application/json",
            "accept": "application/json, text/event-stream",
            "mcp-protocol-version": _MCP_VERSION,
            "mcp-method": "tools/call",
            "mcp-name": f"you-{stage}",
        }
        # Allow only these additional transport headers. Credentials and sessions
        # (including cookies received from Search) must never reach the endpoint.
        transport_headers = {"accept-encoding", "connection", "user-agent", "content-length"}
        if (
            count != 0
            or request.method != "POST"
            or str(request.url) != _MCP_ENDPOINT
            or set(request.headers).difference(expected, transport_headers)
            or any(request.headers.get(key) != value for key, value in expected.items())
        ):
            raise _McpRequestRejected()
        count += 1

    def report(status: str, category: str, **sizes: int) -> None:
        print(
            json.dumps(
                {
                    "provider": "youcom",
                    "protocol": "mcp",
                    "protocol_version": _MCP_VERSION,
                    "stage": stage,
                    "status": status,
                    "category": category,
                    "request_count": count,
                    "elapsed_ms": round((time.monotonic() - started) * 1000),
                    **sizes,
                },
                sort_keys=True,
            )
        )

    try:
        credential = {"api_url": _MCP_ENDPOINT}
        search = build_live_config(
            InstanceKey("youcom", "search"),
            {},
            attempts=1,
            timeout=30,
            credential=credential,
            anonymous=True,
        )
        async with direct_client(
            search, transport=transport, event_hooks={"request": [guard]}
        ) as client:
            adapters, options = direct_adapters(search, client)
            searcher = adapters.require_web(("search", "web"))
            if not isinstance(searcher, KeywordSearchProvider):
                raise TypeError("Expected a search adapter")
            hits = await searcher.search(query, effective_options=options)
            if hits:
                target = normalize_url(hits[0].url)
                report("PASS", "success", hits=len(hits))
                stage, count, started = "extract", 0, time.monotonic()
                extract = build_live_config(
                    InstanceKey("youcom", "contents"),
                    {},
                    attempts=1,
                    timeout=30,
                    credential=credential,
                    anonymous=True,
                )
                adapters, options = direct_adapters(extract, client)
                fetcher = adapters.require_web(("contents", "fetch"))
                if not isinstance(fetcher, URLFetchProvider):
                    raise TypeError("Expected a fetch adapter")
                candidate = await fetcher.fetch(target, effective_options=options)
                size = len(candidate.raw_content)
                if candidate.raw_content.strip() and candidate.raw_content == candidate.content:
                    report("PASS", "success", content_length=size)
                    return True
                report("FAIL", "response_contract", content_length=size)
            else:
                report("FAIL", "empty", hits=0)
    except Exception as exc:
        report("FAIL", _mcp_failure_category(exc))
    if stage == "search":
        stage, count, started = "extract", 0, time.monotonic()
        report("SKIP", "search_failed")
    return False


async def test_live_youcom_mcp_search_then_extract() -> None:
    if not await _run_youcom_mcp("Python programming language official documentation"):
        pytest.fail("youcom/mcp smoke failed", pytrace=False)
