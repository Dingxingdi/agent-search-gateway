"""Qianfan web and agentic search."""

from ....contracts.inputs import prefer_question
from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import KeywordSearchHit
from .agentic_search import AgenticSearch
from .web_search import WebSearch

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "baiduqianfan",
    endpoint_map(
        (
            WebSearch.operation,
            EndpointDefinition.single(
                "web",
                EndpointBinding(
                    WebSearch,
                    WebSearch.search_policy,
                    KeywordSearchHit,
                    bind_search=prefer_question,
                ),
            ),
        ),
        (
            AgenticSearch.operation,
            EndpointDefinition.single(
                "web",
                EndpointBinding(
                    AgenticSearch,
                    AgenticSearch.search_policy,
                    KeywordSearchHit,
                    bind_search=prefer_question,
                ),
            ),
        ),
    ),
    required_config_keys=frozenset(),
)
