"""Offline ZenRows and Decodo workflows through the production Runtime, daemon and CLI."""

import asyncio
import json
import logging
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlencode

import httpx
import pytest

from agent_search_gateway.concurrency import join_cleanup
from agent_search_gateway.contracts.requests import SearchEntry, SearchRequest, URLFetchRequest
from agent_search_gateway.contracts.results import ErrorResponse
from agent_search_gateway.daemon.protocol import send_request
from agent_search_gateway.errors import UNAVAILABLE_MESSAGE, ErrorCode
from agent_search_gateway.providers.native.pooled import PooledWebProvider
from agent_search_gateway.runtime import Runtime
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.storage.url_store import URLStatus
from agent_search_gateway.url_normalization import normalize_url
from tests.acceptance.test_gateway_workflows import _filtering_cli, _successful_path
from tests.acceptance.test_search_cost_arxiv_proxy_cli import (
    _CHAT,
    _chat_models,
    _completion,
    _gateway,
    web_fetch_instances,
)
from tests.docs.test_installation_contract import mcp_request_examples

_PROVIDERS = ("zenrows", "decodo")


def _options(name: str, *, web: bool = True, fetch: bool = True) -> dict[str, object]:
    endpoints = ("fetch", "fetch") if name == "zenrows" else ("search", "scrape")
    return {"instances": web_fetch_instances(*endpoints, web=web, fetch=fetch)}


_TARGET = "https://article.test/page"
_BODY = "# Article\n\nReadable native Markdown."
_QUERY = "异步 C++ & x=50%?"


@pytest.fixture
def paths(tmp_path: Path) -> RuntimePaths:
    return RuntimePaths(tmp_path / "config.toml", tmp_path / "daemon.sock", tmp_path / "results")


def _result(
    provider: str,
    url: str = _TARGET,
    *,
    title: str = "Article",
    snippet: str = "Article abstract",
    **extra: object,
) -> dict[str, object]:
    if provider == "zenrows":
        return {"url": url, "title": title, "snippet": snippet, **extra}
    assert provider == "decodo"
    return {"link": url, "title": title, "description": snippet, **extra}


def _search_response(provider: str, rows: list[object]) -> httpx.Response:
    if provider == "zenrows":
        return httpx.Response(
            200, json={"html": "<p>Unrequested body</p>", "parsed": {"organic_results": rows}}
        )
    assert provider == "decodo"
    return httpx.Response(200, json={"status": "done", "search_results": rows})


def _assert_web_request(
    request: httpx.Request,
    provider: str,
    *,
    api_url: str | None = None,
    api_key: str = "x",
    target: str = _TARGET,
) -> str:
    origin = api_url or f"https://{provider}.test"
    endpoint = str(request.url.copy_with(query=None))
    if provider == "zenrows":
        assert request.method == "GET"
        assert endpoint == f"{origin}/v1/"
        assert request.content == b""
        assert "authorization" not in request.headers
        params = request.url.params
        if "extract" in params:
            nested = httpx.URL(params["url"])
            assert str(nested.copy_with(query=None)) == "https://www.google.com/search"
            assert nested.params.multi_items() == [("q", _QUERY)]
            expected = {
                "apikey": api_key,
                "url": f"https://www.google.com/search?{urlencode({'q': _QUERY})}",
                "extract": "auto",
            }
            stage = "search"
        else:
            expected = {
                "apikey": api_key,
                "url": target,
                "response_type": "markdown",
            }
            stage = "fetch"
        assert params.multi_items() == list(expected.items())
        assert request.url.query == urlencode(expected).encode("ascii")
        return stage

    assert provider == "decodo"
    assert request.method == "POST"
    assert request.headers["authorization"] == f"Bearer {api_key}"
    assert request.headers["content-type"] == "application/json"
    assert not request.url.query
    if endpoint == f"{origin}/v1/search":
        assert json.loads(request.content) == {"query": _QUERY}
        return "search"
    assert endpoint == f"{origin}/v1/scrape"
    assert json.loads(request.content) == {"url": target, "markdown": True}
    return "fetch"


def _member_options(provider: str) -> dict[str, dict[str, object]]:
    return {
        provider: {
            "credential_strategy": "fill_first",
            "credentials": [
                {
                    "api_url": f"https://{provider}.test",
                    "api_key_env": "TEST_KEY",
                    "max_concurrency": 1,
                },
                {
                    "api_url": f"https://{provider}-backup.test",
                    "api_key_env": "BACKUP_KEY",
                    "max_concurrency": 1,
                },
            ],
        }
    }


def _member_transport(
    calls: list[httpx.Request],
    provider: str,
    stage: str,
    primary: httpx.Response,
    backup: httpx.Response,
) -> httpx.MockTransport:
    members = {
        f"{provider}.test": ("x", primary),
        f"{provider}-backup.test": ("y", backup),
    }

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if str(request.url) == _CHAT:
            return _completion(request)
        key, response = members[request.url.host]
        assert (
            _assert_web_request(
                request, provider, api_url=f"https://{request.url.host}", api_key=key
            )
            == stage
        )
        return response

    return httpx.MockTransport(respond)


def _assert_member_attempts(calls: list[httpx.Request], provider: str, stage: str) -> None:
    assert [request.url.host for request in calls] == [
        f"{provider}.test",
        f"{provider}-backup.test",
    ]
    for request, key in zip(calls, ("x", "y"), strict=True):
        assert (
            _assert_web_request(
                request, provider, api_url=f"https://{request.url.host}", api_key=key
            )
            == stage
        )


def _transport(
    calls: list[httpx.Request],
    responses: dict[tuple[str, str], httpx.Response],
    *,
    judge_replies: tuple[str, ...] = (),
) -> httpx.MockTransport:
    replies = iter(judge_replies)

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if str(request.url) == _CHAT:
            assert request.method == "POST"
            reply = next(replies, None) if json.loads(request.content)["model"] == "judge" else None
            return _completion(request, reply)
        provider = {f"{name}.test": name for name in _PROVIDERS}[request.url.host]
        stage = _assert_web_request(request, provider)
        return responses[(provider, stage)]

    return httpx.MockTransport(respond)


async def _search_rows(paths: RuntimePaths, *options: str) -> list[dict[str, str]]:
    path = _successful_path(await _filtering_cli(paths, ["search", "--keywords", _QUERY, *options]))
    assert path.parent == paths.results_dir and path.suffix == ".jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert all(set(row) == {"type", "url", "abstract"} for row in rows)
    return rows


async def _join_search(search: asyncio.Task[list[dict[str, str]]]) -> None:
    try:
        await asyncio.wait_for(asyncio.shield(search), timeout=2)
    except (TimeoutError, asyncio.CancelledError):
        search.cancel()

        async def drain() -> None:
            await asyncio.gather(search, return_exceptions=True)

        # Preserve the initial failure after the owned task has finished unwinding.
        with suppress(asyncio.CancelledError):
            await join_cleanup(asyncio.create_task(drain()))
        raise


def _assert_metadata(runtime: Runtime, rows: list[dict[str, str]]) -> None:
    for result in rows:
        record = runtime.store.get(normalize_url(result["url"]))
        assert record is not None and record.status is URLStatus.NEED_FETCH
        assert (record.abstract, record.raw_content, record.content) == (
            result["abstract"],
            "",
            "",
        )


def _assert_record(runtime: Runtime, status: URLStatus, body: str = "") -> None:
    record = runtime.store.get(normalize_url(_TARGET))
    assert record is not None
    assert (record.status, record.raw_content, record.content) == (status, body, body)


def _user_prompt(request: httpx.Request) -> str:
    prompt = json.loads(request.content)["messages"][-1]["content"]
    assert isinstance(prompt, str)
    return prompt


def _decodo_native_response(content: object, *, status_code: int = 200) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "results": [
                {
                    "task_id": "native-task-only",
                    "status_code": status_code,
                    "content": content,
                    "headers": {"x-upstream-metadata": "native-header-only"},
                    "cookies": [{"name": "native-cookie", "value": "_[REDACTED_SECRET]"}],
                    "body": "native-wrapper-body-only",
                }
            ]
        },
    )


@pytest.mark.parametrize("failure", ["timeout", "cancel", "repeat-cancel"])
async def test_search_join_waits_for_cleanup_before_propagating_failure(failure: str) -> None:
    entered, unwinding = asyncio.Event(), asyncio.Event()
    release, finished = asyncio.Event(), asyncio.Event()

    async def command() -> None:
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            unwinding.set()
            await release.wait()
            finished.set()

    command_task = asyncio.create_task(command())

    async def search_rows() -> list[dict[str, str]]:
        # Match the CLI wrapper's nested wait without racing the join's deadline.
        await asyncio.wait_for(command_task, timeout=10)
        return []

    search = asyncio.create_task(search_rows())
    caller = asyncio.create_task(_join_search(search))
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        if failure != "timeout":
            caller.cancel("first-cancellation")
        await asyncio.wait_for(unwinding.wait(), timeout=3 if failure == "timeout" else 1)
        if failure == "repeat-cancel":
            caller.cancel("second-cancellation")
            await asyncio.sleep(0)
        assert not caller.done() and not search.done() and not command_task.done()
        assert not finished.is_set()

        release.set()
        expected = TimeoutError if failure == "timeout" else asyncio.CancelledError
        with pytest.raises(expected) as error:
            await asyncio.wait_for(caller, timeout=1)
        if failure != "timeout":
            assert error.value.args == ("first-cancellation",)
        assert finished.is_set()
        assert search.done() and command_task.done()
    finally:
        release.set()
        for task in (caller, search, command_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(caller, search, command_task, return_exceptions=True)


async def test_documented_mcp_decodo_option_reaches_scrape_and_preserves_cache() -> None:
    pytest.importorskip("mcp")
    from tempfile import TemporaryDirectory

    from tests.mcp._support import http_frontend
    from tests.mcp.test_stdio import _text

    args = mcp_request_examples()["decodo"]
    calls: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.host == "llm.test":
            return _completion(request)
        assert request.method == "POST" and str(request.url) == "https://decodo.test/v1/scrape"
        assert json.loads(request.content) == {
            "url": "https://example.org/",
            "markdown": True,
            "main_content": True,
        }
        return _decodo_native_response(_BODY)

    with TemporaryDirectory(dir="/tmp", prefix="asg-") as directory:
        home = Path(directory)
        paths = RuntimePaths.from_home(home)
        async with (
            asyncio.timeout(15),
            _gateway(paths, httpx.MockTransport(respond), web=("decodo",)),
            http_frontend(home) as client,
        ):
            assert _text(await client.call_tool("fetch", args)) == _BODY
            assert _text(await client.call_tool("fetch", args)) == _BODY
            assert len(calls) == 3 and _chat_models(calls) == ["judge", "safety"]


async def test_decodo_native_envelope_reaches_ready_without_metadata(paths: RuntimePaths) -> None:
    body = " \n# Native article\n\nReadable Markdown with exact whitespace.\n\t "
    calls: list[httpx.Request] = []
    responses = {("decodo", "fetch"): _decodo_native_response(body)}
    async with _gateway(paths, _transport(calls, responses), web=("decodo",)) as runtime:
        assert runtime.store.get(normalize_url(_TARGET)) is None
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, f"{body}\n", "")
        assert [request.url.host for request in calls] == [
            "decodo.test",
            "llm.test",
            "llm.test",
        ]
        assert _assert_web_request(calls[0], "decodo") == "fetch"
        assert _chat_models(calls) == ["judge", "safety"]
        for request in calls[1:]:
            prompt = _user_prompt(request)
            assert body in prompt
            for marker in (
                "native-task-only",
                "native-header-only",
                "native-cookie",
                "_[REDACTED_SECRET]",
                "native-wrapper-body-only",
            ):
                assert marker not in prompt
        _assert_record(runtime, URLStatus.READY, body)

        completed_calls = list(calls)
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, f"{body}\n", "")
        assert calls == completed_calls
        _assert_record(runtime, URLStatus.READY, body)


@pytest.mark.parametrize("fallback", ["member", "provider"])
@pytest.mark.parametrize("failure", ["inner-http", "unfinished", "malformed-content"])
async def test_decodo_native_envelope_failure_uses_existing_fallback(
    paths: RuntimePaths, fallback: str, failure: str
) -> None:
    failed_body = "Rejected native result must stay out"
    status_code = {"inner-http": 403, "unfinished": 202, "malformed-content": 200}[failure]
    content: object = {"markdown": failed_body} if failure == "malformed-content" else failed_body
    primary = _decodo_native_response(content, status_code=status_code)
    calls: list[httpx.Request] = []
    if fallback == "member":
        upstream = _member_transport(
            calls, "decodo", "fetch", primary, httpx.Response(200, text=_BODY)
        )
        web: tuple[str, ...] = ("decodo",)
        options = _member_options("decodo")
        fetch_order = ["decodo"]
        backup_host = "decodo-backup.test"
    else:
        upstream = _transport(
            calls,
            {
                ("decodo", "fetch"): primary,
                ("zenrows", "fetch"): httpx.Response(200, text=_BODY),
            },
        )
        web = _PROVIDERS
        options = {}
        fetch_order = ["decodo", "zenrows"]
        backup_host = "zenrows.test"
    async with _gateway(
        paths,
        upstream,
        web=web,
        web_options=options,
        fetch_order=fetch_order,
        environ={"BACKUP_KEY": "y"},
    ) as runtime:
        assert runtime.store.get(normalize_url(_TARGET)) is None
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, f"{_BODY}\n", "")
        assert [request.url.host for request in calls] == [
            "decodo.test",
            backup_host,
            "llm.test",
            "llm.test",
        ]
        if fallback == "member":
            _assert_member_attempts(calls[:2], "decodo", "fetch")
        else:
            assert _assert_web_request(calls[0], "decodo") == "fetch"
            assert _assert_web_request(calls[1], "zenrows") == "fetch"
        assert _chat_models(calls) == ["judge", "safety"]
        for request in calls[2:]:
            prompt = _user_prompt(request)
            assert _BODY in prompt
            for marker in (
                failed_body,
                "native-task-only",
                "native-header-only",
                "native-cookie",
                "_[REDACTED_SECRET]",
                "native-wrapper-body-only",
            ):
                assert marker not in prompt
        _assert_record(runtime, URLStatus.READY, _BODY)


@pytest.mark.parametrize("provider", _PROVIDERS)
async def test_explicit_search_admits_only_metadata(paths: RuntimePaths, provider: str) -> None:
    rows: list[object] = [
        _result(provider, snippet="  Article abstract  ", raw_content="Ignored", content="Ignored"),
        _result(provider, title="Duplicate", snippet=""),
        _result(provider, "https://article.test/other", title="Fallback title", snippet=" "),
        _result(provider, "https://article.test/url-only", title="", snippet=" "),
    ]
    calls: list[httpx.Request] = []
    responses = {
        (name, "search"): _search_response(name, rows if name == provider else [])
        for name in _PROVIDERS
    }
    async with _gateway(paths, _transport(calls, responses), web=_PROVIDERS) as runtime:
        assert {key.provider for key in runtime.bindings.search_view} == set(_PROVIDERS)
        assert {key.provider for key in runtime.bindings.fetch_view} == set(_PROVIDERS)
        results = await _search_rows(
            paths, "--providers", json.dumps({provider: [{"instance": "web"}]})
        )
        assert results == [
            {"type": "web", "url": _TARGET, "abstract": "Article abstract"},
            {"type": "web", "url": "https://article.test/other", "abstract": "Fallback title"},
        ]
        _assert_metadata(runtime, results)
        assert runtime.store.get(normalize_url("https://article.test/url-only")) is None
        assert len(calls) == 1
        assert calls[0].url.host == f"{provider}.test"
        assert _assert_web_request(calls[0], provider) == "search"
        assert _chat_models(calls) == []


@pytest.mark.parametrize(
    ("key", "fields", "abstract"),
    [
        (
            "search_results",
            {"outline": [" A ", None, "A", "B", "", "a"], "description": "A"},
            "A B a",
        ),
        (
            "search_results",
            {"outline": ["A  B", {}, 7, ["X"], "C"], "description": "Different"},
            "A  B C",
        ),
        ("search_results", {"outline": ["\ud800", "Good"], "description": {}}, "Good"),
        ("search_results", {"description": " Fallback "}, "Fallback"),
        ("search_results", {"outline": None, "description": " Fallback "}, "Fallback"),
        ("search_results", {"outline": "scalar", "description": " Fallback "}, "Fallback"),
        ("search_results", {"outline": [], "description": " Fallback "}, "Fallback"),
        ("search_results", {"outline": [None, {}, " "], "description": " Fallback "}, "Fallback"),
        ("search_results", {"outline": []}, "T"),
        ("search_results", {"outline": [], "description": None}, "T"),
        ("organic", {"outline": ["Ignore"], "description": "Legacy"}, "Legacy"),
    ],
)
async def test_decodo_search_public_abstract(
    paths: RuntimePaths, key: str, fields: dict[str, object], abstract: str
) -> None:
    payload = {"status": "done", key: [{"link": _TARGET, "title": "T", **fields}]}
    response = httpx.Response(200, content=json.dumps(payload, ensure_ascii=True).encode("ascii"))
    calls: list[httpx.Request] = []
    transport = _transport(calls, {("decodo", "search"): response})
    async with _gateway(paths, transport, web=("decodo",)) as runtime:
        results = await _search_rows(paths)
        assert results == [{"type": "web", "url": _TARGET, "abstract": abstract}]
        _assert_metadata(runtime, results)
        assert len(calls) == 1


@pytest.mark.parametrize("invalid_url", [False, True])
async def test_decodo_outline_admission_and_staging(
    paths: RuntimePaths, invalid_url: bool, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    other = "https://article.test/other"
    rows: list[object] = [
        None,
        {"link": _TARGET, "title": {}, "outline": ["Bad title"]},
        {"link": " ", "outline": ["Blank link"]},
        {"link": _TARGET, "title": "T", "outline": [], "description": {}},
        {"link": _TARGET, "outline": [" "]},
        {"link": "https://www.google.com/goto?url=bad", "outline": ["Bad redirect"]},
        {"link": _TARGET, "outline": ["First", "usable"]},
        {"link": "https://ARTICLE.test/page", "outline": ["Duplicate"]},
    ]
    if invalid_url:
        rows.append({"link": "not a URL", "outline": ["Has metadata"]})
    rows.append({"link": other, "outline": ["First"]})
    calls: list[httpx.Request] = []
    transport = _transport(calls, {("decodo", "search"): _search_response("decodo", rows)})
    async with _gateway(paths, transport, web=("decodo",)) as runtime:
        if invalid_url:
            response = await send_request(paths.socket_file, SearchRequest(keywords=(_QUERY,)))
            assert response == ErrorResponse(
                ErrorCode.ALL_PROVIDERS_FAILED, "All search providers failed"
            )
            assert runtime.store.get(normalize_url(_TARGET)) is None
            assert runtime.store.get(normalize_url(other)) is None
        else:
            results = await _search_rows(paths)
            assert results == [
                {"type": "web", "url": _TARGET, "abstract": "First usable"},
                {"type": "web", "url": other, "abstract": "First"},
            ]
            _assert_metadata(runtime, results)
        assert len(calls) == 1

    adapter, staging = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "provider_candidates_summary"
    ]
    assert adapter["phase"] == "adapter"
    assert adapter["received"] == adapter["processed"] == len(rows)
    assert adapter["accepted"] == len(rows) - 4
    assert adapter["rejection_counts"] == {"invalid_record": 3, "missing_url": 1}
    assert staging["phase"] == "staging"
    assert staging["received"] == adapter["accepted"]
    assert staging["processed"] == 5
    assert staging["unprocessed"] == int(invalid_url)
    assert staging["accepted"] == (2 if invalid_url else 3)
    reasons = {"empty_abstract": 1, "recognized_invalid_redirect": 1}
    if invalid_url:
        reasons["invalid_url"] = 1
    assert staging["rejection_counts"] == reasons


async def test_default_search_and_central_urls(paths: RuntimePaths) -> None:
    relative = f"/goto?{urlencode({'url': 'https://ARTICLE.test/page'})}"
    opaque = "https://www.google.com/goto?url=CAESAA_bb-12"
    invalid = "https://www.google.com/goto?url=opaque-test-value"
    responses = {
        "zenrows": _search_response(
            "zenrows",
            [
                _result("zenrows", relative, snippet="ZenRows abstract"),
                _result("zenrows", opaque.removeprefix("https://www.google.com"), snippet="Opaque"),
                _result("zenrows", invalid.removeprefix("https://www.google.com")),
            ],
        ),
        "decodo": _search_response("decodo", [_result("decodo", snippet="Decodo abstract")]),
    }
    entered = {provider: asyncio.Event() for provider in _PROVIDERS}
    release = asyncio.Event()
    calls: list[httpx.Request] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        provider = {f"{name}.test": name for name in _PROVIDERS}[request.url.host]
        assert _assert_web_request(request, provider) == "search"
        entered[provider].set()
        await release.wait()
        return responses[provider]

    async with _gateway(paths, httpx.MockTransport(respond), web=_PROVIDERS) as runtime:
        search = asyncio.create_task(_search_rows(paths))
        try:
            await asyncio.wait_for(
                asyncio.gather(*(event.wait() for event in entered.values())), timeout=1
            )
            # Both HTTP calls entered before either provider was allowed to complete.
            assert not search.done()
        finally:
            release.set()
            # Join the command before shutting down its private daemon, including on failure.
            await _join_search(search)

        results = search.result()
        assert len(results) == 2
        by_url = {row["url"]: row["abstract"] for row in results}
        assert set(by_url) == {_TARGET, opaque}
        assert by_url[_TARGET] in {"ZenRows abstract", "Decodo abstract"}
        assert by_url[opaque] == "Opaque"
        _assert_metadata(runtime, results)
        assert runtime.store.get(normalize_url(f"https://www.google.com{relative}")) is None
        assert runtime.store.get(normalize_url(invalid)) is None
        assert sorted(request.url.host for request in calls) == [
            "decodo.test",
            "zenrows.test",
        ]
        assert _chat_models(calls) == []


@pytest.mark.parametrize("failed_provider", _PROVIDERS)
async def test_default_search_preserves_successful_sibling(
    paths: RuntimePaths, failed_provider: str
) -> None:
    calls: list[httpx.Request] = []
    responses = {
        (provider, "search"): (
            httpx.Response(401)
            if provider == failed_provider
            else _search_response(provider, [_result(provider, snippet="Surviving abstract")])
        )
        for provider in _PROVIDERS
    }
    async with _gateway(paths, _transport(calls, responses), web=_PROVIDERS) as runtime:
        results = await _search_rows(paths)
        assert results == [{"type": "web", "url": _TARGET, "abstract": "Surviving abstract"}]
        _assert_metadata(runtime, results)
        assert sorted(request.url.host for request in calls) == ["decodo.test", "zenrows.test"]
        for request in calls:
            assert _assert_web_request(request, request.url.host.removesuffix(".test")) == "search"
        assert _chat_models(calls) == []


async def test_default_search_all_failures_keep_aggregate_error(paths: RuntimePaths) -> None:
    calls: list[httpx.Request] = []
    responses = {(provider, "search"): httpx.Response(401) for provider in _PROVIDERS}
    error = ErrorResponse(ErrorCode.ALL_PROVIDERS_FAILED, "All search providers failed")
    async with _gateway(paths, _transport(calls, responses), web=_PROVIDERS) as runtime:
        assert await _filtering_cli(paths, ["search", "--keywords", _QUERY]) == (
            1,
            "",
            f"{error.message}\n",
        )
        assert await send_request(paths.socket_file, SearchRequest(keywords=(_QUERY,))) == error
        assert runtime.store.get(normalize_url(_TARGET)) is None
        assert list(paths.results_dir.glob("*.jsonl")) == []
        assert sorted(request.url.host for request in calls) == [
            "decodo.test",
            "decodo.test",
            "zenrows.test",
            "zenrows.test",
        ]
        for request in calls:
            assert _assert_web_request(request, request.url.host.removesuffix(".test")) == "search"
        assert _chat_models(calls) == []


@pytest.mark.parametrize("provider", _PROVIDERS)
@pytest.mark.parametrize(
    ("enable_search", "enable_fetch"),
    [(True, False), (False, True), (True, True), (False, False)],
    ids=["search-only", "fetch-only", "both", "disabled"],
)
async def test_stage_enablement(
    paths: RuntimePaths, provider: str, enable_search: bool, enable_fetch: bool
) -> None:
    calls: list[httpx.Request] = []
    responses = {
        (provider, "search"): _search_response(provider, [_result(provider)]),
        (provider, "fetch"): httpx.Response(200, text=_BODY),
    }
    options: dict[str, dict[str, object]] = {
        provider: _options(provider, web=enable_search, fetch=enable_fetch)
    }
    disabled = not (enable_search or enable_fetch)
    async with _gateway(
        paths,
        _transport(calls, responses),
        web=(provider,),
        web_options=options,
        include_chat_web=disabled,
    ) as runtime:
        expected_search = ["chat"] if disabled else [provider] * enable_search
        assert [key.provider for key in runtime.bindings.search_view] == expected_search
        assert [key.provider for key in runtime.bindings.fetch_view] == (
            [provider] if enable_fetch else []
        )

        if enable_search:
            results = await _search_rows(
                paths, "--providers", json.dumps({provider: [{"instance": "web"}]})
            )
            assert results == [{"type": "web", "url": _TARGET, "abstract": "Article abstract"}]
            _assert_metadata(runtime, results)
        else:
            search_error = ErrorResponse(
                ErrorCode.BAD_REQUEST, "Search selector has no enabled match"
            )
            assert await _filtering_cli(
                paths,
                [
                    "search",
                    "--keywords",
                    _QUERY,
                    "--providers",
                    json.dumps({provider: [{"instance": "web"}]}),
                ],
            ) == (1, "", f"{search_error.message} Use 'asg status' to check instance names.\n")
            assert (
                await send_request(
                    paths.socket_file,
                    SearchRequest(
                        keywords=(_QUERY,), providers={provider: (SearchEntry(instance="web"),)}
                    ),
                )
                == search_error
            )
            assert calls == []

        assert _chat_models(calls) == []
        before_fetch = list(calls)
        if enable_fetch:
            assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, f"{_BODY}\n", "")
            record = runtime.store.get(normalize_url(_TARGET))
            assert record is not None
            assert (record.status, record.raw_content, record.content) == (
                URLStatus.READY,
                _BODY,
                _BODY,
            )
            assert _chat_models(calls) == ["judge", "safety"]
        else:
            fetch_error = ErrorResponse(
                ErrorCode.NO_URL_FETCH_PROVIDERS, "No fetch provider supports this URL"
            )
            assert await _filtering_cli(paths, ["fetch", _TARGET]) == (
                1,
                "",
                f"{fetch_error.message}\n",
            )
            assert await send_request(paths.socket_file, URLFetchRequest(_TARGET)) == fetch_error
            assert calls == before_fetch

        web_calls = [request for request in calls if str(request.url) != _CHAT]
        assert [_assert_web_request(request, provider) for request in web_calls] == (
            (["search"] if enable_search else []) + (["fetch"] if enable_fetch else [])
        )


@pytest.mark.parametrize("provider", _PROVIDERS)
async def test_disabled_search_selection_does_not_dispatch_active_peer(
    paths: RuntimePaths, provider: str
) -> None:
    peer = next(name for name in _PROVIDERS if name != provider)
    calls: list[httpx.Request] = []
    responses = {(peer, "search"): _search_response(peer, [_result(peer)])}
    options: dict[str, dict[str, object]] = {
        provider: _options(provider, web=False),
        peer: _options(peer, fetch=False),
    }
    error = ErrorResponse(ErrorCode.BAD_REQUEST, "Search selector has no enabled match")
    async with _gateway(
        paths, _transport(calls, responses), web=_PROVIDERS, web_options=options
    ) as runtime:
        assert [key.provider for key in runtime.bindings.search_view] == [peer]
        assert [key.provider for key in runtime.bindings.fetch_view] == [provider]
        assert await _filtering_cli(
            paths,
            [
                "search",
                "--keywords",
                _QUERY,
                "--providers",
                json.dumps({provider: [{"instance": "web"}]}),
            ],
        ) == (
            1,
            "",
            f"{error.message} Use 'asg status' to check instance names.\n",
        )
        assert (
            await send_request(
                paths.socket_file,
                SearchRequest(
                    keywords=(_QUERY,), providers={provider: (SearchEntry(instance="web"),)}
                ),
            )
            == error
        )
        assert calls == []
        assert runtime.store.get(normalize_url(_TARGET)) is None
        assert list(paths.results_dir.glob("*.jsonl")) == []

        results = await _search_rows(paths)
        assert results == [{"type": "web", "url": _TARGET, "abstract": "Article abstract"}]
        _assert_metadata(runtime, results)
        assert len(calls) == 1 and calls[0].url.host == f"{peer}.test"
        assert _chat_models(calls) == []


@pytest.mark.parametrize("provider", _PROVIDERS)
@pytest.mark.parametrize("outcome", ["empty", "partial", "all-rejected"])
async def test_successful_search_does_not_switch_members(
    paths: RuntimePaths, provider: str, outcome: str
) -> None:
    rows: list[object] = []
    if outcome != "empty":
        rows = [
            None,
            {"title": "Missing URL"},
            _result(provider, "https://article.test/malformed") | {"title": 42},
            _result(provider, "https://article.test/url-only", title="", snippet=""),
        ]
    if outcome == "partial":
        rows.append(_result(provider, snippet="Partial survivor", content="Ignored body"))
    calls: list[httpx.Request] = []
    upstream = _member_transport(
        calls,
        provider,
        "search",
        _search_response(provider, rows),
        _search_response(provider, [_result(provider, "https://article.test/backup")]),
    )
    async with _gateway(
        paths,
        upstream,
        web=(provider,),
        web_options=_member_options(provider),
        environ={"BACKUP_KEY": "y"},
    ) as runtime:
        results = await _search_rows(
            paths, "--providers", json.dumps({provider: [{"instance": "web"}]})
        )
        expected = (
            [{"type": "web", "url": _TARGET, "abstract": "Partial survivor"}]
            if outcome == "partial"
            else []
        )
        assert results == expected
        _assert_metadata(runtime, results)
        if outcome != "partial":
            assert runtime.store.get(normalize_url(_TARGET)) is None
        for rejected in ("malformed", "url-only", "backup"):
            assert runtime.store.get(normalize_url(f"https://article.test/{rejected}")) is None
        assert len(calls) == 1 and calls[0].url.host == f"{provider}.test"
        assert _assert_web_request(calls[0], provider) == "search"
        assert _chat_models(calls) == []


@pytest.mark.parametrize("provider", _PROVIDERS)
async def test_explicit_search_then_fetch(paths: RuntimePaths, provider: str) -> None:
    supplied_url = "https://ARTICLE.test/page"
    if provider == "zenrows":
        supplied_url = f"/goto?{urlencode({'url': supplied_url})}"
    calls: list[httpx.Request] = []
    responses = {
        (provider, "search"): _search_response(provider, [_result(provider, supplied_url)]),
        (provider, "fetch"): httpx.Response(200, text=_BODY),
    }
    options: dict[str, dict[str, object]] = {
        name: _options(name, fetch=name == provider) for name in _PROVIDERS
    }
    async with _gateway(
        paths, _transport(calls, responses), web=_PROVIDERS, web_options=options
    ) as runtime:
        assert {key.provider for key in runtime.bindings.search_view} == set(_PROVIDERS)
        assert [key.provider for key in runtime.bindings.fetch_view] == [provider]
        results = await _search_rows(
            paths, "--providers", json.dumps({provider: [{"instance": "web"}]})
        )
        assert results == [{"type": "web", "url": _TARGET, "abstract": "Article abstract"}]
        _assert_metadata(runtime, results)
        assert len(calls) == 1 and _assert_web_request(calls[0], provider) == "search"
        assert _chat_models(calls) == []

        admitted_url = results[0]["url"]
        assert await _filtering_cli(paths, ["fetch", admitted_url]) == (0, f"{_BODY}\n", "")
        assert [request.url.host for request in calls] == [
            f"{provider}.test",
            f"{provider}.test",
            "llm.test",
            "llm.test",
        ]
        assert _assert_web_request(calls[1], provider, target=admitted_url) == "fetch"
        assert _chat_models(calls) == ["judge", "safety"]
        assert all(_BODY in _user_prompt(request) for request in calls[2:])
        _assert_record(runtime, URLStatus.READY, _BODY)
        if provider == "zenrows":
            assert runtime.store.get(normalize_url(f"https://www.google.com{supplied_url}")) is None


@pytest.mark.parametrize("provider", _PROVIDERS)
@pytest.mark.parametrize("focus", [None, "关注点"], ids=["full-body", "focused"])
async def test_direct_fetch_cache_and_focus(
    paths: RuntimePaths, provider: str, focus: str | None
) -> None:
    calls: list[httpx.Request] = []
    responses = {(provider, "fetch"): httpx.Response(200, text=_BODY)}
    options = {provider: _options(provider, web=False)}
    async with _gateway(
        paths, _transport(calls, responses), web=(provider,), web_options=options
    ) as runtime:
        assert runtime.store.get(normalize_url(_TARGET)) is None
        args = ["fetch", _TARGET, *([focus] if focus is not None else [])]
        output = "Focused summary" if focus is not None else _BODY
        assert await _filtering_cli(paths, args) == (0, f"{output}\n", "")
        assert _assert_web_request(calls[0], provider) == "fetch"
        expected_models = ["judge", "safety"] + (["focus_summary"] if focus is not None else [])
        assert _chat_models(calls) == expected_models
        assert len(calls) == 1 + len(expected_models)
        assert all(_BODY in _user_prompt(request) for request in calls[1:])
        if focus is not None:
            assert focus in _user_prompt(calls[-1])
        _assert_record(runtime, URLStatus.READY, _BODY)

        completed_calls = list(calls)
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, f"{_BODY}\n", "")
        assert calls == completed_calls
        _assert_record(runtime, URLStatus.READY, _BODY)


@pytest.mark.parametrize("provider", _PROVIDERS)
@pytest.mark.parametrize("failure", ["http", "business", "envelope"])
async def test_search_member_fallback(paths: RuntimePaths, provider: str, failure: str) -> None:
    failed_url = "https://article.test/failed-member"
    failed_body = "Failed member body must stay out"
    failed_row = _result(provider, failed_url, snippet=failed_body, content=failed_body)
    if failure == "http":
        primary = httpx.Response(401, text=failed_body)
    elif failure == "business":
        payload: dict[str, object] = (
            {"code": "AUTH004", "status": 402, "parsed": {"organic_results": [failed_row]}}
            if provider == "zenrows"
            else {"status": "failed", "message": failed_body, "search_results": [failed_row]}
        )
        primary = httpx.Response(200, json=payload)
    else:
        payload = (
            {"parsed": {"organic_results": {"body": failed_body}}}
            if provider == "zenrows"
            else {"status": "done", "search_results": {}, "organic": [failed_row]}
        )
        primary = httpx.Response(200, json=payload)
    calls: list[httpx.Request] = []
    upstream = _member_transport(
        calls,
        provider,
        "search",
        primary,
        _search_response(provider, [_result(provider, snippet="Backup abstract")]),
    )
    async with _gateway(
        paths,
        upstream,
        web=(provider,),
        web_options=_member_options(provider),
        environ={"BACKUP_KEY": "y"},
    ) as runtime:
        results = await _search_rows(
            paths, "--providers", json.dumps({provider: [{"instance": "web"}]})
        )
        assert results == [{"type": "web", "url": _TARGET, "abstract": "Backup abstract"}]
        _assert_metadata(runtime, results)
        assert runtime.store.get(normalize_url(failed_url)) is None
        assert failed_body not in json.dumps(results)
        _assert_member_attempts(calls, provider, "search")
        assert _chat_models(calls) == []


@pytest.mark.parametrize("provider", _PROVIDERS)
@pytest.mark.parametrize("failure", ["http", "empty-body"])
async def test_fetch_member_fallback(paths: RuntimePaths, provider: str, failure: str) -> None:
    failed_body = "Failed member body must stay out"
    primary = (
        httpx.Response(401, text=failed_body)
        if failure == "http"
        else httpx.Response(200, text=" \n\t")
    )
    calls: list[httpx.Request] = []
    upstream = _member_transport(calls, provider, "fetch", primary, httpx.Response(200, text=_BODY))
    async with _gateway(
        paths,
        upstream,
        web=(provider,),
        web_options=_member_options(provider),
        environ={"BACKUP_KEY": "y"},
    ) as runtime:
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, f"{_BODY}\n", "")
        assert len(calls) == 4
        _assert_member_attempts(calls[:2], provider, "fetch")
        assert _chat_models(calls) == ["judge", "safety"]
        for request in calls[2:]:
            assert _BODY in _user_prompt(request)
            assert failed_body not in _user_prompt(request)
        _assert_record(runtime, URLStatus.READY, _BODY)


@pytest.mark.parametrize("first", _PROVIDERS)
@pytest.mark.parametrize("failure", ["http", "judge-rejection"])
async def test_fetch_provider_fallback(paths: RuntimePaths, first: str, failure: str) -> None:
    peer = next(name for name in _PROVIDERS if name != first)
    failed_body = "# Rejected first provider article"
    accepted_body = "# Accepted peer article\n\nReadable native Markdown."
    responses = {
        (first, "fetch"): httpx.Response(401 if failure == "http" else 200, text=failed_body),
        (peer, "fetch"): httpx.Response(200, text=accepted_body),
    }
    calls: list[httpx.Request] = []
    judge_replies = ('{"ok":false}',) if failure == "judge-rejection" else ()
    async with _gateway(
        paths,
        _transport(calls, responses, judge_replies=judge_replies),
        web=_PROVIDERS,
        fetch_order=[first, peer],
    ) as runtime:
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (
            0,
            f"{accepted_body}\n",
            "",
        )
        expected_hosts = [f"{first}.test"]
        if failure == "judge-rejection":
            expected_hosts.append("llm.test")
        expected_hosts.extend([f"{peer}.test", "llm.test", "llm.test"])
        assert [request.url.host for request in calls] == expected_hosts
        web_calls = [request for request in calls if str(request.url) != _CHAT]
        for request, name in zip(web_calls, (first, peer), strict=True):
            assert _assert_web_request(request, name) == "fetch"
        llm_calls = [request for request in calls if str(request.url) == _CHAT]
        if failure == "judge-rejection":
            assert _chat_models(calls) == ["judge", "judge", "safety"]
            assert failed_body in _user_prompt(llm_calls[0])
            assert accepted_body not in _user_prompt(llm_calls[0])
            llm_calls = llm_calls[1:]
        else:
            assert _chat_models(calls) == ["judge", "safety"]
        for request in llm_calls:
            assert accepted_body in _user_prompt(request)
            assert failed_body not in _user_prompt(request)
        _assert_record(runtime, URLStatus.READY, accepted_body)


@pytest.mark.parametrize("first", _PROVIDERS)
@pytest.mark.parametrize("failure", ["http", "empty-body"])
async def test_fetch_provider_execution_exhaustion(
    paths: RuntimePaths, first: str, failure: str
) -> None:
    peer = next(name for name in _PROVIDERS if name != first)
    calls: list[httpx.Request] = []
    responses = {
        (name, "fetch"): (
            httpx.Response(401, text=f"Failed {name} body")
            if failure == "http"
            else httpx.Response(200, text=" \n\t")
        )
        for name in _PROVIDERS
    }
    error = ErrorResponse(ErrorCode.ALL_PROVIDERS_FAILED, "All URL fetch provider pipelines failed")
    async with _gateway(
        paths, _transport(calls, responses), web=_PROVIDERS, fetch_order=[first, peer]
    ) as runtime:
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (1, "", f"{error.message}\n")
        _assert_record(runtime, URLStatus.NEED_FETCH)
        assert await send_request(paths.socket_file, URLFetchRequest(_TARGET)) == error
        _assert_record(runtime, URLStatus.NEED_FETCH)
        assert [request.url.host for request in calls] == [
            f"{name}.test" for name in [first, peer] * 2
        ]
        for request, name in zip(calls, [first, peer] * 2, strict=True):
            assert _assert_web_request(request, name) == "fetch"
        assert _chat_models(calls) == []


@pytest.mark.parametrize("first", _PROVIDERS)
async def test_fetch_provider_semantic_exhaustion(paths: RuntimePaths, first: str) -> None:
    peer = next(name for name in _PROVIDERS if name != first)
    bodies = {name: f"# Rejected content from {name}" for name in _PROVIDERS}
    responses = {(name, "fetch"): httpx.Response(200, text=body) for name, body in bodies.items()}
    calls: list[httpx.Request] = []
    async with _gateway(
        paths,
        _transport(calls, responses, judge_replies=('{"ok":false}', '{"ok":false}')),
        web=_PROVIDERS,
        fetch_order=[first, peer],
    ) as runtime:
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (
            0,
            f"{UNAVAILABLE_MESSAGE}\n",
            "",
        )
        assert [request.url.host for request in calls] == [
            f"{first}.test",
            "llm.test",
            f"{peer}.test",
            "llm.test",
        ]
        for index, name in ((0, first), (2, peer)):
            assert _assert_web_request(calls[index], name) == "fetch"
            assert bodies[name] in _user_prompt(calls[index + 1])
        assert _chat_models(calls) == ["judge", "judge"]
        _assert_record(runtime, URLStatus.UNAVAILABLE)

        completed_calls = list(calls)
        assert await _filtering_cli(paths, ["fetch", _TARGET, "关注点"]) == (
            0,
            f"{UNAVAILABLE_MESSAGE}\n",
            "",
        )
        assert calls == completed_calls
        _assert_record(runtime, URLStatus.UNAVAILABLE)


@pytest.mark.parametrize("first", _PROVIDERS)
async def test_invalid_judge_protocol_stops_fetch_fallback(paths: RuntimePaths, first: str) -> None:
    peer = next(name for name in _PROVIDERS if name != first)
    calls: list[httpx.Request] = []
    responses = {(name, "fetch"): httpx.Response(200, text=_BODY) for name in _PROVIDERS}
    error = ErrorResponse(ErrorCode.PROTOCOL_ERROR, "chat/llm: content was not valid JSON")
    async with _gateway(
        paths,
        _transport(calls, responses, judge_replies=("invalid JSON", "invalid JSON")),
        web=_PROVIDERS,
        fetch_order=[first, peer],
    ) as runtime:
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (1, "", f"{error.message}\n")
        _assert_record(runtime, URLStatus.NEED_FETCH)
        assert await send_request(paths.socket_file, URLFetchRequest(_TARGET)) == error
        _assert_record(runtime, URLStatus.NEED_FETCH)
        assert [request.url.host for request in calls] == [f"{first}.test", "llm.test"] * 2
        assert _chat_models(calls) == ["judge", "judge"]
        for index in (0, 2):
            assert _assert_web_request(calls[index], first) == "fetch"
            assert _BODY in _user_prompt(calls[index + 1])


@pytest.mark.parametrize("provider", _PROVIDERS)
async def test_shared_member_gate(paths: RuntimePaths, provider: str) -> None:
    search_entered = asyncio.Event()
    release_search = asyncio.Event()
    calls: list[httpx.Request] = []
    fetch_gate_states: list[tuple[int, int]] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if str(request.url) == _CHAT:
            return _completion(request)
        key = "x" if request.url.host == f"{provider}.test" else "y"
        stage = _assert_web_request(
            request, provider, api_url=f"https://{request.url.host}", api_key=key
        )
        if stage == "search":
            assert request.url.host == f"{provider}.test"
            search_entered.set()
            await release_search.wait()
            return _search_response(provider, [])
        assert request.url.host == f"{provider}-backup.test"
        fetch_gate_states.append((gates[0].in_use, gates[1].in_use))
        return httpx.Response(200, text=_BODY)

    async with _gateway(
        paths,
        httpx.MockTransport(respond),
        web=(provider,),
        web_options=_member_options(provider),
        environ={"BACKUP_KEY": "y"},
    ) as runtime:
        [search_facade] = [b.target for b in runtime.bindings.search_view.values()]
        [fetch_facade] = [b.target for b in runtime.bindings.fetch_view.values()]
        assert isinstance(search_facade, PooledWebProvider)
        assert isinstance(fetch_facade, PooledWebProvider)
        assert search_facade is not fetch_facade
        assert search_facade._pool is fetch_facade._pool
        first, second = search_facade._pool._members
        first_gate, second_gate = first.capacity, second.capacity
        assert first_gate is not None and second_gate is not None
        assert first_gate is not second_gate
        assert first_gate.limit == second_gate.limit == 1
        gates = (first_gate, second_gate)

        search = asyncio.create_task(
            _search_rows(paths, "--providers", json.dumps({provider: [{"instance": "web"}]}))
        )
        try:
            await asyncio.wait_for(search_entered.wait(), timeout=1)
            assert not search.done()
            assert tuple(gate.in_use for gate in gates) == (1, 0)
            assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, f"{_BODY}\n", "")
            assert fetch_gate_states == [(1, 1)]
            assert tuple(gate.in_use for gate in gates) == (1, 0)
            assert not search.done()
            _assert_record(runtime, URLStatus.READY, _BODY)
        finally:
            release_search.set()
            # Join the pending CLI while its private daemon is still alive.
            await _join_search(search)
            assert tuple(gate.in_use for gate in gates) == (0, 0)

        assert search.result() == []
        assert tuple(gate.max_observed_in_use for gate in gates) == (1, 1)
        assert [request.url.host for request in calls] == [
            f"{provider}.test",
            f"{provider}-backup.test",
            "llm.test",
            "llm.test",
        ]
        assert _assert_web_request(calls[0], provider) == "search"
        assert (
            _assert_web_request(
                calls[1], provider, api_url=f"https://{provider}-backup.test", api_key="y"
            )
            == "fetch"
        )
        assert _chat_models(calls) == ["judge", "safety"]
        _assert_record(runtime, URLStatus.READY, _BODY)
