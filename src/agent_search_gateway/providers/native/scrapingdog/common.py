"""ScrapingDog shared transport."""

from ....contracts.options import OperationPolicy
from ..proxy import ProxyClient
from ..web_common import PROXY_CONTROLS

POLICY = OperationPolicy(
    protected=(
        ("api_key",),
        ("extract_rules",),
        ("return_json",),
        ("screenshot",),
        ("js_instructions",),
        *PROXY_CONTROLS,
    ),
    query_paths=((),),
)


class ScrapingDogClient(ProxyClient):
    def _target(self, operation: str, target: str) -> tuple[str, dict[str, str]]:
        if operation == "search":
            return "/google", {"api_key": self._secret.reveal(), "query": target}
        return "/scrape", {"api_key": self._secret.reveal(), "url": target}
