"""Small in-memory instance declarations, independent of the user template."""

from collections.abc import Mapping

from agent_search_gateway.config.connections import ResolvedProvider, bind_connections
from agent_search_gateway.config.declarations import ProviderDeclaration, parse_declarations
from agent_search_gateway.config.references import resolve_fetch_order
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.providers.native.registry import builtin_definitions

PROCESSOR_TOML = """
    [providers.local]
    type = "llm"
    protocol = "openai"
    api_endpoint = "responses"
    credentials = [{api_url = "https://post.test", api_key_env = "POST_KEY"}]

    [[providers.local.instances]]
    name = "A"
    interface = "processing"
    model = "same"
    enabled = true
"""
PUBLIC_POOL_TOML = """
    [fetch_llm]
    providers = [{provider = "local", instance = "A"}]
"""


def declare(data: Mapping[str, object]) -> tuple[ProviderDeclaration, ...]:
    return parse_declarations(data, builtin_definitions())


def native(provider: str, endpoint: str, **row: object) -> ProviderDeclaration:
    return declare({"providers": {provider: {endpoint: [row]}}})[0]


def connect(data: Mapping[str, object], environ: Mapping[str, str]) -> tuple[ResolvedProvider, ...]:
    catalog = builtin_definitions()
    return bind_connections(data, parse_declarations(data, catalog), catalog, environ)


def fetch_order(fetch: object) -> tuple[InstanceKey, ...]:
    data = {
        "providers": {
            "tavily": {
                "search": [{"enabled": True}],
                "extract": [
                    {"name": "basic", "enabled": True},
                    {"name": "advanced", "enabled": True},
                    {"name": "disabled"},
                ],
            },
            "jina": {"reader": [{"enabled": True}]},
            "exa": {"contents": [{}]},
        },
        "fetch": fetch,
    }
    catalog = builtin_definitions()
    return resolve_fetch_order(data, parse_declarations(data, catalog), catalog)
