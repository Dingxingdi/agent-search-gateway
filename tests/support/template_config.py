"""Semantic checks for fresh repository and installed configuration examples."""

import tomllib
from pathlib import Path
from typing import Any

import pytest

import agent_search_gateway
from agent_search_gateway.config.connections import ResolvedProvider
from agent_search_gateway.config.resolve import ResolvedConfig, resolve_config
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.errors import ConfigFailure
from agent_search_gateway.providers.native.registry import builtin_definitions
from tests.support.endpoint_cases import ENDPOINT_CASES


def stub_environment(data: dict[str, object]) -> dict[str, str]:
    environ: dict[str, str] = {}

    def collect(value: object) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                if key.endswith("_env") and isinstance(child, str):
                    environ[child] = (
                        "docs@example.test" if key == "contact_email_env" else f"synthetic-{child}"
                    )
                else:
                    collect(child)
        elif isinstance(value, list):
            for child in value:
                collect(child)

    collect(data)
    return environ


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
    ("nimble", False, False, "NIMBLE_API_KEY", "https://api.nimbleway.com"),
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
    ("dblp", True, None, "https://api.dblp.org/v1/search/publ/api"),
    ("crossref", True, None, "https://api.crossref.org"),
    ("core", True, "CORE_API_KEY", "https://api.core.ac.uk/v3"),
    ("valyu", False, "VALYU_API_KEY", "https://api.valyu.ai"),
    ("alphaxiv", False, "ALPHAXIV_API_KEY", "https://api.alphaxiv.org/mcp/v1"),
]


# User-facing selectors are independent of endpoint spelling and registry aliases.
_INSTANCE_NAMES: dict[str, tuple[str, ...]] = {
    "tavily": ("search", "extract"),
    "firecrawl": ("search", "scrape"),
    "exa": ("search", "contents"),
    "linkup": ("search", "fetch"),
    "brave": ("web_search",),
    "anysearch": ("search",),
    "tinyfish": ("search", "fetch"),
    "parallel": ("search", "extract"),
    "brightdata": ("web", "fetch"),
    "scrape_do": ("google_search", "scrape"),
    "zenrows": ("web", "fetch"),
    "decodo": ("search", "scrape"),
    "scraperapi": ("google_search", "scrape"),
    "scrapingant": ("markdown",),
    "serpapi": ("search",),
    "jina": ("reader",),
    "doubao": ("web_search", "fetch"),
    "youcom": ("search", "contents"),
    "keenable": ("search", "fetch"),
    "open_websearch": ("search", "fetch_web"),
    "baiduqianfan": ("web_search", "agentic_search"),
    "langsearch": ("web_search",),
    "nimble": ("search", "extract"),
    "context_dev": ("web_search", "web_scrape"),
    "valyu": ("web", "academic", "contents"),
    "apify": ("web_search", "web_fetch"),
    "yuanbao": ("search_pro",),
    "zhihu": ("zhihu_search", "global_search"),
    "deepseek": ("search", "fetch"),
    "alphaxiv": ("discover_papers", "lookup_paper", "get_paper_content"),
    "epochal": ("search", "fetch"),
    "arxiv": ("query",),
    "semantic_scholar": ("paper_search",),
    "openalex": ("works",),
    "dblp": ("search_publ",),
    "crossref": ("works",),
    "core": ("search_works",),
    "unpaywall": ("doi",),
}

_WINDOWS = {
    "anysearch": [(10, 1)],
    "baiduqianfan": [(3, 1)],
    "brave": [(50, 1)],
    "brightdata": [(1000, 60)],
    "core": [(1, 10)],
    "crossref": [(1, 1)],
    "dblp": [(20, 10), (120, 60)],
    "decodo": [(10, 1)],
    "deepseek": [(25, 1)],
    "doubao": [(10, 1)],
    "exa": [(10, 1)],
    "firecrawl": [(10, 60)],
    "jina": [(20, 60)],
    "keenable": [(10, 1)],
    "langsearch": [(5, 1)],
    "linkup": [(10, 1)],
    "openalex": [(30, 1)],
    "parallel": [(600, 60)],
    "semantic_scholar": [(1, 1)],
    "serpapi": [(50, 3600)],
    "tavily": [(100, 60)],
    "tinyfish": [(30, 60), (500, 3600), (1000, 86400)],
    "unpaywall": [(100000, 86400)],
    "youcom": [(10, 1)],
    "yuanbao": [(5, 1)],
}
_INTERVALS = {"arxiv": 3, "dblp": 0.5, "openalex": 0.5}
_CAPACITIES = {
    "antigravity": 1,
    "arxiv": 1,
    "crossref": 1,
    "openai_main": 2,
    "openai_responses": 2,
    "scrape_do": 5,
    "scraperapi": 5,
    "scrapingant": 1,
    "zenrows": 5,
}


TemplateInstance = tuple[
    InstanceKey, str | None, str | None, str, bool, str | None, dict[str, object]
]


def expected_template_instances(*, free_youcom: bool) -> list[TemplateInstance]:
    """Expand the original switches over the independent endpoint inventory."""
    switches = {name: {"web": web, "fetch": fetch} for name, web, fetch, *_ in _WEB}
    for name, academic, *_ in _ACADEMIC:
        switches.setdefault(name, {})["academic"] = academic
    switches["unpaywall"] = {"resolve": False}
    if free_youcom:
        switches["youcom"] = {"web": True, "fetch": True}

    defaults: dict[tuple[str, str], dict[str, object]] = {
        ("linkup", "search"): {"depth": "standard"},
        ("alphaxiv", "discover_papers"): {"difficulty": 5},
        ("dblp", "search_publ"): {
            "app": "agent-search-gateway_" + agent_search_gateway.__version__
        },
    }
    expected: list[TemplateInstance] = []
    for name, flags in switches.items():
        operations = [
            (case.endpoint, interface)
            for case in ENDPOINT_CASES
            if case.provider == name
            for interface in case.interfaces
        ]
        for instance, (endpoint, role) in zip(_INSTANCE_NAMES[name], operations, strict=True):
            expected.append(
                (
                    InstanceKey(name, instance),
                    None,
                    endpoint,
                    role,
                    flags[role],
                    None,
                    defaults.get((name, endpoint), {}),
                )
            )
    assert len(expected) == 64
    expected.extend(
        [
            (
                InstanceKey("openai_main", "web"),
                "openai",
                "chat_completions",
                "web",
                True,
                "gpt-4o-mini",
                {},
            ),
            (
                InstanceKey("openai_main", "processing"),
                "openai",
                "chat_completions",
                "processing",
                True,
                "gpt-4o-mini",
                {},
            ),
            (InstanceKey("antigravity", "web"), None, None, "web", True, None, {}),
        ]
    )
    return expected


def anonymous_dblp_rates(source: str) -> dict[str, object]:
    """Parse just the two commented settings, leaving the active endpoint alone."""
    _, rest = source.split("[[providers.dblp.credentials]]\n")
    block, _ = rest.split("\n[", 1)
    _, example = block.split("# min_interval_seconds = ")
    rates = tomllib.loads("min_interval_seconds = " + example.replace("\n# ", "\n"))
    assert rates.keys() == {"min_interval_seconds", "rate_limits"}
    return rates


def resolve_dblp_template(
    *, anonymous: bool, path: Path = Path(__file__).parents[2] / "config.example.toml"
) -> ResolvedConfig:
    source = path.read_text(encoding="utf-8")
    raw = tomllib.loads(source)
    if anonymous:
        provider = raw["providers"]["dblp"]
        body = provider["instances"][0].pop("extra_body")
        assert body.keys() == {"app"}
        provider["credentials"][0].update(anonymous_dblp_rates(source))
    return resolve_config(raw, builtin_definitions(), stub_environment(raw))


def assert_template_limits(provider: ResolvedProvider, *, free_youcom: bool = False) -> None:
    assert len(provider.credentials) == 1
    [member] = provider.credentials
    name = provider.name
    windows = [] if name == "youcom" and free_youcom else _WINDOWS.get(name, [])
    policy = member.rate_policy
    assert [(w.requests, w.period_seconds) for w in policy.windows] == windows, name
    assert policy.min_interval_seconds == _INTERVALS.get(name), name
    assert member.max_concurrency == _CAPACITIES.get(name), name


def assert_template_resolution(config: ResolvedConfig, expected: list[TemplateInstance]) -> None:
    """Check all declarations and processing pools, including non-public rows."""
    assert [
        (row.key, row.protocol, row.endpoint, row.interface, row.enabled, row.model, row.defaults)
        for provider in config.providers
        for row in provider.instances
    ] == expected
    assert config.fetch_order == tuple(
        key for key, _, _, role, enabled, _, _ in expected if role == "fetch" and enabled
    )
    active = {row[0].provider for row in expected if row[4]}
    names = list(dict.fromkeys(row[0].provider for row in expected))
    assert [p.name for p in config.providers] == names
    for provider in config.providers:
        assert [row.order for row in provider.instances] == list(range(len(provider.instances)))
        assert provider.credential_strategy == "round_robin"
        if provider.kind != "agent":
            assert provider.use_proxy is (provider.name != "zhihu")
        if provider.name in active:
            assert_template_limits(provider, free_youcom="youcom" in active)
        else:
            assert provider.credentials == ()
    pools = config.fetch_llm
    assert pools.public_pool.keys == (InstanceKey("openai_main", "processing"),)
    assert pools.public_pool.provider_strategy == "round_robin"
    judge = InstanceKey("openai_main", "judge")
    if judge in {row[0] for row in expected}:
        assert pools.judge.keys == (judge,)
        assert pools.judge.provider_strategy == "fill_first"
    else:
        assert pools.judge.keys == ()
        assert pools.judge.provider_strategy == "round_robin"
    for pool in (pools.safety, pools.content_clean, pools.focus_summary):
        assert pool.keys == ()
        assert pool.provider_strategy == "round_robin"


def _assert_native_settings(providers: dict[str, Any]) -> None:
    addresses = {name: (key, url) for name, _, _, key, url in _WEB}
    addresses.update({name: (key, url) for name, _, key, url in _ACADEMIC})
    addresses["unpaywall"] = (None, "https://api.unpaywall.org/v2")
    fetch_endpoints = {
        "tinyfish": "https://api.fetch.tinyfish.ai",
        "apify": "https://web-fetch.apify.actor",
    }
    proxies = {"firecrawl": True, "zhihu": False, "arxiv": True, "unpaywall": True}
    for name, (key, url) in addresses.items():
        settings: dict[str, object] = {}
        if name in proxies:
            settings["use_proxy"] = proxies[name]
        if name == "arxiv":
            settings["query_fields"] = ["ti", "abs"]
        table = providers[name]
        assert {k: v for k, v in table.items() if k not in {"credentials", "instances"}} == settings
        member: dict[str, object] = {}
        if name in fetch_endpoints:
            member.update(search_api_url=url, fetch_api_url=fetch_endpoints[name])
        else:
            member["api_url"] = url
        if key is not None:
            member["api_key_env"] = key
        if name == "brightdata":
            member.update(search_zone="example_serp_zone", fetch_zone="example_unlocker_zone")
        if name == "unpaywall":
            member["contact_email_env"] = "UNPAYWALL_CONTACT_EMAIL"
        if name in _WINDOWS:
            member["rate_limits"] = [
                {"requests": count, "period_seconds": period} for count, period in _WINDOWS[name]
            ]
        if name in _CAPACITIES:
            member["max_concurrency"] = _CAPACITIES[name]
        if name in _INTERVALS:
            member["min_interval_seconds"] = _INTERVALS[name]
        assert table["credentials"] == [member], name


def assert_fresh_template(path: Path) -> None:
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    providers = raw["providers"]
    web = [row[0] for row in _WEB]
    academic = [row[0] for row in _ACADEMIC]
    assert list(providers) == [
        *web,
        *(name for name in academic if name not in web),
        "unpaywall",
        "openai_main",
        "antigravity",
    ]
    expected = expected_template_instances(free_youcom=False)
    for instance_key, _, endpoint, interface, enabled, _, defaults in expected:
        if instance_key.provider in {"openai_main", "antigravity"}:
            continue
        assert endpoint is not None
        rows = providers[instance_key.provider]["instances"]
        [row] = [item for item in rows if item["name"] == instance_key.instance]
        fields: dict[str, object] = {
            "name": instance_key.instance,
            "interface": interface,
            "endpoint": endpoint,
            "enabled": enabled,
        }
        if defaults:
            fields["extra_body"] = defaults
        assert row == fields, instance_key
    assert raw.keys() == {"providers", "input_limits", "fetch", "fetch_llm", "retry"}
    assert raw["fetch"] == {}
    assert raw["input_limits"] == {
        "llm_request_body_bytes": 131072,
        "agent_prompt_bytes": 98304,
    }
    _assert_native_settings(providers)
    assert raw["retry"] == {
        "max_attempts": 3,
        "base_delay_seconds": 0.25,
        "max_delay_seconds": 2.0,
        "request_timeout_seconds": 180.0,
    }
    assert providers["openai_main"] == {
        "type": "llm",
        "use_proxy": True,
        "credentials": [
            {
                "api_url": "https://api.openai.com",
                "api_key_env": "OPENAI_API_KEY",
                "max_concurrency": 2,
            }
        ],
        "instances": [
            {
                "name": role,
                "protocol": "openai",
                "endpoint": "chat_completions",
                "interface": role,
                "enabled": True,
                "model": "gpt-4o-mini",
                "extra_body": {},
            }
            for role in ("web", "processing")
        ],
    }
    assert raw["fetch_llm"] == {
        "provider_strategy": "round_robin",
        "providers": [{"provider": "openai_main", "instance": "processing"}],
    }
    assert providers["antigravity"] == {
        "credential_strategy": "round_robin",
        "credentials": [
            {
                "command": "agy",
                "max_concurrency": 1,
                "timeout_seconds": 300,
                "pass_env": [],
            }
        ],
        "instances": [{"name": "web", "interface": "web", "enabled": True}],
    }

    unpaywall = providers["unpaywall"]
    contact = "UNPAYWALL_CONTACT_EMAIL"
    assert unpaywall["instances"][0]["enabled"] is False
    env = stub_environment(raw)
    del env[contact]
    registry = builtin_definitions()
    fresh = resolve_config(raw, registry, env)
    assert_template_resolution(fresh, expected)

    anonymous = resolve_dblp_template(path=path, anonymous=True)
    [dblp] = [provider for provider in anonymous.providers if provider.name == "dblp"]
    [search] = dblp.instances
    assert search.enabled and search.defaults == {}
    [credential] = dblp.http_credentials
    rates = credential.rate_policy
    assert rates.min_interval_seconds == 1
    assert [(w.requests, w.period_seconds) for w in rates.windows] == [
        (10, 10),
        (60, 60),
        (600, 86400),
    ]

    unpaywall["instances"][0]["enabled"] = True
    with pytest.raises(ConfigFailure) as error:
        resolve_config(raw, registry, env)
    assert error.value.code == "config_error"
    env[contact] = "docs@example.test"
    active = resolve_config(raw, registry, env)
    [resolver] = [
        p
        for p in active.providers
        if any(row.enabled and row.interface == "resolve" for row in p.instances)
    ]
    assert resolver.name == "unpaywall" and resolver.http_credentials[0].contact_email is not None
