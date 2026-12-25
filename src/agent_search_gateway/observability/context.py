"""Task-local identity and provenance for gateway operations."""

from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass

from ..contracts.instances import InstanceKey


@dataclass(frozen=True, slots=True)
class CredentialIdentity:
    """A logical provider and its zero-based credential index, never the credential itself."""

    namespace: str
    provider: str
    index: int


_credential_identity: ContextVar[CredentialIdentity | None] = ContextVar(
    "credential_identity", default=None
)


def current_credential() -> CredentialIdentity | None:
    return _credential_identity.get()


@contextmanager
def credential_context(identity: CredentialIdentity | None) -> Iterator[None]:
    token = _credential_identity.set(identity)
    try:
        yield
    finally:
        _credential_identity.reset(token)


_private_agent_model: ContextVar[bool] = ContextVar("private_agent_model", default=False)


@contextmanager
def agent_model_context(*, supplied: bool) -> Iterator[None]:
    """Carry provenance through the two-argument Agent runner and its owned tasks."""
    previous = _private_agent_model.set(supplied)
    try:
        yield
    finally:
        _private_agent_model.reset(previous)


def agent_model_is_private() -> bool:
    return _private_agent_model.get()


@dataclass(frozen=True, slots=True)
class InvocationIdentity:
    provider: str
    interface: str
    instance: str | None
    ordinal: int | None = None
    position: int | None = None
    endpoint: str | None = None


_invocation: ContextVar[InvocationIdentity | None] = ContextVar("invocation", default=None)


def current_invocation() -> InvocationIdentity | None:
    return _invocation.get()


@contextmanager
def invocation_context(identity: InvocationIdentity | None) -> Iterator[None]:
    previous = _invocation.set(identity)
    try:
        yield
    finally:
        _invocation.reset(previous)


def search_invocation_context(
    provider: str,
    interface: str,
    ordinal: int,
    *,
    instance: str | None = None,
    position: int | None = None,
    endpoint: str | None = None,
) -> AbstractContextManager[None]:
    """Bind the planner's identity to a scheduled task and its descendants."""
    return invocation_context(
        InvocationIdentity(provider, interface, instance, ordinal, position, endpoint)
    )


def instance_context(key: object, interface: str) -> AbstractContextManager[None]:
    """Carry the selected instance through shared pools without losing plan coordinates."""
    current = current_invocation()
    if not isinstance(key, InstanceKey) or (
        current is not None
        and (current.provider, current.instance, current.interface)
        == (key.provider, key.instance, interface)
    ):
        return nullcontext()
    return invocation_context(InvocationIdentity(key.provider, interface, key.instance))


_fetch_stage: ContextVar[str | None] = ContextVar("fetch_stage", default=None)


@contextmanager
def fetch_stage_context(stage: str) -> Iterator[None]:
    """Bind the stage to its pool observers and physical calls."""
    previous = _fetch_stage.set(stage)
    # A nested judge starts with its own pool, independent of the Fetch source.
    parent = _invocation.set(None)
    try:
        yield
    finally:
        _invocation.reset(parent)
        _fetch_stage.reset(previous)


def add_context_fields(fields: dict[str, object]) -> None:
    """Apply task identity before diagnostic text is prepared for logging."""
    invocation = _invocation.get()
    if invocation is not None:
        # Never let fields originating downstream override the configured identity.
        fields["provider"] = invocation.provider
        fields["interface"] = invocation.interface
        if invocation.instance is not None:
            fields["instance"] = invocation.instance
            for name in ("request", "request_id", "ordinal", "position", "credential_index"):
                fields.pop(name, None)
            if invocation.endpoint is not None:
                fields["endpoint"] = invocation.endpoint
        if invocation.ordinal is not None:
            fields["ordinal"] = invocation.ordinal
        if invocation.position is not None:
            fields["position"] = invocation.position
    stage = _fetch_stage.get()
    if stage is not None:
        fields["stage"] = stage
    identity = _credential_identity.get()
    if (
        identity is not None
        and fields.get("provider", identity.provider) == identity.provider
        and (
            invocation is not None
            or fields.get("namespace", identity.namespace) == identity.namespace
        )
    ):
        fields.setdefault("provider", identity.provider)
        fields["namespace"] = identity.namespace
        fields["credential_index"] = identity.index
