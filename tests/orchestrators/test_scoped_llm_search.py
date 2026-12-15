import asyncio
import json
from collections.abc import Mapping, Sequence
from copy import deepcopy
from pathlib import Path

import pytest

from agent_search_gateway.academic.aggregator import PaperAggregator
from agent_search_gateway.academic.cached_resolver import CachedOAResolver
from agent_search_gateway.errors import ErrorCode, ExecutionFailure, InputFailure
from agent_search_gateway.models import LLMInvocation, LLMSearchScope
from agent_search_gateway.orchestrators.search import SearchOrchestrator
from agent_search_gateway.provider_options import OptionsMap
from agent_search_gateway.providers.contracts import ChatMessage, OAResolver
from agent_search_gateway.result_writer import ResultWriter
from agent_search_gateway.url_normalization import normalize_url
from agent_search_gateway.url_store import URLStore
from tests.support.fakes import FakeOAResolver
from tests.support.llm_stages import make_llm_stages

PAPER_BLOCK = """## Paper
Title: Shared Paper
Authors: Alice Example
Abstract: Paper abstract
DOI: 10.1000/shared
arXiv:
Published: 2024-01-02
Updated:
URL: https://example.com/paper
PDF:
Venue: ExampleConf
Topics: AI
Citations: 7
Open Access: unknown
OA Status:
License:"""
WEB_BLOCK = "## Result\nURL: https://example.com/web\nAbstract: Web abstract"
EMPTY_WEB_BLOCK = "## Result\nURL: https://example.com/empty\nAbstract:"


class ScopedClient:
    def __init__(
        self,
        name: str,
        *,
        web: str = WEB_BLOCK,
        paper: str = PAPER_BLOCK,
        fail_web: bool = False,
        fail_paper: bool = False,
        synchronize_branches: bool = False,
    ) -> None:
        self.name = name
        self.web = web
        self.paper = paper
        self.fail_web = fail_web
        self.fail_paper = fail_paper
        self.web_started = asyncio.Event()
        self.paper_started = asyncio.Event()
        self.synchronize_branches = synchronize_branches
        self.calls: list[str] = []

    async def complete_text(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
    ) -> str:
        system = messages[0]["content"]
        is_paper = "## Paper" in system
        scope = "paper" if is_paper else "web"
        self.calls.append(scope)
        started = self.paper_started if is_paper else self.web_started
        peer = self.web_started if is_paper else self.paper_started
        started.set()
        if self.synchronize_branches:
            await peer.wait()
        if (is_paper and self.fail_paper) or (not is_paper and self.fail_web):
            raise ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "branch failed")
        return self.paper if is_paper else self.web

    async def complete_json(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
    ) -> Mapping[str, object]:
        return {"ok": True}

    async def aclose(self) -> None:
        return None


def make_orchestrator(
    tmp_path: Path,
    clients: Mapping[str, ScopedClient],
    *,
    resolver: OAResolver | None = None,
    invocations: tuple[LLMInvocation, ...] | None = None,
) -> SearchOrchestrator:
    if invocations is None:
        invocations = tuple(LLMInvocation(name, f"{name}-model", {}) for name in clients)
    fallback = invocations[0]
    stages = make_llm_stages(
        clients,
        judge=fallback,
        safety=fallback,
        content_clean=fallback,
        focus_summary=fallback,
    )
    return SearchOrchestrator(
        keyword_providers=(),
        llm_invocations=invocations,
        llm_protocols={name: ("openai", "chat_completions") for name in clients},
        stages=stages,
        store=URLStore(),
        result_writer=ResultWriter(tmp_path),
        paper_aggregator=PaperAggregator(tuple(f"llm:{name}" for name in clients)),
        paper_resolver=resolver,
    )


async def test_one_invalid_invocation_rejects_both_all_scope_branches(tmp_path: Path) -> None:
    first, last = ScopedClient("first"), ScopedClient("last")
    resolver = FakeOAResolver()
    orchestrator = make_orchestrator(tmp_path, {"first": first, "last": last}, resolver=resolver)
    with pytest.raises(InputFailure) as error:
        await orchestrator.llm_search(
            "prompt",
            request_id="12341234",
            scope="all",
            options={"first": {"temperature": 0.5}, "last": {"messages": []}},
        )
    assert error.value.code is ErrorCode.BAD_REQUEST
    assert first.calls == last.calls == resolver.calls == []
    assert orchestrator._store.get(normalize_url("https://example.com/web")) is None
    assert not list(tmp_path.iterdir())

    path = await orchestrator.llm_search(
        "prompt",
        request_id="43214321",
        scope="all",
        options={"first": {"temperature": 0.5}},
    )
    assert first.calls == last.calls == ["web", "paper"]
    assert [json.loads(row)["type"] for row in Path(path).read_text().splitlines()] == [
        "web",
        "paper",
    ]


@pytest.mark.parametrize("scope", ["web", "paper", "all"])
@pytest.mark.parametrize("model", ["small", None])
async def test_llm_options_preserve_each_selected_invocation(
    tmp_path: Path, scope: LLMSearchScope, model: str | None
) -> None:
    snapshots: list[tuple[str, LLMInvocation]] = []

    class MutatingClient(ScopedClient):
        async def complete_text(
            self, invocation: LLMInvocation, messages: Sequence[ChatMessage]
        ) -> str:
            branch = "paper" if "## Paper" in messages[0]["content"] else "web"
            snapshots.append((branch, deepcopy(invocation)))
            nested = invocation.extra_body["nested"]
            assert isinstance(nested, dict)
            nested.clear()
            return await super().complete_text(invocation, messages)

    clients = {alias: MutatingClient(alias) for alias in ("main", "other")}
    original = (
        LLMInvocation("main", "small", {"nested": {"a": 1}}),
        LLMInvocation("other", "small", {"nested": {"b": 2}}),
        LLMInvocation("main", "small", {"nested": {"a": 3}}),
        LLMInvocation("main", "large", {"nested": {"a": 4}}),
    )
    configured = deepcopy(original)
    options: OptionsMap = {"main": {"nested": {"c": [5]}}}
    orchestrator = make_orchestrator(tmp_path, clients, invocations=configured)
    path = await orchestrator.llm_search(
        "prompt", request_id="11122233", scope=scope, model=model, options=options
    )

    expected = [
        LLMInvocation("main", "small", {"nested": {"a": 1, "c": [5]}}, options_supplied=True),
        LLMInvocation("other", "small", {"nested": {"b": 2}}),
        LLMInvocation("main", "small", {"nested": {"a": 3, "c": [5]}}, options_supplied=True),
    ]
    if model is None:
        expected.append(
            LLMInvocation("main", "large", {"nested": {"a": 4, "c": [5]}}, options_supplied=True)
        )
    branches = ["web", "paper"] if scope == "all" else [scope]
    assert snapshots == [(branch, item) for branch in branches for item in expected]
    assert configured == original
    assert options == {"main": {"nested": {"c": [5]}}}
    assert "nested" not in Path(path).read_text()

    snapshots.clear()
    await orchestrator.llm_search("plain", request_id="11223344", scope=scope, model=model)
    defaults = original if model is None else original[:3]
    assert snapshots == [(branch, item) for branch in branches for item in defaults]
    assert configured == original


@pytest.mark.parametrize("scope", ["web", "paper", "all"])
async def test_unlimited_search_invocations_reach_barrier_concurrently(
    tmp_path: Path, scope: LLMSearchScope
) -> None:
    barrier = asyncio.Barrier(4 if scope == "all" else 2)

    class BarrierClient(ScopedClient):
        async def complete_text(
            self, invocation: LLMInvocation, messages: Sequence[ChatMessage]
        ) -> str:
            await barrier.wait()
            return await super().complete_text(invocation, messages)

    first, second = BarrierClient("first"), BarrierClient("second")
    orchestrator = make_orchestrator(tmp_path, {"first": first, "second": second})
    async with asyncio.timeout(1):
        path = Path(await orchestrator.llm_search("prompt", request_id="10101010", scope=scope))

    branches = ["web", "paper"] if scope == "all" else [scope]
    assert sorted(first.calls) == sorted(second.calls) == sorted(branches)
    payloads = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(payloads) == len(branches)
    if "paper" in branches:
        assert payloads[-1]["sources"] == ["llm:first", "llm:second"]


async def test_default_web_scope_is_byte_compatible_with_explicit_web(tmp_path: Path) -> None:
    client = ScopedClient("one")
    orchestrator = make_orchestrator(tmp_path, {"one": client})
    default_path = Path(await orchestrator.llm_search("prompt", request_id="11111111"))
    explicit_path = Path(
        await orchestrator.llm_search("prompt", request_id="22222222", scope="web")
    )
    assert default_path.read_bytes() == explicit_path.read_bytes()
    assert default_path.read_bytes() == (
        b'{"url":"https://example.com/web","abstract":"Web abstract"}\n'
    )
    assert client.calls == ["web", "web"]


async def test_paper_scope_aggregates_invocations_isolates_parser_failure_and_has_no_type(
    tmp_path: Path,
) -> None:
    good = ScopedClient("good")
    duplicate = ScopedClient("duplicate")
    malformed = ScopedClient("malformed", paper="not paper grammar")
    orchestrator = make_orchestrator(
        tmp_path,
        {"good": good, "malformed": malformed, "duplicate": duplicate},
    )

    path = Path(await orchestrator.llm_search("prompt", request_id="33333333", scope="paper"))
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(lines) == 1
    assert lines[0]["title"] == "Shared Paper"
    assert "type" not in lines[0]
    assert lines[0]["sources"] == ["llm:good", "llm:duplicate"]

    all_bad = make_orchestrator(
        tmp_path / "all-bad",
        {"bad": ScopedClient("bad", paper="malformed")},
    )
    with pytest.raises(ExecutionFailure) as caught:
        await all_bad.llm_search("prompt", request_id="44444444", scope="paper")
    assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
    assert not list((tmp_path / "all-bad").glob("llm-*.jsonl"))


async def test_all_scope_schedules_branches_concurrently_and_writes_web_then_paper(
    tmp_path: Path,
) -> None:
    client = ScopedClient("one", synchronize_branches=True)
    resolver = FakeOAResolver()
    orchestrator = make_orchestrator(tmp_path, {"one": client}, resolver=CachedOAResolver(resolver))
    path = Path(
        await asyncio.wait_for(
            orchestrator.llm_search("prompt", request_id="55555555", scope="all"),
            timeout=1,
        )
    )
    payloads = [json.loads(line) for line in path.read_text().splitlines()]
    assert [payload["type"] for payload in payloads] == ["web", "paper"]
    assert client.web_started.is_set() and client.paper_started.is_set()
    paper = await orchestrator.llm_search("again", request_id="66666666", scope="paper")
    assert {"type": "paper", **json.loads(Path(paper).read_text())} == payloads[1]
    assert resolver.calls == ["10.1000/shared"]


@pytest.mark.parametrize(
    ("web_ok", "paper_ok", "expected_types"),
    [
        (True, True, ["web", "paper"]),
        (True, False, ["web"]),
        (False, True, ["paper"]),
    ],
)
async def test_all_scope_partial_success_matrix(
    tmp_path: Path,
    web_ok: bool,
    paper_ok: bool,
    expected_types: list[str],
) -> None:
    client = ScopedClient("one", fail_web=not web_ok, fail_paper=not paper_ok)
    path = Path(
        await make_orchestrator(tmp_path, {"one": client}).llm_search(
            "prompt", request_id="66666666", scope="all", options={"one": {"temperature": 0.5}}
        )
    )
    payloads = [json.loads(line) for line in path.read_text().splitlines()]
    assert [payload["type"] for payload in payloads] == expected_types


async def test_all_scope_counts_successful_empty_branch_and_both_fail_has_no_file(
    tmp_path: Path,
) -> None:
    empty_web = ScopedClient("one", web=EMPTY_WEB_BLOCK, fail_paper=True)
    path = Path(
        await make_orchestrator(tmp_path / "empty", {"one": empty_web}).llm_search(
            "prompt", request_id="77777777", scope="all"
        )
    )
    assert path.read_text() == ""

    failed = ScopedClient("one", fail_web=True, fail_paper=True)
    root = tmp_path / "failed"
    with pytest.raises(ExecutionFailure) as caught:
        await make_orchestrator(root, {"one": failed}).llm_search(
            "prompt", request_id="88888888", scope="all", options={"one": {"temperature": 0.5}}
        )
    assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
    assert not list(root.glob("llm-*.jsonl"))
