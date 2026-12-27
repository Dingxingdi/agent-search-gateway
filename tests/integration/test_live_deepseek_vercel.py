"""Opt-in Vercel probes with independent request and response checks exercised offline."""

import asyncio
import json
import logging
import os
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from ipaddress import ip_address
from typing import Any, Literal
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

import httpx
import pytest

from agent_search_gateway.contracts.execution import KeywordSearchProvider, URLFetchProvider
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.results import KeywordSearchHit, URLFetchCandidate
from agent_search_gateway.providers.http import HttpStatusFailure
from agent_search_gateway.url_normalization import normalize_url
from tests.support import live_config

_Stage = Literal["search", "fetch"]
_KEY_REF = "AI_GATEWAY_API_KEY"
_SWITCH = "WEB_SEARCH_RUN_INTEGRATION"
_TOTAL_TIMEOUT = 90.0
_ORIGIN = "https://ai-gateway.vercel.sh"
_ENDPOINT = f"{_ORIGIN}/v4/ai/language-model"
_QUERY = "Python documentation asyncio tasks"
_TARGET = "https://example.org/"
_PRIMARY = "recursive/flint-v1.1"
_BACKUP = "nvidia/nemotron-3.5-lightning-free"
_SYNTHETIC = "synthetic-gateway-credential"
_ENV = {_SWITCH: "1", _KEY_REF: _SYNTHETIC}


class _Rejected(Exception):
    """Only a fixed, safe category may leave the probe."""

    def __init__(
        self, category: Literal["blocked_dispatch", "contract_failure", "cleanup_failure"]
    ) -> None:
        super().__init__(category)
        self.category: str = category


def _headers(key: str) -> dict[str, str]:
    return {
        "host": "ai-gateway.vercel.sh",
        "content-type": "application/json",
        "authorization": f"Bearer {key}",
        "ai-gateway-auth-method": "api-key",
        "ai-gateway-protocol-version": "0.0.1",
        "ai-language-model-specification-version": "4",
        "ai-language-model-id": _PRIMARY,
        "ai-language-model-streaming": "false",
    }


def _expected_body(stage: _Stage, options: Mapping[str, object]) -> dict[str, object]:
    args: dict[str, object]
    if stage == "search":
        if options.keys() - {"count", "localization"}:
            raise _Rejected("blocked_dispatch")
        if "count" in options:
            count = options["count"]
            if type(count) is not int or not 1 <= count <= 50:
                raise _Rejected("blocked_dispatch")
        if "localization" in options:
            location = options["localization"]
            if not isinstance(location, str) or "%" in location:
                raise _Rejected("blocked_dispatch")
            try:
                ip_address(location)
            except ValueError:
                raise _Rejected("blocked_dispatch") from None
        tool, field, target = "deepseek_search", "query", _QUERY
        args = {"query": _QUERY, "needContent": False, **options}
    elif stage == "fetch" and not options:
        tool, field, target = "deepseek_fetch", "url", _TARGET
        args = {"url": _TARGET}
    else:
        raise _Rejected("blocked_dispatch")
    prompt = (
        f"Call {tool} exactly once with {field} {json.dumps(target)}. Then acknowledge briefly."
    )
    return {
        "prompt": [{"role": "user", "content": [{"type": "text", "text": prompt}]}],
        "tools": [{"type": "provider", "id": f"gateway.{tool}", "name": tool, "args": args}],
        "toolChoice": {"type": "required"},
        "maxOutputTokens": 3072,
        "providerOptions": {"gateway": {"has": ["tool-use"], "models": [_BACKUP]}},
    }


def _unique_object(items: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(items)
    if len(result) != len(items):
        raise ValueError
    return result


def _decode(data: str) -> object:
    try:
        return json.loads(data, object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        pass
    raise _Rejected("contract_failure")


def _success(value: object) -> dict[str, object]:
    if (
        not isinstance(value, dict)
        or value.get("error") is not None
        or value.get("success", True) is not True
        or value.get("isError", False) is not False
    ):
        raise _Rejected("contract_failure")
    return value


def _tool_result(stage: _Stage, envelope: object) -> dict[str, object]:
    parts = _success(envelope).get("content")
    if not isinstance(parts, list) or not all(isinstance(p, dict) for p in parts):
        raise _Rejected("contract_failure")
    tools = [p for p in parts if p.get("type") not in ("text", "reasoning")]
    calls = [p for p in tools if p.get("type") == "tool-call"]
    results = [p for p in tools if p.get("type") == "tool-result"]
    if (len(tools), len(calls), len(results)) != (2, 1, 1):
        raise _Rejected("contract_failure")
    call, result = _success(calls[0]), _success(results[0])
    name = f"deepseek_{stage}"
    call_id = call.get("toolCallId")
    if (
        call.get("toolName") != name
        or result.get("toolName") != name
        or not isinstance(call_id, str)
        or not call_id.strip()
        or result.get("toolCallId") != call_id
        or call.get("providerExecuted") is not True
        or result.get("providerExecuted", True) is not True
    ):
        raise _Rejected("contract_failure")
    inputs = call.get("input")
    if isinstance(inputs, str):
        inputs = _decode(inputs)
    field, target = ("query", _QUERY) if stage == "search" else ("url", _TARGET)
    if not isinstance(inputs, dict) or inputs.get(field) != target:
        raise _Rejected("contract_failure")
    return _success(result.get("result"))


def _matches_hit(row: object, hit: KeywordSearchHit) -> bool:
    if not isinstance(row, dict) or row.get("url") != hit.url:
        return False
    try:
        parsed = urlsplit(hit.url)
        _ = parsed.port
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False
        if any(c.isspace() or ord(c) < 32 for c in hit.url):
            return False
        values = [row.get(k) for k in ("title", "summary", "snippet")]
        if any(v is not None and not isinstance(v, str) for v in values):
            return False
        title, summary, snippet = (v or "" for v in values)
        abstract = summary if summary.strip() else snippet
        for value in (hit.url, title, abstract):
            value.encode("utf-8")
        return (
            bool(title.strip() or abstract.strip())
            and hit.title == title
            and hit.snippet == (abstract if abstract.strip() else "")
        )
    except ValueError:
        return False


def _measure(
    stage: _Stage, envelope: object, output: list[KeywordSearchHit] | URLFetchCandidate
) -> int:
    result = _tool_result(stage, envelope)
    if stage == "search" and isinstance(output, list):
        rows = result.get("results")
        if isinstance(rows, list):
            matched = sum(any(_matches_hit(row, hit) for row in rows) for hit in output)
            if matched:
                return matched
    elif stage == "fetch" and isinstance(output, URLFetchCandidate):
        body = result.get("content")
        if (
            isinstance(body, str)
            and body.strip()
            and output.raw_content == body
            and output.content == body
        ):
            try:
                return len(body.encode("utf-8"))
            except UnicodeEncodeError:
                pass
    raise _Rejected("contract_failure")


def _known_models(envelope: object) -> list[tuple[str, bool]]:
    node = envelope
    for key in ("providerMetadata", "gateway", "routing", "modelAttempts"):
        if not isinstance(node, dict):
            return []
        node = node.get(key)
    if not isinstance(node, list):
        return []
    return [
        (model, success)
        for attempt in node
        if isinstance(attempt, dict) and isinstance(success := attempt.get("success"), bool)
        for model in (_PRIMARY, _BACKUP)
        if attempt.get("canonicalSlug") == model
    ]


@dataclass(slots=True)
class _Report:
    attempts: int = 0
    permitted: int = 0
    completed: int = 0
    status: int | None = None
    size: int = 0
    models: list[tuple[str, bool]] = field(default_factory=list)
    simulated: bool = False
    timed_out: bool = False

    def summary(self, stage: _Stage, category: str) -> str:
        unit = "results" if stage == "search" else "utf8_bytes"
        fields = [
            f"stage={stage}",
            f"outcome={category}",
            f"status={self.status}",
            f"attempts={self.attempts}",
            f"permitted={self.permitted}",
            f"completed={self.completed}",
            f"{unit}={self.size}",
        ]
        fields.extend(f"{name}={success}" for name, success in self.models)
        return " ".join(fields)


@dataclass(slots=True, repr=False)
class _Guard:
    headers: dict[str, str]
    expected_body: dict[str, object]
    report: _Report = field(default_factory=_Report)
    envelope: object = None

    async def before_send(self, request: httpx.Request) -> None:
        self.report.attempts += 1
        if (
            self.report.attempts != 1
            or request.method != "POST"
            or str(request.url) != _ENDPOINT
            or any(request.headers.get_list(k) != [v] for k, v in self.headers.items())
        ):
            raise _Rejected("blocked_dispatch")
        try:
            body = json.loads(request.content.decode("utf-8"), object_pairs_hook=_unique_object)
            # Python dict equality alone would allow 0 in place of false.
            if json.dumps(body, sort_keys=True) == json.dumps(self.expected_body, sort_keys=True):
                self.report.permitted += 1
                return
        except (ValueError, RecursionError, httpx.RequestNotRead):
            pass
        raise _Rejected("blocked_dispatch")

    async def after_receive(self, response: httpx.Response) -> None:
        self.report.status = response.status_code
        try:
            data = await response.aread()
        except BaseException as failure:
            # HTTPX closes a fully consumed stream itself. A failing close can
            # leave is_closed set, while an interrupted read still needs closing.
            close_failed = response.is_closed
            try:
                await response.aclose()
            except Exception:
                close_failed = True
            if close_failed and isinstance(failure, Exception):
                raise _Rejected("cleanup_failure") from None
            raise
        if not response.is_closed:
            raise _Rejected("cleanup_failure")
        self.report.completed += 1
        try:
            self.envelope = _decode(data.decode("utf-8"))
        except (_Rejected, UnicodeDecodeError):
            # Keep status failures distinguishable even for non-JSON responses.
            self.envelope = None
        self.report.models = _known_models(self.envelope)

    def verify(self, stage: _Stage, output: list[KeywordSearchHit] | URLFetchCandidate) -> None:
        report = self.report
        if (report.attempts, report.permitted) != (1, 1):
            raise _Rejected("blocked_dispatch")
        if report.completed != 1 or report.status is None or not 200 <= report.status < 300:
            raise _Rejected("contract_failure")
        report.size = _measure(stage, self.envelope, output)


class _ProbeClient(httpx.AsyncClient):
    # Private executor failures deliberately erase the originating transport exception.
    def __init__(self, report: _Report, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.report = report

    async def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        try:
            return await super().send(request, **kwargs)
        except httpx.TimeoutException:
            self.report.timed_out = True
            raise

    async def __aexit__(self, *args: Any) -> None:
        try:
            await super().__aexit__(*args)
        except Exception:
            raise _Rejected("cleanup_failure") from None


async def _probe(
    stage: _Stage,
    env: Mapping[str, str],
    *,
    transport: httpx.MockTransport | None = None,
    report: _Report | None = None,
) -> None:
    if env.get(_SWITCH) != "1":
        pytest.skip("WEB_SEARCH_RUN_INTEGRATION disabled (zero attempts)")
    key = env.get(_KEY_REF, "")
    if not key.strip():
        pytest.skip("AI_GATEWAY_API_KEY missing or blank (zero attempts)")

    loop = asyncio.get_running_loop()
    deadline = loop.time() + _TOTAL_TIMEOUT
    config = live_config.build_live_config(
        InstanceKey("deepseek", stage),
        {_KEY_REF: key},
        attempts=1,
        credential={"api_url": _ORIGIN, "api_key_env": _KEY_REF},
    )
    (provider,) = (p for p in config.providers if p.kind == "native")
    (instance,) = provider.instances
    report = report or _Report()
    report.simulated = transport is not None
    guard = _Guard(_headers(key), _expected_body(stage, instance.defaults), report)
    async with (
        asyncio.timeout_at(deadline),
        _ProbeClient(
            report,
            transport=transport,
            trust_env=transport is None and provider.use_proxy,
            follow_redirects=False,
            timeout=config.retry.request_timeout_seconds,
            event_hooks={"request": [guard.before_send], "response": [guard.after_receive]},
        ) as client,
    ):
        adapters, options = live_config.direct_adapters(config, client)
        adapter = adapters.require_web(
            ("search", "web") if stage == "search" else ("fetch", "fetch")
        )
        output: list[KeywordSearchHit] | URLFetchCandidate
        if stage == "search" and isinstance(adapter, KeywordSearchProvider):
            output = await adapter.search(_QUERY, effective_options=options)
        elif stage == "fetch" and isinstance(adapter, URLFetchProvider):
            output = await adapter.fetch(normalize_url(_TARGET), effective_options=options)
        else:
            raise _Rejected("blocked_dispatch")
    if not client.is_closed:
        raise _Rejected("cleanup_failure")
    guard.verify(stage, output)
    if loop.time() >= deadline:
        raise TimeoutError


async def _live(stage: _Stage, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.CRITICAL + 1)
    report = _Report()
    try:
        await _probe(stage, os.environ, report=report)
        if report.simulated:
            raise _Rejected("blocked_dispatch")
    except _Rejected as exc:
        category = exc.category
    except HttpStatusFailure:
        category = "upstream_rejection"
    except TimeoutError:
        category = "timeout"
    except Exception:
        if report.timed_out:
            category = "timeout"
        elif report.permitted and not report.completed:
            category = "transport_failure"
        else:
            category = "contract_failure"
    else:
        print(report.summary(stage, "verified"))
        return
    # Never expose a traceback, exception context or captured locals to pytest.
    pytest.fail(report.summary(stage, category), pytrace=False)


async def test_live_deepseek_vercel_search(caplog: pytest.LogCaptureFixture) -> None:
    await _live("search", caplog)


async def test_live_deepseek_vercel_fetch(caplog: pytest.LogCaptureFixture) -> None:
    await _live("fetch", caplog)


class _MockTransport(httpx.MockTransport):
    sends = 0
    closed = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.sends += 1
        return await super().handle_async_request(request)

    async def aclose(self) -> None:
        self.closed = True
        await super().aclose()


def _search_request(url: str = _ENDPOINT) -> httpx.Request:
    return httpx.Request(
        "POST", url, headers=_headers(_SYNTHETIC), json=_expected_body("search", {})
    )


async def _expect_blocked(request: httpx.Request, stage: _Stage = "search") -> None:
    transport = _MockTransport(lambda _: httpx.Response(200))
    guard = _Guard(_headers(_SYNTHETIC), _expected_body(stage, {}))
    async with httpx.AsyncClient(
        transport=transport,
        trust_env=False,
        event_hooks={"request": [guard.before_send]},
    ) as client:
        with pytest.raises(_Rejected, match="^blocked_dispatch$"):
            await client.send(request)
    assert (guard.report.attempts, guard.report.permitted, transport.sends) == (1, 0, 0)
    assert client.is_closed and transport.closed


async def test_probe_blocks_wrong_destination_before_send() -> None:
    await _expect_blocked(_search_request("https://elsewhere.test/v4/ai/language-model"))


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("host", "elsewhere.test"),
        ("authorization", "Bearer other-credential"),
        ("authorization", None),
        ("ai-gateway-auth-method", "oidc"),
        ("ai-gateway-protocol-version", "0.0.2"),
        ("ai-language-model-specification-version", "3"),
        ("ai-language-model-id", _BACKUP),
        ("ai-language-model-streaming", "true"),
        ("content-type", "text/plain"),
    ],
)
async def test_probe_blocks_changed_headers(name: str, value: str | None) -> None:
    request = _search_request()
    if value is None:
        request.headers = httpx.Headers(
            [*request.headers.multi_items(), (name, request.headers[name])]
        )
    else:
        request.headers[name] = value
    await _expect_blocked(request)


@pytest.mark.parametrize("change", ["method", "query", "path", "fragment"])
async def test_probe_blocks_changed_endpoint(change: str) -> None:
    request = _search_request()
    if change == "method":
        request.method = "GET"
    else:
        suffix = {"query": "?q=x", "path": "/", "fragment": "#x"}[change]
        request.url = httpx.URL(_ENDPOINT + suffix)
    await _expect_blocked(request)


@pytest.mark.parametrize(
    "change",
    [
        "prompt",
        "operation",
        "tool-id",
        "additional-tool",
        "target",
        "need-content",
        "unexpected-option",
        "optional-tool",
        "output-limit",
        "routing",
        "backup",
        "invalid-json",
        "duplicate-key",
    ],
)
async def test_probe_blocks_changed_body(change: str) -> None:
    body = json.loads(_search_request().content)
    tool = body["tools"][0]
    match change:
        case "prompt":
            body["prompt"][0]["content"][0]["text"] = 'Call deepseek_search with "other".'
        case "operation":
            tool["name"] = "deepseek_fetch"
        case "tool-id":
            tool["id"] = "gateway.deepseek_fetch"
        case "additional-tool":
            body["tools"].append(tool)
        case "target":
            tool["args"]["query"] = "other"
        case "need-content":
            tool["args"]["needContent"] = 0
        case "unexpected-option":
            tool["args"]["count"] = 10
        case "optional-tool":
            body["toolChoice"]["type"] = "auto"
        case "output-limit":
            body["maxOutputTokens"] = 3073
        case "routing":
            body["providerOptions"]["gateway"]["has"] = []
        case "backup":
            body["providerOptions"]["gateway"]["models"] = [_PRIMARY]
    content = json.dumps(body)
    if change == "invalid-json":
        content = "{"
    if change == "duplicate-key":
        content = '{"maxOutputTokens":9999,' + content[1:]
    headers = _headers(_SYNTHETIC)
    await _expect_blocked(httpx.Request("POST", _ENDPOINT, headers=headers, content=content))


async def test_probe_blocks_wrong_fetch_target() -> None:
    body = _expected_body("fetch", {})
    tools = body["tools"]
    assert isinstance(tools, list)
    tools[0]["args"]["url"] = "https://elsewhere.test/"
    request = httpx.Request("POST", _ENDPOINT, headers=_headers(_SYNTHETIC), json=body)
    await _expect_blocked(request, "fetch")


async def test_probe_blocks_second_send() -> None:
    transport = _MockTransport(lambda _: httpx.Response(200))
    guard = _Guard(_headers(_SYNTHETIC), _expected_body("search", {}))
    async with httpx.AsyncClient(
        transport=transport, trust_env=False, event_hooks={"request": [guard.before_send]}
    ) as client:
        await client.send(_search_request())
        with pytest.raises(_Rejected, match="^blocked_dispatch$"):
            await client.send(_search_request())
    assert (guard.report.attempts, guard.report.permitted, transport.sends) == (2, 1, 1)
    assert client.is_closed and transport.closed


@pytest.mark.parametrize("switch", [None, "0", "true"])
async def test_probe_skips_before_reading_key(switch: str | None) -> None:
    env = Mock(spec=Mapping)
    env.get.side_effect = [switch]
    transport = _MockTransport(lambda _: httpx.Response(200))
    with patch(__name__ + "._ProbeClient") as client, pytest.raises(pytest.skip.Exception):
        await _probe("search", env, transport=transport)
    env.get.assert_called_once_with(_SWITCH)
    client.assert_not_called()
    assert transport.sends == 0


@pytest.mark.parametrize("key", [None, "", "  "])
async def test_probe_skips_before_client_creation(key: str | None) -> None:
    env = {_SWITCH: "1"}
    if key is not None:
        env[_KEY_REF] = key
    transport = _MockTransport(lambda _: httpx.Response(200))
    with patch(__name__ + "._ProbeClient") as client, pytest.raises(pytest.skip.Exception):
        await _probe("fetch", env, transport=transport)
    client.assert_not_called()
    assert transport.sends == 0


def _pair(stage: _Stage) -> dict[str, object]:
    name = f"deepseek_{stage}"
    return {
        "content": [
            {
                "type": "tool-call",
                "toolCallId": "s1",
                "toolName": name,
                "providerExecuted": True,
                "input": {"query": _QUERY} if stage == "search" else {"url": _TARGET},
            },
            {
                "type": "tool-result",
                "toolCallId": "s1",
                "toolName": name,
                "result": (
                    {"results": [{"url": "https://example.test/", "summary": "A real result"}]}
                    if stage == "search"
                    else {"content": "  Fetched page\n"}
                ),
            },
        ]
    }


async def test_probe_requires_traceable_search_hit() -> None:
    envelope = _pair("search")
    parts = envelope["content"]
    assert isinstance(parts, list)
    parts.append({"type": "text", "text": json.dumps(parts[1]["result"])})
    parts[1]["result"] = {"results": []}
    response = httpx.Response(200, json=envelope)
    transport = _MockTransport(lambda _: response)
    with pytest.raises(_Rejected, match="^contract_failure$"):
        await _probe("search", _ENV, transport=transport)
    assert transport.sends == 1 and transport.closed and response.is_closed


@pytest.mark.parametrize("stage", ["search", "fetch"])
@pytest.mark.parametrize(
    "change",
    [
        "assistant-only",
        "duplicate-call",
        "duplicate-result",
        "wrong-call-tool",
        "wrong-result-tool",
        "wrong-id",
        "blank-id",
        "not-executed",
        "conflicting-execution",
        "malformed-input",
        "ambiguous-input",
        "wrong-target",
        "tool-error",
        "envelope-error",
        "failed-result",
        "inner-error",
    ],
)
def test_probe_checks_pairs_independently(stage: _Stage, change: str) -> None:
    envelope = _pair(stage)
    parts = envelope["content"]
    assert isinstance(parts, list)
    call, result = parts
    match change:
        case "assistant-only":
            parts[:] = [{"type": "text", "text": json.dumps(parts)}]
        case "duplicate-call":
            parts.append(call)
        case "duplicate-result":
            parts.append(result)
        case "wrong-call-tool":
            call["toolName"] = "other"
        case "wrong-result-tool":
            result["toolName"] = "other"
        case "wrong-id":
            result["toolCallId"] = "s2"
        case "blank-id":
            call["toolCallId"] = result["toolCallId"] = " "
        case "not-executed":
            call["providerExecuted"] = 1
        case "conflicting-execution":
            result["providerExecuted"] = False
        case "malformed-input":
            call["input"] = "{"
        case "ambiguous-input":
            field = "query" if stage == "search" else "url"
            call["input"] = '{"' + field + '":"other",' + json.dumps(call["input"])[1:]
        case "wrong-target":
            field = "query" if stage == "search" else "url"
            call["input"][field] += " "
        case "tool-error":
            parts.append({"type": "tool-error"})
        case "envelope-error":
            envelope["error"] = "failure"
        case "failed-result":
            result["isError"] = True
        case "inner-error":
            result["result"]["error"] = "failure"
    with pytest.raises(_Rejected, match="^contract_failure$"):
        _tool_result(stage, envelope)


@pytest.mark.parametrize(
    "change", ["empty", "wrong-row", "blank", "scheme", "host", "port", "space", "encoding"]
)
def test_probe_requires_url_and_text_from_one_row(change: str) -> None:
    envelope = _pair("search")
    parts = envelope["content"]
    assert isinstance(parts, list)
    rows = parts[1]["result"]["results"]
    url = {
        "scheme": "ftp://example.test/",
        "host": "https:///path",
        "port": "https://example.test:65536/",
        "space": "https://example .test/",
    }.get(change, "https://example.test/")
    text = {"blank": "", "encoding": "\ud800"}.get(change, "A real result")
    rows[0].update(url=url, summary=text)
    if change == "empty":
        rows.clear()
    if change == "wrong-row":
        rows[0]["summary"] = "Different text"
        rows.append({"url": "https://other.test/", "summary": text})
    with pytest.raises(_Rejected, match="^contract_failure$"):
        _measure("search", envelope, [KeywordSearchHit(url, snippet=text)])


@pytest.mark.parametrize("change", ["blank", "encoding", "raw", "content"])
def test_probe_requires_both_exact_fetch_fields(change: str) -> None:
    envelope = _pair("fetch")
    parts = envelope["content"]
    assert isinstance(parts, list)
    body = {"blank": "  \n", "encoding": "\ud800"}.get(change, "  Original page\n")
    parts[1]["result"]["content"] = body
    candidate = URLFetchCandidate(
        raw_content=body.strip() if change == "raw" else body,
        content=body.strip() if change == "content" else body,
    )
    with pytest.raises(_Rejected, match="^contract_failure$"):
        _measure("fetch", envelope, candidate)


@pytest.mark.parametrize("stage", ["search", "fetch"])
async def test_probe_reports_only_verified_data_and_known_models(stage: _Stage) -> None:
    envelope = _pair(stage)
    parts = envelope["content"]
    assert isinstance(parts, list)
    call, result = parts
    call["input"] = json.dumps(call["input"])
    if stage == "search":
        result["result"]["results"] = [
            {"url": "https://unusable.test/", "title": " "},
            {"url": "https://third.test/", "title": "Useful title"},
            {"url": "http://second.test/", "snippet": "Original snippet"},
        ]
        expected = 2
    else:
        body = "  新网页\n\n"
        result["result"]["content"] = body
        expected = len(body.encode("utf-8"))
    parts[:] = [
        {"type": "text", "text": "Assistant text"},
        result,
        {"type": "reasoning", "text": "Reasoning"},
        call,
    ]
    attempts = [
        {"canonicalSlug": _PRIMARY, "success": False},
        {"canonicalSlug": _BACKUP, "success": True},
        {"canonicalSlug": "untrusted", "success": True},
        {"canonicalSlug": _PRIMARY, "success": 1},
    ]
    envelope["providerMetadata"] = {"gateway": {"routing": {"modelAttempts": attempts}}}
    transport = _MockTransport(lambda _: httpx.Response(200, json=envelope))
    report = _Report()
    await _probe(stage, _ENV, transport=transport, report=report)
    assert transport.sends == 1 and transport.closed and report.simulated
    assert (report.attempts, report.permitted, report.completed) == (1, 1, 1)
    assert (report.status, report.size) == (200, expected)
    assert report.models == [(_PRIMARY, False), (_BACKUP, True)]
    unit = "results" if stage == "search" else "utf8_bytes"
    assert report.summary(stage, "simulated") == (
        f"stage={stage} outcome=simulated status=200 attempts=1 permitted=1 completed=1 "
        f"{unit}={expected} {_PRIMARY}=False {_BACKUP}=True"
    )


def test_probe_counts_only_traceable_search_hits() -> None:
    hits = [
        KeywordSearchHit("https://example.test/", snippet="A real result"),
        KeywordSearchHit("https://other.test/", snippet="Unrelated result"),
    ]
    matched = _measure("search", _pair("search"), hits)
    assert matched == 1


@pytest.mark.parametrize("stage", ["search", "fetch"])
async def test_probe_sends_once_and_closes(stage: _Stage) -> None:
    transport = _MockTransport(lambda _: httpx.Response(200, json=_pair(stage)))
    await _probe(stage, _ENV, transport=transport)
    assert transport.sends == 1 and transport.closed


async def test_probe_checks_resolved_search_options() -> None:
    template = live_config.provider_template("deepseek")
    (search,) = (row for row in template["instances"] if row["name"] == "search")
    search["extra_body"] = {"count": 5, "localization": "192.0.2.1"}
    transport = _MockTransport(lambda _: httpx.Response(200, json=_pair("search")))
    with patch.object(live_config, "provider_template", return_value=template):
        await _probe("search", _ENV, transport=transport)
    assert transport.sends == 1 and transport.closed


async def test_probe_closes_on_blocked_dispatch() -> None:
    transport = _MockTransport(lambda _: httpx.Response(200))
    with (
        patch(__name__ + "._headers", return_value=_headers("wrong")),
        pytest.raises(_Rejected, match="^blocked_dispatch$"),
    ):
        await _probe("search", _ENV, transport=transport)
    assert transport.sends == 0 and transport.closed


async def test_probe_never_follows_redirects() -> None:
    redirect = httpx.Response(307, headers={"location": "https://elsewhere.test/"})
    transport = _MockTransport(lambda _: redirect)
    with pytest.raises(HttpStatusFailure):
        await _probe("fetch", _ENV, transport=transport)
    assert transport.sends == 1 and transport.closed and redirect.is_closed


class _Interrupted(httpx.AsyncByteStream):
    closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield json.dumps(_pair("search")).encode()
        raise httpx.ReadError(_SYNTHETIC)

    async def aclose(self) -> None:
        self.closed = True


async def test_probe_distinguishes_response_cleanup_failure() -> None:
    class CloseFailure(_Interrupted):
        async def aclose(self) -> None:
            await super().aclose()
            raise RuntimeError(_SYNTHETIC)

    stream = CloseFailure()
    guard = _Guard(_headers(_SYNTHETIC), _expected_body("search", {}))
    with pytest.raises(_Rejected, match="^cleanup_failure$"):
        await guard.after_receive(httpx.Response(200, stream=stream))
    assert stream.closed and guard.report.completed == 0


async def test_probe_rejects_incomplete_response_even_with_a_complete_pair() -> None:
    stream = _Interrupted()
    response = httpx.Response(200, stream=stream)
    guard = _Guard(_headers(_SYNTHETIC), _expected_body("search", {}))
    await guard.before_send(_search_request())
    with pytest.raises(httpx.ReadError):
        await guard.after_receive(response)
    assert stream.closed and response.is_closed and guard.report.completed == 0
    with pytest.raises(_Rejected, match="^contract_failure$"):
        guard.verify("search", [KeywordSearchHit("https://example.test/", snippet="A real result")])


@pytest.mark.parametrize(
    ("scenario", "category", "status", "completed"),
    [
        ("redirect", "upstream_rejection", 307, 1),
        ("unavailable", "upstream_rejection", 503, 1),
        ("timeout", "timeout", None, 0),
        ("connect", "transport_failure", None, 0),
        ("interrupted", "transport_failure", 200, 0),
        ("malformed", "contract_failure", 200, 1),
        ("close", "cleanup_failure", 200, 1),
        ("simulated", "blocked_dispatch", 200, 1),
    ],
)
async def test_probe_reports_safe_failure_without_exception_context(
    scenario: str,
    category: str,
    status: int | None,
    completed: int,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def respond(_: httpx.Request) -> httpx.Response:
        if scenario == "timeout":
            raise httpx.ReadTimeout(_SYNTHETIC)
        if scenario == "connect":
            raise httpx.ConnectError(_SYNTHETIC)
        if scenario == "interrupted":
            return httpx.Response(200, stream=_Interrupted())
        if scenario in ("close", "simulated"):
            return httpx.Response(200, json=_pair("search"))
        return httpx.Response(status or 200, text=_SYNTHETIC)

    class Transport(_MockTransport):
        async def aclose(self) -> None:
            await super().aclose()
            if scenario == "close":
                raise RuntimeError(_SYNTHETIC)

    transport = Transport(respond)
    probe = _probe

    async def offline(stage: _Stage, _env: Mapping[str, str], *, report: _Report) -> None:
        await probe(stage, _ENV, transport=transport, report=report)

    with (
        patch(__name__ + "._probe", offline),
        pytest.raises(pytest.fail.Exception) as failed,
    ):
        await _live("search", caplog)
    assert transport.sends == 1 and transport.closed
    assert failed.value.__context__ is None and not failed.value.pytrace
    size = int(scenario == "simulated")
    assert str(failed.value) == (
        f"stage=search outcome={category} status={status} attempts=1 permitted=1 "
        f"completed={completed} results={size}"
    )


async def test_probe_closes_on_timeout() -> None:
    async def yield_control(_: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0)
        return httpx.Response(200, json=_pair("search"))

    transport = _MockTransport(yield_control)
    with patch(__name__ + "._TOTAL_TIMEOUT", 0), pytest.raises(TimeoutError):
        await _probe("search", _ENV, transport=transport)
    assert transport.closed


async def test_probe_closes_on_cancellation() -> None:
    async def cancel(_: httpx.Request) -> httpx.Response:
        task = asyncio.current_task()
        assert task is not None
        task.cancel()
        await asyncio.sleep(0)
        pytest.fail("cancellation did not propagate")

    transport = _MockTransport(cancel)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.create_task(_probe("fetch", _ENV, transport=transport))
    assert transport.sends == 1 and transport.closed
