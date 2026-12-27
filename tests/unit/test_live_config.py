"""Offline boundaries for template-driven live probes."""

import json
from collections import UserDict
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

import agent_search_gateway
from agent_search_gateway.config.loader import load_toml, resolve_retry_policy
from agent_search_gateway.contracts.execution import KeywordSearchProvider
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.errors import ConfigFailure
from tests.integration import test_live_brightdata as brightdata
from tests.integration import test_live_dblp as dblp
from tests.integration import test_live_rate_limits_and_inputs as academic
from tests.integration import test_live_tavily_and_openai as tavily
from tests.integration import test_live_zenrows_decodo as zenrows
from tests.integration.test_live_deepseek import _Rejected
from tests.support import live_config as live
from tests.support.http import recording_response_transport
from tests.support.template_config import stub_environment


def test_selects_exact_explicit_row_without_implicit_endpoint_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = """
[providers.tavily]
use_proxy = false
[[providers.tavily.credentials]]
api_key_env = "FIRST"
[[providers.tavily.credentials]]
api_key_env = "SECOND"
[[providers.tavily.instances]]
name = "basic"
interface = "web"
endpoint = "search"
[[providers.tavily.instances]]
name = "deep"
interface = "web"
endpoint = "search"
enabled = false
extra_body.search_depth = "advanced"
"""
    path = tmp_path / "template.toml"
    path.write_text(source, encoding="utf-8")
    monkeypatch.setattr(live, "TEMPLATE", path)
    key = InstanceKey("tavily", "deep")
    original = live.provider_template("tavily")
    for _ in range(2):
        provider, row = live.selected_template(key)
        assert row == {**original["instances"][1], "enabled": True}
        assert provider == {**original, "instances": [row]}
        assert [member["api_key_env"] for member in provider["credentials"]] == ["FIRST", "SECOND"]
        row["extra_body"].clear()
        provider["credentials"].reverse()
    assert live.provider_template("tavily") == original
    assert path.read_bytes() == source.encode()

    class NoCredentials(UserDict[str, str]):
        def __getitem__(self, name: str) -> str:
            pytest.fail("unexpected credential lookup")

    for case, table, instance in (
        ("missing", source.replace('name = "basic"', ""), "deep"),
        ("duplicate", source.replace('name = "basic"', 'name = "deep"'), "deep"),
        ("endpoint", source, "search"),
    ):
        path = tmp_path / f"{case}.toml"
        path.write_text(table, encoding="utf-8")
        monkeypatch.setattr(live, "TEMPLATE", path)
        with pytest.raises(ConfigFailure):
            live.build_live_config(InstanceKey("tavily", instance), NoCredentials())


async def test_probe_selects_only_one_named_endpoint_from_a_fresh_template(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "config.example.toml"
    source = (
        live.TEMPLATE.read_text(encoding="utf-8")
        + """
[[providers.tavily.instances]]
interface = "web"
endpoint = "search"
name = "deep"
enabled = false
extra_body.search_depth = "advanced"

[[providers.tavily.credentials]]
api_url = "https://backup.test"
api_key_env = "BACKUP_REF"
"""
    )
    path.write_text(source, encoding="utf-8")
    monkeypatch.setattr(live, "TEMPLATE", path)
    before = live.provider_template("tavily")
    reads: list[str] = []

    class ProbeEnvironment(UserDict[str, str]):
        def __getitem__(self, name: str) -> str:
            reads.append(name)
            return super().__getitem__(name)

    env = ProbeEnvironment(TAVILY_API_KEY="selected", BACKUP_REF="unused")
    for name, override, expected in (
        (
            "deep",
            {"max_results": 2},
            {"query": "sample", "search_depth": "advanced", "max_results": 2},
        ),
        ("search", None, {"query": "sample"}),
    ):
        reads.clear()
        key = InstanceKey("tavily", name)
        config = live.build_live_config(key=key, env=env, attempts=1, extra_body=override)
        assert reads == ["TAVILY_API_KEY"]
        selected, processor = config.providers
        assert [row.key for row in selected.instances if row.enabled] == [key]
        assert [row.interface for row in processor.instances if row.enabled] == ["processing"]
        assert len(selected.credentials) == 1
        assert not config.fetch_order

        transport, requests = recording_response_transport(
            200, b'{"results":[{"url":"https://example.test/"}]}'
        )
        async with httpx.AsyncClient(transport=transport) as client:
            adapters, options = live.direct_adapters(config, client)
            adapter = adapters.require_web(("search", "web"))
            assert isinstance(adapter, KeywordSearchProvider)
            hits = await adapter.search("sample", effective_options=options)
            assert [hit.url for hit in hits] == ["https://example.test/"]
        (request,) = requests
        assert request.method == "POST"
        assert str(request.url) == "https://api.tavily.com/search"
        assert request.headers["authorization"] == "Bearer selected"
        assert json.loads(request.content) == expected
        assert live.provider_template("tavily") == before
        assert path.read_text(encoding="utf-8") == source


def test_uses_worktree_template_and_only_the_selected_member(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Change the checkout, without changing a test constant or a user configuration.
    path = tmp_path / "config.example.toml"
    changed = live.TEMPLATE.read_text(encoding="utf-8").replace("TAVILY_API_KEY", "OTHER_REF")
    changed = changed.replace("https://api.tavily.com", "https://changed.example.test")
    changed = changed.replace(
        "requests = 100, period_seconds = 60", "requests = 7, period_seconds = 9", 1
    )
    changed += '\n[[providers.tavily.credentials]]\napi_url = "https://backup.example.test"\n'
    path.write_text(changed, encoding="utf-8")
    monkeypatch.setattr(live, "TEMPLATE", path)
    assert live.key_env("tavily") == "OTHER_REF"
    config = live.build_live_config(InstanceKey("tavily", "search"), {"OTHER_REF": "fixture"})
    selected, post = config.providers
    assert selected.name == "tavily" and [row.interface for row in selected.instances] == ["web"]
    assert [row.interface for row in post.instances] == ["processing"] and not config.fetch_order
    (member,) = selected.credentials
    assert member.api_key_env == "OTHER_REF"
    assert member.options["api_url"] == "https://changed.example.test"
    assert member.rate_policy.windows[0].requests == 7
    assert member.rate_policy.windows[0].period_seconds == 9
    assert config.retry == resolve_retry_policy(load_toml(path))
    assert path.read_text(encoding="utf-8") == changed


def test_anonymous_dblp_probe_removes_only_the_template_app() -> None:
    source = live.TEMPLATE.read_bytes()
    template = live.provider_template("dblp")
    before = dblp._resolved(identified=True)
    anonymous = dblp._resolved(identified=False)
    after = dblp._resolved(identified=True)
    assert live.provider_template("dblp") == template
    assert live.TEMPLATE.read_bytes() == source
    for config in (before, anonymous, after):
        provider, post = config.providers
        assert provider.name == "dblp" and [row.interface for row in provider.instances] == [
            "academic"
        ]
        assert [row.interface for row in post.instances] == [
            "processing"
        ] and not config.fetch_order
        assert config.retry.max_attempts == 1
        assert config.retry.request_timeout_seconds == 15
        (member,) = provider.credentials
        assert member.options["api_url"] == "https://api.dblp.org/v1/search/publ/api"
        body = provider.instances[0].defaults
        policy = member.rate_policy
        windows = [(w.requests, w.period_seconds) for w in policy.windows]
        if config is anonymous:
            assert body == {"h": 2}
            assert policy.min_interval_seconds == 1
            assert windows == [(10, 10), (60, 60), (600, 86400)]
        else:
            app = "agent-search-gateway_" + agent_search_gateway.__version__
            assert body == {"app": app, "h": 2}
            assert policy.min_interval_seconds == 0.5
            assert windows == [(20, 10), (120, 60)]


def test_one_probe_cannot_modify_the_next() -> None:
    before = live.provider_template("zenrows")
    config = zenrows._resolved("zenrows", "search", "fixture")
    assert config.retry.max_attempts == 1
    assert config.providers[0].instances[0].defaults == {"mode": "auto"}
    fetch = zenrows._resolved("zenrows", "fetch", "fixture")
    assert [row.interface for row in fetch.providers[0].instances] == ["fetch"]
    assert fetch.providers[0].instances[0].defaults == {}
    env = stub_environment(before)
    basic = live.build_live_config(InstanceKey("zenrows", "web"), env)
    assert basic.providers[0].instances[0].defaults == {}
    assert basic.retry == resolve_retry_policy(load_toml(live.TEMPLATE))
    assert live.provider_template("zenrows") == before
    assert not before["instances"][0]["enabled"]


def test_enablement_respects_registered_capabilities() -> None:
    env = stub_environment(live.provider_template("alphaxiv"))
    with pytest.raises(ConfigFailure):
        live.build_live_config(InstanceKey("alphaxiv", "web"), env)
    config = live.build_live_config(InstanceKey("alphaxiv", "discover_papers"), env)
    assert [row.interface for row in config.providers[0].instances] == ["academic"]


def test_probe_rejects_missing_or_ambiguous_names_before_reading_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "config.example.toml"
    source = (
        live.TEMPLATE.read_text(encoding="utf-8")
        + """
[[providers.tavily.instances]]
interface = "fetch"
endpoint = "extract"
name = "search"
enabled = false
"""
    )
    path.write_text(source, encoding="utf-8")
    monkeypatch.setattr(live, "TEMPLATE", path)
    for key in (
        InstanceKey("absent", "search"),
        InstanceKey("parallel", "absent"),
        InstanceKey("tavily", "search"),
    ):
        with pytest.raises(ConfigFailure) as error:
            live.build_live_config(key, {})
        assert error.value.code == "config_error"


def test_generated_probe_uses_the_selected_row_without_a_sibling_or_agent_key() -> None:
    agent = live.build_live_config(InstanceKey("antigravity", "web"), {})
    runner, _ = agent.providers
    assert not runner.credentials
    assert [row.key for row in runner.instances] == [InstanceKey("antigravity", "web")]
    key = InstanceKey("openai_main", "web")
    llm = live.build_live_config(key, {live.key_env("openai_main"): "synthetic"})
    provider, _ = llm.providers
    (row,) = provider.instances
    assert row.key == key and row.model == "gpt-4o-mini"
    assert (row.protocol, row.endpoint) == ("openai", "chat_completions")


def test_brightdata_rejects_example_zones() -> None:
    sample = live.provider_template("brightdata")
    with pytest.raises(_Rejected, match="missing_key_or_zones"):
        brightdata._resolved(
            "search", {"providers": {"brightdata": sample}}, stub_environment(sample)
        )


@pytest.mark.parametrize("value", ["", "   "])
def test_missing_selected_key_stops_before_dispatch(value: str) -> None:
    ref = live.key_env("parallel")
    with pytest.raises(pytest.skip.Exception, match=ref):
        live.build_live_config(InstanceKey("parallel", "search"), {ref: value})


async def test_adapter_probe_uses_resolved_options_and_credential() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.tavily.com"
        assert request.headers["authorization"] == "Bearer selected"
        assert json.loads(request.content)["max_results"] == 2
        return httpx.Response(200, json={"results": [{"url": "https://example.test/"}]})

    config = live.build_live_config(
        InstanceKey("tavily", "search"),
        {live.key_env("tavily"): "selected"},
        extra_body={"max_results": 2},
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        adapters, options = live.direct_adapters(config, client)
        adapter = adapters.require_web(("search", "web"))
        assert isinstance(adapter, KeywordSearchProvider)
        assert await adapter.search("sample", effective_options=options)


@pytest.mark.parametrize("use_proxy", [True, False])
async def test_direct_probe_honors_template_proxy_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use_proxy: bool
) -> None:
    path = tmp_path / "config.example.toml"
    source = live.TEMPLATE.read_text(encoding="utf-8").replace(
        "[providers.tavily]", f"[providers.tavily]\nuse_proxy = {str(use_proxy).lower()}"
    )
    path.write_text(source, encoding="utf-8")
    monkeypatch.setattr(live, "TEMPLATE", path)
    monkeypatch.setattr(tavily, "os", SimpleNamespace(environ={"TAVILY_API_KEY": "fixture"}))
    observed: list[bool] = []

    async def send(
        client: httpx.AsyncClient, request: httpx.Request, **kwargs: object
    ) -> httpx.Response:
        observed.append(client.trust_env)
        return httpx.Response(
            200, json={"results": [{"url": "https://example.test/"}]}, request=request
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    await tavily.test_live_tavily_search_response_shape()
    assert observed == [use_proxy]


@pytest.mark.parametrize(
    "base",
    [
        "ftp://example.test/api",
        "https://example.test:99999/api",
        "https://example.test/api?token=private",
        "https://example.test/api#fragment",
        "https://user:private@example.test/api",
    ],
    ids=["scheme", "port", "query", "fragment", "userinfo"],
)
@pytest.mark.parametrize("source", ["custom", "openrouter", "openai"])
def test_invalid_chat_base_is_rejected_before_dispatch(base: str, source: str) -> None:
    if source == "custom":
        env = {
            "ASG_LIVE_LLM_KEY_ENV": "MY_SERVICE",
            "ASG_LIVE_LLM_MODEL": "example/model",
            "ASG_LIVE_LLM_BASE_URL": base,
            "MY_SERVICE": "fixture",
        }
    else:
        env = {f"{source.upper()}_BASE_URL": base, f"{source.upper()}_API_KEY": "fixture"}
    with pytest.raises(ConfigFailure) as error:
        live.chat_settings(env, allow_template=True)
    assert "private" not in str(error.value)


def test_custom_chat_settings_are_atomic_and_never_guess_another_key() -> None:
    env = {
        "ASG_LIVE_LLM_KEY_ENV": "MY_SERVICE",
        "ASG_LIVE_LLM_MODEL": "example/model",
        "ASG_LIVE_LLM_BASE_URL": "https://custom.example.test/v1",
        "OPENROUTER_API_KEY": "other",
    }
    with pytest.raises(pytest.skip.Exception, match="MY_SERVICE.*zero attempts"):
        live.chat_settings(env)
    env["MY_SERVICE"] = "fixture"
    key, model, url = live.chat_settings(env)
    assert key.reveal() == "fixture"
    assert (model, url) == ("example/model", "https://custom.example.test/v1")
    del env["ASG_LIVE_LLM_BASE_URL"]
    with pytest.raises(pytest.skip.Exception, match="ASG_LIVE_LLM_BASE_URL.*zero attempts"):
        live.chat_settings(env, allow_template=True)


def test_arxiv_query_is_specific_to_the_known_paper() -> None:
    expected = '"Attention Is All You Need" "sequence transduction"'
    assert academic._academic_query("arxiv") == expected
    assert academic._academic_query("semantic_scholar") == "Attention Is All You Need"
