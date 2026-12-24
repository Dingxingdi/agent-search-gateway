"""Shared paper-link identity for alphaXiv Search and Fetch."""

import re
from urllib.parse import urlsplit

from ....academic.normalization import normalize_arxiv_id

_ARXIV = {"arxiv.org", "www.arxiv.org"}
_ALPHAXIV = {"alphaxiv.org", "www.alphaxiv.org"}
_PAPER_PATH = re.compile(r"/(abs|pdf)/([0-9.]+(?:v[1-9][0-9]*)?)(\.pdf)?")


def paper_id(url: str, *, landing_only: bool = False) -> str | None:
    """Return a canonical arXiv ID without changing the URL used to fetch a version."""
    if not url.isascii() or not url.isprintable() or url != url.strip():
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or parsed.query or parsed.fragment:
        return None
    authority = parsed.netloc.lower()
    if authority not in _ARXIV and authority not in _ALPHAXIV:
        return None
    match = _PAPER_PATH.fullmatch(parsed.path)
    if match is None:
        return None
    route, paper, suffix = match.groups()
    if route == "pdf":
        if landing_only or authority not in _ARXIV:
            return None
    elif suffix:
        return None

    identity = normalize_arxiv_id(paper)
    if identity is None:
        return None
    # Modern IDs began in April 2007. The sequence grew to five digits in 2015.
    yymm, sequence = identity.split(".")
    if yymm < "0704" or not "01" <= yymm[2:] <= "12":
        return None
    if len(sequence) != (4 if yymm < "1501" else 5) or int(sequence) == 0:
        return None
    return identity
