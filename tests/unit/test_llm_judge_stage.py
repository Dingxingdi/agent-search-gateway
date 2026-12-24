from unittest.mock import create_autospec

import pytest

from agent_search_gateway.contracts.execution import (
    FetchReservation,
    LLMClient,
    LLMInvocation,
    ReservableFetchProvider,
)
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.results import StageDecision, URLFetchCandidate
from agent_search_gateway.errors import ErrorCode, ExecutionFailure
from agent_search_gateway.fetch.sources import FetchScheduler
from agent_search_gateway.llm.stages import LLMStages, cheap_check
from agent_search_gateway.runtime.bindings import BoundInstance
from agent_search_gateway.url_normalization import normalize_url
from tests.support.fakes import FakeLLMClient
from tests.support.llm_stages import make_llm_stages, pooled_test_llm, same_model_scheduler


async def test_judge_distinguishes_semantic_rejection_from_execution_failure() -> None:
    assert cheap_check("") is False
    assert cheap_check("   \n") is False
    assert cheap_check("<html>anything non-empty</html>") is True

    invocation = LLMInvocation("judge-provider", "judge-model", {"temperature": 0})
    client = FakeLLMClient("judge-provider", json_result={"ok": False, "reason": "not body"})
    stages = make_llm_stages(
        {"judge-provider": client},
        judge=invocation,
        safety=invocation,
        content_clean=invocation,
        focus_summary=invocation,
    )

    assert await stages.judge("candidate body") == StageDecision(False, "not body")
    assert client.json_calls[0][0] == invocation
    assert "candidate body" in client.json_calls[0][1][-1]["content"]

    client.json_result = {"ok": True}
    assert await stages.judge("usable") == StageDecision(True, "")

    execution = ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "client failed")
    client.failure = execution
    with pytest.raises(ExecutionFailure) as caught:
        await stages.judge("candidate")
    assert caught.value is execution

    client.failure = None
    invalid_payloads: tuple[dict[str, object], ...] = ({}, {"ok": "yes"}, {"ok": 1})
    for invalid in invalid_payloads:
        client.json_result = invalid
        with pytest.raises(ExecutionFailure) as invalid_caught:
            await stages.judge("candidate")
        assert invalid_caught.value.code is ErrorCode.LLM_STAGE_FAILED


@pytest.mark.parametrize("strategy", ["round_robin", "fill_first"])
@pytest.mark.parametrize("valid_rejection", [True, False])
async def test_judge_reuses_body_on_validation_failure_and_stops_on_rejection(
    strategy: str, valid_rejection: bool
) -> None:
    llm = create_autospec(LLMClient, instance=True)
    llm.name = "local"
    llm.complete_json.side_effect = [{"ok": False if valid_rejection else "invalid"}, {"ok": True}]
    router = same_model_scheduler(pooled_test_llm(llm), "judge", strategy)
    stages = LLMStages({}, fetch_scheduler=router)
    source = create_autospec(ReservableFetchProvider, instance=True)
    source.name = "reader"
    source.try_reserve_fetch.return_value = create_autospec(FetchReservation, instance=True)
    source.fetch_reserved.return_value = URLFetchCandidate("raw", "same candidate")
    bound = create_autospec(BoundInstance, instance=True)
    bound.fetch_provider.return_value = source
    scheduler = FetchScheduler({InstanceKey("reader", "source"): bound}, stages)
    result = await scheduler.fetch_until_accepted(
        normalize_url("https://example.org/"), prepared={}
    )
    assert result.kind == ("semantic_failure" if valid_rejection else "accepted")
    source.fetch_reserved.assert_awaited_once()
    attempts = llm.complete_json.await_args_list
    assert [call.args[0].extra_body["temperature"] for call in attempts] == (
        [0.1] if valid_rejection else [0.1, 0.8]
    )
    assert "same candidate" in attempts[0].args[1][-1]["content"]
    assert all(call.args[1] is attempts[0].args[1] for call in attempts)
