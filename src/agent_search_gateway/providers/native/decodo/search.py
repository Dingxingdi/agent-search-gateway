"""Decodo search."""

import logging
from collections.abc import Mapping

from ....contracts.options import (
    PreparedOptions,
    compose_parameters,
    prepare_options,
)
from ....contracts.results import KeywordSearchHit
from ....errors import ExecutionFailure
from ....observability.diagnostics import best_effort_diagnostics
from ...response import ResponseContext
from ..web_common import (
    endpoint,
    failure,
    keyword_hits_from_results,
    parser_diagnostics,
    require_list,
    require_object,
    require_string,
)
from .common import POLICY, DecodoClient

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


class DecodoSearch(DecodoClient):
    search_policy = POLICY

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
