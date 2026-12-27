import asyncio
import json
import logging
import time
from collections.abc import Sequence
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from agent_search_gateway.contracts.execution import ChatMessage, LLMInvocation
from agent_search_gateway.contracts.results import StageDecision
from agent_search_gateway.errors import ErrorCode, ExecutionFailure
from agent_search_gateway.fetch.processing import ProcessingScheduler
from agent_search_gateway.llm.prompts import focus_summary_messages, judge_messages
from agent_search_gateway.llm.stages import LLMStages, llm_search_markdown
from tests.support.fakes import FakeLLMClient
from tests.support.http import llm_text_response
from tests.support.llm_stages import make_llm_stages, pooled_test_llm, processing_pool
from tests.support.logging import structured_test_logger
from tests.support.mixed_llm import mixed_instance, mixed_runtime, mixed_toml, wire_bytes


def test_paper_search_prompt_uses_ordered_paper_fields() -> None:
    from agent_search_gateway.llm.prompts import llm_paper_search_messages

    system, user = llm_paper_search_messages("  USER_PAPER_PROMPT_SENTINEL  ")
    assert user["content"] == "  USER_PAPER_PROMPT_SENTINEL  "
    assert "## Result" not in system["content"]
    lines = system["content"].splitlines()[-16:]
    assert [line.partition(":")[0] for line in lines] == [
        "## Paper",
        "Title",
        "Authors",
        "Abstract",
        "DOI",
        "arXiv",
        "Published",
        "Updated",
        "URL",
        "PDF",
        "Venue",
        "Topics",
        "Citations",
        "Open Access",
        "OA Status",
        "License",
    ]


class _CancelledTextClient(FakeLLMClient):
    async def complete_text(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
    ) -> str:
        raise asyncio.CancelledError


async def test_llm_stages_use_resolved_invocations_and_validate_outputs() -> None:
    judge_invocation = LLMInvocation("judge", "judge-model", {"stage": "judge"})
    safety_invocation = LLMInvocation("safety", "safety-model", {"stage": "safety"})
    clean_invocation = LLMInvocation("clean", "clean-model", {"stage": "clean"})
    focus_invocation = LLMInvocation("focus", "focus-model", {"stage": "focus"})
    search_invocation = LLMInvocation("search", "search-model", {"stage": "search"})

    judge_client = FakeLLMClient("judge", json_result={"ok": True})
    safety_client = FakeLLMClient("safety", json_result={"ok": False, "reason": "unsafe"})
    clean_client = FakeLLMClient("clean", text_result="  cleaned content  ")
    focus_client = FakeLLMClient("focus", text_result="  focused summary  ")
    search_client = FakeLLMClient(
        "search",
        text_result="## Result\nURL: https://example.com\nAbstract: result",
    )
    stages = make_llm_stages(
        {
            "judge": judge_client,
            "safety": safety_client,
            "clean": clean_client,
            "focus": focus_client,
        },
        judge=judge_invocation,
        safety=safety_invocation,
        content_clean=clean_invocation,
        focus_summary=focus_invocation,
    )

    assert await stages.safety("final content") == StageDecision(False, "unsafe")
    assert await stages.content_clean("raw content") == "cleaned content"
    assert await stages.focus_summary("final content", "  pricing details  ") == "focused summary"
    markdown = await llm_search_markdown(
        search_client,
        search_invocation,
        "find docs",
        "web",
        logger=logging.getLogger(__name__),
        monotonic=time.monotonic,
    )
    assert markdown.startswith("## Result")

    assert safety_client.json_calls[0][0] == safety_invocation
    assert clean_client.text_calls[0][0] == clean_invocation
    assert focus_client.text_calls[0][0] == focus_invocation
    assert search_client.text_calls[0][0] == search_invocation

    focus_prompt = focus_client.text_calls[0][1][-1]["content"]
    assert "pricing details" in focus_prompt
    assert "final content" in focus_prompt
    [(_, messages)] = search_client.text_calls
    system, user = messages
    assert system["role"] == "system"
    assert user == {"role": "user", "content": "find docs"}
    search_prompt = system["content"]
    assert "## Paper" not in search_prompt
    assert "## Result" in search_prompt
    assert "URL:" in search_prompt
    assert "Abstract:" in search_prompt

    safety_client.json_result = {"ok": "yes"}
    with pytest.raises(ExecutionFailure) as safety_error:
        await stages.safety("content")
    assert safety_error.value.code is ErrorCode.LLM_STAGE_FAILED

    clean_client.text_result = "   "
    with pytest.raises(ExecutionFailure) as clean_error:
        await stages.content_clean("raw")
    assert clean_error.value.code is ErrorCode.LLM_STAGE_FAILED

    focus_client.text_result = ""
    with pytest.raises(ExecutionFailure) as focus_error:
        await stages.focus_summary("content", "topic")
    assert focus_error.value.code is ErrorCode.LLM_STAGE_FAILED

    search_client.text_result = "   "
    with pytest.raises(ExecutionFailure) as search_error:
        await llm_search_markdown(
            search_client,
            search_invocation,
            "find",
            "web",
            logger=logging.getLogger(__name__),
            monotonic=time.monotonic,
        )
    assert search_error.value.code is ErrorCode.LLM_STAGE_FAILED

    upstream_failure = ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "upstream")
    focus_client.failure = upstream_failure
    with pytest.raises(ExecutionFailure) as upstream:
        await stages.focus_summary("content", "topic")
    assert upstream.value is upstream_failure
    assert judge_client.text_calls == []


async def test_llm_stage_debug_events_are_semantic_and_payload_safe() -> None:
    logger, stream = structured_test_logger("tests.llm.semantic-events")
    judge = LLMInvocation("judge", "judge-model", {})
    safety = LLMInvocation("safety", "safety-model", {})
    clean = LLMInvocation("clean", "clean-model", {})
    focus = LLMInvocation("focus", "focus-model", {})
    search = LLMInvocation("search", "search-model", {})
    long_reason = "MODEL_DECISION_REASON_SENTINEL unsafe\nreason\t" + ("r" * 220)
    clients = {
        "judge": FakeLLMClient("judge", json_result={"ok": True, "reason": "useful"}),
        "safety": FakeLLMClient("safety", json_result={"ok": False, "reason": long_reason}),
        "clean": FakeLLMClient("clean", text_result="MODEL_CLEAN_BODY_SENTINEL"),
        "focus": FakeLLMClient("focus", text_result="MODEL_FOCUS_BODY_SENTINEL"),
        "search": FakeLLMClient("search", text_result="MODEL_SEARCH_BODY_SENTINEL"),
    }
    stages = make_llm_stages(
        clients,
        judge=judge,
        safety=safety,
        content_clean=clean,
        focus_summary=focus,
        logger=logger,
    )

    assert await stages.judge("PAGE_BODY_SENTINEL") == StageDecision(True, "useful")
    assert await stages.safety("FINAL_PAGE_SENTINEL") == StageDecision(False, long_reason)
    assert await stages.content_clean("RAW_PAGE_SENTINEL") == "MODEL_CLEAN_BODY_SENTINEL"
    assert (
        await stages.focus_summary(
            "FINAL_PAGE_SENTINEL",
            "FOCUS_BODY_SENTINEL",
        )
        == "MODEL_FOCUS_BODY_SENTINEL"
    )
    assert (
        await llm_search_markdown(
            clients["search"],
            search,
            "USER_PROMPT_SENTINEL",
            "web",
            logger=logger,
            monotonic=time.monotonic,
        )
        == "MODEL_SEARCH_BODY_SENTINEL"
    )

    logged = stream.getvalue()
    lines = logged.splitlines()
    for stage_name, provider, model in (
        ("judge", "judge", "judge-model"),
        ("safety", "safety", "safety-model"),
        ("content_clean", "clean", "clean-model"),
        ("focus_summary", "focus", "focus-model"),
        ("llm_search", "search", "search-model"),
    ):
        assert any(
            "event=llm_stage_started" in line
            and f"stage={stage_name}" in line
            and f"provider={provider}" in line
            and f"model={model}" in line
            and "input_chars=" in line
            for line in lines
        )
        assert any(
            "event=llm_stage_completed" in line
            and f"stage={stage_name}" in line
            and "elapsed_ms=" in line
            for line in lines
        )
    assert any(
        "stage=judge" in line and "ok=true" in line and "reason_present=true" in line
        for line in lines
    )
    safety_line = next(
        line for line in lines if "event=llm_stage_completed" in line and "stage=safety" in line
    )
    assert "ok=false" in safety_line
    assert "reason_present=true" in safety_line
    assert "MODEL_DECISION_REASON_SENTINEL" not in logged
    assert "reason=useful" not in logged
    assert any("stage=content_clean" in line and "output_chars=25" in line for line in lines)
    assert any("stage=focus_summary" in line and "focus_present=true" in line for line in lines)
    assert any("stage=llm_search" in line and "output_chars=26" in line for line in lines)

    for sentinel in (
        "PAGE_BODY_SENTINEL",
        "FINAL_PAGE_SENTINEL",
        "RAW_PAGE_SENTINEL",
        "FOCUS_BODY_SENTINEL",
        "USER_PROMPT_SENTINEL",
        "MODEL_CLEAN_BODY_SENTINEL",
        "MODEL_FOCUS_BODY_SENTINEL",
        "MODEL_SEARCH_BODY_SENTINEL",
    ):
        assert sentinel not in logged

    clients["search"].failure = ExecutionFailure(
        ErrorCode.ALL_PROVIDERS_FAILED,
        "MODEL_FAILURE_DETAIL_SENTINEL",
    )
    with pytest.raises(ExecutionFailure):
        await llm_search_markdown(
            clients["search"],
            search,
            "SECOND_PROMPT_SENTINEL",
            "web",
            logger=logger,
            monotonic=time.monotonic,
        )
    failure_log = stream.getvalue()
    assert "event=llm_stage_failed" in failure_log
    assert "stage=llm_search" in failure_log
    assert "error_type=ExecutionFailure" in failure_log
    assert "MODEL_FAILURE_DETAIL_SENTINEL" not in failure_log
    assert "SECOND_PROMPT_SENTINEL" not in failure_log


async def test_llm_stage_cancellation_is_logged_and_reraised_without_payload() -> None:
    logger, stream = structured_test_logger("tests.llm.cancelled")
    invocation = LLMInvocation("cancel", "cancel-model", {})
    stages = make_llm_stages(
        {"cancel": _CancelledTextClient("cancel")},
        judge=invocation,
        safety=invocation,
        content_clean=invocation,
        focus_summary=invocation,
        logger=logger,
    )

    with pytest.raises(asyncio.CancelledError):
        await stages.content_clean("CANCELLED_PAGE_SENTINEL")

    logged = stream.getvalue()
    assert "event=llm_stage_started" in logged
    assert "event=llm_stage_cancelled" in logged
    assert "stage=content_clean" in logged
    assert "CANCELLED_PAGE_SENTINEL" not in logged


async def test_llm_stage_failure_carries_safe_dependency_diagnostics() -> None:
    logger, stream = structured_test_logger("tests.llm.failure-diagnostics")
    invocation = LLMInvocation("openai", "stage-model", {})
    failure = ExecutionFailure(
        ErrorCode.LLM_STAGE_FAILED,
        "ARBITRARY_EXCEPTION_SENTINEL",
        diagnostics={
            "http_status": 429,
            "upstream_code": "rate_limit",
            "upstream_type": "rate_limit_error",
            "upstream_message": "Capacity exhausted",
            "category": "nonzero_exit",
            "provider": "WRONG_OWNER",
            "stage": "WRONG_STAGE",
            "model": "WRONG_MODEL",
            "answer": "ANSWER_SENTINEL",
        },
    )
    stages = make_llm_stages(
        {"openai": FakeLLMClient("openai", failure=failure)},
        judge=invocation,
        safety=invocation,
        content_clean=invocation,
        focus_summary=invocation,
        logger=logger,
    )

    with pytest.raises(ExecutionFailure) as caught:
        await stages.content_clean("PROMPT_SENTINEL")

    assert caught.value is failure
    logged = stream.getvalue()
    failed = [line for line in logged.splitlines() if "event=llm_stage_failed" in line]
    assert len(failed) == 1
    assert "http_status=429" in failed[0] and "upstream_code=rate_limit" in failed[0]
    assert "upstream_type=rate_limit_error" in failed[0]
    assert "upstream_message=" in failed[0] and "Capacity exhausted" in failed[0]
    assert "provider=openai" in failed[0] and "stage=content_clean" in failed[0]
    assert "model=stage-model" in failed[0] and "category=execution_failure" in failed[0]
    for sentinel in (
        "ARBITRARY_EXCEPTION_SENTINEL",
        "ANSWER_SENTINEL",
        "PROMPT_SENTINEL",
        "WRONG_",
    ):
        assert sentinel not in logged
    assert "event=provider_failed" not in logged


async def test_focus_builds_one_prompt_and_prepares_it_for_each_actual_invocation() -> None:
    first, second = LLMInvocation("first", "m1"), LLMInvocation("second", "m2")
    clients = {
        "first": pooled_test_llm(FakeLLMClient("first", text_result="   ")),
        "second": pooled_test_llm(FakeLLMClient("second", text_result="  summary  ")),
    }
    logger, stream = structured_test_logger("tests.fetch.focus-fallback")
    scheduler = ProcessingScheduler(
        public_pool=processing_pool(clients, ("processor", second)),
        stage_pools={"focus_summary": processing_pool(clients, ("processor", first))},
        request_timeout_seconds=1,
        logger=logger,
    )
    stages = LLMStages(fetch_scheduler=scheduler)
    with (
        patch(
            "agent_search_gateway.llm.stages.focus_summary_messages", wraps=focus_summary_messages
        ) as build,
        patch.object(
            clients["first"], "prepare_request", wraps=clients["first"].prepare_request
        ) as prep1,
        patch.object(
            clients["second"], "prepare_request", wraps=clients["second"].prepare_request
        ) as prep2,
    ):
        with pytest.raises(ExecutionFailure, match="focus must be non-empty"):
            await stages.focus_summary("BODY_SENTINEL", "   ")
        build.assert_not_called()
        assert stream.getvalue() == ""
        assert await stages.focus_summary("BODY_SENTINEL", "  topic  ") == "summary"
        build.assert_called_once_with("BODY_SENTINEL", "topic")
        prep1.assert_called_once()
        prep2.assert_called_once()
        assert prep1.call_args.args[0] == first and prep2.call_args.args[0] == second
        assert prep1.call_args.args[1] is prep2.call_args.args[1]
    logged = stream.getvalue()
    assert logged.count("focus_chars=5") == 2
    assert logged.count("event=llm_invocation_failed") == 1
    assert "failure_phase=validation" in logged and "output_chars=7" in logged
    assert "event=llm_stage_failed" not in logged and "SENTINEL" not in logged


@pytest.mark.parametrize("unexpected", [False, True], ids=["preflight", "validator-defect"])
async def test_immediate_stage_failure_is_logged_once_for_its_selected_invocation(
    unexpected: bool,
) -> None:
    invocation = LLMInvocation("selected", "judge")
    client = FakeLLMClient("selected")
    backup = FakeLLMClient("fallback")
    pooled = pooled_test_llm(client)
    clients = {"selected": pooled, "fallback": pooled_test_llm(backup)}
    logger, stream = structured_test_logger("tests.fetch.immediate-stop")
    scheduler = ProcessingScheduler(
        public_pool=processing_pool(clients, ("processor", LLMInvocation("fallback", "other"))),
        stage_pools={"judge": processing_pool(clients, ("processor", invocation))},
        request_timeout_seconds=1,
        logger=logger,
    )
    stages = LLMStages(fetch_scheduler=scheduler)
    if unexpected:
        failure: Exception = TypeError("BUG_SENTINEL")
        defect = patch.object(stages, "_parse_decision", side_effect=failure)
    else:
        failure = ExecutionFailure(
            ErrorCode.LLM_STAGE_FAILED, "Request does not fit", reason="input_budget_unfit"
        )
        defect = patch.object(pooled, "prepare_request", side_effect=failure)
    with defect, pytest.raises(type(failure)) as caught:
        await stages.judge("PROMPT_SENTINEL")
    assert caught.value is failure and not backup.json_calls
    assert len(client.json_calls) == int(unexpected)
    lines = stream.getvalue().splitlines()
    assert len(lines) == 2
    assert "event=llm_stage_started" in lines[0] and "event=llm_stage_failed" in lines[1]
    assert "attempted_count=1" in lines[1] and "wait_timeout_count=0" in lines[1]
    assert ("failure_phase=validation" if unexpected else "failure_phase=preflight") in lines[1]
    for line in lines:
        assert "provider=selected" in line and "model=judge" in line and "pool_tier=stage" in line
        assert "SENTINEL" not in line


@pytest.mark.parametrize("terminal", ["llm_stage_completed", "llm_stage_failed"])
async def test_terminal_log_cancellation_prevents_caller_from_committing_a_stage_outcome(
    terminal: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, dict[str, object]]] = []

    def cancel_on_terminal(
        logger: logging.Logger, level: int, event: str, **fields: object
    ) -> None:
        events.append((event, fields))
        if event == terminal:
            task = asyncio.current_task()
            assert task is not None
            task.cancel()

    monkeypatch.setattr("agent_search_gateway.fetch.processing.log_event", cancel_on_terminal)
    first = FakeLLMClient(
        "first",
        failure=(
            ExecutionFailure(ErrorCode.LLM_STAGE_FAILED, "candidate failed")
            if terminal == "llm_stage_failed"
            else None
        ),
    )
    invocation = LLMInvocation("first", "model")
    stages = make_llm_stages(
        {"first": first},
        judge=invocation,
        safety=invocation,
        content_clean=invocation,
        focus_summary=invocation,
    )
    returned: list[StageDecision | ExecutionFailure] = []

    async def caller() -> None:
        try:
            returned.append(await stages.judge("body"))
        except ExecutionFailure as exc:
            returned.append(exc)
        await asyncio.sleep(0)

    with pytest.raises(asyncio.CancelledError):
        await asyncio.create_task(caller())
    assert returned == []
    assert len(first.json_calls) == 1
    outcomes = [
        (event, fields) for event, fields in events if event in {terminal, "llm_stage_cancelled"}
    ]
    assert [event for event, _ in outcomes] == [terminal, "llm_stage_cancelled"]
    for _, fields in outcomes:
        assert fields["stage"] == "judge"
        assert fields["provider"] == "first" and fields["model"] == "model"
        assert fields["pool_tier"] == "stage"


async def test_exhausted_judge_reports_one_summary_for_the_representative_failure() -> None:
    first = LLMInvocation("invalid", "invalid-decision")
    second = LLMInvocation("unavailable", "other-model")
    failure = ExecutionFailure(
        ErrorCode.LLM_STAGE_FAILED,
        "Service unavailable",
        reason="execution_failure",
        diagnostics={"http_status": 503, "extra_body": "EXTRA_SENTINEL"},
    )
    clients = {
        "invalid": pooled_test_llm(FakeLLMClient("invalid", json_result={"ok": "BAD_SENTINEL"})),
        "unavailable": pooled_test_llm(FakeLLMClient("unavailable", failure=failure)),
    }
    logger, stream = structured_test_logger("tests.fetch.exhausted")
    scheduler = ProcessingScheduler(
        public_pool=processing_pool(clients, ("processor", second)),
        stage_pools={"judge": processing_pool(clients, ("processor", first))},
        request_timeout_seconds=1,
        logger=logger,
    )
    stages = LLMStages(fetch_scheduler=scheduler)
    with pytest.raises(ExecutionFailure) as caught:
        await stages.judge("PROMPT_SENTINEL")
    assert caught.value is failure
    lines = stream.getvalue().splitlines()
    failures = [line for line in lines if "event=llm_invocation_failed " in line]
    assert len(failures) == 2
    assert "failure_phase=validation" in failures[0] and "provider=invalid" in failures[0]
    assert "failure_phase=execution" in failures[1] and "provider=unavailable" in failures[1]
    [summary] = [line for line in lines if "event=llm_stage_failed " in line]
    for field in (
        "provider=unavailable",
        "model=other-model",
        "pool_tier=public",
        "attempted_count=2",
        "wait_timeout_count=0",
        "http_status=503",
        "failure_phase=execution",
    ):
        assert field in summary
    assert "SENTINEL" not in stream.getvalue() + str(caught.value)


async def test_processing_public_candidate_refits_original_body(tmp_path: Path) -> None:
    body = '中文🙂"\\\n' * 20
    messages = judge_messages(body)
    chat = wire_bytes("chat_completions", "processor", messages)
    fallback = wire_bytes("interactions", "backup", messages, temperature=0.25)
    limit = len(fallback)
    assert len(chat) > limit
    toml = (
        mixed_toml(processing="chat_completions")
        + mixed_instance("backup", "processing", "interactions", options="temperature = 0.25")
        + f"""
[[fetch_llm.providers]]
provider = "mixed"
instance = "backup"
[input_limits]
llm_request_body_bytes = {limit}
"""
    )

    def respond(request: httpx.Request) -> httpx.Response:
        # Valid protocol replies. Only the first candidate fails stage validation.
        ok = "false" if request.url.path == "/v1/chat/completions" else True
        return llm_text_response(request, json.dumps({"ok": ok}))

    async with mixed_runtime(tmp_path, toml, respond) as (runtime, calls):
        assert await runtime.fetch_orchestrator._stages.judge(body) == StageDecision(True)

    first, second = calls
    assert (first.member, first.path) == ("A", "/v1/chat/completions")
    assert len(first.content) <= limit
    assert first.content.count(b"[... truncated ...]") == 1
    assert (second.member, second.path) == ("B", "/v1beta/interactions")
    assert second.content == fallback
