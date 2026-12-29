"""Offline DeepSeek workflows through the production runtime and a private daemon."""

import asyncio
import json
import tomllib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

from agent_search_gateway.contracts.requests import (
    FetchOverrides,
    SearchEntry,
    SearchRequest,
    URLFetchRequest,
)
from agent_search_gateway.contracts.results import ErrorResponse
from agent_search_gateway.daemon.protocol import send_request
from agent_search_gateway.doctor import run_doctor
from agent_search_gateway.errors import UNAVAILABLE_MESSAGE, ConfigFailure, ErrorCode
from agent_search_gateway.runtime import Runtime
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.storage.url_store import URLRecord, URLStatus
from agent_search_gateway.url_normalization import normalize_url
from tests.acceptance.test_gateway_workflows import _filtering_cli, _successful_path
from tests.acceptance.test_search_cost_arxiv_proxy_cli import (
    _CHAT,
    _chat_models,
    _completion,
    _gateway,
    web_fetch_instances,
)
from tests.doctor._support import environment_name, write_instance_config
from tests.support.live_config import TEMPLATE, provider_template

_ORIGIN = "https://ai-gateway.vercel.sh"
_ENDPOINT = "https://ai-gateway.vercel.sh/v4/ai/language-model"
_TARGET = "https://article.test/page"
_BODY = " \n# Observations\n\nFresh Markdown from the telescope log, including the final count.  "
_ABSTRACT = "An observing log."
_HTML = " \n<h1>Log</h1><p>Search returned the original notes about a planetary transit.</p>\n"
_CLEAN = "# Log\n\nThe original notes describe a planetary transit."
_OK = '{"ok":true}'
_KEY = "synthetic-vercel-key"
_ENV_NAME = "OFFLINE_VERCEL"
_CREDENTIAL: dict[str, object] = {"api_url": _ORIGIN, "api_key_env": _ENV_NAME}
_GATEWAY_KEY_ENV = "AI_GATEWAY_API_KEY"
_DEEPSEEK_KEY_ENV = "DEEPSEEK_API_KEY"


def _gateway_replacement() -> dict[str, str]:
    template = TEMPLATE.read_text(encoding="utf-8")
    _, section = template.split("[[providers.deepseek.credentials]]")
    member = section.split("\n[", 1)[0]
    lines = [line.removeprefix("# ") for line in member.splitlines() if line.startswith("# api_")]
    return tomllib.loads("\n".join(lines))


def test_template_offers_one_reversible_gateway_member() -> None:
    assert _gateway_replacement() == {
        "api_url": _ORIGIN,
        "api_key_env": _GATEWAY_KEY_ENV,
    }
    table = provider_template("deepseek")
    assert table["instances"][0]["enabled"] is table["instances"][1]["enabled"] is False
    [member] = table["credentials"]
    assert member == {
        "api_url": "https://api.deepseek.com",
        "api_key_env": _DEEPSEEK_KEY_ENV,
        "rate_limits": [{"requests": 25, "period_seconds": 1}],
    }


@pytest.fixture
def paths(tmp_path: Path) -> RuntimePaths:
    # Keep the Unix socket short even for long parametrized test IDs.
    return RuntimePaths(tmp_path / "config.toml", tmp_path / "gateway.sock", tmp_path / "results")


def _no_network(calls: list[httpx.Request]) -> httpx.MockTransport:
    def reject(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        pytest.fail("Unexpected upstream request")

    return httpx.MockTransport(reject)


def _options(
    *, web: bool, fetch: bool, credentials: list[dict[str, object]]
) -> dict[str, dict[str, object]]:
    return {
        "deepseek": {
            "instances": web_fetch_instances("search", "fetch", web=web, fetch=fetch),
            "credentials": credentials,
        }
    }


async def _startup_error(
    paths: RuntimePaths, options: dict[str, dict[str, object]], *, include_chat_web: bool = False
) -> ConfigFailure:
    calls: list[httpx.Request] = []
    with pytest.raises(ConfigFailure) as caught:
        async with _gateway(
            paths,
            _no_network(calls),
            web=("deepseek",),
            web_options=options,
            environ=_POOL_ENV,
            include_chat_web=include_chat_web,
        ):
            pytest.fail("Invalid credential reached daemon startup")

    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert _KEY not in caught.value.message
    assert not paths.socket_file.exists()
    assert calls == []
    return caught.value


@pytest.mark.parametrize(
    ("web", "fetch", "suffix", "valid"),
    [
        (True, False, "/v1", False),
        (False, True, "/private-path", False),
        (True, True, ":443/", True),
        (False, False, "/v1", False),
    ],
)
async def test_doctor_checks_each_active_deepseek_origin(
    paths: RuntimePaths,
    monkeypatch: pytest.MonkeyPatch,
    web: bool,
    fetch: bool,
    suffix: str,
    valid: bool,
) -> None:
    write_instance_config(paths.config_file)
    data = tomllib.loads(paths.config_file.read_text(encoding="utf-8"))
    member = {**_CREDENTIAL, "api_url": f"{_ORIGIN}{suffix}"}
    members = [_NATIVE_CREDENTIAL, member]
    data["providers"]["deepseek"] = {
        "instances": [
            {"name": "search", "interface": "web", "endpoint": "search", "enabled": web},
            {"name": "fetch", "interface": "fetch", "endpoint": "fetch", "enabled": fetch},
        ],
        "credentials": members,
    }
    monkeypatch.setattr("agent_search_gateway.doctor.checks.load_toml", lambda path: data)
    environ = {environment_name(): "synthetic-llm"}
    if web or fetch:
        environ.update(_POOL_ENV)
    report = await run_doctor(paths, environ=environ)
    assert report.exit_code == (0 if valid else 1)
    if not valid:
        assert "providers.deepseek.credentials[1]" in report.checks[0].message
        assert "api_url" in report.checks[0].message
        assert suffix not in repr(report)
    assert _KEY not in repr(report)
    assert not paths.socket_file.exists()


@pytest.mark.parametrize(("web", "fetch"), [(True, False), (False, True), (True, True)])
async def test_active_gateway_rejects_invalid_origin_at_startup(
    paths: RuntimePaths, web: bool, fetch: bool
) -> None:
    invalid = {**_CREDENTIAL, "api_url": f"{_ORIGIN}/private-path"}
    options = _options(web=web, fetch=fetch, credentials=[_NATIVE_CREDENTIAL, invalid])
    error = await _startup_error(paths, options)
    assert error.message == (
        "providers.deepseek.credentials[1] has incompatible settings for api_url, api_key_env"
    )
    assert error.__context__ is error.__cause__ is None


@pytest.mark.parametrize(
    ("credentials", "error"),
    [
        (
            [{**_CREDENTIAL, "api_key_env": "UNSET"}],
            "api_key_env: environment variable UNSET is required",
        ),
        (
            [{**_CREDENTIAL, "api_url": "private-invalid-url"}],
            "api_url must be a non-empty HTTP(S) URL",
        ),
        (
            [{**_CREDENTIAL, "max_concurrency": n} for n in (1, 2)],
            "disagree on max_concurrency",
        ),
    ],
)
async def test_gateway_preserves_credential_validation(
    paths: RuntimePaths, credentials: list[dict[str, object]], error: str
) -> None:
    failure = await _startup_error(paths, _options(web=True, fetch=True, credentials=credentials))
    assert failure.message.endswith(error)
    assert "private-invalid-url" not in failure.message


@pytest.mark.parametrize("suffix", ["", "/v1"])
async def test_disabled_gateway_needs_no_key_or_member(paths: RuntimePaths, suffix: str) -> None:
    member = {**_CREDENTIAL, "api_url": f"{_ORIGIN}{suffix}"}
    calls: list[httpx.Request] = []
    if suffix:
        failure = await _startup_error(
            paths, _options(web=False, fetch=False, credentials=[member]), include_chat_web=True
        )
        assert "credentials[0] has incompatible settings" in failure.message
        return
    async with _gateway(
        paths,
        _no_network(calls),
        web=("deepseek",),
        web_options=_options(web=False, fetch=False, credentials=[member]),
        include_chat_web=True,
    ) as runtime:
        assert [key.provider for key in runtime.bindings.search_view] == ["chat"]
        assert not runtime.bindings.fetch_view
        search = await send_request(paths.socket_file, SearchRequest(keywords=("example",)))
        fetch = await send_request(paths.socket_file, URLFetchRequest(_TARGET))
        assert isinstance(search, ErrorResponse)
        assert search.error is ErrorCode.NO_SEARCH_PROVIDERS
        assert isinstance(fetch, ErrorResponse)
        assert fetch.error is ErrorCode.NO_URL_FETCH_PROVIDERS

    assert calls == []


def _tool_response(tool: str, inputs: dict[str, str], result: dict[str, object]) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "content": [
                {"type": "reasoning", "text": "IGNORE_REASONING"},
                {
                    "type": "tool-call",
                    "toolName": tool,
                    "toolCallId": "c1",
                    "providerExecuted": True,
                    "input": inputs,
                },
                {
                    "type": "tool-result",
                    "toolName": tool,
                    "toolCallId": "c1",
                    "result": result,
                },
                {"type": "text", "text": "IGNORE_ANSWER"},
            ],
        },
    )


def _search_response(query: str, *rows: dict[str, object]) -> httpx.Response:
    return _tool_response("deepseek_search", {"query": query}, {"results": rows})


def _fetch_response() -> httpx.Response:
    return _tool_response(
        "deepseek_fetch", {"url": _TARGET}, {"title": "IGNORE_TITLE", "content": _BODY}
    )


async def _search_rows(
    paths: RuntimePaths, *options: str, query: str = "example"
) -> list[dict[str, str]]:
    outcome = await _filtering_cli(paths, ["search", "--keywords", query, *options])
    path = _successful_path(outcome)
    assert path.parent == paths.results_dir
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert all(set(row) == {"type", "url", "abstract"} for row in rows)
    return rows


@pytest.mark.parametrize(
    ("defaults", "selection", "expected"),
    [
        pytest.param({}, '{"deepseek":[{"instance":"web"}]}', {}, id="defaults"),
        pytest.param(
            {"count": 1, "localization": "192.0.2.1"},
            '{"deepseek":[{"instance":"web","extra_body":{"count":50}}]}',
            {"count": 50, "localization": "192.0.2.1"},
            id="cli-overrides-count",
        ),
    ],
)
async def test_selected_gateway_search_only_sends_one_web_request(
    paths: RuntimePaths, defaults: dict[str, object], selection: str, expected: dict[str, object]
) -> None:
    calls: list[httpx.Request] = []
    responses = [_search_response("example", {"url": _TARGET, "summary": "Real abstract"})]

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert (request.method, str(request.url)) == ("POST", _ENDPOINT)
        assert request.headers["Authorization"] == f"Bearer {_KEY}"
        [tool] = json.loads(request.content)["tools"]
        assert tool["name"] == "deepseek_search"
        assert tool["args"] == {"query": "example", "needContent": False, **expected}
        assert tool["args"]["needContent"] is False
        assert responses
        return responses.pop()

    options = _options(web=True, fetch=False, credentials=[_CREDENTIAL])
    if defaults:
        rows = options["deepseek"]["instances"]
        assert isinstance(rows, list)
        rows[0]["extra_body"] = defaults
    options["firecrawl"] = {"instances": web_fetch_instances("search", "scrape", fetch=False)}
    async with _gateway(
        paths,
        httpx.MockTransport(respond),
        web=("firecrawl", "deepseek"),
        web_options=options,
        environ={_ENV_NAME: _KEY},
    ) as runtime:
        assert {key.provider for key in runtime.bindings.search_view} == {"firecrawl", "deepseek"}
        assert not runtime.bindings.fetch_view
        rows = await _search_rows(paths, "--providers", selection)
        assert rows == [{"type": "web", "url": _TARGET, "abstract": "Real abstract"}]
        assert len(calls) == 1

        error = await send_request(paths.socket_file, URLFetchRequest(_TARGET))
        assert isinstance(error, ErrorResponse)
        assert error.error is ErrorCode.NO_URL_FETCH_PROVIDERS
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (1, "", f"{error.message}\n")

    assert responses == []
    assert len(calls) == 1


def _gateway_events(caplog: pytest.LogCaptureFixture) -> list[tuple[str, int | None]]:
    return [
        (event, vars(record)["gateway_fields"].get("credential_index"))
        for record in caplog.records
        if (event := vars(record).get("gateway_event"))
        in {
            "credential_selected",
            "credential_fallback",
            "rate_limit_acquired",
            "vercel_model_failed",
            "vercel_tool_failed",
        }
    ]


async def test_mixed_transports_reject_unsupported_option_before_any_permit(
    paths: RuntimePaths, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG", logger="agent_search_gateway")
    native_key = "synthetic-native-key"
    native_env = "OFFLINE_NATIVE"
    calls: list[httpx.Request] = []
    responses = [httpx.Response(200, json={"results": [{"url": _TARGET, "summary": "Native"}]})]

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert (request.method, str(request.url)) == ("POST", "https://native.test/v1/tools/search")
        assert request.headers["Authorization"] == f"Bearer {native_key}"
        assert json.loads(request.content) == {"query": "example", "custom_filter": {"limit": 3}}
        assert responses
        return responses.pop()

    native = {"api_url": "https://native.test", "api_key_env": native_env}
    options = _options(
        web=True,
        fetch=False,
        credentials=[{**member, "min_interval_seconds": 60} for member in (_CREDENTIAL, native)],
    )
    options["deepseek"]["credential_strategy"] = "fill_first"
    async with _gateway(
        paths,
        httpx.MockTransport(respond),
        web=("deepseek",),
        web_options=options,
        environ={_ENV_NAME: _KEY, native_env: native_key},
    ):
        code, out, err = await _filtering_cli(
            paths,
            [
                "search",
                "--keywords",
                "example",
                "--providers",
                '{"deepseek":[{"extra_body":{"custom_filter":{"limit":3}}}]}',
            ],
        )
        assert code == 1 and not out and "Invalid provider options" in err
        assert not calls and not _gateway_events(caplog)

    # The same option is valid when every configured member supports it.
    native_only = _options(web=True, fetch=False, credentials=[dict(native)])
    async with _gateway(
        paths,
        httpx.MockTransport(respond),
        web=("deepseek",),
        web_options=native_only,
        environ={native_env: native_key},
    ):
        rows = await _search_rows(
            paths, "--providers", '{"deepseek":[{"extra_body":{"custom_filter":{"limit":3}}}]}'
        )
        assert rows == [{"type": "web", "url": _TARGET, "abstract": "Native"}]
    assert not responses and len(calls) == 1
    assert _gateway_events(caplog) == [("credential_selected", 0), ("rate_limit_acquired", 0)]


@pytest.mark.parametrize(
    "entry",
    [
        SearchEntry(instance="unknown-instance"),
        *(
            SearchEntry(extra_body={key: "private-input"})
            for key in (
                "query",
                "queries",
                "ori_question",
                "need_content",
                "callback",
                "callback_url",
                "callbackUrl",
                "webhook",
                "webhook_url",
                "webhookUrl",
                "actions",
                "routing",
                "api_url",
            )
        ),
    ],
)
async def test_protected_search_input_rejected_before_credential_selection(
    paths: RuntimePaths, entry: SearchEntry, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG", logger="agent_search_gateway")
    calls: list[httpx.Request] = []
    async with _gateway(
        paths,
        _no_network(calls),
        web=("deepseek",),
        web_options=_options(web=True, fetch=False, credentials=[_CREDENTIAL]),
        environ={_ENV_NAME: _KEY},
    ):
        request = SearchRequest(keywords=("example",), providers={"deepseek": (entry,)})
        response = await send_request(paths.socket_file, request)
        assert isinstance(response, ErrorResponse)
        assert response.error is ErrorCode.BAD_REQUEST
        assert "private-" not in response.message

    assert calls == []
    assert _gateway_events(caplog) == []


@pytest.mark.parametrize(
    ("target", "options", "expected_error"),
    [
        (_TARGET, {"url": "https://other.test/"}, ErrorCode.BAD_REQUEST),
        (_TARGET, {"urls": ["https://other.test/"]}, ErrorCode.BAD_REQUEST),
        (_TARGET, {"count": 1}, ErrorCode.BAD_REQUEST),
        ("https://@article.test/", {}, ErrorCode.ALL_PROVIDERS_FAILED),
        pytest.param(_TARGET.ljust(8193, "x"), {}, ErrorCode.ALL_PROVIDERS_FAILED, id="too-long"),
    ],
)
async def test_gateway_fetch_input_failure_takes_no_permit(
    paths: RuntimePaths,
    caplog: pytest.LogCaptureFixture,
    target: str,
    options: dict[str, object],
    expected_error: ErrorCode,
) -> None:
    caplog.set_level("DEBUG", logger="agent_search_gateway")
    calls: list[httpx.Request] = []
    async with _gateway(
        paths,
        _no_network(calls),
        web=("deepseek",),
        web_options=_options(web=False, fetch=True, credentials=[_CREDENTIAL]),
        environ={_ENV_NAME: _KEY},
    ):
        request = URLFetchRequest(target, options={"deepseek": FetchOverrides(extra_body=options)})
        response = await send_request(paths.socket_file, request)
        assert isinstance(response, ErrorResponse)
        assert response.error is expected_error

    assert calls == []
    events = _gateway_events(caplog)
    if expected_error is ErrorCode.BAD_REQUEST:
        assert events == []
    else:
        assert events[0] == ("credential_selected", 0)
        assert all(event in {"credential_selected", "credential_fallback"} for event, _ in events)


@asynccontextmanager
async def _fetch_gateway(
    paths: RuntimePaths,
    *steps: tuple[str, httpx.Response | str],
    web: bool = True,
    fallbacks: bool = False,
) -> AsyncIterator[tuple[Runtime, list[httpx.Request]]]:
    calls: list[httpx.Request] = []
    pending = list(steps)

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.method == "POST"
        assert pending
        expected, response = pending.pop(0)
        payload = json.loads(request.content)
        if str(request.url) == _CHAT:
            assert payload["model"] == expected
            return _completion(request, response) if isinstance(response, str) else response

        assert isinstance(response, httpx.Response)
        if expected == "deepseek_search":
            _check_member_request(request, _ENDPOINT, "search")
            return response

        # A rejected candidate must never reach a subsequent provider or the store.
        before = runtime.store.get(normalize_url(_TARGET))
        assert before is not None and before.status is URLStatus.NEED_FETCH
        assert before.raw_content == before.content == ""
        if expected == "firecrawl":
            assert str(request.url) == "https://firecrawl.test/v2/scrape"
            assert payload == {"url": _TARGET}
        elif expected == "native_fetch":
            _check_member_request(request, "https://native.test/v1/tools/fetch", "fetch")
        else:
            assert expected == "deepseek_fetch"
            _check_member_request(request, _ENDPOINT, "fetch")
        return response

    options = _options(web=web, fetch=True, credentials=[_CREDENTIAL])
    if fallbacks:
        options = _pool_options(web=False)
        options["firecrawl"] = {"instances": web_fetch_instances("search", "scrape", web=False)}
    async with _gateway(
        paths,
        httpx.MockTransport(respond),
        web=tuple(options),
        web_options=options,
        fetch_order=list(options),
        environ=_POOL_ENV if fallbacks else {_ENV_NAME: _KEY},
    ) as runtime:
        yield runtime, calls

    assert pending == []
    assert len(calls) == len(steps)


async def test_gateway_fetch_only_rejects_web_and_caches_full_markdown(paths: RuntimePaths) -> None:
    async with _fetch_gateway(
        paths, ("deepseek_fetch", _fetch_response()), ("judge", _OK), ("safety", _OK), web=False
    ) as (runtime, calls):
        request = SearchRequest(
            keywords=("example",), providers={"deepseek": (SearchEntry(instance="web"),)}
        )
        error = await send_request(paths.socket_file, request)
        assert isinstance(error, ErrorResponse)
        assert error.error is ErrorCode.BAD_REQUEST
        selection = '{"deepseek":[{"instance":"web"}]}'
        assert await _filtering_cli(
            paths, ["search", "--keywords", "example", "--providers", selection]
        ) == (1, "", f"{error.message} Use 'asg status' to check instance names.\n")
        assert calls == []
        assert runtime.store.get(normalize_url(_TARGET)) is None

        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, f"{_BODY}\n", "")
        assert _chat_models(calls) == ["judge", "safety"]
        assert runtime.store.get(normalize_url(_TARGET)) == URLRecord(
            normalize_url(_TARGET), raw_content=_BODY, content=_BODY, status=URLStatus.READY
        )


def _backup_success(response: httpx.Response) -> httpx.Response:
    attempts = [
        {"canonicalSlug": "recursive/flint-v1.1", "success": False, "providerAttempts": []},
        {"canonicalSlug": "nvidia/nemotron-3.5-lightning-free", "success": True},
    ]
    metadata = {"gateway": {"routing": {"modelAttempts": attempts}}}
    return httpx.Response(200, json={**response.json(), "providerMetadata": metadata})


async def test_gateway_metadata_requires_explicit_fetch_and_focus_preserves_body(
    paths: RuntimePaths, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG", logger="agent_search_gateway")
    search = _search_response("example", {"url": _TARGET, "summary": _ABSTRACT})
    focused = "The final count was recorded."
    url = normalize_url(_TARGET)
    async with _fetch_gateway(
        paths,
        ("deepseek_search", _backup_success(search)),
        ("deepseek_fetch", _backup_success(_fetch_response())),
        ("judge", _OK),
        ("safety", _OK),
        ("focus_summary", focused),
    ) as (runtime, calls):
        assert await _search_rows(paths) == [{"type": "web", "url": _TARGET, "abstract": _ABSTRACT}]
        assert runtime.store.get(url) == URLRecord(
            url, abstract=_ABSTRACT, status=URLStatus.NEED_FETCH
        )
        assert len(calls) == 1

        full = (0, f"{_BODY}\n", "")
        assert await _filtering_cli(paths, ["fetch", " HTTPS://ARTICLE.test/page "]) == full
        ready = URLRecord(
            url, raw_content=_BODY, content=_BODY, abstract=_ABSTRACT, status=URLStatus.READY
        )
        assert runtime.store.get(url) == ready
        assert _chat_models(calls) == ["judge", "safety"]
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == full
        assert len(calls) == 4

        assert await _filtering_cli(paths, ["fetch", _TARGET, " final count "]) == (
            0,
            f"{focused}\n",
            "",
        )
        assert _chat_models(calls) == ["judge", "safety", "focus_summary"]
        assert json.loads(calls[-1].content)["messages"][-1]["content"] == (
            f"Focus: final count\n\nPage content:\n{_BODY}"
        )
        assert runtime.store.get(url) == ready
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == full
        assert len(calls) == 5

    warnings = [
        record
        for record in caplog.records
        if vars(record).get("gateway_event") == "vercel_model_failed"
    ]
    assert [vars(record)["gateway_fields"]["stage"] for record in warnings] == ["search", "fetch"]
    for record in warnings:
        assert record.levelname == "WARNING"
        fields = vars(record)["gateway_fields"]
        assert fields["provider"] == "deepseek" and fields["credential_index"] == 0
        assert fields["model"] == "recursive/flint-v1.1"
        assert fields["fallback"] == "nvidia/nemotron-3.5-lightning-free"
        assert fields["reason"] == "model_unavailable"
        assert fields["action"] == "review_model_list"
    assert not any(event == "credential_fallback" for event, _ in _gateway_events(caplog))
    _assert_no_tool_failure(caplog)


@pytest.mark.parametrize("accepted", [True, False], ids=["clean-search", "refetch"])
async def test_gateway_judges_search_body_before_fetch(paths: RuntimePaths, accepted: bool) -> None:
    search = _search_response("example", {"url": _TARGET, "summary": _ABSTRACT, "content": _HTML})
    url = normalize_url(_TARGET)
    if accepted:
        decision = _OK
        steps: list[tuple[str, httpx.Response | str]] = [("content_clean", _CLEAN)]
        raw, final = _HTML, _CLEAN
    else:
        decision = '{"ok":false,"reason":"not main content"}'
        steps = [("deepseek_fetch", _fetch_response()), ("judge", _OK)]
        raw = final = _BODY

    async with _fetch_gateway(
        paths, ("deepseek_search", search), ("judge", decision), *steps, ("safety", _OK)
    ) as (runtime, calls):
        assert await _search_rows(paths) == [{"type": "web", "url": _TARGET, "abstract": _ABSTRACT}]
        assert runtime.store.get(url) == URLRecord(
            url, raw_content=_HTML, content="", abstract=_ABSTRACT, status=URLStatus.NEED_JUDGE
        )
        assert len(calls) == 1

        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, f"{final}\n", "")
        assert _chat_models(calls) == ["judge", "content_clean" if accepted else "judge", "safety"]
        prompts = [
            json.loads(request.content)["messages"][-1]["content"]
            for request in calls
            if str(request.url) == _CHAT
        ]
        assert prompts == [
            f"Candidate content:\n{_HTML}",
            _HTML if accepted else f"Candidate content:\n{_BODY}",
            f"Final content:\n{final}",
        ]
        assert runtime.store.get(url) == URLRecord(
            url, raw_content=raw, content=final, abstract=_ABSTRACT, status=URLStatus.READY
        )


_NATIVE_KEY = "synthetic-native-key"
_NATIVE_ENV = "OFFLINE_NATIVE"
_NATIVE_CREDENTIAL: dict[str, object] = {
    "api_url": "https://native.test",
    "api_key_env": _NATIVE_ENV,
}
_POOL_ENV = {_ENV_NAME: _KEY, _NATIVE_ENV: _NATIVE_KEY}
_REJECTED = "https://article.test/rejected"


def _pool_options(*, web: bool, gateway_first: bool = True) -> dict[str, dict[str, object]]:
    members = [_CREDENTIAL, _NATIVE_CREDENTIAL]
    if not gateway_first:
        members.reverse()
    options = _options(web=web, fetch=not web, credentials=members)
    options["deepseek"]["credential_strategy"] = "fill_first"
    return options


def _check_member_request(request: httpx.Request, endpoint: str, stage: str) -> None:
    assert (request.method, str(request.url)) == ("POST", endpoint)
    payload = json.loads(request.content)
    inputs = {"query": "example"} if stage == "search" else {"url": _TARGET}
    if endpoint == _ENDPOINT:
        assert request.headers["Authorization"] == f"Bearer {_KEY}"
        [tool] = payload["tools"]
        assert tool["name"] == f"deepseek_{stage}"
        assert tool["args"] == ({**inputs, "needContent": False} if stage == "search" else inputs)
    else:
        assert not any(h.startswith(("ai-language-model-", "ai-gateway-")) for h in request.headers)
        assert request.headers["Authorization"] == f"Bearer {_NATIVE_KEY}"
        assert payload == inputs


@pytest.mark.parametrize("key_env", [_DEEPSEEK_KEY_ENV, _GATEWAY_KEY_ENV])
async def test_template_requires_only_the_enabled_member_key(
    paths: RuntimePaths, key_env: str
) -> None:
    table = provider_template("deepseek")
    if key_env == _GATEWAY_KEY_ENV:
        table["credentials"][0].update(_gateway_replacement())
    options = {"deepseek": table}
    calls: list[httpx.Request] = []
    async with _gateway(
        paths, _no_network(calls), web=("deepseek",), web_options=options, include_chat_web=True
    ) as runtime:
        assert [key.provider for key in runtime.bindings.search_view] == ["chat"]
        assert not runtime.bindings.fetch_view
    assert not calls

    table["instances"][0]["enabled"] = table["instances"][1]["enabled"] = True
    failure = await _startup_error(paths, options)
    assert failure.message.endswith(f"api_key_env: environment variable {key_env} is required")


async def _exercise_template(
    paths: RuntimePaths,
    table: dict[str, object],
    environ: dict[str, str],
    *,
    web: bool = True,
    fetch: bool = True,
    native_base: str | None = None,
) -> None:
    calls: list[httpx.Request] = []
    steps = (["search"] if web else []) + (["fetch", "judge", "safety"] if fetch else [])
    pending = steps.copy()

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert pending
        step = pending.pop(0)
        if step in ("judge", "safety"):
            assert (request.method, str(request.url)) == ("POST", _CHAT)
            assert request.headers["Authorization"] == "Bearer offline-llm"
            assert json.loads(request.content)["model"] == step
            return _completion(request, _OK)

        endpoint = _ENDPOINT if native_base is None else f"{native_base}/v1/tools/{step}"
        _check_member_request(request, endpoint, step)
        row: dict[str, object] = {"url": _TARGET, "summary": _ABSTRACT}
        if native_base is None:
            return _search_response("example", row) if step == "search" else _fetch_response()
        payload = {"results": [row]} if step == "search" else {"content": _BODY}
        return httpx.Response(200, json=payload)

    async with _gateway(
        paths,
        httpx.MockTransport(respond),
        web=("deepseek",),
        web_options={"deepseek": table},
        environ=environ,
    ) as runtime:
        assert [key.provider for key in runtime.bindings.search_view] == (
            ["deepseek"] if web else []
        )
        assert [key.provider for key in runtime.bindings.fetch_view] == (
            ["deepseek"] if fetch else []
        )
        if web:
            rows = await _search_rows(paths, "--providers", '{"deepseek":[{"instance":"search"}]}')
            assert rows == [{"type": "web", "url": _TARGET, "abstract": _ABSTRACT}]
        if fetch:
            assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, f"{_BODY}\n", "")

    assert not pending and len(calls) == len(steps)


async def test_template_enablement_alone_keeps_native_requests(paths: RuntimePaths) -> None:
    table = provider_template("deepseek")
    table["instances"][0]["enabled"] = table["instances"][1]["enabled"] = True
    await _exercise_template(
        paths, table, {_DEEPSEEK_KEY_ENV: _NATIVE_KEY}, native_base="https://api.deepseek.com"
    )


@pytest.mark.parametrize(("web", "fetch"), [(True, False), (False, True), (True, True)])
async def test_template_gateway_needs_no_native_key(
    paths: RuntimePaths, web: bool, fetch: bool
) -> None:
    table = provider_template("deepseek")
    table["credentials"][0].update(_gateway_replacement())
    table["instances"][0]["enabled"] = web
    table["instances"][1]["enabled"] = fetch
    await _exercise_template(paths, table, {_GATEWAY_KEY_ENV: _KEY}, web=web, fetch=fetch)


async def test_template_restores_native_after_custom_gateway_key(paths: RuntimePaths) -> None:
    table = provider_template("deepseek")
    table["instances"][0]["enabled"] = table["instances"][1]["enabled"] = True
    [member] = table["credentials"]
    member.update(_gateway_replacement())
    member["api_key_env"] = _ENV_NAME
    await _exercise_template(paths, table, {_ENV_NAME: _KEY})

    member.update(api_url="https://native.test/prefix/", api_key_env=_NATIVE_ENV)
    await _exercise_template(
        paths, table, {_NATIVE_ENV: _NATIVE_KEY}, native_base="https://native.test/prefix"
    )


@pytest.mark.parametrize("stage", ["search", "fetch"])
@pytest.mark.parametrize("gateway_first", [True, False], ids=["vercel-first", "native-first"])
async def test_only_successful_member_data_is_admitted(
    paths: RuntimePaths, stage: str, gateway_first: bool
) -> None:
    search = stage == "search"
    valid: dict[str, object] = (
        {"results": [{"url": _TARGET, "summary": _ABSTRACT}]} if search else {"content": _BODY}
    )
    rejected: dict[str, object] = (
        {"results": [{"url": _REJECTED, "summary": "Rejected", "content": "Bad body"}]}
        if search
        else {"content": "Bad body"}
    )
    native = f"https://native.test/v1/tools/{stage}"
    if gateway_first:
        wrong = {"query": "changed"} if search else {"url": _REJECTED}
        responses = [
            (_ENDPOINT, _tool_response(f"deepseek_{stage}", wrong, rejected)),
            (native, httpx.Response(200, json=valid)),
        ]
    else:
        inputs = {"query": "example"} if search else {"url": _TARGET}
        responses = [
            (native, httpx.Response(401, json=rejected)),
            (_ENDPOINT, _tool_response(f"deepseek_{stage}", inputs, valid)),
        ]
    calls: list[httpx.Request] = []
    chat = [] if search else ["judge", "safety"]

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if responses:
            endpoint, response = responses.pop(0)
            _check_member_request(request, endpoint, stage)
            assert runtime.store.get(normalize_url(_REJECTED)) is None
            if not search:
                before = runtime.store.get(normalize_url(_TARGET))
                assert before is not None and before.status is URLStatus.NEED_FETCH
                assert before.raw_content == before.content == ""
            return response
        assert (request.method, str(request.url)) == ("POST", _CHAT)
        assert chat and json.loads(request.content)["model"] == chat.pop(0)
        assert "Bad body" not in request.content.decode()
        return _completion(request, _OK)

    async with _gateway(
        paths,
        httpx.MockTransport(respond),
        web=("deepseek",),
        web_options=_pool_options(web=search, gateway_first=gateway_first),
        environ=_POOL_ENV,
    ) as runtime:
        url = normalize_url(_TARGET)
        if search:
            rows = await _search_rows(paths)
            assert rows == [{"type": "web", "url": _TARGET, "abstract": _ABSTRACT}]
            assert runtime.store.get(url) == URLRecord(url, abstract=_ABSTRACT)
        else:
            assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, f"{_BODY}\n", "")
            assert runtime.store.get(url) == URLRecord(
                url, raw_content=_BODY, content=_BODY, status=URLStatus.READY
            )
        assert runtime.store.get(normalize_url(_REJECTED)) is None

    assert not responses and not chat
    assert len(calls) == (2 if search else 4)


async def test_verified_empty_search_stops_member_rotation(paths: RuntimePaths) -> None:
    calls: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert not calls
        calls.append(request)
        _check_member_request(request, _ENDPOINT, "search")
        return _search_response("example")

    async with _gateway(
        paths,
        httpx.MockTransport(respond),
        web=("deepseek",),
        web_options=_pool_options(web=True),
        environ=_POOL_ENV,
    ) as runtime:
        assert await _search_rows(paths) == []
        assert runtime.store.get(normalize_url(_TARGET)) is None
    assert len(calls) == 1


@pytest.mark.parametrize("outcome", ["both", "peer-only", "none"])
async def test_search_reduces_successful_batches_in_plan_order(
    paths: RuntimePaths, outcome: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG", logger="agent_search_gateway")
    peer = "https://firecrawl.test/v2/search"
    peer_url = "https://article.test/peer"
    native = "https://native.test/v1/tools/search"
    answers = {
        peer: httpx.Response(
            200, json={"success": True, "data": {"web": [{"url": peer_url, "description": "Peer"}]}}
        ),
        _ENDPOINT: _search_response("example", {"url": _TARGET, "summary": _ABSTRACT}),
    }
    if outcome != "both":
        answers[_ENDPOINT] = _search_response("changed", {"url": _REJECTED, "summary": "Rejected"})
        answers[native] = httpx.Response(401)
    if outcome == "none":
        answers[peer] = httpx.Response(401)
    pending = dict(answers)
    calls: list[str] = []
    peer_responded = asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        endpoint = str(request.url)
        calls.append(endpoint)
        assert endpoint in pending
        response = pending.pop(endpoint)
        if endpoint == peer:
            assert request.method == "POST"
            assert request.headers["Authorization"] == "Bearer x"
            assert json.loads(request.content) == {"query": "example", "sources": ["web"]}
            peer_responded.set()
        else:
            _check_member_request(request, endpoint, "search")
            await asyncio.wait_for(peer_responded.wait(), timeout=5)
        return response

    options = _pool_options(web=True)
    options["firecrawl"] = {"instances": web_fetch_instances("search", "scrape", fetch=False)}
    async with _gateway(
        paths,
        httpx.MockTransport(respond),
        web=("deepseek", "firecrawl"),
        web_options=options,
        environ=_POOL_ENV,
    ) as runtime:
        if outcome == "none":
            error = await send_request(paths.socket_file, SearchRequest(keywords=("example",)))
            assert isinstance(error, ErrorResponse)
            assert error.error is ErrorCode.ALL_PROVIDERS_FAILED
            assert not list(paths.results_dir.glob("*.jsonl"))
        else:
            expected = [{"type": "web", "url": peer_url, "abstract": "Peer"}]
            if outcome == "both":
                expected.insert(0, {"type": "web", "url": _TARGET, "abstract": _ABSTRACT})
            assert await _search_rows(paths) == expected
            for row in expected:
                url = normalize_url(row["url"])
                assert runtime.store.get(url) == URLRecord(url, abstract=row["abstract"])
        assert runtime.store.get(normalize_url(_REJECTED)) is None
        if outcome != "both":
            assert runtime.store.get(normalize_url(_TARGET)) is None
        if outcome == "none":
            assert runtime.store.get(normalize_url(peer_url)) is None

    assert not pending and sorted(calls) == sorted(answers)
    if outcome == "both":
        completed = [
            vars(record)["gateway_fields"]["provider"]
            for record in caplog.records
            if vars(record).get("gateway_event") == "provider_completed"
        ]
        assert completed == ["firecrawl", "deepseek"]
    else:
        assert calls.index(_ENDPOINT) < calls.index(native)


def _peer_result(body: str) -> httpx.Response:
    return httpx.Response(200, json={"success": True, "data": {"markdown": body}})


def _assert_no_tool_failure(caplog: pytest.LogCaptureFixture) -> None:
    assert all(event != "vercel_tool_failed" for event, _ in _gateway_events(caplog))


@pytest.mark.parametrize("peer_succeeds", [True, False], ids=["fallback", "retry"])
async def test_mismatched_fetch_allows_peer_or_later_retry(
    paths: RuntimePaths, caplog: pytest.LogCaptureFixture, peer_succeeds: bool
) -> None:
    wrong = _tool_response("deepseek_fetch", {"url": _REJECTED}, {"content": "PRIVATE_REJECTED"})
    denied = httpx.Response(403, json={"content": "PRIVATE_NATIVE"})
    peer_body = "The backup provider returned a complete article."
    peer = _peer_result(peer_body) if peer_succeeds else httpx.Response(401)
    retry = [] if peer_succeeds else [("deepseek_fetch", _fetch_response())]
    url = normalize_url(_TARGET)
    async with _fetch_gateway(
        paths,
        ("deepseek_fetch", wrong),
        ("native_fetch", denied),
        ("firecrawl", peer),
        *retry,
        ("judge", _OK),
        ("safety", _OK),
        fallbacks=True,
    ) as (runtime, calls):
        if not peer_succeeds:
            assert await send_request(paths.socket_file, URLFetchRequest(_TARGET)) == ErrorResponse(
                ErrorCode.ALL_PROVIDERS_FAILED, "All URL fetch provider pipelines failed"
            )
            assert len(calls) == 3
            assert runtime.store.get(url) == URLRecord(url)

        body = peer_body if peer_succeeds else _BODY
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, f"{body}\n", "")
        assert runtime.store.get(url) == URLRecord(
            url, raw_content=body, content=body, status=URLStatus.READY
        )
        assert runtime.store.get(normalize_url(_REJECTED)) is None
        assert _chat_models(calls) == ["judge", "safety"]
        assert json.loads(calls[-2].content)["messages"][-1]["content"] == (
            f"Candidate content:\n{body}"
        )
    assert sum(str(call.url) == _ENDPOINT for call in calls) == (1 if peer_succeeds else 2)
    [warning] = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if vars(record).get("gateway_event") == "vercel_tool_failed"
    ]
    assert warning["stage"] == "fetch" and warning["reason"] == "target_mismatch"
    assert "PRIVATE_REJECTED" not in caplog.text
    assert all("PRIVATE_REJECTED" not in str(vars(record)) for record in caplog.records)


@pytest.mark.parametrize("peer_rejected", [True, False], ids=["semantic", "mixed"])
async def test_fetch_judgment_rejection_caches_unavailable_after_peer_failure(
    paths: RuntimePaths, caplog: pytest.LogCaptureFixture, peer_rejected: bool
) -> None:
    peer = _peer_result("Rejected peer article body") if peer_rejected else httpx.Response(401)
    reject = ("judge", '{"ok":false}')
    async with _fetch_gateway(
        paths,
        ("deepseek_fetch", _fetch_response()),
        reject,
        ("firecrawl", peer),
        *([reject] if peer_rejected else []),
        fallbacks=True,
    ) as (runtime, calls):
        url = normalize_url(_TARGET)
        for options in ([], ["focus"]):
            assert await _filtering_cli(paths, ["fetch", _TARGET, *options]) == (
                0,
                f"{UNAVAILABLE_MESSAGE}\n",
                "",
            )
            assert runtime.store.get(url) == URLRecord(url, status=URLStatus.UNAVAILABLE)
            assert _chat_models(calls) == ["judge"] * (2 if peer_rejected else 1)
    _assert_no_tool_failure(caplog)


async def test_direct_fetch_judge_failure_stops_member_and_peer_fallback(
    paths: RuntimePaths, caplog: pytest.LogCaptureFixture
) -> None:
    url = normalize_url(_TARGET)
    async with _fetch_gateway(
        paths,
        ("deepseek_fetch", _fetch_response()),
        ("judge", httpx.Response(503)),
        fallbacks=True,
    ) as (runtime, calls):
        assert await send_request(paths.socket_file, URLFetchRequest(_TARGET)) == ErrorResponse(
            ErrorCode.ALL_PROVIDERS_FAILED, "chat/llm: HTTP status 503"
        )
        assert runtime.store.get(url) == URLRecord(url)
        assert _chat_models(calls) == ["judge"]
    _assert_no_tool_failure(caplog)


async def test_clean_failure_resumes_from_cached_search_body(
    paths: RuntimePaths, caplog: pytest.LogCaptureFixture
) -> None:
    search = _search_response("example", {"url": _TARGET, "summary": _ABSTRACT, "content": _HTML})
    url = normalize_url(_TARGET)
    async with _fetch_gateway(
        paths,
        ("deepseek_search", search),
        ("judge", _OK),
        ("content_clean", httpx.Response(503)),
        ("content_clean", _CLEAN),
        ("safety", _OK),
    ) as (runtime, calls):
        assert await _search_rows(paths) == [{"type": "web", "url": _TARGET, "abstract": _ABSTRACT}]
        assert await send_request(paths.socket_file, URLFetchRequest(_TARGET)) == ErrorResponse(
            ErrorCode.LLM_STAGE_FAILED, "Content-clean LLM stage failed"
        )
        assert runtime.store.get(url) == URLRecord(
            url, raw_content=_HTML, abstract=_ABSTRACT, status=URLStatus.NEED_CLEAN
        )
        assert _chat_models(calls) == ["judge", "content_clean"]
        assert await _filtering_cli(paths, ["fetch", _TARGET]) == (0, f"{_CLEAN}\n", "")
        assert runtime.store.get(url) == URLRecord(
            url, raw_content=_HTML, content=_CLEAN, abstract=_ABSTRACT, status=URLStatus.READY
        )
        assert _chat_models(calls) == ["judge", "content_clean", "content_clean", "safety"]
    _assert_no_tool_failure(caplog)


@pytest.mark.parametrize("stage", ["safety", "focus_summary"])
async def test_postprocessing_resumes_without_fetch_replay(
    paths: RuntimePaths, caplog: pytest.LogCaptureFixture, stage: str
) -> None:
    url = normalize_url(_TARGET)
    focus = stage == "focus_summary"
    status = URLStatus.READY if focus else URLStatus.NEED_SAFETY
    message = "Focus-summary LLM stage failed" if focus else "Safety LLM stage failed"
    result = "The requested detail." if focus else _BODY
    async with _fetch_gateway(
        paths,
        ("deepseek_fetch", _fetch_response()),
        ("judge", _OK),
        *([("safety", _OK)] if focus else []),
        (stage, httpx.Response(503)),
        (stage, result if focus else _OK),
        web=False,
    ) as (runtime, calls):
        request = URLFetchRequest(_TARGET, focus="detail" if focus else None)
        assert await send_request(paths.socket_file, request) == ErrorResponse(
            ErrorCode.LLM_STAGE_FAILED, message
        )
        assert runtime.store.get(url) == URLRecord(
            url, raw_content=_BODY, content=_BODY, status=status
        )
        before = ["judge", "safety", stage] if focus else ["judge", stage]
        assert _chat_models(calls) == before
        args = ["fetch", _TARGET, "detail"] if focus else ["fetch", _TARGET]
        assert await _filtering_cli(paths, args) == (0, f"{result}\n", "")
        assert _chat_models(calls) == [*before, stage]
        assert runtime.store.get(url) == URLRecord(
            url, raw_content=_BODY, content=_BODY, status=URLStatus.READY
        )
    _assert_no_tool_failure(caplog)


async def test_safety_rejection_caches_unavailable_without_tool_warning(
    paths: RuntimePaths, caplog: pytest.LogCaptureFixture
) -> None:
    url = normalize_url(_TARGET)
    async with _fetch_gateway(
        paths,
        ("deepseek_fetch", _fetch_response()),
        ("judge", _OK),
        ("safety", '{"ok":false}'),
        web=False,
    ) as (runtime, calls):
        for options in ([], ["focus"]):
            assert await _filtering_cli(paths, ["fetch", _TARGET, *options]) == (
                0,
                f"{UNAVAILABLE_MESSAGE}\n",
                "",
            )
            assert runtime.store.get(url) == URLRecord(
                url, raw_content=_BODY, content=_BODY, status=URLStatus.UNAVAILABLE
            )
            assert _chat_models(calls) == ["judge", "safety"]
    _assert_no_tool_failure(caplog)


async def test_cancelled_gateway_fetch_releases_the_member_and_url(
    paths: RuntimePaths, caplog: pytest.LogCaptureFixture
) -> None:
    entered = asyncio.Event()
    cancelled = asyncio.Event()
    calls: list[httpx.Request] = []
    pending = ["interrupted", "retry", "judge", "safety"]

    async def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        step = pending.pop(0)
        if step in ("judge", "safety"):
            assert (request.method, str(request.url)) == ("POST", _CHAT)
            assert json.loads(request.content)["model"] == step
            return _completion(request, _OK)

        _check_member_request(request, _ENDPOINT, "fetch")
        if step == "interrupted":
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise
        return _fetch_response()

    options = _options(web=False, fetch=True, credentials=[{**_CREDENTIAL, "max_concurrency": 1}])
    url = normalize_url(_TARGET)
    async with _gateway(
        paths,
        httpx.MockTransport(respond),
        web=("deepseek",),
        web_options=options,
        fetch_order=["deepseek"],
        environ={_ENV_NAME: _KEY},
    ) as runtime:
        fetch = runtime.fetch_orchestrator.url_fetch
        async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
            interrupted = tasks.create_task(fetch(URLFetchRequest(_TARGET)))
            await entered.wait()
            interrupted.cancel()
            with pytest.raises(asyncio.CancelledError):
                await interrupted
            assert cancelled.is_set()
            assert len(calls) == 1
            assert runtime.store.get(url) == URLRecord(url, status=URLStatus.NEED_FETCH)
            assert await fetch(URLFetchRequest(_TARGET)) == _BODY

        assert runtime.store.get(url) == URLRecord(
            url, raw_content=_BODY, content=_BODY, status=URLStatus.READY
        )
        assert _chat_models(calls) == ["judge", "safety"]
    assert not pending and len(calls) == 4
    _assert_no_tool_failure(caplog)
    assert all(
        vars(record).get("gateway_event") != "vercel_model_failed" for record in caplog.records
    )
