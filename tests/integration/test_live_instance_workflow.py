"""One opt-in Search, native Fetch, real processing and cache workflow."""

import json
import logging
import os
import re
import time
from collections.abc import Mapping
from contextlib import aclosing
from dataclasses import asdict, dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import httpx
import pytest

from agent_search_gateway.config.loader import load_toml
from agent_search_gateway.config.resolve import ResolvedConfig, resolve_config
from agent_search_gateway.contracts.inventory import PublicInstance, PublicProvider
from agent_search_gateway.contracts.requests import SearchEntry, SearchRequest, URLFetchRequest
from agent_search_gateway.contracts.results import SuccessResponse
from agent_search_gateway.daemon.protocol import send_request
from agent_search_gateway.daemon.server import ForegroundDaemon
from agent_search_gateway.daemon.status import read_status
from agent_search_gateway.observability.context import (
    add_context_fields,
    current_credential,
    current_invocation,
)
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime.assembly import Runtime
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.storage.url_store import URLStatus
from agent_search_gateway.url_normalization import NormalizedURL, normalize_url
from tests.acceptance.test_gateway_workflows import _running_daemon
from tests.support.live_config import TEMPLATE, _validate_live_base
from tests.support.mixed_llm import ENDPOINTS

_QUERY = "site:docs.python.org/3/library/ colorsys conversions between color systems"
_ARTICLE = re.compile(r"https://docs\.python\.org/3(?:\.\d+)?/library/[a-zA-Z0-9_-]+\.html")
_PUBLIC = PublicProvider(
    "tavily",
    "native",
    (PublicInstance("search", "web", "search"), PublicInstance("extract", "fetch", "extract")),
)

_STAGES = ("judge", "content_clean", "safety")


@dataclass
class Attempt:
    phase: str
    stage: str
    member: int = 1
    status: int | None = None
    has_error: bool = False


@dataclass
class Trace:
    attempts: list[Attempt] = field(default_factory=list)
    phase: str = "status"
    status_matches: bool = False
    hits: int = 0
    cached_hits: int = 0
    before: URLStatus | None = None
    cold: URLStatus | None = None
    warm: URLStatus | None = None
    same_body: bool = False
    blocked: bool = False

    def result(self) -> str:
        if not self.status_matches:
            return "status_mismatch"
        latest = {(call.phase, call.stage): call for call in self.attempts}
        successes = {
            key
            for key, call in latest.items()
            if call.status is not None and 200 <= call.status < 300 and not call.has_error
        }
        if ("search", "search") not in successes:
            return "missing_search"
        if self.before is not URLStatus.NEED_FETCH:
            return "search_body"
        if ("cold", "extract") not in successes:
            return "missing_extract"
        if any(("cold", stage) not in successes for stage in _STAGES):
            return "missing_processing"
        if self.cold is not URLStatus.READY or self.warm is not URLStatus.READY:
            return "cache_miss"
        if any(call.phase == "warm" for call in self.attempts):
            return "cache_miss"
        return "verified" if self.same_body else "content_mismatch"


def _config(env: Mapping[str, str]) -> ResolvedConfig:
    if env.get("WEB_SEARCH_RUN_INTEGRATION") != "1":
        pytest.skip("Live workflow disabled (zero attempts)")

    template: dict[str, Any] = load_toml(TEMPLATE)
    native = template["providers"]["tavily"]
    native["instances"] = [
        row for row in native["instances"] if row["name"] in ("search", "extract")
    ]
    if "ASG_LIVE_PROCESSING_CONFIG" in env:
        local: dict[str, Any] = load_toml(Path(env["ASG_LIVE_PROCESSING_CONFIG"]))
        if local.keys() != {"providers", "fetch_llm"}:
            raise ValueError("Expected a dedicated processing fragment")
        ((name, llm),) = local["providers"].items()
        if name == "tavily":
            raise ValueError("Processing must be independent from Tavily")
        pools = local["fetch_llm"]
    else:
        name = "openai_main"
        llm = template["providers"][name]
        llm["instances"] = [row for row in llm["instances"] if row["name"] == "processing"]
        pools = template["fetch_llm"]

    (instance,) = llm["instances"]
    if llm.get("type") != "llm" or instance["interface"] != "processing":
        raise ValueError("Expected one processing instance")
    if any(row.get("enabled") is not True for row in [*native["instances"], instance]):
        raise ValueError("Workflow instances must be explicitly enabled")

    selected: dict[str, str] = {}
    for provider in (native, llm):
        for member in provider["credentials"]:
            _validate_live_base(member["api_url"], "Workflow service")
            ref = member["api_key_env"]
            value = env.get(ref, "")
            if not value.strip():
                pytest.skip("Missing workflow credential (zero attempts)")
            selected[ref] = value
    return resolve_config(
        {
            "providers": {"tavily": native, name: llm},
            "fetch_llm": pools,
            "retry": template["retry"],
            "input_limits": template["input_limits"],
        },
        builtin_definitions(),
        selected,
    )


class _Observer:
    """Only the configured members, exact stage endpoints and selected input may leave."""

    def __init__(self, config: ResolvedConfig, trace: Trace) -> None:
        self.providers = {provider.name: provider for provider in config.providers}
        self.trace = trace
        self.target: NormalizedURL | None = None

    async def request(self, request: httpx.Request) -> None:
        if self.trace.blocked:
            raise ValueError("A previous request was blocked")
        self.trace.blocked = True
        identity = current_invocation()
        credential = current_credential()
        if not identity or not credential or identity.provider != credential.provider:
            raise ValueError("Missing workflow identity")
        provider = self.providers[credential.provider]
        member = provider.http_credentials[credential.index]
        base = str(member.options["api_url"]).rstrip("/")
        payload = json.loads(request.content)
        if provider.name == "tavily":
            if self.trace.phase == "search" and payload.get("query") == _QUERY:
                stage = "search"
            elif self.trace.phase == "cold" and payload.get("urls") == [self.target]:
                stage = "extract"
            else:
                raise ValueError("Unexpected workflow input")
            if identity.instance != stage:
                raise ValueError("Unexpected Tavily instance")
            suffix, header = "/" + stage, "authorization"
        else:
            (instance,) = provider.instances
            fields: dict[str, object] = {}
            add_context_fields(fields)
            stage = str(fields.get("stage"))
            if (
                stage not in _STAGES
                or self.trace.phase != "cold"
                or identity.interface != "processing"
                or identity.instance != instance.key.instance
                or instance.endpoint is None
                or payload.get("model") != instance.model
            ):
                raise ValueError("Unexpected processing call")
            _, suffix, header = ENDPOINTS[instance.endpoint]
        prefix = "Bearer " if header == "authorization" else ""
        if (
            request.method != "POST"
            or request.url != httpx.URL(base + suffix)
            or member.api_key is None
            or request.headers.get_list(header) != [prefix + member.api_key.reveal()]
        ):
            raise ValueError("Unexpected destination or member")
        self.trace.blocked = False
        self.trace.attempts.append(Attempt(self.trace.phase, stage, credential.index + 1))

    async def response(self, response: httpx.Response) -> None:
        # One explicit Search and one Fetch source, with sequential processing.
        call = self.trace.attempts[-1]
        call.status = response.status_code
        if response.is_success:
            await response.aread()
            try:
                payload = response.json()
            except (ValueError, RecursionError):
                return  # Leave decoding failures and retries to the adapter.
            call.has_error = isinstance(payload, dict) and bool(payload.get("error"))


async def _workflow(paths: RuntimePaths, runtime: Runtime, observer: _Observer) -> str:
    trace = observer.trace
    status = await read_status(paths.socket_file)
    trace.status_matches = status.providers == (_PUBLIC,)
    if not trace.status_matches:
        return "status_mismatch"

    trace.phase = "search"
    search = SearchRequest(keywords=(_QUERY,), providers={"tavily": (SearchEntry("search"),)})
    reply = await send_request(paths.socket_file, search)
    if not isinstance(reply, SuccessResponse):
        return "dependency_error"
    path = Path(reply.text)
    if path.parent != paths.results_dir or path.is_symlink():
        return "invalid_results"
    rows = path.read_text(encoding="utf-8").splitlines()
    trace.hits = len(rows)
    for row in rows:
        url = normalize_url(json.loads(row)["url"])
        if not _ARTICLE.fullmatch(url):
            continue
        record = runtime.store.get(url)
        if record is None:
            return "missing_record"
        if record.status is not URLStatus.NEED_FETCH or record.content or record.raw_content:
            trace.cached_hits += 1
            continue
        observer.target = url
        trace.before = record.status
        break
    else:
        return "search_body" if trace.cached_hits else "no_suitable_url"

    request = URLFetchRequest(url, focus=None)
    trace.phase = "cold"
    cold = await send_request(paths.socket_file, request)
    record = runtime.store.get(url)
    trace.cold = record.status if record else None
    if not isinstance(cold, SuccessResponse):
        return "dependency_error"
    if trace.cold is URLStatus.UNAVAILABLE:
        return "business_rejection"
    if not record or trace.cold is not URLStatus.READY or not cold.text.strip():
        return "missing_content"

    trace.phase = "warm"
    warm = await send_request(paths.socket_file, request)
    cached = runtime.store.get(url)
    trace.warm = cached.status if cached else None
    if not isinstance(warm, SuccessResponse):
        return "dependency_error"
    trace.same_body = (
        cached is not None and warm.text == cold.text == record.content == cached.content
    )
    return trace.result()


async def run_probe(
    env: Mapping[str, str], *, transport: httpx.MockTransport | None = None
) -> None:
    started = time.monotonic()
    trace = Trace()
    clients: list[httpx.AsyncClient] = []
    category = "configuration_error"
    cleanup = False
    try:
        config = _config(env)
        observer = _Observer(config, trace)

        def client(**kwargs: Any) -> httpx.AsyncClient:
            current = httpx.AsyncClient(
                transport=transport,
                event_hooks={"request": [observer.request], "response": [observer.response]},
                **kwargs,
            )
            clients.append(current)
            return current

        category = "workflow_error"
        with TemporaryDirectory(dir="/tmp", prefix="asg-") as home:
            paths = RuntimePaths.from_home(Path(home).resolve(strict=True))
            runtime = await Runtime.build(config, paths, http_client_factory=client)
            daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime)
            async with aclosing(runtime), _running_daemon(daemon):
                category = await _workflow(paths, runtime, observer)
            cleanup = not paths.socket_file.exists() and all(c.is_closed for c in clients)
        if not cleanup:
            category = "cleanup_failed"
        elif trace.blocked:
            category = "request_guard"
    except Exception:
        # Do not report private TOML, HTTP, socket or upstream error text.
        if category != "configuration_error":
            category = "workflow_error"
    print(
        json.dumps(
            {
                **asdict(trace),
                "mode": "live" if transport is None else "simulated",
                "category": category,
                "request_count": len(trace.attempts),
                "extract_count": sum(call.stage == "extract" for call in trace.attempts),
                "processing_count": sum(call.stage in _STAGES for call in trace.attempts),
                "warm_request_count": sum(call.phase == "warm" for call in trace.attempts),
                "elapsed_ms": int((time.monotonic() - started) * 1000),
                "cleanup": cleanup,
            },
            sort_keys=True,
        )
    )
    if category != "verified":
        pytest.fail(f"Workflow unverified ({category})", pytrace=False)


async def test_live_instance_workflow(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.CRITICAL + 1)
    await run_probe(os.environ)
