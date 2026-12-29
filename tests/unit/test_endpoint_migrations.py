"""Endpoint migrations through config validation and real native bindings."""

import httpx
import pytest

from agent_search_gateway.config.resolve import collect_config, resolve_config
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.results import KeywordSearchHit, URLFetchCandidate
from agent_search_gateway.errors import ConfigFailure
from agent_search_gateway.providers.native.pooled import PooledWebProvider
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime.bindings import build_bindings
from agent_search_gateway.url_normalization import normalize_url
from tests.support.instance_config import runtime_config, runtime_environment


def test_disabled_context_dev_search_migration_preserves_name() -> None:
    catalog = builtin_definitions()
    env = runtime_environment()
    row = {"name": "web_search", "interface": "web", "endpoint": "web_search", "enabled": False}
    data = runtime_config(
        {
            "context_dev": {"instances": [row]},
            "brave": {
                "instances": [{**row, "enabled": True}],
                "credentials": [{"api_url": "https://brave.test", "api_key_env": "ENV_A"}],
            },
        }
    )
    path = "providers.context_dev.instances[0].endpoint"
    result = collect_config(data, catalog, env)
    assert result.config is None
    assert [issue.path for issue in result.issues] == [path]
    assert 'from "web_search" to "search"' in result.issues[0].message
    assert "Keep the instance name" in result.issues[0].message
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, catalog, env)
    assert caught.value.message == result.issues[0].message
    assert set(catalog["context_dev"].endpoints) == {"search", "web_scrape"}

    row["endpoint"] = "search"
    resolve_config(data, catalog, env)


async def test_disabled_zenrows_scrape_points_to_fetch_without_alias() -> None:
    catalog = builtin_definitions()
    env = runtime_environment()
    rows = [
        {"name": "web", "interface": "web", "endpoint": "fetch", "enabled": True},
        {"name": "fetch", "interface": "fetch", "endpoint": "scrape", "enabled": False},
    ]
    data = runtime_config(
        {
            "zenrows": {
                "instances": rows,
                "credentials": [{"api_url": "https://zenrows.test", "api_key_env": "ENV_A"}],
            },
            **{name: {"instances": [dict(rows[1])]} for name in ("decodo", "firecrawl")},
        }
    )
    path = "providers.zenrows.instances[1].endpoint"
    result = collect_config(data, catalog, env)
    assert result.config is None
    assert [issue.path for issue in result.issues] == [path]
    assert 'from "scrape" to "fetch"' in result.issues[0].message
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, catalog, env)
    assert caught.value.message == result.issues[0].message
    assert set(catalog["zenrows"].endpoints) == {"fetch"}

    rows[1].update(endpoint="fetch", enabled=True)
    config = resolve_config(data, catalog, env)
    target = normalize_url("https://article.test/page")
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if "extract" in request.url.params:
            return httpx.Response(200, json={"parsed": {"organic_results": [{"url": target}]}})
        return httpx.Response(200, text="# Article")

    bindings = await build_bindings(
        config,
        http_client_factory=lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    try:
        assert not requests
        web = bindings.search_view[InstanceKey("zenrows", "web")].target
        fetch = bindings.fetch_view[InstanceKey("zenrows", "fetch")].fetch_provider()
        assert isinstance(web, PooledWebProvider)
        assert await web.search("C++ & web") == [KeywordSearchHit(target)]
        assert await fetch.fetch(target) == URLFetchCandidate("# Article", "# Article")
    finally:
        await bindings.aclose()

    search, page = requests
    for request in requests:
        assert request.method == "GET"
        assert str(request.url.copy_with(query=None)) == "https://zenrows.test/v1/"
    assert search.url.params.multi_items() == [
        ("apikey", env["ENV_A"]),
        ("url", "https://www.google.com/search?q=C%2B%2B+%26+web"),
        ("extract", "auto"),
    ]
    assert page.url.params.multi_items() == [
        ("apikey", env["ENV_A"]),
        ("url", target),
        ("response_type", "markdown"),
    ]
