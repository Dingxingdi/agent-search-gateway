"""Bounded opt-in context_dev smoke tests."""

from pathlib import Path
from typing import Any

from tests.integration._live_nimble_context_valyu import Case, live, markdown, matches, opt_in

pytestmark = opt_in


def extract(root: dict[str, Any]) -> tuple[str, str]:
    if not matches(root.get("url")):
        return "identity", ""
    result = root.get("markdown")
    if not isinstance(result, dict) or result.get("success") is not True:
        return (
            "business_failure"
            if isinstance(result, dict) and result.get("success") is False
            else "schema"
        ), ""
    return markdown(result.get("data"))


SEARCH = Case("L3", "context_dev", "search", "web")
FETCH = Case("L4", "context_dev", "fetch", "web", extract=extract)


async def test_live_context_dev_search(tmp_path: Path) -> None:
    await live(SEARCH, tmp_path)


async def test_live_context_dev_fetch(tmp_path: Path) -> None:
    await live(FETCH, tmp_path)
