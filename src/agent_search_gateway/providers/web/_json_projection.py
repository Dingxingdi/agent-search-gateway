"""JSON structure recognition without confusing decoder limits with page content."""

import json

_OPAQUE_INTEGER = object()


def parse_json_integer(token: str) -> object:
    """Keep ordinary integers typed, and represent conversion-limited tokens opaquely."""
    try:
        return int(token)
    except ValueError:
        return _OPAQUE_INTEGER


def shallow_json_projection(text: str) -> object:
    """Retain three container levels and replace deeper containers with null.

    This checks string and bracket boundaries, then delegates the retained JSON to
    the standard decoder. Discarded values are not fully validated: the result is
    only for recognizing structure and must never supply successful response content.
    """
    closing: list[str] = []
    retained: list[str] = []
    start = 0
    quoted = escaped = False
    for index, char in enumerate(text):
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in "[{":
            closing.append("]" if char == "[" else "}")
            if len(closing) == 4:
                retained.extend((text[start:index], "null"))
        elif char in "]}":
            if not closing or closing[-1] != char:
                raise ValueError("mismatched JSON container")
            closing.pop()
            if len(closing) == 3:
                start = index + 1
    if quoted or closing:
        raise ValueError("unfinished JSON structure")
    retained.append(text[start:])
    return json.loads("".join(retained), parse_int=parse_json_integer)
