"""Parse the shared generated Fetch response without rewriting the page body."""

from .errors import ParserFailure
from .providers.contracts import URLFetchCandidate


class FetchUnavailable(Exception):
    """The text backend explicitly reported no usable page body."""


def parse_fetch_markdown(text: str) -> URLFetchCandidate:
    if text in ("## Unavailable", "## Unavailable\n", "## Unavailable\r\n"):
        raise FetchUnavailable

    header, _, body = text.partition("\n")
    if header.removesuffix("\r") != "## Content" or not body.strip():
        raise ParserFailure("Invalid generated fetch response")
    return URLFetchCandidate(raw_content=body, content=body)
