"""SerpApi Google Search adapter."""

import logging
from functools import partial

from ...contracts.options import (
    OperationPolicy,
    PreparedOptions,
    compose_parameters,
    prepare_options,
    validate_encoded_query,
)
from ...contracts.results import KeywordSearchHit
from ...observability import SecretValue
from ..native.web_common import (
    OUT_OF_BAND_ACTIONS,
    JsonRequester,
    configured_string,
    endpoint,
    json_search_response_diagnostics,
    organic_search_hits,
    parser_diagnostics,
    query_url,
)


class SerpApiAdapter:
    search_policy = OperationPolicy(
        protected=(
            ("engine",),
            ("q",),
            ("query",),
            ("queries",),
            ("url",),
            ("api_key",),
            ("format",),
            ("output",),
            ("async",),
            ("json_restrictor",),
            *OUT_OF_BAND_ACTIONS,
        ),
        query_paths=((),),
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
        self._api_url = configured_string(api_url, "api_url")
        self._secret = secret
        self._http = http_executor

    def _search_url(self, query: str, options: PreparedOptions) -> str:
        parameters = compose_parameters(
            {"engine": "google", "q": query, "api_key": self._secret.reveal()}, options.values
        )
        return query_url(endpoint(self._api_url, "/search"), parameters)

    def validate_query(self, operation: str, target: str, options: PreparedOptions) -> None:
        validate_encoded_query(self._search_url(target, options))

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        payload = await self._http.request_json(
            "GET",
            self._search_url(query, options),
            stage="search",
            private_options=options.private,
            response_diagnostics=partial(
                json_search_response_diagnostics, results_key="organic_results"
            ),
        )
        with parser_diagnostics(private_options=options.private):
            return organic_search_hits(payload, self.name, logger=logging.getLogger(__name__))
