"""Select a provider's search text from normalized request inputs without I/O."""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TypeAlias

from ..provider_options import OperationPolicy, PreparedOptions


@dataclass(frozen=True, slots=True)
class SearchInputs:
    terms: str | None = field(repr=False)
    question: str | None = field(repr=False)
    keywords: tuple[str, ...] | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class BoundSearch:
    query: str = field(repr=False)
    options: PreparedOptions | None = field(repr=False)


SearchBinder: TypeAlias = Callable[
    [SearchInputs, PreparedOptions | None, OperationPolicy | None], BoundSearch | None
]


def distinct_goal(inputs: SearchInputs) -> str | None:
    """Use the question as secondary context only alongside distinct terms."""
    if inputs.terms is None or inputs.terms == inputs.question:
        return None
    return inputs.question


def prefer_question(
    inputs: SearchInputs, options: PreparedOptions | None, policy: OperationPolicy | None
) -> BoundSearch | None:
    query = inputs.question or inputs.terms
    return BoundSearch(query, options) if query is not None else None


def prefer_terms(
    inputs: SearchInputs, options: PreparedOptions | None, policy: OperationPolicy | None
) -> BoundSearch | None:
    query = inputs.terms or inputs.question
    return BoundSearch(query, options) if query is not None else None


def require_terms(
    inputs: SearchInputs, options: PreparedOptions | None, policy: OperationPolicy | None
) -> BoundSearch | None:
    return BoundSearch(inputs.terms, options) if inputs.terms is not None else None
