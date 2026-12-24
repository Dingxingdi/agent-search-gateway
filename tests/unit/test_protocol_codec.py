import json

import pytest

from agent_search_gateway.contracts.execution import LLMInvocation
from agent_search_gateway.contracts.requests import (
    FetchInstanceOverride,
    FetchOverrides,
    SearchEntry,
    SearchRequest,
    ShutdownRequest,
    StatusRequest,
    URLFetchRequest,
)
from agent_search_gateway.contracts.results import ErrorResponse, SuccessResponse
from agent_search_gateway.daemon.protocol import (
    _MAX_REQUEST_FRAME_BYTES,
    _MAX_RESPONSE_FRAME_BYTES,
    NDJSONDecoder,
    decode_request_frame,
    encode_request,
    encode_response,
    parse_response_frame,
)
from agent_search_gateway.errors import ErrorCode, ProtocolFailure


def test_search_frame_round_trips_entries_and_explicit_false() -> None:
    frame = (
        b'{"type":"search","keywords":["GRPO","DAPO"],'
        b'"question":"Compare the published evidence on GRPO and DAPO",'
        b'"providers":{"tavily":[{"extra_body":{"max_results":8}}],'
        b'"arxiv":[{"instance":"papers"}],"main":[{"instance":"fast"},{"instance":"deep"}]},'
        b'"include_others":false}\n'
    )
    request = SearchRequest(
        keywords=("GRPO", "DAPO"),
        question="Compare the published evidence on GRPO and DAPO",
        providers={
            "tavily": (SearchEntry(extra_body={"max_results": 8}),),
            "arxiv": (SearchEntry(instance="papers"),),
            "main": (
                SearchEntry(instance="fast"),
                SearchEntry(instance="deep"),
            ),
        },
        include_others=False,
    )
    assert decode_request_frame(frame) == request
    assert encode_request(request) == frame

    minimal = b'{"type":"search","keywords":["GRPO"]}\n'
    assert decode_request_frame(minimal) == SearchRequest(keywords=("GRPO",))
    assert encode_request(SearchRequest(keywords=("GRPO",))) == minimal

    repeated = (
        b'{"type":"search","question":"Why?","providers":{"main":[{},{"extra_body":{}},{}]}}\n'
    )
    entries = (SearchEntry(), SearchEntry(extra_body={}), SearchEntry())
    expected = SearchRequest(question="Why?", providers={"main": entries})
    assert decode_request_frame(repeated) == expected
    assert encode_request(expected) == repeated


def test_fetch_requires_nullable_focus_and_preserves_options() -> None:
    frame = b'{"type":"fetch","url":"x","focus":null}\n'
    omitted = decode_request_frame(frame)
    explicit = decode_request_frame(b'{"type":"fetch","url":"x","focus":null,"options":{}}')
    assert isinstance(omitted, URLFetchRequest)
    assert isinstance(explicit, URLFetchRequest)
    assert omitted == explicit == URLFetchRequest("x")
    assert omitted.options is not explicit.options
    assert encode_request(omitted) == encode_request(explicit) == frame

    focused = b'{"type":"fetch","url":"x","focus":"summary","options":{"exa":{}}}\n'
    request = URLFetchRequest("x", "summary", options={"exa": FetchOverrides()})
    assert "options=" not in repr(request)
    assert decode_request_frame(focused) == request
    assert encode_request(request) == focused


def test_fetch_preserves_shared_and_per_instance_overrides() -> None:
    frame = (
        b'{"type":"fetch","url":"x","focus":null,"options":{"p":{"extra_body":{"plain":false},'
        b'"instances":{"basic":{},"deep":{"extra_body":{}}}},"q":{"instances":{}}}}\n'
    )
    request = URLFetchRequest(
        "x",
        options={
            "p": FetchOverrides(
                {"plain": False},
                {"basic": FetchInstanceOverride(), "deep": FetchInstanceOverride({})},
            ),
            "q": FetchOverrides(instances={}),
        },
    )
    assert encode_request(request) == frame
    assert decode_request_frame(frame) == request


def test_status_round_trips_one_exact_control_frame() -> None:
    frame = b'{"type":"status"}\n'
    decoder = NDJSONDecoder()
    assert decoder.feed(frame[:8]) == []
    (request,) = decoder.feed(frame[8:])
    assert isinstance(request, StatusRequest)
    assert encode_request(request) == frame


def test_status_request_is_an_empty_frozen_dataclass() -> None:
    request = StatusRequest()
    assert vars(StatusRequest)["__dataclass_params__"].frozen
    assert StatusRequest.__slots__ == ()
    assert not hasattr(request, "__dict__")


@pytest.mark.parametrize("extra", [b'"extra":true', b'"extra":null'], ids=["true", "null"])
def test_status_rejects_extra_fields(extra: bytes) -> None:
    frame = b'{"type":"status",' + extra + b"}"
    assert NDJSONDecoder().feed(frame + b'\n{"type":"status"}\n') == [
        ErrorResponse(ErrorCode.BAD_REQUEST, "Request fields do not match schema"),
        StatusRequest(),
    ]


@pytest.mark.parametrize(
    ("frame", "message"),
    [
        (rb'{"type":"status","ty\u0070e":"shutdown"}', "Request must be valid UTF-8 JSON"),
        (b'{"type":null}', "Request type must be a string"),
        (b'{"type":"statuz"}', "Unknown request type"),
        (b'{"type":"status","extra":"\xff"}', "Request must be valid UTF-8 JSON"),
        (rb'{"type":"status","extra":"\ud800"}', "Request must be valid UTF-8 JSON"),
    ],
    ids=["duplicate", "non-string-type", "unknown-type", "utf8", "surrogate"],
)
def test_invalid_status_frames_do_not_consume_the_next_frame(frame: bytes, message: str) -> None:
    assert NDJSONDecoder().feed(frame + b'\n{"type":"status"}\n') == [
        ErrorResponse(ErrorCode.BAD_REQUEST, message),
        StatusRequest(),
    ]


def test_status_frame_accepts_limit_and_resumes_after_one_extra_byte() -> None:
    frame = b'{"type":"status"}\n'
    padded = frame[:-1].ljust(1 << 20, b" ")
    decoder = NDJSONDecoder()
    assert decoder.feed(padded) == []
    assert decoder.feed(b"\n") == [StatusRequest()]
    assert decoder.feed(padded) == []
    assert decoder.feed(b" ") == [
        ErrorResponse(ErrorCode.BAD_REQUEST, "Request frame is too large")
    ]
    assert decoder.feed(b"\n" + frame) == [StatusRequest()]


def test_missing_inputs_return_empty_query() -> None:
    decoded = decode_request_frame(b'{"type":"search","include_others":true}')
    assert isinstance(decoded, ErrorResponse)
    assert decoded.error is ErrorCode.EMPTY_QUERY


@pytest.mark.parametrize(
    "frame",
    [
        b'{"type":"keyword_search","query":"text"}',
        b'{"type":"paper_search","query":"text"}',
        b'{"type":"llm_search","prompt":"text"}',
        b'{"type":"agent_search","prompt":"text"}',
        b'{"type":"url_fetch","url":"x","focus":null}',
    ],
    ids=["keyword", "paper", "llm", "agent", "url-fetch"],
)
def test_removed_frames_are_rejected(frame: bytes) -> None:
    assert decode_request_frame(frame) == ErrorResponse(
        ErrorCode.BAD_REQUEST, "Unknown request type"
    )


@pytest.mark.parametrize(
    "frame",
    [
        rb'{"ok":true,"text":"discarded","te\u0078t":"replacement"}',
        rb'{"ok":true,"text":"\ud800"}',
        b'{"ok":false,"error":"PRIVATE_UNKNOWN","message":"failure"}',
        b'{"ok":false,"error":"bad_request","message":"failure","extra":true}',
        b'{"ok":true,"text":"success","error":null}',
        b'{"ok":true,"text":"\xff"}',
    ],
    ids=["duplicate", "surrogate", "unknown-code", "extra", "mixed", "utf8"],
)
def test_response_requires_strict_json_and_known_envelope(frame: bytes) -> None:
    with pytest.raises(ProtocolFailure) as caught:
        parse_response_frame(frame)
    assert caught.value.code is ErrorCode.PROTOCOL_ERROR
    assert "PRIVATE_UNKNOWN" not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def test_prepared_invocation_cannot_be_sent_as_a_request() -> None:
    invocation = LLMInvocation(
        "main", "PRIVATE_MODEL", {"credential": "PRIVATE_TOKEN"}, search_prepared=True
    )
    with pytest.raises(TypeError, match="^Unsupported request type$"):
        encode_request(invocation)  # type: ignore[arg-type]  # Check the runtime boundary.


def test_encoder_never_emits_nonfinite_native_numbers() -> None:
    entry = SearchEntry(extra_body={"value": float("nan")})
    request = SearchRequest(question="x", providers={"main": (entry,)})
    with pytest.raises(ValueError):
        encode_request(request)


def test_ndjson_codec_buffers_partial_bytes_and_splits_multiple_requests() -> None:
    decoder = NDJSONDecoder()
    assert decoder.feed(b'{"type":"search","keywords":["hel') == []
    decoded = decoder.feed(
        b'lo"]}\n{"type":"search","question":"find"}\n'
        b'{"type":"search","keywords":["papers"],"providers":{"arxiv":[{}]}}\n'
        b'{"type":"fetch","url":"https://example.com","focus":null}\n'
        b'{"type":"shutdown"}\n'
    )
    assert decoded == [
        SearchRequest(keywords=("hello",)),
        SearchRequest(question="find"),
        SearchRequest(keywords=("papers",), providers={"arxiv": (SearchEntry(),)}),
        URLFetchRequest("https://example.com", None),
        ShutdownRequest(),
    ]

    errors = decoder.feed(
        b"not-json\n"
        b'{"type":"unknown"}\n'
        b'{"type":"search","keywords":null}\n'
        b'{"type":"fetch","url":1,"focus":null}\n'
        b'{"type":"shutdown","extra":true}\n'
    )
    assert len(errors) == 5
    for item in errors:
        assert isinstance(item, ErrorResponse)
        assert item.error is ErrorCode.BAD_REQUEST

    success = encode_response(SuccessResponse("done"))
    error = encode_response(ErrorResponse(ErrorCode.BAD_REQUEST, "bad"))
    assert success == b'{"ok":true,"text":"done"}\n'
    assert error == b'{"ok":false,"error":"bad_request","message":"bad"}\n'
    assert encode_request(ShutdownRequest()) == b'{"type":"shutdown"}\n'
    assert success.count(b"\n") == 1


@pytest.mark.parametrize(
    ("selector", "instance", "options"),
    [
        (
            "parallel",
            None,
            {
                "objective": "Find benchmark reports",
                "advanced_settings": {
                    "fetch_policy": {"timeout_seconds": 8, "disable_cache_fallback": False}
                },
            },
        ),
        ("arxiv", None, {"arxiv": {"field": "原文"}}),
        ("chat", "m", {"flags": [None, True, "é"]}),
    ],
)
def test_canonical_options_round_trip_without_rewrapping(
    selector: str, instance: str | None, options: dict[str, object]
) -> None:
    entry = SearchEntry(instance=instance, extra_body=options)
    request = SearchRequest(
        keywords=("retrieval",), question="Find", providers={selector: (entry,)}
    )
    frame = encode_request(request)
    expected: dict[str, object] = {"extra_body": options}
    if instance is not None:
        expected["instance"] = instance
    assert json.loads(frame) == {
        "type": "search",
        "keywords": ["retrieval"],
        "question": "Find",
        "providers": {selector: [expected]},
    }
    assert "extra_body=" not in repr(entry) and "providers=" not in repr(request)
    assert decode_request_frame(frame) == request


@pytest.mark.parametrize("selector", ["exa", "arxiv", "chat", "main"])
@pytest.mark.parametrize("include_others", [None, True, False])
def test_selector_codec_preserves_omitted_fields(
    selector: str, include_others: bool | None
) -> None:
    request = SearchRequest(
        question="topic", providers={selector: (SearchEntry(),)}, include_others=include_others
    )
    frame = encode_request(request)
    payload = json.loads(frame)
    assert payload["providers"] == {selector: [{}]}
    assert ("include_others" in payload) is (include_others is not None)
    assert decode_request_frame(frame) == request


@pytest.mark.parametrize("selector", ["chat", "main"])
@pytest.mark.parametrize("instance", [None, "pinned-instance", "  active  "])
def test_instance_selector_codec(selector: str, instance: str | None) -> None:
    request = SearchRequest(question="topic", providers={selector: (SearchEntry(instance),)})
    frame = encode_request(request)
    assert json.loads(frame)["providers"][selector] == [
        {} if instance is None else {"instance": instance}
    ]
    assert decode_request_frame(frame) == request


@pytest.mark.parametrize(
    "fields",
    [
        {"query": "PRIVATE_OLD_QUERY"},
        {"prompt": "PRIVATE_OLD_PROMPT"},
        {"scope": "web"},
        {"scope": "paper"},
        {"scope": "all"},
        {"scope": "invalid"},
        {"provider": "p"},
        {"model": "m"},
        {"options": {"p": {}}},
        {"extra": True},
        {"keywords": None},
        {"keywords": "text"},
        {"keywords": []},
        {"keywords": ["ok", " "]},
        {"question": None},
        {"question": " "},
        {"providers": None},
        {"providers": {}},
        {"providers": {" ": [{}]}},
        {"providers": {"p": {}}},
        {"providers": {"p": []}},
        {"providers": {"p": [None]}},
        {"providers": {"web:p": [{}]}},
        {"providers": {"p": [{"model": "PRIVATE_MODEL"}]}},
        {"providers": {"p": [{"interface": "web"}]}},
        {"providers": {"p": [{"instance": None}]}},
        {"providers": {"p": [{"interface": None}]}},
        {"providers": {"p": [{"interface": "fetch"}]}},
        {"providers": {"p": [{"interface": []}]}},
        {"providers": {"p": [{"extra_body": None}]}},
        {"providers": {"p": [{"extra_body": 1}]}},
        {"providers": {"p": [{"extra_body": []}]}},
        {"providers": {"p": [{"PRIVATE_EXTRA": "secret"}]}},
        {"include_others": 1},
        {"include_others": None},
        {"include_others": "false"},
    ],
)
def test_invalid_search_fields_do_not_poison_next_request(fields: dict[str, object]) -> None:
    frame = json.dumps({"type": "search", "question": "x", "keywords": ["ok"], **fields})
    next_frame = b'\n{"type":"search","question":"x"}\n'
    response, request = NDJSONDecoder().feed(frame.encode() + next_frame)
    assert isinstance(response, ErrorResponse)
    assert response.error is ErrorCode.BAD_REQUEST
    assert "PRIVATE" not in response.message and "secret" not in response.message
    assert request == SearchRequest(question="x")


@pytest.mark.parametrize("selector", ["chat", "main"])
@pytest.mark.parametrize("value", [None, 1, True, [], {}, "", " \t "])
def test_selector_codec_rejects_invalid_models(selector: str, value: object) -> None:
    payload = {"type": "search", "question": "x", "providers": {selector: [{"model": value}]}}
    response = decode_request_frame(json.dumps(payload).encode())
    assert isinstance(response, ErrorResponse)
    assert response.error is ErrorCode.BAD_REQUEST


@pytest.mark.parametrize(
    "payload",
    [
        {"type": "fetch", "url": "x", "focus": None, "options": {"p": {"instances": None}}},
        {"type": "fetch", "url": "x", "focus": None, "options": {"p": {"format": "text"}}},
        {"type": "fetch", "url": "x", "focus": None, "options": {"p": False}},
        {"type": "fetch", "url": "x", "focus": None, "options": None},
        {"type": "fetch", "url": "x", "focus": None, "options": {" ": {}}},
        {"type": "fetch", "url": "x", "focus": 1},
        {"type": "fetch", "url": "x", "options": {}},
        {"type": "fetch", "focus": None, "options": {}},
        {"type": "fetch", "url": "x", "focus": None, "provider": "p"},
        {"type": "fetch", "url": "x", "focus": None, "model": "m"},
        {"type": "shutdown", "options": {}},
        {"type": "shutdown", "provider": "p"},
        {"type": "shutdown", "model": "m"},
    ],
)
def test_invalid_fields_do_not_relax_fetch_or_shutdown(payload: dict[str, object]) -> None:
    frame = json.dumps(payload).encode()
    error, valid = NDJSONDecoder().feed(frame + b'\n{"type":"search","keywords":["ok"]}\n')
    assert isinstance(error, ErrorResponse)
    assert error.error is ErrorCode.BAD_REQUEST
    if payload["type"] == "shutdown":
        assert error.message == "Request fields do not match schema"
    elif "options" in payload and {"url", "focus"} <= payload.keys():
        assert error.message == (
            "Invalid fetch options. Use extra_body or instances with names from 'asg status'."
        )
    else:
        assert error.message == "Invalid fetch request"
    assert valid == SearchRequest(keywords=("ok",))


@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_option_frame_limit_counts_utf8_bytes_before_newline(delta: int) -> None:
    assert _MAX_REQUEST_FRAME_BYTES == 1 << 20
    assert _MAX_RESPONSE_FRAME_BYTES == 8 << 20
    wrapper = b'{"type":"search","question":"q","providers":{"p":[{"extra_body":{"field":""}}]}}'
    size = (1 << 20) + delta
    count, padding = divmod(size - len(wrapper), 3)
    entry = SearchEntry(extra_body={"field": "文" * count + "x" * padding})
    request = SearchRequest(question="q", providers={"p": (entry,)})
    frame = encode_request(request)
    assert len(frame) == size + 1 and frame.endswith(b"\n")
    too_large = ErrorResponse(ErrorCode.BAD_REQUEST, "Request frame is too large")
    assert decode_request_frame(frame) == (request if delta <= 0 else too_large)
    decoder = NDJSONDecoder()
    assert decoder.feed(frame[:64]) == []
    decoded = decoder.feed(frame[64:-1])
    decoded += decoder.feed(frame[-1:] + b'not-json\n{"type":"shutdown"}\n')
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


def test_selector_frames_split_mid_character_and_recover_after_oversized_line() -> None:
    requests = [
        SearchRequest(keywords=("文",), providers={"exa": (SearchEntry(),)}),
        SearchRequest(question="find", providers={"openai_main": (SearchEntry("deep"),)}),
        SearchRequest(keywords=("papers",), providers={"arxiv": (SearchEntry(),)}),
    ]
    wire = b"".join(encode_request(request) for request in requests)
    split = wire.index("文".encode()) + 1
    decoder = NDJSONDecoder()
    assert decoder.feed(wire[:split]) == []
    oversized = b"x" * (_MAX_REQUEST_FRAME_BYTES + 1)
    assert decoder.feed(wire[split:] + oversized + b'\n{"type":"shutdown"}\n') == [
        *requests,
        ErrorResponse(ErrorCode.BAD_REQUEST, "Request frame is too large"),
        ShutdownRequest(),
    ]


@pytest.mark.parametrize(
    "frame",
    [
        rb'{"type":"search","question":"one","qu\u0065stion":"two"}',
        rb'{"type":"search","question":"x","providers":{"p":[{}],"\u0070":[{}]}}',
        rb'{"type":"search","question":"x","providers":'
        rb'{"p":[{"instance":"one","instance":"two"}]}}',
        rb'{"type":"fetch","url":"x","focus":null,"options":{"p":{},"p":{}}}',
    ],
)
def test_duplicate_request_key_is_bad_request(frame: bytes) -> None:
    assert NDJSONDecoder().feed(frame + b'\n{"type":"search","question":"ok"}\n') == [
        ErrorResponse(ErrorCode.BAD_REQUEST, "Request must be valid UTF-8 JSON"),
        SearchRequest(question="ok"),
    ]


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
    prefix = b'{"type":"search","question":"x","providers":{"p":[{"extra_body":'
    frame = prefix + document + b"}]}}"
    decoder = NDJSONDecoder()
    assert decoder.feed(frame + b'\n{"type":"shutdown"}\n') == [
        ErrorResponse(ErrorCode.BAD_REQUEST, "Request must be valid UTF-8 JSON"),
        ShutdownRequest(),
    ]


def test_instance_frames_recover_after_removed_selectors_and_oversize() -> None:
    old = b'{"type":"search","question":"q","providers":{"p":[{"interface":"web"}]}}\n'
    oversized = b'{"type":"search","question":"' + "文".encode() * 350_000 + b'"}\n'
    valid = '{"type":"search","question":"文","providers":{"p":[{"instance":"deep"}]}}\n'.encode()
    split = valid.index("文".encode()) + 1
    decoder = NDJSONDecoder()
    removed, too_large = decoder.feed(old + oversized + valid[:split])
    assert isinstance(removed, ErrorResponse)
    assert removed.error is ErrorCode.BAD_REQUEST
    assert "instance" in removed.message
    assert too_large == ErrorResponse(ErrorCode.BAD_REQUEST, "Request frame is too large")
    (request,) = decoder.feed(valid[split:])
    assert isinstance(request, SearchRequest)
    assert encode_request(request) == valid


@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_response_limit_counts_utf8_bytes_before_newline(delta: int) -> None:
    prefix = b'{"ok":true,"text":"'
    suffix = b'"}'
    count, padding = divmod((8 << 20) + delta - len(prefix + suffix), 3)
    value = "文" * count + "x" * padding
    frame = prefix + value.encode() + suffix + b"\n"
    if delta > 0:
        with pytest.raises(ProtocolFailure, match="too large") as caught:
            parse_response_frame(frame)
        assert caught.value.code is ErrorCode.PROTOCOL_ERROR
    else:
        assert parse_response_frame(frame) == SuccessResponse(value)
