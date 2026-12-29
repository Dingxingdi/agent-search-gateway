"""Diagnose removed configuration shapes without echoing untrusted fields or values."""

from collections.abc import Iterator, Mapping

from ..contracts.instances import ProviderDefinition
from .diagnostics import ConfigIssue, Validation
from .validation import (
    _CONNECTION_FIELDS,
    _CREDENTIAL_FIELDS,
    _NATIVE_INSTANCE_FIELDS,
    _check_keys,
    _config_error,
    _reject_removed_default_limit,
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


def check_roots(data: Mapping[str, object], validation: Validation | None = None) -> None:
    if validation is None:
        validation = Validation("first")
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
    for index, key in enumerate(data):
        if key not in _ALLOWED_ROOTS and key not in _ROOTS:
            validation.unknown("root", index, _ALLOWED_ROOTS)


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
    table: Mapping[str, object], label: str, settings: set[str], *, agent: bool
) -> None:
    if not agent:
        for key in table:
            _check_credential_field(key, label, label)
        for path, member in _table_rows(table, label, "credentials"):
            for key in member:
                if key in _CONNECTION_FIELDS:
                    raise _config_error(f"{path}.{key} belongs in {label}.")
    for path, row in _table_rows(table, label, "instances"):
        for key in row:
            if not agent:
                _check_credential_field(key, path, label)
            # Injected providers may also register a connection option named "name".
            if key in settings and key not in _NATIVE_INSTANCE_FIELDS:
                raise _config_error(f"{path}.{key} belongs in {label}.")
    _check_keys(table, settings | {"instances"}, label)


def check_generated_table(table: Mapping[str, object], label: str) -> None:
    for old in (*_INTERFACES, "processing", "model", "extra_body"):
        if old in table:
            raise _config_error(f"{label}.{old} was removed. Use [[{label}.instances]].")


def check_llm_migration(table: Mapping[str, object], label: str) -> None:
    hint = f"Specify protocol and endpoint on each [[{label}.instances]] row."
    for key in ("protocol", "api_endpoint"):
        if key in table:
            raise _config_error(f"{label}.{key} was removed. {hint}")
    for path, row in _table_rows(table, label, "instances"):
        if "api_endpoint" in row:
            raise _config_error(f"{path}.api_endpoint was removed. {hint}")


def check_native_migration(
    table: Mapping[str, object], label: str, definition: ProviderDefinition
) -> None:
    for endpoint, value in table.items():
        if endpoint in definition.endpoints and isinstance(value, list):
            raise _config_error(
                f"[[{label}.{endpoint}]] was removed. Use one [[{label}.instances]] per row "
                f'with endpoint = "{endpoint}", name and interface.'
            )
    for interface in _INTERFACES:
        if isinstance(table.get(interface), dict):
            targets = [
                f'endpoint = "{name}"'
                for name, endpoint in definition.endpoints.items()
                if interface in endpoint.bindings
            ]
            hint = (
                f'Use [[{label}.instances]] with name, interface = "{interface}" and '
                + " or ".join(targets)
                if targets
                else "Remove this unsupported table"
            )
            raise _config_error(f"{label}.{interface} was removed. {hint}.")
    for endpoint in definition.endpoints:
        if endpoint in table:
            raise _config_error(
                f"{label}.{endpoint} is not supported. "
                f"Use the [[{label}.instances]] array with name, interface and endpoint."
            )
    _check_removed_native_options(table, label, definition)
    for path, row in _table_rows(table, label, "instances"):
        _check_removed_native_body(row, path, label, definition)


def _check_removed_native_options(
    table: Mapping[str, object],
    label: str,
    definition: ProviderDefinition,
) -> None:
    for endpoint, operation in definition.endpoints.items():
        for binding in operation.bindings.values():
            if binding.policy is None:
                continue
            for old, target in binding.policy.removed_config_keys.items():
                if old not in table:
                    continue
                location = (
                    f"{label}.instances[].extra_body.{target} in "
                    f'[[{label}.instances]] with endpoint = "{endpoint}"'
                )
                raise _config_error(f"{label}.{old} was removed. Move it to {location}.")


def _check_removed_native_body(
    row: Mapping[str, object],
    path: str,
    label: str,
    definition: ProviderDefinition,
) -> None:
    body = row.get("extra_body")
    if not isinstance(body, dict):
        return
    if isinstance(body.get("search"), dict):
        raise _config_error(f"{path}.extra_body.search was removed. Use extra_body directly.")
    if definition.name in {"zhihu", "baiduqianfan", "alphaxiv"}:
        for branch in definition.endpoints:
            if branch in body:
                raise _config_error(
                    f"{path}.extra_body.{branch} was removed. "
                    f'Use [[{label}.instances]] with endpoint = "{branch}" instead.'
                )
