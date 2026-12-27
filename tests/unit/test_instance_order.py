import pytest

from agent_search_gateway.config.declarations import parse_instance_tables
from agent_search_gateway.config.references import resolve_fetch_order
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.errors import ConfigFailure, ErrorCode
from agent_search_gateway.providers.native.registry import builtin_definitions
from tests.support.instance_config import declare, fetch_order

BASIC = InstanceKey("tavily", "basic")
ADVANCED = InstanceKey("tavily", "advanced")
READER = InstanceKey("jina", "reader")


def test_explicit_fetch_rows_only_expand_enabled_fetch_instances() -> None:
    page = {"name": "page", "interface": "fetch"}
    pair = {"protocol": "openai", "endpoint": "responses", "model": "m"}
    providers = {
        "empty": {"type": "llm"},
        "local": {
            "type": "llm",
            "instances": [
                {**pair, **page},
                {**pair, "name": "post", "interface": "processing"},
                {**pair, **page, "name": "off", "enabled": False},
                {**pair, **page, "name": "next"},
            ],
        },
        "antigravity": {"instances": [page]},
    }
    order = [{"provider": "empty"}, {"provider": "antigravity", "instance": "page"}]
    data = {"providers": providers, "fetch": {"order": order}}
    catalog = builtin_definitions()
    declarations = parse_instance_tables(data, catalog)
    assert resolve_fetch_order(data, declarations, catalog) == (
        InstanceKey("antigravity", "page"),
        InstanceKey("local", "page"),
        InstanceKey("local", "next"),
    )

    for name in ("off", "post", "unknown"):
        order[1] = {"provider": "local", "instance": name}
        with pytest.raises(ConfigFailure) as failure:
            resolve_fetch_order(data, declarations, catalog)
        assert "fetch.order[1].instance" in failure.value.message

    order[1] = {"provider": "local"}
    order.append({"provider": "local", "instance": "page"})
    with pytest.raises(ConfigFailure) as failure:
        resolve_fetch_order(data, declarations, catalog)
    assert "fetch.order[2] overlaps fetch.order[1]" in failure.value.message


def test_explicit_then_group_reports_both_overlapping_positions() -> None:
    with pytest.raises(ConfigFailure) as caught:
        fetch_order(
            {"order": [{"provider": "tavily", "instance": "advanced"}, {"provider": "tavily"}]}
        )
    assert "fetch.order[0]" in caught.value.message
    assert "fetch.order[1]" in caught.value.message


@pytest.mark.parametrize(
    ("fetch", "expected"),
    [
        ({}, (BASIC, ADVANCED, READER)),
        ({"order": []}, (BASIC, ADVANCED, READER)),
        ({"order": [{"provider": "tavily"}]}, (BASIC, ADVANCED, READER)),
        (
            {"order": [{"provider": "tavily", "instance": "advanced"}, {"provider": "jina"}]},
            (ADVANCED, READER, BASIC),
        ),
        (
            {
                "order": [
                    {"provider": "tavily", "instance": "advanced"},
                    {"provider": "jina", "instance": "reader"},
                    {"provider": "tavily", "instance": "basic"},
                ]
            },
            (ADVANCED, READER, BASIC),
        ),
        (
            {"order": [{"provider": "exa"}, {"provider": "valyu"}, {"provider": "jina"}]},
            (READER, BASIC, ADVANCED),
        ),
    ],
)
def test_order_expands_groups_and_appends_remaining_keys_once(
    fetch: object, expected: tuple[InstanceKey, ...]
) -> None:
    assert fetch_order(fetch) == expected


@pytest.mark.parametrize(
    ("first", "last"),
    [
        ({"provider": "tavily"}, {"provider": "tavily", "instance": "advanced"}),
        ({"provider": "tavily"}, {"provider": "tavily"}),
        ({"provider": "exa"}, {"provider": "exa"}),
        ({"provider": "valyu"}, {"provider": "valyu"}),
        (
            {"provider": "tavily", "instance": "basic"},
            {"provider": "tavily", "instance": "basic"},
        ),
    ],
)
def test_repeated_reference_reports_original_index_even_for_empty_groups(
    first: dict[str, str], last: dict[str, str]
) -> None:
    with pytest.raises(ConfigFailure) as caught:
        fetch_order({"order": [first, {"provider": "jina"}, last]})
    assert "fetch.order[0]" in caught.value.message
    assert "fetch.order[2]" in caught.value.message


@pytest.mark.parametrize(
    "item",
    [
        True,
        {},
        {"instance": "reader"},
        {"provider": []},
        {"provider": "PRIVATE"},
        {"provider": "brave"},
        {"provider": "unpaywall"},
        {"provider": "exa", "instance": "contents"},
        {"provider": "tavily", "instance": "disabled"},
        {"provider": "tavily", "instance": "search"},
        {"provider": "tavily", "instance": "PRIVATE"},
        {"provider": "tavily", "instance": " basic "},
        {"provider": "tavily", "instance": None},
        {"provider": "tavily", "instance": " "},
        {"provider": "tavily", "PRIVATE": True},
    ],
)
def test_invalid_reference_reports_only_trusted_path(item: object) -> None:
    with pytest.raises(ConfigFailure) as caught:
        fetch_order({"order": [{"provider": "jina"}, item]})
    assert caught.value.code == ErrorCode.CONFIG_ERROR
    assert "fetch.order[1]" in caught.value.message
    assert "PRIVATE" not in caught.value.message


def test_legacy_string_suggests_reference_table() -> None:
    with pytest.raises(ConfigFailure) as caught:
        fetch_order({"order": ["PRIVATE"]})
    for term in ("fetch.order[0]", "provider", "instance"):
        assert term in caught.value.message
    assert "PRIVATE" not in caught.value.message


@pytest.mark.parametrize("fetch", [None, {"PRIVATE": True}, {"order": "PRIVATE"}, {"order": {}}])
def test_invalid_fetch_table_or_order(fetch: object) -> None:
    with pytest.raises(ConfigFailure) as caught:
        fetch_order(fetch)
    assert "fetch" in caught.value.message
    assert "PRIVATE" not in caught.value.message


def test_generated_fetch_preserves_exact_names_and_filters_other_interfaces() -> None:
    row = {"name": "A.b:/ c", "interface": "fetch", "enabled": True}
    data = {
        "providers": {
            "local": {
                "type": "llm",
                "protocol": "openai",
                "api_endpoint": "responses",
                "instances": [
                    {**row, "model": "m"},
                    {"interface": "processing", "enabled": True, "model": "m"},
                ],
            },
            "antigravity": {"command": "agy", "instances": [row]},
        },
        "fetch": {"order": [{"provider": "antigravity", "instance": "A.b:/ c"}]},
    }
    assert resolve_fetch_order(data, declare(data), builtin_definitions()) == (
        InstanceKey("antigravity", "A.b:/ c"),
        InstanceKey("local", "A.b:/ c"),
    )
