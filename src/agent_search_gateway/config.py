"""TOML and environment configuration resolution."""

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .models import RetryPolicy
from .provider_config import AgentProviderConfig as AgentProviderConfig
from .provider_config import CredentialStrategy as CredentialStrategy
from .provider_config import FetchLLMStage as FetchLLMStage
from .provider_config import (
    ProviderSet,
    _config_error,
    _positive_float,
    _positive_int,
    _require_mapping,
    resolve_providers,
)
from .provider_config import ResolvedCredential as ResolvedCredential
from .provider_config import ResolvedLLMInvocationPool as ResolvedLLMInvocationPool
from .provider_config import ResolvedRatePolicy as ResolvedRatePolicy
from .provider_config import ResolvedRateWindow as ResolvedRateWindow
from .providers.academic.defaults import (
    build_default_academic_registry,
    build_default_oa_resolver_registry,
)
from .providers.academic.registry import AcademicProviderRegistry, OAResolverRegistry
from .providers.llm.options import native_llm_option_error as native_llm_option_error
from .providers.registry import ProviderRegistry

_LEGACY_ROOTS = {
    "web_providers": "providers.<name>.web, providers.<name>.fetch and fetch.order",
    "academic_providers": "providers.<name>.academic",
    "oa_resolvers": "providers.unpaywall.resolve",
    "llm_providers": 'providers.<name> with type = "llm" and providers.<name>.web',
    "agent_providers": "providers.antigravity and providers.antigravity.web",
}


@dataclass(frozen=True, slots=True)
class ResolvedInputLimits:
    llm_request_body_bytes: int = 131072
    agent_prompt_bytes: int = 98304


@dataclass(frozen=True, slots=True)
class ResolvedConfig(ProviderSet):
    retry: RetryPolicy
    input_limits: ResolvedInputLimits = ResolvedInputLimits()


def resolve_retry_policy(data: Mapping[str, object]) -> RetryPolicy:
    retry_table = _require_mapping(data.get("retry", {}), "retry")
    return RetryPolicy(
        max_attempts=_positive_int(retry_table.get("max_attempts", 3), "retry.max_attempts"),
        base_delay_seconds=_positive_float(
            retry_table.get("base_delay_seconds", 0.25),
            "retry.base_delay_seconds",
        ),
        max_delay_seconds=_positive_float(
            retry_table.get("max_delay_seconds", 2.0),
            "retry.max_delay_seconds",
        ),
        request_timeout_seconds=_positive_float(
            retry_table.get("request_timeout_seconds", 30.0),
            "retry.request_timeout_seconds",
        ),
    )


def _resolve_input_limits(data: Mapping[str, object]) -> ResolvedInputLimits:
    table = _require_mapping(data.get("input_limits", {}), "input_limits")
    if set(table) - {"llm_request_body_bytes", "agent_prompt_bytes"}:
        raise _config_error(
            "input_limits only accepts llm_request_body_bytes and agent_prompt_bytes"
        )
    return ResolvedInputLimits(
        llm_request_body_bytes=_positive_int(
            table.get("llm_request_body_bytes", 131072), "input_limits.llm_request_body_bytes"
        ),
        agent_prompt_bytes=_positive_int(
            table.get("agent_prompt_bytes", 98304), "input_limits.agent_prompt_bytes"
        ),
    )


def resolve_config(
    data: Mapping[str, object],
    registry: ProviderRegistry,
    environ: Mapping[str, str],
    *,
    academic_registry: AcademicProviderRegistry | None = None,
    oa_resolver_registry: OAResolverRegistry | None = None,
) -> ResolvedConfig:
    migrations = [
        f"{key} was removed. Migrate to {target}."
        for key, target in _LEGACY_ROOTS.items()
        if key in data
    ]
    if migrations:
        raise _config_error(" ".join(migrations))
    if "global_default_llm" in data:
        raise _config_error(
            "global_default_llm was removed. Configure providers.<name>.web and "
            "explicit fetch_llm pools. See README.md#fetch-llm-configuration-migration"
        )
    for key in ("search_llm", "search_agent"):
        if key in data:
            raise _config_error(
                f"{key}.providers was removed. Choose one complete default in "
                "providers.<name>.web and request multiple invocations explicitly."
            )
    resolved = resolve_providers(
        data,
        registry,
        environ,
        academic_registry=academic_registry or build_default_academic_registry(),
        oa_resolver_registry=oa_resolver_registry or build_default_oa_resolver_registry(),
    )
    return ResolvedConfig(
        providers=resolved.providers,
        fetch_order=resolved.fetch_order,
        fetch_llm=resolved.fetch_llm,
        retry=resolve_retry_policy(data),
        input_limits=_resolve_input_limits(data),
    )


def load_toml(path: Path) -> dict[str, object]:
    try:
        with path.open("rb") as handle:
            return tomllib.load(handle)
    except (OSError, ValueError, RecursionError):
        # Parser exceptions may include raw TOML or invalid UTF-8 bytes.
        pass
    raise _config_error("failed to load config")
