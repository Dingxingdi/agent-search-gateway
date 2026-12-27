import json
from pathlib import Path

import httpx
import pytest

from agent_search_gateway.contracts.inputs import BoundSearch, SearchInputs
from agent_search_gateway.contracts.options import prepare_options
from agent_search_gateway.contracts.results import KeywordSearchHit, URLFetchCandidate
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ExecutionFailure
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.native.linkup.fetch import LinkupFetch
from agent_search_gateway.providers.native.linkup.search import LinkupSearch
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.url_normalization import normalize_url
from tests.support.http import RecordingJsonExecutor
from tests.support.logging import structured_test_logger, without_debug_body_previews
from tests.support.provider_option_cases import linkup_search_options

_FIXTURES = Path(__file__).parents[2] / "fixtures/providers/linkup"


def _fixture(name: str) -> object:
    return json.loads((_FIXTURES / name).read_text(encoding="utf-8"))


async def test_linkup_adapter_maps_search_results_and_fetch_markdown() -> None:
    executor = RecordingJsonExecutor([_fixture("search.json"), _fixture("fetch.json")])
    adapter = LinkupSearch(
        name="linkup",
        api_url="https://linkup.example.test/",
        secret=SecretValue("x"),
        http_executor=executor,
    )
    fetch_adapter = LinkupFetch(
        name="linkup",
        api_url="https://linkup.example.test/",
        secret=SecretValue("x"),
        http_executor=executor,
    )
    assert await adapter.search("query", effective_options=linkup_search_options()) == [
        KeywordSearchHit(
            "https://example.com/linkup",
            "Linkup result",
            "Linkup search snippet",
        )
    ]
    assert await fetch_adapter.fetch(
        normalize_url("https://example.com/linkup")
    ) == URLFetchCandidate("<article>Linkup raw</article>", "Linkup markdown")

    search_request, fetch_request = executor.requests
    assert search_request.url == "https://linkup.example.test/v1/search"
    assert fetch_request.url == "https://linkup.example.test/v1/fetch"
    assert search_request.headers == {"Authorization": "Bearer x"}
    assert search_request.json_body == {
        "q": "query",
        "depth": "standard",
        "outputType": "searchResults",
    }
    assert fetch_request.json_body == {
        "url": "https://example.com/linkup",
        "includeRawContent": True,
    }

    bad = LinkupFetch(
        name="linkup",
        api_url="https://linkup.example.test",
        secret=SecretValue("x"),
        http_executor=RecordingJsonExecutor([{"markdown": "", "rawContent": ""}]),
    )
    with pytest.raises(ExecutionFailure):
        await bad.fetch(normalize_url("https://example.com/linkup"))


async def test_linkup_counts_malformed_name_and_content_without_logging_them(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("DEBUG")
    logger, stream = structured_test_logger("test.linkup.presentation")
    payload = {
        "results": [
            {"url": "https://example.com/bad-name", "name": [], "content": "PRIVATE_BAD_NAME"},
            {"url": "https://example.com/bad-content", "name": "PRIVATE_NAME", "content": {}},
            {"url": "https://example.com/empty-name", "name": " ", "content": "PRIVATE_CONTENT"},
            {"url": "https://example.com/empty-content", "name": "PRIVATE_NAME", "content": ""},
            {
                "url": "https://example.com/good",
                "name": "Good",
                "content": "PRIVATE_SNIPPET",
                "error": "PRIVATE_CANDIDATE_ERROR",
            },
        ],
        "message": "PRIVATE_ROOT_MESSAGE",
        "error": {"message": "PRIVATE_UNVERIFIED_ERROR"},
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    ) as client:
        adapter = LinkupSearch(
            name="linkup",
            api_url="https://linkup.example.test",
            secret=SecretValue("x"),
            http_executor=HttpExecutor(
                client, RetryPolicy(1, 0, 0, 5), provider_name="linkup", logger=logger
            ),
        )
        hits = await adapter.search("query", effective_options=linkup_search_options())
    assert hits == [KeywordSearchHit("https://example.com/good", "Good", "PRIVATE_SNIPPET")]
    rendered = stream.getvalue()
    summaries = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "provider_candidates_summary"
    ]
    assert len(summaries) == 1
    assert summaries[0]["received"] == 5
    assert summaries[0]["accepted"] == 1
    assert summaries[0]["rejected"] == 4
    assert summaries[0]["rejection_counts"] == {"invalid_record": 4}
    assert "PRIVATE_" not in without_debug_body_previews(rendered)
    assert "upstream_message" not in rendered
    assert "semantic_result=success" in rendered


@pytest.mark.parametrize(
    ("payload", "message", "semantic"),
    [
        (
            {
                "error": {
                    "code": "blocked",
                    "message": "target blocked",
                    "body": "PRIVATE_ERROR_BODY",
                }
            },
            "page body is empty",
            "error",
        ),
        (
            {
                "markdown": "PRIVATE_BODY",
                "rawContent": "PRIVATE_RAW",
                "error": "PRIVATE_CONTENT_ERROR",
            },
            None,
            "success",
        ),
    ],
)
async def test_fetch_reports_safe_response_diagnostics(
    caplog: pytest.LogCaptureFixture, payload: object, message: str | None, semantic: str
) -> None:
    from tests.support.web_diagnostics import assert_json_fetch_diagnostics

    await assert_json_fetch_diagnostics(
        caplog,
        "linkup",
        lambda executor: LinkupFetch(
            name="linkup",
            api_url="https://linkup.example.test",
            secret=SecretValue("PRIVATE_AUTH"),
            http_executor=executor,
        ),
        payload,
        message,
        semantic,
        check_provider_response_category=True,
    )


def test_endpoint_binds_question_after_depth_override() -> None:
    binding = builtin_definitions()["linkup"].endpoints["search"].bindings["web"]
    assert binding.policy is not None and binding.bind_search is not None
    inputs = SearchInputs(None, "Why?")
    defaults = {"depth": "fast"}
    override = {"depth": "deep"}
    fast = prepare_options(binding.policy, defaults, {})
    assert binding.bind_search(inputs, fast, binding.policy) is None
    deep = prepare_options(binding.policy, defaults, override)
    assert binding.bind_search(inputs, deep, binding.policy) == BoundSearch("Why?", deep)
    again = prepare_options(binding.policy, defaults, {})
    assert binding.bind_search(inputs, again, binding.policy) is None
    assert defaults == fast.values == {"depth": "fast"}
    assert override == deep.values == {"depth": "deep"}
    assert inputs == SearchInputs(None, "Why?")


@pytest.mark.parametrize(
    ("deep_enabled", "entries", "expected"),
    [
        (True, [{"instance": "deep"}], ["deep"]),
        (True, [{"instance": "standard"}], ["standard"]),
        (True, [{"instance": "deep"}, {"instance": "standard"}], ["deep", "standard"]),
        (True, [{}], ["standard", "deep"]),
        (True, None, ["standard", "deep"]),
        (False, None, ["standard"]),
        (False, [{"instance": "deep"}], []),
    ],
)
async def test_linkup_instances_send_only_selected_depths(
    tmp_path: Path, deep_enabled: bool, entries: list[dict[str, str]] | None, expected: list[str]
) -> None:
    from contextlib import aclosing

    from agent_search_gateway.contracts.requests import parse_search_request
    from agent_search_gateway.errors import ErrorCode, InputFailure
    from agent_search_gateway.observability.context import current_invocation
    from agent_search_gateway.runtime.assembly import Runtime
    from agent_search_gateway.storage.paths import RuntimePaths
    from tests.support.native_config import resolve_with_postprocessor

    linkup = {
        "credentials": [{"api_url": "https://linkup.test", "api_key_env": "KEY"}],
        "instances": [
            {
                "name": "standard",
                "interface": "web",
                "endpoint": "search",
                "extra_body": {"depth": "standard"},
            },
            {"name": "reader", "interface": "fetch", "endpoint": "fetch"},
            {
                "name": "deep",
                "interface": "web",
                "endpoint": "search",
                "enabled": deep_enabled,
                "extra_body": {"depth": "deep"},
            },
        ],
    }
    config = resolve_with_postprocessor({"providers": {"linkup": linkup}}, {"KEY": "synthetic"})
    sends: list[tuple[int, str, dict[str, object]]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        call = current_invocation()
        assert call and call.instance and call.position is not None
        assert request.method == "POST" and str(request.url) == "https://linkup.test/v1/search"
        sends.append((call.position, call.instance, json.loads(request.content)))
        hit = {
            "url": f"https://example.test/{call.instance}",
            "name": "Linkup",
            "content": call.instance,
        }
        return httpx.Response(200, json={"results": [hit]})

    fields: dict[str, object] = {"question": "Why?"}
    if entries is not None:
        fields["providers"] = {"linkup": entries}
    request = parse_search_request(fields)
    runtime = await Runtime.build(
        config,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    async with aclosing(runtime):
        if expected:
            path = await runtime.search_orchestrator.search(request, request_id="aaaa0001")
            rows = Path(path).read_text(encoding="utf-8").splitlines()
            assert [json.loads(row)["url"] for row in rows] == [
                f"https://example.test/{name}" for name in expected
            ]
        else:
            with pytest.raises(InputFailure) as caught:
                await runtime.search_orchestrator.search(request, request_id="aaaa0001")
            assert caught.value.code is ErrorCode.BAD_REQUEST
    assert sorted(sends) == [
        (i, name, {"q": "Why?", "depth": name, "outputType": "searchResults"})
        for i, name in enumerate(expected)
    ]
