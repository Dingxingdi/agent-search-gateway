"""Task-local identity and provenance for gateway operations."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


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


_search_invocation: ContextVar[tuple[str, str, int, str | None, int | None] | None] = ContextVar(
    "search_invocation", default=None
)


@contextmanager
def search_invocation_context(
    provider: str,
    interface: str,
    ordinal: int,
    *,
    instance: str | None = None,
    position: int | None = None,
) -> Iterator[None]:
    """Bind the planner's identity to a scheduled task and its descendants."""
    previous = _search_invocation.set((provider, interface, ordinal, instance, position))
    try:
        yield
    finally:
        _search_invocation.reset(previous)


_fetch_stage: ContextVar[str | None] = ContextVar("fetch_stage", default=None)


@contextmanager
def fetch_stage_context(stage: str) -> Iterator[None]:
    """Bind the stage to its pool observers and physical calls."""
    previous = _fetch_stage.set(stage)
    try:
        yield
    finally:
        _fetch_stage.reset(previous)


def add_context_fields(fields: dict[str, object]) -> None:
    """Apply task identity before diagnostic text is prepared for logging."""
    invocation = _search_invocation.get()
    if invocation is not None:
        # Never let fields originating downstream override the configured identity.
        fields["provider"], fields["interface"], fields["ordinal"], instance, position = invocation
        if instance is not None:
            fields["instance"] = instance
            fields["position"] = position
    stage = _fetch_stage.get()
    if stage is not None:
        fields["stage"] = stage
    identity = _credential_identity.get()
    if (
        identity is not None
        and fields.get("provider", identity.provider) == identity.provider
        and fields.get("namespace", identity.namespace) == identity.namespace
    ):
        fields.setdefault("provider", identity.provider)
        fields.setdefault("namespace", identity.namespace)
        fields.setdefault("credential_index", identity.index)
