"""Resolve HTTP members once and validate every active instance against all of them."""

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from inspect import Signature, signature
from types import MappingProxyType
from typing import cast
from urllib.parse import urlsplit

import httpx

from ..contracts.instances import EndpointBinding, ProviderDefinition, Requirement
from ..contracts.options import OptionError, prepare_options
from ..credentials.pool import CredentialStrategy
from ..credentials.quota import QuotaIndex, QuotaRef, instance_base, quota_policy
from ..credentials.rate_limit import ResolvedRatePolicy
from ..errors import ConfigFailure
from ..observability import SecretValue
from .declarations import ProviderDeclaration, ResolvedInstance
from .validation import (
    _LIMIT_FIELDS,
    WEB_ENDPOINT_KEYS,
    _check_keys,
    _config_error,
    _require_mapping,
    _required_string,
    _resolve_credential_limits,
    can_display_env_name,
)


@dataclass(frozen=True, slots=True)
class ResolvedCredential:
    options: Mapping[str, object] = field(repr=False)
    api_key_env: str | None = None
    api_key: SecretValue | None = None
    contact_email_env: str | None = None
    contact_email: SecretValue | None = None
    max_concurrency: int | None = None
    rate_policy: ResolvedRatePolicy = ResolvedRatePolicy()
    quota_ref: QuotaRef = field(default_factory=QuotaRef, repr=False, compare=False)
    transport_kind: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "options", MappingProxyType(dict(self.options)))

    def options_for(self, registration: ProviderDefinition) -> dict[str, object]:
        """Only pass settings accepted by this specific adapter factory."""
        return {k: v for k, v in self.options.items() if k in registration.allowed_config_keys}


@dataclass(frozen=True, slots=True)
class ResolvedProvider(ProviderDeclaration):
    use_proxy: bool = True
    credential_strategy: CredentialStrategy = "round_robin"
    credentials: tuple[ResolvedCredential, ...] = ()

    @property
    def transport_kinds(self) -> tuple[str, ...]:
        return tuple(c.transport_kind for c in self.credentials if c.transport_kind is not None)


def _resolve_use_proxy(table: Mapping[str, object], label: str) -> bool:
    value = table.get("use_proxy", True)
    if type(value) is not bool:
        raise _config_error(f"{label}.use_proxy must be a boolean")
    return value


def _resolve_credential_strategy(table: Mapping[str, object], label: str) -> CredentialStrategy:
    value = table.get("credential_strategy", "round_robin")
    if isinstance(value, str) and value in ("round_robin", "fill_first"):
        return cast(CredentialStrategy, value)
    raise _config_error(f"{label}.credential_strategy must be round_robin or fill_first")


def _validate_choice_list(
    value: object,
    label: str,
    choices: frozenset[str],
) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise _config_error(f"{label} must be an array of strings")
    if not value:
        raise _config_error(f"{label} must be a non-empty array")
    seen: set[str] = set()
    for index, item in enumerate(value):
        if not isinstance(item, str) or item not in choices:
            allowed = ", ".join(sorted(choices))
            raise _config_error(f"{label}[{index}] must be one of: {allowed}")
        if item in seen:
            raise _config_error(f"{label} must not contain duplicate values")
        seen.add(item)
    return tuple(value)


def _validate_http_url(value: object, label: str) -> None:
    if isinstance(value, str) and value and not any(c.isspace() for c in value):
        try:
            parsed = urlsplit(value)
            if (
                parsed.scheme in {"http", "https"}
                and parsed.hostname
                and parsed.port != 0
                and httpx.URL(value).host
            ):
                return
        except (ValueError, httpx.InvalidURL):
            pass
    raise _config_error(f"{label} must be a non-empty HTTP(S) URL")


def _resolve_environment_value(
    table: Mapping[str, object],
    *,
    key: str,
    requirement: Requirement,
    label: str,
    environ: Mapping[str, str] | None,
) -> tuple[str | None, SecretValue | None]:
    if requirement == "none":
        if key in table:
            raise _config_error(f"{label} does not accept {key}")
        return None, None
    if key not in table:
        if requirement == "required" and environ is not None:
            raise _config_error(f"{label} requires {key}")
        return None, None
    env_name = _required_string(table, key, label)
    if environ is None:
        return env_name, None
    resolved_value = environ.get(env_name)
    if not resolved_value:
        if not can_display_env_name(env_name):
            raise _config_error(f"{label}.{key}: environment variable is required")
        raise _config_error(f"{label}.{key}: environment variable {env_name} is required")
    return env_name, SecretValue(resolved_value)


def _provider_options(
    name: str,
    table: Mapping[str, object],
    definition: ProviderDefinition | None,
) -> dict[str, object]:
    if definition is None:
        return {}
    keys = definition.allowed_config_keys - WEB_ENDPOINT_KEYS
    options = {key: table[key] for key in keys if key in table}
    label = f"providers.{name}"
    if name == "arxiv" and "query_fields" in options:
        options["query_fields"] = _validate_choice_list(
            options["query_fields"], f"{label}.query_fields", frozenset({"ti", "abs"})
        )
    for key in definition.credential_option_keys & options.keys():
        _required_string(options, key, label)
    return options


def _validate_connection(
    registration: ProviderDefinition,
    member: ResolvedCredential,
    path: str,
    active: bool,
) -> str | None:
    options = member.options_for(registration)
    authenticated = member.api_key_env is not None
    required = registration.required_config_keys
    if not active and required and required.isdisjoint(options):
        return None
    try:
        if registration.validate_config is not None:
            registration.validate_config(options, authenticated)
        if registration.transport_kind and (active or "api_url" in options):
            kind = registration.transport_kind(options, authenticated)
            return kind if active else None
        return None
    except (ConfigFailure, ValueError) as exc:
        # Only propagate known diagnostics, outside the handler. Callback errors
        # can carry a parser exception with the original address.
        message = exc.message if isinstance(exc, ConfigFailure) else None
    if message == "api_url requires an HTTPS URL without userinfo":
        raise _config_error(f"{path}.{message}")
    if registration.name == "youcom":
        if not active and message == "You.com REST requires an API key":
            return None
        if message in {
            "You.com REST requires an API key",
            "You.com free MCP does not accept an API key",
        }:
            raise _config_error(f"{path}.api_key_env: {message}")
        if message == "Unsupported You.com MCP endpoint":
            raise _config_error(f"{path}.api_url: {message}")
    fields = sorted(registration.credential_option_keys & WEB_ENDPOINT_KEYS)
    for field_name in fields:
        if message is not None and message.startswith(f"{field_name} "):
            raise _config_error(f"{path}.{field_name} is invalid")
    fields.append("api_key_env")
    raise _config_error(f"{path} has incompatible settings for {', '.join(fields)}")


def _bind_quota(
    name: str, credential: ResolvedCredential, quotas: QuotaIndex, path: str
) -> ResolvedCredential:
    policy = quota_policy(credential.rate_policy, credential.max_concurrency)
    if credential.api_key is not None:
        ref = quotas.match(("key", credential.api_key.reveal()), policy, path)
    elif name == "open_websearch":
        # The adapter imports HTTP runtime code that depends on configuration.
        from ..providers.native.open_websearch.common import DEFAULT_API_URL

        url = cast(str, credential.options.get("api_url", DEFAULT_API_URL))
        base = instance_base(url)
        if base is None:
            raise _config_error(f"{path}.api_url must be a valid HTTP(S) URL")
        ref = quotas.match(("instance", base), policy, path)
    else:
        ref = quotas.match(("public", name), policy, path)
    if isinstance(ref, str):
        raise _config_error(ref)
    return replace(credential, quota_ref=ref)


def _credential_members(
    name: str,
    active: bool,
    table: Mapping[str, object],
    definition: ProviderDefinition | None,
    environ: Mapping[str, str],
    quotas: QuotaIndex,
) -> tuple[ResolvedCredential, ...]:
    label = f"providers.{name}.credentials"
    members = table.get("credentials", [])
    if not isinstance(members, list) or (active and not members):
        raise _config_error(f"{label} must be a non-empty array of tables when active")

    options = _provider_options(name, table, definition)
    allowed = definition.credential_option_keys if definition else frozenset({"api_url"})
    required = definition.required_config_keys if definition else allowed
    authentication: Requirement = definition.authentication if definition else "required"
    contact: Requirement = definition.contact if definition else "none"
    fields = set(allowed) | _LIMIT_FIELDS
    if authentication != "none":
        fields.add("api_key_env")
    if contact != "none":
        fields.add("contact_email_env")
    environment = environ if active else None
    credentials: list[ResolvedCredential] = []
    for index, raw in enumerate(members):
        path = f"{label}[{index}]"
        member = _require_mapping(raw, path)
        _check_keys(member, fields, path, credential=True)
        capacity, rate_policy = _resolve_credential_limits(member, path)
        effective = options.copy()
        for key in allowed & member.keys():
            effective[key] = _required_string(member, key, path)
            if key in WEB_ENDPOINT_KEYS:
                _validate_http_url(effective[key], f"{path}.{key}")
        if active:
            for key in sorted(required):
                _required_string(effective, key, path)
        auth_env, auth = _resolve_environment_value(
            member, key="api_key_env", requirement=authentication, label=path, environ=environment
        )
        contact_env, email = _resolve_environment_value(
            member, key="contact_email_env", requirement=contact, label=path, environ=environment
        )
        credential = ResolvedCredential(
            options=effective,
            api_key_env=auth_env,
            api_key=auth,
            contact_email_env=contact_env,
            contact_email=email,
            max_concurrency=capacity,
            rate_policy=rate_policy,
        )
        if definition is not None:
            kind = _validate_connection(definition, credential, path, active)
            if kind is not None:
                credential = replace(credential, transport_kind=kind)
        if active:
            credentials.append(_bind_quota(name, credential, quotas, path))
    return tuple(credentials)


def _check_factory_fields(
    factory: Signature, instance: ResolvedInstance, member: ResolvedCredential, path: str
) -> None:
    """Check supplied constructor keywords without passing secrets or creating the adapter."""
    fields = {key: key for key in member.options}
    if member.api_key is not None:
        keyword = "api_key" if instance.interface in ("academic", "resolve") else "secret"
        fields[keyword] = "api_key_env"
    if member.contact_email is not None:
        fields["contact_email"] = "contact_email_env"
    for keyword, field_name in fields.items():
        try:
            factory.bind_partial(**{keyword: None})
        except TypeError:
            pass
        else:
            continue
        raise _config_error(f"{path}.{field_name} is incompatible with {instance.path}")


def _bind_instance(
    instance: ResolvedInstance,
    definition: ProviderDefinition,
    credentials: tuple[ResolvedCredential, ...],
) -> ResolvedInstance:
    if not instance.enabled:
        return instance
    assert isinstance(instance.binding, EndpointBinding)
    policy = instance.policy
    defaults = instance.defaults
    names: set[str] = set()
    operation = "fetch" if instance.interface == "fetch" else "search"
    factory = signature(instance.binding.factory)
    for index, member in enumerate(credentials):
        path = f"providers.{definition.name}.credentials[{index}]"
        _check_factory_fields(factory, instance, member, path)
        settings = member.options_for(definition)
        kind = member.transport_kind
        try:
            if policy is not None:
                url = settings.get(f"{operation}_api_url", settings.get("api_url"))
                bound = policy.bind_query(url)
                prepare_options(
                    bound, defaults, {}, transport_kinds=() if kind is None else (kind,)
                )
                names.update(bound.endpoint_query_keys)
            if definition.validate_defaults is not None:
                definition.validate_defaults(settings, member.contact_email, instance.defaults)
        except (OptionError, ConfigFailure):
            pass
        else:
            continue
        raise _config_error(f"Invalid provider options at {instance.path}.extra_body for {path}")
    if policy is not None and names:
        return replace(instance, policy=replace(policy, endpoint_query_keys=frozenset(names)))
    return instance


def _bind_provider(
    declaration: ProviderDeclaration,
    table: Mapping[str, object],
    definition: ProviderDefinition | None,
    environ: Mapping[str, str],
    quotas: QuotaIndex,
) -> ResolvedProvider:
    label = f"providers.{declaration.name}"
    if declaration.kind == "agent":
        return ResolvedProvider(
            declaration.name, declaration.instances, kind="agent", agent=declaration.agent
        )
    use_proxy = _resolve_use_proxy(table, label)
    strategy = _resolve_credential_strategy(table, label)
    credentials = _credential_members(
        declaration.name,
        declaration.active,
        table,
        definition,
        environ,
        quotas,
    )
    instances = declaration.instances
    if definition is not None:
        instances = tuple(
            _bind_instance(instance, definition, credentials) for instance in instances
        )
    return ResolvedProvider(
        declaration.name,
        instances,
        kind=declaration.kind,
        protocol=declaration.protocol,
        api_endpoint=declaration.api_endpoint,
        use_proxy=use_proxy,
        credential_strategy=strategy,
        credentials=credentials,
    )


def bind_connections(
    data: Mapping[str, object],
    declarations: tuple[ProviderDeclaration, ...],
    catalog: Mapping[str, ProviderDefinition],
    environ: Mapping[str, str],
) -> tuple[ResolvedProvider, ...]:
    """Bind a single snapshot. No adapters or network clients are constructed."""
    providers = _require_mapping(data.get("providers", {}), "providers")
    with QuotaIndex() as quotas:
        return tuple(
            _bind_provider(
                declaration,
                _require_mapping(providers[declaration.name], f"providers.{declaration.name}"),
                catalog[declaration.name] if declaration.kind == "native" else None,
                environ,
                quotas,
            )
            for declaration in declarations
        )
