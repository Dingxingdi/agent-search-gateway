"""DeepSeek Markdown fetch."""

from collections.abc import Callable, Mapping
from urllib.parse import urlsplit

from ....contracts.options import (
    OperationPolicy,
    PreparedOptions,
    compose_parameters,
    prepare_options,
)
from ....contracts.results import URLFetchCandidate
from ....url_normalization import NormalizedURL
from ...response import ResponseContext
from ..web_common import (
    OUT_OF_BAND_ACTIONS,
    endpoint,
    failure,
    fetch_response_diagnostics,
    parse_fetch_with_diagnostics,
    parser_diagnostics,
    require_string,
)
from . import vercel
from .common import DeepSeekClient, _http_status_diagnostics, _response_object


def _fetch_response_diagnostics(
    response: ResponseContext[object], parse: Callable[[object], URLFetchCandidate]
) -> Mapping[str, object]:
    if not response.is_success:
        return _http_status_diagnostics(response)
    return fetch_response_diagnostics(response, parse)


class DeepSeekFetch(DeepSeekClient):
    fetch_policy = OperationPolicy(
        protected=(("url",), ("urls",), *OUT_OF_BAND_ACTIONS),
        validate_transport=vercel.validate_fetch_options,
    )

    async def fetch(
        self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate:
        options = effective_options or prepare_options(self.fetch_policy, {}, {})
        target = str(url)
        if len(target) > 8192:
            raise failure(self.name, "fetch", "URL must contain at most 8192 characters")
        if "@" in urlsplit(target).netloc:
            raise failure(self.name, "fetch", "URL must not contain userinfo")
        parameters = compose_parameters({"url": target}, options.values)
        payload: object
        if self._use_vercel:
            payload = await vercel.request_tool(
                self._http,
                provider=self.name,
                member_key=self._secret,
                stage="fetch",
                parameters=parameters,
            )
            diagnostics = vercel.payload_guard(provider=self.name, stage="fetch")
        else:
            payload = await self._http.request_json(
                "POST",
                endpoint(self._api_url, "/v1/tools/fetch"),
                stage="fetch",
                headers=self._headers,
                json_body=parameters,
                private_options=options.private,
                response_diagnostics=lambda response: _fetch_response_diagnostics(
                    response, self._parse_fetch
                ),
                preview_bodies=False,
            )
            diagnostics = parser_diagnostics(private_options=options.private)
        with diagnostics:
            return parse_fetch_with_diagnostics(payload, self._parse_fetch)

    def _parse_fetch(self, payload: object) -> URLFetchCandidate:
        root = _response_object(payload, self.name, "fetch")
        markdown = require_string(root.get("content"), self.name, "fetch", "content")
        if not markdown.strip():
            raise failure(
                self.name,
                "fetch",
                "content must be non-empty",
                diagnostics={"semantic_result": "empty", "response_kind": "object"},
            )
        try:
            markdown.encode("utf-8")
        except UnicodeEncodeError:
            pass
        else:
            return URLFetchCandidate(raw_content=markdown, content=markdown)
        # Leave the encoding exception context behind so it cannot retain page text.
        raise failure(self.name, "fetch", "content must be valid UTF-8")
