import json
import logging
from pathlib import Path

import httpx
import pytest

from agent_search_gateway.contracts.execution import NativeAdapters
from agent_search_gateway.contracts.inputs import SearchInputs
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.options import OptionError, prepare_options
from agent_search_gateway.contracts.results import KeywordSearchHit, URLFetchCandidate
from agent_search_gateway.credentials.pool import CredentialMember, CredentialPool
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ConfigFailure, ExecutionFailure
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.native.parallel.extract import ParallelExtract
from agent_search_gateway.providers.native.parallel.search import ParallelSearch
from agent_search_gateway.providers.native.pooled import PooledWebProvider
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.url_normalization import normalize_url
from tests.support.http import RecordingJsonExecutor
from tests.support.native_config import resolve_with_postprocessor

_FIXTURES = Path(__file__).parents[2] / "fixtures/providers/parallel"


def _fixture(name: str) -> object:
    return json.loads((_FIXTURES / name).read_text(encoding="utf-8"))


def test_parallel_requires_terms_after_option_validation() -> None:
    registration = builtin_definitions()["parallel"].endpoints["search"].bindings["web"]
    assert registration.policy is not None
    provider = PooledWebProvider(
        CredentialPool[NativeAdapters]("web", "parallel", []),
        key=InstanceKey("parallel", "search"),
        adapter_key=("search", "web"),
        policies={"search": registration.policy},
        bind_search=registration.bind_search,
    )
    question = SearchInputs(None, "question?")
    with pytest.raises(OptionError, match="mode"):
        provider.prepare_search_options({"mode": "invalid"})
    with pytest.raises(OptionError, match="fetch_policy"):
        provider.prepare_search_options({"advanced_settings": {"fetch_policy": []}})
    assert provider.bind_prepared_search(question, provider.prepare_search_options(None)) is None


@pytest.mark.parametrize(
    ("question", "configured", "override", "expected"),
    [
        pytest.param(None, {}, {}, {}, id="terms"),
        pytest.param("graph", {}, {}, {}, id="identical"),
        pytest.param("问" * 5000, {}, {}, {"objective": "问" * 5000}, id="limit"),
        pytest.param("问" * 5001, {}, {}, {}, id="over"),
        pytest.param("why?", {"objective": "old"}, {}, {"objective": "old"}, id="configured"),
        pytest.param(
            "why?", {"objective": "old"}, {"objective": None}, {"objective": None}, id="null"
        ),
        pytest.param(
            "why?", {}, {"objective": "x" * 5001}, {"objective": "x" * 5001}, id="explicit"
        ),
    ],
)
async def test_parallel_preserves_primary_and_explicit_objective(
    question: str | None,
    configured: dict[str, object],
    override: dict[str, object],
    expected: dict[str, object],
) -> None:
    endpoint = builtin_definitions()["parallel"].endpoints["search"].bindings["web"]
    assert endpoint.policy is not None and endpoint.bind_search is not None
    executor = RecordingJsonExecutor([{"results": []}])
    adapter = ParallelSearch(
        name="parallel",
        api_url="https://parallel.example.test/",
        secret=SecretValue("x"),
        http_executor=executor,
    )
    provider = PooledWebProvider(
        CredentialPool[NativeAdapters](
            "web", "parallel", [CredentialMember(NativeAdapters({("search", "web"): adapter}))]
        ),
        key=InstanceKey("parallel", "search"),
        adapter_key=("search", "web"),
        policies={"search": endpoint.policy},
        extra_body={"search": {"mode": "fast", **configured}},
        bind_search=endpoint.bind_search,
    )
    binding = provider.bind_prepared_search(
        SearchInputs("graph", question), provider.prepare_search_options(override)
    )
    assert binding is not None and binding.options is not None
    assert binding.options.values == {"mode": "fast", **configured, **override}
    expected_goal = None if configured or override else expected.get("objective")
    assert binding.options.goal == expected_goal
    await provider.search(binding.query, effective_options=binding.options)
    [request] = executor.requests
    assert request.json_body == {"search_queries": ["graph"], "mode": "fast", **expected}


async def test_parallel_search_builds_minimal_v1_request_and_maps_excerpts() -> None:
    executor = RecordingJsonExecutor([_fixture("search.json")])
    adapter = ParallelSearch(
        name="parallel",
        api_url="https://parallel.example.test/",
        secret=SecretValue("x"),
        http_executor=executor,
    )

    hits = await adapter.search("hello world")

    assert hits == [
        KeywordSearchHit(
            url="https://example.com/parallel",
            title="Parallel result",
            snippet="First relevant excerpt.\n\nSecond relevant excerpt.",
            raw_content="",
            content="",
        )
    ]
    [request] = executor.requests
    assert request.method == "POST"
    assert request.url == "https://parallel.example.test/v1/search"
    assert request.stage == "search"
    assert request.headers == {"x-api-key": "x"}
    assert request.json_body == {"search_queries": ["hello world"]}
    assert isinstance(request.json_body, dict)
    assert "objective" not in request.json_body
    assert "mode" not in request.json_body
    assert "max_results" not in request.json_body
    assert "session_id" not in request.json_body
    assert "advanced_settings" not in request.json_body


@pytest.mark.parametrize("mode", ["turbo", "fast", "basic", "advanced"])
async def test_parallel_search_includes_configured_mode(mode: str) -> None:
    executor = RecordingJsonExecutor([{"results": []}])
    adapter = ParallelSearch(
        name="parallel",
        api_url="https://parallel.example.test/",
        secret=SecretValue("x"),
        http_executor=executor,
    )
    fields = {"mode": mode}
    table = {
        "instances": [
            {
                "name": "search",
                "interface": "web",
                "endpoint": "search",
                "enabled": True,
                "extra_body": fields,
            }
        ],
        "credentials": [{"api_key_env": "KEY", "api_url": "https://parallel.test"}],
    }
    resolved = resolve_with_postprocessor({"providers": {"parallel": table}}, {"KEY": "fixture"})
    assert resolved.providers[0].instances[0].defaults == fields
    options = prepare_options(adapter.search_policy, {}, fields)
    await adapter.search("hello world", effective_options=options)

    [request] = executor.requests
    assert request.json_body == {"search_queries": ["hello world"], "mode": mode}


async def test_parallel_search_omits_mode_when_not_configured() -> None:
    executor = RecordingJsonExecutor([{"results": []}])
    adapter = ParallelSearch(
        name="parallel",
        api_url="https://parallel.example.test/",
        secret=SecretValue("x"),
        http_executor=executor,
    )

    await adapter.search("hello world")

    [request] = executor.requests
    assert request.json_body == {"search_queries": ["hello world"]}


@pytest.mark.parametrize(
    "policy",
    [
        {"max_age_seconds": 3600},
        {"timeout_seconds": 15},
        {"disable_cache_fallback": False},
        {},
    ],
)
async def test_parallel_search_maps_partial_search_fetch_policy(
    policy: dict[str, object],
) -> None:
    executor = RecordingJsonExecutor([{"results": []}])
    adapter = ParallelSearch(
        name="parallel",
        api_url="https://parallel.example.test/",
        secret=SecretValue("x"),
        http_executor=executor,
    )
    options = prepare_options(
        adapter.search_policy, {"advanced_settings": {"fetch_policy": policy}}, {}
    )
    await adapter.search("hello world", effective_options=options)

    [request] = executor.requests
    assert request.json_body == {
        "search_queries": ["hello world"],
        "advanced_settings": {"fetch_policy": policy},
    }


@pytest.mark.parametrize(
    "malformed",
    [
        1,
        {"title": "missing URL", "excerpts": []},
        {"url": 1, "title": "bad URL", "excerpts": []},
        {"url": "", "title": "empty URL", "excerpts": []},
        {"url": "https://example.com/bad", "title": 1, "excerpts": []},
        {"url": "https://example.com/bad", "title": "missing excerpts"},
        {"url": "https://example.com/bad", "title": "bad excerpts", "excerpts": "x"},
        {
            "url": "https://example.com/bad",
            "title": "bad excerpt element",
            "excerpts": ["ok", 1],
        },
    ],
)
async def test_parallel_search_tolerance_skips_only_malformed_results(malformed: object) -> None:
    executor = RecordingJsonExecutor(
        [
            {
                "results": [
                    {
                        "url": "https://example.com/first",
                        "title": "First",
                        "excerpts": ["first excerpt"],
                    },
                    malformed,
                    {
                        "url": "https://example.com/second",
                        "title": "Second",
                        "excerpts": ["second excerpt"],
                    },
                ]
            }
        ]
    )
    adapter = ParallelSearch(
        name="parallel",
        api_url="https://parallel.example.test/",
        secret=SecretValue("x"),
        http_executor=executor,
    )

    hits = await adapter.search("hello world")

    assert [hit.url for hit in hits] == [
        "https://example.com/first",
        "https://example.com/second",
    ]


@pytest.mark.parametrize("payload", [[], {}, {"results": {}}])
async def test_parallel_search_malformed_top_level_response_fails(payload: object) -> None:
    adapter = ParallelSearch(
        name="parallel",
        api_url="https://parallel.example.test/",
        secret=SecretValue("x"),
        http_executor=RecordingJsonExecutor([payload]),
    )

    with pytest.raises(ExecutionFailure):
        await adapter.search("hello world")


async def test_parallel_search_empty_results_are_valid() -> None:
    adapter = ParallelSearch(
        name="parallel",
        api_url="https://parallel.example.test/",
        secret=SecretValue("x"),
        http_executor=RecordingJsonExecutor([{"results": []}]),
    )

    assert await adapter.search("hello world") == []


@pytest.mark.parametrize(
    ("excerpts", "expected_snippet"),
    [
        ([], ""),
        (["one"], "one"),
        (["one", "two"], "one\n\ntwo"),
        (["", "two"], "\n\ntwo"),
    ],
)
async def test_parallel_search_excerpts_preserve_provider_values(
    excerpts: list[str], expected_snippet: str
) -> None:
    adapter = ParallelSearch(
        name="parallel",
        api_url="https://parallel.example.test/",
        secret=SecretValue("x"),
        http_executor=RecordingJsonExecutor(
            [
                {
                    "results": [
                        {
                            "url": "https://example.com/parallel",
                            "title": "Parallel result",
                            "excerpts": excerpts,
                        }
                    ]
                }
            ]
        ),
    )

    [hit] = await adapter.search("hello world")

    assert hit.snippet == expected_snippet


async def test_parallel_extract_requests_full_content_and_maps_matching_body() -> None:
    executor = RecordingJsonExecutor([_fixture("extract.json")])
    adapter = ParallelExtract(
        name="parallel",
        api_url="https://parallel.example.test/",
        secret=SecretValue("x"),
        http_executor=executor,
    )

    candidate = await adapter.fetch(normalize_url("https://example.com/parallel"))

    assert candidate == URLFetchCandidate(
        raw_content="# Parallel page\n\nFull page content.",
        content="# Parallel page\n\nFull page content.",
    )
    [request] = executor.requests
    assert request.method == "POST"
    assert request.url == "https://parallel.example.test/v1/extract"
    assert request.stage == "fetch"
    assert request.headers == {"x-api-key": "x"}
    assert request.json_body == {
        "urls": ["https://example.com/parallel"],
        "advanced_settings": {"full_content": True},
    }
    assert isinstance(request.json_body, dict)
    assert "objective" not in request.json_body
    assert "search_queries" not in request.json_body
    assert "max_chars_total" not in request.json_body
    assert "session_id" not in request.json_body


@pytest.mark.parametrize(
    "policy",
    [
        {"max_age_seconds": 600},
        {"timeout_seconds": 30},
        {"disable_cache_fallback": True},
        {},
    ],
)
async def test_parallel_extract_maps_partial_extract_fetch_policy(
    policy: dict[str, object],
) -> None:
    executor = RecordingJsonExecutor([_fixture("extract.json")])
    adapter = ParallelExtract(
        name="parallel",
        api_url="https://parallel.example.test/",
        secret=SecretValue("x"),
        http_executor=executor,
    )
    options = prepare_options(
        adapter.fetch_policy, {"advanced_settings": {"fetch_policy": policy}}, {}
    )
    await adapter.fetch(normalize_url("https://example.com/parallel"), effective_options=options)

    [request] = executor.requests
    assert request.json_body == {
        "urls": ["https://example.com/parallel"],
        "advanced_settings": {
            "full_content": True,
            "fetch_policy": policy,
        },
    }


async def test_parallel_extract_accepts_normalization_equivalent_result_url() -> None:
    adapter = ParallelExtract(
        name="parallel",
        api_url="https://parallel.example.test/",
        secret=SecretValue("x"),
        http_executor=RecordingJsonExecutor(
            [
                {
                    "results": [
                        {
                            "url": "https://EXAMPLE.COM/parallel",
                            "full_content": "normalized body",
                        }
                    ],
                    "errors": [],
                }
            ]
        ),
    )

    candidate = await adapter.fetch(normalize_url("https://example.com/parallel"))

    assert candidate == URLFetchCandidate("normalized body", "normalized body")


async def test_parallel_extract_returns_matching_result_after_unrelated_result() -> None:
    adapter = ParallelExtract(
        name="parallel",
        api_url="https://parallel.example.test/",
        secret=SecretValue("x"),
        http_executor=RecordingJsonExecutor(
            [
                {
                    "results": [
                        {"url": "https://example.com/other", "full_content": "other"},
                        {
                            "url": "https://example.com/parallel",
                            "full_content": "matching body",
                        },
                    ],
                    "errors": [],
                }
            ]
        ),
    )

    candidate = await adapter.fetch(normalize_url("https://example.com/parallel"))

    assert candidate == URLFetchCandidate("matching body", "matching body")


async def test_parallel_extract_prefers_matching_result_over_matching_error() -> None:
    adapter = ParallelExtract(
        name="parallel",
        api_url="https://parallel.example.test/",
        secret=SecretValue("x"),
        http_executor=RecordingJsonExecutor(
            [
                {
                    "results": [
                        {
                            "url": "https://example.com/parallel",
                            "full_content": "matching body",
                        }
                    ],
                    "errors": [{"url": "https://example.com/parallel"}],
                }
            ]
        ),
    )

    candidate = await adapter.fetch(normalize_url("https://example.com/parallel"))

    assert candidate == URLFetchCandidate("matching body", "matching body")


async def test_parallel_extract_matching_provider_error_raises_sanitized_failure() -> None:
    adapter = ParallelExtract(
        name="parallel",
        api_url="https://parallel.example.test/",
        secret=SecretValue("x"),
        http_executor=RecordingJsonExecutor([_fixture("extract_error.json")]),
    )

    with pytest.raises(ExecutionFailure) as caught:
        await adapter.fetch(normalize_url("https://example.com/parallel"))

    assert "provider reported extraction failure" in str(caught.value)
    assert "provider diagnostic text" not in str(caught.value)


async def test_parallel_extract_without_matching_result_or_error_fails() -> None:
    adapter = ParallelExtract(
        name="parallel",
        api_url="https://parallel.example.test/",
        secret=SecretValue("x"),
        http_executor=RecordingJsonExecutor(
            [
                {
                    "results": [{"url": "https://example.com/other", "full_content": "other body"}],
                    "errors": [{"url": "https://example.com/also-other"}],
                }
            ]
        ),
    )

    with pytest.raises(ExecutionFailure, match="matching extraction result was not returned"):
        await adapter.fetch(normalize_url("https://example.com/parallel"))


async def test_parallel_extract_malformed_result_url_fails() -> None:
    adapter = ParallelExtract(
        name="parallel",
        api_url="https://parallel.example.test/",
        secret=SecretValue("x"),
        http_executor=RecordingJsonExecutor(
            [
                {
                    "results": [{"url": "ftp://example.com/parallel", "full_content": "body"}],
                    "errors": [],
                }
            ]
        ),
    )

    with pytest.raises(ExecutionFailure, match="result URL is invalid"):
        await adapter.fetch(normalize_url("https://example.com/parallel"))


@pytest.mark.parametrize(
    "result",
    [
        {"url": "https://example.com/parallel"},
        {"url": "https://example.com/parallel", "full_content": None},
        {"url": "https://example.com/parallel", "full_content": 1},
        {"url": "https://example.com/parallel", "full_content": ""},
        {"url": "https://example.com/parallel", "full_content": "   "},
    ],
)
async def test_parallel_extract_matching_invalid_full_content_fails(
    result: dict[str, object],
) -> None:
    adapter = ParallelExtract(
        name="parallel",
        api_url="https://parallel.example.test/",
        secret=SecretValue("x"),
        http_executor=RecordingJsonExecutor([{"results": [result], "errors": []}]),
    )

    with pytest.raises(ExecutionFailure):
        await adapter.fetch(normalize_url("https://example.com/parallel"))


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"errors": []},
        {"results": {}, "errors": []},
        {"results": []},
        {"results": [], "errors": {}},
    ],
)
async def test_parallel_extract_malformed_top_level_response_fails(payload: object) -> None:
    adapter = ParallelExtract(
        name="parallel",
        api_url="https://parallel.example.test/",
        secret=SecretValue("x"),
        http_executor=RecordingJsonExecutor([payload]),
    )

    with pytest.raises(ExecutionFailure):
        await adapter.fetch(normalize_url("https://example.com/parallel"))


@pytest.mark.parametrize("operation", ["search", "fetch"])
@pytest.mark.parametrize(
    "settings",
    [
        None,
        "invalid",
        [],
        {"fetch_policy": None},
        {"fetch_policy": "live"},
        {"fetch_policy": 1},
        {"fetch_policy": True},
        {"fetch_policy": []},
        {"fetch_policy": {"max_age_seconds": 600, "private-marker": True}},
        *(
            {"fetch_policy": {"max_age_seconds": value}}
            for value in [599, 0, -1, 600.0, True, "600"]
        ),
        *({"fetch_policy": {"timeout_seconds": value}} for value in [True, False, "30", [], {}]),
        *({"fetch_policy": {"disable_cache_fallback": value}} for value in [0, 1, "false", None]),
    ],
)
def test_parallel_rejects_invalid_settings(operation: str, settings: object) -> None:
    _assert_invalid_options(operation, {"advanced_settings": settings})


@pytest.mark.parametrize("invalid", ["ADVANCED", "", 1, True, {}, None])
def test_parallel_invalid_mode(invalid: object) -> None:
    _assert_invalid_options("search", {"mode": invalid})


@pytest.mark.parametrize(
    ("operation", "native"),
    [
        ("search", {"search_queries": ["hello world"]}),
        ("search", {"query": "alternate"}),
        ("search", {"queries": ["alternate"]}),
        ("search", {"search_query": "alternate"}),
        ("fetch", {"url": "https://example.com/parallel"}),
        ("fetch", {"urls": ["https://example.com/parallel"]}),
        ("fetch", {"advanced_settings": {"full_content": True}}),
        ("fetch", {"advanced_settings": {"full_content": False}}),
        ("fetch", {"advanced_settings": {"full_content": {"value": True}}}),
    ],
)
def test_parallel_protects_inputs(operation: str, native: dict[str, object]) -> None:
    _assert_invalid_options(operation, native)


def _assert_invalid_options(operation: str, native: dict[str, object]) -> None:
    endpoint = "search" if operation == "search" else "extract"
    entry = builtin_definitions()["parallel"].endpoints[endpoint]
    policy = entry.bindings[entry.default_interface].policy
    assert policy is not None
    table = {
        "instances": [
            {
                "name": endpoint,
                "endpoint": endpoint,
                "interface": "web" if operation == "search" else "fetch",
                "enabled": False,
                "extra_body": native,
            }
        ]
    }
    with pytest.raises(ConfigFailure, match=r"providers\.parallel\.instances\[0\]\.extra_body"):
        resolve_with_postprocessor({"providers": {"parallel": table}}, {})
    with pytest.raises(OptionError) as caught:
        prepare_options(policy, {}, native)
    assert "private-marker" not in repr(caught.value)


@pytest.mark.parametrize("operation", ["search", "fetch"])
@pytest.mark.parametrize(
    "policy",
    [
        {"max_age_seconds": 600},
        {"max_age_seconds": 3600},
        {"max_age_seconds": 86400},
        {"timeout_seconds": 1},
        {"timeout_seconds": 15},
        {"timeout_seconds": 30.5},
        {"disable_cache_fallback": True},
        {"disable_cache_fallback": False},
        {},
    ],
)
def test_parallel_policy_validation_accepts_valid_fields(
    operation: str, policy: dict[str, object]
) -> None:
    fields = {"advanced_settings": {"fetch_policy": policy}}
    endpoint = "search" if operation == "search" else "extract"
    table = {
        "instances": [
            {
                "name": endpoint,
                "endpoint": endpoint,
                "interface": "web" if operation == "search" else "fetch",
                "enabled": True,
                "extra_body": fields,
            }
        ],
        "credentials": [{"api_key_env": "KEY", "api_url": "https://parallel.test"}],
    }
    resolved = resolve_with_postprocessor({"providers": {"parallel": table}}, {"KEY": "fixture"})
    assert resolved.providers[0].instances[0].defaults == fields
    entry = builtin_definitions()["parallel"].endpoints[endpoint]
    operation_policy = entry.bindings[entry.default_interface].policy
    assert operation_policy is not None
    assert prepare_options(operation_policy, {}, fields).values == fields


async def test_parallel_policy_mutation_does_not_change_captured_configuration() -> None:
    search_policy: dict[str, object] = {
        "max_age_seconds": 3600,
        "disable_cache_fallback": False,
    }
    extract_policy: dict[str, object] = {
        "max_age_seconds": 600,
        "timeout_seconds": 30,
    }
    executor = RecordingJsonExecutor([{"results": []}, _fixture("extract.json")])
    adapter = ParallelSearch(
        name="parallel",
        api_url="https://parallel.example.test/",
        secret=SecretValue("x"),
        http_executor=executor,
    )
    fetch_adapter = ParallelExtract(
        name="parallel",
        api_url="https://parallel.example.test/",
        secret=SecretValue("x"),
        http_executor=executor,
    )
    search = prepare_options(
        adapter.search_policy, {"advanced_settings": {"fetch_policy": search_policy}}, {}
    )
    fetch = prepare_options(
        fetch_adapter.fetch_policy, {"advanced_settings": {"fetch_policy": extract_policy}}, {}
    )

    search_policy["max_age_seconds"] = 86400
    search_policy["timeout_seconds"] = 99
    extract_policy.clear()

    await adapter.search("hello world", effective_options=search)
    await fetch_adapter.fetch(
        normalize_url("https://example.com/parallel"), effective_options=fetch
    )

    search_request, extract_request = executor.requests
    assert search_request.json_body == {
        "search_queries": ["hello world"],
        "advanced_settings": {
            "fetch_policy": {
                "max_age_seconds": 3600,
                "disable_cache_fallback": False,
            }
        },
    }
    assert extract_request.json_body == {
        "urls": ["https://example.com/parallel"],
        "advanced_settings": {
            "full_content": True,
            "fetch_policy": {
                "max_age_seconds": 600,
                "timeout_seconds": 30,
            },
        },
    }


@pytest.mark.parametrize("pooled", [False, True])
async def test_parallel_private_extract_error_never_exposes_echoes(
    pooled: bool, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    marker = "private-marker"
    url = normalize_url("https://example.com/parallel")
    payload = {
        "results": [],
        "errors": [{"url": str(url), "message": marker, "error": {"code": marker}}],
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    ) as client:
        adapter = ParallelExtract(
            name="parallel",
            api_url="https://parallel.example.test",
            secret=SecretValue("x"),
            http_executor=HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="parallel"),
        )
        native: dict[str, object] = {"future": marker}
        with pytest.raises(ExecutionFailure) as caught:
            if pooled:
                pool = CredentialPool[NativeAdapters](
                    "web",
                    "parallel",
                    [CredentialMember(NativeAdapters({("extract", "fetch"): adapter}))],
                )
                provider = PooledWebProvider(
                    pool,
                    key=InstanceKey("parallel", "extract"),
                    adapter_key=("extract", "fetch"),
                    policies={"fetch": adapter.fetch_policy},
                    extra_body={"fetch": native},
                )
                await provider.fetch(url)
            else:
                options = prepare_options(adapter.fetch_policy, {}, native)
                await adapter.fetch(url, effective_options=options)
        failure = caught.value
        assert "provider reported extraction failure" in failure.message
        assert "upstream_message" not in failure.diagnostics
        assert "upstream_code" not in failure.diagnostics
        assert marker not in repr(failure.diagnostics)
        assert marker not in caplog.text


@pytest.mark.parametrize("case", ["error", "success", "strict"])
async def test_fetch_reports_safe_response_diagnostics(
    caplog: pytest.LogCaptureFixture, case: str
) -> None:
    from agent_search_gateway.observability import DiagnosticText
    from tests.support.web_diagnostics import assert_safe_response_diagnostic

    caplog.set_level(logging.DEBUG)
    target = "https://example.com/page?key=PRIVATE_QUERY"
    results: list[object] = (
        []
        if case == "error"
        else [{"url": target, "full_content": "PRIVATE_BODY", "error": "PRIVATE_CONTENT_ERROR"}]
    )
    if case == "strict":
        results.insert(0, None)
    payload = {
        "results": results,
        "errors": [
            {"url": "https://example.com/other", "error": "PRIVATE_UNMATCHED"},
            {
                "url": target,
                "error": {
                    "code": "blocked",
                    "message": "target blocked",
                    "body": "PRIVATE_ERROR_BODY",
                },
            },
        ],
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    ) as client:
        adapter = ParallelExtract(
            name="parallel",
            api_url="https://parallel.example.test",
            secret=SecretValue("PRIVATE_AUTH"),
            http_executor=HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="parallel"),
        )
        if case == "success":
            assert (await adapter.fetch(normalize_url(target))).content == "PRIVATE_BODY"
        else:
            with pytest.raises(ExecutionFailure) as caught:
                await adapter.fetch(normalize_url(target))
            if case == "error":
                assert (
                    caught.value.message == "parallel/fetch: provider reported extraction failure"
                )
                message = caught.value.diagnostics["upstream_message"]
                assert isinstance(message, DiagnosticText)
                assert message.text == "target blocked"
            else:
                assert caught.value.message == "parallel/fetch: result must be an object"
                assert caught.value.diagnostics["semantic_result"] == "error"
    _, rendered = assert_safe_response_diagnostic(
        caplog, "success" if case == "success" else "error"
    )
    if case == "error":
        assert "upstream_code=blocked" in rendered
        assert 'upstream_message="target blocked"' in rendered
    else:
        assert "target blocked" not in rendered
