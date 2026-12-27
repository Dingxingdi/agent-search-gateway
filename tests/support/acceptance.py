"""No-network runtime assembly used by acceptance tests."""

from collections.abc import Mapping, Sequence

from agent_search_gateway.academic.aggregator import PaperAggregator
from agent_search_gateway.concurrency import CapacityGate
from agent_search_gateway.contracts.execution import ChatMessage, LLMInvocation
from agent_search_gateway.contracts.inventory import PublicInstance, PublicInventory, PublicProvider
from agent_search_gateway.contracts.results import (
    KeywordSearchHit,
    OAResolution,
    PaperSearchHit,
    URLFetchCandidate,
)
from agent_search_gateway.errors import ErrorCode, ExecutionFailure
from agent_search_gateway.runtime import OptionPrivacy
from agent_search_gateway.search.execution import SearchExecutor
from agent_search_gateway.search.selection import SelectionIndex
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.storage.result_writer import ResultWriter
from agent_search_gateway.storage.url_store import URLStore
from agent_search_gateway.url_normalization import normalize_url
from tests.support.fakes import (
    FakeAcademicSearchProvider,
    FakeKeywordSearchProvider,
    FakeLLMClient,
    FakeOAResolver,
    FakeURLFetchProvider,
    pooled_web,
)
from tests.support.fetch_view import fetch_workflow
from tests.support.llm_stages import make_llm_stages, pooled_test_llm
from tests.support.search_view import llm_instance, paper_instance, search_view, web_instance


class _AcceptanceLLMClient:
    name = "llm"

    async def complete_json(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
    ) -> Mapping[str, object]:
        return {"ok": True}

    async def complete_text(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
    ) -> str:
        if invocation.model == "search-model":
            return "## Result\nURL: https://example.com/llm\nAbstract: LLM abstract\n"
        if invocation.model == "focus-model":
            prompt = messages[-1]["content"]
            focus = prompt.splitlines()[0].removeprefix("Focus: ")
            return f"Focused summary: {focus}"
        if invocation.model == "clean-model":
            return "Cleaned content"
        return "unused"

    async def aclose(self) -> None:
        return None


def _chat_instance(name: str, model: str) -> PublicInstance:
    return PublicInstance(
        name=name, interface="web", protocol="openai", endpoint="chat_completions", model=model
    )


class AcceptanceRuntime:
    public_providers: PublicInventory = (
        PublicProvider("keyword", "native", (PublicInstance("search", "web", endpoint="search"),)),
        PublicProvider("fetch", "native", (PublicInstance("fetch", "fetch", endpoint="fetch"),)),
        PublicProvider(
            "openalex", "native", (PublicInstance("search", "academic", endpoint="search"),)
        ),
        PublicProvider(
            "crossref", "native", (PublicInstance("search", "academic", endpoint="search"),)
        ),
        PublicProvider(
            "core", "native", (PublicInstance("search", "academic", endpoint="search"),)
        ),
        PublicProvider("llm", "llm", (_chat_instance("web", "search-model"),)),
    )

    def __init__(self, paths: RuntimePaths) -> None:
        self.store = URLStore()
        keyword_provider = FakeKeywordSearchProvider(
            "keyword",
            [
                KeywordSearchHit(
                    url="https://example.com/article",
                    title="Article",
                    snippet="Keyword abstract",
                )
            ],
        )
        self.fetch_provider = FakeURLFetchProvider(
            "fetch",
            URLFetchCandidate(
                raw_content="Raw article body",
                content="Full article content",
            ),
        )
        shared_doi = "10.1000/acceptance-shared"
        openalex = FakeAcademicSearchProvider(
            "openalex",
            [
                PaperSearchHit(
                    source="openalex",
                    source_id="W111",
                    title="Direct Academic Paper",
                    authors=("A. Author",),
                    abstract="Direct academic abstract",
                    doi=shared_doi,
                    url="https://example.com/paper",
                )
            ],
        )
        failed_crossref = FakeAcademicSearchProvider(
            "crossref",
            failure=ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "acceptance failure"),
        )
        core = FakeAcademicSearchProvider(
            "core",
            [
                PaperSearchHit(
                    source="core",
                    source_id="core-shared",
                    title="Duplicate metadata",
                    authors=("A. Author",),
                    doi=shared_doi,
                    url="https://example.com/core-copy",
                ),
                PaperSearchHit(
                    source="core",
                    source_id="core-unique",
                    title="Unique CORE Paper",
                    authors=("C. Author",),
                    abstract="Unique repository abstract",
                    url="https://example.com/core-unique",
                ),
            ],
        )
        self.academic_providers = (openalex, failed_crossref, core)
        self.oa_resolver = FakeOAResolver(
            OAResolution(
                landing_url=normalize_url("https://repository.example/paper"),
                pdf_url=normalize_url("https://repository.example/paper.pdf"),
                is_open_access=True,
                oa_status="green",
                license="cc-by",
            )
        )
        client = _AcceptanceLLMClient()
        judge = LLMInvocation("llm", "judge-model", {})
        safety = LLMInvocation("llm", "safety-model", {})
        clean = LLMInvocation("llm", "clean-model", {})
        focus = LLMInvocation("llm", "focus-model", {})
        search = LLMInvocation("llm", "search-model", {})
        stages = make_llm_stages(
            {"llm": client},
            judge=judge,
            safety=safety,
            content_clean=clean,
            focus_summary=focus,
        )
        result_writer = ResultWriter(paths.results_dir)
        paper_aggregator = PaperAggregator(("openalex", "crossref", "core"))
        view = search_view(
            web_instance(keyword_provider),
            *(paper_instance(p) for p in self.academic_providers),
            llm_instance(pooled_test_llm(client), search, endpoint="chat_completions"),
        )
        self.option_privacy = OptionPrivacy(SelectionIndex.from_view(view), frozenset(), False)
        self.search_orchestrator = SearchExecutor(
            search_view=view,
            store=self.store,
            result_writer=result_writer,
            paper_aggregator=paper_aggregator,
            paper_resolver=self.oa_resolver,
        )
        self.fetch_orchestrator = fetch_workflow(
            self.store,
            stages,
            pooled_web(self.fetch_provider, CapacityGate(2), adapter_key=("fetch", "fetch")),
        )
        self.close_calls = 0

    async def aclose(self) -> None:
        self.close_calls += 1


def build_acceptance_runtime(paths: RuntimePaths) -> AcceptanceRuntime:
    return AcceptanceRuntime(paths)


DEBUG_QUERY_SENTINEL = "DEBUG_QUERY_SENTINEL"
DEBUG_PAGE_ACCEPT_SENTINEL = "DEBUG_PAGE_ACCEPT_SENTINEL"
DEBUG_PAGE_REJECT_SENTINEL = "DEBUG_PAGE_REJECT_SENTINEL"
DEBUG_MODEL_RESPONSE_SENTINEL = "DEBUG_MODEL_RESPONSE_SENTINEL"
DEBUG_CREDENTIAL_SENTINEL = "DEBUG_CREDENTIAL_SENTINEL"


class _DebugAcceptanceLLMClient:
    name = "judge"

    async def complete_json(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
    ) -> Mapping[str, object]:
        rendered = "\n".join(value for message in messages for value in message.values())
        if DEBUG_PAGE_REJECT_SENTINEL in rendered:
            return {"ok": False, "reason": "judge rejected test body"}
        return {"ok": True, "reason": "accepted"}

    async def complete_text(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
    ) -> str:
        return DEBUG_MODEL_RESPONSE_SENTINEL

    async def aclose(self) -> None:
        return None


class DebugAcceptanceRuntime:
    public_providers: PublicInventory = (
        PublicProvider("keyword", "native", (PublicInstance("search", "web", endpoint="search"),)),
    )

    def __init__(self, paths: RuntimePaths) -> None:
        store = URLStore()
        self.keyword_provider = FakeKeywordSearchProvider(
            "keyword",
            [
                KeywordSearchHit(
                    url="https://example.com/accepted?id=42&mode=test",
                    title="Accepted",
                    snippet="Accepted abstract",
                    raw_content=DEBUG_PAGE_ACCEPT_SENTINEL,
                ),
                KeywordSearchHit(
                    url="https://example.com/rejected?id=43&mode=test",
                    title="Rejected body",
                    snippet="Rejected abstract",
                    raw_content=DEBUG_PAGE_REJECT_SENTINEL,
                ),
            ],
        )
        invocation = LLMInvocation("judge", "judge-model", {})
        stages = make_llm_stages(
            {"judge": _DebugAcceptanceLLMClient()},
            judge=invocation,
            safety=invocation,
            content_clean=invocation,
            focus_summary=invocation,
        )
        result_writer = ResultWriter(paths.results_dir)
        view = search_view(web_instance(self.keyword_provider))
        self.option_privacy = OptionPrivacy(SelectionIndex.from_view(view), frozenset(), False)
        self.search_orchestrator = SearchExecutor(
            search_view=view,
            store=store,
            result_writer=result_writer,
        )
        self.fetch_orchestrator = fetch_workflow(store, stages)
        self.close_calls = 0
        self.credential_sentinel = DEBUG_CREDENTIAL_SENTINEL

    async def aclose(self) -> None:
        self.close_calls += 1


def build_debug_acceptance_runtime(paths: RuntimePaths) -> DebugAcceptanceRuntime:
    return DebugAcceptanceRuntime(paths)


class FilteringAcceptanceRuntime:
    """A separate multi-provider runtime for request selector acceptance tests."""

    public_providers: PublicInventory = (
        PublicProvider("alpha", "native", (PublicInstance("search", "web", endpoint="search"),)),
        PublicProvider("beta", "native", (PublicInstance("search", "web", endpoint="search"),)),
        PublicProvider(
            "arxiv", "native", (PublicInstance("search", "academic", endpoint="search"),)
        ),
        PublicProvider(
            "openalex", "native", (PublicInstance("search", "academic", endpoint="search"),)
        ),
        PublicProvider(
            "openai_main",
            "llm",
            (
                _chat_instance("mini", "gpt-5-mini"),
                _chat_instance("web", "gpt-5"),
            ),
        ),
        PublicProvider("deepseek_main", "llm", (_chat_instance("web", "deepseek-v3"),)),
        PublicProvider("azure_main", "llm", (_chat_instance("web", "gpt-5"),)),
        PublicProvider("fetch", "native", (PublicInstance("fetch", "fetch", endpoint="fetch"),)),
    )

    def __init__(self, paths: RuntimePaths) -> None:
        self.store = URLStore()
        self.keyword_providers = tuple(
            FakeKeywordSearchProvider(
                name,
                [
                    KeywordSearchHit(
                        url=f"https://example.com/keyword/{name}",
                        snippet=name,
                    )
                ],
            )
            for name in ("alpha", "beta")
        )
        self.academic_providers = tuple(
            FakeAcademicSearchProvider(
                name,
                [
                    PaperSearchHit(
                        source=name,
                        source_id=source_id,
                        title=f"Paper from {name}",
                        abstract=f"About {name}",
                        doi=f"10.1000/{name}",
                        url=f"https://example.com/paper/{name}",
                    )
                ],
            )
            for name, source_id in (("arxiv", "2401.00001"), ("openalex", "W1"))
        )
        self.llm_invocations = (
            LLMInvocation("openai_main", "gpt-5"),
            LLMInvocation("deepseek_main", "deepseek-v3"),
            LLMInvocation("azure_main", "gpt-5"),
        )
        self.llm_clients = {
            name: FakeLLMClient(
                name,
                text_result=f"## Result\nURL: https://example.com/llm/{name}\nAbstract: {name}",
            )
            for name in ("openai_main", "deepseek_main", "azure_main", "fetch_only")
        }
        fallback = LLMInvocation("fetch_only", "global-model")
        stages = make_llm_stages(
            self.llm_clients,
            judge=fallback,
            safety=fallback,
            content_clean=fallback,
            focus_summary=fallback,
        )
        self.fetch_provider = FakeURLFetchProvider(
            "fetch", URLFetchCandidate(raw_content="Raw fetched content", content="Fetched content")
        )
        self.oa_resolver = FakeOAResolver()
        result_writer = ResultWriter(paths.results_dir)
        aggregator = PaperAggregator(("arxiv", "openalex"))
        view = search_view(
            *(web_instance(p) for p in self.keyword_providers),
            *(paper_instance(p) for p in self.academic_providers),
            llm_instance(
                pooled_test_llm(self.llm_clients["openai_main"]),
                LLMInvocation("openai_main", "gpt-5-mini"),
                instance="mini",
                endpoint="chat_completions",
            ),
            *(
                llm_instance(
                    pooled_test_llm(self.llm_clients[item.provider]),
                    item,
                    endpoint="chat_completions",
                )
                for item in self.llm_invocations
            ),
        )
        self.option_privacy = OptionPrivacy(SelectionIndex.from_view(view), frozenset(), False)
        self.search_orchestrator = SearchExecutor(
            search_view=view,
            store=self.store,
            result_writer=result_writer,
            paper_aggregator=aggregator,
            paper_resolver=self.oa_resolver,
        )
        self.fetch_orchestrator = fetch_workflow(
            self.store,
            stages,
            pooled_web(self.fetch_provider, CapacityGate(2), adapter_key=("fetch", "fetch")),
        )
        self.close_calls = 0

    async def aclose(self) -> None:
        self.close_calls += 1
        for client in self.llm_clients.values():
            await client.aclose()


def build_filtering_acceptance_runtime(paths: RuntimePaths) -> FilteringAcceptanceRuntime:
    return FilteringAcceptanceRuntime(paths)
