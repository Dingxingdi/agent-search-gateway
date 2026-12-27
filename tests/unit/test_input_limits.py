"""Tests for the gateway's outbound input byte budget."""

import asyncio
import json
import logging
import time
from collections.abc import Callable, Sequence
from pathlib import Path

import httpx
import pytest

from agent_search_gateway import input_limits
from agent_search_gateway.contracts.execution import ChatMessage
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.requests import FetchOverrides, SearchEntry, SearchRequest
from agent_search_gateway.credentials.rate_limit import SelectionBudget
from agent_search_gateway.errors import ExecutionFailure
from agent_search_gateway.fetch.options import FetchPreflight
from agent_search_gateway.llm import prompts
from agent_search_gateway.llm.stages import llm_search_markdown
from agent_search_gateway.observability import KeyValueFormatter, SecretRedactor
from agent_search_gateway.runtime.assembly import Runtime
from agent_search_gateway.search.plan import LLMCall, prepare_plan
from agent_search_gateway.url_normalization import normalize_url
from tests.support.academic_diagnostics import event_fields
from tests.support.http import llm_text_response
from tests.support.mixed_llm import ENDPOINTS, mixed_runtime, mixed_toml, wire_bytes

MARKER = "[... truncated ...]"


def test_truncate_utf8_preserves_head_tail_and_counts_marker() -> None:
    body = "HEAD" + "abcdefgh" * 20 + "MIDDLE" + "xyz" * 20 + "TAIL"
    cap = len(MARKER.encode()) + 20
    result = input_limits.truncate_utf8_head_tail(body, cap)
    assert result.text == body[:16] + MARKER + body[-4:]
    assert result.text.count(MARKER) == 1
    assert "MIDDLE" not in result.text
    assert result.original_bytes == len(body.encode())
    assert result.sent_bytes == len(result.text.encode()) == cap
    assert result.truncated


def _encode(messages: Sequence[ChatMessage]) -> bytes:
    return json.dumps([dict(message) for message in messages], ensure_ascii=False).encode()


@pytest.mark.parametrize("multibody", [False, True])
def test_near_limit_json_keeps_the_available_context(multibody: bool) -> None:
    def encode(messages: Sequence[ChatMessage]) -> bytes:
        envelope = {"model": "m", "messages": [dict(message) for message in messages]}
        return httpx.Request("POST", "https://example.test/chat", json=envelope).content

    cap = 131072
    messages: list[ChatMessage] = [input_limits.TruncatableMessage("prefix", "\n", "suffix")]
    if multibody:
        messages.append(input_limits.TruncatableMessage("第二", "头😀" + "\\\n猫" * 4000 + "尾"))
    padding = cap + 1 - len(encode(messages))
    messages[0] = input_limits.TruncatableMessage("prefix", "\n" + "x" * padding, "suffix")
    result = input_limits.fit_messages_to_budget(messages, max_bytes=cap, encode=encode)

    assert result.original_bytes == cap + 1
    assert cap - 32 <= len(result.content) <= cap
    actual = json.loads(result.content)["messages"]
    assert actual[0]["content"].startswith("prefix\n") and actual[0]["content"].endswith("suffix")
    assert MARKER in actual[0]["content"]
    if multibody:
        assert actual[1]["content"].startswith("第二头😀") and actual[1]["content"].endswith("尾")


@pytest.mark.parametrize("structured", [True, False])
def test_key_and_identity_tokens_are_masked_in_the_record_and_output(structured: bool) -> None:
    from logging.handlers import BufferingHandler

    from agent_search_gateway import observability
    from tests.support.logging import structured_test_logger

    fields = dict.fromkeys(("KEY", "Id-Token", "Session_Token"), "FIXTURE_ONLY")
    if structured:
        body = json.dumps({"nested": [fields], "keyboard": "VISIBLE"})
    else:
        body = " ".join(f"{name} = {value}" for name, value in fields.items()) + " keyboard=VISIBLE"
    logger, stream = structured_test_logger("tests.preview.identity")
    capture = BufferingHandler(10)
    logger.addHandler(capture)
    observability.log_upstream_body_preview(
        logger,
        provider="p",
        stage="s",
        endpoint=None,
        attempt=1,
        transport="http",
        response_body=body.encode(),
    )
    (record,) = capture.buffer
    for observed in (repr(record.__dict__), stream.getvalue()):
        assert "FIXTURE_ONLY" not in observed
        assert "VISIBLE" in observed


@pytest.mark.parametrize("authority", ["//", r"\/\/", "%2F%2F"])
def test_network_path_urls_in_html_remain_safe_in_the_record_and_output(authority: str) -> None:
    from logging.handlers import BufferingHandler

    from agent_search_gateway import observability
    from tests.support.logging import structured_test_logger

    logger, stream = structured_test_logger("tests.preview.network_path")
    capture = BufferingHandler(10)
    logger.addHandler(capture)
    private = "FIXTURE_ONLY"
    url = f"{authority}sample:{private}@example.test/public?q={private}#{private}"
    html = f'VISIBLE_HEAD <a href="{url}">link</a> VISIBLE_TAIL'
    observability.log_upstream_body_preview(
        logger,
        provider="p",
        stage="s",
        endpoint=None,
        attempt=1,
        transport="http",
        response_body=json.dumps({"html": html}).encode(),
    )
    (record,) = capture.buffer
    for observed in (repr(record.__dict__), stream.getvalue()):
        assert "FIXTURE_ONLY" not in observed
        assert all(word in observed for word in ("VISIBLE_HEAD", ">link</a>", "VISIBLE_TAIL"))
        if authority == "//":
            assert "example.test/public" in observed


def test_network_path_projection_masks_credentials_across_the_input_cut() -> None:
    from agent_search_gateway import observability
    from tests.support.logging import structured_test_logger

    logger, stream = structured_test_logger("tests.preview.network_path_cut")
    url = "//example.test/page?FIXTURE_ONLY" + "OMITTED" * 100 + "#FIXTURE_ONLY"
    message = input_limits.TruncatableMessage("", f"VISIBLE {url} END")
    ready = input_limits.fit_messages_to_budget(
        [message],
        max_bytes=100,
        encode=lambda messages: messages[0]["content"].encode(),
        preview_projector=observability.make_input_preview_projector(logger),
    )
    assert ready.input_truncated and b"FIXTURE_ONLY" in ready.content
    observability.log_upstream_body_preview(
        logger,
        provider="p",
        stage="s",
        endpoint=None,
        attempt=1,
        transport="http",
        prepared_body=ready,
    )
    line = stream.getvalue()
    assert "FIXTURE_ONLY" not in line and "OMITTED" not in line
    assert all(word in line for word in ("VISIBLE", "END", input_limits.TRUNCATION_MARKER))


def test_utf8_boundaries_and_preexisting_marker() -> None:
    body = "汉😀𠮷e\u0301\n\\" * 4 + MARKER
    size = len(body.encode())
    for cap in (size, size + 1):
        unchanged = input_limits.truncate_utf8_head_tail(body, cap)
        assert unchanged.text == body
        assert unchanged.sent_bytes == unchanged.original_bytes == size
        assert not unchanged.truncated
    for cap in (size - 1, len(MARKER) + 6, len(MARKER)):
        retained = cap - len(MARKER)
        raw = body.encode()
        head = raw[: retained * 4 // 5].decode(errors="ignore")
        tail = raw[size - (retained - retained * 4 // 5) :].decode(errors="ignore")
        result = input_limits.truncate_utf8_head_tail(body, cap)
        assert result.text == head + MARKER + tail
        assert result.sent_bytes == len(result.text.encode()) <= cap
        assert result.truncated


@pytest.mark.parametrize(
    "body,cap",
    [("SENSITIVE" * 10, 3), ("SENSITIVE\ud800", 100)],
    ids=["marker-too-large", "invalid-utf8"],
)
def test_text_errors_are_safe(body: str, cap: int) -> None:
    with pytest.raises(input_limits.InputBudgetUnfit) as exc:
        input_limits.truncate_utf8_head_tail(body, cap)
    assert "SENSITIVE" not in repr(exc.value)
    assert exc.value.__context__ is None


def test_mapping_only_exposes_user_role_and_rendered_content() -> None:
    message = input_limits.TruncatableMessage("question: ", "private body", " end")
    assert message == {"role": "user", "content": "question: private body end"}
    assert list(message) == ["role", "content"]
    with pytest.raises(KeyError):
        message["body"]


def test_exact_fit_reuses_original_encoded_bytes_once() -> None:
    messages = [{"role": "tool", "content": MARKER, "name": "adapter"}]
    original = _encode(messages)
    seen = []

    def encode(candidate: Sequence[ChatMessage]) -> bytes:
        seen.append(candidate)
        return original

    result = input_limits.fit_messages_to_budget(messages, max_bytes=len(original), encode=encode)
    assert seen == [messages]
    assert result.content is original
    assert result.original_bytes == len(original)
    assert not result.input_truncated
    assert result.preview_body is None


@pytest.mark.parametrize(
    "short,keep_short",
    [("", True), ('"\\', True), ("e" * len(MARKER), True), ("\0" * 6, False)],
    ids=["empty", "cheaper-original", "equal-cost-original", "cheaper-marker"],
)
def test_minimum_uses_real_encoded_cost(short: str, keep_short: bool) -> None:
    short_body = input_limits.TruncatableMessage("a", short, "z")
    long_body = input_limits.TruncatableMessage("b", "long" * 99)
    messages = (short_body, long_body)
    short_minimum = short if keep_short else MARKER
    minimum = _encode(
        [
            {"role": "user", "content": "a" + short_minimum + "z"},
            {"role": "user", "content": "b" + MARKER},
        ]
    )
    result = input_limits.fit_messages_to_budget(messages, max_bytes=len(minimum), encode=_encode)
    assert result.content == minimum
    assert result.original_bytes == len(_encode(messages))
    assert result.input_truncated
    with pytest.raises(input_limits.InputBudgetUnfit):
        input_limits.fit_messages_to_budget(messages, max_bytes=len(minimum) - 1, encode=_encode)


@pytest.mark.parametrize("transport", ["http", "agent_cli"])
@pytest.mark.parametrize("structured", [False, True])
def test_projector_masks_original_ranges_across_real_encoding_cuts(
    transport: str,
    structured: bool,
) -> None:
    from agent_search_gateway import observability
    from agent_search_gateway.providers.agent.antigravity_cli import _prepare_prompt
    from tests.support.logging import structured_test_logger

    def encode(messages: Sequence[ChatMessage]) -> bytes:
        if transport == "http":
            envelope = {"model": "m", "messages": [dict(m) for m in messages]}
            return httpx.Request("POST", "https://example.test/chat", json=envelope).content
        return "\n\n".join(f"[{m['role'].upper()}]\n{m['content']}" for m in messages).encode()

    sample = "PRIVATE_HEAD_" + "a" * 12 + "_PRIVATE_TAIL"
    start = "VISIBLE " + MARKER
    if structured:
        start += r' {"\u0061pi_key":"'
        body = start + "PRIVATE_HEAD_" * 80 + "_PRIVATE_TAIL" * 15 + '","safe":"TAIL"}'
    else:
        body = start + "x" * (180 - len(start)) + sample + "x" * 600 + sample + "y" * 30 + "TAIL"

    def messages(text: str) -> tuple[ChatMessage, ...]:
        return (
            {"role": "system", "content": "KEEP SYSTEM"},
            input_limits.TruncatableMessage("prefix ", text, " suffix"),
        )

    # Account for HTTP JSON escaping of embedded JSON punctuation before selecting both cuts.
    cap = len(encode(messages(MARKER))) + (320 if structured else 250)
    wire = input_limits.fit_messages_to_budget(messages(body), max_bytes=cap, encode=encode)
    assert b"PRIVATE_" in wire.content and wire.input_truncated
    if transport == "agent_cli":
        assert _prepare_prompt(messages(body), cap).content == wire.content
    logger, stream = structured_test_logger(
        "tests.preview.fit", secrets=[] if structured else [observability.SecretValue(sample)]
    )
    result = input_limits.fit_messages_to_budget(
        messages(body),
        max_bytes=cap,
        encode=encode,
        preview_projector=observability.make_input_preview_projector(logger),
    )
    assert result.preview_body and result.preview_body.content
    assert b"PRIVATE_" not in result.preview_body.content
    assert result.content == wire.content and result.original_bytes == wire.original_bytes
    observability.log_upstream_body_preview(
        logger,
        provider="p",
        stage="s",
        endpoint=None,
        attempt=1,
        transport=transport,
        prepared_body=result,
    )
    line = stream.getvalue()
    assert "PRIVATE_" not in line
    assert all(word in line for word in ("prefix", "VISIBLE", "TAIL", "suffix", "KEEP SYSTEM"))
    assert result.preview_body.content.count(MARKER.encode()) == 2
    assert MARKER in line
    assert "request_input_truncated=true" in line and "request_preview_truncated=false" in line


def test_projection_masks_a_credential_introduced_in_the_protected_prefix() -> None:
    from agent_search_gateway import observability
    from tests.support.logging import structured_test_logger

    logger, stream = structured_test_logger("tests.preview.prefix")
    raw = "PRIVATE_FRAGMENT" * 70
    message = input_limits.TruncatableMessage("VISIBLE Bearer ", raw, "\nTAIL")
    result = input_limits.fit_messages_to_budget(
        [message],
        max_bytes=230,
        encode=_encode,
        preview_projector=observability.make_input_preview_projector(logger),
    )
    assert result.input_truncated and result.preview_body and result.preview_body.content
    assert b"PRIVATE" not in result.preview_body.content
    observability.log_upstream_body_preview(
        logger,
        provider="p",
        stage="s",
        attempt=1,
        transport="http",
        endpoint=None,
        prepared_body=result,
    )
    assert "PRIVATE" not in stream.getvalue() and "VISIBLE" in stream.getvalue()


def test_only_marked_bodies_share_capacity_with_bounded_encodes() -> None:
    first = "头😀" + "a" * (2 * 1024 * 1024) + "尾𠮷"
    second = "start" + "\\\n" * (512 * 1024) + "end"
    plain = {"role": "user", "content": "Page content:\nprotected", "name": "external"}
    messages = (
        plain,
        input_limits.TruncatableMessage("p", first, "s"),
        input_limits.TruncatableMessage("", second),
    )
    calls = 0

    def encode(candidate: Sequence[ChatMessage]) -> bytes:
        nonlocal calls
        calls += 1
        return _encode(candidate)

    cap = 128 * 1024
    result = input_limits.fit_messages_to_budget(messages, max_bytes=cap, encode=encode)
    assert len(result.content) <= cap
    assert result.input_truncated
    assert result.original_bytes == len(_encode(messages))
    assert calls <= len(messages) + cap.bit_length() + 2
    actual = json.loads(result.content)
    assert actual[0] == plain
    assert actual[1]["content"].startswith("p头😀")
    assert actual[1]["content"].endswith("尾𠮷s")
    assert actual[2]["content"].startswith("start")
    assert actual[2]["content"].endswith("end")
    assert all(row["content"].count(MARKER) == 1 for row in actual[1:])


def test_protected_only_overflow_and_encoder_errors_are_safe() -> None:
    messages = [{"role": "user", "content": "SENSITIVE " * 10}]
    with pytest.raises(input_limits.InputBudgetUnfit) as exc:
        input_limits.fit_messages_to_budget(messages, max_bytes=60, encode=_encode)
    assert "SENSITIVE" not in repr(exc.value)

    def bad_encode(_: Sequence[ChatMessage]) -> bytes:
        raise ValueError("SENSITIVE")

    with pytest.raises(input_limits.InputBudgetUnfit) as exc:
        input_limits.fit_messages_to_budget(messages, max_bytes=1000, encode=bad_encode)
    assert "SENSITIVE" not in repr(exc.value)
    assert exc.value.__context__ is None


def test_preview_uses_selected_original_unicode_ranges() -> None:
    body = "甲😀" + MARKER + "a" * 200 + "SECRET_MIDDLE" + "b" * 200 + "尾𠮷"
    messages = (
        {"role": "system", "content": "protected"},
        input_limits.TruncatableMessage("prefix", body, "suffix"),
    )
    cap = 220
    transport = input_limits.fit_messages_to_budget(messages, max_bytes=cap, encode=_encode)
    observed: list[input_limits.BodySelection] = []

    def project(
        original: Sequence[ChatMessage],
        candidate: Sequence[ChatMessage],
        selections: tuple[input_limits.BodySelection, ...],
    ) -> Sequence[ChatMessage]:
        assert original == messages
        assert _encode(candidate) == transport.content
        (selection,) = selections
        observed.append(selection)
        assert selection.message_index == 1
        assert selection.head_end > len("甲😀" + MARKER)
        assert selection.tail_start < len(body) - 1
        assert candidate[1]["content"] == (
            "prefix" + body[: selection.head_end] + MARKER + body[selection.tail_start :] + "suffix"
        )
        return [{"role": "user", "content": "preview only"}]

    result = input_limits.fit_messages_to_budget(
        messages, max_bytes=cap, encode=_encode, preview_projector=project
    )
    assert len(observed) == 1
    assert result.content == transport.content
    assert result.original_bytes == transport.original_bytes
    assert result.input_truncated
    assert result.preview_body == input_limits.PreparedPreview(
        _encode([{"role": "user", "content": "preview only"}])
    )
    for sensitive in ("prefix", "preview only", "SECRET_MIDDLE"):
        assert sensitive not in repr(result)
    assert b"SECRET_MIDDLE" not in result.content


@pytest.mark.parametrize(
    "outcome", ["none", "project_error", "encode_error", "cancelled", "encode_cancelled"]
)
def test_preview_failure_is_isolated(outcome: str) -> None:
    messages = [{"role": "user", "content": "transport"}]

    def project(
        original: Sequence[ChatMessage],
        candidate: Sequence[ChatMessage],
        selections: tuple[input_limits.BodySelection, ...],
    ) -> Sequence[ChatMessage] | None:
        assert original == candidate == messages
        assert not selections
        if outcome == "cancelled":
            raise asyncio.CancelledError
        if outcome == "project_error":
            raise ValueError("private projector detail")
        if outcome == "encode_cancelled":
            return [{"role": "user", "content": "cancel preview encode"}]
        if outcome == "encode_error":
            return [{"role": "user", "content": "\ud800"}]
        return None

    def encode(candidate: Sequence[ChatMessage]) -> bytes:
        if candidate[0]["content"] == "cancel preview encode":
            raise asyncio.CancelledError
        return _encode(candidate)

    if outcome in {"cancelled", "encode_cancelled"}:
        with pytest.raises(asyncio.CancelledError):
            input_limits.fit_messages_to_budget(
                messages, max_bytes=200, encode=encode, preview_projector=project
            )
        return
    result = input_limits.fit_messages_to_budget(
        messages, max_bytes=200, encode=encode, preview_projector=project
    )
    assert result.preview_body == input_limits.PreparedPreview(None)
    assert result.content == _encode(messages)
    assert result.original_bytes == len(result.content)
    assert not result.input_truncated


_FOCUS = "  focus\n\nPage content:\nkeep the entire instruction  "


def _focus_messages(body: str) -> tuple[ChatMessage, ...]:
    return prompts.focus_summary_messages(body, _FOCUS)


@pytest.mark.parametrize(
    "build,prefix,system",
    [
        (
            prompts.judge_messages,
            "Candidate content:\n",
            "Decide whether the supplied text is usable main-body content for the target "
            "web page. Return JSON with boolean field ok and optional short string field reason.",
        ),
        (
            prompts.safety_messages,
            "Final content:\n",
            "Decide whether the supplied final page content is safe to return. "
            "Return JSON with boolean field ok and optional short string field reason.",
        ),
        (
            prompts.content_clean_messages,
            "",
            "Return only the cleaned, readable main content from the supplied raw page text.",
        ),
        (
            _focus_messages,
            "Focus: " + _FOCUS.strip() + "\n\nPage content:\n",
            "Summarize only the supplied page content, emphasizing the requested focus.",
        ),
        (
            prompts.llm_search_messages,
            "",
            "Find relevant web results. Return only repeated blocks in this exact "
            "restricted format:\n## Result\nURL: https://example.com/page\n"
            "Abstract: concise non-empty summary\n"
            "Do not use Markdown links or other result formats.",
        ),
    ],
    ids=["judge", "safety", "clean", "focus", "search"],
)
def test_builders_protect_explicit_segments_and_preserve_wire_text(
    build: Callable[[str], tuple[ChatMessage, ...]], prefix: str, system: str
) -> None:
    body = "  A\n" + "Focus:\n\nPage content:\nCandidate content:\nFinal content:\n" * 9 + "Z  "
    messages = build(body)
    system_message = {"role": "system", "content": system}
    assert [dict(message) for message in messages] == [
        system_message,
        {"role": "user", "content": prefix + body},
    ]
    minimum = _encode([system_message, {"role": "user", "content": prefix + MARKER}])
    result = input_limits.fit_messages_to_budget(messages, max_bytes=len(minimum), encode=_encode)
    assert result.content == minimum
    assert result.input_truncated
    with pytest.raises(input_limits.InputBudgetUnfit):
        input_limits.fit_messages_to_budget(messages, max_bytes=len(minimum) - 1, encode=_encode)


async def test_search_model_cost_is_protected_before_reserving_a_credential() -> None:
    from agent_search_gateway.concurrency import CapacityGate
    from agent_search_gateway.credentials.pool import CredentialMember
    from agent_search_gateway.credentials.retry import RetryPolicy
    from agent_search_gateway.observability import SecretValue
    from agent_search_gateway.providers.http import HttpExecutor
    from agent_search_gateway.providers.llm.openai_chat import OpenAIChatCompletionsClient
    from agent_search_gateway.runtime.bindings import BoundInstance
    from tests.support.instance_config import declare
    from tests.support.llm_stages import single_pair_client

    model = 'new/中"'
    messages = prompts.llm_search_messages("x" * 64)
    minimum = {
        "model": model,
        "messages": [dict(messages[0]), {"role": "user", "content": MARKER}],
    }
    expected = json.dumps(minimum, ensure_ascii=False, separators=(",", ":")).encode()
    attempts: list[bytes] = []

    def respond(request: httpx.Request) -> httpx.Response:
        attempts.append(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    (main,) = declare(
        {
            "providers": {
                "main": {
                    "type": "llm",
                    "instances": [
                        {
                            "interface": "web",
                            "protocol": "openai",
                            "endpoint": "chat_completions",
                            "name": "default",
                            "enabled": True,
                            "model": "m",
                        },
                        {
                            "interface": "web",
                            "protocol": "openai",
                            "endpoint": "chat_completions",
                            "name": "exact",
                            "enabled": True,
                            "model": model,
                        },
                        {
                            "interface": "web",
                            "protocol": "openai",
                            "endpoint": "chat_completions",
                            "name": "oversized",
                            "enabled": True,
                            "model": model + "x",
                        },
                    ],
                }
            }
        }
    )
    gate = CapacityGate(1)
    policy = RetryPolicy(1, 0, 0, 1)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = OpenAIChatCompletionsClient(
            name="main",
            api_url="https://service.test",
            secret=SecretValue("fixture"),
            executor=HttpExecutor(http, policy, provider_name="main"),
            retry_policy=policy,
            request_body_bytes=len(expected),
        )
        provider = single_pair_client("main", [CredentialMember(client, gate)])
        view = {item.key: BoundInstance(item, provider) for item in main.instances}
        request = SearchRequest(
            question="x" * 64, providers={"main": (SearchEntry("oversized"), SearchEntry("exact"))}
        )
        oversized, exact = prepare_plan(request, view).calls
        assert isinstance(oversized, LLMCall) and isinstance(exact, LLMCall)
        assert oversized.invocation.model == model + "x" and exact.invocation.model == model
        with pytest.raises(ExecutionFailure) as failure:
            await provider.complete_text(oversized.invocation, messages)
        assert failure.value.reason == "input_budget_unfit"
        assert not attempts and gate.max_observed_in_use == 0
        assert await provider.complete_text(exact.invocation, messages) == "ok"
    assert attempts == [expected]
    assert gate.in_use == 0


# A 120-byte body leaves 80 leading and 20 trailing bytes when the 19-byte marker
# replaces its 20-byte middle. JSON must also escape the quote, backslash and newline.
_HEAD = 'PRIVATE_中文😀"\\\n' + "h" * 59
_TAIL = "t" * 13 + "尾🙂"
_QUESTION = _HEAD + "x" * 20 + _TAIL
_TOPIC = '保留 "focus" 🙂'
_URL = normalize_url("https://example.test/中文😀?q=PRIVATE_%22%5C")
_READER = InstanceKey("mixed", "reader")


async def _invoke_mixed(
    runtime: Runtime, route: str, model: str, override: dict[str, object] | None
) -> None:
    if route == "search":
        request = SearchRequest(
            question=_QUESTION, providers={"mixed": (SearchEntry(model, override),)}
        )
        [call] = prepare_plan(request, runtime.bindings.search_view).require_calls()
        assert isinstance(call, LLMCall)
        await llm_search_markdown(
            call.client,
            call.invocation,
            call.question,
            call.interface,
            logger=logging.getLogger(__name__),
            monotonic=time.monotonic,
        )
    elif route == "fetch":
        view = runtime.bindings.fetch_view
        options = {"mixed": FetchOverrides(extra_body=override)} if override else {}
        prepared = FetchPreflight(view).prepare_fetch_options(options, url=_URL)
        reader = view[_READER].fetch_provider()
        ticket = await reader.try_reserve_fetch()
        assert ticket is not None
        await reader.fetch_reserved(
            _URL, ticket, SelectionBudget(1), effective_options=prepared[_READER]
        )
    else:
        assert route == "processing" and override is None
        await runtime.fetch_orchestrator._stages.focus_summary(_QUESTION, _TOPIC)


@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize(
    ("route", "with_override"),
    [("search", False), ("search", True), ("fetch", False), ("fetch", True), ("processing", False)],
)
@pytest.mark.parametrize("boundary", ["exact", "one-short", "protected"])
async def test_mixed_endpoint_budget_matches_wire_bytes(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    endpoint: str,
    route: str,
    with_override: bool,
    boundary: str,
) -> None:
    caplog.set_level(logging.DEBUG, logger="agent_search_gateway.providers.http")
    monkeypatch.setattr(caplog.handler, "formatter", KeyValueFormatter(SecretRedactor([])))
    model = {"search": f"web-{endpoint}", "fetch": "reader", "processing": "processor"}[route]
    override: dict[str, object] | None = {"vendor": 'PRIVATE_选项"\\'} if with_override else None

    def reference(body: str) -> bytes:
        if route == "search":
            messages = prompts.llm_search_messages(body)
        elif route == "fetch":
            messages = prompts.fetch_content_messages(body)
        else:
            messages = prompts.focus_summary_messages(body, _TOPIC)
        return wire_bytes(endpoint, model, messages, **(override or {}))

    original = reference(_URL if route == "fetch" else _QUESTION)
    limit = len(original)
    if boundary == "one-short":
        limit -= 1
    elif boundary == "protected":
        limit = len(reference("")) - 1
    toml = mixed_toml(fetch=endpoint, processing=endpoint)
    toml += f"\n[input_limits]\nllm_request_body_bytes = {limit}\n"

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.host == "a.test":
            raise httpx.ConnectError("offline")
        return llm_text_response(request, "## Content\nok")

    async with mixed_runtime(tmp_path, toml, respond) as (runtime, calls):
        # A generated Fetch URL is wholly protected, even one byte over budget.
        if boundary == "protected" or (route == "fetch" and boundary == "one-short"):
            with pytest.raises(ExecutionFailure) as caught:
                await _invoke_mixed(runtime, route, model, override)
            assert caught.value.reason == "input_budget_unfit"
            assert not calls
            reader = runtime.bindings.fetch_view[_READER].fetch_provider()
            first = await reader.try_reserve_fetch()
            second = await reader.try_reserve_fetch()
            assert first is not None and second is not None
            await first.release()
            await second.release()
            return

        await _invoke_mixed(runtime, route, model, override)
    expected = original if boundary == "exact" else reference(_HEAD + MARKER + _TAIL)
    assert len(expected) == limit
    assert [call.member for call in calls] == ["A", "B"]
    for call in calls:
        assert call.path == ENDPOINTS[endpoint][1]
        assert call.content == expected
    previews = event_fields(caplog.records, "upstream_body_preview")
    assert len(previews) == 2
    for preview in previews:
        assert preview["request_body_original_bytes"] == len(original)
        assert preview["request_body_sent_bytes"] == limit
        assert preview["request_input_truncated"] is (boundary == "one-short")
        if with_override or endpoint == "messages":
            assert preview["request_body_preview"] is None
            assert preview["response_body_preview"] is None
        else:
            assert "中文😀" in str(preview["request_body_preview"])
            if route == "fetch":
                assert "PRIVATE_" not in str(preview["request_body_preview"])
