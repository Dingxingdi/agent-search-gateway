"""Resolve native declarations alongside an independent Fetch postprocessor."""

from collections import ChainMap
from collections.abc import Mapping, MutableMapping

from agent_search_gateway.config.resolve import ResolvedConfig, resolve_config
from agent_search_gateway.contracts.instances import ProviderDefinition
from agent_search_gateway.providers.native.registry import builtin_definitions
from tests.support.instance_config import unused_web


def resolve_with_postprocessor(
    data: Mapping[str, object],
    environ: MutableMapping[str, str],
    *,
    catalog: Mapping[str, ProviderDefinition] | None = None,
    include_web: bool = False,
) -> ResolvedConfig:
    providers = data.get("providers", {})
    assert isinstance(providers, dict)
    assert "postprocessor" not in providers and "fetch_llm" not in data
    env_name = "TEST_POSTPROCESSOR"
    postprocessor = {
        "type": "llm",
        "credentials": [{"api_url": "https://post.test", "api_key_env": env_name}],
        "instances": [
            {
                "name": "processing",
                "protocol": "openai",
                "endpoint": "chat_completions",
                "interface": "processing",
                "model": "judge",
                "enabled": True,
            },
            *([unused_web()] if include_web else []),
        ],
    }
    config = {
        **data,
        "providers": {**providers, "postprocessor": postprocessor},
        "fetch_llm": {"providers": [{"provider": "postprocessor", "instance": "processing"}]},
    }
    return resolve_config(
        config,
        builtin_definitions() if catalog is None else catalog,
        ChainMap({env_name: "test-post"}, environ),
    )
