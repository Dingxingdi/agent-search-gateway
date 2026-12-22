"""Fetch raw page Markdown with a generated-content provider."""

from copy import deepcopy
from dataclasses import replace

from ..fetch_content_parser import parse_fetch_markdown
from ..llm.prompts import fetch_content_messages
from ..models import LLMInvocation
from ..provider_options import NativeOptions, OptionError, PreparedOptions
from ..rate_limit import SelectionBudget
from ..url_normalization import NormalizedURL
from .contracts import FetchReservation, ReservableLLMClient, URLFetchCandidate
from .llm.options import prepare_llm_invocation


class LLMFetchProvider:
    """Use the same logical client for selection, generation and member fallback."""

    def __init__(
        self,
        client: ReservableLLMClient,
        invocation: LLMInvocation,
        *,
        protocol: str,
        api_endpoint: str,
    ) -> None:
        self.name = client.name
        self._client = client
        self._invocation = deepcopy(invocation)
        self._protocol = protocol
        self._api_endpoint = api_endpoint

    def supports_options(self, operation: str) -> bool:
        return operation == "fetch"

    def prepare_options(
        self, operation: str, override: NativeOptions, *, target: str | None = None
    ) -> PreparedOptions:
        if not self.supports_options(operation):
            raise OptionError("Unsupported provider operation")
        call = prepare_llm_invocation(
            self._invocation, self._protocol, self._api_endpoint, override, validate_defaults=True
        )
        return PreparedOptions(dict(call.extra_body), private=call.private or bool(call.extra_body))

    def _request(self, effective_options: PreparedOptions | None) -> LLMInvocation:
        options = effective_options or self.prepare_options("fetch", {})
        return replace(
            self._invocation,
            extra_body=deepcopy(options.values),
            options_supplied=options.private,
        )

    async def fetch(
        self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate:
        text = await self._client.complete_text(
            self._request(effective_options), fetch_content_messages(url)
        )
        return parse_fetch_markdown(text)

    async def try_reserve_fetch(self) -> FetchReservation | None:
        return await self._client.try_reserve()

    async def wait_fetch_available(self, budget: SelectionBudget) -> None:
        await self._client.wait_available(budget)

    async def fetch_reserved(
        self,
        url: NormalizedURL,
        first: FetchReservation,
        budget: SelectionBudget,
        *,
        effective_options: PreparedOptions | None = None,
    ) -> URLFetchCandidate:
        reservation = self._client.require_reservation(first)
        try:
            invocation = self._request(effective_options)
            messages = fetch_content_messages(url)
            prepared = self._client.prepare_request(invocation, messages)
        except BaseException:
            await reservation.release()
            raise
        text = await self._client.complete_text_reserved(
            invocation, messages, prepared, first=reservation, budget=budget
        )
        return parse_fetch_markdown(text)
