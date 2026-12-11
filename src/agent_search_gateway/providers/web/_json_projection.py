"""Shallow JSON structure recognition after a full decoder reaches its depth limit."""

import json


def shallow_json_projection(text: str) -> object:
    """Retain three container levels and replace deeper containers with null.

    This checks string and bracket boundaries, then delegates the retained JSON to
    the standard decoder. Discarded values are not fully validated: the result is
    only for recognizing structure and must never supply successful response content.
    """
    closing: list[str] = []
    retained: list[str] = []
    quoted = escaped = False
    for char in text:
        visible = len(closing) <= 3
        if quoted:
            if visible:
                retained.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
            if visible:
                retained.append(char)
        elif char in "[{":
            closing.append("]" if char == "[" else "}")
            if len(closing) <= 3:
                retained.append(char)
            elif len(closing) == 4:
                retained.append("null")
        elif char in "]}":
            if not closing or closing[-1] != char:
                raise ValueError("mismatched JSON container")
            if visible:
                retained.append(char)
            closing.pop()
        elif visible:
            retained.append(char)
    if quoted or closing:
        raise ValueError("unfinished JSON structure")
    return json.loads("".join(retained))
