"""Independent expectations for the native endpoint inventory."""

from dataclasses import dataclass


@dataclass(frozen=True)
class EndpointCase:
    provider: str
    endpoint: str
    default_interface: str
    interfaces: tuple[str, ...]


ENDPOINT_CASES = (
    EndpointCase("tavily", "search", "web", ("web",)),
    EndpointCase("tavily", "extract", "fetch", ("fetch",)),
    EndpointCase("zhihu", "zhihu_search", "web", ("web",)),
    EndpointCase("zhihu", "global_search", "web", ("web",)),
    EndpointCase("baiduqianfan", "web_search", "web", ("web",)),
    EndpointCase("baiduqianfan", "agentic_search", "web", ("web",)),
)
