"""Jina Reader fetch adapter."""

from ...contracts.options import (
    OperationPolicy,
    PreparedOptions,
    compose_parameters,
    prepare_options,
)
from ...contracts.results import URLFetchCandidate
from ...url_normalization import NormalizedURL
from ..native.web_common import OUT_OF_BAND_ACTIONS, TextRequester, configured_string, failure


class JinaReaderAdapter:
    fetch_policy = OperationPolicy(
        protected=(
            ("url",),
            ("urls",),
            ("html",),
            ("pdf",),
            ("respondWith",),
            *OUT_OF_BAND_ACTIONS,
        )
    )

    def __init__(
        self,
        *,
        name: str,
        api_url: str,
        http_executor: TextRequester,
    ) -> None:
        self.name = name
        self._api_url = configured_string(api_url, "api_url").rstrip("/")
        self._http = http_executor

    async def fetch(
        self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate:
        options = effective_options or prepare_options(self.fetch_policy, {}, {})
        text = await self._http.request_text(
            "POST",
            self._api_url,
            stage="fetch",
            headers={"X-No-Cache": "true"},
            json_body=compose_parameters({"url": str(url)}, options.values),
            private_options=options.private,
        )
        if not text.strip():
            raise failure(
                self.name,
                "fetch",
                "page body is empty",
                diagnostics={"semantic_result": "empty", "response_kind": "text"},
            )
        return URLFetchCandidate(text, text)
