"""Shared wire and preparation contract for native LLM adapters."""

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from copy import deepcopy
from logging.handlers import BufferingHandler
from pathlib import Path

import httpx
import pytest

from agent_search_gateway.concurrency import CapacityGate
from agent_search_gateway.contracts.execution import ChatMessage, LLMInvocation, PreparedLLMClient
from agent_search_gateway.contracts.requests import SearchEntry, SearchRequest
from agent_search_gateway.credentials.pool import CredentialMember, CredentialPool
from agent_search_gateway.credentials.rate_limit import (
    RateGate,
    ResolvedRatePolicy,
    ResolvedRateWindow,
)
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ErrorCode, ExecutionFailure, ProtocolFailure
from agent_search_gateway.llm.prompts import focus_summary_messages
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.providers.http import HttpExecutor, HttpStatusFailure
from agent_search_gateway.providers.llm.common import ProtocolLLMClient
from agent_search_gateway.providers.llm.pooled import PooledLLMClient
from agent_search_gateway.runtime import Runtime
from agent_search_gateway.search.plan import LLMCall, prepare_plan
from agent_search_gateway.storage.paths import RuntimePaths
from tests.support.controlled import ControlledProvider, ManualClock
from tests.support.logging import structured_test_logger
from tests.support.native_config import resolve_with_postprocessor
from tests.support.response_decoding import wire_decode_counts

_AUTH_HEADERS = {"authorization", "x-api-key", "x-goog-api-key"}


async def _unexpected_rate_wait(delay: float) -> None:
    pytest.fail(f"Unexpected rate-gate wait of {delay} seconds")


@asynccontextmanager
async def native_web_call(
    tmp_path: Path,
    protocol: str,
    endpoint: str,
    options: Mapping[str, object],
    respond: Callable[[httpx.Request], httpx.Response],
) -> AsyncIterator[LLMCall]:
    """Resolve and plan one named web instance with a recording transport."""
    provider = {
        "type": "llm",
        "protocol": protocol,
        "api_endpoint": endpoint,
        "instances": [
            {"name": "lookup", "enabled": True, "model": "m", "extra_body": dict(options)}
        ],
        "credentials": [{"api_url": "https://llm.test", "api_key_env": "TEST_TOKEN"}],
    }
    config = resolve_with_postprocessor(
        {"providers": {"proxy": provider}, "retry": {"max_attempts": 1}},
        {"TEST_TOKEN": "fixture"},
    )
    runtime = await Runtime.build(
        config,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    try:
        request = SearchRequest(question="u", providers={"proxy": (SearchEntry("lookup"),)})
        (call,) = prepare_plan(request, runtime.bindings.search_view).require_calls()
        assert isinstance(call, LLMCall)
        yield call
    finally:
        await runtime.aclose()


class NativeContract:
    client_type: type[ProtocolLLMClient]
    path: str
    headers: dict[str, str]
    options: dict[str, object]
    expected_body: Callable[[str, str | None, str, Mapping[str, object]], Mapping[str, object]]
    fitted_user: Callable[[dict[str, object]], str]
    envelope: Callable[[str], object]

    @asynccontextmanager
    async def client(
        self,
        handler: Callable[[httpx.Request], httpx.Response],
        *,
        budget: int = 131072,
        slash: str = "",
        attempts: int = 1,
        rate: RateGate | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        secret: SecretValue | None = None,
        logger: logging.Logger | None = None,
    ) -> AsyncIterator[ProtocolLLMClient]:
        policy = RetryPolicy(attempts, 0, 0, 1)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
            yield self.client_type(
                name="proxy",
                api_url="https://llm.test" + slash,
                secret=secret or SecretValue("fixture"),
                executor=HttpExecutor(
                    http_client,
                    policy,
                    provider_name="proxy",
                    logger=logger,
                    rate_gate=rate,
                    monotonic=monotonic,
                    sleep=sleep,
                ),
                retry_policy=policy,
                sleep=sleep,
                request_body_bytes=budget,
                logger=logger,
            )

    @staticmethod
    def unexpected(_: httpx.Request) -> httpx.Response:
        pytest.fail("Unexpected upstream request")

    @pytest.mark.parametrize("stage,slash", [(False, ""), (True, "/")])
    async def test_exact_wire(self, stage: bool, slash: str) -> None:
        text = '中文🙂"\n\\'
        messages: Sequence[ChatMessage] = (
            focus_summary_messages(text, "关注点") if stage else [{"role": "user", "content": text}]
        )
        options = deepcopy(self.options)
        originals = [dict(message) for message in messages]
        expected = self.expected_body(
            "m", messages[0]["content"] if stage else None, messages[-1]["content"], options
        )
        requests: list[httpx.Request] = []

        responses = [
            httpx.Response(200, json=self.envelope("  markdown error {}\n")) for _ in range(2)
        ]

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return responses[len(requests) - 1]

        invocation = LLMInvocation("proxy", "m", options)
        async with self.client(respond, slash=slash) as client:
            prepared = client.prepare_request(invocation, messages)
            with wire_decode_counts(*responses) as counts:
                assert await client.complete_text(invocation, messages) == "  markdown error {}\n"
                assert (
                    await client.complete_text_prepared(invocation, messages, prepared)
                    == "  markdown error {}\n"
                )
        assert len(requests) == 2
        for request in requests:
            assert request.method == "POST"
            assert str(request.url) == "https://llm.test" + self.path
            assert request.headers["content-type"] == "application/json"
            for name, value in self.headers.items():
                assert request.headers[name] == value
            assert _AUTH_HEADERS.intersection(request.headers) == _AUTH_HEADERS.intersection(
                self.headers
            )
            assert [k for k, v in request.headers.items() if "fixture" in v] == [
                k for k, v in self.headers.items() if "fixture" in v
            ]
            assert request.content == prepared.content
            assert json.loads(request.content) == expected
        assert [dict(message) for message in messages] == originals
        assert options == self.options
        assert counts == [1, 1], counts

    @pytest.mark.parametrize(
        "first_status,nested", [(429, False), (503, False), (429, True), (401, False)]
    )
    async def test_http_and_protocol_retries_charge_each_send(
        self, first_status: int, nested: bool
    ) -> None:
        pairs = [(1, 1)]
        if first_status != 401:
            pairs.append((1, 2))
        if nested:
            pairs.append((2, 1))
        clock = ManualClock()
        rate = RateGate(
            ResolvedRatePolicy((ResolvedRateWindow(len(pairs), 60),)),
            monotonic=clock.monotonic,
            sleep=_unexpected_rate_wait,
        )
        logger, stream = structured_test_logger("tests.native-retries")
        records = BufferingHandler(100)
        logger.addHandler(records)
        delays: list[float] = []
        requests: list[httpx.Request] = []

        async def sleep(delay: float) -> None:
            delays.append(delay)
            await clock.advance_to(clock.now + delay)

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if len(requests) == 1:
                headers = {"Retry-After": "2"} if first_status == 429 else {}
                return httpx.Response(first_status, headers=headers)
            if nested and len(requests) == 2:
                return httpx.Response(200, json={"error": {"code": "upstream_busy"}})
            return httpx.Response(200, json=self.envelope("answer"))

        invocation = LLMInvocation("proxy", "m", self.options)
        messages = [{"role": "user", "content": "question"}]
        async with self.client(
            respond, attempts=2, logger=logger, rate=rate, sleep=sleep, monotonic=clock.monotonic
        ) as physical:
            pool = CredentialPool[PreparedLLMClient](
                "llm", "proxy", [CredentialMember(physical, rate=rate)]
            )
            client = PooledLLMClient(pool, physical.prepare_request)
            if first_status == 401:
                with pytest.raises(HttpStatusFailure) as caught:
                    await client.complete_text(invocation, messages)
                assert caught.value.status_code == 401
            else:
                assert await client.complete_text(invocation, messages) == "answer"

        def events(name: str) -> list[dict[str, object]]:
            return [
                vars(record)["gateway_fields"]
                for record in records.buffer
                if vars(record)["gateway_event"] == name
            ]

        assert len(requests) == len(pairs)
        assert all(request.content == requests[0].content for request in requests)
        assert all(
            request.headers[key] == value
            for request in requests
            for key, value in self.headers.items()
        )
        assert clock.now == (2 if first_status == 429 else 0)
        assert clock.now + rate.next_available_in_seconds() == 60
        for name in ("http_attempt_started", "http_attempt_completed", "upstream_body_preview"):
            assert [(e["protocol_attempt"], e["attempt"]) for e in events(name)] == pairs
        assert [e["attempt"] for e in events("llm_protocol_attempt_started")] == (
            [1, 2] if nested else [1]
        )
        assert [e["retry_scope"] for e in events("provider_retrying")] == (
            ["protocol"] if nested else []
        )
        assert len(events("llm_protocol_completed")) == int(first_status != 401)
        for record in records.buffer:
            fields = vars(record)["gateway_fields"]
            assert (fields["provider"], fields["credential_index"]) == ("proxy", 0)
            if vars(record)["gateway_event"].startswith("llm_protocol"):
                assert fields["model"] == "m"
        assert len(events("http_retrying")) == int(first_status != 401)
        if first_status != 401:
            http_delay = 2 if first_status == 429 else 0
            assert delays == ([http_delay, 0] if nested else [http_delay])
        else:
            assert not delays
        if nested:
            assert "upstream_code=upstream_busy" in stream.getvalue()

    async def test_protocol_retries_exhaust_before_credential_fallback(self) -> None:
        sends: list[tuple[str, bytes]] = []

        def respond(request: httpx.Request) -> httpx.Response:
            header = next(key for key in self.headers if key in _AUTH_HEADERS)
            credential = request.headers[header].removeprefix("Bearer ")
            sends.append((credential, request.content))
            payload = {} if credential == "fixture" else self.envelope("answer")
            return httpx.Response(200, json=payload)

        async with (
            self.client(respond, attempts=2) as first,
            self.client(respond, attempts=2, secret=SecretValue("backup")) as second,
        ):
            pool = CredentialPool[PreparedLLMClient](
                "llm",
                "proxy",
                [CredentialMember(first), CredentialMember(second)],
                strategy="fill_first",
            )
            provider = PooledLLMClient(pool, first.prepare_request)
            result = await provider.complete_text(
                LLMInvocation("proxy", "m", self.options), [{"role": "user", "content": "q"}]
            )
        assert result == "answer"
        assert [credential for credential, _ in sends] == ["fixture", "fixture", "backup"]
        assert all(body == sends[0][1] for _, body in sends)

    async def test_rate_timeout_before_first_permit_sends_nothing(self) -> None:
        now = 0.0
        waits = []

        async def advance(delay: float) -> None:
            nonlocal now
            waits.append(delay)
            now += delay

        rate = RateGate(ResolvedRatePolicy((), 60), monotonic=lambda: now, sleep=advance)
        await rate.permit(timeout_seconds=0)
        async with self.client(self.unexpected, attempts=2, rate=rate) as client:
            with pytest.raises(ExecutionFailure) as caught:
                await client.complete_text(
                    LLMInvocation("proxy", "m", self.options), [{"role": "user", "content": "q"}]
                )
        assert caught.value.reason == "rate_limit_wait_timeout"
        assert waits == [1] and rate.next_available_in_seconds() == 59

    @pytest.mark.parametrize("scope", ["http", "protocol"])
    async def test_cancellation_in_retry_backoff_releases_capacity(self, scope: str) -> None:
        backoff = ControlledProvider()
        rate = RateGate(
            ResolvedRatePolicy((ResolvedRateWindow(1, 60),)),
            monotonic=lambda: 0.0,
            sleep=_unexpected_rate_wait,
        )
        capacity = CapacityGate(1)
        sends = 0

        async def sleep(_: float) -> None:
            await backoff.run(None)

        def respond(_: httpx.Request) -> httpx.Response:
            nonlocal sends
            sends += 1
            return httpx.Response(503) if scope == "http" else httpx.Response(200, json={})

        async with self.client(respond, attempts=2, rate=rate, sleep=sleep) as physical:
            pool = CredentialPool[PreparedLLMClient](
                "llm", "proxy", [CredentialMember(physical, capacity, rate)]
            )
            client = PooledLLMClient(pool, physical.prepare_request)
            async with asyncio.timeout(2), asyncio.TaskGroup() as group:
                task = group.create_task(
                    client.complete_text(
                        LLMInvocation("proxy", "m", self.options),
                        [{"role": "user", "content": "q"}],
                    )
                )
                await backoff.entered.wait()
                assert capacity.in_use == 1
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert capacity.in_use == 0 and rate.next_available_in_seconds() == 60
            assert sends == 1 and backoff.calls == 1
            lease = await capacity.try_lease()
            assert lease is not None
            await lease.release()

    @pytest.mark.parametrize("malformed", [False, True])
    async def test_reflected_secret_absent_from_diagnostics_and_bounded_preview(
        self, malformed: bool
    ) -> None:
        secret = SecretValue("native-fixture-private-value")
        logger, stream = structured_test_logger("tests.native-reflection", secrets=[secret])
        records = BufferingHandler(100)
        logger.addHandler(records)
        middle = "OMITTED_MIDDLE_OF_RESPONSE"
        other_value = "upstream-only-header-fixture"

        def respond(request: httpx.Request) -> httpx.Response:
            header = next(key for key in self.headers if key in _AUTH_HEADERS)
            reflected = request.headers[header]
            assert secret.reveal() in reflected
            message = f"{header}: {reflected}\n" + "x" * 8000 + middle + "y" * 8000
            if malformed:
                return httpx.Response(200, text=f"{message}\n{header}: {other_value}")
            return httpx.Response(
                200,
                json={
                    "error": {"code": "safe_code", "message": message},
                    "headers": {header: other_value},
                },
            )

        async with self.client(respond, attempts=2, logger=logger, secret=secret) as client:
            with pytest.raises(ProtocolFailure) as caught:
                await client.complete_text(
                    LLMInvocation("proxy", "m", self.options), [{"role": "user", "content": "q"}]
                )
        rendered = stream.getvalue()
        assert secret.reveal() not in rendered and secret.reveal() not in str(caught.value)
        assert middle not in rendered and middle not in caught.value.message
        assert other_value not in rendered and other_value not in caught.value.message
        assert caught.value.code == ErrorCode.PROTOCOL_ERROR
        previews = [
            vars(record)["gateway_fields"]
            for record in records.buffer
            if vars(record)["gateway_event"] == "upstream_body_preview"
        ]
        assert len(previews) == 2
        assert all(fields["response_preview_truncated"] for fields in previews)
        assert all(fields["response_body_bytes"] > 16000 for fields in previews)
        assert all(len(fields["response_body_preview"].encode()) <= 8192 for fields in previews)
        if not malformed:
            assert "upstream_code=safe_code" in rendered and "upstream_message=" in rendered
            assert "semantic_result=error" in rendered

    async def test_unexpected_primary_decode_exception_is_not_retried(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sends = 0

        def respond(_: httpx.Request) -> httpx.Response:
            nonlocal sends
            sends += 1
            return httpx.Response(200, json=self.envelope("valid"))

        def broken(*args: object) -> str:
            raise RuntimeError("decoder defect")

        async with self.client(respond, attempts=2) as client:
            monkeypatch.setattr(client, "_output_text", broken)
            with pytest.raises(RuntimeError, match="decoder defect"):
                await client.complete_text(
                    LLMInvocation("proxy", "m", self.options), [{"role": "user", "content": "q"}]
                )
        assert sends == 1

    @pytest.mark.parametrize("failure", [ValueError, asyncio.CancelledError])
    async def test_optional_diagnostic_failure_preserves_result_or_cancellation(
        self, failure: type[BaseException], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sends = 0

        def respond(_: httpx.Request) -> httpx.Response:
            nonlocal sends
            sends += 1
            return httpx.Response(200, json=self.envelope("answer"))

        def broken(*args: object) -> Mapping[str, object]:
            raise failure

        logger, _ = structured_test_logger("tests.native-diagnostic")
        async with self.client(respond, attempts=2, logger=logger) as client:
            monkeypatch.setattr(client, "_diagnostics", broken)
            result = client.complete_text(
                LLMInvocation("proxy", "m", self.options), [{"role": "user", "content": "q"}]
            )
            if failure is asyncio.CancelledError:
                with pytest.raises(asyncio.CancelledError):
                    await result
            else:
                assert await result == "answer"
        assert sends == 1

    @pytest.mark.parametrize("slack", [0, 1, -400])
    async def test_budget(self, slack: int) -> None:
        source = '起"\n\\🙂' * 500
        messages = focus_summary_messages(source, "保留 focus")
        system, user = (message["content"] for message in messages)
        before, _, after = user.partition(source)
        invocation = LLMInvocation("proxy", "m", self.options)

        def encode(user_text: str) -> bytes:
            body = self.expected_body("m", system, user_text, self.options)
            return httpx.Request("POST", "https://llm.test", json=body).content

        original = encode(user)
        limit = len(original) + slack
        async with self.client(self.unexpected, budget=limit) as client:
            prepared = client.prepare_request(invocation, messages)
        assert prepared.original_bytes == len(original)
        assert prepared.input_truncated is (slack < 0)
        assert len(prepared.content) <= limit
        if slack >= 0:
            assert prepared.content == original
        else:
            user_text = self.fitted_user(json.loads(prepared.content))
            assert user_text.startswith(before) and user_text.endswith(after)
            assert prepared.content == encode(user_text)
        assert prepared.preview_body is None

    @pytest.mark.parametrize("source", ["model", "option", "protected", "unencodable"])
    async def test_unfit(self, source: str) -> None:
        private = "PRIVATE_INPUT" * 1000
        model = private if source == "model" else "m"
        options = {**self.options, "extra": private if source == "option" else ""}
        focus = private if source == "protected" else "focus"
        messages = focus_summary_messages("\ud800" if source == "unencodable" else "body", focus)
        logger, stream = structured_test_logger("tests.native-input-rejected")
        async with self.client(self.unexpected, budget=512, logger=logger) as client:
            with pytest.raises(ExecutionFailure) as caught:
                await client.complete_text(LLMInvocation("proxy", model, options), messages)
        assert caught.value.code == ErrorCode.LLM_STAGE_FAILED
        assert caught.value.reason == "input_budget_unfit"
        assert "PRIVATE_INPUT" not in str(caught.value)
        log = stream.getvalue()
        assert "PRIVATE_INPUT" not in log and "event=input_rejected" in log
        assert "limit_bytes=512" in log
        assert ("request_body_original_bytes=" in log) is (source != "unencodable")

    @pytest.mark.parametrize("mode", ["normal", "prepared"])
    @pytest.mark.parametrize(
        "text", ['{"ok":false}', "{", "```json\n{}\n```", "[]", '"scalar"', "2", "null", " "]
    )
    async def test_json_contract(self, text: str, mode: str) -> None:
        invocation = LLMInvocation("proxy", "m", self.options)
        messages = [{"role": "user", "content": "q"}]
        async with self.client(lambda _: httpx.Response(200, json=self.envelope(text))) as client:
            if mode == "normal":
                operation = client.complete_json(invocation, messages)
            else:
                prepared = client.prepare_request(invocation, messages)
                operation = client.complete_json_prepared(invocation, messages, prepared)
            if text == '{"ok":false}':
                assert await operation == {"ok": False}
            else:
                with pytest.raises(ProtocolFailure) as caught:
                    await operation
                assert caught.value.code == ErrorCode.PROTOCOL_ERROR
                category = "invalid_json" if text.startswith(("{", "`")) else "invalid_envelope"
                assert caught.value.diagnostics["category"] == (
                    "empty_output" if text == " " else category
                )

    @pytest.mark.parametrize("failure", [asyncio.CancelledError, RuntimeError])
    async def test_local_exception_propagates(self, failure: type[BaseException]) -> None:
        requests = 0

        def respond(_: httpx.Request) -> httpx.Response:
            nonlocal requests
            requests += 1
            raise failure

        async with self.client(respond, attempts=2) as client:
            with pytest.raises(failure):
                await client.complete_text(
                    LLMInvocation("proxy", "m", self.options), [{"role": "user", "content": "q"}]
                )
        assert requests == 1

    @pytest.mark.parametrize(
        "provider, messages",
        [
            ("other", [{"role": "user", "content": "private"}]),
            ("proxy", []),
            ("proxy", [{"role": "assistant", "content": "private"}]),
            ("proxy", [{"role": "user", "content": "q"}] * 2),
            ("proxy", [{"role": "system", "content": "s"}]),
            ("proxy", [{"role": "user", "content": ["private"]}]),
            ("proxy", [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}]),
        ],
    )
    async def test_invalid_shape_before_fit(
        self, provider: str, messages: Sequence[ChatMessage], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await self.reject_before_fit(
            LLMInvocation(provider, "m", self.options), messages, monkeypatch
        )

    async def reject_before_fit(
        self,
        invocation: LLMInvocation,
        messages: Sequence[ChatMessage],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def unexpected(*args: object, **kwargs: object) -> None:
            pytest.fail("Invalid invocation reached the byte fitter")

        monkeypatch.setattr(
            "agent_search_gateway.providers.llm.common.fit_messages_to_budget", unexpected
        )
        async with self.client(self.unexpected) as client:
            with pytest.raises(ExecutionFailure) as caught:
                await client.complete_text(invocation, messages)
        assert caught.value.code == ErrorCode.LLM_STAGE_FAILED
        assert caught.value.reason != "input_budget_unfit"
        assert "private" not in str(caught.value)

    async def test_debug_preview_uses_native_body(self) -> None:
        sentinel = "PRIVATE_PROMPT_MARKER"
        logger, _ = structured_test_logger("tests.native-preview", secrets=[SecretValue(sentinel)])
        messages = [{"role": "user", "content": sentinel}]
        async with self.client(self.unexpected, logger=logger) as client:
            prepared = client.prepare_request(LLMInvocation("proxy", "m", self.options), messages)
        assert prepared.preview_body is not None
        preview = prepared.preview_body.content
        assert preview is not None and sentinel.encode() not in preview
        assert set(json.loads(preview)) == set(json.loads(prepared.content))
        assert b"fixture" not in preview and b"fixture" not in prepared.content
