"""Post-deduplication open-access enrichment for paper records."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace

from ..concurrency import join_cleanup
from ..contracts.execution import OAResolver
from ..contracts.results import OAResolution, PaperRecord
from ..errors import ExecutionFailure, ProtocolFailure
from ..observability import log_event
from ..observability.context import instance_context
from ..observability.diagnostics import (
    best_effort_diagnostics,
    diagnostic_fields_from_failure,
    safe_failure_reason,
)
from .cached_resolver import CachedOAResolver
from .normalization import normalize_doi

_LOGGER = logging.getLogger(__name__)


async def enrich_paper_records(
    records: list[PaperRecord],
    resolver: OAResolver | None,
) -> list[PaperRecord]:
    """Enrich DOI-bearing papers without allowing resolver failures to drop records."""

    if resolver is None:
        return list(records)
    keys = [_eligible_doi(record) for record in records]
    unique = dict.fromkeys(key for key in keys if key is not None)
    if not unique:
        return list(records)

    tasks: list[asyncio.Task[OAResolution | None]] = []
    batch = None
    cancelled = False
    try:
        key = resolver.key if isinstance(resolver, CachedOAResolver) else None
        with instance_context(key, "resolve"):
            for doi in unique:
                tasks.append(asyncio.create_task(_lookup(resolver, doi)))
        batch = asyncio.gather(*tasks)
        # Only this owner should cancel children, once, even during repeated cancellation.
        outcomes = await asyncio.shield(batch)
    except asyncio.CancelledError:
        cancelled = True
        raise
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        try:
            await join_cleanup(asyncio.create_task(_settle(tasks, batch)))
        except asyncio.CancelledError:
            # Preserve the initiating cancellation, including one raised by a resolver.
            if not cancelled:
                raise

    resolutions = dict(zip(unique, outcomes, strict=True))
    return [
        _apply_resolution(record, resolutions[key]) if key is not None else record
        for record, key in zip(records, keys, strict=True)
    ]


def _eligible_doi(record: PaperRecord) -> str | None:
    if (
        record.pdf_url is None
        or record.is_open_access is None
        or not record.oa_status
        or not record.license
    ):
        return normalize_doi(record.identifiers.doi)
    return None


async def _settle(
    tasks: list[asyncio.Task[OAResolution | None]],
    batch: asyncio.Future[list[OAResolution | None]] | None,
) -> None:
    await asyncio.gather(*tasks, return_exceptions=True)
    if batch is not None:
        # The shielded gather may have failed after its owner was cancelled.
        await asyncio.gather(batch, return_exceptions=True)


async def _lookup(resolver: OAResolver, doi: str) -> OAResolution | None:
    try:
        log_event(
            _LOGGER,
            logging.DEBUG,
            "provider_started",
            provider=resolver.name,
            stage="oa_resolve",
        )
        resolution = await resolver.resolve(doi)
        log_event(
            _LOGGER,
            logging.DEBUG,
            "provider_completed",
            provider=resolver.name,
            stage="oa_resolve",
            outcome="no_match" if resolution is None else "resolved",
        )
    except asyncio.CancelledError:
        log_event(
            _LOGGER,
            logging.DEBUG,
            "provider_failed",
            provider=resolver.name,
            stage="oa_resolve",
            category="cancelled",
            reason="cancelled",
            error_type="CancelledError",
        )
        raise
    except Exception as exc:
        log_event(
            _LOGGER,
            logging.DEBUG,
            "provider_failed",
            provider=resolver.name,
            stage="oa_resolve",
            category=_failure_category(exc),
            reason=(
                "rate_limit_wait_timeout"
                if safe_failure_reason(exc) == "rate_limit_wait_timeout"
                else "resolver_failed"
            ),
            error_type=type(exc).__name__,
            exc_info=False,
            **diagnostic_fields_from_failure(
                exc,
                private_options=isinstance(resolver, CachedOAResolver) and resolver.private_options,
            ),
        )
        log_event(
            _LOGGER,
            logging.DEBUG,
            "paper_enrichment_failed",
            resolver=resolver.name,
            stage="oa_resolve",
            error_type=type(exc).__name__,
        )
        return None
    return resolution


def _failure_category(exc: BaseException) -> object:
    category = "protocol" if isinstance(exc, ProtocolFailure) else "unknown"
    if isinstance(exc, ExecutionFailure):
        return best_effort_diagnostics(lambda: exc.diagnostics).get("category", category)
    return category


def _apply_resolution(record: PaperRecord, resolution: OAResolution | None) -> PaperRecord:
    if resolution is None:
        return record
    return replace(
        record,
        pdf_url=record.pdf_url or resolution.pdf_url,
        is_open_access=(
            record.is_open_access
            if record.is_open_access is not None
            else resolution.is_open_access
        ),
        oa_status=record.oa_status or resolution.oa_status,
        license=record.license or resolution.license,
    )
