"""LLM invocation failover through the offline Runtime, daemon socket and CLI."""

import asyncio
import json
import logging
import shlex
from io import StringIO
from pathlib import Path

import httpx
import pytest

from agent_search_gateway.config import load_toml
from agent_search_gateway.daemon import ForegroundDaemon
from agent_search_gateway.errors import UNAVAILABLE_MESSAGE, ConfigFailure, ErrorCode
from agent_search_gateway.models import ErrorResponse, URLFetchRequest, URLStatus
from agent_search_gateway.observability import KeyValueFormatter, SecretRedactor, SecretValue
from agent_search_gateway.paths import RuntimePaths
from agent_search_gateway.protocol import send_request
from agent_search_gateway.providers.pooled import PooledLLMClient
from agent_search_gateway.request_ids import current_request_id
from agent_search_gateway.url_normalization import normalize_url
from tests.acceptance.test_gateway_workflows import _filtering_cli, _successful_path
from tests.acceptance.test_search_cost_arxiv_proxy_cli import (
    _SCRAPE,
    _SEARCH,
    _TARGET,
    _assert_no_cached_body,
    _completion,
    _gateway,
    _keyword,
    _metadata,
)
from tests.doctor._support import environment_name, write_valid_config
from tests.support.agent_search import web_markdown

_STAGES = ("judge", "content_clean", "safety", "focus_summary")
_RAW = "<article>Offline raw body sentinel</article>"
_ACCEPT = '{"ok":true}'
_CLEAN = "Clean article"
_RETRY = {"max_attempts": 2, "base_delay_seconds": 0.001, "max_delay_seconds": 0.001}
_ENV = {"MEMBER_1": "offline-key-first", "MEMBER_2": "offline-key-second"}


@pytest.fixture
def paths(tmp_path: Path) -> RuntimePaths:
    return RuntimePaths(tmp_path / "config.toml", tmp_path / "daemon.sock", tmp_path / "results")


def _alias(name: str, members: int = 1, **limits: int) -> dict[str, object]:
    return {
        "protocol": "openai",
        "api_endpoint": "chat_completions",
        "credentials": [
            {"api_url": f"https://{name}.test", "api_key_env": f"MEMBER_{n}", **limits}
            for n in range(1, members + 1)
        ],
    }


def _invocation(alias: str, model: str, **extra_body: str) -> dict[str, object]:
    return {"provider": alias, "model": model, "extra_body": extra_body}


def _stage_pools() -> dict[str, object]:
    return {s: {"providers": [_invocation("primary", s)]} for s in _STAGES}


def _scraped() -> httpx.Response:
    return httpx.Response(200, json={"success": True, "data": {"rawHtml": _RAW}})


async def test_fresh_fetch_completes_after_nested_llm_provider_failover(
    paths: RuntimePaths,
) -> None:
    pools = _stage_pools()
    pools.update(
        judge={"providers": [_invocation("primary", "strict", route="specific")]},
        providers=[_invocation("backup", "general", route="public")],
    )
    overrides = {
        "llm_providers": {"primary": _alias("primary", 2), "backup": _alias("backup")},
        "fetch_llm": pools,
        "retry": _RETRY,
    }
    calls: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if str(request.url) == _SEARCH:
            return _metadata()
        if str(request.url) == _SCRAPE:
            return _scraped()
        model = json.loads(request.content)["model"]
        if model == "strict":
            first = request.headers["Authorization"] == f"Bearer {_ENV['MEMBER_1']}"
            return httpx.Response(503 if first else 401)
        return _completion(request, _ACCEPT if model == "general" else None)

    async with _gateway(
        paths, httpx.MockTransport(respond), web=("firecrawl",), overrides=overrides, environ=_ENV
    ) as runtime:
        await _keyword(paths, "firecrawl")
        _assert_no_cached_body(runtime)
        assert [str(r.url) for r in calls] == [_SEARCH]
        argv = ["url-fetch", _TARGET]
        assert await _filtering_cli(paths, argv) == (0, _CLEAN + "\n", "")
        row = runtime.store.get(normalize_url(_TARGET))
        assert row is not None and (row.status, row.raw_content, row.content) == (
            URLStatus.READY,
            _RAW,
            _CLEAN,
        )
        assert [str(r.url) for r in calls[:2]] == [_SEARCH, _SCRAPE]
        chat = calls[2:]
        assert all(r.url.path == "/v1/chat/completions" for r in chat)
        payloads = [json.loads(r.content) for r in chat]
        assert [(r.url.host, p["model"]) for r, p in zip(chat, payloads, strict=True)] == [
            ("primary.test", "strict"),
            ("primary.test", "strict"),
            ("primary.test", "strict"),
            ("backup.test", "general"),
            ("primary.test", "content_clean"),
            ("primary.test", "safety"),
        ]
        assert [r.headers["Authorization"] for r in chat[:4]] == [
            f"Bearer {_ENV[name]}" for name in ("MEMBER_1", "MEMBER_1", "MEMBER_2", "MEMBER_1")
        ]
        messages = payloads[0]["messages"]
        assert messages[-1] == {"role": "user", "content": f"Candidate content:\n{_RAW}"}
        assert all(p["messages"] == messages for p in payloads[:4])
        assert [p.get("route") for p in payloads] == ["specific"] * 3 + ["public", None, None]
        assert await _filtering_cli(paths, argv) == (0, _CLEAN + "\n", "")
        assert len(calls) == 8


def _metadata_urls(*urls: str) -> httpx.Response:
    rows = [{"url": url, "title": "Article", "description": "Abstract"} for url in urls]
    return httpx.Response(200, json={"success": True, "data": {"web": rows}})


async def test_search_holding_shared_quota_sends_judge_to_public_until_release(
    paths: RuntimePaths,
) -> None:
    first, second = (f"{_TARGET}/{i}" for i in (1, 2))
    entered, release = asyncio.Event(), asyncio.Event()
    models: list[str] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        if str(request.url) == _SEARCH:
            return _metadata_urls(first, second)
        if str(request.url) == _SCRAPE:
            return httpx.Response(200, json={"success": True, "data": {"markdown": "Article"}})
        model = json.loads(request.content)["model"]
        models.append(model)
        if model == "lookup":
            entered.set()
            await release.wait()
            return _completion(request, web_markdown())
        return _completion(request, _ACCEPT)

    overrides = {
        "llm_providers": {
            "primary": _alias("primary", max_concurrency=1),
            "backup": _alias("backup"),
        },
        "search_llm": {"providers": [_invocation("primary", "lookup")]},
        "fetch_llm": {
            "judge": {"providers": [_invocation("primary", "strict")]},
            "safety": {"providers": [_invocation("backup", "safety")]},
            "providers": [_invocation("backup", "general")],
        },
    }
    async with _gateway(
        paths, httpx.MockTransport(respond), web=("firecrawl",), overrides=overrides, environ=_ENV
    ) as runtime:
        _successful_path(await _filtering_cli(paths, ["keyword-search", "articles"]))
        search = asyncio.create_task(
            _filtering_cli(paths, ["llm-search", "find", "--scope", "web"])
        )
        try:
            await asyncio.wait_for(entered.wait(), 2)
            primary = runtime.llm_clients["primary"]
            assert isinstance(primary, PooledLLMClient)
            assert await primary.try_reserve() is None
            assert await _filtering_cli(paths, ["url-fetch", first]) == (0, "Article\n", "")
            assert models == ["lookup", "general", "safety"]
        finally:
            release.set()
            outcome = await search
        path = _successful_path(outcome)
        assert json.loads(path.read_text())["abstract"] == "Agent result"
        assert await _filtering_cli(paths, ["url-fetch", second]) == (0, "Article\n", "")
        assert models == ["lookup", "general", "safety", "strict", "safety"]


@pytest.mark.parametrize("stage", ["judge", "safety"])
async def test_invalid_decision_changes_invocation_then_valid_refusal_ends_selection(
    paths: RuntimePaths,
    stage: str,
) -> None:
    pools = _stage_pools()
    pools[stage] = {"providers": [_invocation("primary", "strict")]}
    pools.update(
        provider_strategy="fill_first",
        providers=[
            _invocation("backup", "refuser"),
            _invocation("backup", "last"),
        ],
    )
    overrides = {
        "llm_providers": {"primary": _alias("primary", 2), "backup": _alias("backup")},
        "fetch_llm": pools,
        "retry": _RETRY,
    }
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if str(request.url) == _SEARCH:
            return _metadata()
        if str(request.url) == _SCRAPE:
            calls.append("firecrawl")
            return _scraped()
        if request.url.host == "jina.test":
            calls.append("jina")
            return httpx.Response(200, text="Replacement page")
        payload = json.loads(request.content)
        model = payload["model"]
        calls.append(model)
        if model == "strict":
            recovered = "Replacement page" in payload["messages"][-1]["content"]
            return _completion(request, _ACCEPT if recovered else '{"ok":"invalid"}')
        if model == "refuser":
            return _completion(request, '{"ok":false}')
        return _completion(request, _ACCEPT if model == "last" else None)

    async with _gateway(
        paths,
        httpx.MockTransport(respond),
        web=("firecrawl", "jina"),
        web_options={
            "jina": {"enable_search": False, "credentials": [{"api_url": "https://jina.test"}]}
        },
        fetch_order=["firecrawl", "jina"],
        overrides=overrides,
        environ=_ENV,
    ) as runtime:
        await _keyword(paths, "firecrawl")
        argv = ["url-fetch", _TARGET]
        if stage == "judge":
            outcome = (0, "Replacement page\n", "")
            expected = ["firecrawl", "strict", "refuser", "jina", "strict", "safety"]
            status = URLStatus.READY
        else:
            outcome = (0, UNAVAILABLE_MESSAGE + "\n", "")
            expected = ["firecrawl", "judge", "content_clean", "strict", "refuser"]
            status = URLStatus.UNAVAILABLE
        assert await _filtering_cli(paths, argv) == outcome
        row = runtime.store.get(normalize_url(_TARGET))
        assert row is not None and row.status is status
        assert await _filtering_cli(paths, argv) == outcome
        assert calls == expected


@pytest.mark.parametrize(
    ("stage", "cached", "status", "raw", "content", "before", "resume"),
    [
        ("judge", True, URLStatus.NEED_JUDGE, _RAW, "", [], ["judge", "content_clean", "safety"]),
        (
            "judge",
            False,
            URLStatus.NEED_FETCH,
            "",
            "",
            ["firecrawl"],
            ["firecrawl", "judge", "content_clean", "safety"],
        ),
        (
            "content_clean",
            False,
            URLStatus.NEED_CLEAN,
            _RAW,
            "",
            ["firecrawl", "judge"],
            ["content_clean", "safety"],
        ),
        (
            "safety",
            False,
            URLStatus.NEED_SAFETY,
            _RAW,
            _CLEAN,
            ["firecrawl", "judge", "content_clean"],
            ["safety"],
        ),
        (
            "focus_summary",
            False,
            URLStatus.READY,
            _RAW,
            _CLEAN,
            ["firecrawl", "judge", "content_clean", "safety"],
            ["focus_summary"],
        ),
    ],
    ids=["cached-judge", "fresh-judge", "content-clean", "safety", "focus-summary"],
)
async def test_exhaustion_preserves_url_snapshot_and_resumes_at_failed_stage(
    paths: RuntimePaths,
    stage: str,
    cached: bool,
    status: URLStatus,
    raw: str,
    content: str,
    before: list[str],
    resume: list[str],
) -> None:
    pools = _stage_pools()
    pools["providers"] = [_invocation("backup", "alternate")]
    overrides = {
        "llm_providers": {"primary": _alias("primary"), "backup": _alias("backup")},
        "fetch_llm": pools,
    }
    calls: list[str] = []
    healthy = False

    def respond(request: httpx.Request) -> httpx.Response:
        if str(request.url) == _SEARCH:
            return _metadata()
        if request.url.host == "tavily.test" and request.url.path == "/search":
            row = {"url": _TARGET, "content": "Abstract", "raw_content": _RAW}
            return httpx.Response(200, json={"results": [row]})
        if str(request.url) == _SCRAPE:
            calls.append("firecrawl")
            return _scraped()
        if request.url.host == "tavily.test":
            calls.append("tavily-fetch")
            return httpx.Response(503)
        model = json.loads(request.content)["model"]
        calls.append(model)
        if not healthy and model in {stage, "alternate"}:
            return httpx.Response(401, json={"error": {"message": "private upstream sentinel"}})
        return _completion(request, _ACCEPT if model == "alternate" else None)

    async with _gateway(
        paths,
        httpx.MockTransport(respond),
        web=("firecrawl", "tavily"),
        fetch_order=["firecrawl", "tavily"],
        overrides=overrides,
        environ=_ENV,
    ) as runtime:
        await _keyword(paths, "tavily" if cached else "firecrawl")
        focus = "private focus sentinel" if stage == "focus_summary" else None
        response = await asyncio.wait_for(
            send_request(paths.socket_file, URLFetchRequest(url=_TARGET, focus=focus)), 2
        )
        assert isinstance(response, ErrorResponse)
        if stage == "judge" and not cached:
            assert response == ErrorResponse(
                ErrorCode.ALL_PROVIDERS_FAILED, "backup/llm: HTTP status 401"
            )
        else:
            message = {
                "judge": "Judge",
                "content_clean": "Content-clean",
                "safety": "Safety",
                "focus_summary": "Focus-summary",
            }[stage]
            assert response == ErrorResponse(
                ErrorCode.LLM_STAGE_FAILED, f"{message} LLM stage failed"
            )
        row = runtime.store.get(normalize_url(_TARGET))
        assert row is not None and (row.status, row.raw_content, row.content) == (
            status,
            raw,
            content,
        )
        assert calls == [*before, stage, "alternate"]

        healthy = True
        argv = ["url-fetch", _TARGET, *([focus] if focus else [])]
        expected = "Focused summary" if focus else _CLEAN
        assert await _filtering_cli(paths, argv) == (0, expected + "\n", "")
        assert await _filtering_cli(paths, ["url-fetch", _TARGET]) == (0, _CLEAN + "\n", "")
        assert calls == [*before, stage, "alternate", *resume]
        ready = runtime.store.get(normalize_url(_TARGET))
        assert ready is not None and (ready.status, ready.raw_content, ready.content) == (
            URLStatus.READY,
            _RAW,
            _CLEAN,
        )


async def test_parallel_search_preserves_duplicates_filters_and_fetch_public_order(
    paths: RuntimePaths,
) -> None:
    labels = ["one", "two", "other", "failed"]
    urls = [f"{_TARGET}/{i}" for i in (1, 2)]
    entered = asyncio.Event()
    release = {label: asyncio.Event() for label in labels}
    finished = {label: asyncio.Event() for label in labels}
    calls: list[tuple[str, str, str]] = []
    fetch_calls: list[str] = []
    search_rows = [
        _invocation("primary", "lookup", variant="one"),
        _invocation("primary", "lookup", variant="two"),
        _invocation("primary", "other", variant="other"),
        _invocation("backup", "lookup", variant="failed"),
    ]
    overrides = {
        "llm_providers": {name: _alias(name) for name in ("primary", "backup", "fetchonly")},
        "search_llm": {"providers": search_rows},
        "fetch_llm": {
            "providers": [
                _invocation("primary", "lookup"),
                _invocation("backup", "lookup"),
                _invocation("fetchonly", "third"),
            ],
            "safety": {"providers": [_invocation("fetchonly", "safety")]},
        },
    }

    async def respond(request: httpx.Request) -> httpx.Response:
        if str(request.url) == _SEARCH:
            return _metadata_urls(*urls)
        if str(request.url) == _SCRAPE:
            fetch_calls.append(json.loads(request.content)["url"])
            return httpx.Response(200, json={"success": True, "data": {"markdown": "Page"}})
        payload = json.loads(request.content)
        alias = request.url.host.removesuffix(".test")
        model = payload["model"]
        label = payload.get("variant", "fetch")
        calls.append((alias, model, label))
        if label == "fetch":
            return _completion(request, _ACCEPT)
        if len(calls) == len(labels):
            entered.set()
        await release[label].wait()
        finished[label].set()
        if label == "failed":
            return httpx.Response(401)
        return _completion(request, web_markdown(f"https://result.test/{label}", label))

    async with _gateway(
        paths, httpx.MockTransport(respond), web=("firecrawl",), overrides=overrides, environ=_ENV
    ):
        base = ["llm-search", "find", "--scope", "web"]
        search = asyncio.create_task(_filtering_cli(paths, base))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            for label in reversed(labels):
                release[label].set()
                await asyncio.wait_for(finished[label].wait(), 2)
        finally:
            for gate in release.values():
                gate.set()
            outcome = await search
        path = _successful_path(outcome)
        assert sorted(calls) == sorted(
            [
                ("primary", "lookup", "one"),
                ("primary", "lookup", "two"),
                ("primary", "other", "other"),
                ("backup", "lookup", "failed"),
            ]
        )
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        assert rows == [
            {"url": f"https://result.test/{label}", "abstract": label} for label in labels[:3]
        ]
        assert not fetch_calls

        _successful_path(await _filtering_cli(paths, ["keyword-search", "articles"]))
        assert await _filtering_cli(paths, ["url-fetch", urls[0]]) == (0, "Page\n", "")
        assert calls[4:] == [("primary", "lookup", "fetch"), ("fetchonly", "safety", "fetch")]
        filtered = _successful_path(
            await _filtering_cli(paths, [*base, "--provider", "primary", "--model", "lookup"])
        )
        assert sorted(calls[6:]) == [("primary", "lookup", "one"), ("primary", "lookup", "two")]
        assert [json.loads(line) for line in filtered.read_text().splitlines()] == rows[:2]
        assert fetch_calls == urls[:1]
        assert await _filtering_cli(paths, ["url-fetch", urls[1]]) == (0, "Page\n", "")
        assert calls[8:] == [("backup", "lookup", "fetch"), ("fetchonly", "safety", "fetch")]
        assert fetch_calls == urls


async def test_cancelled_fetch_joins_both_observers_and_releases_active_lease(
    paths: RuntimePaths,
    caplog: pytest.LogCaptureFixture,
) -> None:
    urls = [f"{_TARGET}/{i}" for i in (1, 2)]
    entered, exited, both_waiting = asyncio.Event(), asyncio.Event(), asyncio.Event()
    observers: dict[str, asyncio.Task[object]] = {}
    calls: list[str] = []

    def observe_wait(record: logging.LogRecord) -> bool:
        if getattr(record, "gateway_event", None) == "credential_waiting":
            fields = getattr(record, "gateway_fields", {})
            task = asyncio.current_task()
            if fields["namespace"] == "llm" and task is not None:
                observers[fields["provider"]] = task
                if observers.keys() == {"primary", "backup"}:
                    both_waiting.set()
        return True

    async def respond(request: httpx.Request) -> httpx.Response:
        if request.url.host == "tavily.test":
            assert request.url.path == "/search"
            rows = [{"url": url, "content": "Abstract", "raw_content": _RAW} for url in urls]
            return httpx.Response(200, json={"results": rows})
        model = json.loads(request.content)["model"]
        calls.append(model)
        if model == "judge" and not entered.is_set():
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                exited.set()
        return _completion(request, _ACCEPT if model == "alternate" else None)

    pools = _stage_pools()
    pools["providers"] = [_invocation("backup", "alternate")]
    overrides = {
        "llm_providers": {name: _alias(name, max_concurrency=1) for name in ("primary", "backup")},
        "fetch_llm": pools,
    }
    caplog.set_level(logging.DEBUG, logger="agent_search_gateway.credential_pool")
    async with _gateway(
        paths, httpx.MockTransport(respond), web=("tavily",), overrides=overrides, environ=_ENV
    ) as runtime:
        _successful_path(await _filtering_cli(paths, ["keyword-search", "articles"]))
        backup = runtime.llm_clients["backup"]
        assert isinstance(backup, PooledLLMClient)
        held = await backup.try_reserve()
        assert held is not None
        tasks: list[asyncio.Task[str]] = []
        caplog.handler.addFilter(observe_wait)
        try:
            leader = asyncio.create_task(runtime.fetch_orchestrator.url_fetch(urls[0]))
            tasks.append(leader)
            await asyncio.wait_for(entered.wait(), 2)
            waiting = asyncio.create_task(runtime.fetch_orchestrator.url_fetch(urls[1]))
            tasks.append(waiting)
            await asyncio.wait_for(both_waiting.wait(), 2)
            assert len(set(observers.values())) == 2
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(waiting, 2)
            assert all(observer.cancelled() for observer in observers.values())
            assert calls == ["judge"] and not leader.done()

            await held.release()
            leader.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(leader, 2)
            assert exited.is_set() and calls == ["judge"]
        finally:
            caplog.handler.removeFilter(observe_wait)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await held.release()
        for alias in ("primary", "backup"):
            client = runtime.llm_clients[alias]
            assert isinstance(client, PooledLLMClient)
            reservation = await client.try_reserve()
            assert reservation is not None
            await reservation.release()
        for url in urls:
            row = runtime.store.get(normalize_url(url))
            assert row is not None and (row.status, row.raw_content) == (URLStatus.NEED_JUDGE, _RAW)
            assert await _filtering_cli(paths, ["url-fetch", url]) == (0, _CLEAN + "\n", "")
        assert calls == [
            "judge",
            "judge",
            "content_clean",
            "safety",
            "judge",
            "content_clean",
            "safety",
        ]


async def test_interleaved_judge_logs_identify_each_request_and_hide_payloads(
    paths: RuntimePaths,
    caplog: pytest.LogCaptureFixture,
) -> None:
    urls = [
        str(
            httpx.URL(f"https://article.test/{i}", params={"token": "private-query"}).copy_with(
                username="reader",
                password="private-userinfo",
            )
        )
        for i in (1, 2)
    ]
    entered, release = asyncio.Event(), asyncio.Event()
    request_ids: dict[str, str] = {}
    pools = _stage_pools()
    pools.update(
        judge={
            "providers": [
                _invocation("primary", "first", option="private-extra-body"),
                _invocation("secondary", "second"),
            ]
        },
        providers=[_invocation("backup", "last")],
    )
    overrides = {
        "llm_providers": {name: _alias(name) for name in ("primary", "secondary", "backup")},
        "fetch_llm": pools,
    }

    async def respond(request: httpx.Request) -> httpx.Response:
        if str(request.url) == _SEARCH:
            return _metadata_urls(*urls)
        payload = json.loads(request.content)
        if str(request.url) == _SCRAPE:
            url = payload["url"]
            rid = current_request_id()
            assert rid is not None and url in urls
            request_ids[url] = rid
            return httpx.Response(
                200, json={"success": True, "data": {"markdown": f"{_RAW} {urls.index(url)}"}}
            )
        model = payload["model"]
        first_page = payload["messages"][-1]["content"].endswith(f"{_RAW} 0")
        if model == "first" and first_page:
            entered.set()
            await release.wait()
        if model == "safety" or (model == "last" and first_page):
            return _completion(request, _ACCEPT)
        return httpx.Response(
            401, json={"error": {"code": "no_access", "details": "private-upstream-text"}}
        )

    logger = logging.getLogger("agent_search_gateway.scheduler")
    stream = StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(KeyValueFormatter(SecretRedactor([SecretValue(v) for v in _ENV.values()])))
    caplog.set_level(logging.DEBUG, logger=logger.name)
    logger.addHandler(handler)
    try:
        async with _gateway(
            paths,
            httpx.MockTransport(respond),
            web=("firecrawl",),
            overrides=overrides,
            environ=_ENV,
        ):
            _successful_path(await _filtering_cli(paths, ["keyword-search", "articles"]))
            first = asyncio.create_task(_filtering_cli(paths, ["url-fetch", urls[0]]))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                failed = await _filtering_cli(paths, ["url-fetch", urls[1]])
                assert failed == (1, "", "backup/llm: HTTP status 401\n")
            finally:
                release.set()
                outcome = await first
            assert outcome == (0, f"{_RAW} 0\n", "")
    finally:
        logger.removeHandler(handler)
        handler.close()

    assert request_ids[urls[0]] != request_ids[urls[1]]
    formatted = stream.getvalue()
    for private in (
        *_ENV.values(),
        "private-userinfo",
        "private-query",
        _RAW,
        "Decide whether the supplied text",
        "private-extra-body",
        "private-upstream-text",
    ):
        assert private not in formatted + failed[2]
    events = [
        dict(field.split("=", 1) for field in shlex.split(line)[1:])
        for line in formatted.splitlines()
    ]
    judge = [e for e in events if e.get("stage") == "judge" and e["event"].startswith("llm_")]
    first_id, second_id = (request_ids[url] for url in urls)
    assert [
        (e["request"], e["event"], e["provider"], e["model"], e["pool_tier"]) for e in judge
    ] == [
        (first_id, "llm_stage_started", "primary", "first", "stage"),
        (second_id, "llm_stage_started", "secondary", "second", "stage"),
        (second_id, "llm_invocation_failed", "secondary", "second", "stage"),
        (second_id, "llm_stage_started", "primary", "first", "stage"),
        (second_id, "llm_invocation_failed", "primary", "first", "stage"),
        (second_id, "llm_stage_started", "backup", "last", "public"),
        (second_id, "llm_invocation_failed", "backup", "last", "public"),
        (second_id, "llm_stage_failed", "backup", "last", "public"),
        (first_id, "llm_invocation_failed", "primary", "first", "stage"),
        (first_id, "llm_stage_started", "secondary", "second", "stage"),
        (first_id, "llm_invocation_failed", "secondary", "second", "stage"),
        (first_id, "llm_stage_started", "backup", "last", "public"),
        (first_id, "llm_stage_completed", "backup", "last", "public"),
    ]
    [dependency] = [e for e in events if e.get("failed_stage") == "judge"]
    assert (
        dependency["request"],
        dependency["provider"],
        dependency["dependency"],
        dependency["url"],
    ) == (
        second_id,
        "firecrawl",
        "fetch_llm.judge",
        "https://article.test/2",
    )


@pytest.mark.parametrize(
    ("table", "removed"),
    [
        ("global_default_llm", "global_default_llm"),
        ("fetch_llm", "fetch_llm.provider"),
        ("fetch_llm.judge", "fetch_llm.judge.provider"),
    ],
)
async def test_legacy_disk_config_is_rejected_by_doctor_and_daemon_before_binding(
    paths: RuntimePaths,
    monkeypatch: pytest.MonkeyPatch,
    table: str,
    removed: str,
) -> None:
    write_valid_config(paths.config_file)
    with paths.config_file.open("a") as out:
        out.write(f"\n[{table}]\nprovider = 'primary'\nmodel = 'private-old-value'\n")
    original = paths.config_file.read_bytes()
    env = {environment_name(): "private-credential-value"}
    monkeypatch.setenv(environment_name(), env[environment_name()])
    code, stdout, stderr = await _filtering_cli(paths, ["doctor"])
    assert (code, stderr) == (1, "")
    assert "[fail] configuration invalid" in stdout and "[info] daemon not running" in stdout
    assert paths.config_file.read_bytes() == original
    assert not paths.socket_file.exists() and not paths.results_dir.exists()
    assert not paths.logs_dir.exists()
    daemon = ForegroundDaemon(paths, environ=env)
    with pytest.raises(ConfigFailure) as failure:
        await asyncio.wait_for(daemon.start(), 2)
    assert failure.value.code is ErrorCode.CONFIG_ERROR
    assert not daemon.ready.is_set() and not paths.socket_file.exists()
    assert paths.config_file.read_bytes() == original
    for diagnostic in (stdout, failure.value.message):
        assert removed + " was removed" in diagnostic
        assert "README.md#fetch-llm-configuration-migration" in diagnostic
        assert (
            "private-old-value" not in diagnostic and "private-credential-value" not in diagnostic
        )


@pytest.mark.parametrize("public", [True, False], ids=["single-public", "independent-stages"])
async def test_migrated_disk_config_runs_every_fetch_stage(
    paths: RuntimePaths,
    monkeypatch: pytest.MonkeyPatch,
    public: bool,
) -> None:
    write_valid_config(paths.config_file)
    document = paths.config_file.read_text()
    if not public:
        aliases, marker, _ = document.partition("[[fetch_llm.providers]]")
        assert marker
        document = aliases + "\n".join(
            f'[[fetch_llm.{stage}.providers]]\nprovider = "primary"\nmodel = "{stage}"\n'
            for stage in _STAGES
        )
    document += """
[[llm_providers.primary.credentials]]
api_url = "https://llm-two.test"
api_key_env = "MEMBER_2"

[llm_providers.searchonly]
protocol = "openai"
api_endpoint = "chat_completions"
[[llm_providers.searchonly.credentials]]
api_url = "https://searchonly.test"
api_key_env = "MEMBER_1"

[[search_llm.providers]]
provider = "searchonly"
model = "lookup"

[web_providers.firecrawl]
enable_search = true
enable_fetch = true
[[web_providers.firecrawl.credentials]]
api_url = "https://firecrawl.test"
api_key_env = "MEMBER_1"
"""
    paths.config_file.write_text(document)
    env = {environment_name(): "offline-key-original", **_ENV}
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    code, stdout, stderr = await _filtering_cli(paths, ["doctor"])
    assert (code, stderr) == (0, "")
    for label in ("primary.credentials[0]", "primary.credentials[1]", "searchonly.credentials[0]"):
        assert f"llm_providers.{label}: configuration valid" in stdout
    assert all(value not in stdout for value in env.values())

    calls: list[tuple[str, str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if str(request.url) == _SEARCH:
            return _metadata()
        if str(request.url) == _SCRAPE:
            return _scraped()
        payload = json.loads(request.content)
        model = payload["model"]
        calls.append((request.url.host, model))
        if model == "lookup":
            return _completion(request, web_markdown())
        user_content = payload["messages"][-1]["content"]
        if user_content == _RAW:
            return _completion(request, _CLEAN)
        if user_content.startswith("Focus:"):
            return _completion(request, "Focused summary")
        assert user_content in (f"Candidate content:\n{_RAW}", f"Final content:\n{_CLEAN}")
        return _completion(request, _ACCEPT)

    async with _gateway(
        paths, httpx.MockTransport(respond), overrides=load_toml(paths.config_file), environ=env
    ) as runtime:
        assert set(runtime.llm_clients) == {"primary", "searchonly"}
        await _keyword(paths, "firecrawl")
        assert await _filtering_cli(paths, ["url-fetch", _TARGET, "topic"]) == (
            0,
            "Focused summary\n",
            "",
        )
        assert await _filtering_cli(paths, ["url-fetch", _TARGET]) == (0, _CLEAN + "\n", "")
        lookup = _successful_path(
            await _filtering_cli(paths, ["llm-search", "find", "--scope", "web"])
        )
        assert json.loads(lookup.read_text())["abstract"] == "Agent result"
    hosts = ["llm.example.test", "llm-two.test"] * 2
    models = ["test-model"] * 4 if public else list(_STAGES)
    assert calls == [*zip(hosts, models, strict=True), ("searchonly.test", "lookup")]
    assert paths.config_file.read_text() == document
