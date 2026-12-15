"""AnySearch unified search adapter."""

import logging
from collections.abc import Mapping

from ...observability import SecretValue
from ...provider_options import (
    OperationPolicy,
    PreparedOptions,
    compose_parameters,
    prepare_options,
)
from ...providers.contracts import KeywordSearchHit
from ..diagnostics import best_effort_diagnostics
from ..response import ResponseContext
from .common import (
    OUT_OF_BAND_ACTIONS,
    JsonRequester,
    endpoint,
    failure,
    keyword_hits_from_results,
    parser_diagnostics,
    require_list,
    require_object,
    selected_error_fields,
)


def _search_response_diagnostics(response: ResponseContext[object]) -> Mapping[str, object]:
    try:
        payload = response.payload
    except ValueError:
        return {"category": "decode", "semantic_result": "unknown"}
    if not isinstance(payload, dict):
        return {"category": "invalid_envelope", "semantic_result": "unknown"}
    code = payload.get("code")
    if isinstance(code, int) and not isinstance(code, bool) and code != 0:
        return {
            "category": "provider_response",
            "semantic_result": "error",
            "response_kind": "object",
            **selected_error_fields(payload),
        }
    data = payload.get("data")
    if (
        isinstance(code, int)
        and not isinstance(code, bool)
        and code == 0
        and isinstance(data, dict)
        and isinstance(data.get("results"), list)
    ):
        return {"semantic_result": "success", "response_kind": "object"}
    return {"category": "invalid_envelope", "semantic_result": "unknown"}


class AnySearchAdapter:
    search_policy = OperationPolicy(
        defaults={"max_results": 10},
        protected=(("query",), ("queries",), ("format",), *OUT_OF_BAND_ACTIONS),
    )

    def __init__(
        self,
        *,
        name: str,
        api_url: str,
        secret: SecretValue,
        http_executor: JsonRequester,
    ) -> None:
        self.name = name
        self._api_url = api_url
        self._secret = secret
        self._http = http_executor

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        payload = await self._http.request_json(
            "POST",
            endpoint(self._api_url, "/v1/search"),
            stage="search",
            response_diagnostics=_search_response_diagnostics,
            headers={"Authorization": f"Bearer {self._secret.reveal()}"},
            json_body=compose_parameters({"query": query, "format": "json"}, options.values),
            private_options=options.private,
        )
        with parser_diagnostics(private_options=options.private):
            return self._parse_search(payload)

    def _parse_search(self, payload: object) -> list[KeywordSearchHit]:
        root = require_object(payload, self.name, "search", "response")
        code = root.get("code")
        if not isinstance(code, int) or isinstance(code, bool) or code != 0:
            raise failure(
                self.name,
                "search",
                "provider reported failure",
                diagnostics=best_effort_diagnostics(
                    lambda: (
                        selected_error_fields(root)
                        if isinstance(code, int) and not isinstance(code, bool)
                        else {}
                    )
                ),
            )
        data = require_object(root.get("data"), self.name, "search", "data")
        results = require_list(data.get("results"), self.name, "search", "data.results")
        return keyword_hits_from_results(results, self.name, logger=logging.getLogger(__name__))
