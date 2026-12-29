"""Fetch raw page Markdown with a generated-content provider."""

from copy import deepcopy
from dataclasses import replace

from ..contracts.execution import (
    AgentInvocation,
    ChatMessage,
    FetchReservation,
    LLMInvocation,
    ReservableLLMClient,
)
from ..contracts.instances import InstanceKey
from ..contracts.options import NativeOptions, OptionError, PreparedOptions
from ..contracts.results import URLFetchCandidate
from ..credentials.rate_limit import SelectionBudget
from ..llm.prompts import fetch_content_messages
from ..observability.context import instance_context
from ..providers.agent.runner import AntigravityRunner
from ..providers.llm.options import prepare_llm_invocation
from ..url_normalization import NormalizedURL
from .parser import parse_fetch_markdown


class LLMFetchProvider:
    """Use the same logical client for selection, generation and member fallback."""

    def __init__(
        self,
        client: ReservableLLMClient,
        invocation: LLMInvocation,
        *,
        key: InstanceKey,
        protocol: str,
        endpoint: str,
    ) -> None:
        self.name = client.name
        self._key = key
        self._client = client
        self._invocation = deepcopy(invocation)
        self._protocol = protocol
        self._endpoint = endpoint

    def supports_options(self, operation: str) -> bool:
        return operation == "fetch"

    def prepare_options(
        self, operation: str, override: NativeOptions, *, target: str | None = None
    ) -> PreparedOptions:
        if not self.supports_options(operation):
            raise OptionError("Unsupported provider operation")
        call = prepare_llm_invocation(
            self._invocation, self._protocol, self._endpoint, override, validate_defaults=True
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
        with instance_context(self._key, "fetch"):
            text = await self._client.complete_text(
                self._request(effective_options), fetch_content_messages(url)
            )
            return parse_fetch_markdown(text)

    async def try_reserve_fetch(self) -> FetchReservation | None:
        with instance_context(self._key, "fetch"):
            return await self._client.try_reserve()

    async def wait_fetch_available(self, budget: SelectionBudget) -> None:
        with instance_context(self._key, "fetch"):
            await self._client.wait_available(budget)

    async def fetch_reserved(
        self,
        url: NormalizedURL,
        first: FetchReservation,
        budget: SelectionBudget,
        *,
        effective_options: PreparedOptions | None = None,
    ) -> URLFetchCandidate:
        with instance_context(self._key, "fetch"):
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


class AgentFetchProvider:
    """Request raw Markdown through the same process runner as both search interfaces."""

    def __init__(
        self, runner: AntigravityRunner, invocation: AgentInvocation, *, key: InstanceKey
    ) -> None:
        self.name = invocation.provider
        self._key = key
        self._runner = runner
        self._model = invocation.model

    @staticmethod
    def _messages(url: NormalizedURL, options: PreparedOptions | None) -> tuple[ChatMessage, ...]:
        if options is not None:
            raise OptionError("Agent Fetch does not accept options")
        return fetch_content_messages(url)

    async def fetch(
        self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate:
        with instance_context(self._key, "fetch"):
            text = await self._runner(self._model, self._messages(url, effective_options))
            return parse_fetch_markdown(text)

    async def try_reserve_fetch(self) -> FetchReservation | None:
        with instance_context(self._key, "fetch"):
            return await self._runner.try_reserve()

    async def wait_fetch_available(self, budget: SelectionBudget) -> None:
        with instance_context(self._key, "fetch"):
            await self._runner.wait_available(budget)

    async def fetch_reserved(
        self,
        url: NormalizedURL,
        first: FetchReservation,
        budget: SelectionBudget,
        *,
        effective_options: PreparedOptions | None = None,
    ) -> URLFetchCandidate:
        with instance_context(self._key, "fetch"):
            ticket = self._runner.require_reservation(first)
            try:
                messages = self._messages(url, effective_options)
            except BaseException:
                await ticket.release()
                raise
            text = await self._runner.run_reserved(self._model, messages, ticket, budget)
            return parse_fetch_markdown(text)
