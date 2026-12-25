"""ScraperAPI shared transport."""

from ....contracts.options import OperationPolicy
from ..proxy import ProxyClient
from ..web_common import PROXY_CONTROLS

POLICY = OperationPolicy(
    protected=(
        ("api_key",),
        ("autoparse",),
        ("screenshot",),
        ("js_scenario",),
        ("keep_headers",),
        *PROXY_CONTROLS,
    ),
    query_paths=((),),
)


class ScraperAPIClient(ProxyClient):
    def _target(self, operation: str, target: str) -> tuple[str, dict[str, str]]:
        if operation == "search":
            return "/structured/google/search", {"api_key": self._secret.reveal(), "query": target}
        return "", {"api_key": self._secret.reveal(), "url": target}
