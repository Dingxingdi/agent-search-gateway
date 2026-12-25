"""Opt-in, Baidu-only live search check."""

import asyncio
import json
import logging
import os
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass

import httpx
import pytest

from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.credentials.rate_limit import make_rate_gate
from agent_search_gateway.observability import DiagnosticText
from agent_search_gateway.observability.diagnostics import diagnostic_fields_from_failure
from agent_search_gateway.providers.native.baiduqianfan.common import QianfanClient
from tests.support.live_config import build_live_config, direct_adapters, direct_client

pytestmark = pytest.mark.skipif(
    os.environ.get("WEB_SEARCH_RUN_INTEGRATION") != "1",
    reason="live provider integration tests are opt-in",
)

_STAGES = ("web_search", "agentic_search")
_KNOWN_CODES = {
    "InvalidArgument",
    "InternalError",
    "216003",
    "QUOTA_USER_DAILY_FREE",
    "BILLING_INSUFFICIENT_BALANCE",
    "RATE_LIMIT_SEARCH_QPS",
}
_BUDGET_SECONDS = 100.0


@dataclass
class _Branch:
    category: str = "unverified"
    known_code: str | None = None
    attempts: int = 0
    http_status: int | None = None
    received: int | None = None
    hits: int | None = None


class _Evidence(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.branches = {stage: _Branch() for stage in _STAGES}
        self.paths = {f"/v2/ai_search/{stage}": branch for stage, branch in self.branches.items()}

    async def request(self, request: httpx.Request) -> None:
        if branch := self.paths.get(request.url.path):
            branch.attempts += 1

    async def response(self, response: httpx.Response) -> None:
        if branch := self.paths.get(response.request.url.path):
            branch.http_status = response.status_code

    def emit(self, record: logging.LogRecord) -> None:
        fields = getattr(record, "gateway_fields", {})
        if fields.get("provider") != "baiduqianfan":
            return
        event = getattr(record, "gateway_event", None)
        if (
            event == "provider_candidates_summary"
            and fields.get("phase") == "adapter"
            and fields.get("stage") in _STAGES
        ):
            received, accepted = fields.get("received"), fields.get("accepted")
            if type(received) is int and type(accepted) is int and 0 <= accepted <= received:
                branch = self.branches[fields["stage"]]
                branch.received, branch.hits = received, accepted
                if received == 0 or accepted > 0:
                    branch.category = "verified"


@contextmanager
def _collect_evidence(evidence: _Evidence, module: str) -> Iterator[None]:
    logger = logging.getLogger(module)
    level, disabled, propagate = logger.level, logger.disabled, logger.propagate
    logger.disabled = False
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    logger.addHandler(evidence)
    try:
        yield
    finally:
        logger.removeHandler(evidence)
        logger.setLevel(level)
        logger.disabled, logger.propagate = disabled, propagate


async def _run(
    env: Mapping[str, str], client_factory: Callable[[], httpx.AsyncClient] | None = None
) -> None:
    configs = {
        stage: build_live_config(InstanceKey("baiduqianfan", stage), env, attempts=1, timeout=30)
        for stage in _STAGES
    }
    # Both endpoints use the same physical member and upstream cooldown.
    gate = make_rate_gate(configs["web_search"].providers[0].credentials[0].rate_policy)
    evidence = _Evidence()
    started = time.monotonic()
    failed = False
    try:
        session = client_factory() if client_factory else direct_client(configs["web_search"])
        async with session as client:
            client.event_hooks["request"].append(evidence.request)
            client.event_hooks["response"].append(evidence.response)

            async def run_stage(stage: str) -> None:
                adapters, options = direct_adapters(configs[stage], client, rate_gate=gate)
                adapter = adapters.require_web((stage, "web"))
                if not isinstance(adapter, QianfanClient) or adapter.operation != stage:
                    raise TypeError("Expected the matching Baidu search adapter")
                try:
                    await adapter.search("Python 官方文档", effective_options=options)
                except Exception as exc:
                    code = diagnostic_fields_from_failure(exc).get("upstream_code")
                    if isinstance(code, DiagnosticText) and code.text in _KNOWN_CODES:
                        evidence.branches[stage].known_code = code.text
                    evidence.branches[stage].category = "unverified"

            with _collect_evidence(evidence, QianfanClient.__module__):
                async with asyncio.timeout(_BUDGET_SECONDS), asyncio.TaskGroup() as group:
                    for stage in _STAGES:
                        group.create_task(run_stage(stage))
    except Exception:
        failed = True

    elapsed_ms = round((time.monotonic() - started) * 1000)
    for stage, branch in evidence.branches.items():
        if branch.category == "unverified" and branch.http_status is not None:
            branch.category = "http_status" if branch.http_status >= 400 else "provider_or_schema"
        print(
            json.dumps({"stage": stage, "elapsed_ms": elapsed_ms, **asdict(branch)}, sort_keys=True)
        )
    if failed or any(
        branch.category != "verified" or branch.attempts != 1
        for branch in evidence.branches.values()
    ):
        pytest.fail("Could not verify both Baidu search branches", pytrace=False)


async def test_live_baidu_search() -> None:
    await _run(os.environ)
