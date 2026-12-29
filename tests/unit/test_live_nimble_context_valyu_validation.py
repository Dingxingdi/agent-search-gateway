"""Run each smoke through its private CLI socket, replacing only external HTTP."""

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from agent_search_gateway.cli import commands as cli
from agent_search_gateway.runtime.assembly import Runtime
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.url_normalization import normalize_url
from tests.acceptance.test_nimble_context_valyu import _FETCH, _SEARCH, _markdown
from tests.integration import test_live_context_dev as context_dev
from tests.integration import test_live_nimble as nimble
from tests.integration import test_live_valyu as valyu
from tests.integration._live_nimble_context_valyu import _TARGET, _run
from tests.unit.test_live_langsearch_validation import _client_factory

_CASES = {
    case.label: case
    for case in (
        nimble.SEARCH,
        nimble.FETCH,
        context_dev.SEARCH,
        context_dev.FETCH,
        valyu.SEARCH,
        valyu.FETCH,
        valyu.PAPER,
    )
}
_PAPER = "https://arxiv.org/abs/1706.03762"
_HIT = {
    "title": "Public title",
    "url": "https://example.test/work?private_marker=1",
    "content": "private body",
}
_PAPER_ITEM = {
    "source_type": "paper",
    "title": "Transformer",
    "id": "opaque-result-id",
    "url": _PAPER,
    "abstract": "Example",
    "authors": ["A. Author"],
    "publication_date": "2017-06-12",
    "doi": "10.1000/example",
}
_MARKER = "private-account-detail"


def _env(label: str) -> dict[str, str]:
    return {_CASES[label].provider.upper() + "_API_KEY": _MARKER}


def _paths(directory: Path) -> RuntimePaths:
    return RuntimePaths(directory / "config.toml", directory / "daemon.sock", directory / "results")


async def test_nimble_live_search_requires_positive_retrieval(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    queries: list[str] = []

    def empty(request: httpx.Request) -> httpx.Response:
        queries.append(json.loads(request.content)["query"])
        return httpx.Response(200, json={"results": []})

    with pytest.raises(pytest.fail.Exception, match="empty_results"):
        await _run(
            _CASES["L1"], _env("L1"), _paths(tmp_path), _client_factory(httpx.MockTransport(empty))
        )
    report = json.loads(capsys.readouterr().out)
    assert report["accepted"] == 0 and report["cleanup"]
    assert report["endpoint"] == _SEARCH["nimble"][0]
    assert len(set(queries)) == len(queries) == report["commands"] == 2


@pytest.mark.parametrize(
    ("label", "family", "row_type", "query"),
    [
        ("L5", "web", "web", "Python asyncio documentation"),
        ("L7", "academic", "paper", "Attention Is All You Need transformer architecture"),
    ],
)
async def test_live_valyu_drivers_target_disjoint_search_namespaces(
    label: str, family: str, row_type: str, query: str, tmp_path: Path
) -> None:
    sent: list[object] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        item = _PAPER_ITEM if family == "academic" else _HIT
        return httpx.Response(200, json={"success": True, "results": [item]})

    paths = _paths(tmp_path)
    with (
        patch.object(Runtime, "build", wraps=Runtime.build) as build,
        patch.object(cli, "run_command", wraps=cli.run_command) as command,
    ):
        await _run(_CASES[label], _env(label), paths, _client_factory(httpx.MockTransport(respond)))
    build.assert_awaited_once()
    assert build.await_args is not None
    config = build.await_args.args[0]
    native, postprocessor = config.providers
    assert native.name == "valyu" and [row.interface for row in native.instances] == [family]
    assert postprocessor.kind == "llm" and [row.interface for row in postprocessor.instances] == [
        "processing"
    ]
    command.assert_awaited_once()
    assert command.await_args is not None
    args = command.await_args.args[0]
    assert args.command == "search" and args.keywords == [query]
    assert json.loads(args.providers) == {"valyu": [{"instance": family}]}
    assert args.question is args.include_others is None
    _, body = _SEARCH["valyu"]
    assert isinstance(body, dict)
    expected = {**body, "query": query}
    if family == "academic":
        expected.update(search_type="proprietary", included_sources=["academic"])
    assert sent == [expected]
    (result,) = paths.results_dir.glob("search-*.jsonl")
    assert json.loads(result.read_text())["type"] == row_type


@pytest.mark.parametrize("label", list(_CASES))
async def test_verified_contract_through_private_cli(
    label: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    provider = _CASES[label].provider
    fetch = label in ("L2", "L4", "L6")
    calls: list[tuple[str, str, dict[str, Any]]] = []

    def success(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append((request.method, str(request.url), body))
        if fetch:
            payload = _markdown(provider, _TARGET, " extracted Markdown ")
        elif label == "L3":
            payload = {
                "results": [{**_HIT, "description": "Search snippet"}, {"url": None}],
                "next_cursor": None,
                "request_id": "00000000-0000-4000-8000-000000000001",
            }
        else:
            payload = {"success": True, "results": [_PAPER_ITEM if label == "L7" else _HIT]}
        return httpx.Response(
            206 if provider == "valyu" else 200,
            json={**payload, "warnings": [_MARKER], "error": _MARKER, "partial": True},
        )

    paths = _paths(tmp_path)
    clients: list[httpx.AsyncClient] = []
    with patch.object(cli, "run_command", wraps=cli.run_command) as command:
        await _run(
            _CASES[label],
            _env(label),
            paths,
            _client_factory(httpx.MockTransport(success), clients),
            base="https://provider.example.test/custom/",
        )
    assert command.await_count == len(calls) == 1
    for invocation, (method, url, sent) in zip(command.await_args_list, calls, strict=True):
        args, used_paths = invocation.args
        assert used_paths == paths and method == "POST"
        if fetch:
            assert args.command == "fetch" and not hasattr(args, "providers")
            route, expected = _FETCH[provider]
            assert isinstance(expected, dict)
            expected = {
                **expected,
                **({"urls": [_TARGET]} if provider == "valyu" else {"url": _TARGET}),
            }
        else:
            instance = {"L1": "search", "L3": "web_search", "L5": "web", "L7": "academic"}[label]
            assert args.command == "search" and args.include_others is None
            assert json.loads(args.providers) == {provider: [{"instance": instance}]}
            assert args.question is None and len(args.keywords) == 1
            route, expected = _SEARCH[provider]
            assert isinstance(expected, dict)
            expected = {**expected, "query": args.keywords[0]}
            if label == "L7":
                expected.update(search_type="proprietary", included_sources=["academic"])
        assert url == "https://provider.example.test/custom" + route
        assert sent == expected
    output = capsys.readouterr().out
    assert _MARKER not in output and "private body" not in output and "private_marker" not in output
    e = json.loads(output)
    assert (e["label"], e["category"], e["accepted"]) == (label, "verified", 1)
    if label in {"L1", "L3"}:
        assert e["title_url_count"] == 1
    if label == "L3":
        assert e["endpoint"] == "/v1/search"
        assert e["attempts"][0]["received"] == 2
        [output_path] = paths.results_dir.glob("search-*.jsonl")
        assert json.loads(output_path.read_text())["abstract"] == "Search snippet"
    assert len(e["attempts"]) == e["commands"] == len(calls)
    assert e["legacy_attempt_count"] == 0
    assert all(c.is_closed for c in clients) and e["cleanup"] and not paths.socket_file.exists()
    if fetch:
        assert e["matched_markdown"]
    elif label == "L7":
        assert e["quality"] == {
            "authors": 1,
            "abstract": 1,
            "published_date": 1,
            "doi": 1,
            "arxiv_id": 1,
            "native_id": 1,
        }
    else:
        assert e["empty_bodies"]


@pytest.mark.parametrize(
    ("label", "status", "payload", "blocker"),
    [
        ("L1", 401, {}, "authentication"),
        ("L2", 200, {"status": "failed"}, "business_failure"),
        ("L2", 200, _markdown("nimble", _TARGET + "/other", "body"), "identity"),
        ("L4", 200, {"url": _TARGET, "markdown": {"success": False}}, "business_failure"),
        ("L4", 200, {"url": _TARGET, "markdown": {"success": True, "data": 1}}, "schema"),
        ("L3", 200, {"error_code": "X", "results": []}, "business_failure"),
        ("L3", 200, {"results": {}}, "schema"),
        ("L3", 200, {"results": [{"url": _TARGET, "description": []}]}, "unusable_results"),
        ("L4", 200, _markdown("context_dev", _TARGET + "#other", "body"), "identity"),
        ("L5", 200, {"success": 1, "results": []}, "schema"),
        (
            "L6",
            206,
            {
                "success": True,
                "results": [
                    {"url": _TARGET, "final_url": None, "status": "success", "content": "body"}
                ],
            },
            "identity",
        ),
        (
            "L7",
            200,
            {"success": True, "results": [{**_PAPER_ITEM, "id": " "}]},
            "unusable_results",
        ),
        (
            "L7",
            200,
            {"success": True, "results": [{**_PAPER_ITEM, "source_type": "book"}]},
            "unusable_results",
        ),
        (
            "L7",
            200,
            {"success": True, "results": [{**_PAPER_ITEM, "url": "ftp://paper.test/work"}]},
            "unusable_results",
        ),
        ("L1", 402, {}, "credit"),
        ("L7", 401, {}, "authentication"),
        ("L7", 402, {}, "credit"),
        ("L7", 200, {"success": True, "results": {}}, "schema"),
        ("L5", 403, {}, "access_or_quota"),
        ("L6", 422, {}, "unprocessable"),
        ("L6", 200, _markdown("valyu", _TARGET, "  "), "empty_content"),
        (
            "L7",
            200,
            {"success": True, "results": [{**_PAPER_ITEM, "source": "web"}]},
            "unusable_results",
        ),
    ],
)
async def test_precise_blocker_without_extra_business_query(
    label: str,
    status: int,
    payload: dict[str, Any],
    blocker: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={**payload, "account": _MARKER, "message": _MARKER})

    with pytest.raises(pytest.fail.Exception, match=blocker):
        await _run(
            _CASES[label], _env(label), _paths(tmp_path), _client_factory(httpx.MockTransport(fail))
        )
    output = capsys.readouterr().out
    assert _MARKER not in output
    report = json.loads(output)
    assert report["commands"] == len(report["attempts"]) == 1 and report["cleanup"]
    assert report["attempts"][0]["status"] == status
    assert report["accepted"] == 0


@pytest.mark.parametrize("label", list(_CASES))
async def test_missing_reference_never_constructs_client(label: str, tmp_path: Path) -> None:
    def forbidden(**kwargs: Any) -> httpx.AsyncClient:
        pytest.fail("client constructed")

    with pytest.raises(pytest.skip.Exception, match=label + " missing_key"):
        await _run(_CASES[label], {}, _paths(tmp_path), forbidden)


@pytest.mark.parametrize(
    ("label", "mutation"),
    [
        ("L1", "method"),
        ("L5", "remove_credential"),
        ("L1", "extract"),
        ("L1", "legacy_host"),
        ("L2", "legacy_host"),
        ("L3", "legacy_route"),
        ("L4", "search"),
        ("L1", "wrong_host_header"),
        ("L2", "extra_credential"),
        ("L3", "misplaced_credential"),
        ("L3", "wrong_media_type"),
        ("L1", "integer_flag"),
        ("L4", "integer_format"),
        ("L1", "include_answer"),
        ("L3", "highlights"),
        ("L5", "numeric_bool"),
        ("L4", "host"),
        ("L6", "extra_url"),
        ("L7", "web_mode"),
    ],
)
async def test_exact_guard_stops_unapproved_requests_before_transport(
    label: str, mutation: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    forwarded = 0

    class Modified(httpx.AsyncClient):
        def build_request(self, method: str, url: httpx.URL | str, **kwargs: Any) -> httpx.Request:
            body = kwargs["json"]
            if mutation == "method":
                method = "GET"
            elif mutation == "remove_credential":
                kwargs["headers"] = {}
            elif mutation == "extract":
                url = "https://api.nimbleway.com/v2/extract"
            elif mutation == "legacy_host":
                url = httpx.URL(url).copy_with(host="sdk.nimbleway.com")
            elif mutation == "legacy_route":
                url = "https://api.context.dev/v1/web/search"
            elif mutation == "search":
                url = "https://api.context.dev/v1/search"
            elif mutation == "wrong_host_header":
                kwargs["headers"]["Host"] = "sdk.nimbleway.com"
            elif mutation == "extra_credential":
                kwargs["headers"]["x-api-key"] = _MARKER
            elif mutation == "misplaced_credential":
                kwargs["headers"] = {"x-api-key": _MARKER}
            elif mutation == "wrong_media_type":
                kwargs["headers"]["Content-Type"] = "text/plain"
            elif mutation == "integer_flag":
                body["full_content"] = 0
            elif mutation == "integer_format":
                body["formats"]["markdown"] = 1
            elif mutation == "host":
                url = "https://other.example.test/v1/web/scrape?private_marker=1"
            elif mutation == "extra_url":
                body["urls"].append("https://other.example.test")
            elif mutation == "web_mode":
                body["search_type"] = "web"
            elif mutation == "numeric_bool":
                body["max_num_results"] = 10.0
            else:
                body[mutation] = True
            return super().build_request(method, url, **kwargs)

    def forbidden(request: httpx.Request) -> httpx.Response:
        nonlocal forwarded
        forwarded += 1
        return httpx.Response(401)

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        return Modified(transport=httpx.MockTransport(forbidden), **kwargs)

    with pytest.raises(pytest.fail.Exception, match="unexpected_request"):
        await _run(_CASES[label], _env(label), _paths(tmp_path), factory)
    captured = capsys.readouterr().out
    assert "private_marker" not in captured and _MARKER not in captured
    report = json.loads(captured)
    assert forwarded == 0
    assert not report["attempts"] and report["commands"] == 1 and report["cleanup"]


async def test_observer_rejects_duplicate_search_fields_before_transport(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = 0

    class DuplicateQuery(httpx.AsyncClient):
        def build_request(self, method: str, url: httpx.URL | str, **kwargs: Any) -> httpx.Request:
            body = json.dumps(kwargs.pop("json"))
            kwargs["headers"]["Content-Type"] = "application/json"
            kwargs["content"] = '{"query":"unapproved",' + body[1:]
            return super().build_request(method, url, **kwargs)

    def observe(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(401)

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        return DuplicateQuery(transport=httpx.MockTransport(observe), **kwargs)

    with pytest.raises(pytest.fail.Exception):
        await _run(context_dev.SEARCH, _env("L3"), _paths(tmp_path), factory)
    report = json.loads(capsys.readouterr().out)
    assert calls == report["attempt_count"] == 0
    assert report["category"] == "unexpected_request" and report["cleanup"]


@pytest.mark.parametrize(
    ("label", "official", "legacy"),
    [
        ("L1", "https://api.nimbleway.com/v2/search", "https://sdk.nimbleway.com/v2/search"),
        ("L3", "https://api.context.dev/v1/search", "https://api.context.dev/v1/web/search"),
    ],
)
@pytest.mark.parametrize("mutate_retry", [False, True])
async def test_retry_never_reaches_legacy_address(
    label: str,
    official: str,
    legacy: str,
    mutate_retry: bool,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sent: list[str] = []

    class RetryClient(httpx.AsyncClient):
        def build_request(self, method: str, url: httpx.URL | str, **kwargs: Any) -> httpx.Request:
            if sent and mutate_retry:
                url = legacy
            return super().build_request(method, url, **kwargs)

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        if len(sent) == 1:
            raise httpx.ConnectError(_MARKER)
        return httpx.Response(200, json={"results": [_HIT]})

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        return RetryClient(**kwargs, transport=httpx.MockTransport(respond))

    run = _run(_CASES[label], _env(label), _paths(tmp_path), factory)
    if mutate_retry:
        with pytest.raises(pytest.fail.Exception, match="unexpected_request"):
            await run
    else:
        await run
    output = capsys.readouterr().out
    report = json.loads(output)
    assert sent == [official] * (1 if mutate_retry else 2)
    assert _MARKER not in output and report["cleanup"] and report["commands"] == 1
    assert report["attempt_count"] == len(sent) and report["legacy_attempt_count"] == 0
    assert report["attempts"][0]["outcome"] == "network"
    assert report["accepted"] == int(not mutate_retry)


@pytest.mark.parametrize("label", ["L1", "L7"])
async def test_success_status_is_not_reused_after_retry_transport_error(
    label: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                200, json={"success": True, "results": [_PAPER_ITEM if label == "L7" else _HIT]}
            )
        raise httpx.ConnectError(_MARKER, request=request)

    class InterruptedRead(httpx.AsyncClient):
        async def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
            await super().send(request, **kwargs)
            # The headers/JSON hook saw the first response before transport failed.
            raise httpx.ReadError(_MARKER, request=request)

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        return InterruptedRead(transport=httpx.MockTransport(respond), **kwargs)

    with pytest.raises(pytest.fail.Exception, match="network"):
        await _run(_CASES[label], _env(label), _paths(tmp_path), factory)
    report = json.loads(capsys.readouterr().out)
    assert report["commands"] == 1 and calls == 2
    assert report["attempts"] == [
        {"outcome": "success", "received": 1, "status": 200},
        {"outcome": "network", "received": None, "status": None},
    ]
    assert report["control_error"] and report["cleanup"]


@pytest.mark.parametrize("backoff", [True, False], ids=["retry-after", "active-request"])
async def test_deadline_closes_only_owned_resources(
    backoff: bool, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    entered, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def transport(request: httpx.Request) -> httpx.Response:
        entered.set()
        if backoff:
            return httpx.Response(429, headers={"Retry-After": "3600"})
        try:
            await release.wait()
        finally:
            cancelled.set()
        return httpx.Response(200)

    other = asyncio.create_task(release.wait())
    clients: list[httpx.AsyncClient] = []
    paths = _paths(tmp_path)
    try:
        with pytest.raises(pytest.fail.Exception, match="deadline"):
            await asyncio.wait_for(
                _run(
                    _CASES["L1"],
                    _env("L1"),
                    paths,
                    _client_factory(httpx.MockTransport(transport), clients),
                    budget=0.5,
                ),
                timeout=2,
            )
        assert entered.is_set() and (backoff or cancelled.is_set()) and not other.done()
    finally:
        release.set()
        await other
    e = json.loads(capsys.readouterr().out)
    assert len(e["attempts"]) == e["commands"] == 1 and e["cleanup"]
    assert e["attempts"][0]["status"] == (429 if backoff else None)
    assert clients and all(c.is_closed for c in clients) and not paths.socket_file.exists()


async def test_cached_body_cannot_verify_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    real_build = Runtime.build

    async def seeded(*args: Any, **kwargs: Any) -> Runtime:
        runtime = await real_build(*args, **kwargs)
        target = normalize_url(_TARGET)
        runtime.store.admit(target, "Cached record")
        runtime.store.accept_candidate(target, raw_content="Cached", content="Cached")
        runtime.store.mark_ready(target)
        return runtime

    monkeypatch.setattr(Runtime, "build", seeded)

    def forbidden(request: httpx.Request) -> httpx.Response:
        pytest.fail("contacted vendor for a contaminated store")

    with pytest.raises(pytest.fail.Exception, match="preexisting_record"):
        await _run(
            _CASES["L4"],
            _env("L4"),
            _paths(tmp_path),
            _client_factory(httpx.MockTransport(forbidden)),
        )
    e = json.loads(capsys.readouterr().out)
    assert not e["attempts"] and e["commands"] == e["accepted"] == 0 and e["cleanup"]


@pytest.mark.parametrize(
    ("items", "accepted", "doi_count", "arxiv_count"),
    [
        (
            [
                {
                    "source_type": "paper",
                    "id": "opaque-result",
                    "title": "Sparse paper",
                    "url": "https://journal.test/paper",
                }
            ],
            1,
            0,
            0,
        ),
        (
            [
                {**_PAPER_ITEM, "id": "result-1"},
                {**_PAPER_ITEM, "id": "result-2"},
            ],
            1,
            1,
            1,
        ),
        (
            [
                {
                    "source_type": "paper",
                    "id": native,
                    "title": "Sparse paper",
                    "url": "https://journal.test/paper",
                }
                for native in ("result-1", "result-2")
            ],
            2,
            0,
            0,
        ),
    ],
    ids=["opaque-without-strong-ids", "strong-id-merge", "sparse-duplicates"],
)
async def test_valyu_papers_accept_result_ids_without_requiring_paper_granularity(
    items: list[dict[str, Any]],
    accepted: int,
    doi_count: int,
    arxiv_count: int,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    queries: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        queries.append(json.loads(request.content)["query"])
        return httpx.Response(200, json={"success": True, "results": items})

    await _run(
        valyu.PAPER, _env("L7"), _paths(tmp_path), _client_factory(httpx.MockTransport(respond))
    )
    report = json.loads(capsys.readouterr().out)
    assert report["category"] == "verified" and report["cleanup"]
    assert len(queries) == report["commands"] == report["attempt_count"] == 1
    assert report["accepted"] == report["quality"]["native_id"] == accepted
    assert report["quality"]["doi"] == doi_count
    assert report["quality"]["arxiv_id"] == arxiv_count
    [result_file] = _paths(tmp_path).results_dir.glob("search-*.jsonl")
    rows = [json.loads(line) for line in result_file.read_text().splitlines()]
    assert len(rows) == accepted and all(row["type"] == "paper" for row in rows)


@pytest.mark.parametrize(
    ("alternate", "category"),
    [
        ([_PAPER_ITEM], "verified"),
        ([], "empty_results"),
        ([{**_PAPER_ITEM, "id": ""}], "unusable_results"),
    ],
    ids=["opaque-alternate", "both-empty", "invalid-alternate"],
)
async def test_paper_empty_primary_selects_at_most_one_alternate(
    alternate: list[dict[str, Any]],
    category: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    queries: list[str] = []
    responses = iter([[], alternate])

    def respond(request: httpx.Request) -> httpx.Response:
        queries.append(json.loads(request.content)["query"])
        return httpx.Response(200, json={"success": True, "results": next(responses)})

    run = _run(
        valyu.PAPER, _env("L7"), _paths(tmp_path), _client_factory(httpx.MockTransport(respond))
    )
    if category == "verified":
        await run
    else:
        with pytest.raises(pytest.fail.Exception, match=category):
            await run
    report = json.loads(capsys.readouterr().out)
    assert len(queries) == report["commands"] == report["attempt_count"] == 2
    assert queries[0] != queries[1]
    assert report["accepted"] == int(category == "verified")


@pytest.mark.parametrize("label", ["L1", "L3"])
@pytest.mark.parametrize(
    "changed", [{"description": "Different snippet"}, {"url": "https://wrong.test/"}]
)
async def test_search_probe_checks_admitted_metadata_against_the_response(
    label: str, changed: dict[str, str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.integration._live_nimble_context_valyu import Probe

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"results": [{**_HIT, "description": "Search snippet"}]})

    observe = Probe.response

    async def mismatched(probe: Probe, response: httpx.Response) -> None:
        payload = {"results": [{**_HIT, "description": "Search snippet", **changed}]}
        await observe(probe, httpx.Response(response.status_code, json=payload))

    with (
        patch.object(Probe, "response", mismatched),
        pytest.raises(pytest.fail.Exception, match="metadata_mismatch"),
    ):
        await _run(
            _CASES[label],
            _env(label),
            _paths(tmp_path),
            _client_factory(httpx.MockTransport(respond)),
        )
    report = json.loads(capsys.readouterr().out)
    assert report["commands"] == report["accepted"] == 1


@pytest.mark.parametrize("label", ["L1", "L3"])
async def test_search_evidence_requires_title_on_a_matched_url(
    label: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        items = [{"url": _TARGET, "description": "Snippet"}, {"title": "Unrelated"}]
        return httpx.Response(200, json={"results": items})

    with pytest.raises(pytest.fail.Exception, match="missing_title"):
        await _run(
            _CASES[label],
            _env(label),
            _paths(tmp_path),
            _client_factory(httpx.MockTransport(respond)),
        )
    report = json.loads(capsys.readouterr().out)
    assert report["accepted"] == 1 and report["title_url_count"] == 0


async def test_alternate_only_after_empty_can_verify_second_query(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    queries: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        queries.append(json.loads(request.content)["query"])
        return httpx.Response(200, json={"results": [_HIT] if len(queries) == 2 else []})

    await _run(
        _CASES["L3"], _env("L3"), _paths(tmp_path), _client_factory(httpx.MockTransport(respond))
    )
    e = json.loads(capsys.readouterr().out)
    assert len(set(queries)) == len(queries) == 2 and e["accepted"] == 1 and e["empty_bodies"]


async def test_safe_failure_diagnostics_under_debug_capture(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    def failed(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "error_code": "UPSTREAM_ACCOUNT_CODE",
                "message": _MARKER,
                "nested": {"other": "private-body-marker", "url": _HIT["url"]},
            },
        )

    with caplog.at_level(logging.DEBUG), pytest.raises(pytest.fail.Exception) as failure:
        await _run(
            _CASES["L3"], _env("L3"), _paths(tmp_path), _client_factory(httpx.MockTransport(failed))
        )
    captured = capsys.readouterr()
    diagnostics = captured.out + captured.err + str(failure.value) + caplog.text
    assert "://" not in diagnostics
    for sensitive in (_MARKER, "private_marker", "private-body-marker", "UPSTREAM_ACCOUNT_CODE"):
        assert sensitive not in diagnostics


async def test_failure_before_daemon_adopts_runtime_releases_clients(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    clients: list[httpx.AsyncClient] = []

    def forbidden(request: httpx.Request) -> httpx.Response:
        pytest.fail("requested data before daemon startup")

    with (
        patch(
            "tests.integration._live_nimble_context_valyu.ForegroundDaemon",
            side_effect=RuntimeError(_MARKER),
        ),
        pytest.raises(pytest.fail.Exception, match="workflow"),
    ):
        await _run(
            nimble.SEARCH,
            _env("L1"),
            _paths(tmp_path),
            _client_factory(httpx.MockTransport(forbidden), clients),
        )
    captured = capsys.readouterr().out
    assert _MARKER not in captured and json.loads(captured)["cleanup"]
    assert clients and all(client.is_closed for client in clients)


@pytest.mark.parametrize("cancel", [False, True])
async def test_diagnostic_decode_error_does_not_change_adapter_response(cancel: bool) -> None:
    from tests.integration._live_nimble_context_valyu import Attempt, Evidence, Probe

    class FaultyDiagnostic(httpx.Response):
        def json(self, **kwargs: Any) -> Any:
            if cancel:
                raise asyncio.CancelledError
            raise RuntimeError(_MARKER)

    case = nimble.SEARCH
    e = Evidence(
        case.label, case.provider, case.operation, case.family, "/v2/search", attempts=[Attempt()]
    )
    probe = Probe(case, e, "https://provider.example.test", _MARKER)
    response = FaultyDiagnostic(200, content=b'{"results":[]}')
    if cancel:
        with pytest.raises(asyncio.CancelledError):
            await probe.response(response)
    else:
        await probe.response(response)
        assert e.attempts[0].outcome == "schema" and json.loads(response.content) == {"results": []}


async def test_budget_bounds_owned_client_shutdown(tmp_path: Path) -> None:
    closing, release = asyncio.Event(), asyncio.Event()

    class SlowClose(httpx.AsyncClient):
        async def aclose(self) -> None:
            closing.set()
            try:
                await release.wait()
            finally:
                await super().aclose()

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        return SlowClose(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json={"results": [_HIT]})
            ),
            **kwargs,
        )

    paths = _paths(tmp_path)
    task = asyncio.create_task(_run(nimble.SEARCH, _env("L1"), paths, factory, budget=0.25))
    try:
        await asyncio.wait_for(closing.wait(), timeout=1)
        done, _ = await asyncio.wait([task], timeout=0.6)
    finally:
        release.set()
        (outcome,) = await asyncio.gather(task, return_exceptions=True)
    assert done, "cleanup ran past the smoke budget"
    assert isinstance(outcome, pytest.fail.Exception) and "deadline" in str(outcome)
    assert not paths.socket_file.exists()


@pytest.mark.parametrize(
    "mutation",
    [
        {"id": ""},
        {"source_type": "book"},
        {"source": "web"},
        {"title": "Different paper"},
        {"url": "https://journal.test/other"},
    ],
)
def test_paper_evidence_requires_matching_upstream_paper(
    mutation: dict[str, str], tmp_path: Path
) -> None:
    paths = _paths(tmp_path)
    paths.results_dir.mkdir()
    result = paths.results_dir / "search-a1b2c3d4.jsonl"
    result.write_text(
        json.dumps(
            {
                "type": "paper",
                "sources": ["valyu"],
                "title": _PAPER_ITEM["title"],
                "url": _PAPER,
                "authors": [],
                "abstract": "",
                "published_date": "",
                "identifiers": {"doi": "", "arxiv_id": ""},
            }
        )
        + "\n"
    )
    with pytest.raises(ValueError, match="unexpected paper provenance"):
        valyu.accepted_papers(result, paths, [{**_PAPER_ITEM, **mutation}])


async def test_interrupted_response_body_keeps_executor_retry(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    class BrokenStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"{"
            raise httpx.ReadError("interrupted response")

    requests = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        if requests == 1:
            return httpx.Response(200, stream=BrokenStream())
        return httpx.Response(200, json={"results": [_HIT]})

    await _run(
        nimble.SEARCH, _env("L1"), _paths(tmp_path), _client_factory(httpx.MockTransport(respond))
    )
    e = json.loads(capsys.readouterr().out)
    assert e["commands"] == 1 and requests == e["attempt_count"] == 2
    assert e["attempts"][0]["outcome"] == "network" and e["accepted"] == 1


@pytest.mark.parametrize(
    "wrapped_url",
    [
        "https://www.google.com/goto?url=https%3A%2F%2Fexample.test%2Farticle",
        "https://www.google.com/goto?url=CAESopaque",
    ],
    ids=["direct-destination", "opaque-token"],
)
async def test_valyu_web_counts_title_on_admitted_google_goto(
    wrapped_url: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": True,
                "results": [
                    {"url": "https://www.google.com/goto?url=", "title": "Invalid redirect"},
                    {"url": wrapped_url, "title": "Article"},
                ],
            },
        )

    await _run(
        valyu.SEARCH, _env("L5"), _paths(tmp_path), _client_factory(httpx.MockTransport(respond))
    )
    report = json.loads(capsys.readouterr().out)
    assert report["category"] == "verified"
    assert report["accepted"] == report["title_url_count"] == 1


@pytest.mark.parametrize(
    "unusable_hit",
    [
        {"title": "Title on an unusable result"},
        {"url": _TARGET, "title": "Title on a rejected duplicate", "description": 42},
    ],
    ids=["missing-url", "duplicate-url-invalid-description"],
)
async def test_valyu_web_needs_title_on_an_admitted_url(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], unusable_hit: dict[str, object]
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": True,
                "results": [
                    {"url": _TARGET, "description": "A snippet with no title"},
                    unusable_hit,
                ],
            },
        )

    with pytest.raises(pytest.fail.Exception, match="missing_title"):
        await _run(
            valyu.SEARCH,
            _env("L5"),
            _paths(tmp_path),
            _client_factory(httpx.MockTransport(respond)),
        )
    report = json.loads(capsys.readouterr().out)
    assert report["commands"] == 1 and report["accepted"] == 1 and report["title_url_count"] == 0
