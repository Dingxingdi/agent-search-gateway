import asyncio
import json
import logging
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from agent_search_gateway.concurrency import ProviderQuotaManager
from agent_search_gateway.config import resolve_config
from agent_search_gateway.errors import ConfigFailure, ErrorCode, ExecutionFailure, InputFailure
from agent_search_gateway.models import SearchEntry, SearchRequest
from agent_search_gateway.paths import RuntimePaths
from agent_search_gateway.providers.academic.defaults import build_default_academic_registry
from agent_search_gateway.providers.defaults import build_default_registry
from agent_search_gateway.runtime import Runtime
from tests.runtime.conftest import configured_capacity
from tests.runtime.test_runtime_assembly import _config, _CountingAsyncClient, _environment
from tests.support.agent_cli import write_fake_cli
from tests.support.agent_search import web_markdown


def agent_config(command: str, *, model: str | None = None) -> dict[str, object]:
    raw = _config()
    raw["web_providers"] = {}
    llm = raw["llm_providers"]
    assert isinstance(llm, dict)
    llm["secondary"].pop("search")
    raw["agent_providers"] = {
        "primary": {
            "harness": "antigravity",
            "command": command,
            "max_concurrency": 1,
            "search": {} if model is None else {"model": model},
        }
    }
    return raw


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
        agent_config(str(command), model=model), build_default_registry(), _environment()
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
        assert fields["provider"] == "primary" and fields["model"] == model
        assert fields["stage"] == "agent_process"
        gate = runtime.quotas.get_agent("primary")
        assert gate is not None and gate.max_observed_in_use == 1
        assert configured_capacity(runtime.llm_clients["primary"]).max_observed_in_use == 0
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
        resolve_config(raw, build_default_registry(), _environment()),
        RuntimePaths.from_home(tmp_path),
        http_client_factory=_CountingAsyncClient,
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
    resolved = resolve_config(agent_config(command), build_default_registry(), _environment())
    quotas = ProviderQuotaManager(agent_limits={"primary": 1})
    runners = Runtime._build_agent_runners(resolved, quotas)
    later_cwd = tmp_path / "later"
    later_cwd.mkdir()
    monkeypatch.chdir(later_cwd)

    invocation_cwd = Path(await runners["primary"](None, []))

    assert invocation_cwd.is_absolute()
    assert invocation_cwd not in (tmp_path, later_cwd)
    assert invocation_cwd.name.startswith("agent-search-")
    assert not invocation_cwd.exists()
    gate = quotas.get_agent("primary")
    assert gate is not None and gate.in_use == 0


async def test_runtime_binds_each_alias_and_does_not_retry_or_invoke_unselected_alias(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_OPTION_A", "a-option")
    monkeypatch.setenv("AGENT_OPTION_B", "b-option")
    evidence = tmp_path / "calls.jsonl"
    providers: dict[str, object] = {}
    for alias, timeout in [("primary", 7), ("second", 9)]:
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
        providers[alias] = {
            "harness": "antigravity",
            "command": str(command),
            "timeout_seconds": timeout,
            "search": {} if alias == "primary" else {"model": "pin"},
            "pass_env": ["AGENT_OPTION_A" if alias == "primary" else "AGENT_OPTION_B"],
        }
    raw = agent_config("unused")
    raw["agent_providers"] = providers
    raw["retry"] = {"max_attempts": 3}
    runtime = await Runtime.build(
        resolve_config(raw, build_default_registry(), _environment()),
        RuntimePaths.from_home(tmp_path),
        http_client_factory=_CountingAsyncClient,
    )
    try:
        with pytest.raises(InputFailure):
            await runtime.search_orchestrator.search(
                SearchRequest(question="q", providers={"agent:absent": (SearchEntry(),)}),
                request_id="11111111",
            )
        assert not evidence.exists()
        with pytest.raises(ExecutionFailure):
            await runtime.search_orchestrator.search(
                SearchRequest(
                    question="q", providers={"agent:primary": (SearchEntry(), SearchEntry())}
                ),
                request_id="11111111",
            )
        first = [json.loads(line) for line in evidence.read_text().splitlines()]
        assert len(first) == 2 and {row["alias"] for row in first} == {"primary"}
        assert len({row["pid"] for row in first}) == 2
        assert all(row["a"] == "a-option" and row["b"] is None for row in first)
        assert all(row["argv"][5] == "7s" and "--model" not in row["argv"] for row in first)
        with pytest.raises(ExecutionFailure):
            await runtime.search_orchestrator.search(
                SearchRequest(question="q", providers={"agent:second": (SearchEntry(),)}),
                request_id="22222222",
            )
        last = json.loads(evidence.read_text().splitlines()[-1])
        assert last["argv"][5:] == ["9s", "--model", "pin"]
        assert last["a"] is None and last["b"] == "b-option"
        assert len(evidence.read_text().splitlines()) == 3
        assert runtime.quotas.get_agent("primary") is None
        assert runtime.quotas.get_agent("second") is None
    finally:
        await runtime.aclose()


async def test_agent_alias_rate_is_shared_by_models_with_configured_wait_budget(
    tmp_path: Path,
) -> None:
    command = write_fake_cli(
        tmp_path, 'print(json.dumps({"status": "SUCCESS", "response": sys.argv[-1]}))'
    )
    raw = agent_config(str(command))
    provider = {
        "harness": "antigravity",
        "command": str(command),
        "min_interval_seconds": 60,
        "timeout_seconds": 120,
        "search": {},
    }
    raw["agent_providers"] = {"primary": provider, "second": dict(provider)}
    raw["retry"] = {"request_timeout_seconds": 0.01}
    resolved = resolve_config(raw, build_default_registry(), _environment())
    quotas = ProviderQuotaManager(agent_limits={"primary": None, "second": None})
    runners = Runtime._build_agent_runners(resolved, quotas)

    async with asyncio.timeout(2):
        assert await runners["primary"]("first-model", []) == "first-model"
        with pytest.raises(ExecutionFailure) as expired:
            await runners["primary"]("second-model", [])
        assert expired.value.reason == "rate_limit_wait_timeout"
        assert await runners["second"]("second-model", []) == "second-model"


async def test_runtime_build_is_lazy_and_closes_only_http_resources_once(tmp_path: Path) -> None:
    clients: list[_CountingAsyncClient] = []

    def factory(**kwargs: object) -> httpx.AsyncClient:
        client = _CountingAsyncClient()
        clients.append(client)
        return client

    resolved = resolve_config(
        agent_config("/not-installed/agy"), build_default_registry(), _environment()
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
    from tests.runtime.test_academic_runtime_assembly import openalex_response

    raw = agent_config("/not-installed/agy")
    raw["academic_providers"] = {
        "openalex": {"enabled": True, "credentials": [{"api_key_env": "ENV_A"}]},
        "crossref": {"enabled": True, "credentials": [{}]},
    }
    llm_aliases = raw["llm_providers"]
    assert isinstance(llm_aliases, dict)
    llm_aliases["secondary"]["search"] = {"model": "search"}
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
            build_default_registry(),
            _environment(),
            academic_registry=build_default_academic_registry(),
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
                    "academic:crossref": (SearchEntry(),),
                    "academic:openalex": (SearchEntry(),),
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
        gate = runtime.quotas.get_agent("primary")
        assert gate is not None and gate.max_observed_in_use == 0
    finally:
        await runtime.aclose()


async def test_runtime_rejects_unknown_resolved_harness(tmp_path: Path) -> None:
    resolved = resolve_config(agent_config("agy"), build_default_registry(), _environment())
    invalid = replace(
        resolved.agent, providers=(replace(resolved.agent.providers[0], harness="unknown"),)
    )
    with pytest.raises(ConfigFailure) as caught:
        Runtime._build_agent_runners(
            replace(resolved, agent=invalid),
            ProviderQuotaManager(
                agent_limits={"primary": 1},
            ),
        )
    assert caught.value.code is ErrorCode.CONFIG_ERROR
