"""SerpApi Google Search adapter."""

import logging
from functools import partial
from urllib.parse import urlencode

from ...observability import SecretValue
from ...provider_options import (
    OperationPolicy,
    PreparedOptions,
    compose_parameters,
    prepare_options,
    validate_query_scalars,
)
from ...providers.contracts import KeywordSearchHit
from .common import (
    OUT_OF_BAND_ACTIONS,
    JsonRequester,
    configured_string,
    endpoint,
    json_search_response_diagnostics,
    organic_search_hits,
    parser_diagnostics,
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
        validate=validate_query_scalars,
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
        self._api_url = configured_string(api_url, "api_url").rstrip("?")
        self._secret = secret
        self._http = http_executor

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        parameters = compose_parameters(
            {"engine": "google", "q": query, "api_key": self._secret.reveal()}, options.values
        )
        request_url = f"{endpoint(self._api_url, '/search')}?{urlencode(parameters)}"
        payload = await self._http.request_json(
            "GET",
            request_url,
            stage="search",
            private_options=options.private,
            response_diagnostics=partial(
                json_search_response_diagnostics, results_key="organic_results"
            ),
        )
        with parser_diagnostics(private_options=options.private):
            return organic_search_hits(payload, self.name, logger=logging.getLogger(__name__))
