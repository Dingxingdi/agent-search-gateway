"""Compare native adapter workloads across checkout roots without real network I/O."""

from __future__ import annotations

import argparse
import asyncio
import gc
import json
import logging
import platform
import statistics
import sys
import time
import tracemalloc
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from logging.handlers import BufferingHandler
from pathlib import Path
from typing import TYPE_CHECKING

import httpx

if TYPE_CHECKING:
    from agent_search_gateway.providers.http import HttpExecutor

Operation = Callable[[], Awaitable[object]]
WARMUP = 10
ORIGIN = "https://api.example.org"
TARGET = "https://example.org/page"


@dataclass(frozen=True)
class Workload:
    name: str
    provider: str
    path: str
    body: bytes
    expected: object
    retry: bool = False

    @property
    def content_type(self) -> str:
        return "application/xml" if self.provider == "arxiv" else "application/json"

    @property
    def attempts(self) -> tuple[tuple[int, bytes], ...]:
        success = ((200, self.body),)
        return ((429, b'{"results":[]}'), *success) if self.retry else success

    def responses(self) -> list[httpx.Response]:
        return [
            httpx.Response(
                status,
                content=body,
                headers={"Content-Type": self.content_type, "Retry-After": "1"},
            )
            for status, body in self.attempts
        ]


def workloads() -> list[Workload]:
    from agent_search_gateway.providers.contracts import (
        KeywordSearchHit,
        PaperSearchHit,
        URLFetchCandidate,
    )

    cases = []
    for size, n in (("small", 2), ("large", 100)):
        urls = [f"https://example.org/{i}" for i in range(n)]
        items = [{"url": url, "title": "Article", "content": "Summary"} for url in urls]
        hits = [KeywordSearchHit(url, "Article", "Summary") for url in urls]
        cases.append(
            Workload(
                f"tavily_{size}", "tavily", "/search", json.dumps({"results": items}).encode(), hits
            )
        )
        ids = [f"2401.{i:05d}" for i in range(1, n + 1)]
        entries = "".join(
            f"<entry><id>https://arxiv.org/abs/{key}v2</id><title>Paper</title></entry>"
            for key in ids
        )
        xml = f'<feed xmlns="http://www.w3.org/2005/Atom">{entries}</feed>'
        papers = [
            PaperSearchHit(
                "arxiv", key, "Paper", arxiv_id=key, url=f"https://arxiv.org/abs/{key}v2"
            )
            for key in ids
        ]
        cases.append(Workload(f"arxiv_{size}", "arxiv", "/api/query", xml.encode(), papers))

    markdown = "# Heading\n\nSynthetic Markdown text.\n" * 2048
    return [
        *cases,
        Workload(
            "deepseek_fetch",
            "deepseek",
            "/v1/tools/fetch",
            json.dumps({"content": markdown}).encode(),
            URLFetchCandidate(markdown, markdown),
        ),
        Workload(
            "keenable_inspector",
            "keenable",
            "/v1/search",
            b'{"results":[{"url":"https://example.org/page","title":"Example"}]}',
            [KeywordSearchHit(TARGET, "Example")],
        ),
        Workload("malformed_json", "tavily", "/search", b'{"results":', None),
        Workload("retry_429", "tavily", "/search", cases[0].body, cases[0].expected, retry=True),
    ]


def operation(case: Workload, executor: HttpExecutor) -> Operation:
    from agent_search_gateway.observability import SecretValue
    from agent_search_gateway.providers.academic.arxiv import ArxivProvider
    from agent_search_gateway.providers.web.deepseek import DeepSeekAdapter
    from agent_search_gateway.providers.web.keenable import KeenableAdapter
    from agent_search_gateway.providers.web.tavily import TavilyAdapter
    from agent_search_gateway.url_normalization import normalize_url

    if case.provider == "arxiv":
        arxiv = ArxivProvider(executor, api_url=ORIGIN + case.path)
        return lambda: arxiv.search("graph")
    secret = SecretValue("synthetic")
    if case.provider == "deepseek":
        deepseek = DeepSeekAdapter(
            name="deepseek", api_url=ORIGIN, secret=secret, http_executor=executor
        )
        target = normalize_url(TARGET)
        return lambda: deepseek.fetch(target)
    adapter = (KeenableAdapter if case.provider == "keenable" else TavilyAdapter)(
        name=case.provider, api_url=ORIGIN, secret=secret, http_executor=executor
    )
    return lambda: adapter.search("graph")


def verify_transcript(
    case: Workload, responses: list[httpx.Response], records: list[logging.LogRecord], level: int
) -> None:
    """Check complete HTTP events in memory, without persisting requests or previews."""
    from agent_search_gateway.input_limits import MAX_PREVIEW_SCAN_BYTES

    endpoint = ORIGIN + case.path
    stage = {"arxiv": "paper_search", "deepseek": "fetch"}.get(case.provider, "search")
    expected = []
    for attempt, ((status, body), response) in enumerate(
        zip(case.attempts, responses, strict=True), 1
    ):
        request = response.request
        if case.provider == "arxiv":
            query = {
                "search_query": "(ti:graph OR abs:graph)",
                "max_results": "10",
                "sortBy": "relevance",
                "sortOrder": "descending",
            }
            valid = (
                request.method == "GET"
                and request.url == httpx.URL(endpoint, params=query)
                and not request.content
            )
        else:
            payload: dict[str, object] = {"url": TARGET} if stage == "fetch" else {"query": "graph"}
            header, key = "Authorization", "Bearer synthetic"
            if case.provider == "keenable":
                payload["max_results"] = 10
                header, key = "X-API-Key", "synthetic"
            valid = (
                request.method == "POST"
                and request.url == endpoint
                and request.headers.get(header) == key
                and json.loads(request.content) == payload
            )
        if not valid:
            raise AssertionError(f"{case.name}: unexpected request")

        base = dict(provider=case.provider, stage=stage, endpoint=endpoint, attempt=attempt)
        preview = dict(
            **base,
            transport="http",
            request_body_preview=None,
            request_body_sent_bytes=len(request.content),
            request_body_original_bytes=len(request.content),
            request_input_truncated=False,
            request_preview_truncated=False,
            response_body_preview=None,
            response_body_bytes=len(body),
            response_preview_truncated=len(body) > MAX_PREVIEW_SCAN_BYTES,
        )
        completed = dict(
            **base,
            http_status=status,
            status=status,
            response_bytes=len(body),
            content_type=case.content_type,
        )
        diagnostic = dict(completed)
        if case.expected is None:
            diagnostic.update(category="decode", semantic_result="unknown")
        else:
            diagnostic.update(
                response_kind="xml" if stage == "paper_search" else "object",
                semantic_result="success",
            )
            if status == 429:
                diagnostic.update(category="http_status", semantic_result="error")
        expected.extend(
            [
                (logging.DEBUG, "http_attempt_started", base),
                (logging.DEBUG, "upstream_body_preview", preview),
                (logging.DEBUG, "http_attempt_completed", completed),
                (logging.DEBUG, "provider_response_diagnostic", diagnostic),
            ]
        )
        if status == 429:
            retry = dict(diagnostic, category="status", delay_ms=1000, delay_source="retry_after")
            expected.append((logging.WARNING, "http_retrying", retry))
        elif case.expected is None:
            expected.append((logging.DEBUG, "http_failed", diagnostic))

    actual = []
    for record in records:
        fields = dict(vars(record)["gateway_fields"])
        fields.pop("elapsed_ms", None)
        actual.append((record.levelno, vars(record)["gateway_event"], fields))
    if actual != [event for event in expected if event[0] >= level]:
        raise AssertionError(f"{case.name}: unexpected HTTP transcript")


async def preflight(case: Workload, level: int = logging.DEBUG) -> list[int]:
    from agent_search_gateway.errors import ErrorCode, ProtocolFailure
    from agent_search_gateway.models import RetryPolicy
    from agent_search_gateway.providers.http import HttpExecutor
    from tests.support.response_decoding import wire_decode_counts

    responses = case.responses()
    remaining = iter(responses)
    delays: list[float] = []
    logger = logging.Logger("preflight", level)
    events = BufferingHandler(32)
    logger.addHandler(events)

    async def sleep(delay: float) -> None:
        delays.append(delay)

    transport = httpx.MockTransport(lambda request: next(remaining))
    async with httpx.AsyncClient(transport=transport) as client:
        executor = HttpExecutor(
            client,
            RetryPolicy(2, 0, 0, 5),
            provider_name=case.provider,
            sleep=sleep,
            logger=logger,
        )
        run = operation(case, executor)
        with wire_decode_counts(*responses) as counts:
            try:
                result = await run()
            except ProtocolFailure as failure:
                if (
                    case.expected is not None
                    or failure.code != ErrorCode.PROTOCOL_ERROR
                    or failure.message != "tavily/search: response was not valid JSON"
                    or failure.reason is not None
                    or not isinstance(failure.__cause__, json.JSONDecodeError)
                ):
                    raise
            else:
                if case.expected is None or result != case.expected:
                    raise AssertionError(f"{case.name}: unexpected native output")
    if next(remaining, None) is not None or delays != ([1.0] if case.retry else []):
        raise AssertionError(f"{case.name}: unexpected retry sequence")
    verify_transcript(case, responses, events.buffer, level)
    return counts


async def measure(case: Workload, args: argparse.Namespace) -> dict[str, object]:
    """Warm up, then time or trace batches without the spy or DEBUG logging."""
    from agent_search_gateway.errors import ProtocolFailure
    from agent_search_gateway.models import RetryPolicy
    from agent_search_gateway.providers.http import HttpExecutor

    async def no_sleep(delay: float) -> None:
        pass

    remaining: Iterator[httpx.Response] = iter(())

    async def batch(size: int) -> None:
        nonlocal remaining
        for _ in range(size):
            remaining = iter(case.responses())
            try:
                await run()
            except ProtocolFailure:
                if case.expected is not None:
                    raise
            else:
                if case.expected is None:
                    raise AssertionError("malformed response accepted")
            if next(remaining, None) is not None:
                raise AssertionError("missing physical attempt")

    transport = httpx.MockTransport(lambda request: next(remaining))
    samples: list[float] = []
    async with httpx.AsyncClient(transport=transport) as client:
        executor = HttpExecutor(
            client, RetryPolicy(2, 0, 0, 5), provider_name=case.provider, sleep=no_sleep
        )
        run = operation(case, executor)
        await batch(WARMUP)
        for _ in range(args.batches):
            gc.collect()
            if args.measure == "memory":
                tracemalloc.start()
                try:
                    await batch(args.iterations)
                    samples.append(tracemalloc.get_traced_memory()[1])
                finally:
                    tracemalloc.stop()
            else:
                start = time.perf_counter_ns()
                await batch(args.iterations)
                samples.append((time.perf_counter_ns() - start) / args.iterations)

    key = "peak_bytes" if args.measure == "memory" else "ns_per_operation"
    return {key: samples, "median": statistics.median(samples), "stdev": statistics.pstdev(samples)}


async def benchmark(args: argparse.Namespace) -> dict[str, object]:
    results: dict[str, object] = {}
    for case in workloads():
        await preflight(case)
        counts = await preflight(case, logging.WARNING)
        results[case.name] = {
            "fixture_bytes": [len(body) for _, body in case.attempts],
            "decodes_per_attempt": counts,
            "decodes_per_request": sum(counts),
            **(await measure(case, args) if args.measure != "counts" else {}),
        }
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-tree", required=True, type=Path)
    parser.add_argument("--measure", required=True, choices=("counts", "timing", "memory"))
    parser.add_argument("--batches", type=int, default=5)
    parser.add_argument("--iterations", type=int, default=200)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if args.batches < 1 or args.iterations < 1:
        parser.error("positive --batches and --iterations required")
    root = args.source_tree.resolve()
    sys.dont_write_bytecode = True
    sys.path[:0] = [str(root / "src"), str(Path(__file__).resolve().parents[1])]
    from agent_search_gateway.providers import http

    if Path(http.__file__).resolve() != root / "src/agent_search_gateway/providers/http.py":
        parser.error("gateway import did not resolve to --source-tree")
    logging.basicConfig(handlers=[logging.NullHandler()], level=logging.WARNING)
    report = {
        "source_tree": str(root),
        "python": platform.python_version(),
        "httpx": httpx.__version__,
        "measure": args.measure,
        "logging": "WARNING",
        "batches": 1 if args.measure == "counts" else args.batches,
        "iterations": 1 if args.measure == "counts" else args.iterations,
        "warmup": 0 if args.measure == "counts" else WARMUP,
        "workloads": asyncio.run(benchmark(args)),
    }
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
