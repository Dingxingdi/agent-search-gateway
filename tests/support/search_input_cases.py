"""Wire expectations for provider instances, testing design §4.1."""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import TypeAlias
from urllib.parse import urlencode

import httpx

from agent_search_gateway import __version__
from agent_search_gateway.contracts.instances import EndpointBinding, NativeAdapter
from agent_search_gateway.contracts.results import KeywordSearchHit
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.providers.http import HttpExecutor
from tests.support.endpoint_cases import CaseKey
from tests.support.http import RecordingJsonExecutor
from tests.support.provider_option_cases import OperationCase

K = '-noise "graph  sampling" OR 雪 +%&'
TERMS = ("-noise", '"graph  sampling"', "OR", "雪", "+%&")
Q = "Which  studies compare graphs? 中文 +%&"

Fields: TypeAlias = dict[str, object]


@dataclass(frozen=True)
class InputCase:
    key: CaseKey
    terms: Fields | None
    question: Fields | None
    both: Fields | None
    override: Fields | None = None
    both_query: str = Q

    def expectation(self, mode: str) -> tuple[str | None, Fields | None]:
        query, fields = {
            "terms": (K, self.terms),
            "question": (Q, self.question),
            "both": (self.both_query, self.both),
        }[mode]
        return (query, fields) if fields is not None else (None, None)


def _query(text: str) -> Fields:
    return {"query": text}


def _google(text: str, *, bright: bool = False) -> Fields:
    query = urlencode({"q": text})
    suffix = "&brd_json=1" if bright else ""
    return {"url": f"https://www.google.com/search?{query}{suffix}"}


def _baidu(text: str) -> Fields:
    return {"messages": [{"role": "user", "content": text}], "edition": "pro"}


WEB_CASES = (
    InputCase(("epochal", "search", "web"), _query(K), _query(Q), _query(Q)),
    InputCase(("tavily", "search", "web"), _query(K), _query(Q), _query(Q)),
    InputCase(("firecrawl", "search", "web"), _query(K), _query(Q), _query(Q)),
    InputCase(("exa", "search", "web"), _query(K), _query(Q), _query(Q)),
    InputCase(("linkup", "search", "web"), {"q": K}, {"q": Q}, {"q": Q}),
    InputCase(("brave", "web_search", "web"), {"q": K}, {"q": Q}, {"q": Q}),
    InputCase(("anysearch", "search", "web"), _query(K), _query(Q), _query(Q)),
    InputCase(
        ("tinyfish", "search", "web"),
        _query(K),
        _query(Q),
        {"query": K, "purpose": Q},
        both_query=K,
    ),
    InputCase(
        ("parallel", "search", "web"),
        {"search_queries": [K]},
        None,
        {"search_queries": [K], "objective": Q},
        both_query=K,
    ),
    InputCase(
        ("brightdata", "request", "web"),
        _google(K, bright=True),
        _google(Q, bright=True),
        _google(Q, bright=True),
    ),
    InputCase(("scrape_do", "google_search", "web"), {"q": K}, {"q": Q}, {"q": Q}),
    InputCase(("zenrows", "fetch", "web"), _google(K), _google(Q), _google(Q)),
    InputCase(("decodo", "search", "web"), _query(K), _query(Q), _query(Q)),
    InputCase(("scrapingdog", "google", "web"), _query(K), _query(Q), _query(Q)),
    InputCase(("scrapegraphai", "search", "web"), _query(K), _query(Q), _query(Q)),
    InputCase(("scraperapi", "google_search", "web"), _query(K), _query(Q), _query(Q)),
    InputCase(("serpapi", "search", "web"), {"q": K}, {"q": Q}, {"q": Q}),
    InputCase(("yuanbao", "search_pro", "web"), {"Query": K}, {"Query": Q}, {"Query": Q}),
    InputCase(
        ("zhihu", "zhihu_search", "web"),
        {"Query": K, "Count": "5"},
        {"Query": Q, "Count": "5"},
        {"Query": K, "Count": "5"},
        {"Count": 5},
        both_query=K,
    ),
    InputCase(
        ("zhihu", "global_search", "web"),
        {"Query": K, "Count": "3"},
        {"Query": Q, "Count": "3"},
        {"Query": Q, "Count": "3"},
        {"Count": 3},
    ),
    InputCase(("doubao", "web_search", "web"), {"Query": K}, {"Query": Q}, {"Query": Q}),
    InputCase(("youcom", "search", "web"), _query(K), _query(Q), _query(Q)),
    InputCase(("keenable", "search", "web"), _query(K), _query(Q), _query(Q)),
    InputCase(("open_websearch", "search", "web"), _query(K), _query(Q), _query(Q)),
    InputCase(
        ("baiduqianfan", "web_search", "web"),
        _baidu(K),
        _baidu(Q),
        _baidu(Q),
        {"edition": "pro"},
    ),
    InputCase(
        ("baiduqianfan", "agentic_search", "web"),
        {"query": K, "count": 4},
        {"query": Q, "count": 4},
        {"query": Q, "count": 4},
        {"count": 4},
    ),
    InputCase(("langsearch", "web_search", "web"), _query(K), _query(Q), _query(Q)),
    InputCase(("nimble", "search", "web"), _query(K), _query(Q), _query(Q)),
    InputCase(("context_dev", "search", "web"), _query(K), _query(Q), _query(Q)),
    InputCase(("valyu", "search", "web"), _query(K), _query(Q), _query(K), both_query=K),
    InputCase(("apify", "web_search", "web"), _query(K), _query(Q), _query(Q)),
    InputCase(
        ("deepseek", "search", "web"),
        _query(K),
        _query(Q),
        {"query": K, "ori_question": Q},
        both_query=K,
    ),
)

_ARXIV_TERMS: Fields = {
    "search_query": (
        "(ti:-noise OR abs:-noise) AND "
        '(ti:"graph  sampling" OR abs:"graph  sampling") AND '
        '(ti:"OR" OR abs:"OR") AND (ti:雪 OR abs:雪) AND (ti:"+%&" OR abs:"+%&")'
    )
}
ACADEMIC_CASES = (
    InputCase(("arxiv", "query", "academic"), _ARXIV_TERMS, None, _ARXIV_TERMS, both_query=K),
    InputCase(
        ("semantic_scholar", "paper_search", "academic"),
        _query(K),
        _query(Q),
        _query(K),
        both_query=K,
    ),
    InputCase(
        ("openalex", "works", "academic"), {"search": K}, {"search": Q}, {"search": K}, both_query=K
    ),
    InputCase(("dblp", "search_publ", "academic"), {"q": K}, {"q": Q}, {"q": K}, both_query=K),
    InputCase(
        ("crossref", "works", "academic"),
        {"query": K, "filter": "type:journal-article"},
        {"query": Q, "filter": "type:journal-article"},
        {"query": Q, "filter": "type:journal-article"},
        {"filter": "type:journal-article"},
    ),
    InputCase(("core", "search_works", "academic"), {"q": K}, {"q": Q}, {"q": Q}),
    InputCase(("valyu", "search", "academic"), _query(K), _query(Q), _query(K), both_query=K),
    InputCase(("alphaxiv", "lookup_paper", "academic"), _query(K), None, _query(K), both_query=K),
    InputCase(
        ("alphaxiv", "discover_papers", "academic"),
        None,
        None,
        {"keywords": list(TERMS), "question": Q, "difficulty": 5},
        both_query=K,
    ),
)

FIXTURES = Path(__file__).parents[1] / "fixtures/providers"
YOU_FREE = "https://api.you.com/mcp/free"
YOU_HITS = [
    KeywordSearchHit(f"https://example.test/{i}", f"Example page {i}", f"Synthetic excerpt {i}.")
    for i in range(1, 11)
]
REFLECTION = "private-option-value"


def native_adapter(
    key: CaseKey,
    binding: EndpointBinding,
    executor: HttpExecutor | RecordingJsonExecutor,
    case: OperationCase,
    *,
    api_key: str = "PRIVATE_AUTH",
) -> NativeAdapter:
    """Exercise a single factory with independent fixture credentials."""
    name, _, interface = key
    if interface in ("academic", "resolve"):
        credentials = {}
        if name in {"semantic_scholar", "openalex", "core", "valyu", "alphaxiv"}:
            credentials["api_key"] = SecretValue(api_key)
        if name in {"openalex", "crossref", "unpaywall"}:
            credentials["contact_email"] = SecretValue("contact@example.test")
        return binding.factory(executor=executor, api_url=case.api_url, **credentials)
    settings = _web_settings(name, case, keyed=name not in {"jina", "open_websearch"})
    return binding.factory(name=name, http_executor=executor, **settings)


def _web_settings(name: str, case: OperationCase, *, keyed: bool) -> dict[str, object]:
    settings: dict[str, object] = {"api_url": case.api_url}
    if name in {"apify", "tinyfish"}:
        settings = {
            "search_api_url": "https://api.example.test/custom-search",
            "fetch_api_url": "https://api.example.test/custom-fetch",
        }
    if name == "brightdata":
        settings.update(search_zone="search-zone", fetch_zone="fetch-zone")
    if keyed:
        settings["secret"] = SecretValue("PRIVATE_AUTH")
    return settings


def unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    assert len(fields) == len(pairs), "duplicate JSON field"
    return fields


def assert_request(
    request: httpx.Request,
    case: OperationCase,
    expected: dict[str, object],
    *,
    origin: str = "https://api.example.test",
) -> None:
    assert request.method == case.method, f"expected method {case.method}, got {request.method}"
    url = request.url.copy_with(query=None)
    assert url.copy_with(path="/") == httpx.URL(origin + "/"), f"expected origin {origin}"
    # HTTP sends "/" for both an empty base path and an explicit root.
    path = case.path or "/"
    assert url.raw_path == path.encode("ascii"), f"expected path {path}, got {url.raw_path!r}"
    for name, value in case.headers.items():
        assert request.headers.get_list(name) == [value], f"incorrect or repeated header {name}"
    auth_names = {"authorization", "x-api-key", "x-subscription-token", "sgai-apikey"}
    expected_auth = auth_names.intersection(name.lower() for name in case.headers)
    actual_auth = {
        name
        for name, value in request.headers.multi_items()
        if name in auth_names or "PRIVATE_AUTH" in value
    }
    assert actual_auth == expected_auth, f"unexpected authentication headers: {actual_auth}"
    if case.method == "GET":
        assert request.content == b"", "unexpected GET body"
        assert request.url.params.multi_items() == list(expected.items()), "wrong query items"
        assert request.url.query == urlencode(expected).encode("ascii"), "wrong query encoding"
        return
    assert not request.url.query, "unexpected POST query"
    assert request.headers.get_list("content-type") == ["application/json"], "wrong body type"
    actual = json.loads(request.content, object_pairs_hook=unique_fields)
    # Python equality alone cannot tell false from zero or an integer from a float.
    assert json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True), (
        f"wrong JSON values or types for {case.method} {path}"
    )


def assert_youcom_rpc(
    request: httpx.Request, tool: str, arguments: dict[str, object], *, instance: str = "youcom"
) -> str:
    assert request.method == "POST"
    assert str(request.url) == YOU_FREE
    assert request.headers.get_list("content-type") == ["application/json"]
    assert request.headers.get_list("accept") == ["application/json, text/event-stream"]
    assert request.headers.get_list("mcp-protocol-version") == ["2026-07-28"]
    assert request.headers.get_list("mcp-method") == ["tools/call"]
    assert request.headers.get_list("mcp-name") == [tool]
    assert not {"authorization", "x-api-key", "cookie", "mcp-session-id"} & request.headers.keys()
    body = json.loads(request.content, object_pairs_hook=unique_fields)
    actual_tool = body["params"]["name"]
    assert actual_tool == tool, f"{instance} expected {tool}, got {actual_tool}"
    rpc_id = body["id"]
    assert isinstance(rpc_id, str) and rpc_id
    expected = {
        "jsonrpc": "2.0",
        "id": rpc_id,
        "method": "tools/call",
        "params": {
            "name": tool,
            "arguments": arguments,
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientCapabilities": {},
                "io.modelcontextprotocol/clientInfo": {
                    "name": "agent-search-gateway",
                    "version": __version__,
                },
            },
        },
    }
    assert json.dumps(body, sort_keys=True) == json.dumps(expected, sort_keys=True)
    return rpc_id


def youcom_reply(
    request: httpx.Request, operation: str, wire: str, *, error: bool = False
) -> httpx.Response:
    rpc_id = json.loads(request.content)["id"]
    if error:
        envelope = {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "error": {"code": -32602, "message": REFLECTION},
        }
    else:
        fixture = FIXTURES / "youcom" / f"mcp_{operation}_structured.json"
        envelope = json.loads(fixture.read_bytes())
        envelope["id"] = rpc_id
    if wire == "sse":
        return httpx.Response(
            200,
            text=f"data: {json.dumps(envelope)}\n\n",
            headers={"content-type": "text/event-stream"},
        )
    return httpx.Response(200, json=envelope)


def vercel_headers(key: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {key}",
        "ai-gateway-auth-method": "api-key",
        "ai-gateway-protocol-version": "0.0.1",
        "ai-language-model-specification-version": "4",
        "ai-language-model-id": "recursive/flint-v1.1",
        "ai-language-model-streaming": "false",
    }


def vercel_body(tool: str, prompt: str, args: Fields) -> Fields:
    return {
        "prompt": [{"role": "user", "content": [{"type": "text", "text": prompt}]}],
        "tools": [
            {
                "type": "provider",
                "id": f"gateway.{tool}",
                "name": tool,
                "args": args,
            }
        ],
        "toolChoice": {"type": "required"},
        "maxOutputTokens": 3072,
        "providerOptions": {
            "gateway": {"has": ["tool-use"], "models": ["nvidia/nemotron-3.5-lightning-free"]}
        },
    }


def vercel_reply(tool: str, inputs: dict[str, str], result: dict[str, object]) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "content": [
                {"type": "reasoning", "text": "IGNORE_REASONING"},
                {
                    "type": "tool-call",
                    "toolName": tool,
                    "toolCallId": "c1",
                    "providerExecuted": True,
                    "input": inputs,
                },
                {
                    "type": "tool-result",
                    "toolName": tool,
                    "toolCallId": "c1",
                    "result": result,
                },
                {"type": "text", "text": "IGNORE_ANSWER"},
            ],
        },
    )
