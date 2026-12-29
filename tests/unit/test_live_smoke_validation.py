"""Offline coverage for live probe response validation and LLM configuration."""

import asyncio
import json
import os
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import httpx
import pytest

from agent_search_gateway.providers.native.youcom import common as youcom
from agent_search_gateway.providers.native.youcom.mcp import tool_request
from agent_search_gateway.storage.url_store import URLStatus
from tests.integration import test_live_alphaxiv_epochal as alpha
from tests.integration import test_live_deepseek as deepseek
from tests.integration import test_live_instance_workflow as workflow
from tests.integration import test_live_langsearch as langsearch
from tests.integration import test_live_new_web_providers as web_smoke
from tests.integration import test_live_rate_limits_and_inputs as inputs
from tests.integration import test_live_tavily_and_openai as tavily
from tests.integration import test_live_zenrows_decodo as zenrows
from tests.integration.test_live_rate_limits_and_inputs import (
    _agent_reply_error,
    _llm_probe_settings,
)
from tests.support import live_config
from tests.support.agent_cli import read_cli_events, write_recording_cli
from tests.support.http import llm_text_response
from tests.support.live_config import key_env


@pytest.mark.parametrize("stage", ["search", "fetch"])
async def test_missing_credentials_skip_live_entrypoints_before_dispatch(
    stage: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    for module in (deepseek, zenrows, alpha):
        monkeypatch.setattr(module, "os", SimpleNamespace(environ={}))
    worker = Mock(side_effect=AssertionError("unexpected worker"))
    monkeypatch.setattr(alpha, "_run_live", worker)
    with pytest.raises(pytest.skip.Exception, match="zero attempts"):
        await getattr(deepseek, f"test_live_deepseek_{stage}")(tmp_path, caplog)
    for provider in ("zenrows", "decodo"):
        with pytest.raises(pytest.skip.Exception, match="zero attempts"):
            await getattr(zenrows, f"test_live_{stage}")(provider, tmp_path, caplog)
    for provider in ("alphaxiv", "epochal"):
        with pytest.raises(pytest.skip.Exception, match="zero attempts"):
            getattr(alpha, f"test_live_{provider}_{stage}")(tmp_path)
    worker.assert_not_called()


async def test_missing_service_settings_report_no_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for module in (tavily, inputs, langsearch, web_smoke):
        monkeypatch.setattr(module, "os", SimpleNamespace(environ={}))
    with pytest.raises(pytest.skip.Exception, match="OPENROUTER_API_KEY.*zero attempts"):
        await tavily.test_live_openai_chat_response_shape()
    with pytest.raises(pytest.skip.Exception, match="OPENAI_API_KEY.*zero attempts"):
        await inputs.test_live_llm_large_input()
    with pytest.raises(pytest.skip.Exception, match="zero attempts"):
        await langsearch.test_live_langsearch_search(tmp_path)
    with pytest.raises(pytest.skip.Exception, match="OPEN_WEBSEARCH_API_URL.*zero attempts"):
        await web_smoke.test_live_search_returns_valid_urls("open_websearch")
    monkeypatch.setattr(live_config, "shutil", SimpleNamespace(which=lambda _, *, path: None))
    with pytest.raises(pytest.skip.Exception, match="zero attempts"):
        await inputs.test_live_agent_large_input(monkeypatch)


@pytest.mark.parametrize("case", ["ready", "capped", "missing", "failed"])
async def test_agent_probe_uses_only_the_selected_template_member(
    case: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    template = tmp_path / "example.toml"
    source = f"""
[retry]
max_attempts = 3
[input_limits]
agent_prompt_bytes = 32768
[[providers.antigravity.credentials]]
command = "A"
timeout_seconds = {300 if case == "capped" else 11}
max_concurrency = 2
rate_limits = [{{requests = 1, period_seconds = 10}}]
pass_env = ["ASG_TEST_A", "HTTPS_PROXY"]
[[providers.antigravity.credentials]]
command = "B"
timeout_seconds = 17
max_concurrency = 1
pass_env = ["ASG_TEST_B"]
[[providers.antigravity.instances]]
name = "other"
interface = "web"
model = "other-model"
[[providers.antigravity.instances]]
name = "web"
interface = "web"
model = "selected-model"
"""
    template.write_text(source, encoding="utf-8")
    monkeypatch.setattr(live_config, "TEMPLATE", template)
    markers = ("ASG_TEST_A", "ASG_TEST_B", "ASG_TEST_EXTRA", "HTTPS_PROXY", "http_proxy")
    env = dict.fromkeys(markers, "PRIVATE_VALUE")
    env.update(HOME=str(tmp_path), PATH=str(tmp_path))
    monkeypatch.setattr(os, "environ", env)
    for name in ("A", "B"):
        if case != "missing" or name != "A":
            write_recording_cli(tmp_path, name, {"selected-model": '{"ok":true}'}, markers)
    if case == "failed":
        (tmp_path / "fail-A").touch()

    sizes: list[int] = []
    spawn = asyncio.create_subprocess_exec

    async def synthetic_only(program: str, *args: str, **kwargs: Any) -> asyncio.subprocess.Process:
        sizes.append(len(args[args.index("-p") + 1].encode("utf-8")))
        assert program == str(tmp_path / "A")
        return await spawn(program, *args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", synthetic_only)
    try:
        if case == "failed":
            with pytest.raises(pytest.fail.Exception, match="nonzero_exit"):
                await inputs.test_live_agent_large_input(monkeypatch)
        else:
            await inputs.test_live_agent_large_input(monkeypatch)
    except pytest.skip.Exception as exc:
        assert case == "missing" and "zero attempts" in str(exc)
    else:
        assert case != "missing"

    assert template.read_text(encoding="utf-8") == source
    assert len(live_config.provider_template("antigravity")["credentials"]) == 2
    events = read_cli_events(tmp_path)
    captured = capsys.readouterr()
    assert not captured.err
    if case == "missing":
        assert not sizes and not events and not captured.out
        return
    assert [(e.kind, e.command) for e in events] == [("start", "A"), ("end", "A")]
    timeout = "120s" if case == "capped" else "11s"
    assert events[0].options == ["--print-timeout", timeout, "--model", "selected-model"]
    assert events[0].flags == ["ASG_TEST_A", "HTTPS_PROXY", "http_proxy"]
    assert "PRIVATE" not in captured.out and "ARTICLE_START" not in captured.out
    report = json.loads(captured.out)
    assert report["category"] == ("nonzero_exit" if case == "failed" else "success")
    assert report["attempts"] == len(sizes) == 1
    assert report["input_sent_bytes"] == sizes[0] == 32768
    assert report["input_original_bytes"] > sizes[0]
    assert report["input_truncated"] and report["preview_sent_bytes_match"]


def test_llm_smoke_prefers_configured_openrouter_free_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-key")
    monkeypatch.delenv("OPENROUTER_MODEL", raising=False)
    monkeypatch.delenv("OPENROUTER_BASE_URL", raising=False)

    key, model, base = _llm_probe_settings()

    assert key.reveal() == "test-openrouter-key"
    assert model == "openrouter/free"
    assert base == "https://openrouter.ai/api"


def test_llm_smoke_respects_openrouter_model_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")
    monkeypatch.setenv("OPENROUTER_MODEL", "example/model:free")
    monkeypatch.setenv("OPENROUTER_BASE_URL", "https://example.test/api/v1")

    _, model, base = _llm_probe_settings()

    assert model == "example/model:free"
    assert base == "https://example.test/api/v1"


def test_llm_smoke_uses_openai_without_openrouter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-key")
    monkeypatch.setenv("OPENAI_MODEL", "gpt-4o-mini")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.openai.com")

    key, model, base = _llm_probe_settings()

    assert key.reveal() == "test-openai-key"
    assert model == "gpt-4o-mini"
    assert base == "https://api.openai.com"


@pytest.mark.parametrize(
    "reply",
    [
        '{"ok": false}',
        '```json\n{"ok": true}\n```',
        '  ```JSON\r\n{"ok": false, "reason": "short"}\r\n```\n',
        '```\n{"ok": true}\n```',
    ],
)
def test_agent_smoke_accepts_one_json_decision(reply: str) -> None:
    assert _agent_reply_error(reply) is None


@pytest.mark.parametrize(
    ("reply", "error"),
    [
        ('Explanation\n```json\n{"ok": true}\n```', "invalid_json"),
        ('```json\n{"ok": true}\n```\nExtra', "invalid_json"),
        ('```json\n{"ok": true}\n```\n```json\n{"ok": false}\n```', "invalid_json"),
        ('```text\n{"ok": true}\n```', "invalid_json"),
        ('```json\n{"ok": true}', "invalid_json"),
        ('```json\n{"ok": true,}\n```', "invalid_json"),
        ('{"ok": true, "value": NaN}', "invalid_json"),
        ('[{"ok": true}]', "response_not_object"),
        ("```json\n{}\n```", "invalid_ok_field"),
        ('{"ok": 1}', "invalid_ok_field"),
    ],
)
def test_agent_smoke_classifies_invalid_decisions(reply: str, error: str) -> None:
    assert _agent_reply_error(reply) == error


@pytest.mark.parametrize("search_sets_cookie", [False, True], ids=["stateless", "search-cookie"])
async def test_youcom_mcp_smoke_uses_search_url_for_extract(
    search_sets_cookie: bool, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("YDC_API_KEY", "PRIVATE_AUTH")
    target = "https://example.test/PRIVATE_TARGET"
    calls: list[tuple[str, dict[str, object]]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        message = json.loads(request.content)
        tool = message["params"]["name"]
        calls.append((tool, message["params"]["arguments"]))
        assert str(request.url) == "https://api.you.com/mcp/free"
        assert "PRIVATE_AUTH" not in request.headers.values()
        assert "cookie" not in request.headers
        payload: object
        if tool == "you-search":
            rows = [
                {"url": target, "title": "PRIVATE_TITLE", "contents": {"highlights": ["PRIVATE"]}},
                {"url": "https://example.test/other"},
            ]
            payload = {"results": {"web": rows}}
        else:
            payload = {
                "output": {"url": target, "contents": {"full_page": {"markdown": "PRIVATE_BODY"}}}
            }
        headers = (
            {"Set-Cookie": "edge=PRIVATE_COOKIE; Path=/; Secure"}
            if search_sets_cookie and tool == "you-search"
            else {}
        )
        return httpx.Response(
            200,
            headers=headers,
            json={"jsonrpc": "2.0", "id": message["id"], "result": {"structuredContent": payload}},
        )

    assert await web_smoke._run_youcom_mcp("PRIVATE_QUERY", httpx.MockTransport(respond))
    assert calls == [
        ("you-search", {"query": "PRIVATE_QUERY"}),
        ("you-extract", {"url": target}),
    ]
    captured = capsys.readouterr()
    assert "PRIVATE" not in captured.out + captured.err
    search, extract = map(json.loads, captured.out.splitlines())
    for stage, row in (("search", search), ("extract", extract)):
        assert row == {
            "provider": "youcom",
            "protocol": "mcp",
            "protocol_version": "2026-07-28",
            "stage": stage,
            "status": "PASS",
            "category": "success",
            "request_count": 1,
            "elapsed_ms": row["elapsed_ms"],
            **({"hits": 2} if stage == "search" else {"content_length": len("PRIVATE_BODY")}),
        }
        assert isinstance(row["elapsed_ms"], int) and row["elapsed_ms"] >= 0


@pytest.mark.parametrize(
    ("destination", "headers"),
    [
        ("https://other.test/mcp/free", {}),
        (str(httpx.URL(scheme="https", host="api.you.com", path="/mcp")), {}),
        ("https://api.you.com/mcp/free?", {}),
        ("https://api.you.com/mcp/free/", {}),
        ("https://api.you.com/mcp/free#PRIVATE", {}),
        ("https://api.you.com/mcp/free?query=PRIVATE", {}),
        (str(httpx.URL(web_smoke._MCP_ENDPOINT).copy_with(username="PRIVATE")), {}),
        ("https://api.you.com:8443/mcp/free", {}),
        (None, {"Authorization": "Payment PRIVATE"}),
        (None, {"X-API-Key": "PRIVATE"}),
        (None, {"Payment-Signature": "PRIVATE"}),
        (None, {"X-Payment": "PRIVATE"}),
        (None, {"Cookie": "PRIVATE"}),
        (None, {"Mcp-Session-Id": "PRIVATE"}),
        (None, {"Mcp-Method": "tools/list"}),
        (None, {"Proxy-Authorization": "PRIVATE"}),
        (None, {"Mcp-Name": "you-extract"}),
        (None, {"MCP-Protocol-Version": "PRIVATE"}),
        (None, {"Host": "other.test"}),
        (None, {"Content-Type": "text/plain"}),
        (None, {"Accept": "text/html"}),
    ],
    ids=lambda value: "destination" if isinstance(value, str) else None,
)
async def test_youcom_mcp_smoke_blocks_unexpected_destinations(
    destination: str | None,
    headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dispatched = 0

    def altered(
        rpc_id: str, name: str, args: Mapping[str, object]
    ) -> tuple[dict[str, str], dict[str, object]]:
        expected, body = tool_request(rpc_id, name, args)
        return {**expected, **headers}, body

    if destination is not None:
        monkeypatch.setattr(youcom, "_FREE_ENDPOINT", destination)
    monkeypatch.setattr(youcom, "tool_request", altered)

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal dispatched
        dispatched += 1
        return httpx.Response(500)

    assert not await web_smoke._run_youcom_mcp("PRIVATE_QUERY", httpx.MockTransport(respond))
    assert dispatched == 0
    output = capsys.readouterr()
    assert "PRIVATE" not in output.out + output.err
    search, extract = map(json.loads, output.out.splitlines())
    assert (search["status"], search["category"], search["request_count"]) == (
        "FAIL",
        "request_guard",
        0,
    )
    assert (extract["status"], extract["request_count"]) == ("SKIP", 0)


@pytest.mark.parametrize(
    ("case", "failed_stage", "category"),
    [
        ("empty", "search", "empty"),
        ("invalid_url", "search", "empty"),
        ("malformed_search", "search", "invalid_envelope"),
        ("quota", "search", "rate_limited"),
        ("redirect", "search", "http_status"),
        ("wrong_id", "search", "invalid_envelope"),
        ("rpc", "search", "rpc_error"),
        ("tool", "extract", "tool_error"),
        ("page_empty", "extract", "empty"),
        ("page_mismatch", "extract", "no_match"),
        ("transport", "extract", "transport"),
    ],
)
async def test_youcom_mcp_smoke_reports_contract_failure_safely(
    case: str, failed_stage: str, category: str, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[str] = []
    target = "https://example.test/PRIVATE_TARGET"

    def respond(request: httpx.Request) -> httpx.Response:
        message = json.loads(request.content)
        stage = message["params"]["name"].removeprefix("you-")
        calls.append(stage)
        headers = {"Mcp-Session-Id": "PRIVATE_SESSION", "MCP-Protocol-Version": "PRIVATE_VERSION"}
        rpc_id = message["id"]
        if stage == failed_stage:
            if case in {"quota", "redirect"}:
                return httpx.Response(
                    429 if case == "quota" else 307,
                    headers={**headers, "Location": "https://example.test/PRIVATE_LOCATION"},
                    text="PRIVATE_ERROR",
                )
            if case == "rpc":
                return httpx.Response(
                    200,
                    headers=headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "error": {"code": -32602, "message": "PRIVATE_ERROR"},
                    },
                )
            if case == "tool":
                return httpx.Response(
                    200,
                    headers=headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "result": {
                            "isError": True,
                            "content": [{"type": "text", "text": "PRIVATE_ERROR"}],
                        },
                    },
                )
            if case == "transport":
                raise httpx.ConnectError("PRIVATE_EXCEPTION")
            if case == "wrong_id":
                rpc_id = "PRIVATE_ID"
        payload: object
        if stage == "search":
            rows = [{"url": target, "title": "PRIVATE_TITLE"}]
            if case == "empty":
                rows = []
            elif case == "invalid_url":
                rows = [{"url": "PRIVATE_INVALID"}]
            payload = {} if case == "malformed_search" else {"results": {"web": rows}}
        else:
            payload = {
                "output": {
                    "url": target if case == "page_empty" else "https://example.test/PRIVATE_WRONG",
                    "contents": {
                        "full_page": {"markdown": " " if case == "page_empty" else "PRIVATE_BODY"}
                    },
                }
            }
        return httpx.Response(
            200,
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": {"structuredContent": payload},
            },
        )

    assert not await web_smoke._run_youcom_mcp("PRIVATE_QUERY", httpx.MockTransport(respond))
    assert calls == (["search"] if failed_stage == "search" else ["search", "extract"])
    captured = capsys.readouterr()
    assert "PRIVATE" not in captured.out + captured.err
    search, extract = map(json.loads, captured.out.splitlines())
    failed = search if failed_stage == "search" else extract
    assert (failed["stage"], failed["status"], failed["category"], failed["request_count"]) == (
        failed_stage,
        "FAIL",
        category,
        1,
    )
    if failed_stage == "search":
        assert (extract["status"], extract["category"], extract["request_count"]) == (
            "SKIP",
            "search_failed",
            0,
        )
    else:
        assert (search["status"], search["request_count"]) == ("PASS", 1)


async def test_youcom_mcp_smoke_keeps_error_body_unread(capsys: pytest.CaptureFixture[str]) -> None:
    class ErrorStream(httpx.AsyncByteStream):
        read = False

        async def __aiter__(self) -> AsyncIterator[bytes]:
            self.read = True
            yield b"PRIVATE_RESPONSE"

    stream = ErrorStream()
    transport = httpx.MockTransport(lambda _: httpx.Response(429, stream=stream))
    assert not await web_smoke._run_youcom_mcp("PRIVATE_QUERY", transport)
    assert not stream.read
    assert "PRIVATE" not in capsys.readouterr().out


def test_workflow_probe_rejects_synthetic_processing_evidence() -> None:
    trace = workflow.Trace(
        attempts=[
            workflow.Attempt("search", "search", status=200),
            workflow.Attempt("cold", "extract", status=200),
        ],
        status_matches=True,
        before=URLStatus.NEED_FETCH,
        cold=URLStatus.READY,
        warm=URLStatus.READY,
        same_body=True,
    )
    assert trace.result() == "missing_processing"
    trace.attempts.extend(
        workflow.Attempt("cold", stage, status=200)
        for stage in ("judge", "content_clean", "safety")
    )
    assert trace.result() == "verified"
    trace.attempts.append(workflow.Attempt("cold", "safety", status=200, has_error=True))
    assert trace.result() == "missing_processing"
    trace.attempts.append(workflow.Attempt("cold", "safety", member=2, status=200))
    assert trace.result() == "verified"
    del trace.attempts[-2:]
    trace.status_matches = False
    assert trace.result() == "status_mismatch"
    trace.status_matches = True
    trace.before = URLStatus.NEED_JUDGE
    assert trace.result() == "search_body"
    trace.before = URLStatus.NEED_FETCH
    trace.attempts.append(workflow.Attempt("warm", "extract", status=200))
    assert trace.result() == "cache_miss"
    trace.attempts.pop()
    trace.warm = URLStatus.NEED_FETCH
    assert trace.result() == "cache_miss"
    trace.warm = URLStatus.READY
    trace.attempts[1].status = None
    assert trace.result() == "missing_extract"
    trace.attempts[1].status = 200
    trace.attempts[0].status = 503
    assert trace.result() == "missing_search"
    trace.attempts[0].status = 200
    trace.attempts.pop()
    assert trace.result() == "missing_processing"


def _workflow_env() -> dict[str, str]:
    return {
        "WEB_SEARCH_RUN_INTEGRATION": "1",
        key_env("tavily"): "fixture",
        key_env("openai_main"): "PRIVATE_TEMPLATE",
    }


@pytest.fixture
def processing_copy(tmp_path: Path) -> dict[str, str]:
    path = tmp_path / "private.toml"
    source = """
[providers.gateway]
type = "llm"
use_proxy = false
credential_strategy = "fill_first"
[[providers.gateway.instances]]
name = "custom"
interface = "processing"
protocol = "openai"
endpoint = "chat_completions"
model = "PRIVATE_MODEL"
enabled = true
[[providers.gateway.credentials]]
api_url = "https://gateway.test"
api_key_env = "ONE"
max_concurrency = 2
[[providers.gateway.credentials]]
api_url = "https://gateway.test"
api_key_env = "TWO"
max_concurrency = 3
[fetch_llm]
providers = [{provider = "gateway", instance = "custom"}]
provider_strategy = "fill_first"
"""
    path.write_text(source, encoding="utf-8")
    env = _workflow_env()
    env.update(ASG_LIVE_PROCESSING_CONFIG=str(path), ONE="PRIVATE_A", TWO="PRIVATE_B")
    return env


def test_workflow_processing_copy_preserves_explicit_pool(processing_copy: dict[str, str]) -> None:
    path = Path(processing_copy["ASG_LIVE_PROCESSING_CONFIG"])
    source = path.read_text(encoding="utf-8")
    config = workflow._config(processing_copy)
    native, llm = config.providers
    assert [row.key.instance for row in native.instances] == ["search", "extract"]
    assert llm.name == "gateway" and not llm.use_proxy
    assert llm.credential_strategy == "fill_first"
    assert [member.max_concurrency for member in llm.credentials] == [2, 3]
    assert [member.api_key_env for member in llm.http_credentials] == ["ONE", "TWO"]
    assert config.fetch_llm.public_pool.keys == (llm.instances[0].key,)
    assert config.fetch_llm.public_pool.provider_strategy == "fill_first"
    assert path.read_text(encoding="utf-8") == source


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("enabled = true", "enabled = false"),
        ("enabled = true", ""),
        ('instance = "custom"', 'instance = "unknown"'),
        ("https://gateway.test", "https://gateway.test?PRIVATE"),
        ("[providers.gateway]", "[providers.other]\n[providers.gateway]"),
    ],
)
async def test_workflow_rejects_unconfirmed_processor_before_dispatch(
    processing_copy: dict[str, str],
    field: str,
    replacement: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = Path(processing_copy["ASG_LIVE_PROCESSING_CONFIG"])
    source = path.read_text(encoding="utf-8")
    path.write_text(source.replace(field, replacement), encoding="utf-8")

    def reject(request: httpx.Request) -> httpx.Response:
        pytest.fail("unexpected dispatch")

    with pytest.raises(pytest.fail.Exception, match="configuration_error"):
        await workflow.run_probe(processing_copy, transport=httpx.MockTransport(reject))
    output = capsys.readouterr()
    assert "PRIVATE" not in output.out + output.err
    assert json.loads(output.out)["request_count"] == 0


@pytest.mark.parametrize("custom", [False, True], ids=["template", "private-copy"])
async def test_workflow_runs_cold_public_hit_through_daemon(
    custom: bool,
    processing_copy: dict[str, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = "https://docs.python.org/3/library/colorsys.html"
    rows = [
        {"url": "https://private.test/", "content": "PRIVATE_OUTSIDE"},
        {"url": "https://docs.python.org/3/library/re.html?PRIVATE", "content": "PRIVATE_ARGS"},
        {
            "url": "https://docs.python.org/3/library/abc.html",
            "content": "PRIVATE_FIRST",
            "raw_content": "PRIVATE_EXISTING",
        },
        {"url": target, "content": "PRIVATE_SECOND"},
    ]
    requests: list[httpx.Request] = []
    replies = iter(('{"ok":true}', "PRIVATE_ARTICLE", '{"ok":true}'))

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/search":
            return httpx.Response(200, json={"results": rows})
        if request.url.path == "/extract":
            hit = {"url": target, "raw_content": "PRIVATE_RAW"}
            return httpx.Response(200, json={"results": [hit]})
        return llm_text_response(request, next(replies))

    env = processing_copy if custom else _workflow_env()
    if custom:
        del env[key_env("openai_main")]
    await workflow.run_probe(env, transport=httpx.MockTransport(respond))
    expected_host = "gateway.test" if custom else "api.openai.com"
    assert {request.url.host for request in requests[2:]} == {expected_host}
    assert [request.url.path for request in requests] == [
        "/search",
        "/extract",
        "/v1/chat/completions",
        "/v1/chat/completions",
        "/v1/chat/completions",
    ]
    assert json.loads(requests[1].content)["urls"] == [target]
    captured = capsys.readouterr()
    for private in ("PRIVATE", "https://", "site:", "colorsys", "gpt-4o-mini"):
        assert private not in captured.out + captured.err
    report = json.loads(captured.out)
    assert report["mode"] == "simulated"
    assert report["category"] == "verified" and report["status_matches"]
    assert report["hits"] == 4 and report["cached_hits"] == 1
    assert report["request_count"] == 5
    assert report["extract_count"] == 1 and report["processing_count"] == 3
    assert report["warm_request_count"] == 0
    assert report["before"] == "need_fetch" and report["cold"] == report["warm"] == "ready"
    assert report["same_body"] and report["cleanup"]
    assert report["attempts"] == [
        {"phase": phase, "stage": stage, "member": 1, "status": 200, "has_error": False}
        for phase, stage in [
            ("search", "search"),
            ("cold", "extract"),
            ("cold", "judge"),
            ("cold", "content_clean"),
            ("cold", "safety"),
        ]
    ]


@pytest.mark.parametrize(
    ("failed_stage", "category"),
    [
        ("judge", "missing_processing"),
        ("content_clean", "missing_processing"),
        ("safety", "missing_processing"),
        ("search", "missing_search"),
        ("extract", "missing_extract"),
    ],
)
async def test_workflow_rejects_error_beside_valid_stage_data(
    failed_stage: str, category: str, capsys: pytest.CaptureFixture[str]
) -> None:
    target = "https://docs.python.org/3/library/colorsys.html"
    replies = iter(
        [("judge", '{"ok":true}'), ("content_clean", "PRIVATE_ARTICLE"), ("safety", '{"ok":true}')]
    )

    def respond(request: httpx.Request) -> httpx.Response:
        stage = request.url.path.removeprefix("/")
        payload: dict[str, object]
        if stage == "search":
            payload = {"results": [{"url": target, "content": "PRIVATE_RESULT"}]}
        elif stage == "extract":
            payload = {"results": [{"url": target, "raw_content": "PRIVATE_RAW"}]}
        else:
            stage, reply = next(replies)
            payload = llm_text_response(request, reply).json()
        payload["error"] = {"message": "PRIVATE_ERROR"} if stage == failed_stage else None
        return httpx.Response(200, json=payload)

    with pytest.raises(pytest.fail.Exception, match=category):
        await workflow.run_probe(_workflow_env(), transport=httpx.MockTransport(respond))
    captured = capsys.readouterr()
    assert "PRIVATE" not in captured.out + captured.err
    report = json.loads(captured.out)
    assert report["same_body"] and report["cleanup"]
    assert report["request_count"] == 5
    assert [call["stage"] for call in report["attempts"] if call["has_error"]] == [failed_stage]


@pytest.mark.parametrize(
    ("case", "category", "attempts"),
    [
        ("foreign", "no_suitable_url", 1),
        ("cached", "search_body", 1),
        ("rejected", "business_rejection", 3),
        ("upstream", "dependency_error", 3),
        ("wrong_path", "request_guard", 2),
    ],
)
async def test_workflow_reports_unverified_without_leaking_content(
    case: str,
    category: str,
    attempts: int,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if case == "wrong_path":
        monkeypatch.setattr(
            "agent_search_gateway.runtime.resources.OpenAIChatCompletionsClient._endpoint_suffix",
            "/unexpected",
        )
    target = "https://docs.python.org/3/library/abc.html"
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        hit = {"url": target, "content": "PRIVATE_RESULT"}
        if case == "foreign":
            hit["url"] = "https://docs.python.org.evil.test/3/library/abc.html"
        if case == "cached" or request.url.path == "/extract":
            hit["raw_content"] = "PRIVATE_BODY"
        if request.url.path == "/v1/chat/completions":
            if case == "upstream":
                return httpx.Response(400, text="PRIVATE_ERROR")
            return llm_text_response(request, '{"ok":false}')
        return httpx.Response(200, json={"results": [hit]})

    with pytest.raises(pytest.fail.Exception, match=category):
        await workflow.run_probe(_workflow_env(), transport=httpx.MockTransport(respond))
    captured = capsys.readouterr()
    assert "PRIVATE" not in captured.out + captured.err
    report = json.loads(captured.out)
    assert report["category"] == category and report["cleanup"]
    assert report["request_count"] == len(calls) == attempts
    assert report["warm"] is None
    if case == "upstream":
        assert report["attempts"][-1]["status"] == 400


async def test_workflow_never_uses_default_credentials_for_an_invalid_copy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def reject(request: httpx.Request) -> httpx.Response:
        pytest.fail("unexpected dispatch")

    transport = httpx.MockTransport(reject)
    settings = {"ASG_LIVE_PROCESSING_CONFIG": str(tmp_path / "PRIVATE_MISSING.toml")}
    with pytest.raises(pytest.skip.Exception, match="zero attempts"):
        await workflow.run_probe(settings, transport=transport)
    with pytest.raises(pytest.fail.Exception, match="configuration_error"):
        await workflow.run_probe({**_workflow_env(), **settings}, transport=transport)
    captured = capsys.readouterr()
    assert "PRIVATE" not in captured.out + captured.err
    assert json.loads(captured.out)["request_count"] == 0
