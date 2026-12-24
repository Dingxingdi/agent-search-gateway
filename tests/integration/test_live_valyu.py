"""Bounded opt-in valyu smoke tests."""

import json
import re
from pathlib import Path
from typing import Any

from agent_search_gateway.academic.normalization import normalize_source_id, normalize_topic
from agent_search_gateway.errors import InputFailure
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.url_normalization import normalize_url
from tests.integration._live_nimble_context_valyu import (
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


def _matches_paper(item: object, row: dict[str, Any]) -> bool:
    if (
        not isinstance(item, dict)
        or item.get("source_type") != "paper"
        or str(item.get("source", "")).strip().casefold() == "web"
        or normalize_topic(item.get("title", "")) != row["title"]
    ):
        return False
    native, landing, expected = item.get("id"), item.get("url"), row["url"]
    if (
        not isinstance(native, str)
        or normalize_source_id("valyu", native) is None
        or not isinstance(landing, str)
        or not isinstance(expected, str)
    ):
        return False
    try:
        return normalize_url(landing.strip()) == expected
    except InputFailure:
        return False


def accepted_papers(
    path: Path, paths: RuntimePaths, items: list[Any]
) -> tuple[int, dict[str, int]]:
    if (
        not path.is_absolute()
        or path.parent != paths.results_dir
        or path.is_symlink()
        or not re.fullmatch(r"search-[0-9a-f]{8}\.jsonl", path.name)
    ):
        raise ValueError("unexpected result file")
    counts = dict.fromkeys(
        ("authors", "abstract", "published_date", "doi", "arxiv_id", "native_id"), 0
    )
    lines = path.read_text(encoding="utf-8").splitlines()
    for line in lines:
        row = json.loads(line)
        if (
            row.get("type") != "paper"
            or row["sources"] != ["valyu"]
            or not row["title"]
            or not row["url"]
            or not any(_matches_paper(item, row) for item in items)
        ):
            raise ValueError("unexpected paper provenance")
        for key in ("authors", "abstract", "published_date"):
            counts[key] += bool(row[key])
        for key in ("doi", "arxiv_id"):
            counts[key] += bool(row["identifiers"][key])
        # The vendor ID identifies a result, not necessarily a complete paper.
        counts["native_id"] += 1
    return len(lines), counts


SEARCH = Case("L5", "valyu", "search", "web")
FETCH = Case("L6", "valyu", "fetch", "web", extract=extract)
PAPER = Case("L7", "valyu", "search", "academic", papers=accepted_papers)


async def test_live_valyu_search(tmp_path: Path) -> None:
    await live(SEARCH, tmp_path)


async def test_live_valyu_fetch(tmp_path: Path) -> None:
    await live(FETCH, tmp_path)


async def test_live_valyu_paper_search(tmp_path: Path) -> None:
    await live(PAPER, tmp_path)
