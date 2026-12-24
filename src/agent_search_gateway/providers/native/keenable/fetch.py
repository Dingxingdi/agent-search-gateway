"""Keenable fetch endpoint."""

from functools import partial

from ....contracts.options import (
    OperationPolicy,
    PreparedOptions,
    compose_parameters,
    prepare_options,
    validate_encoded_query,
)
from ....contracts.results import URLFetchCandidate
from ....errors import InputFailure
from ....url_normalization import NormalizedURL, normalize_url
from ..web_common import (
    OUT_OF_BAND_ACTIONS,
    endpoint,
    failure,
    fetch_response_diagnostics,
    non_empty_string,
    parse_fetch_with_diagnostics,
    parser_diagnostics,
    query_url,
    require_object,
    require_string,
)
from .common import KeenableClient, _error_code, _error_diagnostics


class KeenableFetch(KeenableClient):
    fetch_policy = OperationPolicy(
        protected=(("url",), ("urls",), ("format",), ("output",), *OUT_OF_BAND_ACTIONS),
        query_paths=((),),
    )

    def _fetch_url(self, url: str, options: PreparedOptions) -> str:
        parameters = compose_parameters({"url": str(url)}, options.values)
        return query_url(endpoint(self._api_url, "/v1/fetch"), parameters)

    def validate_query(self, operation: str, target: str, options: PreparedOptions) -> None:
        validate_encoded_query(self._fetch_url(target, options))

    async def fetch(
        self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate:
        options = effective_options or prepare_options(self.fetch_policy, {}, {})
        payload = await self._http.request_json(
            "GET",
            self._fetch_url(url, options),
            stage="fetch",
            private_options=options.private,
            headers=self._headers,
            response_inspector=lambda response: self._inspect_response(response, "fetch"),
            response_diagnostics=partial(fetch_response_diagnostics, parse=self._parse_fetch),
        )
        with parser_diagnostics(private_options=options.private):
            return parse_fetch_with_diagnostics(payload, self._parse_fetch)

    def _parse_fetch(self, payload: object) -> URLFetchCandidate:
        root = require_object(payload, self.name, "fetch", "response")
        code = _error_code(root)
        if code is not None:
            raise failure(
                self.name,
                "fetch",
                "provider reported failure",
                diagnostics=_error_diagnostics(code),
            )
        returned_url = non_empty_string(root.get("url"), self.name, "fetch", "url")
        try:
            normalize_url(returned_url)
        except InputFailure:
            raise failure(self.name, "fetch", "response URL is invalid") from None
        value = root.get("content")
        if value is None or (isinstance(value, str) and not value.strip()):
            raise failure(
                self.name,
                "fetch",
                "page body is empty",
                diagnostics={"semantic_result": "empty", "response_kind": "object"},
            )
        content = require_string(value, self.name, "fetch", "content")
        return URLFetchCandidate(content, content)
