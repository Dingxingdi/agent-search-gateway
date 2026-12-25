import asyncio
import json
import logging
from collections.abc import Sequence
from copy import deepcopy
from pathlib import Path

import pytest

from agent_search_gateway.contracts import requests
from agent_search_gateway.contracts.execution import ChatMessage, LLMInvocation
from agent_search_gateway.contracts.requests import SearchEntry, SearchRequest, parse_search_request
from agent_search_gateway.errors import ErrorCode, ExecutionFailure, InputFailure
from agent_search_gateway.search.execution import SearchExecutor
from agent_search_gateway.storage.result_writer import ResultWriter
from agent_search_gateway.storage.url_store import URLStore
from agent_search_gateway.url_normalization import normalize_url
from tests.support.agent_search import SHARED_PAPER_ROW, shared_paper
from tests.support.fakes import FakeAcademicSearchProvider, FakeLLMClient, FakeOAResolver
from tests.support.llm_stages import pooled_test_llm
from tests.support.logging import structured_test_logger
from tests.support.search_view import llm_instance, paper_instance, search_view

_INVALID_PROVIDERS = (
    "Invalid search providers. Entries accept only instance and extra_body. "
    "Use 'asg status' to choose an instance."
)


def _invocations() -> tuple[LLMInvocation, ...]:
    return (
        LLMInvocation("openai_main", "gpt-5", {"temperature": 0.1}),
        LLMInvocation("openai_main", "gpt-5-mini", {"temperature": 0.1}),
        LLMInvocation("deepseek_main", "deepseek-v3"),
        LLMInvocation("azure_main", "gpt-5"),
        LLMInvocation("azure_main", "another"),
    )


class RecordingClient(FakeLLMClient):
    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.fail_models: set[str] = set()
        self.empty = False
        self.started = asyncio.Event()
        self.expected_starts = 1
        self.release: asyncio.Event | None = None
        self.cancelled = 0

    async def complete_text(
        self, invocation: LLMInvocation, messages: Sequence[ChatMessage]
    ) -> str:
        self.text_calls.append(deepcopy((invocation, tuple(messages))))
        if len(self.text_calls) == self.expected_starts:
            self.started.set()
        if self.release is not None:
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.cancelled += 1
                raise
        if invocation.model in self.fail_models:
            raise ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "selected invocation failed")
        identity = f"{invocation.provider}/{invocation.model}"
        abstract = "" if self.empty else identity
        return f"## Result\nURL: https://example.com/web/{identity}\nAbstract: {abstract}"


def _build(
    tmp_path: Path,
    invocations: tuple[LLMInvocation, ...] | None = None,
    *,
    academic: FakeAcademicSearchProvider | None = None,
    logger: logging.Logger | None = None,
) -> tuple[SearchExecutor, dict[str, RecordingClient], FakeOAResolver]:
    selected_invocations = _invocations() if invocations is None else invocations
    clients = {
        name: RecordingClient(name)
        for name in ("openai_main", "deepseek_main", "azure_main", "fetch_only")
    }
    pooled = {name: pooled_test_llm(client) for name, client in clients.items()}
    resolver = FakeOAResolver()
    orchestrator = SearchExecutor(
        search_view=search_view(
            *(
                llm_instance(
                    pooled[item.provider],
                    item,
                    instance=item.model,
                    api_endpoint="chat_completions",
                )
                for item in selected_invocations
            ),
            *([paper_instance(academic)] if academic else []),
        ),
        logger=logger or logging.getLogger("agent_search_gateway.search.execution"),
        store=URLStore(),
        result_writer=ResultWriter(tmp_path / "results"),
        paper_resolver=resolver,
    )
    return orchestrator, clients, resolver


def _row(identity: str) -> dict[str, str]:
    return {"type": "web", "url": f"https://example.com/web/{identity}", "abstract": identity}


MAIN = (SearchEntry(instance="gpt-5"), SearchEntry(instance="gpt-5-mini"))
DEFAULTS = [f"{item.provider}/{item.model}" for item in _invocations()]


@pytest.mark.parametrize(
    ("providers", "expected"),
    [
        (None, DEFAULTS),
        (
            {
                "openai_main": MAIN,
                "deepseek_main": (SearchEntry(),),
                "azure_main": (SearchEntry(instance="gpt-5"),),
            },
            [
                "openai_main/gpt-5",
                "openai_main/gpt-5-mini",
                "deepseek_main/deepseek-v3",
                "azure_main/gpt-5",
            ],
        ),
        ({"openai_main": MAIN}, ["openai_main/gpt-5", "openai_main/gpt-5-mini"]),
        (
            {
                "azure_main": (SearchEntry(instance="gpt-5"),),
                "openai_main": (SearchEntry(instance="gpt-5"),),
            },
            ["openai_main/gpt-5", "azure_main/gpt-5"],
        ),
        ({"openai_main": (SearchEntry(instance="gpt-5"),)}, ["openai_main/gpt-5"]),
    ],
)
async def test_llm_search_uses_only_selected_invocations(
    tmp_path: Path, providers: dict[str, tuple[SearchEntry, ...]] | None, expected: list[str]
) -> None:
    invocations = _invocations()
    orchestrator, clients, resolver = _build(tmp_path, invocations)
    path = Path(
        await orchestrator.search(
            SearchRequest(question="user content", providers=providers), request_id="11111111"
        )
    )
    for name, client in clients.items():
        assert [f"{item.provider}/{item.model}" for item, _ in client.text_calls] == [
            identity for identity in expected if identity.startswith(name + "/")
        ]
        for item, messages in client.text_calls:
            assert messages[-1]["content"] == "user content"
            assert "## Result" in messages[0]["content"]
            assert item.provider not in str(messages) and item.model not in str(messages)
    assert path.name == "search-11111111.jsonl"
    assert [json.loads(line) for line in path.read_text().splitlines()] == [
        _row(identity) for identity in expected
    ]
    assert resolver.calls == []
    for identity in [*DEFAULTS, "fetch_only/global-model"]:
        admitted = orchestrator._store.get(normalize_url(_row(identity)["url"]))
        assert (admitted is not None) is (identity in expected)
    assert invocations == _invocations()


@pytest.mark.parametrize(
    ("selector", "entry", "message"),
    [
        ("missing", {}, "Search selector has no enabled match"),
        ("missing", {"instance": "missing-model"}, "Search selector has no enabled match"),
        ("missing", {"instance": "gpt-5"}, "Search selector has no enabled match"),
        ("fetch_only", {"extra_body": {}}, "Search selector has no enabled match"),
        ("openai", {}, "Search selector has no enabled match"),
        (
            "",
            {},
            _INVALID_PROVIDERS,
        ),
        (
            "openai_main",
            {"instance": " \t "},
            _INVALID_PROVIDERS,
        ),
    ],
)
async def test_llm_invalid_selection_never_starts_work(
    tmp_path: Path, selector: str, entry: dict[str, object], message: str
) -> None:
    orchestrator, clients, resolver = _build(tmp_path)
    with pytest.raises(InputFailure) as error:
        await orchestrator.search(
            parse_search_request(
                {
                    "question": "prompt",
                    "providers": {"azure_main": [{}], selector: [entry]},
                }
            ),
            request_id="11111111",
        )
    assert error.value.code is ErrorCode.BAD_REQUEST
    assert error.value.message == message
    assert all(not client.text_calls and not client.json_calls for client in clients.values())
    assert not resolver.calls
    assert not list((tmp_path / "results").glob("*"))
    assert all(
        orchestrator._store.get(normalize_url(_row(identity)["url"])) is None
        for identity in DEFAULTS
    )


@pytest.mark.parametrize(
    "model", ["missing-model", "deepseek-v3", "global-model", "GPT-5", " gpt-5 "]
)
def test_llm_model_override_is_rejected(model: str) -> None:
    with pytest.raises(InputFailure, match="instance") as caught:
        requests.parse_search_request(
            {"question": "q", "providers": {"openai_main": [{"instance": "web", "model": model}]}}
        )
    assert caught.value.code is ErrorCode.BAD_REQUEST
    assert model not in caught.value.message


async def test_llm_empty_runtime_and_empty_prompt_priority(tmp_path: Path) -> None:
    orchestrator, _, _ = _build(tmp_path, ())
    with pytest.raises(ExecutionFailure) as error:
        await orchestrator.search(SearchRequest(question="prompt"), request_id="11111111")
    assert error.value.code is ErrorCode.NO_SEARCH_PROVIDERS
    with pytest.raises(InputFailure) as empty:
        parse_search_request({"providers": {"missing": [{}]}})
    assert empty.value.code is ErrorCode.EMPTY_QUERY


def _request(
    question: str = "prompt", entries: tuple[SearchEntry, ...] = (SearchEntry(instance="gpt-5"),)
) -> SearchRequest:
    return SearchRequest(question=question, providers={"openai_main": entries})


async def test_llm_selected_failure_does_not_fall_back(tmp_path: Path) -> None:
    orchestrator, clients, resolver = _build(tmp_path)
    clients["openai_main"].fail_models.add("gpt-5")
    with pytest.raises(ExecutionFailure) as error:
        await orchestrator.search(_request(), request_id="11111111")
    assert error.value.code is ErrorCode.ALL_PROVIDERS_FAILED
    assert error.value.message == "All search providers failed"
    assert len(clients["openai_main"].text_calls) == 1
    assert all(not client.text_calls for name, client in clients.items() if name != "openai_main")
    assert not resolver.calls
    assert not list((tmp_path / "results").glob("*"))


async def test_llm_partial_selected_success_and_duplicate_execution(tmp_path: Path) -> None:
    duplicate = SearchEntry(instance="gpt-5", extra_body={"temperature": 0.9})
    orchestrator, clients, _ = _build(tmp_path)
    clients["openai_main"].fail_models.add("gpt-5-mini")
    path = Path(
        await orchestrator.search(_request(entries=(*MAIN, duplicate)), request_id="11111111")
    )
    assert json.loads(path.read_text()) == _row("openai_main/gpt-5")
    assert [(item.model, item.extra_body) for item, _ in clients["openai_main"].text_calls] == [
        ("gpt-5", {"temperature": 0.1}),
        ("gpt-5-mini", {"temperature": 0.1}),
        ("gpt-5", {"temperature": 0.9}),
    ]
    assert duplicate.extra_body == {"temperature": 0.9}
    assert all(not client.text_calls for name, client in clients.items() if name != "openai_main")


async def test_llm_selected_empty_success_still_writes_file(tmp_path: Path) -> None:
    orchestrator, clients, _ = _build(tmp_path)
    clients["openai_main"].empty = True
    path = Path(await orchestrator.search(_request(entries=MAIN), request_id="11111111"))
    assert path.read_bytes() == b""
    assert len(clients["openai_main"].text_calls) == 2
    assert all(not client.text_calls for name, client in clients.items() if name != "openai_main")


@pytest.mark.parametrize("failed_family", ["llm", "academic"])
async def test_llm_keeps_selected_other_family_success(tmp_path: Path, failed_family: str) -> None:
    paper = FakeAcademicSearchProvider(
        "crossref",
        [shared_paper()],
        failure=ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "failed")
        if failed_family == "academic"
        else None,
    )
    orchestrator, clients, _ = _build(tmp_path, academic=paper)
    if failed_family == "llm":
        clients["openai_main"].fail_models.add("gpt-5")
    path = Path(
        await orchestrator.search(
            SearchRequest(
                question="prompt",
                providers={
                    "openai_main": (SearchEntry(instance="gpt-5"),),
                    "crossref": (SearchEntry(),),
                },
            ),
            request_id="11111111",
        )
    )
    assert json.loads(path.read_text()) == (
        SHARED_PAPER_ROW if failed_family == "llm" else _row("openai_main/gpt-5")
    )
    assert len(clients["openai_main"].text_calls) == 1 and paper.calls == ["prompt"]
    assert all(not client.text_calls for name, client in clients.items() if name != "openai_main")


async def test_llm_concurrent_selectors_and_next_default_request_are_isolated(
    tmp_path: Path,
) -> None:
    orchestrator, clients, _ = _build(tmp_path)
    release = asyncio.Event()
    clients["openai_main"].release = release
    clients["azure_main"].release = release
    first = asyncio.create_task(orchestrator.search(_request("first", MAIN), request_id="11111111"))
    second = asyncio.create_task(
        orchestrator.search(
            SearchRequest(
                question="second",
                providers={
                    "azure_main": (
                        SearchEntry(instance="gpt-5"),
                        SearchEntry(instance="another"),
                    )
                },
            ),
            request_id="22222222",
        )
    )
    try:
        await asyncio.wait_for(
            asyncio.gather(
                clients["openai_main"].started.wait(), clients["azure_main"].started.wait()
            ),
            timeout=1,
        )
        release.set()
        paths = await asyncio.wait_for(asyncio.gather(first, second), timeout=1)
    finally:
        release.set()
        for task in (first, second):
            if not task.done():
                task.cancel()
        await asyncio.gather(first, second, return_exceptions=True)
    for path, name in zip(paths, ("openai_main", "azure_main"), strict=True):
        records = [json.loads(line) for line in Path(path).read_text().splitlines()]
        assert len(records) == 2 and all(name in record["url"] for record in records)
    for name, client in clients.items():
        assert all(
            messages[-1]["content"] == ("first" if name == "openai_main" else "second")
            for _, messages in client.text_calls
        )
        client.text_calls.clear()

    await orchestrator.search(SearchRequest(question="unfiltered"), request_id="33333333")
    assert [
        f"{item.provider}/{item.model}"
        for client in clients.values()
        for item, _ in client.text_calls
    ] == DEFAULTS


@pytest.mark.parametrize("count", [1, 2])
async def test_llm_filtered_request_cancellation_propagates(tmp_path: Path, count: int) -> None:
    orchestrator, clients, _ = _build(tmp_path)
    selected = clients["openai_main"]
    selected.release = asyncio.Event()
    selected.expected_starts = count
    task = asyncio.create_task(
        orchestrator.search(_request(entries=MAIN[:count]), request_id="11111111")
    )
    try:
        await asyncio.wait_for(selected.started.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=1)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert selected.cancelled == count
    assert all(not client.text_calls for name, client in clients.items() if name != "openai_main")
    assert not list((tmp_path / "results").glob("*"))


async def test_llm_debug_events_name_only_selected_search_invocation(tmp_path: Path) -> None:
    logger, stream = structured_test_logger("filtering-test")
    orchestrator, _, _ = _build(tmp_path, logger=logger)
    await orchestrator.search(
        _request(
            entries=(
                SearchEntry(instance="gpt-5"),
                SearchEntry(instance="gpt-5-mini", extra_body={"vendor": "PRIVATE_OPTION"}),
            )
        ),
        request_id="11111111",
    )
    started = [line for line in stream.getvalue().splitlines() if "event=provider_started" in line]
    assert len(started) == 2
    assert all("provider=openai_main" in line for line in started)
    assert "model=gpt-5" in started[0] and "model=gpt-5-mini" in started[1]
    assert "PRIVATE_OPTION" not in stream.getvalue()
    assert not any("azure_main" in line or "deepseek_main" in line for line in started)
