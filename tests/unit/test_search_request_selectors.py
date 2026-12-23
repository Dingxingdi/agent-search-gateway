from dataclasses import FrozenInstanceError, fields
from typing import get_args

import pytest

from agent_search_gateway.models import (
    Request,
    SearchEntry,
    SearchRequest,
    ShutdownRequest,
    StatusRequest,
    URLFetchRequest,
)


def test_socket_request_types_and_public_fields() -> None:
    assert set(get_args(Request)) == {
        SearchRequest,
        URLFetchRequest,
        ShutdownRequest,
        StatusRequest,
    }
    assert fields(StatusRequest) == ()
    assert [field.name for field in fields(SearchRequest)] == [
        "keywords",
        "question",
        "providers",
        "include_others",
    ]
    assert [field.name for field in fields(SearchEntry)] == ["model", "extra_body", "interface"]
    assert [field.name for field in fields(URLFetchRequest)] == ["url", "focus", "options"]
    assert SearchRequest(keywords=("query",)).providers is None


@pytest.mark.parametrize("selector", ["exa", "arxiv", "chat", "main"])
def test_request_preserves_provider_selection(selector: str) -> None:
    providers = {selector: (SearchEntry(),)}
    request = SearchRequest(question="text", providers=providers)
    assert request.providers == providers
    assert request.include_others is None


@pytest.mark.parametrize("model", [None, "gpt-5", "  Alias  ", "  "])
@pytest.mark.parametrize("extra_body", [None, {}, {"key": True}])
def test_entry_fields_are_independent_and_unnormalized(
    model: str | None, extra_body: dict[str, object] | None
) -> None:
    entry = SearchEntry(model=model, extra_body=extra_body)
    assert (entry.model, entry.extra_body) == (model, extra_body)


def test_selectors_remain_frozen_and_slotted() -> None:
    entry = SearchEntry("main", {}, "web")
    assert entry.interface == "web" and entry.model == "main" and entry.extra_body == {}
    request = SearchRequest(question="text", providers={"main": (entry,)})
    with pytest.raises(FrozenInstanceError):
        request.providers = None  # type: ignore[misc]  # Exercise frozen assignment at runtime.
    with pytest.raises(FrozenInstanceError):
        entry.model = "other"  # type: ignore[misc]  # Exercise frozen assignment at runtime.
    assert not hasattr(request, "__dict__")
    assert not hasattr(entry, "__dict__")
