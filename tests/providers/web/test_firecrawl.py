import asyncio
import json
import logging
from base64 import b64encode, encodebytes
from pathlib import Path

import httpx
import pytest

from agent_search_gateway.contracts.execution import (
    KeywordSearchProvider,
    NativeAdapters,
    URLFetchProvider,
)
from agent_search_gateway.contracts.instances import AdapterKey, InstanceKey
from agent_search_gateway.contracts.options import prepare_options
from agent_search_gateway.contracts.results import KeywordSearchHit, URLFetchCandidate
from agent_search_gateway.credentials.pool import CredentialMember, CredentialPool
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ErrorCode, ExecutionFailure, ProtocolFailure
from agent_search_gateway.observability import (
    DiagnosticText,
    KeyValueFormatter,
    SecretRedactor,
    SecretValue,
)
from agent_search_gateway.providers.http import HttpExecutor, HttpStatusFailure
from agent_search_gateway.providers.native.firecrawl.scrape import FirecrawlScrape
from agent_search_gateway.providers.native.firecrawl.search import FirecrawlSearch
from agent_search_gateway.providers.native.pooled import PooledWebProvider
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.url_normalization import normalize_url
from tests.support.academic_diagnostics import event_fields
from tests.support.http import RecordingJsonExecutor
from tests.support.native_config import resolve_with_postprocessor

_FIXTURES = Path(__file__).parents[2] / "fixtures/providers/firecrawl"


def _fixture(name: str) -> object:
    return json.loads((_FIXTURES / name).read_text(encoding="utf-8"))


async def _scrape(payload: object, fields: dict[str, object] | None = None) -> URLFetchCandidate:
    url = normalize_url("https://example.com/document")

    def respond(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content) == {"url": str(url), **(fields or {})}
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        adapter = FirecrawlScrape(
            name="firecrawl",
            api_url="https://fire.example.test",
            secret=SecretValue("x"),
            http_executor=HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="firecrawl"),
        )
        options = prepare_options(adapter.fetch_policy, {}, fields) if fields is not None else None
        return await adapter.fetch(url, effective_options=options)


async def test_scrape_binding_preserves_pdf_and_target_rules() -> None:
    from agent_search_gateway.contracts.execution import KeywordSearchProvider, URLFetchProvider
    from agent_search_gateway.contracts.options import OptionError

    catalog = builtin_definitions()
    assert "firecrawl" in catalog
    endpoints = catalog["firecrawl"].endpoints
    scrape = endpoints["scrape"].bindings["fetch"]
    search = endpoints["search"].bindings["web"]
    assert scrape.policy is not None
    with pytest.raises(OptionError):
        prepare_options(scrape.policy, {}, {"url": "https://other.test/"})
    page = {"metadata": {"contentType": "application/pdf"}, "markdown": "PDF text"}
    executor = RecordingJsonExecutor(
        [{"success": True, "data": page}, {"success": True, "data": {"web": []}}]
    )
    connection = {
        "name": "firecrawl",
        "api_url": "https://fire.test/v2",
        "secret": SecretValue("test"),
        "http_executor": executor,
    }
    reader = scrape.factory(**connection)
    assert isinstance(reader, URLFetchProvider)
    assert not isinstance(reader, KeywordSearchProvider)
    target = normalize_url("https://example.com/document.pdf")
    options = prepare_options(scrape.policy, {"parsers": []}, {"parsers": ["pdf"]})
    assert await reader.fetch(target, effective_options=options) == URLFetchCandidate(
        "PDF text", "PDF text"
    )
    [request] = executor.requests
    assert request.url == "https://fire.test/v2/scrape"
    assert request.json_body == {"url": str(target), "parsers": ["pdf"]}

    finder = search.factory(**connection)
    assert isinstance(finder, KeywordSearchProvider)
    assert not isinstance(finder, URLFetchProvider)
    assert await finder.search("paper") == []
    assert len(executor.requests) == 2
    assert executor.requests[1].url == "https://fire.test/v2/search"
    assert executor.requests[1].json_body == {"query": "paper", "sources": ["web"]}


async def test_omitted_parsers_accept_extracted_pdf_without_sending_options(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    page = {"metadata": {"contentType": "Application/PDF; version=1.4"}, "markdown": "PDF text"}
    candidate = await _scrape({"success": True, "data": page})

    assert candidate == URLFetchCandidate("PDF text", "PDF text")
    [diagnostic] = event_fields(caplog.records, "provider_response_diagnostic")
    assert diagnostic["semantic_result"] == "success"


async def test_concurrent_fetches_keep_independent_pdf_parser_decisions(
    caplog: pytest.LogCaptureFixture,
) -> None:
    policy = builtin_definitions()["firecrawl"].endpoints["scrape"].bindings["fetch"].policy
    assert policy is not None
    caplog.set_level(logging.DEBUG)
    first, second, plain = (f"https://example.com/{name}" for name in ("one", "two", "plain"))
    started = {url: asyncio.Event() for url in (first, second)}
    release = {url: asyncio.Event() for url in (first, second)}
    attempts: dict[str, list[dict[str, object]]] = {first: [], second: [], plain: []}
    page = {"metadata": {"contentType": " Application/PDF ; version=1.4"}, "markdown": "PDF text"}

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
        policy, configured, {"parsers": ["pdf"], "future": {"labels": ["one"]}}
    )
    unparsed = prepare_options(policy, configured, {"parsers": [], "future": {"labels": ["two"]}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        adapter = FirecrawlScrape(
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
            assert await adapter.fetch(normalize_url(plain)) == task.result()

    assert configured == {"future": {"labels": ["base"]}}
    for url, label, parsers in [(first, "one", ["pdf"]), (second, "two", [])]:
        expected = {"parsers": parsers, "future": {"labels": [label]}}
        assert attempts[url] == [{"url": url, **expected}] * 2
        assert (parsed if url == first else unparsed).values == expected
    assert attempts[plain] == [{"url": plain}]
    diagnostics = event_fields(caplog.records, "provider_response_diagnostic")
    assert [fields["semantic_result"] for fields in diagnostics] == [
        "error",
        "empty",
        "error",
        "success",
        "success",
    ]


@pytest.mark.parametrize(
    "options",
    [
        {
            "instances": [
                {"name": "search", "interface": "web", "endpoint": "search", "enabled": True}
            ]
        },
        {
            "instances": [
                {
                    "name": "search",
                    "interface": "web",
                    "endpoint": "search",
                    "enabled": True,
                    "extra_body": {"limit": 25, "highlights": False},
                },
                {
                    "name": "scrape",
                    "interface": "fetch",
                    "endpoint": "scrape",
                    "enabled": False,
                    "extra_body": {"formats": ["rawHtml", "markdown"], "parsers": ["image", "pdf"]},
                },
            ],
        },
    ],
)
def test_firecrawl_registry_factory_accepts_resolved_options(options: dict[str, object]) -> None:
    registry = builtin_definitions()
    [provider, _] = resolve_with_postprocessor(
        {
            "providers": {
                "firecrawl": {
                    "credentials": [
                        {"api_key_env": "TEST_KEY", "api_url": "https://fire.example.test"}
                    ],
                    "use_proxy": False,
                    **options,
                }
            }
        },
        {"TEST_KEY": "fixture"},
        catalog=registry,
    ).providers
    [member] = provider.http_credentials
    assert set(member.options) == {"api_url"}
    adapter = (
        registry[provider.name]
        .endpoints["search"]
        .bindings["web"]
        .factory(
            name=provider.name,
            secret=member.api_key,
            http_executor=RecordingJsonExecutor([]),
            **member.options,
        )
    )
    assert isinstance(adapter, FirecrawlSearch)


@pytest.mark.parametrize("parsers", [[], ["image", "pdf"]])
async def test_firecrawl_resolved_options_snapshot_lists_before_factory(
    parsers: list[str],
) -> None:
    formats = ["rawHtml", "markdown"]
    original_parsers = tuple(parsers)
    table = {
        "credentials": [{"api_key_env": "TEST_KEY", "api_url": "https://fire.example.test"}],
        "instances": [
            {
                "name": "scrape",
                "interface": "fetch",
                "endpoint": "scrape",
                "enabled": True,
                "extra_body": {"formats": formats, "parsers": parsers},
            }
        ],
    }
    registry = builtin_definitions()
    [config, _] = resolve_with_postprocessor(
        {"providers": {"firecrawl": table}}, {"TEST_KEY": "fixture"}, catalog=registry
    ).providers
    assert formats == ["rawHtml", "markdown"]
    assert parsers == list(original_parsers)
    formats.clear()
    parsers[:] = ["pdf"] if not original_parsers else []
    executor = RecordingJsonExecutor([_fixture("scrape.json")])
    [member] = config.http_credentials
    adapter = (
        registry[config.name]
        .endpoints["scrape"]
        .bindings["fetch"]
        .factory(
            name=config.name,
            secret=member.api_key,
            http_executor=executor,
            **member.options,
        )
    )
    assert isinstance(adapter, FirecrawlScrape)

    prepared = prepare_options(adapter.fetch_policy, config.instances[0].defaults, {})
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
        adapter_key: AdapterKey = ("search", "web") if stage == "search" else ("scrape", "fetch")
        endpoint, interface = adapter_key
        binding = builtin_definitions()["firecrawl"].endpoints[endpoint].bindings[interface]
        adapter = binding.factory(
            name="firecrawl",
            api_url="https://fire.example.test",
            secret=SecretValue("x"),
            http_executor=HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="firecrawl"),
        )
        assert isinstance(adapter, FirecrawlSearch | FirecrawlScrape)
        assert binding.policy is not None
        native: dict[str, object] = {"future": marker}
        provider: FirecrawlSearch | FirecrawlScrape | PooledWebProvider = adapter
        if pooled:
            pool = CredentialPool[NativeAdapters](
                "web", "firecrawl", [CredentialMember(NativeAdapters({adapter_key: adapter}))]
            )
            provider = PooledWebProvider(
                pool,
                key=InstanceKey("firecrawl", endpoint),
                adapter_key=adapter_key,
                policies={stage: binding.policy},
                extra_body={stage: native},
            )
        options = None if pooled else prepare_options(binding.policy, {}, native)
        with pytest.raises(ExecutionFailure) as caught:
            if stage == "search":
                assert isinstance(provider, KeywordSearchProvider)
                await provider.search("query", effective_options=options)
            else:
                target = normalize_url("https://example.com/")
                assert isinstance(provider, URLFetchProvider)
                await provider.fetch(target, effective_options=options)
    assert caught.value.message == f"firecrawl/{stage}: provider reported failure"
    assert caught.value.diagnostics == {"category": "provider_response", "semantic_result": "error"}
    assert marker not in repr((vars(caught.value), [vars(record) for record in caplog.records]))


async def test_firecrawl_adapter_maps_v2_search_and_scrape_payloads() -> None:
    executor = RecordingJsonExecutor([_fixture("search.json"), _fixture("scrape.json")])
    web = FirecrawlSearch(
        name="firecrawl",
        api_url="https://fire.example.test/v2",
        secret=SecretValue("x"),
        http_executor=executor,
    )
    reader = FirecrawlScrape(
        name="firecrawl",
        api_url="https://fire.example.test/v2",
        secret=SecretValue("x"),
        http_executor=executor,
    )
    hits = await web.search("query")
    assert hits == [
        KeywordSearchHit(
            "https://example.com/fire",
            "Firecrawl result",
            "Firecrawl snippet",
            "",
            "",
        )
    ]
    candidate = await reader.fetch(normalize_url("https://example.com/fire"))
    assert candidate == URLFetchCandidate("<article>Fetched raw</article>", "Fetched markdown")

    search_request, fetch_request = executor.requests
    assert search_request.url == "https://fire.example.test/v2/search"
    assert fetch_request.url == "https://fire.example.test/v2/scrape"
    assert search_request.headers == {"Authorization": "Bearer x"}
    assert search_request.json_body == {
        "query": "query",
        "sources": ["web"],
    }
    assert fetch_request.json_body == {"url": "https://example.com/fire"}

    markdown_only = FirecrawlScrape(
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

    bad = FirecrawlSearch(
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
    adapter = FirecrawlSearch(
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
    }
    assert "scrapeOptions" not in request.json_body


@pytest.mark.parametrize(
    "fields",
    [
        {"limit": 1},
        {"limit": 100},
        {"highlights": False},
        {"limit": 25, "highlights": True},
        {"limit": 10, "highlights": False},
        {"limit": 25, "highlights": False},
    ],
)
async def test_firecrawl_search_uses_custom_metadata_parameters(fields: dict[str, object]) -> None:
    executor = RecordingJsonExecutor([{"success": True, "data": {"web": []}}])
    adapter = FirecrawlSearch(
        name="firecrawl",
        api_url="https://fire.example.test/v2",
        secret=SecretValue("x"),
        http_executor=executor,
    )
    options = prepare_options(adapter.search_policy, {}, fields)

    assert await adapter.search("query", effective_options=options) == []

    [request] = executor.requests
    assert request.method == "POST"
    assert request.url == "https://fire.example.test/v2/search"
    assert request.json_body == {
        "query": "query",
        "sources": ["web"],
        **fields,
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
        adapter = FirecrawlSearch(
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
        lambda executor: FirecrawlScrape(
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
        adapter = FirecrawlScrape(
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
    [None, ("markdown",), ("rawHtml",), ("markdown", "rawHtml"), ("rawHtml", "markdown")],
)
@pytest.mark.parametrize("parsers", [None, (), ("pdf",), ("image",), ("pdf", "image")])
async def test_firecrawl_scrape_options_only_affect_fetch(
    formats: tuple[str, ...] | None, parsers: tuple[str, ...] | None
) -> None:
    executor = RecordingJsonExecutor([_fixture("search.json"), _fixture("scrape.json")])
    web = FirecrawlSearch(
        name="firecrawl",
        api_url="https://fire.example.test",
        secret=SecretValue("x"),
        http_executor=executor,
    )
    reader = FirecrawlScrape(
        name="firecrawl",
        api_url="https://fire.example.test",
        secret=SecretValue("x"),
        http_executor=executor,
    )
    fields = {}
    if formats is not None:
        fields["formats"] = list(formats)
    if parsers is not None:
        fields["parsers"] = list(parsers)
    options = prepare_options(reader.fetch_policy, {}, fields)

    hits = await web.search("query")
    assert all(hit.raw_content == hit.content == "" for hit in hits)
    assert await reader.fetch(
        normalize_url("https://example.com/fire"), effective_options=options
    ) == URLFetchCandidate("<article>Fetched raw</article>", "Fetched markdown")

    search, fetch = executor.requests
    assert search.json_body == {
        "query": "query",
        "sources": ["web"],
    }
    assert fetch.json_body == {
        "url": "https://example.com/fire",
        **fields,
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
    adapter = FirecrawlScrape(
        name="firecrawl",
        api_url="https://fire.example.test",
        secret=SecretValue("x"),
        http_executor=executor,
    )
    assert await adapter.fetch(normalize_url("https://example.com/fire")) == expected
    assert len(executor.requests) == 1


@pytest.mark.parametrize("parsers", [["pdf"], ["image", "pdf"]])
async def test_firecrawl_fetch_accepts_parsed_pdf_markdown(parsers: list[str]) -> None:
    page = {"metadata": {"contentType": "application/pdf"}, "markdown": "# Extracted PDF"}
    adapter = FirecrawlScrape(
        name="firecrawl",
        api_url="https://fire.example.test",
        secret=SecretValue("x"),
        http_executor=RecordingJsonExecutor([{"success": True, "data": page}]),
    )
    options = prepare_options(adapter.fetch_policy, {}, {"parsers": parsers})
    candidate = await adapter.fetch(
        normalize_url("https://example.com/document"), effective_options=options
    )
    assert candidate == URLFetchCandidate("# Extracted PDF", "# Extracted PDF")


@pytest.mark.parametrize(
    "body", ["Article about %PDF-1.7 and JVBERi0", "data:application/pdf;base64,QUJD"]
)
async def test_firecrawl_preserves_text_without_a_leading_pdf_signature(body: str) -> None:
    page = {"markdown": body, "metadata": {"contentType": "application/pdf"}}
    assert await _scrape({"success": True, "data": page}, {}) == URLFetchCandidate(body, body)


@pytest.mark.parametrize(
    "body",
    [
        "%PDF- is the magic number for a PDF.",
        "%PDF-1.7 starts the header of a version 1.7 file.",
        "%PDF-1.7\nThis is an article about PDF headers.",
        "%PDF-1.7\nThis tutorial explains the declaration below.\n1 0 obj\n<<>>\nendobj",
        "%PDF-1.7\n1 0 obj is the declaration for the first object.",
        "%PDF-1.7\n1 0 obj\nThis article explains both lines.",
        "%PDF-1.7\n% A note\nThe final marker looks like this.\n%%EOF",
        "%PDF-1.7\n%%EOF is the final marker.",
        "%PDF-1.7\nbinary-comment is a term used below.",
        "%PDF-1.7\n%%EOF\nThese two lines illustrate a header and an end marker.",
        b64encode(b"%PDF-1.7\nThe final marker looks like this.\n%%EOF").decode("ascii"),
        "\ufeff%PDF-1.7\r\n\r\nAn example of a header on its own line.",
        b64encode(b"%PDF-1.7\n").decode("ascii"),
        b64encode(b"%PDF-1.7\nThis is an article.").decode("ascii"),
        "JVBERi0 is the Base64 prefix of a PDF.",
        "JVBERi0xLjQKJSVFT0YK is an encoded example.",
    ],
)
async def test_firecrawl_preserves_articles_opening_with_a_pdf_marker(body: str) -> None:
    page = {"markdown": body, "metadata": {"contentType": "text/html"}}
    assert await _scrape({"success": True, "data": page}, {}) == URLFetchCandidate(body, body)


@pytest.mark.parametrize("field", ["markdown", "rawHtml"])
@pytest.mark.parametrize("encoded", [False, True], ids=["raw", "base64"])
@pytest.mark.parametrize(
    "example",
    [
        "PDF-1.7 uses this declaration.",
        "1.7.0 is a version, not a number.",
        "2 examples follow.",
        "true is a boolean.",
        "# Understanding objects",
        "<<\nThis line introduces a dictionary.",
        "<< /Type /Catalog >>\nThis is a dictionary literal.",
        "[1 2] is an array.",
        "(a string) is a literal.",
        "/Name is a name.",
        "<< /Type /Catalog >>\nendobj\nThe example above is a catalog.",
        "stream is a keyword only after a dictionary.",
        "<< /Length 4 >> stream is followed by data.",
        "<html>This is a page.</html>",
        "an_identifier_with_more_than_thirty_two_characters is not a number.",
        "endobj",
        "<< Here is how a dictionary is written >>\nendobj",
        "<< /Name /X >\nendobj",
        "123\nendobj\n2 more examples follow.",
        "1" * 32 + "letters\nendobj",
        "[1 2 The array has two entries.]\nendobj",
        "[1 << /Type /Catalog\nExplanation in a nested dictionary.\n>>]\nendobj",
        "<< /Type /Catalog\nThis line explains the dictionary.\n>>\nendobj",
        "<< /Type /Catalog /Missing >>\nendobj",
        "<< /Type /Catalog\nThis describes a stream.\n>>\nstream\nabc\nendstream\nendobj",
        "<< /Length 3 >>\nstream\nA tutorial about stream contents.",
        "<< /Length 3 >>\nstream\nabc\nendstream\n% a comment\nendobj is the final keyword.",
        "<< /Length 3 >>\nstream\nabc\nendstream\n% a comment containing endobj",
        "<< /Length 3 >>\nstream\nabc\nendstream\n% endobj\nThe example ends here.",
        "<< /Length 3 >>\nstream\nabc\nendstream\nendobj\nThe previous example has three bytes.",
        "2 0 Reference is a phrase.\nendobj",
        "[2 0 R is a reference]\nendobj",
    ],
)
async def test_firecrawl_preserves_pdf_tutorials(field: str, encoded: bool, example: str) -> None:
    article = "%PDF-1.7\n1 0 obj\n" + example
    value = b64encode(article.encode("ascii")).decode("ascii") if encoded else article
    page = {
        "markdown": "Article",
        "rawHtml": "<p>Article</p>",
        "metadata": {"contentType": "text/html"},
        field: value,
    }
    candidate = await _scrape({"success": True, "data": page})
    assert candidate == URLFetchCandidate(
        value if field == "rawHtml" else "<p>Article</p>",
        value if field == "markdown" else "Article",
    )


@pytest.mark.parametrize("field", ["markdown", "rawHtml"])
@pytest.mark.parametrize("encoded", [False, True], ids=["raw", "base64"])
@pytest.mark.parametrize(
    "operand",
    [
        "2 0 R",
        "2 % intervening comment\n0 R",
        "false",
        "true",
        "null",
        "+17",
        "-.25",
        "12.",
        "(literal % text with (nested) parentheses)",
        "<CA FE 0>",
        "/A#20Name",
        "/endobj",
        "/",
        "/Name" + "x" * 128,
        "<" + "AF" * 1100 + ">",
        r"(percent % and escaped \(parenthesis\))",
        "[1 0 R /Foo (abc)]",
        "[1 2 3 4 5.5 true false null [] <<>>]",
        "<< /Kids [1 0 R 2 0 R] /Info << /Hex <DEADBEEF> /Flag true >> >>",
        "<< /Long <" + "1234567890" * 100 + "> >>",
        "<< /Length 2 0 R >>\nstream\nabc\nendstream",
        "<< /Length 5 >>\r\nstream\r\na%()b\r\nendstream",
        "<<>>",
        "<< /Sub << /Key (x) >> /Key [ /X /Y ] >>",
        "<< /Key (percent % and /endobj) >>",
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Length 3 >>\nstream\nabc\nendstream",
    ],
)
async def test_firecrawl_rejects_pdf_object_values(field: str, encoded: bool, operand: str) -> None:
    document = "%PDF-1.7\n1 0 obj\n" + operand + "\nendobj\n%%EOF"
    value = b64encode(document.encode("ascii")).decode("ascii") if encoded else document
    with pytest.raises(ExecutionFailure, match="page body is empty"):
        await _scrape({"success": True, "data": {field: value}})


@pytest.mark.parametrize("field", ["markdown", "rawHtml"])
@pytest.mark.parametrize(
    "media_type", ["Text/HTML; charset=UTF-8", "text/plain", "application/xhtml+xml"]
)
async def test_firecrawl_preserves_a_literal_header_on_a_text_page(
    field: str, media_type: str
) -> None:
    page = {
        "metadata": {"contentType": media_type},
        "markdown": "Article",
        "rawHtml": "<p>Article</p>",
        field: "%PDF-1.7",
    }
    candidate = await _scrape({"success": True, "data": page})
    assert candidate.raw_content == page["rawHtml"]
    assert candidate.content == page["markdown"]
    page[field] = "%PDF-1.7\n1 0 obj\ntrue\nendobj\n%%EOF"
    with pytest.raises(ExecutionFailure, match="page body is empty"):
        await _scrape({"success": True, "data": page})


@pytest.mark.parametrize("field", ["markdown", "rawHtml"])
@pytest.mark.parametrize("encoded", [False, True], ids=["raw", "base64"])
@pytest.mark.parametrize(
    "ending",
    [
        "endstream\nendobj\n%%EOF\x00\t\n",
        "endstream\n%comment\nendobj\n%%EOF",
        "endstream%comment\rendobj%other comment\r%%EOF\r\n\x00",
        "endstream\x00endobj\x00%%EOF\x00",
        "endstream\n%comment\nendobj",
        "endstream\nendobj\nstartxref\n%comment\n42\n%%EOF\x00",
    ],
)
async def test_firecrawl_pdf_stream_end_ignores_comments_and_whitespace(
    field: str, encoded: bool, ending: str
) -> None:
    document = "%PDF-1.7\n1 0 obj\n<< /Length 3 >>\nstream\nabc\n" + ending
    value = b64encode(document.encode("ascii")).decode("ascii") if encoded else document
    with pytest.raises(ExecutionFailure, match="page body is empty"):
        await _scrape({"success": True, "data": {field: value}})


async def test_firecrawl_trims_pdf_whitespace_around_encoded_stream() -> None:
    document = b"%PDF-1.7\n1 0 obj\n<< /Length 3 >>\nstream\nabc\nendstream\nendobj\n%%EOF"
    value = "\x00\t" + b64encode(document).decode("ascii") + "\n\x00"
    with pytest.raises(ExecutionFailure, match="page body is empty"):
        await _scrape({"success": True, "data": {"markdown": value}})


@pytest.mark.parametrize("indexed", [False, True], ids=["fragment", "indexed"])
@pytest.mark.parametrize("length", [4095, 4096, 4097])
@pytest.mark.parametrize("wrapped", [False, True])
async def test_firecrawl_checks_long_unpadded_stream_ending(
    indexed: bool, length: int, wrapped: bool
) -> None:
    start = f"%PDF-1.7\n1 0 obj\n<< /Length {length} >>\nstream\n".encode("ascii")
    document = start + b"x" * length + b"\nendstream\nendobj\n"
    if indexed:
        offset = len(document)
        document += b"xref\n0 2\n0000000000 65535 f \n0000000009 00000 n \ntrailer\n<< /Size 2 >>\n"
        document += f"startxref\n{offset}\n".encode("ascii")
    document += b"%%EOF"
    encode = encodebytes if wrapped else b64encode
    value = encode(document).decode("ascii").rstrip().rstrip("=")
    page = {"markdown": "data:application/pdf;base64," + value}
    with pytest.raises(ExecutionFailure, match="page body is empty"):
        await _scrape({"success": True, "data": page})


@pytest.mark.parametrize("field", ["markdown", "rawHtml"])
@pytest.mark.parametrize("encoded", [False, True], ids=["raw", "base64"])
@pytest.mark.parametrize(
    "opening",
    [
        pytest.param("%comment\n" * 128 + "1 0 obj", id="comment-block"),
        pytest.param("%" + "a" * 6000 + "\r1 0 obj", id="long-comment"),
        pytest.param("1\n0\r\nobj", id="split-object"),
        pytest.param("1% number\n0\fobj", id="comment-between-tokens"),
        pytest.param("1%\xe2\xe3\xcf\xd3 note\n0 obj", id="binary-comment-between-tokens"),
        pytest.param("%note\r" * 256 + "1\x000\tobj", id="null-separator"),
    ],
)
async def test_firecrawl_detects_first_pdf_object_after_comments(
    field: str, encoded: bool, opening: str
) -> None:
    document = "%PDF-1.7\n" + opening + "\n<< /Type /Catalog >>\nendobj\n" + " " * 2048 + "%%EOF"
    value = encodebytes(document.encode("latin-1")).decode("ascii") if encoded else document
    page = {"markdown": "Article", "rawHtml": "<p>Article</p>", field: value}
    with pytest.raises(ExecutionFailure, match="page body is empty"):
        await _scrape({"success": True, "data": page})


@pytest.mark.parametrize("field", ["markdown", "rawHtml"])
@pytest.mark.parametrize(
    "signature",
    [
        "%PDF-1.4\n%%EOF",
        "%PDF-1.7\r\n%comment\r\n1 0 obj\n<< /Type /Catalog >>\nendobj",
        "%PDF-2.0\n%\xe2\xe3\xcf\xd3\n",
        b64encode(b"%PDF-1.7\n1 0 obj\n<< /Type /Catalog >>\nendobj").decode("ascii"),
        pytest.param(
            encodebytes(
                b"%PDF-1.7\n1 0 obj\n<< /Length 4096 >>\nstream\n"
                + b"a" * 4096
                + b"\nendstream\nendobj\n%%EOF"
            ).decode("ascii"),
            id="long-wrapped-base64",
        ),
        "JVBERi0xLjQKJSVFT0YK",
        "\ufeff%PDF-1.7",
        "DaTa:Application/PDF;BaSe64,JVBERi0xLjcK",
        pytest.param(" " * 128 + "%PDF-1.7", id="long-leading-whitespace"),
        pytest.param(
            "data:application/pdf;name=" + "a" * 110 + ".pdf;base64,JVBERi0xLjcK",
            id="long-data-uri-header",
        ),
    ],
)
@pytest.mark.parametrize("fields", [{}, {"parsers": ["pdf"]}])
async def test_firecrawl_rejects_pdf_bytes_even_with_another_usable_field(
    field: str, signature: str, fields: dict[str, object], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    page = {"markdown": "Article", "rawHtml": "<p>Article</p>", field: f" \n{signature}"}
    with pytest.raises(ExecutionFailure, match="page body is empty") as caught:
        await _scrape({"success": True, "data": page}, fields)
    assert caught.value.diagnostics == {"semantic_result": "empty", "response_kind": "object"}
    [diagnostic] = event_fields(caplog.records, "provider_response_diagnostic")
    assert diagnostic["semantic_result"] == "empty"
    assert signature not in repr(diagnostic)


@pytest.mark.parametrize(
    ("payload", "message", "semantic"),
    [
        ([], "response must be an object", "error"),
        ({"success": True, "data": []}, "data must be an object", "error"),
        ({"success": True, "data": {"markdown": []}}, "markdown must be a string", "error"),
        ({"success": True, "data": {"rawHtml": "  "}}, "page body is empty", "empty"),
        (
            {
                "success": True,
                "data": {
                    "metadata": {"contentType": " Application/PDF ; version=1.4"},
                    "markdown": "PDF text",
                },
            },
            "page body is empty",
            "empty",
        ),
    ],
)
async def test_image_only_fetch_classifies_invalid_responses(
    payload: object, message: str, semantic: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    with pytest.raises(ExecutionFailure, match=message):
        await _scrape(payload, {"parsers": ["image"]})
    [diagnostic] = event_fields(caplog.records, "provider_response_diagnostic")
    assert diagnostic["semantic_result"] == semantic


async def _invoke(adapter: FirecrawlSearch | FirecrawlScrape, stage: str) -> object:
    if stage == "search":
        assert isinstance(adapter, FirecrawlSearch)
        return await adapter.search("query")
    assert isinstance(adapter, FirecrawlScrape)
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
        adapter = (FirecrawlSearch if stage == "search" else FirecrawlScrape)(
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
        adapter = (FirecrawlSearch if stage == "search" else FirecrawlScrape)(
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
