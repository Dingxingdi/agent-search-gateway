import os

import httpx
import pytest

from agent_search_gateway.contracts.execution import KeywordSearchProvider, LLMInvocation
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.llm.openai_chat import OpenAIChatCompletionsClient
from tests.support.live_config import (
    build_live_config,
    chat_settings,
    direct_adapters,
    direct_client,
    live_retry,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("WEB_SEARCH_RUN_INTEGRATION") != "1",
    reason="live provider integration tests are opt-in",
)


async def test_live_tavily_search_response_shape() -> None:
    config = build_live_config(InstanceKey("tavily", "search"), os.environ, timeout=30)
    async with direct_client(config) as client:
        adapters, options = direct_adapters(config, client)
        adapter = adapters.require_web(("search", "web"))
        assert isinstance(adapter, KeywordSearchProvider)
        hits = await adapter.search("OpenAI official website", effective_options=options)

    assert isinstance(hits, list)
    for hit in hits:
        assert isinstance(hit.url, str)
        assert isinstance(hit.title, str)
        assert isinstance(hit.snippet, str)


async def test_live_openai_chat_response_shape() -> None:
    # Agents should skip this probe if a required variable is missing or blank.
    # Report its name and ask the user whether they forgot to set it. Before retrying,
    # confirm the API key variable name, model and base URL (or their variable names).
    # Never request the key value or guess another provider. Apply the confirmed
    # ASG_LIVE_LLM_KEY_ENV, ASG_LIVE_LLM_MODEL and ASG_LIVE_LLM_BASE_URL for this run.
    key, model, base_url = chat_settings(os.environ)
    policy = live_retry(timeout=30)

    client = httpx.AsyncClient(limits=httpx.Limits(max_connections=None))
    executor = HttpExecutor(
        client,
        policy,
        provider_name="chat-live",
    )
    llm = OpenAIChatCompletionsClient(
        name="chat-live",
        api_url=base_url.rstrip("/").removesuffix("/v1"),
        secret=key,
        executor=executor,
        retry_policy=policy,
    )
    try:
        text = await llm.complete_text(
            LLMInvocation(provider=llm.name, model=model),
            ({"role": "user", "content": "Reply with the word OK."},),
        )
    finally:
        await llm.aclose()

    assert isinstance(text, str)
    assert text.strip()
