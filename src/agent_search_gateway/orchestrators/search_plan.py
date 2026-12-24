"""Resolve and bind a validated search request before dispatch."""

from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Literal, Protocol, TypeAlias, runtime_checkable

from ..contracts.execution import (
    AcademicSearchProvider,
    AgentInvocation,
    KeywordSearchProvider,
    LLMInvocation,
)
from ..contracts.inputs import BoundSearch, SearchInputs, prefer_question
from ..contracts.options import OptionError
from ..errors import ErrorCode, ExecutionFailure, InputFailure
from ..models import SearchEntry, SearchRequest
from ..providers.agent.options import prepare_search_agent_invocation
from ..providers.llm.options import prepare_search_llm_invocation


@dataclass(frozen=True, slots=True)
class SearchKey:
    provider: str
    interface: Literal["web", "academic"]


@dataclass(frozen=True, slots=True)
class Selected:
    key: SearchKey
    ordinal: int
    entry: SearchEntry = field(repr=False)


def _group_keys(ordered_keys: Sequence[SearchKey]) -> dict[str, list[SearchKey]]:
    """Keep declaration order across names and always try Web before Academic."""
    grouped: dict[str, list[SearchKey]] = {}
    for key in ordered_keys:
        grouped.setdefault(key.provider, []).append(key)
    for interfaces in grouped.values():
        interfaces.sort(key=lambda key: key.interface == "academic")
    return grouped


def resolve_selection(
    ordered_keys: Sequence[SearchKey], request: SearchRequest
) -> tuple[Selected, ...]:
    """Validate the entire selection before expanding entries in their original order."""
    enabled = _group_keys(ordered_keys)
    claimed = request.providers or {}
    for name, entries in claimed.items():
        keys = enabled.get(name)
        if not keys or any(
            entry.interface is not None and SearchKey(name, entry.interface) not in keys
            for entry in entries
        ):
            raise InputFailure(ErrorCode.BAD_REQUEST, "Search selector has no enabled match")

    include_defaults = request.providers is None or request.include_others is True
    defaults = (SearchEntry(),) if include_defaults else ()
    return tuple(
        Selected(key, ordinal, entry)
        for name, keys in enabled.items()
        for ordinal, entry in enumerate(claimed.get(name, defaults))
        for key in keys
        if entry.interface is None or entry.interface == key.interface
    )


@dataclass(frozen=True, slots=True)
class WebCall:
    key: SearchKey
    ordinal: int
    provider: KeywordSearchProvider = field(repr=False)
    binding: BoundSearch = field(repr=False)


@dataclass(frozen=True, slots=True)
class AcademicCall:
    key: SearchKey
    ordinal: int
    provider: AcademicSearchProvider = field(repr=False)
    binding: BoundSearch = field(repr=False)


@dataclass(frozen=True, slots=True)
class LLMCall:
    key: SearchKey
    ordinal: int
    invocation: LLMInvocation = field(repr=False)
    question: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class AgentCall:
    key: SearchKey
    ordinal: int
    invocation: AgentInvocation = field(repr=False)
    question: str = field(repr=False)


SearchCall: TypeAlias = WebCall | AcademicCall | LLMCall | AgentCall


@runtime_checkable
class _SearchPreparer(Protocol):
    def prepare_search(self, inputs: SearchInputs, entry: SearchEntry) -> BoundSearch | None: ...


def _bind_native(
    provider: KeywordSearchProvider | AcademicSearchProvider,
    inputs: SearchInputs,
    entry: SearchEntry,
) -> BoundSearch | None:
    if entry.model is not None or (entry.extra_body is not None and "model" in entry.extra_body):
        raise OptionError("Unsupported search entry field")
    if isinstance(provider, _SearchPreparer):
        return provider.prepare_search(inputs, entry)
    if entry.extra_body is not None:
        raise OptionError("Unsupported provider operation")
    return prefer_question(inputs, None, None)


@dataclass(frozen=True, slots=True)
class SearchPlan:
    calls: tuple[SearchCall, ...]
    skipped: tuple[tuple[SearchKey, int], ...]

    def require_calls(self) -> tuple[SearchCall, ...]:
        if not self.calls:
            raise ExecutionFailure(
                ErrorCode.NO_SEARCH_PROVIDERS,
                "No enabled search provider can use the supplied inputs and selection.",
            )
        return self.calls


def prepare_calls(
    request: SearchRequest,
    *,
    web_providers: Sequence[KeywordSearchProvider] = (),
    academic_providers: Sequence[AcademicSearchProvider] = (),
    llm_invocations: Sequence[LLMInvocation] = (),
    agent_invocations: Sequence[AgentInvocation] = (),
    academic_llm_invocations: Sequence[LLMInvocation] = (),
    academic_agent_invocations: Sequence[AgentInvocation] = (),
    provider_order: Sequence[str] = (),
    llm_protocols: Mapping[str, tuple[str, str]] | None = None,
) -> tuple[SearchCall, ...]:
    """Return only runnable calls, rejecting a valid but ineligible selection."""
    catalog = build_catalog(
        web_providers=web_providers,
        academic_providers=academic_providers,
        llm_invocations=llm_invocations,
        agent_invocations=agent_invocations,
        academic_llm_invocations=academic_llm_invocations,
        academic_agent_invocations=academic_agent_invocations,
        provider_order=provider_order,
        llm_protocols=llm_protocols,
    )
    return prepare_plan(request, catalog).require_calls()


@dataclass(frozen=True, slots=True, repr=False)
class SearchCatalog:
    """Runtime-owned provider references and defaults in enabled configuration order."""

    keys: tuple[SearchKey, ...]
    web: Mapping[SearchKey, KeywordSearchProvider]
    academic: Mapping[SearchKey, AcademicSearchProvider]
    llms: Mapping[SearchKey, LLMInvocation]
    agents: Mapping[SearchKey, AgentInvocation]
    protocols: Mapping[SearchKey, tuple[str, str]]


def build_catalog(
    *,
    web_providers: Sequence[KeywordSearchProvider] = (),
    academic_providers: Sequence[AcademicSearchProvider] = (),
    llm_invocations: Sequence[LLMInvocation] = (),
    agent_invocations: Sequence[AgentInvocation] = (),
    academic_llm_invocations: Sequence[LLMInvocation] = (),
    academic_agent_invocations: Sequence[AgentInvocation] = (),
    provider_order: Sequence[str] = (),
    llm_protocols: Mapping[str, tuple[str, str]] | None = None,
) -> SearchCatalog:
    web = {SearchKey(item.name, "web"): item for item in web_providers}
    academic = {SearchKey(item.name, "academic"): item for item in academic_providers}
    llms: dict[SearchKey, LLMInvocation] = {}
    agents: dict[SearchKey, AgentInvocation] = {}

    def register(
        interface: Literal["web", "academic"],
        models: Sequence[LLMInvocation],
        runners: Sequence[AgentInvocation],
    ) -> None:
        for model in models:
            llms[SearchKey(model.provider, interface)] = replace(
                model, extra_body=MappingProxyType(deepcopy(dict(model.extra_body)))
            )
        for runner in runners:
            agents[SearchKey(runner.provider, interface)] = runner

    register("web", llm_invocations, agent_invocations)
    register("academic", academic_llm_invocations, academic_agent_invocations)
    pairs = llm_protocols or {}
    ordered = _group_keys((*web, *academic, *llms, *agents))
    names = dict.fromkeys((*provider_order, *ordered))
    return SearchCatalog(
        keys=tuple(key for name in names for key in ordered.get(name, ())),
        web=MappingProxyType(web),
        academic=MappingProxyType(academic),
        llms=MappingProxyType(llms),
        agents=MappingProxyType(agents),
        protocols=MappingProxyType(
            {key: pairs[key.provider] for key in llms if key.provider in pairs}
        ),
    )


def _prepare_call(
    item: Selected, inputs: SearchInputs, catalog: SearchCatalog
) -> SearchCall | None:
    """Validate each target's options even if its required input is missing."""
    key, ordinal, entry = item.key, item.ordinal, item.entry
    if key in catalog.web:
        web = catalog.web[key]
        binding = _bind_native(web, inputs, entry)
        return WebCall(key, ordinal, web, binding) if binding is not None else None
    if key in catalog.academic:
        academic = catalog.academic[key]
        binding = _bind_native(academic, inputs, entry)
        return AcademicCall(key, ordinal, academic, binding) if binding is not None else None
    question = inputs.question
    if key in catalog.llms:
        if key not in catalog.protocols:
            raise RuntimeError("Missing LLM protocol pair")
        protocol, endpoint = catalog.protocols[key]
        llm = prepare_search_llm_invocation(catalog.llms[key], protocol, endpoint, entry)
        return LLMCall(key, ordinal, llm, question) if question is not None else None
    agent = prepare_search_agent_invocation(catalog.agents[key], entry)
    return AgentCall(key, ordinal, agent, question) if question is not None else None


def prepare_plan(request: SearchRequest, catalog: SearchCatalog) -> SearchPlan:
    """Resolve and prepare a normalized request completely before any scheduling."""
    if not request.keywords and not request.question:
        raise InputFailure(ErrorCode.EMPTY_QUERY, "Provide keywords or a question")
    terms = " ".join(request.keywords) if request.keywords else None
    inputs = SearchInputs(terms, request.question, keywords=request.keywords)
    selected = resolve_selection(catalog.keys, request)

    calls: list[SearchCall] = []
    skipped: list[tuple[SearchKey, int]] = []
    try:
        for item in selected:
            call = _prepare_call(item, inputs, catalog)
            if call is None:
                skipped.append((item.key, item.ordinal))
            else:
                calls.append(call)
    except OptionError:
        # Leave the handler before raising so no native exception context escapes.
        pass
    else:
        return SearchPlan(tuple(calls), tuple(skipped))
    raise InputFailure(ErrorCode.BAD_REQUEST, "Invalid provider options")
