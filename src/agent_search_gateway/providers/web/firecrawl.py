"""Firecrawl v2 search and scrape adapter."""

import logging
import re
from base64 import b64decode
from collections.abc import Mapping

from ...errors import ExecutionFailure
from ...observability import SecretValue, log_event
from ...provider_options import (
    NativeOptions,
    OperationPolicy,
    OptionError,
    PreparedOptions,
    compose_parameters,
    prepare_options,
)
from ...providers.contracts import KeywordSearchHit, URLFetchCandidate
from ...url_normalization import NormalizedURL
from ..diagnostics import CandidateCounts, best_effort_diagnostics
from ..response import ResponseContext
from .common import (
    OUT_OF_BAND_ACTIONS,
    JsonRequester,
    candidate_rejection_reason,
    endpoint,
    failure,
    fetch_response_diagnostics,
    non_empty_string,
    optional_string,
    require_list,
    require_object,
    selected_error_fields,
)


def _v2_endpoint(api_url: str, suffix: str) -> str:
    base = api_url.rstrip("/")
    if base.endswith("/v2"):
        return endpoint(base, suffix)
    return endpoint(base, f"/v2/{suffix.lstrip('/')}")


_PDF_HEADER = re.compile(r"[\s\ufeff]*%PDF-[0-9]\.[0-9][ \t]*(?:[\r\n]\s*|\Z)")
_PDF_STRUCTURE = re.compile(
    r"(?:\A|[\r\n])[ \t]*(?:[0-9]+[ \t]+[0-9]+[ \t]+obj\b|%%EOF\b|%[\x80-\xff]{4})"
)
_BASE64_PDF = re.compile(r"[\s\ufeff]*(?P<uri>(?i:data:[^,]*;base64,)\s*)?(?=JVBERi0)")


def _has_pdf_signature(value: str) -> bool:
    encoded = _BASE64_PDF.match(value)
    if encoded:
        # Inspect only the opening bytes, allowing for line-wrapped Base64.
        sample = value[encoded.end() : encoded.end() + 2048].rstrip()
        prefix = sample.replace("\r", "").replace("\n", "")[:1024]
        try:
            value = b64decode(prefix + "=" * (-len(prefix) % 4), validate=True).decode("latin-1")
        except ValueError:
            return False

    header = _PDF_HEADER.match(value)
    if not header:
        return False
    if header.end() == len(value):
        # An isolated raw header or data URI has no body. A bare encoded example can be text.
        return encoded is None or encoded["uri"] is not None
    # Articles can quote a version header on its own line. Look for an indirect
    # object, end marker or binary comment before discarding the following text.
    return _PDF_STRUCTURE.search(value[header.end() : header.end() + 1024]) is not None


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
    unparsed_pdf = (
        not pdf_parser_enabled
        and isinstance(content_type, str)
        and content_type.partition(";")[0].strip().casefold() == "application/pdf"
    )
    if (
        unparsed_pdf
        or not raw.strip()
        or _has_pdf_signature(markdown)
        or _has_pdf_signature(raw_html)
    ):
        raise failure(
            provider,
            stage,
            "page body is empty",
            diagnostics={"semantic_result": "empty", "response_kind": "object"},
        )
    return URLFetchCandidate(raw_content=raw, content=markdown)


def _search_response_diagnostics(response: ResponseContext[object]) -> Mapping[str, object]:
    try:
        payload = response.payload
    except ValueError:
        return {"category": "decode", "semantic_result": "unknown"}
    if not isinstance(payload, dict):
        return {"category": "invalid_envelope", "semantic_result": "unknown"}
    if payload.get("success") is not True:
        return {
            "category": "provider_response",
            "semantic_result": "error",
            "response_kind": "object",
            **selected_error_fields(payload.get("error")),
        }
    data = payload.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("web"), list):
        return {"category": "invalid_envelope", "semantic_result": "unknown"}
    return {"semantic_result": "success", "response_kind": "object"}


def _validate_search(fields: NativeOptions) -> None:
    if "limit" in fields:
        limit = fields["limit"]
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise OptionError("limit must be an integer from 1 to 100")
    if "highlights" in fields and not isinstance(fields["highlights"], bool):
        raise OptionError("highlights must be boolean")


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


class FirecrawlAdapter:
    search_policy = OperationPolicy(
        protected=(
            ("query",),
            ("queries",),
            ("sources",),
            ("scrapeOptions",),
            ("scrape_options",),
            ("scrape",),
            ("fetchPageContent",),
            ("formats",),
            ("parsers",),
            *OUT_OF_BAND_ACTIONS,
        ),
        validate=_validate_search,
        removed_config_keys={"search_limit": "limit", "search_highlights": "highlights"},
    )
    fetch_policy = OperationPolicy(
        protected=(("url",), ("urls",), *OUT_OF_BAND_ACTIONS),
        validate=_validate_fetch,
        removed_config_keys={"scrape_formats": "formats", "scrape_parsers": "parsers"},
    )

    def __init__(
        self,
        *,
        name: str,
        api_url: str,
        secret: SecretValue,
        http_executor: JsonRequester,
    ) -> None:
        self.name = name
        self._api_url = api_url
        self._secret = secret
        self._http = http_executor

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._secret.reveal()}"}

    async def search(
        self, query: str, *, effective_options: PreparedOptions | None = None
    ) -> list[KeywordSearchHit]:
        options = effective_options or prepare_options(self.search_policy, {}, {})
        payload = await self._http.request_json(
            "POST",
            _v2_endpoint(self._api_url, "search"),
            stage="search",
            response_diagnostics=_search_response_diagnostics,
            headers=self._headers,
            json_body=compose_parameters({"query": query, "sources": ["web"]}, options.values),
            private_options=options.private,
        )
        root = self._successful_root(payload, "search", private=options.private)
        data = require_object(root.get("data"), self.name, "search", "data")
        web = require_list(data.get("web"), self.name, "search", "data.web")
        counts = CandidateCounts(len(web))
        hits: list[KeywordSearchHit] = []
        for item in web:
            try:
                result = require_object(item, self.name, "search", "result")
                url = non_empty_string(result.get("url"), self.name, "search", "result.url")
                hits.append(
                    KeywordSearchHit(
                        url=url,
                        title=optional_string(
                            result.get("title"), self.name, "search", "result.title"
                        ),
                        snippet=optional_string(
                            result.get("description"),
                            self.name,
                            "search",
                            "result.description",
                        ),
                        raw_content="",
                        content="",
                    )
                )
            except ExecutionFailure:
                counts.reject(candidate_rejection_reason(item, "url"))
                continue
            counts.accept()
        log_event(
            logging.getLogger(__name__),
            logging.DEBUG,
            "provider_candidates_summary",
            provider=self.name,
            stage="search",
            phase="adapter",
            exc_info=False,
            **counts.as_fields(),
        )
        return hits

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
            _v2_endpoint(self._api_url, "scrape"),
            stage="fetch",
            response_diagnostics=lambda response: fetch_response_diagnostics(response, parse),
            headers=self._headers,
            json_body=body,
            private_options=options.private,
        )
        return parse(payload)

    def _successful_root(self, payload: object, stage: str, *, private: bool) -> dict[str, object]:
        root = require_object(payload, self.name, stage, "response")
        if root.get("success") is not True:
            raise failure(
                self.name,
                stage,
                "provider reported failure",
                diagnostics=best_effort_diagnostics(
                    lambda: {
                        "category": "provider_response",
                        "semantic_result": "error",
                        **selected_error_fields(root.get("error")),
                    },
                    private_options=private,
                ),
            )
        return root
