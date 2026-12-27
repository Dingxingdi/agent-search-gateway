"""Offline synthetic evidence checks; no real DeepSeek success is claimed."""

import asyncio
import hashlib
import json
import logging
import os
import runpy
from collections.abc import AsyncIterator
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from agent_search_gateway.cli import commands as cli
from agent_search_gateway.contracts.results import SearchRecord
from agent_search_gateway.runtime.assembly import Runtime
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.storage.result_writer import ResultWriter
from agent_search_gateway.storage.url_store import URLStatus, URLStore
from agent_search_gateway.url_normalization import normalize_url
from tests.integration import test_live_deepseek as live
from tests.integration.test_live_deepseek import (
    _ENDPOINTS,
    _KEY_ENV,
    _QUERY,
    _TARGET,
    _Attempt,
    _body,
    _Cleanup,
    _digest,
    _pair_digest,
    _Probe,
    _resolved,
    _run_case,
    _verify_dispatch,
    _verify_final,
)

_SECRET = "[REDACTED_SECRET]"
_ABSTRACT = "Synthetic summary, not live evidence."
_MARKDOWN = "  # Synthetic document\n\nUnicode: 文 é.\n\n"
_CLEANUP = _Cleanup(2, 2, True, True, True)


def _paths(tmp_path: Path) -> RuntimePaths:
    return RuntimePaths(tmp_path / "config.toml", tmp_path / "daemon.sock", tmp_path / "results")


def _request(stage: str) -> httpx.Request:
    return httpx.Request(
        "POST",
        _ENDPOINTS[stage],
        headers={"Authorization": f"Bearer {_SECRET}"},
        json={"query": _QUERY} if stage == "search" else {"url": _TARGET},
    )


def _response(payload: object, status: int = 200) -> httpx.Response:
    # ASCII JSON escapes allow fixtures containing deliberately invalid Unicode.
    return httpx.Response(status, text=json.dumps(payload))


def _payload(stage: str) -> dict[str, object]:
    return (
        {"results": [{"url": _TARGET, "title": "Example", "summary": _ABSTRACT}]}
        if stage == "search"
        else {"content": _MARKDOWN}
    )


async def _observed(stage: str, payload: object, status: int = 200) -> _Probe:
    probe = _Probe(stage)
    await probe.request(_request(stage), _SECRET)
    await probe.response(_response(payload, status))
    return probe


async def _synthetic(
    stage: str, tmp_path: Path, *, search_body: str = ""
) -> tuple[_Probe, RuntimePaths, URLStore, str]:
    paths, store = _paths(tmp_path), URLStore()
    target = normalize_url(_TARGET)
    if stage == "search":
        probe = await _observed(
            stage,
            {"results": [{"url": _TARGET, "summary": _ABSTRACT, "content": search_body}]},
        )
        await store.admit_candidate(target, _ABSTRACT, raw_content=search_body)
        paths.results_dir.mkdir()
        path = paths.results_dir / "search-a1b2c3d4.jsonl"
        path.write_text(
            json.dumps({"type": "web", "url": _TARGET, "abstract": _ABSTRACT}) + "\n",
            encoding="utf-8",
        )
        stdout = f"{path}\n"
    else:
        probe = await _observed(stage, _payload(stage))
        probe.uncached_before = True
        store.get_or_create(target)
        store.accept_candidate(target, raw_content=_MARKDOWN, content=_MARKDOWN)
        store.mark_ready(target)
        stdout = _MARKDOWN
    return probe, paths, store, stdout


@pytest.fixture
def phase_timeouts(monkeypatch: pytest.MonkeyPatch) -> dict[str, asyncio.Timeout]:
    scopes: dict[str, asyncio.Timeout] = {}
    original = live._phase_timeout

    def capture(phase: str, deadline: float) -> asyncio.Timeout:
        scope = original(phase, deadline)
        scopes[phase] = scope
        return scope

    monkeypatch.setattr(live, "_phase_timeout", capture)
    return scopes


def test_missing_native_dispatch_cannot_be_positive_evidence() -> None:
    # Original behavioral red: the importable no-op did not raise this rejection.
    with pytest.raises(ValueError, match="no_native_dispatch"):
        _verify_dispatch(_Probe("search"))


def test_single_synthetic_dispatch_passes_dispatch_check() -> None:
    probe = _Probe("search")
    probe.attempts.append(
        _Attempt(contract=True, operation="search", method="POST", endpoint=_ENDPOINTS["search"])
    )
    _verify_dispatch(probe)
    # Request identity alone still does not prove a completed native response.
    assert probe.upstream_outcome() == "transport_failure"


def test_import_needs_no_credentials_runtime_or_http(monkeypatch: pytest.MonkeyPatch) -> None:
    class GuardedEnvironment(dict[str, str]):
        def get(self, key: str, default: Any = None) -> Any:
            assert key != _KEY_ENV, "module import read credentials"
            return super().get(key, default)

    monkeypatch.setattr(os, "environ", GuardedEnvironment(WEB_SEARCH_RUN_INTEGRATION="0"))
    with (
        patch.object(Runtime, "build", side_effect=AssertionError("unexpected Runtime")),
        patch.object(httpx.AsyncClient, "__init__", side_effect=AssertionError("unexpected HTTP")),
    ):
        namespace = runpy.run_path(str(Path(live.__file__)))
    assert "pytestmark" not in namespace
    live_tests = [name for name in namespace if name.startswith("test_")]
    assert live_tests == ["test_live_deepseek_search", "test_live_deepseek_fetch"]
    for name in live_tests:
        marks = namespace[name].pytestmark
        assert len(marks) == 1 and marks[0].name == "skipif" and marks[0].args == (True,)


@pytest.mark.parametrize("stage", ["search", "fetch"])
@pytest.mark.parametrize(
    "mutation",
    [
        "method",
        "origin",
        "scheme",
        "path",
        "query",
        "fragment",
        "opposite",
        "missing_auth",
        "wrong_auth",
        "duplicate_auth",
        "extra_field",
        "duplicate_field",
        "changed_input",
        "root_array",
        "invalid_json",
    ],
)
async def test_request_guard_requires_exact_native_contract(stage: str, mutation: str) -> None:
    request = _request(stage)
    method, url, headers, content = request.method, request.url, request.headers, request.content
    field = "query" if stage == "search" else "url"
    value = _QUERY if stage == "search" else _TARGET
    if mutation == "method":
        method = "GET"
    elif mutation == "origin":
        url = url.copy_with(host="unrelated.example.test")
    elif mutation == "scheme":
        url = url.copy_with(scheme="http")
    elif mutation == "path":
        url = url.copy_with(path="/chat/completions")
    elif mutation == "query":
        url = url.copy_with(query=b"extra=1")
    elif mutation == "fragment":
        url = url.copy_with(fragment="extra")
    elif mutation == "opposite":
        opposite = _request("fetch" if stage == "search" else "search")
        url, content = opposite.url, opposite.content
    elif mutation == "missing_auth":
        headers = httpx.Headers()
    elif mutation == "wrong_auth":
        headers = httpx.Headers({"Authorization": "Bearer [REDACTED_WRONG_SECRET]"})
    elif mutation == "duplicate_auth":
        headers = httpx.Headers([("Authorization", f"Bearer {_SECRET}")] * 2)
    elif mutation == "extra_field":
        content = json.dumps({field: value, "need_content": True}).encode()
    elif mutation == "duplicate_field":
        member = json.dumps(field) + ":" + json.dumps(value)
        content = ("{" + member + "," + member + "}").encode()
    elif mutation == "changed_input":
        content = json.dumps({field: value + " changed"}).encode()
    elif mutation == "root_array":
        content = b"[]"
    else:
        content = b"{"
    probe = _Probe(stage)
    with pytest.raises(ValueError, match="request_contract"):
        await probe.request(httpx.Request(method, url, headers=headers, content=content), _SECRET)
    assert probe.upstream_outcome() == "request_contract"
    safe = json.dumps([asdict(attempt) for attempt in probe.attempts])
    assert _SECRET not in safe and value not in safe


@pytest.mark.parametrize("stage", ["", "llm", "url-fetch"])
def test_wrong_operation_is_rejected(stage: str) -> None:
    with pytest.raises(ValueError, match="unknown_operation"):
        _Probe(stage)


@pytest.mark.parametrize("stage", ["search", "fetch"])
async def test_excess_attempt_is_blocked_and_clears_prior_success(stage: str) -> None:
    probe = await _observed(stage, _payload(stage))
    assert probe.upstream_outcome() == "success"
    with pytest.raises(ValueError, match="request_count"):
        await probe.request(_request(stage), _SECRET)
    assert probe.upstream_outcome() == "request_count"
    assert not probe.search_pairs and not probe.search_bodies


@pytest.mark.parametrize("stage", ["search", "fetch"])
@pytest.mark.parametrize("route", ["llm", "other_provider", "opposite"])
async def test_bad_dispatch_is_rejected_before_any_transport(stage: str, route: str) -> None:
    calls = 0
    probe = _Probe(stage)

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _response(_payload(stage))

    async def guard(request: httpx.Request) -> None:
        await probe.request(request, _SECRET)

    address = {
        "llm": "https://primary.example.test/v1/chat/completions",
        "other_provider": "https://api.firecrawl.dev/v1/search",
        "opposite": _ENDPOINTS["fetch" if stage == "search" else "search"],
    }[route]
    request = _request(stage)
    request.url = httpx.URL(address)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), event_hooks={"request": [guard]}
    ) as client:
        with pytest.raises(ValueError, match="request_contract"):
            await client.send(request)
    assert calls == 0


@pytest.mark.parametrize("stage", ["search", "fetch"])
@pytest.mark.parametrize("status", [301, 400, 401, 402, 403, 404, 408, 429, 500, 599])
async def test_failure_status_overrides_convincing_body(stage: str, status: int) -> None:
    probe = await _observed(stage, _payload(stage), status)
    expected = {
        401: "authentication_or_refusal",
        402: "insufficient_balance",
        403: "authentication_or_refusal",
        429: "throttling",
    }.get(status, "http_failure")
    assert probe.upstream_outcome() == expected
    assert not probe.search_pairs and probe.attempts[0].body is None


@pytest.mark.parametrize("stage", ["search", "fetch"])
@pytest.mark.parametrize("error", [{}, {"message": "private error"}, "", [], False, 0, "bad"])
async def test_declared_and_malformed_errors_cannot_be_success(stage: str, error: object) -> None:
    probe = await _observed(stage, {**_payload(stage), "error": error})
    assert probe.upstream_outcome() == (
        "declared_error" if isinstance(error, dict) else "schema_mismatch"
    )
    safe = json.dumps(asdict(probe.attempts[0]))
    assert "private error" not in safe
    assert not probe.search_pairs and probe.attempts[0].body is None


@pytest.mark.parametrize("stage", ["search", "fetch"])
@pytest.mark.parametrize("payload", [None, [], "body", 0, {}, {"wrong": "body"}])
async def test_malformed_envelopes_cannot_be_success(stage: str, payload: object) -> None:
    probe = await _observed(stage, payload)
    assert probe.upstream_outcome() == "schema_mismatch"


@pytest.mark.parametrize("stage", ["search", "fetch"])
async def test_invalid_json_and_unassociated_response_fail(stage: str) -> None:
    probe = _Probe(stage)
    with pytest.raises(ValueError, match="response_without_request"):
        await probe.response(_response(_payload(stage)))
    await probe.request(_request(stage), _SECRET)
    await probe.response(httpx.Response(200, text="not JSON"))
    assert probe.upstream_outcome() == "schema_mismatch"
    with pytest.raises(ValueError, match="response_count"):
        await probe.response(_response(_payload(stage)))
    assert probe.upstream_outcome() == "response_count"


@pytest.mark.parametrize("content", [None, "", " \n\t", 1, True, {}, [], "\ud800"])
async def test_fetch_requires_nonblank_utf8_markdown(content: object) -> None:
    probe = await _observed("fetch", {"content": content})
    assert probe.upstream_outcome() == "schema_mismatch"
    assert probe.attempts[0].body is None


@pytest.mark.parametrize("metadata", [{}, {"title": None}, {"title": 99, "url": "not a URL"}])
async def test_fetch_body_is_decisive_without_returned_identity(
    metadata: dict[str, object],
) -> None:
    probe = await _observed("fetch", {**metadata, "content": _MARKDOWN, "error": None})
    assert probe.upstream_outcome() == "success"
    observed = probe.attempts[0].body
    assert observed is not None
    assert observed.utf8_bytes == len(_MARKDOWN.encode("utf-8")) > len(_MARKDOWN)
    assert observed.digest == hashlib.sha256(_MARKDOWN.encode("utf-8")).hexdigest()
    assert _MARKDOWN not in json.dumps(asdict(probe.attempts[0]))


@pytest.mark.parametrize("results", [None, {}, "results", 1])
async def test_search_requires_results_array(results: object) -> None:
    probe = await _observed("search", {"results": results})
    assert probe.upstream_outcome() == "schema_mismatch"


@pytest.mark.parametrize(
    "results",
    [
        [],
        [None, 1],
        [{"title": "No URL"}],
        [{"url": _TARGET}],
        [{"url": _TARGET, "summary": 99}],
        [{"url": _TARGET, "title": "Valid", "content": {}}],
        [{"url": _TARGET, "summary": "\ud800"}],
    ],
)
async def test_empty_or_zero_admitted_search_is_not_positive(results: object) -> None:
    probe = await _observed("search", {"results": results})
    assert probe.upstream_outcome() == "no_usable_results"
    assert probe.attempts[0].admitted == 0 and not probe.search_pairs


async def test_search_independently_projects_fallbacks_wrappers_and_first_body() -> None:
    rows = [
        {"url": "HTTPS://EXAMPLE.ORG/", "title": "Title", "summary": " First ", "snippet": "Short"},
        {"url": _TARGET, "summary": "Later abstract", "content": _MARKDOWN},
        {"url": _TARGET, "summary": "Last abstract", "content": "Last body"},
        {"url": "https://snippet.example.test/", "summary": " ", "snippet": " Snippet "},
        {"url": "https://title.example.test/", "title": " Title "},
        {
            "url": "https://www.google.com/goto?url=https%3A%2F%2FWRAPPED.example.test%2F",
            "summary": "Wrapped",
        },
        {"url": "https://google.com/goto?url=not-a-valid-destination", "summary": "Rejected"},
    ]
    probe = await _observed("search", {"results": rows})
    expected = [
        (_TARGET, "First"),
        ("https://snippet.example.test/", "Snippet"),
        ("https://title.example.test/", "Title"),
        ("https://wrapped.example.test/", "Wrapped"),
    ]
    assert probe.upstream_outcome() == "success"
    assert list(probe.search_pairs.items()) == [
        (_digest(url), _pair_digest(url, abstract)) for url, abstract in expected
    ]
    assert probe.search_bodies == {_digest(_TARGET): _body(_MARKDOWN)}
    assert probe.attempts[0].received == 7 and probe.attempts[0].admitted == 4


@pytest.mark.parametrize("field", ["url", "title", "summary", "snippet"])
async def test_invalid_projected_unicode_is_rejected_per_row(field: str) -> None:
    invalid: dict[str, object] = {"url": "https://bad.example.test/", "title": "Title"}
    invalid[field] = "\ud800"
    valid = {"url": _TARGET, "summary": _ABSTRACT}
    probe = await _observed("search", {"results": [invalid, valid]})
    assert probe.upstream_outcome() == "success"
    assert list(probe.search_pairs.values()) == [_pair_digest(_TARGET, _ABSTRACT)]


@pytest.mark.parametrize("body", ["", "  ", "\ud800"])
async def test_unusable_search_body_does_not_invalidate_metadata(body: str) -> None:
    probe = await _observed(
        "search", {"results": [{"url": _TARGET, "summary": _ABSTRACT, "content": body}]}
    )
    assert probe.upstream_outcome() == "success"
    assert probe.search_pairs and not probe.search_bodies


@pytest.mark.parametrize(
    "url",
    ["relative/path", "ftp://example.test/", "not a URL"],
    ids=["relative", "scheme", "malformed"],
)
async def test_ordinary_invalid_url_fails_provider_staging(url: str) -> None:
    probe = await _observed(
        "search", {"results": [{"url": _TARGET, "summary": "Valid"}, {"url": url, "title": "Bad"}]}
    )
    assert probe.upstream_outcome() == "schema_mismatch"
    assert not probe.search_pairs and not probe.search_bodies


@pytest.mark.parametrize("stage", ["search", "fetch"])
@pytest.mark.parametrize("cancel", [False, True])
async def test_response_read_failure_never_preserves_success(stage: str, cancel: bool) -> None:
    class BrokenStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"partial"
            if cancel:
                raise asyncio.CancelledError
            raise httpx.ReadError("private body failure")

    probe = _Probe(stage)
    await probe.request(_request(stage), _SECRET)
    with pytest.raises(asyncio.CancelledError if cancel else httpx.ReadError):
        await probe.response(httpx.Response(200, stream=BrokenStream()))
    assert probe.upstream_outcome() == "transport_failure"
    assert not probe.search_pairs and probe.attempts[0].body is None


@pytest.mark.parametrize("stage", ["search", "fetch"])
async def test_synthetic_positive_final_records(stage: str, tmp_path: Path) -> None:
    probe, paths, store, stdout = await _synthetic(stage, tmp_path)
    assert _verify_final(probe, paths, store, 0, stdout, "", 1, _CLEANUP) == 1


@pytest.mark.parametrize("separator", ["\u2028", "\u2029"], ids=["line", "paragraph"])
async def test_result_writer_preserves_unicode_line_separators(
    separator: str, tmp_path: Path
) -> None:
    paths, store = _paths(tmp_path), URLStore()
    target = normalize_url(_TARGET)
    abstract = f"First paragraph{separator}Second paragraph"
    probe = await _observed("search", {"results": [{"url": _TARGET, "summary": abstract}]})
    store.admit(target, abstract)
    path = ResultWriter(paths.results_dir).write_mixed_results(
        [SearchRecord(target, abstract)], [], request_id="a1b2c3d4"
    )
    assert separator in path.read_text(encoding="utf-8")
    assert _verify_final(probe, paths, store, 0, f"{path}\n", "", 1, _CLEANUP) == 1


async def test_synthetic_natural_search_body_may_remain_need_judge(tmp_path: Path) -> None:
    probe, paths, store, stdout = await _synthetic("search", tmp_path, search_body=_MARKDOWN)
    record = store.get(normalize_url(_TARGET))
    assert record is not None and record.status is URLStatus.NEED_JUDGE
    assert _verify_final(probe, paths, store, 0, stdout, "", 1, _CLEANUP) == 1


@pytest.mark.parametrize(
    "mutation",
    [
        "outside",
        "wrong_name",
        "invalid_request_id",
        "relative",
        "missing",
        "symlink",
        "bad_json",
        "wrong_type",
        "extra_field",
        "duplicate_field",
        "blank",
        "fabricated_pair",
        "fabricated_url",
        "empty",
        "duplicate_row",
        "absent_store",
        "wrong_state",
        "wrong_body",
    ],
)
async def test_search_validates_actual_result_file_and_store(mutation: str, tmp_path: Path) -> None:
    probe, paths, store, stdout = await _synthetic("search", tmp_path)
    path = Path(stdout.strip())
    line = path.read_text(encoding="utf-8")
    if mutation in {"outside", "wrong_name", "invalid_request_id"}:
        destination = (
            tmp_path / path.name
            if mutation == "outside"
            else paths.results_dir
            / (
                "search-fabricated.jsonl"
                if mutation == "invalid_request_id"
                else "fetch-fabricated.jsonl"
            )
        )
        path.rename(destination)
        stdout = f"{destination}\n"
    elif mutation == "relative":
        stdout = f"results/{path.name}\n"
    elif mutation == "missing":
        path.unlink()
    elif mutation == "symlink":
        outside = tmp_path / "outside.jsonl"
        path.rename(outside)
        path.symlink_to(outside)
    elif mutation == "bad_json":
        path.write_text("not JSON\n", encoding="utf-8")
    elif mutation == "wrong_type":
        path.write_text(json.dumps({**json.loads(line), "type": "paper"}) + "\n")
    elif mutation == "extra_field":
        path.write_text(
            json.dumps({"type": "web", "url": _TARGET, "abstract": _ABSTRACT, "content": "extra"})
            + "\n",
            encoding="utf-8",
        )
    elif mutation == "duplicate_field":
        path.write_text(
            line.rstrip()[:-1] + ',"abstract":' + json.dumps(_ABSTRACT) + "}\n",
            encoding="utf-8",
        )
    elif mutation in {"blank", "fabricated_pair", "fabricated_url"}:
        url = "https://fabricated.example.test/" if mutation == "fabricated_url" else _TARGET
        abstract = " " if mutation == "blank" else "Fabricated pair"
        path.write_text(
            json.dumps({"type": "web", "url": url, "abstract": abstract}) + "\n", encoding="utf-8"
        )
        if abstract.strip():
            store = URLStore()
            store.admit(normalize_url(url), abstract)
    elif mutation == "empty":
        path.write_text("", encoding="utf-8")
    elif mutation == "duplicate_row":
        path.write_text(line * 2, encoding="utf-8")
    elif mutation == "absent_store":
        store = URLStore()
    else:
        target = normalize_url(_TARGET)
        if mutation == "wrong_state":
            store.accept_candidate(target, raw_content="fabricated", content="fabricated")
            store.mark_ready(target)
        else:
            await store.admit_candidate(target, _ABSTRACT, raw_content="fabricated")
    with pytest.raises(ValueError, match="result_file_mismatch"):
        _verify_final(probe, paths, store, 0, stdout, "", 1, _CLEANUP)


@pytest.mark.parametrize(
    ("mutation", "category"),
    [
        ("cached", "preexisting_record"),
        ("unknown_freshness", "preexisting_record"),
        ("no_request", "no_native_dispatch"),
        ("no_response", "transport_failure"),
        ("missing_record", "fetch_not_ready"),
        ("wrong_state", "fetch_not_ready"),
        ("unavailable", "fetch_not_ready"),
        ("body_digest", "fetch_content_mismatch"),
        ("body_bytes", "fetch_content_mismatch"),
        ("substituted_body", "fetch_content_mismatch"),
        ("raw_body", "fetch_content_mismatch"),
        ("stdout", "fetch_content_mismatch"),
        ("code", "cli_failure"),
        ("stderr", "cli_failure"),
    ],
)
async def test_fetch_false_positive_records_fail(
    mutation: str, category: str, tmp_path: Path
) -> None:
    probe, paths, store, stdout = await _synthetic("fetch", tmp_path)
    code, stderr = 0, ""
    if mutation == "cached":
        probe.uncached_before = False
    elif mutation == "unknown_freshness":
        probe.uncached_before = None
    elif mutation == "no_request":
        probe.attempts.clear()
    elif mutation == "no_response":
        probe.attempts[0].status = None
    elif mutation in {"missing_record", "wrong_state", "unavailable"}:
        store = URLStore()
        target = normalize_url(_TARGET)
        if mutation != "missing_record":
            store.get_or_create(target)
            if mutation == "unavailable":
                store.mark_unavailable(target)
    elif mutation in {"body_digest", "body_bytes"}:
        observed = probe.attempts[0].body
        assert observed is not None
        probe.attempts[0].body = (
            replace(observed, digest="0" * 64)
            if mutation == "body_digest"
            else replace(observed, utf8_bytes=1)
        )
    elif mutation in {"substituted_body", "raw_body"}:
        store = URLStore()
        target = normalize_url(_TARGET)
        store.get_or_create(target)
        content = "Substitute" if mutation == "substituted_body" else _MARKDOWN
        store.accept_candidate(target, raw_content="Substitute", content=content)
        store.mark_ready(target)
        stdout = content + ("" if content.endswith("\n") else "\n")
    elif mutation == "stdout":
        stdout += "\n"
    elif mutation == "code":
        code = 1
    else:
        stderr = "even a successful command must not emit errors"
    with pytest.raises(ValueError, match=category):
        _verify_final(probe, paths, store, code, stdout, stderr, 1, _CLEANUP)


@pytest.mark.parametrize("commands", [0, 2])
async def test_exactly_one_command_is_required(commands: int, tmp_path: Path) -> None:
    probe, paths, store, stdout = await _synthetic("search", tmp_path)
    with pytest.raises(ValueError, match="command_count"):
        _verify_final(probe, paths, store, 0, stdout, "", commands, _CLEANUP)


@pytest.mark.parametrize(
    "changes",
    [
        {"clients": 0, "completed_closes": 0},
        {"completed_closes": 1},
        {"completed_closes": 3},
        {"clients_closed": False},
        {"daemon_finished": False},
        {"socket_removed": False},
        {"failed": True},
        {"overdue": True},
    ],
)
async def test_incomplete_cleanup_cannot_be_positive(
    changes: dict[str, Any], tmp_path: Path
) -> None:
    probe, paths, store, stdout = await _synthetic("fetch", tmp_path)
    with pytest.raises(ValueError, match="cleanup_timeout|incomplete_cleanup"):
        _verify_final(probe, paths, store, 0, stdout, "", 1, replace(_CLEANUP, **changes))


async def test_socket_presence_is_checked_independently(tmp_path: Path) -> None:
    probe, paths, store, stdout = await _synthetic("fetch", tmp_path)
    paths.socket_file.touch()
    with pytest.raises(ValueError, match="incomplete_cleanup"):
        _verify_final(probe, paths, store, 0, stdout, "", 1, _CLEANUP)


@pytest.mark.parametrize("stage", ["search", "fetch"])
def test_isolated_config_has_one_member_and_single_attempt(stage: str) -> None:
    resolved = _resolved(stage, _SECRET)
    provider, postprocessor = resolved.providers
    assert provider.kind == "native" and postprocessor.kind == "llm"
    assert [row.interface for row in postprocessor.instances] == ["processing"]
    assert provider.name == "deepseek" and len(provider.credentials) == 1
    assert [row.key.instance for row in provider.instances] == [stage]
    assert provider.instances[0].interface == ("web" if stage == "search" else "fetch")
    assert resolved.retry.max_attempts == 1
    assert resolved.retry.request_timeout_seconds == 30.0


@pytest.mark.parametrize("stage", ["search", "fetch"])
async def test_real_pipeline_with_simulated_transport_is_disclosed(
    stage: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert str(request.url) == _ENDPOINTS[stage]
        assert request.method == "POST"
        assert json.loads(request.content) == (
            {"query": _QUERY} if stage == "search" else {"url": _TARGET}
        )
        return _response(_payload(stage))

    with patch.object(cli, "run_command", wraps=cli.run_command) as command:
        report = await _run_case(
            stage, {_KEY_ENV: _SECRET}, _paths(tmp_path), transport=httpx.MockTransport(respond)
        )
    command.assert_awaited_once()
    assert command.await_args is not None
    args = command.await_args.args[0]
    assert args.command == stage
    if stage == "search":
        assert json.loads(args.providers) == {"deepseek": [{"instance": "search"}]}
        assert args.keywords == [_QUERY] and args.question is args.include_others is None
    assert report["category"] == "verified" and report["accepted"] == calls == 1
    assert report["simulated"] is True and report["cleanup"] is True
    assert report["llm_stages_mocked"] == (["judge", "safety"] if stage == "fetch" else [])
    lifecycle = report["lifecycle"]
    assert lifecycle["clients"] == lifecycle["completed_closes"] > 0
    assert lifecycle["daemon_finished"] and lifecycle["socket_removed"]
    public = capsys.readouterr().out
    assert _SECRET not in public and _MARKDOWN not in public and _ABSTRACT not in public
    assert "://" not in public
    assert json.loads(public) == report


@pytest.mark.parametrize("body", ["No newline", "One newline\n", "Two newlines\n\n"])
async def test_native_fetch_cli_newline_rule(body: str, tmp_path: Path) -> None:
    report = await _run_case(
        "fetch",
        {_KEY_ENV: _SECRET},
        _paths(tmp_path),
        transport=httpx.MockTransport(lambda request: _response({"content": body})),
    )
    assert report["attempts"][0]["body"]["utf8_bytes"] == len(body.encode("utf-8"))


async def test_natural_search_body_passes_real_pipeline_simulation(tmp_path: Path) -> None:
    report = await _run_case(
        "search",
        {_KEY_ENV: _SECRET},
        _paths(tmp_path),
        transport=httpx.MockTransport(
            lambda request: _response(
                {"results": [{"url": _TARGET, "summary": _ABSTRACT, "content": _MARKDOWN}]}
            )
        ),
    )
    assert report["category"] == "verified" and report["accepted"] == 1


async def test_missing_key_fails_before_constructing_runtime(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def forbidden(**kwargs: Any) -> httpx.AsyncClient:
        raise AssertionError("must not construct a client")

    with pytest.raises(pytest.fail.Exception, match="missing_key"):
        await _run_case("search", {}, _paths(tmp_path), forbidden)
    report = json.loads(capsys.readouterr().out)
    assert report["category"] == "missing_key"
    assert report["commands"] == 0 and report["attempts"] == []


@pytest.mark.parametrize("injected_clock", [False, True], ids=["default", "injected"])
async def test_clock_override_is_disclosed_before_runtime_construction(
    injected_clock: bool, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = asyncio.get_running_loop().time if injected_clock else None
    with (
        patch.object(Runtime, "build", side_effect=AssertionError("must not construct Runtime")),
        pytest.raises(pytest.fail.Exception, match="missing_key"),
    ):
        await _run_case("search", {}, _paths(tmp_path), monotonic=clock)
    report = json.loads(capsys.readouterr().out)
    assert report["simulated"] is injected_clock
    assert report["category"] == "missing_key"
    assert report["commands"] == 0 and report["attempts"] == []


@pytest.mark.parametrize(
    ("status", "payload", "category"),
    [
        (401, {"error": {"message": "private vendor error"}}, "authentication_or_refusal"),
        (402, {"error": {"message": "private vendor error"}}, "insufficient_balance"),
        (403, {"error": {"message": "private vendor error"}}, "authentication_or_refusal"),
        (429, {"error": {"message": "private vendor error"}}, "throttling"),
        (200, {"error": {}, "results": []}, "declared_error"),
        (200, {"results": None}, "schema_mismatch"),
        (200, {"results": []}, "no_usable_results"),
    ],
)
async def test_blocked_service_gate_is_safe_and_never_retried(
    status: int,
    payload: object,
    category: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.CRITICAL + 1)
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _response(payload, status)

    with pytest.raises(pytest.fail.Exception, match=category):
        await _run_case(
            "search", {_KEY_ENV: _SECRET}, _paths(tmp_path), transport=httpx.MockTransport(respond)
        )
    public = capsys.readouterr().out
    report = json.loads(public)
    assert report["category"] == category
    assert report["accepted"] == 0 and len(report["attempts"]) == calls == 1
    assert report["cleanup"]
    assert _SECRET not in public and "private vendor error" not in public


@pytest.mark.parametrize("kind", ["connect", "read"])
async def test_transport_failure_is_safe_and_never_retried(
    kind: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.CRITICAL + 1)
    calls = 0
    private = "https://private.example.test/account?marker=hidden"

    class BrokenStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"partial"
            raise httpx.ReadError(_SECRET + private)

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if kind == "connect":
            raise httpx.ConnectError(_SECRET + private)
        return httpx.Response(200, stream=BrokenStream())

    with pytest.raises(pytest.fail.Exception, match="transport_failure") as failure:
        await _run_case(
            "fetch", {_KEY_ENV: _SECRET}, _paths(tmp_path), transport=httpx.MockTransport(respond)
        )
    output = capsys.readouterr().out
    report = json.loads(output)
    assert calls == 1 and report["accepted"] == 0 and report["cleanup"]
    assert private not in output + str(failure.value) and _SECRET not in output


async def test_request_deadline_joins_owned_workflows_only(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    phase_timeouts: dict[str, asyncio.Timeout],
) -> None:
    entered, cancelled, release_other = asyncio.Event(), asyncio.Event(), asyncio.Event()
    other = asyncio.create_task(release_other.wait())
    before = set(asyncio.all_tasks())

    async def blocked(request: httpx.Request) -> httpx.Response:
        entered.set()
        phase_timeouts["request"].reschedule(asyncio.get_running_loop().time())
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
        raise AssertionError("unreachable")

    try:
        with pytest.raises(pytest.fail.Exception, match="request_timeout"):
            await asyncio.wait_for(
                _run_case(
                    "fetch",
                    {_KEY_ENV: _SECRET},
                    _paths(tmp_path),
                    transport=httpx.MockTransport(blocked),
                ),
                timeout=live._BUDGET,
            )
        assert phase_timeouts["request"].expired()
        assert entered.is_set() and cancelled.is_set() and not other.done()
        assert not [task for task in asyncio.all_tasks() - before if not task.done()]
    finally:
        release_other.set()
        await other
    report = json.loads(capsys.readouterr().out)
    assert report["cleanup"] and len(report["attempts"]) == 1


@pytest.mark.parametrize("mode", ["delayed", "deadline", "cancelled"])
async def test_original_transport_closes_are_joined_even_after_cancellation(
    mode: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    phase_timeouts: dict[str, asyncio.Timeout],
) -> None:
    started, release = asyncio.Event(), asyncio.Event()
    transports: list[httpx.MockTransport] = []
    closed: list[int] = []
    clients: list[httpx.AsyncClient] = []
    close_calls: list[int] = []

    class DelayedTransport(httpx.MockTransport):
        async def aclose(self) -> None:
            close_calls.append(id(self))
            started.set()
            await release.wait()
            closed.append(id(self))

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        transport = DelayedTransport(lambda request: _response(_payload("fetch")))
        transports.append(transport)
        client = httpx.AsyncClient(**kwargs, transport=transport)
        clients.append(client)
        return client

    paths = _paths(tmp_path)
    before = set(asyncio.all_tasks())
    task = asyncio.create_task(
        _run_case(
            "fetch",
            {_KEY_ENV: _SECRET},
            paths,
            factory,
        )
    )
    outcome: object
    try:
        await asyncio.wait_for(started.wait(), timeout=live._BUDGET)
        assert any(client.is_closed for client in clients) and not closed and not task.done()
        if mode == "deadline":
            phase_timeouts["total"].reschedule(asyncio.get_running_loop().time())
            await asyncio.sleep(0)
            assert phase_timeouts["total"].expired() and not task.done()
        elif mode == "cancelled":
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
    finally:
        release.set()
        (outcome,) = await asyncio.gather(task, return_exceptions=True)
    assert set(closed) == {id(transport) for transport in transports}
    assert len(close_calls) == len(set(close_calls)) == len(transports)
    assert all(client.is_closed for client in clients) and not paths.socket_file.exists()
    assert not [pending for pending in asyncio.all_tasks() - before if not pending.done()]
    report = json.loads(capsys.readouterr().out)
    assert report["lifecycle"]["completed_closes"] == len(clients)
    if mode == "delayed":
        assert isinstance(outcome, dict) and report["category"] == "verified"
    elif mode == "deadline":
        assert isinstance(outcome, pytest.fail.Exception)
        assert report["category"] == "cleanup_timeout" and not report["cleanup"]
    else:
        assert isinstance(outcome, asyncio.CancelledError) and report["category"] == "cancelled"


async def test_failed_original_close_cannot_pass_via_is_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    class BrokenTransport(httpx.MockTransport):
        async def aclose(self) -> None:
            raise RuntimeError("private close error")

    clients: list[httpx.AsyncClient] = []

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        client = httpx.AsyncClient(
            **kwargs, transport=BrokenTransport(lambda request: _response(_payload("fetch")))
        )
        clients.append(client)
        return client

    with pytest.raises(pytest.fail.Exception, match="incomplete_cleanup"):
        await _run_case("fetch", {_KEY_ENV: _SECRET}, _paths(tmp_path), factory)
    assert clients and all(client.is_closed for client in clients)
    output = capsys.readouterr().out
    report = json.loads(output)
    assert not report["cleanup"] and report["lifecycle"]["completed_closes"] == 0
    assert "private close error" not in output


@pytest.mark.parametrize("stage", ["search", "fetch"])
async def test_live_entrypoint_rejects_simulated_evidence(
    stage: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # Calling the entrypoint with a stubbed runner tests gating, not a native API.
    with (
        patch.object(live, "os", environ={_KEY_ENV: _SECRET}),
        patch.object(live, "_run_case", AsyncMock(return_value={"simulated": True})),
        pytest.raises(pytest.fail.Exception, match="simulated_evidence"),
    ):
        await getattr(live, f"test_live_deepseek_{stage}")(tmp_path, caplog)


async def test_final_validation_cannot_overrun_total_budget(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    original = live._verify_final
    loop = asyncio.get_running_loop()
    verification_elapsed = 0.0

    def clock() -> float:
        return loop.time() + verification_elapsed

    def overrun_validation(*args: Any, **kwargs: Any) -> int:
        nonlocal verification_elapsed
        count = original(*args, **kwargs)
        # Advance only the harness clock after real verification; setup keeps its budget.
        verification_elapsed += live._BUDGET
        return count

    with (
        patch.object(live, "_verify_final", overrun_validation),
        pytest.raises(pytest.fail.Exception, match="verification_timeout"),
    ):
        await _run_case(
            "search",
            {_KEY_ENV: _SECRET},
            _paths(tmp_path),
            transport=httpx.MockTransport(lambda request: _response(_payload("search"))),
            monotonic=clock,
        )
    report = json.loads(capsys.readouterr().out)
    assert report["category"] == "verification_timeout" and report["cleanup"]
