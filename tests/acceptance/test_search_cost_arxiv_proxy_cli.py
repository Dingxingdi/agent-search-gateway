"""Offline CLI workflows using the production runtime and simulated upstream HTTP."""

import asyncio
import json
from base64 import b64encode
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import httpx
import pytest

from agent_search_gateway.config import resolve_config
from agent_search_gateway.contracts.requests import SearchEntry, SearchRequest
from agent_search_gateway.daemon.protocol import encode_request
from agent_search_gateway.daemon.server import ForegroundDaemon
from agent_search_gateway.fetch import workflow as fetch
from agent_search_gateway.llm.stages import cheap_check
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime import Runtime
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.storage.result_writer import ResultWriter
from agent_search_gateway.storage.url_store import URLStatus
from agent_search_gateway.url_normalization import normalize_url
from tests.acceptance.test_gateway_workflows import (
    _filtering_cli,
    _running_daemon,
    _successful_path,
)
from tests.support.instance_config import unused_web

_TARGET = "https://article.test/page"
_SEARCH = "https://firecrawl.test/v2/search"
_SCRAPE = "https://firecrawl.test/v2/scrape"
_EXTRACT = "https://tavily.test/extract"
_CHAT = "https://llm.test/v1/chat/completions"
_ARXIV = "https://arxiv.test/query"
_CROSSREF = "https://crossref.test/works"
_ATOM = Path(__file__).parents[1] / "fixtures/providers/academic/arxiv/search.xml"


@pytest.fixture
def paths(tmp_path: Path) -> RuntimePaths:
    return RuntimePaths(tmp_path / "config.toml", tmp_path / "daemon.sock", tmp_path / "results")


def web_fetch_instances(
    web_endpoint: str, fetch_endpoint: str, *, web: bool = True, fetch: bool = True
) -> list[dict[str, object]]:
    return [
        {"name": "web", "interface": "web", "endpoint": web_endpoint, "enabled": web},
        {"name": "fetch", "interface": "fetch", "endpoint": fetch_endpoint, "enabled": fetch},
    ]


_DEFAULT_INSTANCES: dict[str, list[dict[str, object]]] = {
    "parallel": web_fetch_instances("search", "extract"),
    "tavily": web_fetch_instances("search", "extract"),
    "firecrawl": web_fetch_instances("search", "scrape"),
    "exa": web_fetch_instances("search", "contents"),
    "linkup": web_fetch_instances("search", "fetch"),
    "brightdata": web_fetch_instances("request", "request"),
    "zenrows": web_fetch_instances("scrape", "scrape"),
    "decodo": web_fetch_instances("search", "scrape"),
    "apify": web_fetch_instances("web_search", "web_fetch"),
    "deepseek": web_fetch_instances("search", "fetch"),
    "jina": [{"name": "fetch", "interface": "fetch", "endpoint": "reader"}],
    "brave": [{"name": "web", "interface": "web", "endpoint": "web_search"}],
    "langsearch": [{"name": "web", "interface": "web", "endpoint": "web_search"}],
    "nimble": web_fetch_instances("search", "extract"),
    "context_dev": web_fetch_instances("web_search", "web_scrape"),
    "valyu": web_fetch_instances("search", "contents"),
    "tinyfish": web_fetch_instances("search", "fetch"),
    "youcom": web_fetch_instances("search", "contents"),
    "scraperapi": web_fetch_instances("google_search", "scrape"),
    "scrape_do": web_fetch_instances("google_search", "scrape"),
    "scrapingant": [{"name": "fetch", "interface": "fetch", "endpoint": "markdown"}],
    "baiduqianfan": [{"name": "web", "interface": "web", "endpoint": "web_search"}],
}

STAGES = ("judge", "content_clean", "safety", "focus_summary")


def processing_instances() -> list[dict[str, object]]:
    return [
        {
            "protocol": "openai",
            "endpoint": "chat_completions",
            "name": stage,
            "interface": "processing",
            "model": stage,
            "enabled": True,
        }
        for stage in STAGES
    ]


@asynccontextmanager
async def _gateway(
    paths: RuntimePaths,
    transport: httpx.MockTransport,
    *,
    web: tuple[str, ...] = (),
    web_options: Mapping[str, Mapping[str, object]] | None = None,
    academic: dict[str, object] | None = None,
    overrides: Mapping[str, object] | None = None,
    fetch_order: list[str] | None = None,
    environ: dict[str, str] | None = None,
    include_chat_web: bool = False,
) -> AsyncIterator[Runtime]:
    additional = (overrides or {}).get(
        "providers",
        {
            "chat": {
                "type": "llm",
                "credentials": [{"api_url": "https://llm.test", "api_key_env": "POSTPROCESSOR"}],
            }
        },
    )
    assert isinstance(additional, dict)
    if "fetch_llm" not in (overrides or {}):
        chat = dict(additional["chat"])
        chat["instances"] = [*chat.get("instances", []), *processing_instances()]
        if include_chat_web:
            chat["instances"].append(unused_web())
        additional = {**additional, "chat": chat}
    raw: dict[str, object] = {
        "providers": {
            **{
                name: {
                    "instances": _DEFAULT_INSTANCES[name],
                    "credentials": [{"api_url": f"https://{name}.test", "api_key_env": "TEST_KEY"}],
                    **(web_options or {}).get(name, {}),
                }
                for name in web
            },
            **(academic or {}),
            **additional,
        },
        "fetch_llm": {
            stage: {"providers": [{"provider": "chat", "instance": stage}]}
            for stage in ("judge", "content_clean", "safety", "focus_summary")
        },
        "retry": {"max_attempts": 1},
    }
    if fetch_order is not None:
        raw["fetch"] = {"order": [{"provider": name} for name in fetch_order]}
    raw.update({name: value for name, value in (overrides or {}).items() if name != "providers"})
    config = resolve_config(
        raw,
        builtin_definitions(),
        {"TEST_KEY": "x", "POSTPROCESSOR": "offline-llm", **(environ or {})},
    )

    class ObservedClient(httpx.AsyncClient):
        close_calls = 0

        async def aclose(self) -> None:
            self.close_calls += 1
            await super().aclose()

    clients: list[ObservedClient] = []

    def client_factory(**kwargs: Any) -> httpx.AsyncClient:
        client = ObservedClient(transport=transport, **kwargs)
        clients.append(client)
        return client

    runtime = await Runtime.build(config, paths, http_client_factory=client_factory)
    async with _running_daemon(ForegroundDaemon(paths, runtime_factory=lambda: runtime)):
        yield runtime
    assert clients and all(client.is_closed and client.close_calls == 1 for client in clients)
    assert not paths.socket_file.exists()


def _completion(request: httpx.Request, reply: str | None = None) -> httpx.Response:
    model = json.loads(request.content)["model"]
    if reply is None:
        reply = {
            "judge": '{"ok":true}',
            "content_clean": "Clean article",
            "safety": '{"ok":true}',
            "focus_summary": "Focused summary",
        }[model]
    return httpx.Response(
        200,
        json={
            "id": "offline",
            "object": "chat.completion",
            "created": 1,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": reply},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        },
    )


def _transport(
    calls: list[httpx.Request], responses: dict[str, httpx.Response]
) -> httpx.MockTransport:
    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        endpoint = str(request.url.copy_with(query=None))
        return _completion(request) if endpoint == _CHAT else responses[endpoint]

    return httpx.MockTransport(respond)


def _metadata(**extra: str) -> httpx.Response:
    row = {"url": _TARGET, "title": "Article", "description": "Abstract", **extra}
    return httpx.Response(200, json={"success": True, "data": {"web": [row]}})


async def _keyword(paths: RuntimePaths, provider: str) -> None:
    path = _successful_path(
        await _filtering_cli(
            paths,
            [
                "search",
                "--keywords",
                "article",
                "--providers",
                json.dumps({provider: [{"instance": "web"}]}),
            ],
        )
    )
    assert json.loads(path.read_text()) == {"type": "web", "url": _TARGET, "abstract": "Abstract"}


def _assert_no_cached_body(runtime: Runtime) -> None:
    row = runtime.store.get(normalize_url(_TARGET))
    assert row is not None and row.status is URLStatus.NEED_FETCH
    assert (row.raw_content, row.content) == ("", "")


def _chat_models(calls: list[httpx.Request]) -> list[str]:
    return [json.loads(r.content)["model"] for r in calls if str(r.url) == _CHAT]


async def test_parallel_cli_options_are_scoped_to_one_operation(paths: RuntimePaths) -> None:
    search = "https://parallel.test/v1/search"
    extract = "https://parallel.test/v1/extract"
    fresh = "https://article.test/fresh"
    calls: list[httpx.Request] = []
    upstream = _transport(
        calls,
        {
            search: httpx.Response(
                200, json={"results": [{"url": _TARGET, "excerpts": ["Abstract"]}]}
            ),
            extract: httpx.Response(
                200, json={"results": [{"url": fresh, "full_content": "Article"}], "errors": []}
            ),
        },
    )
    defaults = {
        "instances": [
            {
                "name": "web",
                "interface": "web",
                "endpoint": "search",
                "enabled": True,
                "extra_body": {
                    "mode": "turbo",
                    "advanced_settings": {
                        "fetch_policy": {
                            "max_age_seconds": 3600,
                            "timeout_seconds": 15,
                            "disable_cache_fallback": True,
                        }
                    },
                },
            },
            {
                "name": "fetch",
                "interface": "fetch",
                "endpoint": "extract",
                "enabled": True,
                "extra_body": {"advanced_settings": {"fetch_policy": {"max_age_seconds": 7200}}},
            },
        ],
    }
    query = ["search", "--keywords", "retrieval"]
    async with _gateway(paths, upstream, web=("parallel",), web_options={"parallel": defaults}):
        for raw, message in (
            ('{"Parallel":[{"instance":"web"}]}', "Search selector has no enabled match"),
            (
                '{"parallel":[{"extra_body":{"search_queries":["private-marker"]}}]}',
                "Invalid provider options",
            ),
        ):
            assert await _filtering_cli(paths, [*query, "--providers", raw]) == (
                1,
                "",
                message + " Use 'asg status' to check instance names.\n",
            )
        assert calls == []

        raw = (
            '{"parallel":[{"extra_body":{"objective":"Find benchmark reports",'
            '"advanced_settings":{"fetch_policy":{"timeout_seconds":8,'
            '"disable_cache_fallback":false}}}}]}'
        )
        path = _successful_path(await _filtering_cli(paths, [*query, "--providers", raw]))
        assert json.loads(path.read_text()) == {
            "type": "web",
            "url": _TARGET,
            "abstract": "Abstract",
        }
        assert "objective" not in path.name and "benchmark" not in path.name
        assert [(r.method, str(r.url)) for r in calls] == [("POST", search)]
        assert json.loads(calls[0].content) == {
            "search_queries": ["retrieval"],
            "mode": "turbo",
            "objective": "Find benchmark reports",
            "advanced_settings": {
                "fetch_policy": {
                    "max_age_seconds": 3600,
                    "timeout_seconds": 8,
                    "disable_cache_fallback": False,
                }
            },
        }

        selected = [*query, "--providers", '{"parallel":[{"instance":"web"}]}']
        _successful_path(await _filtering_cli(paths, selected))
        assert len(calls) == 2
        assert json.loads(calls[1].content) == {
            "search_queries": ["retrieval"],
            "mode": "turbo",
            "advanced_settings": {
                "fetch_policy": {
                    "max_age_seconds": 3600,
                    "timeout_seconds": 15,
                    "disable_cache_fallback": True,
                }
            },
        }

        fetch_options = (
            '{"parallel":{"extra_body":{"advanced_settings":'
            '{"fetch_policy":{"timeout_seconds":6}}}}}'
        )
        argv = ["fetch", fresh, "--options", fetch_options]
        assert await _filtering_cli(paths, argv) == (0, "Article\n", "")
        assert json.loads(calls[2].content) == {
            "urls": [fresh],
            "advanced_settings": {
                "full_content": True,
                "fetch_policy": {"max_age_seconds": 7200, "timeout_seconds": 6},
            },
        }
        assert _chat_models(calls) == ["judge", "safety"]
        assert [(r.method, str(r.url)) for r in calls if str(r.url) != _CHAT] == [
            ("POST", search),
            ("POST", search),
            ("POST", extract),
        ]
        assert all(r.headers["x-api-key"] == "x" for r in calls[:3])

    calls.clear()
    async with _gateway(paths, upstream, web=("parallel",)):
        _successful_path(await _filtering_cli(paths, query))
        assert [(r.method, str(r.url)) for r in calls] == [("POST", search)]
        assert json.loads(calls[0].content) == {"search_queries": ["retrieval"]}


@pytest.mark.parametrize("unexpected_body", [False, True])
async def test_firecrawl_metadata_search_then_explicit_fetch(
    paths: RuntimePaths, monkeypatch: pytest.MonkeyPatch, unexpected_body: bool
) -> None:
    extra = (
        {"markdown": "Unrequested markdown", "rawHtml": "<p>Unrequested</p>"}
        if unexpected_body
        else {}
    )
    # A ready markdown body can be reused directly. Raw HTML needs the cleaning stage.
    page = {"rawHtml": "<p>Article</p>"} if unexpected_body else {"markdown": "Article"}
    content = "Clean article" if unexpected_body else "Article"
    stages = ["judge", "content_clean", "safety"] if unexpected_body else ["judge", "safety"]
    calls: list[httpx.Request] = []
    upstream = _transport(
        calls,
        {
            _SEARCH: _metadata(**extra),
            _SCRAPE: httpx.Response(200, json={"success": True, "data": page}),
        },
    )
    cheap = Mock(wraps=cheap_check)
    monkeypatch.setattr(fetch, "cheap_check", cheap)
    async with _gateway(paths, upstream, web=("firecrawl",)) as runtime:
        await _keyword(paths, "firecrawl")
        _assert_no_cached_body(runtime)
        cheap.assert_not_called()
        assert [(r.method, str(r.url)) for r in calls] == [("POST", _SEARCH)]
        assert json.loads(calls[0].content) == {
            "query": "article",
            "sources": ["web"],
        }
        fetch_args = ["fetch", _TARGET]
        assert await _filtering_cli(paths, fetch_args) == (0, f"{content}\n", "")
        assert json.loads(calls[1].content) == {"url": _TARGET}
        assert _chat_models(calls) == stages
        row = runtime.store.get(normalize_url(_TARGET))
        assert row is not None and row.content == content
        assert row.raw_content == ("<p>Article</p>" if unexpected_body else "Article")
        assert await _filtering_cli(paths, fetch_args) == (0, f"{content}\n", "")
    assert [(r.method, str(r.url)) for r in calls if str(r.url) != _CHAT] == [
        ("POST", _SEARCH),
        ("POST", _SCRAPE),
    ]


@pytest.mark.parametrize(
    "body",
    [
        "%PDF-1.7\n\nThis example explains how to read a PDF version header.",
        "%PDF-1.7\n1 0 obj\nPDF-1.7 uses this declaration.",
        "%PDF-1.7\n1 0 obj\n<<\nThis delimiter opens a dictionary.",
    ],
)
async def test_firecrawl_quoted_pdf_header_keeps_article_without_fallback(
    paths: RuntimePaths, body: str
) -> None:
    page = {"markdown": body, "metadata": {"contentType": "text/html"}}
    calls: list[httpx.Request] = []
    upstream = _transport(
        calls, {_SCRAPE: httpx.Response(200, json={"success": True, "data": page})}
    )
    async with _gateway(paths, upstream, web=("firecrawl", "tavily")) as runtime:
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, f"{body}\n", "")
        row = runtime.store.get(normalize_url(_TARGET))
        assert row is not None and (row.raw_content, row.content) == (body, body)
    assert [str(r.url) for r in calls if str(r.url) != _CHAT] == [_SCRAPE]
    assert _chat_models(calls) == ["judge", "safety"]


def _firecrawl_defaults(extra_body: dict[str, object]) -> dict[str, object]:
    instances = web_fetch_instances("search", "scrape")
    instances[1]["extra_body"] = extra_body
    return {"instances": instances}


@pytest.mark.parametrize(
    ("body_field", "firecrawl_options", "prefix"),
    [
        ("rawBase64", {}, ""),
        ("markdown", {}, ""),
        ("markdown", {}, " " * 128),
        ("rawHtml", _firecrawl_defaults({"parsers": ["pdf"]}), ""),
        (
            "rawHtml",
            _firecrawl_defaults({"parsers": ["pdf"]}),
            "data:application/pdf;base64,",
        ),
        (
            "rawHtml",
            _firecrawl_defaults({"formats": ["rawHtml"], "parsers": ["image"]}),
            "",
        ),
    ],
    ids=[
        "raw-base64-only",
        "default-markdown",
        "padded-markdown",
        "raw-html-with-pdf",
        "raw-html-data-uri",
        "raw-html-with-image-parser",
    ],
)
@pytest.mark.parametrize(
    "marker",
    [
        "JVBERi0xLjQKJSVFT0YK",
        b64encode(
            b"%PDF-1.7\n" + b"%comment\n" * 128 + b"1\n0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF"
        ).decode("ascii"),
    ],
    ids=["minimal", "long-comments-split-object"],
)
async def test_firecrawl_base64_only_fetch_uses_existing_fallback(
    paths: RuntimePaths,
    body_field: str,
    firecrawl_options: dict[str, object],
    prefix: str,
    marker: str,
) -> None:
    calls: list[httpx.Request] = []
    page: dict[str, object] = {body_field: prefix + marker}
    if body_field != "rawBase64":
        page["metadata"] = {"contentType": "Application/PDF; version=1.4"}
    upstream = _transport(
        calls,
        {
            _SEARCH: _metadata(),
            _SCRAPE: httpx.Response(200, json={"success": True, "data": page}),
            _EXTRACT: httpx.Response(
                200, json={"results": [{"url": _TARGET, "raw_content": "Tavily body"}]}
            ),
        },
    )
    async with _gateway(
        paths, upstream, web=("firecrawl", "tavily"), web_options={"firecrawl": firecrawl_options}
    ) as runtime:
        await _keyword(paths, "firecrawl")
        _assert_no_cached_body(runtime)
        assert [str(r.url) for r in calls] == [_SEARCH]
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, "Clean article\n", "")
        row = runtime.store.get(normalize_url(_TARGET))
        assert row is not None and (row.raw_content, row.content) == (
            "Tavily body",
            "Clean article",
        )
    assert [(r.method, str(r.url)) for r in calls if str(r.url) != _CHAT] == [
        ("POST", _SEARCH),
        ("POST", _SCRAPE),
        ("POST", _EXTRACT),
    ]
    assert _chat_models(calls) == ["judge", "content_clean", "safety"]
    assert all(marker.encode() not in r.content for r in calls if str(r.url) == _CHAT)


async def test_tavily_search_body_defers_cheap_check_and_judge_until_fetch(
    paths: RuntimePaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "https://tavily.test/search"
    calls: list[httpx.Request] = []
    hit = {"url": _TARGET, "raw_content": "Tavily body", "content": "Abstract"}
    upstream = _transport(calls, {url: httpx.Response(200, json={"results": [hit]})})
    cheap = Mock(wraps=cheap_check)
    monkeypatch.setattr(fetch, "cheap_check", cheap)
    async with _gateway(paths, upstream, web=("tavily",)) as runtime:
        await _keyword(paths, "tavily")
        row = runtime.store.get(normalize_url(_TARGET))
        assert row is not None and row.raw_content == "Tavily body"
        assert row.status is URLStatus.NEED_JUDGE
        cheap.assert_not_called()
        assert [str(r.url) for r in calls] == [url]
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, "Clean article\n", "")
    cheap.assert_called_once_with("Tavily body")
    assert _chat_models(calls) == ["judge", "content_clean", "safety"]


def _academic(options: dict[str, object]) -> dict[str, object]:
    return {
        "arxiv": {
            "instances": [{"name": "academic", "interface": "academic", "endpoint": "query"}],
            "credentials": [{"api_url": _ARXIV}],
            **options,
        },
        "crossref": {
            "instances": [{"name": "academic", "interface": "academic", "endpoint": "works"}],
            "credentials": [{"api_url": "https://crossref.test"}],
        },
    }


@pytest.mark.parametrize(
    ("query", "compiled", "custom"),
    [
        (
            "graph transformers",
            "(ti:graph OR abs:graph) AND (ti:transformers OR abs:transformers)",
            False,
        ),
        (
            '"graph neural networks"',
            '(ti:"graph neural networks" OR abs:"graph neural networks")',
            False,
        ),
        (
            '"graph neural networks" molecular',
            '(abs:"graph neural networks") AND (abs:molecular)',
            True,
        ),
    ],
)
async def test_arxiv_cli_uses_compiled_query_and_writes_paper_rows(
    paths: RuntimePaths, query: str, compiled: str, custom: bool
) -> None:
    calls: list[httpx.Request] = []
    upstream = _transport(calls, {_ARXIV: httpx.Response(200, text=_ATOM.read_text())})
    options: dict[str, object] = (
        {
            "query_fields": ["abs"],
            "instances": [
                {
                    "name": "academic",
                    "interface": "academic",
                    "endpoint": "query",
                    "enabled": True,
                    "extra_body": {
                        "max_results": 25,
                        "sortBy": "submittedDate",
                        "sortOrder": "ascending",
                    },
                }
            ],
        }
        if custom
        else {}
    )
    async with _gateway(paths, upstream, academic=_academic(options)):
        output = _successful_path(
            await _filtering_cli(
                paths,
                [
                    "search",
                    "--keywords",
                    query,
                    "--providers",
                    '{"arxiv":[{"instance":"academic"}]}',
                ],
            )
        )
    [request] = calls
    assert request.method == "GET" and str(request.url.copy_with(query=None)) == _ARXIV
    expected = {"search_query": compiled}
    if custom:
        expected.update(max_results="25", sortBy="submittedDate", sortOrder="ascending")
    assert dict(request.url.params) == expected
    [row] = [json.loads(line) for line in output.read_text().splitlines()]
    assert row == {
        "type": "paper",
        "title": "Example arXiv Paper",
        "authors": ["Alice Example", "Bob Example"],
        "abstract": "Example abstract.",
        "identifiers": {
            "doi": "10.1000/arxiv.example",
            "arxiv_id": "2401.12345",
            "semantic_scholar_id": "",
            "openalex_id": "",
            "dblp_key": "",
            "core_id": "",
        },
        "published_date": "2024-01-02",
        "updated_date": "2024-02-03",
        "url": "https://arxiv.org/abs/2401.12345v2",
        "pdf_url": "https://arxiv.org/pdf/2401.12345v2.pdf",
        "venue": "",
        "topics": ["cs.AI", "cs.LG"],
        "citation_counts": {},
        "is_open_access": None,
        "oa_status": "",
        "license": "",
        "sources": ["arxiv"],
    }


async def test_unrepresentable_arxiv_query_preserves_other_provider_results(
    paths: RuntimePaths,
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls: list[httpx.Request] = []
    item = {"DOI": "10.1000/crossref", "title": ["Crossref paper"]}
    upstream = _transport(
        calls, {_CROSSREF: httpx.Response(200, json={"message": {"items": [item]}})}
    )
    query = 'a"b'
    caplog.set_level("DEBUG", logger="agent_search_gateway.search.execution")
    async with _gateway(paths, upstream, academic=_academic({})):
        output = _successful_path(await _filtering_cli(paths, ["search", "--keywords", query]))
    [failure] = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "provider_failed"
    ]
    assert (failure["provider"], failure["error_type"]) == ("arxiv", "ProtocolFailure")
    [request] = calls
    assert request.method == "GET" and str(request.url.copy_with(query=None)) == _CROSSREF
    assert request.url.params["query"] == query
    [row] = [json.loads(line) for line in output.read_text().splitlines()]
    assert row["type"] == "paper"
    assert (row["sources"], row["title"], row["identifiers"]["doi"]) == (
        ["crossref"],
        "Crossref paper",
        "10.1000/crossref",
    )


async def test_client_disconnect_does_not_cancel_running_workflow(
    paths: RuntimePaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered, release, written = asyncio.Event(), asyncio.Event(), asyncio.Event()
    outputs: list[Path] = []
    original = ResultWriter._write_serialized

    def observe_write(writer: ResultWriter, filename: str, serialized: Iterable[str]) -> Path:
        path = original(writer, filename, serialized)
        outputs.append(path)
        written.set()
        return path

    monkeypatch.setattr(ResultWriter, "_write_serialized", observe_write)

    async def respond(request: httpx.Request) -> httpx.Response:
        assert (request.method, str(request.url)) == ("POST", _SEARCH)
        entered.set()
        await release.wait()
        return _metadata()

    async with _gateway(paths, httpx.MockTransport(respond), web=("firecrawl",)):
        _, writer = await asyncio.open_unix_connection(paths.socket_file)
        try:
            writer.write(
                encode_request(
                    SearchRequest(
                        keywords=("article",),
                        providers={"firecrawl": (SearchEntry(instance="web"),)},
                    )
                )
            )
            await writer.drain()
            await asyncio.wait_for(entered.wait(), timeout=2)
            assert not written.is_set()
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            finally:
                release.set()
        await asyncio.wait_for(written.wait(), timeout=2)
        [path] = outputs
        assert path.parent == paths.results_dir and path.name.startswith("search-")
        assert json.loads(path.read_text()) == {
            "type": "web",
            "url": _TARGET,
            "abstract": "Abstract",
        }
