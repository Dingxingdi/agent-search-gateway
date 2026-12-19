"""Resolve and bind a validated search request before dispatch."""

from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Literal, Protocol, TypeAlias, runtime_checkable

from ..errors import ErrorCode, ExecutionFailure, InputFailure
from ..models import AgentInvocation, LLMInvocation, SearchEntry, SearchRequest
from ..provider_options import OptionError
from ..providers.agent.options import prepare_search_agent_invocation
from ..providers.contracts import AcademicSearchProvider, KeywordSearchProvider
from ..providers.llm.options import prepare_search_llm_invocation
from ..providers.search_inputs import BoundSearch, SearchInputs, prefer_question

SearchFamily = Literal["web", "academic", "llm", "agent"]
_SEARCH_FAMILIES = frozenset({"web", "academic", "llm", "agent"})


@dataclass(frozen=True, slots=True)
class SearchKey:
    family: SearchFamily
    alias: str


@dataclass(frozen=True, slots=True)
class Selected:
    key: SearchKey
    ordinal: int
    entry: SearchEntry = field(repr=False)


def resolve_selection(
    ordered_keys: Sequence[SearchKey], request: SearchRequest
) -> tuple[Selected, ...]:
    """Expand explicit arrays and add defaults in enabled inventory order."""
    claimed: dict[SearchKey, tuple[SearchEntry, ...]] = {}
    if request.providers is not None:
        for selector, entries in request.providers.items():
            prefix, separator, remainder = selector.partition(":")
            family = prefix if separator and prefix in _SEARCH_FAMILIES else None
            alias = remainder if family is not None else selector
            matches = tuple(
                key
                for key in ordered_keys
                if alias and key.alias == alias and (family is None or key.family == family)
            )
            if not matches:
                raise InputFailure(ErrorCode.BAD_REQUEST, "Search selector has no enabled match")
            if any(key in claimed for key in matches):
                raise InputFailure(ErrorCode.BAD_REQUEST, "Search selectors overlap")
            claimed.update(dict.fromkeys(matches, entries))

    include_defaults = request.providers is None or request.include_others is True
    defaults = (SearchEntry(),) if include_defaults else ()
    return tuple(
        Selected(key, ordinal, entry)
        for key in ordered_keys
        for ordinal, entry in enumerate(claimed.get(key, defaults))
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
    if entry.model is not None:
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
    llm_protocols: Mapping[str, tuple[str, str]] | None = None,
) -> tuple[SearchCall, ...]:
    """Return only runnable calls, rejecting a valid but ineligible selection."""
    catalog = build_catalog(
        web_providers=web_providers,
        academic_providers=academic_providers,
        llm_invocations=llm_invocations,
        agent_invocations=agent_invocations,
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
    llm_protocols: Mapping[str, tuple[str, str]] | None = None,
) -> SearchCatalog:
    web = {SearchKey("web", item.name): item for item in web_providers}
    academic = {SearchKey("academic", item.name): item for item in academic_providers}
    llms = {
        SearchKey("llm", item.provider): replace(
            item, extra_body=MappingProxyType(deepcopy(dict(item.extra_body)))
        )
        for item in llm_invocations
    }
    agents = {SearchKey("agent", item.provider): item for item in agent_invocations}
    pairs = llm_protocols or {}
    return SearchCatalog(
        keys=(*web, *academic, *llms, *agents),
        web=MappingProxyType(web),
        academic=MappingProxyType(academic),
        llms=MappingProxyType(llms),
        agents=MappingProxyType(agents),
        protocols=MappingProxyType({key: pairs[key.alias] for key in llms if key.alias in pairs}),
    )


def prepare_plan(request: SearchRequest, catalog: SearchCatalog) -> SearchPlan:
    """Resolve and prepare a normalized request completely before any scheduling."""
    terms = " ".join(request.keywords) if request.keywords else None
    inputs = SearchInputs(terms, request.question, keywords=request.keywords)
    selected = resolve_selection(catalog.keys, request)

    calls: list[SearchCall] = []
    try:
        for item in selected:
            key, ordinal, entry = item.key, item.ordinal, item.entry
            if entry.extra_body is not None and "model" in entry.extra_body:
                raise OptionError("Unsupported native model override")
            if key.family == "web":
                binding = _bind_native(catalog.web[key], inputs, entry)
                if binding is not None:
                    calls.append(WebCall(key, ordinal, catalog.web[key], binding))
            elif key.family == "academic":
                binding = _bind_native(catalog.academic[key], inputs, entry)
                if binding is not None:
                    calls.append(AcademicCall(key, ordinal, catalog.academic[key], binding))
            elif key.family == "llm":
                if key not in catalog.protocols:
                    raise RuntimeError("Missing LLM protocol pair")
                protocol, endpoint = catalog.protocols[key]
                llm = prepare_search_llm_invocation(catalog.llms[key], protocol, endpoint, entry)
                if inputs.question is not None:
                    calls.append(LLMCall(key, ordinal, llm, inputs.question))
            else:
                agent = prepare_search_agent_invocation(catalog.agents[key], entry)
                if inputs.question is not None:
                    calls.append(AgentCall(key, ordinal, agent, inputs.question))
    except OptionError:
        # Leave the handler before raising so no native exception context escapes.
        pass
    else:
        scheduled = {(call.key, call.ordinal) for call in calls}
        skipped = tuple(
            (item.key, item.ordinal)
            for item in selected
            if (item.key, item.ordinal) not in scheduled
        )
        return SearchPlan(tuple(calls), skipped)
    raise InputFailure(ErrorCode.BAD_REQUEST, "Invalid provider options")
