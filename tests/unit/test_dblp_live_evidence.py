"""Offline checks of the opt-in dblp observer."""

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from unittest.mock import patch

import httpx
import pytest

from agent_search_gateway import __version__
from tests.integration import test_live_dblp as probe
from tests.support import live_config as live

_EMPTY = b"<result><hits/></result>"
_BAD = b"<result><hits><hit><info/></hit></hits></result>"
_ROW = (
    b'<hit><info key="conf/xyz/Example"><title>Private title</title>'
    b"<url>https://dblp.org/rec/conf/xyz/Example</url></info></hit>"
)
_GOOD = b"<result><hits>" + _ROW + b"</hits></result>"
_CHALLENGE = b"<html>Please verify you are human</html>"


class _Clock:
    now = 0.0

    def time(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += min(2, seconds)  # Exercise waking before the next send is allowed.


async def _case(response: httpx.Response, expected: str = "zero") -> probe._Evidence:
    report = probe._Evidence("anonymous", expected)
    transport = httpx.MockTransport(lambda request: response)
    await probe._run_case(report, "unmatched", transport=transport)
    return report


async def test_rejected_dblp_hits_are_not_an_upstream_zero() -> None:
    empty = await _case(httpx.Response(200, content=_EMPTY))
    rejected = await _case(httpx.Response(200, content=_BAD))
    assert (empty.received, empty.rejected, empty.mapped, empty.aggregated) == (0, 0, 0, 0)
    assert empty.outcome == "zero_hits"
    assert (rejected.received, rejected.rejected) == (1, 1)
    assert (rejected.mapped, rejected.aggregated) == (0, 0)
    assert rejected.outcome == "all_rejected"


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (b"", "invalid_xml"),
        (b"<result>", "invalid_xml"),
        (b"<result><nested><hits/></nested></result>", "invalid_envelope"),
        (b"<other><hits/></other>", "invalid_envelope"),
        (b"<html>ordinary page</html>", "html"),
        (b"<!DOCTYPE HTML><html>verify you are human", "challenge"),
        (_BAD, "all_rejected"),
        (_EMPTY, "data_changed"),
        (_GOOD, "positive"),
        (_GOOD.replace(b"</hits>", b"<hit/></hits>"), "partial"),
        (_GOOD.replace(b"dblp.org", b"wrong.test"), "invalid_records"),
    ],
)
async def test_observer_checks_envelope_before_counting(data: bytes, expected: str) -> None:
    report = await _case(httpx.Response(200, content=data), "positive")
    assert report.outcome == expected
    assert report.cleanup


async def test_serial_profiles_and_aggregation(capsys: pytest.CaptureFixture[str]) -> None:
    clock = _Clock()
    sent = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append((clock.now, request.url.params.get("app"), request.url.params.get("q")))
        return httpx.Response(200, content=_EMPTY if len(sent) == 3 else _GOOD)

    await probe._run(transport=httpx.MockTransport(respond), clock=clock.time, sleep=clock.sleep)
    assert sent == [
        (0, f"agent-search-gateway_{__version__}", probe._POSITIVE),
        (3, None, probe._POSITIVE),
        (6, None, probe._UNMATCHED),
    ]
    reports = json.loads(capsys.readouterr().out)["cases"]
    assert [row["aggregated"] for row in reports] == [1, 1, 0]
    assert all(row["attempts"] == 1 and row["cleanup"] for row in reports)


@pytest.mark.parametrize("stop", [1, 2])
@pytest.mark.parametrize(
    ("status", "expected"), [(429, "rate_limit"), (403, "http_rejection"), (200, "challenge")]
)
async def test_throttle_or_challenge_stops_the_series(
    stop: int, status: int, expected: str, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = _Clock()
    count = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal count
        count += 1
        if count < stop:
            return httpx.Response(200, content=_GOOD)
        return httpx.Response(status, content=_CHALLENGE, headers={"Retry-After": "3"})

    with pytest.raises(pytest.fail.Exception):
        await probe._run(
            transport=httpx.MockTransport(respond), clock=clock.time, sleep=clock.sleep
        )
    assert count == stop
    reports = json.loads(capsys.readouterr().out)["cases"]
    assert reports[stop - 1]["outcome"] == expected
    assert reports[stop - 1]["retry_after_seconds"] == 3
    assert all(row["attempts"] == 0 and row["outcome"] == "no_evidence" for row in reports[stop:])


@pytest.mark.parametrize(
    ("url", "method", "suffix", "host"),
    [
        ("https://wrong.test/", "GET", "", None),
        (probe._ENDPOINT.replace("https:", "http:"), "GET", "", None),
        (probe._ENDPOINT.replace("org/", "org:444/"), "GET", "", None),
        (probe._ENDPOINT.replace("//", "//user@"), "GET", "", None),
        (probe._ENDPOINT + "/", "GET", "", None),
        (probe._ENDPOINT, "POST", "", None),
        (probe._ENDPOINT, "GET", "&app=stale", None),
        (probe._ENDPOINT, "GET", "&h=2", None),
        (probe._ENDPOINT, "GET", "&other=1", None),
        (probe._ENDPOINT, "GET", "", "wrong.test"),
        (probe._ENDPOINT, "GET", "", "api.dblp.org"),
    ],
)
async def test_reject_before_transport(
    url: str, method: str, suffix: str, host: str | None
) -> None:
    sent = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal sent
        sent += 1
        return httpx.Response(200, content=_EMPTY)

    req = httpx.Request(method, url + "?q=test&format=xml&h=2" + suffix)
    if host == "wrong.test":
        req.headers["host"] = host
    elif host:
        req.headers = httpx.Headers([("Host", "api.dblp.org"), ("Host", host)])
    report = probe._Evidence("anonymous", "zero")
    with patch.object(httpx.AsyncClient, "build_request", return_value=req):
        await probe._run_case(report, "test", transport=httpx.MockTransport(respond))
    assert sent == report.attempts == 0
    assert report.outcome == "request_contract" and report.cleanup


async def test_policy_only_and_safe_retry_seconds() -> None:
    headers = {
        "RateLimit-Policy": '10;w=10, "minute";q=60;w=60, 0;w=2, 1;w=-1, unknown, 600;w=86400',
        "RateLimit": '"private";r=9;t=42',
        "Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT",
        "Content-Type": "Application/XML; charset=utf-8",
    }
    report = await _case(httpx.Response(200, content=_GOOD, headers=headers))
    assert report.windows == ((10, 10), (60, 60), (600, 86400))
    assert report.retry_after_seconds == 0
    assert report.media_type == "application/xml"
    assert report.outcome == "data_changed"
    assert report.aggregated == 1


class _LargeStream(httpx.AsyncByteStream):
    closed = False
    overread = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield _EMPTY
        yield b" " * probe._LIMIT
        self.overread = True
        yield b" "

    async def aclose(self) -> None:
        self.closed = True


async def test_bounds_stream_and_cached_content() -> None:
    stream = _LargeStream()
    for response in (
        httpx.Response(200, content=_EMPTY + b" " * probe._LIMIT),
        httpx.Response(200, stream=stream),
    ):
        report = await _case(response)
        assert report.outcome == "oversized"
        assert report.received is None and report.cleanup
    assert stream.closed and not stream.overread


async def test_private_failure_surfaces(
    caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = _Clock()
    caplog.set_level(logging.DEBUG)
    replies = iter(
        [
            httpx.Response(200, content=_GOOD),
            httpx.Response(200, content=b"<private-body", headers={"Content-Type": "private/type"}),
        ]
    )

    def reply(request: httpx.Request) -> httpx.Response:
        if response := next(replies, None):
            return response
        raise httpx.ConnectError("private-error")

    with pytest.raises(pytest.fail.Exception) as failed:
        await probe._run(transport=httpx.MockTransport(reply), clock=clock.time, sleep=clock.sleep)
    captured = capsys.readouterr()
    visible = captured.out + captured.err + caplog.text + str(failed.value)
    assert not failed.value.pytrace
    visible += str(failed.getrepr(style="value"))
    visible += repr([vars(record) for record in caplog.records])
    for marker in (
        "Private title",
        "private-body",
        "private/type",
        "private-error",
        "https://",
        "dblp.org",
        "conf/xyz",
        "agent-search-gateway_",
        "Attention",
        probe._UNMATCHED,
    ):
        assert marker not in visible
    reports = json.loads(captured.out)["cases"]
    assert reports[1]["media_type"] == "other"
    assert reports[2]["outcome"] == "transport_failure"


@pytest.mark.parametrize(
    "query",
    [
        "q=test&format=xml&h=2",
        "q=test&format=xml&h=2&app=obsolete",
        f"q=other&format=xml&h=2&app=agent-search-gateway_{__version__}",
        f"q=test&format=json&h=2&app=agent-search-gateway_{__version__}",
        f"q=test&format=xml&h=3&app=agent-search-gateway_{__version__}",
    ],
)
async def test_identified_requires_current_app_and_exact_options(query: str) -> None:
    def unexpected(request: httpx.Request) -> httpx.Response:
        pytest.fail("unexpected dispatch")

    report = probe._Evidence("identified", "positive")
    req = httpx.Request("GET", probe._ENDPOINT + "?" + query)
    with patch.object(httpx.AsyncClient, "build_request", return_value=req):
        await probe._run_case(report, "test", transport=httpx.MockTransport(unexpected))
    assert report.attempts == 0 and report.outcome == "request_contract"


async def test_duplicate_send_blocked_and_redirect_not_followed() -> None:
    sent = 0

    def redirect(request: httpx.Request) -> httpx.Response:
        nonlocal sent
        sent += 1
        return httpx.Response(302, headers={"Location": "https://wrong.test"})

    report = probe._Evidence("anonymous", "zero")
    await probe._run_case(report, "test", transport=httpx.MockTransport(redirect))
    assert report.attempts == sent == 1 and report.outcome == "http_rejection"
    await probe._run_case(report, "test", transport=httpx.MockTransport(redirect))
    assert report.attempts == sent == 1 and report.outcome == "request_contract"


async def test_request_and_series_timeout_and_cancellation(
    capsys: pytest.CaptureFixture[str],
) -> None:
    started = asyncio.Event()
    original = live.direct_adapters

    async def blocked(request: httpx.Request) -> httpx.Response:
        started.set()
        await asyncio.Event().wait()
        raise AssertionError

    transport = httpx.MockTransport(blocked)
    with patch.object(live, "direct_adapters", wraps=original) as bind:
        report = probe._Evidence("anonymous", "zero")
        await probe._run_case(report, "test", transport=transport, timeout=0.02)
        assert report.outcome == "request_timeout" and report.cleanup
        with pytest.raises(pytest.fail.Exception, match="series_timeout"):
            await probe._run(transport=transport, budget=0.03)
        assert json.loads(capsys.readouterr().out)["category"] == "series_timeout"
        started.clear()
        task = asyncio.create_task(probe._run(transport=transport))
        await asyncio.wait_for(started.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert json.loads(capsys.readouterr().out)["category"] == "cancelled"
        clients = [call.args[1] for call in bind.call_args_list]
    assert len({id(client) for client in clients}) == 3
    assert all(client.is_closed for client in clients)


async def test_oversized_verification_page_still_stops(capsys: pytest.CaptureFixture[str]) -> None:
    clock = _Clock()

    def reply(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_CHALLENGE + b" " * probe._LIMIT)

    with pytest.raises(pytest.fail.Exception):
        await probe._run(transport=httpx.MockTransport(reply), clock=clock.time, sleep=clock.sleep)
    reports = json.loads(capsys.readouterr().out)["cases"]
    assert [row["attempts"] for row in reports] == [1, 0, 0]
    assert reports[0]["shape"] == "challenge"


class _InterruptedStream(httpx.AsyncByteStream):
    closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b"<!-- gateway --> <html>Verify you are human</html>"
        raise httpx.ReadError("private-read-error")

    async def aclose(self) -> None:
        self.closed = True


async def test_interrupted_challenge_stops_without_leaking(
    capsys: pytest.CaptureFixture[str],
) -> None:
    clock = _Clock()
    stream = _InterruptedStream()

    def reply(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=stream)

    with pytest.raises(pytest.fail.Exception):
        await probe._run(transport=httpx.MockTransport(reply), clock=clock.time, sleep=clock.sleep)
    captured = capsys.readouterr().out
    assert stream.closed and "private-read-error" not in captured
    reports = json.loads(captured)["cases"]
    assert [row["attempts"] for row in reports] == [1, 0, 0]
    assert reports[0]["shape"] == "challenge"


async def test_failed_cleanup_prevents_further_sends(capsys: pytest.CaptureFixture[str]) -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=_GOOD))
    with (
        patch.object(transport, "aclose", side_effect=RuntimeError("private-close-error")),
        pytest.raises(pytest.fail.Exception),
    ):
        await probe._run(transport=transport)
    captured = capsys.readouterr().out
    assert "private-close-error" not in captured
    reports = json.loads(captured)["cases"]
    assert [row["attempts"] for row in reports] == [1, 0, 0]
    assert not reports[0]["cleanup"]
