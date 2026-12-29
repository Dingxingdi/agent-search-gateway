"""Resolve provider members once and validate every active instance against all of them."""

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from inspect import Signature, signature
from types import MappingProxyType
from typing import cast

from ..contracts.instances import EndpointBinding, ProviderDefinition, Requirement
from ..contracts.options import OptionError, prepare_options
from ..credentials.pool import CredentialStrategy
from ..credentials.quota import QuotaIndex, QuotaRef, instance_base, quota_policy
from ..credentials.rate_limit import ResolvedRatePolicy
from ..errors import ConfigFailure
from ..observability import SecretValue
from ..providers.agent.options import is_safe_agent_command
from .declarations import ProviderDeclaration, ResolvedInstance, _config_policy
from .diagnostics import (
    AgentCommandTarget,
    ConfigIssue,
    InstanceNote,
    MemberNote,
    StrategyNote,
    Validation,
)
from .validation import (
    _AGENT_FIELDS,
    _LIMIT_FIELDS,
    WEB_ENDPOINT_KEYS,
    CredentialLimits,
    _config_error,
    _positive_float,
    _require_mapping,
    _required_string,
    _unsupported_key,
    can_display_env_name,
    http_hostname,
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
class AgentCredential:
    command: str = field(default="agy", repr=False)
    timeout_seconds: float = 300.0
    pass_env: tuple[str, ...] = field(default=(), repr=False)
    max_concurrency: int | None = None
    rate_policy: ResolvedRatePolicy = ResolvedRatePolicy()


@dataclass(frozen=True, slots=True)
class ResolvedProvider(ProviderDeclaration):
    use_proxy: bool = True
    credential_strategy: CredentialStrategy = "round_robin"
    credentials: tuple[ResolvedCredential, ...] | tuple[AgentCredential, ...] = ()

    @property
    def http_credentials(self) -> tuple[ResolvedCredential, ...]:
        if self.kind == "agent":
            return ()
        members = tuple(c for c in self.credentials if isinstance(c, ResolvedCredential))
        if len(members) != len(self.credentials):
            raise _config_error("Invalid HTTP credential")
        return members

    @property
    def transport_kinds(self) -> tuple[str, ...]:
        return tuple(
            c.transport_kind for c in self.http_credentials if c.transport_kind is not None
        )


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


def _query_fields(value: object, path: str, validation: Validation) -> tuple[str, ...] | None:
    if not isinstance(value, list) or not value:
        validation.add(ConfigIssue(path, "array", f"{path} must be a non-empty array of strings"))
        return None
    seen: set[str] = set()
    for index, item in enumerate(value):
        label = f"{path}[{index}]"
        if not isinstance(item, str) or item not in ("abs", "ti"):
            validation.add(ConfigIssue(label, "choice", f"{label} must be one of: abs, ti"))
        elif item in seen:
            validation.add(ConfigIssue(label, "duplicate", f"{label} is a duplicate choice"))
        else:
            seen.add(item)
    return tuple(value) if len(seen) == len(value) else None


def _validate_http_url(value: object, label: str) -> str:
    if isinstance(value, str) and http_hostname(value):
        return value
    raise _config_error(f"{label} must be a non-empty HTTP(S) URL")


def _provider_settings(
    name: str,
    table: Mapping[str, object],
    definition: ProviderDefinition | None,
    validation: Validation,
) -> tuple[bool | None, CredentialStrategy | None, dict[str, object]]:
    label = f"providers.{name}"
    proxy: bool | None = True
    strategy: CredentialStrategy | None = "round_robin"
    options: dict[str, object] = {}
    for key, value in table.items():
        path = f"{label}.{key}"
        if key == "use_proxy":
            proxy = validation.check(path, "boolean", _resolve_use_proxy, table, label)
        elif key == "credential_strategy":
            strategy = validation.check(
                path, "strategy", _resolve_credential_strategy, table, label
            )
        elif definition and key in definition.allowed_config_keys - WEB_ENDPOINT_KEYS:
            if name == "arxiv" and key == "query_fields":
                value = _query_fields(value, path, validation)
            elif key in definition.credential_option_keys:
                value = validation.check(path, "string", _required_string, table, key, label)
            if value is not None:
                options[key] = value
    return proxy, strategy, options


def _validate_connection(
    registration: ProviderDefinition,
    options: Mapping[str, object],
    authenticated: bool,
    path: str,
    active: bool,
    validation: Validation,
) -> str | None:
    required = registration.required_config_keys
    if required and required.isdisjoint(options):
        return None
    try:
        if registration.validate_config is not None:
            registration.validate_config(options, authenticated)
        if registration.transport_kind and (active or "api_url" in options):
            return registration.transport_kind(options, authenticated)
        return None
    except (ConfigFailure, ValueError) as exc:
        # Only propagate known diagnostics, outside the handler. Callback errors
        # can carry a parser exception with the original address.
        message = exc.message if isinstance(exc, ConfigFailure) else None
    field_name = ""
    reason = ""
    if message == "api_url requires an HTTPS URL without userinfo":
        field_name, reason = "api_url", f"{path}.{message}"
    elif registration.name == "youcom":
        if not active and message == "You.com REST requires an API key":
            return None
        if message in {
            "You.com REST requires an API key",
            "You.com free MCP does not accept an API key",
        }:
            field_name, reason = "api_key_env", f"{path}.api_key_env: {message}"
        if message == "Unsupported You.com MCP endpoint":
            field_name, reason = "api_url", f"{path}.api_url: {message}"
    fields = sorted(registration.credential_option_keys & WEB_ENDPOINT_KEYS)
    if not reason:
        for key in fields:
            if message is not None and message.startswith(f"{key} "):
                field_name, reason = key, f"{path}.{key} is invalid"
                break
    if not reason:
        fields.append("api_key_env")
        reason = f"{path} has incompatible settings for {', '.join(fields)}"
    label = f"{path}.{field_name}" if field_name else path
    validation.add(ConfigIssue(label, "transport", reason))
    return None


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


def _resolve_references(
    names: Mapping[str, str],
    path: str,
    environ: Mapping[str, str],
    validation: Validation,
) -> dict[str, SecretValue]:
    secrets = {}
    for key, env_name in names.items():
        value = environ.get(env_name)
        if value:
            secrets[key] = SecretValue(value)
            continue
        label = f"{path}.{key}"
        display = f" {env_name}" if can_display_env_name(env_name) else ""
        reason = f"{label}: environment variable{display} is required"
        validation.add(ConfigIssue(label, "environment", reason))
    return secrets


@dataclass(slots=True)
class _MemberFields:
    """Keep structurally valid settings for checks independent of missing secrets."""

    options: dict[str, object] = field(repr=False)
    references: dict[str, str] = field(default_factory=dict, repr=False)
    limits: CredentialLimits = field(default_factory=CredentialLimits)


def _member_fields(
    member: Mapping[str, object],
    path: str,
    options: Mapping[str, object],
    allowed: frozenset[str],
    references: Mapping[str, Requirement],
    validation: Validation,
) -> _MemberFields:
    fields = _MemberFields(dict(options))
    for position, (key, value) in enumerate(member.items()):
        label = f"{path}.{key}"
        if key in _LIMIT_FIELDS:
            fields.limits.check(key, value, path, validation)
        elif key in allowed:
            fields.options.pop(key, None)  # Never fall back after an invalid override.
            option = validation.check(label, "string", _required_string, member, key, path)
            if option is not None and key in WEB_ENDPOINT_KEYS:
                option = validation.check(label, "url", _validate_http_url, option, label)
            if option is not None:
                fields.options[key] = option
        elif references.get(key, "none") != "none":
            name = validation.check(label, "string", _required_string, member, key, path)
            if name is not None:
                fields.references[key] = name
        else:
            _unsupported_key(member, key, path, position, validation, credential=True)
    return fields


def _member_transport(
    definition: ProviderDefinition | None,
    member: Mapping[str, object],
    options: Mapping[str, object],
    path: str,
    active: bool,
    validation: Validation,
) -> str | None:
    if definition is None:
        return None
    authenticated = "api_key_env" in member
    if definition.name == "apify":
        # Its two independent addresses share a first-error validator.
        for key, value in options.items():
            _validate_connection(definition, {key: value}, authenticated, path, active, validation)
        return None
    if "api_url" in member and "api_url" not in options:
        return None
    return _validate_connection(definition, options, authenticated, path, active, validation)


def _credential_members(
    name: str,
    active: bool,
    table: Mapping[str, object],
    options: Mapping[str, object],
    definition: ProviderDefinition | None,
    environ: Mapping[str, str],
    quotas: QuotaIndex,
    validation: Validation,
) -> list[tuple[str, ResolvedCredential]]:
    label = f"providers.{name}.credentials"
    members = validation.table_array(table.get("credentials", []), label)
    if members is None:
        return []
    if active and not members:
        reason = f"{label} must be a non-empty array of tables when active"
        validation.add(ConfigIssue(label, "required", reason))
        return []

    allowed = definition.credential_option_keys if definition else frozenset({"api_url"})
    required = definition.required_config_keys if definition else allowed
    authentication: Requirement = definition.authentication if definition else "required"
    references: dict[str, Requirement] = {
        "api_key_env": authentication,
        "contact_email_env": definition.contact if definition else "none",
    }
    # A provider option can supply a default or already have a location error.
    required = required - table.keys()
    explained = validation.explained.get(f"providers.{name}", set())
    missing_refs = [
        key for key, rule in references.items() if rule == "required" and key not in explained
    ]
    credentials = []
    for index, raw in enumerate(members):
        path = f"{label}[{index}]"
        member = validation.check(path, "table", _require_mapping, raw, path)
        if member is None:
            continue
        before = validation.issue_count
        fields = _member_fields(member, path, options, allowed, references, validation)
        secrets = {}
        if active:
            for key in sorted(required - member.keys()):
                validation.check(f"{path}.{key}", "required", _required_string, member, key, path)
            for key in missing_refs:
                if key not in member and key not in validation.explained.get(path, set()):
                    reason = f"{path} requires {key}"
                    validation.add(ConfigIssue(f"{path}.{key}", "required", reason))
            secrets = _resolve_references(fields.references, path, environ, validation)

        kind = _member_transport(definition, member, fields.options, path, active, validation)
        auth_env = fields.references.get("api_key_env")
        auth = secrets.get("api_key_env")
        credential = ResolvedCredential(
            options=fields.options,
            api_key_env=auth_env,
            api_key=auth,
            contact_email_env=fields.references.get("contact_email_env"),
            contact_email=secrets.get("contact_email_env"),
            max_concurrency=fields.limits.capacity,
            rate_policy=fields.limits.policy,
            transport_kind=kind,
        )
        anonymous = "api_key_env" not in member and authentication != "required"
        if name == "open_websearch" and "api_url" in member and "api_url" not in fields.options:
            anonymous = False
        if name == "youcom" and kind is None:
            anonymous = False
        if active and fields.limits.valid and (auth is not None or anonymous):
            bound = validation.check(path, "quota", _bind_quota, name, credential, quotas, path)
            if bound is not None:
                credential = bound
        if validation.issue_count == before and path not in validation.explained:
            _note_member(path, active, credential, validation)
        credentials.append((path, credential))
    return credentials


def _check_factory_fields(
    factory: Signature,
    instance: ResolvedInstance,
    member: ResolvedCredential,
    path: str,
    validation: Validation,
) -> None:
    """Check supplied constructor keywords without passing secrets or creating the adapter."""
    fields = {key: key for key in member.options}
    if member.api_key_env is not None:
        keyword = "api_key" if instance.interface in ("academic", "resolve") else "secret"
        fields[keyword] = "api_key_env"
    if member.contact_email_env is not None:
        fields["contact_email"] = "contact_email_env"
    for keyword, field_name in fields.items():
        try:
            factory.bind_partial(**{keyword: None})
        except TypeError:
            pass
        else:
            continue
        label = f"{path}.{field_name}"
        reason = f"{label} is incompatible with {instance.path}"
        validation.add(ConfigIssue(label, "factory", reason, related=instance.path))


def _bind_instance(
    instance: ResolvedInstance,
    definition: ProviderDefinition,
    credentials: list[tuple[str, ResolvedCredential]],
    validation: Validation,
) -> ResolvedInstance:
    assert isinstance(instance.binding, EndpointBinding)
    policy = instance.policy
    if policy is not None and not instance.enabled:
        policy = _config_policy(policy)
    defaults = instance.defaults
    names: set[str] = set()
    operation = "fetch" if instance.interface == "fetch" else "search"
    factory = signature(instance.binding.factory)
    for path, member in credentials:
        _check_factory_fields(factory, instance, member, path, validation)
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
            if definition.validate_defaults is not None and (
                definition.contact != "required" or member.contact_email is not None
            ):
                definition.validate_defaults(settings, member.contact_email, instance.defaults)
        except (OptionError, ConfigFailure):
            pass
        else:
            continue
        label = f"{instance.path}.extra_body"
        reason = f"Invalid provider options at {label} for {path}"
        validation.add(ConfigIssue(label, "options", reason, related=path))
    if instance.enabled and policy is not None and names:
        return replace(instance, policy=replace(policy, endpoint_query_keys=frozenset(names)))
    return instance


def _agent_member(
    member: Mapping[str, object], path: str, validation: Validation
) -> tuple[str | None, AgentCredential | None]:
    before = validation.issue_count
    limits = CredentialLimits()
    command: str | None = "agy"
    timeout: float | None = 300.0
    pass_env: tuple[str, ...] = ()
    for position, (key, value) in enumerate(member.items()):
        label = f"{path}.{key}"
        if key in _LIMIT_FIELDS:
            limits.check(key, value, path, validation)
        elif key == "command":
            if is_safe_agent_command(value):
                command = value
            else:
                command = None
                reason = f"{label} must be one executable name or path without flags"
                validation.add(ConfigIssue(label, "command", reason))
        elif key == "timeout_seconds":
            timeout = validation.check(label, "positive_float", _positive_float, value, label)
        elif key == "pass_env":
            if isinstance(value, list) and all(
                isinstance(item, str) and can_display_env_name(item) for item in value
            ):
                pass_env = tuple(value)
            else:
                reason = f"{label} must be an array of environment variable names"
                validation.add(ConfigIssue(label, "pass_env", reason))
        else:
            _unsupported_key(member, key, path, position, validation, credential=True)
    if validation.issue_count != before or path in validation.explained:
        return command, None
    assert timeout is not None and command is not None
    return command, AgentCredential(command, timeout, pass_env, limits.capacity, limits.policy)


def _note_declaration(
    declaration: ProviderDeclaration,
    strategy: CredentialStrategy | None,
    active: bool,
    validation: Validation,
) -> None:
    """Project only validated display fields before inactive or partial data is dropped."""
    if validation.mode != "collect":
        return
    for row in declaration.instances:
        validation.notes.append(
            InstanceNote(row.path, row.key.instance, row.enabled, row.interface, row.endpoint)
        )
    if strategy is not None:
        validation.notes.append(StrategyNote(f"providers.{declaration.name}", active, strategy))


def _note_member(
    path: str,
    active: bool,
    credential: ResolvedCredential | AgentCredential,
    validation: Validation,
) -> None:
    if validation.mode == "collect":
        validation.notes.append(
            MemberNote(path, active, credential.max_concurrency, credential.rate_policy)
        )


def _bind_agent(
    declaration: ProviderDeclaration,
    table: Mapping[str, object],
    validation: Validation,
    commands: list[AgentCommandTarget],
    *,
    active: bool,
) -> ResolvedProvider | None:
    label = f"providers.{declaration.name}"
    before = validation.issue_count
    strategy = validation.check(
        f"{label}.credential_strategy", "strategy", _resolve_credential_strategy, table, label
    )
    _note_declaration(declaration, strategy, active, validation)
    path = f"{label}.credentials"
    rows = validation.table_array(table.get("credentials", []), path)
    if active and rows == [] and _AGENT_FIELDS.isdisjoint(table):
        reason = f"{path} must be a non-empty array of tables when active"
        validation.add(ConfigIssue(path, "required", reason))
    members = []
    for index, raw in enumerate(rows or ()):
        member_path = f"{path}[{index}]"
        member = validation.check(member_path, "table", _require_mapping, raw, member_path)
        if member is not None:
            command, credential = _agent_member(member, member_path, validation)
            if active and command is not None:
                commands.append(AgentCommandTarget(declaration.name, index, command))
            if credential is not None:
                _note_member(member_path, active, credential, validation)
                members.append(credential)
    if validation.issue_count != before or strategy is None:
        return None
    return ResolvedProvider(
        declaration.name,
        declaration.instances,
        kind="agent",
        credential_strategy=strategy,
        credentials=tuple(members) if declaration.active else (),
    )


def _bind_provider(
    declaration: ProviderDeclaration,
    table: Mapping[str, object],
    definition: ProviderDefinition | None,
    environ: Mapping[str, str],
    quotas: QuotaIndex,
    validation: Validation,
    modes: dict[bool, None],
    commands: list[AgentCommandTarget],
    *,
    active: bool,
) -> ResolvedProvider | None:
    if declaration.kind == "agent":
        return _bind_agent(declaration, table, validation, commands, active=active)
    before = validation.issue_count
    use_proxy, strategy, options = _provider_settings(
        declaration.name, table, definition, validation
    )
    _note_declaration(declaration, strategy, active, validation)
    if active and use_proxy is not None:
        modes[use_proxy] = None
    members = _credential_members(
        declaration.name, active, table, options, definition, environ, quotas, validation
    )
    instances = declaration.instances
    if definition is not None:
        instances = tuple(
            _bind_instance(instance, definition, members, validation) for instance in instances
        )
    if validation.issue_count != before or use_proxy is None or strategy is None:
        return None
    return ResolvedProvider(
        declaration.name,
        instances,
        kind=declaration.kind,
        use_proxy=use_proxy,
        credential_strategy=strategy,
        credentials=tuple(member for _, member in members) if declaration.active else (),
    )


def validate_connections(
    data: Mapping[str, object],
    declarations: tuple[ProviderDeclaration, ...],
    catalog: Mapping[str, ProviderDefinition],
    environ: Mapping[str, str],
    validation: Validation,
    *,
    enabled_providers: set[str] | None = None,
) -> tuple[tuple[ResolvedProvider, ...], tuple[bool, ...], tuple[AgentCommandTarget, ...]]:
    """Bind a single snapshot. No adapters or network clients are constructed."""
    providers = _require_mapping(data.get("providers", {}), "providers")
    modes: dict[bool, None] = {}
    commands: list[AgentCommandTarget] = []
    resolved = []
    with QuotaIndex() as quotas:
        for declaration in declarations:
            provider = _bind_provider(
                declaration,
                _require_mapping(providers[declaration.name], f"providers.{declaration.name}"),
                catalog[declaration.name] if declaration.kind == "native" else None,
                environ,
                quotas,
                validation,
                modes,
                commands,
                active=(
                    declaration.name in enabled_providers
                    if enabled_providers is not None
                    else declaration.active
                ),
            )
            if provider is not None:
                resolved.append(provider)
    return tuple(resolved) if not validation.issues else (), tuple(modes), tuple(commands)


def bind_connections(
    data: Mapping[str, object],
    declarations: tuple[ProviderDeclaration, ...],
    catalog: Mapping[str, ProviderDefinition],
    environ: Mapping[str, str],
) -> tuple[ResolvedProvider, ...]:
    providers, _, _ = validate_connections(
        data, declarations, catalog, environ, Validation("first")
    )
    return providers
