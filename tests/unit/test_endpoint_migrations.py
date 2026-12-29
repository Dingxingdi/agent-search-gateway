"""Endpoint migrations through config validation and real native bindings."""

import tomllib
from pathlib import Path

import httpx
import pytest

from agent_search_gateway.config.resolve import collect_config, resolve_config
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.results import KeywordSearchHit, URLFetchCandidate
from agent_search_gateway.doctor import run_doctor
from agent_search_gateway.errors import ConfigFailure
from agent_search_gateway.providers.native.pooled import PooledWebProvider
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime.bindings import build_bindings
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.url_normalization import normalize_url
from tests.support.instance_config import (
    PROCESSOR_TOML,
    PUBLIC_POOL_TOML,
    runtime_config,
    runtime_environment,
)


@pytest.mark.parametrize("host", ["SDK.NIMBLEWAY.COM", "SDK.NIMBLEWAY.COM."])
def test_nimble_legacy_host_is_matched_as_a_hostname(host: str) -> None:
    catalog = builtin_definitions()
    env = runtime_environment()
    row = {"name": "search", "interface": "web", "endpoint": "search", "enabled": False}
    legacy = {"api_url": f"https://{host}:443/p"}
    data = runtime_config(
        {
            "nimble": {
                "instances": [row],
                "credentials": [{"api_url": "https://gateway.test"}, legacy],
            }
        }
    )
    result = collect_config(data, catalog, env)
    assert result.config is None
    [issue] = result.issues
    assert issue.path == "providers.nimble.credentials[1].api_url"
    assert "https://api.nimbleway.com" in issue.message
    assert ":443" not in issue.message and "/p" not in issue.message
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, catalog, env)
    assert caught.value.message == issue.message

    legacy["api_url"] = "https://sdk.nimbleway.com:8443/private?private_token=1"
    data["retry"] = {"max_attempts": 0}
    migration, retry = collect_config(data, catalog, env).issues
    assert migration == issue and retry.path == "retry.max_attempts"


@pytest.mark.parametrize(
    ("provider", "base"),
    [
        ("nimble", "https://sdk.nimbleway.com.test"),
        ("nimble", "https://other.sdk.nimbleway.com"),
        ("nimble", "https://gateway.test/sdk.nimbleway.com"),
        ("nimble", "https://gateway.test/?target=sdk.nimbleway.com"),
        ("nimble", "https://gateway.test:8443/prefix/"),
        ("tavily", "https://sdk.nimbleway.com"),
    ],
)
def test_nimble_migration_leaves_other_bases_unchanged(provider: str, base: str) -> None:
    data = runtime_config(
        {
            provider: {
                "instances": [{"name": "search", "interface": "web", "endpoint": "search"}],
                "credentials": [{"api_url": base, "api_key_env": "ENV_A"}],
            }
        }
    )
    config = resolve_config(data, builtin_definitions(), runtime_environment())
    [member] = next(p for p in config.providers if p.name == provider).http_credentials
    assert member.options["api_url"] == base


@pytest.mark.parametrize(
    "base",
    [
        "https://sdk.nimbleway.com:invalid",
        "https://sdk.nimbleway.com:65536",
        "https://sdk.nimbleway.com:0",
        "https://[sdk.nimbleway.com",
        "ftp://sdk.nimbleway.com",
    ],
)
def test_invalid_nimble_url_gets_only_the_normal_url_error(base: str) -> None:
    data = runtime_config(
        {
            "nimble": {
                "instances": [{"name": "web", "interface": "web", "endpoint": "search"}],
                "credentials": [{"api_url": base, "api_key_env": "ENV_A"}],
            }
        }
    )
    [issue] = collect_config(data, builtin_definitions(), runtime_environment()).issues
    assert issue.path == "providers.nimble.credentials[0].api_url"
    assert issue.message == f"{issue.path} must be a non-empty HTTP(S) URL"


async def test_context_search_reports_both_removed_fields_on_one_disabled_row(
    tmp_path: Path,
) -> None:
    catalog = builtin_definitions()
    env = {"POST_KEY": "synthetic"}
    source = (
        PROCESSOR_TOML
        + PUBLIC_POOL_TOML
        + """
        [providers.context_dev]
        credentials = [{api_url = "https://context.test", api_key_env = "POST_KEY"}]

        [[providers.context_dev.instances]]
        name = "read"
        interface = "fetch"
        endpoint = "web_scrape"

        [[providers.context_dev.instances]]
        name = "web_search"
        interface = "web"
        endpoint = "web_search"
        enabled = false
        extra_body = {numResults = 7, limit = 10}
    """
    )
    data = tomllib.loads(source)
    path = "providers.context_dev.instances[1]"
    result = collect_config(data, catalog, env)
    assert result.config is None
    assert [issue.path for issue in result.issues] == [
        f"{path}.endpoint",
        f"{path}.extra_body.numResults",
    ]
    assert 'from "web_search" to "search"' in result.issues[0].message
    assert "limit" in result.issues[1].message
    paths = RuntimePaths.from_home(tmp_path)
    paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    paths.config_file.write_text(source)
    report = await run_doctor(paths, environ=env)
    assert report.exit_code == 1
    assert all(
        issue.message in check.message
        for issue, check in zip(result.issues, report.checks[:2], strict=True)
    )
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, catalog, env)
    assert caught.value.message == result.issues[0].message

    row = data["providers"]["context_dev"]["instances"][1]
    row.update(endpoint="search", extra_body={"numResults": 7})
    [issue] = collect_config(data, catalog, env).issues
    assert issue.path == f"{path}.extra_body.numResults" and "limit" in issue.message
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, catalog, env)
    assert caught.value.message == issue.message


@pytest.mark.parametrize("endpoint", ["search", "web_search"])
def test_context_search_reports_independent_limit_and_migration_errors(endpoint: str) -> None:
    row = {
        "name": "web_search",
        "interface": "web",
        "endpoint": endpoint,
        "extra_body": {"limit": False, "numResults": 10},
    }
    data = runtime_config(
        {
            "context_dev": {
                "instances": [row],
                "credentials": [{"api_url": "https://context.test", "api_key_env": "ENV_A"}],
            }
        }
    )
    path = "providers.context_dev.instances[0]"
    result = collect_config(data, builtin_definitions(), runtime_environment())
    expected = [f"{path}.endpoint"] if endpoint == "web_search" else []
    assert [issue.path for issue in result.issues] == [
        *expected,
        f"{path}.extra_body.numResults",
        f"{path}.extra_body.limit",
    ]


@pytest.mark.parametrize(
    ("provider", "endpoint", "interface", "options", "errors"),
    [
        (
            "context_dev",
            "web_search",
            "web",
            {"numResults": 0, "limit": False, "query": "private-marker"},
            ["endpoint", "extra_body.numResults", "extra_body.limit", "extra_body"],
        ),
        ("zenrows", "scrape", "web", {"extract": "private-marker"}, ["endpoint", "extra_body"]),
        ("zenrows", "scrape", "fetch", {"url": "private-marker"}, ["endpoint", "extra_body"]),
        ("context_dev", "search", "fetch", {"queries": []}, ["interface", "extra_body"]),
        ("zenrows", "fetch", "academic", {"url": "private-marker"}, ["interface"]),
        ("context_dev", "unknown", "web", {"query": "private-marker"}, ["endpoint"]),
    ],
)
def test_invalid_binding_checks_only_unambiguous_native_options(
    provider: str, endpoint: str, interface: str, options: dict[str, object], errors: list[str]
) -> None:
    row = {
        "name": "migrating",
        "interface": interface,
        "endpoint": endpoint,
        "enabled": False,
        "extra_body": options,
    }
    data = runtime_config({provider: {"instances": [row]}})
    catalog = builtin_definitions()
    env = runtime_environment()
    result = collect_config(data, catalog, env)
    assert result.config is None
    assert [issue.path for issue in result.issues] == [
        f"providers.{provider}.instances[0].{field}" for field in errors
    ]
    assert "private-marker" not in repr(result.issues)
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, catalog, env)
    assert caught.value.message == result.issues[0].message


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


@pytest.mark.parametrize(
    "query",
    ["url=fixed", "u%72l=&url=fixed", "api%6bey=", "extract", "response%5Ftype=html"],
)
def test_zenrows_rejects_owned_query_fields_before_assembly(query: str) -> None:
    rows = [
        {"name": "web", "interface": "web", "endpoint": "fetch"},
        {"name": "fetch", "interface": "fetch", "endpoint": "fetch", "enabled": False},
    ]
    data = runtime_config(
        {
            "zenrows": {
                "instances": rows,
                "credentials": [
                    {"api_url": "https://zenrows.test", "api_key_env": "ENV_A"},
                    {
                        "api_url": f"https://gateway.test/prefix?tenant=private-marker&{query}",
                        "api_key_env": "ENV_A",
                    },
                ],
            }
        }
    )
    catalog = builtin_definitions()
    env = runtime_environment()
    result = collect_config(data, catalog, env)
    assert result.config is None
    assert [(issue.path, issue.related) for issue in result.issues] == [
        (f"providers.zenrows.instances[{i}].extra_body", "providers.zenrows.credentials[1]")
        for i in (0, 1)
    ]
    assert "private-marker" not in repr(result.issues)
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, catalog, env)
    assert caught.value.message == result.issues[0].message


async def test_disabled_zenrows_scrape_points_to_fetch_without_alias() -> None:
    catalog = builtin_definitions()
    env = runtime_environment()
    base = "https://zenrows.test/prefix/?tenant=url%3Dfixed&trace=extract"
    rows = [
        {"name": "web", "interface": "web", "endpoint": "fetch", "enabled": True},
        {"name": "fetch", "interface": "fetch", "endpoint": "scrape", "enabled": False},
    ]
    data = runtime_config(
        {
            "zenrows": {
                "instances": rows,
                "credentials": [{"api_url": base, "api_key_env": "ENV_A"}],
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
        assert str(request.url.copy_with(query=None)) == "https://zenrows.test/prefix/v1/"
    assert search.url.params.multi_items() == [
        ("tenant", "url=fixed"),
        ("trace", "extract"),
        ("apikey", env["ENV_A"]),
        ("url", "https://www.google.com/search?q=C%2B%2B+%26+web"),
        ("extract", "auto"),
    ]
    assert page.url.params.multi_items() == [
        ("tenant", "url=fixed"),
        ("trace", "extract"),
        ("apikey", env["ENV_A"]),
        ("url", target),
        ("response_type", "markdown"),
    ]
