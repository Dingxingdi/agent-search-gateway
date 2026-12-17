"""Bounded opt-in nimble smoke tests."""

from pathlib import Path
from typing import Any

from tests.integration._live_nimble_context_valyu import Case, live, markdown, matches, opt_in

pytestmark = opt_in


def extract(root: dict[str, Any]) -> tuple[str, str]:
    if root.get("status") != "success":
        return ("business_failure" if isinstance(root.get("status"), str) else "schema"), ""
    if not matches(root.get("url")):
        return "identity", ""
    data = root.get("data")
    return markdown(data.get("markdown")) if isinstance(data, dict) else ("schema", "")


SEARCH = Case("L1", "nimble", "search", "web")
FETCH = Case("L2", "nimble", "fetch", "web", extract=extract)


async def test_live_nimble_search(tmp_path: Path) -> None:
    await live(SEARCH, tmp_path)


async def test_live_nimble_fetch(tmp_path: Path) -> None:
    await live(FETCH, tmp_path)
