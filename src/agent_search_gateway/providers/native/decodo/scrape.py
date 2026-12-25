"""Decodo scrape."""

import json
from collections.abc import Mapping

from ....contracts.options import (
    PreparedOptions,
    compose_parameters,
    prepare_options,
)
from ....contracts.results import URLFetchCandidate
from ....errors import ExecutionFailure
from ....observability.diagnostics import best_effort_diagnostics
from ....url_normalization import NormalizedURL
from ...response import ResponseContext
from ..json_projection import parse_json_integer, shallow_json_projection
from ..web_common import (
    endpoint,
    failure,
    non_empty_string,
    require_list,
    require_object,
    require_string,
)
from .common import POLICY, DecodoClient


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


class DecodoScrape(DecodoClient):
    fetch_policy = POLICY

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
