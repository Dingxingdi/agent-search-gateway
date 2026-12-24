import tomllib
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from agent_search_gateway.config.loader import load_toml
from agent_search_gateway.config.resolve import ResolvedConfig, resolve_config
from agent_search_gateway.contracts.instances import PUBLIC_INTERFACES, InstanceKey
from agent_search_gateway.errors import ConfigFailure, ErrorCode
from agent_search_gateway.providers.native.registry import builtin_definitions
from tests.support.instance_config import PROCESSOR_TOML, PUBLIC_POOL_TOML

STAGES = ("judge", "safety", "content_clean", "focus_summary")
ENV = {"POST_KEY": "test-post", "CONTACT": "reader@example.org"}
A = InstanceKey("local", "A")


def resolve(source: str) -> ResolvedConfig:
    return resolve_config(tomllib.loads(source), builtin_definitions(), ENV)


def test_two_processing_instances_of_one_model_are_distinct_references() -> None:
    result = resolve(
        PROCESSOR_TOML
        + """
        [[providers.local.instances]]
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
    (provider,) = result.providers
    assert provider.active
    assert all(item.interface not in PUBLIC_INTERFACES for item in provider.instances)
    assert result.fetch_llm.public_pool.keys == (InstanceKey("local", "B"), A)
    assert result.fetch_llm.judge.keys == (A,)


@pytest.mark.parametrize("stage", STAGES)
@pytest.mark.parametrize("public", [False, True])
@pytest.mark.parametrize("dedicated", [False, True])
def test_every_stage_needs_effective_candidates(stage: str, public: bool, dedicated: bool) -> None:
    source = PROCESSOR_TOML + (PUBLIC_POOL_TOML if public else "")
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
    source = PROCESSOR_TOML + (PUBLIC_POOL_TOML if path != "fetch_llm" else "")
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
        interface = "processing"
        name = "off"
        [[providers.local.instances]]
        enabled = true
        model = "same"
        [providers.antigravity]
        command = "agy"
        instances = [{name = "A", enabled = true}]
        [providers.tavily]
        credentials = [{api_key_env = "POST_KEY", api_url = "https://search.test"}]
        search = [{name = "A", enabled = true}]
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
        resolve(PROCESSOR_TOML + PUBLIC_POOL_TOML + setting)
    assert path in failure.value.message
    assert "PRIVATE" not in failure.value.message


def test_two_enabled_resolvers_in_one_provider_fail_before_credentials() -> None:
    with pytest.raises(ConfigFailure) as failure:
        resolve(
            PROCESSOR_TOML
            + PUBLIC_POOL_TOML
            + """
            [[providers.unpaywall.doi]]
            enabled = true
            [[providers.unpaywall.doi]]
            name = "other"
            enabled = true
        """
        )
    assert "providers.unpaywall.doi[0]" in failure.value.message
    assert "providers.unpaywall.doi[1]" in failure.value.message


def test_internal_only_configuration_preserves_settings_and_declaration_order() -> None:
    config = resolve(
        PROCESSOR_TOML
        + PUBLIC_POOL_TOML
        + """
        provider_strategy = "fill_first"
        [providers.unpaywall]
        credentials = [{contact_email_env = "CONTACT"}]
        doi = [{enabled = true}, {name = "off"}]
        [retry]
        max_attempts = 7
        [input_limits]
        agent_prompt_bytes = 300
    """
    )
    llm, resolver = config.providers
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
        ("[providers.tavily.web]", "[[providers.tavily.search]]", "providers.tavily.web", "search"),
        (
            "[providers.arxiv.academic]",
            "[[providers.arxiv.query]]",
            "providers.arxiv.academic",
            "query",
        ),
        (
            "[providers.doubao.fetch]",
            "[[providers.doubao.fetch]]",
            "providers.doubao.fetch",
            "[[providers.doubao.fetch]]",
        ),
        (
            "[providers.unpaywall.resolve]",
            "[[providers.unpaywall.doi]]",
            "providers.unpaywall.resolve",
            "doi",
        ),
        (
            "[providers.local.web]",
            "[[providers.local.instances]]",
            "providers.local.web",
            "instances",
        ),
        (
            '[providers.antigravity]\ncommand = "agy"\n[providers.antigravity.web]',
            '[providers.antigravity]\ncommand = "agy"\n[[providers.antigravity.instances]]',
            "providers.antigravity.web",
            "instances",
        ),
        (
            "[[providers.zhihu.zhihu_search]]\nextra_body = {global_search = {}}",
            "[[providers.zhihu.global_search]]",
            "providers.zhihu.zhihu_search[0].extra_body.global_search",
            "[[providers.zhihu.global_search]]",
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
    original = (PROCESSOR_TOML + PUBLIC_POOL_TOML + old).encode()
    config.write_bytes(original)
    with pytest.raises(ConfigFailure) as failure:
        resolve_config(load_toml(config), builtin_definitions(), ENV)
    assert failure.value.code == ErrorCode.CONFIG_ERROR
    assert path in failure.value.message
    assert hint in failure.value.message
    assert "PRIVATE" not in failure.value.message
    assert config.read_bytes() == original
    resolve(PROCESSOR_TOML + PUBLIC_POOL_TOML + fixed)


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
        resolve(PROCESSOR_TOML + "[fetch_llm]\n" + setting)
    assert path in failure.value.message
    assert "processing" in failure.value.message
    assert "PRIVATE" not in failure.value.message


def test_complete_snapshot_keeps_fetch_order_and_owns_processing_defaults() -> None:
    data = tomllib.loads(
        PROCESSOR_TOML
        + """
        extra_body = {temperature = 0.5}
        [[providers.local.instances]]
        interface = "fetch"
        model = "same"
        enabled = true
        [[providers.local.instances]]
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
