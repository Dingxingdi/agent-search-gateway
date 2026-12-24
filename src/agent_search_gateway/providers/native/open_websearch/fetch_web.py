"""OpenWebSearch fetch web endpoint."""

from ....contracts.options import (
    OperationPolicy,
    PreparedOptions,
    compose_parameters,
    prepare_options,
)
from ....contracts.results import URLFetchCandidate
from ....url_normalization import NormalizedURL
from ..web_common import (
    OUT_OF_BAND_ACTIONS,
    endpoint,
    failure,
    fetch_response_diagnostics,
    non_empty_string,
    parse_fetch_with_diagnostics,
)
from .common import OpenWebSearchClient


class OpenWebFetch(OpenWebSearchClient):
    fetch_policy = OperationPolicy(protected=(("url",), ("urls",), *OUT_OF_BAND_ACTIONS))

    async def fetch(
        self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate:
        options = effective_options or prepare_options(self.fetch_policy, {}, {})

        def parse(value: object) -> URLFetchCandidate:
            return self._parse_fetch(value, private=options.private)

        payload = await self._http.request_json(
            "POST",
            endpoint(self._api_url, "/fetch-web"),
            stage="fetch",
            json_body=compose_parameters({"url": str(url)}, options.values),
            private_options=options.private,
            response_inspector=lambda response: self._inspect_response(response, "fetch"),
            response_diagnostics=lambda response: fetch_response_diagnostics(response, parse),
        )
        return parse_fetch_with_diagnostics(payload, parse)

    def _parse_fetch(self, payload: object, *, private: bool) -> URLFetchCandidate:
        data = self._response_data(payload, "fetch", private=private)
        content = data.get("content")
        if content is None or (isinstance(content, str) and not content.strip()):
            raise failure(
                self.name,
                "fetch",
                "data.content must be non-empty",
                diagnostics={"semantic_result": "empty"},
            )
        content = non_empty_string(content, self.name, "fetch", "data.content")
        return URLFetchCandidate(content, content)
