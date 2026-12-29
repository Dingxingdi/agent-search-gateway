import asyncio
import json
import logging
import tomllib
from collections.abc import AsyncIterator, Callable, Coroutine, Mapping
from contextlib import aclosing, asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from agent_search_gateway.config.resolve import resolve_config
from agent_search_gateway.contracts import requests
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.options import PreparedOptions
from agent_search_gateway.contracts.requests import (
    FetchInstanceOverride,
    FetchOverrides,
    SearchEntry,
    SearchRequest,
    URLFetchRequest,
    parse_search_request,
)
from agent_search_gateway.credentials.pool import CredentialPool
from agent_search_gateway.errors import ErrorCode, ExecutionFailure, InputFailure
from agent_search_gateway.fetch.options import FetchPreflight
from agent_search_gateway.providers.native.pooled import PooledAcademicProvider, PooledWebProvider
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime import Runtime, RuntimeBindings, build_bindings
from agent_search_gateway.search import plan
from agent_search_gateway.search.plan import AcademicCall, WebCall
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.url_normalization import normalize_url
from tests.support.http import recording_response_transport
from tests.support.instance_config import PROCESSOR_TOML, PUBLIC_POOL_TOML


@asynccontextmanager
async def _idle_bindings(
    data: dict[str, object], environ: dict[str, str]
) -> AsyncIterator[RuntimeBindings]:
    config = resolve_config(data, builtin_definitions(), {"POST_KEY": "post", **environ})
    transport, sent = recording_response_transport(500, b"")

    def factory(**kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=transport)

    async with aclosing(await build_bindings(config, http_client_factory=factory)) as bindings:
        yield bindings
    assert sent == []


@pytest.mark.parametrize("reverse", [False, True])
async def test_instance_options_check_every_transport_before_reserving(
    reverse: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    credentials = [
        {"api_url": "https://native.test", "api_key_env": "DIRECT"},
        {"api_url": "https://ai-gateway.vercel.sh", "api_key_env": "GATEWAY"},
    ]
    if reverse:
        credentials.reverse()
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    data["providers"]["deepseek"] = {
        "credentials": credentials,
        "instances": [
            {"name": "search", "interface": "web", "endpoint": "search", "enabled": True}
        ],
    }
    reserve = AsyncMock()
    monkeypatch.setattr(CredentialPool, "try_reserve", reserve)
    async with _idle_bindings(data, {"DIRECT": "one", "GATEWAY": "two"}) as bindings:

        def prepare(override: dict[str, object]) -> plan.SearchPlan:
            request = requests.parse_search_request(
                {"keywords": ["K"], "providers": {"deepseek": [{}, {"extra_body": override}]}}
            )
            return plan.prepare_plan(request, bindings.search_view)

        assert len(prepare({"count": 3}).calls) == 2
        with pytest.raises(InputFailure) as caught:
            prepare({"custom_filter": {"limit": 3}})
        assert caught.value.code is ErrorCode.BAD_REQUEST
        assert caught.value.__context__ is None
        reserve.assert_not_called()


async def test_instance_query_limit_uses_longest_member_and_only_drops_auto_context() -> None:
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    longest = "https://longer.test/search?ten%61nt=west"
    data["providers"]["tinyfish"] = {
        "instances": [
            {"name": "search", "interface": "web", "endpoint": "search", "enabled": True}
        ],
        "credentials": [
            {"search_api_url": url, "fetch_api_url": "https://fetch.test", "api_key_env": name}
            for url, name in (("https://a.test/search", "SHORT"), (longest, "LONG"))
        ],
    }
    data["providers"]["arxiv"] = {
        "instances": [
            {"name": "query", "interface": "academic", "endpoint": "query", "enabled": True}
        ],
        "credentials": [{"api_url": "https://paper.test?tenant=west"}],
    }
    async with _idle_bindings(data, {"SHORT": "one", "LONG": "two"}) as bindings:

        def prepare(body: dict[str, str]) -> plan.WebCall:
            request = requests.parse_search_request(
                {
                    "keywords": ["é"],
                    "question": "Q",
                    "providers": {"tinyfish": [{"extra_body": body}]},
                }
            )
            [call] = plan.prepare_plan(request, bindings.search_view).require_calls()
            assert isinstance(call, plan.WebCall)
            return call

        pad = "x" * (65_536 - len(longest + "&query=%C3%A9&pad="))
        fits = prepare({"pad": pad}).binding.options
        assert fits is not None and fits.goal is None and fits.values == {"pad": pad}
        shorter = prepare({"pad": pad[:-10]}).binding.options
        assert shorter is not None and shorter.goal == "Q"
        for body in ({"pad": pad + "x"}, {"pad": pad, "purpose": "Q"}, {"tenant": "custom"}):
            with pytest.raises(InputFailure) as caught:
                prepare(body)
            assert caught.value.code is ErrorCode.BAD_REQUEST
            assert caught.value.__context__ is None
        skipped = requests.parse_search_request(
            {"question": "Q", "providers": {"arxiv": [{"extra_body": {"tenant": "custom"}}]}}
        )
        with pytest.raises(InputFailure) as caught:
            plan.prepare_plan(skipped, bindings.search_view)
        assert caught.value.code is ErrorCode.BAD_REQUEST
        compiled = plan.prepare_plan(requests.SearchRequest(keywords=('""',)), bindings.search_view)
        assert [call.key.provider for call in compiled.calls] == ["tinyfish", "arxiv"]


@pytest.mark.parametrize("reverse", [False, True])
async def test_fetch_options_preflight_all_enabled_instances_and_transports(
    reverse: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    data["providers"]["local"]["instances"].extend(
        {
            "protocol": "openai",
            "endpoint": "responses",
            "name": name,
            "interface": "fetch",
            "model": "m",
            "enabled": True,
            "extra_body": {"custom": {"default": name}},
        }
        for name in ("first", "tail")
    )
    data["providers"]["antigravity"] = {
        "credentials": [{}],
        "instances": [{"name": "read", "interface": "fetch", "enabled": True}],
    }
    credentials = [
        {"api_url": "https://native.test", "api_key_env": "DIRECT"},
        {"api_url": "https://ai-gateway.vercel.sh", "api_key_env": "GATEWAY"},
    ]
    if reverse:
        credentials.reverse()
    data["providers"]["deepseek"] = {
        "credentials": credentials,
        "instances": [{"interface": "fetch", "endpoint": "fetch", "name": "body", "enabled": True}],
    }
    monkeypatch.setattr(PooledWebProvider, "supports_url", lambda *_: pytest.fail("premature"))
    reserve = AsyncMock()
    monkeypatch.setattr(CredentialPool, "try_reserve", reserve)
    async with _idle_bindings(data, {"DIRECT": "one", "GATEWAY": "two"}) as bindings:
        check = FetchPreflight(bindings.fetch_view)
        url = normalize_url("https://page.test")

        def prepare(options: object) -> Mapping[InstanceKey, PreparedOptions]:
            request = requests.parse_fetch_request({"url": url, "focus": None, "options": options})
            return check.prepare_fetch_options(request.options, url=url)

        first, tail = InstanceKey("local", "first"), InstanceKey("local", "tail")
        options = {
            "local": {
                "extra_body": {"custom": {"shared": [1]}, "temperature": 1},
                "instances": {"tail": {"extra_body": {"temperature": 0}}},
            }
        }
        prepared = prepare(options)
        assert set(prepared) == {first, tail, InstanceKey("deepseek", "body")}
        for key, temperature in ((first, 1), (tail, 0)):
            assert prepared[key].private
            assert prepared[key].values == {
                "custom": {"default": key.instance, "shared": [1]},
                "temperature": temperature,
            }
        assert prepared[first].values["custom"] is not prepared[tail].values["custom"]
        assert prepare({})[tail].values == {"custom": {"default": "tail"}}
        invalid_options: tuple[object, ...] = (
            {"antigravity": {}},
            {"antigravity": {"instances": {"read": {}}}},
            {"deepseek": {"instances": {"body": {"extra_body": {"custom": 1}}}}},
            {"local": {"instances": {"tail": {"extra_body": {"input": "private"}}}}},
            {
                "local": {
                    "extra_body": {"stream": True},
                    "instances": {
                        "tail": {"extra_body": {"stream": False}},
                        "first": {"extra_body": {"stream": False}},
                    },
                }
            },
        )
        for invalid in invalid_options:
            with pytest.raises(InputFailure) as caught:
                prepare(invalid)
            assert caught.value.code is ErrorCode.BAD_REQUEST
            assert caught.value.__context__ is None
        reserve.assert_not_called()


async def test_fetch_instance_overrides_cannot_change_model_or_overflow_any_member() -> None:
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    data["providers"]["keenable"] = {
        "credentials": [
            {"api_url": f"https://{host}.test", "api_key_env": name}
            for host, name in (("short", "SHORT"), ("longer", "LONG"))
        ],
        "instances": [{"interface": "fetch", "endpoint": "fetch", "name": "read", "enabled": True}],
    }
    async with _idle_bindings(data, {"SHORT": "one", "LONG": "two"}) as bindings:
        preflight = FetchPreflight(bindings.fetch_view)
        url = normalize_url("https://page.test")
        longest = "https://longer.test/v1/fetch?url=https%3A%2F%2Fpage.test&pad="
        fits = "x" * (65_536 - len(longest))

        def local(body: dict[str, object]) -> FetchOverrides:
            return FetchOverrides(instances={"read": FetchInstanceOverride(body)})

        preflight.prepare_fetch_options({"keenable": local({"pad": fits})}, url=url)
        for invalid in (
            local({"pad": fits + "x"}),
            local({"model": "private"}),
            FetchOverrides(extra_body={"model": "private"}),
        ):
            with pytest.raises(InputFailure) as caught:
                preflight.prepare_fetch_options({"keenable": invalid}, url=url)
            assert caught.value.code is ErrorCode.BAD_REQUEST
            assert caught.value.__context__ is None


def _members(host: str, count: int = 2, **fields: str) -> list[dict[str, object]]:
    return [
        {
            "api_url": f"https://{host}-{index}.test",
            "max_concurrency": 1,
            "rate_limits": [{"requests": 20, "period_seconds": 600}],
            **fields,
        }
        for index in range(count)
    ]


@asynccontextmanager
async def _runtime(
    home: Path,
    respond: Callable[[httpx.Request], httpx.Response]
    | Callable[[httpx.Request], Coroutine[None, None, httpx.Response]],
    *,
    providers: dict[str, object],
) -> AsyncIterator[Runtime]:
    raw = {
        "providers": {
            **providers,
            "unpaywall": {
                "instances": [
                    {"name": "doi", "interface": "resolve", "endpoint": "doi", "enabled": True}
                ],
                "credentials": _members("oa", 1, contact_email_env="CONTACT"),
            },
            "llm": {
                "type": "llm",
                "instances": [
                    {
                        "name": "processing",
                        "protocol": "openai",
                        "endpoint": "chat_completions",
                        "enabled": True,
                        "interface": "processing",
                        "model": "test",
                    }
                ],
                "credentials": [{"api_url": "https://llm.test", "api_key_env": "LLM"}],
            },
        },
        "fetch_llm": {"providers": [{"provider": "llm", "instance": "processing"}]},
        "retry": {"max_attempts": 2},
    }
    config = resolve_config(
        raw,
        builtin_definitions(),
        {
            **{f"TAVILY_{i}": f"offline-tavily-{i}" for i in range(3)},
            "LLM": "offline-llm",
            "KEY": "test-key",
            "CONTACT": "contact@example.test",
        },
    )
    runtime = await Runtime.build(
        config,
        RuntimePaths.from_home(home),
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    try:
        yield runtime
    finally:
        await runtime.aclose()


def _web(count: int = 2) -> dict[str, object]:
    return {
        "tavily": {
            "instances": [
                {"name": "search", "interface": "web", "endpoint": "search", "enabled": True}
            ],
            "credentials": _members("tavily", count, api_key_env="KEY"),
        },
        "parallel": {
            "instances": [
                {"name": "search", "interface": "web", "endpoint": "search", "enabled": True}
            ],
            "credentials": _members("parallel", api_key_env="KEY"),
        },
        "firecrawl": {
            "instances": [
                {"name": "search", "interface": "web", "endpoint": "search", "enabled": False}
            ]
        },
    }


def _assert_idle(runtime: Runtime, home: Path) -> None:
    for bound in runtime.bindings.search_view.values():
        provider = bound.target
        assert isinstance(provider, (PooledWebProvider, PooledAcademicProvider))
        assert provider._pool._cursor == 0
        for member in provider._pool._members:
            assert member.capacity is not None and member.capacity.max_observed_in_use == 0
            assert member.rate is not None and member.rate._last_sent is None
    assert runtime.store._records == {}
    assert not list(RuntimePaths.from_home(home).results_dir.glob("*"))


async def test_mixed_search_rejects_every_call_when_last_pair_forbids_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    providers: dict[str, object] = {
        "antigravity": {"credentials": [{}], "instances": [{"name": "web", "interface": "web"}]},
        "mixed": {
            "type": "llm",
            "credentials": _members("mixed", 1, api_key_env="KEY"),
            "instances": [
                {
                    "name": endpoint,
                    "protocol": "openai",
                    "endpoint": endpoint,
                    "interface": "web",
                    "model": "same",
                }
                for endpoint in ("chat_completions", "responses")
            ],
        },
    }
    sent: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        return httpx.Response(500)

    launch = AsyncMock()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    override = {"extra_body": {"instructions": "PRIVATE"}}
    async with _runtime(tmp_path, respond, providers=providers) as runtime:
        view = runtime.bindings.search_view
        control = parse_search_request(
            {
                "question": "Q",
                "providers": {"mixed": [{"instance": "chat_completions", **override}]},
                "include_others": True,
            }
        )
        agent, chat = plan.prepare_plan(control, view).require_calls()
        assert isinstance(agent, plan.AgentCall) and isinstance(chat, plan.LLMCall)
        assert chat.invocation.extra_body == override["extra_body"]

        request = parse_search_request(
            {"question": "Q", "providers": {"mixed": [override]}, "include_others": True}
        )
        with pytest.raises(InputFailure) as caught:
            await runtime.search_orchestrator.search(request, request_id="11111111")
        assert caught.value.code is ErrorCode.BAD_REQUEST
        assert caught.value.message == "Invalid provider options"
        assert caught.value.__context__ is None
        assert sent == []
        launch.assert_not_called()


@pytest.mark.parametrize(
    "override",
    [
        {"numResults": 3},
        {"numResults": 3, "limit": 10},
        *[{"limit": value} for value in (0, 101, -1, True, False, 1.0, "10", None)],
    ],
)
async def test_context_search_bad_override_prevents_all_dispatch(
    tmp_path: Path, override: dict[str, object]
) -> None:
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return httpx.Response(200, json={"results": []})

    providers = _web()
    providers["context_dev"] = {
        "credentials": _members("context", 1, api_key_env="KEY"),
        "instances": [
            {
                "name": "web_search",
                "interface": "web",
                "endpoint": "search",
                "extra_body": {"limit": 10},
            }
        ],
    }
    request = SearchRequest(
        keywords=("query",),
        providers={
            "tavily": (SearchEntry(instance="search"),),
            "context_dev": (SearchEntry(instance="web_search", extra_body=override),),
        },
    )
    async with _runtime(tmp_path, respond, providers=providers) as runtime:
        with pytest.raises(InputFailure) as caught:
            await runtime.search_orchestrator.search(request, request_id="11111111")
        assert caught.value.code is ErrorCode.BAD_REQUEST
        assert caught.value.message == "Invalid provider options"
        assert caught.value.__context__ is None
        assert calls == []
        _assert_idle(runtime, tmp_path)


async def test_exa_highlights_is_not_an_override_target() -> None:
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    data["providers"]["exa"] = {
        "credentials": [{"api_url": "https://exa.test", "api_key_env": "KEY"}],
        "instances": [{"name": "contents", "interface": "fetch", "endpoint": "contents"}],
    }
    async with _idle_bindings(data, {"KEY": "synthetic"}) as bindings:
        preflight = FetchPreflight(bindings.fetch_view)
        options = FetchOverrides(instances={"highlights": FetchInstanceOverride({})})
        with pytest.raises(InputFailure) as caught:
            preflight.prepare_fetch_options(
                {"exa": options}, url=normalize_url("https://page.test")
            )
        assert caught.value.code is ErrorCode.BAD_REQUEST


async def test_invalid_last_target_prevents_first_provider_from_starting(tmp_path: Path) -> None:
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return httpx.Response(200, json={"results": []})

    async with _runtime(tmp_path / "control", respond, providers=_web()) as control:
        await control.search_orchestrator.search(
            SearchRequest(keywords=("query",)), request_id="11111111"
        )
    assert calls == ["tavily-0.test", "parallel-0.test"]
    expected = calls.copy()
    calls.clear()
    async with _runtime(tmp_path, respond, providers=_web()) as runtime:
        search = runtime.search_orchestrator.search
        cases = [
            ("parallel", SearchEntry(extra_body={"query": "PRIVATE"}, instance="search")),
            ("parallel", SearchEntry(extra_body={"mode": "PRIVATE"}, instance="search")),
            ("firecrawl", SearchEntry(extra_body={}, instance="search")),
            ("PRIVATE", SearchEntry(extra_body={}, instance="search")),
            ("Parallel", SearchEntry(extra_body={}, instance="search")),
            ("tavily", SearchEntry(extra_body={}, instance="papers")),
        ]
        for selector, entry in cases:
            valid = SearchEntry(extra_body={"max_results": 3}, instance="search")
            providers: dict[str, tuple[SearchEntry, ...]] = {"tavily": (valid,)}
            providers[selector] = (*providers.get(selector, ()), entry)
            request = SearchRequest(keywords=("query",), providers=providers, include_others=True)
            with pytest.raises(InputFailure) as caught:
                await search(request, request_id="22222222")
            assert caught.value.code is ErrorCode.BAD_REQUEST
            assert "PRIVATE" not in str(caught.value)
            assert calls == []
            _assert_idle(runtime, tmp_path)
        # A separate options map cannot add another provider to an explicit selection.
        with pytest.raises(InputFailure) as legacy:
            parse_search_request(
                {
                    "keywords": ["query"],
                    "providers": {
                        "tavily": [{"instance": "search", "extra_body": {"max_results": 3}}]
                    },
                    "options": {"parallel": {}},
                }
            )
        assert legacy.value.code is ErrorCode.BAD_REQUEST
        assert calls == []
        _assert_idle(runtime, tmp_path)
        await search(SearchRequest(keywords=("query",)), request_id="33333333")
        assert calls == expected


@pytest.mark.parametrize("member", [1, 0], ids=["fallback", "primary"])
@pytest.mark.parametrize(
    ("query", "fields"),
    [
        ("js%5Frender=false", {"mode": "auto"}),
        ("premium_proxy=", {"mode": "auto"}),
        ("mo%64e=%61uto", {"js_render": False}),
        ("mode=auto", {"premium_proxy": False}),
        ("mode=auto", {"mode": "auto"}),
        ("js_render", {"js_render": True}),
    ],
)
async def test_zenrows_fallback_manual_flag_conflicts_with_explicit_auto(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    member: int,
    query: str,
    fields: dict[str, object],
) -> None:
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return httpx.Response(200, json={"parsed": {"organic_results": []}})

    members = _members("zenrows", api_key_env="KEY")
    members[member]["api_url"] = f"https://zenrows-{member}.test?{query}"
    web: dict[str, object] = {
        "zenrows": {
            "instances": [
                {"endpoint": "fetch", "enabled": True, "name": "search", "interface": "web"},
                {"endpoint": "fetch", "enabled": True, "name": "reader", "interface": "fetch"},
            ],
            "credential_strategy": "fill_first",
            "credentials": members,
        }
    }
    async with _runtime(tmp_path, respond, providers=web) as runtime:
        provider = runtime.bindings.search_view[InstanceKey("zenrows", "search")].target
        assert isinstance(provider, PooledWebProvider)
        reserve = AsyncMock(wraps=provider._pool.try_reserve)
        monkeypatch.setattr(provider._pool, "try_reserve", reserve)
        search = runtime.search_orchestrator.search
        with pytest.raises(InputFailure) as invalid:
            await search(
                SearchRequest(
                    keywords=("query",),
                    providers={"zenrows": (SearchEntry(), SearchEntry(extra_body=fields))},
                ),
                request_id="11111111",
            )
        assert invalid.value.code is ErrorCode.BAD_REQUEST
        assert invalid.value.message == "Invalid provider options"
        fetch = runtime.fetch_orchestrator.url_fetch
        url = normalize_url("https://page.test/")
        with pytest.raises(InputFailure) as fresh:
            await fetch(
                URLFetchRequest(str(url), options={"zenrows": FetchOverrides(extra_body=fields)})
            )
        assert fresh.value.code is ErrorCode.BAD_REQUEST
        assert fresh.value.message == "Invalid provider options"
        _assert_idle(runtime, tmp_path)
        runtime.store.admit(url, "page")
        runtime.store.accept_candidate(url, content="cached")
        ready = runtime.store.mark_ready(url)
        with pytest.raises(InputFailure) as cached:
            await fetch(
                URLFetchRequest(str(url), options={"zenrows": FetchOverrides(extra_body=fields)})
            )
        assert cached.value.code is ErrorCode.BAD_REQUEST
        assert cached.value.message == "Invalid provider options"
        assert runtime.store.get(url) is ready
        assert await fetch(URLFetchRequest(str(url))) == "cached"
        assert not calls
        reserve.assert_not_called()
        await search(SearchRequest(keywords=("query",)), request_id="22222222")
        assert calls == ["zenrows-0.test"]
        reserve.assert_awaited_once()


async def test_web_query_size_includes_every_member_endpoint_before_fanout(tmp_path: Path) -> None:
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.host == "brave-1.test":
            assert len(str(request.url).encode("ascii")) == 65_536
            assert str(request.url) == full + fits
        calls.append(request.url.host)
        return httpx.Response(200, json={"results": []})

    members = _members("brave", api_key_env="KEY")
    members[1]["api_url"] = "https://brave-1.test/extra?tenant=xy&tenant="
    web = _web()
    web["brave"] = {
        "instances": [
            {"name": "web_search", "interface": "web", "endpoint": "web_search", "enabled": True}
        ],
        "credentials": members,
    }
    full = "https://brave-1.test/extra/res/v1/web/search?tenant=xy&tenant=&q=%C3%A9&foo="
    fits = "x" * (65_536 - len(full))
    async with _runtime(tmp_path, respond, providers=web) as runtime:
        search = runtime.search_orchestrator.search
        with pytest.raises(InputFailure) as caught:
            await search(
                SearchRequest(
                    keywords=("é",),
                    providers={
                        "brave": (
                            SearchEntry(extra_body={"foo": fits + "x"}, instance="web_search"),
                        ),
                    },
                    include_others=True,
                ),
                request_id="11111111",
            )
        assert caught.value.code is ErrorCode.BAD_REQUEST
        assert calls == []
        _assert_idle(runtime, tmp_path)
        await search(
            parse_search_request(
                {
                    "keywords": [" é "],
                    "providers": {
                        "brave": [{"instance": "web_search", "extra_body": {"foo": fits}}]
                    },
                    "include_others": True,
                }
            ),
            request_id="22222222",
        )
        assert calls == ["tavily-0.test", "parallel-0.test", "brave-0.test"]
        await search(
            SearchRequest(
                keywords=("é",),
                providers={
                    "brave": (SearchEntry(extra_body={"foo": fits}, instance="web_search"),),
                },
            ),
            request_id="33333333",
        )
        assert calls[3:] == ["brave-1.test"]


async def test_fetch_query_size_checked_before_ready_cache_reuse(tmp_path: Path) -> None:
    def unexpected(request: httpx.Request) -> httpx.Response:
        pytest.fail("Unexpected HTTP request")

    members = _members("scraper", 1, api_key_env="KEY")
    full = "https://scraper-0.test?api_key=&url=https%3A%2F%2Fpage.test%2F%3Fq%3Da&foo="
    fits = "x" * (65_536 - len(full) - len("test-key"))
    web: dict[str, object] = {
        "scraperapi": {
            "instances": [
                {
                    "name": "scrape",
                    "interface": "fetch",
                    "endpoint": "scrape",
                    "enabled": True,
                    "extra_body": {"foo": fits + "x"},
                }
            ],
            "credentials": members,
        }
    }
    async with _runtime(tmp_path, unexpected, providers=web) as runtime:
        url = normalize_url("https://page.test/?q=a")
        runtime.store.admit(url, "page")
        runtime.store.accept_candidate(url, content="cached")
        ready = runtime.store.mark_ready(url)
        fetch = runtime.fetch_orchestrator.url_fetch
        with pytest.raises(InputFailure) as caught:
            await fetch(URLFetchRequest(str(url)))
        assert caught.value.code is ErrorCode.BAD_REQUEST
        assert runtime.store.get(url) is ready
        assert (
            await fetch(
                URLFetchRequest(
                    str(url), options={"scraperapi": FetchOverrides(extra_body={"foo": fits})}
                )
            )
            == "cached"
        )


@pytest.mark.parametrize("static_query", [False, True])
async def test_paper_query_size_tracks_httpx_params_and_static_endpoints(
    tmp_path: Path, static_query: bool
) -> None:
    calls: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.host.startswith("scholar"):
            return httpx.Response(200, json={"data": []})
        return httpx.Response(200, json={"message": {"items": []}})

    members = _members("crossref", 1, contact_email_env="CONTACT")
    params = "query=test&mailto=contact%40example.test&foo="
    if static_query:
        members[0]["api_url"] = "https://crossref-0.test?tenant=xy"
        params = "https://crossref-0.test/works?tenant=xy&" + params
    fits = "x" * (65_536 - len(params))
    papers = _papers()
    papers["crossref"] = {
        "instances": [
            {"name": "works", "interface": "academic", "endpoint": "works", "enabled": True}
        ],
        "credentials": members,
    }
    async with _runtime(tmp_path, respond, providers=papers) as runtime:
        search = runtime.search_orchestrator.search
        with pytest.raises(InputFailure) as caught:
            await search(
                SearchRequest(
                    keywords=("test",),
                    providers={
                        "crossref": (
                            SearchEntry(extra_body={"foo": fits + "x"}, instance="works"),
                        ),
                    },
                    include_others=True,
                ),
                request_id="11111111",
            )
        assert caught.value.code is ErrorCode.BAD_REQUEST
        assert calls == []
        _assert_idle(runtime, tmp_path)
        await search(
            SearchRequest(
                keywords=("test",),
                providers={
                    "crossref": (SearchEntry(extra_body={"foo": fits}, instance="works"),),
                },
            ),
            request_id="22222222",
        )
        [request] = calls
        assert len(str(request.url) if static_query else request.url.query) == 65_536


async def test_arxiv_checks_compiled_size_and_preserves_compiler_failures(tmp_path: Path) -> None:
    calls: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.host == "arxiv-0.test":
            return httpx.Response(200, text='<feed xmlns="http://www.w3.org/2005/Atom"/>')
        return httpx.Response(200, json={"data": []})

    papers = _papers()
    papers["arxiv"] = {
        "instances": [
            {"name": "query", "interface": "academic", "endpoint": "query", "enabled": True}
        ],
        "credentials": _members("arxiv", 1),
    }
    params = "search_query=%28ti%3Atest+OR+abs%3Atest%29&foo="
    fields: dict[str, object] = {"foo": "x" * (65_537 - len(params))}
    async with _runtime(tmp_path, respond, providers=papers) as runtime:
        search = runtime.search_orchestrator.search
        with pytest.raises(InputFailure) as caught:
            await search(
                SearchRequest(
                    keywords=("test",),
                    providers={"arxiv": (SearchEntry(extra_body=fields, instance="query"),)},
                    include_others=True,
                ),
                request_id="11111111",
            )
        assert caught.value.code is ErrorCode.BAD_REQUEST
        assert calls == []
        _assert_idle(runtime, tmp_path)
        with pytest.raises(ExecutionFailure) as failed:
            await search(
                SearchRequest(
                    keywords=('""',),
                    providers={
                        "arxiv": (SearchEntry(extra_body={"foo": 1}, instance="query"),),
                    },
                ),
                request_id="22222222",
            )
        assert failed.value.code is ErrorCode.ALL_PROVIDERS_FAILED
        assert calls == []
        await search(
            SearchRequest(
                keywords=("test",),
                providers={
                    "arxiv": (SearchEntry(extra_body={"foo": "x" * (65_536 - len(params))}),),
                },
            ),
            request_id="33333333",
        )
        [request] = calls
        assert len(request.url.query) == 65_536


async def test_web_options_preserve_selection_dedup_and_body(tmp_path: Path) -> None:
    calls: list[tuple[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.host, json.loads(request.content)))
        if request.url.host.startswith("tavily"):
            hit = {"url": "https://hit.test/", "content": "first", "raw_content": "body"}
            return httpx.Response(200, json={"results": [hit]})
        return httpx.Response(
            200,
            json={
                "results": [
                    {"url": "https://hit.test/", "excerpts": ["duplicate"]},
                    {"url": "https://second.test/", "excerpts": ["second"]},
                ]
            },
        )

    async with _runtime(tmp_path, respond, providers=_web()) as runtime:
        search = runtime.search_orchestrator.search
        path = await search(
            parse_search_request(
                {
                    "keywords": [" query "],
                    "providers": {
                        "parallel": [
                            {"instance": "search", "extra_body": {"objective": "find paper"}}
                        ]
                    },
                    "include_others": True,
                }
            ),
            request_id="11111111",
        )
        assert calls == [
            ("tavily-0.test", {"query": "query"}),
            ("parallel-0.test", {"search_queries": ["query"], "objective": "find paper"}),
        ]
        assert Path(path).read_text() == (
            '{"type":"web","url":"https://hit.test/","abstract":"first"}\n'
            '{"type":"web","url":"https://second.test/","abstract":"second"}\n'
        )
        record = runtime.store.get(normalize_url("https://hit.test/"))
        assert record is not None and record.raw_content == "body"
        await search(
            SearchRequest(
                keywords=("query",), providers={"parallel": (SearchEntry(instance="search"),)}
            ),
            request_id="22222222",
        )
        assert calls[2:] == [("parallel-1.test", {"search_queries": ["query"]})]


def _papers() -> dict[str, object]:
    return {
        "semantic_scholar": {
            "instances": [
                {
                    "name": "paper_search",
                    "interface": "academic",
                    "endpoint": "paper_search",
                    "enabled": True,
                    "extra_body": {"limit": 20},
                }
            ],
            "credentials": _members("scholar"),
        },
        "crossref": {
            "instances": [
                {
                    "name": "works",
                    "interface": "academic",
                    "endpoint": "works",
                    "enabled": True,
                    "extra_body": {"rows": 7},
                }
            ],
            "credentials": _members("crossref", contact_email_env="CONTACT"),
        },
        "arxiv": {
            "instances": [
                {"name": "query", "interface": "academic", "endpoint": "query", "enabled": False}
            ]
        },
    }


def _paper_response(request: httpx.Request) -> httpx.Response:
    if request.url.host.startswith("scholar"):
        hit = {"paperId": "paper1", "title": "First", "url": "https://paper.test/"}
        return httpx.Response(200, json={"data": [hit]})
    if request.url.host.startswith("crossref"):
        item = {"DOI": "10.1234/example", "title": ["Second"]}
        return httpx.Response(200, json={"message": {"items": [item]}})
    assert request.url.host == "oa-0.test"
    return httpx.Response(200, json={"is_oa": False, "oa_status": "closed"})


async def test_paper_rejection_precedes_all_pool_and_oa_work(tmp_path: Path) -> None:
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return _paper_response(request)

    async with _runtime(tmp_path / "control", respond, providers=_papers()) as control:
        await control.search_orchestrator.search(
            SearchRequest(keywords=("query",)), request_id="11111111"
        )
    assert calls == ["scholar-0.test", "crossref-0.test", "oa-0.test"]
    expected = calls.copy()
    calls.clear()
    async with _runtime(tmp_path, respond, providers=_papers()) as runtime:
        search = runtime.search_orchestrator.search
        cases = [
            ("crossref", SearchEntry(extra_body={"query": "PRIVATE"}, instance="works")),
            (
                "crossref",
                SearchEntry(extra_body={"filter": {"PRIVATE": True}}, instance="works"),
            ),
            ("unpaywall", SearchEntry(extra_body={}, instance="doi")),
            ("arxiv", SearchEntry(extra_body={}, instance="query")),
            ("tavily", SearchEntry(extra_body={}, instance="papers")),
        ]
        for selector, entry in cases:
            request = SearchRequest(
                keywords=("query",),
                providers={
                    "semantic_scholar": (
                        SearchEntry(extra_body={"limit": 5}, instance="paper_search"),
                    ),
                    selector: (entry,),
                },
                include_others=True,
            )
            with pytest.raises(InputFailure) as caught:
                await search(request, request_id="22222222")
            assert caught.value.code is ErrorCode.BAD_REQUEST
            assert "PRIVATE" not in str(caught.value)
            assert calls == []
            _assert_idle(runtime, tmp_path)
        await search(SearchRequest(keywords=("query",)), request_id="33333333")
        assert calls == expected


async def test_paper_options_apply_only_to_the_selected_source(tmp_path: Path) -> None:
    calls: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return _paper_response(request)

    async with _runtime(tmp_path, respond, providers=_papers()) as runtime:
        search = runtime.search_orchestrator.search
        options = {"limit": 5, "year": "2020-2024"}
        request = parse_search_request(
            {
                "keywords": [" topic "],
                "providers": {
                    "semantic_scholar": [{"instance": "paper_search", "extra_body": options}]
                },
                "include_others": True,
            }
        )
        path = await search(request, request_id="11111111")
        plain = await search(SearchRequest(keywords=("topic",)), request_id="22222222")
        await search(
            SearchRequest(keywords=("topic",), providers=request.providers), request_id="33333333"
        )
        assert [req.url.host for req in calls] == [
            "scholar-0.test",
            "crossref-0.test",
            "oa-0.test",
            "scholar-1.test",
            "crossref-1.test",
            "scholar-0.test",
        ]
        projection = (
            "title,abstract,citationCount,authors,url,publicationDate,"
            "externalIds,fieldsOfStudy,openAccessPdf"
        )
        core = [("query", "topic"), ("fields", projection)]
        scholar = [*core, ("limit", "5"), ("year", "2020-2024")]
        assert calls[0].url.params.multi_items() == calls[5].url.params.multi_items() == scholar
        assert calls[3].url.params.multi_items() == [*core, ("limit", "20")]
        crossref = [
            ("query", "topic"),
            ("mailto", "contact@example.test"),
            ("rows", "7"),
        ]
        assert calls[1].url.params.multi_items() == calls[4].url.params.multi_items() == crossref
        assert Path(path).read_bytes() == Path(plain).read_bytes()
        first, second = [json.loads(line) for line in Path(path).read_text().splitlines()]
        assert first["title"] == "First" and second["title"] == "Second"
        assert second["oa_status"] == "closed"
        for record in (first, second):
            assert record["type"] == "paper"
            assert "options" not in record
            assert runtime.store.get(normalize_url(record["url"])) is not None


async def test_provider_failures_filter_reflected_diagnostics_per_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def fail(*args: object, **kwargs: object) -> None:
        raise ExecutionFailure(
            ErrorCode.ALL_PROVIDERS_FAILED,
            "PRIVATE",
            diagnostics={"http_status": 400, "upstream_message": "PRIVATE"},
        )

    def unexpected(request: httpx.Request) -> httpx.Response:
        pytest.fail("Unexpected HTTP request")

    caplog.set_level(logging.DEBUG, logger="agent_search_gateway.search")
    async with _runtime(tmp_path, unexpected, providers={**_web(), **_papers()}) as runtime:
        for bound in runtime.bindings.search_view.values():
            provider = bound.target
            monkeypatch.setattr(provider, "search", fail)
        with pytest.raises(ExecutionFailure) as web_error:
            await runtime.search_orchestrator.search(
                SearchRequest(
                    keywords=("query",),
                    providers={
                        "tavily": (
                            SearchEntry(extra_body={"field": "PRIVATE"}, instance="search"),
                        ),
                        "parallel": (SearchEntry(instance="search"),),
                    },
                ),
                request_id="11111111",
            )
        with pytest.raises(ExecutionFailure) as paper_error:
            await runtime.search_orchestrator.search(
                SearchRequest(
                    keywords=("query",),
                    providers={
                        "semantic_scholar": (SearchEntry(instance="paper_search"),),
                        "crossref": (SearchEntry(instance="works"),),
                    },
                ),
                request_id="22222222",
            )
        assert web_error.value.code is paper_error.value.code is ErrorCode.ALL_PROVIDERS_FAILED
        failures = [
            vars(record)["gateway_fields"]
            for record in caplog.records
            if getattr(record, "gateway_event", None) == "provider_failed"
        ]
        assert len(failures) == 4
        for fields in failures:
            assert fields["http_status"] == 400
            # Parallel alone has neither configured defaults nor a request override.
            assert ("upstream_message" in fields) == (fields["provider"] == "parallel")


@pytest.mark.parametrize("count", [1, 2])
async def test_bad_status_keeps_options_and_only_falls_back_to_other_members(
    tmp_path: Path, count: int
) -> None:
    attempts: list[tuple[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        attempts.append((request.url.host, json.loads(request.content)))
        if request.url.host == "tavily-0.test":
            return httpx.Response(400, json={"error": "PRIVATE"})
        if request.url.host == "tavily-1.test":
            hit = {"url": "https://hit.test/", "content": "success"}
            return httpx.Response(200, json={"results": [hit]})
        return httpx.Response(200, json={"results": []})

    async with _runtime(tmp_path, respond, providers=_web(count)) as runtime:
        path = await runtime.search_orchestrator.search(
            SearchRequest(
                keywords=("query",),
                providers={
                    "tavily": (SearchEntry(extra_body={"custom": "PRIVATE"}, instance="search"),),
                },
                include_others=True,
            ),
            request_id="11111111",
        )
        body = {"query": "query", "custom": "PRIVATE"}
        assert sorted(attempts, key=lambda item: item[0]) == [
            ("parallel-0.test", {"search_queries": ["query"]}),
            *((f"tavily-{index}.test", body) for index in range(count)),
        ]
        expected = (
            '{"type":"web","url":"https://hit.test/","abstract":"success"}\n' if count == 2 else ""
        )
        assert Path(path).read_text() == expected


@pytest.mark.parametrize("empty", [True, False])
async def test_paper_search_retains_successful_sibling_on_rejection(
    tmp_path: Path, empty: bool
) -> None:
    attempts: list[tuple[str, str | None]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        attempts.append((request.url.host, request.url.params.get("custom")))
        if request.url.host.startswith("crossref"):
            return httpx.Response(400, json={"message": "PRIVATE"})
        return httpx.Response(200, json={"data": []}) if empty else _paper_response(request)

    async with _runtime(tmp_path, respond, providers=_papers()) as runtime:
        search = runtime.search_orchestrator.search
        providers = {"crossref": (SearchEntry(extra_body={"custom": "PRIVATE"}, instance="works"),)}
        path = await search(
            SearchRequest(keywords=("query",), providers=providers, include_others=True),
            request_id="11111111",
        )
        assert attempts == [
            ("scholar-0.test", None),
            ("crossref-0.test", "PRIVATE"),
            ("crossref-1.test", "PRIVATE"),
        ]
        if empty:
            assert Path(path).read_text() == ""
        else:
            assert json.loads(Path(path).read_text())["title"] == "First"
        with pytest.raises(ExecutionFailure) as caught:
            await search(
                SearchRequest(keywords=("query",), providers=providers), request_id="22222222"
            )
        assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
        assert attempts[3:] == attempts[1:3]


@asynccontextmanager
async def _valyu_runtime(
    home: Path,
    respond: Callable[[httpx.Request], httpx.Response]
    | Callable[[httpx.Request], Coroutine[None, None, httpx.Response]],
    *,
    web: bool = True,
    academic: bool = True,
    fetch: bool = False,
) -> AsyncIterator[Runtime]:
    members = _members("web", 1, api_key_env="KEY")
    if fetch:
        members[0]["max_concurrency"] = 3
    site = {
        "instances": [
            {"interface": "web", "endpoint": "search", "name": "general", "enabled": web},
            {"endpoint": "search", "name": "papers", "interface": "academic", "enabled": academic},
            {"name": "contents", "interface": "fetch", "endpoint": "contents", "enabled": fetch},
        ],
        "credentials": members,
    }
    async with _runtime(home, respond, providers={"valyu": site}) as runtime:
        yield runtime


@pytest.mark.parametrize("reverse", [False, True])
async def test_valyu_overrides_do_not_cross_categories(tmp_path: Path, reverse: bool) -> None:
    calls: list[tuple[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.host, json.loads(request.content)))
        return httpx.Response(200, json={"success": True, "results": []})

    selectors = [
        SearchEntry(extra_body={"max_num_results": 5}, instance="general"),
        SearchEntry(extra_body={"response_length": 200}, instance="papers"),
    ]
    expected = [
        ("web-0.test", {"query": "query", "search_type": "web", "max_num_results": 5}),
        (
            "web-0.test",
            {
                "query": "query",
                "search_type": "proprietary",
                "included_sources": ["academic"],
                "response_length": 200,
            },
        ),
    ]
    if reverse:
        selectors.reverse()
        expected.reverse()
    async with _valyu_runtime(tmp_path, respond) as runtime:
        for index, entry in enumerate(selectors):
            await runtime.search_orchestrator.search(
                SearchRequest(keywords=("query",), providers={"valyu": (entry,)}),
                request_id=f"{index + 1:08d}",
            )
        assert calls == expected


@pytest.mark.parametrize("web,academic", [(True, False), (False, True), (True, True)])
async def test_bare_valyu_reaches_enabled_routes(tmp_path: Path, web: bool, academic: bool) -> None:
    calls: list[tuple[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.host, json.loads(request.content)))
        return httpx.Response(200, json={"success": True, "results": []})

    async with _valyu_runtime(tmp_path, respond, web=web, academic=academic) as runtime:
        await runtime.search_orchestrator.search(
            SearchRequest(
                keywords=("terms",),
                question="question",
                providers={"valyu": (SearchEntry(),)},
            ),
            request_id="11111111",
        )
    expected = []
    if academic:
        expected.append(
            (
                "web-0.test",
                {"query": "terms", "search_type": "proprietary", "included_sources": ["academic"]},
            )
        )
    if web:
        expected.append(("web-0.test", {"query": "terms", "search_type": "web"}))
    assert (
        sorted(calls, key=lambda item: item[1]["search_type"] if isinstance(item[1], dict) else "")
        == expected
    )


@pytest.mark.parametrize("reverse", [False, True])
async def test_concurrent_valyu_search_and_fetch(tmp_path: Path, reverse: bool) -> None:
    target = "https://example.test/page"
    barrier = asyncio.Barrier(3)
    calls: list[tuple[str, str, object]] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.host, request.url.path, json.loads(request.content)))
        await barrier.wait()
        results = []
        if request.url.path == "/v1/contents":
            results.append({"url": target, "status": "success", "content": "body"})
        return httpx.Response(200, json={"success": True, "results": results})

    selectors = [
        SearchEntry(extra_body={"response_length": 800}, instance="general"),
        SearchEntry(extra_body={"max_num_results": 7}, instance="papers"),
    ]
    if reverse:
        selectors.reverse()
    async with _valyu_runtime(tmp_path, respond, fetch=True) as runtime:
        fetch = runtime.bindings.fetch_view[InstanceKey("valyu", "contents")].target
        assert isinstance(fetch, PooledWebProvider)
        options = fetch.prepare_options("fetch", {"response_length": "long"})
        async with asyncio.timeout(5):
            _, result = await asyncio.gather(
                runtime.search_orchestrator.search(
                    SearchRequest(keywords=("terms",), providers={"valyu": tuple(selectors)}),
                    request_id="11111111",
                ),
                fetch.fetch(normalize_url(target), effective_options=options),
            )
        assert result.content == "body"
    assert sorted(
        calls,
        key=lambda item: (
            item[1],
            item[2]["search_type"]
            if isinstance(item[2], dict) and "search_type" in item[2]
            else "",
        ),
    ) == [
        (
            "web-0.test",
            "/v1/contents",
            {
                "urls": [target],
                "summary": False,
                "screenshot": False,
                "async": False,
                "response_length": "long",
            },
        ),
        (
            "web-0.test",
            "/v1/search",
            {
                "query": "terms",
                "search_type": "proprietary",
                "included_sources": ["academic"],
                "max_num_results": 7,
            },
        ),
        (
            "web-0.test",
            "/v1/search",
            {"query": "terms", "search_type": "web", "response_length": 800},
        ),
    ]


async def test_concurrent_overrides_are_isolated_across_credential_fallback(tmp_path: Path) -> None:
    calls: list[dict[str, object]] = []
    entered = {key: asyncio.Event() for key in ("first", "second")}
    release = {key: asyncio.Event() for key in entered}

    async def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append(body)
        query = body["query"]
        if query in entered and not entered[query].is_set():
            entered[query].set()
            await release[query].wait()
            return httpx.Response(400)
        return httpx.Response(200, json={"results": []})

    web: dict[str, object] = {
        "tavily": {
            "instances": [
                {
                    "name": "search",
                    "interface": "web",
                    "endpoint": "search",
                    "enabled": True,
                    "extra_body": {"nested": {"base": True, "items": [0]}},
                }
            ],
            "credentials": [
                dict(member, api_key_env=f"TAVILY_{i}")
                for i, member in enumerate(_members("tavily", 3))
            ],
        }
    }
    async with _runtime(tmp_path, respond, providers=web) as runtime:
        search = runtime.search_orchestrator.search
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            tasks = {}
            for index, query in enumerate(entered, 1):
                tasks[query] = group.create_task(
                    search(
                        SearchRequest(
                            keywords=(query,),
                            providers={
                                "tavily": (
                                    SearchEntry(
                                        extra_body={"nested": {"items": [index]}}, instance="search"
                                    ),
                                )
                            },
                        ),
                        request_id=f"{index:08d}",
                    )
                )
                await entered[query].wait()
            for query in reversed(entered):
                release[query].set()
                await tasks[query]
        await search(SearchRequest(keywords=("plain",)), request_id="33333333")
        first = {"query": "first", "nested": {"base": True, "items": [1]}}
        second = {"query": "second", "nested": {"base": True, "items": [2]}}
        plain = {"query": "plain", "nested": {"base": True, "items": [0]}}
        assert calls == [first, second, second, first, plain]


async def test_plain_query_failure_keeps_valid_sibling(tmp_path: Path) -> None:
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return httpx.Response(200, json={"results": []})

    web = {
        "tavily": _web()["tavily"],
        "deepseek": {
            "instances": [
                {"name": "search", "interface": "web", "endpoint": "search", "enabled": True}
            ],
            "credentials": _members("deepseek", 1, api_key_env="KEY"),
        },
    }
    papers: dict[str, object] = {
        "arxiv": {
            "instances": [
                {"name": "query", "interface": "academic", "endpoint": "query", "enabled": True}
            ],
            "credentials": _members("arxiv", 1),
        }
    }
    async with _runtime(tmp_path, respond, providers={**web, **papers}) as runtime:
        term = '"' + "x" * 128  # Unclosed phrase and longer than DeepSeek's maximum.
        sibling, deepseek, arxiv = plan.prepare_plan(
            SearchRequest(keywords=(term,), question="valid sibling"),
            runtime.bindings.search_view,
        ).require_calls()
        assert isinstance(sibling, WebCall) and isinstance(deepseek, WebCall)
        assert isinstance(arxiv, AcademicCall)
        assert arxiv.binding.query == deepseek.binding.query == term
        assert sibling.binding.query == "valid sibling"
        _assert_idle(runtime, tmp_path)
        for failed in (deepseek, arxiv):
            with pytest.raises(ExecutionFailure):
                await failed.provider.search(
                    failed.binding.query, effective_options=failed.binding.options
                )
        hits = await sibling.provider.search(
            sibling.binding.query, effective_options=sibling.binding.options
        )
        assert hits == []
        assert calls == ["tavily-0.test"]


async def test_compiled_url_overflow_rejects_even_plain_entries(tmp_path: Path) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        pytest.fail("unexpected dispatch")

    papers: dict[str, object] = {
        "arxiv": {
            "instances": [
                {"name": "query", "interface": "academic", "endpoint": "query", "enabled": True}
            ],
            "credentials": _members("arxiv", 1),
        }
    }
    async with _runtime(tmp_path, respond, providers={**_web(), **papers}) as runtime:
        with pytest.raises(InputFailure) as caught:
            plan.prepare_plan(
                SearchRequest(keywords=("é" * 6_000,), question="valid sibling"),
                runtime.bindings.search_view,
            )
        assert caught.value.code is ErrorCode.BAD_REQUEST
        assert caught.value.__context__ is None
        _assert_idle(runtime, tmp_path)


@pytest.mark.parametrize("configured", [False, True], ids=["explicit", "implicit-default"])
async def test_fallback_size_rejects_the_whole_plan(tmp_path: Path, configured: bool) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        pytest.fail("unexpected dispatch")

    members = _members("brave", api_key_env="KEY")
    members[1]["api_url"] = "https://brave-1.test/extra?tenant=xy"
    prefix = "https://brave-1.test/extra/res/v1/web/search?tenant=xy&q=%C3%A9&foo="
    fields: dict[str, object] = {"foo": "x" * (65_537 - len(prefix))}
    brave: dict[str, object] = {
        "instances": [
            {"name": "web_search", "interface": "web", "endpoint": "web_search", "enabled": True}
        ],
        "credentials": members,
    }
    if configured:
        brave["instances"] = [
            {
                "name": "web_search",
                "interface": "web",
                "endpoint": "web_search",
                "enabled": True,
                "extra_body": fields,
            }
        ]
    request = SearchRequest(
        keywords=("é",),
        providers=None if configured else {"brave": (SearchEntry(extra_body=fields),)},
        include_others=True,
    )

    async with _runtime(tmp_path, respond, providers={**_web(), "brave": brave}) as runtime:
        with pytest.raises(InputFailure) as caught:
            plan.prepare_plan(request, runtime.bindings.search_view)
        assert caught.value.code is ErrorCode.BAD_REQUEST
        assert caught.value.__context__ is None
        _assert_idle(runtime, tmp_path)
