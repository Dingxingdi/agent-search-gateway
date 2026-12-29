import asyncio
import json
import logging
import xml.etree.ElementTree as ET
from contextlib import aclosing
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest

from agent_search_gateway.concurrency import CapacityGate
from agent_search_gateway.contracts import options as provider_options
from agent_search_gateway.contracts.execution import (
    AcademicSearchProvider,
    KeywordSearchProvider,
    NativeAdapters,
    URLFetchProvider,
)
from agent_search_gateway.contracts.inputs import SearchInputs
from agent_search_gateway.contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    InstanceKey,
    NativeInterface,
    ProviderDefinition,
)
from agent_search_gateway.contracts.requests import parse_search_request
from agent_search_gateway.contracts.results import KeywordSearchHit, URLFetchCandidate
from agent_search_gateway.credentials.pool import CredentialMember, CredentialPool
from agent_search_gateway.credentials.rate_limit import RateGate, ResolvedRatePolicy
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import (
    ConfigFailure,
    ExecutionFailure,
    InputFailure,
    ProtocolFailure,
)
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.providers.http import HttpExecutor, ProviderResponseFailure
from agent_search_gateway.providers.native.pooled import PooledAcademicProvider, PooledWebProvider
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.providers.native.tavily.search import TavilySearch
from agent_search_gateway.providers.native.youcom import common as youcom
from agent_search_gateway.runtime.assembly import Runtime
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.url_normalization import normalize_url
from tests.support.academic_diagnostics import event_fields
from tests.support.alphaxiv import AlphaXivRecorder
from tests.support.controlled import ManualClock
from tests.support.endpoint_cases import CaseKey
from tests.support.http import (
    RecordingJsonExecutor,
    provider_response,
    recording_response_transport,
)
from tests.support.instance_config import connect
from tests.support.logging import structured_test_logger
from tests.support.native_config import resolve_with_postprocessor
from tests.support.provider_option_cases import CASES, OperationCase, operation_keys
from tests.support.response_decoding import wire_decode_counts
from tests.support.search_input_cases import FIXTURES as _FIXTURES
from tests.support.search_input_cases import REFLECTION as _REFLECTION
from tests.support.search_input_cases import YOU_FREE as _YOU_FREE
from tests.support.search_input_cases import YOU_HITS as _YOU_HITS
from tests.support.search_input_cases import assert_request as _assert_request
from tests.support.search_input_cases import assert_youcom_rpc as _assert_youcom_rpc
from tests.support.search_input_cases import native_adapter
from tests.support.search_input_cases import unique_fields as _unique_fields
from tests.support.search_input_cases import youcom_reply as _youcom_reply


def _binding(key: CaseKey) -> EndpointBinding:
    name, endpoint, interface = key
    return builtin_definitions()[name].endpoints[endpoint].bindings[interface]


def _policy(key: CaseKey) -> provider_options.OperationPolicy:
    policy = _binding(key).policy
    assert policy is not None
    return policy


def _case_key(name: str, interface: str) -> CaseKey:
    [key] = operation_keys(name, interface)
    return key


def _web_key(name: str, operation: str) -> CaseKey:
    return _case_key(name, "web" if operation == "search" else operation)


def _interfaces(name: str) -> set[NativeInterface]:
    return {
        interface
        for endpoint in builtin_definitions()[name].endpoints.values()
        for interface in endpoint.bindings
    }


@pytest.mark.parametrize(
    "body", [{"numResults": 7}, {"numResults": None, "limit": 2}, {"limit": 0}]
)
def test_context_search_checks_each_layer_before_merging(body: dict[str, object]) -> None:
    policy = _policy(("context_dev", "search", "web"))
    valid = {"limit": 10}
    for configured, override in ((body, valid), (valid, body)):
        with pytest.raises(provider_options.OptionError):
            provider_options.prepare_options(policy, configured, override)


@pytest.mark.parametrize("operation", ["search", "fetch"])
def test_youcom_validate_declared_options_and_free_transport_controls(operation: str) -> None:
    case_key = _web_key("youcom", operation)
    endpoint = case_key[1]
    policy = _policy(case_key)
    marker = {"future": {"name": "ordinary sibling", "id": 2}}
    row: dict[str, object] = {
        "name": endpoint,
        "endpoint": endpoint,
        "interface": case_key[2],
        "enabled": False,
        "extra_body": marker,
    }
    table: dict[str, object] = {"instances": [row]}
    raw = {"providers": {"youcom": table}}
    (disabled,) = connect(raw, {})
    assert disabled.credentials == ()
    assert disabled.transport_kinds == ()
    assert not disabled.active and not disabled.instances[0].enabled
    for key in (
        "jsonrpc",
        "method",
        "id",
        "tool",
        "name",
        "toolName",
        "tool_name",
        "params",
        "arguments",
        "_meta",
        "metadata",
        "headers",
        "X-API-Key",
    ):
        fields = {key: _REFLECTION}
        row["extra_body"] = fields
        with pytest.raises(ConfigFailure, match=r"youcom\.instances\[0\]\.extra_body") as config:
            connect(raw, {})
        with pytest.raises(provider_options.OptionError) as request:
            provider_options.prepare_options(policy, {}, fields)
        assert _REFLECTION not in str(config.value) + str(request.value)

    table.update(
        instances=[
            row,
            {
                "name": "other",
                "endpoint": "contents" if operation == "search" else "search",
                "interface": "fetch" if operation == "search" else "web",
            },
        ],
        credentials=[{"api_key_env": "PAID"}, {"api_url": _YOU_FREE}],
    )
    row.update(enabled=True, extra_body=marker)
    env = {"PAID": "PRIVATE_AUTH"}
    with patch.object(youcom, "_use_free_mcp", wraps=youcom._use_free_mcp) as classify:
        [mixed, _] = resolve_with_postprocessor(raw, env).providers
    assert classify.call_count == 2
    [selected] = [item for item in mixed.instances if item.endpoint == endpoint]
    assert selected.defaults == marker
    assert mixed.transport_kinds == ("rest", "free_mcp")
    for key in (
        "Accept",
        "Content-Type",
        "Payment-Signature",
        "MCP-Protocol-Version",
        "mcp_session_id",
        "Mcp-Name",
        "mcpMethod",
        "io.modelcontextprotocol/clientCapabilities",
        "io.modelcontextprotocol/clientInfo",
        "io.modelcontextprotocol/protocolVersion",
    ):
        row["extra_body"] = {key: _REFLECTION}
        with pytest.raises(ConfigFailure, match=r"youcom\.instances\[0\]\.extra_body") as config:
            resolve_with_postprocessor(raw, env)
        assert _REFLECTION not in str(config.value)


@pytest.mark.parametrize("free_first", [False, True], ids=["rest-first", "free-first"])
@pytest.mark.parametrize(
    ("operation", "configured", "override", "fields"),
    [
        ("search", {}, {}, {}),
        ("search", {}, {"future": False}, {"future": False}),
        ("search", {"count": 10}, {}, {"count": 10}),
        ("search", {}, {"count": 10}, {"count": 10}),
        (
            "search",
            {"count": 4, "marker": _REFLECTION},
            {"count": 7},
            {"count": 7, "marker": _REFLECTION},
        ),
        (
            "fetch",
            {"trim": True, "marker": _REFLECTION},
            {"trim": False},
            {"trim": False, "marker": _REFLECTION},
        ),
    ],
    ids=["plain", "synthetic", "pinned", "request", "override", "fetch"],
)
@pytest.mark.parametrize("wire", ["json", "sse"])
async def test_youcom_member_fallback_preserves_arguments_and_rpc_metadata(
    operation: str,
    configured: dict[str, object],
    override: dict[str, object],
    fields: dict[str, object],
    free_first: bool,
    wire: str,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    case_key = _web_key("youcom", operation)
    assert _binding(case_key).policy is not None
    credentials = [{"api_key_env": "PAID"}, {"api_url": _YOU_FREE}]
    if free_first:
        credentials.reverse()
    raw = {
        "providers": {
            "youcom": {
                "instances": [
                    {
                        "name": "search",
                        "interface": "web",
                        "endpoint": "search",
                        "enabled": True,
                        "extra_body": configured if operation == "search" else {},
                    },
                    {
                        "name": "contents",
                        "interface": "fetch",
                        "endpoint": "contents",
                        "enabled": True,
                        "extra_body": configured if operation == "fetch" else {},
                    },
                ],
                "credential_strategy": "fill_first",
                "credentials": credentials,
            },
        },
        "retry": {"max_attempts": 2},
    }
    resolved = resolve_with_postprocessor(raw, {"PAID": "PRIVATE_AUTH"})
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if str(request.url) == _YOU_FREE:
            return _youcom_reply(request, operation, wire, error=free_first)
        if not free_first:
            return httpx.Response(200, json={"error": {"message": _REFLECTION}})
        if operation == "search":
            case = CASES[case_key]
            return httpx.Response(200, content=case.response_bytes(_FIXTURES / "youcom"))
        return httpx.Response(200, json=[{"url": "https://example.test/page", "markdown": "ok"}])

    runtime = await Runtime.build(
        resolved,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    try:
        web = runtime.bindings.directory[InstanceKey("youcom", "search")].target
        reader = runtime.bindings.directory[InstanceKey("youcom", "contents")].target
        assert isinstance(web, PooledWebProvider) and isinstance(reader, PooledWebProvider)
        assert web is not reader and web._pool is reader._pool
        provider = runtime.bindings.directory[InstanceKey("youcom", case_key[1])].target
        assert isinstance(provider, PooledWebProvider)
        with pytest.raises(provider_options.OptionError):
            provider.prepare_options(operation, {"Mcp-Name": "other"})
        assert not event_fields(caplog.records, "credential_selected")
        assert not requests
        prepared = provider.prepare_options(operation, override)
        target = normalize_url("https://example.test/page")
        if operation == "search":
            hits = await provider.search("graph", effective_options=prepared)
            assert hits == (CASES[case_key].result if free_first else _YOU_HITS)
            tool = "you-search"
            arguments = {"query": "graph", **fields}
            expected = arguments
            path = "/v1/search"
        else:
            result = await provider.fetch(target, effective_options=prepared)
            markdown = "ok" if free_first else "  # Synthetic page\n\nSynthetic full page body.\n "
            assert result == URLFetchCandidate(markdown, markdown)
            tool = "you-extract"
            arguments = {"url": str(target), **fields}
            expected = {"urls": [str(target)], "formats": ["markdown"], **fields}
            path = "/v1/contents"
        rest, mcp = reversed(requests) if free_first else requests
        _assert_youcom_rpc(mcp, tool, arguments)
        assert rest.method == "POST" and str(rest.url) == "https://ydc-index.io" + path
        assert rest.headers.get_list("x-api-key") == ["PRIVATE_AUTH"]
        assert "mcp-method" not in rest.headers
        assert json.loads(rest.content, object_pairs_hook=_unique_fields) == expected
        assert len(event_fields(caplog.records, "credential_fallback")) == 1
        if fields:
            previews = event_fields(caplog.records, "upstream_body_preview")
            assert len(previews) == 2
            for preview in previews:
                assert preview["request_body_preview"] is preview["response_body_preview"] is None
        assert _REFLECTION not in repr([vars(record) for record in caplog.records])
    finally:
        await runtime.aclose()


@pytest.mark.parametrize("operation", ["search", "fetch"])
@pytest.mark.parametrize("wire", ["json", "sse"])
async def test_youcom_private_tool_arguments_and_plain_followup(
    operation: str, wire: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return _youcom_reply(request, operation, wire, error=len(requests) == 4)

    case_key = _web_key("youcom", operation)
    registration = _binding(case_key)
    policy = _policy(case_key)
    case = CASES[case_key]
    expected: list[KeywordSearchHit] | URLFetchCandidate
    baseline: dict[str, object]
    if operation == "search":
        tool = "you-search"
        target = "graph"
        baseline = {"query": "graph"}
        expected = _YOU_HITS
    else:
        tool = "you-extract"
        target = normalize_url("https://example.test/page")
        baseline = {"url": str(target)}
        markdown = "  # Synthetic page\n\nSynthetic full page body.\n "
        expected = URLFetchCandidate(markdown, markdown)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), headers={"X-API-Key": "must-not-leak"}
    ) as client:
        adapter = registration.factory(
            name="youcom",
            api_url=_YOU_FREE,
            http_executor=HttpExecutor(client, RetryPolicy(2, 0, 0, 5), provider_name="youcom"),
        )
        invoke = getattr(adapter, operation)
        with pytest.raises(provider_options.OptionError):
            provider_options.prepare_options(policy, {}, case.protected)
        assert not requests
        ids = set()
        for probe in ("configured", "override", "synthetic"):
            options, fields = _prepare_probe(case, policy, probe)
            assert await invoke(target, effective_options=options) == expected
            fields = {k: v for k, v in fields.items() if k not in ("urls", "formats")}
            ids.add(_assert_youcom_rpc(requests[-1], tool, {**baseline, **fields}))
        private = provider_options.prepare_options(policy, {}, {"marker": _REFLECTION})
        with pytest.raises(ProviderResponseFailure) as caught:
            await invoke(target, effective_options=private)
        assert not caught.value.retryable
        assert caught.value.safe_reason == "provider_response"
        ids.add(_assert_youcom_rpc(requests[-1], tool, {**baseline, "marker": _REFLECTION}))
        assert _REFLECTION not in repr(vars(caught.value))
        assert await invoke(target) == expected
        ids.add(_assert_youcom_rpc(requests[-1], tool, baseline))
    assert len(requests) == len(ids) == 5
    attempts = event_fields(caplog.records, "http_attempt_completed")
    assert [bool(event.get("endpoint")) for event in attempts] == [False] * 4 + [True]
    previews = event_fields(caplog.records, "upstream_body_preview")
    assert len(previews) == 5
    for preview in previews:
        assert preview["request_body_preview"] is preview["response_body_preview"] is None
    assert _REFLECTION not in repr([vars(record) for record in caplog.records])


async def test_brightdata_options_cannot_enter_embedded_google_url(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    case_key: CaseKey = ("brightdata", "request", "web")
    registration = _binding(case_key)
    assert registration.policy is not None
    requests: list[httpx.Request] = []
    clock = ManualClock()
    times: list[float] = []
    marker = "private-zone-option"

    async def advance(delay: float) -> None:
        await clock.advance_to(clock.now + delay)

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        times.append(clock.now)
        if len(requests) <= 2:
            return httpx.Response(
                200,
                headers={"x-brd-error-code": "captcha", "x-brd-error": marker},
                json={"error": marker},
            )
        return httpx.Response(200, json={"organic": [{"link": "https://example.com/a"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        members: list[CredentialMember[NativeAdapters]] = []
        for name in ("first", "second"):
            rate = RateGate(
                ResolvedRatePolicy(min_interval_seconds=1), monotonic=clock.monotonic, sleep=advance
            )
            executor = HttpExecutor(
                client, RetryPolicy(2, 0, 0, 5), provider_name="brightdata", rate_gate=rate
            )
            adapter = registration.factory(
                name="brightdata",
                api_url=f"https://{name}.test/custom/",
                search_zone=f"search-{name}",
                fetch_zone=f"fetch-{name}",
                secret=SecretValue(f"member-{name}"),
                http_executor=executor,
            )
            assert isinstance(adapter, KeywordSearchProvider)
            members.append(
                CredentialMember(NativeAdapters({case_key[1:]: adapter}), CapacityGate(1), rate)
            )
        gateway = PooledWebProvider(
            CredentialPool("web", "brightdata", members),
            key=InstanceKey(case_key[0], case_key[1]),
            adapter_key=case_key[1:],
            policies={"search": _policy(case_key)},
            extra_body={"search": {"country": "us"}},
        )
        for key in ("zone", "search_zone", "searchZone", "url", "format", "brd_json", "q"):
            with pytest.raises(provider_options.OptionError):
                gateway.prepare_options("search", {key: "other"})
        assert not requests
        options = gateway.prepare_options("search", {"future": {"value": marker}})
        assert await gateway.search("雪 +%&", effective_options=options) == [
            KeywordSearchHit("https://example.com/a")
        ]
    assert times == [0, 1, 1]
    for request, name in zip(requests, ("first", "first", "second"), strict=True):
        assert request.method == "POST"
        assert request.url == f"https://{name}.test/custom/request"
        assert request.headers.get_list("authorization") == [f"Bearer member-{name}"]
        outer = json.loads(request.content, object_pairs_hook=_unique_fields)
        target = urlsplit(outer.pop("url"))
        assert target._replace(query="").geturl() == "https://www.google.com/search"
        assert parse_qsl(target.query, keep_blank_values=True) == [
            ("q", "雪 +%&"),
            ("brd_json", "1"),
        ]
        assert outer == {
            "zone": f"search-{name}",
            "format": "raw",
            "country": "us",
            "future": {"value": marker},
        }
    assert all(member.capacity and member.capacity.in_use == 0 for member in members)
    assert marker not in repr([vars(record) for record in caplog.records])


async def test_brave_query_values_survive_one_encoding() -> None:
    assert _interfaces("brave") == {"web"}
    case_key = _web_key("brave", "search")
    registration = _binding(case_key)
    policy = _policy(case_key)
    transport, requests = recording_response_transport(200, b'{"web":{"results":[]}}')
    async with httpx.AsyncClient(transport=transport) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="brave")
        adapter = registration.factory(
            name="brave",
            api_url="https://api.example.test",
            secret=SecretValue("PRIVATE_AUTH"),
            http_executor=executor,
        )
        assert isinstance(adapter, KeywordSearchProvider)
        options = provider_options.prepare_options(
            policy, {"count": 3}, {"count": 4, "futureFilter": "雪 +%&", "blank": ""}
        )
        assert await adapter.search("雪 +%&", effective_options=options) == []
    [request] = requests
    assert request.headers.get_list("X-Subscription-Token") == ["PRIVATE_AUTH"]
    assert request.url.query == (
        b"q=%E9%9B%AA+%2B%25%26&count=4&futureFilter=%E9%9B%AA+%2B%25%26&blank="
    )
    assert request.url.params.multi_items() == [
        ("q", "雪 +%&"),
        ("count", "4"),
        ("futureFilter", "雪 +%&"),
        ("blank", ""),
    ]


async def test_semantic_scholar_limit_is_encoded_once() -> None:
    assert _interfaces("semantic_scholar") == {"academic"}
    case_key = _case_key("semantic_scholar", "academic")
    registration = _binding(case_key)
    policy = _policy(case_key)
    configured = {"limit": 20}
    override = {"limit": 5, "year": "2020-2024"}
    transport, requests = recording_response_transport(200, b'{"data":[]}')
    async with httpx.AsyncClient(transport=transport) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="semantic_scholar")
        adapter = registration.factory(executor=executor)
        assert isinstance(adapter, AcademicSearchProvider)
        for fields in (override, {}):
            options = provider_options.prepare_options(policy, configured, fields)
            assert await adapter.search("retrieval", effective_options=options) == []
        assert await adapter.search("retrieval") == []

    projection = (
        "title,abstract,citationCount,authors,url,publicationDate,"
        "externalIds,fieldsOfStudy,openAccessPdf"
    )
    fixed = [("query", "retrieval"), ("fields", projection)]
    assert [request.url.params.multi_items() for request in requests] == [
        [*fixed, ("limit", "5"), ("year", "2020-2024")],
        [*fixed, ("limit", "20")],
        fixed,
    ]
    assert all("x-api-key" not in request.headers for request in requests)


_PROXY_QUERY_OPERATIONS = (
    ("scrape_do", "search"),
    ("scrape_do", "fetch"),
    ("zenrows", "search"),
    ("zenrows", "fetch"),
    ("scrapingdog", "search"),
    ("scrapingdog", "fetch"),
    ("scraperapi", "search"),
    ("scraperapi", "fetch"),
    ("scrapingant", "fetch"),
)
_PROXY_OPERATIONS = (
    *_PROXY_QUERY_OPERATIONS,
    ("brightdata", "search"),
    ("brightdata", "fetch"),
    ("decodo", "search"),
    ("decodo", "fetch"),
)


_ACADEMIC_QUERY_PROVIDERS = ("semantic_scholar", "crossref", "openalex", "core", "dblp")
_ACADEMIC_PROVIDERS = (*_ACADEMIC_QUERY_PROVIDERS, "valyu")


@pytest.mark.parametrize(
    ("provider", "operation"),
    [
        *((name, "search") for name in _ACADEMIC_QUERY_PROVIDERS),
        ("brave", "search"),
        ("serpapi", "search"),
        ("tinyfish", "search"),
        ("keenable", "fetch"),
        *_PROXY_QUERY_OPERATIONS,
    ],
)
@pytest.mark.parametrize("value", [None, [], ["one"], {"filter": 1}])
def test_query_requires_one_scalar(provider: str, operation: str, value: object) -> None:
    case_key = (
        _case_key(provider, "academic")
        if provider in _ACADEMIC_QUERY_PROVIDERS
        else _web_key(provider, operation)
    )
    policy = _policy(case_key)
    fields = {"future": value}
    with pytest.raises(provider_options.OptionError, match="scalar"):
        provider_options.prepare_options(policy, fields, {"future": "repair"})
    with pytest.raises(provider_options.OptionError, match="scalar"):
        provider_options.prepare_options(policy, {}, fields)


@pytest.mark.parametrize(
    ("provider", "reserved"),
    [
        ("semantic_scholar", ("query", "fields", "x-api-key")),
        ("crossref", ("query", "select", "mailto")),
        ("openalex", ("search", "select", "group_by", "group-by", "mailto", "api_key")),
        ("core", ("q", "fields", "authorization")),
        ("dblp", ("q", "format", "jsonp")),
        ("valyu", ("query", "queries", "search_type", "included_sources", "sources")),
    ],
)
def test_academic_reserved_parameters(provider: str, reserved: tuple[str, ...]) -> None:
    policy = _policy(_case_key(provider, "academic"))
    controls = (
        "format",
        "output",
        "output_format",
        "response_mode",
        "response_format",
        "callback",
        "callback_url",
        "callbackUrl",
        "webhook",
        "webhook_url",
        "webhookUrl",
        "actions",
    )
    for key in (*reserved, *controls):
        fields = {key: "private-marker"}
        for configured, override in [(fields, {}), ({}, fields)]:
            with pytest.raises(provider_options.OptionError, match="Protected|Restricted"):
                provider_options.prepare_options(policy, configured, override)


@pytest.mark.parametrize("provider", _ACADEMIC_PROVIDERS)
@pytest.mark.parametrize("pooled", [False, True])
async def test_private_academic_parser_failure(provider: str, pooled: bool) -> None:
    marker = "private-reflected-filter"
    fields: dict[str, object] = {"futureFilter": marker}
    executor = RecordingJsonExecutor(
        [ET.ParseError(marker) if provider == "dblp" else {"error": marker}]
    )
    case_key = _case_key(provider, "academic")
    adapter = native_adapter(case_key, _binding(case_key), executor, CASES[case_key])
    assert isinstance(adapter, AcademicSearchProvider)
    with pytest.raises(ProtocolFailure) as caught:
        if pooled:
            source = PooledAcademicProvider(
                CredentialPool(
                    "academic",
                    provider,
                    [CredentialMember(NativeAdapters({case_key[1:]: adapter}), CapacityGate(1))],
                ),
                key=InstanceKey(case_key[0], case_key[1]),
                adapter_key=case_key[1:],
                policies={"search": _policy(case_key)},
                extra_body={"search": fields},
            )
            await source.search("query")
        else:
            policy = _policy(case_key)
            options = provider_options.prepare_options(policy, {}, fields)
            await adapter.search("query", effective_options=options)
    [request] = executor.requests
    assert request.private_options
    error = caught.value
    assert marker not in repr((error.args, vars(error), error.__cause__, error.__context__))
    if provider == "semantic_scholar":
        assert error.reason == "missing_data_envelope"
        assert error.diagnostics["category"] == "provider_response"
        assert "upstream_message" not in error.diagnostics
    elif provider == "dblp":
        assert error.diagnostics["category"] == "decode"


@pytest.mark.parametrize("provider", _ACADEMIC_PROVIDERS)
async def test_academic_options_share_one_decode(
    provider: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    case_key = _case_key(provider, "academic")
    case = CASES[case_key]
    directory = _FIXTURES if provider == "valyu" else _FIXTURES / "academic"
    response = httpx.Response(200, content=case.response_bytes(directory / provider))
    options, _ = _prepare_probe(case, _policy(case_key), "override")
    async with provider_response(provider, response) as executor:
        adapter = native_adapter(case_key, _binding(case_key), executor, case)
        assert isinstance(adapter, AcademicSearchProvider)
        with wire_decode_counts(response) as counts:
            assert await adapter.search(case.target, effective_options=options) == case.result
    assert counts == [1]
    [diagnostic] = event_fields(caplog.records, "provider_response_diagnostic")
    assert diagnostic["semantic_result"] == "success"
    assert diagnostic["response_kind"] == ("xml" if provider == "dblp" else "object")


@pytest.mark.parametrize(
    "case_key",
    [
        ("serpapi", "search", "web"),
        ("brave", "web_search", "web"),
        ("tinyfish", "search", "web"),
        ("zhihu", "zhihu_search", "web"),
        ("zhihu", "global_search", "web"),
        ("keenable", "fetch", "fetch"),
        *(_web_key(name, operation) for name, operation in _PROXY_QUERY_OPERATIONS),
        *(_case_key(name, "academic") for name in _ACADEMIC_QUERY_PROVIDERS),
    ],
    ids=lambda key: "-".join(key),
)
def test_private_query_size_includes_encoded_target(case_key: CaseKey) -> None:
    http = RecordingJsonExecutor([])
    provider, _, interface = case_key
    operation = "fetch" if interface == "fetch" else "search"
    gateway: PooledWebProvider | PooledAcademicProvider
    adapter = native_adapter(case_key, _binding(case_key), http, CASES[case_key])
    pool = CredentialPool(
        "web" if case_key[2] != "academic" else "academic",
        provider,
        [CredentialMember(NativeAdapters({case_key[1:]: adapter}))],
    )
    factory = PooledAcademicProvider if case_key[2] == "academic" else PooledWebProvider
    gateway = factory(
        pool,
        key=InstanceKey(provider, case_key[1]),
        adapter_key=case_key[1:],
        policies={operation: _policy(case_key)},
    )
    fields: dict[str, object] = {"foo": "x" * 65_400}
    target = ("https://example.test/" if operation == "fetch" else "") + "é" * 40
    assert gateway.prepare_options(operation, fields).private
    assert not gateway.prepare_options(operation, {}, target=target).private
    with pytest.raises(provider_options.OptionError, match="too large"):
        gateway.prepare_options(operation, {}, target="x" * 65_537)
    with pytest.raises(provider_options.OptionError, match="too large"):
        gateway.prepare_options(operation, fields, target=target)
    assert not http.requests


@pytest.mark.parametrize("operation", ["search", "fetch"])
async def test_deepseek_native_fields_preserve_metadata_and_private_previews(
    operation: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    case_key = _web_key("deepseek", operation)
    assert _binding(case_key).policy is not None
    marker = f"private-{operation}-value"
    case = CASES[case_key]
    options, expected = _prepare_probe(case, _policy(case_key), "synthetic")
    response = httpx.Response(200, content=case.response_bytes(_FIXTURES / "deepseek"))
    async with provider_response("deepseek", response) as executor:
        adapter = native_adapter(case_key, _binding(case_key), executor, case)
        target = case.target if operation == "search" else normalize_url(case.target)
        with wire_decode_counts(response) as counts:
            invoke = getattr(adapter, operation)
            assert await invoke(target, effective_options=options) == case.result
    assert counts == [1]
    _assert_request(response.request, case, expected)
    assert marker in response.request.content.decode()
    [preview] = event_fields(caplog.records, "upstream_body_preview")
    assert preview["request_body_preview"] is preview["response_body_preview"] is None
    assert marker not in repr([vars(record) for record in caplog.records])


@pytest.mark.parametrize(
    ("provider", "operation"),
    [
        ("brave", "search"),
        ("serpapi", "search"),
        ("youcom", "search"),
        ("youcom", "fetch"),
        *((name, op) for name, op in _PROXY_OPERATIONS if op == "search" or name == "scrapingant"),
        *(
            (provider, operation)
            for provider in ("deepseek", "apify", "scrapegraphai", "tinyfish", "keenable")
            for operation in ("search", "fetch")
        ),
    ],
)
@pytest.mark.parametrize("malformed", [True, False], ids=["malformed", "partial"])
async def test_private_json_payload_decodes_once(
    provider: str, operation: str, malformed: bool, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    case_key = _web_key(provider, operation)
    assert _binding(case_key).policy is not None
    case = CASES[case_key]
    options, _ = _prepare_probe(case, _policy(case_key), "override")
    if malformed:
        response = httpx.Response(200, content=b'{"results":')
    elif operation == "search":
        payload = json.loads(case.response_bytes(_FIXTURES / provider))
        container = payload
        if provider == "brave":
            container = payload["web"]
        elif provider == "zenrows":
            container = payload["parsed"]
        elif provider == "youcom":
            container = payload["results"]
        key = {
            "serpapi": "organic_results",
            "scrape_do": "organic_results",
            "zenrows": "organic_results",
            "scraperapi": "organic_results",
            "scrapingdog": "organic_results",
            "brightdata": "organic",
            "decodo": "search_results",
            "youcom": "web",
        }.get(provider, "results")
        container[key].insert(0, {"title": "Missing URL"})
        response = httpx.Response(200, json=payload)
    else:
        response = httpx.Response(200, json={"url": case.target})
    async with provider_response(provider, response) as executor:
        adapter = native_adapter(case_key, _binding(case_key), executor, case)
        invoke = getattr(adapter, operation)
        target = case.target if operation == "search" else normalize_url(case.target)
        with wire_decode_counts(response) as counts:
            if malformed:
                with pytest.raises(ProtocolFailure):
                    await invoke(target, effective_options=options)
            elif operation == "search":
                assert await invoke(target, effective_options=options) == case.result
            else:
                with pytest.raises(ExecutionFailure):
                    await invoke(target, effective_options=options)
    assert counts == [1]
    [diagnostic] = event_fields(caplog.records, "provider_response_diagnostic")
    if malformed:
        assert diagnostic["category"] == "decode"
    elif operation == "search":
        assert diagnostic["semantic_result"] == "success"
    else:
        assert diagnostic["category"] == "invalid_envelope"


@pytest.mark.parametrize("pooled", [False, True])
async def test_decodo_private_native_fetch_error_retains_classification(
    pooled: bool, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    case_key: CaseKey = ("decodo", "scrape", "fetch")
    case = CASES["decodo", "scrape", "fetch"]
    target = normalize_url(case.target)
    fields: dict[str, object] = {"future": _REFLECTION}
    response = httpx.Response(
        200,
        json={"results": [{"task_id": _REFLECTION, "status_code": 403, "content": _REFLECTION}]},
    )
    async with provider_response("decodo", response) as executor:
        adapter = native_adapter(case_key, _binding(case_key), executor, case)
        assert isinstance(adapter, URLFetchProvider)
        with wire_decode_counts(response) as counts, pytest.raises(ExecutionFailure) as caught:
            if pooled:
                gateway = PooledWebProvider(
                    CredentialPool(
                        "web",
                        "decodo",
                        [
                            CredentialMember(
                                NativeAdapters({case_key[1:]: adapter}), CapacityGate(1)
                            )
                        ],
                    ),
                    key=InstanceKey(case_key[0], case_key[1]),
                    adapter_key=case_key[1:],
                    policies={"fetch": _policy(case_key)},
                    extra_body={"fetch": fields},
                )
                await gateway.fetch(target)
            else:
                policy = _policy(case_key)
                options = provider_options.prepare_options(policy, {}, fields)
                await adapter.fetch(target, effective_options=options)
    assert counts == [0]
    error = caught.value
    assert error.diagnostics["category"] == "provider_response"
    assert "upstream_status" not in error.diagnostics
    assert _REFLECTION not in repr((error.args, vars(error), error.__cause__, error.__context__))
    assert _REFLECTION not in repr([vars(record) for record in caplog.records])


@pytest.mark.parametrize("pooled", [False, True])
async def test_private_jina_fetch_retains_json_looking_text(
    pooled: bool, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    case_key: CaseKey = ("jina", "reader", "fetch")
    assert _interfaces("jina") == {"fetch"}
    case = CASES["jina", "reader", "fetch"]
    response = httpx.Response(
        200,
        content=case.response_bytes(_FIXTURES / "jina"),
        headers={"content-type": "application/json"},
    )
    target = normalize_url(case.target)
    async with provider_response("jina", response) as executor:
        adapter = native_adapter(case_key, _binding(case_key), executor, case)
        assert isinstance(adapter, URLFetchProvider)
        with wire_decode_counts(response) as counts:
            if pooled:
                gateway = PooledWebProvider(
                    CredentialPool(
                        "web",
                        "jina",
                        [
                            CredentialMember(
                                NativeAdapters({case_key[1:]: adapter}), CapacityGate(1)
                            )
                        ],
                    ),
                    key=InstanceKey(case_key[0], case_key[1]),
                    adapter_key=case_key[1:],
                    policies={"fetch": _policy(case_key)},
                    extra_body={"fetch": case.configured.fields},
                )
                result = await gateway.fetch(target)
            else:
                options, _ = _prepare_probe(case, _policy(case_key), "configured")
                result = await adapter.fetch(target, effective_options=options)
    assert result == case.result
    assert counts == [0]
    _assert_request(response.request, case, case.configured.expected)
    [preview] = event_fields(caplog.records, "upstream_body_preview")
    assert preview["request_body_preview"] is preview["response_body_preview"] is None


_OUT_OF_BAND_FIELDS = (
    "webhook",
    "webhook_url",
    "webhookUrl",
    "callback",
    "callback_url",
    "callbackUrl",
    "actions",
)
_WEB_PARSER_ERRORS: dict[tuple[str, str], object] = {
    ("brightdata", "search"): {"error": {"message": _REFLECTION, "code": _REFLECTION}},
    ("scrape_do", "search"): {"error": _REFLECTION},
    ("zenrows", "search"): {"code": _REFLECTION, "status": 403},
    ("decodo", "search"): {"status": "failed", "message": _REFLECTION},
    ("scrapingdog", "search"): {"error": _REFLECTION},
    ("scraperapi", "search"): {"error": _REFLECTION},
    ("scrapingant", "fetch"): {"error": {"message": _REFLECTION, "code": _REFLECTION}},
    ("keenable", "search"): {"error": _REFLECTION, "code": "query_rejected"},
    ("keenable", "fetch"): {"error": _REFLECTION, "code": "target_timeout"},
    ("tinyfish", "search"): {"results": _REFLECTION},
    ("tinyfish", "fetch"): {
        "results": [],
        "errors": [{"url": "https://example.com/tiny", "error": {"message": _REFLECTION}}],
    },
    ("brave", "search"): {"web": _REFLECTION},
    ("serpapi", "search"): {"error": {"message": _REFLECTION, "code": _REFLECTION}},
    ("deepseek", "search"): {"error": {"code": _REFLECTION, "type": _REFLECTION}},
    ("deepseek", "fetch"): {"error": {"code": _REFLECTION, "type": _REFLECTION}},
    ("apify", "search"): {"error": _REFLECTION, "code": _REFLECTION},
    ("apify", "fetch"): {"error": _REFLECTION, "code": _REFLECTION},
    ("scrapegraphai", "search"): {"detail": _REFLECTION},
    ("scrapegraphai", "fetch"): {"error": _REFLECTION},
    ("exa", "search"): {"error": _REFLECTION},
    ("exa", "fetch"): {
        "statuses": [{"id": "https://example.com/exa", "status": _REFLECTION, "error": _REFLECTION}]
    },
    ("linkup", "search"): {"error": _REFLECTION},
    ("linkup", "fetch"): {"error": _REFLECTION},
    ("anysearch", "search"): {"code": 1, "message": _REFLECTION},
    ("yuanbao", "search"): {"Response": {"Error": {"Code": _REFLECTION, "Message": _REFLECTION}}},
    ("doubao", "search"): {
        "ResponseMetadata": {"Error": {"Code": "700429", "Message": _REFLECTION}}
    },
    ("doubao", "fetch"): {"ResponseMetadata": {"Error": {"Code": "10502", "Message": _REFLECTION}}},
    ("langsearch", "search"): {"code": _REFLECTION, "msg": _REFLECTION},
    ("nimble", "search"): {"error": _REFLECTION},
    ("nimble", "fetch"): {"status": _REFLECTION, "status_code": 400, "message": _REFLECTION},
    ("context_dev", "search"): {"error_code": _REFLECTION, "message": _REFLECTION},
    ("context_dev", "fetch"): {
        "url": "https://example.test/guide",
        "markdown": {"success": False, "error_code": _REFLECTION, "message": _REFLECTION},
    },
    ("youcom", "search"): {"error": {"code": "unauthorized", "message": _REFLECTION}},
    ("youcom", "fetch"): {"error": {"code": "unauthorized", "message": _REFLECTION}},
    ("valyu", "search"): {"success": False, "error": _REFLECTION},
    ("valyu", "fetch"): {"success": False, "error": _REFLECTION},
}


@pytest.mark.parametrize(("provider", "operation"), _WEB_PARSER_ERRORS)
@pytest.mark.parametrize("pooled", [False, True])
async def test_private_web_parser_failure(provider: str, operation: str, pooled: bool) -> None:
    case_key = _web_key(provider, operation)
    assert _binding(case_key).policy is not None
    http = RecordingJsonExecutor([_WEB_PARSER_ERRORS[provider, operation]])
    case = CASES[case_key]
    adapter = native_adapter(case_key, _binding(case_key), http, case)
    assert isinstance(adapter, KeywordSearchProvider | URLFetchProvider)
    target = normalize_url(case.target) if operation == "fetch" else case.target
    fields: dict[str, object] = {"future": _REFLECTION}
    with pytest.raises(ExecutionFailure) as caught:
        if pooled:
            gateway = PooledWebProvider(
                CredentialPool(
                    "web",
                    provider,
                    [CredentialMember(NativeAdapters({case_key[1:]: adapter}), CapacityGate(1))],
                ),
                key=InstanceKey(case_key[0], case_key[1]),
                adapter_key=case_key[1:],
                policies={operation: _policy(case_key)},
                extra_body={operation: {**case.required_defaults, **fields}},
            )
            await getattr(gateway, operation)(target)
        else:
            policy = _policy(case_key)
            options = provider_options.prepare_options(policy, case.required_defaults, fields)
            await getattr(adapter, operation)(target, effective_options=options)
    [request] = http.requests
    assert request.private_options
    error = caught.value
    assert _REFLECTION not in repr((error.args, vars(error), error.__cause__, error.__context__))
    assert not {"upstream_message", "upstream_code", "upstream_status"} & error.diagnostics.keys()


@pytest.mark.parametrize(
    ("provider", "operation", "keys"),
    [
        ("youcom", "search", ("query", "queries", "q")),
        ("youcom", "fetch", ("url", "urls", "formats")),
        ("tinyfish", "fetch", ("url", "urls", "format", "links", "image_links")),
        ("keenable", "fetch", ("url", "urls", "format")),
        ("keenable", "search", ("q", "query", "queries", "format")),
        ("tinyfish", "search", ("q", "query", "queries", "format")),
        ("brave", "search", ("q", "query", "queries", "result_filter")),
        (
            "serpapi",
            "search",
            ("engine", "q", "query", "queries", "output", "async", "json_restrictor"),
        ),
        ("deepseek", "search", ("query", "queries", "need_content", "ori_question")),
        ("deepseek", "fetch", ("url", "urls")),
        ("apify", "search", ("query", "queries", "actorId", "actor_id", "unwrap")),
        ("apify", "fetch", ("url", "urls", "formats", "actorId", "actor_id", "unwrap")),
        ("scrapegraphai", "search", ("query", "queries")),
        ("scrapegraphai", "fetch", ("url", "urls", "formats")),
        ("jina", "fetch", ("url", "urls", "html", "pdf", "respondWith")),
        ("exa", "search", ("query", "queries", "additionalQueries", "contents")),
        ("exa", "fetch", ("url", "urls", "ids", "text")),
        ("linkup", "search", ("q", "query", "queries", "outputType")),
        ("linkup", "fetch", ("url", "urls", "includeRawContent")),
        ("anysearch", "search", ("query", "queries", "format")),
        ("yuanbao", "search", ("Query", "Queries", "query")),
        ("doubao", "search", ("Query", "Queries", "query", "SearchType")),
        ("doubao", "fetch", ("Url", "Urls", "url", "urls")),
        ("langsearch", "search", ("query", "queries")),
        ("nimble", "search", ("query", "queries", "full_content", "include_answer")),
        ("nimble", "fetch", ("url", "urls", "formats", "browser_actions")),
        ("context_dev", "search", ("query", "queries")),
        ("context_dev", "fetch", ("url", "urls", "formats")),
        (
            "valyu",
            "search",
            ("query", "queries", "search_type", "sources", "included_sources", "excluded_sources"),
        ),
        ("valyu", "fetch", ("url", "urls", "async", "summary", "screenshot")),
    ],
)
def test_web_protected_inputs(provider: str, operation: str, keys: tuple[str, ...]) -> None:
    if provider in {"anysearch", "yuanbao", "langsearch", "brave", "serpapi"}:
        assert _interfaces(provider) == {"web"}
    if provider == "jina":
        assert _interfaces(provider) == {"fetch"}
    policy = _policy(_web_key(provider, operation))
    if provider in {"apify", "tinyfish"}:
        for endpoint in ("search_api_url", "fetch_api_url", "searchApiUrl", "fetchApiUrl"):
            with pytest.raises(provider_options.OptionError):
                provider_options.prepare_options(policy, {}, {endpoint: "https://other.test/"})
    for key in (*keys, *_OUT_OF_BAND_FIELDS):
        fields = {key: "private-marker"}
        for configured, override in [(fields, {}), ({}, fields)]:
            with pytest.raises(provider_options.OptionError, match="Protected"):
                provider_options.prepare_options(policy, configured, override)


def test_scrapingant_options_cannot_enable_search() -> None:
    assert _interfaces("scrapingant") == {"fetch"}
    data = {
        "providers": {
            "scrapingant": {
                "instances": [
                    {
                        "name": "markdown",
                        "endpoint": "markdown",
                        "enabled": False,
                        "interface": "web",
                        "extra_body": {"country": "us"},
                    }
                ]
            }
        }
    }
    with pytest.raises(ConfigFailure, match=r"scrapingant\.instances\[0\]\.interface"):
        resolve_with_postprocessor(data, {})


@pytest.mark.parametrize("operation", ["search", "fetch"])
@pytest.mark.parametrize("mode", [None, "", "manual", "AUTO", "auto ", {}, [], True, False, 1])
def test_zenrows_mode_requires_exact_auto(operation: str, mode: object) -> None:
    policy = _policy(_web_key("zenrows", operation))
    invalid = {"mode": mode}
    for config, request in ((invalid, {}), ({}, invalid), (invalid, {"mode": "auto"})):
        with pytest.raises(provider_options.OptionError):
            provider_options.prepare_options(policy, config, request)


@pytest.mark.parametrize("operation", ["search", "fetch"])
@pytest.mark.parametrize("flag", ["js_render", "premium_proxy"])
@pytest.mark.parametrize("value", [True, False])
def test_zenrows_manual_controls_conflict_by_presence(
    operation: str, flag: str, value: bool
) -> None:
    policy = _policy(_web_key("zenrows", operation))
    auto: provider_options.NativeOptions = {"mode": "auto"}
    manual: provider_options.NativeOptions = {flag: value}
    both = {**auto, **manual}
    for config, request in ((both, {}), ({}, both), (auto, manual), (manual, auto)):
        with pytest.raises(provider_options.OptionError):
            provider_options.prepare_options(policy, config, request)

    interface = "web" if operation == "search" else "fetch"
    rows: list[dict[str, object]] = [
        {
            "endpoint": "fetch",
            "name": "web",
            "interface": "web",
            "enabled": True,
            "extra_body": auto if interface == "web" else manual,
        },
        {
            "endpoint": "fetch",
            "name": "fetch",
            "interface": "fetch",
            "enabled": True,
            "extra_body": auto if interface == "fetch" else manual,
        },
    ]
    table = {
        "instances": rows,
        "credentials": [{"api_key_env": "ZEN", "api_url": "https://zen.test"}],
    }
    raw = {"providers": {"zenrows": table}}
    provider, _ = resolve_with_postprocessor(raw, {"ZEN": "test"}).providers
    assert [item.defaults for item in provider.instances] == [row["extra_body"] for row in rows]
    index = 0 if interface == "web" else 1
    rows[index]["extra_body"] = both
    with pytest.raises(ConfigFailure, match=rf"zenrows\.instances\[{index}\]\.extra_body"):
        resolve_with_postprocessor(raw, {"ZEN": "test"})


@pytest.mark.parametrize(("provider", "operation"), _PROXY_OPERATIONS)
def test_proxy_options_bind_target_and_parser(provider: str, operation: str) -> None:
    policy = _policy(_web_key(provider, operation))
    reserved = {
        "brightdata": (
            "zone",
            "search_zone",
            "searchZone",
            "fetch_zone",
            "fetchZone",
            "brd_json",
            "data_format",
            "dataFormat",
        ),
        "scrape_do": ("token", "playWithBrowser", "returnJSON", "setCookies"),
        "zenrows": (
            "apikey",
            "extract",
            "css_extractor",
            "json_response",
            "js_instructions",
        ),
        "decodo": ("markdown", "parse", "target", "browser_actions"),
        "scrapingdog": ("api_key", "extract_rules", "screenshot"),
        "scraperapi": ("api_key", "autoparse", "js_scenario"),
        "scrapingant": ("x-api-key", "js_snippet", "return_page_source"),
    }
    for key in (
        *reserved[provider],
        "q",
        "query",
        "queries",
        "url",
        "urls",
        "targetUrl",
        "target_url",
        "format",
        "output",
        "output_format",
        "response_type",
        "responseType",
        "response_format",
        "api_url",
        "headers",
        "method",
        "body",
        "async",
        *_OUT_OF_BAND_FIELDS,
    ):
        fields = {key: _REFLECTION}
        for configured, override in [(fields, {}), ({}, fields)]:
            with pytest.raises(provider_options.OptionError, match="Protected|Restricted"):
                provider_options.prepare_options(policy, configured, override)


@pytest.mark.parametrize(("provider", "operation"), _PROXY_OPERATIONS)
@pytest.mark.parametrize("level", [logging.INFO, logging.DEBUG])
async def test_private_proxy_failure_hides_echoes(
    provider: str,
    operation: str,
    level: int,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case_key = _web_key(provider, operation)
    case = CASES[case_key]
    options = provider_options.prepare_options(_policy(case_key), {}, {"future": _REFLECTION})
    logger, stream = structured_test_logger("tests.private.proxy")
    monkeypatch.setattr(logger, "propagate", True)
    logger.setLevel(level)
    response = httpx.Response(400, json={"error": {"message": _REFLECTION, "code": _REFLECTION}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
        executor = HttpExecutor(
            client, RetryPolicy(1, 0, 0, 5), provider_name=provider, logger=logger
        )
        adapter = native_adapter(case_key, _binding(case_key), executor, case)
        target = normalize_url(case.target) if operation == "fetch" else case.target
        with pytest.raises(ExecutionFailure) as caught:
            await getattr(adapter, operation)(target, effective_options=options)
    if provider == "zenrows" and operation == "search":
        embedded = urlsplit(response.request.url.params["url"])
        assert embedded._replace(query="").geturl() == "https://www.google.com/search"
        assert parse_qsl(embedded.query, keep_blank_values=True) == [("q", "雪 +%&")]
    error = caught.value
    records = [vars(record) for record in caplog.records if record.name == logger.name]
    if level == logging.DEBUG:
        assert records
    exposed = repr((error.args, vars(error), error.__cause__, error.__context__, records))
    for marker in (_REFLECTION, "PRIVATE_AUTH", "雪 +%&", "%E9%9B%AA", "%25E9%259B%25AA"):
        assert marker not in exposed
        assert marker not in stream.getvalue()


_REFLECTED_URL = f"https://example.com:{_REFLECTION}/"


@pytest.mark.parametrize(
    ("provider", "payload"),
    [
        ("exa", {"statuses": [{"id": _REFLECTED_URL}]}),
        ("parallel", {"results": [{"url": _REFLECTED_URL}], "errors": []}),
        ("parallel", {"results": [], "errors": [{"url": _REFLECTED_URL}]}),
    ],
)
@pytest.mark.parametrize("pooled", [False, True])
async def test_private_fetch_has_no_reflected_url_cause(
    provider: str, payload: object, pooled: bool
) -> None:
    case_key = _web_key(provider, "fetch")
    options = provider_options.prepare_options(_policy(case_key), {}, {"future": _REFLECTION})
    http = RecordingJsonExecutor([payload])
    adapter = native_adapter(case_key, _binding(case_key), http, CASES[case_key])
    assert isinstance(adapter, URLFetchProvider)
    if pooled:
        adapter = PooledWebProvider(
            CredentialPool(
                "web",
                provider,
                [CredentialMember(NativeAdapters({case_key[1:]: adapter}), CapacityGate(1))],
            ),
            key=InstanceKey(case_key[0], case_key[1]),
            adapter_key=case_key[1:],
            policies={"fetch": _policy(case_key)},
        )
    with pytest.raises(ExecutionFailure, match="result URL is invalid") as caught:
        await adapter.fetch(normalize_url("https://example.com/"), effective_options=options)
    [request] = http.requests
    assert request.private_options
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


@pytest.mark.parametrize(
    "configured",
    [
        pytest.param({"sharedParams": {"mainContentOnly": False, "language": "en"}}, id="pinned"),
        pytest.param({"sharedParams": {"language": "en"}}, id="language-only"),
        pytest.param({}, id="absent"),
    ],
)
async def test_concurrent_web_fetch_preserves_nested_options(configured: dict[str, object]) -> None:
    case = CASES["context_dev", "web_scrape", "fetch"]
    case_key: CaseKey = ("context_dev", "web_scrape", "fetch")
    registration = _binding(case_key)
    original = deepcopy(configured)
    siblings = original.get("sharedParams", {})
    assert isinstance(siblings, dict)
    fixture = case.response_bytes(_FIXTURES / "context_dev")
    arrived = [asyncio.Event(), asyncio.Event()]
    release = [asyncio.Event(), asyncio.Event()]
    requests: list[httpx.Request] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        index = len(requests)
        requests.append(request)
        if index < 2:
            arrived[index].set()
            await release[index].wait()
        return httpx.Response(200, content=fixture)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="context_dev")
        adapter = registration.factory(
            name="context_dev",
            api_url=case.api_url,
            secret=SecretValue("PRIVATE_AUTH"),
            http_executor=executor,
        )
        assert isinstance(adapter, URLFetchProvider)
        gateway = PooledWebProvider(
            CredentialPool(
                "web",
                "context_dev",
                [CredentialMember(NativeAdapters({case_key[1:]: adapter}), CapacityGate(2))],
            ),
            key=InstanceKey(case_key[0], case_key[1]),
            adapter_key=case_key[1:],
            policies={"fetch": _policy(case_key)},
            extra_body={"fetch": configured},
        )
        url = normalize_url(case.target)
        with pytest.raises(provider_options.OptionError, match="Protected"):
            gateway.prepare_options("fetch", {"sharedParams": False})
        first = gateway.prepare_options("fetch", case.override.fields)
        second = gateway.prepare_options("fetch", {"sharedParams": {"language": "de"}})
        snapshots = deepcopy((first, second))
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            one = group.create_task(gateway.fetch(url, effective_options=first))
            await arrived[0].wait()
            two = group.create_task(gateway.fetch(url, effective_options=second))
            await arrived[1].wait()
            release[1].set()
            assert await two == case.result
            release[0].set()
            assert await one == case.result
        assert await gateway.fetch(url) == case.result
        empty = gateway.prepare_options("fetch", {"sharedParams": {}})
        assert await gateway.fetch(url, effective_options=empty) == case.result
    assert (first, second) == snapshots
    assert configured == original
    assert len(requests) == 4
    for request, language in zip(requests[:2], ("fr", "de"), strict=True):
        expected = {**case.baseline, "sharedParams": {**siblings, "language": language}}
        _assert_request(request, case, expected)
    _assert_request(requests[2], case, {**case.baseline, **original})
    _assert_request(requests[3], case, {**case.baseline, "sharedParams": siblings})


async def test_web_and_academic_valyu_keep_separate_options() -> None:
    assert _interfaces("valyu") == {"web", "academic", "fetch"}
    search = CASES["valyu", "search", "web"]
    paper = CASES["valyu", "search", "academic"]
    fetch = CASES["valyu", "contents", "fetch"]
    responses = [
        json.loads(case.response_bytes(_FIXTURES / "valyu")) for case in (search, paper, fetch)
    ]
    http = RecordingJsonExecutor(responses * 2)
    web_key: CaseKey = ("valyu", "search", "web")
    paper_key: CaseKey = ("valyu", "search", "academic")
    fetch_key: CaseKey = ("valyu", "contents", "fetch")
    endpoints = NativeAdapters(
        {
            key[1:]: native_adapter(key, _binding(key), http, CASES[key])
            for key in (web_key, paper_key, fetch_key)
        }
    )
    pool = CredentialPool("web", "valyu", [CredentialMember(endpoints, CapacityGate(1))])
    gateway = PooledWebProvider(
        pool,
        key=InstanceKey("valyu", "general"),
        adapter_key=web_key[1:],
        policies={"search": _policy(web_key)},
        extra_body={"search": search.configured.fields},
    )
    papers = PooledAcademicProvider(
        pool,
        key=InstanceKey("valyu", "papers"),
        adapter_key=paper_key[1:],
        policies={"search": _policy(paper_key)},
        extra_body={"search": paper.configured.fields},
    )
    reader = PooledWebProvider(
        pool,
        key=InstanceKey("valyu", "contents"),
        adapter_key=fetch_key[1:],
        policies={"fetch": _policy(fetch_key)},
        extra_body={"fetch": fetch.configured.fields},
    )
    url = normalize_url(fetch.target)
    await gateway.search(
        search.target, effective_options=gateway.prepare_options("search", search.override.fields)
    )
    await papers.search(
        paper.target, effective_options=papers.prepare_options("search", paper.override.fields)
    )
    await reader.fetch(
        url, effective_options=reader.prepare_options("fetch", fetch.override.fields)
    )
    await gateway.search(search.target)
    await papers.search(paper.target)
    await reader.fetch(url)
    assert [request.json_body for request in http.requests] == [
        search.override.expected,
        paper.override.expected,
        fetch.override.expected,
        search.configured.expected,
        paper.configured.expected,
        fetch.configured.expected,
    ]


async def test_baidu_branches_receive_only_their_own_fields() -> None:
    payloads: list[object] = [{"references": []}, {"web_page_result": {"web_pages": []}}]
    http = RecordingJsonExecutor(payloads * 5)
    for web_fields, agentic in (
        ({"marker": "web"}, {"marker": "agentic"}),
        ({"marker": "web"}, None),
        (None, {"marker": "agentic"}),
        ({}, {}),
        (None, None),
    ):
        for endpoint, options in zip(
            _DUAL_SEARCH["baiduqianfan"], (web_fields, agentic), strict=True
        ):
            key: CaseKey = ("baiduqianfan", endpoint, "web")
            adapter = native_adapter(key, _binding(key), http, CASES[key])
            assert isinstance(adapter, KeywordSearchProvider)
            prepared = provider_options.prepare_options(_policy(key), {}, options or {})
            assert await adapter.search("graph", effective_options=prepared) == []
        assert len(http.requests) == 2
        bodies = {request.stage: request.json_body for request in http.requests}
        assert bodies == {
            "web_search": {
                "messages": [{"role": "user", "content": "graph"}],
                "search_source": "baidu_search_v2",
                **(web_fields or {}),
            },
            "agentic_search": {"query": "graph", **(agentic or {})},
        }
        assert [request.private_options for request in http.requests] == [
            bool(web_fields),
            bool(agentic),
        ]
        http.requests.clear()


async def test_zhihu_branches_receive_only_their_own_fields() -> None:
    http = RecordingJsonExecutor([{"Code": 0, "Data": {"Items": []}}] * 10)
    for site, wide in (
        ({"marker": "site"}, {"marker": "global"}),
        (None, {"marker": "global"}),
        ({"marker": "site"}, None),
        ({}, {}),
        (None, None),
    ):
        for endpoint, options in zip(_DUAL_SEARCH["zhihu"], (site, wide), strict=True):
            key: CaseKey = ("zhihu", endpoint, "web")
            adapter = native_adapter(key, _binding(key), http, CASES[key])
            assert isinstance(adapter, KeywordSearchProvider)
            prepared = provider_options.prepare_options(_policy(key), {}, options or {})
            assert await adapter.search("graph", effective_options=prepared) == []
        assert len(http.requests) == 2
        queries = {r.stage: parse_qsl(urlsplit(r.url).query) for r in http.requests}
        assert queries == {
            "zhihu_search": [("Query", "graph"), *(site or {}).items()],
            "global_search": [("Query", "graph"), *(wide or {}).items()],
        }
        assert [request.private_options for request in http.requests] == [bool(site), bool(wide)]
        http.requests.clear()


_DUAL_SEARCH = {
    "baiduqianfan": ("web_search", "agentic_search"),
    "zhihu": ("zhihu_search", "global_search"),
}


@pytest.mark.parametrize("provider", _DUAL_SEARCH)
def test_invalid_search_branch_is_rejected_before_dispatch(provider: str) -> None:
    first, second = _DUAL_SEARCH[provider]
    http = RecordingJsonExecutor([])
    invalid: list[dict[str, object]] = [
        {"unknown": {}},
        {first: False},
        {second: None},
        {second: []},
        {second: "not an object"},
    ]
    for row in invalid:
        with pytest.raises(InputFailure):
            parse_search_request({"question": "q", "providers": {provider: [row]}})
        with pytest.raises(ConfigFailure, match=rf"providers\.{provider}"):
            resolve_with_postprocessor(
                {
                    "providers": {
                        provider: {
                            "instances": [
                                {
                                    "name": name,
                                    "endpoint": name,
                                    "interface": "web",
                                    "enabled": False,
                                    "extra_body": value,
                                }
                                for name, value in row.items()
                            ]
                        }
                    }
                },
                {},
            )
    for branch in (first, second):
        key: CaseKey = (provider, branch, "web")
        adapter = native_adapter(key, _binding(key), http, CASES[key])
        assert isinstance(adapter, KeywordSearchProvider)
        gateway = PooledWebProvider(
            CredentialPool(
                "web",
                provider,
                [CredentialMember(NativeAdapters({key[1:]: adapter}), CapacityGate(1))],
            ),
            key=InstanceKey(provider, branch),
            adapter_key=key[1:],
            policies={"search": _policy(key)},
        )
        protected = [*_OUT_OF_BAND_FIELDS, "provider", "authorization"]
        bad: list[dict[str, object]] = []
        if provider == "zhihu":
            protected.extend(["Query", "X-Request-Timestamp", "Content-Type"])
            invalid_scalars: tuple[object, ...] = (None, {}, [], [2])
            bad.extend({"future": value} for value in invalid_scalars)
        else:
            protected.extend(["messages", "search_source", "query", "stream"])
        bad.extend({field: "other"} for field in protected)
        for fields in bad:
            with pytest.raises(provider_options.OptionError):
                gateway.prepare_options("search", fields)
            with pytest.raises(ConfigFailure, match=r"instances\[0\]\.extra_body"):
                resolve_with_postprocessor(
                    {
                        "providers": {
                            provider: {
                                "instances": [
                                    {
                                        "name": branch,
                                        "endpoint": branch,
                                        "interface": "web",
                                        "enabled": False,
                                        "extra_body": fields,
                                    }
                                ]
                            }
                        }
                    },
                    {},
                )
    assert not http.requests


@pytest.mark.parametrize("endpoint", _DUAL_SEARCH["baiduqianfan"])
def test_baidu_depth_limit_counts_endpoint_options(endpoint: str) -> None:
    policy = _policy(("baiduqianfan", endpoint, "web"))
    nested: object = 1
    for _ in range(31):
        nested = [nested]
    provider_options.prepare_options(policy, {}, {"future": nested})
    with pytest.raises(provider_options.OptionError, match="nesting"):
        provider_options.prepare_options(policy, {}, {"future": [nested]})


@pytest.mark.parametrize("provider", _DUAL_SEARCH)
@pytest.mark.parametrize("pooled", [False, True])
@pytest.mark.parametrize("both_fail", [False, True])
async def test_private_branch_failures_keep_only_safe_diagnostics(
    provider: str, pooled: bool, both_fail: bool, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="agent_search_gateway")
    first, second = _DUAL_SEARCH[provider]
    case = CASES[provider, first, "web"]
    sibling = CASES[provider, second, "web"]
    success = sibling.response_bytes(_FIXTURES / provider)
    fields: dict[str, object] = {"marker": _REFLECTION}
    requests: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        if not both_fail and request.url.path == sibling.path:
            return httpx.Response(200, content=success)
        if provider == "zhihu":
            return httpx.Response(200, json={"Code": 17, "Message": _REFLECTION})
        return httpx.Response(200, json={"code": "InvalidArgument", "message": _REFLECTION})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name=provider)

        async def invoke(endpoint: str) -> list[KeywordSearchHit]:
            key: CaseKey = (provider, endpoint, "web")
            adapter = native_adapter(key, _binding(key), executor, CASES[key])
            assert isinstance(adapter, KeywordSearchProvider)
            if pooled:
                gateway = PooledWebProvider(
                    CredentialPool(
                        "web",
                        provider,
                        [CredentialMember(NativeAdapters({key[1:]: adapter}), CapacityGate(1))],
                    ),
                    key=InstanceKey(provider, endpoint),
                    adapter_key=key[1:],
                    policies={"search": _policy(key)},
                    extra_body={"search": fields},
                )
                return await gateway.search(case.target)
            prepared = provider_options.prepare_options(_policy(key), {}, fields)
            return await adapter.search(case.target, effective_options=prepared)

        results = await asyncio.gather(invoke(first), invoke(second), return_exceptions=True)
        for error in results[: 2 if both_fail else 1]:
            assert isinstance(error, ExecutionFailure)
            assert _REFLECTION not in repr((vars(error), error.__cause__, error.__context__))
            assert not {"upstream_code", "upstream_message"} & error.diagnostics.keys()
        if not both_fail:
            assert results[1] == sibling.result
        assert not event_fields(caplog.records, "provider_partial_failure")

    assert sorted(requests) == sorted((case.path, sibling.path))
    attempts = event_fields(caplog.records, "http_attempt_completed")
    assert {attempt["stage"] for attempt in attempts} == {first, second}
    assert all(attempt.get("endpoint") is None for attempt in attempts)
    for record in caplog.records:
        if record.name.startswith("agent_search_gateway."):
            assert _REFLECTION not in repr(vars(record))


@pytest.mark.parametrize("provider", _DUAL_SEARCH)
async def test_cancelling_private_search_waits_for_both_branch_finalizers(
    provider: str, tmp_path: Path
) -> None:
    first, second = _DUAL_SEARCH[provider]
    pending: set[str] = set()
    cleaned: set[str] = set()
    started = asyncio.Event()
    cleaning = asyncio.Event()
    release = asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        branch = request.url.path.rsplit("/", 1)[1]
        pending.add(branch)
        if len(pending) == 2:
            started.set()
        try:
            await asyncio.Event().wait()
            raise AssertionError("Expected cancellation")
        finally:
            pending.remove(branch)
            if not pending:
                cleaning.set()
            await release.wait()
            cleaned.add(branch)

    config = resolve_with_postprocessor(
        {
            "providers": {
                provider: {
                    "credentials": [{"api_key_env": "KEY"}],
                    "instances": [
                        {
                            "name": first,
                            "endpoint": first,
                            "interface": "web",
                            "enabled": True,
                            "extra_body": {"marker": _REFLECTION},
                        },
                        {"name": second, "interface": "web", "endpoint": second, "enabled": True},
                    ],
                }
            }
        },
        {"KEY": "fixture"},
    )
    runtime = await Runtime.build(
        config,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    async with asyncio.timeout(5), aclosing(runtime):
        request = parse_search_request({"question": "graph"})
        task = asyncio.create_task(
            runtime.search_orchestrator.search(request, request_id="ca113311")
        )
        try:
            await started.wait()
            assert pending == {first, second}
            task.cancel()
            await cleaning.wait()
            assert not task.done()
        finally:
            release.set()
            if not task.done() and not task.cancelling():
                task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert cleaned == {first, second}


async def test_tavily_search_forwards_only_native_fields() -> None:
    registration = _binding(("tavily", "search", "web"))
    assert registration.policy is not None
    assert _interfaces("tavily") == {"web", "fetch"}

    fixture = {"results": [{"url": "https://example.com/a", "content": "Summary"}]}
    http = RecordingJsonExecutor([fixture, fixture])
    adapter = registration.factory(
        name="tavily",
        api_url="https://api.example.test",
        secret=SecretValue("selected"),
        http_executor=http,
    )
    assert isinstance(adapter, TavilySearch)
    options = provider_options.prepare_options(
        registration.policy, {"future": {"count": 3}}, {"future": {"kinds": ["news"]}}
    )
    expected = [KeywordSearchHit("https://example.com/a", snippet="Summary")]
    assert await adapter.search("graph", effective_options=options) == expected
    assert await adapter.search("graph") == expected
    private, normal = http.requests
    assert private.json_body == {"query": "graph", "future": {"count": 3, "kinds": ["news"]}}
    assert normal.json_body == {"query": "graph"}
    assert private.private_options is True
    assert normal.private_options is False


@pytest.mark.parametrize("key", [("arxiv", "query", "academic"), ("unpaywall", "doi", "resolve")])
def test_existing_registrations_have_no_implicit_policies(key: CaseKey) -> None:
    binding = replace(_binding(key), policy=None)
    registration = ProviderDefinition(
        "custom",
        {key[1]: EndpointDefinition.single(key[2], binding)},
        authentication="none",
        contact="required",
    )
    assert registration.endpoints[key[1]].bindings[key[2]].policy is None
    assert registration.credential_option_keys == {"api_url"}


def test_operation_cases_equal_registered_capabilities() -> None:
    registry = builtin_definitions()
    actual = {
        (name, endpoint, interface)
        for name, definition in registry.items()
        for endpoint, target in definition.endpoints.items()
        for interface in target.bindings
    }
    assert actual == set(CASES)
    assert len(actual) == 68
    assert len({name for name, _, i in actual if i in {"web", "fetch"}}) == 33
    assert len({name for name, _, i in actual if i == "web"}) == 30
    assert len({name for name, _, i in actual if i == "academic"}) == 8
    assert sum(i == "web" for _, _, i in actual) == 32
    assert sum(i == "fetch" for _, _, i in actual) == 26
    assert sum(i == "academic" for _, _, i in actual) == 9
    assert sum(i == "resolve" for _, _, i in actual) == 1
    for name, definition in registry.items():
        for endpoint, target in definition.endpoints.items():
            assert all(binding.policy is not None for binding in target.bindings.values())
            for unsupported in {"web", "academic", "fetch", "resolve"} - target.bindings.keys():
                table = {
                    "instances": [
                        {
                            "name": endpoint,
                            "endpoint": endpoint,
                            "enabled": False,
                            "interface": unsupported,
                            "extra_body": {},
                        }
                    ]
                }
                with pytest.raises(ConfigFailure, match=rf"{name}\.instances\[0\]\.interface"):
                    resolve_with_postprocessor({"providers": {name: table}}, {})
    you = registry["youcom"]
    classify = you.transport_kind
    assert classify is not None
    variants = {
        (operation, classify(settings, has_key))
        for operation in you.endpoints
        for settings, has_key in (({}, True), ({"api_url": _YOU_FREE}, False))
    }
    assert variants == {
        ("search", "rest"),
        ("search", "free_mcp"),
        ("contents", "rest"),
        ("contents", "free_mcp"),
    }


def test_synthetic_operation_uses_registration_constraints() -> None:
    base = _binding(("tavily", "search", "web"))
    assert replace(base, policy=None).policy is None

    def validate(fields: dict[str, object]) -> None:
        if "palette" in fields and fields["palette"] not in ("light", "dark"):
            raise provider_options.OptionError("Invalid palette")

    policy = provider_options.OperationPolicy(
        protected=(("paint", "canvas"),),
        validate=validate,
    )
    definition = ProviderDefinition(
        "ochre", {"search": EndpointDefinition.single("web", replace(base, policy=policy))}
    )
    registered = definition.endpoints["search"].bindings["web"].policy
    assert registered is policy
    baseline = provider_options.prepare_options(registered, {}, {})
    assert baseline.private is False
    assert baseline.values == {}
    configured = {"palette": "light", "paint": {"alpha": 0.5}}
    supplied = provider_options.prepare_options(registered, configured, {})
    assert supplied.values == configured
    assert supplied.private is True
    assert "palette" not in repr(supplied)
    explicit: list[dict[str, object]] = [{"palette": "light"}, {"paint": {}}]
    for source in explicit:
        assert provider_options.prepare_options(registered, source, {}).private is True
        assert provider_options.prepare_options(registered, {}, source).private is True
    prepared = provider_options.prepare_options(
        registered, configured, {"palette": "dark", "paint": {"size": 7}}
    )
    assert prepared.values == {"palette": "dark", "paint": {"alpha": 0.5, "size": 7}}
    with pytest.raises(provider_options.OptionError, match="Protected"):
        provider_options.prepare_options(registered, {}, {"paint": {"canvas": "new"}})
    with pytest.raises(provider_options.OptionError, match="Invalid palette"):
        provider_options.prepare_options(registered, {}, {"palette": "missing"})


def _prepare_probe(
    case: OperationCase, policy: provider_options.OperationPolicy, probe: str
) -> tuple[provider_options.PreparedOptions, dict[str, object]]:
    if probe == "configured":
        options = provider_options.prepare_options(policy, case.configured.fields, {})
        return options, case.configured.expected
    if probe == "override":
        options = provider_options.prepare_options(
            policy, case.configured.fields, case.override.fields
        )
        return options, case.override.expected
    assert probe == "synthetic"
    options = provider_options.prepare_options(
        policy, case.required_defaults, case.synthetic.fields
    )
    return options, case.synthetic.expected


_PROXY_OPTION_BYTES = b"&future=%E9%9B%AA+%2B%25%26&blank=&futureFlag=False"
_PROXY_URL_BYTES = b"url=https%3A%2F%2Fexample.test%2Fpage%3Ftag%3D%E9%9B%AA%2B%2525%26tag%3D"
_SYNTHETIC_QUERY_BYTES = {
    ("scrape_do", "google_search", "web"): b"token=PRIVATE_AUTH&q=%E9%9B%AA+%2B%25%26"
    + _PROXY_OPTION_BYTES,
    ("scrape_do", "scrape", "fetch"): b"token=PRIVATE_AUTH&"
    + _PROXY_URL_BYTES
    + b"&output=markdown"
    + _PROXY_OPTION_BYTES,
    ("zenrows", "fetch", "web"): (
        b"apikey=PRIVATE_AUTH&url=https%3A%2F%2Fwww.google.com%2Fsearch%3F"
        b"q%3D%25E9%259B%25AA%2B%252B%2525%2526&extract=auto"
    )
    + _PROXY_OPTION_BYTES,
    ("zenrows", "fetch", "fetch"): b"apikey=PRIVATE_AUTH&"
    + _PROXY_URL_BYTES
    + b"&response_type=markdown"
    + _PROXY_OPTION_BYTES,
    ("scrapingdog", "google", "web"): b"api_key=PRIVATE_AUTH&query=%E9%9B%AA+%2B%25%26"
    + _PROXY_OPTION_BYTES,
    ("scrapingdog", "scrape", "fetch"): b"api_key=PRIVATE_AUTH&"
    + _PROXY_URL_BYTES
    + _PROXY_OPTION_BYTES,
    ("scraperapi", "google_search", "web"): b"api_key=PRIVATE_AUTH&query=%E9%9B%AA+%2B%25%26"
    + _PROXY_OPTION_BYTES,
    ("scraperapi", "scrape", "fetch"): b"api_key=PRIVATE_AUTH&"
    + _PROXY_URL_BYTES
    + _PROXY_OPTION_BYTES,
    ("scrapingant", "markdown", "fetch"): _PROXY_URL_BYTES
    + b"&x-api-key=PRIVATE_AUTH"
    + _PROXY_OPTION_BYTES,
    ("serpapi", "search", "web"): (
        b"engine=google&q=%E9%9B%AA+%2B%25%26&api_key=PRIVATE_AUTH"
        b"&futureSearch=%E9%9B%AA+%2B%25%26&blank="
    ),
    ("tinyfish", "search", "web"): (
        b"query=%E9%9B%AA+%2B%25%26&futureSearch=%E9%9B%AA+%2B%25%26&blank=&futureFlag=False"
    ),
    ("keenable", "fetch", "fetch"): (
        b"url=https%3A%2F%2Fexample.com%2Ffinal%3Ftag%3D%E9%9B%AA%2B%2525%26tag%3D"
        b"&futureFetch=%E9%9B%AA+%2B%25%26&blank=&futureFlag=True"
    ),
}


@pytest.mark.parametrize("provider", _DUAL_SEARCH)
@pytest.mark.parametrize("probe", ["omitted", "configured", "override", "synthetic", "protected"])
async def test_independent_search_endpoints_complete_in_reverse_order(
    provider: str,
    probe: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    first, second = (CASES[provider, endpoint, "web"] for endpoint in _DUAL_SEARCH[provider])
    branches = {case.path.rsplit("/", 1)[1]: case for case in (first, second)}
    assert first.target == second.target
    assert isinstance(first.result, list) and isinstance(second.result, list)
    expected_hits = [*first.result, *second.result]
    fixtures = {case.path: case.response_bytes(_FIXTURES / provider) for case in branches.values()}
    requests: list[httpx.Request] = []
    returned = asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        # Force the second branch to complete first on each search.
        if request.url.path == first.path:
            await returned.wait()
        requests.append(request)
        returned.set()
        return httpx.Response(200, content=fixtures[request.url.path])

    def check_requests(mode: str) -> None:
        assert [request.url.path for request in requests] == [second.path, first.path]
        by_path = {request.url.path: request for request in requests}
        for case in (first, second):
            request = by_path[case.path]
            expected = case.baseline if mode == "omitted" else getattr(case, mode).expected
            _assert_request(request, case, expected)
            if provider == "zhihu":
                [timestamp] = request.headers.get_list("X-Request-Timestamp")
                assert timestamp.isdecimal()
                if mode == "synthetic":
                    marker = b"%E7%AB%99" if case is first else b"%E7%BD%91"
                    assert request.url.query == (
                        b"Query=%E9%9B%AA+%2B%25%26&future=" + marker + b"+%2B%25%26"
                    )
        attempts = event_fields(caplog.records, "http_attempt_completed")
        assert len(attempts) == 2
        assert all((attempt.get("endpoint") is None) == (mode != "omitted") for attempt in attempts)
        requests.clear()
        returned.clear()
        caplog.clear()

    async with (
        asyncio.timeout(5),
        httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client,
    ):
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name=provider)

        async def invoke(branch: str, case: OperationCase, mode: str) -> list[KeywordSearchHit]:
            key: CaseKey = (provider, branch, "web")
            adapter = native_adapter(key, _binding(key), executor, case)
            assert isinstance(adapter, KeywordSearchProvider)
            if mode == "omitted":
                return await adapter.search(case.target)
            prepared, _ = _prepare_probe(case, _policy(key), mode)
            snapshot = deepcopy(prepared.values)
            hits = await adapter.search(case.target, effective_options=prepared)
            assert prepared.values == snapshot
            return hits

        async def check(mode: str) -> None:
            batches = await asyncio.gather(
                *(invoke(name, case, mode) for name, case in branches.items())
            )
            assert [hit for batch in batches for hit in batch] == expected_hits
            check_requests(mode)

        if probe == "protected":
            for branch, case in branches.items():
                with pytest.raises(provider_options.OptionError):
                    provider_options.prepare_options(
                        _policy((provider, branch, "web")), {}, case.protected
                    )
            assert not requests
        elif probe != "omitted":
            await check(probe)
        await check("omitted")


async def _check_alphaxiv_options(
    key: CaseKey,
    binding: EndpointBinding,
    case: OperationCase,
    probe: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    recorder = AlphaXivRecorder()
    _, endpoint, interface = key
    policy = binding.policy
    assert policy is not None
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="alphaxiv")

        adapter = native_adapter(key, binding, executor, case)

        async def check(
            options: provider_options.PreparedOptions, expected: dict[str, object]
        ) -> None:
            start = len(recorder.calls)
            if interface == "academic":
                assert isinstance(adapter, AcademicSearchProvider)
                assert binding.bind_search is not None
                bound = binding.bind_search(
                    SearchInputs(case.target, "Which graphs?", (case.target,)), options, policy
                )
                assert bound is not None
                assert (
                    await adapter.search(bound.query, effective_options=bound.options)
                    == case.result
                )
            else:
                assert isinstance(adapter, URLFetchProvider)
                assert (
                    await adapter.fetch(normalize_url(case.target), effective_options=options)
                    == case.result
                )
            [call] = recorder.calls[start:]
            assert len({item.id for item in recorder.calls}) == len(recorder.calls)
            assert call.request.method == case.method and str(call.request.url) == case.api_url
            for name, value in case.headers.items():
                assert call.request.headers.get_list(name) == [value]
            assert call.name == endpoint
            assert json.dumps(call.arguments, sort_keys=True) == json.dumps(
                expected, sort_keys=True
            )

        if probe == "protected" or (endpoint != "discover_papers" and probe != "omitted"):
            fields = case.protected if probe == "protected" else getattr(case, probe).fields
            with pytest.raises(provider_options.OptionError):
                provider_options.prepare_options(policy, case.required_defaults, fields)
            with pytest.raises(provider_options.OptionError):
                provider_options.prepare_options(policy, {**case.required_defaults, **fields}, {})
            assert not recorder.calls
        elif probe != "omitted":
            options, expected = _prepare_probe(case, policy, probe)
            await check(options, expected)
        await check(
            provider_options.prepare_options(policy, case.required_defaults, {}), case.baseline
        )
    attempts = event_fields(caplog.records, "http_attempt_completed")
    assert len(attempts) == len(recorder.calls)
    assert all(row.get("endpoint") is None for row in attempts)
    previews = event_fields(caplog.records, "upstream_body_preview")
    assert all(
        row["request_body_preview"] is row["response_body_preview"] is None for row in previews
    )


@pytest.mark.parametrize("key", CASES, ids=["-".join(key) for key in CASES])
@pytest.mark.parametrize("probe", ["omitted", "configured", "override", "synthetic", "protected"])
async def test_operation_options(
    key: CaseKey, probe: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    provider, endpoint, interface = key
    case = CASES[key]
    binding = builtin_definitions()[provider].endpoints[endpoint].bindings[interface]
    policy = binding.policy
    assert policy is not None
    if provider == "alphaxiv":
        await _check_alphaxiv_options(key, binding, case, probe, caplog)
        return
    operation = "search" if interface in ("academic", "web") else interface
    directory = (
        _FIXTURES / "academic"
        if interface in ("academic", "resolve") and provider != "valyu"
        else _FIXTURES
    )
    fixture = case.response_bytes(directory / provider)
    transport, requests = recording_response_transport(200, fixture)
    async with httpx.AsyncClient(transport=transport) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name=provider)
        adapter = native_adapter(key, binding, executor, case)
        invoke = getattr(adapter, operation)
        target = normalize_url(case.target) if operation == "fetch" else case.target

        async def baseline() -> object:
            if case.required_defaults:
                options = provider_options.prepare_options(policy, case.required_defaults, {})
                return await invoke(target, effective_options=options)
            return await invoke(target)

        if probe == "protected":
            with pytest.raises(provider_options.OptionError):
                provider_options.prepare_options(policy, case.required_defaults, case.protected)
            assert not requests
        else:
            if probe == "omitted":
                result = await baseline()
                expected = case.baseline
            else:
                options, expected = _prepare_probe(case, policy, probe)
                snapshot = deepcopy(options.values)
                result = await invoke(target, effective_options=options)
                assert options.values == snapshot
            assert result == case.result
            [request] = requests
            _assert_request(request, case, expected)
            if probe == "synthetic" and key in _SYNTHETIC_QUERY_BYTES:
                assert request.url.query == _SYNTHETIC_QUERY_BYTES[key]
            [attempt] = event_fields(caplog.records, "http_attempt_completed")
            private = provider == "epochal" or probe != "omitted" or bool(case.required_defaults)
            assert (attempt.get("endpoint") is None) == private
            if provider in {"apify", "deepseek", "epochal"}:
                [preview] = event_fields(caplog.records, "upstream_body_preview")
                assert preview["request_body_preview"] is preview["response_body_preview"] is None
            requests.clear()
        # A fresh call on the same instance must see only its baseline settings.
        assert await baseline() == case.result
        [normal] = requests
        _assert_request(normal, case, case.baseline)
        logged_endpoint = event_fields(caplog.records, "http_attempt_completed")[-1].get("endpoint")
        if case.required_defaults or provider == "epochal":
            assert logged_endpoint is None
        else:
            assert logged_endpoint


@pytest.mark.parametrize(
    ("operation", "protected"),
    [
        ("search", {"query": "graph"}),
        ("fetch", {"urls": ["https://example.com/a"]}),
    ],
)
def test_tavily_rejects_even_identical_targets(
    operation: str, protected: dict[str, object]
) -> None:
    policy = _policy(_web_key("tavily", operation))
    with pytest.raises(provider_options.OptionError, match="Protected"):
        provider_options.prepare_options(policy, protected, {})


@pytest.mark.parametrize("operation", ["search", "fetch"])
async def test_tavily_private_parser_failure_does_not_echo_options(operation: str) -> None:
    case_key = _web_key("tavily", operation)
    registration = _binding(case_key)
    policy = _policy(case_key)
    marker = "private-future-option"
    options = provider_options.prepare_options(policy, {}, {"future": marker})
    http = RecordingJsonExecutor([{"results": marker, "error": {"message": marker}}])
    adapter = registration.factory(
        name="tavily",
        api_url="https://api.example.test",
        secret=SecretValue("selected"),
        http_executor=http,
    )
    target = normalize_url("https://example.com/a") if operation == "fetch" else "graph"
    with pytest.raises(ExecutionFailure) as caught:
        await getattr(adapter, operation)(target, effective_options=options)
    [request] = http.requests
    assert request.private_options
    error = caught.value
    assert marker not in repr((error.args, vars(error), error.__cause__, error.__context__))
    if operation == "fetch":
        assert error.reason == "invalid_results_envelope"


@pytest.mark.parametrize(
    ("operation", "keys"),
    [
        (
            "search",
            [
                "query",
                "queries",
                "sources",
                "scrapeOptions",
                "scrape_options",
                "scrape",
                "fetchPageContent",
                "formats",
                "parsers",
                "webhookUrl",
                "callbackUrl",
            ],
        ),
        ("fetch", ["url", "urls", "webhookUrl", "callbackUrl"]),
    ],
)
def test_firecrawl_protects_targets_and_metadata_only_search(
    operation: str, keys: list[str]
) -> None:
    policy = _policy(_web_key("firecrawl", operation))
    for key in keys:
        fields = {key: {"formats": ["markdown"]}}
        for configured, override in [(fields, {}), ({}, fields)]:
            with pytest.raises(provider_options.OptionError, match="Protected"):
                provider_options.prepare_options(policy, configured, override)


@pytest.mark.parametrize(
    "provider", ["tavily", "parallel", "firecrawl", "open_websearch", "context_dev"]
)
@pytest.mark.parametrize("operation", ["search", "fetch"])
@pytest.mark.parametrize("field", _OUT_OF_BAND_FIELDS)
def test_rejects_out_of_band_actions(provider: str, operation: str, field: str) -> None:
    policy = _policy(_web_key(provider, operation))
    fields = {field: "https://other.test/"}
    for configured, override in [(fields, {}), ({}, fields)]:
        with pytest.raises(provider_options.OptionError, match="Protected"):
            provider_options.prepare_options(policy, configured, override)
