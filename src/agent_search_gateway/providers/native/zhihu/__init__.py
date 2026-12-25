"""Zhihu site and global search."""

from ....contracts.inputs import prefer_question, prefer_terms
from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import KeywordSearchHit
from .global_search import GlobalSearch
from .zhihu_search import ZhihuSearch

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "zhihu",
    endpoint_map(
        (
            ZhihuSearch.operation,
            EndpointDefinition.single(
                "web",
                EndpointBinding(
                    ZhihuSearch,
                    ZhihuSearch.search_policy,
                    KeywordSearchHit,
                    bind_search=prefer_terms,
                ),
            ),
        ),
        (
            GlobalSearch.operation,
            EndpointDefinition.single(
                "web",
                EndpointBinding(
                    GlobalSearch,
                    GlobalSearch.search_policy,
                    KeywordSearchHit,
                    bind_search=prefer_question,
                ),
            ),
        ),
    ),
    required_config_keys=frozenset(),
)
