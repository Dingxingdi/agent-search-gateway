"""Build isolated opt-in probes from this checkout's public configuration example."""

import re
import shutil
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import replace
from functools import cache
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlsplit

import httpx
import pytest

from agent_search_gateway.config.connections import AgentCredential, _validate_http_url
from agent_search_gateway.config.declarations import parse_declarations
from agent_search_gateway.config.loader import load_toml, resolve_retry_policy
from agent_search_gateway.config.resolve import ResolvedConfig, resolve_config
from agent_search_gateway.config.validation import can_display_env_name
from agent_search_gateway.contracts.execution import NativeAdapters
from agent_search_gateway.contracts.instances import EndpointBinding, InstanceKey
from agent_search_gateway.contracts.options import PreparedOptions, prepare_options
from agent_search_gateway.credentials.rate_limit import RateGate, make_rate_gate
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ConfigFailure, ErrorCode
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.providers.agent.runner import AntigravityRunner
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime.resources import _create_adapter, build_agent, native_adapter_key
from tests.support.instance_config import unused_web
from tests.support.native_config import resolve_with_postprocessor

TEMPLATE = Path(__file__).resolve().parents[2] / "config.example.toml"


@cache
def _example(path: Path) -> dict[str, Any]:
    # Cache only public TOML. Never cache a selected credential or the environment.
    return load_toml(path)


def provider_template(name: str) -> dict[str, Any]:
    providers = _example(TEMPLATE)["providers"]
    if name not in providers:
        raise ConfigFailure(ErrorCode.CONFIG_ERROR, f"Missing provider {name} in template")
    return deepcopy(cast(dict[str, Any], providers[name]))


def selected_template(key: InstanceKey) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate names and select the exact row from a fresh copy of the provider."""
    provider = provider_template(key.provider)
    catalog = builtin_definitions()
    (declaration,) = parse_declarations({"providers": {key.provider: provider}}, catalog)
    for instance in declaration.instances:
        if instance.key == key:
            row = provider["instances"][instance.order]
            row["enabled"] = True
            provider["instances"] = [row]
            return provider, row
    raise ConfigFailure(
        ErrorCode.CONFIG_ERROR, f"Missing {key.provider}/{key.instance} in template"
    )


MixedGroup = Literal["openai", "cross"]


def mixed_config(env: Mapping[str, str], group: MixedGroup) -> ResolvedConfig:
    """Resolve two explicitly confirmed processing instances on one gateway."""
    capability = "Chat and Responses" if group == "openai" else "cross-protocol"
    missing = f"{capability} unverified (zero attempts)"
    if env.get("WEB_SEARCH_RUN_INTEGRATION") != "1":
        pytest.skip(missing)
    path = env.get("ASG_LIVE_MIXED_CONFIG", "").strip()
    names = env.get(f"ASG_LIVE_MIXED_{group.upper()}", "").split(",")
    if not path or len(names) != 2 or len(set(names)) != 2 or not all(names):
        pytest.skip(f"{missing}: no confirmed gateway and pair")

    # Load a private copy once per case. Never cache it or consult default settings.
    local: dict[str, Any] = load_toml(Path(path))
    catalog = builtin_definitions()
    declarations = parse_declarations(local, catalog)
    if len(declarations) != 1 or declarations[0].kind != "llm":
        pytest.skip(f"{missing}: expected one LLM provider")
    (gateway,) = declarations
    pair = [row for row in gateway.instances if row.key.instance in names]
    if len(pair) != 2 or any(not row.enabled or row.interface != "processing" for row in pair):
        pytest.skip(f"{missing}: need two enabled processing instances")
    if group == "openai":
        if {row.endpoint for row in pair} != {"chat_completions", "responses"}:
            pytest.skip(missing)
    elif pair[0].protocol == pair[1].protocol:
        pytest.skip(missing)

    provider = local["providers"][gateway.name]
    members = provider.get("credentials", [])
    bases: set[str] = set()
    for member in members:
        if not member.get("api_url") or not member.get("api_key_env"):
            pytest.skip(f"{missing}: incomplete gateway member")
        _validate_live_base(member["api_url"], "Gateway base URL")
        bases.add(member["api_url"].rstrip("/"))
    if len(bases) != 1:
        pytest.skip(f"{missing}: expected one shared gateway base")
    selected: dict[str, str] = {}
    for member in members:
        ref = member["api_key_env"]
        key = env.get(ref, "")
        if not key.strip():
            pytest.skip(f"{missing}: missing member credential")
        selected[ref] = key

    provider["instances"] = [provider["instances"][row.order] for row in pair]
    public_name = "unused-web"
    while public_name in names:
        public_name += "-"
    provider["instances"].append(unused_web(public_name))
    refs = [{"provider": gateway.name, "instance": row.key.instance} for row in pair]
    template = _example(TEMPLATE)
    return resolve_config(
        {
            "providers": {gateway.name: provider},
            "fetch_llm": {"providers": refs},
            "retry": {**template["retry"], **local.get("retry", {})},
            "input_limits": {**template["input_limits"], **local.get("input_limits", {})},
        },
        catalog,
        selected,
    )


def key_env(name: str) -> str:
    """Read the reference only. Collection must never touch live credentials."""
    ref = provider_template(name)["credentials"][0]["api_key_env"]
    assert isinstance(ref, str) and ref.strip(), f"Missing key reference for {name}"
    return ref


def required_env(env: Mapping[str, str], ref: str) -> str:
    """Check an opt-in prerequisite only when executing the selected probe."""
    value = env.get(ref, "")
    if not value.strip():
        name = ref if can_display_env_name(ref) else "Required variable"
        pytest.skip(f"{name} is missing or blank (zero attempts)")
    return value


def _retry_options(timeout: float | None, attempts: int | None) -> dict[str, object]:
    retry = dict(_example(TEMPLATE)["retry"])
    if timeout is not None:
        retry["request_timeout_seconds"] = timeout
    if attempts is not None:
        retry["max_attempts"] = attempts
    return retry


def live_retry(*, timeout: float, attempts: int | None = None) -> RetryPolicy:
    return resolve_retry_policy({"retry": _retry_options(timeout, attempts)})


def input_limit(field: str) -> int:
    cap = _example(TEMPLATE)["input_limits"][field]
    assert type(cap) is int and cap > 0
    return cap


def chat_settings(
    env: Mapping[str, str], *, allow_template: bool = False
) -> tuple[SecretValue, str, str]:
    """Keep the two Chat Completions probes on the same explicitly selected service."""
    custom = ("ASG_LIVE_LLM_KEY_ENV", "ASG_LIVE_LLM_MODEL", "ASG_LIVE_LLM_BASE_URL")
    if any(field in env for field in custom):
        if missing := [field for field in custom if not env.get(field, "").strip()]:
            pytest.skip(f"Missing {', '.join(missing)} (zero attempts)")
        ref, model, base = (env[field].strip() for field in custom)
    elif "OPENROUTER_API_KEY" in env or not allow_template:
        ref = "OPENROUTER_API_KEY"
        model = env.get("OPENROUTER_MODEL") or "openrouter/free"
        base = env.get("OPENROUTER_BASE_URL") or "https://openrouter.ai/api"
    else:
        # Preserve the large-input probe's existing OpenAI fallback.
        example, row = selected_template(InstanceKey("openai_main", "web"))
        ref = example["credentials"][0]["api_key_env"]
        model = env.get("OPENAI_MODEL") or row["model"]
        base = (
            env.get("OPENAI_BASE_URL")
            or env.get("OPENAI_API_URL")
            or example["credentials"][0]["api_url"]
        )
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", ref):
        pytest.fail("Expected a key environment variable name", pytrace=False)
    _validate_live_base(base, "Chat Completions base URL")
    return SecretValue(required_env(env, ref)), model, base


def _validate_live_base(base: str, label: str) -> None:
    _validate_http_url(base, label)
    # Live probes only accept a clean service base, even when the client supports queries.
    if urlsplit(base).username is not None or any(c in base for c in "?#\\"):
        raise ConfigFailure(ErrorCode.CONFIG_ERROR, f"Invalid {label}")


def build_live_config(
    key: InstanceKey,
    env: Mapping[str, str],
    *,
    attempts: int | None = None,
    timeout: float | None = None,
    extra_body: Mapping[str, object] | None = None,
    omit_extra_body_keys: tuple[str, ...] = (),
    credential: Mapping[str, object] | None = None,
    use_proxy: bool | None = None,
    anonymous: bool = False,
    expected_base: str | None = None,
    expected_endpoint: str | None = None,
) -> ResolvedConfig:
    """Use one template member and only the requested instance, even if opt-in.

    The production resolver checks registered capabilities and native options.
    A synthetic postprocessor satisfies the Fetch contract without a live LLM.
    Request observers separately check intended destinations, payloads and counts.
    """
    template = _example(TEMPLATE)
    provider, row = selected_template(key)
    if expected_endpoint is not None and row.get("endpoint") != expected_endpoint:
        raise ConfigFailure(ErrorCode.CONFIG_ERROR, "Unexpected live template endpoint")
    if expected_base is not None and provider["credentials"][0].get("api_url") != expected_base:
        raise ConfigFailure(ErrorCode.CONFIG_ERROR, "Unexpected live template base")
    for field in omit_extra_body_keys:
        row.get("extra_body", {}).pop(field, None)
    if extra_body:
        row.setdefault("extra_body", {}).update(extra_body)
    if use_proxy is not None:
        provider["use_proxy"] = use_proxy

    selected: dict[str, str] = {}
    if "credentials" in provider:
        member = provider["credentials"][0]
        if credential:
            member.update(credential)
        provider["credentials"] = [member]
        if key.provider != "antigravity":
            if anonymous:
                member.pop("api_key_env", None)
            for field in ("api_key_env", "contact_email_env"):
                if ref := member.get(field):
                    selected[ref] = required_env(env, ref)

    return resolve_with_postprocessor(
        {
            "providers": {key.provider: provider},
            "retry": _retry_options(timeout, attempts),
            "input_limits": template["input_limits"],
        },
        selected,
    )


def live_agent(env: Mapping[str, str]) -> tuple[AntigravityRunner, str | None, int]:
    """Build a one-member runner for the template's Web probe, with no fallback."""
    config = build_live_config(InstanceKey("antigravity", "web"), env, attempts=1)
    (provider,) = (p for p in config.providers if p.kind == "agent")
    (row,) = provider.instances
    (member,) = provider.credentials
    assert isinstance(member, AgentCredential)
    command = shutil.which(member.command, path=env.get("PATH", ""))
    if command is None:
        pytest.skip("Configured Agent command is not installed (zero attempts)")

    proxies = (
        name
        for upper in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")
        for name in (upper, upper.lower())
        if name in env
    )
    selected = replace(
        member,
        command=command,
        timeout_seconds=min(120.0, member.timeout_seconds),
        pass_env=tuple(dict.fromkeys((*member.pass_env, *proxies))),
    )
    cap = config.input_limits.agent_prompt_bytes
    runner = build_agent(replace(provider, credentials=(selected,)), config.retry, cap)
    return runner, row.model, cap


def probe_headers_match(request: httpx.Request, *, auth: tuple[str, str] | None = None) -> bool:
    """Permit only HTTPX's ordinary headers and the selected authentication field."""
    headers = request.headers
    if headers.get_list("host") != [request.url.netloc.decode("ascii")]:
        return False
    allowed = {"host", "accept", "accept-encoding", "connection", "user-agent"}
    if auth is not None:
        field, value = auth
        if headers.get_list(field) != [value]:
            return False
        if headers.get_list("content-type") != ["application/json"]:
            return False
        allowed.update({field, "content-type", "content-length"})
    return set(headers) <= allowed


def direct_client(
    config: ResolvedConfig,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    event_hooks: Mapping[str, list[Callable[..., Any]]] | None = None,
) -> httpx.AsyncClient:
    """Use the selected provider's proxy setting when making direct requests."""
    (provider,) = (p for p in config.providers if p.kind == "native")
    return httpx.AsyncClient(
        trust_env=transport is None and provider.use_proxy,
        limits=httpx.Limits(max_connections=None),
        transport=transport,
        follow_redirects=False,
        event_hooks=event_hooks,
    )


def direct_adapters(
    config: ResolvedConfig, client: httpx.AsyncClient, *, rate_gate: RateGate | None = None
) -> tuple[NativeAdapters, PreparedOptions | None]:
    """Bind adapter-level probes to their instrumented client, using runtime factories."""
    (provider,) = (p for p in config.providers if p.kind == "native")
    (member,) = provider.http_credentials
    (instance,) = provider.instances
    assert instance.enabled and isinstance(instance.binding, EndpointBinding)
    key = native_adapter_key(instance)
    executor = HttpExecutor(
        client,
        config.retry,
        provider_name=provider.name,
        rate_gate=rate_gate or make_rate_gate(member.rate_policy),
    )
    adapter = _create_adapter(provider.name, key[1], instance.binding, member, executor)
    options = (
        prepare_options(
            instance.policy, instance.defaults, {}, transport_kinds=provider.transport_kinds
        )
        if instance.policy
        else None
    )
    return NativeAdapters(endpoints={key: adapter}), options
