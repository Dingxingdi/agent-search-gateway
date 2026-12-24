from dataclasses import FrozenInstanceError

import pytest

from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.options import OperationPolicy, prepare_options
from agent_search_gateway.contracts.results import ErrorResponse, SuccessResponse
from agent_search_gateway.daemon.protocol import encode_response, parse_response_frame
from agent_search_gateway.errors import ErrorCode


def test_same_provider_keeps_two_exact_instance_keys() -> None:
    deep = InstanceKey("tavily", "deep.v1:CN")
    upper = InstanceKey("tavily", "Deep.v1:CN")
    other = InstanceKey("other", "deep.v1:CN")
    calls = {deep: 1, upper: 2, other: 3}

    duplicate = InstanceKey(provider="tavily", instance="deep.v1:CN")
    assert duplicate == deep and hash(duplicate) == hash(deep)
    assert calls.setdefault(duplicate, 4) == 1
    assert len(calls) == 3
    assert calls[InstanceKey("tavily", "Deep.v1:CN")] == 2
    assert calls[InstanceKey("other", "deep.v1:CN")] == 3
    assert [(key.provider, key.instance) for key in calls] == [
        ("tavily", "deep.v1:CN"),
        ("tavily", "Deep.v1:CN"),
        ("other", "deep.v1:CN"),
    ]
    for key in calls:
        assert not hasattr(key, "__dict__")
        with pytest.raises(FrozenInstanceError):
            key.provider = "changed"  # type: ignore[misc]
        with pytest.raises(FrozenInstanceError):
            key.instance = "changed"  # type: ignore[misc]


def test_prepared_options_isolate_nested_values_between_calls() -> None:
    policy = OperationPolicy()
    defaults = {"tuning": {"labels": ["base"]}}
    overrides = {"tuning": {"filters": [{"name": "once"}]}}
    first = prepare_options(policy, defaults, overrides)
    second = prepare_options(policy, defaults, overrides)

    tuning = first.values["tuning"]
    assert isinstance(tuning, dict)
    tuning["labels"].append("mutated")
    tuning["filters"][0]["name"] = "mutated"

    assert second.values == {"tuning": {"labels": ["base"], "filters": [{"name": "once"}]}}
    assert defaults == {"tuning": {"labels": ["base"]}}
    assert overrides == {"tuning": {"filters": [{"name": "once"}]}}


def test_responses_keep_their_wire_format() -> None:
    success = SuccessResponse("deep.v1:CN")
    failure = ErrorResponse(ErrorCode.BAD_REQUEST, "invalid")
    for response, frame in (
        (success, b'{"ok":true,"text":"deep.v1:CN"}\n'),
        (failure, b'{"ok":false,"error":"bad_request","message":"invalid"}\n'),
    ):
        assert encode_response(response) == frame
        assert parse_response_frame(frame) == response
