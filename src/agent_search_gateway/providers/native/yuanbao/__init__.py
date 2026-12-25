"""Yuanbao native endpoints."""

from ....contracts.inputs import prefer_question
from ....contracts.instances import (
    EndpointBinding,
    EndpointDefinition,
    ProviderDefinition,
    endpoint_map,
)
from ....contracts.results import KeywordSearchHit
from .search_pro import YuanbaoAdapter

__all__ = ["DEFINITION"]

DEFINITION = ProviderDefinition(
    "yuanbao",
    endpoint_map(
        (
            "search_pro",
            EndpointDefinition.single(
                "web",
                EndpointBinding(
                    YuanbaoAdapter,
                    YuanbaoAdapter.search_policy,
                    KeywordSearchHit,
                    bind_search=prefer_question,
                ),
            ),
        ),
    ),
    required_config_keys=frozenset(),
)
