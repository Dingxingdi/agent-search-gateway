"""Private provider options are excluded from transport events and failures."""

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from copy import deepcopy
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest

from agent_search_gateway.contracts.execution import ChatMessage, LLMInvocation
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.requests import (
    FetchOverrides,
    SearchEntry,
    SearchRequest,
    URLFetchRequest,
    parse_search_request,
)
from agent_search_gateway.contracts.results import ErrorResponse
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.daemon.protocol import send_request
from agent_search_gateway.daemon.server import ForegroundDaemon
from agent_search_gateway.errors import ErrorCode, ExecutionFailure, InputFailure, ProtocolFailure
from agent_search_gateway.llm.stages import llm_search_markdown
from agent_search_gateway.observability import DiagnosticText, SecretValue
from agent_search_gateway.providers.http import (
    HttpExecutor,
    HttpStatusFailure,
    ProviderResponseFailure,
)
from agent_search_gateway.providers.llm.openai_chat import OpenAIChatCompletionsClient
from agent_search_gateway.providers.llm.options import (
    prepare_llm_invocation,
)
from agent_search_gateway.providers.llm.pooled import PooledLLMClient
from agent_search_gateway.providers.response import ResponseContext
from agent_search_gateway.search.execution import SearchExecutor
from agent_search_gateway.search.plan import LLMCall, prepare_plan
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.storage.result_writer import ResultWriter
from agent_search_gateway.storage.url_store import URLStore
from agent_search_gateway.url_normalization import normalize_url
from tests.support.alphaxiv import AlphaXivRecorder, read_call, tool_response
from tests.support.controlled import ManualClock
from tests.support.fakes import FakeLLMClient
from tests.support.http import RecordingHttpExecutor
from tests.support.llm_stages import make_llm_stages, pooled_test_llm
from tests.support.logging import structured_test_logger
from tests.support.response_decoding import wire_decode_counts
from tests.support.search_view import llm_instance, search_view
from tests.support.unified_quotas import QuotaClock, quota_runtime

_MARK = "private/name + value"
_URL = "https://service.test/private-path/" + quote(_MARK, safe="")
_MEDIA = "application/private-media"


def _assert_clean(value: object) -> None:
    if isinstance(value, DiagnosticText):
        _assert_clean(value.text)
    elif isinstance(value, Mapping):
        for key, item in value.items():
            _assert_clean(key)
            _assert_clean(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _assert_clean(item)
    elif isinstance(value, str):
        assert "private-" not in value.lower()
        assert _MARK not in value
        assert quote(_MARK, safe="") not in value
        assert "private%2Fname+%2B+value" not in value


async def test_status_doctor_and_failed_calls_hide_connection_and_agent_details(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from io import StringIO

    from agent_search_gateway.mcp.adapter import AdapterFailure, GatewayAdapter
    from agent_search_gateway.observability import configure_debug_logging
    from tests.acceptance.test_gateway_workflows import _filtering_cli, _running_daemon
    from tests.support.agent_cli import write_fake_cli
    from tests.support.instance_config import PROCESSOR_TOML, PUBLIC_POOL_TOML

    paths = RuntimePaths(tmp_path / "config.toml", tmp_path / "d.sock", tmp_path / "results")
    env = {
        "POST_KEY": "private-post-key",
        "SEARCH_KEY": "private-authorization",
        "AGENT_TEST_VAR": "private-environment",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    launched = tmp_path / "launched"
    command = write_fake_cli(
        tmp_path,
        f"""
        assert "72.987s" in sys.argv
        assert os.environ["AGENT_TEST_VAR"] == "private-environment"
        Path({str(launched)!r}).touch()
        sys.stderr.write("private-stderr " + os.environ["AGENT_TEST_VAR"])
        sys.exit(1)
        """,
        name="private-command",
    )
    toml = (
        PROCESSOR_TOML
        + PUBLIC_POOL_TOML
        + f"""
    [retry]
    max_attempts = 1
    [providers.lookup]
    type = "llm"
    credentials = [{{api_key_env = "SEARCH_KEY", api_url = "https://private-address.test"}}]
    [[providers.lookup.instances]]
    name = "online"
    interface = "web"
    protocol = "openai"
    endpoint = "chat_completions"
    model = "public-model"
    extra_body = {{user = "private-default"}}

    [[providers.antigravity.credentials]]
    command = {json.dumps(str(command))}
    timeout_seconds = 72.987
    pass_env = ["AGENT_TEST_VAR"]
    [[providers.antigravity.instances]]
    name = "local"
    interface = "web"
    """
    )
    sent: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(400, json={"error": {"message": "private-response"}})

    def factory(**kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(respond))

    log_file = tmp_path / "debug.log"
    stderr = StringIO()
    session = configure_debug_logging(log_file, stderr=stderr)
    try:
        async with quota_runtime(tmp_path, toml, env, factory) as runtime:
            daemon = ForegroundDaemon(
                paths, runtime_factory=lambda: runtime, debug=True, logging_session=session
            )
            adapter = GatewayAdapter(paths)
            async with _running_daemon(daemon):
                doctor = await _filtering_cli(paths, ["doctor", "--verbose"])
                assert doctor[0] == 0 and "configuration valid" in doctor[1]
                status = await _filtering_cli(paths, ["status"])
                assert status[0] == 0 and 'protocol="openai"' in status[1]
                snapshot = await adapter.status()
                assert list(json.loads(snapshot)["providers"]) == ["lookup", "antigravity"]
                assert not sent and not launched.exists()
                with pytest.raises(AdapterFailure) as failure:
                    await adapter.search({"question": "query"})
                assert failure.value.code is ErrorCode.ALL_PROVIDERS_FAILED
                assert await adapter.status() == snapshot
    finally:
        session.close()

    assert launched.exists()
    (request,) = sent
    assert request.url.host == "private-address.test"
    assert request.headers["authorization"] == "Bearer private-authorization"
    assert json.loads(request.content)["user"] == "private-default"
    logs = log_file.read_text() + stderr.getvalue()
    assert "provider_failed" in logs
    observed = repr((doctor, status, snapshot, failure.value, logs))
    _assert_clean(observed)
    assert "72.987s" not in observed and "AGENT_TEST_VAR" not in observed


async def test_selection_privacy_distinguishes_public_and_private_siblings() -> None:
    import tomllib
    from contextlib import aclosing
    from importlib.util import find_spec

    from agent_search_gateway.config.resolve import resolve_config
    from agent_search_gateway.providers.native.registry import builtin_definitions
    from agent_search_gateway.runtime import build_bindings
    from tests.support.instance_config import PROCESSOR_TOML, PUBLIC_POOL_TOML

    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    credentials = [{"api_key_env": "KEY", "api_url": "https://source.test"}]
    data["providers"].update(
        tavily={
            "credentials": credentials,
            "instances": [
                {"interface": "web", "endpoint": "search", "name": "fast", "enabled": True},
                {
                    "interface": "web",
                    "endpoint": "search",
                    "name": "deep",
                    "enabled": True,
                    "extra_body": {"x": "private-default"},
                },
            ],
        },
        valyu={
            "credentials": credentials,
            "instances": [
                {"interface": "web", "endpoint": "search", "name": "web", "enabled": True},
                {"endpoint": "search", "name": "papers", "interface": "academic", "enabled": True},
            ],
        },
        unpaywall={
            "credentials": [{"contact_email_env": "CONTACT"}],
            "instances": [
                {
                    "name": "doi",
                    "interface": "resolve",
                    "endpoint": "doi",
                    "enabled": True,
                    "extra_body": {"x": "private-oa"},
                }
            ],
        },
    )
    data["providers"]["local"]["instances"][0]["extra_body"] = {"x": "private-processing"}
    config = resolve_config(
        data,
        builtin_definitions(),
        {"KEY": "private-member", "POST_KEY": "private-llm", "CONTACT": "private-oa@test.org"},
    )

    async with aclosing(await build_bindings(config)) as bindings:
        assert find_spec("agent_search_gateway.runtime.privacy") is not None
        from agent_search_gateway.runtime.privacy import OptionPrivacy

        privacy = OptionPrivacy.from_bindings(bindings, config.fetch_llm)
        _assert_clean(repr(privacy))
        fast = SearchEntry("fast")
        deep = SearchEntry("deep")
        web = SearchEntry("web")
        papers = SearchEntry("papers")
        for entries, include, expected in (
            ({"tavily": (fast,)}, False, False),
            ({"tavily": (deep,)}, False, True),
            ({"tavily": (SearchEntry(),)}, False, True),
            ({"tavily": (fast, deep)}, False, True),
            ({"tavily": (SearchEntry("fast", {"x": "private-option"}),)}, False, True),
            ({"tavily": (SearchEntry("private-unknown"),)}, False, True),
            ({"valyu": (web,)}, False, False),
            ({"valyu": (papers,)}, False, True),
            ({"valyu": (web,)}, True, True),
            ({"valyu": (web,), "tavily": (fast,)}, True, False),
            (None, False, True),
        ):
            request = SearchRequest(question="Q", providers=entries, include_others=include)
            assert privacy.is_private(request) is expected
        assert privacy.is_private(SearchRequest(providers={"tavily": (deep,)}))
        assert privacy.is_private(URLFetchRequest(_URL))
        assert privacy.is_private(None)


async def test_processing_private_defaults_cover_preparation_and_terminal_failure() -> None:
    import tomllib

    from agent_search_gateway.config.references import resolve_processing_pools
    from agent_search_gateway.llm.stages import LLMStages
    from agent_search_gateway.observability.context import current_invocation
    from agent_search_gateway.runtime.bindings import BoundInstance, bind_processing
    from tests.support.instance_config import PROCESSOR_TOML, PUBLIC_POOL_TOML, declare

    logger, stream = structured_test_logger("tests.options.private-processing")
    events = _Events()
    logger.addHandler(events)
    original = ProtocolFailure(
        ErrorCode.PROTOCOL_ERROR,
        "private-error",
        reason="private-reason",
        diagnostics={"upstream_message": "private-response", "http_status": 503},
    )
    original.__cause__ = ValueError("private-chain")
    client = FakeLLMClient("local", failure=original)
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    data["providers"]["local"]["instances"][0]["extra_body"] = {"tag": "private-stage"}
    declarations = declare(data)
    [item] = declarations[0].instances
    scheduler = bind_processing(
        {item.key: BoundInstance(item, pooled_test_llm(client))},
        resolve_processing_pools(data, declarations),
        request_timeout_seconds=1,
        logger=logger,
    )
    stages = LLMStages(fetch_scheduler=scheduler)
    with pytest.raises(ProtocolFailure) as caught:
        await stages.judge("private-body")
    [(invocation, _)] = client.json_calls
    assert invocation.private and invocation.extra_body == {"tag": "private-stage"}
    _assert_private_failure(caught.value)
    _assert_clean((events.events, stream.getvalue()))
    [failed] = events.fields("llm_stage_failed")
    assert (failed["instance"], failed["stage"], failed["http_status"]) == ("A", "judge", 503)
    assert current_invocation() is None
    assert original.__cause__ is not None


async def test_bound_search_repeated_calls_keep_identity_and_request_id(tmp_path: Path) -> None:
    import tomllib
    from contextlib import aclosing

    from agent_search_gateway.config.resolve import resolve_config
    from agent_search_gateway.observability.context import current_invocation
    from agent_search_gateway.observability.request_ids import bind_request_id, current_request_id
    from agent_search_gateway.providers.native.registry import builtin_definitions
    from agent_search_gateway.runtime import build_bindings
    from agent_search_gateway.search.execution import SearchExecutor
    from tests.support.instance_config import PROCESSOR_TOML, PUBLIC_POOL_TOML

    logger, stream = structured_test_logger("tests.options.repeated-selection")
    events = _Events()
    logger.addHandler(events)
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    data["providers"]["tavily"] = {
        "credentials": [{"api_key_env": "KEY", "api_url": "https://source.test"}],
        "instances": [
            {
                "interface": "web",
                "endpoint": "search",
                "name": "deep",
                "enabled": True,
                "extra_body": {"x": "private-default"},
            }
        ],
    }
    data["retry"] = {"max_attempts": 1}
    config = resolve_config(
        data, builtin_definitions(), {"KEY": "private-member", "POST_KEY": "private-llm"}
    )
    observed = []

    def respond(request: httpx.Request) -> httpx.Response:
        observed.append((current_invocation(), current_request_id()))
        return httpx.Response(502, json={"error": "private-response"})

    def factory(**kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(respond))

    entry = SearchEntry("deep")
    request = SearchRequest(keywords=("words",), providers={"tavily": (entry, entry)})
    async with aclosing(await build_bindings(config, http_client_factory=factory)) as bindings:
        search = SearchExecutor(
            search_view=bindings.search_view,
            store=URLStore(),
            result_writer=ResultWriter(tmp_path),
            logger=logger,
        )
        with bind_request_id("bbbbbbbb"):
            with pytest.raises(ExecutionFailure) as caught:
                await search.search(request, request_id="aaaaaaaa")
            assert current_request_id() == "bbbbbbbb"
            assert current_invocation() is None
    _assert_private_failure(caught.value)
    assert len(observed) == 2 and all(request_id == "aaaaaaaa" for _, request_id in observed)
    assert sorted(
        (row["instance"], row["ordinal"], row["position"], row["endpoint"])
        for row in events.fields("search_call_finished")
    ) == [("deep", 0, 0, "search"), ("deep", 1, 1, "search")]
    _assert_clean((events.events, stream.getvalue()))
    assert "request=bbbbbbbb" not in stream.getvalue()


def test_instance_fields_own_credential_and_request_identity() -> None:
    from agent_search_gateway.contracts.instances import InstanceKey
    from agent_search_gateway.observability import CredentialIdentity, credential_context, log_event
    from agent_search_gateway.observability.context import fetch_stage_context, instance_context
    from agent_search_gateway.observability.request_ids import bind_request_id

    logger, stream = structured_test_logger("tests.options.credentials")
    events = _Events()
    logger.addHandler(events)
    records: list[logging.LogRecord] = []

    def capture(record: logging.LogRecord) -> bool:
        records.append(record)
        return True

    logger.addFilter(capture)
    with (
        bind_request_id("12345678"),
        fetch_stage_context("judge"),
        instance_context(InstanceKey("shared", "judge"), "processing"),
        credential_context(CredentialIdentity("llm", "shared", 1)),
    ):
        log_event(
            logger,
            logging.DEBUG,
            "probe",
            request="private-request",
            request_id="private-id",
            provider="private-provider",
            instance="private-name",
            interface="private-interface",
            stage="private-stage",
            namespace="private-namespace",
            credential_index=42,
            ordinal=23,
            position=12,
        )
    [row] = events.fields("probe")
    assert row == {
        "provider": "shared",
        "interface": "processing",
        "instance": "judge",
        "stage": "judge",
        "credential_index": 1,
        "namespace": "llm",
    }
    assert "request=12345678" in stream.getvalue()
    with bind_request_id("ffffffff"):
        assert "request=12345678" in logger.handlers[0].format(records[0])
    _assert_clean((events.events, stream.getvalue()))


async def test_oa_private_default_follows_resolver_into_shared_lookup(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import tomllib
    from contextlib import aclosing

    from agent_search_gateway.academic.enrichment import enrich_paper_records
    from agent_search_gateway.config.resolve import resolve_config
    from agent_search_gateway.observability.context import current_invocation
    from agent_search_gateway.providers.native.registry import builtin_definitions
    from agent_search_gateway.runtime import build_bindings
    from tests.academic.test_oa_enrichment import _record
    from tests.support.instance_config import PROCESSOR_TOML, PUBLIC_POOL_TOML, unused_web

    caplog.set_level(logging.DEBUG, logger="agent_search_gateway")
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    data["retry"] = {"max_attempts": 1}
    data["providers"]["local"]["instances"].append(unused_web())
    data["providers"]["unpaywall"] = {
        "credentials": [{"contact_email_env": "CONTACT"}],
        "instances": [
            {
                "interface": "resolve",
                "endpoint": "doi",
                "enabled": True,
                "name": "lookup",
                "extra_body": {"x": "private-oa"},
            }
        ],
    }
    config = resolve_config(
        data,
        builtin_definitions(),
        {"POST_KEY": "private-llm", "CONTACT": "private-oa@test.org"},
    )
    sent = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.params["x"])
        return httpx.Response(500, json={"error": "private-response"})

    def factory(**kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(respond))

    async with aclosing(await build_bindings(config, http_client_factory=factory)) as bindings:
        papers = [_record(), _record()]
        assert await enrich_paper_records(papers, bindings.resolver) == papers
        assert current_invocation() is None
    assert sent == ["private-oa"]
    events = _Events()
    for record in caplog.records:
        if hasattr(record, "gateway_event"):
            events.emit(record)
    _assert_clean(events.events)
    for event in ("provider_started", "credential_selected", "provider_failed"):
        [row] = events.fields(event)
        assert (row.get("instance"), row.get("interface")) == ("lookup", "resolve")


class _Events(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.events: list[tuple[str, dict[str, object]]] = []

    def emit(self, record: logging.LogRecord) -> None:
        fields = vars(record)
        self.events.append((fields["gateway_event"], deepcopy(fields["gateway_fields"])))

    def fields(self, event: str) -> list[dict[str, object]]:
        return [fields for name, fields in self.events if name == event]


_SHARED_TOML = """
[retry]
max_attempts = 1

[providers.first]
type = "llm"
[[providers.first.instances]]
name = "web"
interface = "web"
protocol = "openai"
endpoint = "chat_completions"
enabled = true
model = "initial"
[[providers.first.credentials]]
api_url = "https://first.test"
api_key_env = "KEY_A"
rate_limits = [{ requests = 1, period_seconds = 10 }]

[providers.second]
type = "llm"
[[providers.second.instances]]
name = "academic"
protocol = "openai"
endpoint = "chat_completions"
interface = "academic"
enabled = true
model = "paper"
extra_body = { tag = "private-default" }
[[providers.second.instances]]
name = "fetch"
protocol = "openai"
endpoint = "chat_completions"
interface = "fetch"
enabled = true
model = "page"
[[providers.second.instances]]
name = "processing"
protocol = "openai"
endpoint = "chat_completions"
interface = "processing"
enabled = true
model = "review"
extra_body = { tag = "private-stage" }
[[providers.second.credentials]]
api_url = "https://second.test"
api_key_env = "KEY_B"
rate_limits = [{ requests = 1, period_seconds = 10 }]

[fetch]
order = [{ provider = "second", instance = "fetch" }]

[fetch_llm]
providers = [{ provider = "second", instance = "processing" }]
"""
_SHARED_ENV = {"KEY_A": "private-key", "KEY_B": "private-key"}


async def test_shared_key_logs_identify_the_waiting_interface_without_exposing_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    clock = QuotaClock(monkeypatch)
    caplog.set_level(logging.DEBUG, logger="agent_search_gateway")
    calls = []

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append((clock.now, request.url.host, body.get("tag")))
        reply = "ok" if body["model"] == "initial" else "private-malformed"
        return httpx.Response(
            200,
            headers={"X-Auth": "private-header"},
            json={"choices": [{"message": {"content": reply}}]},
        )

    def factory(**kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(respond))

    async with (
        asyncio.timeout(3),
        quota_runtime(tmp_path, _SHARED_TOML, _SHARED_ENV, factory) as runtime,
    ):
        first = runtime.bindings.search_view[InstanceKey("first", "web")].target
        assert isinstance(first, PooledLLMClient)
        await first.complete_text(
            LLMInvocation("first", "initial"), [{"role": "user", "content": "hello"}]
        )
        request = SearchRequest(
            question="private-question", providers={"second": (SearchEntry(instance="academic"),)}
        )
        search = asyncio.create_task(
            runtime.search_orchestrator.search(request, request_id="11223344")
        )
        await clock.wait_until_sleeping(10)
        await clock.advance_to(10)
        with pytest.raises(ExecutionFailure) as search_error:
            await search
        assert search_error.value.code is ErrorCode.ALL_PROVIDERS_FAILED
        _assert_private_failure(search_error.value)
        fetch = asyncio.create_task(
            runtime.fetch_orchestrator.url_fetch(
                URLFetchRequest(
                    "https://example.test/page",
                    options={"second": FetchOverrides(extra_body={"tag": "private-override"})},
                )
            )
        )
        await clock.wait_until_sleeping(20)
        await clock.advance_to(20)
        with pytest.raises(ExecutionFailure) as fetch_error:
            await fetch
        assert fetch_error.value.code is ErrorCode.ALL_PROVIDERS_FAILED
        _assert_clean(repr(fetch_error.value.__cause__))

    assert calls == [
        (0, "first.test", None),
        (10, "second.test", "private-default"),
        (20, "second.test", "private-override"),
    ]
    events = _Events()
    for record in caplog.records:
        if hasattr(record, "gateway_event"):
            events.emit(record)
    _assert_clean(events.events)
    _assert_clean(caplog.text)
    paper, page = events.fields("credential_waiting")
    for row in (paper, page):
        assert row["provider"] == "second" and row["credential_index"] == 0
        assert row["reason"] == "rate" and row["estimated_wait_ms"] == 10_000
    assert (paper["interface"], paper["ordinal"]) == ("academic", 0)
    assert page.get("stage") == "fetch" and "ordinal" not in page


async def test_private_judge_waits_and_fails_under_its_own_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    clock = QuotaClock(monkeypatch)
    logger, stream = structured_test_logger("tests.options.judge")
    events = _Events()
    gateway = logging.getLogger("agent_search_gateway")
    caplog.set_level(logging.DEBUG, logger=gateway.name)
    monkeypatch.setattr(gateway, "handlers", [*logger.handlers, events])
    calls = []

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append((body["model"], body["tag"]))
        if body["model"] == "page":
            reply = "## Content\nprivate-article"
            return httpx.Response(200, json={"choices": [{"message": {"content": reply}}]})
        return httpx.Response(503, json={"error": {"message": "private-response"}})

    def factory(**kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(respond))

    async with (
        asyncio.timeout(3),
        quota_runtime(tmp_path, _SHARED_TOML, _SHARED_ENV, factory) as runtime,
    ):
        task = asyncio.create_task(
            runtime.fetch_orchestrator.url_fetch(
                URLFetchRequest(
                    "https://example.test/page",
                    options={"second": FetchOverrides(extra_body={"tag": "private-page"})},
                )
            )
        )
        await clock.wait_until_sleeping(10)
        await clock.advance_to(10)
        with pytest.raises(ExecutionFailure) as error:
            await task
        # A newly fetched candidate preserves the Judge dependency's own error code.
        assert error.value.code is ErrorCode.ALL_PROVIDERS_FAILED
        _assert_clean(repr(error.value.__cause__))

    assert calls == [("page", "private-page"), ("review", "private-stage")]
    [wait] = events.fields("credential_waiting")
    [failure] = events.fields("http_failed")
    for row in (wait, failure):
        assert row.get("stage") == "judge" and row["provider"] == "second"
        assert row["credential_index"] == 0
    assert failure["attempt"] == 1 and failure["status"] == 503
    [dependency] = events.fields("provider_failed")
    assert dependency["stage"] == "fetch" and dependency["failed_stage"] == "judge"
    assert not events.fields("provider_fallback")
    _assert_clean(events.events)
    _assert_clean(stream.getvalue())


@pytest.mark.parametrize("debug", [False, True])
async def test_private_stage_only_fault_is_safe_over_socket_without_fallback(
    tmp_path: Path, debug: bool
) -> None:
    config = """
    [providers.review]
    type = "llm"
    credentials = [
        { api_url = "https://a.test", api_key_env = "KEY_A" },
        { api_url = "https://b.test", api_key_env = "KEY_B" },
    ]
    [[providers.review.instances]]
    protocol = "openai"
    endpoint = "chat_completions"
    name = "backup"
    interface = "processing"
    enabled = true
    model = "backup"
    [[providers.review.instances]]
    protocol = "openai"
    endpoint = "chat_completions"
    name = "primary"
    interface = "processing"
    enabled = true
    model = "primary"
    extra_body = { tag = "private-tag" }
    [[providers.review.instances]]
    protocol = "openai"
    endpoint = "responses"
    name = "unused-web"
    interface = "web"
    model = "unused"
    [fetch_llm]
    providers = [{ provider = "review", instance = "backup" }]
    [fetch_llm.judge]
    providers = [{ provider = "review", instance = "primary" }]
    """
    logger, stream = structured_test_logger("tests.options.stage-fault")
    paths = RuntimePaths(tmp_path / "config.toml", tmp_path / "d.sock", tmp_path / "results")
    calls = []

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append((request.url.host, body["model"], body.get("tag")))
        raise RuntimeError("private-exception") from ValueError("private-chain")

    def factory(**kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(respond))

    env = {"KEY_A": "private-first", "KEY_B": "private-next"}
    async with quota_runtime(tmp_path, config, env, factory) as runtime:
        target = normalize_url("https://example.test/cached")
        before = await runtime.store.admit_candidate(target, "summary", content="private-body")
        daemon = ForegroundDaemon(
            paths, runtime_factory=lambda: runtime, logger=logger, debug=debug, environ={}
        )
        task = asyncio.create_task(daemon.start())
        try:
            async with asyncio.timeout(3):
                await daemon.ready.wait()
                response = await send_request(paths.socket_file, URLFetchRequest(str(target)))
        finally:
            await daemon.stop_for_test()
            await task
        assert response == ErrorResponse(ErrorCode.LLM_STAGE_FAILED, "Judge LLM stage failed")
        assert runtime.store.get(target) is before
        assert not list(paths.results_dir.iterdir())
        _assert_clean(repr(runtime.option_privacy))

    assert calls == [("a.test", "primary", "private-tag")]
    _assert_clean(stream.getvalue())
    assert "traceback=" not in stream.getvalue() and "RuntimeError" not in stream.getvalue()


def _echo(response: ResponseContext[object]) -> dict[str, object]:
    return {
        "status": 418,
        "response_bytes": 999,
        "upstream_status": "private-status",
        "upstream_code": DiagnosticText("private-code", 10),
        "upstream_type": "private-type",
        "upstream_message": _MARK,
        "content_type": _MEDIA,
        "response_kind": "object",
        "semantic_result": "success" if response.is_success else "error",
        "received": 2,
    }


@pytest.mark.parametrize("mode", ["upstream", "invalid_json"])
async def test_private_llm_protocol_retry(mode: str) -> None:
    logger, stream = structured_test_logger("tests.options.llm")
    events = _Events()
    logger.addHandler(events)
    policy = RetryPolicy(2, 0, 0, 1)
    plain = LLMInvocation("main", "m", {"temperature": 0.5})
    private = prepare_llm_invocation(
        plain, "openai", "chat_completions", {"private-feature": [_MARK]}
    )
    messages = [{"role": "user", "content": "hello"}]
    attempts: list[bytes] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if b"private-feature" not in request.content:
            content = "visible-response"
        elif mode == "upstream":
            attempts.append(request.content)
            error = {"code": "private-code", "type": "private-type", "message": _MARK}
            return httpx.Response(200, json={"error": error})
        else:
            attempts.append(request.content)
            content = _MARK
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    async def during_retry(delay: float) -> None:
        assert await adapter.complete_text(plain, messages) == "visible-response"

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        adapter = OpenAIChatCompletionsClient(
            name="main",
            api_url="https://service.test",
            secret=SecretValue("fixture"),
            executor=HttpExecutor(http, policy, provider_name="main", logger=logger),
            retry_policy=policy,
            logger=logger,
            sleep=during_retry,
        )
        prepared = adapter.prepare_request(private, messages)
        assert prepared.preview_body is None
        with pytest.raises(ProtocolFailure) as caught:
            await adapter.complete_json_prepared(private, messages, prepared)
        assert attempts == [prepared.content, prepared.content]
        _assert_private_failure(caught.value)
        assert caught.value.diagnostics["category"] == (
            "provider_response" if mode == "upstream" else "invalid_json"
        )
        assert await adapter.complete_text(plain, messages) == "visible-response"

    [retry] = events.fields("provider_retrying")
    assert retry["retry_scope"] == "protocol"
    assert retry["attempt"] == 1
    _assert_clean(events.events)
    _assert_clean(stream.getvalue())
    assert stream.getvalue().count("visible-response") == 2
    assert "extra_body_keys=temperature" in stream.getvalue()


async def test_private_llm_stage_and_provider_failure_diagnostics(tmp_path: Path) -> None:
    logger, stream = structured_test_logger("tests.options.llm.failures")
    events = _Events()
    logger.addHandler(events)

    class ReflectedFailure(FakeLLMClient):
        async def complete_text(
            self, invocation: LLMInvocation, messages: Sequence[ChatMessage]
        ) -> str:
            raise ProtocolFailure(
                ErrorCode.PROTOCOL_ERROR,
                _MARK,
                diagnostics={"upstream_message": _MARK, "upstream_code": "private-code"},
            )

    item = LLMInvocation("main", "m")
    bound = llm_instance(
        pooled_test_llm(ReflectedFailure("main")), item, endpoint="chat_completions"
    )
    orchestrator = SearchExecutor(
        search_view=search_view(bound),
        store=URLStore(),
        result_writer=ResultWriter(tmp_path),
        logger=logger,
    )
    entry = SearchEntry(extra_body={"private-feature": _MARK}, instance="web")
    request = SearchRequest(question="prompt", providers={"main": (entry, entry)})
    with pytest.raises(ExecutionFailure) as caught:
        await orchestrator.search(request, request_id="11223344")
    assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
    _assert_private_failure(caught.value)
    assert len(events.fields("provider_failed")) == len(events.fields("llm_stage_failed")) == 2
    _assert_clean(events.events)
    _assert_clean(stream.getvalue())


async def test_private_retries_keep_query_deadlines_and_backoff() -> None:
    logger, stream = structured_test_logger("tests.options.retry")
    events = _Events()
    logger.addHandler(events)
    clock = ManualClock()
    attempts: list[tuple[float, bytes, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        attempts.append((clock.now, request.url.query, request.extensions["timeout"]))
        if len(attempts) == 4:
            raise httpx.ReadTimeout(str(request.url), request=request)
        if len(attempts) == 5:
            return httpx.Response(200, json={"result": "ok", "metadata": _MARK})
        status = (408, 429, 503)[len(attempts) - 1]
        headers = {"Retry-After": "3"} if status == 429 else {}
        return httpx.Response(status, headers=headers, json={"error": str(request.url)})

    async def advance(delay: float) -> None:
        await clock.advance_to(clock.now + delay)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        executor = HttpExecutor(
            client,
            RetryPolicy(5, 1, 5, 7),
            provider_name="sample",
            logger=logger,
            sleep=advance,
            monotonic=clock.monotonic,
        )
        result = await executor.request_json(
            "GET",
            "https://service.test/search",
            stage="search",
            params={"private-filter": _MARK},
            response_diagnostics=_echo,
            private_options=True,
        )
    assert result == {"result": "ok", "metadata": _MARK}
    timeout = {"connect": 7, "read": 7, "write": 7, "pool": 7}
    assert attempts == [
        (when, b"private-filter=private%2Fname+%2B+value", timeout) for when in (0, 1, 4, 8, 13)
    ]
    assert [
        (row["attempt"], row.get("status"), row["delay_source"], row["delay_ms"])
        for row in events.fields("http_retrying")
    ] == [
        (1, 408, "backoff", 1000),
        (2, 429, "retry_after", 3000),
        (3, 503, "backoff", 4000),
        (4, None, "backoff", 5000),
    ]
    assert not events.fields("http_failed")
    _assert_clean(events.events)
    _assert_clean(stream.getvalue())


async def test_alphaxiv_partial_failure_preserves_only_safe_branch_diagnostics(
    caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    from tests.support.instance_config import PROCESSOR_TOML, PUBLIC_POOL_TOML

    events = _Events()
    caplog.set_level(logging.DEBUG, logger="agent_search_gateway")
    recorder = AlphaXivRecorder()
    calls: list[str] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        call = read_call(request)
        calls.append(call.name)
        if call.name == "lookup_paper":
            return await recorder(request)
        response = tool_response(request, "private-reflected-tool-error", is_error=True)
        response.headers["X-Message"] = "private-header"
        return response

    config = (
        PROCESSOR_TOML
        + PUBLIC_POOL_TOML
        + """
    [providers.alphaxiv]
    credentials = [{ api_url = "https://service.test", api_key_env = "KEY" }]
[[providers.alphaxiv.instances]]
name = "lookup_paper"
interface = "academic"
endpoint = "lookup_paper"
enabled = true
    [[providers.alphaxiv.instances]]
    name = "discover_papers"
    interface = "academic"
    endpoint = "discover_papers"
    enabled = true
    extra_body = { difficulty = 5, filter = "private-option" }
    """
    )

    def factory(**kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(respond))

    env = {"KEY": "private-credential", "POST_KEY": "synthetic"}
    async with quota_runtime(tmp_path, config, env, factory) as runtime:
        request = SearchRequest(keywords=("private-keyword",), question="private-question")
        path = await runtime.search_orchestrator.search(request, request_id="11223344")
        assert json.loads(Path(path).read_text())["title"] == "Example lookup"
    assert sorted(calls) == ["discover_papers", "lookup_paper"]
    for record in caplog.records:
        if hasattr(record, "gateway_event"):
            events.emit(record)
    [partial] = events.fields("provider_failed")
    assert partial["instance"] == "discover_papers"
    assert partial["reason"] and partial["error_type"]
    [failure] = events.fields("http_failed")
    assert failure["category"] and failure["instance"] == "discover_papers"
    assert isinstance(partial["elapsed_ms"], int | float) and partial["elapsed_ms"] >= 0
    [completed] = events.fields("provider_completed")
    assert completed["instance"] == "lookup_paper"
    assert len(events.fields("http_attempt_completed")) == 2
    for preview in events.fields("upstream_body_preview"):
        assert preview["request_body_preview"] is preview["response_body_preview"] is None
    _assert_clean(events.events)
    for record in caplog.records:
        if record.name.startswith("agent_search_gateway"):
            _assert_clean((record.getMessage(), getattr(record, "gateway_fields", {})))


async def test_private_attempt_discards_echo_before_first_event() -> None:
    logger, stream = structured_test_logger("tests.options.transport")
    events = _Events()
    logger.addHandler(events)
    throttled = httpx.Response(
        429,
        headers={"Content-Type": _MEDIA, "Retry-After": "3"},
        json={"error": {"code": "private-code", "type": "private-type", "message": _MARK}},
    )
    success = httpx.Response(200, json={"result": "ok"})
    responses = iter((throttled, success))
    delays: list[float] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/public":
            return httpx.Response(200, json={"result": "visible-response"})
        assert request.url.params["q"] == "private-query"
        assert request.headers["X-Test"] == "private-header"
        assert b"private-key" in request.content
        return next(responses)

    def extract(response: ResponseContext[object]) -> dict[str, object]:
        assert isinstance(response.payload, dict)
        return _echo(response)

    async def sleep(delay: float) -> None:
        delays.append(delay)
        await ordinary()

    async def ordinary() -> None:
        await executor.request_json(
            "POST",
            "https://service.test/public",
            stage="ordinary",
            json_body={"input": "visible-request"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        executor = HttpExecutor(
            client, RetryPolicy(2, 0, 0, 5), provider_name="sample", logger=logger, sleep=sleep
        )
        with wire_decode_counts(throttled, success) as counts:
            result = await executor.request_json(
                "POST",
                _URL,
                stage="search",
                params={"q": "private-query"},
                headers={"X-Test": "private-header"},
                json_body={"nested": {"private-key": [_MARK, "private-array"]}},
                response_diagnostics=extract,
                private_options=True,
            )
        await ordinary()

    assert result == {"result": "ok"}
    assert counts == [1, 1]
    assert delays == [3]
    _assert_clean(events.events[0])
    _assert_clean(events.events)
    _assert_clean(stream.getvalue())
    assert stream.getvalue().count("visible-response") == 2
    assert stream.getvalue().count("visible-request") == 2
    [retry] = events.fields("http_retrying")
    assert retry["attempt"] == 1
    assert retry["category"] == "status"
    assert retry["delay_source"] == "retry_after"
    assert retry["received"] == 2
    assert retry["status"] == retry["http_status"] == 429
    assert retry["response_bytes"] == len(throttled.content)
    completed = events.fields("http_attempt_completed")
    assert [row["attempt"] for row in completed if row["stage"] == "search"] == [1, 2]


def _assert_private_failure(error: ExecutionFailure) -> None:
    _assert_clean((str(error), error.args, vars(error)))
    assert error.__cause__ is error.__context__ is None


@pytest.mark.parametrize("raised", [True, False])
@pytest.mark.parametrize("retryable", [True, False])
async def test_private_inspection_takes_precedence_over_status(
    retryable: bool, raised: bool
) -> None:
    logger, stream = structured_test_logger("tests.options.inspector")
    events = _Events()
    logger.addHandler(events)
    status = 400 if retryable else 503
    rejected = ProviderResponseFailure(
        "private-provider",
        "private-stage",
        status_code=418,
        retryable=retryable,
        safe_reason="private-reason",
        diagnostics={
            "upstream_code": "private-code",
            "brightdata_error_code": "timeout",
            "upstream_message": DiagnosticText(_MARK, 64),
            "rejected": 1,
            "rejection_counts": {"missing_url": 1},
        },
    )
    rejected.reason = "private-text"
    rejected.args = ("private-args",)

    def inspect(response: ResponseContext[object]) -> ProviderResponseFailure:
        if raised:
            raise rejected
        return rejected

    body = b'{"error":"private-error"}'
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(status, content=body))
    ) as client:
        executor = HttpExecutor(
            client, RetryPolicy(2, 0, 0, 5), provider_name="sample", logger=logger
        )
        with pytest.raises(ProviderResponseFailure) as caught:
            await executor.request_json(
                "GET",
                _URL,
                stage="search",
                private_options=True,
                response_inspector=inspect,
                response_diagnostics=_echo,
            )
    failure = caught.value
    _assert_clean(events.events)
    _assert_clean(stream.getvalue())
    _assert_private_failure(failure)
    assert failure.status_code == failure.diagnostics["status"] == status
    assert failure.retryable is retryable
    assert failure.diagnostics["rejection_counts"] == {"missing_url": 1}
    assert "brightdata_error_code" not in failure.diagnostics
    assert failure.diagnostics["category"] == "provider_response"
    assert failure.diagnostics["semantic_result"] == "error"
    assert len(events.fields("http_retrying")) == int(retryable)
    [terminal] = events.fields("http_failed")
    assert terminal["attempt"] == (2 if retryable else 1)
    assert terminal["retryable"] is retryable
    assert rejected.reason == "private-text"


@pytest.mark.parametrize("mode", ["transport", "status", "decode", "bounded"])
async def test_private_failure_has_no_exception_chain(mode: str) -> None:
    logger, stream = structured_test_logger("tests.options.failure")
    events = _Events()
    logger.addHandler(events)

    def respond(request: httpx.Request) -> httpx.Response:
        if mode == "transport":
            raise httpx.ReadTimeout(str(request.url), request=request)
        return httpx.Response(
            429 if mode == "status" else 200,
            headers={"Content-Type": _MEDIA},
            content=b"private-malformed",
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        executor = HttpExecutor(
            client, RetryPolicy(2, 0, 0, 5), provider_name="sample", logger=logger
        )
        with pytest.raises(ExecutionFailure) as caught:
            await executor.request_json(
                "GET",
                _URL,
                stage="search",
                private_options=True,
                max_response_bytes=2 if mode == "bounded" else None,
                response_diagnostics=_echo,
            )
    error = caught.value
    _assert_private_failure(error)
    _assert_clean(events.events)
    _assert_clean(stream.getvalue())
    [terminal] = events.fields("http_failed")
    assert terminal["attempt"] == (2 if mode in {"status", "transport"} else 1)
    if mode == "status":
        assert isinstance(error, HttpStatusFailure)
        assert error.status_code == 429
    elif mode == "transport":
        assert terminal["category"] == "transport"
    else:
        assert isinstance(error, ProtocolFailure)
        assert error.diagnostics["response_bytes"] == len(b"private-malformed")


@pytest.mark.parametrize("mode", ["protocol", "inspector", "value", "success"])
async def test_private_deferred_decoder_preserves_classification(mode: str) -> None:
    logger, stream = structured_test_logger("tests.options.decoder")
    events = _Events()
    logger.addHandler(events)
    decoded: list[bytes] = []

    def decode(response: httpx.Response) -> object:
        decoded.append(response.content)
        if mode == "protocol":
            raise ProtocolFailure(
                ErrorCode.PROTOCOL_ERROR,
                "private-message",
                reason="private-reason",
                diagnostics={"category": "invalid_envelope", "upstream_code": _MARK},
            ) from ValueError(_MARK)
        if mode == "inspector":
            raise ProviderResponseFailure(
                "private-provider",
                "private-stage",
                status_code=418,
                retryable=False,
                safe_reason="private-reason",
                diagnostics={"upstream_message": _MARK},
            )
        if mode == "value":
            raise ValueError(_MARK)
        return "ok"

    response = httpx.Response(200, content=b"private-response")
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: response)) as client:
        executor = HttpExecutor(
            client, RetryPolicy(2, 0, 0, 5), provider_name="sample", logger=logger
        )
        call = executor.request_json(
            "POST",
            _URL,
            stage="search",
            private_options=True,
            response_decoder=decode,
            response_diagnostics=_echo,
        )
        if mode == "success":
            assert await call == "ok"
        else:
            with pytest.raises(ExecutionFailure) as caught:
                await call
            _assert_private_failure(caught.value)
            if mode == "inspector":
                assert isinstance(caught.value, ProviderResponseFailure)
                assert caught.value.status_code == 200
            else:
                assert isinstance(caught.value, ProtocolFailure)
    assert decoded == [b"private-response"]
    _assert_clean(events.events)
    _assert_clean(stream.getvalue())
    [diagnostic] = events.fields("provider_response_diagnostic")
    assert diagnostic["status"] == 200
    assert diagnostic["response_bytes"] == len(decoded[0])
    assert diagnostic["semantic_result"] == ("success" if mode == "success" else "error")
    if mode == "protocol":
        assert diagnostic["category"] == "invalid_envelope"


async def test_private_cancelled_stream_closes_and_records_partial_size() -> None:
    logger, stream = structured_test_logger("tests.options.cancelled")
    events = _Events()
    logger.addHandler(events)
    started, closed = asyncio.Event(), asyncio.Event()

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"private-partial"
            started.set()
            await asyncio.Event().wait()

        async def aclose(self) -> None:
            closed.set()

    response = httpx.Response(200, headers={"Content-Type": _MEDIA}, stream=Body())
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: response)) as client:
        executor = HttpExecutor(
            client, RetryPolicy(2, 0, 0, 5), provider_name="sample", logger=logger
        )
        task = asyncio.create_task(
            executor.request_json(
                "GET", _URL, stage="search", private_options=True, max_response_bytes=100
            )
        )
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    assert closed.is_set()
    _assert_clean(events.events)
    _assert_clean(stream.getvalue())
    [partial] = events.fields("provider_response_diagnostic")
    assert partial["category"] == "cancelled"
    assert partial["response_bytes"] == len(b"private-partial")
    assert not events.fields("http_retrying")


@pytest.mark.parametrize("mode", ["text", "xml"])
async def test_private_text_and_xml_preserve_decoding_and_preview_opt_out(mode: str) -> None:
    logger, stream = structured_test_logger("tests.options.text")
    events = _Events()
    logger.addHandler(events)
    response = httpx.Response(200, text="<root>private-result</root>")
    inspected: list[object] = []

    def extract(context: ResponseContext[object]) -> dict[str, object]:
        inspected.append(context.payload)
        return _echo(context)

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: response)) as client:
        executor = HttpExecutor(
            client, RetryPolicy(1, 0, 0, 5), provider_name="sample", logger=logger
        )
        request = executor.request_text if mode == "text" else executor.request_xml
        with wire_decode_counts(response) as counts:
            result = await request(
                "POST",
                _URL,
                stage="search",
                private_options=True,
                json_body={"input": _MARK},
                response_diagnostics=extract,
            )
        assert inspected == [result]
        assert counts == [int(mode == "xml")]
        await request(
            "POST",
            "https://service.test/public",
            stage="ordinary",
            preview_bodies=False,
            json_body={"input": _MARK},
        )
    _assert_clean(events.events)
    _assert_clean(stream.getvalue())


async def test_recorders_snapshot_nested_values_and_private_flags() -> None:
    executor = RecordingHttpExecutor(json_responses=[{}], text_responses=["text", "<root/>"])
    body = {"field": ["before"]}
    params = {"query": ["q"]}
    headers = {"key": "header"}
    for request in (executor.request_json, executor.request_text, executor.request_xml):
        await request(
            "POST",
            _URL,
            stage="search",
            headers=headers,
            params=params,
            json_body=body,
            private_options=True,
            preview_bodies=False,
        )
    body["field"].clear()
    params["query"].clear()
    headers.clear()
    assert [r.response_mode for r in executor.requests] == ["json", "text", "xml"]
    for recorded in executor.requests:
        assert recorded.private_options is True
        assert recorded.preview_bodies is False
        assert recorded.json_body == {"field": ["before"]}
        assert recorded.headers == {"key": "header"}
        assert recorded.params == {"query": ["q"]}


@pytest.mark.parametrize("kind", ["model", "equal", "options", "both", "configured"])
async def test_search_model_rejection_is_private_and_does_not_change_fetch(kind: str) -> None:
    logger, stream = structured_test_logger(f"tests.options.rejected.{kind}")
    events = _Events()
    logger.addHandler(events)
    settings: dict[str, object] = {"private-setting": _MARK}
    default = LLMInvocation("main", "trusted", settings if kind == "configured" else {})
    entry = SearchEntry(extra_body=settings if kind != "configured" else None)
    fetch = LLMInvocation("main", "fetch-model", {"temperature": 0.5})
    attempts: list[dict[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        attempts.append(body)
        if body["model"] == "fetch-model":
            return httpx.Response(200, json={"choices": [{"message": {"content": "visible"}}]})
        return httpx.Response(200, json={"error": {"type": _MARK, "message": _MARK}})

    policy = RetryPolicy(2, 0, 0, 1)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        adapter = OpenAIChatCompletionsClient(
            name="main",
            api_url="https://service.test",
            secret=SecretValue("fixture"),
            executor=HttpExecutor(http, policy, provider_name="main", logger=logger),
            retry_policy=policy,
            logger=logger,
        )
        stages = make_llm_stages(
            {"main": adapter},
            judge=fetch,
            safety=fetch,
            content_clean=fetch,
            focus_summary=fetch,
            logger=logger,
        )
        view = search_view(
            llm_instance(pooled_test_llm(adapter), default, endpoint="chat_completions")
        )
        if kind in {"model", "equal", "both"}:
            model = default.model if kind == "equal" else _MARK
            override = {"model": model, **(settings if kind == "both" else {})}
            with pytest.raises(InputFailure) as legacy:
                parse_search_request({"question": "x", "providers": {"main": [override]}})
            _assert_clean(str(legacy.value))
            invalid = SearchEntry(extra_body=override)
            with pytest.raises(InputFailure) as protected:
                prepare_plan(SearchRequest(question="x", providers={"main": (invalid,)}), view)
            _assert_clean(str(protected.value))
            assert not attempts
        request = SearchRequest(question="question", providers={"main": (entry,)})
        [planned] = prepare_plan(request, view).calls
        assert isinstance(planned, LLMCall)
        call = planned.invocation
        assert call.options_supplied == (entry.extra_body is not None)
        assert call.private and call.model == "trusted"
        assert (
            adapter.prepare_request(call, [{"role": "user", "content": "x"}]).preview_body is None
        )
        with pytest.raises(ProtocolFailure) as caught:
            await llm_search_markdown(
                planned.client, call, "question", "web", logger=logger, monotonic=time.monotonic
            )
        _assert_private_failure(caught.value)
        assert caught.value.diagnostics["category"] == "provider_response"
        assert len(events.fields("llm_stage_failed")) == 1
        assert await stages.content_clean("unrelated") == "visible"

    assert [body["model"] for body in attempts] == [call.model, call.model, "fetch-model"]
    assert attempts[0] == attempts[1]
    assert attempts[-1]["temperature"] == 0.5 and "private-setting" not in attempts[-1]
    _assert_clean(events.events)
    _assert_clean(stream.getvalue())
    assert "extra_body_keys=temperature" in stream.getvalue()
    assert "visible" in stream.getvalue()


async def test_private_diagnostic_fault_keeps_payload_and_plain_previews() -> None:
    logger, stream = structured_test_logger("tests.options.projection")
    events = _Events()
    logger.addHandler(events)
    projections = 0

    def broken(context: ResponseContext[object]) -> dict[str, object]:
        nonlocal projections
        projections += 1
        raise ValueError(context.payload)

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=request.content, headers={"Content-Type": _MEDIA})

    payload = {"private-setting": _MARK}
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        executor = HttpExecutor(
            http, RetryPolicy(1, 0, 0, 5), provider_name="sample", logger=logger
        )
        result = await executor.request_json(
            "POST",
            _URL,
            stage="search",
            json_body=payload,
            response_diagnostics=broken,
            private_options=True,
        )
        assert result == payload and projections == 1
        _assert_clean(events.events)
        _assert_clean(stream.getvalue())
        plain = {"query": "visible-follow-up"}
        follow_up = await executor.request_json(
            "POST", "https://service.test/plain", stage="search", json_body=plain
        )
        assert follow_up == plain

    private, public = events.fields("upstream_body_preview")
    for side in ("request_body_preview", "response_body_preview"):
        assert private[side] is None
        assert "visible-follow-up" in str(public[side])
    assert stream.getvalue().count("visible-follow-up") == 2
