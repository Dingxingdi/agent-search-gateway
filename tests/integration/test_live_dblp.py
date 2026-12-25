"""Isolated dblp publication search probes."""

import asyncio
import json
import logging
import os
import re
import time
import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from unittest.mock import patch

import httpx
import pytest

from agent_search_gateway import __version__
from agent_search_gateway.academic.aggregator import PaperAggregator
from agent_search_gateway.concurrency import join_cleanup
from agent_search_gateway.config.resolve import ResolvedConfig
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.results import PaperSearchHit
from agent_search_gateway.providers.http import _parse_retry_after
from tests.support import live_config as live
from tests.support.template_config import anonymous_dblp_rates

_ENDPOINT = "https://api.dblp.org/v1/search/publ/api"
_POSITIVE = "Attention Is All You Need"
_UNMATCHED = "asgdblpcontrolzqxv782119unmatched"
_LIMIT = 1024 * 1024


def _resolved(*, identified: bool) -> ResolvedConfig:
    return live.build_live_config(
        InstanceKey("dblp", "search_publ"),
        {},
        attempts=1,
        timeout=15,
        extra_body={"h": 2},
        omit_extra_body_keys=() if identified else ("app",),
        credential=None if identified else anonymous_dblp_rates(live.TEMPLATE.read_text("utf-8")),
    )


@dataclass
class _Evidence:
    profile: str
    expected: str
    attempts: int = 0
    status: int | None = None
    media_type: str | None = None
    outcome: str = "no_evidence"
    shape: str | None = None
    received: int | None = None
    rejected: int | None = None
    mapped: int | None = None
    aggregated: int | None = None
    retry_after_seconds: float | None = None
    windows: tuple[tuple[int, int], ...] = ()
    cleanup: bool = True

    def inspect_prefix(self, data: bytes) -> None:
        prefix = data[:8192].lstrip().lower()
        # HTML can follow a BOM, XML declaration or leading proxy comments.
        root = re.search(rb"<(?:!doctype\s+html|html|result)\b", prefix)
        if self.media_type == "text/html" or (root and root[0] != b"<result"):
            self.shape = "html"
            if any(
                marker in prefix
                for marker in (
                    b"verify you are human",
                    b"verify you are a human",
                    b"checking your browser",
                    b"cf-chl-",
                    b"/cdn-cgi/challenge-platform/",
                    b"anubis_challenge",
                    b"making sure you're not a bot",
                )
            ):
                self.shape = "challenge"

    def observe(self, data: bytes) -> None:
        self.inspect_prefix(data)
        if self.status != 200:
            return
        if self.shape:
            self.outcome = self.shape
            return
        try:
            root = ET.fromstring(data)
        except (ET.ParseError, LookupError, ValueError):
            self.outcome = "invalid_xml"
            return
        self.shape = "xml"
        if root.tag != "result" or root.find("hits") is None:
            self.outcome = "invalid_envelope"
            return
        self.shape = "result/hits"
        self.received = len(root.findall("./hits/hit"))
        self.outcome = "mapping_failure"

    def verify(self, hits: list[PaperSearchHit]) -> None:
        if self.received is None:
            return
        self.mapped = len(hits)
        if self.mapped > self.received:
            return
        self.rejected = self.received - self.mapped
        records = PaperAggregator(("dblp",)).aggregate(hits)
        self.aggregated = len(records)
        if not self.received:
            self.outcome = "zero_hits" if self.expected == "zero" else "data_changed"
        elif not hits:
            self.outcome = "all_rejected"
        elif (
            not records
            or not all(hit.source_id and hit.title.strip() for hit in hits)
            or not all(
                record.title.strip()
                and record.identifiers.dblp_key
                and re.fullmatch(r"https://dblp\.org/rec/[^/?#].*", str(record.url))
                for record in records
            )
        ):
            self.outcome = "invalid_records"
        elif self.expected == "zero":
            self.outcome = "data_changed"
        else:
            self.outcome = "partial" if self.rejected else "positive"


class _BoundedStream(httpx.AsyncByteStream):
    """Limit the identity stream before HTTPX caches it for the real adapter."""

    def __init__(self, stream: httpx.AsyncByteStream) -> None:
        self.stream = stream
        self.prefix = bytearray()

    async def __aiter__(self) -> AsyncIterator[bytes]:
        size = 0
        async for chunk in self.stream:
            self.prefix.extend(chunk[: 8192 - len(self.prefix)])
            size += len(chunk)
            if size > _LIMIT:
                raise OverflowError
            yield chunk

    async def aclose(self) -> None:
        await self.stream.aclose()


def _windows(value: str) -> tuple[tuple[int, int], ...]:
    windows = []
    for field in value.split(","):
        # Legacy limit;w=seconds and named policy;q=limit;w=seconds.
        match = re.fullmatch(
            r'(?:"[^"]+"\s*;\s*q=)?([1-9][0-9]{0,8})\s*;\s*w=([1-9][0-9]{0,8})',
            field.strip(),
        )
        if match:
            windows.append((int(match[1]), int(match[2])))
    return tuple(windows)


async def _response(report: _Evidence, resp: httpx.Response) -> None:
    report.status = resp.status_code
    if report.status == 429:
        report.outcome = "rate_limit"
    elif report.status != 200:
        report.outcome = "http_rejection"
    media = resp.headers.get("content-type", "").partition(";")[0].strip().lower()
    report.media_type = media if media in {"text/html", "text/xml", "application/xml"} else "other"
    report.windows = _windows(resp.headers.get("RateLimit-Policy", ""))
    report.retry_after_seconds = _parse_retry_after(
        resp.headers.get("Retry-After"), now=time.time()
    )
    if resp.headers.get("content-encoding", "identity").lower() != "identity":
        if report.status == 200:
            report.outcome = "unexpected_encoding"
        raise ValueError
    assert isinstance(resp.stream, httpx.AsyncByteStream)
    stream = _BoundedStream(resp.stream)
    resp.stream = stream
    try:
        data = await resp.aread()
    except BaseException as error:
        report.inspect_prefix(bytes(stream.prefix))
        if isinstance(error, OverflowError) and report.status == 200:
            report.outcome = "oversized"
        raise
    if len(data) > _LIMIT:  # A mock may have supplied an already-cached body.
        report.inspect_prefix(data)
        if report.status == 200:
            report.outcome = "oversized"
        raise OverflowError
    report.observe(data)


async def _run_case(
    report: _Evidence,
    query: str,
    *,
    transport: httpx.MockTransport | None,
    timeout: float = 15,
) -> None:
    identified = report.profile == "identified"
    expected = {"q": query, "format": "xml", "h": "2"}
    if identified:
        expected["app"] = f"agent-search-gateway_{__version__}"

    async def request(req: httpx.Request) -> None:
        if (
            report.attempts
            or req.method != "GET"
            or str(req.url.copy_with(query=None)) != _ENDPOINT
            or req.headers.get_list("host") != ["api.dblp.org"]
            or sorted(req.url.params.multi_items()) != sorted(expected.items())
            or req.content
        ):
            report.outcome = "request_contract"
            raise ValueError
        report.attempts += 1
        report.outcome = "transport_failure"

    async def response(resp: httpx.Response) -> None:
        await _response(report, resp)

    report.outcome = "setup_failure"
    config = _resolved(identified=identified)
    client = httpx.AsyncClient(
        trust_env=transport is None and config.providers[0].use_proxy,
        transport=transport,
        follow_redirects=False,
        headers={"Accept-Encoding": "identity"},
        event_hooks={"request": [request], "response": [response]},
    )
    report.cleanup = False

    async def close() -> None:
        try:
            async with asyncio.timeout(2):
                await client.aclose()
                report.cleanup = client.is_closed
        except Exception:
            report.cleanup = False

    try:
        async with asyncio.timeout(timeout):
            adapters, options = live.direct_adapters(config, client)
            hits = await adapters.require_academic(("search_publ", "academic")).search(
                query, effective_options=options
            )
            report.verify(hits)
    except TimeoutError:
        if report.status in (None, 200):
            report.outcome = "request_timeout"
    except Exception:
        # Preserve the last safe phase or HTTP/XML classification, never the native error.
        pass
    finally:
        await join_cleanup(asyncio.create_task(close()))


async def _run(
    *,
    transport: httpx.MockTransport | None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    budget: float = 60,
) -> None:
    cases = [
        _Evidence("identified", "positive"),
        _Evidence("anonymous", "positive"),
        _Evidence("anonymous", "zero"),
    ]
    category = "failed"
    with patch.object(logging.getLogger("httpx"), "disabled", True):
        try:
            async with asyncio.timeout(budget):
                earliest = clock()
                for case in cases:
                    while (delay := earliest - clock()) > 0:
                        await sleep(delay)
                    query = _UNMATCHED if case.expected == "zero" else _POSITIVE
                    await _run_case(case, query, transport=transport)
                    if case.status == 429 or case.shape == "challenge" or not case.cleanup:
                        break
                    earliest = clock() + 3
                if all(
                    c.outcome in {"positive", "partial", "zero_hits"} and c.cleanup for c in cases
                ):
                    category = "verified"
        except asyncio.CancelledError:
            category = "cancelled"
            raise
        except TimeoutError:
            category = "series_timeout"
        except Exception:
            category = "setup_failure"
        finally:
            evidence = {
                "date": datetime.now(UTC).date().isoformat(),
                "operation": "dblp_search",
                "category": category,
                "cases": [asdict(case) for case in cases],
            }
            print(json.dumps(evidence, sort_keys=True))
    if category != "verified":
        pytest.fail(f"dblp search {category}", pytrace=False)


@pytest.mark.skipif(
    os.environ.get("WEB_SEARCH_RUN_INTEGRATION") != "1", reason="live provider tests are opt-in"
)
async def test_live_dblp(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.CRITICAL + 1)
    await _run(transport=None)
