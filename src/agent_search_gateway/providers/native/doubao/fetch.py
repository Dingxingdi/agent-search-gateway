"""Doubao fetch endpoint."""

from collections.abc import Mapping

from ....contracts.options import (
    OperationPolicy,
    PreparedOptions,
    compose_parameters,
    prepare_options,
)
from ....contracts.results import URLFetchCandidate
from ....url_normalization import NormalizedURL
from ...http import ProviderResponseFailure
from ...response import ResponseContext
from ..web_common import (
    OUT_OF_BAND_ACTIONS,
    endpoint,
    failure,
    fetch_response_diagnostics,
    non_empty_string,
    parse_fetch_with_diagnostics,
    parser_diagnostics,
    require_object,
)
from .common import DoubaoClient, _error_diagnostics, _metadata_error

_FETCH_RETRYABLE_CODES = frozenset({"700429", "10500", "10502"})


class DoubaoFetch(DoubaoClient):
    fetch_policy = OperationPolicy(
        protected=(("Url",), ("Urls",), ("url",), ("urls",), *OUT_OF_BAND_ACTIONS)
    )

    async def fetch(
        self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate:
        options = effective_options or prepare_options(self.fetch_policy, {}, {})
        payload = await self._http.request_json(
            "POST",
            endpoint(self._api_url, "/fetch"),
            stage="fetch",
            headers=self._headers,
            json_body=compose_parameters({"Url": str(url)}, options.values),
            private_options=options.private,
            response_inspector=self._inspect_fetch_response,
            response_diagnostics=self._fetch_response_diagnostics,
        )
        with parser_diagnostics(private_options=options.private):
            return parse_fetch_with_diagnostics(payload, self._parse_fetch)

    def _parse_fetch(self, payload: object) -> URLFetchCandidate:
        root = require_object(payload, self.name, "fetch", "response")
        if "ResponseMetadata" in root:
            require_object(root["ResponseMetadata"], self.name, "fetch", "ResponseMetadata")
        error = _metadata_error(root)
        if error is not None:
            raise failure(
                self.name,
                "fetch",
                "provider reported failure",
                diagnostics=_error_diagnostics(error),
            )
        result = require_object(root.get("Result"), self.name, "fetch", "Result")
        data = require_object(result.get("Data"), self.name, "fetch", "Data")
        status_code = data.get("StatusCode")
        if type(status_code) is not int or not 200 <= status_code < 300:
            raise failure(self.name, "fetch", "origin status must be an integer 2xx")
        content = data.get("ContentText")
        if content is None or (isinstance(content, str) and not content.strip()):
            raise failure(
                self.name,
                "fetch",
                "ContentText must be non-empty",
                diagnostics={"semantic_result": "empty"},
            )
        content = non_empty_string(content, self.name, "fetch", "ContentText")
        return URLFetchCandidate(raw_content=content, content=content)

    def _fetch_response_diagnostics(
        self, response: ResponseContext[object]
    ) -> Mapping[str, object]:
        return {
            "response_kind": "object",
            **fetch_response_diagnostics(response, self._parse_fetch),
        }

    def _inspect_fetch_response(
        self, response: ResponseContext[object]
    ) -> ProviderResponseFailure | None:
        return self._inspect_response(response, "fetch", _FETCH_RETRYABLE_CODES)
