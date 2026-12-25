"""Apify Web Fetch."""

from functools import partial

from ....contracts.options import (
    OperationPolicy,
    PreparedOptions,
    compose_parameters,
    prepare_options,
)
from ....contracts.results import URLFetchCandidate
from ....url_normalization import NormalizedURL
from ..web_common import (
    failure,
    fetch_response_diagnostics,
    non_empty_string,
    normalized_match,
    parse_fetch_with_diagnostics,
    parser_diagnostics,
    require_object,
)
from .common import _ACTOR_CONTROLS, ApifyClient


class ApifyWebFetch(ApifyClient):
    fetch_policy = OperationPolicy(protected=(("url",), ("urls",), ("formats",), *_ACTOR_CONTROLS))

    async def fetch(
        self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate:
        options = effective_options or prepare_options(self.fetch_policy, {}, {})

        def parse(payload: object) -> URLFetchCandidate:
            root = self._response_root(payload, "fetch")
            if not normalized_match(
                root.get("url"), url, self.name, "fetch", equivalent_root_paths=True
            ):
                raise failure(self.name, "fetch", "matching fetch URL was not returned")
            fetch = require_object(root.get("fetch"), self.name, "fetch", "fetch")
            status = fetch.get("httpStatusCode")
            if type(status) is not int:
                raise failure(self.name, "fetch", "fetch.httpStatusCode must be an integer")
            if not 200 <= status < 300:
                raise failure(
                    self.name,
                    "fetch",
                    "target returned an unsuccessful status",
                    diagnostics={"category": "provider_response", "upstream_status": status},
                )
            markdown = non_empty_string(root.get("markdown"), self.name, "fetch", "markdown")
            return URLFetchCandidate(raw_content=markdown, content=markdown)

        payload = await self._http.request_json(
            "POST",
            self._fetch_api_url,
            stage="fetch",
            headers=self._headers,
            json_body=compose_parameters(
                {"url": str(url), "formats": ["markdown"]}, options.values
            ),
            private_options=options.private,
            preview_bodies=False,
            response_diagnostics=partial(fetch_response_diagnostics, parse=parse),
        )
        with parser_diagnostics(private_options=options.private):
            return parse_fetch_with_diagnostics(payload, parse)
