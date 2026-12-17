"""Four-family collection and deferred Fetch through the installed clients."""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import pytest

from agent_search_gateway.paths import RuntimePaths
from tests.support.unified_search import (
    CALLS,
    LATE_LAST,
    PAPER,
    PAPER_ROW,
    UNION,
    A,
    B,
    C,
    D,
    cli,
    extension_gateway,
    frame,
    unified_gateway,
)


@pytest.mark.parametrize("client", ["agent-search-gateway", "asg", "socket"])
async def test_seven_calls_yield_five_rows_and_one_reusable_paper_body(client: str) -> None:
    async with unified_gateway() as scenario:
        if client == "socket":
            search = frame(scenario.paths, "search", scenario.request)
        else:
            search = cli(scenario.home, client, *scenario.argv)
        result = await scenario.collect(search, LATE_LAST)
        scenario.check_result(result, UNION)

        async def fetch() -> str:
            if client == "socket":
                return await cli(scenario.home, "asg", "fetch", PAPER)
            return await frame(scenario.paths, "fetch", {"url": PAPER, "focus": None})

        await scenario.check_fetch(fetch)


@pytest.mark.parametrize("variant", ["reverse", "other-landing", "oa-failure", "missing-body"])
async def test_reverse_completion_preserves_rows_and_fetch_state(variant: str) -> None:
    async with unified_gateway() as scenario:
        expected = UNION
        if variant == "other-landing":
            scenario.landing = "https://example.org/other"
            web_p = b'{"type":"web","url":"https://example.org/paper","abstract":"Web P"}\n'
            paper = PAPER_ROW.replace(b'/paper"', b'/other"')
            expected = A + web_p + B + C + D + paper
        elif variant == "oa-failure":
            scenario.fail_oa = True
            expected = UNION.replace(
                b'"is_open_access":true,"oa_status":"gold","license":"cc-by"',
                b'"is_open_access":null,"oa_status":"","license":""',
            )
        elif variant == "missing-body":
            scenario.with_body = False
        search = frame(scenario.paths, "search", scenario.request)
        result = await scenario.collect(search, tuple(reversed(CALLS)))
        scenario.check_result(result, expected)
        await scenario.check_fetch(lambda: cli(scenario.home, "asg", "fetch", PAPER))


async def test_unfamiliar_registration_routes_without_shared_code_changes() -> None:
    pytest.importorskip("mcp")
    from tests.mcp._support import http_frontend
    from tests.mcp.test_stdio import _text

    sends: list[tuple[str, dict[str, object]]] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path == "/search"
        sends.append((request.url.host, json.loads(request.content)))
        sibling = request.url.host == "first.test"
        row = {"url": "https://example.org/a", "snippet": "First A"}
        if not sibling:
            row = {"url": "https://example.org/b", "snippet": "B"}
        return httpx.Response(200, json=[row])

    fields = {"keywords": ["graph", "sampling"], "question": "Which graphs?"}
    index = {"web:ochre": [{"extra_body": {"mode": "index"}}]}
    argv = ["search", "--keywords", "graph", "sampling", "--question", "Which graphs?"]
    with TemporaryDirectory(dir="/tmp") as directory:
        home = Path(directory)
        paths = RuntimePaths.from_home(home)
        async with (
            asyncio.timeout(20),
            extension_gateway(home, respond) as runtime,
            http_frontend(home) as client,
        ):
            invalid = {
                "web:first": [{}],
                "web:ochre": [{"extra_body": {"mode": "index", "query": "private-marker"}}],
            }
            result = await client.call_tool("search", {"question": "q", "providers": invalid})
            assert _text(result, error=True) == (
                "bad_request: Invalid request. Check the supplied selectors and options."
            )
            assert not sends and not runtime.store._records
            assert not list(paths.results_dir.glob("*"))

            for frontend in ("cli", "mcp"):
                if frontend == "cli":
                    default = Path(await cli(home, "asg", *argv)).read_bytes()
                else:
                    default = _text(await client.call_tool("search", fields)).encode()
                assert default == B + A
                flexible = {
                    "query": "Which graphs?",
                    "mode": "flexible",
                    "filters": {"region": "all"},
                }
                assert sorted(sends) == [
                    ("east.test", flexible),
                    ("first.test", {"query": "Which graphs?"}),
                ]
                sends.clear()
                if frontend == "cli":
                    path = await cli(home, "asg", *argv, "--providers", json.dumps(index))
                    selected = Path(path).read_bytes()
                else:
                    selected = _text(
                        await client.call_tool("search", {**fields, "providers": index})
                    ).encode()
                assert selected == B
                terms = {"query": "graph sampling", "mode": "index", "filters": {"region": "all"}}
                assert sends == [("west.test", terms)]
                sends.clear()

            missing = {"question": "q", "providers": index}
            result = await client.call_tool("search", missing)
            assert _text(result, error=True).startswith("no_search_providers:")
            assert not sends
            result = await client.call_tool("search", {**missing, "include_others": True})
            assert _text(result).encode() == A
            assert sends == [("first.test", {"query": "q"})]
