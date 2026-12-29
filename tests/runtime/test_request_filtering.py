import json
from collections.abc import AsyncIterator, Mapping
from contextlib import aclosing, asynccontextmanager
from pathlib import Path

import httpx
import pytest

from agent_search_gateway.config.resolve import resolve_config
from agent_search_gateway.contracts.execution import LLMInvocation
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.requests import SearchEntry, SearchRequest, parse_search_request
from agent_search_gateway.errors import ErrorCode, InputFailure
from agent_search_gateway.fetch.processing import ProcessingScheduler
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime.assembly import Runtime
from agent_search_gateway.runtime.bindings import BoundInstance, build_bindings
from agent_search_gateway.search.selection import resolve_selection
from agent_search_gateway.storage.paths import RuntimePaths
from tests.runtime.conftest import configured_capacity
from tests.support.http import recording_response_transport
from tests.support.instance_config import runtime_config, runtime_environment


def _instance_providers() -> dict[str, dict[str, object]]:
    credentials = [{"api_url": "https://search.test", "api_key_env": "KEY"}]
    return {
        "tavily": {
            "credentials": credentials,
            "instances": [
                {
                    "interface": "web",
                    "endpoint": "search",
                    "name": "fast",
                    "enabled": True,
                    "extra_body": {"search_depth": "basic"},
                },
                {
                    "interface": "web",
                    "endpoint": "search",
                    "name": "deep",
                    "enabled": True,
                    "extra_body": {"search_depth": "advanced"},
                },
                {"interface": "web", "endpoint": "search", "name": "disabled", "enabled": False},
                {"interface": "fetch", "endpoint": "extract", "name": "basic", "enabled": True},
                {"interface": "fetch", "endpoint": "extract", "name": "advanced", "enabled": True},
            ],
        },
        "brave": {
            "instances": [
                {
                    "name": "web_search",
                    "interface": "web",
                    "endpoint": "web_search",
                    "enabled": False,
                }
            ]
        },
        "valyu": {
            "credentials": credentials,
            "instances": [
                {"endpoint": "search", "name": "papers", "interface": "academic", "enabled": True},
                {"interface": "web", "endpoint": "search", "name": "general", "enabled": True},
            ],
        },
        "jina": {
            "credentials": [{"api_url": "https://reader.test"}],
            "instances": [
                {"name": "reader", "interface": "fetch", "endpoint": "reader", "enabled": True}
            ],
        },
        "openai_main": {
            "type": "llm",
            "credentials": credentials,
            "instances": [
                {
                    "protocol": "openai",
                    "endpoint": "chat_completions",
                    "name": "papers",
                    "interface": "academic",
                    "model": "same",
                    "enabled": True,
                },
                {
                    "protocol": "openai",
                    "endpoint": "chat_completions",
                    "name": "processor",
                    "interface": "processing",
                    "model": "same",
                    "enabled": True,
                },
            ],
        },
        "antigravity": {
            "credentials": [{}],
            "instances": [
                {"interface": "web", "name": "general", "model": "same", "enabled": True}
            ],
        },
    }


@asynccontextmanager
async def _search_view(
    providers: dict[str, dict[str, object]],
) -> AsyncIterator[Mapping[InstanceKey, BoundInstance]]:
    data = {
        "providers": providers,
        "fetch_llm": {"providers": [{"provider": "openai_main", "instance": "processor"}]},
    }
    config = resolve_config(data, builtin_definitions(), {"KEY": "synthetic"})
    transport, sent = recording_response_transport(500, b"")

    def factory(**kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=transport)

    async with aclosing(await build_bindings(config, http_client_factory=factory)) as bindings:
        yield bindings.search_view
    assert sent == []


async def test_instance_selection_uses_configuration_order_and_search_only() -> None:
    fields = {
        "keywords": ["retrieval", "evaluation"],
        "question": "有哪些公开的检索评测方法？",
        "providers": {
            "valyu": [{"instance": "papers"}],
            "tavily": [{"instance": "deep", "extra_body": {"max_results": 5}}],
        },
    }
    fast = InstanceKey("tavily", "fast")
    deep = InstanceKey("tavily", "deep")
    general = InstanceKey("valyu", "general")
    papers = InstanceKey("valyu", "papers")
    llm = InstanceKey("openai_main", "papers")
    agent = InstanceKey("antigravity", "general")
    async with _search_view(_instance_providers()) as view:
        assert tuple(view) == (fast, deep, papers, general, llm, agent)
        for options, expected in [
            (fields, [deep, papers]),
            (dict(fields, include_others=False), [deep, papers]),
            (dict(fields, include_others=True), [deep, papers, llm, agent]),
            ({"question": "Q"}, [fast, deep, general, papers, llm, agent]),
            ({"question": "Q", "include_others": False}, [fast, deep, general, papers, llm, agent]),
        ]:
            selected = resolve_selection(parse_search_request(options), view)
            assert [(s.key, s.ordinal, s.position) for s in selected] == [
                (key, 0, index) for index, key in enumerate(expected)
            ]


async def test_instance_selection_expands_each_entry_without_deduplication() -> None:
    entries = [
        {"instance": "papers"},
        {},
        {"instance": "general", "extra_body": {}},
        {"instance": "papers", "extra_body": {"max_num_results": 3}},
        {},
    ]
    request = parse_search_request({"question": "Q", "providers": {"valyu": entries}})
    web = InstanceKey("valyu", "general")
    paper = InstanceKey("valyu", "papers")
    async with _search_view(_instance_providers()) as view:
        selected = resolve_selection(request, view)
    assert [(s.key, s.ordinal, s.position) for s in selected] == [
        (paper, 0, 0),
        (web, 1, 1),
        (paper, 1, 2),
        (web, 2, 3),
        (paper, 3, 4),
        (web, 4, 5),
        (paper, 4, 6),
    ]
    assert request.providers is not None
    assert all(s.entry == request.providers["valyu"][s.ordinal] for s in selected)
    assert selected[3].entry.extra_body == {}


async def test_instance_selection_preserves_endpoint_row_and_same_model_order() -> None:
    providers = _instance_providers()
    same_model = [
        {"interface": "web", "name": "z", "model": "same", "enabled": True},
        {"interface": "web", "name": "a", "model": "same", "enabled": True},
    ]
    providers["antigravity"]["instances"] = same_model
    providers["openai_main"]["instances"] = [
        *({"protocol": "openai", "endpoint": "chat_completions", **row} for row in same_model),
        {
            "protocol": "openai",
            "endpoint": "chat_completions",
            "name": "processor",
            "interface": "processing",
            "model": "same",
            "enabled": True,
        },
    ]
    providers["zhihu"] = {
        "credentials": providers["tavily"]["credentials"],
        "instances": [
            {"interface": "web", "endpoint": "global_search", "name": "z", "enabled": True},
            {"interface": "web", "endpoint": "global_search", "name": "a", "enabled": True},
            {"interface": "web", "endpoint": "zhihu_search", "name": "first", "enabled": True},
        ],
    }
    request = parse_search_request(
        {
            "keywords": ["K"],
            "providers": {"zhihu": [{}], "antigravity": [{}], "openai_main": [{}]},
        }
    )
    async with _search_view(providers) as view:
        assert [s.key for s in resolve_selection(request, view)] == [
            InstanceKey("openai_main", "z"),
            InstanceKey("openai_main", "a"),
            InstanceKey("antigravity", "z"),
            InstanceKey("antigravity", "a"),
            InstanceKey("zhihu", "z"),
            InstanceKey("zhihu", "a"),
            InstanceKey("zhihu", "first"),
        ]
        pinned = parse_search_request(
            {
                "question": "Q",
                "providers": {
                    "antigravity": [{"instance": "z"}],
                    "openai_main": [{"instance": "a"}, {"instance": "a"}],
                },
            }
        )
        assert [(s.key, s.ordinal) for s in resolve_selection(pinned, view)] == [
            (InstanceKey("openai_main", "a"), 0),
            (InstanceKey("openai_main", "a"), 1),
            (InstanceKey("antigravity", "z"), 0),
        ]


@pytest.mark.parametrize(
    ("name", "entry"),
    [
        ("unknown", {}),
        ("brave", {}),
        ("jina", {}),
        ("tavily", {"instance": "disabled"}),
        ("tavily", {"instance": "basic"}),
        ("tavily", {"instance": "papers"}),
        ("tavily", {"instance": "FAST"}),
        ("tavily", {"instance": " fast "}),
        ("openai_main", {"instance": "processor"}),
    ],
)
async def test_instance_selection_rejects_invalid_final_entry(
    name: str, entry: dict[str, str]
) -> None:
    claimed = {"tavily": [{"instance": "deep"}]}
    claimed.setdefault(name, []).append(entry)
    request = parse_search_request({"question": "Q", "providers": claimed, "include_others": True})
    async with _search_view(_instance_providers()) as view:
        with pytest.raises(InputFailure) as error:
            resolve_selection(request, view)
    assert error.value.code is ErrorCode.BAD_REQUEST
    assert error.value.message == "Search selector has no enabled match"


def test_instance_selection_empty_view_distinguishes_default_and_explicit() -> None:
    assert resolve_selection(parse_search_request({"question": "Q"}), {}) == ()
    request = parse_search_request({"question": "Q", "providers": {"tavily": [{}]}})
    with pytest.raises(InputFailure) as error:
        resolve_selection(request, {})
    assert error.value.code is ErrorCode.BAD_REQUEST


@pytest.mark.parametrize("provider", ["tinyfish", "firecrawl"])
async def test_web_selector_excludes_fetch_only_and_disabled_providers(
    tmp_path: Path, provider: str
) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(500)

    registry = builtin_definitions()
    paths = RuntimePaths.from_home(tmp_path)
    runtime = await Runtime.build(
        resolve_config(runtime_config(), registry, runtime_environment()),
        paths,
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    original = runtime.bindings.search_view
    try:
        with pytest.raises(InputFailure) as error:
            await runtime.search_orchestrator.search(
                SearchRequest(keywords=("query",), providers={provider: (SearchEntry("search"),)}),
                request_id="11111111",
            )
        assert error.value.code is ErrorCode.BAD_REQUEST
        assert error.value.message == "Search selector has no enabled match"
        assert calls == []
        assert not list(paths.results_dir.glob("*"))
        assert runtime.bindings.search_view is original
        assert [p.provider for p in runtime.bindings.fetch_view] == [
            "tavily",
            "tinyfish",
            "parallel",
        ]
    finally:
        await runtime.aclose()


@pytest.mark.parametrize(
    ("provider", "instance"),
    [
        ("primary", None),
        ("primary", "global"),
        ("openai", None),
        ("primary", "search"),
        ("primary", "processing"),
        ("secondary", "search"),
    ],
)
async def test_llm_selectors_do_not_match_client_protocol_or_fetch_namespace(
    tmp_path: Path, provider: str, instance: str | None
) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(500)

    registry = builtin_definitions()
    runtime = await Runtime.build(
        resolve_config(runtime_config(), registry, runtime_environment()),
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    try:
        assert {k for k, b in runtime.bindings.directory.items() if b.resolved.kind == "llm"} == {
            InstanceKey("primary", "processing"),
            InstanceKey("secondary", "web"),
        }
        with pytest.raises(InputFailure) as error:
            await runtime.search_orchestrator.search(
                SearchRequest(
                    question="prompt",
                    providers={provider: (SearchEntry(instance=instance),)},
                ),
                request_id="11111111",
            )
        assert error.value.code is ErrorCode.BAD_REQUEST
        assert calls == []
        assert (
            configured_capacity(
                runtime.bindings.directory[InstanceKey("primary", "processing")].target
            ).max_observed_in_use
            == 0
        )
        assert (
            configured_capacity(
                runtime.bindings.directory[InstanceKey("secondary", "web")].target
            ).max_observed_in_use
            == 0
        )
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

    registry = builtin_definitions()
    raw = runtime_config()
    aliases = raw["providers"]
    assert isinstance(aliases, dict)
    aliases["secondary"]["instances"][0]["extra_body"] = {"temperature": 0.3}
    aliases["secondary"]["instances"].append(
        {
            "protocol": "openai",
            "endpoint": "chat_completions",
            "interface": "web",
            "name": "alternate",
            "enabled": True,
            "model": "new",
        }
    )
    resolved = resolve_config(raw, registry, runtime_environment())
    runtime = await Runtime.build(
        resolved,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    search_view, fetch_view = runtime.bindings.search_view, runtime.bindings.fetch_view
    directory = runtime.bindings.directory
    first = directory[InstanceKey("secondary", "web")]
    alternate = directory[InstanceKey("secondary", "alternate")]
    assert first.target is alternate.target
    gate = configured_capacity(first.target)
    search = runtime.search_orchestrator
    invocation = first.resolved.invocation
    stages = runtime.fetch_orchestrator._stages
    scheduler = stages._fetch_scheduler
    assert isinstance(scheduler, ProcessingScheduler)
    public_pool = scheduler._public_pool
    try:
        path = Path(
            await search.search(
                SearchRequest(
                    question="prompt",
                    providers={"secondary": (SearchEntry("web"),)},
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
        assert (
            configured_capacity(
                runtime.bindings.directory[InstanceKey("primary", "processing")].target
            ).max_observed_in_use
            == 0
        )
        assert (
            configured_capacity(
                runtime.bindings.directory[InstanceKey("secondary", "web")].target
            ).max_observed_in_use
            == 1
        )
        assert (
            runtime.bindings.search_view is search_view
            and runtime.bindings.fetch_view is fetch_view
        )
        assert runtime.bindings.directory is directory and configured_capacity(first.target) is gate
        assert search._search_view is search_view and runtime.fetch_orchestrator._stages is stages
        assert stages._fetch_scheduler is scheduler and scheduler._public_pool is public_pool
        configured = tuple(entry.invocation for entry in public_pool.entries)
        assert (
            tuple(entry.key for entry in public_pool.entries) == resolved.fetch_llm.public_pool.keys
        )
        assert configured == tuple(
            directory[key].resolved.invocation for key in resolved.fetch_llm.public_pool.keys
        )
        assert [item.provider for item in configured] == ["primary"]
        await search.search(
            SearchRequest(
                question="again",
                providers={"secondary": (SearchEntry("alternate"),)},
            ),
            request_id="22222222",
        )
        assert len(calls) == 2
        assert json.loads(calls[1].content)["model"] == "new"
        assert "temperature" not in json.loads(calls[1].content)
        assert directory[InstanceKey("secondary", "web")] is first
        current = first.resolved.invocation
        assert isinstance(current, LLMInvocation)
        assert current is not invocation and current == invocation
        assert current.model == "search" and current.extra_body == {"temperature": 0.3}
        assert configured_capacity(alternate.target) is gate
    finally:
        await runtime.aclose()
