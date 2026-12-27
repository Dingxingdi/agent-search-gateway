"""Synthetic traffic for observing real Runtime assembly without upstream I/O."""

import asyncio
import json
import re
import tomllib
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest

from agent_search_gateway.config import load_toml, resolve_config
from agent_search_gateway.credentials.pool import CredentialPool
from agent_search_gateway.credentials.rate_limit import make_rate_gate
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime.assembly import Runtime
from agent_search_gateway.runtime.bindings import bind_processing
from agent_search_gateway.runtime.resources import HttpClientFactory
from agent_search_gateway.storage.paths import RuntimePaths
from tests.support.controlled import ManualClock

MIGRATION_ENV = {"KEY_A": "shared", "KEY_B": "shared", "KEY_C": "independent"}
MIGRATION_CALLS = (
    ("deepseek", "web", 0),
    ("deepseek_llm", "web", 0),
    ("deepseek_llm", "academic", 0),
    ("valyu", "academic", 0),
    ("antigravity", "web", 0),
    ("antigravity", "academic", 0),
)


def migration_example() -> tuple[dict[str, Any], dict[str, Any]]:
    """Exercise the same operator-facing configuration through each frontend."""
    policy = Path(__file__).parents[2] / "docs/public-interface.md"
    text = policy.read_text(encoding="utf-8")
    section = text.partition("### Unified provider migration example")[2]
    assert section, "Missing unified provider migration example"
    section = section.split("\n### ", 1)[0]
    (toml,) = re.findall(r"```toml\n(.*?)```", section, re.S)
    (request,) = re.findall(r"```json\n(.*?)```", section, re.S)
    return tomllib.loads(toml), json.loads(request)


_QUOTA_TOML = """
[retry]
max_attempts = 2

[providers.deepseek]
instances = [{interface="web",endpoint="search", name = "web", enabled = true }]
use_proxy = true
[[providers.deepseek.credentials]]
api_url = "https://a.test"
api_key_env = "KEY_A"
max_concurrency = 1
rate_limits = [{ requests = 2, period_seconds = 10 }]

[providers.deepseek_llm]
type = "llm"
use_proxy = false
[[providers.deepseek_llm.instances]]
name = "web"
interface = "web"
protocol = "openai"
endpoint = "chat_completions"
enabled = true
model = "model"

[[providers.deepseek_llm.instances]]
name = "processing"
interface = "processing"
protocol = "openai"
endpoint = "chat_completions"
enabled = true
model = "model"

[[providers.deepseek_llm.credentials]]
api_url = "https://b.test"
api_key_env = "KEY_B"
max_concurrency = 1
rate_limits = [{ requests = 2, period_seconds = 10 }]

[providers.valyu]
instances = [{endpoint="search", name = "web", interface = "web", enabled = true }]
[[providers.valyu.credentials]]
api_url = "https://c.test"
api_key_env = "KEY_C"

[fetch_llm]
providers = [{ provider = "deepseek_llm", instance = "processing" }]
"""


class QuotaClock(ManualClock):
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__()
        self._waiting: asyncio.Queue[float] = asyncio.Queue()
        for factory in (CredentialPool, HttpExecutor, make_rate_gate):
            monkeypatch.setattr(
                f"agent_search_gateway.runtime.resources.{factory.__name__}",
                partial(factory, monotonic=self.monotonic, sleep=self.sleep),
            )

        monkeypatch.setattr(
            "agent_search_gateway.runtime.assembly.bind_processing",
            partial(bind_processing, monotonic=self.monotonic),
        )

    async def sleep(self, seconds: float) -> None:
        self._waiting.put_nowait(self.now + seconds)
        await super().sleep(seconds)

    async def wait_until_sleeping(self, deadline: float) -> None:
        assert await self._waiting.get() == deadline


@asynccontextmanager
async def quota_runtime(
    home: Path, toml: str, env: dict[str, str], factory: HttpClientFactory
) -> AsyncIterator[Runtime]:
    paths = RuntimePaths(home / "config.toml", home / "daemon.sock", home / "results")
    paths.config_file.write_text(toml, encoding="utf-8")
    config = resolve_config(load_toml(paths.config_file), builtin_definitions(), env)
    runtime = await Runtime.build(config, paths, http_client_factory=factory)
    try:
        yield runtime
    finally:
        await runtime.aclose()


class QuotaTraffic:
    def __init__(self, clock: ManualClock, *, cooldown: bool = False) -> None:
        self.cooldown = cooldown
        self.clock = clock
        self.times: dict[str, list[float]] = {"A": [], "B": [], "C": []}
        self.proxy: list[bool] = []

    def runtime(self, home: Path, env: dict[str, str]) -> AbstractAsyncContextManager[Runtime]:
        return quota_runtime(home, _QUOTA_TOML, env, partial(self._client, env))

    def _client(self, env: dict[str, str], **kwargs: object) -> httpx.AsyncClient:
        label = "ABC"[len(self.proxy)]
        key = env[f"KEY_{label}"]
        self.proxy.append(kwargs.get("trust_env") is not False)

        def respond(request: httpx.Request) -> httpx.Response:
            assert request.url.host == f"{label.lower()}.test"
            header = "x-api-key" if label == "C" else "authorization"
            if request.headers.get(header) != (key if label == "C" else f"Bearer {key}"):
                raise AssertionError(f"Incorrect authentication on client {label}")
            self.times[label].append(self.clock.now)
            if label == "A":
                if len(self.times[label]) == 1:
                    return httpx.Response(503, headers={"Retry-After": "1"}, json={})
                if self.cooldown:
                    return httpx.Response(429, headers={"Retry-After": "20"}, json={})
                return httpx.Response(200, json={"results": []})
            if label == "B":
                return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})
            return httpx.Response(200, json={"success": True, "results": []})

        return httpx.AsyncClient(transport=httpx.MockTransport(respond))
