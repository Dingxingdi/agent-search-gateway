"""You.com Contents."""

from collections.abc import Mapping

from ....contracts.options import (
    OperationPolicy,
    PreparedOptions,
    compose_parameters,
    prepare_options,
)
from ....contracts.results import URLFetchCandidate
from ....errors import ExecutionFailure
from ....url_normalization import NormalizedURL
from ...response import ResponseContext
from ..web_common import (
    endpoint,
    failure,
    fetch_response_diagnostics,
    normalized_match,
    parse_fetch_with_diagnostics,
    parser_diagnostics,
    require_list,
    require_object,
)
from .common import _CONTROLS, YouComClient, _error_code, _error_diagnostics, _validate_transport


class YouComContents(YouComClient):
    fetch_policy = OperationPolicy(
        protected=(("url",), ("urls",), ("formats",), *_CONTROLS),
        validate_transport=_validate_transport,
    )

    async def fetch(
        self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate:
        options = effective_options or prepare_options(self.fetch_policy, {}, {})
        if self._use_mcp:
            decoded = await self._call_mcp(
                "you-extract",
                compose_parameters({"url": str(url)}, options.values),
                "fetch",
                lambda payload: parse_fetch_with_diagnostics(
                    payload, lambda value: self._parse_mcp_fetch(value, url)
                ),
                private_options=options.private,
            )
            if not isinstance(decoded, URLFetchCandidate):
                raise failure(self.name, "fetch", "invalid decoded fetch result")
            return decoded
        payload = await self._http.request_json(
            "POST",
            endpoint(self._api_url, "/v1/contents"),
            stage="fetch",
            headers=self._rest_headers(),
            json_body=compose_parameters(
                {"urls": [str(url)], "formats": ["markdown"]}, options.values
            ),
            private_options=options.private,
            response_diagnostics=lambda response: self._fetch_response_diagnostics(response, url),
            response_inspector=lambda response: self._inspect_response(response, "fetch"),
        )
        with parser_diagnostics(private_options=options.private):
            return parse_fetch_with_diagnostics(
                payload, lambda value: self._parse_fetch(value, url)
            )

    def _parse_mcp_fetch(self, payload: object, target: NormalizedURL) -> URLFetchCandidate:
        root = require_object(payload, self.name, "fetch", "response")
        output = require_object(root.get("output"), self.name, "fetch", "output")
        if "url" in output and not normalized_match(output["url"], target, self.name, "fetch"):
            raise failure(
                self.name,
                "fetch",
                "no matching result",
                diagnostics={"response_kind": "object", "semantic_result": "no_match"},
            )
        contents = require_object(output.get("contents"), self.name, "fetch", "output.contents")
        full_page = require_object(
            contents.get("full_page"), self.name, "fetch", "output.contents.full_page"
        )
        markdown = full_page.get("markdown")
        if not isinstance(markdown, str) or not markdown.strip():
            raise failure(
                self.name,
                "fetch",
                "matching markdown is empty",
                diagnostics={"response_kind": "object", "semantic_result": "empty"},
            )
        try:
            markdown.encode("utf-8")
        except UnicodeEncodeError:
            pass
        else:
            return URLFetchCandidate(raw_content=markdown, content=markdown)
        raise failure(
            self.name,
            "fetch",
            "matching markdown contains invalid Unicode",
            diagnostics={"response_kind": "object"},
        )

    def _parse_fetch(self, payload: object, target: NormalizedURL) -> URLFetchCandidate:
        code = _error_code(payload)
        if code is not None:
            raise failure(
                self.name,
                "fetch",
                "provider reported failure",
                diagnostics=_error_diagnostics(code),
            )
        results = require_list(payload, self.name, "fetch", "response")
        empty_match_seen = False
        for item in results:
            try:
                record = require_object(item, self.name, "fetch", "result")
                if not normalized_match(record.get("url"), target, self.name, "fetch"):
                    continue
            except ExecutionFailure:
                continue
            markdown = record.get("markdown")
            if isinstance(markdown, str) and markdown.strip():
                return URLFetchCandidate(markdown, markdown)
            empty_match_seen = True
        raise failure(
            self.name,
            "fetch",
            "matching markdown is empty" if empty_match_seen else "no matching result",
            diagnostics={
                "response_kind": "array",
                "semantic_result": "empty" if empty_match_seen else "no_match",
            },
        )

    def _fetch_response_diagnostics(
        self, response: ResponseContext[object], target: NormalizedURL
    ) -> Mapping[str, object]:
        fields = dict(
            fetch_response_diagnostics(response, lambda value: self._parse_fetch(value, target))
        )
        if fields.get("semantic_result") == "success":
            fields["response_kind"] = "array"
        return fields
