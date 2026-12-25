"""Firecrawl scrape."""

from ....contracts.options import (
    NativeOptions,
    OperationPolicy,
    OptionError,
    PreparedOptions,
    compose_parameters,
    prepare_options,
)
from ....contracts.results import URLFetchCandidate
from ....url_normalization import NormalizedURL
from ..web_common import (
    OUT_OF_BAND_ACTIONS,
    failure,
    fetch_response_diagnostics,
    optional_string,
    require_object,
)
from .common import FirecrawlClient, v2_endpoint
from .pdf import has_pdf_signature


def _page_body(
    result: dict[str, object],
    provider: str,
    stage: str,
    *,
    pdf_parser_enabled: bool,
) -> URLFetchCandidate:
    markdown = optional_string(result.get("markdown"), provider, stage, "markdown")
    raw_html = optional_string(result.get("rawHtml"), provider, stage, "rawHtml")
    raw = raw_html or markdown
    metadata = result.get("metadata")
    content_type = metadata.get("contentType") if isinstance(metadata, dict) else None
    media_type = (
        content_type.partition(";")[0].strip().casefold() if isinstance(content_type, str) else ""
    )
    text_page = media_type.startswith("text/") or media_type == "application/xhtml+xml"
    if (
        (not pdf_parser_enabled and media_type == "application/pdf")
        or not raw.strip()
        or has_pdf_signature(markdown, text_page=text_page)
        or has_pdf_signature(raw_html, text_page=text_page)
    ):
        raise failure(
            provider,
            stage,
            "page body is empty",
            diagnostics={"semantic_result": "empty", "response_kind": "object"},
        )
    return URLFetchCandidate(raw_content=raw, content=markdown)


def _validate_fetch(fields: NativeOptions) -> None:
    for key, allowed in (("formats", ("markdown", "rawHtml")), ("parsers", ("pdf", "image"))):
        if key not in fields:
            continue
        items = fields[key]
        if not isinstance(items, list) or (key == "formats" and not items):
            raise OptionError(f"Invalid {key} array")
        if any(not isinstance(item, str) or item not in allowed for item in items):
            raise OptionError(f"Unsupported {key} value")
        if len(set(items)) != len(items):
            raise OptionError(f"Duplicate {key} value")


class FirecrawlScrape(FirecrawlClient):
    fetch_policy = OperationPolicy(
        protected=(("url",), ("urls",), *OUT_OF_BAND_ACTIONS),
        validate=_validate_fetch,
        removed_config_keys={"scrape_formats": "formats", "scrape_parsers": "parsers"},
    )

    async def fetch(
        self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate:
        options = effective_options or prepare_options(self.fetch_policy, {}, {})
        body = compose_parameters({"url": str(url)}, options.values)
        parsers = body.get("parsers")
        pdf_parser_enabled = parsers is None or (isinstance(parsers, list) and "pdf" in parsers)

        def parse(value: object) -> URLFetchCandidate:
            root = self._successful_root(value, "fetch", private=options.private)
            data = require_object(root.get("data"), self.name, "fetch", "data")
            return _page_body(data, self.name, "fetch", pdf_parser_enabled=pdf_parser_enabled)

        payload = await self._http.request_json(
            "POST",
            v2_endpoint(self._api_url, "scrape"),
            stage="fetch",
            response_diagnostics=lambda response: fetch_response_diagnostics(response, parse),
            headers=self._headers,
            json_body=body,
            private_options=options.private,
        )
        return parse(payload)
