"""Contracts for the private, attempt-local HTTP response view."""

import xml.etree.ElementTree as ET
from asyncio import CancelledError
from collections.abc import Callable
from typing import TypeVar

import httpx
import pytest

from agent_search_gateway.providers.response import ResponseContext
from tests.support.response_decoding import wire_decode_counts

PayloadT = TypeVar("PayloadT")


def _context(response: httpx.Response, decode: Callable[[], PayloadT]) -> ResponseContext[PayloadT]:
    return ResponseContext(
        status_code=response.status_code,
        is_success=response.is_success,
        headers=response.headers,
        buffered_body_size=lambda: len(response.content),
        decode=decode,
    )


def test_payload_lazily_reuses_decoded_json_object() -> None:
    response = httpx.Response(200, json={"results": [1]})
    with wire_decode_counts(response) as counts:
        context = _context(response, response.json)
        assert counts == [0]
        payload = context.payload
        assert payload == {"results": [1]}
        assert context.payload is payload
        assert counts == [1]


def test_payload_reuses_xml_root() -> None:
    response = httpx.Response(200, text="<result><hits /></result>")
    with wire_decode_counts(response) as counts:
        context = _context(response, lambda: ET.fromstring(response.text))
        root = context.payload
        assert root.tag == "result"
        assert root.find("hits") is not None
        assert context.payload is root
        assert counts == [1]


@pytest.mark.parametrize("value", [None, False, 0, "", [], {}])
def test_payload_reuses_falsey_json(value: object) -> None:
    response = (
        httpx.Response(200, text="null") if value is None else httpx.Response(200, json=value)
    )
    with wire_decode_counts(response) as counts:
        context = _context(response, response.json)
        payload = context.payload
        assert type(payload) is type(value)
        assert payload == value
        assert context.payload is payload
        assert counts == [1]


def test_payload_reraises_the_original_decoder_exception() -> None:
    response = httpx.Response(200, text="{invalid")
    with wire_decode_counts(response) as counts:
        context = _context(response, response.json)
        with pytest.raises(ValueError) as first:
            _ = context.payload
        with pytest.raises(ValueError) as second:
            _ = context.payload
        assert second.value is first.value
        assert counts == [1]


def test_metadata_preserves_httpx_header_semantics_without_decoding() -> None:
    response = httpx.Response(
        202,
        headers=[("X-Brd-Status-Code", "200, 201"), ("x-brd-status-code", "429")],
        json={},
    )
    with wire_decode_counts(response) as counts:
        context = _context(response, response.json)
        assert context.status_code == 202
        assert context.is_success is True
        headers = context.headers
        assert headers["X-BRD-STATUS-CODE"] == response.headers["X-BRD-STATUS-CODE"]
        assert headers.get("X-Brd-Status-Code") == "200, 201, 429"
        assert headers.get_list("X-Brd-Status-Code") == ["200, 201", "429"]
        assert headers.get_list("x-brd-status-code", split_commas=True) == ["200", "201", "429"]
        assert headers.get_list("missing") == []
        assert list(headers) == list(response.headers)
        assert len(headers) == len(response.headers)
        assert counts == [0]


@pytest.mark.parametrize(
    ("body", "expected"),
    [(b"", True), (b" \t", False), (None, False)],
    ids=["empty", "whitespace", "unavailable"],
)
def test_body_empty_checks_buffered_size_only_on_demand(body: bytes | None, expected: bool) -> None:
    response = (
        httpx.Response(503, stream=httpx.ByteStream(b"unread"))
        if body is None
        else httpx.Response(200, content=body)
    )
    size_checks = 0

    def buffered_body_size() -> int | None:
        nonlocal size_checks
        size_checks += 1
        return len(response.content) if response.is_stream_consumed else None

    with wire_decode_counts(response) as counts:
        context = ResponseContext(
            status_code=response.status_code,
            is_success=response.is_success,
            headers=response.headers,
            buffered_body_size=buffered_body_size,
            decode=response.json,
        )
        assert size_checks == 0
        assert context.body_empty is expected
        assert size_checks == 1
        assert response.is_stream_consumed is (body is not None)
        assert counts == [0]


def test_custom_codec_view_rejects_payload_without_touching_the_body() -> None:
    response = httpx.Response(503, stream=httpx.ByteStream(b"unread"))
    size_checks = 0

    def buffered_body_size() -> int | None:
        nonlocal size_checks
        size_checks += 1
        return None

    with wire_decode_counts(response) as counts:
        context = ResponseContext[object](
            status_code=response.status_code,
            is_success=response.is_success,
            headers=response.headers,
            buffered_body_size=buffered_body_size,
            decode=None,
        )
        assert context.status_code == 503
        assert context.is_success is False
        for _ in range(2):
            with pytest.raises(
                RuntimeError, match="^No standard decoder for this response context$"
            ):
                _ = context.payload
        assert size_checks == 0
        assert response.is_stream_consumed is False
        assert counts == [0]


@pytest.mark.parametrize("exception_type", [CancelledError, KeyboardInterrupt, SystemExit])
def test_payload_does_not_cache_base_exceptions(exception_type: type[BaseException]) -> None:
    response = httpx.Response(200, json={"results": [1]})
    interruption = exception_type("interrupted")

    def decode() -> object:
        payload = response.json()
        if counts == [1]:
            raise interruption
        return payload

    with wire_decode_counts(response) as counts:
        context = _context(response, decode)
        with pytest.raises(exception_type) as caught:
            _ = context.payload
        assert caught.value is interruption
        assert context.payload == {"results": [1]}
        assert counts == [2]


def test_contexts_for_the_same_response_decode_independently() -> None:
    response = httpx.Response(200, json={"results": [1]})
    with wire_decode_counts(response) as counts:
        first = _context(response, response.json)
        second = _context(response, response.json)
        assert first.payload == second.payload == {"results": [1]}
        assert first.payload is not second.payload
        assert counts == [2]


def test_response_context_and_header_view_are_read_only() -> None:
    response = httpx.Response(200, headers={"X-Brd-Status-Code": "200"}, json={})
    context = _context(response, response.json)
    for name in ("status_code", "is_success", "headers", "body_empty", "payload"):
        with pytest.raises(AttributeError):
            setattr(context, name, None)
    for name in ("response", "raw", "text", "content", "json", "read", "aread"):
        assert not hasattr(context, name)

    with pytest.raises(TypeError):
        context.headers["X-Brd-Status-Code"] = "429"  # type: ignore[index]
    values = context.headers.get_list("X-Brd-Status-Code")
    values.append("429")
    assert context.headers.get_list("X-Brd-Status-Code") == ["200"]


def test_repr_redacts_response_metadata_and_decode_state() -> None:
    response = httpx.Response(
        200,
        headers={"X-Private-Header": "private-header-value"},
        content=b'{"result": "private\\u002dpayload"}',
    )
    failure = RecursionError("private-exception-message")

    def decode_failure() -> object:
        # Exercise an ordinary error outside of the ValueError family.
        response.json()
        raise failure

    with wire_decode_counts(response) as counts:
        success = _context(response, response.json)
        error = _context(response, decode_failure)
        representations = [repr(success), repr(success.headers), repr(error)]
        assert counts == [0]
        assert success.payload == {"result": "private-payload"}
        for _ in range(2):
            with pytest.raises(RecursionError) as caught:
                _ = error.payload
            assert caught.value is failure
        representations.extend((repr(success), repr(error), repr(error.headers)))
        assert counts == [2]

    for value in representations:
        assert "x-private-header" not in value.lower()
        assert "private-header-value" not in value
        assert "private-payload" not in value
        assert "private\\" not in value
        assert "private-exception-message" not in value
