"""Diagnose removed configuration shapes without echoing untrusted fields or values."""

from collections.abc import Mapping

from ..contracts.instances import ProviderDefinition
from .validation import _DIAGNOSTIC_FIELDS, _config_error, _reject_removed_default_limit

_ROOTS = {
    "web_providers": "Native endpoint arrays and fetch.order",
    "academic_providers": "Native endpoint arrays",
    "oa_resolvers": "[[providers.unpaywall.doi]]",
    "llm_providers": "[[providers.<name>.instances]]",
    "agent_providers": "[[providers.antigravity.instances]]",
    "global_default_llm": "explicit LLM instances and fetch_llm pools",
    "search_llm": "[[providers.<name>.instances]]",
    "search_agent": "[[providers.antigravity.instances]]",
}
_INTERFACES = ("web", "academic", "fetch", "resolve")
_CREDENTIAL_FIELDS = {
    "api_key_env",
    "contact_email_env",
    "api_key",
    "contact_email",
    "secret",
    "api_url",
    "search_api_url",
    "fetch_api_url",
    "max_concurrency",
    "min_interval_seconds",
    "rate_limits",
    "default_max_concurrency",
}
_CONNECTION_FIELDS = {"credentials", "credential_strategy", "use_proxy"}
_ROW_FIELDS = {"name", "interface", "enabled", "extra_body"}
_NATIVE_DIAGNOSTIC_FIELDS = _DIAGNOSTIC_FIELDS | _ROW_FIELDS | {"instances"}


def check_fetch_reference(value: object, path: str) -> None:
    if isinstance(value, str):
        raise _config_error(
            f"{path} no longer accepts strings. Use a table with provider and optional instance."
        )


def check_processing_fields(value: object, path: str, *, entry: bool = False) -> None:
    if isinstance(value, dict):
        _reject_removed_default_limit(value, path)
        fields = ("model", "extra_body") if entry else ("model", "extra_body", "provider")
        for key in fields:
            if key in value:
                raise _config_error(
                    f"{path}.{key} was removed. Configure an LLM processing instance and "
                    "reference it by provider and instance in the pool's providers array."
                )


def check_roots(data: Mapping[str, object]) -> None:
    errors = [
        f"{key} was removed. Migrate to {target}." for key, target in _ROOTS.items() if key in data
    ]
    if errors:
        raise _config_error(" ".join(errors))
    providers = data.get("providers")
    if isinstance(providers, dict) and not isinstance(
        providers.get("default_max_concurrency", {}), dict
    ):
        raise _config_error(
            "providers.default_max_concurrency was removed. Configure credentials individually."
        )


def _check_credential_field(key: str, path: str, label: str) -> None:
    if key not in _CREDENTIAL_FIELDS:
        return
    target = {
        "api_key": "api_key_env",
        "secret": "api_key_env",
        "contact_email": "contact_email_env",
        "default_max_concurrency": "max_concurrency",
    }.get(key, key)
    raise _config_error(
        f"{path}.{key} is not allowed. Configure {label}.credentials[].{target} instead."
    )


def check_native_table(
    table: Mapping[str, object], label: str, definition: ProviderDefinition
) -> None:
    for interface in _INTERFACES:
        if not isinstance(table.get(interface), dict):
            continue
        targets = [
            f"[[{label}.{name}]]"
            for name, endpoint in definition.endpoints.items()
            if interface in endpoint.bindings
        ]
        hint = "Use " + " or ".join(targets) if targets else "Remove this unsupported table"
        raise _config_error(f"{label}.{interface} was removed. {hint}.")
    for endpoint, operation in definition.endpoints.items():
        for binding in operation.bindings.values():
            if binding.policy is not None:
                for old, target in binding.policy.removed_config_keys.items():
                    if old in table:
                        raise _config_error(
                            f"{label}.{old} was removed. Move it to "
                            f"{label}.{endpoint}[].extra_body.{target}."
                        )
    for key in table:
        _check_credential_field(key, label, label)
        if (
            key in _CONNECTION_FIELDS
            or key in definition.allowed_config_keys
            or key in definition.endpoints
        ):
            continue
        path = f"{label}.{key}" if key in _NATIVE_DIAGNOSTIC_FIELDS else label
        raise _config_error(
            f"{path} has an unsupported field. Use endpoint arrays for "
            f"{', '.join(definition.endpoints)}."
        )


def check_native_row(
    row: Mapping[str, object],
    path: str,
    label: str,
    definition: ProviderDefinition,
    *,
    explicit_endpoint: bool = False,
) -> None:
    for key in row:
        if key in _ROW_FIELDS or (explicit_endpoint and key == "endpoint"):
            continue
        _check_credential_field(key, path, label)
        if key in _CONNECTION_FIELDS or key in definition.allowed_config_keys:
            raise _config_error(f"{path}.{key} belongs in {label}.")
        if key == "model" or (explicit_endpoint and key == "protocol"):
            raise _config_error(f"{path}.{key} is not supported for Native instances")
        field_path = f"{path}.{key}" if key in _NATIVE_DIAGNOSTIC_FIELDS else path
        if explicit_endpoint:
            raise _config_error(f"{field_path} contains an unsupported Native instance field")
        raise _config_error(f"{field_path} only accepts name, interface, enabled and extra_body")

    body = row.get("extra_body")
    if not isinstance(body, dict):
        return
    if isinstance(body.get("search"), dict):
        raise _config_error(f"{path}.extra_body.search was removed. Use extra_body directly.")
    if definition.name in {"zhihu", "baiduqianfan", "alphaxiv"}:
        for branch in definition.endpoints:
            if branch in body:
                if explicit_endpoint:
                    raise _config_error(
                        f"{path}.extra_body.{branch} was removed. "
                        f'Use [[{label}.instances]] with endpoint = "{branch}" instead.'
                    )
                raise _config_error(
                    f"{path}.extra_body.{branch} was removed. Use [[{label}.{branch}]] instead."
                )
