"""Validate all enabled Fetch options before admitting a request to shared work."""

from collections.abc import Mapping
from typing import TYPE_CHECKING

from ..contracts.instances import InstanceKey
from ..contracts.options import OptionError, PreparedOptions, prepare_options
from ..contracts.requests import FetchOverrides
from ..errors import ErrorCode, InputFailure
from ..providers.native.pooled import PooledWebProvider
from ..url_normalization import NormalizedURL

if TYPE_CHECKING:
    from ..runtime.bindings import BoundInstance


def _prepare_instance(
    bound: "BoundInstance", override: FetchOverrides | None, url: NormalizedURL
) -> PreparedOptions | None:
    if bound.resolved.kind == "agent":
        if override is not None:
            raise OptionError("Agent does not support provider options")
        return None

    row = override or FetchOverrides()
    entry = (row.instances or {}).get(bound.resolved.key.instance)
    body = row.extra_body or {}
    local = entry.extra_body if entry and entry.extra_body is not None else {}
    if "model" in body or "model" in local:
        raise OptionError("Cannot override the instance model")

    target = bound.target
    if isinstance(target, PooledWebProvider):
        if not target.supports_options("fetch"):
            if row.extra_body is not None or entry is not None:
                raise OptionError("Unsupported fetch options")
            return None
        if body and local:
            # Check the provider-wide request against this endpoint and every
            # transport before the instance can replace an invalid field.
            target.prepare_options("fetch", body, target=url)
        return target.prepare_options("fetch", body, target=url, instance_override=local)

    policy = bound.resolved.policy
    if policy is None:
        raise RuntimeError("Missing LLM option policy")
    return prepare_options(policy, bound.resolved.defaults, body, instance_override=local)


class FetchPreflight:
    def __init__(self, fetch_view: Mapping[InstanceKey, "BoundInstance"]) -> None:
        self._view = fetch_view
        self._providers = frozenset(key.provider for key in fetch_view)

    def prepare_fetch_options(
        self, options: Mapping[str, FetchOverrides], *, url: NormalizedURL
    ) -> Mapping[InstanceKey, PreparedOptions]:
        """Validate names even for empty overrides. URL eligibility belongs to selection."""
        try:
            for provider, row in options.items():
                if provider not in self._providers or any(
                    InstanceKey(provider, name) not in self._view for name in row.instances or ()
                ):
                    raise OptionError("Unknown fetch target")

            prepared = {}
            for key, bound in self._view.items():
                item = _prepare_instance(bound, options.get(key.provider), url)
                if item is not None:
                    prepared[key] = item
            return prepared
        except OptionError:
            # The original validator error can retain private request data.
            pass
        raise InputFailure(ErrorCode.BAD_REQUEST, "Invalid provider options")
