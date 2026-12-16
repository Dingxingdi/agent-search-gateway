import asyncio
import json
import logging
from pathlib import Path

import httpx
import pytest

from agent_search_gateway.config import resolve_web_provider_config
from agent_search_gateway.credential_pool import CredentialMember, CredentialPool
from agent_search_gateway.errors import ErrorCode, ExecutionFailure, ProtocolFailure
from agent_search_gateway.models import RetryPolicy
from agent_search_gateway.observability import (
    DiagnosticText,
    KeyValueFormatter,
    SecretRedactor,
    SecretValue,
)
from agent_search_gateway.provider_options import prepare_options
from agent_search_gateway.providers.contracts import KeywordSearchHit, URLFetchCandidate, WebAdapter
from agent_search_gateway.providers.defaults import build_default_registry
from agent_search_gateway.providers.http import HttpExecutor, HttpStatusFailure
from agent_search_gateway.providers.pooled import PooledWebProvider
from agent_search_gateway.providers.web.firecrawl import FirecrawlAdapter
from agent_search_gateway.url_normalization import normalize_url
from tests.support.academic_diagnostics import event_fields
from tests.support.http import RecordingJsonExecutor

_FIXTURES = Path(__file__).parents[2] / "fixtures/providers/firecrawl"


def _fixture(name: str) -> object:
    return json.loads((_FIXTURES / name).read_text(encoding="utf-8"))


async def test_concurrent_fetches_keep_independent_pdf_parser_decisions(
    caplog: pytest.LogCaptureFixture,
) -> None:
    policies = build_default_registry().require("firecrawl").operation_policies
    assert "fetch" in policies
    caplog.set_level(logging.DEBUG)
    first, second, plain = (f"https://example.com/{name}" for name in ("one", "two", "plain"))
    started = {url: asyncio.Event() for url in (first, second)}
    release = {url: asyncio.Event() for url in (first, second)}
    attempts: dict[str, list[dict[str, object]]] = {first: [], second: [], plain: []}
    page = {"metadata": {"contentType": "application/pdf"}, "markdown": "PDF text"}

    async def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        url = body["url"]
        attempts[url].append(body)
        if url != plain and len(attempts[url]) == 1:
            started[url].set()
            await release[url].wait()
            return httpx.Response(503, json={"success": False})
        return httpx.Response(200, json={"success": True, "data": page})

    configured = {"future": {"labels": ["base"]}}
    parsed = prepare_options(
        policies["fetch"], configured, {"parsers": ["pdf"], "future": {"labels": ["one"]}}
    )
    unparsed = prepare_options(policies["fetch"], configured, {"future": {"labels": ["two"]}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        adapter = FirecrawlAdapter(
            name="firecrawl",
            api_url="https://fire.example.test",
            secret=SecretValue("x"),
            http_executor=HttpExecutor(client, RetryPolicy(2, 0, 0, 5), provider_name="firecrawl"),
        )

        async def fetch_unparsed() -> None:
            with pytest.raises(ExecutionFailure, match="page body is empty") as caught:
                await adapter.fetch(normalize_url(second), effective_options=unparsed)
            assert caught.value.diagnostics["semantic_result"] == "empty"

        async with asyncio.timeout(5):
            async with asyncio.TaskGroup() as tasks:
                task = tasks.create_task(
                    adapter.fetch(normalize_url(first), effective_options=parsed)
                )
                await started[first].wait()
                other = tasks.create_task(fetch_unparsed())
                await started[second].wait()
                release[second].set()
                await other
                release[first].set()
            assert task.result() == URLFetchCandidate("PDF text", "PDF text")
            with pytest.raises(ExecutionFailure, match="page body is empty"):
                await adapter.fetch(normalize_url(plain))

    assert configured == {"future": {"labels": ["base"]}}
    for url, label, parsers in [(first, "one", ["pdf"]), (second, "two", [])]:
        expected = {"formats": ["markdown"], "parsers": parsers, "future": {"labels": [label]}}
        assert attempts[url] == [{"url": url, **expected}] * 2
        assert (parsed if url == first else unparsed).values == expected
    assert attempts[plain] == [{"url": plain, "formats": ["markdown"], "parsers": []}]
    diagnostics = event_fields(caplog.records, "provider_response_diagnostic")
    assert [fields["semantic_result"] for fields in diagnostics] == [
        "error",
        "empty",
        "error",
        "success",
        "empty",
    ]


@pytest.mark.parametrize(
    "options",
    [
        {},
        {
            "extra_body": {
                "search": {"limit": 25, "highlights": False},
                "fetch": {"formats": ["rawHtml", "markdown"], "parsers": ["image", "pdf"]},
            }
        },
    ],
)
def test_firecrawl_registry_factory_accepts_resolved_options(options: dict[str, object]) -> None:
    registry = build_default_registry()
    [provider] = resolve_web_provider_config(
        {
            "web_providers": {
                "firecrawl": {
                    "enable_search": True,
                    "credentials": [
                        {"api_key_env": "TEST_KEY", "api_url": "https://fire.example.test"}
                    ],
                    "use_proxy": False,
                    **options,
                }
            }
        },
        registry,
        {"TEST_KEY": "[REDACTED_SECRET]"},
    ).providers
    [member] = provider.credentials
    assert set(member.options) == {"api_url"}
    adapter = registry.require(provider.name).factory(
        name=provider.name,
        secret=member.api_key,
        http_executor=RecordingJsonExecutor([]),
        **member.options,
    )
    assert isinstance(adapter, FirecrawlAdapter)


@pytest.mark.parametrize("parsers", [[], ["image", "pdf"]])
async def test_firecrawl_resolved_options_snapshot_lists_before_factory(
    parsers: list[str],
) -> None:
    formats = ["rawHtml", "markdown"]
    original_parsers = tuple(parsers)
    table = {
        "enable_fetch": True,
        "credentials": [{"api_key_env": "TEST_KEY", "api_url": "https://fire.example.test"}],
        "extra_body": {"fetch": {"formats": formats, "parsers": parsers}},
    }
    registry = build_default_registry()
    [config] = resolve_web_provider_config(
        {"web_providers": {"firecrawl": table}}, registry, {"TEST_KEY": "[REDACTED_SECRET]"}
    ).providers
    assert formats == ["rawHtml", "markdown"]
    assert parsers == list(original_parsers)
    formats.clear()
    parsers[:] = ["pdf"] if not original_parsers else []
    executor = RecordingJsonExecutor([_fixture("scrape.json")])
    [member] = config.credentials
    adapter = registry.require(config.name).factory(
        name=config.name,
        secret=member.api_key,
        http_executor=executor,
        **member.options,
    )
    assert isinstance(adapter, FirecrawlAdapter)

    prepared = prepare_options(adapter.fetch_policy, config.extra_body["fetch"], {})
    await adapter.fetch(normalize_url("https://example.com/fire"), effective_options=prepared)

    [request] = executor.requests
    assert request.url.endswith("/v2/scrape")
    assert request.json_body == {
        "url": "https://example.com/fire",
        "formats": ["rawHtml", "markdown"],
        "parsers": list(original_parsers),
    }


@pytest.mark.parametrize("stage", ["search", "fetch"])
@pytest.mark.parametrize("pooled", [False, True])
async def test_firecrawl_private_failure_hides_reflected_fields(
    stage: str, pooled: bool, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    marker = "private-firecrawl-marker"
    response = {"success": False, "error": {"message": marker, "code": marker}}
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=response))
    ) as client:
        adapter = FirecrawlAdapter(
            name="firecrawl",
            api_url="https://fire.example.test",
            secret=SecretValue("x"),
            http_executor=HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="firecrawl"),
        )
        policies = build_default_registry().require("firecrawl").operation_policies
        assert stage in policies
        native: dict[str, object] = {"future": marker}
        provider: FirecrawlAdapter | PooledWebProvider = adapter
        if pooled:
            pool = CredentialPool[WebAdapter]("web", "firecrawl", [CredentialMember(adapter)])
            provider = PooledWebProvider(pool, policies=policies, extra_body={stage: native})
        options = None if pooled else prepare_options(policies[stage], {}, native)
        with pytest.raises(ExecutionFailure) as caught:
            if stage == "search":
                await provider.search("query", effective_options=options)
            else:
                target = normalize_url("https://example.com/")
                await provider.fetch(target, effective_options=options)
    assert caught.value.message == f"firecrawl/{stage}: provider reported failure"
    assert caught.value.diagnostics == {"category": "provider_response", "semantic_result": "error"}
    assert marker not in repr((vars(caught.value), [vars(record) for record in caplog.records]))


async def test_firecrawl_adapter_maps_v2_search_and_scrape_payloads() -> None:
    executor = RecordingJsonExecutor([_fixture("search.json"), _fixture("scrape.json")])
    adapter = FirecrawlAdapter(
        name="firecrawl",
        api_url="https://fire.example.test/v2",
        secret=SecretValue("x"),
        http_executor=executor,
    )
    hits = await adapter.search("query")
    assert hits == [
        KeywordSearchHit(
            "https://example.com/fire",
            "Firecrawl result",
            "Firecrawl snippet",
            "",
            "",
        )
    ]
    candidate = await adapter.fetch(normalize_url("https://example.com/fire"))
    assert candidate == URLFetchCandidate("<article>Fetched raw</article>", "Fetched markdown")

    search_request, fetch_request = executor.requests
    assert search_request.url == "https://fire.example.test/v2/search"
    assert fetch_request.url == "https://fire.example.test/v2/scrape"
    assert search_request.headers == {"Authorization": "Bearer x"}
    assert search_request.json_body == {
        "query": "query",
        "sources": ["web"],
        "limit": 10,
        "highlights": True,
    }
    assert fetch_request.json_body == {
        "url": "https://example.com/fire",
        "formats": ["markdown"],
        "parsers": [],
    }

    markdown_only = FirecrawlAdapter(
        name="firecrawl",
        api_url="https://fire.example.test",
        secret=SecretValue("x"),
        http_executor=RecordingJsonExecutor(
            [{"success": True, "data": {"markdown": "only markdown"}}]
        ),
    )
    assert await markdown_only.fetch(
        normalize_url("https://example.com/fire")
    ) == URLFetchCandidate("only markdown", "only markdown")

    bad = FirecrawlAdapter(
        name="firecrawl",
        api_url="https://fire.example.test",
        secret=SecretValue("x"),
        http_executor=RecordingJsonExecutor([{"success": False}]),
    )
    with pytest.raises(ExecutionFailure):
        await bad.search("query")


@pytest.mark.parametrize(
    "body_fields",
    [
        {},
        {"markdown": "Unexpected markdown", "rawHtml": "<main>Unexpected HTML</main>"},
        {"markdown": {"unexpected": "object"}},
        {"rawHtml": {"unexpected": "object"}},
        {"markdown": ["unexpected", "array"]},
        {"rawHtml": ["unexpected", "array"]},
    ],
    ids=[
        "metadata-only",
        "strings",
        "markdown-object",
        "html-object",
        "markdown-array",
        "html-array",
    ],
)
async def test_firecrawl_search_never_requests_or_maps_body(body_fields: dict[str, object]) -> None:
    executor = RecordingJsonExecutor(
        [
            {
                "success": True,
                "data": {
                    "web": [
                        {
                            "url": "https://example.com/fire",
                            "title": "Firecrawl result",
                            "description": "Firecrawl snippet",
                            **body_fields,
                        }
                    ]
                },
            }
        ]
    )
    adapter = FirecrawlAdapter(
        name="firecrawl",
        api_url="https://fire.example.test",
        secret=SecretValue("x"),
        http_executor=executor,
    )

    assert await adapter.search("query") == [
        KeywordSearchHit(
            "https://example.com/fire", "Firecrawl result", "Firecrawl snippet", "", ""
        )
    ]

    [request] = executor.requests
    assert request.method == "POST"
    assert request.url == "https://fire.example.test/v2/search"
    assert request.stage == "search"
    assert request.json_body == {
        "query": "query",
        "sources": ["web"],
        "limit": 10,
        "highlights": True,
    }
    assert "scrapeOptions" not in request.json_body


@pytest.mark.parametrize(
    ("search_limit", "search_highlights"),
    [(25, True), (10, False), (25, False)],
    ids=["limit-only", "highlights-only", "both"],
)
async def test_firecrawl_search_uses_custom_metadata_parameters(
    search_limit: int, search_highlights: bool
) -> None:
    executor = RecordingJsonExecutor([{"success": True, "data": {"web": []}}])
    adapter = FirecrawlAdapter(
        name="firecrawl",
        api_url="https://fire.example.test/v2",
        secret=SecretValue("x"),
        http_executor=executor,
    )
    options = prepare_options(
        adapter.search_policy, {}, {"limit": search_limit, "highlights": search_highlights}
    )

    assert await adapter.search("query", effective_options=options) == []

    [request] = executor.requests
    assert request.method == "POST"
    assert request.url == "https://fire.example.test/v2/search"
    assert request.json_body == {
        "query": "query",
        "sources": ["web"],
        "limit": search_limit,
        "highlights": search_highlights,
    }
    assert "scrapeOptions" not in request.json_body


async def test_firecrawl_search_failure_carries_selected_safe_diagnostics(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    payload = {
        "success": False,
        "error": {"code": "quota", "message": "quota exhausted", "body": "PRIVATE_ERROR_BODY"},
        "data": {"web": [{"markdown": "PRIVATE_MARKDOWN", "error": "PRIVATE_CONTENT_ERROR"}]},
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    ) as client:
        adapter = FirecrawlAdapter(
            name="firecrawl",
            api_url="https://fire.example.test",
            secret=SecretValue("x"),
            http_executor=HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="firecrawl"),
        )
        with pytest.raises(ExecutionFailure) as caught:
            await adapter.search("query")
    assert caught.value.message == "firecrawl/search: provider reported failure"
    message = caught.value.diagnostics.get("upstream_message")
    assert isinstance(message, DiagnosticText)
    assert message.text == "quota exhausted"
    diagnostics = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "provider_response_diagnostic"
    ]
    assert len(diagnostics) == 1
    assert diagnostics[0]["semantic_result"] == "error"
    formatter = KeyValueFormatter(SecretRedactor())
    rendered = "\n".join(formatter.format(record) for record in caplog.records)
    assert 'upstream_message="quota exhausted"' in rendered
    assert "upstream_code=quota" in rendered
    assert "PRIVATE_" not in rendered
    assert "event=provider_candidates_summary" not in rendered


@pytest.mark.parametrize(
    ("payload", "message", "semantic"),
    [
        (
            {
                "success": False,
                "error": {
                    "code": "blocked",
                    "message": "target blocked",
                    "body": "PRIVATE_ERROR_BODY",
                },
                "data": {"markdown": "PRIVATE_BODY"},
            },
            "provider reported failure",
            "error",
        ),
        (
            {
                "success": True,
                "data": {
                    "markdown": "PRIVATE_BODY",
                    "rawHtml": "PRIVATE_RAW",
                    "error": "PRIVATE_CONTENT_ERROR",
                },
            },
            None,
            "success",
        ),
        ({"success": True, "data": {}}, "page body is empty", "empty"),
        (
            {
                "success": True,
                "data": {
                    "metadata": {"contentType": "application/pdf"},
                    "markdown": "JVBERi0xLjQKJSVFT0YK",
                },
            },
            "page body is empty",
            "empty",
        ),
        (
            {"success": True, "data": {"rawBase64": "PRIVATE_BASE64"}},
            "page body is empty",
            "empty",
        ),
    ],
)
async def test_fetch_reports_safe_response_diagnostics(
    caplog: pytest.LogCaptureFixture, payload: object, message: str | None, semantic: str
) -> None:
    from tests.support.web_diagnostics import assert_json_fetch_diagnostics

    await assert_json_fetch_diagnostics(
        caplog,
        "firecrawl",
        lambda executor: FirecrawlAdapter(
            name="firecrawl",
            api_url="https://firecrawl.example.test",
            secret=SecretValue("PRIVATE_AUTH"),
            http_executor=executor,
        ),
        payload,
        message,
        semantic,
        check_provider_response_category=True,
    )
    if semantic == "empty":
        adapter = FirecrawlAdapter(
            name="firecrawl",
            api_url="https://fire.example.test",
            secret=SecretValue("x"),
            http_executor=RecordingJsonExecutor([payload]),
        )
        with pytest.raises(ExecutionFailure) as caught:
            await adapter.fetch(normalize_url("https://example.com/fire"))
        assert caught.value.message == "firecrawl/fetch: page body is empty"
        assert caught.value.diagnostics == {
            "semantic_result": "empty",
            "response_kind": "object",
        }
        diagnostics = [
            vars(record)["gateway_fields"]
            for record in caplog.records
            if getattr(record, "gateway_event", None) == "provider_response_diagnostic"
        ]
        assert diagnostics[0]["response_kind"] == "object"


@pytest.mark.parametrize(
    "formats",
    [("markdown",), ("rawHtml",), ("markdown", "rawHtml"), ("rawHtml", "markdown")],
)
@pytest.mark.parametrize("parsers", [(), ("pdf",), ("image",), ("pdf", "image")])
async def test_firecrawl_scrape_options_only_affect_fetch(
    formats: tuple[str, ...], parsers: tuple[str, ...]
) -> None:
    executor = RecordingJsonExecutor([_fixture("search.json"), _fixture("scrape.json")])
    adapter = FirecrawlAdapter(
        name="firecrawl",
        api_url="https://fire.example.test",
        secret=SecretValue("x"),
        http_executor=executor,
    )
    options = prepare_options(
        adapter.fetch_policy, {}, {"formats": list(formats), "parsers": list(parsers)}
    )

    hits = await adapter.search("query")
    assert all(hit.raw_content == hit.content == "" for hit in hits)
    assert await adapter.fetch(
        normalize_url("https://example.com/fire"), effective_options=options
    ) == URLFetchCandidate("<article>Fetched raw</article>", "Fetched markdown")

    search, fetch = executor.requests
    assert search.json_body == {
        "query": "query",
        "sources": ["web"],
        "limit": 10,
        "highlights": True,
    }
    assert fetch.json_body == {
        "url": "https://example.com/fire",
        "formats": list(formats),
        "parsers": list(parsers),
    }


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (
            {"markdown": "markdown", "metadata": {"contentType": "text/html; charset=utf-8"}},
            URLFetchCandidate("markdown", "markdown"),
        ),
        ({"rawHtml": "<main>raw</main>"}, URLFetchCandidate("<main>raw</main>", "")),
        (
            {"markdown": "markdown", "rawHtml": "<main>raw</main>"},
            URLFetchCandidate("<main>raw</main>", "markdown"),
        ),
    ],
    ids=["markdown-only", "rawHtml-only", "both"],
)
async def test_firecrawl_fetch_preserves_body_mapping(
    data: dict[str, object], expected: URLFetchCandidate
) -> None:
    executor = RecordingJsonExecutor([{"success": True, "data": data}])
    adapter = FirecrawlAdapter(
        name="firecrawl",
        api_url="https://fire.example.test",
        secret=SecretValue("x"),
        http_executor=executor,
    )
    assert await adapter.fetch(normalize_url("https://example.com/fire")) == expected
    assert len(executor.requests) == 1


async def test_firecrawl_fetch_accepts_parsed_pdf_markdown() -> None:
    page = {"metadata": {"contentType": "application/pdf"}, "markdown": "# Extracted PDF"}
    adapter = FirecrawlAdapter(
        name="firecrawl",
        api_url="https://fire.example.test",
        secret=SecretValue("x"),
        http_executor=RecordingJsonExecutor([{"success": True, "data": page}]),
    )
    options = prepare_options(adapter.fetch_policy, {}, {"parsers": ["pdf"]})
    candidate = await adapter.fetch(
        normalize_url("https://example.com/document"), effective_options=options
    )
    assert candidate == URLFetchCandidate("# Extracted PDF", "# Extracted PDF")


async def _invoke(adapter: FirecrawlAdapter, stage: str) -> object:
    if stage == "search":
        return await adapter.search("query")
    return await adapter.fetch(normalize_url("https://example.com/fire"))


@pytest.mark.parametrize("stage", ["search", "fetch"])
@pytest.mark.parametrize(
    ("case", "status", "attempts", "failure_type", "code"),
    [
        ("payment-required", 402, 1, HttpStatusFailure, ErrorCode.ALL_PROVIDERS_FAILED),
        ("server-error", 503, 3, HttpStatusFailure, ErrorCode.ALL_PROVIDERS_FAILED),
        ("invalid-json", 200, 1, ProtocolFailure, ErrorCode.PROTOCOL_ERROR),
        ("provider-failure", 200, 1, ExecutionFailure, ErrorCode.ALL_PROVIDERS_FAILED),
    ],
)
async def test_firecrawl_preserves_executor_failure_contracts(
    stage: str,
    case: str,
    status: int,
    attempts: int,
    failure_type: type[ExecutionFailure],
    code: ErrorCode,
) -> None:
    requests: list[httpx.Request] = []
    sleeps: list[float] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if case == "invalid-json":
            return httpx.Response(status, content=b"{")
        return httpx.Response(status, json={"success": False})

    async def sleep(delay: float) -> None:
        sleeps.append(delay)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        adapter = FirecrawlAdapter(
            name="firecrawl",
            api_url="https://fire.example.test",
            secret=SecretValue("x"),
            http_executor=HttpExecutor(
                client, RetryPolicy(3, 0, 0, 5), provider_name="firecrawl", sleep=sleep
            ),
        )
        with pytest.raises(failure_type) as caught:
            await _invoke(adapter, stage)

    assert type(caught.value) is failure_type
    assert caught.value.code is code
    assert len(requests) == attempts
    assert len(sleeps) == attempts - 1
    assert all(
        request.url.path == f"/v2/{'search' if stage == 'search' else 'scrape'}"
        for request in requests
    )
    if isinstance(caught.value, HttpStatusFailure):
        assert caught.value.status_code == status
    elif case == "provider-failure":
        assert caught.value.message == f"firecrawl/{stage}: provider reported failure"


@pytest.mark.parametrize("stage", ["search", "fetch"])
async def test_firecrawl_retry_after_is_handled_only_by_executor(stage: str) -> None:
    sends: list[float] = []
    sleeps: list[float] = []
    now = 0.0

    def respond(request: httpx.Request) -> httpx.Response:
        sends.append(now)
        if len(sends) == 1:
            return httpx.Response(429, headers={"Retry-After": "2"}, json={"success": False})
        return httpx.Response(
            200, json=_fixture("search.json" if stage == "search" else "scrape.json")
        )

    async def sleep(delay: float) -> None:
        nonlocal now
        sleeps.append(delay)
        now += delay

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        adapter = FirecrawlAdapter(
            name="firecrawl",
            api_url="https://fire.example.test",
            secret=SecretValue("x"),
            http_executor=HttpExecutor(
                client,
                RetryPolicy(3, 0, 0, 5),
                provider_name="firecrawl",
                sleep=sleep,
                monotonic=lambda: now,
            ),
        )
        result = await _invoke(adapter, stage)

    expected: object = (
        [
            KeywordSearchHit(
                "https://example.com/fire", "Firecrawl result", "Firecrawl snippet", "", ""
            )
        ]
        if stage == "search"
        else URLFetchCandidate("<article>Fetched raw</article>", "Fetched markdown")
    )
    assert result == expected
    assert sends == [0, 2]
    assert sleeps == [2]
