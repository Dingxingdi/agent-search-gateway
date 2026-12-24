import json
from dataclasses import fields as dataclass_fields

import pytest

from agent_search_gateway.contracts.options import strict_json_loads
from agent_search_gateway.contracts.requests import (
    SearchEntry,
    SearchRequest,
    parse_search_request,
    search_request_fields,
)
from agent_search_gateway.errors import ErrorCode, InputFailure


def test_instance_selector_round_trips_without_interface_or_model() -> None:
    payload = {
        "question": "  Original question?  ",
        "providers": {
            "alias": [
                {},
                {"instance": "deep.v1:CN", "extra_body": {"x": [None]}},
                {"instance": "deep.v1:CN", "extra_body": {"x": [False]}},
            ]
        },
        "include_others": False,
    }
    request = parse_search_request(payload)
    assert [field.name for field in dataclass_fields(SearchEntry)] == ["instance", "extra_body"]
    assert request.providers is not None
    assert request.providers["alias"] == (
        SearchEntry(),
        SearchEntry("deep.v1:CN", {"x": [None]}),
        SearchEntry("deep.v1:CN", {"x": [False]}),
    )
    assert request.include_others is False
    assert request.question == payload["question"]

    encoded = search_request_fields(request)
    assert encoded == payload
    assert parse_search_request(strict_json_loads(json.dumps(encoded))) == request


@pytest.mark.parametrize(
    "entry",
    [
        {"interface": "web"},
        {"interface": "academic"},
        {"model": "private"},
        {"model": None},
        {"model": True},
        {"model": " \t"},
        {"model": "private\ud800"},
        {"endpoint": "private"},
        {"extra_body": {"model": None}},
        {"extra_body": {"model": "private"}},
        {"private": True},
    ],
)
def test_rejects_old_and_unknown_selectors_with_migration_hint(entry: object) -> None:
    with pytest.raises(InputFailure) as caught:
        parse_search_request({"question": "Q", "providers": {"alias": [{}, entry]}})

    assert caught.value.code is ErrorCode.BAD_REQUEST
    assert "status" in str(caught.value) and "instance" in str(caught.value)
    assert "private" not in str(caught.value)
    assert caught.value.__context__ is None


@pytest.mark.parametrize("payload", [None, [], (), "private", 1])
def test_requires_a_request_object(payload: object) -> None:
    with pytest.raises(InputFailure) as caught:
        parse_search_request(payload)
    assert caught.value.code is ErrorCode.BAD_REQUEST


def test_preserves_literal_keyword_elements_and_question() -> None:
    keywords = ['  "graph  sampling"  ', "site:example.org", "-ads"]
    fields = {"keywords": keywords, "question": "  How does A+B work?  "}

    request = parse_search_request(fields)

    assert isinstance(request, SearchRequest)
    assert request.keywords == ('"graph  sampling"', "site:example.org", "-ads")
    assert request.question == "  How does A+B work?  "
    assert search_request_fields(request) == {
        "keywords": ['"graph  sampling"', "site:example.org", "-ads"],
        "question": "  How does A+B work?  ",
    }
    assert keywords == ['  "graph  sampling"  ', "site:example.org", "-ads"]
    assert fields == {
        "keywords": ['  "graph  sampling"  ', "site:example.org", "-ads"],
        "question": "  How does A+B work?  ",
    }


@pytest.mark.parametrize(
    ("fields", "keywords", "question"),
    [
        pytest.param(
            {"keywords": ['  "图  采样" OR -ads  ']},
            ('"图  采样" OR -ads',),
            None,
            id="keywords-alone",
        ),
        pytest.param(
            {"question": "  图采样和 A+B 有什么关系？  "},
            None,
            "  图采样和 A+B 有什么关系？  ",
            id="question-alone",
        ),
    ],
)
def test_normalizes_one_search_input(
    fields: dict[str, object], keywords: tuple[str, ...] | None, question: str | None
) -> None:
    request = parse_search_request(fields)

    assert request.keywords == keywords
    assert request.question == question


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"keywords": '"a b"', "question": "private"}, id="keyword-string"),
        pytest.param({"keywords": ("a",), "question": "private"}, id="keyword-tuple"),
        pytest.param({"keywords": [], "question": "private"}, id="empty-keywords"),
        pytest.param({"keywords": None, "question": "private"}, id="null-keywords"),
        pytest.param({"keywords": ["private", 5], "question": "private"}, id="keyword-number"),
        pytest.param({"keywords": [None], "question": "private"}, id="null-keyword"),
        pytest.param({"keywords": ["private", " \t "], "question": "private"}, id="blank-keyword"),
        pytest.param(
            {"keywords": ["private\ud800"], "question": "private"}, id="keyword-surrogate"
        ),
        pytest.param({"keywords": ["private"], "question": False}, id="question-boolean"),
        pytest.param({"keywords": ["private"], "question": None}, id="null-question"),
        pytest.param({"keywords": ["private"], "question": " \n "}, id="blank-question"),
        pytest.param(
            {"keywords": ["private"], "question": "private\ud800"}, id="question-surrogate"
        ),
        pytest.param(
            {"keywords": ["private"], "question": "private", "private_field": "private"},
            id="unsupported-field",
        ),
    ],
)
def test_rejects_any_malformed_supplied_search_input(fields: dict[str, object]) -> None:
    with pytest.raises(InputFailure) as caught:
        parse_search_request(fields)

    assert caught.value.code is ErrorCode.BAD_REQUEST
    assert "private" not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def test_rejects_omission_of_both_search_inputs() -> None:
    with pytest.raises(InputFailure) as caught:
        parse_search_request({})

    assert caught.value.code is ErrorCode.EMPTY_QUERY


def test_repeated_entries_preserve_omitted_and_empty_fields() -> None:
    providers = strict_json_loads(
        '{"main":[{},{"extra_body":{},"instance":"academic"},{"instance":"x"},{"instance":"x"}]}'
    )

    request = parse_search_request(
        {"question": "Q", "providers": providers, "include_others": False}
    )

    assert request.providers is not None
    assert list(request.providers) == ["main"]
    entries = request.providers["main"]
    assert entries == (
        SearchEntry(),
        SearchEntry(extra_body={}, instance="academic"),
        SearchEntry(instance="x"),
        SearchEntry(instance="x"),
    )
    assert len({id(entry) for entry in entries}) == 4
    assert request.include_others is False


_INVALID_INTERFACES: tuple[object, ...] = (
    None,
    False,
    1,
    [],
    {},
    "Web",
    " web ",
    "fetch",
    "resolve",
)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        *[
            pytest.param("providers", {name: [{}]}, id=f"invalid-name-{i}")
            for i, name in enumerate(
                ["", "web:exa", "academic:arxiv", "llm:chat", "agent:main", "a:b:c", ":x", "x:"]
            )
        ],
        *[
            pytest.param("providers", {"name": [{"interface": value}]}, id=f"interface-{i}")
            for i, value in enumerate(_INVALID_INTERFACES)
        ],
        pytest.param("providers", None, id="null-providers"),
        pytest.param("providers", {}, id="empty-providers"),
        pytest.param("providers", [], id="providers-array"),
        pytest.param("providers", {"alias": None}, id="null-invocation-array"),
        pytest.param("providers", {"alias": {}}, id="invocation-array-object"),
        pytest.param("providers", {"alias": []}, id="empty-invocation-array"),
        pytest.param("providers", {"alias": ({},)}, id="invocation-array-tuple"),
        pytest.param("providers", {"alias": [[]]}, id="entry-array"),
        pytest.param("providers", {"alias": [None]}, id="null-entry"),
        pytest.param("providers", {"alias": [4]}, id="numeric-entry"),
        pytest.param("providers", {"alias": [{}, {"private": 1}]}, id="unknown-sibling-field"),
        pytest.param("providers", {3: [{}]}, id="numeric-selector"),
        pytest.param("providers", {" \t": [{}]}, id="blank-selector"),
        pytest.param("providers", {"private\ud800": [{}]}, id="invalid-selector"),
        pytest.param("providers", {"alias": [{"instance": None}]}, id="null-instance"),
        pytest.param("providers", {"alias": [{"instance": True}]}, id="boolean-instance"),
        pytest.param("providers", {"alias": [{"instance": " \t"}]}, id="blank-instance"),
        pytest.param(
            "providers", {"alias": [{"instance": "private\ud800"}]}, id="invalid-instance"
        ),
        pytest.param("providers", {"alias": [{"extra_body": None}]}, id="null-native-root"),
        pytest.param("providers", {"alias": [{"extra_body": []}]}, id="array-native-root"),
        pytest.param("providers", {"alias": [{"extra_body": {" ": 1}}]}, id="blank-native-key"),
        pytest.param(
            "providers", {"alias": [{"extra_body": {"x": float("nan")}}]}, id="nonfinite-native"
        ),
        pytest.param(
            "providers", {"alias": [{"extra_body": {"x": ["private\ud800"]}}]}, id="invalid-native"
        ),
        pytest.param("include_others", None, id="null-include-others"),
        pytest.param("include_others", 0, id="numeric-include-others"),
        pytest.param("include_others", "false", id="string-include-others"),
    ],
)
def test_rejects_malformed_supplied_wrappers(field: str, value: object) -> None:
    with pytest.raises(InputFailure) as caught:
        parse_search_request({"question": "private", field: value})

    assert caught.value.code is ErrorCode.BAD_REQUEST
    assert "private" not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def test_omitted_wrappers_remain_absent() -> None:
    request = parse_search_request({"question": "Q"})

    assert request.providers is None
    assert request.include_others is None
    assert search_request_fields(request) == {"question": "Q"}


def test_preserves_exact_wrapper_text_and_native_null() -> None:
    selector = " lLm 雪 "
    instance = " private-instance "
    native = {"x": None, "private-value": [True, 0], "metadata": {"model": None}}
    request = parse_search_request(
        {
            "question": "Q",
            "providers": {selector: [{"instance": instance, "extra_body": native}]},
            "include_others": True,
        }
    )

    assert request.providers is not None
    assert list(request.providers) == [selector]
    (entry,) = request.providers[selector]
    assert entry.instance == instance
    assert entry.extra_body == native
    assert request.include_others is True
    assert selector not in repr(request)
    assert "private" not in repr(request)
    assert "private" not in repr(entry)


def test_sibling_entries_own_independent_native_containers() -> None:
    labels = ["original"]
    native = {"tuning": {"labels": labels}}
    entries = [{"extra_body": native}, {"extra_body": native}]
    providers = {"alias": entries}
    request = parse_search_request({"question": "Q", "providers": providers})

    assert request.providers is not None
    first, second = request.providers["alias"]
    providers.clear()
    entries.clear()
    labels.append("source")
    assert first.extra_body == second.extra_body == {"tuning": {"labels": ["original"]}}

    assert first.extra_body is not None
    tuning = first.extra_body["tuning"]
    assert isinstance(tuning, dict)
    encoded = search_request_fields(request)
    tuning["labels"].append("sibling")
    assert second.extra_body == {"tuning": {"labels": ["original"]}}
    assert encoded["providers"] == {
        "alias": [
            {"extra_body": {"tuning": {"labels": ["original"]}}},
            {"extra_body": {"tuning": {"labels": ["original"]}}},
        ]
    }


@pytest.mark.parametrize("depth", [32, 33])
def test_native_depth_excludes_invocation_wrappers(depth: int) -> None:
    native: object = 0
    for level in range(depth, 0, -1):
        native = {"child": native} if level % 2 else [native]
    providers = strict_json_loads(json.dumps({"alias": [{"extra_body": native}]}))
    fields = {"question": "Q", "providers": providers}

    if depth == 33:
        with pytest.raises(InputFailure) as caught:
            parse_search_request(fields)
        assert caught.value.code is ErrorCode.BAD_REQUEST
        assert caught.value.__context__ is None
    else:
        request = parse_search_request(fields)
        assert request.providers is not None
        assert request.providers["alias"][0].extra_body == native
