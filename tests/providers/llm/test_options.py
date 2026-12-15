import pytest

from agent_search_gateway.config import resolve_llm_config
from agent_search_gateway.models import LLMInvocation
from agent_search_gateway.provider_options import OptionError
from agent_search_gateway.providers.llm.options import prepare_llm_invocation


def test_anthropic_partial_override_inherits_required_max_tokens() -> None:
    data = {
        "llm_providers": {
            "primary": {
                "protocol": "anthropic",
                "api_endpoint": "messages",
                "credentials": [{"api_url": "https://example.test", "api_key_env": "LLM_KEY"}],
            }
        },
        "search_llm": {
            "providers": [
                {
                    "provider": "primary",
                    "model": "same",
                    "extra_body": {"max_tokens": n, "vendor": {"keep": [n], "level": 1}},
                }
                for n in (64, 128)
            ]
        },
        "fetch_llm": {
            "providers": [{"provider": "primary", "model": "same", "extra_body": {"max_tokens": 8}}]
        },
    }
    resolved = resolve_llm_config(data, {"LLM_KEY": "test"})
    (provider,) = resolved.providers
    assert all(not item.options_supplied for item in resolved.search_invocations)

    for item, budget in zip(resolved.search_invocations, (64, 128), strict=True):
        prepared = prepare_llm_invocation(
            item, provider.protocol, provider.api_endpoint, {"vendor": {"level": 0}}
        )
        assert prepared.extra_body == {
            "max_tokens": budget,
            "vendor": {"keep": [budget], "level": 0},
        }
        assert prepared.options_supplied is True
        updated = prepare_llm_invocation(
            item, provider.protocol, provider.api_endpoint, {"max_tokens": 32}
        )
        assert updated.extra_body["max_tokens"] == 32
        assert item.extra_body == {"max_tokens": budget, "vendor": {"keep": [budget], "level": 1}}


@pytest.mark.parametrize("budget", [0, True, None, -1, 0.5, "64"])
def test_anthropic_rejects_invalid_override(budget: object) -> None:
    item = LLMInvocation("primary", "same", {"max_tokens": 64})
    with pytest.raises(OptionError, match="max_tokens"):
        prepare_llm_invocation(item, "anthropic", "messages", {"max_tokens": budget})


@pytest.mark.parametrize("body", [{}, {"max_tokens": 0}, {"max_tokens": True}])
def test_anthropic_override_cannot_repair_invalid_defaults(body: dict[str, object]) -> None:
    item = LLMInvocation("primary", "same", body)
    with pytest.raises(OptionError, match="max_tokens"):
        prepare_llm_invocation(item, "anthropic", "messages", {"max_tokens": 64})


@pytest.mark.parametrize(
    ("protocol", "endpoint", "fields"),
    [
        ("openai", "chat_completions", ("model", "messages")),
        (
            "openai",
            "responses",
            (
                "model",
                "input",
                "instructions",
                "conversation",
                "previous_response_id",
                "background_options",
            ),
        ),
        ("anthropic", "messages", ("model", "system", "messages")),
        (
            "gemini",
            "interactions",
            (
                "model",
                "input",
                "system_instruction",
                "previous_interaction_id",
                "continuation_token",
                "agent",
            ),
        ),
    ],
)
def test_protected_fields_rejected_even_when_equal(
    protocol: str, endpoint: str, fields: tuple[str, ...]
) -> None:
    item = LLMInvocation("primary", "same", {"max_tokens": 64})
    for field in fields:
        with pytest.raises(OptionError):
            prepare_llm_invocation(item, protocol, endpoint, {field: "same"})


@pytest.mark.parametrize(
    ("protocol", "endpoint", "fields"),
    [
        ("openai", "responses", ("stream", "store", "background")),
        ("anthropic", "messages", ("stream",)),
        ("gemini", "interactions", ("stream", "store", "background")),
    ],
)
def test_false_only_flags(protocol: str, endpoint: str, fields: tuple[str, ...]) -> None:
    item = LLMInvocation("primary", "same", {"max_tokens": 64})
    for field in fields:
        prepared = prepare_llm_invocation(item, protocol, endpoint, {field: False})
        assert prepared.extra_body[field] is False
        for value in (True, 0, None, "false"):
            with pytest.raises(OptionError):
                prepare_llm_invocation(item, protocol, endpoint, {field: value})


@pytest.mark.parametrize(
    ("protocol", "endpoint"),
    [
        ("openai", "chat_completions"),
        ("openai", "responses"),
        ("anthropic", "messages"),
        ("gemini", "interactions"),
    ],
)
def test_request_and_config_have_independent_validation_and_ownership(
    protocol: str, endpoint: str
) -> None:
    item = LLMInvocation(
        "primary",
        "same",
        {"max_tokens": 64, "vendor": {"credentials": "legacy", "model": ["configured"]}},
    )
    override: dict[str, object] = {"tools": [{"type": "web_search"}], "vendor": {"new": None}}
    first = prepare_llm_invocation(item, protocol, endpoint, override)
    second = prepare_llm_invocation(item, protocol, endpoint, override)
    vendor = first.extra_body["vendor"]
    tools = first.extra_body["tools"]
    assert isinstance(vendor, dict) and isinstance(tools, list)
    vendor["model"].append("changed")
    tools[0]["type"] = "changed"
    assert item.extra_body["vendor"] == {"credentials": "legacy", "model": ["configured"]}
    assert override == {"tools": [{"type": "web_search"}], "vendor": {"new": None}}
    assert second.extra_body == {
        "max_tokens": 64,
        "vendor": {"credentials": "legacy", "model": ["configured"], "new": None},
        "tools": [{"type": "web_search"}],
    }
    for invocation in (item, first, second):
        assert "extra_body" not in repr(invocation)
        assert "options_supplied" not in repr(invocation)
        assert "legacy" not in repr(invocation)
    invalid: list[dict[str, object]] = [
        {"vendor": {"credentials": "legacy"}},
        {"tools": [{"X-Api-Key": "marker"}]},
    ]
    for unsafe in invalid:
        with pytest.raises(OptionError) as error:
            prepare_llm_invocation(item, protocol, endpoint, unsafe)
        assert "marker" not in str(error.value)


def test_native_depth_limit_applies_to_request_and_effective_body_only() -> None:
    deep: object = "leaf"
    for _ in range(32):
        deep = [deep]
    item = LLMInvocation("primary", "same", {"vendor": deep})
    args = ("openai", "chat_completions")
    untouched = prepare_llm_invocation(item, *args, {})
    assert untouched == item and untouched is not item
    assert untouched.extra_body["vendor"] is not deep
    assert untouched.options_supplied is False
    with pytest.raises(OptionError):
        prepare_llm_invocation(item, *args, {"temperature": 0})
    with pytest.raises(OptionError):
        prepare_llm_invocation(LLMInvocation("primary", "same"), *args, {"vendor": deep})
    replaced = prepare_llm_invocation(item, *args, {"vendor": []})
    assert replaced.extra_body == {"vendor": []}


def test_chat_reserved_defaults_stay_on_legacy_path_without_request() -> None:
    item = LLMInvocation("primary", "same", {"model": "other"})
    assert prepare_llm_invocation(item, "openai", "chat_completions", {}) == item
    with pytest.raises(OptionError):
        prepare_llm_invocation(item, "openai", "chat_completions", {"temperature": 0})


@pytest.mark.parametrize("override", [None, False, [], 0, ""])
def test_only_empty_object_counts_as_no_override(override: object) -> None:
    with pytest.raises(OptionError):
        prepare_llm_invocation(LLMInvocation("primary", "m"), "openai", "responses", override)
