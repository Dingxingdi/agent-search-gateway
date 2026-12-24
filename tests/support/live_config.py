"""Build isolated opt-in probes from this checkout's public configuration example."""

import re
from collections.abc import Mapping
from copy import deepcopy
from functools import cache
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from agent_search_gateway.config import ResolvedConfig, load_toml, resolve_retry_policy
from agent_search_gateway.contracts.execution import NativeAdapters
from agent_search_gateway.contracts.options import PreparedOptions, prepare_options
from agent_search_gateway.credentials.rate_limit import make_rate_gate
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.providers.academic.registry import (
    AcademicProviderRegistration,
    OAResolverRegistration,
)
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.registry import WebProviderRegistration
from agent_search_gateway.runtime._legacy import _NativeFactories
from tests.support.native_config import resolve_with_postprocessor

TEMPLATE = Path(__file__).resolve().parents[2] / "config.example.toml"


@cache
def _example(path: Path) -> dict[str, Any]:
    # Cache only public TOML. Never cache a selected credential or the environment.
    return load_toml(path)


def provider_template(name: str) -> dict[str, Any]:
    return deepcopy(cast(dict[str, Any], _example(TEMPLATE)["providers"][name]))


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
        example = provider_template("openai_main")
        ref = key_env("openai_main")
        model = env.get("OPENAI_MODEL") or example["web"]["model"]
        base = (
            env.get("OPENAI_BASE_URL")
            or env.get("OPENAI_API_URL")
            or example["credentials"][0]["api_url"]
        )
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", ref):
        pytest.fail("Expected a key environment variable name", pytrace=False)
    key = env.get(ref, "")
    if not key.strip():
        pytest.skip(
            f"{ref} is missing or blank. Was it left unset? "
            "To retry, confirm the API key variable name, model and base URL."
        )
    return SecretValue(key), model, base


def build_live_config(
    name: str,
    interface: str,
    env: Mapping[str, str],
    *,
    attempts: int | None = None,
    timeout: float | None = None,
    extra_body: Mapping[str, object] | None = None,
    omit_extra_body_keys: tuple[str, ...] = (),
    credential: Mapping[str, object] | None = None,
    use_proxy: bool | None = None,
) -> ResolvedConfig:
    """Use one template member and only the requested interface, even if opt-in.

    The production resolver checks registered capabilities and native options.
    A synthetic postprocessor satisfies the Fetch contract without a live LLM.
    Request observers separately check intended destinations, payloads and counts.
    """
    template = _example(TEMPLATE)
    provider = provider_template(name)
    if interface not in {"web", "academic", "fetch", "resolve"} or interface not in provider:
        raise ValueError(f"Missing {name}.{interface} in {TEMPLATE.name}")
    for op in ("web", "academic", "fetch", "resolve"):
        if op in provider:
            provider[op]["enabled"] = op == interface
    for key in omit_extra_body_keys:
        provider[interface].get("extra_body", {}).pop(key, None)
    if extra_body:
        provider[interface].setdefault("extra_body", {}).update(extra_body)
    if use_proxy is not None:
        provider["use_proxy"] = use_proxy

    member = provider["credentials"][0]
    if credential:
        member.update(credential)
    provider["credentials"] = [member]
    selected: dict[str, str] = {}
    for field in ("api_key_env", "contact_email_env"):
        if ref := member.get(field):
            value = env.get(ref, "")
            if not value.strip():
                pytest.skip(f"{ref} is missing or blank (zero attempts)")
            selected[ref] = value

    return resolve_with_postprocessor(
        {
            "providers": {name: provider},
            "retry": _retry_options(timeout, attempts),
            "input_limits": template["input_limits"],
        },
        selected,
    )


def direct_adapters(
    config: ResolvedConfig, client: httpx.AsyncClient
) -> tuple[NativeAdapters, PreparedOptions | None]:
    """Bind adapter-level probes to their instrumented client, using runtime factories."""
    (provider,) = (p for p in config.providers if p.kind == "native")
    (member,) = provider.credentials
    (interface,) = provider.interfaces.values()
    assert interface.capability is not None
    registration = interface.capability.registration
    if isinstance(registration, WebProviderRegistration):
        factories = _NativeFactories(web=registration)
    elif isinstance(registration, AcademicProviderRegistration):
        factories = _NativeFactories(academic=registration)
    elif isinstance(registration, OAResolverRegistration):
        factories = _NativeFactories(resolve=registration)
    else:
        raise AssertionError("Expected a registered native interface")
    executor = HttpExecutor(
        client,
        config.retry,
        provider_name=provider.name,
        rate_gate=make_rate_gate(member.rate_policy),
    )
    options = (
        prepare_options(interface.policy, interface.extra_body, {}) if interface.policy else None
    )
    return factories.create(member, executor), options
