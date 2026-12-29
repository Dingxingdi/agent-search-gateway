"""Offline checks that live evidence cannot accept unrelated or fabricated results."""

import asyncio
import hashlib
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch
from urllib.parse import urlencode

import httpx
import pytest

from agent_search_gateway.cli import commands as cli
from agent_search_gateway.concurrency import join_cleanup
from agent_search_gateway.daemon.server import ForegroundDaemon
from agent_search_gateway.runtime.assembly import Runtime
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.storage.url_store import URLStatus, URLStore
from agent_search_gateway.url_normalization import normalize_url
from tests.integration.test_live_zenrows_decodo import (
    _BASE,
    _KEYS,
    _QUERY,
    _TARGET,
    _private_daemon,
    _Probe,
    _run_case,
    _verified_output,
)

_SECRET = "[REDACTED_SECRET]"
_CASES = [(p, s) for p in ("zenrows", "decodo") for s in ("search", "fetch")]


def _request(provider: str, stage: str) -> httpx.Request:
    if provider == "zenrows":
        fields = {
            "apikey": _SECRET,
            "url": (
                "https://www.google.com/search?" + urlencode({"q": _QUERY})
                if stage == "search"
                else _TARGET
            ),
        }
        if stage == "search":
            fields.update(extract="auto", mode="auto")
        else:
            fields["response_type"] = "markdown"
        return httpx.Request("GET", _BASE[provider] + "/v1/?" + urlencode(fields))
    return httpx.Request(
        "POST",
        _BASE[provider] + ("/v1/search" if stage == "search" else "/v1/scrape"),
        headers={"Authorization": f"Bearer {_SECRET}"},
        json={"query": _QUERY} if stage == "search" else {"url": _TARGET, "markdown": True},
    )


def _row(
    provider: str, url: Any = _TARGET, title: Any = "Example", snippet: Any = "Public abstract"
) -> dict[str, Any]:
    return {
        "url" if provider == "zenrows" else "link": url,
        "title": title,
        "snippet" if provider == "zenrows" else "description": snippet,
    }


def _payload(provider: str, rows: list[Any]) -> dict[str, Any]:
    return (
        {"parsed": {"organic_results": rows}}
        if provider == "zenrows"
        else {"status": "done", "search_results": rows}
    )


def _scrape(content: Any = "article", status: Any = 200, task_id: Any = _SECRET) -> dict[str, Any]:
    return {"results": [{"content": content, "status_code": status, "task_id": task_id}]}


_DEEP_JSON_PAGE = "[" * 10_000 + "0" + "]" * 10_000


def _force_integer_conversion_limit(monkeypatch: pytest.MonkeyPatch, number: str) -> None:
    def parse_integer(token: str) -> int:
        if token == number:
            raise ValueError("synthetic integer conversion limit")
        return int(token)

    # Keep the real neutral parser and its opaque fallback; only the target token
    # reaches a conversion limit, independently of process-wide Python settings.
    monkeypatch.setattr(
        "agent_search_gateway.providers.native.json_projection.int", parse_integer, raising=False
    )


def _force_response_depth_limit(monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    original_loads = json.loads

    def decode(text: str | bytes | bytearray, **kwargs: Any) -> Any:
        if text == body:
            raise RecursionError("synthetic full-response decoder depth limit")
        return original_loads(text, **kwargs)

    # Requests and shallow projections still use the real JSON decoder.
    monkeypatch.setattr(json, "loads", decode)


def _deep_scrape(status: int, location: str) -> str:
    row = json.dumps(_scrape(status=status)["results"][0])
    extra = '"ignored":' + _DEEP_JSON_PAGE
    if location == "row-before":
        row = "{" + extra + "," + row[1:]
    elif location == "row-after":
        row = row[:-1] + "," + extra + "}"
    body = '{"results":[' + row + "]}"
    if location == "root-before":
        body = "{" + extra + "," + body[1:]
    elif location in {"root-after", "escaped-keys", "results-object"}:
        body = body[:-1] + "," + extra + "}"
        if location == "escaped-keys":
            body = body.replace('"results"', r'"res\u0075lts"').replace(
                '"task_id"', r'"task\u005fid"'
            )
        elif location == "results-object":
            body = '{"results":' + row + "," + extra + "}"
    return body


_SCRAPE_BODIES = [
    "# Example\n\nA public page.\n",
    "  \n# Example\n\nPreserve whitespace.\t\n\n",
    ' {"status":"failed","task_id":"article-example"} \n',
    json.dumps(
        {"results": [{"content": "Documented example", "status_code": 503, "task_id": "example"}]}
    ),
]


async def _observed(provider: str, stage: str, response: httpx.Response) -> _Probe:
    probe = _Probe(provider, stage)
    await probe.request(_request(provider, stage), _SECRET)
    await probe.response(response)
    return probe


async def test_request_guard_rejects_wrong_dispatch() -> None:
    probe = _Probe("zenrows", "search")
    with pytest.raises(ValueError, match="request_contract"):
        await probe.request(httpx.Request("GET", "https://unrelated.test/v1/"), "fixture")


@pytest.mark.parametrize("stage", ["search", "fetch"])
async def test_zenrows_guard_requires_adaptive_mode_for_search_only(stage: str) -> None:
    request = _request("zenrows", stage)
    if stage == "search":
        request.url = request.url.copy_remove_param("mode")
    else:
        request.url = request.url.copy_add_param("mode", "auto")
    with pytest.raises(ValueError, match="request_contract"):
        await _Probe("zenrows", stage).request(request, _SECRET)


def test_no_request_cannot_be_positive_evidence() -> None:
    assert _Probe("decodo", "fetch").upstream_outcome() == "no_request"


@pytest.mark.parametrize(("provider", "stage"), _CASES)
@pytest.mark.parametrize(
    "mutation",
    [
        "method",
        "origin",
        "path",
        "auth",
        "duplicate",
        "extra",
        "input",
        "stage",
    ],
)
async def test_request_guard_checks_exact_contract(
    provider: str, stage: str, mutation: str
) -> None:
    request = _request(provider, stage)
    if mutation == "method":
        request.method = "DELETE"
    elif mutation == "origin":
        request.url = request.url.copy_with(host="unrelated.test")
    elif mutation == "path":
        request.url = request.url.copy_with(path="/legacy")
    elif mutation == "stage":
        request = _request(provider, "fetch" if stage == "search" else "search")
    elif provider == "zenrows":
        pairs = list(request.url.params.multi_items())
        if mutation == "auth":
            pairs = [(name, "wrong" if name == "apikey" else value) for name, value in pairs]
        elif mutation == "duplicate":
            pairs.append(pairs[0])
        elif mutation == "extra":
            pairs.append(("extra", "unapproved"))
        else:
            pairs = [
                (name, "https://wrong.test" if name == "url" else value) for name, value in pairs
            ]
        request.url = request.url.copy_with(query=urlencode(pairs).encode())
    else:
        fields = json.loads(request.content)
        headers = request.headers
        if mutation == "auth":
            del headers["authorization"]
        elif mutation == "duplicate":
            headers = httpx.Headers([("authorization", f"Bearer {_SECRET}")] * 2)
        elif mutation == "extra":
            fields["extra"] = "unapproved"
        else:
            fields["query" if stage == "search" else "url"] = "wrong"
        request = httpx.Request(request.method, request.url, headers=headers, json=fields)
    probe = _Probe(provider, stage)
    with pytest.raises(ValueError, match="request_contract"):
        await probe.request(request, _SECRET)
    assert probe.upstream_outcome() == "request_contract"


@pytest.mark.parametrize(
    "body",
    [
        '{"url":"https://example.org","markdown":1}',
        '{"url":"https://example.org","markdown":true,"markdown":true}',
    ],
    ids=["wrong-type", "duplicate"],
)
async def test_decodo_fetch_requires_boolean_and_unique_json_fields(body: str) -> None:
    request = _request("decodo", "fetch")
    malformed = httpx.Request(request.method, request.url, headers=request.headers, content=body)
    with pytest.raises(ValueError, match="request_contract"):
        await _Probe("decodo", "fetch").request(malformed, _SECRET)


@pytest.mark.parametrize("provider", ["zenrows", "decodo"])
async def test_search_response_records_independent_pair_evidence(provider: str) -> None:
    probe = await _observed(
        provider, "search", httpx.Response(200, json=_payload(provider, [_row(provider)]))
    )
    assert probe.upstream_outcome() == "success"
    url_digest = hashlib.sha256(_TARGET.encode()).hexdigest()
    pair_digest = hashlib.sha256(
        json.dumps([_TARGET, "Public abstract"], ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()
    assert probe.search_pairs == {url_digest: pair_digest}


@pytest.mark.parametrize(
    ("provider", "payload", "outcome"),
    [
        ("zenrows", {}, "search_schema"),
        ("zenrows", {"parsed": {"organic_results": None}}, "search_schema"),
        ("zenrows", {"code": "AUTH004", "status": 402}, "provider_error"),
        ("zenrows", {"parsed": {"organic_results": []}}, "empty_results"),
        ("zenrows", {"parsed": {"organic_results": [{"url": " "}, None]}}, "unusable_results"),
        ("decodo", {}, "search_schema"),
        ("decodo", {"status": "pending", "search_results": []}, "search_schema"),
        ("decodo", {"status": "failed", "message": _SECRET}, "provider_error"),
        ("decodo", {"status": "done", "search_results": []}, "empty_results"),
        ("decodo", {"status": "done", "search_results": None, "organic": []}, "search_schema"),
        ("decodo", {"status": "done", "search_results": [{"link": 3}]}, "unusable_results"),
    ],
)
async def test_search_rejects_wrong_empty_or_unusable_response(
    provider: str, payload: Any, outcome: str
) -> None:
    probe = await _observed(provider, "search", httpx.Response(200, json=payload))
    assert probe.upstream_outcome() == outcome
    assert not probe.search_pairs


@pytest.mark.parametrize("provider", ["zenrows", "decodo"])
@pytest.mark.parametrize(
    "body",
    [
        "# Example\n",
        "article",
        '{"status":"failed","message":"an example in an article"}',
        '{"code":"USD"}',
        '{"code":"AUTH004"}',
        '{"code":"AUTH004","status":402}',
        '\x60\x60\x60json\n{"error":true}\n\x60\x60\x60',
    ],
)
async def test_fetch_direct_text_including_json_page_is_allowed(provider: str, body: str) -> None:
    probe = await _observed(provider, "fetch", httpx.Response(200, text=body))
    assert probe.upstream_outcome() == "success"
    assert probe.markdown_digest == hashlib.sha256(body.encode()).hexdigest()


@pytest.mark.parametrize(("code", "status"), [("AUTH004", 402), ("RESP001", 422)])
async def test_fetch_rejects_confirmed_vendor_representations(code: str, status: int) -> None:
    payload = {
        "code": code,
        "status": status,
        "type": f"https://docs.zenrows.com/api-error-codes#{code}",
    }
    probe = await _observed("zenrows", "fetch", httpx.Response(200, json=payload))
    assert probe.upstream_outcome() == "provider_error"
    assert probe.markdown_digest is None
    assert probe.attempts[0].vendor_status == status


@pytest.mark.parametrize("depth_limited", [False, True])
@pytest.mark.parametrize(
    ("status", "reference"),
    [
        (True, "https://docs.zenrows.com/api-error-codes#AUTH004"),
        (200, "https://docs.zenrows.com/api-error-codes#AUTH004"),
        (402, "https://docs.zenrows.com/api-error-codes#RESP001"),
        (402, "https://example.org/api-error-codes#AUTH004"),
    ],
    ids=["boolean", "success", "code", "origin"],
)
async def test_zenrows_fetch_requires_matching_problem_reference_and_error_status(
    status: int, reference: str, depth_limited: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = json.dumps({"code": "AUTH004", "status": status, "type": reference})
    if depth_limited:
        body = body[:-1] + ',"extra":' + _DEEP_JSON_PAGE + "}"
        _force_response_depth_limit(monkeypatch, body)
    probe = await _observed("zenrows", "fetch", httpx.Response(200, text=body))
    assert probe.upstream_outcome() == "success"
    assert probe.markdown_digest == hashlib.sha256(body.encode()).hexdigest()


@pytest.mark.parametrize("problem_position", ["before", "after"])
@pytest.mark.parametrize("force_limit", [False, True])
async def test_zenrows_deep_problem_cannot_be_verified(
    problem_position: str,
    force_limit: bool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    problem = json.dumps(
        {
            "code": "AUTH004",
            "status": 402,
            "type": "https://docs.zenrows.com/api-error-codes#AUTH004",
        }
    )[1:-1]
    extra = '"extra":' + _DEEP_JSON_PAGE
    fields = [problem, extra] if problem_position == "before" else [extra, problem]
    body = "{" + ",".join(fields) + "}"
    if force_limit:
        _force_response_depth_limit(monkeypatch, body)
    # The real adapter returns the HTTP 200 body; the independent evidence must
    # still reject the canonical problem, even when the CLI and store agree.
    with (
        patch.object(cli, "run_command", wraps=cli.run_command) as command,
        pytest.raises(pytest.fail.Exception, match="provider_error"),
    ):
        await _run_case(
            "zenrows",
            "fetch",
            {_KEYS["zenrows"]: _SECRET},
            _paths(tmp_path),
            transport=httpx.MockTransport(lambda request: httpx.Response(200, text=body)),
        )
    report = json.loads(capsys.readouterr().out)
    assert report["category"] == "provider_error" and report["accepted"] == 0
    assert report["cli_success"] is True and report["cleanup"] is True
    assert command.call_args.kwargs["stdout"].getvalue() == body + "\n"
    attempt = report["attempts"][0]
    assert attempt["shape"] == "problem_object" and attempt["vendor_status"] == 402
    assert attempt["body_digest"] is None and attempt["body_chars"] is None


@pytest.mark.parametrize("provider", ["zenrows", "decodo"])
async def test_fetch_deep_json_page_preserves_direct_text(provider: str) -> None:
    probe = await _observed(provider, "fetch", httpx.Response(200, text=_DEEP_JSON_PAGE))
    assert probe.upstream_outcome() == "success"
    assert probe.attempts[0].shape == "direct_text"
    assert probe.attempts[0].body_chars == len(_DEEP_JSON_PAGE)
    assert probe.markdown_digest == hashlib.sha256(_DEEP_JSON_PAGE.encode()).hexdigest()


@pytest.mark.parametrize(
    ("status", "location"),
    [
        (403, "root-before"),
        (202, "root-after"),
        (200, "row-before"),
        (403, "row-after"),
        (403, "escaped-keys"),
        (403, "results-object"),
    ],
)
async def test_decodo_deep_native_envelope_is_not_direct_text_evidence(
    status: int, location: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = _deep_scrape(status, location)
    for force_limit in (False, True):
        if force_limit:
            _force_response_depth_limit(monkeypatch, body)
        probe = await _observed("decodo", "fetch", httpx.Response(200, text=body))
        if probe.upstream_outcome() == "success":
            # Some Python decoders can parse the actual deep response in full.
            assert not force_limit and status == 200
            assert probe.attempts[0].shape == "scrape_markdown"
            assert probe.markdown_digest == hashlib.sha256(b"article").hexdigest()
        else:
            assert probe.upstream_outcome() in {
                "scrape_schema",
                "provider_error",
                "unfinished_response",
            }
            if force_limit:
                assert probe.upstream_outcome() == "scrape_schema"
            assert probe.markdown_digest is None
            attempt = probe.attempts[0]
            assert attempt.body_digest is None and attempt.body_chars is None


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(_DEEP_JSON_PAGE, id="array"),
        pytest.param('{"page":' + _DEEP_JSON_PAGE + "}", id="object"),
        pytest.param(
            '{"example":'
            + json.dumps('{"results":[{"task_id":"quoted"}]}')
            + ',"page":'
            + _DEEP_JSON_PAGE
            + "}",
            id="quoted-marker",
        ),
        pytest.param(
            '{"example":{"results":[{"task_id":"nested"}]},"page":' + _DEEP_JSON_PAGE + "}",
            id="nested-marker",
        ),
        pytest.param(
            '{"results":[{"metadata":{"task_id":"nested"}}],"page":' + _DEEP_JSON_PAGE + "}",
            id="nested-row-marker",
        ),
        pytest.param(
            '{"results":[{"task_id":"earlier"}],"page":' + _DEEP_JSON_PAGE + ',"results":[]}',
            id="duplicate-final-unmarked",
        ),
    ],
)
async def test_decodo_probe_preserves_unmarked_deep_json(
    body: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _force_response_depth_limit(monkeypatch, body)
    probe = await _observed("decodo", "fetch", httpx.Response(200, text=body))
    assert probe.upstream_outcome() == "success"
    assert probe.attempts[0].shape == "direct_text"
    assert probe.markdown_digest == hashlib.sha256(body.encode()).hexdigest()


@pytest.mark.parametrize("provider", ["zenrows", "decodo"])
async def test_fetch_probe_rejects_undetermined_deep_json(
    provider: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = '{"page":' + _DEEP_JSON_PAGE
    _force_response_depth_limit(monkeypatch, body)
    probe = await _observed(provider, "fetch", httpx.Response(200, text=body))
    assert probe.upstream_outcome() == "scrape_decode"
    assert probe.markdown_digest is None
    attempt = probe.attempts[0]
    assert attempt.shape == "unparsed"
    assert attempt.body_digest is None and attempt.body_chars is None


@pytest.mark.parametrize("status", [403, 202, 200])
async def test_decodo_deep_envelope_evidence_rejects_broken_adapter(
    status: int,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    body = _deep_scrape(status, "root-after")
    _force_response_depth_limit(monkeypatch, body)
    # Restore the original bug deliberately: transport still runs, but the adapter
    # accepts the whole envelope. The independent observer must reject its evidence.
    monkeypatch.setattr(
        "agent_search_gateway.providers.native.decodo.scrape._fetch_content",
        lambda text, provider: text,
    )
    with pytest.raises(pytest.fail.Exception, match="scrape_schema"):
        await _run_case(
            "decodo",
            "fetch",
            {_KEYS["decodo"]: _SECRET},
            _paths(tmp_path),
            transport=httpx.MockTransport(lambda request: httpx.Response(200, text=body)),
        )
    report = json.loads(capsys.readouterr().out)
    assert report["category"] == "scrape_schema"
    assert report["cli_success"] is True and report["accepted"] == 0
    assert report["cleanup"] is True
    assert "body_digest" not in report["attempts"][0]


@pytest.mark.parametrize("sign", ["", "-"], ids=["positive", "negative"])
@pytest.mark.parametrize("field", ["metadata", "status_code", "task_id", "content"])
@pytest.mark.parametrize(
    ("status", "outcome"), [(200, "success"), (202, "unfinished_response"), (403, "provider_error")]
)
async def test_decodo_long_integer_cannot_hide_native_response(
    sign: str, field: str, status: int, outcome: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    number = sign + "9" * 4301
    _force_integer_conversion_limit(monkeypatch, number)
    fields = {"task_id": '"fixture"', "status_code": str(status), "content": '"article"'}
    fields[field] = number
    body = '{"results":[{' + ",".join(f'"{key}":{value}' for key, value in fields.items()) + "}]}"
    expected = (
        "scrape_schema"
        if field in {"status_code", "task_id"} or (field == "content" and status == 200)
        else outcome
    )
    probe = await _observed("decodo", "fetch", httpx.Response(200, text=body))
    assert probe.upstream_outcome() == expected
    attempt = probe.attempts[0]
    if expected == "success":
        assert attempt.shape == "scrape_markdown"
        assert (
            probe.markdown_digest == attempt.body_digest == hashlib.sha256(b"article").hexdigest()
        )
        assert attempt.body_chars == len("article")
    else:
        assert probe.markdown_digest is None
        assert attempt.body_digest is None and attempt.body_chars is None


@pytest.mark.parametrize("sign", ["", "-"], ids=["positive", "negative"])
@pytest.mark.parametrize(
    "template",
    [
        '{"metric":NUMBER}',
        '{"example":{"results":[{"task_id":"nested","status_code":403}]},"metric":NUMBER}',
        '{"results":[{"metadata":{"task_id":"nested"}}],"metric":NUMBER}',
    ],
)
async def test_decodo_unmarked_long_integer_page_preserves_original_text(
    sign: str, template: str
) -> None:
    body = template.replace("NUMBER", sign + "9" * 4301)
    probe = await _observed("decodo", "fetch", httpx.Response(200, text=body))
    assert probe.upstream_outcome() == "success"
    assert probe.attempts[0].shape == "direct_text"
    assert probe.markdown_digest == hashlib.sha256(body.encode()).hexdigest()


@pytest.mark.parametrize("provider", ["zenrows", "decodo"])
@pytest.mark.parametrize(
    "body",
    [
        pytest.param('  \n[{"results":[{"task_id":"example","status_code":403}]}]', id="array"),
        pytest.param(_DEEP_JSON_PAGE, id="deep-array"),
        pytest.param("9" * 4301, id="positive-integer"),
        pytest.param("-" + "9" * 4301, id="negative-integer"),
        pytest.param("null", id="null"),
        pytest.param("# Example\n", id="markdown"),
    ],
)
async def test_fetch_nonobject_page_does_not_require_json_decoding(
    provider: str, body: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_loads = json.loads

    def decode(text: str | bytes | bytearray, **kwargs: Any) -> Any:
        assert text != body, "nonobject page should not enter the envelope decoder"
        return original_loads(text, **kwargs)

    monkeypatch.setattr(json, "loads", decode)
    probe = await _observed(provider, "fetch", httpx.Response(200, text=body))
    assert probe.upstream_outcome() == "success"
    assert probe.markdown_digest == hashlib.sha256(body.encode()).hexdigest()


@pytest.mark.parametrize("provider", ["zenrows", "decodo"])
async def test_fetch_unknown_json_value_error_cannot_be_direct_text_evidence(
    provider: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = json.dumps(_scrape(status=403))
    original_loads = json.loads

    def decode(text: str | bytes | bytearray, **kwargs: Any) -> Any:
        if text == body:
            raise ValueError("synthetic unexpected JSON value failure")
        return original_loads(text, **kwargs)

    monkeypatch.setattr(json, "loads", decode)
    probe = await _observed(provider, "fetch", httpx.Response(200, text=body))
    assert probe.upstream_outcome() == "scrape_decode"
    assert probe.markdown_digest is None
    attempt = probe.attempts[0]
    assert attempt.shape == "unparsed"
    assert attempt.body_digest is None and attempt.body_chars is None


@pytest.mark.parametrize("sign", ["", "-"], ids=["positive", "negative"])
@pytest.mark.parametrize("marked", [False, True])
async def test_decodo_deep_long_integer_preserves_marker_decision(
    sign: str, marked: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = '"results":[{"task_id":"fixture","status_code":403}],' if marked else ""
    body = "{" + marker + '"metric":' + sign + "9" * 4301 + ',"page":' + _DEEP_JSON_PAGE + "}"
    _force_response_depth_limit(monkeypatch, body)
    probe = await _observed("decodo", "fetch", httpx.Response(200, text=body))
    if marked:
        assert probe.upstream_outcome() == "scrape_schema"
        assert probe.markdown_digest is None
        assert probe.attempts[0].body_digest is None
    else:
        assert probe.upstream_outcome() == "success"
        assert probe.attempts[0].shape == "direct_text"
        assert probe.markdown_digest == hashlib.sha256(body.encode()).hexdigest()


@pytest.mark.parametrize("sign", ["", "-"], ids=["positive", "negative"])
@pytest.mark.parametrize(
    ("field", "status", "category"),
    [
        ("metadata", 403, "provider_error"),
        ("metadata", 202, "unfinished_response"),
        ("metadata", 200, "fetch_content_mismatch"),
        ("status_code", 200, "scrape_schema"),
        ("task_id", 200, "scrape_schema"),
        ("content", 200, "scrape_schema"),
    ],
)
async def test_decodo_long_integer_evidence_rejects_broken_adapter(
    sign: str,
    field: str,
    status: int,
    category: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    number = sign + "9" * 4301
    _force_integer_conversion_limit(monkeypatch, number)
    fields = {"task_id": '"fixture"', "status_code": str(status), "content": '"article"'}
    fields[field] = number
    body = '{"results":[{' + ",".join(f'"{key}":{value}' for key, value in fields.items()) + "}]}"
    monkeypatch.setattr(
        "agent_search_gateway.providers.native.decodo.scrape._fetch_content",
        lambda text, provider: text,
    )
    with pytest.raises(pytest.fail.Exception, match=category):
        await _run_case(
            "decodo",
            "fetch",
            {_KEYS["decodo"]: _SECRET},
            _paths(tmp_path),
            transport=httpx.MockTransport(lambda request: httpx.Response(200, text=body)),
        )
    report = json.loads(capsys.readouterr().out)
    assert report["category"] == category
    assert report["cli_success"] is True and report["accepted"] == 0 and report["cleanup"]
    assert "body_digest" not in report["attempts"][0]


@pytest.mark.parametrize("body", _SCRAPE_BODIES)
@pytest.mark.parametrize("status", [200, 201, 203, 205, 206, 299])
async def test_decodo_scrape_envelope_records_exact_inner_markdown(body: str, status: int) -> None:
    probe = await _observed("decodo", "fetch", httpx.Response(200, json=_scrape(body, status)))
    assert probe.upstream_outcome() == "success"
    digest = hashlib.sha256(body.encode()).hexdigest()
    assert probe.markdown_digest == digest
    attempt = probe.attempts[0]
    assert attempt.shape == "scrape_markdown"
    assert attempt.received == 1 and attempt.vendor_status == status
    assert attempt.body_digest == digest and attempt.body_chars == len(body)


@pytest.mark.parametrize(
    "payload",
    [
        {"results": {"content": "article", "status_code": 200, "task_id": _SECRET}},
        {"results": [_scrape()["results"][0], _scrape()["results"][0]]},
        {"results": [None, _scrape()["results"][0]]},
        {"results": [{"content": "article", "status_code": 200}, {"task_id": None}]},
        {"results": [{"task_id": _SECRET}]},
        _scrape(status=True),
        _scrape(status=False),
        _scrape(status="200"),
        _scrape(status=200.0),
        _scrape(status=None),
        _scrape(content=[]),
        _scrape(content=None),
        _scrape(content=17),
        _scrape(content=""),
        _scrape(content=" \n\t "),
        _scrape(task_id=None),
        _scrape(task_id=False),
        _scrape(task_id=17),
        _scrape(task_id=[]),
        _scrape(task_id={}),
        _scrape(task_id=""),
        _scrape(task_id=" \n\t "),
    ],
)
async def test_decodo_identified_malformed_envelope_cannot_fall_back_to_page(
    payload: dict[str, Any],
) -> None:
    probe = await _observed("decodo", "fetch", httpx.Response(200, json=payload))
    assert probe.upstream_outcome() == "scrape_schema"
    assert probe.markdown_digest is None
    attempt = probe.attempts[0]
    assert attempt.shape == "scrape_object"
    assert attempt.body_digest is None and attempt.body_chars is None
    rows = payload["results"]
    assert attempt.received == (len(rows) if isinstance(rows, list) else None)
    status = rows[0].get("status_code") if isinstance(rows, list) and len(rows) == 1 else None
    assert attempt.vendor_status == (status if type(status) is int else None)


@pytest.mark.parametrize(
    ("status", "category"),
    [
        (199, "provider_error"),
        (300, "provider_error"),
        (301, "provider_error"),
        (401, "provider_error"),
        (403, "provider_error"),
        (429, "provider_error"),
        (500, "provider_error"),
        (599, "provider_error"),
        (612, "provider_error"),
        (202, "unfinished_response"),
        (204, "unfinished_response"),
    ],
)
async def test_decodo_failed_or_unfinished_inner_status_has_no_markdown(
    status: int, category: str
) -> None:
    probe = await _observed("decodo", "fetch", httpx.Response(200, json=_scrape(status=status)))
    assert probe.upstream_outcome() == category
    assert probe.markdown_digest is None
    attempt = probe.attempts[0]
    assert attempt.received == 1 and attempt.vendor_status == status
    assert attempt.body_digest is None and attempt.body_chars is None


@pytest.mark.parametrize("provider", ["zenrows", "decodo"])
async def test_duplicate_request_discards_stale_response_evidence(provider: str) -> None:
    probe = await _observed(
        provider, "search", httpx.Response(200, json=_payload(provider, [_row(provider)]))
    )
    assert probe.search_pairs
    with pytest.raises(ValueError, match="request_count"):
        await probe.request(_request(provider, "search"), _SECRET)
    assert probe.upstream_outcome() == "request_count"
    assert not probe.search_pairs and probe.markdown_digest is None


def _paths(directory: Path) -> RuntimePaths:
    return RuntimePaths(directory / "config.toml", directory / "daemon.sock", directory / "results")


def _metadata(
    paths: RuntimePaths, rows: list[tuple[str, str]], *, admit: bool = True
) -> tuple[Runtime, str]:
    store = URLStore()
    paths.results_dir.mkdir(exist_ok=True)
    result = paths.results_dir / "search-a1b2c3d4.jsonl"
    result.write_text(
        "".join(
            json.dumps({"type": "web", "url": url, "abstract": abstract}) + "\n"
            for url, abstract in rows
        ),
        encoding="utf-8",
    )
    if admit:
        for url, abstract in rows:
            store.admit(normalize_url(url), abstract)
    return cast(Runtime, SimpleNamespace(store=store)), str(result) + "\n"


@pytest.mark.parametrize("provider", ["zenrows", "decodo"])
@pytest.mark.parametrize(
    "mutation", ["url", "abstract", "order", "missing_metadata", "missing_row", "duplicate"]
)
async def test_search_output_requires_exact_ordered_url_abstract_provenance(
    provider: str, mutation: str, tmp_path: Path
) -> None:
    source = [
        _row(provider, "https://one.test", snippet="One"),
        _row(provider, "https://two.test", snippet="Two"),
    ]
    probe = await _observed(
        provider, "search", httpx.Response(200, json=_payload(provider, source))
    )
    rows = [("https://one.test", "One"), ("https://two.test", "Two")]
    if mutation == "url":
        rows[0] = ("https://substituted.test", "One")
    elif mutation == "abstract":
        rows = [("https://one.test", "Two"), ("https://two.test", "One")]
    elif mutation == "order":
        rows.reverse()
    elif mutation == "missing_row":
        rows.pop()
    elif mutation == "duplicate":
        rows[1] = rows[0]
    paths = _paths(tmp_path)
    runtime, stdout = _metadata(paths, rows, admit=mutation != "missing_metadata")
    assert _verified_output(probe, paths, runtime, True, stdout) == ("admission_mismatch", 0)


@pytest.mark.parametrize("provider", ["zenrows", "decodo"])
async def test_first_usable_duplicate_owns_abstract(provider: str, tmp_path: Path) -> None:
    source = [
        _row(provider, snippet=17),
        _row(provider, snippet="First"),
        _row(provider, snippet="Later"),
    ]
    probe = await _observed(
        provider, "search", httpx.Response(200, json=_payload(provider, source))
    )
    paths = _paths(tmp_path)
    runtime, stdout = _metadata(paths, [(_TARGET, "Later")])
    assert _verified_output(probe, paths, runtime, True, stdout) == ("admission_mismatch", 0)


async def test_decodo_observer_rejects_description_only_output(tmp_path: Path) -> None:
    row = {**_row("decodo", snippet="One"), "outline": ["One", "Two"]}
    probe = await _observed("decodo", "search", httpx.Response(200, json=_payload("decodo", [row])))
    paths = _paths(tmp_path)
    runtime, stdout = _metadata(paths, [(_TARGET, "One")])
    assert _verified_output(probe, paths, runtime, True, stdout) == ("admission_mismatch", 0)
    runtime, stdout = _metadata(paths, [(_TARGET, "One Two")])
    assert _verified_output(probe, paths, runtime, True, stdout) == ("verified", 1)


async def test_decodo_observer_selects_each_response_independently(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    probe = _Probe("decodo", "search")
    await probe.request(_request("decodo", "search"), _SECRET)
    row = {**_row("decodo", snippet=" Legacy "), "outline": [" A ", "B", "A", "a"]}
    for variant, expected, wrong in (
        ("search_results", "A B a", "Legacy"),
        ("organic", "Legacy", "A B a"),
        ("search_results", "A B a", "A B"),
    ):
        await probe.response(httpx.Response(200, json={"status": "done", variant: [row]}))
        assert probe.attempts[0].variant == variant
        runtime, stdout = _metadata(paths, [(_TARGET, wrong)])
        assert _verified_output(probe, paths, runtime, True, stdout) == ("admission_mismatch", 0)
        runtime, stdout = _metadata(paths, [(_TARGET, expected)])
        assert _verified_output(probe, paths, runtime, True, stdout) == ("verified", 1)

    for preferred, outcome in (([], "empty_results"), (None, "search_schema")):
        payload = {"status": "done", "search_results": preferred, "organic": [row]}
        await probe.response(httpx.Response(200, json=payload))
        assert probe.attempts[0].variant == "search_results"
        assert probe.upstream_outcome() == outcome and not probe.search_pairs


async def test_decodo_observer_filters_outline_before_row_admission(tmp_path: Path) -> None:
    source = [
        {**_row("decodo", title=5), "outline": ["Invalid title"]},
        {**_row("decodo", snippet={}), "outline": ["", None]},
        {**_row("decodo", snippet={}), "outline": ["\ud800", " A  B ", {}, 7, ["X"], "C"]},
        {**_row("decodo", url=" https://EXAMPLE.org "), "outline": ["Duplicate"]},
        {**_row("decodo", "https://two.test", snippet=" Fallback "), "outline": [" ", 7]},
        {**_row("decodo", "https://three.test", " T ", None), "outline": []},
        {**_row("decodo", "https://four.test", snippet="Description"), "outline": "Ignore"},
    ]
    # JSON escapes preserve unencodable strings for the observer.
    response = httpx.Response(200, content=json.dumps(_payload("decodo", source)))
    probe = await _observed("decodo", "search", response)
    paths = _paths(tmp_path)
    runtime, stdout = _metadata(
        paths,
        [
            (_TARGET, "A  B C"),
            ("https://two.test", "Fallback"),
            ("https://three.test", "T"),
            ("https://four.test", "Description"),
        ],
    )
    assert _verified_output(probe, paths, runtime, True, stdout) == ("verified", 4)


async def test_decodo_provenance_uses_preferred_array(tmp_path: Path) -> None:
    payload = {
        "status": "done",
        "search_results": [_row("decodo", "https://selected.test", snippet="Selected")],
        "organic": [_row("decodo", "https://other.test", snippet="Other")],
    }
    probe = await _observed("decodo", "search", httpx.Response(200, json=payload))
    paths = _paths(tmp_path)
    runtime, stdout = _metadata(paths, [("https://other.test", "Other")])
    assert _verified_output(probe, paths, runtime, True, stdout) == ("admission_mismatch", 0)


@pytest.mark.parametrize(("provider", "stage"), _CASES)
async def test_private_workflow_evidence(
    provider: str, stage: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if stage == "search":
            return httpx.Response(200, json=_payload(provider, [_row(provider)]))
        return httpx.Response(200, text="# Example\n\nA public page.\n")

    paths = _paths(tmp_path)
    report = await _run_case(
        provider,
        stage,
        {_KEYS[provider]: _SECRET},
        paths,
        transport=httpx.MockTransport(respond),
    )
    assert report.get("category") == "verified"
    assert report["attempt_count"] == len(requests) == 1
    if provider == "zenrows":
        (request,) = requests
        assert request.method == "GET" and request.url.host == "api.zenrows.com"
        assert request.url.path == report["endpoint"] == "/v1/"
        assert request.url.params == _request(provider, stage).url.params
        if stage == "search":
            assert report["title_url_count"] == 1
    assert report["cleanup"] and report["accepted"] == len(requests) == 1
    assert report["commands"] == len(report["attempts"]) == 1
    assert report["llm_stages_mocked"] is (stage == "fetch")
    assert report["vendor_transport_mocked"] is True
    assert not paths.socket_file.exists()
    output = capsys.readouterr().out
    assert _SECRET not in output and "://" not in output


@pytest.mark.parametrize(
    "body",
    [
        pytest.param('{"code":"USD"}', id="ordinary-code"),
        pytest.param('{"code":"AUTH004","status":402}', id="code-and-status"),
        pytest.param(_DEEP_JSON_PAGE, id="deep-json"),
        pytest.param('{"code":"USD","extra":' + _DEEP_JSON_PAGE + "}", id="deep-object"),
        pytest.param("[Example](https://example.org)\n" + _DEEP_JSON_PAGE, id="bracket-prose"),
    ],
)
async def test_zenrows_json_page_private_workflow_preserves_cli_body(
    body: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if _DEEP_JSON_PAGE in body:
        _force_response_depth_limit(monkeypatch, body)
    with patch.object(cli, "run_command", wraps=cli.run_command) as command:
        report = await _run_case(
            "zenrows",
            "fetch",
            {_KEYS["zenrows"]: _SECRET},
            _paths(tmp_path),
            transport=httpx.MockTransport(lambda request: httpx.Response(200, text=body)),
        )
    assert report["category"] == "verified" and report["accepted"] == 1
    assert report["commands"] == command.await_count == len(report["attempts"]) == 1
    assert report["cli_success"] and report["cleanup"]
    assert report["uncached_before_fetch"] is True
    attempt = report["attempts"][0]
    assert attempt["shape"] == "direct_text" and attempt["body_chars"] == len(body)
    assert attempt["body_digest"] == hashlib.sha256(body.encode()).hexdigest()
    assert command.call_args.kwargs["stdout"].getvalue() == body + "\n"


@pytest.mark.parametrize("body", _SCRAPE_BODIES)
async def test_decodo_envelope_private_workflow_persists_only_inner_markdown(
    body: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    original = Runtime.build
    built: list[Runtime] = []

    async def capture_runtime(*args: Any, **kwargs: Any) -> Runtime:
        runtime = await original(*args, **kwargs)
        built.append(runtime)
        return runtime

    payload = _scrape(body)
    payload["results"][0].update({"headers": {"x-fixture": _SECRET}, "cookies": [_SECRET]})
    paths = _paths(tmp_path)
    with (
        patch.object(Runtime, "build", side_effect=capture_runtime),
        patch.object(cli, "run_command", wraps=cli.run_command) as command,
    ):
        report = await _run_case(
            "decodo",
            "fetch",
            {_KEYS["decodo"]: _SECRET},
            paths,
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload)),
        )
    assert report["category"] == "verified" and report["accepted"] == 1
    assert report["commands"] == command.await_count == len(report["attempts"]) == 1
    assert report["cli_success"] and report["llm_stages_mocked"]
    assert report["vendor_transport_mocked"] and report["cleanup"]
    attempt = report["attempts"][0]
    assert attempt["shape"] == "scrape_markdown"
    assert attempt["received"] == 1 and attempt["vendor_status"] == 200
    assert attempt["body_chars"] == len(body)
    assert "body_digest" not in attempt
    _assert_decodo_report(report, 1)
    assert len(built) == 1
    record = built[0].store.get(normalize_url(_TARGET))
    assert record is not None and record.status is URLStatus.READY
    assert record.raw_content == record.content == body
    output = capsys.readouterr().out
    assert _SECRET not in output and body not in output
    assert "task_id" not in output and "headers" not in output and "cookies" not in output
    assert not paths.socket_file.exists()


@pytest.mark.parametrize(("provider", "stage"), _CASES)
async def test_missing_key_is_early_failure(
    provider: str, stage: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    clients = 0

    def forbidden(**kwargs: Any) -> httpx.AsyncClient:
        nonlocal clients
        clients += 1
        raise AssertionError("client must not be created")

    with pytest.raises(pytest.fail.Exception, match="missing_key"):
        await _run_case(provider, stage, {}, _paths(tmp_path), forbidden)
    assert clients == 0
    report = json.loads(capsys.readouterr().out)
    assert report["attempts"] == [] and report["commands"] == 0
    if provider == "decodo":
        _assert_decodo_report(report, 0)


@pytest.mark.parametrize("provider", ["zenrows", "decodo"])
async def test_mixed_search_matches_real_admission(provider: str, tmp_path: Path) -> None:
    wrapper = "/goto?url=https%3A%2F%2Fwrapped.test%2Farticle"
    if provider == "decodo":
        wrapper = "https://www.google.com" + wrapper
    opaque = "https://www.google.com/goto?url=CAESopaque_fixture"
    rows = [
        None,
        _row(provider, url=" "),
        _row(provider, snippet=17),
        _row(provider, url="invalid but blank abstract", title=None, snippet=None),
        _row(provider, url=" https://EXAMPLE.org ", title="  Title fallback  ", snippet=None),
        _row(provider, url=_TARGET, snippet="Later duplicate"),
        _row(provider, url=wrapper, title=None, snippet=" Wrapped "),
        _row(provider, url=opaque, title=None, snippet=" Opaque "),
        _row(provider, url="https://www.google.com/goto?url=", snippet="Rejected redirect"),
    ]
    paths = _paths(tmp_path)
    report = await _run_case(
        provider,
        "search",
        {_KEYS[provider]: _SECRET},
        paths,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=_payload(provider, rows))
        ),
    )
    assert report["accepted"] == 3
    assert report["links"]["opaque"] == 1 and report["links"]["invalid_redirect"] == 1
    (result,) = paths.results_dir.glob("search-*.jsonl")
    actual = [json.loads(line) for line in result.read_text().splitlines()]
    assert actual == [
        {"type": "web", "url": _TARGET, "abstract": "Title fallback"},
        {"type": "web", "url": "https://wrapped.test/article", "abstract": "Wrapped"},
        {"type": "web", "url": opaque, "abstract": "Opaque"},
    ]


@pytest.mark.parametrize("provider", ["zenrows", "decodo"])
async def test_ordinary_invalid_url_fails_entire_search_staging(provider: str) -> None:
    rows = [_row(provider), _row(provider, url="ftp://invalid.test", snippet="Nonblank")]
    probe = await _observed(provider, "search", httpx.Response(200, json=_payload(provider, rows)))
    assert probe.upstream_outcome() == "invalid_search_url"
    assert not probe.search_pairs


async def test_zenrows_does_not_promote_whitespace_prefixed_relative_goto() -> None:
    rows = [_row("zenrows", url=" /goto?url=https%3A%2F%2Fexample.org")]
    probe = await _observed(
        "zenrows", "search", httpx.Response(200, json=_payload("zenrows", rows))
    )
    assert probe.upstream_outcome() == "invalid_search_url"


@pytest.mark.parametrize("variant", ["organic", "search_results"])
async def test_decodo_current_variant_is_reported(variant: str, tmp_path: Path) -> None:
    report = await _run_case(
        "decodo",
        "search",
        {_KEYS["decodo"]: _SECRET},
        _paths(tmp_path),
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"status": "done", variant: [_row("decodo")]})
        ),
    )
    assert report["attempts"][0]["variant"] == variant


@pytest.mark.parametrize(
    "payload",
    [
        {"results": []},
        {"results": [{"content": "article", "status_code": 200}]},
        {"results": {"content": "article", "status_code": 200}},
        {"results": [{"content": "article", "status_code": True}]},
        {"task_id": _SECRET, "results": []},
    ],
)
async def test_decodo_envelope_discriminator_is_narrow(payload: dict[str, Any]) -> None:
    response = httpx.Response(200, json=payload)
    probe = await _observed("decodo", "fetch", response)
    assert probe.upstream_outcome() == "success"
    assert probe.attempts[0].shape == "direct_text"
    assert probe.markdown_digest == hashlib.sha256(response.text.encode()).hexdigest()


@pytest.mark.parametrize(("provider", "stage"), _CASES)
@pytest.mark.parametrize(
    ("status", "category"),
    [
        (401, "authentication"),
        (402, "credit"),
        (403, "access_or_quota"),
        (429, "rate_limit"),
        (500, "http_error"),
        (612, "http_error"),
    ],
)
async def test_outer_status_is_not_success(
    provider: str, stage: str, status: int, category: str
) -> None:
    probe = await _observed(provider, stage, httpx.Response(status, text="nonblank"))
    assert probe.upstream_outcome() == category
    assert not probe.search_pairs and probe.markdown_digest is None


@pytest.mark.parametrize("provider", ["zenrows", "decodo"])
@pytest.mark.parametrize("status", [200, 204])
async def test_empty_fetch_is_not_evidence(provider: str, status: int) -> None:
    probe = await _observed(provider, "fetch", httpx.Response(status, text=" \n\t "))
    expected = "unfinished_response" if provider == "decodo" and status == 204 else "empty_markdown"
    assert probe.upstream_outcome() == expected


@pytest.mark.parametrize("stage", ["search", "fetch"])
@pytest.mark.parametrize("cancel", [False, True])
async def test_response_read_failure_clears_old_evidence(stage: str, cancel: bool) -> None:
    class BrokenStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"partial"
            if cancel:
                raise asyncio.CancelledError
            raise httpx.ReadError("private response marker")

    initial = (
        httpx.Response(200, json=_payload("zenrows", [_row("zenrows")]))
        if stage == "search"
        else httpx.Response(200, text="Accepted body")
    )
    probe = await _observed("zenrows", stage, initial)
    assert probe.upstream_outcome() == "success"
    with pytest.raises(asyncio.CancelledError if cancel else httpx.ReadError):
        await probe.response(httpx.Response(200, stream=BrokenStream()))
    assert probe.upstream_outcome() == ("cancelled" if cancel else "response_read")
    assert not probe.search_pairs and probe.markdown_digest is None
    assert probe.attempts[0].body_digest is None


@pytest.mark.parametrize(
    ("mutation", "category"),
    [
        ("cached", "preexisting_record"),
        ("no_request", "no_request"),
        ("not_ready", "fetch_not_ready"),
        ("different_body", "fetch_content_mismatch"),
        ("different_pair", "fetch_content_mismatch"),
        ("stdout", "fetch_content_mismatch"),
        ("cli_failed", "cli_failure"),
    ],
)
async def test_fetch_output_rejects_false_positive(
    mutation: str, category: str, tmp_path: Path
) -> None:
    body = "# Accepted\n"
    probe = await _observed("zenrows", "fetch", httpx.Response(200, text=body))
    if mutation == "no_request":
        probe = _Probe("zenrows", "fetch")
    probe.uncached_before = mutation != "cached"
    # Synthetic store state is used only to prove rejection, never as a positive workflow.
    store = URLStore()
    target = normalize_url(_TARGET)
    store.get_or_create(target)
    if mutation != "not_ready":
        content = "Substituted content" if mutation == "different_body" else body
        store.accept_candidate(
            target,
            raw_content="Different raw" if mutation == "different_pair" else content,
            content=content,
        )
        store.mark_ready(target)
    runtime = cast(Runtime, SimpleNamespace(store=store))
    stdout = body + "\n" if mutation == "stdout" else body
    assert _verified_output(probe, _paths(tmp_path), runtime, mutation != "cli_failed", stdout) == (
        category,
        0,
    )


async def test_decodo_whole_envelope_ready_is_not_verified_with_cli_success(
    tmp_path: Path,
) -> None:
    body = "  # Inner document\n\nArticle.\n"
    response = httpx.Response(200, json=_scrape(body))
    probe = await _observed("decodo", "fetch", response)
    probe.uncached_before = True
    assert probe.upstream_outcome() == "success"
    # Reproduce the rejected state: the entire wrapper was accepted by mocked LLM stages,
    # persisted as READY, and printed by a successful CLI. Synthetic state proves rejection only.
    store = URLStore()
    target = normalize_url(_TARGET)
    store.get_or_create(target)
    store.accept_candidate(target, raw_content=response.text, content=response.text)
    store.mark_ready(target)
    runtime = cast(Runtime, SimpleNamespace(store=store))
    assert _verified_output(probe, _paths(tmp_path), runtime, True, response.text + "\n") == (
        "fetch_content_mismatch",
        0,
    )


@pytest.mark.parametrize(
    "body", ["no final newline", "one final newline\n", "two final newlines\n\n"]
)
async def test_fetch_cli_newline_rule_is_exact(body: str, tmp_path: Path) -> None:
    report = await _run_case(
        "decodo",
        "fetch",
        {_KEYS["decodo"]: _SECRET},
        _paths(tmp_path),
        transport=httpx.MockTransport(lambda request: httpx.Response(200, text=body)),
    )
    assert report["category"] == "verified"
    assert report["attempts"][0]["body_chars"] == len(body)


async def test_cached_fetch_blocks_command_and_transport(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    original = Runtime.build
    calls = 0

    async def cached(*args: Any, **kwargs: Any) -> Runtime:
        runtime = await original(*args, **kwargs)
        target = normalize_url(_TARGET)
        runtime.store.get_or_create(target)
        runtime.store.accept_candidate(target, raw_content="cached", content="cached")
        runtime.store.mark_ready(target)
        return runtime

    def forbidden(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise AssertionError("unexpected transport")

    with (
        patch.object(Runtime, "build", side_effect=cached),
        pytest.raises(pytest.fail.Exception, match="preexisting_record"),
    ):
        await _run_case(
            "decodo",
            "fetch",
            {_KEYS["decodo"]: _SECRET},
            _paths(tmp_path),
            transport=httpx.MockTransport(forbidden),
        )
    report = json.loads(capsys.readouterr().out)
    assert report["commands"] == calls == 0 and not report["attempts"]
    assert report["cleanup"]


@pytest.mark.parametrize("stage", ["search", "fetch"])
@pytest.mark.parametrize(
    "mutation",
    ["method", "origin", "path", "host", "query", "duplicate", "extra", "second", "markdown"],
)
async def test_decodo_guard_blocks_unapproved_sends(stage: str, mutation: str) -> None:
    probe = _Probe("decodo", stage)
    calls = 0

    async def guard(request: httpx.Request) -> None:
        await probe.request(request, _SECRET)

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200)

    request = _request("decodo", stage)
    if mutation == "method":
        request.method = "GET"
    elif mutation == "origin":
        request.url = request.url.copy_with(host="unapproved.test")
    elif mutation == "path":
        request.url = request.url.copy_with(path="/v1/other")
    elif mutation == "host":
        request.headers["Host"] = "unapproved.test"
    elif mutation == "query":
        request.url = request.url.copy_add_param("extra", "1")
    elif mutation != "second":
        if mutation == "duplicate":
            body = request.content[:-1] + b"," + request.content[1:]
        else:
            fields = json.loads(request.content)
            fields["markdown" if mutation == "markdown" else "extra"] = 1
            body = json.dumps(fields).encode()
        request = httpx.Request("POST", request.url, content=body, headers=request.headers)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), event_hooks={"request": [guard]}
    ) as client:
        if mutation == "second":
            await client.send(_request("decodo", stage))
        with pytest.raises(
            ValueError, match="request_count" if mutation == "second" else "request_contract"
        ):
            await client.send(request)
    assert calls == (1 if mutation == "second" else 0)


def _assert_decodo_report(report: dict[str, Any], sends: int) -> None:
    assert report["provider"] == "decodo" and report["cleanup"]
    assert "endpoint" not in report and "digest" not in json.dumps(report)
    assert report["attempt_count"] == sends
    assert date.fromisoformat(report["date"])


@pytest.mark.parametrize(
    ("status", "media", "retry", "expected_media", "seconds", "category"),
    [
        (200, "Application/JSON; private=header-marker", "3", "application/json", 3, "verified"),
        (200, "text/plain", "NaN", "text/plain", None, "search_schema"),
        (403, "text/html; private=header-marker", "invalid", "text/html", None, "access_or_quota"),
        (429, "private/header-marker", "9" * 400, "other", None, "rate_limit"),
        (429, "application/json", "60", "application/json", 60, "rate_limit"),
    ],
)
async def test_decodo_evidence_is_safe(
    status: int,
    media: str,
    retry: str,
    expected_media: str,
    seconds: int | None,
    category: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    row = {**_row("decodo", url=_PRIVATE_URL), "outline": ["body-marker", "second-marker"]}
    payload = _payload("decodo", [row]) if category == "verified" else {"error": "native-marker"}
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            status,
            headers={"Content-Type": media, "Retry-After": retry, "X-Fixture": "header-marker"},
            json=payload,
        )

    case = _run_case(
        "decodo",
        "search",
        {_KEYS["decodo"]: _SECRET},
        _paths(tmp_path),
        transport=httpx.MockTransport(respond),
    )
    if category == "verified":
        report = await case
        captured = capsys.readouterr()
        assert json.loads(captured.out) == report
        error = ""
    else:
        with pytest.raises(pytest.fail.Exception, match=category) as failure:
            await case
        error = str(failure.value)
        captured = capsys.readouterr()
        report = json.loads(captured.out)
    public = captured.out + captured.err + caplog.text + error
    for marker in (
        _SECRET,
        _QUERY,
        _PRIVATE_URL,
        _BASE["decodo"],
        "body-marker",
        "second-marker",
        "native-marker",
        "header-marker",
        "body_digest",
        "endpoint",
    ):
        assert marker not in public
    assert calls == 1 and report["category"] == category
    _assert_decodo_report(report, calls)
    (attempt,) = report["attempts"]
    assert attempt["status"] == status and attempt["media_type"] == expected_media
    assert attempt["retry_after_seconds"] == seconds


@pytest.mark.parametrize("broken", [False, True])
async def test_decodo_fetch_keeps_content_private(
    broken: bool,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    body = "fetch-body-marker"
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if broken:
            raise httpx.ReadError("transport-marker " + _PRIVATE_URL)
        return httpx.Response(200, json=_scrape(body, task_id="task-marker"))

    case = _run_case(
        "decodo",
        "fetch",
        {_KEYS["decodo"]: _SECRET},
        _paths(tmp_path),
        transport=httpx.MockTransport(respond),
    )
    if broken:
        with pytest.raises(pytest.fail.Exception, match="no_http_response") as failure:
            await case
        error = str(failure.value)
    else:
        assert (await case)["category"] == "verified"
        error = ""
    captured = capsys.readouterr()
    _assert_decodo_report(json.loads(captured.out), 1)
    public = captured.out + captured.err + caplog.text + error
    assert calls == 1
    for marker in (
        _SECRET,
        _PRIVATE_URL,
        _BASE["decodo"],
        _TARGET,
        body,
        hashlib.sha256(body.encode()).hexdigest(),
        "task-marker",
        "transport-marker",
    ):
        assert marker not in public


@pytest.mark.parametrize("stage", ["search", "fetch"])
@pytest.mark.parametrize("mutation", ["method", "host", "key", "mode", "output", "target"])
async def test_guard_rejects_before_transport(
    stage: str, mutation: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = 0

    def forbidden(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(401)

    class WrongDispatch(httpx.AsyncClient):
        def build_request(self, method: str, url: httpx.URL | str, **kwargs: Any) -> httpx.Request:
            request = super().build_request(method, url, **kwargs)
            if mutation == "method":
                request.method = "DELETE"
            elif mutation == "host":
                request.headers["Host"] = "wrong.test"
            elif mutation == "key":
                request.headers["x-api-key"] = _SECRET
            elif mutation == "mode":
                request.url = (
                    request.url.copy_remove_param("mode")
                    if stage == "search"
                    else request.url.copy_add_param("mode", "auto")
                )
            elif mutation == "output":
                field = "extract" if stage == "search" else "response_type"
                request.url = request.url.copy_set_param(field, "wrong")
            else:
                request.url = request.url.copy_set_param("url", "https://wrong.test")
            return request

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        return WrongDispatch(**kwargs, transport=httpx.MockTransport(forbidden))

    with pytest.raises(pytest.fail.Exception, match="request_contract"):
        await _run_case("zenrows", stage, {_KEYS["zenrows"]: _SECRET}, _paths(tmp_path), factory)
    report = json.loads(capsys.readouterr().out)
    assert calls == report["attempt_count"] == 0
    assert report["commands"] == 1 and report["cleanup"] and len(report["attempts"]) == 1


async def test_zenrows_rejects_unmatched_title_without_logging_credentials(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    rows = [_row("zenrows", title=None), {"title": "Unrelated", "url": ""}]
    payload = _payload("zenrows", rows)
    with caplog.at_level(logging.DEBUG), pytest.raises(pytest.fail.Exception) as failure:
        await _run_case(
            "zenrows",
            "search",
            {_KEYS["zenrows"]: _SECRET},
            _paths(tmp_path),
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload)),
        )
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert report["category"] == "missing_title" and report["title_url_count"] == 0
    assert report["attempt_count"] == 1 and report["cleanup"]
    public = captured.out + captured.err + caplog.text + str(failure.value)
    for marker in (_SECRET, "apikey=", "Unrelated", "Public abstract", _TARGET):
        assert marker not in public


_PRIVATE_URL = "https://sensitive.example.test/account?private_probe=hidden"


@pytest.mark.parametrize("allocated", [0, 1])
async def test_setup_failure_closes_allocated_clients_without_sensitive_output(
    allocated: int, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    clients: list[httpx.AsyncClient] = []

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        if len(clients) == allocated:
            raise RuntimeError(_SECRET + _PRIVATE_URL)
        client = httpx.AsyncClient(
            **kwargs, transport=httpx.MockTransport(lambda request: httpx.Response(500))
        )
        clients.append(client)
        return client

    paths = _paths(tmp_path)
    with pytest.raises(pytest.fail.Exception, match="setup_failure") as failure:
        await _run_case("zenrows", "search", {_KEYS["zenrows"]: _SECRET}, paths, factory)
    output = capsys.readouterr().out
    assert all(client.is_closed for client in clients) and not paths.socket_file.exists()
    assert _SECRET not in output + str(failure.value) and _PRIVATE_URL not in output + str(
        failure.value
    )
    report = json.loads(output)
    assert report["cleanup"] and report["commands"] == 0 and not report["attempts"]


async def test_failure_before_daemon_adopts_runtime_closes_clients(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    clients: list[httpx.AsyncClient] = []

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        client = httpx.AsyncClient(
            **kwargs, transport=httpx.MockTransport(lambda request: httpx.Response(500))
        )
        clients.append(client)
        return client

    with (
        patch(
            "tests.integration.test_live_zenrows_decodo.ForegroundDaemon",
            side_effect=RuntimeError(_PRIVATE_URL),
        ),
        pytest.raises(pytest.fail.Exception, match="setup_failure"),
    ):
        await _run_case("decodo", "search", {_KEYS["decodo"]: _SECRET}, _paths(tmp_path), factory)
    assert clients and all(client.is_closed for client in clients)
    assert json.loads(capsys.readouterr().out)["cleanup"]


async def test_setup_deadline_is_bounded(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    entered, stopped = asyncio.Event(), asyncio.Event()

    async def blocked(*args: Any, **kwargs: Any) -> Runtime:
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()
        raise AssertionError("unreachable")

    with (
        patch.object(Runtime, "build", side_effect=blocked),
        pytest.raises(pytest.fail.Exception, match="setup_timeout"),
    ):
        await asyncio.wait_for(
            _run_case(
                "zenrows", "search", {_KEYS["zenrows"]: _SECRET}, _paths(tmp_path), budget=0.2
            ),
            timeout=2,
        )
    report = json.loads(capsys.readouterr().out)
    assert entered.is_set() and stopped.is_set() and report["cleanup"]
    assert report["commands"] == 0 and not report["attempts"]


@pytest.mark.parametrize("kind", ["transport", "body_read"])
async def test_request_failure_is_safe_and_does_not_retry(
    kind: str, tmp_path: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    calls = 0

    class BrokenStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"partial"
            raise httpx.ReadError(_SECRET + _PRIVATE_URL)

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if kind == "transport":
            raise httpx.ConnectError(str(request.url) + _PRIVATE_URL)
        return httpx.Response(200, stream=BrokenStream())

    expected = "no_http_response" if kind == "transport" else "response_read"
    with pytest.raises(pytest.fail.Exception, match=expected) as failure:
        await _run_case(
            "zenrows",
            "search",
            {_KEYS["zenrows"]: _SECRET},
            _paths(tmp_path),
            transport=httpx.MockTransport(respond),
        )
    captured = capsys.readouterr()
    public = captured.out + captured.err + caplog.text + str(failure.value)
    assert _SECRET not in public and _PRIVATE_URL not in public and _QUERY not in public
    report = json.loads(captured.out)
    assert report["cleanup"] and report["accepted"] == 0 and len(report["attempts"]) == calls == 1


async def test_request_deadline_cancels_only_owned_workflows(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    entered, cancelled, release_other = asyncio.Event(), asyncio.Event(), asyncio.Event()
    other = asyncio.create_task(release_other.wait())
    before = set(asyncio.all_tasks())

    async def blocked(request: httpx.Request) -> httpx.Response:
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
        raise AssertionError("unreachable")

    try:
        with pytest.raises(pytest.fail.Exception, match="request_timeout"):
            await asyncio.wait_for(
                _run_case(
                    "decodo",
                    "search",
                    {_KEYS["decodo"]: _SECRET},
                    _paths(tmp_path),
                    transport=httpx.MockTransport(blocked),
                    budget=0.4,
                ),
                timeout=2,
            )
        assert entered.is_set() and cancelled.is_set() and not other.done()
        assert not [task for task in asyncio.all_tasks() - before if not task.done()]
    finally:
        release_other.set()
        await other
    report = json.loads(capsys.readouterr().out)
    assert report["cleanup"] and len(report["attempts"]) == 1
    _assert_decodo_report(report, 1)


async def test_slow_workflow_unwind_records_deadline_before_joining_cleanup(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    unwinding, release = asyncio.Event(), asyncio.Event()
    overdue, finished = asyncio.Event(), asyncio.Event()

    async def cleanup() -> None:
        unwinding.set()
        await release.wait()
        finished.set()

    async def blocked(request: httpx.Request) -> httpx.Response:
        try:
            await asyncio.Event().wait()
        finally:
            await join_cleanup(asyncio.create_task(cleanup()))
        raise AssertionError("unreachable")

    @asynccontextmanager
    async def observed_daemon(*args: Any, **kwargs: Any) -> AsyncIterator[None]:
        on_timeout = kwargs["on_timeout"]

        def record_timeout() -> None:
            on_timeout()
            overdue.set()

        kwargs["on_timeout"] = record_timeout
        async with _private_daemon(*args, **kwargs):
            yield

    paths = _paths(tmp_path)
    before = set(asyncio.all_tasks())
    outcome: object
    with patch("tests.integration.test_live_zenrows_decodo._private_daemon", observed_daemon):
        task = asyncio.create_task(
            _run_case(
                "decodo",
                "search",
                {_KEYS["decodo"]: _SECRET},
                paths,
                transport=httpx.MockTransport(blocked),
                budget=0.4,
            )
        )
        try:
            await asyncio.wait_for(unwinding.wait(), timeout=1)
            await asyncio.wait_for(overdue.wait(), timeout=1)
            # The deadline is already a failure while our owned cleanup is still joined.
            assert not release.is_set() and not task.done()
        finally:
            release.set()
            (outcome,) = await asyncio.gather(task, return_exceptions=True)
    assert isinstance(outcome, pytest.fail.Exception) and "cleanup_timeout" in str(outcome)
    report = json.loads(capsys.readouterr().out)
    assert report["category"] == "cleanup_timeout" and not report["cleanup"]
    assert finished.is_set() and report["clients_closed"] and report["socket_removed"]
    assert not paths.socket_file.exists()
    assert not [pending for pending in asyncio.all_tasks() - before if not pending.done()]


async def test_unhashable_client_closes_owned_transport_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    class TrackedTransport(httpx.MockTransport):
        def __init__(self) -> None:
            super().__init__(
                lambda request: httpx.Response(200, json=_payload("decodo", [_row("decodo")]))
            )
            self.resource = (tmp_path / f"transport-{len(transports)}").open("w+b")
            self.close_calls = 0

        async def aclose(self) -> None:
            self.close_calls += 1
            self.resource.close()

    class UnhashableClient(httpx.AsyncClient):
        def __eq__(self, other: object) -> bool:
            return self is other

    clients: list[httpx.AsyncClient] = []
    transports: list[TrackedTransport] = []

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        transport = TrackedTransport()
        transports.append(transport)
        client = UnhashableClient(**kwargs, transport=transport)
        clients.append(client)
        return client

    paths = _paths(tmp_path)
    before = set(asyncio.all_tasks())
    try:
        report = await _run_case("decodo", "search", {_KEYS["decodo"]: _SECRET}, paths, factory)
    finally:
        resources_closed = all(transport.resource.closed for transport in transports)
        for transport in transports:
            transport.resource.close()
    assert report["category"] == "verified" and report["accepted"] == 1
    assert report["cleanup"] and report["clients_closed"] and report["socket_removed"]
    assert clients and all(client.is_closed for client in clients)
    assert resources_closed and all(transport.close_calls == 1 for transport in transports)
    assert not paths.socket_file.exists()
    assert not [pending for pending in asyncio.all_tasks() - before if not pending.done()]
    assert _SECRET not in capsys.readouterr().out


@pytest.mark.parametrize("cancelled_close", [False, True])
async def test_transport_close_failure_cannot_be_reported_as_closed(
    cancelled_close: bool, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    class BrokenTransport(httpx.MockTransport):
        def __init__(self) -> None:
            super().__init__(
                lambda request: httpx.Response(200, json=_payload("zenrows", [_row("zenrows")]))
            )
            self.close_calls = 0

        async def aclose(self) -> None:
            self.close_calls += 1
            if cancelled_close:
                raise asyncio.CancelledError(_SECRET + _PRIVATE_URL)
            raise RuntimeError(_SECRET + _PRIVATE_URL)

    clients: list[httpx.AsyncClient] = []
    transports: list[BrokenTransport] = []

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        transport = BrokenTransport()
        transports.append(transport)
        client = httpx.AsyncClient(**kwargs, transport=transport)
        clients.append(client)
        return client

    paths = _paths(tmp_path)
    with pytest.raises(pytest.fail.Exception, match="cleanup_failure") as failure:
        await _run_case("zenrows", "search", {_KEYS["zenrows"]: _SECRET}, paths, factory)
    assert clients and all(client.is_closed for client in clients)
    assert all(transport.close_calls == 1 for transport in transports)
    output = capsys.readouterr().out
    report = json.loads(output)
    assert not report["cleanup"] and not report["clients_closed"] and report["socket_removed"]
    assert _SECRET not in output + str(failure.value)
    assert _PRIVATE_URL not in output + str(failure.value)
    assert not paths.socket_file.exists()


@pytest.mark.parametrize("cancel_caller", [False, True])
async def test_slow_transport_close_finishes_owned_resources_after_deadline(
    cancel_caller: bool, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    entered, release, overdue = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class HeldTransport(httpx.AsyncBaseTransport):
        def __init__(self) -> None:
            self.resource = (tmp_path / f"transport-{len(transports)}").open("w+b")
            self.close_calls = 0

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=_payload("decodo", [_row("decodo")]))

        async def aclose(self) -> None:
            self.close_calls += 1
            entered.set()
            await release.wait()
            self.resource.close()

    clients: list[httpx.AsyncClient] = []
    transports: list[HeldTransport] = []

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        transport = HeldTransport()
        transports.append(transport)
        client = httpx.AsyncClient(**kwargs, transport=transport)
        clients.append(client)
        return client

    @asynccontextmanager
    async def observed_daemon(*args: Any, **kwargs: Any) -> AsyncIterator[None]:
        on_timeout = kwargs["on_timeout"]

        def record_timeout() -> None:
            on_timeout()
            overdue.set()

        kwargs["on_timeout"] = record_timeout
        async with _private_daemon(*args, **kwargs):
            yield

    paths = _paths(tmp_path)
    before = set(asyncio.all_tasks())
    outcome: object
    with patch("tests.integration.test_live_zenrows_decodo._private_daemon", observed_daemon):
        task = asyncio.create_task(
            _run_case("decodo", "search", {_KEYS["decodo"]: _SECRET}, paths, factory, budget=0.4)
        )
        try:
            await asyncio.wait_for(entered.wait(), timeout=1)
            if cancel_caller:
                task.cancel()
            await asyncio.wait_for(overdue.wait(), timeout=1)
            if cancel_caller:
                task.cancel()
            # Observe beyond the case deadline without cancelling the owned close.
            done, _ = await asyncio.wait({task}, timeout=0.2)
            assert not done and not release.is_set()
            assert any(
                client.is_closed and not transport.resource.closed
                for client, transport in zip(clients, transports, strict=True)
            )
        finally:
            release.set()
            (outcome,) = await asyncio.gather(task, return_exceptions=True)
            resources_closed = all(transport.resource.closed for transport in transports)
            for transport in transports:
                transport.resource.close()
    if cancel_caller:
        assert isinstance(outcome, asyncio.CancelledError)
    else:
        assert isinstance(outcome, pytest.fail.Exception) and "cleanup_timeout" in str(outcome)
    report = json.loads(capsys.readouterr().out)
    assert report["category"] == ("cancelled" if cancel_caller else "cleanup_timeout")
    assert not report["cleanup"] and report["clients_closed"] and report["socket_removed"]
    assert resources_closed and all(transport.close_calls == 1 for transport in transports)
    assert not paths.socket_file.exists()
    assert not [pending for pending in asyncio.all_tasks() - before if not pending.done()]


@pytest.mark.parametrize("during_cleanup", [False, True])
async def test_external_cancellation_propagates_and_releases_owned_resources(
    during_cleanup: bool, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    clients: list[httpx.AsyncClient] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        if not during_cleanup:
            entered.set()
            await asyncio.Event().wait()
        return httpx.Response(200, json=_payload("decodo", [_row("decodo")]))

    class Client(httpx.AsyncClient):
        async def aclose(self) -> None:
            if during_cleanup:
                entered.set()
                await release.wait()
            await super().aclose()

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        client = Client(**kwargs, transport=httpx.MockTransport(respond))
        clients.append(client)
        return client

    paths = _paths(tmp_path)
    before = set(asyncio.all_tasks())
    task = asyncio.create_task(
        _run_case("decodo", "search", {_KEYS["decodo"]: _SECRET}, paths, factory, budget=2)
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert all(client.is_closed for client in clients) and not paths.socket_file.exists()
    assert not [pending for pending in asyncio.all_tasks() - before if not pending.done()]
    report = json.loads(capsys.readouterr().out)
    assert report["category"] == "cancelled" and report["cleanup"]
    _assert_decodo_report(report, 1)


@pytest.mark.parametrize(("provider", "stage"), _CASES)
async def test_configuration_is_isolated_and_uses_one_attempt(
    provider: str, stage: str, tmp_path: Path
) -> None:
    original = Runtime.build
    built: list[Runtime] = []

    async def inspected(*args: Any, **kwargs: Any) -> Runtime:
        config = args[0]
        assert config.retry.max_attempts == 1
        assert [
            row.interface
            for p in config.providers
            if p.kind in ("agent", "llm")
            for row in p.instances
        ] == ["processing"]
        assert config.retry.request_timeout_seconds == (200 if provider == "zenrows" else 170)
        runtime = await original(*args, **kwargs)
        built.append(runtime)
        return runtime

    def respond(request: httpx.Request) -> httpx.Response:
        return (
            httpx.Response(200, json=_payload(provider, [_row(provider)]))
            if stage == "search"
            else httpx.Response(200, text="Native page")
        )

    with (
        patch.object(Runtime, "build", side_effect=inspected),
        patch.object(cli, "run_command", wraps=cli.run_command) as command,
    ):
        await _run_case(
            provider,
            stage,
            {_KEYS[provider]: _SECRET},
            _paths(tmp_path),
            transport=httpx.MockTransport(respond),
        )
    assert built and command.await_count == 1
    assert command.await_args is not None
    args = command.await_args.args[0]
    assert args.command == stage
    if stage == "search":
        instance = "web" if provider == "zenrows" else "search"
        assert json.loads(args.providers) == {provider: [{"instance": instance}]}
        assert args.keywords == ["Python asyncio documentation"]
        assert args.question is args.include_others is None


@pytest.mark.parametrize("status", [202, 204])
async def test_decodo_unfinished_status_is_not_completed_markdown(status: int) -> None:
    probe = await _observed("decodo", "fetch", httpx.Response(status, text="nonblank pending body"))
    assert probe.upstream_outcome() == "unfinished_response"
    assert probe.markdown_digest is None


@pytest.mark.parametrize("fault", ["failure", "timeout"])
async def test_post_bind_setup_failure_removes_owned_listener(
    fault: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    daemons: list[ForegroundDaemon] = []
    original = ForegroundDaemon.__init__

    def initialize(self: ForegroundDaemon, *args: Any, **kwargs: Any) -> None:
        original(self, *args, **kwargs)
        daemons.append(self)

        def fail_ready() -> None:
            if fault == "failure":
                raise RuntimeError(_PRIVATE_URL)

        self.ready.set = fail_ready  # type: ignore[method-assign]

    paths = _paths(tmp_path)
    before = set(asyncio.all_tasks())
    try:
        with patch.object(ForegroundDaemon, "__init__", initialize):
            category = "setup_failure" if fault == "failure" else "setup_timeout"
            with pytest.raises(pytest.fail.Exception, match=category):
                await _run_case(
                    "zenrows",
                    "search",
                    {_KEYS["zenrows"]: _SECRET},
                    paths,
                    transport=httpx.MockTransport(lambda request: httpx.Response(500)),
                    budget=0.4,
                )
        output = capsys.readouterr().out
        report = json.loads(output)
        assert _PRIVATE_URL not in output
        assert report["cleanup"] and report["socket_removed"]
        assert daemons and all(daemon.stopped.is_set() for daemon in daemons)
        assert all(daemon._server is None or not daemon._server.is_serving() for daemon in daemons)
        assert not [task for task in asyncio.all_tasks() - before if not task.done()]
    finally:
        for daemon in daemons:
            await daemon.stop_for_test()


@pytest.mark.parametrize(
    "target",
    [
        "https://www.google.com/search?q=other",
        "https://www.google.com/search?" + urlencode([("q", _QUERY), ("q", _QUERY)]),
        "https://www.google.com/other?" + urlencode({"q": _QUERY}),
        "https://unrelated.test/search?" + urlencode({"q": _QUERY}),
    ],
    ids=["query", "duplicate", "path", "origin"],
)
async def test_nested_google_query_contract_is_exact(target: str) -> None:
    request = _request("zenrows", "search")
    pairs = [
        (key, target if key == "url" else value) for key, value in request.url.params.multi_items()
    ]
    request.url = request.url.copy_with(query=urlencode(pairs).encode())
    with pytest.raises(ValueError, match="request_contract"):
        await _Probe("zenrows", "search").request(request, _SECRET)


@pytest.mark.parametrize("method", ["stop_for_test", "_shutdown_coordinator"])
async def test_daemon_stop_is_bounded_by_remaining_case_deadline(
    method: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    original = getattr(ForegroundDaemon, method)
    clients: list[httpx.AsyncClient] = []

    async def blocked(self: ForegroundDaemon) -> None:
        entered.set()
        await release.wait()
        await original(self)

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        client = httpx.AsyncClient(
            **kwargs,
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json=_payload("decodo", [_row("decodo")]))
            ),
        )
        clients.append(client)
        return client

    paths = _paths(tmp_path)
    before = set(asyncio.all_tasks())
    outcome: object
    with patch.object(ForegroundDaemon, method, blocked):
        task = asyncio.create_task(
            _run_case("decodo", "search", {_KEYS["decodo"]: _SECRET}, paths, factory, budget=0.4)
        )
        try:
            await asyncio.wait_for(entered.wait(), timeout=1)
            done, _ = await asyncio.wait({task}, timeout=0.7)
        finally:
            # The observer must never strand the deliberately blocked owned fixture.
            release.set()
            (outcome,) = await asyncio.gather(task, return_exceptions=True)
    assert done, "daemon stop exceeded the smoke deadline"
    assert isinstance(outcome, pytest.fail.Exception) and "cleanup_timeout" in str(outcome)
    report = json.loads(capsys.readouterr().out)
    assert report["clients_closed"] and report["socket_removed"]
    assert clients and all(client.is_closed for client in clients)
    assert not paths.socket_file.exists()
    assert not [pending for pending in asyncio.all_tasks() - before if not pending.done()]


async def test_external_cancellation_survives_shutdown_deadline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    original = ForegroundDaemon._shutdown_coordinator

    async def blocked(self: ForegroundDaemon) -> None:
        entered.set()
        await release.wait()
        await original(self)

    paths = _paths(tmp_path)
    before = set(asyncio.all_tasks())
    outcome: object
    with patch.object(ForegroundDaemon, "_shutdown_coordinator", blocked):
        task = asyncio.create_task(
            _run_case(
                "zenrows",
                "search",
                {_KEYS["zenrows"]: _SECRET},
                paths,
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(200, json=_payload("zenrows", [_row("zenrows")]))
                ),
                budget=0.4,
            )
        )
        try:
            await asyncio.wait_for(entered.wait(), timeout=1)
            task.cancel()
            done, _ = await asyncio.wait({task}, timeout=0.7)
        finally:
            release.set()
            (outcome,) = await asyncio.gather(task, return_exceptions=True)
    assert done and isinstance(outcome, asyncio.CancelledError)
    report = json.loads(capsys.readouterr().out)
    assert report["category"] == "cancelled"
    assert report["clients_closed"] and report["socket_removed"]
    assert not paths.socket_file.exists()
    assert not [pending for pending in asyncio.all_tasks() - before if not pending.done()]
