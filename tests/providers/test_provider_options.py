import asyncio
import json
import logging
import xml.etree.ElementTree as ET
from copy import deepcopy
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

import httpx
import pytest

from agent_search_gateway import provider_options
from agent_search_gateway.concurrency import CapacityGate
from agent_search_gateway.config import ResolvedRatePolicy, resolve_web_provider_config
from agent_search_gateway.credential_pool import CredentialMember, CredentialPool
from agent_search_gateway.errors import ConfigFailure, ExecutionFailure, ProtocolFailure
from agent_search_gateway.models import RetryPolicy
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.providers.academic.defaults import build_default_academic_registry
from agent_search_gateway.providers.academic.registry import (
    AcademicProviderRegistration,
    OAResolverRegistration,
)
from agent_search_gateway.providers.contracts import (
    AcademicSearchProvider,
    KeywordSearchHit,
    KeywordSearchProvider,
    ProviderCapabilities,
    URLFetchProvider,
    WebAdapter,
)
from agent_search_gateway.providers.defaults import build_default_registry
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.pooled import PooledAcademicProvider, PooledWebProvider
from agent_search_gateway.providers.registry import ProviderRegistry, WebProviderRegistration
from agent_search_gateway.providers.web.tavily import TavilyAdapter
from agent_search_gateway.rate_limit import RateGate
from agent_search_gateway.url_normalization import normalize_url
from tests.support.academic_diagnostics import event_fields
from tests.support.controlled import ManualClock
from tests.support.http import (
    RecordingJsonExecutor,
    provider_response,
    recording_response_transport,
)
from tests.support.logging import structured_test_logger
from tests.support.provider_option_cases import CASES, CaseKey, OperationCase
from tests.support.response_decoding import wire_decode_counts

_FIXTURES = Path(__file__).parents[1] / "fixtures/providers"


async def test_brightdata_options_cannot_enter_embedded_google_url(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    registration = build_default_registry().require("brightdata")
    assert "search" in registration.operation_policies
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
        members: list[CredentialMember[WebAdapter]] = []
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
            members.append(CredentialMember(adapter, CapacityGate(1), rate))
        gateway = PooledWebProvider(
            CredentialPool("web", "brightdata", members),
            policies=registration.operation_policies,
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
    registration = build_default_registry().require("brave")
    assert set(registration.operation_policies) == {"search"}
    policy = registration.operation_policies["search"]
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
    registration = build_default_academic_registry().require("semantic_scholar")
    assert set(registration.operation_policies) == {"search"}
    policy = registration.operation_policies["search"]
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
        [*fixed, ("limit", "10")],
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


def _academic_adapter(
    registration: AcademicProviderRegistration,
    executor: HttpExecutor | RecordingJsonExecutor,
    case: OperationCase,
) -> AcademicSearchProvider:
    credentials = {}
    if registration.authentication != "none":
        credentials["api_key"] = SecretValue("PRIVATE_AUTH")
    if registration.contact != "none":
        credentials["contact_email"] = SecretValue("contact@example.test")
    adapter = registration.factory(executor=executor, api_url=case.api_url, **credentials)
    assert isinstance(adapter, AcademicSearchProvider)
    return adapter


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
    registration: AcademicProviderRegistration | WebProviderRegistration
    if provider in _ACADEMIC_QUERY_PROVIDERS:
        registration = build_default_academic_registry().require(provider)
    else:
        registration = build_default_registry().require(provider)
    policy = registration.operation_policies[operation]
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
    policy = build_default_academic_registry().require(provider).operation_policies["search"]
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
    registration = build_default_academic_registry().require(provider)
    assert "search" in registration.operation_policies
    adapter = _academic_adapter(registration, executor, CASES["academic", provider, "search"])
    with pytest.raises(ProtocolFailure) as caught:
        if pooled:
            source = PooledAcademicProvider(
                CredentialPool("academic", provider, [CredentialMember(adapter, CapacityGate(1))]),
                policies=registration.operation_policies,
                extra_body={"search": fields},
            )
            await source.search("query")
        else:
            policy = registration.operation_policies["search"]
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
    registration = build_default_academic_registry().require(provider)
    case = CASES["academic", provider, "search"]
    directory = _FIXTURES if provider == "valyu" else _FIXTURES / "academic"
    response = httpx.Response(200, content=case.response_bytes(directory / provider))
    options, _ = _prepare_probe(case, registration.operation_policies["search"], "override")
    async with provider_response(provider, response) as executor:
        adapter = _academic_adapter(registration, executor, case)
        with wire_decode_counts(response) as counts:
            assert await adapter.search(case.target, effective_options=options) == case.result
    assert counts == [1]
    [diagnostic] = event_fields(caplog.records, "provider_response_diagnostic")
    assert diagnostic["semantic_result"] == "success"
    assert diagnostic["response_kind"] == ("xml" if provider == "dblp" else "object")


def _web_adapter(
    registration: WebProviderRegistration,
    executor: HttpExecutor | RecordingJsonExecutor,
    case: OperationCase,
) -> object:
    settings: dict[str, object] = {"api_url": case.api_url}
    if registration.name in {"apify", "tinyfish"}:
        settings = {
            "search_api_url": "https://api.example.test/custom-search",
            "fetch_api_url": "https://api.example.test/custom-fetch",
        }
    if registration.name == "brightdata":
        settings.update(search_zone="search-zone", fetch_zone="fetch-zone")
    if registration.requires_api_key:
        settings["secret"] = SecretValue("PRIVATE_AUTH")
    return registration.factory(name=registration.name, http_executor=executor, **settings)


@pytest.mark.parametrize("operation", ["search", "fetch"])
async def test_deepseek_native_fields_preserve_metadata_and_private_previews(
    operation: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    registration = build_default_registry().require("deepseek")
    assert operation in registration.operation_policies
    marker = f"private-{operation}-value"
    case = CASES["web", "deepseek", operation]
    options, expected = _prepare_probe(
        case, registration.operation_policies[operation], "synthetic"
    )
    response = httpx.Response(200, content=case.response_bytes(_FIXTURES / "deepseek"))
    async with provider_response("deepseek", response) as executor:
        adapter = _web_adapter(registration, executor, case)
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
    registration = build_default_registry().require(provider)
    assert operation in registration.operation_policies
    case = CASES["web", provider, operation]
    options, _ = _prepare_probe(case, registration.operation_policies[operation], "override")
    if malformed:
        response = httpx.Response(200, content=b'{"results":')
    elif operation == "search":
        payload = json.loads(case.response_bytes(_FIXTURES / provider))
        container = payload
        if provider == "brave":
            container = payload["web"]
        elif provider == "zenrows":
            container = payload["parsed"]
        key = {
            "serpapi": "organic_results",
            "scrape_do": "organic_results",
            "zenrows": "organic_results",
            "scraperapi": "organic_results",
            "scrapingdog": "organic_results",
            "brightdata": "organic",
            "decodo": "search_results",
        }.get(provider, "results")
        container[key].insert(0, {"title": "Missing URL"})
        response = httpx.Response(200, json=payload)
    else:
        response = httpx.Response(200, json={"url": case.target})
    async with provider_response(provider, response) as executor:
        adapter = _web_adapter(registration, executor, case)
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
    registration = build_default_registry().require("decodo")
    case = CASES["web", "decodo", "fetch"]
    target = normalize_url(case.target)
    fields: dict[str, object] = {"future": _REFLECTION}
    response = httpx.Response(
        200,
        json={"results": [{"task_id": _REFLECTION, "status_code": 403, "content": _REFLECTION}]},
    )
    async with provider_response("decodo", response) as executor:
        adapter = _web_adapter(registration, executor, case)
        assert isinstance(adapter, URLFetchProvider)
        with wire_decode_counts(response) as counts, pytest.raises(ExecutionFailure) as caught:
            if pooled:
                gateway = PooledWebProvider(
                    CredentialPool("web", "decodo", [CredentialMember(adapter, CapacityGate(1))]),
                    policies=registration.operation_policies,
                    extra_body={"fetch": fields},
                )
                await gateway.fetch(target)
            else:
                policy = registration.operation_policies["fetch"]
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
    registration = build_default_registry().require("jina")
    assert set(registration.operation_policies) == {"fetch"}
    case = CASES["web", "jina", "fetch"]
    response = httpx.Response(
        200,
        content=case.response_bytes(_FIXTURES / "jina"),
        headers={"content-type": "application/json"},
    )
    target = normalize_url(case.target)
    async with provider_response("jina", response) as executor:
        adapter = _web_adapter(registration, executor, case)
        assert isinstance(adapter, URLFetchProvider)
        with wire_decode_counts(response) as counts:
            if pooled:
                gateway = PooledWebProvider(
                    CredentialPool("web", "jina", [CredentialMember(adapter, CapacityGate(1))]),
                    policies=registration.operation_policies,
                    extra_body={"fetch": case.configured.fields},
                )
                result = await gateway.fetch(target)
            else:
                options, _ = _prepare_probe(
                    case, registration.operation_policies["fetch"], "configured"
                )
                result = await adapter.fetch(target, effective_options=options)
    assert result == case.result
    assert counts == [0]
    _assert_request(response.request, case, case.configured.expected)
    [preview] = event_fields(caplog.records, "upstream_body_preview")
    assert preview["request_body_preview"] is preview["response_body_preview"] is None


_REFLECTION = "private-option-value"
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
    ("valyu", "search"): {"success": False, "error": _REFLECTION},
    ("valyu", "fetch"): {"success": False, "error": _REFLECTION},
}


@pytest.mark.parametrize(("provider", "operation"), _WEB_PARSER_ERRORS)
@pytest.mark.parametrize("pooled", [False, True])
async def test_private_web_parser_failure(provider: str, operation: str, pooled: bool) -> None:
    registration = build_default_registry().require(provider)
    assert operation in registration.operation_policies
    http = RecordingJsonExecutor([_WEB_PARSER_ERRORS[provider, operation]])
    case = CASES["web", provider, operation]
    adapter = _web_adapter(registration, http, case)
    assert isinstance(adapter, KeywordSearchProvider | URLFetchProvider)
    target = normalize_url(case.target) if operation == "fetch" else case.target
    fields: dict[str, object] = {"future": _REFLECTION}
    with pytest.raises(ExecutionFailure) as caught:
        if pooled:
            gateway = PooledWebProvider(
                CredentialPool("web", provider, [CredentialMember(adapter, CapacityGate(1))]),
                policies=registration.operation_policies,
                extra_body={operation: fields},
            )
            await getattr(gateway, operation)(target)
        else:
            policy = registration.operation_policies[operation]
            options = provider_options.prepare_options(policy, {}, fields)
            await getattr(adapter, operation)(target, effective_options=options)
    [request] = http.requests
    assert request.private_options
    error = caught.value
    assert _REFLECTION not in repr((error.args, vars(error), error.__cause__, error.__context__))
    assert not {"upstream_message", "upstream_code", "upstream_status"} & error.diagnostics.keys()


@pytest.mark.parametrize(
    ("provider", "operation", "keys"),
    [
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
    registration = build_default_registry().require(provider)
    if provider in {"anysearch", "yuanbao", "langsearch", "brave", "serpapi"}:
        assert set(registration.operation_policies) == {"search"}
    policy = registration.operation_policies[operation]
    if provider == "jina":
        assert set(registration.operation_policies) == {"fetch"}
    if provider in {"apify", "tinyfish"}:
        for endpoint in ("search_api_url", "fetch_api_url", "searchApiUrl", "fetchApiUrl"):
            with pytest.raises(provider_options.OptionError):
                provider_options.prepare_options(policy, {}, {endpoint: "https://other.test/"})
    for key in (
        *keys,
        "actions",
        "callback",
        "callback_url",
        "callbackUrl",
        "webhook",
        "webhookUrl",
    ):
        fields = {key: "private-marker"}
        for configured, override in [(fields, {}), ({}, fields)]:
            with pytest.raises(provider_options.OptionError, match="Protected"):
                provider_options.prepare_options(policy, configured, override)


def test_scrapingant_options_cannot_enable_search() -> None:
    registry = build_default_registry()
    registration = registry.require("scrapingant")
    assert set(registration.operation_policies) == {"fetch"}
    assert registration not in registry.for_stage("search")
    data = {"web_providers": {"scrapingant": {"extra_body": {"search": {"country": "us"}}}}}
    with pytest.raises(ConfigFailure, match="extra_body"):
        resolve_web_provider_config(data, registry, {})


@pytest.mark.parametrize(("provider", "operation"), _PROXY_OPERATIONS)
def test_proxy_options_bind_target_and_parser(provider: str, operation: str) -> None:
    policy = build_default_registry().require(provider).operation_policies[operation]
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
            "mode",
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
        "actions",
        "webhook",
        "callbackUrl",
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
    registration = build_default_registry().require(provider)
    case = CASES["web", provider, operation]
    options = provider_options.prepare_options(
        registration.operation_policies[operation], {}, {"future": _REFLECTION}
    )
    logger, stream = structured_test_logger("tests.private.proxy")
    monkeypatch.setattr(logger, "propagate", True)
    logger.setLevel(level)
    response = httpx.Response(400, json={"error": {"message": _REFLECTION, "code": _REFLECTION}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
        executor = HttpExecutor(
            client, RetryPolicy(1, 0, 0, 5), provider_name=provider, logger=logger
        )
        adapter = _web_adapter(registration, executor, case)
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


async def test_private_fetch_has_no_reflected_url_cause() -> None:
    registration = build_default_registry().require("exa")
    options = provider_options.prepare_options(
        registration.operation_policies["fetch"], {}, {"future": _REFLECTION}
    )
    http = RecordingJsonExecutor([{"statuses": [{"id": f"https://example.com:{_REFLECTION}/"}]}])
    adapter = registration.factory(
        name="exa",
        api_url="https://api.example.test",
        secret=SecretValue("PRIVATE_AUTH"),
        http_executor=http,
    )
    assert isinstance(adapter, URLFetchProvider)
    with pytest.raises(ExecutionFailure) as caught:
        await adapter.fetch(normalize_url("https://example.com/"), effective_options=options)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


async def test_concurrent_web_fetch_preserves_nested_options() -> None:
    case = CASES["web", "context_dev", "fetch"]
    registration = build_default_registry().require("context_dev")
    configured = deepcopy(case.configured.fields)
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
            CredentialPool("web", "context_dev", [CredentialMember(adapter, CapacityGate(2))]),
            policies=registration.operation_policies,
            extra_body={"fetch": configured},
        )
        url = normalize_url(case.target)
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
    assert (first, second) == snapshots
    assert configured == case.configured.fields
    assert len(requests) == 3
    _assert_request(requests[0], case, case.override.expected)
    _assert_request(
        requests[1],
        case,
        {
            "url": "https://example.test/guide",
            "formats": {"markdown": True},
            "sharedParams": {"mainContentOnly": False, "language": "de"},
        },
    )
    _assert_request(requests[2], case, case.configured.expected)


async def test_web_and_academic_valyu_keep_separate_options() -> None:
    web = build_default_registry().require("valyu")
    academic = build_default_academic_registry().require("valyu")
    assert set(web.operation_policies) == {"search", "fetch"}
    assert set(academic.operation_policies) == {"search"}
    search = CASES["web", "valyu", "search"]
    paper = CASES["academic", "valyu", "search"]
    fetch = CASES["web", "valyu", "fetch"]
    responses = [
        json.loads(case.response_bytes(_FIXTURES / "valyu")) for case in (search, paper, fetch)
    ]
    http = RecordingJsonExecutor(responses * 2)
    adapter = web.factory(
        name="valyu",
        api_url=search.api_url,
        secret=SecretValue("PRIVATE_AUTH"),
        http_executor=http,
    )
    assert isinstance(adapter, KeywordSearchProvider)
    gateway = PooledWebProvider(
        CredentialPool("web", "valyu", [CredentialMember(adapter, CapacityGate(1))]),
        policies=web.operation_policies,
        extra_body={"search": search.configured.fields, "fetch": fetch.configured.fields},
    )
    papers = PooledAcademicProvider(
        CredentialPool(
            "academic",
            "valyu",
            [CredentialMember(_academic_adapter(academic, http, paper), CapacityGate(1))],
        ),
        policies=academic.operation_policies,
        extra_body={"search": paper.configured.fields},
    )
    url = normalize_url(fetch.target)
    await gateway.search(
        search.target, effective_options=gateway.prepare_options("search", search.override.fields)
    )
    await papers.search(
        paper.target, effective_options=papers.prepare_options("search", paper.override.fields)
    )
    await gateway.fetch(
        url, effective_options=gateway.prepare_options("fetch", fetch.override.fields)
    )
    await gateway.search(search.target)
    await papers.search(paper.target)
    await gateway.fetch(url)
    assert [request.json_body for request in http.requests] == [
        search.override.expected,
        paper.override.expected,
        fetch.override.expected,
        search.configured.expected,
        paper.configured.expected,
        fetch.configured.expected,
    ]


async def test_tavily_search_forwards_only_native_fields() -> None:
    registration = build_default_registry().require("tavily")
    policies = registration.operation_policies
    assert set(policies) == {"search", "fetch"}

    fixture = {"results": [{"url": "https://example.com/a", "content": "Summary"}]}
    http = RecordingJsonExecutor([fixture, fixture])
    adapter = registration.factory(
        name="tavily",
        api_url="https://api.example.test",
        secret=SecretValue("selected"),
        http_executor=http,
    )
    assert isinstance(adapter, TavilyAdapter)
    options = provider_options.prepare_options(
        policies["search"], {"future": {"count": 3}}, {"future": {"kinds": ["news"]}}
    )
    expected = [KeywordSearchHit("https://example.com/a", snippet="Summary")]
    assert await adapter.search("graph", effective_options=options) == expected
    assert await adapter.search("graph") == expected
    private, normal = http.requests
    assert private.json_body == {"query": "graph", "future": {"count": 3, "kinds": ["news"]}}
    assert normal.json_body == {"query": "graph"}
    assert private.private_options is True
    assert normal.private_options is False


@pytest.mark.parametrize(
    "registration_type", [AcademicProviderRegistration, OAResolverRegistration]
)
def test_existing_registrations_have_no_implicit_policies(
    registration_type: type[AcademicProviderRegistration] | type[OAResolverRegistration],
) -> None:
    registration = registration_type("legacy", object, frozenset({"api_url"}), "none", "required")
    assert registration.operation_policies == {}
    assert registration.credential_option_keys == {"api_url"}


def test_synthetic_operation_uses_registration_constraints() -> None:
    registry = ProviderRegistry()
    legacy = WebProviderRegistration(
        "legacy", ProviderCapabilities(True, False), object, frozenset()
    )
    assert legacy.operation_policies == {}

    def validate(fields: dict[str, object]) -> None:
        if fields.get("palette") not in ("light", "dark"):
            raise provider_options.OptionError("Invalid palette")

    policy = provider_options.OperationPolicy(
        defaults={"palette": "light", "paint": {"alpha": 0.5}},
        protected=(("paint", "canvas"),),
        validate=validate,
    )
    registry.register(
        WebProviderRegistration(
            "ochre",
            ProviderCapabilities(True, False),
            object,
            frozenset(),
            operation_policies={"search": policy},
        )
    )
    registered = registry.require("ochre").operation_policies["search"]
    baseline = provider_options.prepare_options(registered, {}, {})
    assert baseline.private is False
    assert baseline.values == {"palette": "light", "paint": {"alpha": 0.5}}
    assert "palette" not in repr(baseline)
    explicit: list[dict[str, object]] = [{"palette": "light"}, {"paint": {}}]
    for source in explicit:
        assert provider_options.prepare_options(registered, source, {}).private is True
        assert provider_options.prepare_options(registered, {}, source).private is True
    prepared = provider_options.prepare_options(
        registered, {"paint": {"size": 7}}, {"palette": "dark"}
    )
    assert prepared.values == {"palette": "dark", "paint": {"alpha": 0.5, "size": 7}}
    with pytest.raises(provider_options.OptionError, match="Protected"):
        provider_options.prepare_options(registered, {}, {"paint": {"canvas": "new"}})
    with pytest.raises(provider_options.OptionError, match="Invalid palette"):
        provider_options.prepare_options(registered, {}, {"palette": "missing"})


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    assert len(fields) == len(pairs), "duplicate JSON field"
    return fields


def _assert_request(
    request: httpx.Request, case: OperationCase, expected: dict[str, object]
) -> None:
    assert request.method == case.method
    assert request.url.copy_with(query=None) == "https://api.example.test" + case.path
    for name, value in case.headers.items():
        assert request.headers.get_list(name) == [value]
    if not case.headers or "X-No-Cache" in case.headers:
        assert "authorization" not in request.headers
        assert "x-api-key" not in request.headers
    if case.method == "GET":
        assert request.content == b""
        assert request.url.params.multi_items() == list(expected.items())
        assert request.url.query == urlencode(expected).encode("ascii")
        return
    assert not request.url.query
    assert request.headers["content-type"] == "application/json"
    actual = json.loads(request.content, object_pairs_hook=_unique_fields)
    # Python equality alone cannot tell false from zero or an integer from a float.
    assert json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True)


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
    options = provider_options.prepare_options(policy, {}, case.synthetic.fields)
    return options, case.synthetic.expected


_PROXY_OPTION_BYTES = b"&future=%E9%9B%AA+%2B%25%26&blank=&futureFlag=False"
_PROXY_URL_BYTES = b"url=https%3A%2F%2Fexample.test%2Fpage%3Ftag%3D%E9%9B%AA%2B%2525%26tag%3D"
_SYNTHETIC_QUERY_BYTES = {
    ("web", "scrape_do", "search"): b"token=PRIVATE_AUTH&q=%E9%9B%AA+%2B%25%26"
    + _PROXY_OPTION_BYTES,
    ("web", "scrape_do", "fetch"): b"token=PRIVATE_AUTH&"
    + _PROXY_URL_BYTES
    + b"&output=markdown"
    + _PROXY_OPTION_BYTES,
    ("web", "zenrows", "search"): (
        b"apikey=PRIVATE_AUTH&url=https%3A%2F%2Fwww.google.com%2Fsearch%3F"
        b"q%3D%25E9%259B%25AA%2B%252B%2525%2526&mode=auto&extract=auto"
    )
    + _PROXY_OPTION_BYTES,
    ("web", "zenrows", "fetch"): b"apikey=PRIVATE_AUTH&"
    + _PROXY_URL_BYTES
    + b"&mode=auto&response_type=markdown"
    + _PROXY_OPTION_BYTES,
    ("web", "scrapingdog", "search"): b"api_key=PRIVATE_AUTH&query=%E9%9B%AA+%2B%25%26"
    + _PROXY_OPTION_BYTES,
    ("web", "scrapingdog", "fetch"): b"api_key=PRIVATE_AUTH&"
    + _PROXY_URL_BYTES
    + _PROXY_OPTION_BYTES,
    ("web", "scraperapi", "search"): b"api_key=PRIVATE_AUTH&query=%E9%9B%AA+%2B%25%26"
    + _PROXY_OPTION_BYTES,
    ("web", "scraperapi", "fetch"): b"api_key=PRIVATE_AUTH&"
    + _PROXY_URL_BYTES
    + _PROXY_OPTION_BYTES,
    ("web", "scrapingant", "fetch"): _PROXY_URL_BYTES
    + b"&x-api-key=PRIVATE_AUTH"
    + _PROXY_OPTION_BYTES,
    ("web", "serpapi", "search"): (
        b"engine=google&q=%E9%9B%AA+%2B%25%26&api_key=PRIVATE_AUTH"
        b"&futureSearch=%E9%9B%AA+%2B%25%26&blank="
    ),
    ("web", "tinyfish", "search"): (
        b"query=%E9%9B%AA+%2B%25%26&futureSearch=%E9%9B%AA+%2B%25%26&blank=&futureFlag=False"
    ),
    ("web", "keenable", "fetch"): (
        b"url=https%3A%2F%2Fexample.com%2Ffinal%3Ftag%3D%E9%9B%AA%2B%2525%26tag%3D"
        b"&futureFetch=%E9%9B%AA+%2B%25%26&blank=&futureFlag=True"
    ),
}


@pytest.mark.parametrize("key", CASES, ids=["-".join(key) for key in CASES])
@pytest.mark.parametrize("probe", ["omitted", "configured", "override", "synthetic", "protected"])
async def test_operation_options(
    key: CaseKey, probe: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    category, provider, operation = key
    case = CASES[key]
    registration: AcademicProviderRegistration | WebProviderRegistration
    if category == "academic":
        registration = build_default_academic_registry().require(provider)
        directory = _FIXTURES if provider == "valyu" else _FIXTURES / "academic"
    else:
        assert category == "web"
        registration = build_default_registry().require(provider)
        directory = _FIXTURES
    assert operation in registration.operation_policies
    policy = registration.operation_policies[operation]
    fixture = case.response_bytes(directory / provider)
    transport, requests = recording_response_transport(200, fixture)
    async with httpx.AsyncClient(transport=transport) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name=provider)
        adapter: object
        if isinstance(registration, AcademicProviderRegistration):
            adapter = _academic_adapter(registration, executor, case)
        else:
            adapter = _web_adapter(registration, executor, case)
        invoke = getattr(adapter, operation)
        target = normalize_url(case.target) if operation == "fetch" else case.target
        if probe == "protected":
            with pytest.raises(provider_options.OptionError):
                provider_options.prepare_options(policy, {}, case.protected)
            assert not requests
        else:
            if probe == "omitted":
                result = await invoke(target)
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
            assert (attempt.get("endpoint") is None) == (probe != "omitted")
            if provider in {"apify", "deepseek"}:
                [preview] = event_fields(caplog.records, "upstream_body_preview")
                assert preview["request_body_preview"] is preview["response_body_preview"] is None
            requests.clear()
        # A fresh no-option call on the same instance must see only built-in defaults.
        assert await invoke(target) == case.result
        [normal] = requests
        _assert_request(normal, case, case.baseline)
        assert event_fields(caplog.records, "http_attempt_completed")[-1].get("endpoint")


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
    policy = build_default_registry().require("tavily").operation_policies[operation]
    with pytest.raises(provider_options.OptionError, match="Protected"):
        provider_options.prepare_options(policy, protected, {})


@pytest.mark.parametrize("operation", ["search", "fetch"])
async def test_tavily_private_parser_failure_does_not_echo_options(operation: str) -> None:
    registration = build_default_registry().require("tavily")
    policy = registration.operation_policies[operation]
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
    policy = build_default_registry().require("firecrawl").operation_policies[operation]
    for key in keys:
        fields = {key: {"formats": ["markdown"]}}
        for configured, override in [(fields, {}), ({}, fields)]:
            with pytest.raises(provider_options.OptionError, match="Protected"):
                provider_options.prepare_options(policy, configured, override)


@pytest.mark.parametrize("provider", ["tavily", "parallel", "firecrawl", "open_websearch"])
@pytest.mark.parametrize("operation", ["search", "fetch"])
@pytest.mark.parametrize("field", ["webhook", "webhook_url", "callback", "callback_url", "actions"])
def test_rejects_out_of_band_actions(provider: str, operation: str, field: str) -> None:
    policy = build_default_registry().require(provider).operation_policies[operation]
    with pytest.raises(provider_options.OptionError, match="Protected"):
        provider_options.prepare_options(policy, {}, {field: "https://other.test/"})
