"""Academic provider staging and paper finalization."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence

from ..academic.aggregator import PaperAggregator
from ..academic.enrichment import enrich_paper_records
from ..contracts.execution import AcademicSearchProvider, OAResolver
from ..contracts.options import PreparedOptions
from ..contracts.results import PaperRecord, PaperSearchHit
from ..errors import ErrorCode, ExecutionFailure
from ..observability import elapsed_ms, log_event
from ..observability.diagnostics import diagnostic_fields_from_failure, safe_failure_reason
from ..storage.url_store import URLStore


async def finalize_paper_hits(
    hits: Sequence[PaperSearchHit],
    *,
    aggregator: PaperAggregator,
    resolver: OAResolver | None,
    store: URLStore,
) -> list[PaperRecord]:
    """Apply the one shared aggregate -> OA enrich -> landing admission policy."""

    records = aggregator.aggregate(hits)
    enriched = await enrich_paper_records(records, resolver)
    for record in enriched:
        admission_abstract = record.abstract.strip() or record.title.strip()
        store.admit(record.url, admission_abstract)
    return enriched


async def run_academic_provider(
    provider: AcademicSearchProvider,
    query: str,
    effective_options: PreparedOptions | None,
    *,
    logger: logging.Logger,
    monotonic: Callable[[], float],
) -> list[PaperSearchHit]:
    started = monotonic()
    log_event(
        logger,
        logging.DEBUG,
        "provider_started",
        provider=provider.name,
        stage="paper_search",
    )
    private = effective_options is not None and effective_options.private
    try:
        if effective_options is None:
            hits = await provider.search(query)
        else:
            hits = await provider.search(query, effective_options=effective_options)
        if not isinstance(hits, list):
            raise TypeError("academic provider search result must be a list")
        if any(not isinstance(hit, PaperSearchHit) for hit in hits):
            raise TypeError("academic provider search result contains an invalid item")
    except (asyncio.CancelledError, Exception) as exc:
        log_event(
            logger,
            logging.DEBUG,
            "provider_failed",
            provider=provider.name,
            stage="paper_search",
            error_type=type(exc).__name__,
            elapsed_ms=elapsed_ms(monotonic, started),
            reason=safe_failure_reason(exc),
            exc_info=False,
            **diagnostic_fields_from_failure(exc, private_options=private),
        )
        if isinstance(exc, asyncio.CancelledError | ExecutionFailure):
            raise
        raise ExecutionFailure(
            ErrorCode.ALL_PROVIDERS_FAILED,
            f"Academic provider {provider.name} returned invalid data",
        ) from exc
    log_event(
        logger,
        logging.DEBUG,
        "provider_completed",
        provider=provider.name,
        stage="paper_search",
        results=len(hits),
        elapsed_ms=elapsed_ms(monotonic, started),
    )
    return hits
