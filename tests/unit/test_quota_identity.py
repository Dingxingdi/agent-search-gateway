import hashlib
import json

import pytest

from agent_search_gateway.errors import ConfigFailure, ErrorCode
from agent_search_gateway.provider_config import ProviderSet, resolve_providers
from agent_search_gateway.providers.academic.defaults import (
    build_default_academic_registry,
    build_default_oa_resolver_registry,
)
from agent_search_gateway.providers.defaults import build_default_registry

_KEY = "Synthetic-Identity-Only"
_URL = "https://first.example"


def _resolve(
    second: str = _KEY,
    *,
    first_policy: dict[str, object] | None = None,
    second_policy: dict[str, object] | None = None,
    endpoint: str = "https://second.example",
    stage_only: bool = False,
    duplicate: bool = False,
) -> ProviderSet:
    first = {"api_key_env": "KEY_A", "api_url": _URL, **(first_policy or {})}
    other = {"api_key_env": "KEY_B", "api_url": endpoint, **(second_policy or {})}
    return resolve_providers(
        {
            "providers": {
                "deepseek": {
                    "web": {"enabled": True},
                    "use_proxy": False,
                    "credentials": [first, other] if duplicate else [first],
                },
                "deepseek_llm": {
                    "type": "llm",
                    "protocol": "openai",
                    "api_endpoint": "chat_completions",
                    "use_proxy": True,
                    "web": {"enabled": not stage_only, "model": "custom-model"},
                    "credentials": [other],
                },
            },
            "fetch_llm": {"providers": [{"provider": "deepseek_llm", "model": "judge"}]},
        },
        build_default_registry(),
        {"KEY_A": _KEY, "KEY_B": second},
        academic_registry=build_default_academic_registry(),
        oa_resolver_registry=build_default_oa_resolver_registry(),
    )


def test_matching_secret_values_share_one_reference_across_names() -> None:
    native, custom = _resolve().providers
    shared = native.credentials[0].quota_ref
    assert shared is custom.credentials[0].quota_ref
    native, custom = _resolve(_KEY.lower()).providers
    assert native.credentials[0].quota_ref is not custom.credentials[0].quota_ref
    assert native.credentials[0].quota_ref is not shared


def test_duplicate_members_and_stage_only_credentials_keep_separate_authentication() -> None:
    native, custom = _resolve(duplicate=True, stage_only=True).providers
    first, second = native.credentials
    assert not custom.interfaces
    assert first.api_key is not second.api_key
    assert first.quota_ref is second.quota_ref is custom.credentials[0].quota_ref


@pytest.mark.parametrize("value", ["other", " " + _KEY, _KEY + " "])
def test_same_endpoint_does_not_merge_distinct_values(value: str) -> None:
    native, custom = _resolve(value, endpoint=_URL, first_policy={"max_concurrency": 1}).providers
    assert native.credentials[0].quota_ref != custom.credentials[0].quota_ref


_SHORT = {"requests": 1, "period_seconds": 1}
_LONG = {"requests": 2, "period_seconds": 60}
_POLICY = {"rate_limits": [_SHORT], "min_interval_seconds": 1, "max_concurrency": 2}


def test_window_comparison_preserves_input_order_and_multiplicity() -> None:
    native, custom = _resolve(
        first_policy={"rate_limits": [_LONG, _SHORT, _SHORT]},
        second_policy={"rate_limits": [_SHORT, _SHORT, {**_LONG, "period_seconds": 60.0}]},
    ).providers
    assert native.credentials[0].quota_ref is custom.credentials[0].quota_ref
    assert [w.requests for w in native.credentials[0].rate_policy.windows] == [2, 1, 1]
    native, custom = _resolve(first_policy={"rate_limits": []}).providers
    assert native.credentials[0].quota_ref is custom.credentials[0].quota_ref


@pytest.mark.parametrize(
    "other",
    [
        {"rate_limits": [_SHORT, _SHORT]},
        {"min_interval_seconds": 2},
        {"max_concurrency": 3},
        {"rate_limits": [_LONG], "min_interval_seconds": 2, "max_concurrency": 3},
    ],
)
@pytest.mark.parametrize("missing", [True, False])
def test_policy_conflict_identifies_paths_and_only_differing_fields(
    other: dict[str, object], missing: bool
) -> None:
    policy = {k: v for k, v in _POLICY.items() if k not in other} if missing else _POLICY | other
    with pytest.raises(ConfigFailure) as exc:
        _resolve(first_policy=_POLICY, second_policy=policy, stage_only=True)
    assert exc.value.code == ErrorCode.CONFIG_ERROR
    for name in ("deepseek", "deepseek_llm"):
        assert f"providers.{name}.credentials[0]" in exc.value.message
    for field in _POLICY:
        assert (field in exc.value.message) == (field in other)


def test_conflict_diagnostics_and_configuration_hide_matching_data() -> None:
    config = _resolve()
    ref = config.providers[0].credentials[0].quota_ref
    assert "quota_ref" not in repr(config)
    assert repr(ref) == "QuotaRef()"
    with pytest.raises(ConfigFailure) as exc:
        _resolve(first_policy=_POLICY, duplicate=True)
    error = exc.value
    assert "providers.deepseek.credentials[1]" in error.message
    assert error.__cause__ is error.__context__ is None
    diagnostic = repr(config) + repr(error) + json.dumps(vars(error))
    for marker in (_KEY, hashlib.sha256(_KEY.encode()).hexdigest(), "QuotaIndex", ".example"):
        assert marker not in diagnostic


@pytest.mark.parametrize(
    "field", ["requests", "max_concurrency", "period_seconds", "min_interval_seconds"]
)
@pytest.mark.parametrize("invalid", [True, 0, -1, float("nan"), float("inf"), -float("inf")])
def test_invalid_limit_points_to_field(field: str, invalid: object) -> None:
    _assert_invalid_limit(field, invalid)


@pytest.mark.parametrize("field", ["requests", "max_concurrency"])
def test_integer_limits_reject_fractional_values(field: str) -> None:
    _assert_invalid_limit(field, 1.5)


@pytest.mark.parametrize("field", ["period_seconds", "min_interval_seconds"])
def test_seconds_reject_overflow(field: str) -> None:
    _assert_invalid_limit(field, 10**400)


def _assert_invalid_limit(field: str, invalid: object) -> None:
    policy = {field: invalid}
    if field in _SHORT:
        policy = {"rate_limits": [{**_SHORT, field: invalid}]}
    with pytest.raises(ConfigFailure) as exc:
        _resolve(first_policy=policy)
    assert field in exc.value.message
    assert exc.value.__context__ is None
