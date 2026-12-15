"""Test-only delegates for standard HTTP wire decoding, one response per attempt."""

import xml.etree.ElementTree as ET
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch

import httpx


@contextmanager
def wire_decode_counts(
    *responses: httpx.Response, xml_errors: list[ET.ParseError] | None = None
) -> Iterator[list[int]]:
    """Count only these response objects and their HTTPX-cached text strings.

    Pass distinct responses in transport order, built before entering the spy.
    Nested JSON, custom codecs and DEBUG security scanning are independent work.
    """
    counts = [0] * len(responses)
    decode_json = httpx.Response.json
    decode_xml = ET.fromstring

    def json(response: httpx.Response, **kwargs: Any) -> object:
        for index, target in enumerate(responses):
            if response is target:
                counts[index] += 1
                break
        return decode_json(response, **kwargs)

    def xml(text: str, *args: Any, **kwargs: Any) -> ET.Element:
        for index, target in enumerate(responses):
            if text is target.text:
                counts[index] += 1
                break
        try:
            return decode_xml(text, *args, **kwargs)
        except ET.ParseError as exc:
            if xml_errors is not None:
                xml_errors.append(exc)
            raise

    with patch.object(httpx.Response, "json", json), patch.object(ET, "fromstring", xml):
        yield counts


@contextmanager
def json_decode_calls() -> Iterator[list[httpx.Response]]:
    """Track even newly buffered responses during one isolated executor call."""
    calls: list[httpx.Response] = []
    decode = httpx.Response.json

    def json(response: httpx.Response, **kwargs: Any) -> object:
        calls.append(response)
        return decode(response, **kwargs)

    with patch.object(httpx.Response, "json", json):
        yield calls
