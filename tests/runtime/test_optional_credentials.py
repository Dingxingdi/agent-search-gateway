import json
import tomllib
from contextlib import aclosing
from pathlib import Path

import pytest

from agent_search_gateway.config.resolve import resolve_config
from agent_search_gateway.contracts.inputs import prefer_question
from agent_search_gateway.contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    InstanceKey,
    ProviderDefinition,
)
from agent_search_gateway.contracts.requests import SearchRequest
from agent_search_gateway.contracts.results import KeywordSearchHit, URLFetchCandidate
from agent_search_gateway.providers.native.pooled import PooledWebProvider
from agent_search_gateway.runtime.assembly import Runtime
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.url_normalization import normalize_url
from tests.support.fakes import FakeKeywordSearchProvider, FakeURLFetchProvider
from tests.support.instance_config import PROCESSOR_TOML, PUBLIC_POOL_TOML
from tests.support.instance_gateway import CountingAsyncClient


@pytest.mark.parametrize("with_key", [False, True])
async def test_runtime_injects_optional_credential_only_when_present(
    tmp_path: Path, with_key: bool
) -> None:
    captured: dict[str, object] = {}
    target = "https://paper.test/page"
    provider = FakeKeywordSearchProvider("optional", [KeywordSearchHit(target, snippet="hit")])

    def create_provider(**kwargs: object) -> FakeKeywordSearchProvider:
        captured.update(kwargs)
        return provider

    definition = ProviderDefinition(
        "optional",
        {
            "find": EndpointDefinition.single(
                "web",
                EndpointBinding(
                    create_provider, None, KeywordSearchHit, bind_search=prefer_question
                ),
            ),
            "read": EndpointDefinition.single(
                "fetch",
                EndpointBinding(
                    lambda **_: FakeURLFetchProvider("optional"),
                    None,
                    URLFetchCandidate,
                    supports_url=lambda url: url == target,
                ),
            ),
        },
        authentication="optional",
        allowed_config_keys=frozenset(),
        required_config_keys=frozenset(),
    )
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    data["providers"]["optional"] = {
        "instances": [
            {"name": "find", "endpoint": "find", "interface": "web"},
            {"name": "read", "endpoint": "read", "interface": "fetch", "enabled": True},
        ],
        "credentials": [{"api_key_env": "ENV_A"} if with_key else {}],
    }
    resolved = resolve_config(
        data, {"optional": definition}, {"ENV_A": "synthetic", "POST_KEY": "processor"}
    )
    paths = RuntimePaths.from_home(tmp_path)
    async with aclosing(
        await Runtime.build(resolved, paths, http_client_factory=CountingAsyncClient)
    ) as runtime:
        if with_key:
            credential = resolved.providers[1].http_credentials[0]
            assert credential.api_key is not None
            assert captured["secret"] is credential.api_key
        else:
            assert "secret" not in captured

        (public,) = runtime.public_providers
        assert public.name == "optional"
        assert [(row.name, row.interface) for row in public.instances] == [
            ("find", "web"),
            ("read", "fetch"),
        ]
        fetch = runtime.bindings.fetch_view[InstanceKey("optional", "read")].target
        assert isinstance(fetch, PooledWebProvider)
        assert fetch.supports_url(normalize_url(target))
        assert not fetch.supports_url(normalize_url("https://other.test"))
        result = await runtime.search_orchestrator.search(
            SearchRequest(question="Which studies?"), request_id="11111111"
        )
        assert provider.calls == ["Which studies?"]
        assert Path(result).parent == paths.results_dir
        assert json.loads(Path(result).read_text()) == {
            "type": "web",
            "url": target,
            "abstract": "hit",
        }
