"""Fetch entry point for the legacy scheduler until the public request switch."""

import logging
import time
from collections.abc import Callable

from ..contracts.options import OptionError, OptionsMap
from ..errors import ErrorCode, ExecutionFailure, InputFailure
from ..fetch.sources import FetchOutcome
from ..fetch.workflow import ContentWorkflow, normalize_focus
from ..llm.stages import LLMStages
from ..scheduler.fetch import FetchScheduler
from ..storage.url_store import URLStore
from ..url_normalization import normalize_url


class FetchOrchestrator(ContentWorkflow):
    def __init__(
        self,
        *,
        store: URLStore,
        scheduler: FetchScheduler,
        stages: LLMStages,
        logger: logging.Logger | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(
            store=store,
            stages=stages,
            logger=logger or logging.getLogger(__name__),
            monotonic=monotonic,
        )
        self._scheduler = scheduler

    async def url_fetch(
        self, url: str, focus: str | None = None, *, options: OptionsMap | None = None
    ) -> str:
        normalized_url = normalize_url(url)
        normalized_focus = normalize_focus(focus)
        try:
            prepared = self._scheduler.prepare_fetch_options(options, url=normalized_url)
        except OptionError:
            raise InputFailure(ErrorCode.BAD_REQUEST, "Invalid provider options") from None

        async def fetch() -> FetchOutcome:
            if not self._scheduler.provider_names:
                raise ExecutionFailure(
                    ErrorCode.NO_URL_FETCH_PROVIDERS, "No URL fetch providers are enabled"
                )
            return await self._scheduler.fetch_until_accepted(normalized_url, prepared=prepared)

        return await self._run(normalized_url, normalized_focus, fetch)
