"""Offline public CLI workflows using registered REST providers and an isolated daemon."""

import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

from agent_search_gateway.config import load_toml, resolve_config
from agent_search_gateway.daemon.server import ForegroundDaemon
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime import Runtime
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.storage.url_store import URLStatus
from agent_search_gateway.url_normalization import normalize_url
from tests.acceptance.test_gateway_workflows import (
    _filtering_cli,
    _running_daemon,
    _successful_path,
)
from tests.acceptance.test_search_cost_arxiv_proxy_cli import (
    processing_instances,
    web_fetch_instances,
)

_NAMES = ("nimble", "context_dev", "valyu")
_URL = "https://article.test/story"
_BODY = "A verified article body about tidal energy."
_QUERY = "tidal energy"
_SEARCH = {
    "nimble": (
        "/v2/search",
        {
            "query": _QUERY,
            "full_content": False,
            "include_answer": False,
        },
    ),
    "context_dev": ("/v1/search", {"query": _QUERY}),
    "valyu": (
        "/v1/search",
        {"query": _QUERY, "search_type": "web"},
    ),
}
_FETCH = {
    "nimble": ("/v2/extract", {"url": _URL, "formats": ["markdown"]}),
    "context_dev": (
        "/v1/web/scrape",
        {"url": _URL, "formats": {"markdown": True}},
    ),
    "valyu": (
        "/v1/contents",
        {
            "urls": [_URL],
            "summary": False,
            "screenshot": False,
            "async": False,
        },
    ),
}


def _member(name: str) -> dict[str, str]:
    return {"api_key_env": "TEST_WEB", "api_url": f"https://{name.replace('_', '-')}.test"}


def _instances(name: str, *, fetch: bool = True) -> list[dict[str, object]]:
    endpoints = {
        "nimble": ("search", "extract"),
        "valyu": ("search", "contents"),
        "context_dev": ("search", "web_scrape"),
    }
    return web_fetch_instances(*endpoints[name], fetch=fetch)


@asynccontextmanager
async def _gateway(
    tmp_path: Path,
    web: dict[str, object],
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    fetch_order: tuple[str, ...] = (),
) -> AsyncIterator[tuple[RuntimePaths, Runtime, list[str]]]:
    paths = RuntimePaths.from_home(tmp_path)
    config: dict[str, object] = {
        "providers": {
            **web,
            "primary": {
                "type": "llm",
                "credentials": [
                    {"api_key_env": "TEST_LLM", "api_url": "https://primary.example.test"}
                ],
                "instances": processing_instances(),
            },
        },
        "retry": {"max_attempts": 1},
    }
    config["fetch"] = {"order": [{"provider": n} for n in fetch_order]}
    config["fetch_llm"] = {
        stage: {"providers": [{"provider": "primary", "instance": stage}]}
        for stage in ("judge", "safety", "content_clean", "focus_summary")
    }
    stages: list[str] = []

    def route(request: httpx.Request) -> httpx.Response:
        if request.url.host != "primary.example.test":
            return handler(request)
        payload = json.loads(request.content)
        stage = payload["model"]
        stages.append(stage)
        replies = {
            "judge": '{"ok":true}',
            "safety": '{"ok":true}',
            "content_clean": "Clean article",
            "focus_summary": "Focused article",
        }
        return httpx.Response(200, json={"choices": [{"message": {"content": replies[stage]}}]})

    resolved = resolve_config(
        config,
        builtin_definitions(),
        {"TEST_WEB": "fixture", "TEST_LLM": "fixture-llm"},
    )
    runtime = await Runtime.build(
        resolved,
        paths,
        http_client_factory=lambda **kwargs: httpx.AsyncClient(
            transport=httpx.MockTransport(route), **kwargs
        ),
    )
    try:
        daemon = ForegroundDaemon(paths, runtime_factory=lambda: runtime)
        async with _running_daemon(daemon):
            yield paths, runtime, stages
    finally:
        await runtime.aclose()


@pytest.mark.parametrize("available", [True, False])
async def test_doctor_checks_rest_credentials_without_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, available: bool
) -> None:
    from agent_search_gateway.doctor import checks as doctor
    from tests.doctor._support import environment_name, write_instance_config

    paths = RuntimePaths.from_home(tmp_path)
    write_instance_config(paths.config_file)
    data = load_toml(paths.config_file)
    providers = data["providers"]
    assert isinstance(providers, dict)
    data["providers"] = {
        **providers,
        **{
            n: {
                "instances": [
                    {"name": "web", "endpoint": "search", "interface": "web"},
                    {"name": "academic", "endpoint": "search", "interface": "academic"},
                    {"name": "fetch", "endpoint": "contents", "interface": "fetch"},
                ]
                if n == "valyu"
                else _instances(n),
                "credentials": [_member(n)],
            }
            for n in _NAMES
        },
    }
    monkeypatch.setattr(doctor, "load_toml", lambda path: data)

    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("doctor attempted runtime construction or network access")

    monkeypatch.setattr(Runtime, "build", forbidden)
    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden)
    env = {environment_name(): "example"}
    value = "synthetic-member-value"
    if available:
        env["TEST_WEB"] = value
    report = await doctor.run_doctor(paths, environ=env)
    assert report.exit_code == int(not available)
    assert "TEST_WEB" in repr(report)
    assert value not in repr(report)
    if available:
        messages = [check.message for check in report.checks]
        assert messages.count("providers.valyu.credentials[0]: configuration valid") == 1
        for index, (interface, endpoint) in enumerate(
            (("web", "search"), ("academic", "search"), ("fetch", "contents"))
        ):
            assert (
                f"providers.valyu.instances[{index}]: name={interface}, enabled=true, "
                f"interface={interface}, endpoint={endpoint}"
            ) in messages


def _search_result(name: str) -> dict[str, object]:
    items = [
        {"url": "https://ARTICLE.test/story", "title": "Tidal energy", "content": "search text"},
        {"url": _URL, "title": "Tidal energy", "content": "duplicate text"},
    ]
    if name == "context_dev":
        return {
            "results": [{**item, "description": "Tidal power"} for item in items],
            "next_cursor": None,
            "request_id": "00000000-0000-4000-8000-000000000001",
        }
    return {"results": items, **({"success": True} if name == "valyu" else {})}


def _markdown(name: str, url: str, body: str) -> dict[str, object]:
    if name == "nimble":
        return {"status": "success", "url": url, "data": {"markdown": body}}
    if name == "context_dev":
        return {"url": url, "markdown": {"success": True, "data": body}}
    return {"success": True, "results": [{"url": url, "status": "success", "content": body}]}


@pytest.mark.parametrize("name", _NAMES)
@pytest.mark.parametrize("fetch_first", [False, True], ids=["search-first", "fetch-first"])
async def test_selected_keyword_search_and_explicit_fetch(
    tmp_path: Path, name: str, fetch_first: bool
) -> None:
    web: dict[str, object] = {
        n: {
            "instances": _instances(n, fetch=n == name),
            "credentials": [_member(n)],
        }
        for n in _NAMES
    }
    base = _member(name)["api_url"]
    search_call = ("POST", base + _SEARCH[name][0])
    fetch_call = ("POST", base + _FETCH[name][0])
    calls: list[tuple[str, str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        call = (request.method, str(request.url))
        calls.append(call)
        if call == search_call:
            assert json.loads(request.content) == _SEARCH[name][1]
            return httpx.Response(200, json=_search_result(name))
        assert call == fetch_call
        assert json.loads(request.content) == _FETCH[name][1]
        return httpx.Response(200, json=_markdown(name, _URL, _BODY))

    async with _gateway(tmp_path, web, respond) as (paths, runtime, stages):
        url = normalize_url(_URL)
        assert runtime.store.get(url) is None
        if fetch_first:
            assert await _filtering_cli(paths, ["fetch", _URL]) == (0, _BODY + "\n", "")
            direct = runtime.store.get(url)
            assert direct is not None and direct.status is URLStatus.READY and direct.abstract == ""
            assert calls == [fetch_call] and stages == ["judge", "safety"]
        output = _successful_path(
            await _filtering_cli(
                paths,
                [
                    "search",
                    "--keywords",
                    _QUERY,
                    "--providers",
                    json.dumps({name: [{"instance": "web"}]}),
                ],
            )
        )
        abstract = "Tidal power" if name == "context_dev" else "Tidal energy"
        assert [json.loads(line) for line in output.read_text().splitlines()] == [
            {"type": "web", "url": _URL, "abstract": abstract}
        ]
        record = runtime.store.get(url)
        assert record is not None and record.abstract == abstract
        if fetch_first:
            assert record.status is URLStatus.READY and record.content == _BODY
            assert calls == [fetch_call, search_call] and stages == ["judge", "safety"]
        else:
            assert record.status is URLStatus.NEED_FETCH
            assert record.raw_content == record.content == ""
            assert calls == [search_call] and not stages
        assert await _filtering_cli(paths, ["fetch", _URL, "tides"]) == (
            0,
            "Focused article\n",
            "",
        )
        assert calls == ([fetch_call, search_call] if fetch_first else [search_call, fetch_call])
        assert stages == ["judge", "safety", "focus_summary"]
        record = runtime.store.get(normalize_url(_URL))
        assert record is not None and record.status is URLStatus.READY
        assert record.raw_content == record.content == _BODY


@pytest.mark.parametrize(
    "name, invalid", [("nimble", "failed"), ("context_dev", "mismatch"), ("valyu", "blank")]
)
async def test_invalid_extraction_preserves_admitted_metadata(
    tmp_path: Path, name: str, invalid: str
) -> None:
    web: dict[str, object] = {name: {"instances": _instances(name), "credentials": [_member(name)]}}

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == _SEARCH[name][0]:
            return httpx.Response(200, json=_search_result(name))
        assert request.url.path == _FETCH[name][0]
        if invalid == "failed":
            return httpx.Response(200, json={"status": "failed", "data": {"markdown": "private"}})
        if invalid == "mismatch":
            return httpx.Response(200, json=_markdown(name, "https://other.test", "private"))
        return httpx.Response(200, json=_markdown(name, _URL, "  "))

    async with _gateway(tmp_path, web, respond) as (paths, runtime, stages):
        _successful_path(await _filtering_cli(paths, ["search", "--keywords", _QUERY]))
        code, _, error = await _filtering_cli(paths, ["fetch", _URL])
        assert code != 0 and error == "All URL fetch provider pipelines failed\n"
        record = runtime.store.get(normalize_url(_URL))
        assert record is not None and record.status is URLStatus.NEED_FETCH
        assert record.raw_content == record.content == ""
        assert not stages


@pytest.mark.parametrize("family", ["web", "academic"])
@pytest.mark.parametrize("outcome", ["partial", "failure", "empty"])
async def test_default_fanout_preserves_success_and_failure_contract(
    tmp_path: Path, family: str, outcome: str
) -> None:
    web: dict[str, object] = {
        name: {
            "instances": [{"name": "web", "interface": "web", "endpoint": "search"}],
            "credentials": [_member(name)],
        }
        for name in ("valyu", "nimble")
    }
    academic: dict[str, object] = {
        name: {
            "instances": [
                {
                    "name": "academic",
                    "interface": "academic",
                    "endpoint": "search" if name == "valyu" else "search_works",
                }
            ],
            "credentials": [_member(name)],
        }
        for name in ("valyu", "core")
    }
    paper = family == "academic"
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host != "valyu.test" or outcome == "failure":
            return httpx.Response(401)
        assert json.loads(request.content)["search_type"] == ("proprietary" if paper else "web")
        item = {"id": "opaque-17", "url": _URL, "title": "Tidal energy", "source_type": "paper"}
        return httpx.Response(
            200, json={"success": True, "results": [item] if outcome == "partial" else []}
        )

    async with _gateway(tmp_path, academic if paper else web, respond) as (paths, _, stages):
        result = await _filtering_cli(paths, ["search", "--keywords", _QUERY])
        assert sorted(calls) == sorted(["valyu.test", "core.test" if paper else "nimble.test"])
        assert not stages
        if outcome == "failure":
            code, stdout, stderr = result
            assert code == 1 and stdout == ""
            assert stderr == "All search providers failed\n"
            assert not list(paths.results_dir.glob("*.jsonl"))
        else:
            lines = _successful_path(result).read_text().splitlines()
            if outcome == "empty":
                assert lines == []
            else:
                [record] = [json.loads(line) for line in lines]
                assert record["url"] == _URL
                if paper:
                    assert record["type"] == "paper"
                    assert record["sources"] == ["valyu"]
                else:
                    assert record == {"type": "web", "url": _URL, "abstract": "Tidal energy"}


async def test_selected_paper_search_uses_only_academic_valyu(tmp_path: Path) -> None:
    providers: dict[str, object] = {
        "valyu": {
            "instances": [
                {"name": "web", "interface": "web", "endpoint": "search"},
                {"name": "academic", "interface": "academic", "endpoint": "search"},
            ],
            "credentials": [_member("valyu")],
        },
        "core": {
            "instances": [
                {"name": "academic", "interface": "academic", "endpoint": "search_works"}
            ],
            "credentials": [_member("core")],
        },
    }
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "success": True,
                "results": [
                    {
                        "id": "opaque-17",
                        "source_type": "paper",
                        "title": "Tidal energy",
                        "url": _URL,
                        "doi": "10.1000/tidal",
                    }
                ],
            },
        )

    async with _gateway(tmp_path, providers, respond) as (paths, runtime, stages):
        assert runtime.bindings.resolver is None
        path = _successful_path(
            await _filtering_cli(
                paths,
                [
                    "search",
                    "--keywords",
                    _QUERY,
                    "--providers",
                    '{"valyu":[{"instance":"academic"}]}',
                ],
            )
        )
        [record] = [json.loads(line) for line in path.read_text().splitlines()]
        assert record["sources"] == ["valyu"] and record["identifiers"]["doi"] == "10.1000/tidal"
        assert record["type"] == "paper"
        assert "opaque-17" not in path.read_text()
        [request] = requests
        assert str(request.url) == "https://valyu.test/v1/search"
        assert json.loads(request.content) == {
            "query": _QUERY,
            "search_type": "proprietary",
            "included_sources": ["academic"],
        }
        assert not stages


async def test_invalid_first_extraction_falls_back_and_cleans_raw_body(tmp_path: Path) -> None:
    web: dict[str, object] = {
        "valyu": {
            "instances": _instances("valyu"),
            "credentials": [_member("valyu")],
        },
        "tavily": {
            "instances": [{"name": "fetch", "interface": "fetch", "endpoint": "extract"}],
            "credentials": [_member("tavily")],
        },
    }
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls.append(path)
        if path == "/v1/search":
            return httpx.Response(200, json=_search_result("valyu"))
        if path == "/v1/contents":
            return httpx.Response(200, json=_markdown("valyu", _URL, " "))
        assert request.url.host == "tavily.test" and path == "/extract"
        return httpx.Response(200, json={"results": [{"url": _URL, "raw_content": _BODY}]})

    async with _gateway(tmp_path, web, respond, fetch_order=("valyu", "tavily")) as (
        paths,
        runtime,
        stages,
    ):
        _successful_path(
            await _filtering_cli(
                paths,
                ["search", "--keywords", _QUERY, "--providers", '{"valyu":[{"instance":"web"}]}'],
            )
        )
        assert await _filtering_cli(paths, ["fetch", _URL]) == (0, "Clean article\n", "")
        record = runtime.store.get(normalize_url(_URL))
        assert record is not None and record.status is URLStatus.READY
        assert (record.raw_content, record.content) == (_BODY, "Clean article")
        assert calls == ["/v1/search", "/v1/contents", "/extract"]
        assert stages == ["judge", "content_clean", "safety"]
