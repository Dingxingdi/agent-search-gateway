"""Shared transport, error inspection and candidate mapping for Qianfan."""

import logging
from abc import ABC, abstractmethod

from ....contracts.options import (
    NativeOptions,
    OperationPolicy,
    PreparedOptions,
    compose_parameters,
    prepare_options,
)
from ....contracts.results import KeywordSearchHit
from ....observability import SecretValue, log_event
from ....observability.diagnostics import CandidateCounts
from ....url_normalization import normalize_url
from ...http import ProviderResponseFailure
from ...response import ResponseContext
from ..web_common import (
    OUT_OF_BAND_ACTIONS,
    JsonRequester,
    configured_string,
    endpoint,
    non_empty_string,
    optional_string,
    parser_diagnostics,
    require_object,
)

_SEARCH_CONTROLS = (
    ("messages",),
    ("query",),
    ("queries",),
    ("q",),
    ("search_source",),
    ("stream",),
    ("response_format",),
    ("web_search",),
    ("agentic_search",),
    *OUT_OF_BAND_ACTIONS,
)
SEARCH_POLICY = OperationPolicy(protected=_SEARCH_CONTROLS)


def _response_diagnostics(response: ResponseContext[object]) -> dict[str, object]:
    """Preserve known QPS errors while the HTTP executor handles Retry-After."""
    if response.status_code != 429:
        return {}
    try:
        payload = response.payload
    except (ValueError, RecursionError):
        return {}
    if isinstance(payload, dict) and payload.get("code") == "RATE_LIMIT_SEARCH_QPS":
        return {"upstream_code": "RATE_LIMIT_SEARCH_QPS"}
    return {}


class QianfanClient(ABC):
    operation: str
    search_policy = SEARCH_POLICY

    def __init__(
        self,
        *,
        name: str,
        secret: SecretValue,
        http_executor: JsonRequester,
        api_url: str = "https://qianfan.baidubce.com",
    ) -> None:
        self.name = name
        self._api_url = configured_string(api_url, "api_url")
        self._secret = secret
        self._http = http_executor

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        with parser_diagnostics(private_options=options.private):
            return await self._search(query, options)

    @abstractmethod
    async def _search(self, query: str, options: PreparedOptions) -> list[KeywordSearchHit]: ...

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._secret.reveal()}"}

    async def _request(
        self, stage: str, core: NativeOptions, options: PreparedOptions
    ) -> dict[str, object]:
        payload = await self._http.request_json(
            "POST",
            endpoint(self._api_url, f"/v2/ai_search/{stage}"),
            stage=stage,
            headers=self._headers,
            json_body=compose_parameters(core, options.values),
            private_options=options.private,
            response_inspector=lambda response: self._inspect_response(stage, response),
            response_diagnostics=_response_diagnostics,
        )
        return require_object(payload, self.name, stage, "response")

    def _inspect_response(
        self, stage: str, response: ResponseContext[object]
    ) -> ProviderResponseFailure | None:
        if response.status_code not in (200, 429):
            return None
        try:
            payload = response.payload
        except (ValueError, RecursionError):
            return None
        if not isinstance(payload, dict) or "code" not in payload:
            return None
        code = payload["code"]
        reason = "business_error"
        diagnostics: dict[str, object] = {}
        if response.status_code == 429:
            if code not in ("QUOTA_USER_DAILY_FREE", "BILLING_INSUFFICIENT_BALANCE"):
                return None
            diagnostics["upstream_code"] = code
        elif type(code) not in (int, str) or (isinstance(code, str) and not code.strip()):
            reason = "invalid_envelope"
        elif code in ("InvalidArgument", "InternalError", 216003):
            diagnostics["upstream_code"] = code
        return ProviderResponseFailure(
            self.name,
            stage,
            status_code=response.status_code,
            retryable=False,
            safe_reason=reason,
            diagnostics=diagnostics,
        )

    def _log_counts(self, counts: CandidateCounts) -> None:
        log_event(
            logging.getLogger(__name__),
            logging.DEBUG,
            "provider_candidates_summary",
            provider=self.name,
            stage=self.operation,
            phase="adapter",
            exc_info=False,
            **counts.as_fields(),
        )

    def _hit(
        self,
        record: dict[str, object],
        *,
        url: object,
        stage: str,
        label: str,
        raw_content: str = "",
    ) -> KeywordSearchHit:
        original_url = non_empty_string(url, self.name, stage, "result.url")
        normalize_url(original_url)
        title = optional_string(record.get("title"), self.name, stage, "result.title")
        snippet = optional_string(record.get("snippet"), self.name, stage, "result.snippet")
        if label and not title.strip():
            title = label
            if not snippet.strip():
                snippet = label
        return KeywordSearchHit(
            url=original_url, title=title, snippet=snippet, raw_content=raw_content
        )
