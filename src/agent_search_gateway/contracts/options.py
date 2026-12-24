"""Structural validation for provider-native options and raw request JSON."""

import json
import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Protocol, TypeAlias, runtime_checkable
from urllib.parse import parse_qsl, urlencode

NativeOptions: TypeAlias = dict[str, object]
OptionsMap: TypeAlias = dict[str, NativeOptions]

_OMITTED = object()
_MAX_NATIVE_DEPTH = 32
# HTTPX rejects a query component longer than 65,536 encoded bytes.
_MAX_QUERY_BYTES = 65_536


@dataclass(frozen=True)
class OperationPolicy:
    """Constraints on native fields for one adapter operation."""

    protected: tuple[tuple[str, ...], ...] = ()
    validate: Callable[[NativeOptions], None] | None = None
    validate_transport: Callable[[NativeOptions, str], None] | None = None
    removed_config_keys: Mapping[str, str] = field(default_factory=dict, hash=False)
    # Each path locates a query object. The empty path denotes the native root.
    query_paths: tuple[tuple[str, ...], ...] = ()
    endpoint_query_keys: frozenset[str] = field(default=frozenset(), repr=False)
    required_defaults: tuple[str, ...] = ()
    validate_layer: Callable[[NativeOptions], None] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "removed_config_keys", MappingProxyType(dict(self.removed_config_keys))
        )

    def bind_query(self, url: object) -> "OperationPolicy":
        """Reserve decoded query names without retaining the address or its values."""
        if not self.query_paths or not isinstance(url, str):
            return self
        query = url.partition("#")[0].partition("?")[2]
        names = frozenset(key for key, _ in parse_qsl(query, keep_blank_values=True))
        if not names:
            return self
        return replace(self, endpoint_query_keys=self.endpoint_query_keys | names)

    def missing_default(self, configured: NativeOptions) -> str | None:
        for key in self.required_defaults:
            if key not in configured:
                return key
        return None


@dataclass(frozen=True, slots=True)
class PreparedOptions:
    """Owned fields for one operation, with a separate diagnostic privacy flag."""

    values: NativeOptions = field(repr=False)
    private: bool
    goal: str | None = field(default=None, repr=False)
    branch_queries: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    keywords: tuple[str, ...] | None = field(default=None, repr=False)


class OptionError(ValueError):
    """A fixed input error that never contains caller-supplied fields or values."""


class EncodedQueryTooLarge(OptionError):
    """The URL or encoded query exceeds the transport limit."""


class _NamedProvider(Protocol):
    name: str


@runtime_checkable
class OptionPreparer(Protocol):
    """A logical provider can prepare native fields before acquiring a credential."""

    def supports_options(self, operation: str) -> bool: ...

    def prepare_options(
        self, operation: str, override: NativeOptions, *, target: str | None = None
    ) -> PreparedOptions: ...


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise OptionError("Duplicate JSON field")
        result[key] = value
    return result


def _check_scalar(value: object) -> None:
    if value is None or isinstance(value, bool):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise OptionError("Expected a finite number")
        return
    if not isinstance(value, str | int):
        raise OptionError("Expected a JSON value")
    try:
        if isinstance(value, str):
            value.encode("utf-8")
        else:
            # A materialized integer may exceed the interpreter's decimal digit limit.
            json.dumps(value)
        return
    except ValueError:
        pass
    raise OptionError("Expected a UTF-8 JSON value")


def _check_decoded(value: object) -> None:
    # json.loads accepts lone surrogate escapes and non-finite floats, including 1e999.
    if isinstance(value, dict):
        for key, child in value.items():
            _check_scalar(key)
            _check_decoded(child)
    elif isinstance(value, list):
        for child in value:
            _check_decoded(child)
    elif isinstance(value, str | float):
        # Decoding has already enforced the integer digit limit.
        _check_scalar(value)


def strict_json_loads(text: str) -> object:
    """Parse a request or CLI document without applying the native depth limit."""
    try:
        value: object = json.loads(text, object_pairs_hook=_unique_object)
        _check_decoded(value)
        return value
    except (ValueError, RecursionError):
        # Do not retain a parser exception with the source document as context.
        pass
    raise OptionError("Invalid JSON")


def _copy_value(value: object, depth: int) -> object:
    if depth > _MAX_NATIVE_DEPTH and isinstance(value, dict | list):
        raise OptionError("Provider options exceed the nesting limit")
    if isinstance(value, dict):
        return _copy_object(value, depth)
    if isinstance(value, list):
        return [_copy_value(child, depth + 1) for child in value]
    _check_scalar(value)
    return value


def _checked_key(key: object) -> str:
    if not isinstance(key, str) or not key.strip():
        raise OptionError("Expected a nonblank string key")
    _check_scalar(key)
    return key


def _copy_object(value: dict[object, object], depth: int) -> NativeOptions:
    return {_checked_key(key): _copy_value(child, depth + 1) for key, child in value.items()}


def validate_native(value: object) -> NativeOptions:
    """Return independent, ordinary JSON containers for one provider operation."""
    if not isinstance(value, dict):
        raise OptionError("Expected an object")
    return _copy_object(value, 1)


def validate_request_override(value: object) -> NativeOptions:
    """Copy a request's extra_body without allowing a model override."""
    fields = validate_native(value)
    if "model" in fields:
        raise OptionError("Select an instance instead of overriding the model")
    return fields


def validate_query_scalars(fields: NativeOptions) -> None:
    """Require one non-null scalar per field after native JSON validation."""
    if any(not isinstance(value, str | int | float | bool) for value in fields.values()):
        raise OptionError("Expected a scalar query parameter")
    # Reject unrepresentable defaults even before a search query or URL is known.
    validate_encoded_query(urlencode(fields))


def validate_encoded_query(encoded: str) -> None:
    """HTTPX bounds a supplied URL string or a separately supplied query component."""
    if len(encoded) > _MAX_QUERY_BYTES:
        raise EncodedQueryTooLarge("Encoded query options are too large")


def validate_options_map(value: object) -> OptionsMap:
    """Validate a canonical alias map, counting depth from each native root."""
    if not isinstance(value, dict):
        raise OptionError("Expected an object")
    return {_checked_key(alias): validate_native(fields) for alias, fields in value.items()}


def normalize_options(provider: str | None, supplied_object: object) -> OptionsMap:
    """Expand public shorthand once, using the client's normalized selector."""
    if provider is not None and isinstance(supplied_object, dict):
        if provider not in supplied_object:
            supplied_object = {provider: supplied_object}
        elif len(supplied_object) != 1:
            raise OptionError("Provider wrapper must be the only field")
    return validate_options_map(supplied_object)


def validate_targets(options: OptionsMap, selected_names: Iterable[str]) -> None:
    """Require exact selected aliases, including those with empty overrides."""
    if not set(options).issubset(selected_names):
        raise OptionError("Options target an unselected provider")


def prepare_selected_options(
    providers: Sequence[_NamedProvider],
    operation: str,
    options: OptionsMap | None,
    *,
    target: str | None = None,
) -> dict[str, PreparedOptions]:
    """Prepare the whole selection synchronously, preserving unbound one-argument calls."""
    overrides = options if options is not None else {}
    validate_targets(overrides, (provider.name for provider in providers))
    prepared = {}
    for provider in providers:
        if isinstance(provider, OptionPreparer) and provider.supports_options(operation):
            prepared[provider.name] = provider.prepare_options(
                operation, overrides.get(provider.name, {}), target=target
            )
        elif provider.name in overrides:
            raise OptionError("Unsupported provider operation")
    return prepared


def _overlay(base: NativeOptions, updates: NativeOptions, *, disjoint: bool = False) -> None:
    """Merge two owned trees, reusing only containers private to this call."""
    for key, value in updates.items():
        previous = base.get(key)
        if isinstance(previous, dict) and isinstance(value, dict):
            _overlay(previous, value, disjoint=disjoint)
        elif disjoint and key in base:
            # A missed policy declaration is an integration bug, never a bad input.
            raise RuntimeError("Provider parameter collision")
        else:
            base[key] = value


# Normalize only for exact control-name comparisons. Adapter paths and the
# resulting payload retain their original spelling, including literal dots.
_RESTRICTED_NAMES = frozenset(
    {
        # Credentials, environment references and contact identities
        "apikey",
        "xapikey",
        "xsubscriptiontoken",
        "xgoogapikey",
        "sgaiapikey",
        "apitoken",
        "xapitoken",
        "token",
        "idtoken",
        "sessiontoken",
        "accesstoken",
        "xaccesstoken",
        "refreshtoken",
        "authtoken",
        "xauthtoken",
        "jwt",
        "auth",
        "authkey",
        "authentication",
        "authorization",
        "bearer",
        "bearertoken",
        "password",
        "secret",
        "accesssecret",
        "clientsecret",
        "apisecret",
        "privatekey",
        "credential",
        "credentials",
        "env",
        "environment",
        "passenv",
        "apikeyenv",
        "tokenenv",
        "accesstokenenv",
        "authtokenenv",
        "apitokenenv",
        "secretenv",
        "credentialenv",
        "contactemailenv",
        "contact",
        "contactemail",
        "email",
        "mailto",
        # HTTP transport
        "endpoint",
        "apiendpoint",
        "baseurl",
        "apiurl",
        "searchapiurl",
        "fetchapiurl",
        "endpointurl",
        "apibase",
        "apibaseurl",
        "proxy",
        "proxies",
        "useproxy",
        "proxyurl",
        "httpproxy",
        "httpsproxy",
        "allproxy",
        "noproxy",
        "trustenv",
        "proxyusername",
        "proxypassword",
        "proxyauth",
        "proxyauthorization",
        "cookie",
        "cookies",
        "setcookie",
        "header",
        "headers",
        "requestheaders",
        "httpheaders",
        "extraheaders",
        "customheaders",
        # Gateway scheduling
        "credentialstrategy",
        "providerstrategy",
        "enablefetch",
        "enablesearch",
        "maxconcurrency",
        "defaultmaxconcurrency",
        "ratelimit",
        "ratelimits",
        "minintervalseconds",
        "maxattempts",
        "basedelayseconds",
        "maxdelayseconds",
        "requesttimeoutseconds",
    }
)
# Broader control words also occur in unrelated nested API structures.
_ROOT_CONTROLS = frozenset(
    {
        "provider",
        "providers",
        "strategy",
        "enabled",
        "routing",
        "route",
        "interface",
        "protocol",
        "command",
        "timeoutseconds",
        "extrabody",
        "fetchllm",
        "fetchorder",
        "inputlimits",
        "llmrequestbodybytes",
        "agentpromptbytes",
        "quota",
        "quotas",
        "retry",
        "retries",
    }
)


def _check_controls(value: object, *, root: bool = False) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            name = "".join(character for character in key.casefold() if character.isalnum())
            if name in _RESTRICTED_NAMES or (root and name in _ROOT_CONTROLS):
                raise OptionError("Restricted provider option")
            _check_controls(child)
    elif isinstance(value, list):
        for item in value:
            _check_controls(item)


def validate_provider_fields(value: object) -> NativeOptions:
    """Copy native fields and reject gateway controls before protocol-specific checks."""
    fields = validate_native(value)
    _check_controls(fields, root=True)
    return fields


def _checked_layer(policy: OperationPolicy, value: object) -> NativeOptions:
    fields = validate_provider_fields(value)
    for path in policy.protected:
        current = fields
        for index, key in enumerate(path):
            if key not in current:
                break
            child = current[key]
            if index == len(path) - 1 or not isinstance(child, dict):
                raise OptionError("Protected provider option")
            current = child
    if policy.endpoint_query_keys:
        for query in _query_objects(policy, fields):
            if not policy.endpoint_query_keys.isdisjoint(query):
                raise OptionError("Protected provider option")
    if policy.validate_layer is not None:
        # A validator must not mutate the checked tree before the overlay.
        policy.validate_layer(validate_native(fields))
    return fields


def merge_request_options(
    policy: OperationPolicy, owned_defaults: NativeOptions, override: NativeOptions
) -> NativeOptions:
    """Overlay a checked request on an owned copy of prevalidated legacy defaults."""
    _overlay(owned_defaults, _checked_layer(policy, override))
    return validate_native(owned_defaults)


def _query_objects(policy: OperationPolicy, fields: NativeOptions) -> Iterable[NativeOptions]:
    for path in policy.query_paths:
        current = fields
        for key in path:
            child = current.get(key, {})
            if not isinstance(child, dict):
                raise OptionError("Expected a query object")
            current = child
        yield current


def _validate_effective(policy: OperationPolicy, fields: NativeOptions) -> NativeOptions:
    for query in _query_objects(policy, fields):
        validate_query_scalars(query)
    if policy.validate is not None:
        policy.validate(fields)
    # Recheck structure and protected paths after the validator has run.
    return _checked_layer(policy, fields)


def resolve_options(
    policy: OperationPolicy,
    configured: object,
    override: object,
    *,
    instance_override: object = _OMITTED,
) -> NativeOptions:
    """Check each layer before merging, then validate the effective operation."""
    config = _checked_layer(policy, configured)
    request = _checked_layer(policy, override)
    local = {} if instance_override is _OMITTED else _checked_layer(policy, instance_override)
    if policy.missing_default(config) is not None:
        raise OptionError("Missing required provider default")
    if request or local:
        # A request cannot repair an invalid configuration. The two partial
        # overrides may, however, supply complementary fields.
        if policy.validate is not None or policy.query_paths:
            _validate_effective(policy, validate_native(config))
        _overlay(config, request)
        _overlay(config, local)
    return _validate_effective(policy, config)


def prepare_options(
    policy: OperationPolicy,
    configured: object,
    override: object,
    *,
    instance_override: object = _OMITTED,
    transport_kinds: tuple[str, ...] = (),
) -> PreparedOptions:
    """Track privacy from explicit inputs independently of the resolved fields."""
    values = resolve_options(policy, configured, override, instance_override=instance_override)
    if policy.validate_transport is not None:
        for kind in transport_kinds:
            policy.validate_transport(validate_native(values), kind)
    private = bool(
        configured or override or (instance_override is not _OMITTED and instance_override)
    )
    return PreparedOptions(values, private=private)


def compose_parameters(core: Mapping[str, object], native: Mapping[str, object]) -> NativeOptions:
    """Build a fresh request from adapter inputs and already resolved fields."""
    combined = validate_native(dict(core))
    _overlay(combined, validate_native(dict(native)), disjoint=True)
    return combined
