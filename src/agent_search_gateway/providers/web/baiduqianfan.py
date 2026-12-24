"""Combined Qianfan entry point for the legacy provider registry."""

import asyncio
import logging
from contextlib import suppress

from ...contracts.options import (
    NativeOptions,
    OperationPolicy,
    OptionError,
    PreparedOptions,
    prepare_options,
    resolve_options,
    validate_native,
)
from ...contracts.results import KeywordSearchHit
from ...observability import SecretValue, log_event
from ...observability.diagnostics import diagnostic_fields_from_failure, safe_failure_reason
from ..native.baiduqianfan.agentic_search import AgenticSearch
from ..native.baiduqianfan.common import SEARCH_POLICY, QianfanClient
from ..native.baiduqianfan.web_search import WebSearch
from ..native.web_common import JsonRequester, failure


def _validate_branches(fields: NativeOptions) -> None:
    if fields.keys() - {"web_search", "agentic_search"}:
        raise OptionError("Unknown search branch")
    for branch in (WebSearch.operation, AgenticSearch.operation):
        fields[branch] = resolve_options(SEARCH_POLICY, {}, fields.get(branch, {}))


class BaiduQianfanAdapter:
    search_policy = OperationPolicy(validate=_validate_branches)

    def __init__(
        self,
        *,
        name: str,
        secret: SecretValue,
        http_executor: JsonRequester,
        api_url: str = "https://qianfan.baidubce.com",
    ) -> None:
        self.name = name
        self._http = http_executor
        self._web = WebSearch(name=name, secret=secret, http_executor=self._http, api_url=api_url)
        self._agentic = AgenticSearch(
            name=name, secret=secret, http_executor=self._http, api_url=api_url
        )

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        web_fields = validate_native(options.values["web_search"])
        agentic_fields = validate_native(options.values["agentic_search"])

        async def run_branch(
            client: QianfanClient, fields: NativeOptions
        ) -> list[KeywordSearchHit] | Exception:
            try:
                return await client.search(
                    query, effective_options=PreparedOptions(fields, options.private)
                )
            except Exception as exc:
                return exc

        web = asyncio.create_task(run_branch(self._web, web_fields))
        agentic = asyncio.create_task(run_branch(self._agentic, agentic_fields))
        tasks = (web, agentic)
        try:
            for finished in asyncio.as_completed(tasks):
                await finished
        except asyncio.CancelledError:
            for task in tasks:
                if not task.done() and not task.cancelling():
                    task.cancel()
            cleanup = asyncio.gather(*tasks, return_exceptions=True)
            while not cleanup.done():
                # Defer repeated cancellation until both branch finalizers finish.
                with suppress(asyncio.CancelledError):
                    await asyncio.shield(cleanup)
            raise
        results = web.result(), agentic.result()
        first, second = results
        if isinstance(first, Exception) and isinstance(second, Exception):
            raise failure(
                self.name,
                "search",
                "both search branches failed",
                reason_code=safe_failure_reason(first),
                diagnostics=diagnostic_fields_from_failure(first),
            ) from (None if options.private else first)

        hits: list[KeywordSearchHit] = []
        for branch, result in zip(("web_search", "agentic_search"), results, strict=True):
            if isinstance(result, Exception):
                log_event(
                    logging.getLogger(__name__),
                    logging.WARNING,
                    "provider_partial_failure",
                    provider=self.name,
                    stage="search",
                    branch=branch,
                    error_type=type(result).__name__,
                    reason=safe_failure_reason(result),
                    exc_info=False,
                    **diagnostic_fields_from_failure(result),
                )
            else:
                hits.extend(result)
        return hits
