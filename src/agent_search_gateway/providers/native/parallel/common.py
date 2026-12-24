"""Shared Parallel credentials and transport."""

from ....contracts.options import NativeOptions, OptionError
from ....observability import SecretValue
from ..web_common import JsonRequester

_FETCH_POLICY_KEYS = frozenset({"max_age_seconds", "timeout_seconds", "disable_cache_fallback"})
_MIN_MAX_AGE_SECONDS = 600


def _validate_fetch_policy(fields: NativeOptions) -> None:
    settings = fields.get("advanced_settings", {})
    if not isinstance(settings, dict):
        raise OptionError("advanced_settings must be an object")
    if "fetch_policy" not in settings:
        return
    value = settings["fetch_policy"]
    if not isinstance(value, dict):
        raise OptionError("fetch_policy must be an object")
    if set(value) - _FETCH_POLICY_KEYS:
        raise OptionError("fetch_policy contains unsupported fields")

    if "max_age_seconds" in value:
        max_age_seconds = value["max_age_seconds"]
        if (
            isinstance(max_age_seconds, bool)
            or not isinstance(max_age_seconds, int)
            or max_age_seconds < _MIN_MAX_AGE_SECONDS
        ):
            raise OptionError("fetch_policy.max_age_seconds must be an integer >= 600")

    if "timeout_seconds" in value:
        timeout_seconds = value["timeout_seconds"]
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)):
            raise OptionError("fetch_policy.timeout_seconds must be numeric")

    if "disable_cache_fallback" in value and not isinstance(value["disable_cache_fallback"], bool):
        raise OptionError("fetch_policy.disable_cache_fallback must be boolean")


class ParallelClient:
    def __init__(
        self,
        *,
        name: str,
        api_url: str,
        secret: SecretValue,
        http_executor: JsonRequester,
    ) -> None:
        self.name = name
        self._api_url = api_url
        self._secret = secret
        self._http = http_executor

    @property
    def _headers(self) -> dict[str, str]:
        return {"x-api-key": self._secret.reveal()}
