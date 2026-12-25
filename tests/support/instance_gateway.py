"""Isolated instance runtime with real TOML resolution and recorded HTTP ownership."""

from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import aclosing, asynccontextmanager
from pathlib import Path

import httpx

from agent_search_gateway.config.loader import load_toml
from agent_search_gateway.config.resolve import resolve_config
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime.assembly import Runtime
from agent_search_gateway.storage.paths import RuntimePaths
from tests.support.instance_config import EXAMPLE_ENV, EXAMPLE_TOML

HTTPHandler = (
    Callable[[httpx.Request], httpx.Response]
    | Callable[[httpx.Request], Coroutine[None, None, httpx.Response]]
)


class CountingAsyncClient(httpx.AsyncClient):
    def __init__(
        self,
        handler: HTTPHandler = lambda req: httpx.Response(500),
        **kwargs: object,
    ) -> None:
        super().__init__(transport=httpx.MockTransport(handler))
        self.close_calls = 0

    async def aclose(self) -> None:
        self.close_calls += 1
        await super().aclose()


@asynccontextmanager
async def example_runtime(home: Path, respond: HTTPHandler) -> AsyncIterator[Runtime]:
    paths = RuntimePaths.from_home(home)
    paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    paths.config_file.write_text(EXAMPLE_TOML, encoding="utf-8")
    config = resolve_config(load_toml(paths.config_file), builtin_definitions(), EXAMPLE_ENV)
    clients: list[CountingAsyncClient] = []

    def factory(**kwargs: object) -> CountingAsyncClient:
        clients.append(CountingAsyncClient(respond))
        return clients[-1]

    async with aclosing(await Runtime.build(config, paths, http_client_factory=factory)) as runtime:
        assert len(clients) == 4
        yield runtime
    assert all(client.close_calls == 1 and client.is_closed for client in clients)
