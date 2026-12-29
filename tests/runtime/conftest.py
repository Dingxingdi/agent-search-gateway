import logging
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from agent_search_gateway.academic.cached_resolver import CachedOAResolver
from agent_search_gateway.concurrency import CapacityGate
from agent_search_gateway.credentials.pool import CredentialMember
from agent_search_gateway.providers.agent.runner import AntigravityRunner
from agent_search_gateway.providers.llm.pooled import PooledLLMClient
from agent_search_gateway.providers.native.pooled import (
    PooledAcademicProvider,
    PooledOAResolver,
    PooledWebProvider,
)


@pytest.fixture(autouse=True)
def restore_runtime_logger() -> Iterator[None]:
    logger = logging.getLogger("agent_search_gateway.runtime")
    original_handlers = logger.handlers.copy()
    original_level = logger.level
    original_propagate = logger.propagate
    try:
        yield
    finally:
        added_handlers = [
            handler for handler in logger.handlers if handler not in original_handlers
        ]
        logger.handlers[:] = original_handlers
        logger.setLevel(original_level)
        logger.propagate = original_propagate
        for handler in added_handlers:
            handler.close()


def only_member(provider: object) -> CredentialMember[Any]:
    """Return the physical member for single-credential assembly assertions."""
    if isinstance(provider, CachedOAResolver):
        provider = provider._resolver
    assert isinstance(
        provider,
        (
            PooledWebProvider,
            PooledAcademicProvider,
            PooledOAResolver,
            PooledLLMClient,
            AntigravityRunner,
        ),
    )
    (member,) = provider._pool._members
    return member


def configured_capacity(provider: object) -> CapacityGate:
    gate = only_member(provider).capacity
    assert gate is not None
    return gate


def openalex_response(*names: str) -> httpx.Response:
    rows = []
    for i, name in enumerate(names, 1):
        location = {"landing_page_url": f"https://publisher.test/{name}"}
        if name == "complete":
            location.update(pdf_url="https://publisher.test/complete.pdf", license="original")
        oa = {"is_oa": False, "oa_status": "closed"} if name == "complete" else {}
        rows.append(
            {
                "id": f"W{i}",
                "title": name,
                "doi": f"10.1234/{name}",
                "primary_location": location,
                "open_access": oa,
            }
        )
    return httpx.Response(200, json={"results": rows})
