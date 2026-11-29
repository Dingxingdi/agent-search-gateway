"""Bounded opt-in valyu smoke tests."""

import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from agent_search_gateway.academic.normalization import (
    normalize_arxiv_id,
    normalize_doi,
    normalize_topic,
)
from agent_search_gateway.errors import InputFailure
from agent_search_gateway.paths import RuntimePaths
from agent_search_gateway.url_normalization import normalize_url
from tests.integration._live_nimble_context_valyu import (
    AcceptedWork,
    Case,
    live,
    markdown,
    matches,
    opt_in,
)

pytestmark = opt_in


def extract(root: dict[str, Any]) -> tuple[str, str]:
    items = root.get("results")
    if not isinstance(items, list):
        return "schema", ""
    for item in items:
        if not isinstance(item, dict) or not matches(item.get("url")):
            continue
        if item.get("status") != "success":
            return (
                "business_failure" if item.get("status") in ("failed", "not_found") else "schema"
            ), ""
        if "final_url" in item and not matches(item["final_url"]):
            return "identity", ""
        return markdown(item.get("content"))
    return "identity", ""


def _native_work(item: object, row: dict[str, Any]) -> str | None:
    if (
        not isinstance(item, dict)
        or item.get("source_type") != "paper"
        or str(item.get("source", "")).strip().casefold() == "web"
        or normalize_topic(item.get("title", "")) != row["title"]
    ):
        return None
    native, landing = item.get("id"), item.get("url")
    if not isinstance(native, str) or not isinstance(landing, str):
        return None
    try:
        if normalize_url(landing) != row["url"]:
            return None
        parsed = urlsplit(native)
    except (InputFailure, ValueError):
        return None
    if parsed.scheme != "https" or parsed.query or parsed.fragment:
        return None
    ids = row["identifiers"]
    landing_doi = normalize_doi(landing)
    if landing_doi and landing_doi != ids["doi"]:
        return None
    if parsed.netloc == "arxiv.org" and parsed.path.startswith("/abs/"):
        work = normalize_arxiv_id(native)
        if work and work == ids["arxiv_id"]:
            return native
    if parsed.netloc == "doi.org":
        work = normalize_doi(native)
        if work and work == ids["doi"]:
            return native
    return None


def accepted_papers(
    path: Path, paths: RuntimePaths, items: list[Any]
) -> tuple[int, dict[str, int], set[AcceptedWork]]:
    if path.parent != paths.results_dir or not path.match("paper-*.jsonl"):
        raise ValueError("unexpected result file")
    fields = (
        "authors",
        "abstract",
        "published_date",
        "doi",
        "arxiv_id",
        "proven",
        "unverified",
        "stable",
    )
    counts = dict.fromkeys(fields, 0)
    stable_candidates: set[AcceptedWork] = set()
    lines = path.read_text(encoding="utf-8").splitlines()
    for line in lines:
        row = json.loads(line)
        if row["sources"] != ["valyu"] or not row["title"] or not row["url"]:
            raise ValueError("unexpected paper provenance")
        for key in ("authors", "abstract", "published_date"):
            counts[key] += bool(row[key])
        for key in ("doi", "arxiv_id"):
            counts[key] += bool(row["identifiers"][key])
        native = {proof for item in items if (proof := _native_work(item, row)) is not None}
        # Conflicting native identifiers for the same accepted row cannot establish stability.
        if len(native) == 1:
            counts["proven"] += 1
            ids = row["identifiers"]
            stable_candidates.add(AcceptedWork(native.pop(), ids["doi"], ids["arxiv_id"]))
        else:
            counts["unverified"] += 1
    return len(lines), counts, stable_candidates


SEARCH = Case("L5", "valyu", "keyword-search")
FETCH = Case("L6", "valyu", "url-fetch", extract=extract)
PAPER = Case("L7", "valyu", "paper-search", papers=accepted_papers)


async def test_live_valyu_search(tmp_path: Path) -> None:
    await live(SEARCH, tmp_path)


async def test_live_valyu_fetch(tmp_path: Path) -> None:
    await live(FETCH, tmp_path)


async def test_live_valyu_paper_search(tmp_path: Path) -> None:
    await live(PAPER, tmp_path)
