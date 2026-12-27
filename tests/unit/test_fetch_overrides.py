import pytest

from agent_search_gateway.contracts import requests
from agent_search_gateway.contracts.options import (
    OperationPolicy,
    OptionError,
    prepare_options,
    strict_json_loads,
)
from agent_search_gateway.errors import ErrorCode, InputFailure
from agent_search_gateway.fetch.options import FetchPreflight
from agent_search_gateway.providers.llm.options import llm_policy
from agent_search_gateway.runtime.bindings import BoundInstance
from agent_search_gateway.url_normalization import normalize_url
from tests.support.fakes import FakeLLMClient
from tests.support.instance_config import declare
from tests.support.llm_stages import pooled_test_llm


def test_depth_limit_starts_at_each_extra_body_root() -> None:
    assert hasattr(requests, "parse_fetch_request")
    body: dict[str, object] = {"value": None}
    for _ in range(31):
        body = {"nested": body}

    def parse(provider: object, instance: object) -> requests.FetchOverrides:
        options = {"extra_body": provider, "instances": {"deep": {"extra_body": instance}}}
        request = requests.parse_fetch_request(
            {"url": "x", "focus": None, "options": {"source": options}}
        )
        return request.options["source"]

    parsed = parse(body, body)
    assert parsed.instances is not None
    provider: object = parsed.extra_body
    local: object = parsed.instances["deep"].extra_body
    original: object = body
    assert provider == local == original
    for _ in range(31):
        assert isinstance(provider, dict) and isinstance(local, dict) and isinstance(original, dict)
        assert provider is not local and provider is not original and local is not original
        provider, local, original = provider["nested"], local["nested"], original["nested"]
    assert isinstance(local, dict)
    local.clear()
    assert provider == original == {"value": None}

    too_deep = {"nested": parsed.extra_body}
    with pytest.raises(InputFailure):
        parse(too_deep, {})
    with pytest.raises(InputFailure):
        parse({}, too_deep)


def test_fetch_round_trip_keeps_exact_names_empty_targets_and_native_values() -> None:
    fields = {
        "url": "https://private.test",
        "focus": " private ",
        "options": {
            "one": {},
            "two": {"instances": {}},
            "three": {
                "extra_body": {},
                "instances": {
                    " Advanced.v1:CN ": {},
                    "advanced": {"extra_body": {}},
                    "d": {"extra_body": {"vendor": {"model": None, "instances": [None]}}},
                },
            },
        },
    }
    request = requests.parse_fetch_request(fields)
    assert request.options["one"] == requests.FetchOverrides()
    assert request.options["two"].instances == {}
    assert request.options["three"].extra_body == {}
    rows = request.options["three"].instances
    assert rows is not None
    assert rows[" Advanced.v1:CN "].extra_body is None
    assert rows["advanced"].extra_body == {}
    assert "private" not in repr(request) and "vendor" not in repr(rows["d"])
    assert hasattr(requests, "fetch_request_fields")
    encoded = requests.fetch_request_fields(request)
    assert encoded == fields
    assert requests.parse_fetch_request(encoded) == request
    assert isinstance(encoded["options"], dict)
    encoded["options"]["three"]["instances"]["d"]["extra_body"]["vendor"].clear()
    assert requests.fetch_request_fields(request) == fields
    frame = {"url": "x", "focus": None}
    omitted = requests.parse_fetch_request(frame)
    explicit = requests.parse_fetch_request({**frame, "options": {}})
    assert omitted == explicit == requests.URLFetchRequest("x")
    assert omitted.options is not explicit.options
    assert requests.fetch_request_fields(explicit) == frame


@pytest.mark.parametrize(
    "fields",
    [
        None,
        {"url": "x"},
        {"url": None, "focus": None},
        {"url": "x", "focus": False},
        {"url": "x", "focus": None, "model": "private"},
        {"url": "private\ud800", "focus": None},
        {"url": "x", "focus": "private\ud800"},
    ],
)
def test_invalid_request_fields(fields: object) -> None:
    with pytest.raises(InputFailure) as caught:
        requests.parse_fetch_request(fields)
    assert caught.value.code is ErrorCode.BAD_REQUEST
    assert "private" not in str(caught.value)
    assert caught.value.__context__ is None


@pytest.mark.parametrize(
    "options",
    [
        None,
        [],
        {"source": None},
        {"source": []},
        {"source": {"format": "text"}},
        {"source": {"instance": "private"}},
        {"source": {"instances": None}},
        {"source": {"instances": []}},
        {"source": {"instances": {"deep": None}}},
        {"source": {"instances": {"deep": []}}},
        {"source": {"instances": {"deep": {"instances": {}}}}},
        {"source": {"instances": {"deep": {"format": "text"}}}},
    ],
)
def test_invalid_fetch_wrappers(options: object) -> None:
    with pytest.raises(InputFailure) as caught:
        requests.parse_fetch_request({"url": "x", "focus": None, "options": options})
    assert caught.value.code is ErrorCode.BAD_REQUEST
    assert "extra_body" in str(caught.value) and "private" not in str(caught.value)


@pytest.mark.parametrize("name", [None, 1, " \t", "private\ud800"])
def test_invalid_option_names(name: object) -> None:
    options: object
    for options in ({name: {}}, {"source": {"instances": {name: {}}}}):
        with pytest.raises(InputFailure):
            requests.parse_fetch_request({"url": "x", "focus": None, "options": options})


@pytest.mark.parametrize(
    "value",
    [None, False, [], {"model": None}, {" ": 1}, {"x": ["private\ud800"]}, {"x": float("inf")}],
)
def test_invalid_extra_body_at_either_level(value: object) -> None:
    row = {"extra_body": value}
    for provider in (row, {"instances": {"deep": row}}):
        with pytest.raises(InputFailure) as caught:
            requests.parse_fetch_request({"url": "x", "focus": None, "options": {"p": provider}})
        assert caught.value.code is ErrorCode.BAD_REQUEST
        assert "private" not in str(caught.value)
        assert caught.value.__context__ is None


@pytest.mark.parametrize(
    "raw",
    [
        '{"p":{"instances":{"deep":{},"deep":{}}}}',
        '{"p":{"extra_body":{"x":1,"x":2}}}',
        '{"p":{"extra_body":{"x":NaN}}}',
        '{"p":{"instances":{"deep":{"extra_body":{"x":1e999}}}}}',
        r'{"p":{"instances":{"\udfff":{}}}}',
    ],
)
def test_strict_json_rejects_bad_fetch_options(raw: str) -> None:
    with pytest.raises(OptionError):
        strict_json_loads(raw)


@pytest.mark.parametrize(
    "options",
    [
        {"missing": {}},
        {"missing": {"instances": {}}},
        {"pool": {"instances": {"missing": {}}}},
        {"pool": {"instances": {"reader": {}, "Reader": {"extra_body": {}}}}},
    ],
)
def test_preflight_checks_unknown_names_even_when_empty(options: object) -> None:
    row = {
        "name": "reader",
        "interface": "fetch",
        "protocol": "openai",
        "endpoint": "chat_completions",
        "model": "default",
    }
    (provider,) = declare({"providers": {"pool": {"type": "llm", "instances": [row]}}})
    (reader,) = provider.instances
    bound = BoundInstance(reader, pooled_test_llm(FakeLLMClient("pool")))
    preflight = FetchPreflight({reader.key: bound})
    url = normalize_url("https://example.org/page")
    request = requests.parse_fetch_request({"url": url, "focus": None, "options": options})
    with pytest.raises(InputFailure) as caught:
        preflight.prepare_fetch_options(request.options, url=url)
    assert caught.value.code is ErrorCode.BAD_REQUEST


def test_fetch_layers_merge_before_checking_the_final_combination_and_transports() -> None:
    checked: list[str] = []

    def validate(fields: dict[str, object]) -> None:
        if ("limit" in fields) != ("format" in fields):
            raise OptionError("Expected a format and limit together")

    def transport(fields: dict[str, object], kind: str) -> None:
        checked.append(kind)
        if kind == "query" and fields.get("format") == "text":
            raise OptionError("Invalid format")
        fields.clear()

    policy = OperationPolicy(validate=validate, validate_transport=transport)
    defaults = {"tuning": {"keep": 1, "labels": ["default"]}, "note": True}
    provider = {"limit": 3, "tuning": {"labels": ["all"], "other": 2}}
    local = {"format": "html", "tuning": {"labels": ["one"]}, "note": None}
    result = prepare_options(
        policy, defaults, provider, instance_override=local, transport_kinds=("body", "query")
    )
    assert checked == ["body", "query"]
    assert result.private
    assert result.values == {
        "tuning": {"keep": 1, "labels": ["one"], "other": 2},
        "note": None,
        "limit": 3,
        "format": "html",
    }
    tuning = result.values["tuning"]
    assert isinstance(tuning, dict)
    tuning["labels"].clear()
    assert local["tuning"] == {"labels": ["one"]}
    assert defaults["tuning"] == {"keep": 1, "labels": ["default"]}
    assert provider["tuning"] == {"labels": ["all"], "other": 2}
    with pytest.raises(OptionError, match="together"):
        prepare_options(policy, defaults, {}, instance_override=local)
    with pytest.raises(OptionError, match="Invalid format"):
        prepare_options(
            policy,
            defaults,
            provider,
            instance_override={"format": "text"},
            transport_kinds=("body", "query"),
        )
    assert prepare_options(policy, {}, {}, instance_override={"custom": True}).private


@pytest.mark.parametrize(
    "unsafe",
    [
        {"custom": [{"X-Api-Key": "private"}]},
        {"tuning": {"url": "private"}},
        {"protocol": "private"},
        {"query": {"fixed": "private"}},
    ],
)
def test_later_layers_cannot_hide_protected_options(unsafe: dict[str, object]) -> None:
    policy = OperationPolicy(protected=(("tuning", "url"),), query_paths=(("query",),)).bind_query(
        "https://example.test/?f%69xed=preset"
    )
    replacement = {"custom": [], "tuning": {"custom": True}, "query": {"flag": True}}
    for defaults, provider, local in (
        (unsafe, replacement, {}),
        ({}, unsafe, replacement),
        ({}, {}, unsafe),
    ):
        with pytest.raises(OptionError) as caught:
            prepare_options(policy, defaults, provider, instance_override=local)
        assert "private" not in str(caught.value)


@pytest.mark.parametrize(
    ("protocol", "endpoint", "illegal", "later"),
    [
        ("openai", "chat_completions", {"messages": []}, {}),
        ("openai", "responses", {"store": True}, {"store": False}),
        ("anthropic", "messages", {"max_tokens": False}, {"max_tokens": 5}),
        ("gemini", "interactions", {"background": 0}, {"background": False}),
    ],
)
def test_protocol_constraints_apply_before_merging(
    protocol: str, endpoint: str, illegal: dict[str, object], later: dict[str, object]
) -> None:
    policy = llm_policy(protocol, endpoint)
    defaults = {"max_tokens": 10}
    model = {"model": "private"}
    for configured, provider, local in (
        ({**defaults, **model}, {}, {}),
        (defaults, model, {}),
        (defaults, {}, model),
    ):
        with pytest.raises(OptionError):
            prepare_options(policy, configured, provider, instance_override=local)
    with pytest.raises(OptionError):
        prepare_options(policy, defaults, illegal)
    with pytest.raises(OptionError):
        prepare_options(policy, defaults, illegal, instance_override=later)
    with pytest.raises(OptionError):
        prepare_options(policy, defaults, {}, instance_override=illegal)


def test_anthropic_defaults_required_before_both_partial_layers() -> None:
    policy = llm_policy("anthropic", "messages")
    provider = {"vendor": {"model": None}}
    local = {"vendor": {"enabled": True}}
    result = prepare_options(policy, {"max_tokens": 5}, provider, instance_override=local)
    assert result.values == {"max_tokens": 5, "vendor": {"model": None, "enabled": True}}
    with pytest.raises(OptionError):
        prepare_options(policy, {}, provider, instance_override={"max_tokens": 10})


def test_policy_layer_validator_cannot_change_checked_fields() -> None:
    def inspect(fields: dict[str, object]) -> None:
        if isinstance(vendor := fields.get("vendor"), dict):
            vendor.clear()

    policy = OperationPolicy(validate_layer=inspect)
    local = {"vendor": {"note": None}}
    assert prepare_options(policy, {}, {}, instance_override=local).values == local
