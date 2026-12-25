"""Epochal fetch."""

from ....contracts.options import (
    NativeOptions,
    OperationPolicy,
    PreparedOptions,
    prepare_options,
)
from ....contracts.results import URLFetchCandidate
from ....url_normalization import NormalizedURL
from ..web_common import (
    failure,
    fetch_response_diagnostics,
    non_empty_string,
    parse_fetch_with_diagnostics,
    require_object,
)
from .common import PROTECTED, EpochalClient, check_limit


def _validate_fetch(fields: NativeOptions) -> None:
    check_limit(fields, "max_characters", 1_000_000)


class EpochalFetch(EpochalClient):
    fetch_policy = OperationPolicy(protected=PROTECTED, validate=_validate_fetch)

    async def fetch(
        self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate:
        options = effective_options or prepare_options(self.fetch_policy, {}, {})
        payload = await self._post(
            "fetch",
            {"url": str(url)},
            options,
            lambda response: fetch_response_diagnostics(response, self._parse_fetch),
        )
        return parse_fetch_with_diagnostics(payload, self._parse_fetch)

    def _parse_fetch(self, payload: object) -> URLFetchCandidate:
        root = require_object(payload, self.name, "fetch", "response")
        if root.get("error") is not None or root.get("page_error") is not None:
            raise failure(
                self.name,
                "fetch",
                "provider reported failure",
                diagnostics={"category": "provider_response", "semantic_result": "error"},
            )
        if root.get("status") != "success":
            raise failure(self.name, "fetch", "missing successful page status")
        content = non_empty_string(root.get("content"), self.name, "fetch", "content")
        try:
            content.encode("utf-8")
        except UnicodeEncodeError:
            # Do not chain the invalid page text into the execution failure.
            pass
        else:
            return URLFetchCandidate(raw_content=content, content=content)
        raise failure(self.name, "fetch", "invalid Markdown", reason_code="invalid_markdown")
