import os

import pytest

from agent_search_gateway.contracts.execution import KeywordSearchProvider, URLFetchProvider
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.url_normalization import normalize_url
from tests.support.live_config import build_live_config, direct_adapters, direct_client

pytestmark = pytest.mark.skipif(
    os.environ.get("WEB_SEARCH_RUN_INTEGRATION") != "1",
    reason="live provider integration tests are opt-in",
)


async def test_live_parallel_search_response_shape() -> None:
    config = build_live_config(InstanceKey("parallel", "search"), os.environ, timeout=30)
    async with direct_client(config) as client:
        adapters, options = direct_adapters(config, client)
        adapter = adapters.require_web(("search", "web"))
        assert isinstance(adapter, KeywordSearchProvider)
        hits = await adapter.search("OpenAI official website", effective_options=options)

    assert isinstance(hits, list)
    assert hits
    for hit in hits:
        assert isinstance(hit.url, str)
        assert isinstance(hit.title, str)
        assert isinstance(hit.snippet, str)


async def test_live_parallel_extract_response_shape() -> None:
    config = build_live_config(InstanceKey("parallel", "extract"), os.environ, timeout=30)
    async with direct_client(config) as client:
        adapters, options = direct_adapters(config, client)
        adapter = adapters.require_web(("extract", "fetch"))
        assert isinstance(adapter, URLFetchProvider)
        candidate = await adapter.fetch(
            normalize_url("https://example.com/"), effective_options=options
        )

    assert isinstance(candidate.raw_content, str)
    assert candidate.raw_content.strip()
    assert candidate.content == candidate.raw_content
