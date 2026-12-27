"""Offline controls for the four opt-in alphaXiv and Epochal probes."""

import json
import multiprocessing
import os
import runpy
import time
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from agent_search_gateway.config.resolve import ResolvedConfig
from agent_search_gateway.errors import UNAVAILABLE_MESSAGE
from agent_search_gateway.providers.native.alphaxiv import transport as mcp
from agent_search_gateway.runtime.assembly import Runtime
from agent_search_gateway.storage.paths import RuntimePaths
from tests.integration import test_live_alphaxiv_epochal as live
from tests.support.alphaxiv import AlphaXivRecorder, read_call, tool_response

_KEY = "private-test-key"
_ENV = {"ALPHAXIV_API_KEY": _KEY, "EPOCHAL_API_KEY": _KEY}
_PAPER = (
    "Attention Is All You Need\nIntroduction\n" + "multi-head attention " * 600 + "\nReferences"
)
_PAGE = "# asyncio\n" + "Write concurrent code using the async/await syntax. " * 12
_ROW = {"url": "https://example.org/", "snippet": "Example documentation."}
_CASES = ["alphaxiv_search", "alphaxiv_fetch", "epochal_search", "epochal_fetch"]


def test_a_surviving_lookup_cannot_prove_discovery() -> None:
    report = live._Report("alphaxiv_search", simulated=True)
    report.admitted = 1
    report.cleanup = True
    report.attempts = {
        "lookup_paper": live._Attempt(status="2xx", outcome="success", hits=1),
        "discover_papers": live._Attempt(status="2xx", outcome="tool_error"),
    }
    assert report.category() == "discover_papers/tool_error"


def test_collection_does_not_need_credentials_or_clients(monkeypatch: pytest.MonkeyPatch) -> None:
    class Guarded(dict[str, str]):
        def get(self, key: str, default: Any = None) -> Any:
            assert key not in _ENV
            return super().get(key, default)

    monkeypatch.setattr(os, "environ", Guarded(WEB_SEARCH_RUN_INTEGRATION="0"))
    with (
        patch.object(Runtime, "build", side_effect=AssertionError),
        patch.object(httpx.AsyncClient, "__init__", side_effect=AssertionError),
    ):
        namespace = runpy.run_path(str(Path(live.__file__)))
    tests = [name for name in namespace if name.startswith("test_")]
    assert tests == [f"test_live_{case}" for case in _CASES]
    for name in tests:
        (mark,) = namespace[name].pytestmark
        assert mark.name == "skipif" and mark.args == (True,)


@pytest.mark.parametrize("case", _CASES)
async def test_missing_key_blocks_all_dispatch(case: str, tmp_path: Path) -> None:
    with patch.object(Runtime, "build", side_effect=AssertionError):
        report = await live._run(case, {}, tmp_path, httpx.MockTransport(_positive))
    assert report.category() == "missing_key"
    assert not report.attempts


def _paper_request() -> httpx.Request:
    return httpx.Request(
        "POST",
        "https://api.alphaxiv.org/mcp/v1",
        headers={
            "Authorization": f"Bearer {_KEY}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-11-25",
            "Accept-Encoding": "identity",
        },
        json={
            "jsonrpc": "2.0",
            "id": "one",
            "method": "tools/call",
            "params": {
                "name": "get_paper_content",
                "arguments": {"url": "https://arxiv.org/abs/1706.03762", "fullText": True},
            },
        },
    )


@pytest.mark.parametrize("mutation", ["tool", "flag", "numeric", "header", "endpoint", "duplicate"])
async def test_bad_request_blocked_before_send(mutation: str) -> None:
    calls = 0

    def count(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return tool_response(request, _PAPER)

    probe = live._Probe("alphaxiv_fetch", simulated=True)
    request = _paper_request()
    body = json.loads(request.content)
    if mutation == "tool":
        body["params"]["name"] = "lookup_paper"
    elif mutation in {"flag", "numeric"}:
        body["params"]["arguments"]["fullText"] = False if mutation == "flag" else 1
    elif mutation == "header":
        request.headers["Authorization"] = "Bearer other"
    elif mutation == "endpoint":
        request.url = httpx.URL("https://unrelated.test/")
    altered = httpx.Request("POST", request.url, headers=request.headers, json=body)
    async with live._Client(probe, _KEY, transport=httpx.MockTransport(count)) as client:
        if mutation == "duplicate":
            await client.send(request)
        with pytest.raises(ValueError, match="request_contract|duplicate_send"):
            await client.send(altered)
    assert calls == int(mutation == "duplicate")
    expected = "duplicate_send" if mutation == "duplicate" else "request_contract"
    assert probe.report.category() == expected


async def _positive(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/v1/search":
        return httpx.Response(200, json={"results": [_ROW]})
    if request.url.path == "/v1/fetch":
        return httpx.Response(200, json={"status": "success", "source": "cached", "content": _PAGE})
    if read_call(request).name == "get_paper_content":
        return tool_response(request, _PAPER, sse=True)
    return await AlphaXivRecorder()(request)


@pytest.mark.parametrize("case", _CASES)
async def test_positive_simulation_is_never_live(case: str, tmp_path: Path) -> None:
    report = await live._run(case, _ENV, tmp_path, httpx.MockTransport(_positive))
    assert report.category() == "simulation_passed", report
    assert report.simulated and report.cleanup and report.admitted
    assert len(report.attempts) == (2 if case == "alphaxiv_search" else 1)
    if case == "epochal_fetch":
        assert report.attempts["fetch"].source == "cached"
    for marker in (_KEY, _PAPER[:20], _PAGE, _ROW["url"], _ROW["snippet"]):
        assert marker not in repr(report)


async def test_discovery_must_validate_its_own_results_after_successful_lookup(
    tmp_path: Path,
) -> None:
    original = live._search

    async def broken_result(runtime: Runtime, paths: RuntimePaths, probe: live._Probe) -> int:
        count = await original(runtime, paths, probe)
        if "discover_papers" in probe.report.attempts:
            raise ValueError("private result failure")
        return count

    with patch.object(live, "_search", broken_result):
        report = await live._run("alphaxiv_search", _ENV, tmp_path, httpx.MockTransport(_positive))
    assert report.cleanup and report.admitted == 1
    assert report.attempts["discover_papers"].hits
    assert report.category() == "discover_papers/not_admitted"
    assert "private result failure" not in repr(report)


async def test_wrong_alphaxiv_instance_is_blocked_before_the_first_send(tmp_path: Path) -> None:
    recorder = AlphaXivRecorder()
    original = live._resolved

    def swapped(case: str, key: str, operation: str) -> ResolvedConfig:
        other = "discover_papers" if operation == "lookup_paper" else "lookup_paper"
        return original(case, key, other)

    with patch.object(live, "_resolved", swapped):
        report = await live._run("alphaxiv_search", _ENV, tmp_path, httpx.MockTransport(recorder))
    assert report.category() == "request_contract"
    assert not recorder.calls and not report.attempts and report.cleanup


async def test_both_alphaxiv_instances_are_checked_before_paid_work(tmp_path: Path) -> None:
    recorder = AlphaXivRecorder()
    original = live._resolved

    def missing(case: str, key: str, operation: str) -> ResolvedConfig:
        if operation == "discover_papers":
            raise ValueError("private invalid configuration")
        return original(case, key, operation)

    with patch.object(live, "_resolved", missing):
        report = await live._run("alphaxiv_search", _ENV, tmp_path, httpx.MockTransport(recorder))
    assert report.category() == "setup_failure"
    assert not recorder.calls and not report.attempts
    assert "private invalid configuration" not in repr(report)


async def test_partial_search_does_not_mask_a_failed_tool(tmp_path: Path) -> None:
    async def partial(request: httpx.Request) -> httpx.Response:
        if read_call(request).name == "discover_papers":
            return tool_response(request, "private failure", is_error=True)
        return await _positive(request)

    report = await live._run("alphaxiv_search", _ENV, tmp_path, httpx.MockTransport(partial))
    assert report.admitted == 1
    assert report.attempts["lookup_paper"].hits == 1
    assert report.category() == "discover_papers/tool_error"
    assert "private failure" not in repr(report)


@pytest.mark.parametrize(
    ("case", "reply", "category"),
    [
        ("epochal_search", {"results": []}, "search/zero_hits"),
        (
            "epochal_fetch",
            {"status": "success", "source": "live", "content": "Example Domain " * 50},
            "fetch/insufficient_text",
        ),
        (
            "epochal_fetch",
            {"status": "success", "source": "live", "content": "asyncio concurrent"},
            "fetch/insufficient_text",
        ),
        (
            "epochal_search",
            {"results": [{"url": "ftp://bad.test", "title": "x"}]},
            "search/zero_hits",
        ),
        ("alphaxiv_fetch", UNAVAILABLE_MESSAGE, "get_paper_content/insufficient_text"),
        ("alphaxiv_fetch", "Abstract\n" + "abstract " * 600, "get_paper_content/insufficient_text"),
        (
            "epochal_fetch",
            {"status": "error", "page_error": {"http_status_code": 503}, "content": _PAGE},
            "fetch/page_error",
        ),
        (
            "epochal_fetch",
            {"status": "success", "source": "private source", "content": _PAGE},
            "fetch/unknown_source",
        ),
    ],
)
async def test_unusable_native_response_cannot_pass(
    case: str, reply: object, category: str, tmp_path: Path
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if isinstance(reply, str):
            return tool_response(request, reply)
        return httpx.Response(200, json=reply)

    report = await live._run(case, _ENV, tmp_path, httpx.MockTransport(respond))
    assert report.category() == category, report
    assert "private source" not in repr(report)


async def test_invalid_epochal_text_cannot_interrupt_observation(tmp_path: Path) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/search":
            rows = [{**_ROW, "snippet": "\ud800"}, _ROW]
            return httpx.Response(200, content=json.dumps({"results": rows}).encode())
        payload = {"status": "success", "source": "live", "content": _PAGE + "\ud800"}
        return httpx.Response(200, content=json.dumps(payload).encode())

    transport = httpx.MockTransport(respond)
    search = await live._run("epochal_search", _ENV, tmp_path, transport)
    assert search.category() == "simulation_passed" and search.admitted == 1
    assert search.attempts["search"].hits == 1
    fetch = await live._run("epochal_fetch", _ENV, tmp_path, transport)
    assert fetch.category() == "fetch/invalid_text"
    assert fetch.cleanup and not fetch.admitted


async def test_cleanup_checks_the_actual_transport(tmp_path: Path) -> None:
    class FailingClose(httpx.MockTransport):
        async def aclose(self) -> None:
            raise RuntimeError("private close failure")

    report = await live._run("epochal_fetch", _ENV, tmp_path, FailingClose(_positive))
    assert report.admitted == 1
    assert report.category() == "incomplete_cleanup"
    assert "private close failure" not in repr(report)


@pytest.mark.parametrize(
    ("case", "operation"),
    [
        ("alphaxiv_search", "lookup_paper"),
        ("alphaxiv_search", "discover_papers"),
        ("alphaxiv_fetch", "get_paper_content"),
        ("epochal_search", "search"),
        ("epochal_fetch", "fetch"),
    ],
)
def test_configuration_isolated_to_one_native_member(case: str, operation: str) -> None:
    resolved = live._resolved(case, _KEY, operation)
    assert resolved.retry.max_attempts == 1
    assert 0 < resolved.retry.request_timeout_seconds < 110
    provider, postprocessor = resolved.providers
    assert provider.kind == "native" and postprocessor.kind == "llm"
    assert [row.interface for row in postprocessor.instances] == ["processing"]
    assert len(provider.credentials) == 1 and provider.name == case.split("_")[0]
    interface = (
        "academic" if case == "alphaxiv_search" else ("web" if case.endswith("search") else "fetch")
    )
    (instance,) = provider.instances
    assert instance.enabled and instance.interface == interface
    assert instance.key.instance == operation == instance.endpoint


@pytest.mark.parametrize("status", [401, 402, 403, 429, 503])
async def test_refused_request_reports_only_safe_status(status: int, tmp_path: Path) -> None:
    calls = 0

    def refuse(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(status, text="private refusal")

    report = await live._run("epochal_fetch", _ENV, tmp_path, httpx.MockTransport(refuse))
    assert report.attempts["fetch"].status == f"{status // 100}xx"
    assert calls == 1 and not report.admitted and report.cleanup
    assert "private refusal" not in repr(report)
    assert report.category().startswith("fetch/")


async def test_unknown_message_reports_structure_without_text(tmp_path: Path) -> None:
    async def respond(request: httpx.Request) -> httpx.Response:
        if read_call(request).name == "discover_papers":
            return tool_response(request, "# private\n**private** (https://private.test)", sse=True)
        return await _positive(request)

    report = await live._run("alphaxiv_search", _ENV, tmp_path, httpx.MockTransport(respond))
    assert report.category() == "discover_papers/unrecognized_layout"
    attempt = report.attempts["discover_papers"]
    assert attempt.media == "sse" and attempt.shape["blocks"] == 1
    assert attempt.layout == ("heading", "bold link")
    assert "private" not in repr(report)


async def test_repeated_request_id_blocks_dispatch(tmp_path: Path) -> None:
    recorder = AlphaXivRecorder()
    with patch.object(mcp, "uuid4") as new_id:
        new_id.return_value.hex = "same-id"
        report = await live._run("alphaxiv_search", _ENV, tmp_path, httpx.MockTransport(recorder))
    assert report.category() == "request_contract"
    assert len(recorder.calls) == 1


def _hang(case: str, tmp_path: Path, output: Connection) -> None:
    time.sleep(30)


def test_live_probe_reaps_a_worker_that_never_reports(tmp_path: Path) -> None:
    previous = set(multiprocessing.active_children())
    with patch.object(live, "_worker", _hang):
        report = live._run_live("epochal_fetch", tmp_path, timeout=0.2)
    assert report.category() == "timeout"
    assert not report.cleanup
    assert set(multiprocessing.active_children()) <= previous


def test_live_worker_obeys_opt_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WEB_SEARCH_RUN_INTEGRATION", "0")
    report = live._run_live("epochal_fetch", tmp_path)
    assert report.category() == "not_opted_in"
    assert not report.attempts


async def test_live_gate_cannot_certify_a_simulated_result(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report = await live._run("epochal_fetch", _ENV, tmp_path, httpx.MockTransport(_positive))
    with (
        patch.object(live, "os", environ=_ENV),
        patch.object(live, "_run_live", return_value=report),
        pytest.raises(pytest.fail.Exception, match="simulation_passed"),
    ):
        live._live("epochal_fetch", tmp_path)
    output = capsys.readouterr().out
    assert _KEY not in output and _PAGE not in output
    assert json.loads(output)["controlled_stages"] == ["judge", "safety"]


async def test_runtime_close_error_after_transport_close_still_fails(tmp_path: Path) -> None:
    original = Runtime.aclose

    async def failed_close(runtime: Runtime) -> None:
        await original(runtime)
        raise RuntimeError("private shutdown failure")

    with patch.object(Runtime, "aclose", failed_close):
        report = await live._run("epochal_fetch", _ENV, tmp_path, httpx.MockTransport(_positive))
    assert report.admitted == 1
    assert report.category() == "incomplete_cleanup"
    assert "private shutdown failure" not in repr(report)
