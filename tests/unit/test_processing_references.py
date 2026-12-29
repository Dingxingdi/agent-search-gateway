import tomllib
from dataclasses import FrozenInstanceError, replace
from pathlib import Path

import pytest

from agent_search_gateway.config.declarations import parse_declarations
from agent_search_gateway.config.loader import load_toml
from agent_search_gateway.config.references import resolve_processing_pools
from agent_search_gateway.config.resolve import ResolvedConfig, collect_config, resolve_config
from agent_search_gateway.contracts.instances import PUBLIC_INTERFACES, InstanceKey
from agent_search_gateway.errors import ConfigFailure, ErrorCode
from agent_search_gateway.providers.native.registry import builtin_definitions
from tests.support.instance_config import PROCESSOR_TOML, PUBLIC_POOL_TOML

STAGES = ("judge", "safety", "content_clean", "focus_summary")
ENV = {"POST_KEY": "test-post", "CONTACT": "reader@example.org"}
A = InstanceKey("local", "A")
WEB_ONLY_TOML = """
    [providers.tavily]
    credentials = [{api_key_env="POST_KEY", api_url="https://search.test"}]
    instances = [{name="search", interface="web", endpoint="search"}]
"""


def resolve(source: str) -> ResolvedConfig:
    return resolve_config(tomllib.loads(source), builtin_definitions(), ENV)


def test_processing_reference_can_only_reach_enabled_llm_row() -> None:
    row = {"name": "A", "interface": "processing", "protocol": "openai", "endpoint": "responses"}
    enabled = {**row, "model": "judge"}
    disabled = {**row, "protocol": "anthropic", "endpoint": "messages", "enabled": False}
    ref = {"provider": "local", "instance": "A"}
    stages = {stage: {"providers": [ref]} for stage in STAGES}
    data = {
        "providers": {
            "local": {"type": "llm", "instances": [enabled]},
            "other": {"type": "llm", "instances": [disabled]},
        },
        "fetch_llm": stages,
    }
    declarations = parse_declarations(data, builtin_definitions())
    pools = resolve_processing_pools(data, declarations)
    assert not pools.public_pool.keys
    for stage in STAGES:
        assert getattr(pools, stage).keys == (A,)

    stages["safety"] = {"providers": [{"provider": "other", "instance": "A"}]}
    with pytest.raises(ConfigFailure) as failure:
        resolve_processing_pools(data, declarations)
    assert "fetch_llm.safety.providers[0]" in failure.value.message


def test_model_requirement_follows_duplicate_checks_across_providers() -> None:
    row = {"name": "A", "interface": "processing", "protocol": "openai", "endpoint": "responses"}
    page = {"name": "page", "interface": "fetch"}
    pages = [page, page.copy()]
    data = {
        "providers": {
            "local": {"type": "llm", "instances": [row]},
            "antigravity": {"credentials": [{}], "instances": pages},
        }
    }
    with pytest.raises(ConfigFailure) as duplicate:
        parse_declarations(data, builtin_definitions())
    assert "providers.antigravity.instances[1] duplicates" in duplicate.value.message
    assert "providers.antigravity.instances[0]" in duplicate.value.message

    pages.pop()
    with pytest.raises(ConfigFailure) as missing:
        parse_declarations(data, builtin_definitions())
    assert "providers.local.instances[0].model" in missing.value.message


@pytest.mark.parametrize(
    ("provider", "settings", "fields", "required", "value"),
    [
        ("linkup", {}, {"endpoint": "search", "interface": "web"}, "depth", "standard"),
        (
            "local",
            {"type": "llm"},
            {
                "protocol": "anthropic",
                "endpoint": "messages",
                "interface": "processing",
                "model": "m",
            },
            "max_tokens",
            128,
        ),
    ],
)
def test_required_defaults_are_scoped_to_the_enabled_row(
    provider: str,
    settings: dict[str, object],
    fields: dict[str, object],
    required: str,
    value: object,
) -> None:
    first = {**fields, "name": "complete", "extra_body": {required: value}}
    second = {**fields, "name": "other", "enabled": False}
    data = {"providers": {provider: {**settings, "instances": [first, second]}}}
    catalog = builtin_definitions()
    (declaration,) = parse_declarations(data, catalog)
    assert declaration.instances[1].defaults == {}

    del second["enabled"]
    with pytest.raises(ConfigFailure) as failure:
        parse_declarations(data, catalog)
    assert f"providers.{provider}.instances[1].extra_body.{required}" in failure.value.message


def test_only_one_explicit_resolver_can_be_active_across_providers() -> None:
    catalog = builtin_definitions()
    definitions = {**catalog, "other": replace(catalog["unpaywall"], name="other")}
    row = {"name": "oa", "interface": "resolve", "endpoint": "doi"}
    second = {**row, "enabled": False}
    data = {
        "providers": {
            "unpaywall": {"instances": [row]},
            "other": {"instances": [second]},
        }
    }
    first, other = parse_declarations(data, definitions)
    assert first.active and not other.active

    del second["enabled"]
    with pytest.raises(ConfigFailure) as failure:
        parse_declarations(data, definitions)
    assert "providers.unpaywall.instances[0]" in failure.value.message
    assert "providers.other.instances[0]" in failure.value.message


@pytest.mark.parametrize("stage", STAGES)
def test_explicit_stage_pools_need_coverage_without_public_refs(stage: str) -> None:
    row = {"protocol": "openai", "endpoint": "responses", "model": "m"}
    rows = [{**row, "name": name, "interface": "processing"} for name in STAGES]
    rows.append({**row, "name": "page", "interface": "fetch"})
    stages = {name: {"providers": [{"provider": "local", "instance": name}]} for name in STAGES}
    data = {
        "providers": {"local": {"type": "llm", "instances": rows}},
        "fetch_llm": stages,
    }
    declarations = parse_declarations(data, builtin_definitions())
    pools = resolve_processing_pools(data, declarations)
    assert getattr(pools, stage).keys == (InstanceKey("local", stage),)

    entries = stages[stage]["providers"]
    entries.clear()
    with pytest.raises(ConfigFailure) as empty:
        resolve_processing_pools(data, declarations)
    assert f"fetch_llm.{stage}.providers" in empty.value.message

    entries.append({"provider": "local", "instance": "page"})
    with pytest.raises(ConfigFailure) as wrong:
        resolve_processing_pools(data, declarations)
    assert f"fetch_llm.{stage}.providers[0]" in wrong.value.message


def test_two_processing_instances_of_one_model_are_distinct_references() -> None:
    result = resolve(
        PROCESSOR_TOML
        + WEB_ONLY_TOML
        + """
        [[providers.local.instances]]
        protocol = "openai"
        endpoint = "responses"
        name = "B"
        interface = "processing"
        model = "same"
        enabled = true

        [fetch_llm]
        providers = [{provider = "local", instance = "B"}, {provider = "local", instance = "A"}]
        [fetch_llm.judge]
        providers = [{provider = "local", instance = "A"}]
    """
    )
    provider, _ = result.providers
    assert provider.active
    assert all(item.interface not in PUBLIC_INTERFACES for item in provider.instances)
    assert result.fetch_llm.public_pool.keys == (InstanceKey("local", "B"), A)
    assert result.fetch_llm.judge.keys == (A,)


@pytest.mark.parametrize("stage", STAGES)
@pytest.mark.parametrize("public", [False, True])
@pytest.mark.parametrize("dedicated", [False, True])
def test_every_stage_needs_effective_candidates(stage: str, public: bool, dedicated: bool) -> None:
    source = PROCESSOR_TOML + WEB_ONLY_TOML + (PUBLIC_POOL_TOML if public else "")
    for name in STAGES:
        if name != stage or dedicated:
            source += f"""
                [fetch_llm.{name}]
                provider_strategy = "fill_first"
                providers = [{{provider = "local", instance = "A"}}]
            """
    if not (public or dedicated):
        with pytest.raises(ConfigFailure) as failure:
            resolve(source)
        assert f"fetch_llm.{stage}.providers" in failure.value.message
        return
    pools = resolve(source).fetch_llm
    assert pools.public_pool.keys == ((A,) if public else ())
    assert pools.public_pool.provider_strategy == "round_robin"
    pool = getattr(pools, stage)
    assert pool.keys == ((A,) if dedicated else ())
    assert pool.provider_strategy == ("fill_first" if dedicated else "round_robin")


@pytest.mark.parametrize("path", ["fetch_llm", *(f"fetch_llm.{s}" for s in STAGES)])
def test_same_key_cannot_appear_twice_in_one_pool(path: str) -> None:
    source = PROCESSOR_TOML + WEB_ONLY_TOML + (PUBLIC_POOL_TOML if path != "fetch_llm" else "")
    with pytest.raises(ConfigFailure) as failure:
        resolve(
            source
            + f"""
            [{path}]
            providers = [
                {{provider = "local", instance = "A"}},
                {{provider = "local", instance = "A"}},
            ]
        """
        )
    assert f"{path}.providers[0]" in failure.value.message
    assert f"{path}.providers[1]" in failure.value.message


@pytest.mark.parametrize(
    "entry",
    [
        '"PRIVATE"',
        "{}",
        '{provider = "local"}',
        '{instance = "A"}',
        '{provider = "local", instance = 1}',
        '{provider = "local", instance = " A "}',
        '{provider = "PRIVATE", instance = "A"}',
        '{provider = "local", instance = "a"}',
        '{provider = "local", instance = "off"}',
        '{provider = "local", instance = "web"}',
        '{provider = "antigravity", instance = "A"}',
        '{provider = "tavily", instance = "A"}',
        '{provider = "local", instance = "A", PRIVATE = true}',
    ],
)
def test_bad_stage_references_never_fall_back_to_public(entry: str) -> None:
    source = (
        PROCESSOR_TOML
        + PUBLIC_POOL_TOML
        + """
        [[providers.local.instances]]
        protocol = "openai"
        endpoint = "responses"
        enabled = false
        interface = "processing"
        name = "off"
        [[providers.local.instances]]
        name = "web"
        interface = "web"
        protocol = "openai"
        endpoint = "responses"
        enabled = true
        model = "same"
        [providers.antigravity]
        credentials = [{command = "agy"}]
        instances = [{name = "A", interface = "web", enabled = true}]
        [providers.tavily]
        credentials = [{api_key_env = "POST_KEY", api_url = "https://search.test"}]
        instances = [{name = "A", interface = "web", endpoint = "search", enabled = true}]
        [fetch_llm.safety]
    """
    )
    with pytest.raises(ConfigFailure) as failure:
        resolve(source + f"providers = [{entry}]")
    assert failure.value.code == ErrorCode.CONFIG_ERROR
    assert "fetch_llm.safety.providers[0]" in failure.value.message
    assert "PRIVATE" not in failure.value.message


@pytest.mark.parametrize(
    ("setting", "path"),
    [
        ('provider_strategy = "PRIVATE"', "fetch_llm.provider_strategy"),
        ("judge.provider_strategy = []", "fetch_llm.judge.provider_strategy"),
        ("safety = 3", "fetch_llm.safety"),
        ("focus_summary.providers = {}", "fetch_llm.focus_summary.providers"),
        ("content_clean.PRIVATE = false", "fetch_llm.content_clean"),
        ("judge.safety = {}", "fetch_llm.judge"),
        ("PRIVATE = {}", "fetch_llm"),
    ],
)
def test_invalid_pool_settings(setting: str, path: str) -> None:
    with pytest.raises(ConfigFailure) as failure:
        resolve(PROCESSOR_TOML + WEB_ONLY_TOML + PUBLIC_POOL_TOML + setting)
    assert path in failure.value.message
    assert "PRIVATE" not in failure.value.message


def test_two_enabled_resolvers_in_one_provider_fail_before_credentials() -> None:
    with pytest.raises(ConfigFailure) as failure:
        resolve(
            PROCESSOR_TOML
            + PUBLIC_POOL_TOML
            + """
            [[providers.unpaywall.instances]]
            name = "doi"
            interface = "resolve"
            endpoint = "doi"
            enabled = true
            [[providers.unpaywall.instances]]
            interface = "resolve"
            endpoint = "doi"
            name = "other"
            enabled = true
        """
        )
    assert "providers.unpaywall.instances[0]" in failure.value.message
    assert "providers.unpaywall.instances[1]" in failure.value.message


def test_internal_roles_alone_are_not_a_startable_gateway() -> None:
    with pytest.raises(ConfigFailure, match="at least one enabled.*web.*academic.*fetch"):
        resolve_config(tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML), builtin_definitions(), ENV)


RESOLVER_TOML = """
    [providers.unpaywall]
    credentials = [{contact_email_env = "CONTACT"}]
    instances = [{name = "doi", interface = "resolve", endpoint = "doi"}]
"""


@pytest.mark.parametrize(
    "source",
    [
        "[providers]",
        RESOLVER_TOML,
        PROCESSOR_TOML + PUBLIC_POOL_TOML + RESOLVER_TOML,
        WEB_ONLY_TOML.replace('name="search"', 'name="search", enabled=false'),
    ],
    ids=["empty", "resolve", "processing-and-resolve", "disabled"],
)
def test_public_capability_is_required_independently_of_pool_coverage(source: str) -> None:
    data = tomllib.loads(source)
    result = collect_config(data, builtin_definitions(), ENV)
    assert result.config is None
    expected = ["providers"]
    if "fetch_llm" not in data:
        expected.extend(f"fetch_llm.{stage}" for stage in STAGES)
    assert [issue.path for issue in result.issues] == expected
    with pytest.raises(ConfigFailure) as failure:
        resolve(source)
    assert failure.value.message == result.issues[0].message
    assert "at least one enabled" in failure.value.message


@pytest.mark.parametrize(
    ("source", "path"),
    [
        ("providers = false", "providers"),
        ("providers.tavily = false", "providers.tavily"),
        ("[providers.tavily]\ninstances = false", "providers.tavily.instances"),
        ("[providers.tavily]\ninstances = [1]", "providers.tavily.instances[0]"),
        (
            WEB_ONLY_TOML.replace('interface="web"', 'interface="bad"'),
            "providers.tavily.instances[0].interface",
        ),
        (
            WEB_ONLY_TOML.replace('name="search"', 'name="search", enabled=1'),
            "providers.tavily.instances[0].enabled",
        ),
        (
            WEB_ONLY_TOML.replace('endpoint="search"', 'endpoint="bad"'),
            "providers.tavily.instances[0].endpoint",
        ),
    ],
    ids=["providers", "provider", "instances", "row", "interface", "enabled", "endpoint"],
)
def test_unresolved_public_capability_keeps_only_the_declaration_error(
    source: str, path: str
) -> None:
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    if path == "providers":
        data.update(tomllib.loads(source))
    else:
        data["providers"].update(tomllib.loads(source)["providers"])
    result = collect_config(data, builtin_definitions(), ENV)
    assert result.config is None
    assert [issue.path for issue in result.issues] == [path]


@pytest.mark.parametrize("interface", ["web", "academic", "fetch"])
def test_one_enabled_public_interface_is_sufficient(interface: str) -> None:
    result = resolve(
        PROCESSOR_TOML
        + PUBLIC_POOL_TOML
        + f"""
        [[providers.local.instances]]
        name = "public"
        interface = "{interface}"
        model = "same"
        protocol = "openai"
        endpoint = "responses"
        """
    )
    (provider,) = result.providers
    assert provider.instances[1].interface == interface
    assert result.fetch_llm.public_pool.keys == (A,)


def test_public_configuration_preserves_settings_and_declaration_order() -> None:
    config = resolve(
        PROCESSOR_TOML
        + PUBLIC_POOL_TOML
        + """
        provider_strategy = "fill_first"
        [providers.unpaywall]
        credentials = [{contact_email_env = "CONTACT"}]
            instances = [
                {name = "doi", interface = "resolve", endpoint = "doi", enabled = true},
                {name = "off", interface = "resolve", endpoint = "doi", enabled = false},
            ]
        [retry]
        max_attempts = 7
        [input_limits]
        agent_prompt_bytes = 300
    """
        + WEB_ONLY_TOML
    )
    llm, resolver, web = config.providers
    assert web.name == "tavily" and web.active
    assert llm.name == "local" and llm.active
    assert resolver.name == "unpaywall" and resolver.active
    assert config.fetch_order == ()
    assert config.retry.max_attempts == 7
    assert config.input_limits.agent_prompt_bytes == 300
    assert config.input_limits.llm_request_body_bytes == 131072
    assert config.fetch_llm.public_pool.provider_strategy == "fill_first"
    assert config.fetch_llm.judge.provider_strategy == "round_robin"
    with pytest.raises(FrozenInstanceError):
        config.fetch_llm.public_pool.keys = ()  # type: ignore[misc]


@pytest.mark.parametrize(
    ("old", "fixed", "path", "hint"),
    [
        (
            "[providers.tavily.web]",
            "[[providers.tavily.instances]]\nname = 'web'\ninterface = 'web'\n"
            "endpoint = 'search'\nenabled = false",
            "providers.tavily.web",
            "search",
        ),
        (
            "[providers.arxiv.academic]",
            "[[providers.arxiv.instances]]\nname = 'paper'\n"
            "interface = 'academic'\nendpoint = 'query'\nenabled = false",
            "providers.arxiv.academic",
            "query",
        ),
        (
            "[providers.doubao.fetch]",
            "[[providers.doubao.instances]]\nname = 'fetch'\n"
            "interface = 'fetch'\nendpoint = 'fetch'\nenabled = false",
            "providers.doubao.fetch",
            "[[providers.doubao.instances]]",
        ),
        (
            "[providers.unpaywall.resolve]",
            "[[providers.unpaywall.instances]]\nname = 'doi'\n"
            "interface = 'resolve'\nendpoint = 'doi'\nenabled = false",
            "providers.unpaywall.resolve",
            "doi",
        ),
        (
            "[providers.local.web]",
            "[[providers.local.instances]]\nname = 'web'\ninterface = 'web'\n"
            "protocol = 'openai'\nendpoint = 'responses'\nenabled = false",
            "providers.local.web",
            "instances",
        ),
        (
            '[[providers.antigravity.credentials]]\ncommand = "agy"\n[providers.antigravity.web]',
            '[[providers.antigravity.credentials]]\ncommand = "agy"\n'
            '[[providers.antigravity.instances]]\nname = "web"\n'
            'interface = "web"\nenabled = false',
            "providers.antigravity.web",
            "instances",
        ),
        (
            "[[providers.zhihu.instances]]\nname = 'web'\ninterface = 'web'\n"
            "endpoint = 'zhihu_search'\nenabled = false\n"
            "extra_body = {global_search = {}}",
            "[[providers.zhihu.instances]]\nname = 'web'\ninterface = 'web'\n"
            "endpoint = 'global_search'\nenabled = false",
            "providers.zhihu.instances[0].extra_body.global_search",
            "[[providers.zhihu.instances]]",
        ),
        (
            '[fetch]\norder = ["jina"]',
            '[fetch]\norder = [{provider = "jina"}]',
            "fetch.order[0]",
            "instance",
        ),
        (
            '[[fetch_llm.judge.providers]]\nprovider = "local"\nmodel = "PRIVATE"',
            '[[fetch_llm.judge.providers]]\nprovider = "local"\ninstance = "A"',
            "fetch_llm.judge.providers[0].model",
            "processing",
        ),
        (
            '[fetch_llm.judge]\nextra_body = {secret = "PRIVATE"}',
            '[fetch_llm.judge]\nproviders = [{provider = "local", instance = "A"}]',
            "fetch_llm.judge.extra_body",
            "processing",
        ),
        (
            '[[fetch_llm.safety.providers]]\nprovider = "local"\ninstance = "A"\nextra_body = {}',
            '[fetch_llm.safety]\nproviders = [{provider = "local", instance = "A"}]',
            "fetch_llm.safety.providers[0].extra_body",
            "processing",
        ),
    ],
)
def test_removed_shapes_have_safe_corrections_without_rewriting_files(
    tmp_path: Path, old: str, fixed: str, path: str, hint: str
) -> None:
    config = tmp_path / "config.toml"
    base = (
        PROCESSOR_TOML
        + PUBLIC_POOL_TOML
        + """
        [[providers.local.instances]]
        name = "public"
        interface = "web"
        protocol = "openai"
        endpoint = "responses"
        model = "same"
    """
    )
    original = (base + old).encode()
    config.write_bytes(original)
    with pytest.raises(ConfigFailure) as failure:
        resolve_config(load_toml(config), builtin_definitions(), ENV)
    assert failure.value.code == ErrorCode.CONFIG_ERROR
    assert path in failure.value.message
    assert hint in failure.value.message
    assert "PRIVATE" not in failure.value.message
    assert config.read_bytes() == original
    resolve(base + fixed)


@pytest.mark.parametrize(
    ("setting", "path"),
    [
        ('provider = "PRIVATE"', "fetch_llm.provider"),
        ('model = "PRIVATE"', "fetch_llm.model"),
        ('providers = [{provider = "local", model = "PRIVATE"}]', "fetch_llm.providers[0].model"),
        (
            'providers = [{provider = "local", extra_body = {}}]',
            "fetch_llm.providers[0].extra_body",
        ),
    ],
)
def test_legacy_public_pool_fields_point_to_processing_instances(setting: str, path: str) -> None:
    with pytest.raises(ConfigFailure) as failure:
        resolve(PROCESSOR_TOML + WEB_ONLY_TOML + "[fetch_llm]\n" + setting)
    assert path in failure.value.message
    assert "processing" in failure.value.message
    assert "PRIVATE" not in failure.value.message


def test_complete_snapshot_keeps_fetch_order_and_owns_processing_defaults() -> None:
    data = tomllib.loads(
        PROCESSOR_TOML
        + """
        extra_body = {temperature = 0.5}
        [[providers.local.instances]]
        name = "fetch"
        protocol = "openai"
        endpoint = "responses"
        interface = "fetch"
        model = "same"
        enabled = true
        [[providers.local.instances]]
        protocol = "openai"
        endpoint = "responses"
        interface = "fetch"
        name = "preferred"
        model = "same"
        enabled = true

        [fetch]
        order = [{provider = "local", instance = "preferred"}]
        """
        + PUBLIC_POOL_TOML
    )
    config = resolve_config(data, builtin_definitions(), ENV)
    data["fetch"]["order"].clear()
    data["providers"]["local"]["instances"][0]["extra_body"].clear()
    data["fetch_llm"]["providers"].clear()
    assert config.fetch_order == (InstanceKey("local", "preferred"), InstanceKey("local", "fetch"))
    assert config.fetch_llm.public_pool.keys == (A,)
    (provider,) = config.providers
    assert len(provider.credentials) == 1
    assert provider.instances[0].defaults == {"temperature": 0.5}


def test_broken_pool_entries_keep_independent_fields_and_original_indices() -> None:
    data = tomllib.loads(
        PROCESSOR_TOML
        + WEB_ONLY_TOML
        + """
        [[providers.local.instances]]
        name = "off"
        interface = "processing"
        protocol = "openai"
        endpoint = "responses"
        enabled = false
        [fetch_llm]
        providers = [
            {provider="local", instance="A"},
            {provider="local", instance="off"},
            {provider="local", model="PRIVATE", extra_body={}},
            {provider=0, instance=false, PRIVATE="PRIVATE"},
            false,
            {provider="local", instance="A"},
        ]
        provider_strategy = "PRIVATE"
        [fetch_llm.focus_summary]
        providers = false
        [fetch_llm.safety]
        PRIVATE = true
        [fetch_llm.judge]
        providers = [{provider="local", instance="off"}]
        [fetch_llm.content_clean]
        providers = [{provider="local", instance="missing"}]
        """
    )
    result = collect_config(data, builtin_definitions(), ENV)
    assert result.config is None
    assert [issue.path for issue in result.issues] == [
        "fetch_llm.providers[1]",
        "fetch_llm.providers[2].model",
        "fetch_llm.providers[2].extra_body",
        "fetch_llm.providers[3].provider",
        "fetch_llm.providers[3].instance",
        "fetch_llm.providers[3]",
        "fetch_llm.providers[4]",
        "fetch_llm.providers[5]",
        "fetch_llm.provider_strategy",
        "fetch_llm.judge.providers[0]",
        "fetch_llm.safety",
        "fetch_llm.content_clean.providers[0]",
        "fetch_llm.focus_summary.providers",
    ]
    assert result.issues[7].related == "fetch_llm.providers[0]"
    assert "PRIVATE" not in repr(result.issues)


def test_invalid_processing_identity_does_not_imply_missing_stage_coverage() -> None:
    data = tomllib.loads(
        PROCESSOR_TOML.replace('endpoint = "responses"', 'endpoint = "missing"')
        + WEB_ONLY_TOML
        + PUBLIC_POOL_TOML
        + """
        [fetch_llm.judge]
        providers = [{provider="local", instance="A"}]
        [fetch_llm.content_clean]
        providers = [{provider="local", instance="missing"}]
        """
    )
    result = collect_config(data, builtin_definitions(), ENV)
    assert result.config is None
    assert [issue.path for issue in result.issues] == [
        "providers.local.instances[0].protocol",
        "fetch_llm.content_clean.providers[0]",
    ]


def test_empty_pools_report_only_uncovered_stages_without_fetch() -> None:
    data = tomllib.loads(
        PROCESSOR_TOML
        + WEB_ONLY_TOML
        + """
        [fetch_llm.content_clean]
        providers = [{provider="local", instance="A"}]
        """
    )
    result = collect_config(data, builtin_definitions(), ENV)
    assert result.config is None
    assert [issue.path for issue in result.issues] == [
        "fetch_llm.judge",
        "fetch_llm.safety",
        "fetch_llm.focus_summary",
    ]
    for issue in result.issues:
        assert f"{issue.path}.providers" in issue.message
        assert "fetch_llm.providers" in issue.message
