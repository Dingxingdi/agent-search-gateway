"""Four-family collection and deferred Fetch through the installed clients."""

import asyncio
import json
import sys
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import pytest

from agent_search_gateway.errors import ErrorCode, GatewayError
from agent_search_gateway.orchestrators.search_plan import prepare_plan
from agent_search_gateway.search_request import parse_search_request
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.storage.url_store import URLStatus
from tests.docs.test_installation_contract import mcp_request_examples
from tests.support.alphaxiv import read_call
from tests.support.unified_quotas import MIGRATION_CALLS, QuotaClock, migration_example
from tests.support.unified_search import (
    ALPHAXIV_LANDING,
    ARXIV_LANDING,
    ARXIV_PDF,
    CALLS,
    LATE_LAST,
    PAPER,
    PAPER_CALLS,
    PAPER_ROW,
    QUESTION,
    UNION,
    A,
    AlphaXivScenario,
    B,
    C,
    D,
    InterfaceTraffic,
    alphaxiv_gateway,
    cli,
    extension_gateway,
    frame,
    gateway_events,
    interface_gateway,
    unified_gateway,
)

_DEEPSEEK = ("deepseek", "web", 0)
_LLM = (("deepseek_llm", "web", 0), ("deepseek_llm", "academic", 0))
_AGENT = (("antigravity", "web", 0), ("antigravity", "academic", 0))
_WEB = ("valyu", "web", 0)
_PAPER = ("valyu", "academic", 0)
_WEB_ONLY = {"valyu": [{"interface": "web"}]}
_INVALID_INTERFACE = {"valyu": [{}, {"interface": "fetch"}]}


@pytest.mark.parametrize(
    ("selection", "keywords_only", "expected", "error"),
    [
        pytest.param(None, False, MIGRATION_CALLS, None, id="documented"),
        pytest.param({}, False, (_DEEPSEEK, *_LLM, _WEB, _PAPER, *_AGENT), None, id="all"),
        pytest.param({"providers": {"valyu": [{}]}}, False, (_WEB, _PAPER), None, id="expand"),
        pytest.param(
            {"providers": _WEB_ONLY, "include_others": False}, False, (_WEB,), None, id="one"
        ),
        pytest.param(
            {"providers": _WEB_ONLY, "include_others": True},
            False,
            (_DEEPSEEK, *_LLM, _WEB, *_AGENT),
            None,
            id="include",
        ),
        pytest.param(
            {"providers": {"valyu": [{}, {"interface": "web"}]}},
            False,
            (_WEB, _PAPER, ("valyu", "web", 1)),
            None,
            id="repeat",
        ),
        pytest.param(
            {"providers": {"deepseek_llm": [{}]}},
            True,
            (),
            ErrorCode.NO_SEARCH_PROVIDERS,
            id="skip-all",
        ),
        pytest.param(
            {"providers": {"deepseek_llm": [{"interface": "web"}]}, "include_others": True},
            True,
            (_DEEPSEEK, _WEB, _PAPER),
            None,
            id="skip-named",
        ),
        pytest.param(
            {
                "providers": {"valyu": [{}], "deepseek": [{}, {"interface": "academic"}]},
                "include_others": True,
            },
            False,
            (),
            ErrorCode.BAD_REQUEST,
            id="last-entry-disabled",
        ),
        pytest.param(
            {"providers": {"valyu": [{"extra_body": {"format": "json"}}]}, "include_others": True},
            False,
            (),
            ErrorCode.BAD_REQUEST,
            id="override-web-only",
        ),
        pytest.param(
            {"providers": _INVALID_INTERFACE, "include_others": True},
            False,
            (),
            ErrorCode.BAD_REQUEST,
            id="invalid-interface",
        ),
    ],
)
async def test_interface_matrix_matches_cli_and_mcp_for_the_same_toml(
    selection: dict[str, object] | None,
    keywords_only: bool,
    expected: tuple[tuple[str, str, int], ...],
    error: ErrorCode | None,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("mcp")
    from mcp import types
    from mcp.client import Client
    from mcp.client.stdio import StdioServerParameters, stdio_client
    from mcp.shared.exceptions import MCPError

    from tests.mcp._support import http_frontend
    from tests.mcp.test_stdio import _text

    settings, fields = migration_example()
    if selection is not None:
        fields = {"keywords": fields["keywords"], "question": fields["question"], **selection}
    argv = ["search", "--keywords", *fields["keywords"]]
    if keywords_only:
        del fields["question"]
    else:
        argv.extend(["--question", fields["question"]])
    if "providers" in fields:
        argv.extend(["--providers", json.dumps(fields["providers"])])
    if fields.get("include_others"):
        argv.append("--include-others")

    caplog.set_level("DEBUG", logger="agent_search_gateway.orchestrators.search")
    clock = QuotaClock(monkeypatch)
    with TemporaryDirectory(dir="/tmp") as directory:
        home = Path(directory)
        paths = RuntimePaths.from_home(home)
        traffic = InterfaceTraffic(home, clock)
        # Do not capture all child pipes: the CLI and the Agent run alongside stdio.
        params = StdioServerParameters(
            command=sys.executable,
            args=["-I", "-B", "-m", "agent_search_gateway.mcp"],
            cwd=home,
            env={"HOME": str(home)},
        )
        async with (
            asyncio.timeout(25),
            interface_gateway(home, settings, traffic) as runtime,
            Client(stdio_client(params), cache=None) as stdio,
            http_frontend(home) as http,
        ):
            catalog = runtime.search_orchestrator._catalog
            if error:
                with pytest.raises(GatewayError) as failed:
                    prepare_plan(parse_search_request(fields), catalog).require_calls()
                assert failed.value.code is error
            else:
                calls = prepare_plan(parse_search_request(fields), catalog).require_calls()
                actual = tuple((c.key.provider, c.key.interface, c.ordinal) for c in calls)
                assert actual == expected

            previous: str | None = None
            for frontend in ("cli", "socket", stdio, http):
                await clock.advance_to(clock.now + 60)
                before = set(paths.results_dir.glob("search-*.jsonl"))
                with gateway_events() as events:
                    if frontend == "cli":
                        result = await cli(home, "asg", *argv, error=error is not None)
                    elif frontend == "socket":
                        result = await frame(paths, "search", fields, error=error)
                    else:
                        assert isinstance(frontend, Client)
                        if fields.get("providers") == _INVALID_INTERFACE:
                            with pytest.raises(MCPError) as invalid:
                                await frontend.call_tool("search", fields)
                            assert invalid.value.code == types.INVALID_PARAMS
                            result = str(invalid.value)
                        else:
                            reply = await frontend.call_tool("search", fields)
                            result = _text(reply, error=error is not None)
                            if error:
                                assert result.startswith(f"{error.value}:")
                traffic.check(expected)
                finished = [data for _, event, data in events if event == "search_call_finished"]
                assert Counter(
                    (d["provider"], d["interface"], d["ordinal"]) for d in finished
                ) == Counter(expected)
                assert [d for d in finished if d["outcome"] != "success"] == []
                created = set(paths.results_dir.glob("search-*.jsonl")) - before
                if error:
                    assert result and not created
                    continue
                (path,) = created
                data = path.read_text(encoding="utf-8")
                if isinstance(frontend, str):
                    assert result == str(path.resolve())
                else:
                    assert result == data
                assert previous is None or data == previous
                previous = data
                rows = [json.loads(line) for line in data.splitlines()]
                assert Counter(row["type"] for row in rows) == Counter(
                    "web" if kind == "web" else "paper"
                    for name, kind in {(name, kind) for name, kind, _ in expected}
                )


class _DiscoveryTraffic(InterfaceTraffic):
    async def respond(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "arxiv.test":
            self.http.append(("arxiv", "academic"))
            query = request.url.params["search_query"]
            assert all(term in query for term in ("graph", "molecular"))
            return httpx.Response(200, text='<feed xmlns="http://www.w3.org/2005/Atom"/>')
        if request.url.host == "dblp.test":
            self.http.append(("dblp", "academic"))
            assert "graph neural networks" in request.url.params["q"]
            if request.url.params["q"] == "graph neural networks":
                assert request.url.params["h"] == "5"
            return httpx.Response(200, text="<result><hits/></result>")
        return await super().respond(request)


async def test_mcp_discovery_examples_reach_eligible_interfaces(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    pytest.importorskip("mcp")
    from tests.mcp._support import http_frontend
    from tests.mcp.test_stdio import _text

    caplog.set_level("DEBUG", logger="agent_search_gateway.orchestrators.search")
    settings, _ = migration_example()
    for name in ("arxiv", "dblp"):
        settings["providers"][name] = {
            "academic": {"enabled": True},
            "credentials": [{"api_url": f"https://{name}.test/query"}],
        }
    clock = QuotaClock(monkeypatch)
    examples = mcp_request_examples()
    both = examples["broad"]
    terms = {"keywords": both["keywords"]}
    question = {"question": both["question"]}
    assert terms["keywords"] == ["graph neural networks", "molecular properties"]
    assert question["question"] == "How do graph neural networks predict molecular properties?"
    academic = {"providers": {"valyu": [{"interface": "academic"}]}}
    arxiv = ("arxiv", "academic", 0)
    dblp = ("dblp", "academic", 0)
    all_calls = (_DEEPSEEK, *_LLM, _WEB, _PAPER, *_AGENT, arxiv, dblp)
    extra_calls = tuple(call for call in all_calls if call != _WEB)
    with TemporaryDirectory(dir="/tmp") as directory:
        home = Path(directory)
        traffic = _DiscoveryTraffic(home, clock)
        async with (
            asyncio.timeout(25),
            interface_gateway(home, settings, traffic),
            http_frontend(home) as client,
        ):
            for fields, expected in (
                (both, all_calls),
                (terms, (_DEEPSEEK, _WEB, _PAPER, arxiv, dblp)),
                (question, (_DEEPSEEK, *_LLM, _WEB, _PAPER, *_AGENT, dblp)),
                ({**both, **academic}, (_PAPER,)),
                ({**both, "providers": {"valyu": [{}]}}, (_WEB, _PAPER)),
                ({**both, **academic, "include_others": True}, extra_calls),
            ):
                await clock.advance_to(clock.now + 60)
                with gateway_events() as events:
                    result = _text(await client.call_tool("search", fields))
                assert result
                traffic.check(expected)
                finished = [data for _, event, data in events if event == "search_call_finished"]
                assert Counter((d["provider"], d["outcome"]) for d in finished) == Counter(
                    (name, "empty" if name in {"arxiv", "dblp"} else "success")
                    for name, _, _ in expected
                )

            await clock.advance_to(clock.now + 60)
            request = examples["dblp"]
            assert request["keywords"] == ["graph neural networks"]
            assert _text(await client.call_tool("search", request)) == ""
            traffic.check((dblp,))

            invalid_providers: list[dict[str, object]] = [
                {"Valyu": [{}]},
                {"valyu": [{"model": "private-marker"}]},
                {"antigravity": [{"extra_body": {"private": "private-marker"}}]},
                {"deepseek": [{"interface": "academic"}]},
            ]
            for invalid in invalid_providers:
                args = {**terms, "providers": invalid}
                error = _text(await client.call_tool("search", args), error=True)
                assert error.startswith("bad_request:") and "private-marker" not in error
                traffic.check(())
            incompatible = {**question, "providers": {"arxiv": [{}]}}
            error = _text(await client.call_tool("search", incompatible), error=True)
            assert error.startswith("no_search_providers:")
            traffic.check(())


@pytest.mark.parametrize("client", ["agent-search-gateway", "asg", "socket"])
async def test_seven_calls_yield_five_rows_and_one_reusable_paper_body(client: str) -> None:
    async with unified_gateway() as scenario:
        if client == "socket":
            search = frame(scenario.paths, "search", scenario.request)
        else:
            search = cli(scenario.home, client, *scenario.argv)
        result = await scenario.collect(search, LATE_LAST)
        scenario.check_result(result, UNION)

        async def fetch() -> str:
            if client == "socket":
                return await cli(scenario.home, "asg", "fetch", PAPER)
            return await frame(scenario.paths, "fetch", {"url": PAPER, "focus": None})

        await scenario.check_fetch(fetch)


@pytest.mark.parametrize("variant", ["reverse", "other-landing", "oa-failure", "missing-body"])
async def test_reverse_completion_preserves_rows_and_fetch_state(variant: str) -> None:
    async with unified_gateway() as scenario:
        expected = UNION
        if variant == "other-landing":
            scenario.landing = "https://example.org/other"
            web_p = b'{"type":"web","url":"https://example.org/paper","abstract":"Web P"}\n'
            paper = PAPER_ROW.replace(b'/paper"', b'/other"')
            expected = A + web_p + B + C + D + paper
        elif variant == "oa-failure":
            scenario.fail_oa = True
            expected = UNION.replace(
                b'"is_open_access":true,"oa_status":"gold","license":"cc-by"',
                b'"is_open_access":null,"oa_status":"","license":""',
            )
        elif variant == "missing-body":
            scenario.with_body = False
        search = frame(scenario.paths, "search", scenario.request)
        result = await scenario.collect(search, tuple(reversed(CALLS)))
        scenario.check_result(result, expected)
        await scenario.check_fetch(lambda: cli(scenario.home, "asg", "fetch", PAPER))


async def test_unfamiliar_registration_routes_without_shared_code_changes() -> None:
    pytest.importorskip("mcp")
    from tests.mcp._support import http_frontend
    from tests.mcp.test_stdio import _text

    sends: list[tuple[str, dict[str, object]]] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path == "/search"
        sends.append((request.url.host, json.loads(request.content)))
        sibling = request.url.host == "first.test"
        row = {"url": "https://example.org/a", "snippet": "First A"}
        if not sibling:
            row = {"url": "https://example.org/b", "snippet": "B"}
        return httpx.Response(200, json=[row])

    fields = {"keywords": ["graph", "sampling"], "question": "Which graphs?"}
    index = {"ochre": [{"interface": "web", "extra_body": {"mode": "index"}}]}
    argv = ["search", "--keywords", "graph", "sampling", "--question", "Which graphs?"]
    with TemporaryDirectory(dir="/tmp") as directory:
        home = Path(directory)
        paths = RuntimePaths.from_home(home)
        async with (
            asyncio.timeout(20),
            extension_gateway(home, respond) as runtime,
            http_frontend(home) as client,
        ):
            invalid = {
                "first": [{"interface": "web"}],
                "ochre": [
                    {"interface": "web", "extra_body": {"mode": "index", "query": "private-marker"}}
                ],
            }
            result = await client.call_tool("search", {"question": "q", "providers": invalid})
            assert _text(result, error=True) == (
                "bad_request: Invalid request. Check the supplied selectors and options."
            )
            assert not sends and not runtime.store._records
            assert not list(paths.results_dir.glob("*"))

            for frontend in ("cli", "mcp"):
                if frontend == "cli":
                    default = Path(await cli(home, "asg", *argv)).read_bytes()
                else:
                    default = _text(await client.call_tool("search", fields)).encode()
                assert default == B + A
                flexible = {
                    "query": "Which graphs?",
                    "mode": "flexible",
                    "filters": {"region": "all"},
                }
                assert sorted(sends) == [
                    ("east.test", flexible),
                    ("first.test", {"query": "Which graphs?"}),
                ]
                sends.clear()
                if frontend == "cli":
                    path = await cli(home, "asg", *argv, "--providers", json.dumps(index))
                    selected = Path(path).read_bytes()
                else:
                    selected = _text(
                        await client.call_tool("search", {**fields, "providers": index})
                    ).encode()
                assert selected == B
                terms = {"query": "graph sampling", "mode": "index", "filters": {"region": "all"}}
                assert sends == [("west.test", terms)]
                sends.clear()

            missing = {"question": "q", "providers": index}
            result = await client.call_tool("search", missing)
            assert _text(result, error=True).startswith("no_search_providers:")
            assert not sends
            result = await client.call_tool("search", {**missing, "include_others": True})
            assert _text(result).encode() == A
            assert sends == [("first.test", {"query": "q"})]


_WEB_ROW = b'{"type":"web","url":"https://example.org/a","abstract":"Unique Web hit"}\n'
_SHARED_ROW = (
    '{"type":"paper","title":"Graph sampling","authors":["A. Author"],'
    '"abstract":"Résumé from arXiv","identifiers":{"doi":"10.1000/shared",'
    '"arxiv_id":"2401.12345","semantic_scholar_id":"","openalex_id":"","dblp_key":"","core_id":""},'
    '"published_date":"2024-01-21","updated_date":null,"url":"https://arxiv.org/abs/2401.12345v2",'
    '"pdf_url":"https://arxiv.org/pdf/2401.12345v2","venue":"","topics":[],"citation_counts":{},'
    '"is_open_access":true,"oa_status":"gold","license":"cc-by","sources":["arxiv","alphaxiv"]}\n'
).encode()
_DISTINCT_ROW = (
    b'{"type":"paper","title":"Distinct paper","authors":[],"abstract":"",'
    b'"identifiers":{"doi":"","arxiv_id":"2402.12345","semantic_scholar_id":"","openalex_id":"",'
    b'"dblp_key":"","core_id":""},"published_date":"2024-02-01","updated_date":null,'
    b'"url":"https://www.alphaxiv.org/abs/2402.12345","pdf_url":null,"venue":"","topics":[],'
    b'"citation_counts":{},"is_open_access":null,"oa_status":"","license":"","sources":["alphaxiv"]}\n'
)


async def _mixed_search(
    scenario: AlphaXivScenario, frontend: str, *, question: str = QUESTION
) -> bytes:
    error = scenario.mode == "failure"
    providers: dict[str, object] = {
        "epochal": [{"interface": "web"}],
        "arxiv": [{"interface": "academic"}],
        "alphaxiv": [{"interface": "academic"}],
    }
    keywords = ["graph", "search sampling"]
    before = set(scenario.paths.results_dir.glob("*"))
    if frontend == "cli":
        output = await cli(
            scenario.home,
            "asg",
            "search",
            "--keywords",
            *keywords,
            "--question",
            question,
            "--providers",
            json.dumps(providers),
            error=error,
        )
    else:
        from tests.mcp._support import http_frontend
        from tests.mcp.test_stdio import _text

        fields = {"keywords": keywords, "question": question, "providers": providers}
        async with http_frontend(scenario.home) as client:
            output = _text(await client.call_tool("search", fields), error=error)
    new = set(scenario.paths.results_dir.glob("*")) - before
    if error:
        if frontend == "cli":
            assert output == "All search providers failed\n"
        else:
            assert output.startswith("all_providers_failed:")
        assert "PRIVATE_" not in output
        assert not new
        return b""
    [path] = new
    rows = path.read_bytes()
    if frontend == "cli":
        assert Path(output) == path.resolve()
    else:
        assert output.encode() == rows
    return rows


@pytest.mark.parametrize("frontend", ["cli", "mcp"])
@pytest.mark.parametrize("reverse", [False, True])
async def test_alphaxiv_arxiv_and_epochal_publish_identical_ordered_rows(
    frontend: str, reverse: bool
) -> None:
    if frontend == "mcp":
        pytest.importorskip("mcp")
    async with alphaxiv_gateway() as scenario:
        order = tuple(reversed(PAPER_CALLS)) if reverse else PAPER_CALLS
        rows = await scenario.collect(_mixed_search(scenario, frontend), order)
        assert rows == _WEB_ROW + _SHARED_ROW + _DISTINCT_ROW
        *initial, oa = scenario.requests
        assert len(initial) == 4
        assert oa.url.host == "oa.test" and oa.url.path == "/10.1000/shared"
        assert not scenario.stages
        tools = [read_call(req) for req in initial if req.url.host == "alphaxiv.test"]
        assert {call.name: call.arguments for call in tools} == {
            "lookup_paper": {"query": "graph search sampling"},
            "discover_papers": {
                "keywords": ["graph", "search sampling"],
                "question": QUESTION,
                "difficulty": 5,
            },
        }
        [web] = [req for req in initial if req.url.host == "epochal.test"]
        assert web.url.path == "/v1/search" and json.loads(web.content) == {"query": QUESTION}
        records = scenario.runtime.store._records
        assert {str(url): r.abstract for url, r in records.items()} == {
            ARXIV_LANDING: "Web snippet",
            ALPHAXIV_LANDING: "Distinct paper",
            "https://example.org/a": "Unique Web hit",
        }
        assert all(
            r.status is URLStatus.NEED_FETCH and not r.content and not r.raw_content
            for r in records.values()
        )
        assert ARXIV_PDF not in records

        # Only a distinct explicit Fetch may read a PDF or invoke a model.
        assert await cli(scenario.home, "asg", "fetch", ARXIV_PDF) == "# Retrieved study"
        paper, fallback, judge, safety = scenario.requests[5:]
        call = read_call(paper)
        assert call.name == "get_paper_content"
        assert call.arguments == {"url": ARXIV_PDF, "fullText": True}
        assert call.arguments["fullText"] is True
        assert fallback.url.path == "/v1/fetch"
        assert json.loads(fallback.content) == {"url": ARXIV_PDF}
        assert [req.url.host for req in (judge, safety)] == ["main.test"] * 2
        assert scenario.stages == [
            ("judge", "Candidate content:\n# Retrieved study"),
            ("safety", "Final content:\n# Retrieved study"),
        ]
        assert records[ARXIV_PDF].status is URLStatus.READY
        assert records[ARXIV_PDF].content == "# Retrieved study"
        assert records[ARXIV_LANDING].status is URLStatus.NEED_FETCH
        assert await cli(scenario.home, "asg", "fetch", ARXIV_PDF) == "# Retrieved study"
        assert len(scenario.requests) == 9


@pytest.mark.parametrize("mode", ["oa-failure", "invalid-url", "too-long"])
async def test_mixed_search_preserves_paper_siblings(mode: str) -> None:
    async with alphaxiv_gateway() as scenario:
        scenario.mode = mode
        for call in scenario.calls.values():
            call.release.set()
        question = "文" * 1001 if mode == "too-long" else QUESTION
        rows = await _mixed_search(scenario, "cli", question=question)
        assert not scenario.stages and scenario.requests[-1].url.host == "oa.test"
        if mode == "oa-failure":
            shared = _SHARED_ROW.replace(
                b'"is_open_access":true,"oa_status":"gold","license":"cc-by"',
                b'"is_open_access":null,"oa_status":"","license":""',
            )
            assert rows == _WEB_ROW + shared + _DISTINCT_ROW
        else:
            assert rows == _SHARED_ROW + _DISTINCT_ROW
            assert set(scenario.runtime.store._records) == {ARXIV_LANDING, ALPHAXIV_LANDING}
            sends = [req for req in scenario.requests if req.url.host == "epochal.test"]
            assert len(sends) == (0 if mode == "too-long" else 1)


@pytest.mark.parametrize("frontend", ["cli", "mcp"])
async def test_mixed_failure_empty_and_next_request_recovery(frontend: str) -> None:
    if frontend == "mcp":
        pytest.importorskip("mcp")
    async with alphaxiv_gateway() as scenario:
        for call in scenario.calls.values():
            call.release.set()
        scenario.mode = "failure"
        await _mixed_search(scenario, frontend)
        assert not scenario.runtime.store._records
        assert not list(scenario.paths.results_dir.glob("*"))
        scenario.mode = "empty"
        assert await _mixed_search(scenario, frontend) == b""
        assert not scenario.runtime.store._records
        scenario.mode = "success"
        assert await _mixed_search(scenario, frontend) == _WEB_ROW + _SHARED_ROW + _DISTINCT_ROW
        assert len(list(scenario.paths.results_dir.glob("*"))) == 2
        assert not scenario.stages
