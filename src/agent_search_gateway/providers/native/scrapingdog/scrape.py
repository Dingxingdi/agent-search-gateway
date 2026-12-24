"""ScrapingDog scrape."""

from ....contracts.options import PreparedOptions, prepare_options
from ....contracts.results import URLFetchCandidate
from ....url_normalization import NormalizedURL
from .common import POLICY, ScrapingDogClient


class ScrapingDogScrape(ScrapingDogClient):
    fetch_policy = POLICY

    async def fetch(
        self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate:
        options = effective_options or prepare_options(self.fetch_policy, {}, {})
        return await self._page_text(str(url), options)
