from dataclasses import FrozenInstanceError, fields
from typing import get_args

import pytest

from agent_search_gateway.contracts import requests
from agent_search_gateway.contracts.requests import SearchEntry, SearchRequest
from agent_search_gateway.errors import ErrorCode, InputFailure


@pytest.mark.parametrize("field", ["model", "interface", "endpoint", "protocol"])
@pytest.mark.parametrize("at_root", [False, True], ids=["entry", "request"])
def test_search_rejects_instance_metadata_as_selectors(field: str, at_root: bool) -> None:
    selector = {field: "PRIVATE"}
    extra = selector if at_root else {"providers": {"main": [{}, selector]}}
    with pytest.raises(InputFailure) as caught:
        requests.parse_search_request({"question": "Q", **extra})
    assert caught.value.code is ErrorCode.BAD_REQUEST
    assert "PRIVATE" not in str(caught.value)


def test_socket_request_types_and_public_fields() -> None:
    assert set(get_args(requests.Request)) == {
        requests.SearchRequest,
        requests.URLFetchRequest,
        requests.ShutdownRequest,
        requests.StatusRequest,
    }
    assert fields(requests.StatusRequest) == ()
    assert [field.name for field in fields(requests.URLFetchRequest)] == ["url", "focus", "options"]


def test_search_request_fields() -> None:
    assert [field.name for field in fields(SearchRequest)] == [
        "keywords",
        "question",
        "providers",
        "include_others",
    ]
    assert [field.name for field in fields(SearchEntry)] == ["instance", "extra_body"]
    assert SearchRequest(keywords=("query",)).providers is None


@pytest.mark.parametrize("selector", ["exa", "arxiv", "chat", "main"])
def test_request_preserves_provider_selection(selector: str) -> None:
    providers = {selector: (SearchEntry(),)}
    request = SearchRequest(question="text", providers=providers)
    assert request.providers == providers
    assert request.include_others is None


@pytest.mark.parametrize("instance", [None, "gpt-5", "  Alias  ", "  "])
@pytest.mark.parametrize("extra_body", [None, {}, {"key": True}])
def test_entry_fields_are_independent_and_unnormalized(
    instance: str | None, extra_body: dict[str, object] | None
) -> None:
    entry = SearchEntry(instance=instance, extra_body=extra_body)
    assert (entry.instance, entry.extra_body) == (instance, extra_body)


def test_selectors_remain_frozen_and_slotted() -> None:
    entry = SearchEntry("main", {})
    assert entry.instance == "main" and entry.extra_body == {}
    request = SearchRequest(question="text", providers={"main": (entry,)})
    with pytest.raises(FrozenInstanceError):
        request.providers = None  # type: ignore[misc]  # Exercise frozen assignment at runtime.
    with pytest.raises(FrozenInstanceError):
        entry.instance = "other"  # type: ignore[misc]  # Exercise frozen assignment at runtime.
    assert not hasattr(request, "__dict__")
    assert not hasattr(entry, "__dict__")
