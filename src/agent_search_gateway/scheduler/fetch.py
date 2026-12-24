"""Provider-level Fetch entry point retained until the public instance cutover."""

import logging
import time
from collections.abc import Callable, Mapping, Sequence

from ..contracts.execution import ReservableFetchProvider
from ..contracts.options import OptionsMap, PreparedOptions, prepare_selected_options
from ..fetch.sources import SourceSelection
from ..llm.stages import LLMStages
from ..models import FetchOutcome
from ..observability.context import fetch_stage_context
from ..url_normalization import NormalizedURL


class FetchScheduler(SourceSelection[str]):
    def __init__(
        self,
        providers: Sequence[ReservableFetchProvider],
        stages: LLMStages,
        *,
        logger: logging.Logger | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        request_timeout_seconds: float = 30.0,
    ) -> None:
        self._providers = tuple(providers)
        super().__init__(
            ((provider.name, provider) for provider in self._providers),
            stages,
            logger=logger or logging.getLogger(__name__),
            monotonic=monotonic,
            request_timeout_seconds=request_timeout_seconds,
        )

    @property
    def provider_names(self) -> tuple[str, ...]:
        return tuple(provider.name for provider in self._providers)

    def prepare_fetch_options(
        self, options: OptionsMap | None, *, url: NormalizedURL | None = None
    ) -> dict[str, PreparedOptions]:
        return prepare_selected_options(self._providers, "fetch", options, target=url)

    async def fetch_until_accepted(
        self, url: NormalizedURL, *, prepared: Mapping[str, PreparedOptions] | None = None
    ) -> FetchOutcome:
        with fetch_stage_context("fetch"):
            if prepared is None:
                prepared = self.prepare_fetch_options(None, url=url)
            return await self._fetch(url, prepared)
