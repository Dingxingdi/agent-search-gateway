"""ScrapeDo shared transport."""

from ....contracts.options import OperationPolicy
from ..proxy import ProxyClient
from ..web_common import PROXY_CONTROLS

POLICY = OperationPolicy(
    protected=(
        ("token",),
        ("playWithBrowser",),
        ("play_with_browser",),
        ("returnJSON",),
        ("returnJson",),
        ("setCookies",),
        *PROXY_CONTROLS,
    ),
    query_paths=((),),
)


class ScrapeDoClient(ProxyClient):
    def _target(self, operation: str, target: str) -> tuple[str, dict[str, str]]:
        if operation == "search":
            return "/plugin/google/search", {"token": self._secret.reveal(), "q": target}
        return "", {"token": self._secret.reveal(), "url": target, "output": "markdown"}
