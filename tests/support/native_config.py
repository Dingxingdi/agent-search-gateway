"""Resolve native declarations alongside an independent Fetch postprocessor."""

from collections import ChainMap
from collections.abc import Mapping, MutableMapping

from agent_search_gateway.config import ResolvedConfig, resolve_config
from agent_search_gateway.providers.academic.registry import (
    AcademicProviderRegistry,
    OAResolverRegistry,
)
from agent_search_gateway.providers.defaults import build_default_registry
from agent_search_gateway.providers.registry import ProviderRegistry


def resolve_with_postprocessor(
    data: Mapping[str, object],
    environ: MutableMapping[str, str],
    *,
    registry: ProviderRegistry | None = None,
    academic_registry: AcademicProviderRegistry | None = None,
    oa_resolver_registry: OAResolverRegistry | None = None,
) -> ResolvedConfig:
    providers = data.get("providers", {})
    assert isinstance(providers, dict)
    assert "postprocessor" not in providers and "fetch_llm" not in data
    env_name = "TEST_POSTPROCESSOR"
    postprocessor = {
        "type": "llm",
        "protocol": "openai",
        "api_endpoint": "chat_completions",
        "credentials": [{"api_url": "https://post.test", "api_key_env": env_name}],
    }
    config = {
        **data,
        "providers": {**providers, "postprocessor": postprocessor},
        "fetch_llm": {"providers": [{"provider": "postprocessor", "model": "judge"}]},
    }
    return resolve_config(
        config,
        registry or build_default_registry(),
        ChainMap({env_name: "test-post"}, environ),
        academic_registry=academic_registry,
        oa_resolver_registry=oa_resolver_registry,
    )
