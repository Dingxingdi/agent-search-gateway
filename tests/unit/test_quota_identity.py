import hashlib
import json
import socket
import subprocess
from collections.abc import Mapping

import httpx
import pytest

from agent_search_gateway.config import AgentCredential
from agent_search_gateway.config.connections import bind_connections
from agent_search_gateway.config.declarations import parse_declarations
from agent_search_gateway.config.resolve import ResolvedConfig, resolve_config
from agent_search_gateway.errors import ConfigFailure, ErrorCode
from agent_search_gateway.providers.native.registry import builtin_definitions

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
) -> ResolvedConfig:
    first = {"api_key_env": "KEY_A", "api_url": _URL, **(first_policy or {})}
    other = {"api_key_env": "KEY_B", "api_url": endpoint, **(second_policy or {})}
    return resolve_config(
        {
            "providers": {
                "deepseek": {
                    "instances": [
                        {
                            "name": "search",
                            "interface": "web",
                            "endpoint": "search",
                            "enabled": True,
                        }
                    ],
                    "use_proxy": False,
                    "credentials": [first, other] if duplicate else [first],
                },
                "deepseek_llm": {
                    "type": "llm",
                    "use_proxy": True,
                    "instances": [
                        {
                            "name": "web",
                            "interface": "web",
                            "protocol": "openai",
                            "endpoint": "chat_completions",
                            "enabled": not stage_only,
                            "model": "custom-model",
                        },
                        {
                            "name": "processing",
                            "protocol": "openai",
                            "endpoint": "chat_completions",
                            "interface": "processing",
                            "enabled": True,
                            "model": "judge",
                        },
                    ],
                    "credentials": [other],
                },
            },
            "fetch_llm": {"providers": [{"provider": "deepseek_llm", "instance": "processing"}]},
        },
        builtin_definitions(),
        {"KEY_A": _KEY, "KEY_B": second},
    )


def test_mixed_llm_pairs_share_each_members_quota() -> None:
    row = {"protocol": "openai", "model": "m"}
    instances = [
        {**row, "name": "post", "interface": "processing", "endpoint": "responses"},
        {**row, "name": "page", "interface": "fetch", "endpoint": "chat_completions"},
    ]
    first = {"api_key_env": "A", "api_url": _URL, "max_concurrency": 2}
    second = {"api_key_env": "B", "api_url": "https://other.example", "max_concurrency": 2}
    table = {"type": "llm", "instances": instances, "credentials": [first, second]}
    data = {"providers": {"mixed": table}}
    catalog = builtin_definitions()
    env = {"A": _KEY, "B": _KEY}
    declarations = parse_declarations(data, catalog)
    (provider,) = bind_connections(data, declarations, catalog, env)
    a, b = provider.http_credentials
    assert a.quota_ref is b.quota_ref
    assert a.api_key is not b.api_key
    assert provider.instances == declarations[0].instances

    second["max_concurrency"] = 3
    with pytest.raises(ConfigFailure) as failure:
        bind_connections(data, declarations, catalog, env)
    assert failure.value.message == (
        "providers.mixed.credentials[0] and "
        "providers.mixed.credentials[1] disagree on max_concurrency"
    )


def test_matching_secret_values_share_one_reference_across_names() -> None:
    native, custom = _resolve().providers
    shared = native.http_credentials[0].quota_ref
    assert shared is custom.http_credentials[0].quota_ref
    native, custom = _resolve(_KEY.lower()).providers
    assert native.http_credentials[0].quota_ref is not custom.http_credentials[0].quota_ref
    assert native.http_credentials[0].quota_ref is not shared


def test_duplicate_members_and_stage_only_credentials_keep_separate_authentication() -> None:
    native, custom = _resolve(duplicate=True, stage_only=True).providers
    first, second = native.http_credentials
    assert [item.interface for item in custom.instances if item.enabled] == ["processing"]
    assert first.api_key is not second.api_key
    assert first.quota_ref is second.quota_ref is custom.http_credentials[0].quota_ref


@pytest.mark.parametrize("value", ["other", " " + _KEY, _KEY + " "])
def test_same_endpoint_does_not_merge_distinct_values(value: str) -> None:
    native, custom = _resolve(value, endpoint=_URL, first_policy={"max_concurrency": 1}).providers
    assert native.http_credentials[0].quota_ref != custom.http_credentials[0].quota_ref


_SHORT = {"requests": 1, "period_seconds": 1}
_LONG = {"requests": 2, "period_seconds": 60}
_POLICY = {"rate_limits": [_SHORT], "min_interval_seconds": 1, "max_concurrency": 2}


def test_window_comparison_preserves_input_order_and_multiplicity() -> None:
    native, custom = _resolve(
        first_policy={"rate_limits": [_LONG, _SHORT, _SHORT]},
        second_policy={"rate_limits": [_SHORT, _SHORT, {**_LONG, "period_seconds": 60.0}]},
    ).providers
    assert native.http_credentials[0].quota_ref is custom.http_credentials[0].quota_ref
    assert [w.requests for w in native.credentials[0].rate_policy.windows] == [2, 1, 1]
    native, custom = _resolve(first_policy={"rate_limits": []}).providers
    assert native.http_credentials[0].quota_ref is custom.http_credentials[0].quota_ref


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
    ref = config.providers[0].http_credentials[0].quota_ref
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


def _native(**providers: object) -> ResolvedConfig:
    return resolve_config(
        {
            "providers": {
                **providers,
                "judge": {
                    "type": "llm",
                    "credentials": [{"api_key_env": "KEY", "api_url": _URL}],
                    "instances": [
                        {
                            "name": "processing",
                            "protocol": "openai",
                            "endpoint": "chat_completions",
                            "interface": "processing",
                            "enabled": True,
                            "model": "judge",
                        }
                    ],
                },
            },
            "fetch_llm": {"providers": [{"provider": "judge", "instance": "processing"}]},
        },
        builtin_definitions(),
        {"KEY": _KEY, "MAIL_A": "a@example.test", "MAIL_B": "b@example.test"},
    )


def _web(*members: Mapping[str, object]) -> dict[str, object]:
    return {
        "instances": [
            {"name": "search", "interface": "web", "endpoint": "search", "enabled": True}
        ],
        "credentials": list(members),
    }


@pytest.mark.parametrize(
    ("left", "right", "shared"),
    [
        ("example.test/base/./", "example.test/base", True),
        ("bücher.test/base", "xn--bcher-kva.test/base", True),
        ("example.test/é", "example.test/%C3%A9", True),
        ("example.test/a%2Fb", "example.test/a/b", False),
        ("example.test/a//b", "example.test/a/b", False),
        ("example.test/a//.", "example.test/a", False),
    ],
)
def test_instance_identity_uses_httpx_request_path(left: str, right: str, shared: bool) -> None:
    first = {"api_url": f"https://{left}"}
    provider, _ = _native(open_websearch=_web(first, {"api_url": f"https://{right}"})).providers
    a, b = provider.http_credentials
    assert (a.quota_ref is b.quota_ref) is shared
    assert a.options == first


def test_invalid_instance_idna_is_a_safe_field_error() -> None:
    with pytest.raises(ConfigFailure) as exc:
        _native(open_websearch=_web({"api_url": "https://private_名.test/hidden"}))
    assert exc.value.code == ErrorCode.CONFIG_ERROR
    assert "providers.open_websearch.credentials[0].api_url" in exc.value.message
    assert exc.value.__context__ is None
    assert "private" not in repr(exc.value)


def test_instance_path_prefix_is_part_of_the_anonymous_quota() -> None:
    first = {"api_url": "HTTP://EXAMPLE.TEST:80/a/"}
    second = {"api_url": "http://example.test/a"}
    third = {"api_url": "http://example.test/b"}
    provider, _ = _native(open_websearch=_web(first, second, third)).providers
    a, b, c = provider.http_credentials
    assert a.quota_ref is b.quota_ref
    assert c.quota_ref is not a.quota_ref
    assert a.options == first
    with pytest.raises(ConfigFailure) as exc:
        _native(
            open_websearch=_web(
                {**first, "max_concurrency": 1}, {**second, "max_concurrency": 2}, third
            )
        )
    assert exc.value.message == (
        "providers.open_websearch.credentials[0] and "
        "providers.open_websearch.credentials[1] disagree on max_concurrency"
    )


def test_public_quota_ignores_contact_email_and_separates_keyed_members() -> None:
    free = {"api_url": "https://api.you.com/mcp/free"}
    youcom, crossref, judge = _native(
        youcom=_web(free, free, {"api_key_env": "KEY"}),
        crossref={
            "instances": [
                {"name": "works", "interface": "academic", "endpoint": "works", "enabled": True}
            ],
            "credentials": [{"contact_email_env": "MAIL_A"}, {"contact_email_env": "MAIL_B"}],
        },
    ).providers
    first, second, keyed = youcom.http_credentials
    a, b = crossref.http_credentials
    assert first.quota_ref is second.quota_ref
    assert a.quota_ref is b.quota_ref
    assert keyed.quota_ref is judge.http_credentials[0].quota_ref
    assert len({a.quota_ref, first.quota_ref, keyed.quota_ref}) == 3


def test_instance_identity_is_local_and_preserves_effective_addresses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("quota resolution must not perform external I/O")

    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(httpx, "Client", forbidden)
    monkeypatch.setattr(httpx, "AsyncClient", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    provider, _ = _native(
        open_websearch=_web(
            {},
            {"api_url": "http://127.0.0.1:3210/"},
            {"api_url": "HTTPS://[2001:DB8::1]:443/A/"},
            {"api_url": "https://[2001:db8::1]/A"},
            {"api_url": "https://[2001:db8::1]/a"},
            {"api_url": "https://[2001:db8::1]:444/A"},
            {"api_url": "http://[2001:db8::1]/A"},
        )
    ).providers
    default, explicit, upper, lower, path, port, scheme = (
        c.quota_ref for c in provider.http_credentials
    )
    assert default is explicit
    assert upper is lower
    assert len({default, upper, path, port, scheme}) == 5
    assert "2001:" not in repr(provider) + repr(upper)


@pytest.mark.parametrize("port", ["bad", "65536", "0"])
def test_invalid_instance_port_is_a_safe_field_error(port: str) -> None:
    with pytest.raises(ConfigFailure) as exc:
        _native(open_websearch=_web({"api_url": f"http://private.example:{port}/hidden"}))
    assert exc.value.code == ErrorCode.CONFIG_ERROR
    assert "providers.open_websearch.credentials[0].api_url" in exc.value.message
    assert exc.value.__context__ is None
    assert "private.example" not in repr(exc.value)


@pytest.mark.parametrize("field", _POLICY)
@pytest.mark.parametrize("missing", [True, False])
@pytest.mark.parametrize("name", ["crossref", "open_websearch"])
def test_anonymous_policy_conflicts(name: str, field: str, missing: bool) -> None:
    other = dict(_POLICY)
    if missing:
        del other[field]
    else:
        other[field] = [_LONG] if field == "rate_limits" else 3
    endpoint = "search" if name == "open_websearch" else "works"
    with pytest.raises(ConfigFailure) as exc:
        _native(
            **{
                name: {
                    "instances": [
                        {
                            "name": endpoint,
                            "endpoint": endpoint,
                            "interface": "web" if name == "open_websearch" else "academic",
                            "enabled": True,
                        }
                    ],
                    "credentials": [_POLICY, other],
                }
            }
        )
    assert exc.value.message == (
        f"providers.{name}.credentials[0] and providers.{name}.credentials[1] disagree on {field}"
    )


def test_agent_limits_belong_to_independent_members_outside_http_credentials() -> None:
    agent, judge = _native(
        antigravity={
            "credentials": [_POLICY, {"max_concurrency": 3}],
            "instances": [
                {"name": interface, "interface": interface, "enabled": True}
                for interface in ("web", "academic", "fetch")
            ],
        }
    ).providers
    assert {item.interface for item in agent.instances if item.enabled} == {
        "web",
        "academic",
        "fetch",
    }
    assert agent.name == "antigravity" and not agent.http_credentials
    first, second = agent.credentials
    assert isinstance(first, AgentCredential) and isinstance(second, AgentCredential)
    assert first.command == second.command == "agy"
    assert first.max_concurrency == 2 and second.max_concurrency == 3
    assert first.rate_policy.min_interval_seconds == 1
    assert second.rate_policy.min_interval_seconds is None
    assert judge.credentials[0].max_concurrency is None


def test_instance_quota_matches_actual_key_across_processing_and_optional_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_search_gateway.credentials.quota import QuotaIndex
    from tests.support.instance_config import connect

    cleared = []
    clear = QuotaIndex.clear

    def record_clear(index: QuotaIndex) -> None:
        clear(index)
        cleared.append(index)

    monkeypatch.setattr(QuotaIndex, "clear", record_clear)
    member = {"api_key_env": "B", "api_url": _URL, **_POLICY}
    data = {
        "providers": {
            "semantic_scholar": {
                "instances": [
                    {
                        "name": "paper_search",
                        "interface": "academic",
                        "endpoint": "paper_search",
                        "enabled": True,
                    }
                ],
                "credentials": [{}, {}, {"api_key_env": "A", **_POLICY}, {"api_key_env": "C"}],
            },
            "reviewer": {
                "type": "llm",
                "instances": [
                    {
                        "name": "processing",
                        "protocol": "openai",
                        "endpoint": "responses",
                        "interface": "processing",
                        "enabled": True,
                        "model": "review",
                    }
                ],
                "credentials": [member],
            },
        }
    }
    env = {"A": _KEY, "B": _KEY, "C": "different"}
    native, llm = connect(data, env)
    first, second, keyed, other = native.http_credentials
    assert first.quota_ref is second.quota_ref
    assert first.quota_ref is not keyed.quota_ref
    assert keyed.quota_ref is llm.http_credentials[0].quota_ref
    assert keyed.quota_ref is not other.quota_ref
    assert len(cleared) == 1
    member["max_concurrency"] = 3
    with pytest.raises(ConfigFailure) as failure:
        connect(data, env)
    assert failure.value.message == (
        "providers.semantic_scholar.credentials[2] and "
        "providers.reviewer.credentials[0] disagree on max_concurrency"
    )
    assert len(cleared) == 2 and cleared[0] is not cleared[1]


def test_instance_anonymous_quota_uses_normalized_open_websearch_base_only() -> None:
    from tests.support.instance_config import connect

    members = [
        {"api_url": endpoint}
        for endpoint in (
            "https://FIRST.example:443/path/?token=PRIVATE",
            "https://first.example/path",
            "https://first.example/other",
        )
    ]
    web, academic = connect(
        {
            "providers": {
                "open_websearch": {
                    "instances": [
                        {
                            "name": "search",
                            "interface": "web",
                            "endpoint": "search",
                            "enabled": True,
                        }
                    ],
                    "credentials": members,
                },
                "arxiv": {
                    "instances": [
                        {
                            "name": "query",
                            "interface": "academic",
                            "endpoint": "query",
                            "enabled": True,
                        }
                    ],
                    "query_fields": ["ti", "abs"],
                    "credentials": [{}, {"api_url": _URL}],
                },
            }
        },
        {},
    )
    first, second, third = web.http_credentials
    assert first.quota_ref is second.quota_ref
    assert first.quota_ref is not third.quota_ref
    left, right = academic.http_credentials
    assert left.options["query_fields"] == ("ti", "abs")
    assert left.quota_ref is right.quota_ref
    assert left.quota_ref is not first.quota_ref


def test_quota_conflicts_ignore_invalid_policy_and_unresolved_identities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import tomllib

    from agent_search_gateway.config.resolve import collect_config
    from agent_search_gateway.credentials.quota import QuotaIndex
    from tests.support.instance_config import EXAMPLE_ENV, EXAMPLE_TOML

    cleared = []
    clear = QuotaIndex.clear

    def record_clear(index: QuotaIndex) -> None:
        clear(index)
        cleared.append(index)

    monkeypatch.setattr(QuotaIndex, "clear", record_clear)
    data = tomllib.loads(EXAMPLE_TOML)
    providers = data["providers"]
    providers["semantic_scholar"] = {
        "instances": [{"name": "a", "endpoint": "paper_search", "interface": "academic"}],
        "credentials": [
            {"max_concurrency": False},
            {"api_key_env": "MISSING"},
            {"max_concurrency": 1},
            {"max_concurrency": 2},
            {"api_key_env": "ALIAS", "max_concurrency": 3},
        ],
    }
    providers["open_websearch"] = _web(
        {"api_url": "PRIVATE"},
        {"api_url": "HTTPS://FIRST.test:443/path/?token=PRIVATE", "max_concurrency": 1},
        {"api_url": "https://first.test/path", "max_concurrency": 2},
    )
    env = {**EXAMPLE_ENV, "ALIAS": EXAMPLE_ENV["OPENAI_KEY"]}
    result = collect_config(data, builtin_definitions(), env)
    assert result.config is None and len(cleared) == 1
    scholar = "providers.semantic_scholar.credentials"
    web = "providers.open_websearch.credentials"
    assert [issue.path for issue in result.issues] == [
        f"{scholar}[0].max_concurrency",
        f"{scholar}[1].api_key_env",
        f"{scholar}[3]",
        f"{scholar}[4]",
        f"{web}[0].api_url",
        f"{web}[2]",
    ]
    assert [i.message for i in result.issues if i.rule == "quota"] == [
        f"{scholar}[2] and {scholar}[3] disagree on max_concurrency",
        f"providers.openai_main.credentials[0] and {scholar}[4] disagree on max_concurrency",
        f"{web}[1] and {web}[2] disagree on max_concurrency",
    ]
    assert "PRIVATE" not in repr(result)
    assert EXAMPLE_ENV["OPENAI_KEY"] not in repr(result)
