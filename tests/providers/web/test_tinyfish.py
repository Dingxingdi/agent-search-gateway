import json
from dataclasses import replace
from pathlib import Path

import pytest

from agent_search_gateway.contracts.inputs import SearchInputs
from agent_search_gateway.contracts.options import prepare_options
from agent_search_gateway.contracts.results import KeywordSearchHit, URLFetchCandidate
from agent_search_gateway.errors import ConfigFailure, ExecutionFailure
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.providers.native.tinyfish.fetch import TinyFishFetch
from agent_search_gateway.providers.native.tinyfish.search import TinyFishSearch
from agent_search_gateway.url_normalization import normalize_url
from tests.support.http import RecordingJsonExecutor
from tests.support.native_config import resolve_with_postprocessor

_FIXTURES = Path(__file__).parents[2] / "fixtures/providers/tinyfish"


def _fixture(name: str) -> object:
    return json.loads((_FIXTURES / name).read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("terms", "question", "configured", "override", "query", "purpose"),
    [
        ("graph", "雪" * 2000, {}, {}, "graph", "%E9%9B%AA" * 2000),
        ("graph", "雪" * 2001, {}, {}, "graph", None),
        ("graph", "graph", {}, {}, "graph", None),
        ("graph", None, {}, {}, "graph", None),
        (None, "goal?", {}, {}, "goal%3F", None),
        ("graph", "goal?", {"purpose": "default"}, {}, "graph", "default"),
        ("graph", "goal?", {"purpose": "default"}, {"purpose": ""}, "graph", ""),
        ("graph", "goal?", {}, {"purpose": "a +%&"}, "graph", "a+%2B%25%26"),
    ],
    ids=["limit", "over", "equal", "terms", "question", "configured", "blank", "explicit"],
)
async def test_tinyfish_binds_purpose_only_when_eligible(
    terms: str | None,
    question: str | None,
    configured: dict[str, object],
    override: dict[str, object],
    query: str,
    purpose: str | None,
) -> None:
    registration = builtin_definitions()["tinyfish"].endpoints["search"].bindings["web"]
    policy = registration.policy
    assert policy is not None and registration.bind_search is not None
    options = prepare_options(policy, configured, override)
    bound = registration.bind_search(SearchInputs(terms, question), options, policy)
    assert bound is not None and bound.options is not None
    assert bound.options.values == {**configured, **override}
    executor = RecordingJsonExecutor([{"results": []}])
    adapter = TinyFishSearch(
        name="tinyfish",
        search_api_url="https://search.test",
        fetch_api_url="https://fetch.test",
        secret=SecretValue("x"),
        http_executor=executor,
    )
    assert await adapter.search(bound.query, effective_options=bound.options) == []
    [request] = executor.requests
    suffix = "" if purpose is None else f"&purpose={purpose}"
    assert request.url == f"https://search.test?query={query}{suffix}"
    assert request.private_options == (purpose is not None)


async def test_tinyfish_adapter_uses_separate_search_and_fetch_base_urls() -> None:
    executor = RecordingJsonExecutor([_fixture("search.json"), _fixture("fetch.json")])
    adapter = TinyFishSearch(
        name="tinyfish",
        search_api_url="https://search.tiny.example.test/",
        fetch_api_url="https://fetch.tiny.example.test/",
        secret=SecretValue("x"),
        http_executor=executor,
    )
    fetch_adapter = TinyFishFetch(
        name="tinyfish",
        search_api_url="https://search.tiny.example.test/",
        fetch_api_url="https://fetch.tiny.example.test/",
        secret=SecretValue("x"),
        http_executor=executor,
    )
    assert await adapter.search("hello world") == [
        KeywordSearchHit("https://example.com/tiny", "TinyFish result", "TinyFish snippet")
    ]
    assert await fetch_adapter.fetch(
        normalize_url("https://example.com/tiny")
    ) == URLFetchCandidate("TinyFish fetched markdown", "TinyFish fetched markdown")

    search_request, fetch_request = executor.requests
    assert search_request.method == "GET"
    assert search_request.url == "https://search.tiny.example.test?query=hello+world"
    assert search_request.headers == {"X-API-Key": "x"}
    assert fetch_request.url == "https://fetch.tiny.example.test"
    assert fetch_request.headers == {"X-API-Key": "x"}
    assert fetch_request.json_body == {
        "urls": ["https://example.com/tiny"],
        "format": "markdown",
        "links": False,
        "image_links": False,
    }

    bad = TinyFishFetch(
        name="tinyfish",
        search_api_url="https://search.tiny.example.test",
        fetch_api_url="https://fetch.tiny.example.test",
        secret=SecretValue("x"),
        http_executor=RecordingJsonExecutor(
            [
                {
                    "results": [],
                    "errors": [{"url": "https://example.com/tiny", "error": "timeout"}],
                }
            ]
        ),
    )
    with pytest.raises(ExecutionFailure):
        await bad.fetch(normalize_url("https://example.com/tiny"))


@pytest.mark.parametrize("case", ["error", "success", "strict"])
async def test_fetch_reports_safe_response_diagnostics(
    caplog: pytest.LogCaptureFixture, case: str
) -> None:
    import logging

    import httpx

    from agent_search_gateway.credentials.retry import RetryPolicy
    from agent_search_gateway.observability import DiagnosticText
    from agent_search_gateway.providers.http import HttpExecutor
    from tests.support.web_diagnostics import assert_safe_response_diagnostic

    caplog.set_level(logging.DEBUG)
    target = "https://example.com/page?key=PRIVATE_QUERY"
    results: list[object] = (
        []
        if case == "error"
        else [{"url": target, "text": "PRIVATE_BODY", "error": "PRIVATE_CONTENT_ERROR"}]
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
        adapter = TinyFishFetch(
            name="tinyfish",
            search_api_url="https://search.tiny.example.test",
            fetch_api_url="https://fetch.tiny.example.test",
            secret=SecretValue("PRIVATE_AUTH"),
            http_executor=HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="tinyfish"),
        )
        if case == "success":
            assert (await adapter.fetch(normalize_url(target))).content == "PRIVATE_BODY"
        else:
            with pytest.raises(ExecutionFailure) as caught:
                await adapter.fetch(normalize_url(target))
            if case == "error":
                assert caught.value.message == "tinyfish/fetch: provider reported per-URL failure"
                message = caught.value.diagnostics["upstream_message"]
                assert isinstance(message, DiagnosticText)
                assert message.text == "target blocked"
            else:
                assert caught.value.message == "tinyfish/fetch: result must be an object"
                assert caught.value.diagnostics["semantic_result"] == "error"
    _, rendered = assert_safe_response_diagnostic(
        caplog, "success" if case == "success" else "error"
    )
    if case == "error":
        assert "upstream_code=blocked" in rendered
        assert 'upstream_message="target blocked"' in rendered
    else:
        assert "target blocked" not in rendered


def test_tinyfish_respects_static_purpose() -> None:
    definition = builtin_definitions()["tinyfish"]
    binding = definition.endpoints["search"].bindings["web"]
    assert binding.policy is not None and binding.bind_search is not None
    policy = replace(binding.policy, endpoint_query_keys=frozenset({"purpose"}))
    options = prepare_options(policy, {}, {})
    bound = binding.bind_search(SearchInputs("graph", "goal?"), options, policy)
    assert bound is not None and bound.options is not None
    assert bound.query == "graph" and bound.options.goal is None


@pytest.mark.parametrize("missing", ["search_api_url", "fetch_api_url"])
def test_tinyfish_requires_both_addresses(missing: str) -> None:
    definition = builtin_definitions()["tinyfish"]
    assert (
        definition.required_config_keys
        == definition.allowed_config_keys
        == {"search_api_url", "fetch_api_url"}
    )
    credential = {
        "api_key_env": "KEY",
        "search_api_url": "https://search.test",
        "fetch_api_url": "https://fetch.test",
    }
    del credential[missing]
    table = {
        "instances": [
            {"name": "search", "interface": "web", "endpoint": "search", "enabled": True}
        ],
        "credentials": [credential],
    }
    with pytest.raises(ConfigFailure, match=missing):
        resolve_with_postprocessor({"providers": {"tinyfish": table}}, {"KEY": "fixture"})
