"""Build isolated opt-in probes from this checkout's public configuration example."""

import re
from collections.abc import Callable, Mapping
from copy import deepcopy
from functools import cache
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

import httpx
import pytest

from agent_search_gateway.config.connections import _validate_http_url
from agent_search_gateway.config.declarations import parse_declarations
from agent_search_gateway.config.loader import load_toml, resolve_retry_policy
from agent_search_gateway.config.resolve import ResolvedConfig
from agent_search_gateway.contracts.execution import NativeAdapters
from agent_search_gateway.contracts.instances import EndpointBinding, InstanceKey
from agent_search_gateway.contracts.options import PreparedOptions, prepare_options
from agent_search_gateway.credentials.rate_limit import RateGate, make_rate_gate
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ConfigFailure, ErrorCode
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime.resources import _create_adapter, native_adapter_key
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
    """Keep only the exact named row, with the same implicit names as the resolver."""
    provider = provider_template(key.provider)
    catalog = builtin_definitions()
    (declaration,) = parse_declarations({"providers": {key.provider: provider}}, catalog)
    groups = catalog[key.provider].endpoints if declaration.kind == "native" else ("instances",)
    rows = [(group, row) for group in provider if group in groups for row in provider[group]]
    for instance, (group, row) in zip(declaration.instances, rows, strict=True):
        if instance.key == key:
            for field in groups:
                provider.pop(field, None)
            row["enabled"] = True
            provider[group] = [row]
            return provider, row
    raise ConfigFailure(
        ErrorCode.CONFIG_ERROR, f"Missing {key.provider}/{key.instance} in template"
    )


def key_env(name: str) -> str:
    """Read the reference only. Collection must never touch live credentials."""
    ref = provider_template(name)["credentials"][0]["api_key_env"]
    assert isinstance(ref, str) and ref.strip(), f"Missing key reference for {name}"
    return ref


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
            pytest.skip(f"Missing {', '.join(missing)}. Confirm key variable, model and base URL.")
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
    _validate_http_url(base, "Chat Completions base URL")
    # The client appends a path, which would be swallowed by a query or fragment.
    if urlsplit(base).username is not None or any(c in base for c in "?#\\"):
        raise ConfigFailure(ErrorCode.CONFIG_ERROR, "Invalid Chat Completions base URL")
    key = env.get(ref, "")
    if not key.strip():
        pytest.skip(
            f"{ref} is missing or blank. Was it left unset? "
            "To retry, confirm the API key variable name, model and base URL."
        )
    return SecretValue(key), model, base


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
) -> ResolvedConfig:
    """Use one template member and only the requested instance, even if opt-in.

    The production resolver checks registered capabilities and native options.
    A synthetic postprocessor satisfies the Fetch contract without a live LLM.
    Request observers separately check intended destinations, payloads and counts.
    """
    template = _example(TEMPLATE)
    provider, row = selected_template(key)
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
        if anonymous:
            member.pop("api_key_env", None)
        provider["credentials"] = [member]
        for field in ("api_key_env", "contact_email_env"):
            if ref := member.get(field):
                value = env.get(ref, "")
                if not value.strip():
                    pytest.skip(f"{ref} is missing or blank (zero attempts)")
                selected[ref] = value

    return resolve_with_postprocessor(
        {
            "providers": {key.provider: provider},
            "retry": _retry_options(timeout, attempts),
            "input_limits": template["input_limits"],
        },
        selected,
    )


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
    (member,) = provider.credentials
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
