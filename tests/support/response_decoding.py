"""Test-only delegates for standard HTTP wire decoding, one response per attempt."""

import xml.etree.ElementTree as ET
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch

import httpx


@contextmanager
def wire_decode_counts(*responses: httpx.Response) -> Iterator[list[int]]:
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
        return decode_xml(text, *args, **kwargs)

    with patch.object(httpx.Response, "json", json), patch.object(ET, "fromstring", xml):
        yield counts
