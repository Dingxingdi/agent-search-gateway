from dataclasses import replace
from typing import Never

import pytest

from agent_search_gateway.config.connections import ResolvedProvider
from agent_search_gateway.contracts.instances import (
    EndpointDefinition,
    ProviderDefinition,
    Requirement,
)
from agent_search_gateway.contracts.options import OptionError, prepare_options
from agent_search_gateway.errors import ConfigFailure, ErrorCode
from agent_search_gateway.providers.native.registry import builtin_definitions
from tests.support.instance_config import native
from tests.support.native_config import resolve_with_postprocessor


def test_native_declaration_alpha_requires_difficulty_only_for_active_discovery() -> None:
    assert native(
        "alphaxiv", "lookup_paper", name="lookup_paper", interface="academic", enabled=True
    ).active
    assert not native(
        "alphaxiv", "discover_papers", name="discover_papers", interface="academic", enabled=False
    ).active
    with pytest.raises(ConfigFailure, match=r"instances\[0\]\.extra_body\.difficulty"):
        native(
            "alphaxiv",
            "discover_papers",
            name="discover_papers",
            interface="academic",
            enabled=True,
        )
    with pytest.raises(ConfigFailure):
        native(
            "alphaxiv",
            "discover_papers",
            name="discover_papers",
            interface="academic",
            enabled=False,
            extra_body={"difficulty": 0},
        )
    assert native(
        "alphaxiv",
        "discover_papers",
        name="discover_papers",
        interface="academic",
        enabled=True,
        extra_body={"difficulty": 3},
    ).active


def _factory(**_kwargs: object) -> Never:
    raise AssertionError("Configuration must not create an adapter")


def _academic_catalog() -> dict[str, ProviderDefinition]:
    binding = (
        builtin_definitions()["semantic_scholar"].endpoints["paper_search"].bindings["academic"]
    )
    endpoint = EndpointDefinition.single("academic", replace(binding, factory=_factory))
    registrations: tuple[tuple[str, Requirement, Requirement], ...] = (
        ("no_auth", "none", "none"),
        ("optional", "optional", "optional"),
        ("required", "required", "required"),
    )
    return {
        name: ProviderDefinition(
            name=name,
            endpoints={"query": endpoint},
            required_config_keys=frozenset(),
            authentication=authentication,
            contact=contact,
        )
        for name, authentication, contact in registrations
    }


def _resolver_catalog() -> dict[str, ProviderDefinition]:
    binding = builtin_definitions()["unpaywall"].endpoints["doi"].bindings["resolve"]
    endpoint = EndpointDefinition.single("resolve", replace(binding, factory=_factory))
    return {
        "unpaywall": ProviderDefinition(
            name="unpaywall",
            endpoints={"doi": endpoint},
            authentication="none",
            contact="required",
            required_config_keys=frozenset(),
        )
    }


def test_arxiv_oa_resolver_uses_its_own_registered_options() -> None:
    registry = {
        "arxiv": replace(
            _resolver_catalog()["unpaywall"],
            name="arxiv",
            allowed_config_keys=frozenset({"max_results"}),
            contact="none",
        )
    }
    resolver, _ = resolve_with_postprocessor(
        {
            "providers": {
                "arxiv": {
                    "instances": [
                        {"name": "doi", "interface": "resolve", "endpoint": "doi", "enabled": True}
                    ],
                    "credentials": [{}],
                    "max_results": 200,
                }
            }
        },
        {},
        catalog=registry,
    ).providers
    assert [i.interface for i in resolver.instances if i.enabled] == ["resolve"]
    assert resolver.credentials[0].options == {"max_results": 200}


def test_enabled_openalex_requires_api_key_environment_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx

    requests: list[httpx.Request] = []

    async def reject_http(_client: httpx.AsyncClient, request: httpx.Request) -> httpx.Response:
        requests.append(request)
        raise AssertionError("configuration must not send HTTP")

    monkeypatch.setattr(httpx.AsyncClient, "send", reject_http)
    with pytest.raises(ConfigFailure, match="requires api_key_env") as caught:
        resolve_with_postprocessor(
            {
                "providers": {
                    "openalex": {
                        "instances": [
                            {
                                "name": "works",
                                "interface": "academic",
                                "endpoint": "works",
                                "enabled": True,
                            }
                        ],
                        "credentials": [{}],
                    }
                }
            },
            {},
        )
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert requests == []


@pytest.mark.parametrize("value", [None, ""])
def test_enabled_openalex_rejects_missing_or_empty_api_key(value: str | None) -> None:
    environment = {} if value is None else {"AUTH_ENV": value}
    with pytest.raises(ConfigFailure) as caught:
        resolve_with_postprocessor(
            {
                "providers": {
                    "openalex": {
                        "instances": [
                            {
                                "name": "works",
                                "interface": "academic",
                                "endpoint": "works",
                                "enabled": True,
                            }
                        ],
                        "credentials": [{"api_key_env": "AUTH_ENV"}],
                    }
                }
            },
            environment,
        )
    assert caught.value.code is ErrorCode.CONFIG_ERROR


def test_disabled_openalex_does_not_require_api_key() -> None:
    [provider, _] = resolve_with_postprocessor(
        {
            "providers": {
                "openalex": {
                    "instances": [
                        {
                            "name": "works",
                            "interface": "academic",
                            "endpoint": "works",
                            "enabled": False,
                        }
                    ]
                }
            }
        },
        {},
    ).providers
    assert [(i.interface, i.enabled) for i in provider.instances] == [("academic", False)]
    assert provider.credentials == ()


@pytest.mark.parametrize("with_contact", [False, True])
def test_enabled_openalex_resolves_api_key_and_optional_contact(with_contact: bool) -> None:
    member = {"api_key_env": "AUTH_ENV"}
    table: dict[str, object] = {
        "instances": [
            {"name": "works", "interface": "academic", "endpoint": "works", "enabled": True}
        ],
        "credentials": [member],
    }
    environment = {"AUTH_ENV": "[REDACTED_SECRET]"}
    if with_contact:
        member["contact_email_env"] = "CONTACT_ENV"
        environment["CONTACT_ENV"] = "research@example.test"
    [provider, _] = resolve_with_postprocessor(
        {"providers": {"openalex": table}},
        environment,
    ).providers
    assert provider.credentials[0].api_key is not None
    assert provider.credentials[0].api_key.reveal() == "[REDACTED_SECRET]"
    assert "[REDACTED_SECRET]" not in repr(provider)
    if with_contact:
        assert provider.credentials[0].contact_email is not None
        assert provider.credentials[0].contact_email.reveal() == "research@example.test"
    else:
        assert provider.credentials[0].contact_email is None
    assert dict(provider.credentials[0].options) == {}


@pytest.mark.parametrize("enabled", [False, True])
def test_valyu_academic_credentials_are_resolved_per_member(enabled: bool) -> None:
    names = ("VALYU_API_KEY", "SECOND")
    members = [
        {"api_key_env": name, "api_url": f"https://member-{i}.test"} for i, name in enumerate(names)
    ]
    table = {
        "instances": [
            {"name": "search", "endpoint": "search", "interface": "academic", "enabled": enabled}
        ],
        "use_proxy": False,
        "credential_strategy": "fill_first",
        "credentials": [
            members[0],
            {
                **members[1],
                "rate_limits": [{"requests": 2, "period_seconds": 60}],
                "max_concurrency": 3,
                "min_interval_seconds": 1,
            },
        ],
    }
    [provider, _] = resolve_with_postprocessor(
        {"providers": {"valyu": table}},
        {name: f"fixture-{index}" for index, name in enumerate(names)} if enabled else {},
    ).providers
    assert [(i.interface, i.enabled) for i in provider.instances] == [("academic", enabled)]
    if enabled:
        a, b = provider.credentials
        assert provider.credential_strategy == "fill_first"
        assert provider.use_proxy is False
        assert [c.options["api_url"] for c in (a, b)] == [m["api_url"] for m in members]
        assert (a.api_key_env, b.api_key_env) == names
        assert a.max_concurrency is None and a.rate_policy.windows == ()
        assert a.rate_policy.min_interval_seconds is None
        assert b.max_concurrency == 3 and b.rate_policy.min_interval_seconds == 1
        assert [(w.requests, w.period_seconds) for w in b.rate_policy.windows] == [(2, 60)]
    else:
        assert provider.credentials == ()


@pytest.mark.parametrize(
    "member",
    [
        {},
        {"api_key_env": "MISSING"},
        {"api_key_env": "KEY", "contact_email_env": "CONTACT"},
        {"api_key_env": "KEY", "max_concurrency": 0},
        {"api_key_env": "KEY", "api_url": "ftp://invalid.test"},
        {"api_key_env": "KEY", "unknown": True},
    ],
)
def test_valyu_academic_rejects_invalid_enabled_member(member: dict[str, object]) -> None:
    with pytest.raises(ConfigFailure) as caught:
        resolve_with_postprocessor(
            {
                "providers": {
                    "valyu": {
                        "instances": [
                            {
                                "name": "search",
                                "endpoint": "search",
                                "interface": "academic",
                                "enabled": True,
                            }
                        ],
                        "credentials": [member],
                    }
                }
            },
            {"KEY": "fixture", "CONTACT": "example@example.test"},
        )
    assert caught.value.code is ErrorCode.CONFIG_ERROR


def test_academic_config_supports_none_optional_and_required_modes() -> None:
    data = {
        "providers": {
            "no_auth": {
                "instances": [
                    {"name": "query", "interface": "academic", "endpoint": "query", "enabled": True}
                ],
                "credentials": [{"api_url": "https://no-auth.example/v1", "max_concurrency": 4}],
            },
            "optional": {
                "instances": [
                    {"name": "query", "interface": "academic", "endpoint": "query", "enabled": True}
                ],
                "credentials": [{}],
            },
            "required": {
                "instances": [
                    {"name": "query", "interface": "academic", "endpoint": "query", "enabled": True}
                ],
                "credentials": [{"api_key_env": "AUTH_ENV", "contact_email_env": "CONTACT_ENV"}],
            },
        }
    }
    resolved = resolve_with_postprocessor(
        data,
        {"AUTH_ENV": "synthetic", "CONTACT_ENV": "test@example.test"},
        catalog=_academic_catalog(),
    )
    assert resolved.providers[0].credentials[0].max_concurrency == 4
    assert [item.name for item in resolved.providers] == [
        "no_auth",
        "optional",
        "required",
        "postprocessor",
    ]
    assert resolved.providers[0].credentials[0].api_key is None
    assert resolved.providers[1].credentials[0].api_key is None
    assert resolved.providers[2].credentials[0].api_key is not None
    assert resolved.providers[2].credentials[0].contact_email is not None


@pytest.mark.parametrize(
    ("provider", "table", "environment"),
    [
        (
            "missing",
            {
                "instances": [
                    {"name": "query", "interface": "academic", "endpoint": "query", "enabled": True}
                ],
                "credentials": [{}],
            },
            {},
        ),
        (
            "no_auth",
            {
                "instances": [
                    {"name": "query", "interface": "academic", "endpoint": "query", "enabled": True}
                ],
                "credentials": [{"api_key_env": "AUTH_ENV"}],
            },
            {},
        ),
        (
            "optional",
            {
                "instances": [
                    {"name": "query", "interface": "academic", "endpoint": "query", "enabled": True}
                ],
                "credentials": [{"api_key_env": "MISSING_ENV"}],
            },
            {},
        ),
        (
            "optional",
            {
                "instances": [
                    {"name": "query", "interface": "academic", "endpoint": "query", "enabled": True}
                ],
                "credentials": [{"contact_email_env": "MISSING_ENV"}],
            },
            {},
        ),
        (
            "required",
            {
                "instances": [
                    {"name": "query", "interface": "academic", "endpoint": "query", "enabled": True}
                ],
                "credentials": [{}],
            },
            {},
        ),
        (
            "optional",
            {
                "instances": [
                    {"name": "query", "interface": "academic", "endpoint": "query", "enabled": True}
                ],
                "credentials": [{"max_concurrency": 0}],
            },
            {},
        ),
        (
            "optional",
            {
                "instances": [
                    {
                        "name": "query",
                        "interface": "academic",
                        "endpoint": "query",
                        "enabled": "yes",
                    }
                ]
            },
            {},
        ),
        (
            "optional",
            {
                "instances": [
                    {"name": "query", "interface": "academic", "endpoint": "query", "enabled": True}
                ],
                "credentials": [{"api_url": "ftp://invalid.example"}],
            },
            {},
        ),
        (
            "optional",
            {
                "instances": [
                    {"name": "query", "interface": "academic", "endpoint": "query", "enabled": True}
                ],
                "unknown": True,
            },
            {},
        ),
        (
            "optional",
            {
                "instances": [
                    {"name": "query", "interface": "academic", "endpoint": "query", "enabled": True}
                ],
                "executor": "reserved",
            },
            {},
        ),
    ],
)
def test_academic_config_rejects_invalid_configuration(
    provider: str,
    table: dict[str, object],
    environment: dict[str, str],
) -> None:
    with pytest.raises(ConfigFailure) as caught:
        resolve_with_postprocessor(
            {"providers": {provider: table}}, environment, catalog=_academic_catalog()
        )
    assert caught.value.code is ErrorCode.CONFIG_ERROR


def test_disabled_required_provider_does_not_require_environment_values() -> None:
    resolved = resolve_with_postprocessor(
        {
            "providers": {
                "required": {
                    "instances": [
                        {
                            "name": "query",
                            "interface": "academic",
                            "endpoint": "query",
                            "enabled": False,
                        }
                    ]
                }
            }
        },
        {},
        catalog=_academic_catalog(),
    )
    assert [p.name for p in resolved.providers] == ["required", "postprocessor"]
    assert not any(i.enabled for i in resolved.providers[0].instances)
    assert resolved.providers[0].credentials == ()


def test_unpaywall_is_optional_but_enabled_instance_requires_contact() -> None:
    registry = _resolver_catalog()
    assert not any(
        "resolve" in {i.interface for i in p.instances if i.enabled}
        for p in resolve_with_postprocessor({}, {}, catalog=registry).providers
    )
    assert (
        not resolve_with_postprocessor(
            {
                "providers": {
                    "unpaywall": {
                        "instances": [
                            {
                                "name": "doi",
                                "interface": "resolve",
                                "endpoint": "doi",
                                "enabled": False,
                            }
                        ]
                    }
                }
            },
            {},
            catalog=registry,
        )
        .providers[0]
        .active
    )

    data = {
        "providers": {
            "unpaywall": {
                "instances": [
                    {"name": "doi", "interface": "resolve", "endpoint": "doi", "enabled": True}
                ],
                "credentials": [{"contact_email_env": "CONTACT_ENV"}],
            }
        }
    }
    with pytest.raises(ConfigFailure):
        resolve_with_postprocessor(data, {}, catalog=registry)
    resolved, _ = resolve_with_postprocessor(
        data, {"CONTACT_ENV": "test@example.test"}, catalog=registry
    ).providers
    assert [i.interface for i in resolved.instances if i.enabled] == ["resolve"]
    assert resolved.credentials[0].contact_email is not None

    registry["other"] = replace(
        registry["unpaywall"], name="other", allowed_config_keys=frozenset(), contact="none"
    )
    with pytest.raises(ConfigFailure, match="Only one OA resolver may be enabled"):
        resolve_with_postprocessor(
            {
                "providers": {
                    "unpaywall": {
                        "instances": [
                            {
                                "name": "doi",
                                "interface": "resolve",
                                "endpoint": "doi",
                                "enabled": True,
                            }
                        ],
                        "credentials": [{"contact_email_env": "CONTACT_ENV"}],
                    },
                    "other": {
                        "instances": [
                            {
                                "name": "doi",
                                "interface": "resolve",
                                "endpoint": "doi",
                                "enabled": True,
                            }
                        ],
                        "credentials": [{}],
                    },
                }
            },
            {"CONTACT_ENV": "test@example.test"},
            catalog=registry,
        )


@pytest.mark.parametrize("kind", ["academic", "oa"])
@pytest.mark.parametrize(
    ("rate_fields", "expected_windows", "expected_interval"),
    [
        ({}, [], None),
        ({"rate_limits": []}, [], None),
        ({"rate_limits": [{"requests": 3, "period_seconds": 2}]}, [(3, 2.0)], None),
        (
            {
                "rate_limits": [
                    {"requests": 3, "period_seconds": 2},
                    {"requests": 10, "period_seconds": 60.5},
                ]
            },
            [(3, 2.0), (10, 60.5)],
            None,
        ),
        ({"min_interval_seconds": 0.125}, [], 0.125),
    ],
    ids=["default", "empty", "single", "multiple", "interval-only"],
)
def test_academic_and_oa_rate_policy_values(
    kind: str,
    rate_fields: dict[str, object],
    expected_windows: list[tuple[int, float]],
    expected_interval: float | None,
) -> None:
    member = {"api_url": "https://example.test", **rate_fields}
    table = {
        "instances": [
            {
                "name": "query" if kind == "academic" else "doi",
                "endpoint": "query" if kind == "academic" else "doi",
                "interface": "academic" if kind == "academic" else "resolve",
                "enabled": True,
            }
        ],
        "credentials": [member],
    }
    if kind == "academic":
        [provider, _] = resolve_with_postprocessor(
            {"providers": {"optional": table}}, {}, catalog=_academic_catalog()
        ).providers
    else:
        member["contact_email_env"] = "TEST_CONTACT"
        provider, _ = resolve_with_postprocessor(
            {"providers": {"unpaywall": table}},
            {"TEST_CONTACT": "test@example.test"},
            catalog=_resolver_catalog(),
        ).providers
        assert [i.interface for i in provider.instances if i.enabled] == ["resolve"]
    assert isinstance(provider.credentials[0].rate_policy.windows, tuple)
    windows = [(w.requests, w.period_seconds) for w in provider.credentials[0].rate_policy.windows]
    assert windows == expected_windows
    assert provider.credentials[0].rate_policy.min_interval_seconds == expected_interval
    assert {i.interface for i in provider.instances if i.enabled} == (
        {"academic"} if kind == "academic" else {"resolve"}
    )
    assert dict(provider.credentials[0].options) == {"api_url": "https://example.test"}


@pytest.mark.parametrize("kind", ["academic", "oa"])
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize(
    ("rate_fields", "path"),
    [
        ({"rate_limits": None}, "rate_limits"),
        ({"rate_limits": {}}, "rate_limits"),
        ({"rate_limits": ()}, "rate_limits"),
        ({"rate_limits": "do-not-echo-value"}, "rate_limits"),
        ({"rate_limits": [None]}, "rate_limits[0]"),
        ({"rate_limits": [True]}, "rate_limits[0]"),
        ({"rate_limits": [[]]}, "rate_limits[0]"),
        ({"rate_limits": [{}]}, "rate_limits[0].requests"),
        ({"rate_limits": [{"requests": 2}]}, "rate_limits[0].period_seconds"),
        ({"rate_limits": [{"period_seconds": 1}]}, "rate_limits[0].requests"),
        (
            {"rate_limits": [{"requests": 2, "period_seconds": 1, "do-not-echo-key": True}]},
            "rate_limits[0]",
        ),
        *[
            ({"rate_limits": [{"requests": value, "period_seconds": 1}]}, "rate_limits[0].requests")
            for value in (0, -1, 1.0, 1.5, True, False, "3", {"do-not-echo": 1}, [1], None)
        ],
        *[
            (fields, path)
            for value in (
                0,
                -1,
                True,
                False,
                float("nan"),
                float("inf"),
                float("-inf"),
                10**1000,
                "3",
                {"do-not-echo": 1},
                [1],
                None,
            )
            for fields, path in (
                (
                    {"rate_limits": [{"requests": 2, "period_seconds": value}]},
                    "rate_limits[0].period_seconds",
                ),
                ({"min_interval_seconds": value}, "min_interval_seconds"),
            )
        ],
    ],
)
def test_academic_and_oa_rate_policy_rejects_invalid_fields(
    kind: str,
    enabled: bool,
    rate_fields: dict[str, object],
    path: str,
) -> None:
    member = dict(rate_fields)
    table = {
        "instances": [
            {
                "name": "query" if kind == "academic" else "doi",
                "endpoint": "query" if kind == "academic" else "doi",
                "interface": "academic" if kind == "academic" else "resolve",
                "enabled": enabled,
            }
        ],
        "credentials": [member],
    }
    with pytest.raises(ConfigFailure) as caught:
        if kind == "academic":
            resolve_with_postprocessor(
                {"providers": {"optional": table}}, {}, catalog=_academic_catalog()
            )
        else:
            member["contact_email_env"] = "TEST_CONTACT"
            resolve_with_postprocessor(
                {"providers": {"unpaywall": table}},
                {"TEST_CONTACT": "test@example.test"},
                catalog=_resolver_catalog(),
            )
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    prefix = "providers.optional" if kind == "academic" else "providers.unpaywall"
    assert f"{prefix}.credentials[0].{path}" in str(caught.value)
    assert "do-not-echo" not in str(caught.value)


def test_disabled_academic_rate_policy_needs_no_credentials() -> None:
    [provider, _] = resolve_with_postprocessor(
        {
            "providers": {
                "required": {
                    "instances": [
                        {
                            "name": "query",
                            "interface": "academic",
                            "endpoint": "query",
                            "enabled": False,
                        }
                    ],
                    "credentials": [
                        {
                            "rate_limits": [{"requests": 2, "period_seconds": 1}],
                            "min_interval_seconds": 0.5,
                        }
                    ],
                }
            }
        },
        {},
        catalog=_academic_catalog(),
    ).providers
    assert provider.credentials == ()
    assert not provider.active and not any(i.enabled for i in provider.instances)


def test_disabled_oa_rate_policy_needs_no_credentials() -> None:
    assert (
        not resolve_with_postprocessor(
            {
                "providers": {
                    "unpaywall": {
                        "instances": [
                            {
                                "name": "doi",
                                "interface": "resolve",
                                "endpoint": "doi",
                                "enabled": False,
                            }
                        ],
                        "credentials": [
                            {
                                "rate_limits": [{"requests": 2, "period_seconds": 1}],
                                "min_interval_seconds": 0.5,
                            }
                        ],
                    }
                }
            },
            {},
            catalog=_resolver_catalog(),
        )
        .providers[0]
        .active
    )


@pytest.mark.parametrize("kind", ["academic", "oa"])
def test_unknown_disabled_academic_or_oa_provider_still_fails(kind: str) -> None:
    table = {
        "instances": [
            {
                "name": "query" if kind == "academic" else "doi",
                "endpoint": "query" if kind == "academic" else "doi",
                "interface": "academic" if kind == "academic" else "resolve",
                "enabled": False,
            }
        ],
        "credentials": [{"rate_limits": []}],
    }
    with pytest.raises(
        ConfigFailure, match=r'^providers\[0\] must be a known provider or type "llm"$'
    ):
        if kind == "academic":
            resolve_with_postprocessor(
                {"providers": {"missing": table}}, {}, catalog=_academic_catalog()
            )
        else:
            resolve_with_postprocessor(
                {"providers": {"missing": table}}, {}, catalog=_resolver_catalog()
            )


def test_academic_rate_policy_preserves_required_credential_checks() -> None:
    with pytest.raises(ConfigFailure, match="requires api_key_env"):
        resolve_with_postprocessor(
            {
                "providers": {
                    "required": {
                        "instances": [
                            {
                                "name": "query",
                                "interface": "academic",
                                "endpoint": "query",
                                "enabled": True,
                            }
                        ],
                        "credentials": [{"rate_limits": []}],
                    }
                }
            },
            {},
            catalog=_academic_catalog(),
        )
    with pytest.raises(ConfigFailure, match="requires contact_email_env"):
        resolve_with_postprocessor(
            {
                "providers": {
                    "unpaywall": {
                        "instances": [
                            {
                                "name": "doi",
                                "interface": "resolve",
                                "endpoint": "doi",
                                "enabled": True,
                            }
                        ],
                        "credentials": [{"rate_limits": []}],
                    }
                }
            },
            {},
            catalog=_resolver_catalog(),
        )


def _active_academic_and_resolver(**limits: object) -> tuple[ResolvedProvider, ResolvedProvider]:
    providers = {
        "no_auth": {
            "instances": [
                {"name": "query", "interface": "academic", "endpoint": "query", "enabled": True}
            ],
            "credentials": [limits],
        },
        "unpaywall": {
            "instances": [
                {"name": "doi", "interface": "resolve", "endpoint": "doi", "enabled": True}
            ],
            "credentials": [{"contact_email_env": "EMAIL", **limits}],
        },
    }
    academic, resolver, _ = resolve_with_postprocessor(
        {"providers": providers},
        {"EMAIL": "test@example.test"},
        catalog=_academic_catalog() | _resolver_catalog(),
    ).providers
    return academic, resolver


def test_academic_and_oa_default_to_empty_credential_limits() -> None:
    for provider in _active_academic_and_resolver():
        assert provider.credentials[0].max_concurrency is None
        assert provider.credentials[0].rate_policy.windows == ()
        assert provider.credentials[0].rate_policy.min_interval_seconds is None
        assert provider.credential_strategy == "round_robin"
        assert provider.use_proxy is True


def test_academic_and_oa_use_proxy_preserves_credential_rate_policy_and_frozen_config() -> None:
    from dataclasses import FrozenInstanceError

    from agent_search_gateway.credentials.rate_limit import ResolvedRatePolicy

    for provider in _active_academic_and_resolver(min_interval_seconds=0.5):
        assert provider.credentials[0].rate_policy == ResolvedRatePolicy(min_interval_seconds=0.5)
        assert provider.use_proxy is True
        with pytest.raises(FrozenInstanceError):
            provider.use_proxy = False  # type: ignore[misc]


@pytest.mark.parametrize("kind", ["academic", "oa"])
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize(
    ("proxy_fields", "expected"),
    [({}, True), ({"use_proxy": True}, True), ({"use_proxy": False}, False)],
)
def test_academic_and_oa_provider_use_proxy_defaults_and_boolean_values(
    kind: str, enabled: bool, proxy_fields: dict[str, object], expected: bool
) -> None:
    member = {"api_url": "https://provider.example.test"}
    table: dict[str, object] = {
        "instances": [
            {
                "name": "query" if kind == "academic" else "doi",
                "endpoint": "query" if kind == "academic" else "doi",
                "interface": "academic" if kind == "academic" else "resolve",
                "enabled": enabled,
            }
        ],
        "credentials": [member],
        **proxy_fields,
    }
    environment = {}
    if enabled:
        member["contact_email_env"] = "TEST_CONTACT"
        environment["TEST_CONTACT"] = "test@example.test"
        if kind == "academic":
            member["api_key_env"] = "TEST_KEY"
            environment["TEST_KEY"] = "fixture-value"
    if kind == "academic":
        [provider, _] = resolve_with_postprocessor(
            {"providers": {"required": table}}, environment, catalog=_academic_catalog()
        ).providers
        assert provider.use_proxy is expected
        assert provider.active is enabled
        if enabled:
            assert dict(provider.credentials[0].options) == {
                "api_url": "https://provider.example.test"
            }
        if not enabled:
            assert provider.credentials == ()
    else:
        resolver, _ = resolve_with_postprocessor(
            {"providers": {"unpaywall": table}},
            environment,
            catalog=_resolver_catalog(),
        ).providers
        if enabled:
            assert [i.interface for i in resolver.instances if i.enabled] == ["resolve"]
            assert resolver.use_proxy is expected
            assert resolver.active
            assert dict(resolver.credentials[0].options) == {
                "api_url": "https://provider.example.test"
            }
        else:
            assert not resolver.active and not resolver.credentials


@pytest.mark.parametrize("kind", ["academic", "oa"])
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("value", ["false", "do-not-echo-proxy", 0, 1, None, [], {}, ()])
def test_academic_and_oa_provider_use_proxy_is_strict_boolean(
    kind: str, enabled: bool, value: object
) -> None:
    table = {
        "instances": [
            {
                "name": "query" if kind == "academic" else "doi",
                "endpoint": "query" if kind == "academic" else "doi",
                "interface": "academic" if kind == "academic" else "resolve",
                "enabled": enabled,
            }
        ],
        "use_proxy": value,
    }
    with pytest.raises(ConfigFailure) as caught:
        if kind == "academic":
            resolve_with_postprocessor(
                {"providers": {"required": table}}, {}, catalog=_academic_catalog()
            )
        else:
            resolve_with_postprocessor(
                {"providers": {"unpaywall": table}}, {}, catalog=_resolver_catalog()
            )
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    prefix = "providers.required" if kind == "academic" else "providers.unpaywall"
    assert f"{prefix}.use_proxy" in str(caught.value)
    assert "do-not-echo-proxy" not in str(caught.value)


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize(
    ("option", "value"),
    [
        ("query_fields", ["ti"]),
        ("query_fields", ["abs"]),
        ("query_fields", ["abs", "ti"]),
        ("max_results", 1),
        ("max_results", 10),
        ("max_results", 100),
        ("sortBy", "relevance"),
        ("sortBy", "submittedDate"),
        ("sortBy", "lastUpdatedDate"),
        ("sortOrder", "ascending"),
        ("sortOrder", "descending"),
    ],
)
def test_config_accepts_arxiv_search_options(enabled: bool, option: str, value: object) -> None:
    registry = builtin_definitions()
    fields = {option: value}
    interface: dict[str, object] = {
        "name": "query",
        "interface": "academic",
        "endpoint": "query",
        "enabled": enabled,
    }
    table: dict[str, object] = {"instances": [interface], "credentials": [{}]}
    if option == "query_fields":
        table.update(fields)
    else:
        interface["extra_body"] = fields
    [provider, _] = resolve_with_postprocessor(
        {"providers": {"arxiv": table}}, {}, catalog=registry
    ).providers
    assert [(i.interface, i.enabled) for i in provider.instances] == [("academic", enabled)]
    if not enabled:
        assert not provider.credentials and not any(i.enabled for i in provider.instances)
        return
    if option == "query_fields":
        assert isinstance(value, list)
        assert provider.credentials[0].options == {option: tuple(value)}
        assert provider.instances[0].defaults == {}
    else:
        assert provider.credentials[0].options == {}
        assert provider.instances[0].defaults == fields
        policy = registry["arxiv"].endpoints["query"].bindings["academic"].policy
        assert policy is not None
        assert prepare_options(policy, {}, fields).values[option] == value


def test_config_omitted_arxiv_search_options_remain_empty() -> None:
    [provider, _] = resolve_with_postprocessor(
        {
            "providers": {
                "arxiv": {
                    "instances": [
                        {
                            "name": "query",
                            "interface": "academic",
                            "endpoint": "query",
                            "enabled": True,
                        }
                    ],
                    "credentials": [{}],
                }
            }
        },
        {},
    ).providers
    assert dict(provider.credentials[0].options) == {}
    assert provider.instances[0].defaults == {}


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize(
    ("option", "value"),
    [
        ("query_fields", []),
        ("query_fields", ["ti", "ti"]),
        ("query_fields", ["abs", "ti", "abs"]),
        ("query_fields", ["au"]),
        ("query_fields", ["cat"]),
        ("query_fields", "ti"),
        ("query_fields", ["PRIVATE_INVALID_OPTION"]),
        ("query_fields", [1]),
        ("query_fields", [True]),
        ("query_fields", [None]),
        ("query_fields", [["ti"]]),
        ("query_fields", [{}]),
        ("query_fields", None),
        ("query_fields", ("ti",)),
        ("max_results", 0),
        ("max_results", -1),
        ("max_results", 101),
        ("max_results", True),
        ("max_results", False),
        ("max_results", 1.0),
        ("max_results", "10"),
        ("max_results", None),
        ("max_results", []),
        ("max_results", {}),
        ("sortBy", "PRIVATE_INVALID_OPTION"),
        ("sortBy", ""),
        ("sortBy", True),
        ("sortBy", 1),
        ("sortBy", 1.0),
        ("sortBy", None),
        ("sortBy", []),
        ("sortBy", {}),
        ("sortOrder", "PRIVATE_INVALID_OPTION"),
        ("sortOrder", ""),
        ("sortOrder", True),
        ("sortOrder", 1),
        ("sortOrder", 1.0),
        ("sortOrder", None),
        ("sortOrder", []),
        ("sortOrder", {}),
        ("sortBy", "Relevance"),
        ("sortBy", "submitteddate"),
        ("sortBy", "lastupdateddate"),
        ("sortOrder", "Ascending"),
        ("sortOrder", "Descending"),
        ("futureFilter", ["value"]),
        ("futureFilter", []),
        ("futureFilter", {"nested": 1}),
        ("futureFilter", None),
    ],
)
def test_config_rejects_invalid_arxiv_search_options(
    enabled: bool, option: str, value: object
) -> None:
    registry = builtin_definitions()
    fields = {option: value}
    interface: dict[str, object] = {
        "name": "query",
        "interface": "academic",
        "endpoint": "query",
        "enabled": enabled,
    }
    table: dict[str, object] = {"instances": [interface], "credentials": [{}]}
    if option == "query_fields":
        table.update(fields)
    else:
        interface["extra_body"] = fields
    with pytest.raises(ConfigFailure) as caught:
        resolve_with_postprocessor({"providers": {"arxiv": table}}, {}, catalog=registry)
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    path = "query_fields" if option == "query_fields" else "instances[0].extra_body"
    assert f"providers.arxiv.{path}" in str(caught.value)
    assert "PRIVATE_INVALID_OPTION" not in str(caught.value)
    policy = registry["arxiv"].endpoints["query"].bindings["academic"].policy
    assert policy is not None
    with pytest.raises(OptionError) as invalid:
        prepare_options(policy, {}, fields)
    assert "PRIVATE_INVALID_OPTION" not in str(invalid.value)


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize(
    "name", ["semantic_scholar", "openalex", "dblp", "crossref", "core", "unpaywall"]
)
@pytest.mark.parametrize(
    ("option", "value"),
    [
        ("query_fields", ["ti"]),
        ("max_results", 10),
        ("sort_by", "relevance"),
        ("sort_order", "descending"),
    ],
)
def test_arxiv_options_are_not_shared_with_other_providers(
    enabled: bool, name: str, option: str, value: object
) -> None:
    endpoint = {
        "semantic_scholar": "paper_search",
        "openalex": "works",
        "dblp": "search_publ",
        "crossref": "works",
        "core": "search_works",
        "unpaywall": "doi",
    }[name]
    with pytest.raises(ConfigFailure) as caught:
        resolve_with_postprocessor(
            {
                "providers": {
                    name: {
                        "instances": [
                            {
                                "name": endpoint,
                                "endpoint": endpoint,
                                "interface": "resolve" if name == "unpaywall" else "academic",
                                "enabled": enabled,
                            }
                        ],
                        "credentials": [{}],
                        option: value,
                    }
                }
            },
            {},
        )
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert caught.value.message == (f"providers.{name}.{option} is not supported")


def test_academic_rejects_legacy_default_max_concurrency() -> None:
    with pytest.raises(ConfigFailure, match="providers.default_max_concurrency.*removed"):
        resolve_with_postprocessor(
            {"providers": {"default_max_concurrency": 3}},
            {},
            catalog=_academic_catalog(),
        )


@pytest.mark.parametrize("kind", ["academic", "oa"])
def test_academic_and_oa_validate_all_credentials(kind: str) -> None:
    members: list[dict[str, object]] = [
        {
            "api_url": "https://first.example.test",
            "contact_email_env": "FIRST_EMAIL",
            "max_concurrency": 7,
        },
        {
            "api_url": "https://second.example.test",
            "contact_email_env": "SECOND_EMAIL",
            "max_concurrency": 7,
        },
    ]
    environment = {"FIRST_EMAIL": "first@example.test", "SECOND_EMAIL": "second@example.test"}
    table = {
        "instances": [
            {
                "name": "query" if kind == "academic" else "doi",
                "endpoint": "query" if kind == "academic" else "doi",
                "interface": "academic" if kind == "academic" else "resolve",
                "enabled": True,
            }
        ],
        "credentials": members,
        "credential_strategy": "fill_first",
    }
    try:
        if kind == "academic":
            [provider, _] = resolve_with_postprocessor(
                {"providers": {"optional": table}},
                environment,
                catalog=_academic_catalog(),
            ).providers
        else:
            provider, _ = resolve_with_postprocessor(
                {"providers": {"unpaywall": table}},
                environment,
                catalog=_resolver_catalog(),
            ).providers
            assert [i.interface for i in provider.instances if i.enabled] == ["resolve"]
    except ConfigFailure as exc:
        pytest.fail(f"valid ordered credentials must resolve: {exc}")
    assert provider.credential_strategy == "fill_first"
    assert isinstance(provider.credentials, tuple)
    assert [dict(c.options) for c in provider.credentials] == [
        {"api_url": "https://first.example.test"},
        {"api_url": "https://second.example.test"},
    ]
    assert [c.contact_email_env for c in provider.credentials] == ["FIRST_EMAIL", "SECOND_EMAIL"]
    assert [c.contact_email.reveal() for c in provider.credentials if c.contact_email] == [
        "first@example.test",
        "second@example.test",
    ]
    assert [c.max_concurrency for c in provider.credentials] == [7, 7]
    assert provider.credentials[0].quota_ref is provider.credentials[1].quota_ref
    members[0].pop("max_concurrency")
    with pytest.raises(ConfigFailure, match="max_concurrency"):
        resolve_with_postprocessor(
            {"providers": {"optional" if kind == "academic" else "unpaywall": table}},
            environment,
            catalog=_academic_catalog() | _resolver_catalog(),
        )


@pytest.mark.parametrize("kind", ["academic", "oa"])
@pytest.mark.parametrize(
    "fields, expected",
    [
        ({}, "round_robin"),
        ({"credential_strategy": "round_robin"}, "round_robin"),
        ({"credential_strategy": "fill_first"}, "fill_first"),
    ],
)
def test_academic_and_oa_credential_strategy_defaults_and_valid_values(
    kind: str, fields: dict[str, object], expected: str
) -> None:
    table = {
        "instances": [
            {
                "name": "query" if kind == "academic" else "doi",
                "endpoint": "query" if kind == "academic" else "doi",
                "interface": "academic" if kind == "academic" else "resolve",
                "enabled": True,
            }
        ],
        "credentials": [{}],
        **fields,
    }
    if kind == "academic":
        [provider, _] = resolve_with_postprocessor(
            {"providers": {"no_auth": table}}, {}, catalog=_academic_catalog()
        ).providers
    else:
        table["credentials"] = [{"contact_email_env": "EMAIL"}]
        provider, _ = resolve_with_postprocessor(
            {"providers": {"unpaywall": table}},
            {"EMAIL": "a@example.test"},
            catalog=_resolver_catalog(),
        ).providers
        assert [i.interface for i in provider.instances if i.enabled] == ["resolve"]
    assert provider.credential_strategy == expected


@pytest.mark.parametrize("kind", ["academic", "oa"])
@pytest.mark.parametrize(
    "value", ["fill_out", "", "do-not-echo-invalid", True, False, 0, 1.5, None, [], {}, ()]
)
def test_academic_and_oa_credential_strategy_rejects_invalid_values(
    kind: str, value: object
) -> None:
    table = {
        "instances": [
            {
                "name": "query" if kind == "academic" else "doi",
                "endpoint": "query" if kind == "academic" else "doi",
                "interface": "academic" if kind == "academic" else "resolve",
                "enabled": True,
            }
        ],
        "credentials": [{}],
        "credential_strategy": value,
    }
    with pytest.raises(ConfigFailure) as caught:
        if kind == "academic":
            resolve_with_postprocessor(
                {"providers": {"no_auth": table}}, {}, catalog=_academic_catalog()
            )
        else:
            resolve_with_postprocessor(
                {"providers": {"unpaywall": table}}, {}, catalog=_resolver_catalog()
            )
    prefix = "providers.no_auth" if kind == "academic" else "providers.unpaywall"
    assert f"{prefix}.credential_strategy" in str(caught.value)
    assert "do-not-echo-invalid" not in str(caught.value)


@pytest.mark.parametrize("kind", ["academic", "oa"])
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize(
    "field",
    [
        pytest.param("api_url"),
        pytest.param("api_key_env"),
        pytest.param("contact_email_env"),
        pytest.param("max_concurrency"),
        pytest.param("rate_limits"),
        pytest.param("min_interval_seconds"),
        pytest.param("default_max_concurrency"),
    ],
)
def test_academic_and_oa_reject_legacy_fields(
    kind: str, enabled: bool, mixed: bool, field: str
) -> None:
    table: dict[str, object] = {
        "instances": [
            {
                "name": "query" if kind == "academic" else "doi",
                "endpoint": "query" if kind == "academic" else "doi",
                "interface": "academic" if kind == "academic" else "resolve",
                "enabled": enabled,
            }
        ],
        field: "do-not-echo-legacy-value",
    }
    if mixed:
        table["credentials"] = [{}]
    with pytest.raises(ConfigFailure) as caught:
        if kind == "academic":
            resolve_with_postprocessor(
                {"providers": {"optional": table}}, {}, catalog=_academic_catalog()
            )
        else:
            resolve_with_postprocessor(
                {"providers": {"unpaywall": table}}, {}, catalog=_resolver_catalog()
            )
    prefix = "providers.optional" if kind == "academic" else "providers.unpaywall"
    target = "max_concurrency" if field == "default_max_concurrency" else field
    assert caught.value.message == (
        f"{prefix}.{field} is not allowed. Configure {prefix}.credentials[].{target} instead."
    )
    assert "do-not-echo-legacy-value" not in str(caught.value)


def test_oa_rejects_legacy_default_max_concurrency() -> None:
    with pytest.raises(ConfigFailure, match="providers.default_max_concurrency.*removed"):
        resolve_with_postprocessor(
            {"providers": {"default_max_concurrency": 3}},
            {},
            catalog=_resolver_catalog(),
        )


@pytest.mark.parametrize("kind", ["academic", "oa"])
@pytest.mark.parametrize("members", [None, {}, (), "", [], [None], [[]], [True]])
def test_academic_and_oa_credentials_require_nonempty_table_array(
    kind: str, members: object
) -> None:
    table = {
        "instances": [
            {
                "name": "query" if kind == "academic" else "doi",
                "endpoint": "query" if kind == "academic" else "doi",
                "interface": "academic" if kind == "academic" else "resolve",
                "enabled": True,
            }
        ],
        "credentials": members,
    }
    with pytest.raises(ConfigFailure) as caught:
        if kind == "academic":
            resolve_with_postprocessor(
                {"providers": {"optional": table}}, {}, catalog=_academic_catalog()
            )
        else:
            resolve_with_postprocessor(
                {"providers": {"unpaywall": table}}, {}, catalog=_resolver_catalog()
            )
    assert ".credentials" in str(caught.value)


@pytest.mark.parametrize("kind", ["academic", "oa"])
@pytest.mark.parametrize(
    "invalid, field",
    [
        ({"contact_email_env": "MISSING"}, "contact_email_env"),
        ({"contact_email_env": ""}, "contact_email_env"),
        ({"api_url": "do-not-echo-invalid-endpoint"}, "api_url"),
        ({"api_url": 123}, "api_url"),
        ({"max_concurrency": 0}, "max_concurrency"),
        ({"max_concurrency": True}, "max_concurrency"),
        ({"max_concurrency": 1.5}, "max_concurrency"),
        ({"rate_limits": "do-not-echo-rate"}, "rate_limits"),
        ({"min_interval_seconds": float("inf")}, "min_interval_seconds"),
    ],
)
def test_academic_and_oa_credentials_reject_invalid_second_member(
    kind: str, invalid: dict[str, object], field: str
) -> None:
    members = [{"contact_email_env": "EMAIL"}, {"contact_email_env": "EMAIL", **invalid}]
    table = {
        "instances": [
            {
                "name": "query" if kind == "academic" else "doi",
                "endpoint": "query" if kind == "academic" else "doi",
                "interface": "academic" if kind == "academic" else "resolve",
                "enabled": True,
            }
        ],
        "credentials": members,
    }
    with pytest.raises(ConfigFailure) as caught:
        if kind == "academic":
            resolve_with_postprocessor(
                {"providers": {"optional": table}},
                {"EMAIL": "a@example.test"},
                catalog=_academic_catalog(),
            )
        else:
            resolve_with_postprocessor(
                {"providers": {"unpaywall": table}},
                {"EMAIL": "a@example.test"},
                catalog=_resolver_catalog(),
            )
    prefix = "providers.optional" if kind == "academic" else "providers.unpaywall"
    assert f"{prefix}.credentials[1].{field}" in str(caught.value)
    assert "do-not-echo-" not in str(caught.value)


@pytest.mark.parametrize("kind", ["academic", "oa"])
@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"max_concurrency": 9},
        {"rate_limits": [{"requests": 2, "period_seconds": 5}]},
        {"min_interval_seconds": 0.1},
        {"max_concurrency": 9, "rate_limits": [], "min_interval_seconds": 0.1},
    ],
)
def test_academic_and_oa_anonymous_limits_must_agree(kind: str, fields: dict[str, object]) -> None:
    table = {
        "instances": [
            {
                "name": "query" if kind == "academic" else "doi",
                "endpoint": "query" if kind == "academic" else "doi",
                "interface": "academic" if kind == "academic" else "resolve",
                "enabled": True,
            }
        ],
        "credentials": [
            {"contact_email_env": "EMAIL", **fields},
            {"contact_email_env": "EMAIL", **fields},
        ],
    }
    if kind == "academic":
        [provider, _] = resolve_with_postprocessor(
            {"providers": {"optional": table}},
            {"EMAIL": "a@example.test"},
            catalog=_academic_catalog(),
        ).providers
    else:
        provider, _ = resolve_with_postprocessor(
            {"providers": {"unpaywall": table}},
            {"EMAIL": "a@example.test"},
            catalog=_resolver_catalog(),
        ).providers
        assert [i.interface for i in provider.instances if i.enabled] == ["resolve"]
    first, second = provider.credentials
    assert first.max_concurrency == fields.get("max_concurrency")
    assert len(first.rate_policy.windows) == len(fields.get("rate_limits", []))  # type: ignore[arg-type]
    assert first.rate_policy.min_interval_seconds == fields.get("min_interval_seconds")
    assert second.max_concurrency == first.max_concurrency
    assert second.rate_policy == first.rate_policy
    assert first.quota_ref is second.quota_ref


@pytest.mark.parametrize("kind", ["academic", "oa"])
def test_academic_and_oa_disabled_credentials_do_not_resolve_environment(kind: str) -> None:
    table = {
        "instances": [
            {
                "name": "query" if kind == "academic" else "doi",
                "endpoint": "query" if kind == "academic" else "doi",
                "interface": "academic" if kind == "academic" else "resolve",
                "enabled": False,
            }
        ],
        "credentials": [
            {"contact_email_env": "[REDACTED_SECRET]"},
            {"contact_email_env": "[REDACTED_SECRET]"},
        ],
    }
    if kind == "academic":
        table["credentials"] = [
            {"api_key_env": "[REDACTED_SECRET]", "contact_email_env": "[REDACTED_SECRET]"},
            {"api_key_env": "[REDACTED_SECRET]", "contact_email_env": "[REDACTED_SECRET]"},
        ]
        [provider, _] = resolve_with_postprocessor(
            {"providers": {"required": table}}, {}, catalog=_academic_catalog()
        ).providers
        assert provider.credentials == ()
    else:
        assert (
            not resolve_with_postprocessor(
                {"providers": {"unpaywall": table}}, {}, catalog=_resolver_catalog()
            )
            .providers[0]
            .active
        )


@pytest.mark.parametrize(
    "field",
    [
        "query_fields",
        "max_results",
        "sortBy",
        "sortOrder",
        "extra_body",
        "use_proxy",
        "do-not-echo-option",
        "api_key",
    ],
)
def test_academic_credentials_do_not_accept_business_or_unregistered_fields(field: str) -> None:
    with pytest.raises(ConfigFailure) as caught:
        resolve_with_postprocessor(
            {
                "providers": {
                    "arxiv": {
                        "instances": [
                            {
                                "name": "query",
                                "interface": "academic",
                                "endpoint": "query",
                                "enabled": True,
                            }
                        ],
                        "credentials": [{field: "do-not-echo-value"}],
                    }
                }
            },
            {},
        )
    assert "providers.arxiv.credentials[0]" in str(caught.value)
    assert "do-not-echo-" not in str(caught.value)


def test_arxiv_credentials_inherit_compiler_settings_only() -> None:
    [provider, _] = resolve_with_postprocessor(
        {
            "providers": {
                "arxiv": {
                    "instances": [
                        {
                            "name": "query",
                            "interface": "academic",
                            "endpoint": "query",
                            "enabled": True,
                            "extra_body": {"max_results": 10},
                        }
                    ],
                    "query_fields": ["ti", "abs"],
                    "credentials": [
                        {"api_url": "https://first.example.test"},
                        {"api_url": "https://second.example.test"},
                    ],
                }
            }
        },
        {},
    ).providers
    assert provider.instances[0].defaults == {"max_results": 10}
    for member in provider.credentials:
        assert member.api_key is None
        assert member.options["query_fields"] == ("ti", "abs")
        assert set(member.options) == {"api_url", "query_fields"}
    assert provider.credentials[0].options["api_url"] != provider.credentials[1].options["api_url"]


def test_openalex_credentials_validate_second_required_key() -> None:
    with pytest.raises(ConfigFailure) as caught:
        resolve_with_postprocessor(
            {
                "providers": {
                    "openalex": {
                        "instances": [
                            {
                                "name": "works",
                                "interface": "academic",
                                "endpoint": "works",
                                "enabled": True,
                            }
                        ],
                        "credentials": [
                            {"api_key_env": "FIRST_ENV"},
                            {"api_key_env": "MISSING_ENV"},
                        ],
                    }
                }
            },
            {"FIRST_ENV": "fixture-first"},
        )
    assert "providers.openalex.credentials[1].api_key_env" in str(caught.value)
    assert "fixture-first" not in str(caught.value)
