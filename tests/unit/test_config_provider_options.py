import tomllib
from dataclasses import replace
from datetime import date
from pathlib import Path

import httpx
import pytest

from agent_search_gateway.config import (
    load_toml,
    resolve_config,
)
from agent_search_gateway.contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
)
from agent_search_gateway.contracts.options import (
    NativeOptions,
    OperationPolicy,
    OptionError,
    prepare_options,
)
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.daemon.server import ForegroundDaemon
from agent_search_gateway.doctor import run_doctor
from agent_search_gateway.errors import ConfigFailure, ErrorCode
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.native.arxiv.query import ArxivProvider
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime import Runtime
from agent_search_gateway.storage.paths import RuntimePaths
from tests.support.instance_config import connect, native
from tests.support.native_config import resolve_with_postprocessor
from tests.support.response_decoding import wire_decode_counts


@pytest.mark.parametrize("limit", [0, 101, -1, True, False, 1.0, "10", None, [], {}])
@pytest.mark.parametrize("enabled", [False, True])
def test_context_search_limit_has_an_indexed_config_error(limit: object, enabled: bool) -> None:
    with pytest.raises(ConfigFailure) as caught:
        native(
            "context_dev",
            "search",
            name="web_search",
            interface="web",
            enabled=enabled,
            extra_body={"limit": limit},
        )
    assert "providers.context_dev.instances[0].extra_body.limit" in caught.value.message
    assert "1" in caught.value.message and "100" in caught.value.message


def test_context_search_option_migration_is_scoped_to_the_operation_and_root() -> None:
    options = {"limit": False, "numResults": 7}
    for provider, endpoint, interface, extra in (
        ("context_dev", "web_scrape", "fetch", options),
        ("context_dev", "search", "web", {"filters": options}),
        ("exa", "search", "web", {"numResults": 7}),
    ):
        declaration = native(
            provider, endpoint, name="web_search", interface=interface, extra_body=extra
        )
        assert declaration.instances[0].defaults == extra

    with pytest.raises(ConfigFailure, match="endpoint"):
        native("exa", "highlights", name="web", interface="web")


def test_native_declaration_owns_each_default_tree() -> None:
    source = {"settings": {"tags": ["first"]}}
    (instance,) = native(
        "tavily", "search", name="search", interface="web", enabled=False, extra_body=source
    ).instances
    source["settings"]["tags"].append("changed")
    settings = instance.defaults["settings"]
    assert isinstance(settings, dict)
    settings["tags"].append("changed")
    assert instance.defaults == {"settings": {"tags": ["first"]}}


@pytest.mark.parametrize(
    ("provider", "endpoint", "body"),
    [
        ("tavily", "search", {"query": "private"}),
        ("tavily", "search", {"search": {"nested": "private"}}),
        ("tavily", "search", {"nested": {"api_key_env": "private"}}),
        ("tavily", "search", []),
        ("zhihu", "global_search", {"zhihu_search": {}}),
        ("baiduqianfan", "web_search", {"agentic_search": {}}),
    ],
)
def test_native_declaration_checks_disabled_options(
    provider: str, endpoint: str, body: object
) -> None:
    with pytest.raises(ConfigFailure) as caught:
        native(provider, endpoint, name="test", interface="web", enabled=False, extra_body=body)
    assert f"providers.{provider}.instances[0].extra_body" in str(caught.value)
    assert "private" not in str(caught.value)


async def test_migrated_arxiv_sorting_preserves_compiled_query() -> None:
    # The v7.2.0 request for query_fields=["abs"] and the three provider-level options.
    expected = [
        ("search_query", '(abs:"graph neural networks") AND (abs:molecular)'),
        ("max_results", "8"),
        ("sortBy", "submittedDate"),
        ("sortOrder", "ascending"),
    ]
    data = tomllib.loads("""
        [providers.arxiv]
        query_fields = ["abs"]
        [[providers.arxiv.instances]]
        name = "query"
        interface = "academic"
        endpoint = "query"
        enabled = true
        [providers.arxiv.instances.extra_body]
        max_results = 8
        sortBy = "submittedDate"
        sortOrder = "ascending"
        [[providers.arxiv.credentials]]
        api_url = "https://arxiv.test/api/query"
    """)
    [source, _] = resolve_with_postprocessor(data, {}).providers
    [credential] = source.http_credentials
    assert credential.options == {
        "api_url": "https://arxiv.test/api/query",
        "query_fields": ("abs",),
    }
    [instance] = source.instances
    assert instance.policy is not None and isinstance(instance.binding, EndpointBinding)
    options = prepare_options(instance.policy, instance.defaults, {})
    fixture = Path(__file__).parents[1] / "fixtures/providers/academic/arxiv/search.xml"
    response = httpx.Response(200, content=fixture.read_bytes())
    transport = httpx.MockTransport(lambda request: response)
    async with httpx.AsyncClient(transport=transport) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="arxiv")
        provider = instance.binding.factory(executor=executor, **credential.options)
        assert isinstance(provider, ArxivProvider)
        with wire_decode_counts(response) as counts:
            hits = await provider.search(
                '"graph neural networks" molecular', effective_options=options
            )

    request = response.request
    assert request.method == "GET"
    assert request.url.copy_with(query=None) == "https://arxiv.test/api/query"
    assert request.url.params.multi_items() == expected
    assert counts == [1]
    assert [(hit.source_id, hit.title) for hit in hits] == [("2401.12345", "Example arXiv Paper")]


def test_disabled_supported_operation_validates_without_credentials() -> None:
    config = {
        "instances": [
            {
                "name": "extract",
                "interface": "fetch",
                "endpoint": "extract",
                "enabled": False,
                "extra_body": {"format": "markdown"},
            }
        ]
    }
    group = connect({"providers": {"tavily": config}}, {})
    assert [i.enabled for i in group[0].instances] == [False]
    assert not group[0].active
    assert group[0].credentials == ()


@pytest.mark.parametrize(
    ("name", "table"),
    [
        ("unknown", {"credentials": [{"extra_body": {}}]}),
        (
            "unknown",
            {
                "instances": [
                    {"name": "search", "interface": "web", "endpoint": "search", "enabled": True}
                ]
            },
        ),
        ("unknown", {"extra_body": {}}),
        ("tavily", {"credentials": [{"extra_body": {}}]}),
        (
            "tavily",
            {
                "instances": [
                    {
                        "name": "search",
                        "interface": "web",
                        "endpoint": "search",
                        "enabled": False,
                        "extra_body": 1,
                    }
                ]
            },
        ),
        (
            "tavily",
            {
                "instances": [
                    {
                        "name": "search",
                        "interface": "web",
                        "endpoint": "search",
                        "enabled": False,
                        "private-marker": {},
                    }
                ]
            },
        ),
        (
            "tavily",
            {
                "instances": [
                    {
                        "name": "search",
                        "interface": "web",
                        "endpoint": "search",
                        "enabled": False,
                        "extra_body": [],
                    }
                ]
            },
        ),
        (
            "tavily",
            {
                "instances": [
                    {
                        "name": "search",
                        "interface": "web",
                        "endpoint": "search",
                        "enabled": False,
                        "extra_body": {"query": "private-marker"},
                    }
                ]
            },
        ),
        (
            "tavily",
            {
                "instances": [
                    {
                        "name": "extract",
                        "interface": "fetch",
                        "endpoint": "extract",
                        "enabled": False,
                        "extra_body": {"url": "private-marker"},
                    }
                ]
            },
        ),
        (
            "tavily",
            {
                "instances": [
                    {
                        "name": "search",
                        "interface": "web",
                        "endpoint": "search",
                        "enabled": False,
                        "extra_body": {"private-marker": date(2026, 1, 2)},
                    }
                ]
            },
        ),
    ],
)
def test_web_scope_and_shape_fail_safely(name: str, table: dict[str, object]) -> None:
    with pytest.raises(ConfigFailure) as caught:
        resolve_with_postprocessor({"providers": {name: table}}, {})
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert "private-marker" not in repr(caught.value)


def _custom_web(policy: OperationPolicy | None) -> ProviderDefinition:
    binding = builtin_definitions()["tavily"].endpoints["search"].bindings["web"]
    endpoint = EndpointDefinition.single("web", replace(binding, policy=policy))
    return ProviderDefinition(
        "custom",
        {"search": endpoint},
        allowed_config_keys=frozenset(),
        required_config_keys=frozenset(),
    )


@pytest.mark.parametrize(("key", "suffix"), [("search", ".search"), ("private-marker", "")])
def test_native_instance_only_identifies_known_misplaced_fields(key: str, suffix: str) -> None:
    with pytest.raises(ConfigFailure) as caught:
        native(
            "tavily",
            "search",
            name="search",
            interface="web",
            enabled=False,
            **{key: "private-value"},
        )
    assert caught.value.message == (
        f"providers.tavily.instances[0]{suffix} is not supported"
        if suffix
        else "providers.tavily.instances[0] contains an unknown config key"
    )


def test_no_policy_and_unregistered_disabled_providers() -> None:
    registry = {"custom": _custom_web(None)}
    group = connect({"providers": {"custom": {}}}, {}, catalog=registry)
    assert not group[0].instances
    with pytest.raises(ConfigFailure, match=r"custom.instances\[0\].extra_body"):
        resolve_with_postprocessor(
            {
                "providers": {
                    "custom": {
                        "instances": [
                            {
                                "name": "search",
                                "interface": "web",
                                "endpoint": "search",
                                "enabled": False,
                                "extra_body": {},
                            }
                        ]
                    }
                }
            },
            {},
            catalog=registry,
        )
    tables: tuple[dict[str, object], ...] = (
        {},
        {
            "instances": [
                {
                    "name": "search",
                    "interface": "web",
                    "endpoint": "search",
                    "enabled": False,
                    "extra_body": {},
                }
            ]
        },
    )
    for table in tables:
        with pytest.raises(
            ConfigFailure, match=r'^providers\[0\] must be a known provider or type "llm"$'
        ):
            resolve_with_postprocessor({"providers": {"unknown": table}}, {}, catalog=registry)


@pytest.mark.parametrize("extra", [{}, {"extra_body": {}}])
def test_enabled_academic_search_requires_configured_default(extra: dict[str, object]) -> None:
    policy = OperationPolicy(required_defaults=("difficulty",))
    binding = builtin_definitions()["arxiv"].endpoints["query"].bindings["academic"]
    endpoint = EndpointDefinition.single("academic", replace(binding, policy=policy))
    registry = {
        "custom": ProviderDefinition(
            "custom", {"query": endpoint}, authentication="none", required_config_keys=frozenset()
        )
    }
    disabled = {
        "providers": {
            "custom": {
                "instances": [
                    {
                        "name": "query",
                        "interface": "academic",
                        "endpoint": "query",
                        "enabled": False,
                        **extra,
                    }
                ]
            }
        }
    }
    assert not connect(disabled, {}, catalog=registry)[0].active
    active = {
        "instances": [
            {
                "name": "query",
                "interface": "academic",
                "endpoint": "query",
                "enabled": True,
                **extra,
            }
        ],
        "credentials": [{}],
    }
    with pytest.raises(
        ConfigFailure, match=r"providers\.custom\.instances\[0\]\.extra_body\.difficulty"
    ) as caught:
        resolve_with_postprocessor({"providers": {"custom": active}}, {}, catalog=registry)
    assert caught.value.code is ErrorCode.CONFIG_ERROR


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize(
    "fields",
    [
        {"difficulty": True},
        {"difficulty": 0},
        {"difficulty": 11},
        {"difficulty": 5, "prioritize": "recent"},
        {"difficulty": 5, "published_before": "2025-02-29"},
        {"difficulty": 5, "published_after": "2025-03-01", "published_before": "2025-02-28"},
        {"difficulty": 5, "keywords": []},
    ],
)
def test_invalid_discovery_settings_fail_before_activation(
    fields: dict[str, object], enabled: bool
) -> None:
    table = {
        "instances": [
            {
                "name": "discover_papers",
                "interface": "academic",
                "endpoint": "discover_papers",
                "enabled": enabled,
                "extra_body": fields,
            }
        ]
    }
    with pytest.raises(ConfigFailure, match=r"providers\.alphaxiv\.instances\[0\]\.extra_body"):
        resolve_with_postprocessor(
            {"providers": {"alphaxiv": table}},
            {},
        )


@pytest.mark.parametrize(
    "name, table",
    [
        (
            "alphaxiv",
            {
                "instances": [
                    {
                        "name": "discover_papers",
                        "endpoint": "discover_papers",
                        "enabled": True,
                        "interface": "web",
                    }
                ]
            },
        ),
        (
            "alphaxiv",
            {
                "instances": [
                    {
                        "name": "get_paper_content",
                        "interface": "fetch",
                        "endpoint": "get_paper_content",
                        "enabled": False,
                        "extra_body": {"fullText": True},
                    }
                ]
            },
        ),
        (
            "epochal",
            {
                "instances": [
                    {
                        "name": "fetch",
                        "interface": "fetch",
                        "endpoint": "fetch",
                        "enabled": False,
                        "extra_body": {"max_characters": False},
                    }
                ]
            },
        ),
        (
            "epochal",
            {
                "instances": [
                    {
                        "name": "search",
                        "interface": "web",
                        "endpoint": "search",
                        "enabled": False,
                        "extra_body": {"include_text": False},
                    }
                ]
            },
        ),
        (
            "epochal",
            {
                "instances": [
                    {
                        "name": "search",
                        "interface": "web",
                        "endpoint": "search",
                        "enabled": False,
                        "extra_body": {"num_results": 21},
                    }
                ]
            },
        ),
    ],
)
def test_new_web_settings_validate_before_credentials(name: str, table: dict[str, object]) -> None:
    with pytest.raises(ConfigFailure) as caught:
        resolve_with_postprocessor({"providers": {name: table}}, {})
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert name in caught.value.message


@pytest.mark.parametrize(
    "name, operation",
    [("alphaxiv", "search"), ("alphaxiv", "fetch"), ("epochal", "search"), ("epochal", "fetch")],
)
def test_new_providers_require_https_for_every_active_credential(name: str, operation: str) -> None:
    env = {"TEST_KEY": "private-marker"}
    first = {"api_key_env": "TEST_KEY", "api_url": "https://custom.test/prefix"}
    second = {**first, "api_url": "http://other.test/private-marker"}
    members = [first, second]

    def resolve() -> None:
        if name == "alphaxiv" and operation == "search":
            academic = {
                "instances": [
                    {
                        "name": "discover_papers",
                        "interface": "academic",
                        "endpoint": "discover_papers",
                        "enabled": True,
                        "extra_body": {"difficulty": 3},
                    }
                ],
                "credentials": members,
            }
            resolve_with_postprocessor(
                {"providers": {name: academic}},
                env,
            )
        else:
            web = {
                "instances": [
                    {
                        "name": operation,
                        "endpoint": "get_paper_content" if name == "alphaxiv" else operation,
                        "interface": "fetch" if operation == "fetch" else "web",
                        "enabled": True,
                    }
                ],
                "credentials": members,
            }
            resolve_with_postprocessor({"providers": {name: web}}, env)

    with pytest.raises(ConfigFailure, match=r"credentials\[1\].*HTTPS") as caught:
        resolve()
    assert "private-marker" not in repr(caught.value)
    second["api_url"] = "https://other.test/custom"
    resolve()


def test_academic_and_oa_keep_native_fields_out_of_credentials() -> None:
    policy = OperationPolicy(protected=(("core",),))
    definitions = builtin_definitions()
    search = definitions["arxiv"].endpoints["query"].bindings["academic"]
    resolve = definitions["unpaywall"].endpoints["doi"].bindings["resolve"]
    academic = EndpointDefinition.single("academic", replace(search, policy=policy))
    oa = EndpointDefinition.single("resolve", replace(resolve, policy=policy))
    custom = ProviderDefinition(
        "custom",
        {"query": academic, "doi": oa},
        authentication="none",
        required_config_keys=frozenset(),
    )
    values = {"limit": 5, "filter": ["private-marker"]}
    table = {
        "credentials": [{}],
        "instances": [
            {
                "name": "query",
                "interface": "academic",
                "endpoint": "query",
                "enabled": True,
                "extra_body": values,
            },
            {
                "name": "doi",
                "interface": "resolve",
                "endpoint": "doi",
                "enabled": True,
                "extra_body": values,
            },
        ],
    }
    data = {"providers": {"custom": table}}
    source, _ = resolve_with_postprocessor(data, {}, catalog={"custom": custom}).providers
    assert [(item.interface, item.defaults) for item in source.instances] == [
        ("academic", values),
        ("resolve", values),
    ]
    assert source.http_credentials[0].options == {}
    assert "private-marker" not in repr(source)
    with pytest.raises(
        ConfigFailure,
        match=r"providers.custom.instances\[1\].endpoint must be one of query",
    ):
        resolve_with_postprocessor(
            data, {}, catalog={"custom": replace(custom, endpoints={"query": academic})}
        )
    with pytest.raises(ConfigFailure, match=r"instances\[0\].extra_body"):
        resolve_with_postprocessor(
            {
                "providers": {
                    "custom": {
                        "instances": [
                            {
                                "name": "doi",
                                "interface": "resolve",
                                "endpoint": "doi",
                                "enabled": False,
                                "extra_body": {"core": "x"},
                            }
                        ]
                    }
                }
            },
            {},
            catalog={"custom": replace(custom, endpoints={"doi": oa})},
        )


@pytest.mark.parametrize(
    "bad_toml",
    [b"private-marker = [\xff", b"x = { private-marker = 1, private-marker = 2 }"],
)
async def test_toml_errors_do_not_retain_source(tmp_path: Path, bad_toml: bytes) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    paths.config_file.write_bytes(bad_toml)
    with pytest.raises(ConfigFailure) as caught:
        load_toml(paths.config_file)
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert "private-marker" not in repr(caught.value)
    assert caught.value.__context__ is None
    report = await run_doctor(paths, environ={})
    assert report.exit_code == 1
    assert "private-marker" not in repr(report)
    assert any("directory is creatable" in check.message for check in report.checks)


def test_parallel_legacy_mode_names_the_new_path() -> None:
    with pytest.raises(ConfigFailure) as caught:
        resolve_with_postprocessor({"providers": {"parallel": {"mode": "private-marker"}}}, {})
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert caught.value.message == (
        "providers.parallel.mode was removed. "
        "Move it to providers.parallel.instances[].extra_body.mode in "
        '[[providers.parallel.instances]] with endpoint = "search".'
    )


def test_migrations_precede_other_errors_even_when_disabled() -> None:
    policy = OperationPolicy(removed_config_keys={"legacy": "settings.new"})
    registry = {"custom": _custom_web(policy)}
    table = {"other": 1, "legacy": "private-marker", "extra_body": {"unsupported": {}}}
    with pytest.raises(ConfigFailure) as caught:
        resolve_with_postprocessor({"providers": {"custom": table}}, {}, catalog=registry)
    assert caught.value.message == (
        "providers.custom.legacy was removed. "
        "Move it to providers.custom.instances[].extra_body.settings.new "
        'in [[providers.custom.instances]] with endpoint = "search".'
    )


def test_registered_policy_cannot_expand_capabilities() -> None:
    registry = {"custom": _custom_web(OperationPolicy())}
    with pytest.raises(ConfigFailure, match=r"custom.instances\[0\].interface must be one of web"):
        resolve_with_postprocessor(
            {
                "providers": {
                    "custom": {
                        "instances": [
                            {
                                "name": "search",
                                "endpoint": "search",
                                "enabled": False,
                                "interface": "fetch",
                                "extra_body": {},
                            }
                        ]
                    }
                }
            },
            {},
            catalog=registry,
        )


def test_query_defaults_cannot_override_another_members_endpoint() -> None:
    config = {
        "instances": [
            {
                "name": "search",
                "interface": "web",
                "endpoint": "search",
                "enabled": True,
                "extra_body": {"tenant": "private-value"},
            }
        ],
        "credentials": [
            {
                "api_key_env": "A",
                "search_api_url": "https://a.test/search",
                "fetch_api_url": "https://a.test/fetch",
            },
            {
                "api_key_env": "B",
                "search_api_url": "https://b.test/search?ten%61nt=bound",
                "fetch_api_url": "https://b.test/fetch",
            },
        ],
    }
    with pytest.raises(
        ConfigFailure, match=r"providers.tinyfish.instances\[0\].extra_body"
    ) as error:
        resolve_with_postprocessor({"providers": {"tinyfish": config}}, {"A": "a", "B": "b"})
    assert "tenant" not in str(error.value)
    assert "private-value" not in str(error.value)
    assert "bound" not in str(error.value)


@pytest.mark.parametrize(
    ("name", "operation", "fields"),
    [
        ("brave", "web_search", {"tenant": 1}),
        ("scrape_do", "scrape", {"tenant": 1}),
        ("zhihu", "global_search", {"tenant": 1}),
        ("zhihu", "zhihu_search", {"tenant": 1}),
        ("keenable", "fetch", {"tenant": 1}),
    ],
)
def test_query_protection_is_scoped_to_the_wire_destination(
    name: str, operation: str, fields: NativeOptions
) -> None:
    entry = {
        "instances": [
            {
                "name": operation,
                "endpoint": operation,
                "interface": "fetch" if operation in {"fetch", "scrape"} else "web",
                "enabled": True,
                "extra_body": fields,
            }
        ],
        "credentials": [{"api_url": "https://a.test/root?tenant=one", "api_key_env": "A"}],
    }
    with pytest.raises(ConfigFailure, match=rf"providers.{name}.instances\[0\].extra_body"):
        resolve_with_postprocessor({"providers": {name: entry}}, {"A": "test"})


def test_oversized_query_defaults_are_configuration_errors() -> None:
    data = {
        "providers": {
            "brave": {
                "instances": [
                    {
                        "name": "web_search",
                        "interface": "web",
                        "endpoint": "web_search",
                        "enabled": False,
                        "extra_body": {"filter": "雪" * 7300},
                    }
                ]
            }
        }
    }
    with pytest.raises(ConfigFailure, match=r"providers.brave.instances\[0\].extra_body"):
        resolve_with_postprocessor(data, {})


def test_academic_and_oa_defaults_respect_endpoint_queries() -> None:
    endpoint = {"api_url": "https://a.test/root?tenant=one"}
    settings = {
        "instances": [
            {
                "name": "query",
                "interface": "academic",
                "endpoint": "query",
                "enabled": True,
                "extra_body": {"tenant": 1},
            }
        ],
        "credentials": [endpoint],
    }
    with pytest.raises(ConfigFailure, match=r"providers.arxiv.instances\[0\].extra_body"):
        resolve_with_postprocessor(
            {"providers": {"arxiv": settings}},
            {},
        )
    resolver = {
        "instances": [
            {
                "name": "doi",
                "interface": "resolve",
                "endpoint": "doi",
                "enabled": True,
                "extra_body": {"tenant": 1},
            }
        ],
        "credentials": [{**endpoint, "contact_email_env": "CONTACT"}],
    }
    with pytest.raises(ConfigFailure, match=r"providers.unpaywall.instances\[0\].extra_body"):
        connect(
            {"providers": {"unpaywall": resolver}},
            {"CONTACT": "someone@example.test"},
        )


def test_validate_options_against_all_eligible_credential_transports() -> None:
    seen: list[str] = []

    def validate(fields: NativeOptions, kind: str) -> None:
        seen.append(kind)
        if kind == "guest" and "feature" in fields:
            raise OptionError("Unsupported feature")

    registry = {
        "custom": replace(
            _custom_web(OperationPolicy(validate_transport=validate)),
            authentication="optional",
            transport_kind=lambda settings, authenticated: "paid" if authenticated else "guest",
        )
    }
    table = {
        "instances": [
            {
                "name": "search",
                "interface": "web",
                "endpoint": "search",
                "enabled": True,
                "extra_body": {"feature": "private-marker"},
            }
        ],
        "credentials": [{"api_key_env": "KEY"}, {}],
    }
    with pytest.raises(ConfigFailure, match=r"providers.custom.instances\[0\].extra_body"):
        resolve_with_postprocessor({"providers": {"custom": table}}, {"KEY": "k"}, catalog=registry)
    assert seen == ["paid", "guest"]


_ZENROWS_CONFIG = """\
[providers.chat]
type = "llm"
credentials = [{{ api_url = "https://chat.test", api_key_env = "KEY" }}]
[[providers.chat.instances]]
name = "processing"
protocol = "openai"
endpoint = "chat_completions"
interface = "processing"
enabled = true
model = "test"
[fetch_llm]
providers = [{{ provider = "chat", instance = "processing" }}]
[[providers.zenrows.credentials]]
api_url = "https://first.test"
api_key_env = "KEY"
[[providers.zenrows.credentials]]
api_url = "https://second.test?tenant=private-marker&{query}"
api_key_env = "KEY"
[[providers.zenrows.instances]]
endpoint = "fetch"
name = "web"
interface = "web"
enabled = true
[providers.zenrows.instances.extra_body]
{web}
[[providers.zenrows.instances]]
endpoint = "fetch"
name = "fetch"
interface = "fetch"
enabled = true
[providers.zenrows.instances.extra_body]
{fetch}
"""


@pytest.mark.parametrize(
    "query", ["mode=auto&js_render=", "premium_proxy&mo%64e=auto", "mode=bad&mode=auto", "mode"]
)
def test_zenrows_invalid_fixed_query_needs_no_native_fields(query: str) -> None:
    source = _ZENROWS_CONFIG.format(query=query, web="", fetch="")
    with pytest.raises(ConfigFailure) as invalid:
        resolve_config(tomllib.loads(source), builtin_definitions(), {"KEY": "synthetic"})
    assert invalid.value.message == (
        "Invalid provider options at providers.zenrows.instances[0].extra_body "
        "for providers.zenrows.credentials[1]"
    )


@pytest.mark.parametrize(
    ("source", "path"),
    [
        (
            '[[providers.tavily.instances]]\nname="web"\ninterface="web"\n'
            'endpoint="search"\nextra_body.query = "private-marker"\n',
            "providers.tavily.instances[0].extra_body",
        ),
        *[
            (
                _ZENROWS_CONFIG.format(
                    query=query,
                    web=fields if index == 0 else "",
                    fetch=fields if index == 1 else "",
                ),
                f"providers.zenrows.instances[{index}].extra_body",
            )
            for index in (0, 1)
            for query, fields in (
                ("js%5Frender=false", 'mode = "auto"'),
                ("mo%64e=auto", "premium_proxy = false"),
                ("premium_proxy=", "premium_proxy = true"),
            )
        ],
    ],
    ids=[
        "tavily",
        "search-auto",
        "search-manual",
        "search-bound",
        "fetch-auto",
        "fetch-manual",
        "fetch-bound",
    ],
)
async def test_invalid_defaults_stop_doctor_and_start_before_assembly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, path: str
) -> None:
    paths = RuntimePaths.from_home(tmp_path)
    paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    paths.config_file.write_text(source)
    environ = {"KEY": "synthetic"}
    with pytest.raises(ConfigFailure) as invalid:
        resolve_config(tomllib.loads(source), builtin_definitions(), environ)
    suffix = " for providers.zenrows.credentials[1]" if "zenrows" in path else ""
    assert invalid.value.message == f"Invalid provider options at {path}{suffix}"
    assert "private-marker" not in repr(invalid.value.__context__)

    def unexpected_build(*args: object, **kwargs: object) -> None:
        pytest.fail("Runtime assembly must not start")

    monkeypatch.setattr(Runtime, "build", unexpected_build)
    doctor = await run_doctor(paths, environ=environ)
    assert doctor.exit_code == 1
    assert path in doctor.checks[0].message
    assert "private-marker" not in repr(doctor)
    assert any("directory is creatable" in check.message for check in doctor.checks)
    with pytest.raises(ConfigFailure) as startup:
        await ForegroundDaemon(paths, environ=environ).start()
    assert startup.value.message == invalid.value.message
    assert not paths.socket_file.exists()


@pytest.mark.parametrize(
    ("name", "search", "fetch", "first", "second", "extra", "kinds"),
    [
        (
            "youcom",
            "search",
            "contents",
            {"api_key_env": "A"},
            {"api_url": "https://api.you.com/mcp/free"},
            {"mcp-method": "PRIVATE"},
            ("rest", "free_mcp"),
        ),
        (
            "deepseek",
            "search",
            "fetch",
            {"api_url": "https://direct.test", "api_key_env": "A"},
            {"api_url": "https://ai-gateway.vercel.sh", "api_key_env": "B"},
            {"custom": "PRIVATE"},
            ("native", "vercel"),
        ),
        (
            "zenrows",
            "fetch",
            "fetch",
            {"api_url": "https://direct.test", "api_key_env": "A"},
            {"api_url": "https://second.test?mode=auto", "api_key_env": "B"},
            {"js_render": True},
            ("plain", "automatic"),
        ),
    ],
)
def test_instance_transports_stay_indexed_by_member(
    name: str,
    search: str,
    fetch: str,
    first: dict[str, str],
    second: dict[str, str],
    extra: NativeOptions,
    kinds: tuple[str, ...],
) -> None:
    from tests.support.instance_config import connect

    fetch_row: NativeOptions = {
        "endpoint": fetch,
        "name": "body",
        "interface": "fetch",
        "enabled": True,
    }
    rows: dict[str, list[NativeOptions]] = {
        "instances": [{"endpoint": search, "interface": "web", "name": "query", "enabled": True}]
    }
    rows["instances"].append(fetch_row)
    data = {"providers": {name: {**rows, "credentials": [first, second]}}}
    env = {"A": "PRIVATE", "B": "PRIVATE2"}
    (provider,) = connect(data, env)
    assert provider.transport_kinds == kinds
    assert len(provider.credentials) == 2
    fetch_row["extra_body"] = extra
    with pytest.raises(ConfigFailure) as failure:
        connect(data, env)
    assert "instances[1].extra_body" in failure.value.message
    assert "credentials[1]" in failure.value.message
    assert "PRIVATE" not in failure.value.message
    assert failure.value.__context__ is None


def test_instance_query_keys_reserve_all_search_members_but_no_fetch_fields() -> None:
    from tests.support.instance_config import connect

    members = [
        {
            "api_key_env": "A",
            "search_api_url": f"https://one.test?{query}",
            "fetch_api_url": "https://fetch.test?other=sensitive",
        }
        for query in ("region=", "ten%61nt=sensitive")
    ]
    table = {
        "instances": [
            {"interface": "web", "endpoint": "search", "name": "a", "enabled": True},
            {"interface": "web", "endpoint": "search", "name": "b", "enabled": True},
        ],
        "credentials": members,
    }
    (provider,) = connect({"providers": {"tinyfish": table}}, {"A": "PRIVATE"})
    for instance in provider.instances:
        policy = instance.policy
        assert policy is not None and policy.endpoint_query_keys == {"region", "tenant"}
        for key in ("region", "tenant"):
            with pytest.raises(OptionError):
                prepare_options(policy, {}, {key: "override"})
        assert prepare_options(policy, {}, {"other": True}).values == {"other": True}
    assert "sensitive" not in repr(provider) and "PRIVATE" not in repr(provider)


def test_instance_resolver_validates_defaults_with_each_contact() -> None:
    from tests.support.instance_config import connect

    table = {
        "instances": [
            {
                "name": "doi",
                "interface": "resolve",
                "endpoint": "doi",
                "enabled": True,
                "extra_body": {"custom": "value"},
            }
        ],
        "credentials": [{"contact_email_env": "A"}, {"contact_email_env": "B"}],
    }
    data = {"providers": {"unpaywall": table}}
    env = {"A": "a@example.test", "B": "b@example.test"}
    (provider,) = connect(data, env)
    assert [c.contact_email.reveal() for c in provider.http_credentials if c.contact_email] == [
        env["A"],
        env["B"],
    ]
    env["B"] = "PRIVATE" * 10_000
    with pytest.raises(ConfigFailure) as failure:
        connect(data, env)
    assert "providers.unpaywall.instances[0].extra_body" in failure.value.message
    assert "credentials[1]" in failure.value.message
    assert "PRIVATE" not in failure.value.message
    assert failure.value.__context__ is None


@pytest.mark.parametrize("enabled", [True, False])
def test_member_query_conflicts_keep_both_source_paths(enabled: bool) -> None:
    from agent_search_gateway.config.resolve import collect_config
    from tests.support.instance_config import EXAMPLE_ENV, EXAMPLE_TOML

    data = tomllib.loads(EXAMPLE_TOML)
    row = {
        "interface": "web",
        "endpoint": "search",
        "extra_body": {"tenant": "PRIVATE"},
        "enabled": enabled,
    }
    url = "https://one.test/?ten%61nt=PRIVATE"
    member = {"search_api_url": url, "fetch_api_url": "https://two.test"}
    data["providers"]["tinyfish"] = {
        "instances": [dict(row, name="a"), dict(row, name="b")],
        "credentials": [
            False,
            {**member, "api_key_env": "MISSING"},
            {**member, "api_key_env": "TAVILY_KEY"},
        ],
    }
    result = collect_config(data, builtin_definitions(), EXAMPLE_ENV)
    members = "providers.tinyfish.credentials"
    expected = [(f"{members}[0]", None)]
    if enabled:
        expected.append((f"{members}[1].api_key_env", None))
    assert [(i.path, i.related) for i in result.issues] == [
        *expected,
        *[
            (f"providers.tinyfish.instances[{i}].extra_body", f"{members}[{j}]")
            for i in (0, 1)
            for j in (1, 2)
        ],
    ]
    assert result.config is None and "PRIVATE" not in repr(result)
