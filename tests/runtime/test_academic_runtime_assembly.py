import asyncio
import json
from pathlib import Path

import httpx
import pytest

from agent_search_gateway.config import resolve_config
from agent_search_gateway.paths import RuntimePaths
from agent_search_gateway.providers.academic.defaults import (
    build_default_academic_registry,
    build_default_oa_resolver_registry,
)
from agent_search_gateway.providers.academic.valyu import ValyuProvider
from agent_search_gateway.providers.defaults import build_default_registry
from agent_search_gateway.providers.http import HttpJsonExecutor
from agent_search_gateway.providers.pooled import PooledAcademicProvider, PooledWebProvider
from agent_search_gateway.runtime import Runtime
from tests.runtime.conftest import configured_capacity
from tests.runtime.test_runtime_assembly import _config, _CountingAsyncClient


async def test_runtime_instantiates_only_enabled_academic_providers_in_configured_order(
    tmp_path: Path,
) -> None:
    web_registry = build_default_registry()
    academic_registry = build_default_academic_registry()
    resolver_registry = build_default_oa_resolver_registry()
    raw = _config()
    raw["academic_providers"] = {
        "core": {
            "enabled": True,
            "credentials": [{"api_key_env": "ENV_CORE", "max_concurrency": 4}],
        },
        "arxiv": {"enabled": False},
        "openalex": {
            "enabled": True,
            "credentials": [{"api_key_env": "ENV_A", "max_concurrency": 2}],
        },
    }
    resolved = resolve_config(
        raw,
        web_registry,
        {
            "ENV_A": "x",
            "ENV_B": "x",
            "ENV_C": "x",
            "ENV_D": "x",
            "ENV_E": "x",
            "ENV_F": "x",
            "ENV_CORE": "x",
        },
        academic_registry=academic_registry,
        oa_resolver_registry=resolver_registry,
    )
    clients: list[_CountingAsyncClient] = []

    def client_factory(**kwargs: object) -> httpx.AsyncClient:
        client = _CountingAsyncClient()
        clients.append(client)
        return client

    runtime = await Runtime.build(
        resolved,
        RuntimePaths.from_home(tmp_path),
        registry=web_registry,
        academic_registry=academic_registry,
        oa_resolver_registry=resolver_registry,
        http_client_factory=client_factory,
    )
    assert [provider.name for provider in runtime.academic_search_providers] == [
        "core",
        "openalex",
    ]
    assert runtime.oa_resolver is None
    assert [configured_capacity(p).limit for p in runtime.academic_search_providers] == [4, 2]
    assert (
        runtime.search_orchestrator._paper_aggregator
        is runtime.paper_search_orchestrator.aggregator
    )
    assert runtime.search_orchestrator._paper_resolver is runtime.paper_search_orchestrator.resolver
    assert runtime.search_orchestrator._store is runtime.paper_search_orchestrator.store

    await runtime.aclose()
    assert all(client.close_calls == 1 for client in clients)


@pytest.mark.parametrize("web, academic", [(True, False), (False, True), (True, True)])
async def test_valyu_categories_select_independent_members(
    tmp_path: Path, web: bool, academic: bool
) -> None:
    from tests.runtime.test_new_web_runtime_assembly import _config as web_config

    ref = "VALYU_API_KEY"

    def members(category: str) -> list[dict[str, object]]:
        return [
            {
                "api_key_env": ref,
                "api_url": f"https://{category}-{index}.test",
                "max_concurrency": 1,
                "rate_limits": [{"requests": 1, "period_seconds": 600}],
            }
            for index in range(2)
        ]

    raw = web_config(
        {
            "valyu": {
                "enable_search": web,
                "enable_fetch": web,
                "credentials": members("web"),
                "credential_strategy": "fill_first",
            }
        }
    )
    raw["academic_providers"] = {
        "valyu": {
            "enabled": academic,
            "credentials": members("academic"),
            "credential_strategy": "fill_first",
        }
    }
    calls: list[tuple[str, str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        kind = body["search_type"]
        assert request.method == "POST" and request.url.path == "/v1/search"
        assert body == {
            "query": "topic",
            "max_num_results": 10,
            "response_length": 1000,
            "search_type": kind,
            **({"included_sources": ["academic"]} if kind == "proprietary" else {}),
        }
        calls.append((request.url.host, kind))
        return httpx.Response(200, json={"success": True, "results": []})

    runtime = await Runtime.build(
        resolve_config(
            raw,
            build_default_registry(),
            dict.fromkeys((ref, "TEST_LLM"), "fixture"),
            academic_registry=build_default_academic_registry(),
        ),
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **kwargs: httpx.AsyncClient(
            transport=httpx.MockTransport(respond), **kwargs
        ),
    )
    try:
        assert [p.name for p in runtime.web_search_providers] == (["valyu"] if web else [])
        assert [p.name for p in runtime.academic_search_providers] == (
            ["valyu"] if academic else []
        )
        assert runtime.oa_resolver is None
        if web:
            [search] = runtime.web_search_providers
            assert await search.search("topic") == []
            assert calls == [("web-0.test", "web")]
        if academic:
            [paper] = runtime.academic_search_providers
            assert isinstance(paper, PooledAcademicProvider)
            if web:
                [fetch] = runtime.web_fetch_providers
                assert isinstance(fetch, PooledWebProvider)
                w, a = fetch._pool._members[0], paper._pool._members[0]
                assert w.rate is not None and a.rate is not None and w.rate is not a.rate
                assert w.capacity is not a.capacity
                assert w.rate.next_available_in_seconds() > 0
                assert a.rate.next_available_in_seconds() == 0
                assert isinstance(a.adapter, ValyuProvider)
                assert isinstance(a.adapter._executor, HttpJsonExecutor)
                assert a.adapter._executor._rate_gate is a.rate
                reservation = await fetch.try_reserve_fetch()
                assert reservation is not None
                try:
                    assert reservation.index == 1
                    assert reservation.member.capacity is not None
                    assert reservation.member.capacity.in_use == 1
                    async with asyncio.timeout(2):
                        assert await paper.search("topic") == []
                finally:
                    await reservation.release()
            else:
                assert await paper.search("topic") == []
            assert calls == ([("web-0.test", "web")] if web else []) + [
                ("academic-0.test", "proprietary")
            ]
    finally:
        await runtime.aclose()


async def test_academic_and_oa_credential_endpoints_and_contacts(tmp_path: Path) -> None:
    raw = _config()
    raw["web_providers"] = {}
    raw["academic_providers"] = {
        "crossref": {
            "enabled": True,
            "credentials": [
                {"api_url": f"https://crossref-{i}.test", "contact_email_env": env}
                for i, env in enumerate(("FIRST", "SECOND"))
            ],
        }
    }
    raw["oa_resolvers"] = {
        "unpaywall": {
            "enabled": True,
            "credentials": [
                {"api_url": f"https://oa-{i}.test", "contact_email_env": env}
                for i, env in enumerate(("FIRST", "SECOND"))
            ],
        }
    }
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.host.startswith("oa-"):
            return httpx.Response(404)
        return httpx.Response(200, json={"message": {"items": []}})

    env = {
        "FIRST": "first@example.test",
        "SECOND": "second@example.test",
        "ENV_D": "example",
        "ENV_E": "example",
    }
    config = resolve_config(
        raw,
        build_default_registry(),
        env,
        academic_registry=build_default_academic_registry(),
        oa_resolver_registry=build_default_oa_resolver_registry(),
    )
    runtime = await Runtime.build(
        config,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    try:
        (provider,) = runtime.academic_search_providers
        assert runtime.oa_resolver is not None
        for _ in range(2):
            assert await provider.search("test query") == []
            assert await runtime.oa_resolver.resolve("10.1234/example") is None
        assert [r.url.host for r in requests] == [
            "crossref-0.test",
            "oa-0.test",
            "crossref-1.test",
            "oa-1.test",
        ]
        assert [r.url.params.get("email") or r.url.params["mailto"] for r in requests] == [
            env["FIRST"],
            env["FIRST"],
            env["SECOND"],
            env["SECOND"],
        ]
    finally:
        await runtime.aclose()
