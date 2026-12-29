import asyncio
import json
import logging
import tomllib
from contextlib import aclosing
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

from agent_search_gateway.concurrency import CapacityGate
from agent_search_gateway.config import AgentCredential
from agent_search_gateway.config.resolve import ResolvedConfig, resolve_config
from agent_search_gateway.contracts.execution import AgentInvocation
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.options import (
    OptionError,
    PreparedOptions,
)
from agent_search_gateway.contracts.requests import SearchEntry, SearchRequest, parse_fetch_request
from agent_search_gateway.contracts.results import URLFetchCandidate
from agent_search_gateway.credentials.pool import (
    CredentialMember,
    CredentialPool,
    CredentialReservation,
)
from agent_search_gateway.credentials.rate_limit import (
    RateGate,
    ResolvedRatePolicy,
    SelectionBudget,
)
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ConfigFailure, ErrorCode, ExecutionFailure, InputFailure
from agent_search_gateway.fetch import generated as generated_fetch
from agent_search_gateway.fetch.options import FetchPreflight
from agent_search_gateway.fetch.parser import parse_fetch_markdown
from agent_search_gateway.input_limits import TRUNCATION_MARKER, PreparedInput, TruncatableMessage
from agent_search_gateway.providers.agent import antigravity_cli
from agent_search_gateway.providers.agent.runner import AgentLaunch, AntigravityRunner
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime.assembly import Runtime
from agent_search_gateway.runtime.bindings import build_bindings
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.url_normalization import normalize_url
from tests.runtime.conftest import configured_capacity, only_member, openalex_response
from tests.support.agent_cli import process_is_alive, wait_for_json, write_fake_cli
from tests.support.controlled import ManualClock
from tests.support.instance_config import (
    PROCESSOR_TOML,
    PUBLIC_POOL_TOML,
    runtime_config,
    runtime_environment,
)
from tests.support.instance_gateway import CountingAsyncClient
from tests.support.search_markdown import web_markdown


def _agent_instances(command: Path, **settings: object) -> ResolvedConfig:
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    data["providers"]["antigravity"] = {
        "instances": settings.pop(
            "instances",
            [
                {"interface": "web", "name": "default", "enabled": True},
                {"interface": "web", "name": "pinned", "enabled": True, "model": "pin"},
            ],
        ),
        "credentials": [{"command": str(command), "max_concurrency": 1, **settings}],
    }
    data["input_limits"] = {"agent_prompt_bytes": 4096}
    return resolve_config(data, builtin_definitions(), {"POST_KEY": "synthetic"})


async def test_two_instances_share_a_single_antigravity_start_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready = tmp_path / "ready.json"
    command = write_fake_cli(
        tmp_path,
        f"""
        if "--model" not in sys.argv:
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            target = Path({str(ready)!r})
            pending = target.with_suffix(".tmp")
            pending.write_text(json.dumps({{"pid": os.getpid(), "child": child.pid}}))
            pending.replace(target)
            time.sleep(60)
        print(json.dumps({{"status": "SUCCESS", "response": sys.argv[-1]}}))
        """,
    )
    config = _agent_instances(command)
    async with aclosing(
        await build_bindings(config, http_client_factory=CountingAsyncClient)
    ) as bindings:
        keys = tuple(InstanceKey("antigravity", name) for name in ("default", "pinned"))
        assert tuple(bindings.search_view) == keys
        first, second = bindings.search_view.values()
        runner = first.target
        assert isinstance(runner, AntigravityRunner) and runner is second.target
        waiting = asyncio.Event()
        capacity = configured_capacity(runner)
        wait_available = capacity.wait_until_available

        async def wait() -> None:
            waiting.set()
            await wait_available()

        monkeypatch.setattr(capacity, "wait_until_available", wait)
        starts: list[tuple[str, ...]] = []
        spawn = asyncio.create_subprocess_exec

        async def observe(*args: str, **kwargs: Any) -> asyncio.subprocess.Process:
            if starts:
                state = json.loads(ready.read_text())
                assert not process_is_alive(state["pid"])
                assert not process_is_alive(state["child"])
            starts.append(args[7:])
            return await spawn(*args, **kwargs)

        monkeypatch.setattr(asyncio, "create_subprocess_exec", observe)
        async with asyncio.timeout(8), asyncio.TaskGroup() as group:
            running = group.create_task(runner(first.resolved.model, []))
            await wait_for_json(ready)
            queued = group.create_task(runner(second.resolved.model, []))
            await waiting.wait()
            assert starts == [()] and not queued.done()
            running.cancel()
        assert running.cancelled()
        assert queued.result() == "pin"
        assert starts == [(), ("--model", "pin")]


@pytest.mark.parametrize("reason", ["spawn_failure", "timeout", "nonzero_exit"])
async def test_agent_instances_recover_after_one_charged_start(
    reason: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = ManualClock()

    def rate(policy: ResolvedRatePolicy, **kwargs: object) -> RateGate:
        return RateGate(policy, monotonic=clock.monotonic, sleep=clock.sleep)

    monkeypatch.setattr("agent_search_gateway.runtime.resources.make_rate_gate", rate)
    monkeypatch.setattr(antigravity_cli, "_HARD_TIMEOUT_MARGIN_SECONDS", 0)
    command = write_fake_cli(
        tmp_path,
        f"""
        if "--model" not in sys.argv:
            print("429 Retry-After: 60", file=sys.stderr, flush=True)
            if {reason!r} == "timeout":
                time.sleep(30)
            sys.exit(1)
        print(json.dumps({{"status":"SUCCESS", "response":sys.argv[-1]}}))
        """,
    )
    starts: list[float] = []
    spawn = asyncio.create_subprocess_exec

    async def observe(*args: str, **kwargs: Any) -> asyncio.subprocess.Process:
        starts.append(clock.now)
        if reason == "spawn_failure" and len(starts) == 1:
            raise FileNotFoundError
        return await spawn(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", observe)
    config = _agent_instances(command, timeout_seconds=1, min_interval_seconds=10)
    async with (
        asyncio.timeout(5),
        aclosing(await build_bindings(config, http_client_factory=CountingAsyncClient)) as bindings,
    ):
        first, second = bindings.search_view.values()
        runner = first.target
        assert isinstance(runner, AntigravityRunner) and runner is second.target
        with pytest.raises(ExecutionFailure) as unfit:
            await runner(first.resolved.model, [{"role": "system", "content": "界" * 4096}])
        assert unfit.value.reason == "input_budget_unfit" and not starts
        with pytest.raises(ExecutionFailure) as failed:
            await runner(first.resolved.model, [])
        assert failed.value.reason == reason
        assert await second.target.try_reserve() is None
        await clock.advance_to(10)
        assert await second.target(second.resolved.model, []) == "pin"
        assert starts == [0, 10]


def _web_runner(runtime: Runtime) -> AntigravityRunner:
    target = runtime.bindings.search_view[InstanceKey("antigravity", "web")].target
    assert isinstance(target, AntigravityRunner)
    return target


def agent_config(command: str, *, model: str | None = None) -> dict[str, object]:
    raw = runtime_config({})
    providers = raw["providers"]
    assert isinstance(providers, dict)
    providers["secondary"]["instances"][0]["enabled"] = False
    providers.update(
        {
            "antigravity": {
                "credentials": [{"command": command, "max_concurrency": 1}],
                "instances": [
                    {
                        "interface": "web",
                        "name": "web",
                        "enabled": True,
                        **({} if model is None else {"model": model}),
                    }
                ],
            }
        }
    )
    return raw


@pytest.mark.parametrize(("strategy", "next_index"), [("round_robin", 1), ("fill_first", 0)])
async def test_equal_commands_keep_independent_limits_in_a_shared_pool(
    strategy: str, next_index: int
) -> None:
    data = agent_config("agy")
    providers = data["providers"]
    assert isinstance(providers, dict)
    settings = providers["antigravity"]
    settings["credential_strategy"] = strategy
    settings["instances"].append({"name": "reader", "interface": "fetch"})
    settings["credentials"] = [
        {"command": "agy", "max_concurrency": 1, "min_interval_seconds": 1},
        {"command": "agy", "max_concurrency": 1, "min_interval_seconds": 2},
    ]
    config = resolve_config(data, builtin_definitions(), runtime_environment())
    async with aclosing(
        await build_bindings(config, http_client_factory=CountingAsyncClient)
    ) as views:
        runner = views.search_view[InstanceKey("antigravity", "web")].target
        reader = views.fetch_view[InstanceKey("antigravity", "reader")].target
        assert isinstance(runner, AntigravityRunner) and reader is runner
        first = await runner.try_reserve()
        assert first is not None and first.index == 0
        try:
            second = await reader.try_reserve()
            assert second is not None and second.index == 1
            try:
                assert first.member.rate is not second.member.rate
                assert await runner.try_reserve() is None
            finally:
                await second.release()
        finally:
            await first.release()
        for expected in (0, next_index):
            ticket = await runner.try_reserve()
            assert ticket is not None and ticket.index == expected
            await ticket.release()


async def test_single_agent_launch_uses_the_provider_credential_pool(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="agent_search_gateway")
    calls = tmp_path / "calls"
    command = write_fake_cli(
        tmp_path,
        f"""
        with Path({str(calls)!r}).open("a") as log:
            print(sys.argv[-1], file=log)
        if sys.argv[-1] == "search":
            sys.exit(1)
        print(json.dumps({{"status": "SUCCESS", "response": "## Content\\nbody"}}))
        """,
    )
    raw = agent_config(str(command), model="search")
    providers = raw["providers"]
    assert isinstance(providers, dict)
    providers["antigravity"]["instances"].append(
        {"interface": "fetch", "name": "reader", "model": "body", "enabled": True}
    )
    raw["retry"] = {"max_attempts": 3}
    config = resolve_config(raw, builtin_definitions(), runtime_environment())
    async with aclosing(
        await Runtime.build(
            config, RuntimePaths.from_home(tmp_path), http_client_factory=CountingAsyncClient
        )
    ) as runtime:
        reader = runtime.bindings.fetch_view[InstanceKey("antigravity", "reader")]
        assert reader.target is _web_runner(runtime)
        assert not calls.exists()
        with pytest.raises(ExecutionFailure) as failure:
            await runtime.search_orchestrator.search(
                SearchRequest(question="q"), request_id="11111111"
            )
        assert failure.value.code is ErrorCode.ALL_PROVIDERS_FAILED
        assert calls.read_text().splitlines() == ["search"]

        fetch = reader.fetch_provider()
        ticket = await fetch.try_reserve_fetch()
        assert ticket is not None
        try:
            candidate = await fetch.fetch_reserved(
                normalize_url("https://example.test"), ticket, SelectionBudget(1)
            )
        finally:
            await ticket.release()
        assert candidate.raw_content == "body"
        assert calls.read_text().splitlines() == ["search", "body"]

    lifecycle = ("quota_acquired", "credential_selected", "rate_gate_acquired", "quota_released")
    events = [
        (event, fields.get("namespace"), fields.get("credential_index"))
        for record in caplog.records
        if (event := getattr(record, "gateway_event", None)) in lifecycle
        and (fields := getattr(record, "gateway_fields", {})).get("provider") == "antigravity"
    ]
    assert events == [(event, "agent", 0) for event in lifecycle] * 2


@pytest.mark.parametrize("model", [None, "pinned-model"])
async def test_runtime_agent_search_uses_configured_cli_without_llm_transport(
    tmp_path: Path,
    model: str | None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="agent_search_gateway")
    evidence = tmp_path / "argv.json"
    command = write_fake_cli(
        tmp_path,
        f"""
        Path({str(evidence)!r}).write_text(json.dumps(sys.argv[1:]))
        print(json.dumps({{"status": "SUCCESS", "response": {web_markdown()!r}}}))
    """,
    )
    http_calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        http_calls.append(request)
        return httpx.Response(500)

    resolved = resolve_config(
        agent_config(str(command), model=model), builtin_definitions(), runtime_environment()
    )
    runtime = await Runtime.build(
        resolved,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    try:
        assert not evidence.exists()
        path = Path(
            await runtime.search_orchestrator.search(
                SearchRequest(question="q"), request_id="11111111"
            )
        )
        assert (
            path.read_bytes()
            == b'{"type":"web","url":"https://example.test/web","abstract":"Agent result"}\n'
        )
        argv = json.loads(evidence.read_text())
        assert argv[0] == "-p" and argv[2:6] == [
            "--output-format",
            "json",
            "--print-timeout",
            "300s",
        ]
        assert argv[6:] == ([] if model is None else ["--model", model])
        assert not http_calls
        events = [
            record
            for record in caplog.records
            if getattr(record, "gateway_event", None) == "agent_process_diagnostic"
        ]
        assert len(events) == 1
        fields = getattr(events[0], "gateway_fields", {})
        assert fields["provider"] == "antigravity" and fields["model"] == model
        assert fields["stage"] == "agent_process"
        assert configured_capacity(_web_runner(runtime)).max_observed_in_use == 1
        assert (
            configured_capacity(
                runtime.bindings.directory[InstanceKey("primary", "processing")].target
            ).max_observed_in_use
            == 0
        )
    finally:
        await runtime.aclose()


async def test_runtime_applies_configured_agent_prompt_limit(tmp_path: Path) -> None:
    evidence = tmp_path / "prompt-size"
    command = write_fake_cli(
        tmp_path,
        f"""
        prompt = sys.argv[sys.argv.index("-p") + 1]
        Path({str(evidence)!r}).write_text(str(len(prompt.encode("utf-8"))))
        print(json.dumps({{"status": "SUCCESS", "response": {web_markdown()!r}}}))
        """,
    )
    raw = agent_config(str(command))
    raw["input_limits"] = {"agent_prompt_bytes": 4096}
    runtime = await Runtime.build(
        resolve_config(raw, builtin_definitions(), runtime_environment()),
        RuntimePaths.from_home(tmp_path),
        http_client_factory=CountingAsyncClient,
    )
    try:
        await runtime.search_orchestrator.search(
            SearchRequest(question="q界" * 2048), request_id="11111111"
        )
        assert int(evidence.read_text()) <= 4096
    finally:
        await runtime.aclose()


@pytest.mark.parametrize("command", ["bin/agy", "./bin/agy", "agy"])
async def test_runtime_anchors_agent_paths_before_invocation_cwd_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
) -> None:
    write_fake_cli(
        tmp_path / "bin",
        'print(json.dumps({"status": "SUCCESS", "response": os.getcwd()}))',
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    resolved = resolve_config(agent_config(command), builtin_definitions(), runtime_environment())
    async with aclosing(
        await Runtime.build(
            resolved, RuntimePaths.from_home(tmp_path), http_client_factory=CountingAsyncClient
        )
    ) as runtime:
        runner = _web_runner(runtime)
        later_cwd = tmp_path / "later"
        later_cwd.mkdir()
        monkeypatch.chdir(later_cwd)
        invocation_cwd = Path(await runner(None, []))
        assert invocation_cwd.is_absolute()
        assert invocation_cwd not in (tmp_path, later_cwd)
        assert invocation_cwd.name.startswith("agent-search-")
        assert not invocation_cwd.exists()
        assert configured_capacity(runner).in_use == 0


async def test_runtime_binds_one_agent_and_does_not_retry_or_invoke_unselected_agent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_OPTION_A", "a-option")
    monkeypatch.setenv("AGENT_OPTION_B", "b-option")
    evidence = tmp_path / "calls.jsonl"
    for alias, timeout in [("antigravity", 7), ("second", 9)]:
        command = write_fake_cli(
            tmp_path,
            f"""
            with Path({str(evidence)!r}).open("a") as output:
                output.write(json.dumps({{"alias": {alias!r}, "argv": sys.argv[1:],
                    "a": os.environ.get("AGENT_OPTION_A"), "b": os.environ.get("AGENT_OPTION_B"),
                    "pid": os.getpid()}}) + "\\n")
            time.sleep(0.01)
            sys.exit(7)
        """,
            name=alias,
        )
        if alias == "antigravity":
            selected = {
                "credentials": [
                    {
                        "command": str(command),
                        "timeout_seconds": timeout,
                        "pass_env": ["AGENT_OPTION_A"],
                    }
                ],
                "instances": [{"interface": "web", "name": "web", "enabled": True}],
            }
        else:
            unselected = {
                "credentials": [
                    {
                        "command": str(command),
                        "timeout_seconds": timeout,
                        "pass_env": ["AGENT_OPTION_B"],
                    }
                ],
                "instances": [{"interface": "web", "name": "web", "enabled": True, "model": "pin"}],
            }
    raw = agent_config("unused")
    declarations = raw["providers"]
    assert isinstance(declarations, dict)
    declarations["antigravity"] = selected
    declarations["second"] = unselected
    with pytest.raises(
        ConfigFailure, match=r'^providers\[3\] must be a known provider or type "llm"$'
    ):
        resolve_config(raw, builtin_definitions(), runtime_environment())
    del declarations["second"]
    raw["retry"] = {"max_attempts": 3}
    runtime = await Runtime.build(
        resolve_config(raw, builtin_definitions(), runtime_environment()),
        RuntimePaths.from_home(tmp_path),
        http_client_factory=CountingAsyncClient,
    )
    try:
        with pytest.raises(InputFailure):
            await runtime.search_orchestrator.search(
                SearchRequest(question="q", providers={"absent": (SearchEntry("web"),)}),
                request_id="11111111",
            )
        assert not evidence.exists()
        with pytest.raises(ExecutionFailure):
            await runtime.search_orchestrator.search(
                SearchRequest(
                    question="q",
                    providers={"antigravity": (SearchEntry("web"), SearchEntry("web"))},
                ),
                request_id="11111111",
            )
        first = [json.loads(line) for line in evidence.read_text().splitlines()]
        assert len(first) == 2 and {row["alias"] for row in first} == {"antigravity"}
        assert len({row["pid"] for row in first}) == 2
        assert all(row["a"] == "a-option" and row["b"] is None for row in first)
        assert all(row["argv"][5] == "7s" and "--model" not in row["argv"] for row in first)
        with pytest.raises(InputFailure):
            await runtime.search_orchestrator.search(
                SearchRequest(question="q", providers={"second": (SearchEntry("web"),)}),
                request_id="22222222",
            )
        assert len(evidence.read_text().splitlines()) == 2
        assert only_member(_web_runner(runtime)).capacity is None
    finally:
        await runtime.aclose()

    # Rebuild this single-member provider with the other command.
    declarations["antigravity"] = unselected
    rebuilt = await Runtime.build(
        resolve_config(raw, builtin_definitions(), runtime_environment()),
        RuntimePaths.from_home(tmp_path),
        http_client_factory=CountingAsyncClient,
    )
    try:
        with pytest.raises(ExecutionFailure):
            await rebuilt.search_orchestrator.search(
                SearchRequest(question="q", providers={"antigravity": (SearchEntry("web"),)}),
                request_id="33333333",
            )
        calls = evidence.read_text().splitlines()
        assert len(calls) == 3
        last = json.loads(calls[-1])
        assert last["argv"][5:] == ["9s", "--model", "pin"]
        assert last["a"] is None and last["b"] == "b-option"
    finally:
        await rebuilt.aclose()


async def test_agent_rate_is_shared_by_models_with_configured_wait_budget(
    tmp_path: Path,
) -> None:
    command = write_fake_cli(
        tmp_path, 'print(json.dumps({"status": "SUCCESS", "response": sys.argv[-1]}))'
    )
    raw = agent_config(str(command))
    provider = {
        "credentials": [
            {"command": str(command), "min_interval_seconds": 60, "timeout_seconds": 120}
        ],
        "instances": [
            {"interface": "web", "name": name, "model": name, "enabled": True}
            for name in ("first-model", "second-model")
        ],
    }
    providers = raw["providers"]
    assert isinstance(providers, dict)
    providers.update({"antigravity": provider})
    raw["retry"] = {"request_timeout_seconds": 0.01}
    resolved = resolve_config(raw, builtin_definitions(), runtime_environment())
    async with (
        asyncio.timeout(2),
        aclosing(
            await build_bindings(resolved, http_client_factory=CountingAsyncClient)
        ) as bindings,
    ):
        first, second = bindings.search_view.values()
        runner = first.target
        assert isinstance(runner, AntigravityRunner)
        assert second.target is runner
        assert await runner(first.resolved.model, []) == "first-model"
        with pytest.raises(ExecutionFailure) as expired:
            await runner(second.resolved.model, [])
        assert expired.value.reason == "rate_limit_wait_timeout"
        async with aclosing(
            await build_bindings(resolved, http_client_factory=CountingAsyncClient)
        ) as rebuilt:
            fresh = rebuilt.search_view[second.resolved.key]
            assert isinstance(fresh.target, AntigravityRunner)
            assert await fresh.target(fresh.resolved.model, []) == "second-model"


async def test_runtime_build_is_lazy_and_closes_only_http_resources_once(tmp_path: Path) -> None:
    clients: list[CountingAsyncClient] = []

    def factory(**kwargs: object) -> httpx.AsyncClient:
        client = CountingAsyncClient()
        clients.append(client)
        return client

    resolved = resolve_config(
        agent_config("/not-installed/agy"), builtin_definitions(), runtime_environment()
    )
    runtime = await Runtime.build(
        resolved, RuntimePaths.from_home(tmp_path), http_client_factory=factory
    )
    await runtime.aclose()
    await runtime.aclose()
    assert clients and all(client.close_calls == 1 for client in clients)


async def test_runtime_paper_priority_uses_only_configured_academic_sources(
    tmp_path: Path,
) -> None:
    raw = agent_config("/not-installed/agy")
    providers = raw["providers"]
    assert isinstance(providers, dict)
    providers.update(
        {
            "openalex": {
                "instances": [
                    {"name": "works", "interface": "academic", "endpoint": "works", "enabled": True}
                ],
                "credentials": [{"api_key_env": "ENV_A"}],
            },
            "crossref": {
                "instances": [
                    {"name": "works", "interface": "academic", "endpoint": "works", "enabled": True}
                ],
                "credentials": [{}],
            },
        }
    )
    providers["secondary"]["instances"][0]["enabled"] = True
    hosts: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if request.url.host == "api.openalex.org":
            return openalex_response("shared")
        assert request.url.host == "api.crossref.org"
        item = {"DOI": "10.1234/shared", "title": ["Alternate title"]}
        return httpx.Response(200, json={"message": {"items": [item]}})

    runtime = await Runtime.build(
        resolve_config(
            raw,
            builtin_definitions(),
            runtime_environment(),
        ),
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    try:
        search = runtime.search_orchestrator
        assert search._paper_aggregator._priority == {"openalex": 0, "crossref": 1}
        path = await search.search(
            SearchRequest(
                keywords=("shared",),
                question="Find shared",
                providers={
                    "crossref": (SearchEntry("works"),),
                    "openalex": (SearchEntry("works"),),
                },
            ),
            request_id="11111111",
        )
        assert sorted(hosts) == ["api.crossref.org", "api.openalex.org"]
        record = json.loads(Path(path).read_text())
        assert record["type"] == "paper"
        assert record["title"] == "shared"
        assert record["identifiers"]["doi"] == "10.1234/shared"
        assert record["sources"] == ["openalex", "crossref"]
        assert configured_capacity(_web_runner(runtime)).max_observed_in_use == 0
    finally:
        await runtime.aclose()


async def test_runtime_rejects_unknown_resolved_harness(tmp_path: Path) -> None:
    resolved = resolve_config(agent_config("agy"), builtin_definitions(), runtime_environment())
    agent = resolved.providers[-1]
    invalid = replace(agent, name="unknown")
    with pytest.raises(ConfigFailure) as caught:
        await build_bindings(
            replace(resolved, providers=(*resolved.providers[:-1], invalid)),
            http_client_factory=CountingAsyncClient,
        )
    assert caught.value.code is ErrorCode.CONFIG_ERROR


def _clock_runner(
    config: AgentCredential, capacity: CapacityGate, clock: ManualClock, *, limit: int
) -> AntigravityRunner:
    rate = RateGate(config.rate_policy, monotonic=clock.monotonic, sleep=clock.sleep)
    launch = AgentLaunch(config.command, config.timeout_seconds, config.pass_env, rate)
    pool = CredentialPool(
        "agent",
        "antigravity",
        [CredentialMember(launch, capacity, rate)],
        request_timeout_seconds=15,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    return AntigravityRunner(pool, request_timeout_seconds=15, prompt_max_bytes=limit)


async def test_antigravity_fetch_consumes_the_same_slot_as_both_search_interfaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = "    code  \n\n"
    command = write_fake_cli(
        tmp_path,
        f"""
        flag = Path({str(tmp_path)!r}) / ('web' if '--model' not in sys.argv else sys.argv[-1])
        if flag.name == "failure":
            print("429 Retry-After: 90", file=sys.stderr)
            sys.exit(1)
        flag.touch()
        while not flag.with_suffix('.release').exists():
            time.sleep(0.005)
        text = '## Content\\n' + {body!r} if flag.name == 'body' else flag.name
        print(json.dumps({{"status": "SUCCESS", "response": text}}))
        """,
    )
    declaration = _agent_instances(
        command,
        min_interval_seconds=3,
        timeout_seconds=7,
        instances=[
            {"interface": "web", "name": "web", "enabled": True},
            {"name": "academic", "enabled": True, "interface": "academic", "model": "papers"},
            {"name": "fetch", "enabled": True, "interface": "fetch", "model": "body"},
        ],
    ).providers[-1]
    (config,) = declaration.credentials
    assert isinstance(config, AgentCredential)
    web, academic, fetch = (instance.invocation for instance in declaration.instances)
    assert isinstance(web, AgentInvocation)
    assert isinstance(academic, AgentInvocation)
    assert isinstance(fetch, AgentInvocation)
    clock = ManualClock()
    assert config.max_concurrency == 1
    capacity = CapacityGate(config.max_concurrency)
    runner = _clock_runner(config, capacity, clock, limit=4096)
    provider = generated_fetch.AgentFetchProvider(runner, fetch, key=declaration.instances[2].key)
    url = normalize_url("https://example.test/page")
    processes: list[asyncio.subprocess.Process] = []
    launches = []
    original = asyncio.create_subprocess_exec

    async def observe(*args: str, **kwargs: Any) -> asyncio.subprocess.Process:
        active = sum(p.returncode is None for p in processes)
        launches.append((clock.now, args[6:], active + 1, capacity.in_use))
        process = await original(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", observe)
    http_rate = RateGate(config.rate_policy, monotonic=clock.monotonic, sleep=clock.sleep)
    transport = httpx.MockTransport(lambda _: httpx.Response(429, headers={"Retry-After": "30"}))

    async def wait_for_start(name: str) -> None:
        while not (tmp_path / name).exists():
            await asyncio.sleep(0.005)

    budget = SelectionBudget(15)
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        first = group.create_task(runner(web.model, []))
        await wait_for_start("web")
        async with httpx.AsyncClient(transport=transport) as client:
            http = HttpExecutor(
                client,
                RetryPolicy(1, 0, 0, 1),
                provider_name="http",
                rate_gate=http_rate,
                monotonic=clock.monotonic,
            )
            with pytest.raises(ExecutionFailure):
                await http.request_json("GET", "https://example.test", stage="web")
        assert http_rate.next_available_in_seconds() == 30
        second = group.create_task(runner(academic.model, []))
        assert await provider.try_reserve_fetch() is None
        waiting = group.create_task(provider.wait_fetch_available(budget))
        while len(clock.sleepers) < 2:
            await asyncio.sleep(0)
        await clock.advance_to(3)
        assert await provider.try_reserve_fetch() is None
        assert len(launches) == 1
        (tmp_path / "web.release").touch()
        assert await first == "web"
        await wait_for_start("papers")
        assert await provider.try_reserve_fetch() is None
        # The Web release may have woken Fetch before Academic claimed the slot.
        # A lost reservation race resumes waiting with the original budget.
        if waiting.done():
            await waiting
            waiting = group.create_task(provider.wait_fetch_available(budget))
            while not clock.sleepers:
                await asyncio.sleep(0)
        (tmp_path / "papers.release").touch()
        assert await second == "papers"
        await clock.advance_to(6)
        await waiting
        ticket = await provider.try_reserve_fetch()
        assert ticket is not None
        third = group.create_task(provider.fetch_reserved(url, ticket, budget))
        await wait_for_start("body")
        await ticket.release()
        assert capacity.in_use == 1
        (tmp_path / "body.release").touch()
        assert await third == URLFetchCandidate(body, body)
        assert budget.waited_seconds == 6
        with pytest.raises(RuntimeError, match="no longer available"):
            await provider.fetch_reserved(url, ticket, budget)

    await clock.advance_to(9)
    with pytest.raises(ExecutionFailure) as failure:
        await runner("failure", [])
    assert failure.value.reason == "nonzero_exit"
    assert launches == [
        (0, ("7s",), 1, 1),
        (3, ("7s", "--model", "papers"), 1, 1),
        (6, ("7s", "--model", "body"), 1, 1),
        (9, ("7s", "--model", "failure"), 1, 1),
    ]
    assert capacity.in_use == 0
    assert http_rate.next_available_in_seconds() == 21


def _agent_fetch(
    command: Path, capacity: CapacityGate, *, limit: int = 4096, clock: ManualClock | None = None
) -> generated_fetch.AgentFetchProvider:
    declaration = _agent_instances(
        command,
        max_concurrency=capacity.limit,
        min_interval_seconds=10,
        pass_env=["INCLUDED"],
        instances=[{"name": "fetch", "interface": "fetch", "enabled": True}],
    ).providers[-1]
    (config,) = declaration.credentials
    assert isinstance(config, AgentCredential)
    runner = _clock_runner(config, capacity, clock or ManualClock(), limit=limit)
    return generated_fetch.AgentFetchProvider(
        runner, AgentInvocation(declaration.name), key=declaration.instances[0].key
    )


@pytest.mark.parametrize(
    ("model", "messages", "reason"),
    [
        (None, [{"role": "user", "content": "PRIVATE\0"}], "input_budget_unfit"),
        (None, [TruncatableMessage("", "界" * 64 + "\0" + "文" * 64)], "input_budget_unfit"),
        ("--PRIVATE", [], "execution_failure"),
        (42, [], "execution_failure"),
        ("界" * 22, [], "input_budget_unfit"),
        (None, [{"role": "user"}], "input_budget_unfit"),
        (None, [{"role": "user", "content": 42}], "input_budget_unfit"),
        (None, [{"role": "", "content": "PRIVATE"}], "input_budget_unfit"),
        (None, [{"role": "system", "content": "a" * 64}], "input_budget_unfit"),
        (None, [{"role": "user", "content": "界" * 19}], "input_budget_unfit"),
    ],
)
async def test_invalid_input_never_waits_for_an_agent_slot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    model: Any,
    messages: Any,
    reason: str,
) -> None:
    gate = CapacityGate(1)
    clock = ManualClock()
    runner = _agent_fetch(tmp_path / "unused", gate, limit=64, clock=clock)._runner
    held = await runner.try_reserve()
    assert held is not None

    async def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("invalid input reached capacity wait or process launch")

    monkeypatch.setattr(antigravity_cli, "_system_argument_limit", lambda: 63)
    monkeypatch.setattr(runner._pool, "wait_available", forbidden)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)
    budget = SelectionBudget(3)
    try:
        with pytest.raises(ExecutionFailure) as caught:
            await runner(model, messages)
        assert caught.value.reason == reason and caught.value.__context__ is None
        assert gate.in_use == 1
        with pytest.raises(ExecutionFailure) as reserved:
            await runner.run_reserved(model, messages, held, budget)
        assert reserved.value.reason == reason and reserved.value.__context__ is None
        assert gate.in_use == 0 and budget.remaining_seconds == 3
        assert clock.now == 0 and not clock.sleepers
    finally:
        await held.release()
    available = await runner.try_reserve()
    assert available is not None
    await available.release()


@pytest.mark.parametrize("reserved", [False, True])
async def test_agent_prepares_multibyte_prompt_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reserved: bool
) -> None:
    gate = CapacityGate(1)
    command = write_fake_cli(
        tmp_path,
        'print(json.dumps({"status": "SUCCESS", "response": sys.argv[2] + sys.argv[-1]}))',
    )
    runner = _agent_fetch(command, gate, limit=64)._runner
    observed: list[int] = []
    prepare = antigravity_cli._prepare_prompt

    def observe(*args: Any, **kwargs: Any) -> PreparedInput:
        observed.append(gate.in_use)
        return prepare(*args, **kwargs)

    monkeypatch.setattr(antigravity_cli, "_prepare_prompt", observe)
    messages = [TruncatableMessage("前", "界" * 64, "后")]
    if reserved:
        ticket = await runner.try_reserve()
        assert ticket is not None
        response = await runner.run_reserved("pin", messages, ticket, SelectionBudget(3))
    else:
        response = await runner("pin", messages)
    assert observed == [int(reserved)]
    assert gate.in_use == 0
    assert response.startswith("[USER]\n前界") and response.endswith("界后pin")
    assert TRUNCATION_MARKER in response and len(response.removesuffix("pin").encode()) <= 64


async def test_agent_fetch_cannot_claim_an_unbound_runner_ticket(tmp_path: Path) -> None:
    gate = CapacityGate(1)
    provider = _agent_fetch(tmp_path / "unused", gate)
    runner = provider._runner
    ticket = await runner.try_reserve()
    assert ticket is not None
    try:
        with pytest.raises(ValueError, match="another instance"):
            await provider.fetch_reserved(
                normalize_url("https://example.test"),
                ticket,
                SelectionBudget(1),
                effective_options=PreparedOptions({}, private=True),
            )
        assert runner.require_reservation(ticket) is ticket
        assert gate.in_use == 1
    finally:
        await ticket.release()
    assert gate.in_use == 0


async def test_agent_checks_reservation_before_invalid_input(tmp_path: Path) -> None:
    gate = CapacityGate(1)
    owner = _agent_fetch(tmp_path / "unused", gate)._runner
    other = _agent_fetch(tmp_path / "unused", gate)._runner
    ticket = await owner.try_reserve()
    assert ticket is not None
    with pytest.raises(ValueError, match="another pool"):
        await other.run_reserved("--invalid", [], ticket, SelectionBudget(1))
    assert gate.in_use == 1
    await ticket.release()
    with pytest.raises(RuntimeError, match="no longer available"):
        await owner.run_reserved("--invalid", [], ticket, SelectionBudget(1))
    assert gate.in_use == 0


async def test_fetch_ticket_cannot_cross_instances_of_the_same_agent(tmp_path: Path) -> None:
    data = agent_config("agy")
    providers = data["providers"]
    assert isinstance(providers, dict)
    settings = providers["antigravity"]
    settings["instances"] = [
        {"name": name, "interface": "fetch", "model": "same"} for name in ("one", "two")
    ]
    script = """
        text = '## Content\\n' + Path(sys.argv[0]).name
        print(json.dumps({"status": "SUCCESS", "response": text}))
    """
    settings["credentials"] = [
        {"command": str(write_fake_cli(tmp_path, script, name=name)), "max_concurrency": 1}
        for name in ("A", "B")
    ]
    config = resolve_config(data, builtin_definitions(), runtime_environment())
    url = normalize_url("https://example.test")
    budget = SelectionBudget(3)
    async with aclosing(
        await build_bindings(config, http_client_factory=CountingAsyncClient)
    ) as bindings:
        owner, other = (
            bindings.fetch_view[InstanceKey("antigravity", name)].fetch_provider()
            for name in ("one", "two")
        )
        first = await owner.try_reserve_fetch()
        assert isinstance(first, CredentialReservation) and first.index == 0
        gate = first.member.capacity
        assert gate is not None and gate.in_use == 1
        with pytest.raises(ValueError, match="another instance"):
            await other.fetch_reserved(url, first, budget)
        assert gate.in_use == 1
        assert (await owner.fetch_reserved(url, first, budget)).raw_content == "A"
        assert gate.in_use == 0
        with pytest.raises(RuntimeError, match="no longer available"):
            await owner.fetch_reserved(url, first, budget)
        second = await other.try_reserve_fetch()
        assert isinstance(second, CredentialReservation) and second.index == 1
        assert (await other.fetch_reserved(url, second, SelectionBudget(3))).raw_content == "B"


async def test_agent_releases_only_its_ticket_when_message_preparation_is_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = CapacityGate(1)
    owner = _agent_fetch(tmp_path / "unused", gate)
    other = _agent_fetch(tmp_path / "unused", CapacityGate(1))
    url = normalize_url("https://example.test")
    ticket = await owner.try_reserve_fetch()
    assert ticket is not None

    def cancel(target: object) -> None:
        assert target == url
        raise asyncio.CancelledError

    monkeypatch.setattr(generated_fetch, "fetch_content_messages", cancel)
    with pytest.raises(ValueError, match="another pool"):
        await other.fetch_reserved(url, ticket, SelectionBudget(1))
    assert gate.in_use == 1
    with pytest.raises(asyncio.CancelledError):
        await owner.fetch_reserved(url, ticket, SelectionBudget(1))
    assert gate.in_use == 0
    with pytest.raises(RuntimeError, match="no longer available"):
        await owner.fetch_reserved(url, ticket, SelectionBudget(1))


async def test_agent_rejects_all_fetch_overrides_and_foreign_reservations(tmp_path: Path) -> None:
    gate = CapacityGate(1)
    provider = _agent_fetch(tmp_path / "missing", gate)
    other = _agent_fetch(tmp_path / "missing", gate)
    url = normalize_url("https://example.test")
    config = _agent_instances(
        tmp_path / "missing", instances=[{"name": "fetch", "interface": "fetch", "enabled": True}]
    )
    async with aclosing(
        await build_bindings(config, http_client_factory=CountingAsyncClient)
    ) as bindings:
        preflight = FetchPreflight(bindings.fetch_view)
        assert preflight.prepare_fetch_options({}, url=url) == {}
        invalid_options: tuple[dict[str, object], ...] = (
            {"model": "other"},
            {"command": "other"},
            {"extra_body": {"model": "other"}},
        )
        for invalid in invalid_options:
            with pytest.raises(InputFailure) as malformed:
                parse_fetch_request(
                    {"url": url, "focus": None, "options": {provider.name: invalid}}
                )
            assert malformed.value.code is ErrorCode.BAD_REQUEST
            assert malformed.value.message == (
                "Invalid fetch options. Use extra_body or instances with names from 'asg status'."
            )
        overrides: tuple[dict[str, object], ...] = (
            {},
            {"extra_body": {}},
            {"extra_body": {"command": "other"}},
            {"instances": {"fetch": {"extra_body": {}}}},
        )
        for override in overrides:
            request = parse_fetch_request(
                {"url": url, "focus": None, "options": {provider.name: override}}
            )
            with pytest.raises(InputFailure) as caught:
                preflight.prepare_fetch_options(request.options, url=url)
            assert caught.value.code is ErrorCode.BAD_REQUEST
            assert caught.value.message == "Invalid provider options"
    ticket = await provider.try_reserve_fetch()
    assert ticket is not None
    with pytest.raises(ValueError, match="another pool"):
        await other.fetch_reserved(url, ticket, SelectionBudget(1))
    assert gate.in_use == 1
    options = PreparedOptions({"model": "other"}, private=True)
    with pytest.raises(OptionError):
        await provider.fetch_reserved(url, ticket, SelectionBudget(1), effective_options=options)
    assert gate.in_use == 0
    with pytest.raises(RuntimeError):
        await provider.fetch_reserved(url, ticket, SelectionBudget(1))
    with pytest.raises(OptionError):
        await provider.fetch(url, effective_options=options)


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        (
            'print(json.dumps({"status": "ERROR", "error": {"code": "LOGIN_REQUIRED"}}))',
            "terminal_status_failure",
        ),
        ("sys.exit(2)", "nonzero_exit"),
        ('print(json.dumps({"status": "SUCCESS", "response": "  "}))', "empty_response"),
    ],
)
async def test_agent_fetch_failure_releases_capacity_but_consumes_one_launch(
    response: str, reason: str, tmp_path: Path
) -> None:
    gate = CapacityGate(1)
    clock = ManualClock()
    provider = _agent_fetch(write_fake_cli(tmp_path, response), gate, clock=clock)
    ticket = await provider.try_reserve_fetch()
    assert ticket is not None
    with pytest.raises(ExecutionFailure) as failure:
        await provider.fetch_reserved(
            normalize_url("https://example.test"), ticket, SelectionBudget(1)
        )
    assert failure.value.reason == reason
    assert gate.in_use == 0
    assert await provider.try_reserve_fetch() is None
    await clock.advance_to(10)
    next_ticket = await provider.try_reserve_fetch()
    assert next_ticket is not None
    await next_ticket.release()
    assert gate.in_use == 0


async def test_agent_fetch_validates_url_prompt_before_charging_and_releases_before_parse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INCLUDED", "yes")
    monkeypatch.setenv("EXCLUDED", "no")
    command = write_fake_cli(
        tmp_path,
        """
        assert "EXCLUDED" not in os.environ
        assert os.environ["INCLUDED"] == "yes"
        assert "--model" not in sys.argv
        print(json.dumps({"status": "SUCCESS", "response": "## Content\\n" + sys.argv[2]}))
        """,
    )
    gate = CapacityGate(1)
    provider = _agent_fetch(command, gate, limit=512)
    ticket = await provider.try_reserve_fetch()
    assert ticket is not None
    long_url = normalize_url("https://example.test/" + "a" * 512)
    with pytest.raises(ExecutionFailure) as failure:
        await provider.fetch_reserved(long_url, ticket, SelectionBudget(1))
    assert failure.value.reason == "input_budget_unfit"
    assert gate.in_use == 0
    observed = []

    def observe(text: str) -> URLFetchCandidate:
        observed.append(gate.in_use)
        return parse_fetch_markdown(text)

    monkeypatch.setattr(generated_fetch, "parse_fetch_markdown", observe)
    url = normalize_url("https://example.test/page?x=1")
    async with asyncio.timeout(2):
        candidate = await provider.fetch(url)
    assert observed == [0]
    assert candidate.raw_content.endswith("[USER]\n" + url)


@pytest.mark.parametrize("cancel", [True, False])
async def test_agent_fetch_launch_race_preserves_remaining_wait_budget_and_capacity(
    tmp_path: Path, cancel: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    command = write_fake_cli(
        tmp_path,
        'print(json.dumps({"status": "SUCCESS", "response": "## Content\\nbody"}))',
    )
    clock = ManualClock()
    gate = CapacityGate(2)
    provider = _agent_fetch(command, gate, clock=clock)
    url = normalize_url("https://example.test")
    ticket = await provider.try_reserve_fetch()
    assert ticket is not None
    # Another invocation starts after the preview but before hand-off to the launcher.
    await provider.fetch(url)

    async def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("the losing launch cannot start another CLI")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)
    budget = SelectionBudget(5)
    budget.charge_wait(3)
    async with asyncio.timeout(2):
        task = asyncio.create_task(provider.fetch_reserved(url, ticket, budget))
        while not clock.sleepers:
            await asyncio.sleep(0)
        assert list(clock.sleepers.values()) == [2]
        assert gate.in_use == 1
        if cancel:
            await clock.advance_to(1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert budget == SelectionBudget(1, 4)
        else:
            await clock.advance_to(2)
            with pytest.raises(ExecutionFailure) as failure:
                await task
            assert failure.value.reason == "rate_limit_wait_timeout"
            assert budget == SelectionBudget(0, 5)
    assert not clock.sleepers and gate.in_use == 0
    await clock.advance_to(10)
    replacement = await provider.try_reserve_fetch()
    assert replacement is not None
    await replacement.release()
    assert gate.in_use == 0


async def test_failed_agent_creation_charges_one_permit_on_the_spawn_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = ManualClock()
    capacity = CapacityGate(1)
    provider = _agent_fetch(tmp_path / "missing", capacity, clock=clock)
    ticket = await provider.try_reserve_fetch()
    assert ticket is not None
    (member,) = provider._runner._pool._members
    rate = member.adapter.rate
    permit = rate.permit
    create = asyncio.create_subprocess_exec
    events: list[str] = []

    async def acquire(**kwargs: Any) -> float:
        waited = await permit(**kwargs)
        events.append("permit")
        asyncio.get_running_loop().call_soon(events.append, "next turn")
        return waited

    async def spawn(*args: str, **kwargs: Any) -> asyncio.subprocess.Process:
        assert capacity.in_use == 1 and rate.next_available_in_seconds() == 10
        events.append("spawn")
        return await create(*args, **kwargs)

    monkeypatch.setattr(rate, "permit", acquire)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    budget = SelectionBudget(0, 5)
    with pytest.raises(ExecutionFailure) as failure:
        await provider.fetch_reserved(normalize_url("https://example.test"), ticket, budget)
    assert failure.value.reason == "spawn_failure"
    assert events == ["permit", "spawn", "next turn"]
    assert budget == SelectionBudget(0, 5) and not clock.sleepers
    assert capacity.in_use == 0 and rate.next_available_in_seconds() == 10
    assert await provider.try_reserve_fetch() is None
