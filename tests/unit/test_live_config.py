"""Offline boundaries for template-driven live probes."""

import json
from pathlib import Path

import httpx
import pytest

import agent_search_gateway
from agent_search_gateway.config import load_toml, resolve_retry_policy
from agent_search_gateway.contracts.execution import KeywordSearchProvider
from agent_search_gateway.errors import ConfigFailure
from tests.integration import test_live_brightdata as brightdata
from tests.integration import test_live_dblp as dblp
from tests.integration import test_live_rate_limits_and_inputs as academic
from tests.integration import test_live_zenrows_decodo as zenrows
from tests.integration.test_live_deepseek import _Rejected
from tests.support import live_config as live
from tests.support.template_config import stub_environment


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
    config = live.build_live_config("tavily", "web", {"OTHER_REF": "fixture"})
    selected, post = config.providers
    assert selected.name == "tavily" and set(selected.interfaces) == {"web"}
    assert not post.interfaces and not config.fetch_order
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
        assert provider.name == "dblp" and set(provider.interfaces) == {"academic"}
        assert not post.interfaces and not config.fetch_order
        assert config.retry.max_attempts == 1
        assert config.retry.request_timeout_seconds == 15
        (member,) = provider.credentials
        assert member.options["api_url"] == "https://api.dblp.org/v1/search/publ/api"
        body = provider.interfaces["academic"].extra_body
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
    assert config.providers[0].interfaces["web"].extra_body == {"mode": "auto"}
    fetch = zenrows._resolved("zenrows", "fetch", "fixture")
    assert set(fetch.providers[0].interfaces) == {"fetch"}
    assert fetch.providers[0].interfaces["fetch"].extra_body == {}
    env = stub_environment(before)
    basic = live.build_live_config("zenrows", "web", env)
    assert basic.providers[0].interfaces["web"].extra_body == {}
    assert basic.retry == resolve_retry_policy(load_toml(live.TEMPLATE))
    assert live.provider_template("zenrows") == before
    assert not before["web"]["enabled"]


def test_enablement_respects_registered_capabilities() -> None:
    env = stub_environment(live.provider_template("alphaxiv"))
    with pytest.raises(ConfigFailure):
        live.build_live_config("alphaxiv", "web", env)
    config = live.build_live_config("alphaxiv", "academic", env)
    assert set(config.providers[0].interfaces) == {"academic"}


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
        live.build_live_config("parallel", "web", {ref: value})


async def test_adapter_probe_uses_resolved_options_and_credential() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.tavily.com"
        assert request.headers["authorization"] == "Bearer selected"
        assert json.loads(request.content)["max_results"] == 2
        return httpx.Response(200, json={"results": [{"url": "https://example.test/"}]})

    config = live.build_live_config(
        "tavily", "web", {live.key_env("tavily"): "selected"}, extra_body={"max_results": 2}
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        adapters, options = live.direct_adapters(config, client)
        adapter = adapters.require_web()
        assert isinstance(adapter, KeywordSearchProvider)
        assert await adapter.search("sample", effective_options=options)


def test_custom_chat_settings_are_atomic_and_never_guess_another_key() -> None:
    env = {
        "ASG_LIVE_LLM_KEY_ENV": "MY_SERVICE",
        "ASG_LIVE_LLM_MODEL": "example/model",
        "ASG_LIVE_LLM_BASE_URL": "https://custom.example.test/v1",
        "OPENROUTER_API_KEY": "other",
    }
    with pytest.raises(pytest.skip.Exception, match="MY_SERVICE"):
        live.chat_settings(env)
    env["MY_SERVICE"] = "fixture"
    key, model, url = live.chat_settings(env)
    assert key.reveal() == "fixture"
    assert (model, url) == ("example/model", "https://custom.example.test/v1")
    del env["ASG_LIVE_LLM_BASE_URL"]
    with pytest.raises(pytest.skip.Exception, match="ASG_LIVE_LLM_BASE_URL"):
        live.chat_settings(env, allow_template=True)


def test_arxiv_query_is_specific_to_the_known_paper() -> None:
    expected = '"Attention Is All You Need" "sequence transduction"'
    assert academic._academic_query("arxiv") == expected
    assert academic._academic_query("semantic_scholar") == "Attention Is All You Need"
