"""Paper-only alphaXiv Fetch over the shared outbound MCP client."""

import re

from ...contracts.options import NativeOptions, OperationPolicy, OptionError, PreparedOptions
from ...contracts.results import URLFetchCandidate
from ...observability import SecretValue
from ...url_normalization import NormalizedURL
from .._alphaxiv_mcp import call_tool
from .._alphaxiv_url import paper_id
from ..http import HttpExecutor
from ..native.web_common import failure

_MISSING_PAPER = re.compile(r"Paper not found for ID: [0-9]{4}\.[0-9]{4,5}(?:v[1-9][0-9]*)?")


def _validate_fetch(fields: NativeOptions) -> None:
    if fields:
        raise OptionError("alphaXiv Fetch does not support native options")


class AlphaXivFetchAdapter:
    """Retrieve extracted text only for supported paper links."""

    fetch_policy = OperationPolicy(validate=_validate_fetch)

    def __init__(
        self,
        *,
        name: str,
        api_url: str,
        secret: SecretValue,
        http_executor: HttpExecutor,
    ) -> None:
        self.name = name
        self._api_url = api_url
        self._secret = secret
        self._http = http_executor

    @staticmethod
    def supports_url(url: NormalizedURL) -> bool:
        return paper_id(url) is not None

    async def fetch(
        self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate:
        if effective_options is not None:
            _validate_fetch(effective_options.values)
        if not self.supports_url(url):
            raise failure(self.name, "fetch", "unsupported paper URL")
        text = await call_tool(
            self._http,
            api_url=self._api_url,
            secret=self._secret,
            stage="fetch",
            tool="get_paper_content",
            arguments={"url": str(url), "fullText": True},
        )
        if _MISSING_PAPER.fullmatch(text):
            raise failure(self.name, "fetch", "paper not found", reason_code="no_matching_result")
        if not text.strip():
            raise failure(self.name, "fetch", "no paper text", reason_code="empty_raw_content")
        return URLFetchCandidate(text, text)
