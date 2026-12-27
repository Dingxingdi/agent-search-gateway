import json
import tomllib
from contextlib import aclosing
from pathlib import Path

import pytest

from agent_search_gateway.config.declarations import parse_declarations
from agent_search_gateway.config.loader import load_toml
from agent_search_gateway.config.references import resolve_fetch_order
from agent_search_gateway.config.resolve import ResolvedConfig, resolve_config
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.requests import parse_search_request
from agent_search_gateway.errors import ConfigFailure, ErrorCode
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime.bindings import build_bindings
from agent_search_gateway.runtime.inventory import public_inventory
from agent_search_gateway.search.plan import AgentCall, LLMCall, SearchCall, prepare_plan
from tests.support.instance_config import EXAMPLE_ENV, declare, fetch_order
from tests.support.instance_gateway import CountingAsyncClient

FIXTURES = Path(__file__).parents[1] / "fixtures" / "instance_config"
BASIC = InstanceKey("tavily", "basic")
ADVANCED = InstanceKey("tavily", "advanced")
READER = InstanceKey("jina", "reader")


def _unified_config() -> ResolvedConfig:
    data = load_toml(FIXTURES / "unified.toml")
    return resolve_config(data, builtin_definitions(), EXAMPLE_ENV)


def _planned_search(call: SearchCall) -> list[object]:
    options: dict[str, object]
    if isinstance(call, LLMCall):
        options = {"model": call.invocation.model, **call.invocation.extra_body}
    elif isinstance(call, AgentCall):
        options = {} if call.invocation.model is None else {"model": call.invocation.model}
    else:
        options = call.binding.options.values if call.binding.options else {}
    return [call.position, call.key.provider, call.key.instance, options]


def test_legacy_agent_without_a_switch_would_now_be_enabled() -> None:
    legacy = tomllib.loads((FIXTURES / "legacy.toml").read_text(encoding="utf-8"))
    standby = legacy["providers"]["antigravity"]["instances"][-1]
    assert standby == {"name": "standby", "interface": "web"}
    data = {"providers": {"antigravity": {"instances": [standby]}}}
    (provider,) = parse_declarations(data, builtin_definitions())
    assert provider.instances[0].enabled is True


async def test_unified_rows_preserve_baseline_keys_options_and_expansion() -> None:
    # Frozen from 19d01878b82f01f9b7b0af30f4222c50a4719970 using legacy.toml.
    expected = json.loads((FIXTURES / "expected.json").read_text(encoding="utf-8"))
    config = _unified_config()
    selected = {
        "tavily": [{"instance": "deep", "extra_body": {"max_results": 5}}],
        "valyu": [{"instance": "papers"}],
    }
    searches: dict[str, dict[str, object]] = {
        "all": {},
        "tavily": {"providers": {"tavily": [{}]}},
        "exact": {"providers": selected},
        "include_others": {"providers": selected, "include_others": True},
    }
    async with aclosing(
        await build_bindings(config, http_client_factory=CountingAsyncClient)
    ) as bindings:
        for label, selection in searches.items():
            request = parse_search_request(
                {
                    "question": "Methods for evaluating retrieval?",
                    "keywords": ["retrieval", "evaluation"],
                    **selection,
                }
            )
            plan = prepare_plan(request, bindings.search_view)
            assert [_planned_search(call) for call in plan.calls] == expected["search"][label]
            assert not plan.skipped
        assert [
            [p.name, i.name, i.fields()]
            for p in public_inventory(bindings.directory)
            for i in p.instances
        ] == [
            [
                provider,
                name,
                fields | {"protocol": "openai", "endpoint": "chat_completions"}
                if (provider, name) == ("openai_main", "papers")
                else fields,
            ]
            for provider, name, fields in expected["status"]
        ]

    assert [
        [
            i.key.provider,
            i.order,
            i.key.instance,
            i.interface,
            i.enabled,
            i.protocol,
            i.endpoint,
            i.model,
            i.defaults,
        ]
        for p in config.providers
        for i in p.instances
    ] == expected["rows"]
    assert [[k.provider, k.instance] for k in config.fetch_order] == expected["fetch_order"]
    pools = config.fetch_llm
    assert {
        name: {
            "keys": [[k.provider, k.instance] for k in pool.keys],
            "strategy": pool.provider_strategy,
        }
        for name, pool in (
            ("public_pool", pools.public_pool),
            ("judge", pools.judge),
            ("content_clean", pools.content_clean),
            ("safety", pools.safety),
            ("focus_summary", pools.focus_summary),
        )
    } == expected["processing_pools"]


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
    declarations = parse_declarations(data, catalog)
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
                "instances": [
                    {
                        "protocol": "openai",
                        "endpoint": "responses",
                        **row,
                        "model": "m",
                    },
                    {
                        "name": "processing",
                        "protocol": "openai",
                        "endpoint": "responses",
                        "interface": "processing",
                        "enabled": True,
                        "model": "m",
                    },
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
