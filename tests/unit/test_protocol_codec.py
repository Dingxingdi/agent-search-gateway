import json

import pytest

from agent_search_gateway.errors import ErrorCode
from agent_search_gateway.models import (
    ErrorResponse,
    KeywordSearchRequest,
    LLMSearchRequest,
    PaperSearchRequest,
    ShutdownRequest,
    SuccessResponse,
    URLFetchRequest,
)
from agent_search_gateway.protocol import (
    _MAX_REQUEST_FRAME_BYTES,
    _MAX_RESPONSE_FRAME_BYTES,
    NDJSONDecoder,
    decode_request_frame,
    encode_request,
    encode_response,
)


def test_ndjson_codec_buffers_partial_bytes_and_splits_multiple_requests() -> None:
    decoder = NDJSONDecoder()
    assert decoder.feed(b'{"type":"keyword_search","query":"hel') == []
    decoded = decoder.feed(
        b'lo"}\n{"type":"llm_search","prompt":"find"}\n'
        b'{"type":"paper_search","query":"papers"}\n'
        b'{"type":"url_fetch","url":"https://example.com","focus":null}\n'
        b'{"type":"shutdown"}\n'
    )
    assert decoded == [
        KeywordSearchRequest("hello"),
        LLMSearchRequest("find"),
        PaperSearchRequest("papers"),
        URLFetchRequest("https://example.com", None),
        ShutdownRequest(),
    ]

    errors = decoder.feed(
        b"not-json\n"
        b'{"type":"unknown"}\n'
        b'{"type":"keyword_search"}\n'
        b'{"type":"url_fetch","url":1,"focus":null}\n'
        b'{"type":"shutdown","extra":true}\n'
    )
    assert len(errors) == 5
    assert all(isinstance(item, ErrorResponse) for item in errors)
    assert all(
        item.error is ErrorCode.BAD_REQUEST for item in errors if isinstance(item, ErrorResponse)
    )

    success = encode_response(SuccessResponse("done"))
    error = encode_response(ErrorResponse(ErrorCode.BAD_REQUEST, "bad"))
    assert success == b'{"ok":true,"text":"done"}\n'
    assert error == b'{"ok":false,"error":"bad_request","message":"bad"}\n'
    assert encode_request(LLMSearchRequest("find")) == (b'{"type":"llm_search","prompt":"find"}\n')
    assert encode_request(LLMSearchRequest("find", "paper")) == (
        b'{"type":"llm_search","prompt":"find","scope":"paper"}\n'
    )
    assert decode_request_frame(
        b'{"type":"llm_search","prompt":"find","scope":"all"}'
    ) == LLMSearchRequest("find", "all")
    assert decode_request_frame(
        b'{"type":"llm_search","prompt":"find","scope":"invalid"}'
    ) == ErrorResponse(ErrorCode.BAD_REQUEST, "Request fields do not match schema")
    assert encode_request(PaperSearchRequest("papers")) == (
        b'{"type":"paper_search","query":"papers"}\n'
    )
    assert encode_request(ShutdownRequest()) == b'{"type":"shutdown"}\n'
    assert decode_request_frame(b'{"type":"paper_search","query":"papers"}') == (
        PaperSearchRequest("papers")
    )
    assert decode_request_frame(b'{"type":"paper_search"}') == ErrorResponse(
        ErrorCode.BAD_REQUEST,
        "Request fields do not match schema",
    )
    assert decode_request_frame(
        b'{"type":"paper_search","query":"papers","extra":true}'
    ) == ErrorResponse(ErrorCode.BAD_REQUEST, "Request fields do not match schema")
    assert success.count(b"\n") == 1


@pytest.mark.parametrize(
    ("legacy", "options"),
    [
        (
            '{"type":"keyword_search","query":"retrieval","provider":"parallel"}',
            {
                "parallel": {
                    "objective": "Find benchmark reports",
                    "advanced_settings": {
                        "fetch_policy": {"timeout_seconds": 8, "disable_cache_fallback": False}
                    },
                }
            },
        ),
        (
            '{"type":"paper_search","query":"papers","provider":"arxiv"}',
            {"arxiv": {"arxiv": {"field": "原文"}}},
        ),
        (
            '{"type":"llm_search","prompt":"find","provider":"chat","model":"m"}',
            {"chat": {"flags": [None, True, "é"]}},
        ),
        ('{"type":"url_fetch","url":"https://example.com","focus":null}', {"exa": {}}),
    ],
    ids=["keyword", "paper", "llm", "fetch"],
)
def test_canonical_options_round_trip_without_rewrapping(
    legacy: str, options: dict[str, dict[str, object]]
) -> None:
    old_frame = legacy.encode() + b"\n"
    payload = json.loads(legacy)
    payload["options"] = options
    frame = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
    decoded = decode_request_frame(frame)
    assert isinstance(
        decoded, (KeywordSearchRequest, PaperSearchRequest, LLMSearchRequest, URLFetchRequest)
    )
    if payload["type"] == "keyword_search":
        assert isinstance(decoded, KeywordSearchRequest)
        assert (decoded.query, decoded.provider) == ("retrieval", "parallel")
    assert decoded.options == options
    assert "options=" not in repr(decoded)
    assert encode_request(decoded) == frame

    omitted = decode_request_frame(old_frame)
    explicit = decode_request_frame(legacy[:-1].encode() + b',"options":{}}\n')
    assert isinstance(
        omitted, (KeywordSearchRequest, PaperSearchRequest, LLMSearchRequest, URLFetchRequest)
    )
    assert isinstance(
        explicit, (KeywordSearchRequest, PaperSearchRequest, LLMSearchRequest, URLFetchRequest)
    )
    assert omitted.options == explicit.options == {}
    assert omitted.options is not explicit.options
    assert encode_request(omitted) == encode_request(explicit) == old_frame


@pytest.mark.parametrize(
    "payload",
    [
        {"type": "keyword_search", "query": "x", "options": None},
        {"type": "keyword_search", "query": "x", "provider": "p", "options": {"mode": "a"}},
        {"type": "paper_search", "query": "x", "options": 1},
        {"type": "paper_search", "query": "x", "options": {"p": None}},
        {"type": "llm_search", "prompt": "x", "options": []},
        {"type": "llm_search", "prompt": "x", "options": {" ": {}}},
        {"type": "url_fetch", "url": "x", "focus": None, "options": {"p": False}},
        {"type": "url_fetch", "url": "x", "options": {}},
        {"type": "url_fetch", "focus": None, "options": {}},
        {"type": "agent_search", "prompt": "x", "options": {}},
        {"type": "shutdown", "options": {}},
    ],
)
def test_invalid_options_do_not_poison_next_request(payload: dict[str, object]) -> None:
    frame = json.dumps(payload).encode()
    assert NDJSONDecoder().feed(frame + b'\n{"type":"keyword_search","query":"ok"}\n') == [
        ErrorResponse(ErrorCode.BAD_REQUEST, "Request fields do not match schema"),
        KeywordSearchRequest("ok"),
    ]


@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_option_frame_limit_counts_utf8_bytes_before_newline(delta: int) -> None:
    assert _MAX_REQUEST_FRAME_BYTES == 1 << 20
    assert _MAX_RESPONSE_FRAME_BYTES == 8 << 20
    wrapper = b'{"type":"keyword_search","query":"q","options":{"p":{"field":""}}}'
    size = (1 << 20) + delta
    count, padding = divmod(size - len(wrapper), 3)
    request = KeywordSearchRequest("q", options={"p": {"field": "文" * count + "x" * padding}})
    frame = encode_request(request)
    assert len(frame) == size + 1 and frame.endswith(b"\n")
    decoder = NDJSONDecoder()
    assert decoder.feed(frame[:64]) == []
    decoded = decoder.feed(frame[64:-1])
    decoded += decoder.feed(frame[-1:] + b'not-json\n{"type":"shutdown"}\n')
    too_large = ErrorResponse(ErrorCode.BAD_REQUEST, "Request frame is too large")
    assert decoded == [
        request if delta <= 0 else too_large,
        ErrorResponse(ErrorCode.BAD_REQUEST, "Request must be valid UTF-8 JSON"),
        ShutdownRequest(),
    ]


def test_ndjson_decoder_rejects_oversized_frame_and_resynchronizes() -> None:
    decoder = NDJSONDecoder()
    assert decoder.feed(b"x" * _MAX_REQUEST_FRAME_BYTES) == []
    assert decoder.feed(b"x") == [
        ErrorResponse(ErrorCode.BAD_REQUEST, "Request frame is too large")
    ]
    assert decoder.feed(b'discard-the-rest\nnot-json\n{"type":"shutdown"}\n') == [
        ErrorResponse(ErrorCode.BAD_REQUEST, "Request must be valid UTF-8 JSON"),
        ShutdownRequest(),
    ]


def test_duplicate_escaped_request_key_is_bad_request() -> None:
    frame = rb'{"type":"keyword_search","query":"one","qu\u0065ry":"two"}'
    decoded = decode_request_frame(frame)
    assert isinstance(decoded, ErrorResponse)
    assert decoded.error is ErrorCode.BAD_REQUEST
    assert "one" not in decoded.message and "two" not in decoded.message
    assert decode_request_frame(b'{"type":"keyword_search","query":"ok"}') == KeywordSearchRequest(
        "ok"
    )


@pytest.mark.parametrize(
    "document",
    [
        rb'{"alias":{"key":1,"k\u0065y":2}}',
        rb'{"alias":{"list":[{"key":1,"key":2}]}}',
        b'{"alias":{"value":NaN}}',
        b'{"alias":{"value":1e999}}',
        rb'{"alias":{"value":"\ud800"}}',
        b"[" * 10_000 + b"]" * 10_000,
        b"\xff",
    ],
    ids=["escaped", "array", "nan", "overflow", "surrogate", "depth", "utf8"],
)
def test_invalid_raw_options_reject_one_frame_before_schema_checks(document: bytes) -> None:
    frame = b'{"type":"keyword_search","query":"x","options":' + document + b"}"
    decoder = NDJSONDecoder()
    assert decoder.feed(frame + b'\n{"type":"shutdown"}\n') == [
        ErrorResponse(ErrorCode.BAD_REQUEST, "Request must be valid UTF-8 JSON"),
        ShutdownRequest(),
    ]


def test_keyword_provider_round_trips() -> None:
    request = KeywordSearchRequest("hello", provider="tavily")
    frame = b'{"type":"keyword_search","query":"hello","provider":"tavily"}\n'
    assert encode_request(request) == frame
    assert decode_request_frame(frame) == request


@pytest.mark.parametrize("request_type", [KeywordSearchRequest, PaperSearchRequest])
@pytest.mark.parametrize("provider", [None, "alias", "", " \t "])
def test_discovery_provider_codec(
    request_type: type[KeywordSearchRequest] | type[PaperSearchRequest], provider: str | None
) -> None:
    request = request_type("query", provider=provider)
    frame = encode_request(request)
    payload = json.loads(frame)
    assert ("provider" in payload) is (provider is not None)
    if provider is not None:
        assert payload["provider"] == provider
    assert decode_request_frame(frame) == request


@pytest.mark.parametrize("scope", ["web", "paper", "all"])
@pytest.mark.parametrize("provider", [None, "openai_main", ""])
@pytest.mark.parametrize("model", [None, "gpt-5", ""])
def test_llm_selector_codec(scope: str, provider: str | None, model: str | None) -> None:
    # Decode the scope first so its Literal type is established by the real codec.
    legacy = decode_request_frame(
        json.dumps({"type": "llm_search", "prompt": "find", "scope": scope}).encode()
    )
    assert isinstance(legacy, LLMSearchRequest)
    request = LLMSearchRequest("find", legacy.scope, provider=provider, model=model)
    frame = encode_request(request)
    payload = json.loads(frame)
    assert ("scope" in payload) is (scope != "web")
    assert ("provider" in payload) is (provider is not None)
    assert ("model" in payload) is (model is not None)
    assert decode_request_frame(frame) == request


@pytest.mark.parametrize(
    ("kind", "text_key", "selector"),
    [
        ("keyword_search", "query", "provider"),
        ("paper_search", "query", "provider"),
        ("llm_search", "prompt", "provider"),
        ("llm_search", "prompt", "model"),
    ],
)
@pytest.mark.parametrize("value", [None, 1, True, [], {}])
def test_selector_codec_rejects_non_strings(
    kind: str, text_key: str, selector: str, value: object
) -> None:
    frame = json.dumps({"type": kind, text_key: "text", selector: value}).encode()
    assert decode_request_frame(frame) == ErrorResponse(
        ErrorCode.BAD_REQUEST, "Request fields do not match schema"
    )


@pytest.mark.parametrize(
    "payload",
    [
        {"type": "keyword_search", "query": "x", "model": "m"},
        {"type": "paper_search", "query": "x", "model": "m"},
        {"type": "llm_search", "prompt": "x", "extra": True},
        {"type": "keyword_search", "provider": "p"},
        {"type": "paper_search", "provider": "p"},
        {"type": "llm_search", "provider": "p"},
        {"type": "url_fetch", "url": "https://example.com", "focus": None, "provider": "p"},
        {"type": "url_fetch", "url": "https://example.com", "focus": None, "model": "m"},
        {"type": "shutdown", "provider": "p"},
        {"type": "shutdown", "model": "m"},
    ],
)
def test_selectors_do_not_relax_request_schema(payload: dict[str, object]) -> None:
    assert decode_request_frame(json.dumps(payload).encode()) == ErrorResponse(
        ErrorCode.BAD_REQUEST, "Request fields do not match schema"
    )


def test_selector_frames_buffer_and_split_without_losing_metadata() -> None:
    requests: list[KeywordSearchRequest | LLMSearchRequest | PaperSearchRequest] = [
        KeywordSearchRequest("hello", provider="exa"),
        LLMSearchRequest("find", "all", provider="openai_main", model="gpt-5"),
        PaperSearchRequest("papers", provider="arxiv"),
    ]
    wire = b"".join(encode_request(request) for request in requests)
    decoder = NDJSONDecoder()
    assert decoder.feed(wire[:17]) == []
    assert decoder.feed(wire[17:]) == requests


def test_agent_search_frame_round_trips_without_default_fields() -> None:
    frame = b'{"type":"agent_search","prompt":"topic"}\n'
    request = decode_request_frame(frame)
    assert not isinstance(request, ErrorResponse)
    from agent_search_gateway.models import AgentSearchRequest

    assert request == AgentSearchRequest("topic")
    assert encode_request(request) == frame


@pytest.mark.parametrize("scope", ["web", "paper", "all"])
@pytest.mark.parametrize("provider", [None, "alias", ""])
@pytest.mark.parametrize("model", [None, "pinned-model", ""])
def test_agent_selector_frame_round_trip(
    scope: str,
    provider: str | None,
    model: str | None,
) -> None:
    payload: dict[str, object] = {"type": "agent_search", "prompt": "topic"}
    if scope != "web":
        payload["scope"] = scope
    if provider is not None:
        payload["provider"] = provider
    if model is not None:
        payload["model"] = model
    frame = json.dumps(payload, separators=(",", ":")).encode() + b"\n"
    request = decode_request_frame(frame)
    assert not isinstance(request, ErrorResponse)
    assert encode_request(request) == frame
    from agent_search_gateway.models import AgentSearchRequest

    assert isinstance(request, AgentSearchRequest)
    assert (request.scope, request.provider, request.model) == (scope, provider, model)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("prompt", None),
        ("prompt", 7),
        ("provider", None),
        ("provider", True),
        ("provider", []),
        ("provider", {}),
        ("model", None),
        ("model", 7),
        ("model", []),
        ("model", {}),
        ("scope", None),
        ("scope", 7),
        ("scope", []),
        ("scope", "invalid"),
        ("extra", "ignored"),
    ],
)
def test_agent_frame_rejects_invalid_fields(field: str, value: object) -> None:
    payload = {"type": "agent_search", "prompt": "topic", field: value}
    assert decode_request_frame(json.dumps(payload).encode()) == ErrorResponse(
        ErrorCode.BAD_REQUEST,
        "Request fields do not match schema",
    )


def test_agent_frame_requires_prompt_and_round_trips_no_provider_error() -> None:
    from agent_search_gateway.protocol import parse_response_frame

    assert decode_request_frame(b'{"type":"agent_search"}') == ErrorResponse(
        ErrorCode.BAD_REQUEST,
        "Request fields do not match schema",
    )
    error = ErrorResponse(
        ErrorCode.NO_AGENT_SEARCH_PROVIDERS, "No Agent search providers are configured"
    )
    assert parse_response_frame(encode_response(error)) == error
