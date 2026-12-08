"""Native Apify Web Search and Web Fetch adapter."""

from collections.abc import Mapping

from ...errors import ConfigFailure, ErrorCode, InputFailure
from ...observability import SecretValue
from ...url_normalization import normalize_url
from .common import JsonRequester


class ApifyAdapter:
    @staticmethod
    def validate_config(options: Mapping[str, object], has_api_key: bool) -> None:
        for field in ("search_api_url", "fetch_api_url"):
            value = options.get(field)
            if not isinstance(value, str):
                raise ConfigFailure(ErrorCode.CONFIG_ERROR, f"{field} requires an HTTP(S) URL")
            try:
                normalize_url(value)
            except InputFailure:
                raise ConfigFailure(
                    ErrorCode.CONFIG_ERROR, f"{field} requires an HTTP(S) URL"
                ) from None

    def __init__(
        self,
        *,
        name: str,
        search_api_url: str,
        fetch_api_url: str,
        secret: SecretValue,
        http_executor: JsonRequester,
    ) -> None:
        self.name = name
        self._search_api_url = search_api_url
        self._fetch_api_url = fetch_api_url
        self._secret = secret
        self._http = http_executor
