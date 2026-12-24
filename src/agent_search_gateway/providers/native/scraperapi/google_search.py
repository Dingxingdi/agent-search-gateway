"""ScraperAPI search."""

import logging

from ....contracts.options import PreparedOptions, prepare_options
from ....contracts.results import KeywordSearchHit
from .common import POLICY, ScraperAPIClient


class ScraperAPIGoogleSearch(ScraperAPIClient):
    search_policy = POLICY

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        return await self._organic_results(query, options, logging.getLogger(__name__))
