"""Decodo Web Data API Search and Markdown Fetch adapter."""

import json
import logging
from collections.abc import Mapping

from ...contracts.options import (
    OperationPolicy,
    PreparedOptions,
    compose_parameters,
    prepare_options,
)
from ...contracts.results import KeywordSearchHit, URLFetchCandidate
from ...errors import ExecutionFailure
from ...observability import SecretValue
from ...observability.diagnostics import best_effort_diagnostics
from ...url_normalization import NormalizedURL
from ..native.json_projection import parse_json_integer, shallow_json_projection
from ..native.web_common import (
    PROXY_CONTROLS,
    HttpRequester,
    configured_string,
    endpoint,
    failure,
    keyword_hits_from_results,
    non_empty_string,
    parser_diagnostics,
    require_list,
    require_object,
    require_string,
)
from ..response import ResponseContext

_LOGGER = logging.getLogger(__name__)


def _search_results(payload: object, provider: str) -> tuple[str, list[object]]:
    fields: dict[str, object] = {"category": "invalid_envelope", "semantic_result": "unknown"}
    try:
        root = require_object(payload, provider, "search", "response")
        fields["response_kind"] = "object"
        status = require_string(root.get("status"), provider, "search", "status")
        fields["upstream_status"] = status
        if status != "done":
            if status == "failed":
                fields.update(
                    category="provider_response",
                    semantic_result="error",
                    upstream_message=root.get("message"),
                )
            raise failure(
                provider,
                "search",
                "provider reported failure" if status == "failed" else "status must be done",
            )
        results_key = "search_results" if "search_results" in root else "organic"
        return results_key, require_list(root.get(results_key), provider, "search", results_key)
    except ExecutionFailure as exc:
        exc.diagnostics = best_effort_diagnostics(lambda: fields)
        raise


def _updated_snippet(row: Mapping[str, object]) -> object:
    outline = row.get("outline")
    if isinstance(outline, list):
        parts: dict[str, None] = {}
        for item in outline:
            if not isinstance(item, str) or not (part := item.strip()):
                continue
            try:
                part.encode("utf-8")
            except UnicodeEncodeError:
                continue
            parts[part] = None
        if parts:
            return " ".join(parts)
    return row.get("description")


def _fetch_content(text: str, provider: str) -> str:
    if not text.strip():
        raise failure(
            provider,
            "fetch",
            "page body is empty",
            diagnostics={"semantic_result": "empty", "response_kind": "text"},
        )
    if not text.lstrip().startswith("{"):
        return text
    depth_limited = False
    try:
        payload = json.loads(text, parse_int=parse_json_integer)
    except json.JSONDecodeError:
        return text
    except ValueError:
        raise failure(
            provider,
            "fetch",
            "response JSON could not be decoded",
            diagnostics={"category": "invalid_envelope", "semantic_result": "unknown"},
        ) from None
    except RecursionError:
        depth_limited = True
        try:
            payload = shallow_json_projection(text)
        except ValueError:
            raise failure(
                provider,
                "fetch",
                "response structure cannot be determined after decoder depth limit",
                diagnostics={"category": "invalid_envelope", "semantic_result": "unknown"},
            ) from None
    if not isinstance(payload, dict):
        return text
    results = payload.get("results")
    identified = (
        isinstance(results, list)
        and any(isinstance(row, dict) and "task_id" in row for row in results)
    ) or (isinstance(results, dict) and "task_id" in results)
    if not identified:
        return text

    fields: dict[str, object] = {
        "category": "invalid_envelope",
        "semantic_result": "unknown",
        "response_kind": "object",
    }
    try:
        if depth_limited:
            # Projection recognizes framing only; its discarded values are unvalidated.
            raise failure(provider, "fetch", "native response exceeds decoder depth limit")
        rows = require_list(results, provider, "fetch", "results")
        if len(rows) != 1:
            raise failure(provider, "fetch", "results must contain exactly one result")
        row = require_object(rows[0], provider, "fetch", "result")
        non_empty_string(row.get("task_id"), provider, "fetch", "result.task_id")
        status = row.get("status_code")
        if type(status) is not int:
            raise failure(provider, "fetch", "result.status_code must be an integer")
        if not 200 <= status < 300 or status in {202, 204}:
            fields.update(
                category="provider_response", semantic_result="error", upstream_status=status
            )
            reason = "result is unfinished" if status in {202, 204} else "result reported failure"
            raise failure(provider, "fetch", reason)
        return non_empty_string(row.get("content"), provider, "fetch", "result.content")
    except ExecutionFailure as exc:
        exc.diagnostics = best_effort_diagnostics(lambda: fields)
        raise


class DecodoAdapter:
    search_policy = OperationPolicy(
        protected=(
            ("markdown",),
            ("target",),
            ("parse",),
            ("parser_type",),
            ("http_method",),
            ("payload",),
            ("js_instructions",),
            ("jsInstructions",),
            ("browser_actions",),
            ("browserActions",),
            *PROXY_CONTROLS,
        ),
    )
    fetch_policy = search_policy

    def __init__(
        self,
        *,
        name: str,
        api_url: str,
        secret: SecretValue,
        http_executor: HttpRequester,
    ) -> None:
        self.name = name
        self._api_url = configured_string(api_url, "api_url").rstrip("/")
        self._secret = secret
        self._http = http_executor

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._secret.reveal()}"}

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        payload = await self._http.request_json(
            "POST",
            endpoint(self._api_url, "/v1/search"),
            stage="search",
            private_options=options.private,
            response_diagnostics=self._search_response_diagnostics,
            preview_bodies=False,
            headers=self._headers,
            json_body=compose_parameters({"query": query}, options.values),
        )
        with parser_diagnostics(private_options=options.private):
            key, results = _search_results(payload, self.name)
        projected = [
            {
                "link": item.get("link"),
                "title": item.get("title"),
                "snippet": (
                    _updated_snippet(item) if key == "search_results" else item.get("description")
                ),
            }
            if isinstance(item, dict)
            else item
            for item in results
        ]
        return keyword_hits_from_results(projected, self.name, logger=_LOGGER, url_key="link")

    async def fetch(
        self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate:
        options = effective_options or prepare_options(self.fetch_policy, {}, {})
        decoded = await self._http.request_json(
            "POST",
            endpoint(self._api_url, "/v1/scrape"),
            stage="fetch",
            private_options=options.private,
            response_decoder=lambda response: _fetch_content(response.text, self.name),
            response_diagnostics=self._fetch_response_diagnostics,
            headers=self._headers,
            json_body=compose_parameters({"url": str(url), "markdown": True}, options.values),
        )
        markdown = require_string(decoded, self.name, "fetch", "response")
        return URLFetchCandidate(markdown, markdown)

    def _fetch_response_diagnostics(
        self, response: ResponseContext[object]
    ) -> Mapping[str, object]:
        fields: dict[str, object] = {"response_kind": "text"}
        if not response.is_success:
            fields["semantic_result"] = "error"
        return fields

    def _search_response_diagnostics(
        self, response: ResponseContext[object]
    ) -> Mapping[str, object]:
        try:
            payload = response.payload
        except ValueError:
            return {"category": "decode", "semantic_result": "unknown"}
        try:
            _search_results(payload, self.name)
        except ExecutionFailure as exc:
            return exc.diagnostics
        return {"semantic_result": "success", "response_kind": "object", "upstream_status": "done"}
