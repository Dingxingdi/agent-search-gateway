"""Resolve HTTP members once and validate every active instance against all of them."""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from inspect import Signature, signature

from ..contracts.instances import EndpointBinding, ProviderDefinition
from ..contracts.options import OptionError, prepare_options
from ..credentials.pool import CredentialStrategy
from ..credentials.quota import QuotaIndex
from ..errors import ConfigFailure
from ..provider_config import (
    ResolvedCredential,
    _config_error,
    _credential_members,
    _require_mapping,
    _resolve_credential_strategy,
    _resolve_use_proxy,
)
from .declarations import ProviderDeclaration, ResolvedInstance


@dataclass(frozen=True, slots=True)
class ResolvedProvider(ProviderDeclaration):
    use_proxy: bool = True
    credential_strategy: CredentialStrategy = "round_robin"
    credentials: tuple[ResolvedCredential, ...] = ()

    @property
    def transport_kinds(self) -> tuple[str, ...]:
        return tuple(c.transport_kind for c in self.credentials if c.transport_kind is not None)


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
        (definition,) if definition else (),
        definition.authentication if definition else "required",
        definition.contact if definition else "none",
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
