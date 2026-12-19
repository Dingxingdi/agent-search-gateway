"""Semantic checks for fresh repository and installed configuration examples."""

import tomllib
from pathlib import Path

import pytest

from agent_search_gateway.config import resolve_config
from agent_search_gateway.errors import ConfigFailure
from agent_search_gateway.providers.academic.defaults import (
    build_default_academic_registry,
    build_default_oa_resolver_registry,
)
from agent_search_gateway.providers.defaults import build_default_registry


def stub_environment(data: dict[str, object]) -> dict[str, str]:
    names: set[str] = set()

    def collect(value: object) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                if key.endswith("_env") and isinstance(child, str):
                    names.add(child)
                else:
                    collect(child)
        elif isinstance(value, list):
            for child in value:
                collect(child)

    collect(data)
    return {name: "docs@example.test" if "EMAIL" in name else "x" for name in names}


# Order matters for default fan-out and Fetch fallback. Each row preserves both
# capability switches, the credential reference and the endpoint.
_WEB = [
    ("tavily", True, True, "TAVILY_API_KEY", "https://api.tavily.com"),
    ("firecrawl", True, True, "FIRECRAWL_API_KEY", "https://api.firecrawl.dev"),
    ("exa", True, True, "EXA_API_KEY", "https://api.exa.ai"),
    ("linkup", True, True, "LINKUP_API_KEY", "https://api.linkup.so"),
    ("brave", True, False, "BRAVE_API_KEY", "https://api.search.brave.com"),
    ("anysearch", True, False, "ANYSEARCH_API_KEY", "https://api.anysearch.com"),
    ("tinyfish", True, True, "TINYFISH_API_KEY", "https://api.search.tinyfish.ai"),
    ("parallel", True, True, "PARALLEL_API_KEY", "https://api.parallel.ai"),
    ("brightdata", True, True, "BRIGHTDATA_API_KEY", "https://ub.api.brightdata.com"),
    ("scrape_do", True, True, "SCRAPE_DO_API_KEY", "https://api.scrape.do"),
    ("zenrows", False, False, "ZENROWS_API_KEY", "https://api.zenrows.com"),
    ("decodo", False, False, "DECODO_API_KEY", "https://data.decodo.com"),
    ("scraperapi", True, True, "SCRAPER_API_KEY", "https://api.scraperapi.com"),
    ("scrapingant", False, True, "SCRAPINGANT_API_KEY", "https://api.scrapingant.com"),
    ("serpapi", True, False, "SERP_API_KEY", "https://serpapi.com"),
    ("jina", False, True, None, "https://r.jina.ai"),
    ("doubao", False, False, "DOUBAO_API_KEY", "https://open.feedcoopapi.com/search_api"),
    ("youcom", False, False, "YDC_API_KEY", "https://ydc-index.io"),
    ("keenable", False, False, "KEENABLE_API_KEY", "https://api.keenable.ai"),
    ("open_websearch", False, False, None, "http://127.0.0.1:3210"),
    ("baiduqianfan", False, False, "BAIDUQIANFAN_API_KEY", "https://qianfan.baidubce.com"),
    ("langsearch", False, False, "LANGSEARCH_API_KEY", "https://api.langsearch.com"),
    ("nimble", False, False, "NIMBLE_API_KEY", "https://sdk.nimbleway.com"),
    ("context_dev", False, False, "CONTEXT_DEV_API_KEY", "https://api.context.dev"),
    ("valyu", False, False, "VALYU_API_KEY", "https://api.valyu.ai"),
    ("apify", False, False, "APIFY_API_TOKEN", "https://web-search.apify.actor"),
    ("yuanbao", True, False, "YUANBAO_API_KEY", "https://api.wsa.cloud.tencent.com"),
    ("zhihu", True, False, "ZHIHU_ACCESS_SECRET", "https://developer.zhihu.com"),
    ("deepseek", False, False, "DEEPSEEK_API_KEY", "https://api.deepseek.com"),
    ("alphaxiv", False, False, "ALPHAXIV_API_KEY", "https://api.alphaxiv.org/mcp/v1"),
    ("epochal", False, False, "EPOCHAL_API_KEY", "https://api.epochal.com"),
]

_ACADEMIC = [
    ("arxiv", True, None, "https://export.arxiv.org/api/query"),
    ("semantic_scholar", True, None, "https://api.semanticscholar.org/graph/v1"),
    ("openalex", True, "OPENALEX_API_KEY", "https://api.openalex.org"),
    ("dblp", True, None, "https://dblp.org/search/publ/api"),
    ("crossref", True, None, "https://api.crossref.org"),
    ("core", True, "CORE_API_KEY", "https://api.core.ac.uk/v3"),
    ("valyu", False, "VALYU_API_KEY", "https://api.valyu.ai"),
    ("alphaxiv", False, "ALPHAXIV_API_KEY", "https://api.alphaxiv.org/mcp/v1"),
]


def assert_fresh_template(path: Path) -> None:
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    native = {
        (family, name): table["extra_body"]
        for family in ("web_providers", "academic_providers", "oa_resolvers")
        for name, table in raw[family].items()
        if "extra_body" in table
    }
    assert native == {
        ("web_providers", "linkup"): {"search": {"depth": "standard"}},
        ("academic_providers", "alphaxiv"): {"search": {"difficulty": 5}},
    }
    assert raw["academic_providers"]["arxiv"]["query_fields"] == ["ti", "abs"]
    web = raw["web_providers"]
    academic = raw["academic_providers"]
    oa = raw["oa_resolvers"]
    assert list(web) == [row[0] for row in _WEB]
    assert list(academic) == [row[0] for row in _ACADEMIC]
    assert list(oa) == ["unpaywall"]
    registry = build_default_registry()
    fetch_endpoints = {
        "tinyfish": "https://api.fetch.tinyfish.ai",
        "apify": "https://web-fetch.apify.actor",
    }
    operations = len(academic) + len(oa)
    for name, search, fetch, key, endpoint in _WEB:
        table = web[name]
        assert table["enable_search"] is search and table["enable_fetch"] is fetch, name
        capabilities = registry.require(name).capabilities
        operations += int(capabilities.search) + int(capabilities.fetch)
        [member] = table["credentials"]
        assert member.get("api_key_env") == key, name
        if name in fetch_endpoints:
            assert member["search_api_url"] == endpoint
            assert member["fetch_api_url"] == fetch_endpoints[name]
        else:
            assert member["api_url"] == endpoint, name
    assert operations == 61
    for name, enabled, key, endpoint in _ACADEMIC:
        assert academic[name]["enabled"] is enabled, name
        [member] = academic[name]["credentials"]
        assert member.get("api_key_env") == key and member["api_url"] == endpoint, name
        assert "contact_email_env" not in member

    assert {
        name: table["use_proxy"]
        for group in (web, academic, oa)
        for name, table in group.items()
        if "use_proxy" in table
    } == {"firecrawl": True, "zhihu": False, "arxiv": True, "unpaywall": True}
    assert raw["retry"] == {
        "max_attempts": 3,
        "base_delay_seconds": 0.25,
        "max_delay_seconds": 2.0,
        "request_timeout_seconds": 180.0,
    }
    assert raw["llm_providers"] == {
        "openai_main": {
            "use_proxy": True,
            "protocol": "openai",
            "api_endpoint": "chat_completions",
            "credentials": [
                {
                    "api_url": "https://api.openai.com",
                    "api_key_env": "OPENAI_API_KEY",
                    "max_concurrency": 2,
                }
            ],
            "search": {"model": "gpt-4o-mini", "extra_body": {}},
        }
    }
    assert raw["fetch_llm"] == {
        "provider_strategy": "round_robin",
        "providers": [{"provider": "openai_main", "model": "gpt-4o-mini", "extra_body": {}}],
    }
    assert raw["agent_providers"] == {
        "antigravity_main": {
            "harness": "antigravity",
            "command": "agy",
            "max_concurrency": 1,
            "timeout_seconds": 300,
            "pass_env": [],
            "search": {},
        }
    }

    unpaywall = oa["unpaywall"]
    contact = "UNPAYWALL_CONTACT_EMAIL"
    assert unpaywall["enabled"] is False
    [member] = unpaywall["credentials"]
    assert member["api_url"] == "https://api.unpaywall.org/v2"
    assert member["contact_email_env"] == contact
    env = stub_environment(raw)
    del env[contact]
    academic_registry = build_default_academic_registry()
    resolvers = build_default_oa_resolver_registry()
    fresh = resolve_config(
        raw, registry, env, academic_registry=academic_registry, oa_resolver_registry=resolvers
    )
    assert fresh.oa_resolver is None

    unpaywall["enabled"] = True
    with pytest.raises(ConfigFailure) as error:
        resolve_config(raw, registry, env, oa_resolver_registry=resolvers)
    assert error.value.code == "config_error"
    env[contact] = "docs@example.test"
    resolver = resolve_config(raw, registry, env, oa_resolver_registry=resolvers).oa_resolver
    assert resolver is not None and resolver.credentials[0].contact_email is not None
