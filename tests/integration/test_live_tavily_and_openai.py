import os

import httpx
import pytest

from agent_search_gateway.models import LLMInvocation, RetryPolicy
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.llm.openai_chat import OpenAIChatCompletionsClient
from agent_search_gateway.providers.web.tavily import TavilyAdapter

pytestmark = pytest.mark.skipif(
    os.environ.get("WEB_SEARCH_RUN_INTEGRATION") != "1",
    reason="live provider integration tests are opt-in",
)

_TAVILY_ENV = "TAVILY_" + "API_KEY"
_POLICY = RetryPolicy(3, 0.25, 2.0, 30.0)


async def test_live_tavily_search_response_shape() -> None:
    private_value = os.environ.get(_TAVILY_ENV)
    if not private_value:
        pytest.skip(f"{_TAVILY_ENV} is not set")

    async with httpx.AsyncClient(limits=httpx.Limits(max_connections=None)) as client:
        executor = HttpExecutor(
            client,
            _POLICY,
            provider_name="tavily",
        )
        adapter = TavilyAdapter(
            name="tavily",
            api_url="https://api.tavily.com",
            secret=SecretValue(private_value),
            http_executor=executor,
        )
        hits = await adapter.search("OpenAI official website")

    assert isinstance(hits, list)
    for hit in hits:
        assert isinstance(hit.url, str)
        assert isinstance(hit.title, str)
        assert isinstance(hit.snippet, str)


async def test_live_openai_chat_response_shape() -> None:
    # Agents should skip this probe if a required variable is missing or blank.
    # Report its name and ask the user whether they forgot to set it. Before retrying,
    # confirm the API key variable name, model and base URL (or their variable names).
    # Never request the key value or guess another provider. Update this test with
    # the confirmed settings, then rerun only this probe.
    key_env = "OPENROUTER_API_KEY"
    model = "openrouter/free"
    base_url = "https://openrouter.ai/api"

    private_value = os.environ.get(key_env, "")
    if not private_value.strip():
        pytest.skip(
            f"{key_env} is missing or blank. Was it left unset? "
            "To retry, confirm the API key variable name, model and base URL."
        )

    client = httpx.AsyncClient(limits=httpx.Limits(max_connections=None))
    executor = HttpExecutor(
        client,
        _POLICY,
        provider_name="openrouter-live",
    )
    llm = OpenAIChatCompletionsClient(
        name="openrouter-live",
        api_url=base_url,
        secret=SecretValue(private_value),
        executor=executor,
        retry_policy=_POLICY,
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
