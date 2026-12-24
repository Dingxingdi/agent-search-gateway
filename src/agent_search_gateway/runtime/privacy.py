"""Choose conservative workflow diagnostics before binding or input eligibility checks."""

from dataclasses import dataclass

from ..config.references import ResolvedFetchLLM
from ..contracts.instances import InstanceKey
from ..contracts.requests import SearchRequest, URLFetchRequest
from ..errors import InputFailure
from ..search.selection import SelectionIndex, resolve_selection
from .bindings import RuntimeBindings


@dataclass(frozen=True, slots=True, repr=False)
class OptionPrivacy:
    """Snapshot only enabled identities and privacy decisions, never the options themselves."""

    selection: SelectionIndex
    search: frozenset[InstanceKey]
    fetch: bool

    @classmethod
    def from_bindings(
        cls, bindings: RuntimeBindings, fetch_llm: ResolvedFetchLLM
    ) -> "OptionPrivacy":
        private = {
            key
            for key, bound in bindings.directory.items()
            if bound.resolved.defaults
            or (bound.resolved.kind != "native" and bound.resolved.interface != "processing")
        }
        if any(bindings.directory[key].resolved.interface == "resolve" for key in private):
            private.update(
                key
                for key, bound in bindings.search_view.items()
                if bound.resolved.interface == "academic"
            )
        pools = (
            fetch_llm.public_pool,
            fetch_llm.judge,
            fetch_llm.safety,
            fetch_llm.content_clean,
            fetch_llm.focus_summary,
        )
        fetch = not private.isdisjoint(bindings.fetch_view) or any(
            not private.isdisjoint(pool.keys) for pool in pools
        )
        return cls(
            SelectionIndex.from_view(bindings.search_view),
            frozenset(private.intersection(bindings.search_view)),
            fetch,
        )

    def is_private(self, request: SearchRequest | URLFetchRequest | None) -> bool:
        """A missing decoded request or an unresolvable selector must fail closed."""
        if isinstance(request, URLFetchRequest):
            return self.fetch or bool(request.options)
        if not isinstance(request, SearchRequest):
            return True
        try:
            selected = resolve_selection(request, self.selection)
        except InputFailure:
            return True
        return any(
            item.key in self.search or item.entry.extra_body is not None for item in selected
        )
