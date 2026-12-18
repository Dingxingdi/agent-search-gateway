"""Firecrawl v2 search and scrape adapter."""

import logging
import re
from base64 import b64decode
from collections.abc import Iterator, Mapping
from itertools import chain, islice, takewhile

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
_BASE64_PDF = re.compile(r"[\s\ufeff]*(?P<uri>(?i:data:[^,]*;base64,)\s*)?(?=JVBERi0)")
_PDF_WHITESPACE = "\x00\t\n\f\r "
_PDF_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)")


def _decoded_chunks(value: str, start: int) -> Iterator[str]:
    """Decode only as far as the first PDF tokens, even for line-wrapped data."""
    chars = (char for char in islice(value, start, None) if char not in "\r\n")
    while block := "".join(islice(chars, 1024)).rstrip():
        yield b64decode(block + "=" * (-len(block) % 4), validate=True).decode("latin-1")


def _pdf_comment(chars: Iterator[str], *, leading: bool) -> str | None:
    """Consume a comment without buffering a potentially long line."""
    line = takewhile(lambda c: c not in "\r\n", chars)
    # Only leading comments can identify a file. Between tokens they are separators.
    marker = "".join(islice(line, 4)) if leading else ""
    if re.fullmatch(r"[\x80-\xff]{4}", marker):
        return "%" + marker
    if marker == "%EOF" and all(c in _PDF_WHITESPACE for c in line):
        return "%%EOF"
    for _ in line:
        pass
    return None


def _pdf_literal_closed(chars: Iterator[str]) -> bool:
    """A percent sign inside a literal string does not begin a comment."""
    depth = 1
    for char in chars:
        if char == "\\":
            next(chars, None)
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if not depth:
                return True
    return False


def _pdf_tokens(chars: Iterator[str]) -> Iterator[str]:
    """Read short tokens, treating comments as whitespace (ISO 32000-1 §7.2)."""
    leading = True
    token = ""
    for char in chars:
        if char not in _PDF_WHITESPACE + "%()<>[]{}/":
            # Bound storage for long names, numbers and hexadecimal strings.
            if len(token) < 32:
                token += char
            continue
        if token:
            # The stream keyword requires an immediate line ending.
            yield "stream\n" if token == "stream" and char in "\r\n" else token
            leading = False
            token = ""
        if char == "%":
            if marker := _pdf_comment(chars, leading=leading):
                yield marker
        elif char == "/":
            token = "/"
        elif char == "(":
            if not _pdf_literal_closed(chars):
                return
            yield "()"
        elif char not in _PDF_WHITESPACE:
            yield char
    if token:
        yield token


def _pdf_object_header(number: str, tokens: Iterator[str]) -> bool:
    return number.isdecimal() and next(tokens, "").isdecimal() and next(tokens, "") == "obj"


def _pdf_after_object(tokens: Iterator[str]) -> bool:
    # A complete object quoted at the start of a tutorial can still precede prose.
    after = next(tokens, "")
    return after in {"", "xref", "trailer", "startxref"} or _pdf_object_header(after, tokens)


def _pdf_compound_value(tokens: Iterator[str], *, dictionary: bool) -> bool:
    # Stop before the stream payload. Nested delimiters alone do not end an object.
    previous = next(tokens, "") if dictionary else ""
    if dictionary and not previous.startswith(("/", ">")):
        return False
    earlier = ""
    for token in tokens:
        closed = earlier == previous == ">" if dictionary else previous == "]"
        if token == "endobj":
            return closed and _pdf_after_object(tokens)
        if token == "stream\n":
            return dictionary and closed
        earlier, previous = previous, token
    return False


def _pdf_object_value(tokens: Iterator[str]) -> bool:
    """Recognize the first indirect value and its boundary (ISO 32000-1 §7.3)."""
    value = next(tokens, "")
    if value == "[":
        return _pdf_compound_value(tokens, dictionary=False)
    if value == "<":
        item = next(tokens, "")
        if item == "<":
            return _pdf_compound_value(tokens, dictionary=True)
        while re.fullmatch(r"[a-fA-F0-9]+", item):
            item = next(tokens, "")
        if item != ">":
            return False
    elif not (
        value in {"true", "false", "null", "()"}
        or value.startswith("/")
        or _PDF_NUMBER.fullmatch(value)
    ):
        return False
    return next(tokens, "") == "endobj" and _pdf_after_object(tokens)


def _has_pdf_signature(value: str) -> bool:
    encoded = _BASE64_PDF.match(value)
    chunks = _decoded_chunks(value, encoded.end()) if encoded else iter((value,))
    try:
        first = next(chunks, "")
        header = _PDF_HEADER.match(first)
        if not header:
            return False
        # Inspect only the opening tokens. Prose may quote PDF syntax later on.
        body = chain(islice(first, header.end(), None), chain.from_iterable(chunks))
        tokens = _pdf_tokens(body)
        number = next(tokens, None)
        if number is None:
            # Only a bare file header has no following content. Preserve quoted examples.
            return header.end() == len(first) and (encoded is None or encoded["uri"] is not None)
        if number == "%%EOF":
            return next(tokens, None) is None
        if number.startswith("%"):  # Binary comment.
            return True
        return _pdf_object_header(number, tokens) and _pdf_object_value(tokens)
    except ValueError:
        # A sentence beginning with a Base64 example is not an encoded file.
        return False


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
