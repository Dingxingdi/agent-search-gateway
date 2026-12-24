"""Zhihu dual-endpoint keyword search adapter."""

import asyncio
import logging
import time
from contextlib import suppress
from dataclasses import replace

from ...contracts.inputs import BoundSearch, SearchInputs
from ...contracts.options import (
    NativeOptions,
    OperationPolicy,
    OptionError,
    PreparedOptions,
    compose_parameters,
    prepare_options,
    resolve_options,
    validate_encoded_query,
    validate_native,
)
from ...contracts.results import KeywordSearchHit
from ...errors import ExecutionFailure
from ...observability import SecretValue, log_event
from ...observability.diagnostics import (
    CandidateCounts,
    best_effort_diagnostics,
    diagnostic_fields_from_failure,
    safe_diagnostic_fields,
    safe_failure_reason,
)
from ..native.web_common import (
    OUT_OF_BAND_ACTIONS,
    JsonRequester,
    configured_string,
    endpoint,
    failure,
    non_empty_string,
    optional_string,
    parser_diagnostics,
    query_url,
    require_list,
    require_object,
    selected_error_fields,
)
from ..response import ResponseContext

_LOGGER = logging.getLogger(__name__)
_BRANCHES = ("zhihu_search", "global_search")
_BRANCH_POLICY = OperationPolicy(
    protected=(
        ("Query",),
        ("query",),
        ("queries",),
        ("q",),
        ("X-Request-Timestamp",),
        ("x-request-timestamp",),
        ("Content-Type",),
        ("content-type",),
        ("format",),
        ("output",),
        *OUT_OF_BAND_ACTIONS,
    ),
)


def _validate_branches(fields: NativeOptions) -> None:
    if fields.keys() - set(_BRANCHES):
        raise OptionError("Unknown search branch")
    for branch in _BRANCHES:
        fields[branch] = resolve_options(_BRANCH_POLICY, {}, fields.get(branch, {}))


def _branch_query(target: str, branch: str, options: PreparedOptions) -> str:
    return dict(options.branch_queries).get(branch, target)


def _error_diagnostics(root: dict[str, object]) -> dict[str, object]:
    return best_effort_diagnostics(
        lambda: selected_error_fields({"code": root.get("Code"), "message": root.get("Message")})
    )


def _response_diagnostics(response: ResponseContext[object]) -> dict[str, object]:
    """Classify known envelope fields without parsing hits or changing retry handling."""
    try:
        payload = response.payload
    except ValueError:
        return safe_diagnostic_fields({"category": "decode", "semantic_result": "unknown"})
    invalid_envelope = {"category": "invalid_envelope", "semantic_result": "unknown"}
    if not isinstance(payload, dict) or type(payload.get("Code")) is not int:
        return safe_diagnostic_fields(invalid_envelope)
    if payload["Code"] != 0:
        return safe_diagnostic_fields(
            {
                "category": "provider_response",
                "semantic_result": "error",
                "response_kind": "object",
                **_error_diagnostics(payload),
            }
        )
    data = payload.get("Data")
    if not isinstance(data, dict) or not isinstance(data.get("Items"), list):
        return safe_diagnostic_fields(invalid_envelope)
    return safe_diagnostic_fields({"semantic_result": "success", "response_kind": "object"})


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
        self._secret = secret
        self._http = http_executor

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        site_fields, global_fields = (validate_native(options.values[key]) for key in _BRANCHES)

        async def run_branch(
            branch: str, fields: NativeOptions
        ) -> list[KeywordSearchHit] | Exception:
            try:
                with parser_diagnostics(private_options=options.private):
                    branch_query = _branch_query(query, branch, options)
                    branch_options = PreparedOptions(fields, options.private)
                    return await self._search_branch(branch_query, branch, branch_options)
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

    def _branch_url(self, query: str, branch: str, fields: NativeOptions) -> str:
        url = endpoint(self._api_url, f"/api/v1/content/{branch}")
        return query_url(url, compose_parameters({"Query": query}, fields))

    def validate_query(self, operation: str, target: str, options: PreparedOptions) -> None:
        for branch in _BRANCHES:
            fields = validate_native(options.values[branch])
            query = _branch_query(target, branch, options)
            validate_encoded_query(self._branch_url(query, branch, fields))

    async def _search_branch(
        self, query: str, branch: str, options: PreparedOptions
    ) -> list[KeywordSearchHit]:
        def request_headers() -> dict[str, str]:
            return {
                "Authorization": f"Bearer {self._secret.reveal()}",
                "X-Request-Timestamp": str(int(time.time())),
                "Content-Type": "application/json",
            }

        payload = await self._http.request_json(
            "GET",
            self._branch_url(query, branch, options.values),
            stage=branch,
            private_options=options.private,
            headers=request_headers,
            response_diagnostics=_response_diagnostics,
        )
        root = require_object(payload, self.name, branch, "response")
        code = root.get("Code")
        if type(code) is not int or code != 0:
            raise failure(
                self.name, branch, "provider reported failure", diagnostics=_error_diagnostics(root)
            )
        data = require_object(root.get("Data"), self.name, branch, "Data")
        items = require_list(data.get("Items"), self.name, branch, "Data.Items")
        counts = CandidateCounts(len(items))
        hits: list[KeywordSearchHit] = []
        for item in items:
            if not isinstance(item, dict):
                counts.reject("invalid_record_shape")
                continue
            try:
                hit = KeywordSearchHit(
                    url=non_empty_string(item.get("Url"), self.name, branch, "item.Url"),
                    title=optional_string(item.get("Title"), self.name, branch, "item.Title"),
                    snippet=optional_string(
                        item.get("ContentText"), self.name, branch, "item.ContentText"
                    ),
                )
            except ExecutionFailure:
                url_value = item.get("Url")
                missing_url = url_value is None or (
                    isinstance(url_value, str) and not url_value.strip()
                )
                counts.reject("missing_url" if missing_url else "invalid_record")
                continue
            hits.append(hit)
            counts.accept()
        log_event(
            _LOGGER,
            logging.DEBUG,
            "provider_candidates_summary",
            provider=self.name,
            stage=branch,
            phase="adapter",
            exc_info=False,
            **counts.as_fields(),
        )
        return hits
