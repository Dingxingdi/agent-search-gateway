import asyncio
import io
import logging
from unittest.mock import ANY, AsyncMock, Mock
from urllib.parse import quote, quote_plus

import httpx
import pytest

from agent_search_gateway.contracts.execution import KeywordSearchProvider, URLFetchProvider
from agent_search_gateway.contracts.inputs import SearchInputs
from agent_search_gateway.contracts.options import prepare_options
from agent_search_gateway.contracts.results import KeywordSearchHit, URLFetchCandidate
from agent_search_gateway.credentials.rate_limit import (
    RateGate,
    ResolvedRatePolicy,
    ResolvedRateWindow,
)
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ErrorCode, ExecutionFailure, ProtocolFailure
from agent_search_gateway.observability import DiagnosticText, SecretValue
from agent_search_gateway.providers.http import HttpExecutor, HttpStatusFailure
from agent_search_gateway.providers.native.deepseek.fetch import DeepSeekFetch
from agent_search_gateway.providers.native.deepseek.search import DeepSeekSearch
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.providers.native.web_common import JsonRequester
from agent_search_gateway.url_normalization import normalize_url
from tests.support.controlled import ManualClock
from tests.support.http import RecordingJsonExecutor, json_response_context
from tests.support.logging import structured_test_logger
from tests.support.response_decoding import json_decode_calls
from tests.support.web_diagnostics import WebEndpoints, assert_safe_response_diagnostic


@pytest.mark.parametrize("api_url", ["https://deepseek.test", "https://deepseek.test/"])
async def test_deepseek_search_uses_native_query_only(api_url: str) -> None:
    registration = builtin_definitions()["deepseek"].endpoints["search"].bindings["web"]
    assert registration is not None
    summary = (
        "  A detailed overview of retrieval in multilingual systems, including the "
        "original research context, key findings, and practical trade-offs.\n"
    )
    executor = RecordingJsonExecutor(
        [
            {
                "results": [
                    {
                        "url": "https://example.test/first?q=caf%C3%A9",
                        "title": "First: café 与检索",
                        "summary": summary,
                        "snippet": "Short first snippet.",
                        "content": "",
                        "rerank_score": 0.9,
                        "authority": 1.0,
                        "site_name": "Example",
                        "site_icon": "https://example.test/icon.png",
                        "date": "2026-12-01",
                    },
                    {
                        "url": "https://example.test/second",
                        "title": "Second result",
                        "summary": "Second full summary.",
                        "snippet": "Short second snippet.",
                        "content": "",
                        "rerank_score": 0.8,
                        "authority": 0.9,
                        "site_name": "Example",
                        "site_icon": "https://example.test/icon.png",
                        "date": "2026-11-30",
                    },
                ]
            }
        ]
    )
    adapter = registration.factory(
        name="deepseek",
        api_url=api_url,
        secret=SecretValue("DEEPSEEK_TEST_KEY"),
        http_executor=executor,
    )
    assert isinstance(adapter, KeywordSearchProvider)
    query = '  "量子 café"  site:example.test (搜索 OR retrieval) -广告  '

    hits = await adapter.search(query)

    assert hits == [
        KeywordSearchHit(
            url="https://example.test/first?q=caf%C3%A9",
            title="First: café 与检索",
            snippet=summary,
            raw_content="",
            content="",
        ),
        KeywordSearchHit(
            url="https://example.test/second",
            title="Second result",
            snippet="Second full summary.",
            raw_content="",
            content="",
        ),
    ]
    [request] = executor.requests
    assert (request.method, request.url, request.stage) == (
        "POST",
        "https://deepseek.test/v1/tools/search",
        "search",
    )
    assert request.headers == {"Authorization": "Bearer DEEPSEEK_TEST_KEY"}
    assert request.params is None
    assert request.json_body == {"query": query}
    assert request.response_mode == "json"


@pytest.mark.parametrize("api_url", ["https://deepseek.test", "https://deepseek.test/"])
async def test_deepseek_fetch_uses_native_markdown(api_url: str) -> None:
    registration = builtin_definitions()["deepseek"].endpoints["fetch"].bindings["fetch"]
    assert registration is not None
    markdown = " \n# Native café 文档\n\n  Keep **Markdown** and [links](https://example.test/).\n"
    executor = RecordingJsonExecutor([{"title": "Native page", "content": markdown}])
    adapter = registration.factory(
        name="deepseek",
        api_url=api_url,
        secret=SecretValue("DEEPSEEK_TEST_KEY"),
        http_executor=executor,
    )
    assert isinstance(adapter, URLFetchProvider)
    target = normalize_url("https://Example.TEST/文档/a%20b?q=caf%C3%A9&lang=zh#section")

    candidate = await adapter.fetch(target)

    assert candidate == URLFetchCandidate(raw_content=markdown, content=markdown)
    [request] = executor.requests
    assert (request.method, request.url, request.stage) == (
        "POST",
        "https://deepseek.test/v1/tools/fetch",
        "fetch",
    )
    assert request.headers == {"Authorization": "Bearer DEEPSEEK_TEST_KEY"}
    assert request.params is None
    assert request.json_body == {"url": str(target)}
    assert request.response_mode == "json"


@pytest.mark.parametrize(
    ("terms", "question", "query", "goal"),
    [
        ("site:a", "雪" * 128, "site:a", "雪" * 128),
        ("site:a", "雪" * 129, "site:a", None),
        ("site:a", "site:a", "site:a", None),
        ("site:a", None, "site:a", None),
        (None, "goal?", "goal?", None),
    ],
    ids=["limit", "over", "equal", "terms", "question"],
)
async def test_deepseek_binds_original_question_only_when_eligible(
    terms: str | None, question: str | None, query: str, goal: str | None
) -> None:
    registration = builtin_definitions()["deepseek"].endpoints["search"].bindings["web"]
    policy = registration.policy
    assert policy is not None and registration.bind_search is not None
    options = prepare_options(policy, {}, {})
    bound = registration.bind_search(SearchInputs(terms, question), options, policy)
    assert bound is not None and bound.options is not None
    assert bound.options.values == {}
    executor = RecordingJsonExecutor([{"results": []}])
    assert await _adapter(executor).web.search(bound.query, effective_options=bound.options) == []
    [request] = executor.requests
    expected = {"query": query}
    if goal is not None:
        expected["ori_question"] = goal
    assert request.json_body == expected
    assert request.private_options == (goal is not None)
    assert request.preview_bodies is False


def _adapter(executor: JsonRequester) -> WebEndpoints[DeepSeekSearch, DeepSeekFetch]:
    return WebEndpoints(
        DeepSeekSearch(
            name="deepseek",
            api_url="https://deepseek.test",
            secret=SecretValue("DEEPSEEK_TEST_KEY"),
            http_executor=executor,
        ),
        DeepSeekFetch(
            name="deepseek",
            api_url="https://deepseek.test",
            secret=SecretValue("DEEPSEEK_TEST_KEY"),
            http_executor=executor,
        ),
    )


@pytest.mark.parametrize(
    ("query", "valid"),
    [
        ("", False),
        (" \t\n\u3000", False),
        ("PRIVATE_QUERY_" + "界" * 116, False),
        ("x", True),
        ("界", True),
        ("界" * 128, True),
        ("😀" * 128, True),
    ],
    ids=["empty", "blank", "over-limit", "one-ascii", "one-unicode", "128-unicode", "128-emoji"],
)
async def test_deepseek_search_validates_query_before_http(query: str, valid: bool) -> None:
    executor = RecordingJsonExecutor([{"results": []}])
    adapter = _adapter(executor)

    if valid:
        assert await adapter.web.search(query) == []
        [request] = executor.requests
        assert request.json_body == {"query": query}
    else:
        with pytest.raises(ExecutionFailure) as caught:
            await adapter.web.search(query)
        assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
        assert caught.value.message == (
            "deepseek/search: query must contain 1 to 128 characters and be nonblank"
        )
        assert "PRIVATE_" not in str(caught.value)
        assert executor.requests == []


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"summary": "  Long summary\n", "snippet": "Short snippet"}, "  Long summary\n"),
        ({"snippet": "  Fallback\n"}, "  Fallback\n"),
        ({"summary": None, "snippet": "  Fallback\n"}, "  Fallback\n"),
        ({"summary": "", "snippet": "  Fallback\n"}, "  Fallback\n"),
        ({"summary": " \t\n", "snippet": "  Fallback\n"}, "  Fallback\n"),
        ({"summary": " \t\n", "snippet": "\u3000"}, ""),
        ({}, ""),
    ],
    ids=["summary", "missing", "null", "empty", "blank", "both-blank", "both-missing"],
)
async def test_deepseek_search_prefers_nonblank_summary(
    fields: dict[str, object], expected: str
) -> None:
    executor = RecordingJsonExecutor(
        [{"results": [{"url": "https://example.test/article", "title": "Title", **fields}]}]
    )

    assert await _adapter(executor).web.search("query") == [
        KeywordSearchHit("https://example.test/article", "Title", expected)
    ]
    assert len(executor.requests) == 1


@pytest.mark.parametrize("field", ["title", "summary", "snippet", "content"])
@pytest.mark.parametrize("value", [[], {}, 0, False], ids=["array", "object", "number", "boolean"])
async def test_deepseek_search_validates_all_mapped_text_fields(field: str, value: object) -> None:
    malformed = {
        "url": "https://example.test/malformed",
        "summary": "Usable summary",
        "snippet": "Usable snippet",
        field: value,
    }
    executor = RecordingJsonExecutor(
        [
            {
                "results": [
                    malformed,
                    {"url": "https://example.test/missing"},
                    {
                        "url": "https://example.test/null",
                        "title": None,
                        "summary": None,
                        "snippet": None,
                        "content": None,
                    },
                ]
            }
        ]
    )

    assert await _adapter(executor).web.search("query") == [
        KeywordSearchHit("https://example.test/missing"),
        KeywordSearchHit("https://example.test/null"),
    ]
    assert len(executor.requests) == 1


@pytest.mark.parametrize(
    ("body_fields", "expected_raw"),
    [
        ({}, ""),
        ({"content": None}, ""),
        ({"content": ""}, ""),
        ({"content": " \t\n\u3000"}, ""),
        (
            {"content": " \n# Actual body\n\n Preserve text.\n"},
            " \n# Actual body\n\n Preserve text.\n",
        ),
    ],
    ids=["missing", "null", "empty", "blank", "actual-body"],
)
async def test_deepseek_search_does_not_promote_abstract_to_body(
    body_fields: dict[str, object], expected_raw: str
) -> None:
    summary = "A long abstract is metadata, regardless of length. " * 30
    executor = RecordingJsonExecutor(
        [
            {
                "results": [
                    {
                        "url": "https://example.test/article",
                        "summary": summary,
                        "snippet": "Short abstract",
                        **body_fields,
                    }
                ]
            }
        ]
    )

    assert await _adapter(executor).web.search("query") == [
        KeywordSearchHit("https://example.test/article", snippet=summary, raw_content=expected_raw)
    ]
    [request] = executor.requests
    assert request.stage == "search"


def _candidate_summaries(caplog: pytest.LogCaptureFixture) -> list[dict[str, object]]:
    return [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "provider_candidates_summary"
    ]


async def test_deepseek_search_preserves_valid_siblings_and_counts(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    wrapper = "https://www.google.com/goto?url=https%3A%2F%2Fexample.test%2Ffirst"
    results: list[object] = [
        {
            "url": wrapper,
            "title": "First",
            "summary": "  First summary\n",
            "rerank_score": [],
            "authority": {},
            "site_name": False,
            "site_icon": 0,
            "date": {"unexpected": ["metadata"]},
        },
        None,
        "PRIVATE_NON_OBJECT",
        {},
        {"url": None},
        {"url": " \n"},
        {"url": []},
        {"url": False},
        {"url": 0},
        {"url": {}},
        {"url": "https://example.test/bad-title", "title": []},
        {"url": "https://example.test/bad-summary", "summary": {}},
        {"url": "https://example.test/bad-snippet", "summary": "Usable", "snippet": False},
        {"url": "https://example.test/bad-content", "content": 0},
        {"url": "/relative?query=unchanged", "title": "Relative"},
        {"url": "https://example.test/last", "title": "Last", "summary": "Last summary"},
    ]
    executor = RecordingJsonExecutor([{"results": results}])

    assert await _adapter(executor).web.search("query") == [
        KeywordSearchHit(wrapper, "First", "  First summary\n"),
        KeywordSearchHit("/relative?query=unchanged", "Relative"),
        KeywordSearchHit("https://example.test/last", "Last", "Last summary"),
    ]
    assert len(executor.requests) == 1
    assert _candidate_summaries(caplog) == [
        {
            "provider": "deepseek",
            "stage": "search",
            "phase": "adapter",
            "received": 16,
            "accepted": 3,
            "rejected": 13,
            "rejection_counts": {"invalid_record": 10, "missing_url": 3},
            "rewritten": 0,
            "processed": 16,
            "unprocessed": 0,
        }
    ]


@pytest.mark.parametrize(
    ("results", "rejections"),
    [
        ([], {}),
        (
            [None, {}, {"url": ""}, {"url": "https://example.test/bad", "summary": []}],
            {"invalid_record": 2, "missing_url": 2},
        ),
    ],
    ids=["empty", "all-rejected"],
)
async def test_deepseek_search_empty_and_all_rejected_are_success(
    results: list[object], rejections: dict[str, int], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    executor = RecordingJsonExecutor([{"results": results}])

    assert await _adapter(executor).web.search("query") == []
    [request] = executor.requests
    assert request.url == "https://deepseek.test/v1/tools/search"
    assert _candidate_summaries(caplog) == [
        {
            "provider": "deepseek",
            "stage": "search",
            "phase": "adapter",
            "received": len(results),
            "accepted": 0,
            "rejected": len(results),
            "rejection_counts": rejections,
            "rewritten": 0,
            "processed": len(results),
            "unprocessed": 0,
        }
    ]


@pytest.mark.parametrize("field", ["url", "title", "summary", "snippet"])
async def test_deepseek_search_rejects_invalid_projected_unicode(
    field: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    malformed: dict[str, object] = {
        "url": "https://example.test/bad",
        "title": "Title",
        "snippet": "Snippet",
        field: chr(0xD800),
    }
    executor = RecordingJsonExecutor(
        [{"results": [malformed, {"url": "https://example.test/good", "title": "Good"}]}]
    )

    assert await _adapter(executor).web.search("query") == [
        KeywordSearchHit("https://example.test/good", "Good")
    ]
    assert len(executor.requests) == 1
    assert _candidate_summaries(caplog) == [
        {
            "provider": "deepseek",
            "stage": "search",
            "phase": "adapter",
            "received": 2,
            "accepted": 1,
            "rejected": 1,
            "rejection_counts": {"invalid_record": 1},
            "rewritten": 0,
            "processed": 2,
            "unprocessed": 0,
        }
    ]


async def test_deepseek_search_leaves_body_unicode_to_staging(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    body = "Natural body " + chr(0xD800)
    executor = RecordingJsonExecutor(
        [
            {
                "results": [
                    {
                        "url": "https://example.test/article",
                        "title": "Title",
                        "summary": "Selected summary",
                        "snippet": chr(0xD800),
                        "content": body,
                    }
                ]
            }
        ]
    )

    assert await _adapter(executor).web.search("query") == [
        KeywordSearchHit(
            "https://example.test/article", "Title", "Selected summary", raw_content=body
        )
    ]
    assert len(executor.requests) == 1
    assert _candidate_summaries(caplog) == [
        {
            "provider": "deepseek",
            "stage": "search",
            "phase": "adapter",
            "received": 1,
            "accepted": 1,
            "rejected": 0,
            "rejection_counts": {},
            "rewritten": 0,
            "processed": 1,
            "unprocessed": 0,
        }
    ]


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        "PRIVATE_ROOT",
        False,
        0,
        {},
        {"results": None},
        {"results": {}},
        {"results": "PRIVATE_RESULTS"},
        {"results": False},
        {"results": 0},
    ],
    ids=[
        "null-root",
        "array-root",
        "text-root",
        "boolean-root",
        "number-root",
        "missing-results",
        "null-results",
        "object-results",
        "text-results",
        "boolean-results",
        "number-results",
    ],
)
async def test_deepseek_search_rejects_invalid_envelope(
    payload: object, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    executor = RecordingJsonExecutor([payload])

    with pytest.raises(ExecutionFailure) as caught:
        await _adapter(executor).web.search("PRIVATE_QUERY")

    assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
    assert caught.value.diagnostics["category"] == "invalid_envelope"
    assert caught.value.diagnostics["semantic_result"] == "unknown"
    assert "PRIVATE_" not in str(caught.value)
    assert "PRIVATE_" not in repr(caught.value.diagnostics)
    assert len(executor.requests) == 1
    assert _candidate_summaries(caplog) == []


@pytest.mark.parametrize(
    ("error", "category"),
    [
        ({}, "provider_response"),
        (
            {
                "code": "quota",
                "type": "api_error",
                "message": "PRIVATE_VENDOR_MESSAGE",
                "param": "PRIVATE_VENDOR_PARAM",
                "nested": {"message": "PRIVATE_NESTED_MESSAGE"},
            },
            "provider_response",
        ),
        (False, "invalid_envelope"),
        (0, "invalid_envelope"),
        ("", "invalid_envelope"),
        ([], "invalid_envelope"),
        ("PRIVATE_ERROR", "invalid_envelope"),
    ],
    ids=["empty-object", "vendor-error", "false", "zero", "empty-string", "array", "text"],
)
@pytest.mark.parametrize(
    "result_fields",
    [
        {"results": [{"url": "https://example.test/usable"}]},
        {},
        {"results": None},
        {"results": {}},
    ],
    ids=["valid-results", "missing-results", "null-results", "invalid-results"],
)
async def test_deepseek_search_error_takes_precedence(
    error: object,
    category: str,
    result_fields: dict[str, object],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    executor = RecordingJsonExecutor([{"error": error, **result_fields}])

    with pytest.raises(ExecutionFailure) as caught:
        await _adapter(executor).web.search("PRIVATE_QUERY")

    assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
    assert caught.value.diagnostics["category"] == category
    assert caught.value.diagnostics["semantic_result"] == (
        "error" if category == "provider_response" else "unknown"
    )
    assert "PRIVATE_" not in str(caught.value)
    assert "PRIVATE_" not in repr(caught.value.diagnostics)
    assert "upstream_message" not in caught.value.diagnostics
    assert len(executor.requests) == 1
    assert _candidate_summaries(caplog) == []


@pytest.mark.parametrize("error_fields", [{}, {"error": None}], ids=["missing", "null"])
async def test_deepseek_search_allows_missing_or_null_error(
    error_fields: dict[str, object],
) -> None:
    executor = RecordingJsonExecutor(
        [{"results": [{"url": "https://example.test/usable"}], **error_fields}]
    )

    assert await _adapter(executor).web.search("query") == [
        KeywordSearchHit("https://example.test/usable")
    ]
    assert len(executor.requests) == 1


@pytest.mark.parametrize("length", [8192, 8193], ids=["at-limit", "over-limit"])
async def test_deepseek_fetch_enforces_url_character_limit(length: int) -> None:
    prefix = "https://example.test/PRIVATE_TARGET_"
    target = normalize_url("  " + prefix + "界" * (length - len(prefix)) + "  ")
    assert len(target) == length
    executor = RecordingJsonExecutor([{"content": "# Native Markdown"}])
    adapter = _adapter(executor)

    if length == 8192:
        assert await adapter.reader.fetch(target) == URLFetchCandidate(
            raw_content="# Native Markdown", content="# Native Markdown"
        )
        [request] = executor.requests
        assert request.json_body == {"url": str(target)}
    else:
        with pytest.raises(ExecutionFailure) as caught:
            await adapter.reader.fetch(target)
        assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
        assert caught.value.message == "deepseek/fetch: URL must contain at most 8192 characters"
        assert str(target) not in str(caught.value)
        assert "PRIVATE_" not in repr(caught.value.diagnostics)
        assert executor.requests == []


@pytest.mark.parametrize(
    "authority",
    [
        "PRIVATE_USERNAME@example.test",
        "PRIVATE_USERNAME:PRIVATE_PASSWORD@example.test",
        "PRIVATE%5FUSERNAME@example.test",
        "PRIVATE%5FUSERNAME:PRIVATE%5FPASSWORD@example.test",
        ":PRIVATE_PASSWORD@example.test",
        "PRIVATE_USERNAME:@example.test",
        ":@example.test",
        "@example.test",
    ],
    ids=[
        "username",
        "username-password",
        "encoded-username",
        "encoded-username-password",
        "empty-username",
        "empty-password",
        "empty-username-password",
        "empty-userinfo",
    ],
)
async def test_deepseek_fetch_rejects_all_userinfo_forms(authority: str) -> None:
    target = normalize_url(f"https://{authority}/article")
    executor = RecordingJsonExecutor([{"content": "# Native Markdown"}])

    with pytest.raises(ExecutionFailure) as caught:
        await _adapter(executor).reader.fetch(target)

    assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
    assert caught.value.message == "deepseek/fetch: URL must not contain userinfo"
    assert str(target) not in str(caught.value)
    assert authority not in str(caught.value)
    assert "PRIVATE" not in str(caught.value)
    assert str(target) not in repr(caught.value.diagnostics)
    assert authority not in repr(caught.value.diagnostics)
    assert "PRIVATE" not in repr(caught.value.diagnostics)
    assert executor.requests == []


@pytest.mark.parametrize(
    "target_text",
    [
        "https://example.test/path@segment",
        "https://example.test/article?contact=reader@example.test",
        "https://example.test/path@segment?contact=reader@example.test",
    ],
    ids=["path", "query", "path-query"],
)
async def test_deepseek_fetch_allows_at_in_path_or_query(target_text: str) -> None:
    target = normalize_url(target_text)
    executor = RecordingJsonExecutor([{"content": "# Native Markdown"}])

    assert await _adapter(executor).reader.fetch(target) == URLFetchCandidate(
        raw_content="# Native Markdown", content="# Native Markdown"
    )
    [request] = executor.requests
    assert request.json_body == {"url": str(target)}


@pytest.mark.parametrize(
    "title_fields",
    [
        {},
        {"title": None},
        {"title": ""},
        {"title": " \t\n"},
        {"title": "Native page"},
        {"title": []},
        {"title": {}},
        {"title": False},
        {"title": 0},
    ],
    ids=["missing", "null", "empty", "blank", "native", "array", "object", "boolean", "number"],
)
async def test_deepseek_fetch_accepts_markdown_without_response_url(
    title_fields: dict[str, object],
) -> None:
    markdown = "# Native café 文档\n"
    executor = RecordingJsonExecutor(
        [{"content": markdown, "metadata": {"unexpected": [False]}, **title_fields}]
    )
    target = normalize_url("https://example.test/original-target")

    assert await _adapter(executor).reader.fetch(target) == URLFetchCandidate(
        raw_content=markdown, content=markdown
    )
    [request] = executor.requests
    assert request.url == "https://deepseek.test/v1/tools/fetch"
    assert request.json_body == {"url": "https://example.test/original-target"}


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        "PRIVATE_ROOT",
        False,
        0,
        {},
        {"content": None},
        {"content": []},
        {"content": {"text": "PRIVATE_CONTENT"}},
        {"content": False},
        {"content": 0},
    ],
    ids=[
        "null-root",
        "array-root",
        "text-root",
        "boolean-root",
        "number-root",
        "missing-content",
        "null-content",
        "array-content",
        "object-content",
        "boolean-content",
        "number-content",
    ],
)
async def test_deepseek_fetch_requires_string_content(payload: object) -> None:
    executor = RecordingJsonExecutor([payload])

    with pytest.raises(ExecutionFailure) as caught:
        await _adapter(executor).reader.fetch(normalize_url("https://example.test/PRIVATE_TARGET"))

    assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
    assert caught.value.diagnostics["category"] == "invalid_envelope"
    assert caught.value.diagnostics["semantic_result"] == "error"
    assert "PRIVATE_" not in str(caught.value)
    assert "PRIVATE_" not in repr(caught.value.diagnostics)
    assert len(executor.requests) == 1


@pytest.mark.parametrize("markdown", ["", " ", "\t\r\n", " \t\n\u3000"])
async def test_deepseek_fetch_distinguishes_empty_content(markdown: str) -> None:
    executor = RecordingJsonExecutor([{"content": markdown}])

    with pytest.raises(ExecutionFailure) as caught:
        await _adapter(executor).reader.fetch(normalize_url("https://example.test/article"))

    assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
    assert caught.value.message == "deepseek/fetch: content must be non-empty"
    assert caught.value.diagnostics["category"] == "invalid_envelope"
    assert caught.value.diagnostics["semantic_result"] == "empty"
    assert len(executor.requests) == 1


@pytest.mark.parametrize(
    "invalid", [chr(0xD800), chr(0xDFFF)], ids=["high-surrogate", "low-surrogate"]
)
async def test_deepseek_fetch_rejects_unencodable_markdown(invalid: str) -> None:
    markdown = "# PRIVATE_MARKDOWN\n" + invalid
    executor = RecordingJsonExecutor([{"content": markdown}])

    with pytest.raises(ExecutionFailure) as caught:
        await _adapter(executor).reader.fetch(normalize_url("https://example.test/article"))

    assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
    assert caught.value.message == "deepseek/fetch: content must be valid UTF-8"
    assert caught.value.diagnostics["category"] == "invalid_envelope"
    assert caught.value.diagnostics["semantic_result"] == "error"
    assert "PRIVATE_" not in str(caught.value)
    assert "PRIVATE_" not in repr(caught.value.diagnostics)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert len(executor.requests) == 1


@pytest.mark.parametrize(
    ("error", "category"),
    [
        ({}, "provider_response"),
        (
            {
                "code": "quota",
                "type": "api_error",
                "message": "PRIVATE_VENDOR_MESSAGE",
                "param": "PRIVATE_VENDOR_PARAM",
                "nested": {"content": "PRIVATE_NESTED_CONTENT"},
            },
            "provider_response",
        ),
        (False, "invalid_envelope"),
        (0, "invalid_envelope"),
        ("", "invalid_envelope"),
        ([], "invalid_envelope"),
        (["PRIVATE_ERROR"], "invalid_envelope"),
        ("PRIVATE_ERROR", "invalid_envelope"),
    ],
    ids=[
        "empty-object",
        "vendor-error",
        "false",
        "zero",
        "empty-string",
        "empty-array",
        "array",
        "text",
    ],
)
@pytest.mark.parametrize(
    "content_fields",
    [{"content": "# Usable body"}, {}, {"content": ""}],
    ids=["valid-content", "missing-content", "empty-content"],
)
async def test_deepseek_fetch_error_takes_precedence(
    error: object, category: str, content_fields: dict[str, object]
) -> None:
    executor = RecordingJsonExecutor([{"error": error, **content_fields}])

    with pytest.raises(ExecutionFailure) as caught:
        await _adapter(executor).reader.fetch(normalize_url("https://example.test/PRIVATE_TARGET"))

    assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
    assert caught.value.diagnostics["category"] == category
    assert caught.value.diagnostics["semantic_result"] == "error"
    assert caught.value.message == (
        "deepseek/fetch: provider reported failure"
        if category == "provider_response"
        else "deepseek/fetch: error must be an object"
    )
    assert "PRIVATE_" not in str(caught.value)
    assert "PRIVATE_" not in repr(caught.value.diagnostics)
    assert "upstream_message" not in caught.value.diagnostics
    assert len(executor.requests) == 1


@pytest.mark.parametrize("error_fields", [{}, {"error": None}], ids=["missing", "null"])
async def test_deepseek_fetch_allows_missing_or_null_error(
    error_fields: dict[str, object],
) -> None:
    markdown = "# Native Markdown\n"
    executor = RecordingJsonExecutor([{"content": markdown, **error_fields}])

    assert await _adapter(executor).reader.fetch(
        normalize_url("https://example.test/article")
    ) == URLFetchCandidate(raw_content=markdown, content=markdown)
    assert len(executor.requests) == 1


async def test_deepseek_fetch_preserves_original_markdown() -> None:
    markdown = (
        " \r\n# Original café 文档\n\n"
        "Error: access denied is an example message, not an envelope.\n\n"
        "```json\n"
        '{"error": {"message": "Example error"}, "content": "Example body"}\n'
        "```\n\n"
        "    result = {'error': True}\n\n"
        "<div>Keep this inline HTML unchanged.</div>\n"
        "\t \r\n"
    )
    executor = RecordingJsonExecutor([{"title": "Page title", "content": markdown}])
    target = normalize_url("https://example.test/original-target?keep=1")

    assert await _adapter(executor).reader.fetch(target) == URLFetchCandidate(
        raw_content=markdown, content=markdown
    )
    [request] = executor.requests
    assert (request.method, request.url, request.stage) == (
        "POST",
        "https://deepseek.test/v1/tools/fetch",
        "fetch",
    )
    assert request.json_body == {"url": "https://example.test/original-target?keep=1"}


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (
            {"content": "# Native Markdown"},
            {"semantic_result": "success", "response_kind": "object"},
        ),
        (
            {"content": " \t\n"},
            {
                "category": "invalid_envelope",
                "semantic_result": "empty",
                "response_kind": "object",
            },
        ),
        (
            {"content": "# Native Markdown", "error": {"message": "PRIVATE_VENDOR_MESSAGE"}},
            {
                "category": "provider_response",
                "semantic_result": "error",
                "response_kind": "object",
            },
        ),
        (
            {"content": "# Native Markdown", "error": False},
            {"category": "invalid_envelope", "semantic_result": "error"},
        ),
    ],
    ids=["success", "empty", "provider-error", "malformed-error"],
)
async def test_deepseek_fetch_attaches_parser_diagnostics_without_body_previews(
    payload: object, expected: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    executor = RecordingJsonExecutor([{"content": "# Native Markdown"}])
    request_json = AsyncMock(wraps=executor.request_json)
    monkeypatch.setattr(executor, "request_json", request_json)
    target = normalize_url("https://example.test/article")

    assert await _adapter(executor).reader.fetch(target) == URLFetchCandidate(
        raw_content="# Native Markdown", content="# Native Markdown"
    )

    request_json.assert_awaited_once_with(
        "POST",
        "https://deepseek.test/v1/tools/fetch",
        stage="fetch",
        headers={"Authorization": "Bearer DEEPSEEK_TEST_KEY"},
        json_body={"url": str(target)},
        response_diagnostics=ANY,
        preview_bodies=False,
        private_options=False,
    )
    assert request_json.await_args is not None
    diagnostics = request_json.await_args.kwargs["response_diagnostics"]
    assert diagnostics(json_response_context(httpx.Response(200, json=payload))) == expected


@pytest.fixture
def deepseek_log(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> tuple[logging.Logger, io.StringIO]:
    logger, stream = structured_test_logger(
        "tests.deepseek.http",
        secrets=[SecretValue("DEEPSEEK_TEST_KEY"), SecretValue("PRIVATE_AUTH EXAMPLE+/%?")],
    )
    adapter_logger = logging.getLogger("agent_search_gateway.providers.native.deepseek")
    monkeypatch.setattr(adapter_logger, "handlers", logger.handlers)
    monkeypatch.setattr(adapter_logger, "propagate", True)
    monkeypatch.setattr(logger, "propagate", True)
    caplog.set_level(logging.DEBUG, logger=adapter_logger.name)
    caplog.set_level(logging.DEBUG)
    return logger, stream


async def _invoke_stage(
    adapter: WebEndpoints[DeepSeekSearch, DeepSeekFetch],
    stage: str,
    *,
    query: str = "query",
    target: str = "https://example.test/article",
) -> list[KeywordSearchHit] | URLFetchCandidate:
    if stage == "search":
        return await adapter.web.search(query)
    return await adapter.reader.fetch(normalize_url(target))


def _usable_payload() -> dict[str, object]:
    return {
        "results": [{"url": "https://example.test/article", "title": "Article"}],
        "content": "# Native Markdown",
    }


def _expected_result(stage: str) -> list[KeywordSearchHit] | URLFetchCandidate:
    if stage == "search":
        return [KeywordSearchHit("https://example.test/article", "Article")]
    return URLFetchCandidate("# Native Markdown", "# Native Markdown")


def _event_fields(caplog: pytest.LogCaptureFixture, event: str) -> list[dict[str, object]]:
    return [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == event
    ]


@pytest.mark.parametrize("stage", ["search", "fetch"])
@pytest.mark.parametrize(
    ("code", "error_type", "selected"),
    [
        ("quota", "api_error", {"upstream_code": "quota", "upstream_type": "api_error"}),
        (429, 7, {"upstream_code": "429", "upstream_type": "7"}),
        ({"value": "PRIVATE_NESTED_CODE"}, ["PRIVATE_NESTED_TYPE"], {}),
        (True, False, {}),
        (None, None, {}),
        (
            "rate-limit_429",
            "invalid_request_error",
            {"upstream_code": "rate-limit_429", "upstream_type": "invalid_request_error"},
        ),
        ("PRIVATE_CODE message", "PRIVATE_TYPE with spaces", {}),
        ("PRIVATE_CODE%20encoded", "PRIVATE_TYPE+encoded", {}),
        ("", "x" * 129, {}),
        (1.5, 2.5, {}),
        ("c" * 128, None, {"upstream_code": "c" * 128}),
        ("DEEPSEEK_TEST_KEY", None, {"upstream_code": "DEEPSEEK_TEST_KEY"}),
    ],
    ids=[
        "text",
        "integer",
        "nested",
        "boolean",
        "null",
        "identifier",
        "free-form",
        "encoded",
        "empty-or-long",
        "float",
        "identifier-limit",
        "redacted-identifier",
    ],
)
async def test_deepseek_selects_only_scalar_error_diagnostics(
    stage: str,
    code: object,
    error_type: object,
    selected: dict[str, str],
    caplog: pytest.LogCaptureFixture,
    deepseek_log: tuple[logging.Logger, io.StringIO],
) -> None:
    logger, stream = deepseek_log
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                **_usable_payload(),
                "error": {
                    "code": code,
                    "type": error_type,
                    "message": "PRIVATE_VENDOR_MESSAGE",
                    "param": "PRIVATE_VENDOR_PARAM",
                    "nested": {"message": "PRIVATE_NESTED_MESSAGE"},
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        adapter = _adapter(
            HttpExecutor(client, RetryPolicy(3, 0, 0, 5), provider_name="deepseek", logger=logger)
        )
        with pytest.raises(ExecutionFailure) as caught:
            await _invoke_stage(adapter, stage)

    assert caught.value.message == f"deepseek/{stage}: provider reported failure"
    assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
    assert len(requests) == 1
    diagnostic, _ = assert_safe_response_diagnostic(caplog, "error")
    for fields in (diagnostic, caught.value.diagnostics):
        assert fields["category"] == "provider_response"
        assert fields["response_kind"] == "object"
        assert {
            key: value.text for key, value in fields.items() if isinstance(value, DiagnosticText)
        } == selected
        assert "upstream_message" not in fields
    surfaced = f"{caught.value}\n{caught.value!r}\n{caught.value.diagnostics!r}"
    for forbidden in ("PRIVATE_", "DEEPSEEK_TEST_KEY"):
        assert forbidden not in surfaced
        assert forbidden not in stream.getvalue()
    assert _candidate_summaries(caplog) == []


@pytest.mark.parametrize("stage", ["search", "fetch"])
@pytest.mark.parametrize(
    "body",
    [
        _usable_payload(),
        {**_usable_payload(), "error": {"code": 429, "message": "PRIVATE_VENDOR_MESSAGE"}},
        {**_usable_payload(), "error": False},
        {"results": {}, "content": None},
        [],
        "PRIVATE_INVALID_JSON",
    ],
    ids=["usable", "declared-error", "malformed-error", "invalid-fields", "array", "not-json"],
)
async def test_deepseek_status_diagnostics_follow_outer_http_status(
    stage: str,
    body: object,
    caplog: pytest.LogCaptureFixture,
    deepseek_log: tuple[logging.Logger, io.StringIO],
) -> None:
    logger, _ = deepseek_log
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return (
            httpx.Response(400, text=body)
            if isinstance(body, str)
            else httpx.Response(400, json=body)
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        adapter = _adapter(
            HttpExecutor(client, RetryPolicy(3, 0, 0, 5), provider_name="deepseek", logger=logger)
        )
        with pytest.raises(HttpStatusFailure) as caught:
            await _invoke_stage(adapter, stage)

    assert len(requests) == 1
    assert caught.value.status_code == 400
    assert caught.value.message == f"deepseek/{stage}: HTTP status 400"
    diagnostic, _ = assert_safe_response_diagnostic(caplog, "error")
    for fields in (diagnostic, caught.value.diagnostics):
        assert fields["category"] == "http_status"
        assert fields["http_status"] == 400
        assert "upstream_message" not in fields
    assert _candidate_summaries(caplog) == []


@pytest.mark.parametrize("stage", ["search", "fetch"])
@pytest.mark.parametrize("status", [400, 401, 402, 403, 404, 413])
async def test_deepseek_terminal_status_is_not_retried(
    stage: str,
    status: int,
    caplog: pytest.LogCaptureFixture,
    deepseek_log: tuple[logging.Logger, io.StringIO],
) -> None:
    logger, _ = deepseek_log
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status, json=_usable_payload())

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        adapter = _adapter(
            HttpExecutor(client, RetryPolicy(4, 0, 0, 5), provider_name="deepseek", logger=logger)
        )
        with pytest.raises(HttpStatusFailure) as caught:
            await _invoke_stage(adapter, stage)

    assert caught.value.status_code == status
    assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
    assert caught.value.message == f"deepseek/{stage}: HTTP status {status}"
    assert caught.value.diagnostics["category"] == "http_status"
    assert len(requests) == 1
    assert _event_fields(caplog, "http_retrying") == []
    assert _candidate_summaries(caplog) == []


@pytest.mark.parametrize("stage", ["search", "fetch"])
@pytest.mark.parametrize("recover", [True, False], ids=["recovery", "exhaustion"])
@pytest.mark.parametrize(
    "failure",
    [408, 429, 500, 504, httpx.ConnectError, httpx.ReadTimeout],
    ids=["408", "429", "500", "504", "connect", "timeout"],
)
async def test_deepseek_status_and_transport_retries_share_bounded_permits(
    stage: str,
    recover: bool,
    failure: int | type[httpx.TransportError],
    caplog: pytest.LogCaptureFixture,
    deepseek_log: tuple[logging.Logger, io.StringIO],
) -> None:
    logger, _ = deepseek_log
    clock = ManualClock()
    gate = RateGate(
        ResolvedRatePolicy(windows=(ResolvedRateWindow(3, 60),)),
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    requests: list[httpx.Request] = []
    sleep = AsyncMock()

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if recover and len(requests) == 3:
            return httpx.Response(200, json=_usable_payload())
        if isinstance(failure, int):
            return httpx.Response(failure, json=_usable_payload())
        raise failure("PRIVATE_TRANSPORT_MESSAGE", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        adapter = _adapter(
            HttpExecutor(
                client,
                RetryPolicy(3, 0, 0, 5),
                provider_name="deepseek",
                logger=logger,
                rate_gate=gate,
                monotonic=clock.monotonic,
                sleep=sleep,
            )
        )
        with json_decode_calls() as calls:
            if recover:
                assert await _invoke_stage(adapter, stage) == _expected_result(stage)
            else:
                with pytest.raises(ExecutionFailure) as caught:
                    await _invoke_stage(adapter, stage)
                assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
                if isinstance(failure, int):
                    assert isinstance(caught.value, HttpStatusFailure)
                    assert caught.value.status_code == failure
                    assert caught.value.diagnostics["category"] == "http_status"
                else:
                    assert caught.value.message == f"deepseek/{stage}: HTTP transport failure"
                    assert isinstance(caught.value.__cause__, failure)

    expected = [failure] * (2 if recover else 3) if isinstance(failure, int) else []
    assert [raw.status_code for raw in calls] == expected + ([200] if recover else [])
    assert len(requests) == 3
    assert sleep.await_count == 2
    assert [call.args for call in sleep.await_args_list] == [(0,), (0,)]
    assert gate.next_available_in_seconds() == 60
    assert len(_event_fields(caplog, "rate_limit_acquired")) == 3
    assert [fields["attempt"] for fields in _event_fields(caplog, "http_attempt_started")] == [
        1,
        2,
        3,
    ]
    assert len(_event_fields(caplog, "http_retrying")) == 2
    assert len(_candidate_summaries(caplog)) == int(recover and stage == "search")


@pytest.mark.parametrize("stage", ["search", "fetch"])
async def test_deepseek_retry_after_and_rate_wait_use_injected_clock(
    stage: str,
    caplog: pytest.LogCaptureFixture,
    deepseek_log: tuple[logging.Logger, io.StringIO],
) -> None:
    logger, stream = deepseek_log
    clock = ManualClock()
    gate = RateGate(
        ResolvedRatePolicy(windows=(ResolvedRateWindow(1, 3),)),
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    sends: list[float] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sends.append(clock.now)
        if len(sends) == 1:
            return httpx.Response(429, headers={"Retry-After": "2"}, json=_usable_payload())
        return httpx.Response(200, json=_usable_payload())

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        adapter = _adapter(
            HttpExecutor(
                client,
                RetryPolicy(2, 0, 0, 5),
                provider_name="deepseek",
                logger=logger,
                rate_gate=gate,
                monotonic=clock.monotonic,
                sleep=clock.sleep,
            )
        )
        task = asyncio.create_task(_invoke_stage(adapter, stage))
        await asyncio.sleep(0)
        assert sends == [0]
        assert list(clock.sleepers.values()) == [2]
        await clock.advance_to(2)
        assert sends == [0]
        assert list(clock.sleepers.values()) == [3]
        await clock.advance_to(3)
        assert await asyncio.wait_for(task, 1) == _expected_result(stage)

    assert sends == [0, 3]
    assert gate.next_available_in_seconds() == 3
    assert len(_event_fields(caplog, "rate_limit_acquired")) == 2
    [retry] = _event_fields(caplog, "http_retrying")
    assert retry["delay_ms"] == 2000
    assert retry["delay_source"] == "retry_after"
    assert "delay_source=retry_after" in stream.getvalue()


@pytest.mark.parametrize("stage", ["search", "fetch"])
@pytest.mark.parametrize(
    ("status", "body"), [(200, "PRIVATE_INVALID_JSON"), (204, "")], ids=["invalid-json", "204"]
)
async def test_deepseek_decode_failures_are_protocol_errors_without_retry(
    stage: str,
    status: int,
    body: str,
    caplog: pytest.LogCaptureFixture,
    deepseek_log: tuple[logging.Logger, io.StringIO],
) -> None:
    logger, stream = deepseek_log
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status, text=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        adapter = _adapter(
            HttpExecutor(client, RetryPolicy(3, 0, 0, 5), provider_name="deepseek", logger=logger)
        )
        with json_decode_calls() as calls, pytest.raises(ProtocolFailure) as caught:
            await _invoke_stage(adapter, stage)

    assert [raw.status_code for raw in calls] == [status]
    assert isinstance(caught.value.__cause__, ValueError)
    assert caught.value.code is ErrorCode.PROTOCOL_ERROR
    assert caught.value.message == f"deepseek/{stage}: response was not valid JSON"
    assert caught.value.diagnostics["category"] == "decode"
    assert len(requests) == 1
    diagnostic, _ = assert_safe_response_diagnostic(caplog, "unknown")
    assert diagnostic["category"] == "decode"
    assert diagnostic["http_status"] == status
    assert "PRIVATE_" not in stream.getvalue()
    assert _event_fields(caplog, "http_retrying") == []
    assert _candidate_summaries(caplog) == []


@pytest.mark.parametrize("stage", ["search", "fetch"])
@pytest.mark.parametrize(
    ("payload", "category", "reason"),
    [
        ([], "invalid_envelope", "response must be an object"),
        ({}, "invalid_envelope", None),
        ({"results": None, "content": None}, "invalid_envelope", None),
        ({**_usable_payload(), "error": False}, "invalid_envelope", "error must be an object"),
        (
            {**_usable_payload(), "error": {"code": 429, "type": "rate_limit"}},
            "provider_response",
            "provider reported failure",
        ),
    ],
    ids=["array", "missing-fields", "null-fields", "malformed-error", "payload-429"],
)
async def test_deepseek_http_200_parser_failure_never_retries(
    stage: str,
    payload: object,
    category: str,
    reason: str | None,
    caplog: pytest.LogCaptureFixture,
    deepseek_log: tuple[logging.Logger, io.StringIO],
) -> None:
    logger, _ = deepseek_log
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        adapter = _adapter(
            HttpExecutor(client, RetryPolicy(3, 0, 0, 5), provider_name="deepseek", logger=logger)
        )
        with pytest.raises(ExecutionFailure) as caught:
            await _invoke_stage(adapter, stage)

    reason = reason or (
        "results must be an array" if stage == "search" else "content must be a string"
    )
    assert caught.value.message == f"deepseek/{stage}: {reason}"
    assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
    assert not isinstance(caught.value, HttpStatusFailure)
    semantic = "error" if stage == "fetch" or category == "provider_response" else "unknown"
    diagnostic, _ = assert_safe_response_diagnostic(caplog, semantic)
    assert diagnostic["category"] == category
    assert diagnostic["http_status"] == 200
    assert caught.value.diagnostics["category"] == category
    assert caught.value.diagnostics["semantic_result"] == semantic
    assert len(requests) == 1
    assert _event_fields(caplog, "http_retrying") == []
    assert _candidate_summaries(caplog) == []


@pytest.mark.parametrize(
    ("results", "accepted", "rejections"),
    [
        ([], 0, {}),
        ([{}, False], 0, {"missing_url": 1, "invalid_record": 1}),
        (
            [{"url": "https://example.test/article", "title": "Article"}, {}, False],
            1,
            {"missing_url": 1, "invalid_record": 1},
        ),
    ],
    ids=["empty", "all-rejected", "partial"],
)
async def test_deepseek_search_diagnostics_emit_one_candidate_summary(
    results: list[object],
    accepted: int,
    rejections: dict[str, int],
    caplog: pytest.LogCaptureFixture,
    deepseek_log: tuple[logging.Logger, io.StringIO],
) -> None:
    logger, _ = deepseek_log
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"results": results})
        )
    ) as client:
        adapter = _adapter(
            HttpExecutor(client, RetryPolicy(3, 0, 0, 5), provider_name="deepseek", logger=logger)
        )
        assert await adapter.web.search("query") == (
            [KeywordSearchHit("https://example.test/article", "Article")] if accepted else []
        )

    diagnostic, _ = assert_safe_response_diagnostic(caplog, "success")
    assert diagnostic["response_kind"] == "object"
    assert "category" not in diagnostic
    assert _candidate_summaries(caplog) == [
        {
            "provider": "deepseek",
            "stage": "search",
            "phase": "adapter",
            "received": len(results),
            "accepted": accepted,
            "rejected": len(results) - accepted,
            "rejection_counts": rejections,
            "rewritten": 0,
            "processed": len(results),
            "unprocessed": 0,
        }
    ]


@pytest.mark.parametrize("stage", ["search", "fetch"])
@pytest.mark.parametrize("point", ["callback", "extraction"])
@pytest.mark.parametrize("outcome", ["success", "provider-error", "malformed-error", "http-status"])
async def test_deepseek_diagnostic_exceptions_preserve_outcomes(
    stage: str,
    point: str,
    outcome: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    deepseek_log: tuple[logging.Logger, io.StringIO],
) -> None:
    logger, stream = deepseek_log
    broken_diagnostic = Mock(side_effect=RuntimeError("PRIVATE_DIAGNOSTIC_FAILURE"))
    module = stage if point == "callback" else "common"
    symbol = f"_{stage}_response_diagnostics" if point == "callback" else "_error_diagnostics"
    monkeypatch.setattr(
        f"agent_search_gateway.providers.native.deepseek.{module}.{symbol}", broken_diagnostic
    )
    payload = _usable_payload()
    if outcome != "success":
        payload["error"] = False if outcome == "malformed-error" else {"code": 429}
    status = 401 if outcome == "http-status" else 200
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status, json=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        adapter = _adapter(
            HttpExecutor(client, RetryPolicy(3, 0, 0, 5), provider_name="deepseek", logger=logger)
        )
        if outcome == "success":
            assert await _invoke_stage(adapter, stage) == _expected_result(stage)
        else:
            with pytest.raises(ExecutionFailure) as caught:
                await _invoke_stage(adapter, stage)
            reason = {
                "provider-error": "provider reported failure",
                "malformed-error": "error must be an object",
                "http-status": "HTTP status 401",
            }[outcome]
            assert caught.value.message == f"deepseek/{stage}: {reason}"
            assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
            if outcome == "http-status":
                assert isinstance(caught.value, HttpStatusFailure)
                assert caught.value.status_code == 401
            else:
                assert caught.value.diagnostics["category"] == (
                    "provider_response" if outcome == "provider-error" else "invalid_envelope"
                )
            assert "PRIVATE_" not in f"{caught.value!r}{caught.value.diagnostics!r}"

    if point == "callback" or outcome in {"provider-error", "http-status"}:
        assert broken_diagnostic.call_count >= 1
    else:
        broken_diagnostic.assert_not_called()
    assert len(requests) == 1
    assert "PRIVATE_" not in stream.getvalue()
    assert _event_fields(caplog, "http_retrying") == []
    assert len(_candidate_summaries(caplog)) == int(outcome == "success" and stage == "search")


@pytest.mark.parametrize("stage", ["search", "fetch"])
@pytest.mark.parametrize("point", ["callback", "extraction"])
async def test_deepseek_diagnostic_cancellation_is_not_caught(
    stage: str,
    point: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    deepseek_log: tuple[logging.Logger, io.StringIO],
) -> None:
    logger, _ = deepseek_log
    cancellation = asyncio.CancelledError()
    module = stage if point == "callback" else "common"
    symbol = f"_{stage}_response_diagnostics" if point == "callback" else "_error_diagnostics"
    monkeypatch.setattr(
        f"agent_search_gateway.providers.native.deepseek.{module}.{symbol}",
        Mock(side_effect=cancellation),
    )
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={**_usable_payload(), "error": {"code": 429}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        adapter = _adapter(
            HttpExecutor(client, RetryPolicy(3, 0, 0, 5), provider_name="deepseek", logger=logger)
        )
        with pytest.raises(asyncio.CancelledError) as caught:
            await _invoke_stage(adapter, stage)

    assert caught.value is cancellation
    assert len(requests) == 1
    assert _event_fields(caplog, "http_retrying") == []
    assert _candidate_summaries(caplog) == []


@pytest.mark.parametrize("stage", ["search", "fetch"])
@pytest.mark.parametrize(
    "outcome",
    ["success", "http-status", "provider-error", "malformed-error", "decode", "transport"],
)
async def test_deepseek_redaction_and_disabled_previews_cover_complete_debug_log(
    stage: str,
    outcome: str,
    caplog: pytest.LogCaptureFixture,
    deepseek_log: tuple[logging.Logger, io.StringIO],
) -> None:
    logger, stream = deepseek_log
    secret = SecretValue("PRIVATE_AUTH EXAMPLE+/%?")
    credential = secret.reveal()
    encodings = {
        credential,
        f"Bearer {credential}",
        quote(credential, safe=""),
        quote_plus(credential),
        quote(quote_plus(credential), safe=""),
    }
    page = "# PRIVATE_PAGE_BODY\n" + "\n".join(sorted(encodings))
    vendor_error = {
        "code": quote_plus(credential),
        "type": f"Bearer {credential}",
        "message": "PRIVATE_VENDOR_MESSAGE\n" + page,
        "param": "PRIVATE_VENDOR_PARAM",
        "nested": {"message": "PRIVATE_NESTED_MESSAGE", "content": page},
    }
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if outcome == "transport":
            raise httpx.ConnectError(page, request=request)
        if outcome == "decode":
            return httpx.Response(200, text=page)
        payload: dict[str, object] = {
            "results": [
                {
                    "url": "https://example.test/article",
                    "title": "PRIVATE_TITLE",
                    "summary": "PRIVATE_SUMMARY",
                    "content": page,
                }
            ],
            "content": page,
            "metadata": vendor_error,
        }
        if outcome != "success":
            payload["error"] = [vendor_error] if outcome == "malformed-error" else vendor_error
        return httpx.Response(401 if outcome == "http-status" else 200, json=payload)

    surfaced = ""
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        executor = HttpExecutor(
            client, RetryPolicy(1, 0, 0, 5), provider_name="deepseek", logger=logger
        )
        adapter = WebEndpoints(
            DeepSeekSearch(
                name="deepseek",
                api_url="https://deepseek.test",
                secret=secret,
                http_executor=executor,
            ),
            DeepSeekFetch(
                name="deepseek",
                api_url="https://deepseek.test",
                secret=secret,
                http_executor=executor,
            ),
        )

        async def invoke() -> list[KeywordSearchHit] | URLFetchCandidate:
            return await _invoke_stage(
                adapter,
                stage,
                query="PRIVATE_QUERY",
                target="https://example.test/article?query=PRIVATE_TARGET",
            )

        if outcome == "success":
            assert await invoke() == (
                [
                    KeywordSearchHit(
                        "https://example.test/article",
                        "PRIVATE_TITLE",
                        "PRIVATE_SUMMARY",
                        raw_content=page,
                    )
                ]
                if stage == "search"
                else URLFetchCandidate(page, page)
            )
        else:
            with pytest.raises(ExecutionFailure) as caught:
                await invoke()
            assert caught.value.code is (
                ErrorCode.PROTOCOL_ERROR if outcome == "decode" else ErrorCode.ALL_PROVIDERS_FAILED
            )
            if outcome == "http-status":
                assert isinstance(caught.value, HttpStatusFailure)
                assert caught.value.status_code == 401
            elif outcome == "transport":
                assert isinstance(caught.value.__cause__, httpx.ConnectError)
            else:
                assert (
                    caught.value.diagnostics["category"]
                    == {
                        "provider-error": "provider_response",
                        "malformed-error": "invalid_envelope",
                        "decode": "decode",
                    }[outcome]
                )
            surfaced = f"{caught.value}\n{caught.value!r}\n{caught.value.diagnostics!r}"

    [request] = requests
    assert request.headers["Authorization"] == f"Bearer {credential}"
    logged = stream.getvalue()
    assert f"endpoint=https://deepseek.test/v1/tools/{stage}" in logged
    for forbidden in {*encodings, page, "PRIVATE_"}:
        assert forbidden not in logged
        assert forbidden not in surfaced
    [preview] = _event_fields(caplog, "upstream_body_preview")
    assert preview["request_body_preview"] is None
    assert preview["response_body_preview"] is None
    assert "event=upstream_body_preview" in logged


@pytest.mark.parametrize(
    ("stage", "query", "target", "reason"),
    [
        (
            "search",
            "PRIVATE_QUERY_" + "界" * 128,
            "https://example.test/article",
            "query must contain 1 to 128 characters and be nonblank",
        ),
        (
            "fetch",
            "query",
            "https://PRIVATE_USERNAME:PRIVATE_PASSWORD@example.test/article",
            "URL must not contain userinfo",
        ),
        (
            "fetch",
            "query",
            "https://example.test/PRIVATE_TARGET_" + "界" * 8192,
            "URL must contain at most 8192 characters",
        ),
    ],
    ids=["query-limit", "userinfo", "url-limit"],
)
async def test_deepseek_rejected_inputs_have_no_http_or_private_diagnostics(
    stage: str,
    query: str,
    target: str,
    reason: str,
    caplog: pytest.LogCaptureFixture,
    deepseek_log: tuple[logging.Logger, io.StringIO],
) -> None:
    logger, stream = deepseek_log
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=_usable_payload())

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        adapter = _adapter(
            HttpExecutor(client, RetryPolicy(3, 0, 0, 5), provider_name="deepseek", logger=logger)
        )
        with pytest.raises(ExecutionFailure) as caught:
            await _invoke_stage(adapter, stage, query=query, target=target)

    assert caught.value.message == f"deepseek/{stage}: {reason}"
    assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
    assert "PRIVATE_" not in f"{caught.value}\n{caught.value!r}\n{caught.value.diagnostics!r}"
    assert "PRIVATE_" not in stream.getvalue()
    assert caught.value.diagnostics == {}
    assert requests == []
    assert _event_fields(caplog, "http_attempt_started") == []
    assert _event_fields(caplog, "provider_response_diagnostic") == []
    assert _candidate_summaries(caplog) == []


@pytest.mark.parametrize("stage", ["search", "fetch"])
@pytest.mark.parametrize("level", [logging.WARNING, logging.DEBUG])
async def test_deepseek_retry_retains_only_current_safe_fields(
    stage: str,
    level: int,
    caplog: pytest.LogCaptureFixture,
    deepseek_log: tuple[logging.Logger, io.StringIO],
) -> None:
    logger, stream = deepseek_log
    caplog.set_level(level, logger=logger.name)
    first = httpx.Response(
        429,
        headers={"Retry-After": "2", "X-Private": "PRIVATE_HEADER"},
        json={
            "error": {
                "code": "quota",
                "type": "api_error",
                "message": "PRIVATE_REASON",
                "param": "PRIVATE_PARAMETER",
            }
        },
    )
    last = httpx.Response(503, text="PRIVATE_INVALID_JSON")
    replies = iter([first, last])
    delays: list[float] = []

    async def sleep(delay: float) -> None:
        delays.append(delay)

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: next(replies))) as client:
        adapter = _adapter(
            HttpExecutor(
                client,
                RetryPolicy(2, 0, 0, 5),
                provider_name="deepseek",
                logger=logger,
                sleep=sleep,
            )
        )
        with json_decode_calls() as calls, pytest.raises(HttpStatusFailure) as caught:
            await _invoke_stage(
                adapter, stage, query="PRIVATE_QUERY", target="https://example.org/PRIVATE_TARGET"
            )

    assert calls == [first, last]
    assert delays == [2]
    [retry] = _event_fields(caplog, "http_retrying")
    assert retry["category"] == "status" and retry["http_status"] == 429
    assert retry["response_bytes"] == len(first.content)
    assert retry["delay_source"] == "retry_after" and retry["delay_ms"] == 2000
    assert {k: v.text for k, v in retry.items() if isinstance(v, DiagnosticText)} == {
        "upstream_code": "quota",
        "upstream_type": "api_error",
    }
    assert caught.value.status_code == 503
    terminal = caught.value.diagnostics
    assert terminal["category"] == "http_status" and terminal["semantic_result"] == "error"
    assert terminal["response_bytes"] == len(last.content)
    assert not any(key.startswith("upstream_") for key in terminal)
    assert len(_event_fields(caplog, "provider_response_diagnostic")) == (
        2 if level == logging.DEBUG else 0
    )
    assert len(_event_fields(caplog, "http_failed")) == int(level == logging.DEBUG)
    [record] = [r for r in caplog.records if getattr(r, "gateway_event", None) == "http_retrying"]
    assert record.levelno == logging.WARNING
    rendered = stream.getvalue()
    assert "PRIVATE_" not in rendered and "DEEPSEEK_TEST_KEY" not in rendered
    assert "PRIVATE_" not in repr((caught.value, terminal))
    if level == logging.WARNING:
        assert "event=upstream_body_preview" not in rendered
