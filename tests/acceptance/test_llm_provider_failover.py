"""LLM invocation failover through the offline Runtime, daemon socket and CLI."""

import asyncio
import json
import logging
import shlex
from collections.abc import Callable
from functools import partial
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import pytest

from agent_search_gateway.config import load_toml
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.requests import SearchEntry, SearchRequest, URLFetchRequest
from agent_search_gateway.contracts.results import ErrorResponse
from agent_search_gateway.daemon.protocol import send_request
from agent_search_gateway.daemon.server import ForegroundDaemon
from agent_search_gateway.errors import UNAVAILABLE_MESSAGE, ConfigFailure, ErrorCode, InputFailure
from agent_search_gateway.input_limits import TRUNCATION_MARKER
from agent_search_gateway.llm.prompts import (
    content_clean_messages,
    fetch_content_messages,
    focus_summary_messages,
    judge_messages,
    llm_search_messages,
    safety_messages,
)
from agent_search_gateway.observability import KeyValueFormatter, SecretRedactor, SecretValue
from agent_search_gateway.observability.request_ids import current_request_id
from agent_search_gateway.providers.llm.openai_responses import OpenAIResponsesClient
from agent_search_gateway.providers.llm.pooled import PooledLLMClient
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.storage.url_store import URLStatus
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
from tests.doctor._support import environment_name, write_instance_config
from tests.support.agent_cli import write_fake_cli
from tests.support.agent_search import web_markdown
from tests.support.controlled import ControlledProvider
from tests.support.http import llm_text_response
from tests.support.mixed_llm import ENDPOINTS as _ENDPOINTS
from tests.support.mixed_llm import mixed_instance, mixed_runtime, mixed_toml, wire_bytes
from tests.support.unified_quotas import QuotaClock, quota_runtime
from tests.support.unified_search import (
    LATE_LAST,
    PAPER,
    PAPER_ROW,
    UNION,
    A,
    B,
    C,
    D,
    cli,
    frame,
    unified_gateway,
)

_STAGES = ("judge", "content_clean", "safety", "focus_summary")
_RAW = "<article>Offline raw body sentinel</article>"
_ACCEPT = '{"ok":true}'
_CLEAN = "Clean article"
_RETRY = {"max_attempts": 2, "base_delay_seconds": 0.001, "max_delay_seconds": 0.001}
_ENV = {
    "MEMBER_1": "offline-key-first",
    "MEMBER_2": "offline-key-second",
    "BACKUP_KEY": "offline-backup",
}


@pytest.fixture
def paths(tmp_path: Path) -> RuntimePaths:
    return RuntimePaths(tmp_path / "config.toml", tmp_path / "daemon.sock", tmp_path / "results")


@pytest.mark.parametrize("reverse_rows", [False, True])
@pytest.mark.parametrize("reverse_calls", [False, True])
async def test_one_alias_routes_four_pairs_with_one_rotation(
    tmp_path: Path, reverse_rows: bool, reverse_calls: bool
) -> None:
    rows = tuple(reversed(_ENDPOINTS)) if reverse_rows else tuple(_ENDPOINTS)
    endpoints = tuple(reversed(_ENDPOINTS)) if reverse_calls else tuple(_ENDPOINTS)

    query = "version=v1&route=a%2Fb&route="
    queries: list[bytes] = []
    toml = mixed_toml(rows).replace("https://a.test", f"https://a.test/?{query}")
    toml = toml.replace("https://b.test", f"https://b.test?{query}#section")

    def respond(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        queries.append(request.url.query)
        reply = web_markdown(f"https://example.test/{model}", model + " result")
        return llm_text_response(request, reply)

    async with mixed_runtime(tmp_path, toml, respond) as (runtime, calls):
        for index, endpoint in enumerate(endpoints):
            name = f"web-{endpoint}"
            question = f"Find {endpoint}"
            search = SearchRequest(question=question, providers={"mixed": (SearchEntry(name),)})
            path = await runtime.search_orchestrator.search(search, request_id=f"{index:08d}")
            assert json.loads(Path(path).read_text()) == {
                "type": "web",
                "url": f"https://example.test/{name}",
                "abstract": name + " result",
            }
            assert len(calls) == index + 1
            calls[-1].check(endpoint, name, llm_search_messages(question))
    assert [call.member for call in calls] == ["A", "B", "A", "B"]
    assert queries == [query.encode()] * 4


@pytest.mark.parametrize(
    ("sibling", "endpoint", "model", "options"),
    [
        ("web-chat_completions", "chat_completions", "web-chat_completions", {}),
        ("web-messages", "messages", "web-messages", {}),
        ("web-interactions", "interactions", "web-interactions", {}),
        ("other-model", "responses", "other-model", {}),
        ("other-default", "responses", "web-responses", {"temperature": 0.25}),
    ],
)
async def test_interleaved_mixed_search_keeps_each_invocation_private(
    tmp_path: Path, sibling: str, endpoint: str, model: str, options: dict[str, object]
) -> None:
    toml = (
        mixed_toml()
        + mixed_instance("other-model", "web", "responses")
        + mixed_instance(
            "other-default", "web", "responses", model="web-responses", options="temperature = 0.25"
        )
    )
    gate = ControlledProvider()
    labels = iter(("held", "sibling", "again"))

    async def respond(request: httpx.Request) -> httpx.Response:
        label = next(labels)
        reply = llm_text_response(request, web_markdown(f"https://example.test/{label}", label))
        return await gate.run(reply) if label == "held" else reply

    async with mixed_runtime(tmp_path, toml, respond) as (runtime, calls), asyncio.timeout(3):

        async def lookup(entry: SearchEntry, label: str, request_id: str) -> None:
            query = SearchRequest(question=label, providers={"mixed": (entry,)})
            path = await runtime.search_orchestrator.search(query, request_id=request_id)
            assert json.loads(Path(path).read_text())["abstract"] == label

        async with asyncio.TaskGroup() as group:
            held = SearchEntry("web-responses", {"temperature": 0.75})
            group.create_task(lookup(held, "held", "00000001"))
            await gate.entered.wait()
            await lookup(SearchEntry(sibling), "sibling", "00000002")
            gate.release.set()
        await lookup(SearchEntry("web-responses"), "again", "00000003")

    first, second, third = calls
    first.check("responses", "web-responses", llm_search_messages("held"), temperature=0.75)
    second.check(endpoint, model, llm_search_messages("sibling"), **options)
    third.check("responses", "web-responses", llm_search_messages("again"))


async def test_mixed_search_rejects_invalid_override_before_selecting_any_member(
    tmp_path: Path,
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return llm_text_response(request, web_markdown())

    async with mixed_runtime(tmp_path, mixed_toml(), respond) as (runtime, calls):
        search = runtime.search_orchestrator.search
        valid = SearchEntry("web-messages")
        invalid = SearchEntry("web-responses", {"model": "substitute"})
        batch = SearchRequest(question="query", providers={"mixed": (valid, invalid)})
        with pytest.raises(InputFailure) as failure:
            await search(batch, request_id="00000001")
        assert failure.value.code is ErrorCode.BAD_REQUEST
        assert not calls

        single = SearchRequest(question="query", providers={"mixed": (valid,)})
        await search(single, request_id="00000002")
        [only] = calls
        assert only.member == "A"
        only.check("messages", "web-messages", llm_search_messages("query"))


@pytest.mark.parametrize(
    ("failure", "attempts"),
    [
        ("refused", [(1, 1)]),
        ("timeout", [(1, 1), (1, 2)]),
        ("unparseable", [(1, 1), (2, 1)]),
    ],
)
async def test_mixed_member_retry_preserves_search_and_charges_each_send(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: str,
    attempts: list[tuple[int, int]],
) -> None:
    clock = QuotaClock(monkeypatch)
    # Protocol retries have their own sleep, separate from the HTTP executor's.
    monkeypatch.setattr(
        "agent_search_gateway.runtime.resources.OpenAIResponsesClient",
        partial(OpenAIResponsesClient, sleep=clock.sleep),
    )
    toml = (
        mixed_toml()
        .replace(
            "max_attempts = 1",
            "max_attempts = 2\nbase_delay_seconds = 1\nmax_delay_seconds = 1",
        )
        .replace("max_concurrency = 1", "max_concurrency = 1\nmin_interval_seconds = 3")
    )
    times: list[float] = []

    def respond(request: httpx.Request) -> httpx.Response:
        times.append(clock.now)
        if request.url.host == "a.test" and request.url.path == "/v1/responses":
            if failure == "timeout":
                raise httpx.ReadTimeout("no reply")
            if failure == "unparseable":
                return httpx.Response(200, json={"status": "completed", "output": []})
            assert failure == "refused"
            return httpx.Response(403)
        return llm_text_response(request, web_markdown())

    caplog.set_level(logging.DEBUG, logger="agent_search_gateway")
    async with mixed_runtime(tmp_path, toml, respond) as (runtime, calls), asyncio.timeout(3):
        search = runtime.search_orchestrator.search
        entry = SearchEntry("web-responses", {"temperature": 0.75})
        query = SearchRequest(question="find", providers={"mixed": (entry,)})
        async with asyncio.TaskGroup() as group:
            result = group.create_task(search(query, request_id="00000001"))
            if len(attempts) == 2:
                # Backoff ends before the quota permits a second physical attempt.
                await clock.wait_until_sleeping(1)
                await clock.advance_to(1)
                await clock.wait_until_sleeping(3)
                assert times == [0]
                await clock.advance_to(3)
        path = result.result()
        assert json.loads(Path(path).read_text())["abstract"] == "Agent result"
        assert [call.member for call in calls] == ["A"] * len(attempts) + ["B"]
        for call in calls:
            call.check("responses", "web-responses", llm_search_messages("find"), temperature=0.75)
        selected = [
            vars(record)["gateway_fields"]["credential_index"]
            for record in caplog.records
            if getattr(record, "gateway_event", None) == "credential_selected"
        ]
        assert selected == [0, 1]
        physical = [
            vars(record)["gateway_fields"]
            for record in caplog.records
            if getattr(record, "gateway_event", None) == "http_attempt_started"
        ]
        assert [(e["protocol_attempt"], e["attempt"]) for e in physical] == [*attempts, (1, 1)]
        assert {e["instance"] for e in physical} == {"web-responses"}

        sibling = SearchRequest(
            question="next", providers={"mixed": (SearchEntry("web-messages"),)}
        )
        next_slot = 3 * len(attempts)
        async with asyncio.TaskGroup() as group:
            group.create_task(search(sibling, request_id="00000002"))
            await clock.wait_until_sleeping(next_slot)
            await clock.advance_to(next_slot)
        assert times == ([0, 0, 3] if failure == "refused" else [0, 3, 3, 6])
        assert calls[-1].member == "A"
        calls[-1].check("messages", "web-messages", llm_search_messages("next"))
        assert not clock.sleepers


def _alias(
    name: str,
    members: int = 1,
    *,
    endpoint: str = "chat_completions",
    processing: tuple[str, ...] = (),
    defaults: dict[str, dict[str, object]] | None = None,
    search: tuple[dict[str, object], ...] = (),
    **limits: int,
) -> dict[str, object]:
    pair = {"protocol": _ENDPOINTS[endpoint][0], "endpoint": endpoint}
    instances = [{**pair, **item} for item in search]
    for model in processing:
        body = dict((defaults or {}).get(model, {}))
        if endpoint == "messages":
            body.setdefault("max_tokens", 64)
        instances.append(
            {
                **pair,
                "name": f"process-{model}",
                "model": model,
                "enabled": True,
                "interface": "processing",
                "extra_body": body,
            }
        )
    return {
        "instances": instances,
        "type": "llm",
        "credentials": [
            {
                "api_url": f"https://{name}.test",
                "api_key_env": "BACKUP_KEY" if name == "backup" else f"MEMBER_{n}",
                **limits,
            }
            for n in range(1, members + 1)
        ],
    }


def _reference(alias: str, model: str) -> dict[str, str]:
    return {"provider": alias, "instance": f"process-{model}"}


def _stage_pools() -> dict[str, object]:
    return {s: {"providers": [_reference("primary", s)]} for s in _STAGES}


def _scraped(raw: str = _RAW) -> httpx.Response:
    return httpx.Response(200, json={"success": True, "data": {"rawHtml": raw}})


def _wire_reply(request: httpx.Request, reply: str | None = None) -> httpx.Response:
    path = request.url.path
    if path == "/v1/chat/completions":
        return _completion(request, reply)
    if reply is None:
        reply = {
            "judge": _ACCEPT,
            "content_clean": _CLEAN,
            "safety": _ACCEPT,
            "focus_summary": "Focused summary",
        }[json.loads(request.content)["model"]]
    return llm_text_response(request, reply)


def _assert_wire(
    request: httpx.Request, endpoint: str, host: str, model: str, member: str = "MEMBER_1"
) -> None:
    _, path, header = _ENDPOINTS[endpoint]
    assert request.method == "POST"
    assert str(request.url) == f"https://{host}.test{path}"
    credential = _ENV["BACKUP_KEY" if host == "backup" else member]
    assert request.headers[header] == ("Bearer " if header == "authorization" else "") + credential
    assert {"authorization", "x-api-key", "x-goog-api-key"}.intersection(request.headers) == {
        header
    }
    assert json.loads(request.content)["model"] == model


async def test_mixed_protocol_fetch_runs_four_stages(paths: RuntimePaths) -> None:
    endpoints = ("responses", "messages", "interactions", "chat_completions")
    pairs = list(zip(_STAGES, endpoints, strict=True))
    overrides = {
        "providers": {ep: _alias(ep, endpoint=ep, processing=(stage,)) for stage, ep in pairs},
        "fetch_llm": {stage: {"providers": [_reference(ep, stage)]} for stage, ep in pairs},
    }
    calls: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if str(request.url) == _SEARCH:
            return _metadata()
        if str(request.url) == _SCRAPE:
            return _scraped()
        return _wire_reply(request)

    async with _gateway(
        paths, httpx.MockTransport(respond), web=("firecrawl",), overrides=overrides, environ=_ENV
    ) as runtime:
        await _keyword(paths, "firecrawl")
        _assert_no_cached_body(runtime)
        assert await _filtering_cli(paths, ["fetch", _TARGET, "topic"]) == (
            0,
            "Focused summary\n",
            "",
        )
        row = runtime.store.get(normalize_url(_TARGET))
        assert row is not None and (row.status, row.raw_content, row.content) == (
            URLStatus.READY,
            _RAW,
            _CLEAN,
        )
        assert [str(r.url) for r in calls[:2]] == [_SEARCH, _SCRAPE]
        for request, (stage, ep) in zip(calls[2:], pairs, strict=True):
            _assert_wire(request, ep, ep, stage)
        judge, clean, safety, focus = (json.loads(r.content) for r in calls[2:])
        assert judge == {
            "model": "judge",
            "instructions": judge_messages(_RAW)[0]["content"],
            "input": f"Candidate content:\n{_RAW}",
            "store": False,
        }
        assert clean == {
            "model": "content_clean",
            "system": content_clean_messages(_RAW)[0]["content"],
            "messages": [{"role": "user", "content": _RAW}],
            "max_tokens": 64,
        }
        assert safety == {
            "model": "safety",
            "system_instruction": safety_messages(_CLEAN)[0]["content"],
            "input": f"Final content:\n{_CLEAN}",
            "store": False,
        }
        assert focus == {
            "model": "focus_summary",
            "messages": list(focus_summary_messages(_CLEAN, "topic")),
        }
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, _CLEAN + "\n", "")
        assert len(calls) == 6


@pytest.mark.parametrize("stage", _STAGES)
async def test_same_provider_stage_fallback_prepares_original_for_new_pair(
    tmp_path: Path, stage: str
) -> None:
    focus = "细节"
    # Every character costs three bytes. Responses can retain exactly 80 + 20
    # characters, including the witness at the end of the head. Messages cannot.
    body = "文" * 78 + "证" + "中" * 80 + "尾" * 20
    raw, clean = "原" + body, "净" + body
    fitted = "文" * 78 + "证" + TRUNCATION_MARKER + "尾" * 20
    messages = {
        "judge": judge_messages("原" + fitted),
        "content_clean": content_clean_messages("原" + fitted),
        "safety": safety_messages("净" + fitted),
        "focus_summary": focus_summary_messages("净" + fitted, focus),
    }[stage]
    expected = wire_bytes("responses", "processor", messages)
    toml = (
        mixed_toml(())
        + mixed_instance("preferred", "processing", "messages")
        + f"""
[[fetch_llm.{stage}.providers]]
provider = "mixed"
instance = "preferred"
[input_limits]
llm_request_body_bytes = {len(expected)}
"""
    )
    replies = iter((_ACCEPT, clean, _ACCEPT, "Summary"))
    decision = stage in {"judge", "safety"}

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/messages":
            if decision:
                return llm_text_response(request, '{"ok":"true"}')
            return httpx.Response(401)
        return llm_text_response(request, next(replies))

    url = normalize_url(_TARGET)
    async with mixed_runtime(tmp_path, toml, respond) as (runtime, calls):
        [provider] = runtime.public_providers
        assert [row.name for row in provider.instances] == ["reader"]
        await runtime.store.admit_candidate(url, "Article", raw_content=raw)
        fetch = runtime.fetch_orchestrator.url_fetch
        assert await fetch(URLFetchRequest(url, focus)) == "Summary"
        assert await fetch(URLFetchRequest(url)) == clean

    # Invalid decisions switch instances immediately. HTTP failure first
    # exhausts both credentials with the same prepared Messages request.
    index = _STAGES.index(stage)
    attempts = 1 if decision else 2
    assert len(calls) == len(_STAGES) + attempts
    first = calls[index]
    assert first.path == "/v1/messages" and len(first.content) <= len(expected)
    sent = json.loads(first.content)["messages"][0]["content"]
    assert TRUNCATION_MARKER in sent and "证" not in sent
    if not decision:
        assert calls[index + 1].member != first.member
        assert calls[index + 1].content == first.content
    fallback = calls[index + attempts]
    fallback.check("responses", "processor", messages)
    assert fallback.content == expected


async def test_native_nested_llm_provider_failover_refits_original_page(
    paths: RuntimePaths,
) -> None:
    marker = "restored-by-public-candidate"
    raw = "<article>" + "a" * 480 + marker + "z" * 250 + "</article>"
    budget = 1150
    metadata = {"routing": "p" * 480}
    preferred = _alias(
        "first",
        endpoint="responses",
        processing=("strict",),
        defaults={"strict": {"metadata": metadata}},
    )
    preferred.update(
        credential_strategy="fill_first",
        credentials=[
            {"api_url": f"https://{host}.test", "api_key_env": f"MEMBER_{n}"}
            for n, host in enumerate(("first", "second"), 1)
        ],
    )
    pools = _stage_pools()
    pools["judge"] = {
        "provider_strategy": "fill_first",
        "providers": [_reference("preferred", "strict")],
    }
    pools.update(
        provider_strategy="fill_first",
        providers=[_reference("public", "backup")],
    )
    overrides = {
        "providers": {
            "primary": _alias("primary", processing=_STAGES[1:]),
            "preferred": preferred,
            "public": _alias("public", endpoint="messages", processing=("backup",)),
        },
        "fetch_llm": pools,
        "retry": _RETRY,
        "input_limits": {"llm_request_body_bytes": budget},
    }
    calls: list[httpx.Request] = []
    failures = iter(
        [httpx.Response(503), httpx.Response(200, json={}), httpx.Response(200, json={})]
    )

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if str(request.url) == _SEARCH:
            return _metadata()
        if str(request.url) == _SCRAPE:
            return _scraped(raw)
        if request.url.host == "first.test":
            return next(failures)
        if request.url.host == "second.test":
            return httpx.Response(401)
        return _wire_reply(request, _ACCEPT if request.url.host == "public.test" else None)

    async with _gateway(
        paths, httpx.MockTransport(respond), web=("firecrawl",), overrides=overrides, environ=_ENV
    ) as runtime:
        await _keyword(paths, "firecrawl")
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, _CLEAN + "\n", "")
        row = runtime.store.get(normalize_url(_TARGET))
        assert row is not None and (row.status, row.raw_content, row.content) == (
            URLStatus.READY,
            raw,
            _CLEAN,
        )
    assert [str(r.url) for r in calls[:2]] == [_SEARCH, _SCRAPE]
    assert len(calls) == 9
    for request in calls[2:5]:
        _assert_wire(request, "responses", "first", "strict")
    _assert_wire(calls[5], "responses", "second", "strict", "MEMBER_2")
    _assert_wire(calls[6], "messages", "public", "backup")
    _assert_wire(calls[7], "chat_completions", "primary", "content_clean")
    _assert_wire(calls[8], "chat_completions", "primary", "safety")
    assert all(r.content == calls[2].content for r in calls[2:6])
    assert all(len(r.content) <= budget for r in calls[2:])
    strict, public = json.loads(calls[2].content), json.loads(calls[6].content)
    assert strict["metadata"] == metadata
    assert TRUNCATION_MARKER in strict["input"] and marker not in strict["input"]
    assert public == {
        "model": "backup",
        "system": strict["instructions"],
        "messages": [{"role": "user", "content": f"Candidate content:\n{raw}"}],
        "max_tokens": 64,
    }


async def test_fresh_fetch_completes_after_nested_llm_provider_failover(
    paths: RuntimePaths,
) -> None:
    pools = _stage_pools()
    pools.update(
        judge={"providers": [_reference("primary", "strict")]},
        providers=[_reference("backup", "general")],
    )
    overrides = {
        "providers": {
            "primary": _alias(
                "primary",
                2,
                processing=("strict", *_STAGES[1:]),
                defaults={"strict": {"tag": "specific"}},
            ),
            "backup": _alias(
                "backup", processing=("general",), defaults={"general": {"tag": "public"}}
            ),
        },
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
        argv = ["fetch", _TARGET]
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
            f"Bearer {_ENV[name]}" for name in ("MEMBER_1", "MEMBER_1", "MEMBER_2", "BACKUP_KEY")
        ]
        messages = payloads[0]["messages"]
        assert messages[-1] == {"role": "user", "content": f"Candidate content:\n{_RAW}"}
        assert all(p["messages"] == messages for p in payloads[:4])
        assert [p.get("tag") for p in payloads] == ["specific"] * 3 + ["public", None, None]
        assert await _filtering_cli(paths, argv) == (0, _CLEAN + "\n", "")
        assert len(calls) == 8


def _metadata_urls(*urls: str) -> httpx.Response:
    rows = [{"url": url, "title": "Article", "description": "Abstract"} for url in urls]
    return httpx.Response(200, json={"success": True, "data": {"web": rows}})


_NATIVE_SEARCH_TOOLS = {
    "responses": [{"type": "web_search"}],
    "messages": [{"type": "web_search_20250305", "name": "web_search"}],
    "interactions": [{"type": "google_search"}],
}


@pytest.mark.parametrize("endpoint", ["responses", "messages", "interactions"])
@pytest.mark.parametrize("with_academic", [False, True])
async def test_mixed_protocol_search_selects_models_and_native_tools(
    paths: RuntimePaths, endpoint: str, with_academic: bool
) -> None:
    tools = _NATIVE_SEARCH_TOOLS[endpoint]
    pools = _stage_pools()
    default_options = {"max_tokens": 64} if endpoint == "messages" else {}
    overrides = {
        "providers": {
            "primary": _alias(
                "primary",
                endpoint=endpoint,
                processing=_STAGES,
                defaults={"judge": {"tools": tools}},
                search=tuple(
                    {
                        "interface": "web",
                        "name": name,
                        "enabled": True,
                        "model": name,
                        "extra_body": default_options,
                    }
                    for name in ("plain", "lookup")
                ),
            ),
            "chat": _alias(
                "chat",
                search=({"name": "web", "interface": "web", "enabled": True, "model": "lookup"},),
            ),
            "unpaywall": {
                "instances": [
                    {"name": "doi", "interface": "resolve", "endpoint": "doi", "enabled": True}
                ],
                "credentials": [{"api_url": "https://oa.test", "contact_email_env": "OA_EMAIL"}],
            },
        },
        "fetch_llm": pools,
    }
    calls: list[tuple[str, str]] = []
    resolved: list[str] = []
    queries: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.host == "crossref.test":
            assert request.method == "GET" and request.url.path == "/works"
            query = request.url.params["query"]
            queries.append(query)
            titles = {"find studies": ["beta", "alpha"], "find followup": ["gamma"]}[query]
            items = [
                {"DOI": f"10.1000/{title}", "title": [title], "URL": f"https://papers.test/{title}"}
                for title in titles
            ]
            return httpx.Response(200, json={"message": {"items": items}})
        if request.url.host == "oa.test":
            assert request.method == "GET"
            doi = request.url.path.removeprefix("/")
            resolved.append(doi)
            return httpx.Response(
                200,
                json={
                    "is_oa": True,
                    "oa_status": "green",
                    "best_oa_location": {
                        "url_for_pdf": f"https://oa.test/{doi}.pdf",
                        "license": "cc-by",
                    },
                },
            )
        alias = request.url.host.removesuffix(".test")
        payload = json.loads(request.content)
        model = payload["model"]
        _assert_wire(request, endpoint if alias == "primary" else "chat_completions", alias, model)
        assert "## Result" in request.content.decode()
        assert "## Paper" not in request.content.decode()
        assert question in request.content.decode()
        if endpoint == "messages" and alias == "primary":
            assert payload["max_tokens"] == 64
        if alias == "primary" and model == "lookup":
            assert payload["tools"] == tools
        else:
            assert "tools" not in payload
        calls.append((alias, model))
        label = f"{alias}-{model}"
        url = f"https://result.test/{label}"
        return _wire_reply(request, web_markdown(url, label))

    async with _gateway(
        paths,
        httpx.MockTransport(respond),
        academic={
            "crossref": {
                "instances": [
                    {
                        "interface": "academic",
                        "endpoint": "works",
                        "name": "academic",
                        "enabled": True,
                    }
                ],
                "credentials": [{"api_url": "https://crossref.test"}],
            }
        },
        overrides=overrides,
        environ={**_ENV, "OA_EMAIL": "test@example.org"},
    ):
        lookup: dict[str, object] = {
            "primary": [{"instance": "lookup", "extra_body": {"tools": tools}}],
            "chat": [{"instance": "web"}],
        }
        plain: dict[str, object] = {"primary": [{"instance": "plain"}]}
        for selection, expected, query, titles in [
            (lookup, [("primary", "lookup"), ("chat", "lookup")], "studies", ["beta", "alpha"]),
            (plain, [("primary", "plain")], "followup", ["gamma"]),
        ]:
            calls.clear()
            resolved.clear()
            queries.clear()
            providers: dict[str, object] = dict(selection)
            if with_academic:
                providers["crossref"] = [{"instance": "academic"}]
            question = f"find {query}"
            argv = ["search", "--question", question]
            path = _successful_path(
                await _filtering_cli(paths, [*argv, "--providers", json.dumps(providers)])
            )
            assert sorted(calls) == sorted(expected)
            rows = [json.loads(line) for line in path.read_text().splitlines()]
            labels = [f"{alias}-{model}" for alias, model in expected]
            assert rows[: len(labels)] == [
                {"type": "web", "url": f"https://result.test/{label}", "abstract": label}
                for label in labels
            ]
            papers = rows[len(labels) :]
            assert queries == ([question] if with_academic else [])
            if not with_academic:
                assert not resolved and not papers
                continue
            assert sorted(resolved) == sorted(f"10.1000/{title}" for title in titles)
            assert [row["title"] for row in papers] == titles
            for row in papers:
                title = row["title"]
                doi = f"10.1000/{title}"
                assert row["type"] == "paper"
                assert row["sources"] == ["crossref"]
                assert row["url"] == f"https://papers.test/{title}"
                assert row["identifiers"]["doi"] == doi
                assert row["pdf_url"] == f"https://oa.test/{doi}.pdf"
                assert row["is_open_access"] is True
                assert (row["oa_status"], row["license"]) == ("green", "cc-by")


@pytest.mark.parametrize(
    "native_model,expected_reason",
    [("malformed", "invalid_markdown"), ("oversized", "input_budget_unfit")],
)
@pytest.mark.parametrize("frontend", ["cli", "mcp"])
async def test_mixed_protocol_search_isolates_parser_and_preflight_failures(
    paths: RuntimePaths,
    frontend: str,
    native_model: str,
    expected_reason: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A fixed native option cannot fit even after truncating the user prompt.
    oversized = "private-preflight-value" * 400
    search_default: dict[str, object] = {
        "name": "web",
        "interface": "web",
        "enabled": True,
        "model": native_model,
    }
    if native_model == "oversized":
        search_default["extra_body"] = {"generation_config": {"padding": oversized}}
    caplog.set_level(logging.DEBUG, logger="agent_search_gateway")
    overrides = {
        "providers": {
            "primary": _alias(
                "primary", endpoint="interactions", processing=_STAGES, search=(search_default,)
            ),
            "chat": _alias(
                "chat",
                search=({"name": "web", "interface": "web", "enabled": True, "model": "valid"},),
            ),
        },
        "fetch_llm": _stage_pools(),
        "retry": _RETRY,
        "input_limits": {"llm_request_body_bytes": 4096},
    }
    calls: list[str] = []
    private_text = "private malformed result"
    expected = {"type": "web", "url": "https://example.test/web", "abstract": "Agent result"}

    fail_chat = False
    partial_calls = ["malformed", "valid"] if native_model == "malformed" else ["valid"]

    def respond(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        calls.append(model)
        if model == "malformed":
            _assert_wire(request, "interactions", "primary", model)
            return _wire_reply(request, private_text)
        _assert_wire(request, "chat_completions", "chat", "valid")
        return httpx.Response(401) if fail_chat else _wire_reply(request, web_markdown())

    async with _gateway(paths, httpx.MockTransport(respond), overrides=overrides, environ=_ENV):
        if frontend == "cli":
            base = ["search", "--question", "find"]
            path = _successful_path(await _filtering_cli(paths, base))
            assert json.loads(path.read_text()) == expected
            assert sorted(calls) == partial_calls
            fail_chat = True
            before = set(paths.results_dir.iterdir())
            code, stdout, error = await _filtering_cli(paths, base)
            assert (code, stdout, error) == (
                1,
                "",
                "All search providers failed\n",
            )
        else:
            pytest.importorskip("mcp")
            from mcp.client import Client

            from agent_search_gateway.mcp.adapter import GatewayAdapter
            from agent_search_gateway.mcp.server import create_server
            from tests.mcp.test_stdio import _text

            async with Client(create_server(GatewayAdapter(paths)), cache=None) as client:
                arguments = {"question": "find"}
                success = await client.call_tool("search", arguments)
                assert json.loads(_text(success)) == expected
                assert sorted(calls) == partial_calls
                fail_chat = True
                before = set(paths.results_dir.iterdir())
                failure = await client.call_tool("search", arguments)
                error = _text(failure, error=True)
                assert error == (
                    f"{ErrorCode.ALL_PROVIDERS_FAILED.value}: "
                    "All relevant providers failed. Consult the daemon logs."
                )
        assert sorted(calls) == sorted(partial_calls * 2)
        assert set(paths.results_dir.iterdir()) == before
        native_failure_reasons = [
            fields["reason"]
            for record in caplog.records
            if getattr(record, "gateway_event", None) == "provider_failed"
            and (fields := getattr(record, "gateway_fields", {})).get("model") == native_model
            and fields.get("stage") == "llm_search"
        ]
        assert native_failure_reasons == [expected_reason, expected_reason]

        for secret in (
            private_text,
            "private-interaction-id",
            "model_output",
            "private-preflight-value",
            *_ENV.values(),
        ):
            assert secret not in error


@pytest.mark.parametrize("endpoint", ["chat_completions", "responses"])
async def test_search_holding_shared_quota_sends_judge_to_public_until_release(
    paths: RuntimePaths,
    endpoint: str,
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
        primary_call = model in ("lookup", "strict")
        _assert_wire(
            request,
            endpoint if primary_call else "chat_completions",
            "primary" if primary_call else "backup",
            model,
        )
        models.append(model)
        if model == "lookup":
            entered.set()
            await release.wait()
            return _wire_reply(request, web_markdown())
        return _wire_reply(request, _ACCEPT)

    overrides = {
        "providers": {
            "primary": _alias(
                "primary",
                endpoint=endpoint,
                max_concurrency=1,
                processing=("strict",),
                search=({"name": "web", "interface": "web", "enabled": True, "model": "lookup"},),
            ),
            "backup": _alias("backup", processing=("safety", "general")),
        },
        "fetch_llm": {
            "judge": {"providers": [_reference("primary", "strict")]},
            "safety": {"providers": [_reference("backup", "safety")]},
            "providers": [_reference("backup", "general")],
        },
    }
    async with _gateway(
        paths, httpx.MockTransport(respond), web=("firecrawl",), overrides=overrides, environ=_ENV
    ) as runtime:
        _successful_path(await _filtering_cli(paths, ["search", "--keywords", "articles"]))
        search = asyncio.create_task(
            _filtering_cli(
                paths,
                [
                    "search",
                    "--question",
                    "find",
                    "--providers",
                    '{"primary":[{"instance":"web"}]}',
                ],
            )
        )
        try:
            await asyncio.wait_for(entered.wait(), 2)
            primary = runtime.bindings.search_view[InstanceKey("primary", "web")].target
            assert isinstance(primary, PooledLLMClient)
            assert await primary.try_reserve() is None
            assert await _filtering_cli(paths, ["fetch", first]) == (0, "Article\n", "")
            assert models == ["lookup", "general", "safety"]
        finally:
            release.set()
            outcome = await search
        path = _successful_path(outcome)
        assert json.loads(path.read_text())["abstract"] == "Agent result"
        assert await _filtering_cli(paths, ["fetch", second]) == (0, "Article\n", "")
        assert models == ["lookup", "general", "safety", "strict", "safety"]


@pytest.mark.parametrize("stage", ["judge", "safety"])
@pytest.mark.parametrize(
    "preferred,public,invalid,malformed_first",
    [
        ("chat_completions", "chat_completions", '{"ok":"invalid"}', False),
        ("responses", "messages", "{}", False),
        ("messages", "interactions", '{"ok":1}', False),
        ("interactions", "responses", '{"ok":false,"reason":1}', True),
    ],
)
async def test_invalid_decision_changes_invocation_then_valid_refusal_ends_selection(
    paths: RuntimePaths,
    stage: str,
    preferred: str,
    public: str,
    invalid: str,
    malformed_first: bool,
) -> None:
    pools = _stage_pools()
    pools[stage] = {"providers": [_reference("primary", "strict")]}
    pools.update(
        provider_strategy="fill_first",
        providers=[
            _reference("backup", "refuser"),
            _reference("backup", "last"),
        ],
    )
    overrides = {
        "providers": {
            "primary": {
                **_alias(
                    "primary",
                    2,
                    endpoint=preferred,
                    processing=tuple("strict" if name == stage else name for name in _STAGES),
                ),
                "credential_strategy": "fill_first",
            },
            "backup": _alias("backup", endpoint=public, processing=("refuser", "last")),
        },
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
            _assert_wire(request, preferred, "primary", model)
            if b"Replacement page" in request.content:
                return _wire_reply(request, _ACCEPT)
            if malformed_first and calls.count("strict") == 1:
                return _wire_reply(request, "{")
            return _wire_reply(request, invalid)
        if model == "refuser":
            _assert_wire(request, public, "backup", model)
            return _wire_reply(request, '{"ok":false}')
        return _wire_reply(request, _ACCEPT if model == "last" else None)

    async with _gateway(
        paths,
        httpx.MockTransport(respond),
        web=("firecrawl", "jina"),
        web_options={"jina": {"credentials": [{"api_url": "https://jina.test"}]}},
        fetch_order=["firecrawl", "jina"],
        overrides=overrides,
        environ=_ENV,
    ) as runtime:
        await _keyword(paths, "firecrawl")
        argv = ["fetch", _TARGET]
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
        if malformed_first:
            expected.insert(expected.index("strict"), "strict")
        assert calls == expected


@pytest.mark.parametrize("search_first", [False, True], ids=["direct", "after-search"])
async def test_invalid_judge_decisions_exhaust_llms_without_web_fallback(
    paths: RuntimePaths, search_first: bool
) -> None:
    pools = _stage_pools()
    pools["providers"] = [_reference("backup", "alternate")]
    overrides = {
        "providers": {
            "primary": _alias("primary", processing=_STAGES),
            "backup": _alias("backup", processing=("alternate",)),
        },
        "fetch_llm": pools,
    }
    calls: list[str] = []
    web_available_during: list[str] = []
    recovering = False

    async def respond(request: httpx.Request) -> httpx.Response:
        if str(request.url) == _SEARCH:
            calls.append("search")
            return _metadata()
        if str(request.url) == _SCRAPE:
            calls.append("firecrawl")
            return _scraped()
        if request.url.host == "tavily.test":
            calls.append("tavily")
            return httpx.Response(503)
        payload = json.loads(request.content)
        model = payload["model"]
        calls.append(model)
        if not recovering:
            _assert_wire(
                request, "chat_completions", "primary" if model == "judge" else "backup", model
            )
            assert payload["messages"][-1]["content"].endswith(_RAW)
            # The sole Web lease must already be free during both Judge attempts.
            source = runtime.bindings.fetch_view[InstanceKey("firecrawl", "fetch")].fetch_provider()
            reservation = await source.try_reserve_fetch()
            assert reservation is not None
            await reservation.release()
            web_available_during.append(model)
            return _completion(request, '{"ok":"invalid"}')
        return _completion(request)

    credential = {
        "api_url": "https://firecrawl.test",
        "api_key_env": "WEB_A",
        "max_concurrency": 1,
    }
    async with _gateway(
        paths,
        httpx.MockTransport(respond),
        web=("firecrawl", "tavily"),
        web_options={"firecrawl": {"credentials": [credential]}},
        fetch_order=["firecrawl", "tavily"],
        overrides=overrides,
        environ={**_ENV, "WEB_A": "offline-firecrawl"},
    ) as runtime:
        assert [key.provider for key in runtime.bindings.fetch_view] == ["firecrawl", "tavily"]
        if search_first:
            await _keyword(paths, "firecrawl")
        expected = ["search"] if search_first else []
        assert calls == expected
        response = await send_request(paths.socket_file, URLFetchRequest(_TARGET, None))
        assert response == ErrorResponse(
            ErrorCode.LLM_STAGE_FAILED, "LLM decision response requires boolean ok"
        )
        assert web_available_during == ["judge", "alternate"]
        expected.extend(["firecrawl", "judge", "alternate"])
        assert calls == expected
        pending = runtime.store.get(normalize_url(_TARGET))
        assert pending is not None and pending.status is URLStatus.NEED_FETCH
        assert pending.raw_content == pending.content == ""

        recovering = True
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, _CLEAN + "\n", "")
        assert calls == [*expected, "firecrawl", "judge", "content_clean", "safety"]
        ready = runtime.store.get(normalize_url(_TARGET))
        assert ready is not None and ready.status is URLStatus.READY
        assert (ready.raw_content, ready.content) == (_RAW, _CLEAN)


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
@pytest.mark.parametrize("mixed", [False, True], ids=["chat", "mixed"])
async def test_exhaustion_preserves_url_snapshot_and_resumes_at_failed_stage(
    paths: RuntimePaths,
    stage: str,
    cached: bool,
    mixed: bool,
    status: URLStatus,
    raw: str,
    content: str,
    before: list[str],
    resume: list[str],
) -> None:
    primary, backup = (
        ("messages", "interactions") if mixed else ("chat_completions", "chat_completions")
    )
    pools = _stage_pools()
    pools["providers"] = [_reference("backup", "alternate")]
    overrides = {
        "providers": {
            "primary": _alias("primary", endpoint=primary, max_concurrency=1, processing=_STAGES),
            "backup": _alias(
                "backup", endpoint=backup, max_concurrency=1, processing=("alternate",)
            ),
        },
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
        alternate = model == "alternate"
        _assert_wire(
            request, backup if alternate else primary, "backup" if alternate else "primary", model
        )
        if not healthy and mixed and model == stage:
            return httpx.Response(
                200,
                json={
                    "type": "message",
                    "role": "assistant",
                    "stop_reason": "refusal" if stage == "judge" else "max_tokens",
                    "content": [{"type": "text", "text": '{"ok":false}'}],
                },
            )
        if not healthy and model in {stage, "alternate"}:
            return httpx.Response(401, json={"error": {"message": "private upstream sentinel"}})
        return _wire_reply(request, _ACCEPT if alternate else None)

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

        for alias, instance in (("primary", "process-judge"), ("backup", "process-alternate")):
            client = runtime.bindings.directory[InstanceKey(alias, instance)].target
            assert isinstance(client, PooledLLMClient)
            lease = await client.try_reserve()
            assert lease is not None
            await lease.release()

        healthy = True
        argv = ["fetch", _TARGET, *([focus] if focus else [])]
        expected = "Focused summary" if focus else _CLEAN
        assert await _filtering_cli(paths, argv) == (0, expected + "\n", "")
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, _CLEAN + "\n", "")
        assert calls == [*before, stage, "alternate", *resume]
        ready = runtime.store.get(normalize_url(_TARGET))
        assert ready is not None and (ready.status, ready.raw_content, ready.content) == (
            URLStatus.READY,
            _RAW,
            _CLEAN,
        )


@pytest.mark.parametrize("endpoint", ["chat_completions", "responses"])
async def test_parallel_search_preserves_duplicates_filters_and_fetch_public_order(
    paths: RuntimePaths,
    endpoint: str,
) -> None:
    labels = ["one", "two", "other", "failed"]
    urls = [f"{_TARGET}/{i}" for i in (1, 2)]
    entered = asyncio.Event()
    release = {label: asyncio.Event() for label in labels}
    finished = {label: asyncio.Event() for label in labels}
    calls: list[tuple[str, str, str]] = []
    fetch_calls: list[str] = []
    primary_entries = [
        {"instance": "lookup", "extra_body": {"metadata": {"variant": "one"}}},
        {"instance": "lookup", "extra_body": {"metadata": {"variant": "two"}}},
        {"instance": "other", "extra_body": {"metadata": {"variant": "other"}}},
    ]
    providers = {
        "primary": primary_entries,
        "backup": [
            {
                "instance": "lookup",
                "extra_body": {"metadata": {"variant": "failed"}},
            }
        ],
    }
    overrides = {
        "providers": {
            "primary": _alias(
                "primary",
                endpoint=endpoint,
                processing=("lookup",),
                search=(
                    {
                        "interface": "web",
                        "name": "lookup",
                        "enabled": True,
                        "model": "lookup",
                        "extra_body": {"metadata": {"variant": "one"}},
                    },
                    {"interface": "web", "name": "other", "enabled": True, "model": "other"},
                ),
            ),
            "backup": _alias(
                "backup",
                processing=("lookup",),
                search=(
                    {"interface": "web", "name": "lookup", "enabled": True, "model": "lookup"},
                ),
            ),
            "fetchonly": _alias("fetchonly", processing=("third", "safety")),
        },
        "fetch_llm": {
            "providers": [
                _reference("primary", "lookup"),
                _reference("backup", "lookup"),
                _reference("fetchonly", "third"),
            ],
            "safety": {"providers": [_reference("fetchonly", "safety")]},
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
        label = payload.get("metadata", {}).get("variant", "fetch")
        _assert_wire(request, endpoint if alias == "primary" else "chat_completions", alias, model)
        calls.append((alias, model, label))
        if label == "fetch":
            return _wire_reply(request, _ACCEPT)
        if len(calls) == len(labels):
            entered.set()
        await release[label].wait()
        finished[label].set()
        if label == "failed":
            return httpx.Response(401)
        return _wire_reply(request, web_markdown(f"https://result.test/{label}", label))

    async with _gateway(
        paths, httpx.MockTransport(respond), web=("firecrawl",), overrides=overrides, environ=_ENV
    ):
        base = ["search", "--question", "find", "--providers"]
        search = asyncio.create_task(_filtering_cli(paths, [*base, json.dumps(providers)]))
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
            {"type": "web", "url": f"https://result.test/{label}", "abstract": label}
            for label in labels[:3]
        ]
        assert not fetch_calls

        _successful_path(await _filtering_cli(paths, ["search", "--keywords", "articles"]))
        assert await _filtering_cli(paths, ["fetch", urls[0]]) == (0, "Page\n", "")
        assert calls[4:] == [("primary", "lookup", "fetch"), ("fetchonly", "safety", "fetch")]
        filtered = _successful_path(
            await _filtering_cli(paths, [*base, json.dumps({"primary": primary_entries[:2]})])
        )
        assert sorted(calls[6:]) == [("primary", "lookup", "one"), ("primary", "lookup", "two")]
        assert [json.loads(line) for line in filtered.read_text().splitlines()] == rows[:2]
        assert fetch_calls == urls[:1]
        assert await _filtering_cli(paths, ["fetch", urls[1]]) == (0, "Page\n", "")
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
    pools["providers"] = [_reference("backup", "alternate")]
    overrides = {
        "providers": {
            "primary": _alias("primary", max_concurrency=1, processing=_STAGES),
            "backup": _alias("backup", max_concurrency=1, processing=("alternate",)),
        },
        "fetch_llm": pools,
    }
    caplog.set_level(logging.DEBUG, logger="agent_search_gateway.credentials.pool")
    async with _gateway(
        paths, httpx.MockTransport(respond), web=("tavily",), overrides=overrides, environ=_ENV
    ) as runtime:
        _successful_path(await _filtering_cli(paths, ["search", "--keywords", "articles"]))
        backup = runtime.bindings.directory[InstanceKey("backup", "process-alternate")].target
        assert isinstance(backup, PooledLLMClient)
        held = await backup.try_reserve()
        assert held is not None
        tasks: list[asyncio.Task[str]] = []
        caplog.handler.addFilter(observe_wait)
        try:
            leader = asyncio.create_task(
                runtime.fetch_orchestrator.url_fetch(URLFetchRequest(urls[0]))
            )
            tasks.append(leader)
            await asyncio.wait_for(entered.wait(), 2)
            waiting = asyncio.create_task(
                runtime.fetch_orchestrator.url_fetch(URLFetchRequest(urls[1]))
            )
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
        for alias, instance in (("primary", "process-judge"), ("backup", "process-alternate")):
            client = runtime.bindings.directory[InstanceKey(alias, instance)].target
            assert isinstance(client, PooledLLMClient)
            reservation = await client.try_reserve()
            assert reservation is not None
            await reservation.release()
        for url in urls:
            row = runtime.store.get(normalize_url(url))
            assert row is not None and (row.status, row.raw_content) == (URLStatus.NEED_JUDGE, _RAW)
            assert await _filtering_cli(paths, ["fetch", url]) == (0, _CLEAN + "\n", "")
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
    query_sentinel = "private-query"
    userinfo_sentinel = "private-userinfo"
    urls = [
        str(
            httpx.URL(f"https://article.test/{i}", params={"token": query_sentinel}).copy_with(
                username="reader",
                password=userinfo_sentinel,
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
                _reference("primary", "first"),
                _reference("secondary", "second"),
            ]
        },
        providers=[_reference("backup", "last")],
    )
    overrides = {
        "providers": {
            "primary": _alias(
                "primary",
                processing=("first", *_STAGES[1:]),
                defaults={"first": {"option": "private-extra-body"}},
            ),
            "secondary": _alias("secondary", processing=("second",)),
            "backup": _alias("backup", processing=("last",)),
        },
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

    logger = logging.getLogger("agent_search_gateway.fetch")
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
            _successful_path(await _filtering_cli(paths, ["search", "--keywords", "articles"]))
            first = asyncio.create_task(_filtering_cli(paths, ["fetch", urls[0]]))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                failed = await _filtering_cli(paths, ["fetch", urls[1]])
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
        userinfo_sentinel,
        query_sentinel,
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
        ("fetch_llm", "fetch_llm.model"),
        ("fetch_llm.judge", "fetch_llm.judge.model"),
    ],
)
async def test_legacy_disk_config_is_rejected_by_doctor_and_daemon_before_binding(
    paths: RuntimePaths,
    monkeypatch: pytest.MonkeyPatch,
    table: str,
    removed: str,
) -> None:
    write_instance_config(paths.config_file)
    with paths.config_file.open("a") as out:
        out.write(f"\n[{table}]\n")
        if removed.endswith(".provider"):
            out.write("provider = 'private-old-value'\n")
        else:
            out.write("provider = 'primary'\nmodel = 'private-old-value'\n")
    original = paths.config_file.read_bytes()
    env = {environment_name(): "private-credential-value"}
    monkeypatch.setenv(environment_name(), env[environment_name()])
    code, stdout, stderr = await _filtering_cli(paths, ["doctor"])
    assert (code, stderr) == (1, "")
    assert "[fail] configuration invalid" in stdout
    assert not any(
        diagnostic in stdout
        for diagnostic in (
            "[ok] daemon running",
            "[info] daemon not running",
            "[fail] daemon socket",
            "[fail] unable to inspect daemon socket",
        )
    )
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
        if table == "global_default_llm":
            assert (
                '[[providers.<name>.instances]] with interface = "processing" and fetch_llm pools'
                in diagnostic
            )
        else:
            assert "processing instance" in diagnostic and "provider and instance" in diagnostic
        assert (
            "private-old-value" not in diagnostic and "private-credential-value" not in diagnostic
        )


@pytest.mark.parametrize("public", [True, False], ids=["single-public", "independent-stages"])
async def test_migrated_disk_config_runs_every_fetch_stage(
    paths: RuntimePaths,
    monkeypatch: pytest.MonkeyPatch,
    public: bool,
) -> None:
    write_instance_config(paths.config_file)
    document = paths.config_file.read_text()
    if not public:
        aliases, marker, _ = document.partition("[[providers.primary.instances]]")
        assert marker
        document = aliases + "\n".join(
            f'[[providers.primary.instances]]\nname = "{stage}"\ninterface = "processing"\n'
            'protocol = "openai"\nendpoint = "chat_completions"\n'
            f'enabled = true\nmodel = "{stage}"\n'
            f'[[fetch_llm.{stage}.providers]]\nprovider = "primary"\ninstance = "{stage}"\n'
            for stage in _STAGES
        )
    document += """
[[providers.primary.credentials]]
api_url = "https://llm-two.test"
api_key_env = "MEMBER_2"

[providers.searchonly]
type = "llm"
[[providers.searchonly.credentials]]
api_url = "https://searchonly.test"
api_key_env = "MEMBER_1"

[[providers.searchonly.instances]]
name = "web"
interface = "web"
protocol = "openai"
endpoint = "chat_completions"
enabled = true
model = "lookup"

[providers.firecrawl]
[[providers.firecrawl.instances]]
name = "web"
interface = "web"
endpoint = "search"
enabled = true
[[providers.firecrawl.instances]]
name = "fetch"
interface = "fetch"
endpoint = "scrape"
enabled = true
[[providers.firecrawl.credentials]]
api_url = "https://firecrawl.test"
api_key_env = "MEMBER_1"
"""
    paths.config_file.write_text(document)
    env = {environment_name(): "offline-key-original", **_ENV}
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    code, stdout, stderr = await _filtering_cli(paths, ["doctor", "--verbose"])
    assert (code, stderr) == (0, "")
    for label in ("primary.credentials[0]", "primary.credentials[1]", "searchonly.credentials[0]"):
        assert f"providers.{label}: configuration valid" in stdout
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
        assert {
            key.provider
            for key, bound in runtime.bindings.directory.items()
            if isinstance(bound.target, PooledLLMClient)
        } == {"primary", "searchonly"}
        await _keyword(paths, "firecrawl")
        assert await _filtering_cli(paths, ["fetch", _TARGET, "topic"]) == (
            0,
            "Focused summary\n",
            "",
        )
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, _CLEAN + "\n", "")
        lookup = _successful_path(
            await _filtering_cli(
                paths,
                [
                    "search",
                    "--question",
                    "find",
                    "--providers",
                    '{"searchonly":[{"instance":"web"}]}',
                ],
            )
        )
        assert json.loads(lookup.read_text()) == {
            "type": "web",
            "url": "https://example.test/web",
            "abstract": "Agent result",
        }
    hosts = ["llm.example.test", "llm-two.test"] * 2
    models = ["test-model"] * 4 if public else list(_STAGES)
    assert calls == [*zip(hosts, models, strict=True), ("searchonly.test", "lookup")]
    assert paths.config_file.read_text() == document


@pytest.mark.parametrize("slots", [1, 2])
async def test_two_invocations_share_one_member_and_wait_for_rejection(slots: int) -> None:
    async with unified_gateway(slots=slots) as scenario:
        search = frame(scenario.paths, "search", scenario.request)
        order = ("core", "first", "antigravity", "small", "late", "openalex", "large")
        result = await scenario.collect(search, order)
        scenario.check_result(result, UNION)
        await scenario.check_fetch(lambda: cli(scenario.home, "asg", "fetch", PAPER))


async def test_repeated_model_results_follow_entry_order_across_families() -> None:
    async with unified_gateway() as scenario:
        scenario.accept_large = True
        search = frame(scenario.paths, "search", scenario.request)
        result = await scenario.collect(search, tuple(reversed(LATE_LAST)))
        extra = b'{"type":"web","url":"https://example.org/e","abstract":"E"}\n'
        scenario.check_result(result, A + B + C + extra + D + PAPER_ROW)
        await scenario.check_fetch(lambda: cli(scenario.home, "asg", "fetch", PAPER))


async def test_explicit_models_without_other_families_call_only_the_two_entries() -> None:
    async with unified_gateway() as scenario:
        scenario.request["include_others"] = False
        search = frame(scenario.paths, "search", scenario.request)
        result = await scenario.collect(search, ("large", "small"))
        later_a = b'{"type":"web","url":"https://example.org/a","abstract":"Later A"}\n'
        scenario.check_result(result, C + later_a)


_GENERATED = """
[retry]
max_attempts = 1

[providers.primary]
type = "llm"
[[providers.primary.credentials]]
api_url = "https://primary.test"
api_key_env = "MEMBER_1"
max_concurrency = 1
"""
_STAGE_MODELS = "".join(
    f'\n[[providers.primary.instances]]\nname = "{stage}"\ninterface = "processing"\n'
    'protocol = "openai"\nendpoint = "chat_completions"\n'
    f'enabled = true\nmodel = "{stage}"\n'
    + ('extra_body = { tag = "judge" }\n' if stage == "judge" else "")
    + f'[[fetch_llm.{stage}.providers]]\nprovider = "primary"\ninstance = "{stage}"\n'
    for stage in _STAGES
)
_BODY_MODEL = """
[[providers.primary.instances]]
name = "fetch"
protocol = "openai"
endpoint = "chat_completions"
interface = "fetch"
enabled = true
model = "fetch"
extra_body = { tag = "body" }
"""


def _mock_client(transport: httpx.MockTransport) -> Callable[..., httpx.AsyncClient]:
    def client(**kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=transport)

    return client


async def test_generated_fetch_releases_single_slot_before_same_key_judge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = QuotaClock(monkeypatch)
    window = "rate_limits = [{ requests = 1, period_seconds = 1 }]"
    toml = _GENERATED + window + _STAGE_MODELS + _BODY_MODEL
    url = normalize_url(_TARGET)
    focus = "summary-only-topic"
    expected = [
        (fetch_content_messages(url), {"tag": "body"}, URLStatus.NEED_FETCH),
        (judge_messages(_CLEAN), {"tag": "judge"}, URLStatus.NEED_FETCH),
        (safety_messages(_CLEAN), {}, URLStatus.NEED_SAFETY),
        (focus_summary_messages(_CLEAN, focus), {}, URLStatus.READY),
    ]
    replies = [f"## Content\n{_CLEAN}", _ACCEPT, _ACCEPT, "Focused summary"]
    steps = [ControlledProvider() for _ in expected]
    sends: list[tuple[float, dict[str, object]]] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://primary.test/v1/chat/completions"
        index = len(sends)
        sends.append((clock.now, json.loads(request.content)))
        return await steps[index].run(_completion(request, replies[index]))

    client = _mock_client(httpx.MockTransport(respond))

    async with quota_runtime(tmp_path, toml, _ENV, client) as runtime, asyncio.timeout(3):
        llm = runtime.bindings.directory[InstanceKey("primary", "judge")].target
        assert isinstance(llm, PooledLLMClient)
        gate = llm._pool._members[0].capacity
        assert gate is not None
        fetch = runtime.fetch_orchestrator.url_fetch
        async with asyncio.TaskGroup() as group:
            task = group.create_task(fetch(URLFetchRequest(_TARGET, focus)))
            models = ("fetch", "judge", "safety", "focus_summary")
            for i, (messages, options, status) in enumerate(expected):
                if i:
                    await clock.wait_until_sleeping(i)
                    assert len(sends) == i
                    await clock.advance_to(i)
                await steps[i].entered.wait()
                assert sends[i] == (i, {"model": models[i], "messages": list(messages), **options})
                assert gate.in_use == 1
                row = runtime.store.get(url)
                body = "" if status == URLStatus.NEED_FETCH else _CLEAN
                assert row is not None and (row.status, row.raw_content, row.content) == (
                    status,
                    body,
                    body,
                )
                steps[i].release.set()
        assert task.result() == "Focused summary"
        assert await fetch(URLFetchRequest(_TARGET)) == _CLEAN
        assert len(sends) == 4
        assert (gate.max_observed_in_use, gate.in_use) == (1, 0)


@pytest.mark.parametrize("failure", ["http", "invalid", "refusal"])
@pytest.mark.parametrize("stage", ["judge", "safety"])
async def test_generated_body_stage_failover_keeps_body_and_respects_refusal(
    tmp_path: Path, stage: str, failure: str
) -> None:
    toml = (
        _GENERATED
        + _STAGE_MODELS
        + f"""
[[providers.primary.instances]]
protocol = "openai"
endpoint = "chat_completions"
enabled = true
interface = "processing"
name = "alternate"
model = "alternate"
[[fetch_llm.providers]]
provider = "primary"
instance = "{stage}"
[[fetch_llm.providers]]
provider = "primary"
instance = "alternate"
"""
        + _BODY_MODEL
    )
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        calls.append(model)
        if model == "fetch":
            return _completion(request, f"## Content\n{_CLEAN}")
        if model == stage:
            if failure == "http":
                return httpx.Response(503, json={})
            reply = '{"ok":1}' if failure == "invalid" else '{"ok":false}'
            return _completion(request, reply)
        return _completion(request, _ACCEPT)

    client = _mock_client(httpx.MockTransport(respond))

    async with quota_runtime(tmp_path, toml, _ENV, client) as runtime, asyncio.timeout(3):
        fetch = runtime.fetch_orchestrator.url_fetch
        result = await fetch(URLFetchRequest(_TARGET))
        row = runtime.store.get(normalize_url(_TARGET))
        assert row is not None
        prefix = ["fetch", "judge"] + (["safety"] if stage == "safety" else [])
        if failure == "refusal":
            assert row.status == URLStatus.UNAVAILABLE
            assert result == UNAVAILABLE_MESSAGE
            expected = prefix
        else:
            assert (row.status, row.raw_content, row.content) == (URLStatus.READY, _CLEAN, _CLEAN)
            assert result == _CLEAN
            expected = prefix + ["alternate"] + (["safety"] if stage == "judge" else [])
        assert await fetch(URLFetchRequest(_TARGET)) == result
        assert calls == expected


async def test_agent_generated_body_runs_one_process_then_three_http_stages(tmp_path: Path) -> None:
    calls: list[dict[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        return _completion(request)

    client = _mock_client(httpx.MockTransport(respond))

    focus = "summary-only-topic"
    with TemporaryDirectory() as directory:
        evidence = Path(directory) / "calls"
        command = write_fake_cli(
            Path(directory),
            f"""
            prompt = sys.argv[2]
            with Path({str(evidence)!r}).open("a") as log:
                print({str(normalize_url(_TARGET))!r} in prompt, {focus!r} in prompt, file=log)
            print(json.dumps({{"status": "SUCCESS", "response": "## Content\\n{_CLEAN}"}}))
            """,
        )
        toml = (
            _GENERATED
            + _STAGE_MODELS
            + f"""
[[providers.antigravity.credentials]]
command = {json.dumps(str(command))}
max_concurrency = 1
[[providers.antigravity.instances]]
name = "fetch"
interface = "fetch"
enabled = true
"""
        )
        async with quota_runtime(tmp_path, toml, _ENV, client) as runtime, asyncio.timeout(5):
            fetch = runtime.fetch_orchestrator.url_fetch
            assert await fetch(URLFetchRequest(_TARGET, focus)) == "Focused summary"
            assert await fetch(URLFetchRequest(_TARGET)) == _CLEAN
            row = runtime.store.get(normalize_url(_TARGET))
            assert row is not None and (row.status, row.raw_content, row.content) == (
                URLStatus.READY,
                _CLEAN,
                _CLEAN,
            )
        assert evidence.read_text().splitlines() == ["True False"]
    assert calls == [
        {"model": "judge", "messages": list(judge_messages(_CLEAN)), "tag": "judge"},
        {"model": "safety", "messages": list(safety_messages(_CLEAN))},
        {"model": "focus_summary", "messages": list(focus_summary_messages(_CLEAN, focus))},
    ]
