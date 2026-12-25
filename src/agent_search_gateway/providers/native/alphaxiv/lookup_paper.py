"""Look up papers by keyword expression."""

from ....contracts.options import NativeOptions, OperationPolicy, OptionError, PreparedOptions
from ....contracts.results import PaperSearchHit
from .common import AlphaXivSearchClient


def _validate_lookup(fields: NativeOptions) -> None:
    if fields:
        raise OptionError("alphaXiv lookup does not support native options")


class LookupPaper(AlphaXivSearchClient):
    search_policy = OperationPolicy(validate=_validate_lookup)

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[PaperSearchHit]:
        if effective_options is not None:
            _validate_lookup(effective_options.values)
        return await self._search_branch("lookup_paper", {"query": query})
