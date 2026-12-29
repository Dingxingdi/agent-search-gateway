import argparse
import html
import json
import re
import shlex
import ssl
import tomllib
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal

import httpx
import pytest

import agent_search_gateway
from agent_search_gateway.cli.parser import build_parser, request_from_args
from agent_search_gateway.config import AgentCredential
from agent_search_gateway.config.connections import ResolvedProvider as InstanceProvider
from agent_search_gateway.config.loader import load_toml, resolve_retry_policy
from agent_search_gateway.config.resolve import ResolvedConfig as InstanceConfig
from agent_search_gateway.config.resolve import resolve_config as resolve_instances
from agent_search_gateway.contracts.execution import LLMInvocation
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.requests import (
    FetchOverrides,
    SearchEntry,
    SearchRequest,
    URLFetchRequest,
    parse_fetch_request,
    parse_search_request,
)
from agent_search_gateway.doctor.checks import run_doctor
from agent_search_gateway.errors import ConfigFailure
from agent_search_gateway.providers.llm.pooled import PooledLLMClient
from agent_search_gateway.providers.native.pooled import PooledAcademicProvider, PooledWebProvider
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime.assembly import Runtime as InstanceRuntime
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.url_normalization import normalize_url
from tests.support.agent_cli import fake_agent_path
from tests.support.alphaxiv import AlphaXivRecorder
from tests.support.endpoint_cases import BINDING_KEYS, ENDPOINT_CASES, CaseKey
from tests.support.provider_default_cases import V9_FIELDS
from tests.support.provider_option_cases import (
    MIGRATIONS,
    PARALLEL_EXAMPLE_FETCH,
    PARALLEL_EXAMPLE_SEARCH,
    operation_keys,
)
from tests.support.provider_option_examples import (
    EXAMPLES,
    assert_alphaxiv_calls,
    check_example_request,
    run_search_example,
    template_row,
)
from tests.support.template_config import (
    TemplateInstance,
    anonymous_dblp_rates,
    assert_fresh_template,
    assert_template_limits,
    assert_template_resolution,
    expected_template_instances,
)
from tests.support.template_config import stub_environment as _stub_environment

_ROOT = Path(__file__).parents[2]


def _assert_template_inventory(runtime: InstanceRuntime, expected: list[TemplateInstance]) -> None:
    assert list(runtime.bindings.directory) == [row[0] for row in expected if row[4]]
    public = [
        (
            InstanceKey(provider.name, row.name),
            row.interface,
            row.model,
            row.protocol,
            row.endpoint,
        )
        for provider in runtime.public_providers
        for row in provider.instances
    ]
    assert public == [
        (key, role, model, protocol, endpoint)
        for key, protocol, endpoint, role, active, model, _ in expected
        if active and role in {"web", "academic", "fetch"}
    ]


async def test_example_preserves_enabled_operations_after_branch_split(tmp_path: Path) -> None:
    example = _ROOT / "config.example.toml"
    raw = tomllib.loads(example.read_text(encoding="utf-8"))
    fragment = tomllib.loads((_ROOT / "config.youcom-free.fragment.toml").read_text("utf-8"))
    target = normalize_url("https://example.test/article")
    calls: list[dict[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and str(request.url) == "https://api.you.com/mcp/free"
        assert "authorization" not in request.headers and "x-api-key" not in request.headers
        body = json.loads(request.content)
        assert body["method"] == "tools/call"
        params = body["params"]
        assert set(params) == {"name", "arguments", "_meta"}
        assert params["_meta"]["io.modelcontextprotocol/clientInfo"] == {
            "name": "agent-search-gateway",
            "version": agent_search_gateway.__version__,
        }
        calls.append({"name": params["name"], "arguments": params["arguments"]})
        payload: dict[str, object] = {"results": {"web": []}}
        if body["params"]["name"] == "you-extract":
            payload = {
                "output": {"url": str(target), "contents": {"full_page": {"markdown": "OK"}}}
            }
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": body["id"], "result": {"structuredContent": payload}},
        )

    for free in (False, True):
        if free:
            raw["providers"]["youcom"] = fragment["providers"]["youcom"]
        env = _stub_environment(raw)
        if free:
            assert "YDC_API_KEY" not in env
        expected = expected_template_instances(free_youcom=free)
        config = resolve_instances(raw, builtin_definitions(), env)
        assert_template_resolution(config, expected)
        enabled = {key: role for key, _, _, role, active, _, _ in expected if active}
        assert len(enabled) == (37 if free else 35)
        assert len(expected) - len(enabled) == (30 if free else 32)
        assert sum(role != "processing" for role in enabled.values()) == (36 if free else 34)
        runtime = await InstanceRuntime.build(
            config,
            RuntimePaths.from_home(tmp_path),
            http_client_factory=lambda **_: httpx.AsyncClient(
                transport=httpx.MockTransport(respond)
            ),
        )
        try:
            _assert_template_inventory(runtime, expected)
            assert calls == []
            if free:
                search = runtime.bindings.search_view[InstanceKey("youcom", "search")].target
                fetch = runtime.bindings.fetch_view[InstanceKey("youcom", "contents")].target
                assert isinstance(search, PooledWebProvider) and isinstance(
                    fetch, PooledWebProvider
                )
                assert await search.search("example") == []
                assert (await fetch.fetch(target)).content == "OK"
        finally:
            await runtime.aclose()
    assert calls == [
        {"name": "you-search", "arguments": {"query": "example"}},
        {"name": "you-extract", "arguments": {"url": str(target)}},
    ]
    assert_fresh_template(example)


def _enabled(provider: InstanceProvider) -> set[str]:
    return {row.interface for row in provider.instances if row.enabled}


def _configured(config: InstanceConfig, name: str) -> InstanceProvider:
    [provider] = [p for p in config.providers if p.name == name]
    return provider


def _enable_native_search_and_fetch(tables: dict[str, Any]) -> None:
    for case in ENDPOINT_CASES:
        if case.provider not in tables:
            continue
        for row in tables[case.provider]["instances"]:
            if row["endpoint"] == case.endpoint and row["interface"] != "resolve":
                row["enabled"] = True


def test_installed_template_migration_keeps_existing_brightdata_settings() -> None:
    readme = (_ROOT / "README.md").read_text(encoding="utf-8")
    installation = readme.split("## Installation\n")[1].split("\n## ")[0]
    sample = tomllib.loads((_ROOT / "config.example.toml").read_text(encoding="utf-8"))
    origin = sample["providers"]["brightdata"]["credentials"][0]["api_url"]
    assert "https://api.brightdata.com" in installation
    assert origin == "https://ub.api.brightdata.com" and origin in installation
    assert "api_url" in installation and "manually" in installation


def test_stub_environment_distinguishes_keys_and_contacts_by_field() -> None:
    first, second = "EMAIL_API_ONE", "EMAIL_API_TWO"
    env = _stub_environment(
        {
            "credentials": [
                {"api_key_env": first, "contact_email_env": "CONTACT"},
                {"api_key_env": second},
            ]
        }
    )
    assert env[first] != env[second]
    assert env["CONTACT"] == "docs@example.test"


def test_unified_release_matches_dblp_and_migration_notice() -> None:
    from scripts.release_migration.manifest import load_manifest

    history = {row.target_tag: row for row in load_manifest()}
    old = history["v0.28.0"]
    assert old.source_tag == "v12.0.0" and old.mode == "rebuild"
    assert old.source_commit == "19d01878b82f01f9b7b0af30f4222c50a4719970"
    assert old.target_oid == "594865f21b39420f2d89e4dfd5f60cea80e4647b"
    assert old.target_commit == "52be7f87d1c47037a23cd87bad8f079e9e23c153"

    version = "0.30.0"
    assert f"v{version}" not in history
    project = tomllib.loads((_ROOT / "pyproject.toml").read_text("utf-8"))["project"]
    assert project["version"] == version
    assert agent_search_gateway.__version__ == version
    lock = tomllib.loads((_ROOT / "uv.lock").read_text("utf-8"))
    [package] = [item for item in lock["package"] if item["name"] == "agent-search-gateway"]
    assert package["version"] == version

    template = tomllib.loads((_ROOT / "config.example.toml").read_text("utf-8"))
    [academic] = [
        row
        for row in template["providers"]["dblp"]["instances"]
        if row["endpoint"] == "search_publ" and row["interface"] == "academic"
    ]
    identifier = f"agent-search-gateway_{version}"
    assert academic["extra_body"]["app"] == identifier
    readme = (_ROOT / "README.md").read_text("utf-8")
    assert f'extra_body.app = "{identifier}"' in readme
    assert f"@v{version}'" in readme
    assert f"agent_search_gateway-{version}-py3-none-any.whl" in readme
    assert f"agent_search_gateway-{version}.tar.gz" in readme

    site = (_ROOT / "docs/site/index.html").read_text("utf-8")
    assert "Source version {{PROJECT_VERSION}}" in site
    for document in (readme, site):
        assert f"v{version}" in document and "after verified publication" in document.lower()
        assert f"/blob/{old.source_commit}/README.md#provider-configuration-migration" in document
        assert "enabled = false" in document

    policy = (_ROOT / "docs/public-interface.md").read_text("utf-8")
    assert f"v{version}" in policy and f"/blob/{old.source_commit}/" in policy
    changelog = (_ROOT / "CHANGELOG.md").read_text("utf-8")
    assert f"\n## [{version}]\n" in changelog
    notes = changelog.split(f"## [{version}]\n", 1)[1].split("\n## ", 1)[0]
    assert "enabled = false" in notes and "Status" in notes and "rollback" in notes
    assert "README.md#provider-configuration-migration" in notes


def test_dblp_template_identifies_this_package() -> None:
    raw = tomllib.loads((_ROOT / "config.example.toml").read_text(encoding="utf-8"))
    dblp = raw.get("providers", {}).get("dblp", {})
    [academic] = dblp["instances"]
    assert academic["endpoint"] == "search_publ"
    assert academic.get("extra_body") == {
        "app": "agent-search-gateway_" + agent_search_gateway.__version__
    }
    assert academic.get("enabled") is True
    members = dblp.get("credentials", [])
    assert len(members) == 1
    assert members[0].get("api_url") == "https://api.dblp.org/v1/search/publ/api"


@pytest.mark.parametrize("suffix", ["rc1", "a2"])
def test_dblp_template_guard_requires_prerelease_suffix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    source = (_ROOT / "config.example.toml").read_text(encoding="utf-8")
    version = agent_search_gateway.__version__
    current = f"agent-search-gateway_{version}"
    monkeypatch.setattr(agent_search_gateway, "__version__", version + suffix)
    copy = tmp_path / "config.toml"
    copy.write_text(source, encoding="utf-8")
    with pytest.raises(AssertionError):
        assert_fresh_template(copy)
    copy.write_text(source.replace(current, current + suffix), encoding="utf-8")
    assert_fresh_template(copy)


@pytest.mark.parametrize("mutation", ["stale", "credential", "extra", "anonymous"])
def test_dblp_template_guard_rejects_drift(tmp_path: Path, mutation: str) -> None:
    source = (_ROOT / "config.example.toml").read_text(encoding="utf-8")
    version = agent_search_gateway.__version__
    line = f'extra_body.app = "agent-search-gateway_{version}"'
    assert source.count(line) == 1
    copy = tmp_path / "config.toml"
    if mutation == "credential":
        header = "[[providers.dblp.credentials]]"
        source = source.replace(line, "").replace(header, header + "\n" + line)
    elif mutation == "extra":
        source = source.replace(line, line + "\nextra_body.h = 9")
    elif mutation == "anonymous":
        setting = "# min_interval_seconds = 1\n"
        assert source.count(setting) == 1
        source = source.replace(setting, "# min_interval_seconds = 0.5\n")
    else:
        source = source.replace(line, line.replace(version, "1.0.0"))
        raw = tomllib.loads(source)
        resolve_instances(raw, builtin_definitions(), _stub_environment(raw))
    copy.write_text(source, encoding="utf-8")
    with pytest.raises(AssertionError):
        assert_fresh_template(copy)


def test_template_has_only_required_native_settings() -> None:
    assert_fresh_template(_ROOT / "config.example.toml")


def test_disabled_templates_preserve_existing_provider_settings() -> None:
    raw = tomllib.loads((_ROOT / "config.example.toml").read_text(encoding="utf-8"))
    env = _stub_environment(raw)
    del env["ALPHAXIV_API_KEY"], env["EPOCHAL_API_KEY"]
    registry = builtin_definitions()
    fresh = resolve_instances(raw, registry, env)
    del raw["providers"]["alphaxiv"], raw["providers"]["epochal"]
    previous = resolve_instances(raw, registry, env)

    assert fresh.fetch_order == previous.fetch_order
    excluded = {"alphaxiv", "epochal"}
    for name in excluded:
        provider = _configured(fresh, name)
        assert not provider.active and not provider.credentials
    current = [p for p in fresh.providers if p.name not in excluded]
    original = previous.providers
    for new, old in zip(current, original, strict=True):
        # Secret wrappers use identity equality. Compare every other member field.
        assert replace(new, credentials=(), instances=()) == replace(
            old, credentials=(), instances=()
        )
        for current_row, previous_row in zip(new.instances, old.instances, strict=True):
            if current_row.kind == "llm":
                # Each parse creates a new validation closure bound to the same protocol.
                assert current_row.policy is not None and previous_row.policy is not None
                assert replace(current_row.policy, validate_layer=None) == replace(
                    previous_row.policy, validate_layer=None
                )
                assert replace(current_row, policy=None) == replace(previous_row, policy=None)
            else:
                assert current_row == previous_row
        if new.kind == "agent":
            assert new.credentials == old.credentials
            continue
        for left, right in zip(new.http_credentials, old.http_credentials, strict=True):
            assert replace(left, api_key=None, contact_email=None) == replace(
                right, api_key=None, contact_email=None
            )


@pytest.mark.parametrize("operation", ["search", "fetch"])
async def test_epochal_omits_optional_fields(tmp_path: Path, operation: str) -> None:
    raw = tomllib.loads((_ROOT / "config.example.toml").read_text(encoding="utf-8"))
    await check_example_request(
        tmp_path, raw, ("epochal", operation, "web" if operation == "search" else "fetch"), {}
    )


async def test_alphaxiv_template_requires_explicit_discovery_effort(tmp_path: Path) -> None:
    source = (_ROOT / "config.example.toml").read_text(encoding="utf-8")
    raw = tomllib.loads(source.replace("extra_body.difficulty = 5", "extra_body.difficulty = 8"))
    table = template_row(raw, ("alphaxiv", "discover_papers", "academic"))
    assert table["extra_body"] == {"difficulty": 8}
    await check_example_request(
        tmp_path, raw, ("alphaxiv", "discover_papers", "academic"), {"difficulty": 8}
    )

    table["enabled"] = True
    del table["extra_body"]["difficulty"]
    path = "providers.alphaxiv.instances[0].extra_body.difficulty"
    with pytest.raises(ConfigFailure, match=re.escape(path)):
        resolve_instances(raw, builtin_definitions(), _stub_environment(raw))


def _native_options(source: str) -> dict[tuple[CaseKey, str], int]:
    lines: dict[tuple[CaseKey, str], int] = {}
    header = ""
    role = endpoint = ""
    for index, line in enumerate(source.splitlines()):
        if line.startswith("["):
            header = line
            role = endpoint = ""
        if line.startswith("endpoint = "):
            endpoint = tomllib.loads(line)["endpoint"]
        if line.startswith("interface = "):
            role = tomllib.loads(line)["interface"]
        if not re.match(r"#\s*(?:\w+\.)?extra_body\.", line):
            continue
        provider = re.fullmatch(r"\[\[providers\.(\w+)\.instances\]\]", header)
        assignment = re.fullmatch(r"# extra_body\.([\w.]+) = .+", line)
        assert provider and assignment, (header, line)
        matches = [
            (case.provider, case.endpoint, interface)
            for case in ENDPOINT_CASES
            if (case.provider, case.endpoint) == (provider[1], endpoint)
            for interface in case.interfaces
            if interface == role
        ]
        assert len(matches) == 1, (header, line)
        key = matches[0], assignment[1]
        assert key not in lines, key
        lines[key] = index
    return lines


def test_commented_native_options_match_review() -> None:
    source = (_ROOT / "config.example.toml").read_text(encoding="utf-8")
    expected = [(key, path) for key, path, _ in EXAMPLES]
    assert len(expected) == len(set(expected))
    assert _native_options(source).keys() == set(expected)
    assert "docs/provider-rate-limits.md#native-request-options-and-costs" in source
    warnings = {
        "linkup": ("flash", "fast", "standard", "deep", "keywords", "required", "per request"),
        "firecrawl": ("cost more", "OCR", "per page", "10 MB", "fallback"),
        "parallel": ("costs more", "advanced", "turbo", "beyond ten"),
        "nimble": ("costs more", "standard", "lite", "successful searches"),
        "zenrows": ("js_render", "premium_proxy", "credits", "endpoint"),
        "baiduqianfan": ("both", "video", "standard", "per call"),
        "open_websearch": ("share", "daemon", "10"),
    }
    for name, terms in warnings.items():
        block = source.split(f"[providers.{name}]\n")[1].split("\n[providers.")[0]
        assert all(term in block for term in terms), name


def _uncomment(source: str, key: CaseKey, path: str) -> str:
    lines = source.splitlines(keepends=True)
    index = _native_options(source)[key, path]
    lines[index] = lines[index].removeprefix("# ")
    return "".join(lines)


@pytest.mark.parametrize(
    ("key", "path", "value"),
    EXAMPLES,
    ids=[".".join((*key, path)) for key, path, _ in EXAMPLES],
)
async def test_uncommented_option_reaches_only_its_operation(
    tmp_path: Path, key: CaseKey, path: str, value: object
) -> None:
    source = (_ROOT / "config.example.toml").read_text(encoding="utf-8")
    raw = tomllib.loads(_uncomment(source, key, path))
    expected = tomllib.loads(source)
    fields = template_row(expected, key).setdefault("extra_body", {})
    parts = path.split(".")
    delta = {parts[-1]: value}
    for parent in reversed(parts[:-1]):
        delta = {parent: delta}
    fields.update(delta)
    # Include all credential tables and sibling operations, distinguishing false from zero.
    assert json.dumps(raw, sort_keys=True) == json.dumps(expected, sort_keys=True)
    if key == ("dblp", "search_publ", "academic"):
        delta = {"app": "agent-search-gateway_" + agent_search_gateway.__version__, **delta}
    await check_example_request(tmp_path, raw, key, delta)


@pytest.mark.parametrize("operation", ["search", "fetch"])
@pytest.mark.parametrize("flag", ["js_render", "premium_proxy"])
def test_template_rejects_zenrows_auto_and_manual_options(operation: str, flag: str) -> None:
    source = (_ROOT / "config.example.toml").read_text(encoding="utf-8")
    key: CaseKey = ("zenrows", "fetch", "web" if operation == "search" else "fetch")
    raw = tomllib.loads(_uncomment(source, key, "mode"))
    row = template_row(raw, key)
    row["enabled"] = True
    row["extra_body"][flag] = False
    with pytest.raises(ConfigFailure) as error:
        resolve_instances(raw, builtin_definitions(), _stub_environment(raw))
    assert error.value.code == "config_error"


def test_template_rejects_native_option_in_credentials() -> None:
    source = (_ROOT / "config.example.toml").read_text(encoding="utf-8")
    header = "[[providers.firecrawl.credentials]]"
    option = "# extra_body.parsers = []"
    misplaced = source.replace(option, "").replace(header, f"{header}\n{option}", 1)
    with pytest.raises(AssertionError):
        _native_options(misplaced)
    raw = tomllib.loads(misplaced.replace(option, option.removeprefix("# ")))
    with pytest.raises(ConfigFailure) as error:
        resolve_instances(raw, builtin_definitions(), _stub_environment(raw))
    assert error.value.code == "config_error"


@pytest.mark.parametrize("enable_templates", [False, True])
async def test_example_config_resolves_each_credential_with_stub_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enable_templates: bool
) -> None:

    raw = load_toml(_ROOT / "config.example.toml")
    registry = builtin_definitions()
    resolve_instances(raw, registry, _stub_environment(raw))
    if enable_templates:
        providers = raw["providers"]
        assert isinstance(providers, dict)
        _enable_native_search_and_fetch(providers)
        providers["unpaywall"]["instances"][0]["enabled"] = True
    config = resolve_instances(raw, registry, _stub_environment(raw))
    enabled = [p for p in config.providers if p.kind == "native" and p.active]
    assert all(provider.credentials for provider in enabled)
    assert all(bool(p.credentials) == p.active for p in config.providers)
    web, processing = _configured(config, "openai_main").instances
    search = web.invocation
    public = processing.invocation
    assert isinstance(search, LLMInvocation) and isinstance(public, LLMInvocation)
    assert config.fetch_llm.public_pool.keys == (processing.key,)
    assert (search.provider, search.model) == ("openai_main", "gpt-4o-mini")
    assert (public.provider, public.model) == (search.provider, search.model)
    assert search.extra_body == public.extra_body == {}
    assert config.fetch_llm.public_pool.provider_strategy == "round_robin"
    for stage in ("judge", "safety", "content_clean", "focus_summary"):
        assert getattr(config.fetch_llm, stage).keys == ()
    if enable_templates:
        assert sum(any(i.interface in {"web", "fetch"} for i in p.instances) for p in enabled) == 31
        assert sum(any(i.interface == "academic" for i in p.instances) for p in enabled) == 8
        assert sum(len(p.instances) for p in enabled) == 64
        assert _configured(config, "unpaywall").credentials

    # Diagnose the on-disk example and an opt-in open-webSearch variant.
    # All applicable network traffic is local mock, with an explicit call count.
    paths = RuntimePaths.from_home(tmp_path)
    paths.config_file.parent.mkdir(parents=True)
    example = (_ROOT / "config.example.toml").read_text(encoding="utf-8")
    if enable_templates:
        for endpoint in ("search", "fetch_web"):
            disabled = f'endpoint = "{endpoint}"\nenabled = false'
            start = example.index("[providers.open_websearch]")
            end = example.index("\n[providers.", start)
            section = example[start:end]
            assert section.count(disabled) == 1
            example = (
                example[:start]
                + section.replace(disabled, disabled.replace("false", "true"))
                + example[end:]
            )
    paths.config_file.write_text(example, encoding="utf-8")
    observed: list[httpx.Request] = []

    def health(request: httpx.Request) -> httpx.Response:
        observed.append(request)
        assert request.method == "GET" and request.url.path == "/health"
        return httpx.Response(200, json={"status": "ok", "data": {"daemon": "running"}})

    from functools import partial

    monkeypatch.setattr(
        httpx, "AsyncClient", partial(httpx.AsyncClient, transport=httpx.MockTransport(health))
    )
    env = _stub_environment(load_toml(paths.config_file))
    env["PATH"] = fake_agent_path(tmp_path)
    report = await run_doctor(paths, environ=env)
    assert report.exit_code == 0
    assert len(observed) == int(enable_templates)
    assert all(request.url.path == "/health" for request in observed)


async def _check_optional_instance(
    config: InstanceConfig, tmp_path: Path, instance: TemplateInstance
) -> None:
    expected = expected_template_instances(free_youcom=False)
    # The optional instance belongs after openai_main, immediately before Antigravity.
    expected.insert(-1, instance)
    assert_template_resolution(config, expected)
    runtime = await InstanceRuntime.build(config, RuntimePaths.from_home(tmp_path))
    try:
        _assert_template_inventory(runtime, expected)
    finally:
        await runtime.aclose()


@pytest.mark.parametrize(
    ("alias", "protocol", "endpoint", "base_url", "env_name", "model", "options"),
    [
        (
            "openai_responses",
            "openai",
            "responses",
            "https://api.openai.com",
            "OPENAI_API_KEY",
            "gpt-4.1",
            {"tools": [{"type": "web_search"}]},
        ),
        (
            "anthropic_messages",
            "anthropic",
            "messages",
            "https://api.anthropic.com",
            "ANTHROPIC_API_KEY",
            "claude-sonnet-4-6",
            {"max_tokens": 8192, "tools": [{"type": "web_search_20250305", "name": "web_search"}]},
        ),
        (
            "gemini_interactions",
            "gemini",
            "interactions",
            "https://generativelanguage.googleapis.com",
            "GEMINI_API_KEY",
            "gemini-3.5-flash",
            {"tools": [{"type": "google_search"}]},
        ),
    ],
)
async def test_documented_native_llm_examples_resolve(
    tmp_path: Path,
    alias: str,
    protocol: str,
    endpoint: str,
    base_url: str,
    env_name: str,
    model: str,
    options: dict[str, object],
) -> None:
    example = (_ROOT / "config.example.toml").read_text(encoding="utf-8")
    defaults = tomllib.loads(example)
    assert {name for name, p in defaults["providers"].items() if p.get("type") == "llm"} == {
        "openai_main"
    }
    chat = defaults["providers"]["openai_main"]
    assert "protocol" not in chat and "api_endpoint" not in chat
    assert [(row["protocol"], row["endpoint"]) for row in chat["instances"]] == [
        ("openai", "chat_completions")
    ] * 2

    block = re.search(
        rf"^# BEGIN {alias}\n(.*?)^# END {alias}$", example, flags=re.MULTILINE | re.DOTALL
    )
    assert block is not None, f"Missing commented native LLM example: {alias}"
    lines = block[1].splitlines()
    assert all(line.startswith("# ") or line == "#" for line in lines)
    enabled = "\n".join(line.removeprefix("#").removeprefix(" ") for line in lines)
    raw = tomllib.loads(example[: block.start()] + enabled + example[block.end() :])
    config = resolve_instances(raw, builtin_definitions(), _stub_environment(raw))

    member: dict[str, object] = {"api_url": base_url, "api_key_env": env_name}
    if alias == "openai_responses":
        member["max_concurrency"] = 2
    defaults["providers"][alias] = {
        "type": "llm",
        "credentials": [member],
        "instances": [
            {
                "name": "web",
                "interface": "web",
                "protocol": protocol,
                "endpoint": endpoint,
                "enabled": True,
                "model": model,
                "extra_body": options,
            }
        ],
    }
    assert raw == defaults
    await _check_optional_instance(
        config,
        tmp_path,
        (InstanceKey(alias, "web"), protocol, endpoint, "web", True, model, options),
    )
    provider = _configured(config, alias)
    assert provider.use_proxy is True
    (credential,) = provider.http_credentials
    assert credential.options["api_url"] == base_url
    assert credential.api_key_env == env_name
    assert credential.api_key is not None
    invocation = provider.instances[0].invocation
    assert isinstance(invocation, LLMInvocation)
    if alias == "openai_responses":
        assert (
            credential.quota_ref is _configured(config, "openai_main").http_credentials[0].quota_ref
        )
    assert invocation.model == model
    assert invocation.extra_body == options


async def test_template_judge_example_uses_only_its_processing_instance(tmp_path: Path) -> None:
    example = (_ROOT / "config.example.toml").read_text(encoding="utf-8")
    defaults = tomllib.loads(example)
    for header in ("# [[providers.openai_main.instances]]", "# [fetch_llm.judge]"):
        assert example.count(header) == 1
        start = example.index(header)
        end = example.index("\n\n", start)
        lines = example[start:end].splitlines()
        assert all(line.startswith("# ") for line in lines)
        block = "\n".join(line.removeprefix("# ") for line in lines)
        example = example[:start] + block + example[end:]
    raw = tomllib.loads(example)
    defaults["providers"]["openai_main"]["instances"].append(
        {
            "name": "judge",
            "interface": "processing",
            "protocol": "openai",
            "endpoint": "chat_completions",
            "enabled": True,
            "model": "gpt-4o",
            "extra_body": {"temperature": 0},
        }
    )
    defaults["fetch_llm"]["judge"] = {
        "provider_strategy": "fill_first",
        "providers": [{"provider": "openai_main", "instance": "judge"}],
    }
    assert raw == defaults
    config = resolve_instances(raw, builtin_definitions(), _stub_environment(raw))
    await _check_optional_instance(
        config,
        tmp_path,
        (
            InstanceKey("openai_main", "judge"),
            "openai",
            "chat_completions",
            "processing",
            True,
            "gpt-4o",
            {"temperature": 0},
        ),
    )
    web, shared, judge = _configured(config, "openai_main").instances
    assert config.fetch_llm.public_pool.keys == (shared.key,)
    assert config.fetch_llm.judge.keys == (judge.key,)
    assert config.fetch_llm.judge.provider_strategy == "fill_first"
    assert (web.interface, shared.interface, judge.interface) == ("web", "processing", "processing")
    assert web.model == shared.model == "gpt-4o-mini"
    assert web.defaults == shared.defaults == {}
    assert judge.model == "gpt-4o" and judge.defaults == {"temperature": 0}


async def test_migration_warns_before_restart_and_preserves_processing_keys(tmp_path: Path) -> None:
    from tests.support.instance_config import EXAMPLE_ENV

    readme = (_ROOT / "README.md").read_text(encoding="utf-8")
    guide = readme.split("### Provider configuration migration\n")[1].split("\n### ", 1)[0]
    before_start, start, _ = guide.partition("`asg start`")
    assert start
    assert "omitted `enabled` meant `false`" in before_start
    assert "old Agent row" in before_start and "cannot identify it" in before_start
    assert "`enabled = false`" in before_start
    assert "`resolve`" in before_start and "`processing`" in before_start
    assert 'HOME="$review_home" asg doctor' in before_start

    fixtures = _ROOT / "tests/fixtures/instance_config"
    expected = json.loads((fixtures / "expected.json").read_text(encoding="utf-8"))
    paths = RuntimePaths.from_home(tmp_path)
    paths.config_file.parent.mkdir(parents=True)
    original = (fixtures / "legacy.toml").read_bytes()
    paths.config_file.write_bytes(original)
    assert (await run_doctor(paths, environ=EXAMPLE_ENV)).exit_code == 1
    assert paths.config_file.read_bytes() == original

    named = readme.split("### Named instance example\n")[1].split("\n### ", 1)[0]
    (fragment,) = re.findall(r"^```toml\n(.*?)^```", named, re.M | re.S)
    # Supply the same ordered credentials as the old installation.
    migrated = tomllib.loads(fragment)
    legacy = tomllib.loads(original.decode())
    for name, provider in legacy["providers"].items():
        if "credentials" in provider:
            migrated["providers"][name]["credentials"] = provider["credentials"]
    resolved = resolve_instances(migrated, builtin_definitions(), EXAMPLE_ENV)
    assert [
        [p.name, row.key.instance, row.interface, row.enabled]
        for p in resolved.providers
        for row in p.instances
    ] == [[p, name, role, enabled] for p, _, name, role, enabled, *_ in expected["rows"]]
    pool = resolved.fetch_llm.public_pool
    assert [[key.provider, key.instance] for key in pool.keys] == expected["processing_pools"][
        "public_pool"
    ]["keys"]
    assert migrated["fetch_llm"] == legacy["fetch_llm"]
    assert migrated["fetch"] == legacy["fetch"]
    paths.config_file.write_bytes((fixtures / "unified.toml").read_bytes())
    env = {**EXAMPLE_ENV, "PATH": fake_agent_path(tmp_path)}
    assert (await run_doctor(paths, environ=env)).exit_code == 0


async def test_mixed_protocol_migration_example(tmp_path: Path) -> None:

    readme = (_ROOT / "README.md").read_text(encoding="utf-8")
    section = readme.partition("#### Mixed protocols in one pool\n")[2].split("\n### ", 1)[0]
    assert "split the LLM provider" in section and "every member" in section
    (example,) = re.findall(r"^```toml\n(.*?)^```", section, re.M | re.S)
    paths = RuntimePaths.from_home(tmp_path)
    paths.config_file.parent.mkdir(parents=True)
    paths.config_file.write_text(example, encoding="utf-8")
    raw = load_toml(paths.config_file)
    env = _stub_environment(raw)
    config = resolve_instances(raw, builtin_definitions(), env)
    assert [
        (row.key.instance, row.endpoint, row.enabled, row.defaults)
        for row in _configured(config, "linkup").instances
    ] == [
        ("standard", "search", True, {"depth": "standard"}),
        ("deep", "search", False, {"depth": "deep"}),
        ("page", "fetch", True, {}),
    ]
    relay = _configured(config, "relay")
    assert [(row.interface, row.protocol, row.endpoint) for row in relay.instances] == [
        ("web", "openai", "responses"),
        ("processing", "anthropic", "messages"),
    ]
    assert config.fetch_llm.public_pool.keys == (InstanceKey("relay", "review"),)
    assert (await run_doctor(paths, environ=env)).exit_code == 0


async def test_documented_fetch_pool_migrations_resolve_with_synthetic_credentials(
    tmp_path: Path,
) -> None:

    paths = RuntimePaths.from_home(tmp_path)
    paths.config_file.parent.mkdir(parents=True)
    readme = (_ROOT / "README.md").read_text(encoding="utf-8")
    migration_heading = "### Fetch LLM configuration migration"
    assert migration_heading in readme
    migration = readme.split(migration_heading, 1)[1].split("\n## ", 1)[0]
    old_public = LLMInvocation(
        provider="openai_main", model="gpt-4o-mini", extra_body={"temperature": 0}
    )
    # These are the old resolved values listed in the migration table, after
    # applying the old inheritance rules, not an attempted new-schema merge.
    old_stages = {
        "judge": LLMInvocation(
            provider="openai_review", model="gpt-4o", extra_body={"temperature": 0.1}
        ),
        "safety": old_public,
        "content_clean": LLMInvocation(
            provider="openai_main", model="gpt-4o", extra_body={"temperature": 0.2}
        ),
        "focus_summary": old_public,
    }
    headings = (
        "#### Migration A: Keep a public fallback",
        "#### Migration B: Preserve fixed stage invocations",
    )
    for heading in headings:
        assert heading in migration, f"Missing complete migration example: {heading}"
        section = migration.split(heading, 1)[1].split("\n#### ", 1)[0]
        blocks = re.findall(r"^```toml\n(.*?)^```", section, flags=re.MULTILINE | re.DOTALL)
        assert len(blocks) == 1, f"Expected one complete TOML block under {heading}"
        paths.config_file.write_text(blocks[0], encoding="utf-8")
        raw = tomllib.loads(blocks[0])
        env = _stub_environment(raw)
        config = resolve_instances(raw, builtin_definitions(), env)
        assert (await run_doctor(paths, environ=env)).exit_code == 0
        llm = config.fetch_llm
        assert {provider.name for provider in config.providers} == {"openai_main", "openai_review"}
        assert all(p.kind == "llm" and p.credentials for p in config.providers)
        assert _enabled(_configured(config, "openai_review")) == {"processing"}
        calls = {row.key: row.invocation for p in config.providers for row in p.instances}
        assert calls.pop(InstanceKey("openai_main", "web")) == LLMInvocation(
            provider="openai_main", model="gpt-4o-mini", extra_body={}
        )
        assert calls == {
            InstanceKey("openai_review", "review"): old_stages["judge"],
            InstanceKey("openai_main", "shared"): old_public,
            InstanceKey("openai_main", "clean"): old_stages["content_clean"],
        }

        if heading == headings[0]:
            assert llm.public_pool.keys == (InstanceKey("openai_main", "shared"),)
            assert llm.public_pool.provider_strategy == "fill_first"
            assert llm.judge.provider_strategy == "round_robin"
            assert llm.content_clean.provider_strategy == "fill_first"
            for stage, old_invocation in old_stages.items():
                pool = getattr(llm, stage)
                expected = () if old_invocation == old_public else (old_invocation,)
                invocations = tuple(calls[key] for key in pool.keys)
                assert invocations == expected
                # The migrated public invocation is a real, distinct fallback
                # after either explicit stage invocation, not inherited fields.
                assert invocations + tuple(calls[key] for key in llm.public_pool.keys) == (
                    (old_public,) if not expected else (old_invocation, old_public)
                )
        else:
            fetch = raw["fetch_llm"]
            assert "providers" not in fetch
            assert llm.public_pool.keys == ()
            for stage, old_invocation in old_stages.items():
                pool = getattr(llm, stage)
                assert tuple(calls[key] for key in pool.keys) == (old_invocation,)
                assert pool.provider_strategy == "round_robin"


async def test_doctor_points_to_fetch_migration_and_preserves_the_old_file(tmp_path: Path) -> None:
    from tests.support.instance_config import PROCESSOR_TOML, PUBLIC_POOL_TOML

    paths = RuntimePaths.from_home(tmp_path)
    paths.config_file.parent.mkdir(parents=True)
    paths.config_file.write_text(PROCESSOR_TOML + PUBLIC_POOL_TOML, encoding="utf-8")
    with paths.config_file.open("a", encoding="utf-8") as config_file:
        config_file.write('\n[global_default_llm]\nextra_body = { private = "migration-marker" }\n')
    original = paths.config_file.read_bytes()

    report = await run_doctor(paths, environ={"POST_KEY": "synthetic"})
    assert report.exit_code == 1
    assert "global_default_llm" in report.checks[0].message
    assert (
        '[[providers.<name>.instances]] with interface = "processing" and fetch_llm pools'
        in report.checks[0].message
    )
    assert "migration-marker" not in repr(report)
    assert paths.config_file.read_bytes() == original


async def test_free_fragment_doctor_and_shared_anonymous_limits(tmp_path: Path) -> None:
    from tests.support.instance_config import PROCESSOR_TOML, PUBLIC_POOL_TOML

    paths = RuntimePaths.from_home(tmp_path)
    paths.config_file.parent.mkdir(parents=True)
    paths.config_file.write_text(PROCESSOR_TOML + PUBLIC_POOL_TOML, encoding="utf-8")
    fragment = (_ROOT / "config.youcom-free.fragment.toml").read_text(encoding="utf-8")
    policy = (
        "\nmax_concurrency = 2\nmin_interval_seconds = 0.5\n"
        "rate_limits = [{ requests = 10, period_seconds = 1 }]\n"
    )
    with paths.config_file.open("a", encoding="utf-8") as target:
        header = "\n[[providers.youcom.credentials]]"
        assert fragment.count(header) == 1
        target.write("\n" + fragment.replace(header, header + policy))
        target.write(
            '\n[[providers.youcom.credentials]]\napi_url = "https://api.you.com/mcp/free"\n'
        )
    raw = load_toml(paths.config_file)
    env = {"POST_KEY": "present"}
    with pytest.raises(ConfigFailure, match="youcom"):
        resolve_instances(raw, builtin_definitions(), env)
    assert (await run_doctor(paths, environ=env)).exit_code == 1
    with paths.config_file.open("a", encoding="utf-8") as target:
        target.write(policy)
    config = resolve_instances(load_toml(paths.config_file), builtin_definitions(), env)
    provider = _configured(config, "youcom")
    assert len(provider.credentials) == 2
    first, second = provider.http_credentials
    assert first.api_key is second.api_key is None
    assert first.max_concurrency == 2
    assert first.rate_policy.min_interval_seconds == 0.5
    assert [(w.requests, w.period_seconds) for w in first.rate_policy.windows] == [(10, 1)]
    assert second.max_concurrency == first.max_concurrency
    assert second.rate_policy == first.rate_policy
    assert second.quota_ref is first.quota_ref
    report = await run_doctor(paths, environ=env)
    assert report.exit_code == 0
    for index in range(2):
        assert any(
            f"providers.youcom.credentials[{index}]" in check.message for check in report.checks
        )


def test_documented_rate_reference_covers_registered_non_providers() -> None:
    expected = {case.provider for case in ENDPOINT_CASES}
    assert set(builtin_definitions()) == expected
    reference = _ROOT / "docs/provider-rate-limits.md"
    assert reference.is_file()
    source = reference.read_text(encoding="utf-8")
    assert "65 endpoints" in source and "68 endpoint/interface combinations" in source
    table = source.split("## Provider reference\n")[1].split("\n## ")[0]
    rows = [line.strip("|").split("|") for line in table.splitlines() if line.startswith("| `")]
    names = [cells[0].strip().strip("`") for cells in rows]
    assert set(names) == expected
    assert len(rows) == len(expected) == 40
    for alias in ("valyu", "alphaxiv"):
        [row] = [cells for cells in rows if cells[0].strip() == f"`{alias}`"]
        assert "Web" in row[1] and "Academic" in row[1]
    [alpha] = [cells for cells in rows if cells[0].strip() == "`alphaxiv`"]
    [epochal] = [cells for cells in rows if cells[0].strip() == "`epochal`"]
    assert "https://www.alphaxiv.org/docs/mcp" in alpha[5]
    assert "organization" in epochal[3] and "per-IP" in epochal[3]
    for page in ("rate-limits", "keyless"):
        assert f"https://docs.epochal.com/docs/get-started/{page}" in epochal[5]
    [apify] = [cells for cells in rows if cells[0].strip() == "`apify`"]
    for actor in ("web-search", "web-fetch"):
        assert f"](https://apify.com/apify/{actor})" in apify[5]
    for name, product, mode, upstream, local, sources, checked in rows:
        assert all(cell.strip() for cell in (product, mode, upstream, local)), name
        assert re.search(r"\]\(https://[^)]+\)", sources), name
        expected_date = {
            "baiduqianfan": "2026-11-21",
            "langsearch": "2026-11-28",
            "nimble": "2026-11-29",
            "context_dev": "2026-11-29",
            "valyu": "2026-11-29",
            "apify": "2026-12-08",
            "zenrows": "2026-12-10",
            "decodo": "2026-12-23",
            "dblp": "2026-12-23",
            "deepseek": "2026-12-13",
            "alphaxiv": "2026-12-19",
            "epochal": "2026-12-19",
        }.get(name.strip().strip("`"), "2026-11-19")
        assert checked.strip() == expected_date, name


def test_native_option_review_covers_registered_operations() -> None:
    reference = (_ROOT / "docs/provider-rate-limits.md").read_text(encoding="utf-8")
    title = "## Native request options and costs\n"
    assert reference.count(title) == 1
    review = reference.split(title)[1].split("\n## ")[0]
    registered = {
        (provider, endpoint, interface)
        for provider, definition in builtin_definitions().items()
        for endpoint, entry in definition.endpoints.items()
        for interface in entry.bindings
    }
    assert registered == set(BINDING_KEYS)
    rows = {}
    for line in review.splitlines():
        if not line.startswith("| ") or line.startswith("| Interface "):
            continue
        interface, name, endpoint, request, decision, omitted, cost, sources, checked = (
            value.strip() for value in line.strip("|").split("|")
        )
        key = name.strip("`"), endpoint.strip("`"), interface.strip("`")
        assert key not in rows, key
        rows[key] = line
        assert re.search(r"`(?:GET|POST) [^`]+`", request), key
        assert omitted and cost, key
        assert re.match(r"(Suggest|Require|Skip) .+", decision), key
        assert re.search(r"\]\(https://[^)]+\)", sources), key
        expected_date = {
            "alphaxiv": "2026-12-19",
            "epochal": "2026-12-19",
            "decodo": "2026-12-23",
            "dblp": "2026-12-23",
        }.get(key[0], "2026-12-18")
        assert checked == expected_date, key
    assert len(rows) == 68
    assert set(rows) == set(BINDING_KEYS)
    assert len({(name, endpoint) for name, endpoint, _ in rows}) == 65
    for endpoint, interface, terms in (
        ("lookup_paper", "academic", ("keywords", "quota")),
        ("discover_papers", "academic", ("keywords", "question", "difficulty", "quota")),
        ("get_paper_content", "fetch", ("fullText=true", "allowance")),
    ):
        row = rows["alphaxiv", endpoint, interface]
        assert "`POST /mcp/v1`" in row and all(term in row for term in terms)
        assert "https://www.alphaxiv.org/docs/mcp" in row

    for provider, endpoint, path, billing in (
        ("zhihu", "zhihu_search", "GET /api/v1/content/", "1k successful calls"),
        ("zhihu", "global_search", "GET /api/v1/content/", "1k successful calls"),
        ("baiduqianfan", "web_search", "POST /v2/ai_search/", "per call"),
        ("baiduqianfan", "agentic_search", "POST /v2/ai_search/", "per call"),
    ):
        row = rows[provider, endpoint, "web"]
        assert f"`{path}{endpoint}`" in row and billing in row

    for interface, operation, guidance in (
        ("web", "search", ("num_results", "max_snippet_characters", "10 results", "15 results")),
        ("fetch", "fetch", ("max_characters", "100,000", "cached", "stale", "unbilled")),
    ):
        row = rows["epochal", operation, interface]
        assert f"`POST /v1/{operation}`" in row
        assert all(term in row for term in guidance)
        assert f"https://docs.epochal.com/docs/{operation}" in row
        assert "https://docs.epochal.com/docs/get-started/pricing" in row

    dblp = rows["dblp", "search_publ", "academic"]
    assert "`GET /v1/search/publ/api`" in dblp and "`app`" in dblp
    assert "https://blog.dblp.org/2026/12/16/" in dblp
    for interface, fields, page in (
        ("web", ("`limit`", "1–20", "updated", "legacy"), "search"),
        ("fetch", ("`main_content`", "real-time", "off"), "scrape"),
    ):
        row = rows["decodo", page, interface]
        assert all(term in row for term in fields)
        assert f"https://help.decodo.com/docs/web-data-api-{page}-parameters)" in row
        assert "https://help.decodo.com/docs/web-data-api-billing)" in row

    # Keep warnings tied to the affected operation without pinning vendor prices.
    for name in ("nimble", "parallel"):
        assert "costs more" in rows[name, "search", "web"]
    firecrawl = rows["firecrawl", "scrape", "fetch"]
    assert "10 MB" in firecrawl and "per page" in firecrawl and "fallback" in firecrawl
    for interface, endpoint in (("web", "search"), ("fetch", "contents")):
        zenrows = rows["zenrows", "fetch", interface]
        assert all(term in zenrows for term in ("mode=auto", "js_render", "premium_proxy"))
        youcom = rows["youcom", endpoint, interface]
        assert "REST" in youcom and "/mcp/free" in youcom
    context = rows["context_dev", "search", "web"]
    assert all(term in context for term in ("POST /v1/search", "`limit`", "1–100"))
    for term in ("DOI", "retries", "failover", "`include_others", "separate call", "focus"):
        assert term in review


def test_alphaxiv_and_epochal_quota_and_usage_guidance() -> None:
    reference = (_ROOT / "docs/provider-rate-limits.md").read_text(encoding="utf-8")
    guidance = reference.partition("## alphaXiv and Epochal usage")[2].split("\n## ")[0]
    for term in (
        "2026-12-19",
        "assistant quota",
        "`lookup_paper`",
        "`discover_papers`",
        "two independent calls",
        "published_after",
        "published_before",
        "per-IP",
        "keyless",
        "10 results",
        "100,000",
        "overages",
        "retention",
        "timeout",
        "failover",
        "DOI",
        "Fetch LLM",
    ):
        assert term in guidance
    for path in ("README.md", "docs/public-interface.md"):
        guide = (_ROOT / path).read_text(encoding="utf-8")
        for term in (
            "[[providers.alphaxiv.instances]]",
            'endpoint = "discover_papers"',
            "extra_body.difficulty",
            "[providers.epochal]",
            "https://api.alphaxiv.org/mcp/v1",
            "https://api.epochal.com",
            "ALPHAXIV_API_KEY",
            "EPOCHAL_API_KEY",
            "provider-rate-limits.md#alphaxiv-and-epochal-usage",
        ):
            assert term in guide, (path, term)
    changelog = (_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    added = changelog.partition("## [0.24.0]")[2].split("\n## ")[0]
    assert "alphaXiv" in added and "Epochal" in added and "disabled" in added


def test_optional_web_provider_appendix_contains_only_omitted_templates() -> None:
    reference = (_ROOT / "docs/provider-rate-limits.md").read_text(encoding="utf-8")
    appendix = reference.split("## Optional Web provider configurations", 1)[1]
    blocks = re.findall(r"^```toml\n(.*?)^```", appendix, flags=re.MULTILINE | re.DOTALL)
    assert len(blocks) == 1
    optional = tomllib.loads(blocks[0])["providers"]
    template = load_toml(_ROOT / "config.example.toml")["providers"]
    assert isinstance(template, dict)
    omitted = {case.provider for case in ENDPOINT_CASES} - set(template)
    assert set(optional) == omitted == {"scrapingdog", "scrapegraphai"}
    for name, provider in optional.items():
        assert list(provider) == ["credentials", "instances"]
        assert provider["instances"] == [
            {"name": case.endpoint, "interface": role, "endpoint": case.endpoint, "enabled": True}
            for case in ENDPOINT_CASES
            if case.provider == name
            for role in case.interfaces
        ]


def test_example_input_limits_and_provider_rate_policies() -> None:
    raw = load_toml(_ROOT / "config.example.toml")
    # Exercise the gates even for disabled members, using this in-memory copy only.
    tables = raw["providers"]
    assert isinstance(tables, dict)
    web = builtin_definitions()
    _enable_native_search_and_fetch(tables)
    assert raw.get("input_limits") == {
        "llm_request_body_bytes": 131072,
        "agent_prompt_bytes": 98304,
    }
    resolved = resolve_instances(raw, web, _stub_environment(raw))
    assert resolved.input_limits.llm_request_body_bytes == 131072
    assert resolved.input_limits.agent_prompt_bytes == 98304
    providers = [p for p in resolved.providers if p.kind == "native" and p.active]
    for provider in providers:
        assert_template_limits(provider)
        assert {"rate_limits", "min_interval_seconds", "max_concurrency"}.isdisjoint(
            provider.http_credentials[0].options
        )

    openalex = _configured(resolved, "openalex")
    assert openalex.http_credentials[0].api_key_env == "OPENALEX_API_KEY"
    assert openalex.http_credentials[0].api_key is not None
    assert not _configured(resolved, "unpaywall").active
    resolvers = tables
    unpaywall = resolvers["unpaywall"]
    assert unpaywall["instances"][0]["enabled"] is False
    unpaywall["instances"][0]["enabled"] = True
    with_oa = resolve_instances(raw, web, _stub_environment(raw))
    enabled = _configured(with_oa, "unpaywall")
    assert enabled is not None
    assert_template_limits(enabled)
    assert "rate_limits" not in enabled.http_credentials[0].options


def test_agent_example_config_matches_documented_command() -> None:
    from agent_search_gateway.contracts.execution import AgentInvocation

    raw = load_toml(_ROOT / "config.example.toml")
    resolved = resolve_instances(raw, builtin_definitions(), _stub_environment(raw))
    agent = _configured(resolved, "antigravity")
    assert agent.instances[0].invocation == AgentInvocation("antigravity")
    assert agent.name == "antigravity" and agent.kind == "agent"
    assert agent.credential_strategy == "round_robin"
    assert agent.credentials == (AgentCredential("agy", 300.0, (), 1),)
    agents = raw["providers"]
    assert isinstance(agents, dict)
    search = agents["antigravity"]["instances"][0]
    assert search == {"name": "web", "enabled": True, "interface": "web"}
    search["model"] = "MODEL"
    pinned = resolve_instances(raw, builtin_definitions(), _stub_environment(raw))
    assert _configured(pinned, "antigravity").instances[0].invocation == AgentInvocation(
        "antigravity", "MODEL"
    )

    readme = (_ROOT / "README.md").read_text()
    section = readme.split("## Agent search", 1)[1].split("\n## ", 1)[0]
    commands = re.findall(r"^agent-search-gateway (search .+)$", section, re.MULTILINE)
    parsed = [request_from_args(build_parser().parse_args(shlex.split(cmd))) for cmd in commands]
    assert parsed == [
        SearchRequest(
            question="Find sources about agent evaluation",
            providers={"antigravity": (entry,)},
        )
        for entry in (SearchEntry(instance="web"), SearchEntry(instance="pinned"))
    ]


@pytest.mark.parametrize("path", ["README.md", "docs/public-interface.md"])
def test_current_native_operations_keep_distinct_instance_names(path: str) -> None:
    document = (_ROOT / path).read_text(encoding="utf-8")
    usage = document.split("### Named instance example")[-1]
    assert "https://api.nimbleway.com" in usage
    assert "sdk.nimbleway.com" not in usage
    context = next(line for line in usage.splitlines() if line.startswith("Context.dev Search"))
    assert 'name = "web_search"' in context and 'endpoint = "search"' in context
    assert "POST /v1/search" in context and "extra_body.limit" in context
    assert "numResults" not in context and "/v1/web/search" not in context
    zenrows = next(line for line in usage.splitlines() if "[[providers.zenrows.instances]]" in line)
    assert 'endpoint = "fetch"' in zenrows and 'endpoint = "scrape"' not in zenrows


def test_documented_agent_pools_keep_the_web_selector() -> None:
    readme = (_ROOT / "README.md").read_text(encoding="utf-8")
    section = readme.split("## Agent search\n")[1].split("\n## ", 1)[0]
    examples = re.findall(r"^```toml\n(.*?)^```", section, re.M | re.S)
    assert len(examples) == 2
    for block, strategy, commands in (
        (examples[0], "round_robin", ["agy"]),
        (examples[1], "fill_first", ["agy-primary", "agy-backup"]),
    ):
        raw = load_toml(_ROOT / "config.example.toml")
        providers = raw["providers"]
        assert isinstance(providers, dict)
        providers["antigravity"] = tomllib.loads(block)["providers"]["antigravity"]
        resolved = resolve_instances(raw, builtin_definitions(), _stub_environment(raw))
        agent = _configured(resolved, "antigravity")
        assert agent.credential_strategy == strategy
        assert [m.command for m in agent.credentials if isinstance(m, AgentCredential)] == commands
        assert agent.instances[0].key == InstanceKey("antigravity", "web")
        assert agent.instances[0].enabled
        assert all(m.max_concurrency == 1 for m in agent.credentials)


def test_documented_agent_timeout_policy_matches_config() -> None:
    raw = load_toml(_ROOT / "config.example.toml")
    resolved = resolve_instances(raw, builtin_definitions(), _stub_environment(raw))
    (default_provider,) = _configured(resolved, "antigravity").credentials
    assert isinstance(default_provider, AgentCredential)
    assert default_provider.timeout_seconds == 300.0
    providers = raw["providers"]
    assert isinstance(providers, dict)
    provider = providers["antigravity"]
    assert isinstance(provider, dict)
    provider["credentials"][0]["timeout_seconds"] = 7200
    extended = resolve_instances(raw, builtin_definitions(), _stub_environment(raw))
    (agent,) = _configured(extended, "antigravity").credentials
    assert isinstance(agent, AgentCredential) and agent.timeout_seconds == 7200.0

    readme = (_ROOT / "README.md").read_text(encoding="utf-8")
    section = readme.split("## Agent search", 1)[1].split("\n## ", 1)[0]
    rows = {
        cells[0].strip().strip("`"): cells[1:]
        for line in section.splitlines()
        if line.startswith("|")
        for cells in [[cell.strip() for cell in line.strip("|").split("|")]]
    }
    timeout_row = " ".join(rows["timeout_seconds"])
    assert set(re.findall(r"\b\d+\b", timeout_row)) == {
        str(int(default_provider.timeout_seconds))
    }, "Current Agent configuration must not document a numeric timeout cap"
    for constraint in ("positive", "finite"):
        assert re.search(rf"\b{constraint}\b", timeout_row, re.IGNORECASE)
    assert not re.search(r"\b(?:540|1140|1200)\b", section), (
        "Current Agent documentation must not retain the old fixed budgets"
    )


async def test_alphaxiv_and_epochal_examples_reach_the_documented_operations(
    tmp_path: Path,
) -> None:
    readme = (_ROOT / "README.md").read_text(encoding="utf-8")
    sections = []
    for heading in ("#### alphaXiv paper search and Fetch", "#### Epochal Live Search and Fetch"):
        assert heading in readme
        sections.append(re.split(r"^#{1,4} ", readme.split(heading)[1], maxsplit=1, flags=re.M)[0])
    guide = "\n".join(sections)
    parser = build_parser()
    commands = re.findall(r"^asg (.+)$", guide, re.M)
    requests = [request_from_args(parser.parse_args(shlex.split(line))) for line in commands]
    question = "Which RAG methods improve open-domain QA?"
    topic = "Which datasets cover battery recycling?"
    paper = "https://arxiv.org/abs/1706.03762"
    page = "https://example.org/"
    assert requests == [
        SearchRequest(("DDPM",), providers={"alphaxiv": (SearchEntry("lookup_paper"),)}),
        SearchRequest(
            ("RAG", "open-domain QA"),
            question=question,
            providers={
                "alphaxiv": (
                    SearchEntry("discover_papers", {"difficulty": 5}),
                    SearchEntry("lookup_paper"),
                )
            },
        ),
        URLFetchRequest(paper),
        SearchRequest(
            question=topic,
            providers={"epochal": (SearchEntry("search", {"num_results": 10}),)},
        ),
        URLFetchRequest(page, options={"epochal": FetchOverrides({"max_characters": 100000})}),
    ]
    [priority] = re.findall(r"^```toml\n(.*?)^```", guide, re.S | re.M)
    order = tomllib.loads(priority)["fetch"]["order"]
    assert order == [{"provider": "alphaxiv"}, {"provider": "epochal"}]
    raw = tomllib.loads((_ROOT / "config.example.toml").read_text(encoding="utf-8"))
    web = raw["providers"]
    raw["fetch"] = {"order": order}
    for name, endpoints in (
        ("alphaxiv", ("discover_papers", "lookup_paper", "get_paper_content")),
        ("epochal", ("search", "fetch")),
    ):
        for endpoint in endpoints:
            [entry] = [item for item in web[name]["instances"] if item["endpoint"] == endpoint]
            entry["enabled"] = True
    # The README's per-entry 5 must override a different configured effort.
    template_row(raw, ("alphaxiv", "discover_papers", "academic"))["extra_body"]["difficulty"] = 8
    config = resolve_instances(raw, builtin_definitions(), _stub_environment(raw))
    rpc = AlphaXivRecorder()
    rest: list[tuple[str, object]] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.alphaxiv.org":
            return await rpc(request)
        if request.url.host == "api.openai.com":
            return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok":true}'}}]})
        rest.append((str(request.url), json.loads(request.content)))
        if request.url.path == "/v1/search":
            return httpx.Response(200, json={"results": [{"url": page, "title": "Datasets"}]})
        return httpx.Response(200, json={"status": "success", "content": "# Dataset list"})

    transport = httpx.MockTransport(respond)
    runtime = await InstanceRuntime.build(
        config,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: httpx.AsyncClient(transport=transport),
    )
    try:
        names = [key.provider for key in runtime.bindings.fetch_view]
        assert names[:2] == ["alphaxiv", "epochal"] and "tavily" in names[2:]
        lookup, discovery, read_paper, search, read_page = requests
        assert isinstance(lookup, SearchRequest) and isinstance(discovery, SearchRequest)
        assert isinstance(search, SearchRequest) and isinstance(read_paper, URLFetchRequest)
        assert isinstance(read_page, URLFetchRequest)
        await run_search_example(runtime, lookup)
        assert_alphaxiv_calls(rpc, {"lookup_paper": {"query": "DDPM"}})
        rpc = AlphaXivRecorder()
        await runtime.search_orchestrator.search(discovery, request_id="12345678")
        fetch = runtime.fetch_orchestrator.url_fetch
        assert await fetch(read_paper) == "Synthetic paper text."
        await run_search_example(runtime, search)
        assert await fetch(read_page) == "# Dataset list"
    finally:
        await runtime.aclose()
    assert_alphaxiv_calls(
        rpc,
        {
            "lookup_paper": {"query": "RAG open-domain QA"},
            "discover_papers": {
                "keywords": ["RAG", "open-domain QA"],
                "question": question,
                "difficulty": 5,
            },
            "get_paper_content": {"url": paper, "fullText": True},
        },
    )
    assert rest == [
        ("https://api.epochal.com/v1/search", {"query": topic, "num_results": 10}),
        ("https://api.epochal.com/v1/fetch", {"url": page, "max_characters": 100000}),
    ]


def _check_instance_examples(source: str, path: str) -> None:
    parser = build_parser()
    for block in re.finditer(r"^```(toml|json|bash|sh)\n(.*?)^```", source, re.M | re.S):
        language, body = block.groups()
        # A legacy block must carry its own warning, not inherit one from a distant heading.
        label = source[: block.start()].rstrip().splitlines()[-1]
        if "before migration" in label.lower():
            continue
        if language == "toml":
            assert not re.search(
                r"^\s*(?:web|academic|fetch|resolve)\.(?:enabled|extra_body)\b"
                r"|^\s*\[providers\.\w+\.(?:web|academic|fetch|resolve)\]"
                r"|^\s*\[\[providers\.\w+\.(?!instances\]|credentials\])"
                r"|^\s*api_endpoint\s*="
                r'|^\s*order\s*=\s*\[\s*"',
                body,
                re.M,
            ), (path, label, body)
        elif language == "json":
            fields = json.loads(body)
            if "keywords" in fields or "question" in fields:
                parse_search_request(fields)
            elif "url" in fields and "options" in fields:
                parse_fetch_request({"focus": None, **fields})
        else:
            commands = body.replace("\\\n", " ").splitlines()
            for command in commands:
                if "--providers" in command or "--options" in command:
                    argv = shlex.split(command)
                    if argv[0] in {"asg", "agent-search-gateway"}:
                        request_from_args(parser.parse_args(argv[1:]))


async def test_migration_examples_select_the_documented_instances(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import aclosing
    from unittest.mock import AsyncMock

    from agent_search_gateway.contracts.inventory import encode_inventory
    from agent_search_gateway.search.plan import prepare_plan
    from tests.support.agent_search import VALID_BLOCK, web_markdown
    from tests.support.http import llm_text_response
    from tests.support.instance_config import (
        EXAMPLE_ENV,
        EXAMPLE_TOML,
        PROCESSOR_TOML,
        PUBLIC_POOL_TOML,
    )

    readme = (_ROOT / "README.md").read_text(encoding="utf-8")
    policy = (_ROOT / "docs/public-interface.md").read_text(encoding="utf-8")
    site = html.unescape((_ROOT / "docs/site/index.html").read_text(encoding="utf-8"))
    costs = (_ROOT / "docs/provider-rate-limits.md").read_text(encoding="utf-8")
    (site_command,) = re.findall(r"<pre><code>asg (search [^<]+)</code>", site)
    assert '"instance"' in site_command, site_command
    for path, source in (("README", readme), ("public-interface", policy), ("rate limits", costs)):
        _check_instance_examples(source, path)

    def example(source: str) -> str:
        section = source.partition("### Named instance example\n")[2].split("\n##", 1)[0]
        assert section
        return section

    (declarations,) = re.findall(r"```toml\n(.*?)```", example(readme), re.S)
    raw = tomllib.loads(declarations)
    # The published fragment leaves HTTP connection settings to the deployment.
    for name, provider in tomllib.loads(EXAMPLE_TOML)["providers"].items():
        if name == "antigravity":
            assert raw["providers"][name]["credentials"] == provider["credentials"]
        elif "credentials" in provider:
            assert "credentials" not in raw["providers"][name]
            raw["providers"][name]["credentials"] = provider["credentials"]
    config = resolve_instances(raw, builtin_definitions(), EXAMPLE_ENV)
    assert config.fetch_llm.public_pool.keys == (InstanceKey("openai_main", "processor"),)

    appendix = costs.partition("## Optional Web provider configurations")[2]
    (optional,) = re.findall(r"```toml\n(.*?)```", appendix, re.S)
    sample = tomllib.loads(optional + PROCESSOR_TOML + PUBLIC_POOL_TOML)
    extra = resolve_instances(sample, builtin_definitions(), _stub_environment(sample))
    assert [
        (p.name, row.endpoint, row.interface)
        for p in extra.providers
        for row in p.instances
        if row.enabled and row.kind == "native"
    ] == [
        ("scrapingdog", "google", "web"),
        ("scrapingdog", "scrape", "fetch"),
        ("scrapegraphai", "search", "web"),
        ("scrapegraphai", "scrape", "fetch"),
    ]

    search_json, fetch_json, status = [
        json.loads(block) for block in re.findall(r"```json\n(.*?)```", example(policy), re.S)
    ]
    search = parse_search_request(search_json)
    fetch = parse_fetch_request({"focus": None, **fetch_json})
    parser = build_parser()
    commands = re.findall(r"^asg (.+)$", example(readme).replace("\\\n", " "), re.M)
    assert commands[0] == "status"
    assert [request_from_args(parser.parse_args(shlex.split(cmd))) for cmd in commands[1:]] == [
        search,
        fetch,
    ]
    assert request_from_args(parser.parse_args(shlex.split(site_command))) == parse_search_request(
        {
            "question": "Which studies evaluate retrieval?",
            "providers": {"tavily": [{"instance": "deep", "extra_body": {"max_results": 5}}]},
        }
    )

    question = "有哪些公开的检索评测方法？"
    url = "https://example.org/article"
    assert search.keywords == ("retrieval", "evaluation") and search.question == question
    assert fetch.url == url and fetch.focus is None
    agent = AsyncMock(return_value=web_markdown())
    monkeypatch.setattr("agent_search_gateway.providers.agent.runner.run_antigravity", agent)
    requests: list[httpx.Request] = []
    replies = iter(
        [VALID_BLOCK, '{"ok":false}', '{"ok":false}', '{"ok":true}', "clean", '{"ok":true}']
    )

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.host == "openai.test":
            return llm_text_response(request, next(replies))
        if request.url.host == "jina.test":
            return httpx.Response(200, text="second")
        if request.url.host == "valyu.test":
            paper = {"id": "v", "source_type": "paper", "title": "Valyu", "url": "https://v.test/p"}
            return httpx.Response(200, json={"success": True, "results": [paper]})
        if request.url.path == "/search":
            return httpx.Response(200, json={"results": [{"url": url, "content": "deep"}]})
        return httpx.Response(200, json={"results": [{"url": url, "raw_content": "article"}]})

    runtime = await InstanceRuntime.build(
        config,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    async with aclosing(runtime):
        assert json.loads(encode_inventory(runtime.public_providers)) == status
        assert not requests
        agent.assert_not_called()
        named = [InstanceKey("tavily", "deep"), InstanceKey("valyu", "papers")]
        others = [InstanceKey("openai_main", "papers"), InstanceKey("antigravity", "general")]
        for request, expected in (
            (search, named + others),
            (replace(search, include_others=None), named),
            (
                replace(search, providers=None, include_others=None),
                [InstanceKey("tavily", "fast"), named[0], InstanceKey("valyu", "general"), named[1]]
                + others,
            ),
        ):
            plan = prepare_plan(request, runtime.bindings.search_view)
            assert not plan.skipped and [call.key for call in plan.calls] == expected

        path = await runtime.search_orchestrator.search(search, request_id="12345678")
        rows = [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()]
        assert [(row["type"], row["url"]) for row in rows] == [
            ("web", url),
            ("web", "https://example.test/web"),
            ("paper", "https://v.test/p"),
            ("paper", "https://example.com/paper"),
        ]
        assert len(requests) == 3
        bodies = {r.url.host: json.loads(r.content) for r in requests}
        assert bodies["tavily.test"] == {
            "query": question,
            "search_depth": "advanced",
            "max_results": 5,
        }
        assert bodies["valyu.test"] == {
            "query": "retrieval evaluation",
            "search_type": "proprietary",
            "included_sources": ["academic"],
        }
        assert bodies["openai.test"]["model"] == "local_model"
        assert question in bodies["openai.test"]["messages"][-1]["content"]
        agent.assert_awaited_once()
        assert agent.await_args is not None
        prompt = agent.await_args.args[1].content.decode("utf-8")
        assert question in prompt.partition("[USER]\n")[2]

        requests.clear()
        assert await runtime.fetch_orchestrator.url_fetch(fetch) == "clean"
        assert [r.url.host for r in requests] == [
            "tavily.test",
            "openai.test",
            "jina.test",
            "openai.test",
            "tavily.test",
            "openai.test",
            "openai.test",
            "openai.test",
        ]
        assert [json.loads(r.content) for r in requests if r.url.host != "openai.test"] == [
            {"urls": [url], "extract_depth": "basic", "format": "markdown"},
            {"url": url},
            {"urls": [url], "extract_depth": "advanced", "format": "text"},
        ]


async def test_migration_examples_preserve_interface_counts_and_shared_quota_rules(
    tmp_path: Path,
) -> None:
    from agent_search_gateway.search.plan import prepare_plan
    from tests.support.unified_quotas import MIGRATION_CALLS, MIGRATION_ENV, migration_example

    sample, fields = migration_example()
    registry = builtin_definitions()
    config = resolve_instances(sample, registry, MIGRATION_ENV)
    native, llm, valyu, agent = config.providers
    assert [p.name for p in config.providers] == [
        "deepseek",
        "deepseek_llm",
        "valyu",
        "antigravity",
    ]
    assert _enabled(native) == {"web", "fetch"}
    assert _enabled(llm) == {"web", "academic", "fetch", "processing"}
    assert all(_enabled(p) == {"web", "academic", "fetch"} for p in (valyu, agent))
    assert config.fetch_order == (
        InstanceKey("valyu", "contents"),
        InstanceKey("deepseek", "fetch"),
        InstanceKey("deepseek_llm", "fetch"),
        InstanceKey("antigravity", "fetch"),
    )
    assert [len(p.credentials) for p in config.providers] == [1, 1, 1, 1]
    assert native.http_credentials[0].quota_ref is llm.http_credentials[0].quota_ref
    assert native.http_credentials[0].quota_ref is not valyu.http_credentials[0].quota_ref
    model = LLMInvocation("deepseek_llm", "example-model", {})
    assert all(row.invocation == model for row in llm.instances)
    assert config.fetch_llm.public_pool.keys == (InstanceKey("deepseek_llm", "processing"),)
    runtime = await InstanceRuntime.build(config, RuntimePaths.from_home(tmp_path))
    try:
        request = parse_search_request(fields)
        plan = prepare_plan(request, runtime.bindings.search_view)
        assert tuple((c.key.provider, c.key.instance, c.ordinal) for c in plan.calls) == (
            MIGRATION_CALLS
        )
    finally:
        await runtime.aclose()

    sample["providers"]["deepseek_llm"]["credentials"][0]["max_concurrency"] = 2
    with pytest.raises(ConfigFailure, match="max_concurrency"):
        resolve_instances(sample, registry, MIGRATION_ENV)
    resolve_instances(sample, registry, {**MIGRATION_ENV, "KEY_B": "different"})
    policy = (_ROOT / "docs/public-interface.md").read_text(encoding="utf-8")
    section = policy.partition("### Unified provider migration example")[2].split("\n### ", 1)[0]
    assert re.search(r"omit\w*\s+`instance`[^.]*\b(charges|costs|paid)\b", section, re.I)


async def test_documented_unified_search_examples_parse_to_the_stated_calls(tmp_path: Path) -> None:
    from agent_search_gateway.search.plan import LLMCall, prepare_plan

    readme = (_ROOT / "README.md").read_text()
    policy = (_ROOT / "docs/public-interface.md").read_text()
    section = readme.partition("### Unified search examples")[2].split("\n### ", 1)[0]
    examples = re.findall(r"^asg (.+)$", section, re.M)
    assert len(examples) == 6
    parser = build_parser()
    requests = [request_from_args(parser.parse_args(shlex.split(line))) for line in examples]
    assert requests[-1] == URLFetchRequest(
        "https://example.org/paper",
        "evaluation method",
        {"tavily": FetchOverrides({"extract_depth": "basic"})},
    )
    assert requests[0] == SearchRequest(
        ("GRPO", "DAPO"), question="Compare the published evidence on GRPO and DAPO"
    )
    assert requests[1] == SearchRequest(
        ('"retrieval evaluation"',), providers={"arxiv": (SearchEntry("query"),)}
    )
    assert requests[2] == SearchRequest(
        ("-literal",), providers={"brave": (SearchEntry("web_search"),)}
    )
    assert requests[3] == SearchRequest(
        ("graph", "sampling"),
        providers={
            "parallel": (
                SearchEntry(extra_body={"objective": "Find benchmark reports"}, instance="search"),
            )
        },
        include_others=True,
    )
    assert requests[4] == SearchRequest(
        question="Which sources compare graph sampling methods?",
        providers={"main": (SearchEntry("small"), SearchEntry("large"))},
    )
    contract = policy.partition("### MCP server")[2].split("\n### ", 1)[0]
    (mcp,) = re.findall(r"```json\n(.*?)```", contract, re.S)
    mixed = parse_search_request(json.loads(mcp))
    assert mixed.include_others is False
    assert mixed.providers and mixed.providers["tavily"] == (
        SearchEntry(extra_body={"max_results": 8}, instance="search"),
    )
    requests.append(mixed)

    (defaults,) = re.findall(
        r"```toml\n(.*?)```",
        readme.partition("### Unified search migration")[2].split("\n### ")[0],
        re.S,
    )
    fragment = tomllib.loads(defaults)
    sample = tomllib.loads((_ROOT / "config.example.toml").read_text())
    original = sample["providers"]
    sample["providers"] = {
        name: original[name] for name in ("brave", "parallel", "tavily", "linkup", "arxiv")
    }
    sample["providers"]["main"] = original["openai_main"]
    sample["providers"]["antigravity"] = original["antigravity"]
    processing = original["openai_main"]["instances"][1]
    for name, settings in fragment["providers"].items():
        sample["providers"][name].update(settings)
    sample["providers"]["main"]["instances"].append(processing)
    sample["fetch_llm"]["providers"][0]["provider"] = "main"
    config = resolve_instances(sample, builtin_definitions(), _stub_environment(sample))
    fetch_defaults = (InstanceKey("main", "processing"),)
    assert config.fetch_llm.public_pool.keys == fetch_defaults
    main = _configured(config, "main")
    assert main.instances[-1].invocation == LLMInvocation("main", "gpt-4o-mini", {})
    assert main.instances[0].invocation == LLMInvocation("main", "small", {"temperature": 0.2})
    runtime = await InstanceRuntime.build(config, RuntimePaths.from_home(tmp_path))
    try:
        targets = []
        for request in requests:
            if isinstance(request, URLFetchRequest):
                continue
            assert isinstance(request, SearchRequest)
            calls = prepare_plan(request, runtime.bindings.search_view).require_calls()
            targets.append(
                [
                    (
                        c.key.provider,
                        c.key.instance,
                        c.invocation.model if isinstance(c, LLMCall) else None,
                    )
                    for c in calls
                ]
            )
    finally:
        await runtime.aclose()
    assert config.fetch_llm.public_pool.keys == fetch_defaults
    native = [("brave", "web_search", None)] + [
        (name, "search", None) for name in ("parallel", "tavily", "linkup")
    ]
    academic = [("arxiv", "query", None)]
    models = [("main", "small", "small"), ("main", "large", "large")]
    assert targets == [
        native + academic + models + [("antigravity", "web", None)],
        academic,
        [("brave", "web_search", None)],
        native + academic,
        models,
        [("tavily", "search", None)] + academic + models,
    ]


def test_documented_jsonl_matches_the_result_writer(tmp_path: Path) -> None:
    from agent_search_gateway.contracts.results import PaperIdentifiers, PaperRecord, SearchRecord
    from agent_search_gateway.storage.result_writer import ResultWriter

    readme = (_ROOT / "README.md").read_text()
    (example,) = re.findall(r"^```jsonl\n(.*?)^```", readme, re.M | re.S)
    web = SearchRecord(
        normalize_url("https://example.org/article"), "A comparison of graph sampling methods."
    )
    paper = PaperRecord(
        title="Graph sampling",
        authors=("A. Lee",),
        abstract="We compare three methods.",
        identifiers=PaperIdentifiers(),
        published_date=None,
        updated_date=None,
        url=normalize_url("https://example.org/paper"),
        pdf_url=None,
        venue="",
        topics=(),
        citation_counts={},
        is_open_access=None,
        oa_status="",
        license="",
        sources=("dblp",),
    )
    path = ResultWriter(tmp_path).write_mixed_results([web], [paper], request_id="abc12345")
    assert path.name == "search-abc12345.jsonl"
    assert path.read_text() == example


def test_readme_documents_request_scoped_instance_selection() -> None:
    readme = (_ROOT / "README.md").read_text()
    section = readme.split("### Selecting sources", 1)[1].split("\n### ", 1)[0]
    examples = re.findall(r"^agent-search-gateway (search .+)$", section, re.M)
    parser = build_parser()
    requests = [request_from_args(parser.parse_args(shlex.split(line))) for line in examples]
    assert requests == [
        SearchRequest(("query",), providers={key: (entry,)})
        for key, entry in (
            ("tavily", SearchEntry("search")),
            ("nimble", SearchEntry("search")),
            ("context_dev", SearchEntry("web_search")),
            ("valyu", SearchEntry("web")),
            ("arxiv", SearchEntry("query")),
            ("valyu", SearchEntry("academic")),
        )
    ] + [
        SearchRequest(question="prompt", providers={"openai_main": (SearchEntry(instance),)})
        for instance in ("web", "alternate")
    ]


def test_request_selectors_are_documented_in_public_policy_and_changelog() -> None:
    public = (_ROOT / "docs/public-interface.md").read_text(encoding="utf-8")
    changelog = (_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    release = changelog.split("## [0.22.0]", 1)[1].split("\n## ", 1)[0]
    assert "breaking" in release.lower()
    for term in ("--providers", "include_others", "search_llm", "search_agent", "fetch_llm"):
        assert term in public and term in release


_V9_ENGINES = [
    "bing",
    "duckduckgo",
    "brave",
    "startpage",
    "baidu",
    "sogou",
    "exa",
    "keenable",
    "csdn",
    "juejin",
    "hackernews",
]
_V9_PARALLEL: dict[str, dict[str, object]] = {
    "search": {
        "extra_body": {
            "mode": "turbo",
            "advanced_settings": {
                "fetch_policy": {
                    "max_age_seconds": 3600,
                    "timeout_seconds": 15,
                    "disable_cache_fallback": False,
                }
            },
        }
    },
    "extract": {
        "extra_body": {
            "advanced_settings": {
                "fetch_policy": {
                    "max_age_seconds": 600,
                    "timeout_seconds": 30,
                    "disable_cache_fallback": True,
                }
            },
        }
    },
}


def _v9_request_options() -> dict[str, Any]:
    providers: dict[str, Any] = {}
    selectors = {
        (key.provider, endpoint, role): key.instance
        for key, _, endpoint, role, *_ in expected_template_instances(free_youcom=False)
    }
    assert len(V9_FIELDS) == 37
    for field in V9_FIELDS:
        name, endpoint, role = field.binding
        rows = providers.setdefault(name, {}).setdefault("instances", [])
        instance = selectors[field.binding]
        if not rows or (rows[-1]["endpoint"], rows[-1]["interface"]) != (endpoint, role):
            rows.append(
                {
                    "name": instance,
                    "interface": role,
                    "endpoint": endpoint,
                    "enabled": False,
                    "extra_body": {},
                }
            )
        node = rows[-1]["extra_body"]
        for part in field.option_path[:-1]:
            node = node.setdefault(part, {})
        node[field.option_path[-1]] = field.former

    # These were explicit choices in the old template.
    providers["open_websearch"]["instances"][0]["extra_body"]["engines"] = _V9_ENGINES
    providers["parallel"] = {
        "instances": [
            {
                "name": endpoint,
                "endpoint": endpoint,
                "interface": role,
                "enabled": False,
                **_V9_PARALLEL[endpoint],
            }
            for endpoint, role in (("search", "web"), ("extract", "fetch"))
        ]
    }
    return {"providers": providers}


async def _check_v9_requests(tmp_path: Path, pins: dict[str, Any]) -> dict[str, Any]:
    template = tomllib.loads((_ROOT / "config.example.toml").read_text(encoding="utf-8"))
    await check_example_request(tmp_path, template, ("open_websearch", "search", "web"), {})
    for name, table in pins["providers"].items():
        for defaults in table["instances"]:
            row = template_row(template, (name, defaults["endpoint"], defaults["interface"]))
            assert row["name"] == defaults["name"]
            row["extra_body"] = defaults["extra_body"]

    for key in dict.fromkeys(field.binding for field in V9_FIELDS):
        fields = template_row(pins, key)["extra_body"]
        await check_example_request(tmp_path, template, key, fields)
    return template


async def test_template_reproduces_v9_requests_by_endpoint(tmp_path: Path) -> None:
    await _check_v9_requests(tmp_path, _v9_request_options())


def test_readme_places_native_options_on_matching_instance_rows() -> None:
    guide = (_ROOT / "README.md").read_text(encoding="utf-8")
    budget = next(line for line in guide.splitlines() if "`extra_body.limit = 50`" in line)
    assert "[[providers.open_websearch.instances]]" in budget and 'endpoint = "search"' in budget
    firecrawl = guide.split("#### Firecrawl search and explicit fetch", 1)[1].split("\n#### ", 1)[0]
    assert "[[providers.firecrawl.instances]]" in firecrawl
    assert 'endpoint = "search"' in firecrawl and 'endpoint = "scrape"' in firecrawl


async def test_provider_default_migration_reproduces_v9_requests(tmp_path: Path) -> None:
    readme = (_ROOT / "README.md").read_text(encoding="utf-8")
    heading = "## Migrating provider request options\n"
    assert heading in readme
    section = readme.split(heading, 1)[1].split("\n## ", 1)[0]
    assert "docs/provider-rate-limits.md#native-request-options-and-costs" in section
    for warning in ("omitted", "cost", "asg doctor", "restart", "daemon", "clients"):
        assert warning in section.lower()

    (recipe,) = re.findall(r"^```toml\n(.*?)^```", section, re.S | re.M)
    pins = tomllib.loads(recipe)
    expected = _v9_request_options()
    assert json.dumps(pins, sort_keys=True) == json.dumps(expected, sort_keys=True)

    template = await _check_v9_requests(tmp_path, pins)
    engines: CaseKey = ("open_websearch", "search", "web")
    (command,) = re.findall(r"^asg (.+)$", section, re.M)
    request = request_from_args(build_parser().parse_args(shlex.split(command)))
    assert request == SearchRequest(
        ("retrieval",),
        providers={"open_websearch": (SearchEntry(extra_body={"limit": 7}, instance="search"),)},
    )
    assert isinstance(request, SearchRequest) and request.providers
    (entry,) = request.providers["open_websearch"]
    assert entry.extra_body is not None
    await check_example_request(
        tmp_path,
        template,
        engines,
        {"engines": _V9_ENGINES, "limit": 7},
        override=dict(entry.extra_body),
    )


def test_provider_option_migration_and_examples_match_runtime() -> None:
    readme = (_ROOT / "README.md").read_text(encoding="utf-8")
    _check_provider_option_migration(readme)
    section = readme.split("## Provider options\n", 1)[1].split("\n## ", 1)[0]
    _check_provider_option_defaults(section)

    parser = build_parser()
    commands = re.findall(r"^asg (.+)$", section, re.M)
    assert [request_from_args(parser.parse_args(shlex.split(line))) for line in commands] == [
        SearchRequest(
            ("retrieval",),
            providers={
                "parallel": (
                    SearchEntry(
                        extra_body={
                            "objective": "Find benchmark reports",
                            "advanced_settings": {"fetch_policy": {"timeout_seconds": 8}},
                        },
                        instance="search",
                    ),
                )
            },
        ),
        SearchRequest(
            ("retrieval",),
            providers={
                "parallel": (SearchEntry("search", {"mode": "fast"}),),
                "tavily": (SearchEntry("search", {"max_results": 5}),),
            },
            include_others=True,
        ),
        SearchRequest(
            ("retrieval",),
            providers={
                "semantic_scholar": (
                    SearchEntry("paper_search", {"year": "2024-2025", "limit": 5}),
                )
            },
        ),
        SearchRequest(
            question="retrieval",
            providers={"openai_main": (SearchEntry("web", {"temperature": 0.2}),)},
        ),
        URLFetchRequest(
            "https://example.org/", options={"firecrawl": FetchOverrides({"parsers": ["pdf"]})}
        ),
    ]


def _check_provider_option_migration(readme: str) -> None:
    heading = "### Provider options migration"
    assert heading in readme
    migration = readme.split(heading, 1)[1].split("\n## ", 1)[0]
    rows = [
        (provider, old, f"{endpoint}.{field}")
        for provider, old, endpoint, field in re.findall(
            r"^\| `([\w.]+)` \| `(\w+)` \| `(\w+)` \| `([\w.]+)` \|", migration, re.M
        )
    ]
    assert sorted(rows) == sorted((m.provider, m.legacy, m.replacement) for m in MIGRATIONS)
    assert rows == [
        ("providers.parallel", "mode", "search.extra_body.mode"),
        (
            "providers.parallel",
            "search_fetch_policy",
            "search.extra_body.advanced_settings.fetch_policy",
        ),
        (
            "providers.parallel",
            "extract_fetch_policy",
            "extract.extra_body.advanced_settings.fetch_policy",
        ),
        ("providers.firecrawl", "search_limit", "search.extra_body.limit"),
        ("providers.firecrawl", "search_highlights", "search.extra_body.highlights"),
        ("providers.firecrawl", "scrape_formats", "scrape.extra_body.formats"),
        ("providers.firecrawl", "scrape_parsers", "scrape.extra_body.parsers"),
        ("providers.open_websearch", "engines", "search.extra_body.engines"),
        ("providers.arxiv", "max_results", "query.extra_body.max_results"),
        ("providers.arxiv", "sort_by", "query.extra_body.sortBy"),
        ("providers.arxiv", "sort_order", "query.extra_body.sortOrder"),
    ]
    changelog = (_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    release = changelog.split("## [0.21.0]", 1)[1].split("\n## ", 1)[0]
    assert "breaking" in release.lower() and "README.md#provider-options-migration" in release


def _check_provider_option_defaults(section: str) -> None:
    blocks = re.findall(r"```toml\n(.*?)```", section, re.S)
    assert len(blocks) == 1
    data = tomllib.loads(blocks[0])
    sample = tomllib.loads((_ROOT / "config.example.toml").read_text(encoding="utf-8"))
    for name in ("openai_main", "parallel", "semantic_scholar", "unpaywall"):
        data["providers"][name] = sample["providers"][name] | data["providers"][name]
    data["providers"]["unpaywall"]["instances"][0]["enabled"] = True
    free = tomllib.loads((_ROOT / "config.youcom-free.fragment.toml").read_text(encoding="utf-8"))
    data["providers"].update(free["providers"])

    config = resolve_instances(data, builtin_definitions(), _stub_environment(data))
    web = {p.name: p for p in config.providers}
    assert web["youcom"].http_credentials[0].api_key is None
    assert web["parallel"].instances[0].defaults == {
        "mode": "turbo",
        "advanced_settings": {"fetch_policy": {"max_age_seconds": 3600, "timeout_seconds": 15}},
    }
    assert web["semantic_scholar"].instances[0].defaults == {"limit": 20}
    assert web["unpaywall"].instances[0].defaults == {}
    invocation = web["openai_main"].instances[0].invocation
    assert isinstance(invocation, LLMInvocation) and invocation.extra_body == {"temperature": 0.3}
    assert config.fetch_llm.public_pool.keys == (InstanceKey("openai_main", "processing"),)
    assert web["openai_main"].instances[1].defaults == {"temperature": 0}


def test_updated_provider_tables_in_readme_resolve() -> None:
    readme = (_ROOT / "README.md").read_text(encoding="utf-8")
    examples = re.findall(r"^```toml\n(.*?)^```", readme, re.S | re.M)
    sample = tomllib.loads((_ROOT / "config.example.toml").read_text(encoding="utf-8"))
    data = {
        "providers": {"openai_main": sample["providers"]["openai_main"]},
        "fetch_llm": sample["fetch_llm"],
    }
    for header in ("[providers.open_websearch]", "[providers.arxiv]"):
        (block,) = (example for example in examples if header in example)
        data["providers"].update(tomllib.loads(block)["providers"])
    data["providers"]["open_websearch"]["instances"][0]["enabled"] = True
    resolved = resolve_instances(data, builtin_definitions(), _stub_environment(data))
    assert _configured(resolved, "open_websearch").instances[0].defaults == {
        "engines": ["bing", "duckduckgo"]
    }
    arxiv = _configured(resolved, "arxiv")
    assert arxiv.http_credentials[0].options["query_fields"] == ("ti", "abs")
    assert arxiv.instances[0].defaults == {
        "max_results": 10,
        "sortBy": "relevance",
        "sortOrder": "descending",
    }


@pytest.mark.parametrize("case", ["fresh", "v9", "custom-direct"])
async def test_example_http_options_reach_runtime_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    data = load_toml(_ROOT / "config.example.toml")
    tables = data["providers"]
    assert isinstance(tables, dict)
    subset = {
        name: tables[name] for name in ("firecrawl", "zhihu", "arxiv", "unpaywall", "openai_main")
    }
    data["providers"] = subset
    firecrawl, zhihu, arxiv, unpaywall, chat = subset.values()
    assert firecrawl["use_proxy"] is True
    assert zhihu["use_proxy"] is False
    assert arxiv["use_proxy"] is unpaywall["use_proxy"] is chat["use_proxy"] is True
    assert all(
        "extra_body" not in t
        for t in (firecrawl["instances"][0], firecrawl["instances"][1], arxiv["instances"][0])
    )
    assert arxiv["query_fields"] == ["ti", "abs"]
    # Retain the example's policies; only one arXiv request is made per case.
    unpaywall["instances"][0]["enabled"] = True
    custom = case == "custom-direct"
    if case == "v9":
        firecrawl["instances"][0]["extra_body"] = {"limit": 10, "highlights": True}
        firecrawl["instances"][1]["extra_body"] = {"formats": ["markdown"], "parsers": []}
        arxiv["instances"][0]["extra_body"] = {
            "max_results": 10,
            "sortBy": "relevance",
            "sortOrder": "descending",
        }
    elif custom:
        for table in (firecrawl, arxiv, unpaywall, chat):
            table["use_proxy"] = False
        zhihu["use_proxy"] = True
        firecrawl["instances"][0]["extra_body"] = {"limit": 7, "highlights": False}
        firecrawl["instances"][1]["extra_body"] = {
            "formats": ["rawHtml", "markdown"],
            "parsers": ["pdf", "image"],
        }
        arxiv["query_fields"] = ["abs"]
        arxiv["instances"][0]["extra_body"] = {
            "max_results": 8,
            "sortBy": "lastUpdatedDate",
            "sortOrder": "ascending",
        }
    config = resolve_instances(
        data,
        builtin_definitions(),
        _stub_environment(data),
    )
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    requests: list[tuple[httpx.Request, bool]] = []
    clients: list[httpx.AsyncClient] = []
    atom = (_ROOT / "tests/fixtures/providers/academic/arxiv/search.xml").read_text()
    target = normalize_url("https://example.test/article")

    def client_factory(
        *, limits: httpx.Limits, trust_env: bool = True, verify: ssl.SSLContext | bool = True
    ) -> httpx.AsyncClient:
        assert limits.max_connections is None
        if not trust_env:
            assert isinstance(verify, ssl.SSLContext)
            assert verify.verify_mode == ssl.CERT_REQUIRED and verify.check_hostname

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append((request, trust_env))
            if request.url.host == "api.firecrawl.dev":
                payload = (
                    {"web": [{"url": str(target), "description": "Abstract"}]}
                    if request.url.path == "/v2/search"
                    else {"markdown": "Article"}
                )
                return httpx.Response(200, json={"success": True, "data": payload})
            if request.url.host == "developer.zhihu.com":
                return httpx.Response(200, json={"Code": 0, "Data": {"Items": []}})
            if request.url.host == "export.arxiv.org":
                return httpx.Response(200, text=atom)
            if request.url.host == "api.unpaywall.org":
                return httpx.Response(404)
            assert request.url.host == "api.openai.com"
            return httpx.Response(200, json={"choices": [{"message": {"content": "Reply"}}]})

        client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler), trust_env=trust_env, verify=verify
        )
        clients.append(client)
        return client

    runtime = await InstanceRuntime.build(
        config, RuntimePaths.from_home(tmp_path), http_client_factory=client_factory
    )
    try:
        directory = runtime.bindings.directory
        search = directory[InstanceKey("firecrawl", "search")].target
        assert isinstance(search, PooledWebProvider)
        hits = await search.search("graph transformers")
        assert [hit.url for hit in hits] == [str(target)]
        for endpoint in ("zhihu_search", "global_search"):
            branch = directory[InstanceKey("zhihu", endpoint)].target
            assert isinstance(branch, PooledWebProvider)
            assert await branch.search("graph transformers") == []
        fetch = directory[InstanceKey("firecrawl", "scrape")].target
        assert isinstance(fetch, PooledWebProvider)
        assert (await fetch.fetch(target)).content == "Article"
        paper = directory[InstanceKey("arxiv", "query")].target
        assert isinstance(paper, PooledAcademicProvider)
        assert len(await paper.search("graph transformers")) == 1
        assert runtime.bindings.resolver is not None
        assert await runtime.bindings.resolver.resolve("10.1000/example") is None
        model = directory[InstanceKey("openai_main", "web")].target
        assert isinstance(model, PooledLLMClient)
        assert (
            await model.complete_text(
                LLMInvocation("openai_main", "example-model"),
                [{"role": "user", "content": "Hello"}],
            )
            == "Reply"
        )
    finally:
        await runtime.aclose()
    assert len(clients) == 5 and all(client.is_closed for client in clients)
    assert len(requests) == 7
    assert all(
        mode is (custom if request.url.host == "developer.zhihu.com" else not custom)
        for request, mode in requests
    )
    by_path = {request.url.path: request for request, _ in requests}
    search_body: dict[str, object] = {"query": "graph transformers", "sources": ["web"]}
    scrape_body: dict[str, object] = {"url": str(target)}
    params = {
        "search_query": "(abs:graph) AND (abs:transformers)"
        if custom
        else "(ti:graph OR abs:graph) AND (ti:transformers OR abs:transformers)"
    }
    if case != "fresh":
        search_body.update(limit=7 if custom else 10, highlights=not custom)
        scrape_body.update(
            formats=["rawHtml", "markdown"] if custom else ["markdown"],
            parsers=["pdf", "image"] if custom else [],
        )
        params.update(
            max_results="8" if custom else "10",
            sortBy="lastUpdatedDate" if custom else "relevance",
            sortOrder="ascending" if custom else "descending",
        )
    assert json.loads(by_path["/v2/search"].content) == search_body
    assert json.loads(by_path["/v2/scrape"].content) == scrape_body
    assert dict(by_path["/api/query"].url.params) == params
    assert {"/api/v1/content/zhihu_search", "/api/v1/content/global_search"} <= by_path.keys()
    assert by_path["/v2/10.1000/example"].url.params["email"] == "docs@example.test"
    assert json.loads(by_path["/v1/chat/completions"].content)["model"] == "example-model"


@pytest.mark.parametrize("historical", [False, True], ids=["fresh", "v9"])
async def test_parallel_example_search_and_extract(tmp_path: Path, historical: bool) -> None:
    data = load_toml(_ROOT / "config.example.toml")
    web = data["providers"]
    assert isinstance(web, dict)
    parallel = web["parallel"]
    assert all("extra_body" not in row for row in parallel["instances"])
    if historical:
        for key, defaults in _V9_PARALLEL.items():
            role: Literal["web", "fetch"] = "web" if key == "search" else "fetch"
            template_row(data, ("parallel", key, role)).update(defaults)
    data["providers"] = {"parallel": parallel, "openai_main": web["openai_main"]}
    config = resolve_instances(data, builtin_definitions(), _stub_environment(data))
    requests: list[httpx.Request] = []
    fixtures = _ROOT / "tests/fixtures/providers/parallel"

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        filename = {"/v1/search": "search.json", "/v1/extract": "extract.json"}[request.url.path]
        return httpx.Response(200, content=(fixtures / filename).read_bytes())

    runtime = await InstanceRuntime.build(
        config,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    try:
        search = runtime.bindings.search_view[InstanceKey("parallel", "search")].target
        fetch = runtime.bindings.fetch_view[InstanceKey("parallel", "extract")].target
        assert isinstance(search, PooledWebProvider) and isinstance(fetch, PooledWebProvider)
        [hit] = await search.search("hello world")
        result = await fetch.fetch(normalize_url(hit.url))
        assert result.content == "# Parallel page\n\nFull page content."
    finally:
        await runtime.aclose()
    assert [str(request.url) for request in requests] == [
        "https://api.parallel.ai/v1/search",
        "https://api.parallel.ai/v1/extract",
    ]
    assert all(request.method == "POST" for request in requests)
    bodies = [json.loads(request.content) for request in requests]
    if historical:
        assert bodies == [PARALLEL_EXAMPLE_SEARCH, PARALLEL_EXAMPLE_FETCH]
    else:
        assert bodies == [
            {"search_queries": ["hello world"]},
            {"urls": ["https://example.com/parallel"], "advanced_settings": {"full_content": True}},
        ]


def test_example_config_loads_with_stub_secrets_and_readme_commands_match_cli_help() -> None:
    config_path = _ROOT / "config.example.toml"
    readme_path = _ROOT / "README.md"
    data = load_toml(config_path)
    registry = builtin_definitions()
    resolved = resolve_instances(data, registry, _stub_environment(data))

    assert resolved.providers
    for configured in resolved.providers:
        if configured.kind == "native":
            for row in configured.instances:
                assert row.endpoint is not None
                assert row.interface in registry[configured.name].endpoints[row.endpoint].bindings

    parallel = _configured(resolved, "parallel")
    assert _enabled(parallel) == {"web", "fetch"}
    assert dict(parallel.http_credentials[0].options) == {"api_url": "https://api.parallel.ai"}
    assert all(not row.defaults for row in parallel.instances)

    readme = readme_path.read_text(encoding="utf-8")
    documented = set(re.findall(r"^agent-search-gateway ([a-z][a-z-]*)\b", readme, re.M))
    assert documented == {
        "start",
        "stop",
        "doctor",
        "status",
        "search",
        "fetch",
    }

    parser = build_parser()
    action = next(item for item in parser._actions if isinstance(item, argparse._SubParsersAction))
    assert set(action.choices) == documented


def test_new_web_provider_examples_are_disabled_and_complete() -> None:
    data = load_toml(_ROOT / "config.example.toml")
    web = data["providers"]
    assert isinstance(web, dict)
    expected = {
        "baiduqianfan": ("https://qianfan.baidubce.com", "BAIDUQIANFAN_API_KEY"),
        "langsearch": ("https://api.langsearch.com", "LANGSEARCH_API_KEY"),
        "doubao": ("https://open.feedcoopapi.com/search_api", "DOUBAO_" + "API_KEY"),
        "youcom": ("https://ydc-index.io", "YDC_" + "API_KEY"),
        "keenable": ("https://api.keenable.ai", "KEENABLE_" + "API_KEY"),
        "open_websearch": ("http://127.0.0.1:3210", None),
        "zenrows": ("https://api.zenrows.com", "ZENROWS_API_KEY"),
        "decodo": ("https://data.decodo.com", "DECODO_API_KEY"),
    }
    assert set(expected) <= set(web)
    assert web["zenrows"]["credentials"][0]["max_concurrency"] == 5
    assert web["decodo"]["credentials"][0]["rate_limits"] == [{"requests": 10, "period_seconds": 1}]
    for name, (root, key_env) in expected.items():
        table = web[name]
        assert isinstance(table, dict)
        rows = table["instances"]
        assert [(row["endpoint"], row["interface"]) for row in rows] == [
            (case.endpoint, role)
            for case in ENDPOINT_CASES
            if case.provider == name
            for role in case.interfaces
        ]
        assert rows and all(row["enabled"] is False for row in rows)
        assert table["credentials"][0]["api_url"] == root
        if key_env is None:
            assert "api_key_env" not in table["credentials"][0]
        else:
            assert table["credentials"][0]["api_key_env"] == key_env


@pytest.mark.parametrize(
    "name", ["doubao", "youcom", "keenable", "open_websearch", "zenrows", "decodo"]
)
def test_new_web_example_resolves_without_new_credentials_and_can_be_enabled(name: str) -> None:
    data = load_toml(_ROOT / "config.example.toml")
    web = data["providers"]
    assert isinstance(web, dict)
    assert name in web
    environment = _stub_environment(data)
    for variable in (
        "DOUBAO_" + "API_KEY",
        "YDC_" + "API_KEY",
        "KEENABLE_" + "API_KEY",
        "ZENROWS_API_KEY",
        "DECODO_API_KEY",
    ):
        environment.pop(variable, None)
    resolved = resolve_instances(data, builtin_definitions(), environment)
    configured = _configured(resolved, name)
    assert configured.credentials == ()
    table = web[name]
    assert isinstance(table, dict)
    _enable_native_search_and_fetch({name: table})
    data["providers"] = {name: table, "openai_main": web["openai_main"]}
    key_env = table["credentials"][0].get("api_key_env")
    if isinstance(key_env, str):
        environment[key_env] = "x"
    enabled = resolve_instances(data, builtin_definitions(), environment)
    configured = _configured(enabled, name)
    assert _enabled(configured) == {"web", "fetch"}
    assert (configured.http_credentials[0].api_key is not None) is (name != "open_websearch")
    assert configured.http_credentials[0].api_key_env == key_env


@pytest.mark.parametrize(
    ("name", "base", "key_env", "gates"),
    [
        ("nimble", "https://api.nimbleway.com", "NIMBLE_API_KEY", {}),
        ("context_dev", "https://api.context.dev", "CONTEXT_DEV_API_KEY", {}),
        ("valyu", "https://api.valyu.ai", "VALYU_API_KEY", {}),
        ("epochal", "https://api.epochal.com", "EPOCHAL_API_KEY", {}),
        ("zenrows", "https://api.zenrows.com", "ZENROWS_API_KEY", {"max_concurrency": 5}),
        (
            "decodo",
            "https://data.decodo.com",
            "DECODO_API_KEY",
            {"rate_limits": [{"requests": 10, "period_seconds": 1}]},
        ),
        (
            "deepseek",
            "https://api.deepseek.com",
            "DEEPSEEK_API_KEY",
            {"rate_limits": [{"requests": 25, "period_seconds": 1}]},
        ),
    ],
)
@pytest.mark.parametrize("flag", ["web", "fetch"])
def test_opt_in_web_example_enables_one_capability(
    name: str, base: str, key_env: str, gates: dict[str, object], flag: str
) -> None:
    data = load_toml(_ROOT / "config.example.toml")
    web = data["providers"]
    assert isinstance(web, dict) and name in web
    table = web[name]
    assert table["credentials"] == [{"api_url": base, "api_key_env": key_env, **gates}]
    cases = [case for case in ENDPOINT_CASES if case.provider == name]
    assert table.keys() == {"credentials", "instances"}
    names = {("context_dev", "search"): "web_search"}
    assert table["instances"] == [
        {
            "name": names.get(
                (name, case.endpoint), role if len(case.interfaces) > 1 else case.endpoint
            ),
            "endpoint": case.endpoint,
            "interface": role,
            "enabled": False,
        }
        for case in cases
        for role in case.interfaces
    ]
    without_key = _stub_environment(data)
    del without_key[key_env]
    registry = builtin_definitions()
    disabled = resolve_instances(data, registry, without_key)
    assert _configured(disabled, name).credentials == ()

    [key] = operation_keys(name, flag)
    template_row(data, key)["enabled"] = True
    with pytest.raises(ConfigFailure, match=key_env):
        resolve_instances(data, registry, without_key)
    config = resolve_instances(data, registry, _stub_environment(data))
    provider = _configured(config, name)
    assert _enabled(provider) == {flag}
    member = provider.http_credentials[0]
    assert member.api_key_env == key_env
    assert [
        {"requests": window.requests, "period_seconds": window.period_seconds}
        for window in member.rate_policy.windows
    ] == gates.get("rate_limits", [])
    assert "academic" not in _enabled(_configured(config, "valyu"))


@pytest.mark.parametrize("search", [False, True])
@pytest.mark.parametrize("fetch", [False, True])
def test_apify_example_is_opt_in(search: bool, fetch: bool) -> None:
    data = load_toml(_ROOT / "config.example.toml")
    registry = builtin_definitions()
    environment = _stub_environment(data)
    key_env = "APIFY_API_TOKEN"
    environment.pop(key_env, None)
    disabled = resolve_instances(data, registry, environment)
    providers = {p.name: p for p in disabled.providers}
    assert "apify" in providers
    default = providers["apify"]
    assert not _enabled(default) and not default.credentials

    web = data["providers"]
    assert isinstance(web, dict)
    table = web["apify"]
    endpoints = {
        "search_api_url": "https://web-search.apify.actor",
        "fetch_api_url": "https://web-fetch.apify.actor",
    }
    assert table["credentials"] == [{**endpoints, "api_key_env": key_env}]
    table["instances"][0]["enabled"], table["instances"][1]["enabled"] = search, fetch
    environment[key_env] = "synthetic"
    config = resolve_instances(data, registry, environment)
    apify = _configured(config, "apify")
    assert ("web" in _enabled(apify), "fetch" in _enabled(apify)) == (search, fetch)
    if search or fetch:
        [member] = apify.http_credentials
        assert member.api_key_env == key_env
        assert dict(member.options) == endpoints
    else:
        assert apify.credentials == ()


@pytest.mark.parametrize("key_env", ["DEEPSEEK_API_KEY", "DOCS_DEEPSEEK_TOKEN"])
def test_deepseek_example_accepts_configured_environment_reference(key_env: str) -> None:
    data = load_toml(_ROOT / "config.example.toml")
    web = data["providers"]
    assert isinstance(web, dict) and "deepseek" in web
    table = web["deepseek"]
    environment = _stub_environment(data)
    environment.pop("DEEPSEEK_API_KEY", None)
    table["credentials"][0]["api_key_env"] = key_env
    environment.pop(key_env, None)
    registry = builtin_definitions()
    disabled = resolve_instances(data, registry, environment)
    provider = _configured(disabled, "deepseek")
    assert not _enabled(provider) and not provider.credentials

    # Enable only the parsed copy; the checked-in template stays opt-in.
    table["instances"][0]["enabled"] = table["instances"][1]["enabled"] = True
    environment[key_env] = "synthetic"
    enabled = resolve_instances(data, registry, environment)
    provider = _configured(enabled, "deepseek")
    assert _enabled(provider) == {"web", "fetch"}
    (member,) = provider.http_credentials
    assert member.api_key_env == key_env and member.api_key is not None
    assert dict(member.options) == {"api_url": "https://api.deepseek.com"}
    assert [(w.requests, w.period_seconds) for w in member.rate_policy.windows] == [(25, 1)]


@pytest.mark.parametrize(
    ("relative_path", "heading"),
    [
        ("README.md", "#### DeepSeek Search and Fetch"),
        ("docs/public-interface.md", "### DeepSeek Search and Fetch"),
    ],
)
def test_deepseek_usage_documents_configuration_and_native_contract(
    relative_path: str, heading: str
) -> None:
    document = (_ROOT / relative_path).read_text(encoding="utf-8")
    assert heading in document
    level = len(heading.split(" ", 1)[0])
    section = re.split(
        rf"^#{{1,{level}}} ", document.split(heading, 1)[1], maxsplit=1, flags=re.MULTILINE
    )[0]
    for token in (
        "[providers.deepseek]",
        "enabled",
        "`search`",
        "`fetch`",
        "api_key_env",
        "DEEPSEEK_API_KEY",
        "https://api.deepseek.com",
        "/v1/tools/search",
        "/v1/tools/fetch",
        "fetch.order",
        "128",
        "8192",
        "userinfo",
        "summary",
        "Markdown",
        "Judge",
        "Safety",
        "provider-rate-limits.md#deepseek-rate-limits-and-billing",
    ):
        assert token in section, (relative_path, token)

    commands = re.findall(r"^agent-search-gateway (.+)$", section, flags=re.MULTILINE)
    parser = build_parser()
    parsed = [request_from_args(parser.parse_args(shlex.split(command))) for command in commands]
    assert any(
        isinstance(req, SearchRequest) and req.providers == {"deepseek": (SearchEntry("search"),)}
        for req in parsed
    )
    assert URLFetchRequest("https://example.org/") in parsed


def test_deepseek_rate_reference_has_dated_native_sources() -> None:
    reference = (_ROOT / "docs/provider-rate-limits.md").read_text(encoding="utf-8")
    heading = "## DeepSeek rate limits and billing"
    assert heading in reference
    section = reference.split(heading, 1)[1].split("\n## ", 1)[0]
    for token in (
        "2026-12-13",
        "100",
        "25",
        "domain",
        "402",
        "429",
        "HTTP 200",
        "https://api-docs.deepseek.com/api/search/",
        "https://api-docs.deepseek.com/api/fetch/",
        "https://api-docs.deepseek.com/guides/search/",
    ):
        assert token in section, token


def test_academic_valyu_example_enables_paper_search_independently() -> None:
    data = load_toml(_ROOT / "config.example.toml")
    academic = data["providers"]
    assert isinstance(academic, dict) and "valyu" in academic
    table = academic["valyu"]
    key_env = "VALYU_API_KEY"
    assert table == {
        "instances": [
            {"name": "web", "interface": "web", "endpoint": "search", "enabled": False},
            {"name": "academic", "interface": "academic", "endpoint": "search", "enabled": False},
            {"name": "contents", "interface": "fetch", "endpoint": "contents", "enabled": False},
        ],
        "credentials": [{"api_url": "https://api.valyu.ai", "api_key_env": key_env}],
    }
    without_key = _stub_environment(data)
    del without_key[key_env]
    web_registry = builtin_definitions()
    disabled = resolve_instances(data, web_registry, without_key)
    assert _configured(disabled, "valyu").credentials == ()

    table["instances"][1]["enabled"] = True
    with pytest.raises(ConfigFailure, match=key_env):
        resolve_instances(data, web_registry, without_key)
    config = resolve_instances(data, web_registry, _stub_environment(data))
    provider = _configured(config, "valyu")
    assert _enabled(provider) == {"academic"}
    assert provider.http_credentials[0].api_key_env == key_env


def test_zhihu_example_explains_account_quotas_and_explicit_limits() -> None:
    example = (_ROOT / "config.example.toml").read_text(encoding="utf-8")
    section = example.split("[providers.zhihu]", 1)[1].split("\n[", 1)[0]
    assert "QPS" in section and "account quotas" in section
    assert "default_max_concurrency" not in section
    web = load_toml(_ROOT / "config.example.toml")["providers"]
    assert isinstance(web, dict)
    assert {"max_concurrency", "rate_limits", "min_interval_seconds"}.isdisjoint(web["zhihu"])
    [member] = web["zhihu"]["credentials"]
    assert "rate_limits" not in member and "min_interval_seconds" not in member


def test_langsearch_example_enables_search_with_its_member_rate_window() -> None:
    data = load_toml(_ROOT / "config.example.toml")
    web = data["providers"]
    assert isinstance(web, dict)
    assert "langsearch" in web
    table = web["langsearch"]
    data["providers"] = {"langsearch": table, "openai_main": web["openai_main"]}
    environment = _stub_environment(data)
    key_env = "LANGSEARCH_API_KEY"
    environment.pop(key_env, None)
    registry = builtin_definitions()
    disabled = _configured(resolve_instances(data, registry, environment), "langsearch")
    assert disabled.credentials == ()

    table["instances"][0]["enabled"] = True
    environment[key_env] = "example"
    enabled = _configured(resolve_instances(data, registry, environment), "langsearch")
    assert _enabled(enabled) == {"web"}
    [member] = enabled.http_credentials
    assert member.api_key_env == key_env
    assert [(w.requests, w.period_seconds) for w in member.rate_policy.windows] == [(5, 1)]
    assert member.max_concurrency is None
    assert member.rate_policy.min_interval_seconds is None


def test_baiduqianfan_example_can_enable_search_with_its_configured_key() -> None:
    data = load_toml(_ROOT / "config.example.toml")
    web = data["providers"]
    assert isinstance(web, dict)
    assert "baiduqianfan" in web
    table = web["baiduqianfan"]
    data["providers"] = {"baiduqianfan": table, "openai_main": web["openai_main"]}
    environment = _stub_environment(data)
    key_env = "BAIDUQIANFAN_API_KEY"
    environment.pop(key_env, None)
    registry = builtin_definitions()
    disabled = _configured(resolve_instances(data, registry, environment), "baiduqianfan")
    assert disabled.credentials == ()

    table["instances"][0]["enabled"] = True
    environment[key_env] = "example-service-key"
    enabled = _configured(resolve_instances(data, registry, environment), "baiduqianfan")
    assert [row.key.instance for row in enabled.instances if row.enabled] == ["web_search"]
    assert enabled.http_credentials[0].api_key_env == key_env
    assert (
        enabled.http_credentials[0].api_key is not None
        and enabled.http_credentials[0].api_key.reveal() == environment[key_env]
    )


@pytest.mark.parametrize(
    "source",
    [
        "README.md",
        "config.example.toml",
        "docs/youcom-free-mcp.md",
        "config.youcom-free.fragment.toml",
    ],
)
@pytest.mark.parametrize("existing_key", [False, True], ids=["no-key", "unused-environment-key"])
async def test_documented_youcom_mcp_example_builds_without_credentials(
    tmp_path: Path, source: str, existing_key: bool
) -> None:

    source_path = _ROOT / source
    assert source_path.is_file(), f"Missing free MCP configuration example: {source}"
    text = source_path.read_text(encoding="utf-8")
    if source_path.suffix == ".md":
        blocks = [
            block
            for block in re.findall(r"^```toml\n(.*?)^```", text, flags=re.MULTILINE | re.DOTALL)
            if "[providers.youcom]" in block and "https://api.you.com/mcp/free" in block
        ]
    elif source_path.name == "config.example.toml":
        match = re.search(
            r"^# BEGIN You.com free MCP replacement\n(.*?)^# END You.com free MCP replacement$",
            text,
            flags=re.MULTILINE | re.DOTALL,
        )
        blocks = (
            ["\n".join(line.removeprefix("# ") for line in match[1].splitlines())]
            if match is not None
            else []
        )
    else:
        blocks = [text]
    assert len(blocks) == 1, f"{source} must contain one free MCP replacement example"
    replacement = tomllib.loads(blocks[0])
    assert set(replacement) == {"providers"}
    assert set(replacement["providers"]) == {"youcom"}
    table = replacement["providers"]["youcom"]
    assert set(table) == {"credentials", "instances"}
    assert table["credentials"] == [{"api_url": "https://api.you.com/mcp/free"}]
    assert table["instances"] == [
        {"name": "search", "interface": "web", "endpoint": "search", "enabled": True},
        {"name": "contents", "interface": "fetch", "endpoint": "contents", "enabled": True},
    ]

    template = (_ROOT / "config.example.toml").read_text(encoding="utf-8")
    start = template.index("[providers.youcom]\n")
    end = template.index("\n[providers.", start + 1)
    paths = RuntimePaths.from_home(tmp_path)
    path = paths.config_file
    path.parent.mkdir(parents=True)
    path.write_text(template[:start] + blocks[0] + template[end:], encoding="utf-8")
    data = load_toml(path)
    defaults = tomllib.loads(template)
    defaults["providers"]["youcom"] = table
    assert data == defaults
    environment = _stub_environment(data)
    if existing_key:
        environment["YDC_API_KEY"] = "unused-environment-key"
    else:
        environment.pop("YDC_API_KEY", None)
    resolved = resolve_instances(data, builtin_definitions(), environment)
    assert_template_resolution(resolved, expected_template_instances(free_youcom=True))
    environment["PATH"] = fake_agent_path(tmp_path)
    assert (await run_doctor(paths, environ=environment)).exit_code == 0
    configured = _configured(resolved, "youcom")
    assert configured.name == "youcom"
    [credential] = configured.http_credentials
    assert credential.api_key_env is None
    assert credential.api_key is None
    assert dict(credential.options) == {"api_url": "https://api.you.com/mcp/free"}
    assert _enabled(configured) == {"web", "fetch"}
    requests: list[httpx.Request] = []

    def deny_http(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        raise AssertionError("Documented configuration assembly must not send HTTP")

    def client_factory(**kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(deny_http))

    runtime = await InstanceRuntime.build(
        resolved, RuntimePaths.from_home(tmp_path), http_client_factory=client_factory
    )
    try:
        search_provider = runtime.bindings.search_view[InstanceKey("youcom", "search")].target
        fetch_provider = runtime.bindings.fetch_view[InstanceKey("youcom", "contents")].target
        assert isinstance(search_provider, PooledWebProvider)
        assert isinstance(fetch_provider, PooledWebProvider)
        assert search_provider.name == fetch_provider.name == "youcom"
        assert search_provider is not fetch_provider
        assert search_provider._pool is fetch_provider._pool
    finally:
        await runtime.aclose()
    assert requests == []


@pytest.mark.parametrize(
    ("relative_path", "heading"),
    [
        ("README.md", "#### ZenRows and Decodo"),
        ("docs/public-interface.md", "### ZenRows and Decodo"),
    ],
)
def test_zenrows_decodo_usage_documents_opt_in_and_manual_migration(
    relative_path: str, heading: str
) -> None:
    document = (_ROOT / relative_path).read_text(encoding="utf-8")
    assert heading in document
    level = len(heading.split(" ", 1)[0])
    section = re.split(
        rf"^#{{1,{level}}} ", document.split(heading, 1)[1], maxsplit=1, flags=re.MULTILINE
    )[0]
    for token in (
        "https://api.zenrows.com",
        "https://data.decodo.com",
        "ZENROWS_API_KEY",
        "DECODO_API_KEY",
        "api_key_env",
        "credentials",
        "credential_strategy",
        "use_proxy",
        "[[providers.zenrows.instances]]",
        "`apikey`",
        "`response_type`",
        'endpoint = "fetch"',
        "`search` and `scrape`",
        "--providers",
        "restart",
        "Basic",
        "Web Data API",
        "Bearer",
        "search_results",
        "organic",
        "First. Second.",
        "`First.`",
        "extra_body.limit",
        "extra_body.main_content",
        "2026-12-23",
    ):
        assert token in section, (relative_path, token)


@pytest.mark.parametrize("relative_path", ["README.md", "docs/public-interface.md"])
def test_dblp_migration_and_disable_guidance(relative_path: str) -> None:
    document = (_ROOT / relative_path).read_text(encoding="utf-8")
    section = document.partition("### Migrating dblp to v1\n")[2].split("\n##", 1)[0]
    for token in (
        "https://api.dblp.org/v1/search/publ/api",
        "existing",
        "extra_body.app",
        "min_interval_seconds",
        "rate_limits",
        "anonymous",
        "enabled = false",
        "restart",
        "2026-12-23",
    ):
        assert token in section, (relative_path, token)


def test_readme_dblp_policies_match_template() -> None:
    readme = (_ROOT / "README.md").read_text(encoding="utf-8")
    section = readme.split("## Academic paper search\n", 1)[1].split("\n## ", 1)[0]
    blocks = re.findall(r"^```toml\n(.*?)^```", section, re.S | re.M)
    [anonymous, identified] = [
        tomllib.loads(block)["providers"]["dblp"] for block in blocks if "[providers.dblp]" in block
    ]
    source = (_ROOT / "config.example.toml").read_text(encoding="utf-8")
    assert identified == tomllib.loads(source)["providers"]["dblp"]
    assert anonymous["instances"] == [
        {"name": "search_publ", "interface": "academic", "endpoint": "search_publ", "enabled": True}
    ]
    [credential] = anonymous["credentials"]
    assert credential == {
        "api_url": identified["credentials"][0]["api_url"],
        **anonymous_dblp_rates(source),
    }


def test_dblp_decodo_live_commands_select_only_requested_cases() -> None:
    guide = (_ROOT / "tests/integration/README.md").read_text(encoding="utf-8")
    section = guide.partition("## dblp and Decodo\n")[2].split("\n## ", 1)[0]
    blocks = re.findall(r"^```bash\n(.*?)^```", section, re.S | re.M)
    collect, dblp, decodo = [shlex.split(block.replace("\\\n", " ")) for block in blocks]
    nodes = [
        "tests/integration/test_live_dblp.py",
        "tests/integration/test_live_zenrows_decodo.py::test_live_search[decodo]",
        "tests/integration/test_live_zenrows_decodo.py::test_live_fetch[decodo]",
    ]
    assert collect[0] == "WEB_SEARCH_RUN_INTEGRATION=0"
    assert collect[collect.index("--collect-only") + 1 :] == nodes
    for command, selected in ((dblp, nodes[:1]), (decodo, nodes[1:])):
        assert command[0] == "WEB_SEARCH_RUN_INTEGRATION=1"
        assert [arg for arg in command if arg.startswith("-r")] == ["-rPs"]
        assert command[command.index("-rPs") + 1 :] == selected


def test_readme_documents_new_web_provider_configuration_contracts() -> None:
    readme = (_ROOT / "README.md").read_text(encoding="utf-8")
    for name in ("Doubao", "You.com", "Keenable", "open-webSearch", "ZenRows", "Decodo"):
        assert f"| {name} | yes | yes |" in readme
    for token in (
        "https://open.feedcoopapi.com/search_api",
        "https://ydc-index.io",
        "https://api.keenable.ai",
        "http://127.0.0.1:3210",
        "DOUBAO_" + "API_KEY",
        "YDC_" + "API_KEY",
        "KEENABLE_" + "API_KEY",
        "[providers.open_websearch]",
        "engines",
        "ALLOWED_SEARCH_ENGINES",
        "DEFAULT_SEARCH_ENGINE",
        "partialFailures",
    ):
        assert token in readme


@pytest.mark.parametrize("case", ["fresh", "v9-engines", "pinned-50"])
async def test_open_websearch_example_engine_options(tmp_path: Path, case: str) -> None:
    data = load_toml(_ROOT / "config.example.toml")
    web = data["providers"]
    assert isinstance(web, dict)
    assert "open_websearch" in web
    table = web["open_websearch"]
    assert isinstance(table, dict)
    engines = _V9_ENGINES
    assert "engines" not in table
    assert "extra_body" not in table["instances"][0]
    assert len(engines) == len(set(engines))
    assert table["instances"][0]["enabled"] is False and table["instances"][1]["enabled"] is False
    if case != "fresh":
        table["instances"][0]["extra_body"] = {"engines": engines.copy()}
    if case == "pinned-50":
        table["instances"][0]["extra_body"]["limit"] = 50
    table["instances"][0]["enabled"] = True
    data["providers"] = {"open_websearch": table, "openai_main": web["openai_main"]}
    resolved = resolve_instances(data, builtin_definitions(), _stub_environment(data))
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "status": "ok",
                "data": {
                    "results": [
                        {
                            "url": "https://example.com/docs",
                            "title": "Docs",
                            "description": "Reference",
                        }
                    ]
                },
            },
        )

    def client_factory(**kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    runtime = await InstanceRuntime.build(
        resolved, RuntimePaths.from_home(tmp_path), http_client_factory=client_factory
    )
    try:
        provider = runtime.bindings.search_view[InstanceKey("open_websearch", "search")].target
        assert isinstance(provider, PooledWebProvider)
        hits = await provider.search("documentation")
        assert [hit.url for hit in hits] == ["https://example.com/docs"]
    finally:
        await runtime.aclose()
    [request] = requests
    assert request.method == "POST"
    assert request.url == httpx.URL("http://127.0.0.1:3210/search")
    expected: dict[str, object] = {"query": "documentation"}
    if case != "fresh":
        expected["engines"] = engines
    if case == "pinned-50":
        expected["limit"] = 50
    assert json.loads(request.content) == expected


def test_example_timeout_does_not_change_runtime_default() -> None:
    data = load_toml(_ROOT / "config.example.toml")
    assert resolve_retry_policy(data).request_timeout_seconds == 180.0
    assert resolve_retry_policy({}).request_timeout_seconds == 30.0


def test_example_provider_selection_omits_only_requested_templates() -> None:
    data = load_toml(_ROOT / "config.example.toml")
    web = data["providers"]
    assert isinstance(web, dict)
    registered = set(builtin_definitions())
    omitted = {"scrapingdog", "scrapegraphai"}
    assert omitted <= registered
    expected = registered - omitted
    assert len(expected) == 38
    assert set(web) & registered == expected
    resolved = resolve_instances(data, builtin_definitions(), _stub_environment(data))
    assert {
        provider.name for provider in resolved.providers if provider.name in registered
    } == expected


def test_example_config_and_readme_document_all_new_provider_contracts() -> None:
    data = load_toml(_ROOT / "config.example.toml")
    registry = builtin_definitions()
    resolved = resolve_instances(data, registry, _stub_environment(data))
    web = data.get("providers")
    assert isinstance(web, dict)

    registered_names = {
        "brightdata",
        "scrape_do",
        "zenrows",
        "decodo",
        "scrapingdog",
        "scrapegraphai",
        "scraperapi",
        "scrapingant",
        "serpapi",
        "jina",
        "yuanbao",
        "zhihu",
    }
    omitted_names = {"scrapingdog", "scrapegraphai"}
    example_names = registered_names - omitted_names
    assert omitted_names.isdisjoint(web)
    assert example_names <= set(web)
    assert "apify" in web
    assert "scrape" not in web

    by_name = {item.name: item for item in resolved.providers}
    assert by_name["brightdata"].http_credentials[0].api_key_env == "BRIGHTDATA_API_KEY"
    assert dict(by_name["brightdata"].http_credentials[0].options) == {
        "api_url": "https://ub.api.brightdata.com",
        "search_zone": "example_serp_zone",
        "fetch_zone": "example_unlocker_zone",
    }
    assert dict(by_name["scrape_do"].http_credentials[0].options) == {
        "api_url": "https://api.scrape.do"
    }

    for name, api_url, expected_env_name in (
        ("yuanbao", "https://api.wsa.cloud.tencent.com", "YUANBAO_API_KEY"),
        ("zhihu", "https://developer.zhihu.com", "ZHIHU_ACCESS_SECRET"),
    ):
        assert dict(by_name[name].http_credentials[0].options) == {"api_url": api_url}
        assert by_name[name].http_credentials[0].api_key_env == expected_env_name

    expected_capabilities = {
        "brightdata": (True, True),
        "scrape_do": (True, True),
        "zenrows": (True, True),
        "decodo": (True, True),
        "scrapingdog": (True, True),
        "scrapegraphai": (True, True),
        "scraperapi": (True, True),
        "scrapingant": (False, True),
        "serpapi": (True, False),
        "jina": (False, True),
        "yuanbao": (True, False),
        "zhihu": (True, False),
    }
    for name, (search, fetch) in expected_capabilities.items():
        if name in example_names:
            configured = by_name[name]
            flags = (False, False) if name in {"zenrows", "decodo"} else (search, fetch)
            assert ("web" in _enabled(configured), "fetch" in _enabled(configured)) == flags
        registration = registry.get(name)
        assert registration is not None
        roles = {role for endpoint in registration.endpoints.values() for role in endpoint.bindings}
        assert ("web" in roles, "fetch" in roles) == (search, fetch)
        assert (registration.authentication == "required") is (name != "jina")

    credentialless_names = {"jina"}
    credentialed_names = example_names - credentialless_names
    for name in credentialed_names:
        raw = web[name]
        assert isinstance(raw, dict)
        api_key_env = raw["credentials"][0].get("api_key_env")
        assert isinstance(api_key_env, str)
        assert api_key_env.strip()
        registration = registry[name]
        assert registration.authentication == "required"
        configured = by_name[name]
        if name in {"zenrows", "decodo"}:
            assert configured.credentials == ()
        else:
            assert configured.http_credentials[0].api_key_env == api_key_env
            assert configured.http_credentials[0].api_key is not None

    jina_raw = web["jina"]
    assert isinstance(jina_raw, dict)
    assert "api_key_env" not in jina_raw["credentials"][0]
    jina_registration = registry["jina"]
    assert jina_registration.authentication == "none"
    jina = by_name["jina"]
    assert jina.http_credentials[0].api_key_env is None
    assert jina.http_credentials[0].api_key is None
    assert dict(jina.http_credentials[0].options) == {"api_url": "https://r.jina.ai"}

    readme = (_ROOT / "README.md").read_text(encoding="utf-8")
    expected_rows = {
        "Bright Data": ("yes", "yes"),
        "Scrape.do": ("yes", "yes"),
        "ZenRows": ("yes", "yes"),
        "Decodo": ("yes", "yes"),
        "ScrapingDog": ("yes", "yes"),
        "ScrapeGraphAI": ("yes", "yes"),
        "ScraperAPI": ("yes", "yes"),
        "ScrapingAnt": ("no", "yes"),
        "SerpApi": ("yes", "no"),
        "Jina Reader": ("no", "yes"),
        "Yuanbao": ("yes", "no"),
        "Zhihu": ("yes", "no"),
        "Baidu Qianfan": ("yes", "no"),
        "LangSearch": ("yes", "no"),
        "Nimble": ("yes", "yes"),
        "Context.dev": ("yes", "yes"),
        "Valyu": ("yes", "yes"),
        "Apify": ("yes", "yes"),
        "DeepSeek": ("yes", "yes"),
        "alphaXiv": ("no", "yes"),
        "Epochal": ("yes", "yes"),
    }
    for display_name, (search_label, fetch_label) in expected_rows.items():
        assert f"| {display_name} | {search_label} | {fetch_label} |" in readme
    assert "Only providers that require credentials use `api_key_env`" in readme
    assert "Each actual Jina Reader request sends `X-No-Cache: true`" in readme
    assert "does not bypass content already prepared by the gateway" in readme
    assert "no force-refresh option" in readme


def test_example_tinyfish_uses_documented_public_endpoints() -> None:
    data = load_toml(_ROOT / "config.example.toml")
    resolved = resolve_instances(data, builtin_definitions(), _stub_environment(data))
    tinyfish = _configured(resolved, "tinyfish")

    assert dict(tinyfish.http_credentials[0].options) == {
        "search_api_url": "https://api.search.tinyfish.ai",
        "fetch_api_url": "https://api.fetch.tinyfish.ai",
    }


def test_serp_wrapper_limitation_is_visible_in_readme_and_provider_configuration() -> None:
    readme = (_ROOT / "README.md").read_text(encoding="utf-8")
    heading = "#### Known provider limitations"
    assert heading in readme
    limitations = readme.split(heading, 1)[1].split("\n## ", 1)[0]
    for marker in (
        "ScraperAPI",
        "Scrape.do",
        "google.com/goto",
        "deduplication",
        "`fetch`",
        "enabled = false",
        "`scrape` instances",
        "https://github.com/Dingxingdi/agent-search-gateway/issues/74",
    ):
        assert marker in limitations

    example = (_ROOT / "config.example.toml").read_text(encoding="utf-8")
    for provider in ("scraperapi", "scrape_do"):
        block = example.split(f"[providers.{provider}]\n", 1)[1].split("\n[", 1)[0]
        assert "google.com/goto" in block
        assert "README.md#known-provider-limitations" in block


@pytest.mark.parametrize("custom", [False, True], ids=["example", "custom"])
async def test_tinyfish_example_and_custom_endpoints_reach_the_runtime_http_boundary(
    tmp_path: Path,
    custom: bool,
) -> None:
    data = load_toml(_ROOT / "config.example.toml")
    web = data["providers"]
    assert isinstance(web, dict)
    tinyfish = web["tinyfish"]
    assert isinstance(tinyfish, dict)
    if custom:
        tinyfish["credentials"][0]["search_api_url"] = "https://tinyfish.example.test/proxy/search"
        tinyfish["credentials"][0]["fetch_api_url"] = "https://tinyfish.example.test/proxy/fetch"
    data["providers"] = {"tinyfish": tinyfish, "openai_main": web["openai_main"]}
    env = _stub_environment(data)
    resolved = resolve_instances(data, builtin_definitions(), env)
    requests: list[httpx.Request] = []
    target = normalize_url("https://example.test/article")

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "GET":
            return httpx.Response(
                200,
                json={"results": [{"url": str(target), "title": "Title", "snippet": "Abstract"}]},
                request=request,
            )
        return httpx.Response(
            200,
            json={"results": [{"url": str(target), "text": "Fetched content"}]},
            request=request,
        )

    def client_factory(**kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    runtime = await InstanceRuntime.build(
        resolved, RuntimePaths.from_home(tmp_path), http_client_factory=client_factory
    )
    try:
        search_provider = runtime.bindings.search_view[InstanceKey("tinyfish", "search")].target
        fetch_provider = runtime.bindings.fetch_view[InstanceKey("tinyfish", "fetch")].target
        assert isinstance(search_provider, PooledWebProvider)
        assert isinstance(fetch_provider, PooledWebProvider)
        assert search_provider is not fetch_provider
        assert search_provider._pool is fetch_provider._pool
        hits = await search_provider.search("hello world & docs")
        assert len(hits) == 1 and hits[0].url == str(target)
        candidate = await fetch_provider.fetch(target)
        assert candidate.content == "Fetched content"
    finally:
        await runtime.aclose()

    search_request, fetch_request = requests
    search_endpoint = (
        "https://tinyfish.example.test/proxy/search" if custom else "https://api.search.tinyfish.ai"
    )
    fetch_endpoint = (
        "https://tinyfish.example.test/proxy/fetch" if custom else "https://api.fetch.tinyfish.ai"
    )
    assert search_request.method == "GET"
    assert search_request.url.copy_with(query=None) == httpx.URL(search_endpoint)
    assert dict(search_request.url.params) == {"query": "hello world & docs"}
    assert search_request.headers["X-API-Key"] == env["TINYFISH_API_KEY"]
    assert fetch_request.method == "POST"
    assert fetch_request.url == httpx.URL(fetch_endpoint)
    assert fetch_request.headers["X-API-Key"] == env["TINYFISH_API_KEY"]
    assert json.loads(fetch_request.content) == {
        "urls": [str(target)],
        "format": "markdown",
        "links": False,
        "image_links": False,
    }
