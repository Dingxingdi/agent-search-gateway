"""Registration-order-preserving web provider registry."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Literal

from ..contracts.inputs import SearchBinder, prefer_question
from ..contracts.instances import ProviderCapabilities
from ..contracts.options import OperationPolicy
from ..url_normalization import NormalizedURL

WEB_ENDPOINT_KEYS = frozenset({"api_url", "search_api_url", "fetch_api_url"})

WebStage = Literal["search", "fetch"]
WebProviderFactory = Callable[..., object]


@dataclass(frozen=True, slots=True)
class WebProviderRegistration:
    name: str
    capabilities: ProviderCapabilities
    factory: WebProviderFactory
    allowed_config_keys: frozenset[str]
    requires_api_key: bool = True
    supports_optional_api_key: bool = False
    validate_config: Callable[[Mapping[str, object], bool], None] | None = None
    credential_override_keys: frozenset[str] = frozenset()
    operation_policies: Mapping[str, OperationPolicy] = field(default_factory=dict, hash=False)

    # Classify each eligible member without passing credentials to operation validators.
    transport_kind: Callable[[Mapping[str, object], bool], str] | None = None

    bind_search: SearchBinder = prefer_question
    supports_url: Callable[[NormalizedURL], bool] | None = None

    required_config_keys: frozenset[str] = frozenset()

    @property
    def credential_option_keys(self) -> frozenset[str]:
        return self.allowed_config_keys & (WEB_ENDPOINT_KEYS | self.credential_override_keys)


class ProviderRegistry:
    def __init__(self) -> None:
        self._registrations: dict[str, WebProviderRegistration] = {}

    def register(self, registration: WebProviderRegistration) -> None:
        if registration.name in self._registrations:
            raise ValueError(f"provider already registered: {registration.name}")
        self._registrations[registration.name] = registration

    def get(self, name: str) -> WebProviderRegistration | None:
        return self._registrations.get(name)

    def require(self, name: str) -> WebProviderRegistration:
        registration = self.get(name)
        if registration is None:
            raise KeyError(name)
        return registration

    def capabilities(self, name: str) -> ProviderCapabilities:
        return self.require(name).capabilities

    def list_in_registration_order(self) -> tuple[WebProviderRegistration, ...]:
        return tuple(self._registrations.values())

    def for_stage(self, stage: WebStage) -> tuple[WebProviderRegistration, ...]:
        if stage == "search":
            return tuple(item for item in self._registrations.values() if item.capabilities.search)
        return tuple(item for item in self._registrations.values() if item.capabilities.fetch)
