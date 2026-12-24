import json
from pathlib import Path

import httpx
import pytest

from agent_search_gateway.config import resolve_config
from agent_search_gateway.errors import ErrorCode, InputFailure
from agent_search_gateway.models import SearchEntry, SearchRequest
from agent_search_gateway.orchestrators.search_plan import SearchKey
from agent_search_gateway.providers.defaults import build_default_registry
from agent_search_gateway.runtime import Runtime
from agent_search_gateway.storage.paths import RuntimePaths
from tests.runtime.conftest import configured_capacity
from tests.runtime.test_runtime_assembly import _config, _environment


@pytest.mark.parametrize("provider", ["tinyfish", "firecrawl"])
async def test_web_selector_excludes_fetch_only_and_disabled_providers(
    tmp_path: Path, provider: str
) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(500)

    registry = build_default_registry()
    paths = RuntimePaths.from_home(tmp_path)
    runtime = await Runtime.build(
        resolve_config(_config(), registry, _environment()),
        paths,
        registry=registry,
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    original = runtime.web_search_providers
    try:
        with pytest.raises(InputFailure) as error:
            await runtime.search_orchestrator.search(
                SearchRequest(
                    keywords=("query",), providers={provider: (SearchEntry(interface="web"),)}
                ),
                request_id="11111111",
            )
        assert error.value.code is ErrorCode.BAD_REQUEST
        assert error.value.message == "Search selector has no enabled match"
        assert calls == []
        assert not list(paths.results_dir.glob("*"))
        assert runtime.web_search_providers is original
        assert [p.name for p in runtime.web_fetch_providers] == ["tavily", "tinyfish", "parallel"]
    finally:
        await runtime.aclose()


@pytest.mark.parametrize(
    ("provider", "model"),
    [
        ("primary", None),
        ("primary", "global"),
        ("openai", None),
        ("primary", "search"),
    ],
)
async def test_llm_selectors_do_not_match_client_protocol_or_fetch_namespace(
    tmp_path: Path, provider: str, model: str | None
) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(500)

    registry = build_default_registry()
    runtime = await Runtime.build(
        resolve_config(_config(), registry, _environment()),
        RuntimePaths.from_home(tmp_path),
        registry=registry,
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    try:
        assert set(runtime.llm_clients) == {"primary", "secondary"}
        with pytest.raises(InputFailure) as error:
            await runtime.search_orchestrator.search(
                SearchRequest(
                    question="prompt",
                    providers={provider: (SearchEntry(model=model, interface="web"),)},
                ),
                request_id="11111111",
            )
        assert error.value.code is ErrorCode.BAD_REQUEST
        assert calls == []
        assert configured_capacity(runtime.llm_clients["primary"]).max_observed_in_use == 0
        assert configured_capacity(runtime.llm_clients["secondary"]).max_observed_in_use == 0
    finally:
        await runtime.aclose()


async def test_selected_runtime_invocation_keeps_payload_quota_and_assembly(tmp_path: Path) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": "## Result\nURL: https://example.com/result\nAbstract: Found"
                        }
                    }
                ]
            },
        )

    registry = build_default_registry()
    raw = _config()
    aliases = raw["providers"]
    assert isinstance(aliases, dict)
    aliases["secondary"]["web"]["extra_body"] = {"temperature": 0.3}
    resolved = resolve_config(raw, registry, _environment())
    runtime = await Runtime.build(
        resolved,
        RuntimePaths.from_home(tmp_path),
        registry=registry,
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    web_search, web_fetch = runtime.web_search_providers, runtime.web_fetch_providers
    clients, quotas = runtime.llm_clients, runtime.quotas
    search = runtime.search_orchestrator
    invocations = search._catalog.llms
    stages = search._stages
    scheduler = stages._fetch_scheduler
    public_pool = scheduler._public_pool
    try:
        path = Path(
            await search.search(
                SearchRequest(
                    question="prompt",
                    providers={"secondary": (SearchEntry(model="search", interface="web"),)},
                ),
                request_id="11111111",
            )
        )
        assert path.read_text() == (
            '{"type":"web","url":"https://example.com/result","abstract":"Found"}\n'
        )
        assert len(calls) == 1 and calls[0].url.host == "llm-secondary.example.test"
        body = json.loads(calls[0].content)
        assert body["model"] == "search" and body["temperature"] == 0.3
        assert body["messages"][-1]["content"] == "prompt"
        assert "provider" not in body and "scope" not in body
        assert "secondary" not in str(body["messages"])
        assert configured_capacity(runtime.llm_clients["primary"]).max_observed_in_use == 0
        assert configured_capacity(runtime.llm_clients["secondary"]).max_observed_in_use == 1
        assert (
            runtime.web_search_providers is web_search and runtime.web_fetch_providers is web_fetch
        )
        assert runtime.llm_clients is clients and runtime.quotas is quotas
        assert search._catalog.llms is invocations and search._stages is stages
        assert stages._fetch_scheduler is scheduler and scheduler._public_pool is public_pool
        assert public_pool.config.invocations == resolved.fetch_llm.public_pool.invocations
        assert [item.provider for item in public_pool.config.invocations] == ["primary"]
        await search.search(
            SearchRequest(
                question="again",
                providers={"secondary": (SearchEntry(model="new", interface="web"),)},
            ),
            request_id="22222222",
        )
        assert len(calls) == 2
        assert json.loads(calls[1].content)["model"] == "new"
        assert invocations[SearchKey("secondary", "web")].model == "search"
    finally:
        await runtime.aclose()
