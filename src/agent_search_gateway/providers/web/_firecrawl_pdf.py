"""Recognize raw PDF payloads in Firecrawl text fields without rendering a document.

Check a version header and the first indirect object. Tutorial text can quote a
header or part of an object. Read tokens lazily, retain no body or object tree,
and never decompress or follow references in an upstream response.
"""

import re
from base64 import b64decode
from collections.abc import Iterator
from itertools import chain, islice, takewhile
from string import hexdigits

_PDF_HEADER = re.compile(r"[\s\x00\ufeff]*%PDF-[0-9]\.[0-9][ \t\x00\f]*(?:[\r\n][\s\x00]*|\Z)")
_BASE64_PDF = re.compile(r"[\s\x00\ufeff]*(?P<uri>(?i:data:[^,]*;base64,)[\s\x00]*)?(?=JVBERi0)")
_PDF_WHITESPACE = "\x00\t\n\f\r "
_PDF_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)")


def _decoded_chunks(value: str, start: int) -> Iterator[str]:
    """Decode only as far as the first PDF tokens, even for line-wrapped data."""
    chars = (char for char in islice(value, start, None) if char not in "\r\n")
    while block := "".join(islice(chars, 1024)).rstrip(_PDF_WHITESPACE):
        yield b64decode(block + "=" * (-len(block) % 4), validate=True).decode("latin-1")


def _pdf_comment(chars: Iterator[str], *, leading: bool) -> str | None:
    """Consume a comment without buffering a potentially long line."""
    line = takewhile(lambda c: c not in "\r\n", chars)
    # Only leading comments can identify a file. Between tokens they are separators.
    marker = "".join(islice(line, 4)) if leading else ""
    if re.fullmatch(r"[\x80-\xff]{4}", marker):
        return "%" + marker
    if marker == "%EOF" and all(c in _PDF_WHITESPACE for c in line):
        return "%%EOF"
    for _ in line:
        pass
    return None


def _pdf_literal_closed(chars: Iterator[str]) -> bool:
    """A percent sign inside a literal string does not begin a comment."""
    depth = 1
    for char in chars:
        if char == "\\":
            next(chars, None)
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if not depth:
                return True
    return False


# These sentinels contain PDF separators, so no bare word can masquerade as one.
_LONG_HEX = "\x00hex"
_INVALID = "\x00invalid"
_REFERENCE = "0 0 R"


def _append(token: str, char: str) -> str:
    if token == _INVALID:
        return token
    if token == _LONG_HEX:
        return token if char in hexdigits else _INVALID
    if len(token) < 32:
        return token + char
    if token.startswith("/"):
        return token  # Only the name's type matters.
    if char in hexdigits and all(c in hexdigits for c in token):
        return _LONG_HEX
    return _INVALID


def _pdf_tokens(chars: Iterator[str]) -> Iterator[str]:
    """Discard whitespace and comments without retaining large words or strings."""
    leading = True
    token = ""
    for char in chars:
        if char not in _PDF_WHITESPACE + "%()<>[]{}/":
            token = _append(token, char)
            continue
        if token:
            yield "stream\n" if token == "stream" and char in "\r\n" else token
            leading = False
            token = ""
        if char == "%":
            if marker := _pdf_comment(chars, leading=leading):
                yield marker
        elif char == "/":
            token = "/"
        elif char == "(":
            if not _pdf_literal_closed(chars):
                yield _INVALID
                return
            yield "()"
        elif char not in _PDF_WHITESPACE:
            yield char
    if token:
        yield token


def _references(tokens: Iterator[str]) -> Iterator[str]:
    """Keep at most two integers pending to distinguish references from array items."""
    pending: list[str] = []
    for token in tokens:
        if token.isascii() and token.isdecimal():
            if len(pending) == 2:
                yield pending.pop(0)
            pending.append(token)
            continue
        if token == "R" and len(pending) == 2:
            yield _REFERENCE
        else:
            yield from pending
            yield token
        pending.clear()
    yield from pending


def _dictionary(tokens: Iterator[str], depth: int) -> bool:
    key = next(tokens, "")
    while key.startswith("/"):
        if not _value(next(tokens, ""), tokens, depth + 1):
            return False
        key = next(tokens, "")
    return key == ">" and next(tokens, "") == ">"


def _array(tokens: Iterator[str], depth: int) -> bool:
    for item in tokens:
        if item == "]":
            return True
        if not _value(item, tokens, depth + 1):
            return False
    return False


def _value(token: str, tokens: Iterator[str], depth: int = 0) -> str | None:
    """Recognize a single value per ISO 32000-1 §7.3, including nested values."""
    if depth > 128:
        return None
    if token == "[":
        return "array" if _array(tokens, depth) else None
    if token == "<":
        item = next(tokens, "")
        if item == "<":
            return "dictionary" if _dictionary(tokens, depth) else None
        while item == _LONG_HEX or re.fullmatch(r"[a-fA-F0-9]+", item):
            item = next(tokens, "")
        return "hex" if item == ">" else None
    if (
        token in {"true", "false", "null", "()", _REFERENCE}
        or token.startswith("/")
        or _PDF_NUMBER.fullmatch(token)
    ):
        return "scalar"
    return None


def _object_header(number: str, tokens: Iterator[str]) -> bool:
    return number.isdecimal() and next(tokens, "").isdecimal() and next(tokens, "") == "obj"


def _closing_tokens(tail: str) -> list[str]:
    """Read only non-comment tokens and the complete EOF marker in the tail."""
    words = []
    for item in re.findall(r"%[^\r\n]*|[^%\x00\t\n\f\r ]+", tail):
        if not item.startswith("%"):
            words.append(item)
        elif item.rstrip(_PDF_WHITESPACE) == "%%EOF":
            words.append("%%EOF")
    return words


def _stream_ending(value: str, encoded: re.Match[str] | None) -> bool:
    """Check the tail for a closed stream or file without decoding the full stream."""
    end = len(value)
    while end and value[end - 1] in _PDF_WHITESPACE:
        end -= 1
    tail = value[max(0, end - 4096) : end]
    if encoded:
        start = max(encoded.end(), end - 4096)
        # Align with the original Base64 quartets even when final padding was omitted.
        skipped = start - encoded.end()
        for newline in "\r\n":
            skipped -= value.count(newline, encoded.end(), start)
        block = value[start:end].replace("\r", "").replace("\n", "")
        block = block[-skipped % 4 :]
        data = b64decode(block + "=" * (-len(block) % 4), validate=True)
        tail = data.decode("latin-1").rstrip(_PDF_WHITESPACE)
    words = _closing_tokens(tail)
    if words[-1:] == ["%%EOF"]:
        words.pop()
        if len(words) >= 2 and words[-2] == "startxref" and words[-1].isdecimal():
            return True
    return words[-2:] == ["endstream", "endobj"]


def has_pdf_signature(value: str, *, text_page: bool = False) -> bool:
    """Recognize document structure, preserving text that only quotes PDF syntax."""
    encoded = _BASE64_PDF.match(value)
    chunks = _decoded_chunks(value, encoded.end()) if encoded else iter((value,))
    try:
        first = next(chunks, "")
        header = _PDF_HEADER.match(first)
        if not header:
            return False
        body = chain(islice(first, header.end(), None), chain.from_iterable(chunks))
        tokens = _references(_pdf_tokens(body))
        number = next(tokens, None)
        if number is None:
            # A text page can consist entirely of a literal version marker.
            return (
                not text_page
                and header.end() == len(first)
                and (encoded is None or encoded["uri"] is not None)
            )
        if number == "%%EOF":
            return next(tokens, None) is None
        if number.startswith("%"):  # Binary comment.
            return True
        if not _object_header(number, tokens):
            return False
        kind = _value(next(tokens, ""), tokens)
        if not kind:
            return False
        boundary = next(tokens, "")
        if boundary == "stream\n":
            return kind == "dictionary" and _stream_ending(value, encoded)
        if boundary != "endobj":
            return False
        # A tutorial may quote a complete object and then explain it.
        after = next(tokens, "")
        return after in {"", "xref", "trailer", "startxref"} or _object_header(after, tokens)
    except ValueError:
        # A sentence beginning with a Base64 example is not an encoded file.
        return False
