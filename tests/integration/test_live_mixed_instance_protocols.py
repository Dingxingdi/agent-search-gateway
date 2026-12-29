"""Two independent opt-in checks of one operator-confirmed LLM gateway."""

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from agent_search_gateway.contracts.execution import LLMInvocation
from agent_search_gateway.providers.llm.pooled import PooledLLMClient
from agent_search_gateway.runtime.bindings import build_bindings
from tests.support.live_config import MixedGroup, mixed_config
from tests.support.mixed_llm import ENDPOINTS

_SHAPES = {
    "chat_completions": "choices",
    "responses": "output",
    "messages": "content",
    "interactions": "steps",
}


@dataclass
class _Attempt:
    member: int
    path: str
    status: int | None = None
    shape: str = "none"
    has_error: bool = False


async def run_probe(
    env: Mapping[str, str],
    group: MixedGroup,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> None:
    config = mixed_config(env, group)
    (gateway,) = config.providers
    members = enumerate(gateway.http_credentials, 1)
    attempts: list[_Attempt] = []

    def client(**kwargs: Any) -> httpx.AsyncClient:
        index, member = next(members)
        base = str(member.options["api_url"]).rstrip("/")

        async def request_hook(request: httpx.Request) -> None:
            endpoint = row.endpoint
            assert endpoint is not None
            _, suffix, header = ENDPOINTS[endpoint]
            prefix = "Bearer " if header == "authorization" else ""
            if (
                request.method != "POST"
                or request.url != httpx.URL(base + suffix)
                or member.api_key is None
                or request.headers.get_list(header) != [prefix + member.api_key.reveal()]
            ):
                raise ValueError("unexpected mixed gateway request")
            attempts.append(_Attempt(index, endpoint))

        return httpx.AsyncClient(
            event_hooks={"request": [request_hook], "response": [_observe_response]},
            transport=transport,
            **kwargs,
        )

    async def _observe_response(response: httpx.Response) -> None:
        attempt = attempts[-1]
        attempt.status = response.status_code
        await response.aread()
        try:
            payload = response.json()
        except (ValueError, RecursionError):
            attempt.shape = "invalid_json"
            return
        attempt.has_error = isinstance(payload, dict) and bool(payload.get("error"))
        shape = _SHAPES[attempt.path]
        attempt.shape = (
            shape if isinstance(payload, dict) and isinstance(payload.get(shape), list) else "other"
        )

    bindings = await build_bindings(config, http_client_factory=client)
    try:
        for row in gateway.instances:
            if row.interface != "processing":
                continue
            attempts.clear()
            parsed = False
            try:
                bound = bindings.directory[row.key]
                invocation = bound.resolved.invocation
                assert isinstance(invocation, LLMInvocation)
                assert isinstance(bound.target, PooledLLMClient)
                reply = await bound.target.complete_text(
                    invocation, ({"role": "user", "content": "Reply with the word OK."},)
                )
                assert row.endpoint is not None
                parsed = bool(
                    reply.strip()
                    and attempts
                    and attempts[-1].status is not None
                    and 200 <= attempts[-1].status < 300
                    and not attempts[-1].has_error
                    and attempts[-1].shape == _SHAPES[row.endpoint]
                )
                if not parsed:
                    raise ValueError("missing successful mixed gateway observation")
            finally:
                if not attempts:
                    print(f"path={row.endpoint} attempts=0 parsed=False")
                for number, attempt in enumerate(attempts, 1):
                    print(
                        f"member={attempt.member} path={attempt.path} status={attempt.status} "
                        f"shape={attempt.shape} attempt={number} "
                        f"parsed={parsed and number == len(attempts)}"
                    )
    finally:
        await bindings.aclose()


@pytest.mark.parametrize("group", ["openai", "cross"])
async def test_live_mixed_instance_protocols(
    group: MixedGroup, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.CRITICAL + 1)
    try:
        await run_probe(os.environ, group)
        return
    except Exception:
        # Config, transport and decoder exceptions can contain private operator data.
        pass
    pytest.fail(f"{group} gateway check failed", pytrace=False)
