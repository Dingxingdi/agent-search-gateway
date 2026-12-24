"""Prepare a complete instance search plan without acquiring permits or dispatching work."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, TypeAlias

from ..contracts.execution import (
    AcademicSearchProvider,
    AgentInvocation,
    AgentTextRunner,
    KeywordSearchProvider,
    LLMClient,
    LLMInvocation,
)
from ..contracts.inputs import BoundSearch, SearchInputs
from ..contracts.instances import InstanceKey
from ..contracts.options import NativeOptions, OptionError, PreparedOptions, prepare_options
from ..contracts.requests import SearchRequest
from ..errors import ErrorCode, ExecutionFailure, InputFailure
from ..providers.llm.options import llm_policy
from ..providers.native.pooled import PooledAcademicProvider, PooledWebProvider
from .selection import Selected, resolve_selection

if TYPE_CHECKING:
    from ..runtime.bindings import BoundInstance


@dataclass(frozen=True, slots=True)
class SearchPosition:
    key: InstanceKey
    interface: Literal["web", "academic"]
    ordinal: int
    position: int


@dataclass(frozen=True, slots=True)
class WebCall(SearchPosition):
    provider: KeywordSearchProvider = field(repr=False)
    binding: BoundSearch = field(repr=False)


@dataclass(frozen=True, slots=True)
class AcademicCall(SearchPosition):
    provider: AcademicSearchProvider = field(repr=False)
    binding: BoundSearch = field(repr=False)


@dataclass(frozen=True, slots=True)
class LLMCall(SearchPosition):
    client: LLMClient = field(repr=False)
    invocation: LLMInvocation = field(repr=False)
    question: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class AgentCall(SearchPosition):
    runner: AgentTextRunner = field(repr=False)
    invocation: AgentInvocation = field(repr=False)
    question: str = field(repr=False)


SearchCall: TypeAlias = WebCall | AcademicCall | LLMCall | AgentCall


@dataclass(frozen=True, slots=True)
class SearchPlan:
    calls: tuple[SearchCall, ...]
    skipped: tuple[SearchPosition, ...]

    def require_calls(self) -> tuple[SearchCall, ...]:
        if not self.calls:
            raise ExecutionFailure(
                ErrorCode.NO_SEARCH_PROVIDERS,
                "No enabled search provider can use the supplied inputs and selection.",
            )
        return self.calls


def _prepare_options(
    bound: "BoundInstance", override: NativeOptions | None
) -> PreparedOptions | None:
    if override is not None and "model" in override:
        raise OptionError("Cannot override the instance model")
    target = bound.target
    if isinstance(target, PooledWebProvider | PooledAcademicProvider):
        return target.prepare_search_options(override)
    if bound.resolved.kind == "agent":
        if override is not None:
            raise OptionError("Agent does not support provider options")
        return None
    if bound.protocol is None or bound.api_endpoint is None:
        raise RuntimeError("Missing LLM protocol pair")
    return prepare_options(
        llm_policy(bound.protocol, bound.api_endpoint), bound.resolved.defaults, override or {}
    )


def _bind_call(
    item: Selected, bound: "BoundInstance", options: PreparedOptions | None, inputs: SearchInputs
) -> SearchCall | None:
    target = bound.target
    interface = bound.resolved.interface
    assert interface in ("web", "academic")
    identity = (item.key, interface, item.ordinal, item.position)
    if isinstance(target, PooledWebProvider | PooledAcademicProvider):
        binding = target.bind_prepared_search(inputs, options)
        if binding is None:
            return None
        if isinstance(target, PooledWebProvider):
            return WebCall(*identity, target, binding)
        return AcademicCall(*identity, target, binding)
    if inputs.question is None:
        return None
    if bound.resolved.kind == "agent":
        assert callable(target)
        agent = AgentInvocation(item.key.provider, bound.resolved.model)
        return AgentCall(*identity, target, agent, inputs.question)
    assert isinstance(target, LLMClient)
    assert options is not None and bound.resolved.model is not None
    invocation = LLMInvocation(
        item.key.provider,
        bound.resolved.model,
        options.values,
        options_supplied=bool(item.entry.extra_body),
        search_prepared=True,
    )
    return LLMCall(*identity, target, invocation, inputs.question)


def prepare_plan(
    request: SearchRequest, search_view: Mapping[InstanceKey, "BoundInstance"]
) -> SearchPlan:
    """Resolve all selectors, then validate all options, then bind eligible inputs."""
    if not request.keywords and not request.question:
        raise InputFailure(ErrorCode.EMPTY_QUERY, "Provide keywords or a question")
    selected = resolve_selection(request, search_view)
    terms = " ".join(request.keywords) if request.keywords else None
    inputs = SearchInputs(terms, request.question, request.keywords)
    calls: list[SearchCall] = []
    skipped: list[SearchPosition] = []
    try:
        prepared = [
            _prepare_options(search_view[item.key], item.entry.extra_body) for item in selected
        ]
        for item, options in zip(selected, prepared, strict=True):
            bound = search_view[item.key]
            call = _bind_call(item, bound, options, inputs)
            if call is None:
                interface = bound.resolved.interface
                assert interface in ("web", "academic")
                skipped.append(SearchPosition(item.key, interface, item.ordinal, item.position))
            else:
                calls.append(call)
    except OptionError:
        # Raise outside the handler to discard potentially sensitive upstream context.
        pass
    else:
        return SearchPlan(tuple(calls), tuple(skipped))
    raise InputFailure(ErrorCode.BAD_REQUEST, "Invalid provider options")
