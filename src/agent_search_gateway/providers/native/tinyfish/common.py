"""Shared TinyFish credentials and transport."""

from ....observability import SecretValue
from ..web_common import JsonRequester, endpoint


class TinyFishClient:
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
        self._search_api_url = endpoint(search_api_url, "")
        self._fetch_api_url = fetch_api_url.rstrip("/")
        self._secret = secret
        self._http = http_executor

    @property
    def _headers(self) -> dict[str, str]:
        return {"X-API-Key": self._secret.reveal()}
