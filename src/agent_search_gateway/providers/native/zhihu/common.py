"""Shared transport and response handling for Zhihu searches."""

import logging
import time
from typing import ClassVar, Literal

from ....contracts.options import (
    OperationPolicy,
    PreparedOptions,
    compose_parameters,
    prepare_options,
    validate_encoded_query,
)
from ....contracts.results import KeywordSearchHit
from ....errors import ExecutionFailure
from ....observability import SecretValue, log_event
from ....observability.diagnostics import (
    CandidateCounts,
    best_effort_diagnostics,
    safe_diagnostic_fields,
)
from ...response import ResponseContext
from ..web_common import (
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

_LOGGER = logging.getLogger(__name__)
Operation = Literal["zhihu_search", "global_search"]
SEARCH_POLICY = OperationPolicy(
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
        ("zhihu_search",),
        ("global_search",),
        *OUT_OF_BAND_ACTIONS,
    ),
    query_paths=((),),
)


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


class ZhihuClient:
    operation: ClassVar[Operation]
    search_policy = SEARCH_POLICY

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

    def _url(self, query: str, options: PreparedOptions) -> str:
        url = endpoint(self._api_url, f"/api/v1/content/{self.operation}")
        return query_url(url, compose_parameters({"Query": query}, options.values))

    def validate_query(self, operation: str, target: str, options: PreparedOptions) -> None:
        validate_encoded_query(self._url(target, options))

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        with parser_diagnostics(private_options=options.private):
            return await self._request(query, options)

    async def _request(self, query: str, options: PreparedOptions) -> list[KeywordSearchHit]:
        stage = self.operation

        def request_headers() -> dict[str, str]:
            return {
                "Authorization": f"Bearer {self._secret.reveal()}",
                "X-Request-Timestamp": str(int(time.time())),
                "Content-Type": "application/json",
            }

        payload = await self._http.request_json(
            "GET",
            self._url(query, options),
            stage=stage,
            private_options=options.private,
            headers=request_headers,
            response_diagnostics=_response_diagnostics,
        )
        root = require_object(payload, self.name, stage, "response")
        code = root.get("Code")
        if type(code) is not int or code != 0:
            raise failure(
                self.name, stage, "provider reported failure", diagnostics=_error_diagnostics(root)
            )
        data = require_object(root.get("Data"), self.name, stage, "Data")
        items = require_list(data.get("Items"), self.name, stage, "Data.Items")
        counts = CandidateCounts(len(items))
        hits: list[KeywordSearchHit] = []
        for item in items:
            if not isinstance(item, dict):
                counts.reject("invalid_record_shape")
                continue
            try:
                hit = KeywordSearchHit(
                    url=non_empty_string(item.get("Url"), self.name, stage, "item.Url"),
                    title=optional_string(item.get("Title"), self.name, stage, "item.Title"),
                    snippet=optional_string(
                        item.get("ContentText"), self.name, stage, "item.ContentText"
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
            stage=stage,
            phase="adapter",
            exc_info=False,
            **counts.as_fields(),
        )
        return hits
