"""Combined Zhihu entry point for the legacy provider registry."""

import asyncio
import logging
from contextlib import suppress
from dataclasses import replace

from ...contracts.inputs import BoundSearch, SearchInputs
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
from ..native.web_common import JsonRequester, configured_string, failure
from ..native.zhihu.common import SEARCH_POLICY, Operation
from ..native.zhihu.global_search import GlobalSearch
from ..native.zhihu.zhihu_search import ZhihuSearch

_LOGGER = logging.getLogger(__name__)
_BRANCHES: tuple[Operation, Operation] = (ZhihuSearch.operation, GlobalSearch.operation)


def _validate_branches(fields: NativeOptions) -> None:
    if fields.keys() - set(_BRANCHES):
        raise OptionError("Unknown search branch")
    for branch in _BRANCHES:
        fields[branch] = resolve_options(SEARCH_POLICY, {}, fields.get(branch, {}))


def _branch_query(target: str, branch: str, options: PreparedOptions) -> str:
    return dict(options.branch_queries).get(branch, target)


class ZhihuAdapter:
    search_policy = OperationPolicy(
        validate=_validate_branches, query_paths=tuple((branch,) for branch in _BRANCHES)
    )

    @staticmethod
    def bind_search(
        inputs: SearchInputs, options: PreparedOptions | None, policy: OperationPolicy | None
    ) -> BoundSearch | None:
        if options is None:
            raise OptionError("Missing Zhihu search options")
        site = inputs.terms or inputs.question
        global_query = inputs.question or inputs.terms
        if site is None or global_query is None:
            return None
        queries = ((_BRANCHES[0], site), (_BRANCHES[1], global_query))
        private = options.private or site != global_query
        return BoundSearch(site, replace(options, branch_queries=queries, private=private))

    def __init__(
        self,
        *,
        name: str,
        secret: SecretValue,
        http_executor: JsonRequester,
        api_url: str = "https://developer.zhihu.com",
    ) -> None:
        self.name = name
        self._api_url = configured_string(api_url, "api_url")
        self._http = http_executor
        self._clients = {
            client.operation: client(
                name=name, secret=secret, http_executor=self._http, api_url=self._api_url
            )
            for client in (ZhihuSearch, GlobalSearch)
        }

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        site_fields, global_fields = (validate_native(options.values[key]) for key in _BRANCHES)

        async def run_branch(
            branch: Operation, fields: NativeOptions
        ) -> list[KeywordSearchHit] | Exception:
            try:
                return await self._clients[branch].search(
                    _branch_query(query, branch, options),
                    effective_options=PreparedOptions(fields, options.private),
                )
            except Exception as exc:
                return exc

        site = asyncio.create_task(run_branch(_BRANCHES[0], site_fields))
        global_search = asyncio.create_task(run_branch(_BRANCHES[1], global_fields))
        tasks = (site, global_search)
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
        results = site.result(), global_search.result()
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
        for branch, result in zip(_BRANCHES, results, strict=True):
            if isinstance(result, Exception):
                log_event(
                    _LOGGER,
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

    def validate_query(self, operation: str, target: str, options: PreparedOptions) -> None:
        for branch in _BRANCHES:
            fields = validate_native(options.values[branch])
            query = _branch_query(target, branch, options)
            self._clients[branch].validate_query(
                operation, query, PreparedOptions(fields, options.private)
            )
