"""Diagnose removed configuration shapes without echoing untrusted fields or values."""

from collections.abc import Iterator, Mapping

from ..contracts.instances import ProviderDefinition
from .diagnostics import ConfigIssue, Validation
from .validation import (
    _AGENT_FIELDS,
    _CONNECTION_FIELDS,
    _CREDENTIAL_FIELDS,
    _NATIVE_INSTANCE_FIELDS,
    _config_error,
    _reject_removed_default_limit,
    http_hostname,
)

_ALLOWED_ROOTS = {"providers", "input_limits", "fetch", "fetch_llm", "retry"}
_ROOTS = {
    "web_providers": '[[providers.<name>.instances]], interface = "web" plus fetch.order',
    "academic_providers": '[[providers.<name>.instances]] with interface = "academic"',
    "oa_resolvers": '[[providers.unpaywall.instances]] with endpoint = "doi"',
    "llm_providers": "[[providers.<name>.instances]]",
    "agent_providers": "[[providers.antigravity.instances]]",
    "global_default_llm": (
        '[[providers.<name>.instances]] with interface = "processing" and fetch_llm pools'
    ),
    "search_llm": "[[providers.<name>.instances]]",
    "search_agent": "[[providers.antigravity.instances]]",
}
_INTERFACES = ("web", "academic", "fetch", "resolve")


def check_fetch_reference(value: object, path: str) -> None:
    if isinstance(value, str):
        raise _config_error(
            f"{path} no longer accepts strings. Use a table with provider and optional instance."
        )


def check_processing_fields(
    table: Mapping[str, object], path: str, validation: Validation, *, entry: bool = False
) -> None:
    """Preserve the legacy model migration before diagnosing a paired inline provider."""
    if "default_max_concurrency" in table:
        validation.explained.setdefault(path, set()).add("default_max_concurrency")
        label = f"{path}.default_max_concurrency"
        validation.check(label, "removed", _reject_removed_default_limit, table, path)
    fields = ("model", "extra_body") if entry else ("model", "extra_body", "provider")
    for key in fields:
        if key in table:
            validation.explain(
                path,
                key,
                f"{path}.{key} was removed. Configure an LLM processing instance and "
                "reference it by provider and instance in the pool's providers array.",
            )


def check_removed_roots(data: Mapping[str, object], validation: Validation) -> None:
    # Keep the combined migration guide so even first-error callers see all replacements.
    errors = [f"{key} was removed. Migrate to {_ROOTS[key]}." for key in data if key in _ROOTS]
    if errors:
        validation.add(ConfigIssue("root", "removed_roots", " ".join(errors)))
    providers = data.get("providers")
    if isinstance(providers, dict) and not isinstance(
        providers.get("default_max_concurrency", {}), dict
    ):
        validation.add(
            ConfigIssue(
                "providers.default_max_concurrency",
                "removed",
                "providers.default_max_concurrency was removed.",
                hint="Configure credentials individually.",
            )
        )


def check_roots(data: Mapping[str, object], validation: Validation | None = None) -> None:
    """Check roots in isolation when a provider catalog is unavailable."""
    if validation is None:
        validation = Validation("first")
    check_removed_roots(data, validation)
    check_unknown_roots(data, validation)


def check_unknown_roots(data: Mapping[str, object], validation: Validation) -> None:
    for index, key in enumerate(data):
        if key not in _ALLOWED_ROOTS and key not in _ROOTS:
            validation.unknown("root", index, _ALLOWED_ROOTS)


_REFERENCE_ALIASES = {
    "api_key": "api_key_env",
    "secret": "api_key_env",
    "contact_email": "contact_email_env",
}


def _check_credential_field(key: str, path: str, label: str, validation: Validation) -> None:
    target = _REFERENCE_ALIASES.get(key, key)
    if key == "default_max_concurrency":
        target = "max_concurrency"
    validation.explained.setdefault(label, set()).add(target)
    validation.explain(
        path, key, f"{path}.{key} is not allowed. Configure {label}.credentials[].{target} instead."
    )


def _table_rows(
    table: Mapping[str, object], label: str, field: str
) -> Iterator[tuple[str, Mapping[str, object]]]:
    """Scan known fields before the parser reports malformed or incomplete rows."""
    rows = table.get(field)
    if isinstance(rows, list):
        for index, row in enumerate(rows):
            if isinstance(row, dict):
                yield f"{label}.{field}[{index}]", row


def check_setting_locations(
    table: Mapping[str, object],
    label: str,
    settings: set[str],
    validation: Validation,
    *,
    agent: bool,
) -> None:
    if agent:
        moved = [key for key in table if key in _AGENT_FIELDS]
        if moved:
            validation.explained.setdefault(label, set()).update(moved)
            paths = ", ".join(f"{label}.{key}" for key in moved)
            reason = f"Move {paths} to the first [[{label}.credentials]] table."
            validation.add(ConfigIssue(f"{label}.{moved[0]}", "location", reason))
    else:
        for key in table:
            if key in _CREDENTIAL_FIELDS:
                _check_credential_field(key, label, label, validation)
    for path, member in _table_rows(table, label, "credentials"):
        for key in member:
            if key == "credential_strategy" or (not agent and key in _CONNECTION_FIELDS):
                validation.explain(path, key, f"{path}.{key} belongs in {label}.")
            elif not agent and key in _REFERENCE_ALIASES:
                target = _REFERENCE_ALIASES[key]
                reason = f"{path}.{key} is not allowed. Configure {path}.{target} instead."
                validation.explain(path, key, reason)
                if target not in member:
                    validation.explained[path].add(target)
    for path, row in _table_rows(table, label, "instances"):
        for key in row:
            if agent and key in _AGENT_FIELDS:
                reason = f"{path}.{key} belongs in [[{label}.credentials]]."
                validation.explain(path, key, reason)
            elif not agent and key in _CREDENTIAL_FIELDS:
                _check_credential_field(key, path, label, validation)
            # Injected providers may also register a connection option named "name".
            elif key in settings and key not in _NATIVE_INSTANCE_FIELDS:
                validation.explain(path, key, f"{path}.{key} belongs in {label}.")


def check_generated_table(
    table: Mapping[str, object], label: str, validation: Validation, *, llm: bool
) -> None:
    hint = f"Specify protocol and endpoint on each [[{label}.instances]] row."
    for key in table:
        if key in (*_INTERFACES, "processing", "model", "extra_body"):
            validation.explain(label, key, f"{label}.{key} was removed. Use [[{label}.instances]].")
        elif llm and key in ("protocol", "api_endpoint"):
            validation.explain(label, key, f"{label}.{key} was removed. {hint}")
    if llm:
        for path, row in _table_rows(table, label, "instances"):
            if "api_endpoint" in row:
                validation.explain(path, "api_endpoint", f"{path}.api_endpoint was removed. {hint}")


def check_native_migration(
    table: Mapping[str, object],
    label: str,
    definition: ProviderDefinition,
    validation: Validation,
) -> None:
    for key, value in table.items():
        if key in definition.endpoints and isinstance(value, list):
            reason = (
                f"[[{label}.{key}]] was removed. Use one [[{label}.instances]] per row "
                f'with endpoint = "{key}", name and interface.'
            )
        elif key in _INTERFACES and isinstance(value, dict):
            targets = [
                f'endpoint = "{name}"'
                for name, endpoint in definition.endpoints.items()
                if key in endpoint.bindings
            ]
            hint = (
                f'Use [[{label}.instances]] with name, interface = "{key}" and '
                + " or ".join(targets)
                if targets
                else "Remove this unsupported table"
            )
            reason = f"{label}.{key} was removed. {hint}."
        elif key in definition.endpoints:
            reason = (
                f"{label}.{key} is not supported. "
                f"Use the [[{label}.instances]] array with name, interface and endpoint."
            )
        else:
            location = _removed_native_option(key, label, definition)
            if location is None:
                continue
            reason = f"{label}.{key} was removed. Move it to {location}."
        validation.explain(label, key, reason)
    if definition.name == "nimble":
        for path, member in _table_rows(table, label, "credentials"):
            host = http_hostname(member.get("api_url"))
            if host is not None and host.removesuffix(".") == "sdk.nimbleway.com":
                validation.explain(
                    path,
                    "api_url",
                    f"{path}.api_url must change to https://api.nimbleway.com",
                )
    for path, row in _table_rows(table, label, "instances"):
        endpoint = row.get("endpoint")
        target = endpoint_replacement(definition.name, endpoint)
        if target is not None:
            reason = f'{path}.endpoint must change from "{endpoint}" to "{target}"'
            if definition.name == "context_dev":
                reason += ". Keep the instance name."
            validation.explain(path, "endpoint", reason)
        _check_removed_native_body(row, path, label, definition, validation)


def endpoint_replacement(provider: str, endpoint: object) -> str | None:
    """Recognize retired names for migration diagnostics only."""
    if provider == "zenrows" and endpoint == "scrape":
        return "fetch"
    if provider == "context_dev" and endpoint == "web_search":
        return "search"
    return None


def _removed_native_option(key: str, label: str, definition: ProviderDefinition) -> str | None:
    for endpoint, operation in definition.endpoints.items():
        for binding in operation.bindings.values():
            if binding.policy is None:
                continue
            target = binding.policy.removed_config_keys.get(key)
            if target is not None:
                return (
                    f"{label}.instances[].extra_body.{target} in "
                    f'[[{label}.instances]] with endpoint = "{endpoint}"'
                )
    return None


def is_context_search(provider: str, row: Mapping[str, object]) -> bool:
    return provider == "context_dev" and row.get("endpoint") in ("web_search", "search")


def _check_removed_native_body(
    row: Mapping[str, object],
    path: str,
    label: str,
    definition: ProviderDefinition,
    validation: Validation,
) -> None:
    body = row.get("extra_body")
    if not isinstance(body, dict):
        return
    for key, value in body.items():
        if key == "numResults" and is_context_search(definition.name, row):
            reason = f"{path}.extra_body.numResults was removed. Use extra_body.limit instead."
        elif key == "search" and isinstance(value, dict):
            reason = f"{path}.extra_body.search was removed. Use extra_body directly."
        elif (
            definition.name in {"zhihu", "baiduqianfan", "alphaxiv"} and key in definition.endpoints
        ):
            reason = (
                f"{path}.extra_body.{key} was removed. "
                f'Use [[{label}.instances]] with endpoint = "{key}" instead.'
            )
        else:
            continue
        validation.explain(f"{path}.extra_body", key, reason)
