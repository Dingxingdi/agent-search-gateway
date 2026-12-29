"""Small in-memory instance declarations, independent of the user template."""

from collections.abc import Mapping

from agent_search_gateway.config.connections import ResolvedProvider, bind_connections
from agent_search_gateway.config.declarations import ProviderDeclaration, parse_declarations
from agent_search_gateway.config.references import resolve_fetch_order
from agent_search_gateway.contracts.instances import InstanceKey, ProviderDefinition
from agent_search_gateway.providers.native.registry import builtin_definitions

PROCESSOR_TOML = """
    [providers.local]
    type = "llm"
    credentials = [{api_url = "https://post.test", api_key_env = "POST_KEY"}]

    [[providers.local.instances]]
    protocol = "openai"
    endpoint = "responses"
    name = "A"
    interface = "processing"
    model = "same"
    enabled = true
"""
PUBLIC_POOL_TOML = """
    [fetch_llm]
    providers = [{provider = "local", instance = "A"}]
"""


def unused_web(name: str = "unused-web") -> dict[str, object]:
    """Supply a public row on an existing LLM pool for internal-only probes."""
    return {
        "name": name,
        "interface": "web",
        "protocol": "openai",
        "endpoint": "responses",
        "model": "unused",
    }


# Architecture §6.1. All addresses and credentials are test-only.
EXAMPLE_ENV = {
    "TAVILY_KEY": "synthetic-tavily",
    "VALYU_KEY": "synthetic-valyu",
    "OPENAI_KEY": "synthetic-openai",
}
EXAMPLE_TOML = """
[providers.tavily]
credentials = [{api_url = "https://tavily.test", api_key_env = "TAVILY_KEY"}]

[[providers.tavily.instances]]
interface = "web"
endpoint = "search"
name = "fast"
enabled = true
extra_body.search_depth = "basic"

[[providers.tavily.instances]]
interface = "web"
endpoint = "search"
name = "deep"
enabled = true
extra_body.search_depth = "advanced"

[[providers.tavily.instances]]
interface = "fetch"
endpoint = "extract"
name = "basic"
enabled = true
extra_body.extract_depth = "basic"

[[providers.tavily.instances]]
interface = "fetch"
endpoint = "extract"
name = "advanced"
enabled = true
extra_body.extract_depth = "advanced"

[providers.valyu]
credentials = [{api_url = "https://valyu.test", api_key_env = "VALYU_KEY"}]

[[providers.valyu.instances]]
endpoint = "search"
name = "general"
interface = "web"
enabled = true

[[providers.valyu.instances]]
endpoint = "search"
name = "papers"
interface = "academic"
enabled = true

[providers.jina]
credentials = [{api_url = "https://jina.test"}]

[[providers.jina.instances]]
name = "reader"
interface = "fetch"
endpoint = "reader"
enabled = true

[providers.openai_main]
type = "llm"
credentials = [{api_url = "https://openai.test", api_key_env = "OPENAI_KEY"}]

[[providers.openai_main.instances]]
protocol = "openai"
endpoint = "chat_completions"
name = "papers"
interface = "academic"
model = "local_model"
enabled = true

[[providers.openai_main.instances]]
protocol = "openai"
endpoint = "chat_completions"
name = "processor"
interface = "processing"
model = "local_model"
enabled = true

[providers.antigravity]
credential_strategy = "round_robin"

[[providers.antigravity.credentials]]
command = "agy"
max_concurrency = 1

[[providers.antigravity.instances]]
interface = "web"
name = "general"
enabled = true

[fetch]
order = [
    { provider = "tavily", instance = "basic" },
    { provider = "jina" },
    { provider = "tavily", instance = "advanced" },
]

[fetch_llm]
provider_strategy = "round_robin"
providers = [{provider = "openai_main", instance = "processor"}]
"""


def declare(data: Mapping[str, object]) -> tuple[ProviderDeclaration, ...]:
    return parse_declarations(data, builtin_definitions())


def native(provider: str, endpoint: str, **row: object) -> ProviderDeclaration:
    return declare({"providers": {provider: {"instances": [{"endpoint": endpoint, **row}]}}})[0]


def connect(
    data: Mapping[str, object],
    environ: Mapping[str, str],
    *,
    catalog: Mapping[str, ProviderDefinition] | None = None,
) -> tuple[ResolvedProvider, ...]:
    if catalog is None:
        catalog = builtin_definitions()
    return bind_connections(data, parse_declarations(data, catalog), catalog, environ)


def fetch_order(fetch: object) -> tuple[InstanceKey, ...]:
    data = {
        "providers": {
            "tavily": {
                "instances": [
                    {"name": "search", "interface": "web", "endpoint": "search", "enabled": True},
                    {"interface": "fetch", "endpoint": "extract", "name": "basic", "enabled": True},
                    {
                        "interface": "fetch",
                        "endpoint": "extract",
                        "name": "advanced",
                        "enabled": True,
                    },
                    {
                        "interface": "fetch",
                        "endpoint": "extract",
                        "enabled": False,
                        "name": "disabled",
                    },
                ],
            },
            "jina": {
                "instances": [
                    {"name": "reader", "interface": "fetch", "endpoint": "reader", "enabled": True}
                ]
            },
            "exa": {
                "instances": [
                    {
                        "name": "contents",
                        "interface": "fetch",
                        "endpoint": "contents",
                        "enabled": False,
                    }
                ]
            },
        },
        "fetch": fetch,
    }
    catalog = builtin_definitions()
    return resolve_fetch_order(data, parse_declarations(data, catalog), catalog)


def runtime_environment() -> dict[str, str]:
    return {
        "ENV_A": "RUNTIME_CREDENTIAL_SENTINEL",
        "PAPER_KEY": "paper-fixture",
        "ENV_B": "value-ENV_B",
        "ENV_C": "value-ENV_C",
        "ENV_D": "value-ENV_D",
        "ENV_E": "value-ENV_E",
        "ENV_F": "PARALLEL_CREDENTIAL_SENTINEL",
    }


def runtime_config(native_providers: dict[str, object] | None = None) -> dict[str, object]:
    """Native and generation instances for tests covering shared provider resources."""
    if native_providers is None:
        native_providers = {
            "tavily": {
                "instances": [
                    {"name": "search", "interface": "web", "endpoint": "search", "enabled": True},
                    {
                        "name": "extract",
                        "interface": "fetch",
                        "endpoint": "extract",
                        "enabled": True,
                    },
                ],
                "credentials": [
                    {
                        "api_key_env": "ENV_A",
                        "api_url": "https://tavily.example.test",
                        "max_concurrency": 3,
                    }
                ],
            },
            "brave": {
                "instances": [
                    {
                        "name": "web_search",
                        "interface": "web",
                        "endpoint": "web_search",
                        "enabled": True,
                    }
                ],
                "credentials": [
                    {
                        "api_key_env": "ENV_B",
                        "api_url": "https://brave.example.test",
                        "max_concurrency": 3,
                    }
                ],
            },
            "tinyfish": {
                "instances": [
                    {"name": "search", "interface": "web", "endpoint": "search", "enabled": False},
                    {"name": "fetch", "interface": "fetch", "endpoint": "fetch", "enabled": True},
                ],
                "credentials": [
                    {
                        "api_key_env": "ENV_C",
                        "search_api_url": "https://search.tiny.example.test",
                        "fetch_api_url": "https://fetch.tiny.example.test",
                        "max_concurrency": 4,
                    }
                ],
            },
            "firecrawl": {
                "instances": [
                    {"name": "search", "interface": "web", "endpoint": "search", "enabled": False},
                    {
                        "name": "scrape",
                        "interface": "fetch",
                        "endpoint": "scrape",
                        "enabled": False,
                    },
                ]
            },
            "parallel": {
                "instances": [
                    {
                        "name": "search",
                        "interface": "web",
                        "endpoint": "search",
                        "enabled": True,
                        "extra_body": {
                            "mode": "turbo",
                            "advanced_settings": {
                                "fetch_policy": {
                                    "max_age_seconds": 3600,
                                    "timeout_seconds": 15,
                                    "disable_cache_fallback": True,
                                }
                            },
                        },
                    },
                    {
                        "name": "extract",
                        "interface": "fetch",
                        "endpoint": "extract",
                        "enabled": True,
                        "extra_body": {
                            "advanced_settings": {
                                "fetch_policy": {
                                    "max_age_seconds": 600,
                                    "timeout_seconds": 30,
                                    "disable_cache_fallback": True,
                                }
                            }
                        },
                    },
                ],
                "credentials": [
                    {
                        "api_key_env": "ENV_F",
                        "api_url": "https://parallel.example.test",
                        "max_concurrency": 6,
                    }
                ],
            },
        }
    return {
        "providers": {
            **native_providers,
            "primary": {
                "type": "llm",
                "instances": [
                    {
                        "name": "processing",
                        "protocol": "openai",
                        "endpoint": "chat_completions",
                        "interface": "processing",
                        "enabled": True,
                        "model": "global",
                    }
                ],
                "credentials": [
                    {
                        "api_url": "https://llm-primary.example.test",
                        "api_key_env": "ENV_D",
                        "max_concurrency": 2,
                    }
                ],
            },
            "secondary": {
                "type": "llm",
                "instances": [
                    {
                        "name": "web",
                        "interface": "web",
                        "protocol": "openai",
                        "endpoint": "chat_completions",
                        "enabled": True,
                        "model": "search",
                    }
                ],
                "credentials": [
                    {
                        "api_url": "https://llm-secondary.example.test",
                        "api_key_env": "ENV_E",
                        "max_concurrency": 5,
                    }
                ],
            },
        },
        "fetch_llm": {"providers": [{"provider": "primary", "instance": "processing"}]},
        "retry": {"max_attempts": 2},
    }
