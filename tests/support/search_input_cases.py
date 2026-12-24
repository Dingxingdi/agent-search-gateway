"""Handwritten input expectations from the unified-search design, testing section 3.

Overlay only the named fields on the corresponding operation case. Keep each
branch explicit and independent of the provider's selection or encoding code.
"""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import TypeAlias
from urllib.parse import urlencode

import httpx

from agent_search_gateway import __version__
from agent_search_gateway.contracts.execution import AcademicSearchProvider
from agent_search_gateway.contracts.results import KeywordSearchHit
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.providers.academic.registry import AcademicProviderRegistration
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.registry import WebProviderRegistration
from tests.support.http import RecordingJsonExecutor
from tests.support.provider_option_cases import OperationCase

K = '-noise "graph  sampling" OR 雪 +%&'
TERMS = ("-noise", '"graph  sampling"', "OR", "雪", "+%&")
Q = "Which  studies compare graphs? 中文 +%&"

Fields: TypeAlias = dict[str, object]
Expected: TypeAlias = Fields | tuple[Fields, Fields] | None


@dataclass(frozen=True)
class InputCase:
    family: str
    name: str
    terms: Expected
    question: Expected
    both: Expected
    override: Fields | None = None

    def expected(self, mode: str) -> Expected:
        return {"terms": self.terms, "question": self.question, "both": self.both}[mode]


def _query(text: str) -> Fields:
    return {"query": text}


def _google(text: str, *, bright: bool = False) -> Fields:
    query = urlencode({"q": text})
    suffix = "&brd_json=1" if bright else ""
    return {"url": f"https://www.google.com/search?{query}{suffix}"}


def _baidu(web: str, agentic: str) -> tuple[Fields, Fields]:
    return (
        {"messages": [{"role": "user", "content": web}], "edition": "pro"},
        {"query": agentic, "count": 4},
    )


def _zhihu(site: str, global_query: str) -> tuple[Fields, Fields]:
    return {"Query": site, "Count": "5"}, {"Query": global_query, "Count": "3"}


# Endpoint references and rationale: docs/designs/architectures/20261216-unified-search.md §3.3.
WEB_CASES = (
    InputCase("web", "epochal", _query(K), _query(Q), _query(Q)),
    InputCase("web", "tavily", _query(K), _query(Q), _query(Q)),
    InputCase("web", "firecrawl", _query(K), _query(Q), _query(Q)),
    InputCase("web", "exa", _query(K), _query(Q), _query(Q)),
    InputCase("web", "linkup", {"q": K}, {"q": Q}, {"q": Q}),
    InputCase("web", "brave", {"q": K}, {"q": Q}, {"q": Q}),
    InputCase("web", "anysearch", _query(K), _query(Q), _query(Q)),
    InputCase("web", "tinyfish", _query(K), _query(Q), {"query": K, "purpose": Q}),
    InputCase(
        "web", "parallel", {"search_queries": [K]}, None, {"search_queries": [K], "objective": Q}
    ),
    InputCase(
        "web",
        "brightdata",
        _google(K, bright=True),
        _google(Q, bright=True),
        _google(Q, bright=True),
    ),
    InputCase("web", "scrape_do", {"q": K}, {"q": Q}, {"q": Q}),
    InputCase("web", "zenrows", _google(K), _google(Q), _google(Q)),
    InputCase("web", "decodo", _query(K), _query(Q), _query(Q)),
    InputCase("web", "scrapingdog", _query(K), _query(Q), _query(Q)),
    InputCase("web", "scrapegraphai", _query(K), _query(Q), _query(Q)),
    InputCase("web", "scraperapi", _query(K), _query(Q), _query(Q)),
    InputCase("web", "serpapi", {"q": K}, {"q": Q}, {"q": Q}),
    InputCase("web", "yuanbao", {"Query": K}, {"Query": Q}, {"Query": Q}),
    InputCase(
        "web",
        "zhihu",
        _zhihu(K, K),
        _zhihu(Q, Q),
        _zhihu(K, Q),
        {"zhihu_search": {"Count": 5}, "global_search": {"Count": 3}},
    ),
    InputCase("web", "doubao", {"Query": K}, {"Query": Q}, {"Query": Q}),
    InputCase("web", "youcom", _query(K), _query(Q), _query(Q)),
    InputCase("web", "keenable", _query(K), _query(Q), _query(Q)),
    InputCase("web", "open_websearch", _query(K), _query(Q), _query(Q)),
    InputCase(
        "web",
        "baiduqianfan",
        _baidu(K, K),
        _baidu(Q, Q),
        _baidu(Q, Q),
        {"web_search": {"edition": "pro"}, "agentic_search": {"count": 4}},
    ),
    InputCase("web", "langsearch", _query(K), _query(Q), _query(Q)),
    InputCase("web", "nimble", _query(K), _query(Q), _query(Q)),
    InputCase("web", "context_dev", _query(K), _query(Q), _query(Q)),
    InputCase("web", "valyu", _query(K), _query(Q), _query(K)),
    InputCase("web", "apify", _query(K), _query(Q), _query(Q)),
    InputCase("web", "deepseek", _query(K), _query(Q), {"query": K, "ori_question": Q}),
)

_ARXIV_TERMS: Fields = {
    "search_query": (
        "(ti:-noise OR abs:-noise) AND "
        '(ti:"graph  sampling" OR abs:"graph  sampling") AND '
        '(ti:"OR" OR abs:"OR") AND (ti:雪 OR abs:雪) AND (ti:"+%&" OR abs:"+%&")'
    )
}
ACADEMIC_CASES = (
    InputCase("academic", "arxiv", _ARXIV_TERMS, None, _ARXIV_TERMS),
    InputCase("academic", "semantic_scholar", _query(K), _query(Q), _query(K)),
    InputCase("academic", "openalex", {"search": K}, {"search": Q}, {"search": K}),
    InputCase("academic", "dblp", {"q": K}, {"q": Q}, {"q": K}),
    InputCase(
        "academic",
        "crossref",
        {"query": K, "filter": "type:journal-article"},
        {"query": Q, "filter": "type:journal-article"},
        {"query": Q, "filter": "type:journal-article"},
        {"filter": "type:journal-article"},
    ),
    InputCase("academic", "core", {"q": K}, {"q": Q}, {"q": Q}),
    InputCase("academic", "valyu", _query(K), _query(Q), _query(K)),
    InputCase(
        "academic",
        "alphaxiv",
        _query(K),
        None,
        (_query(K), {"keywords": list(TERMS), "question": Q, "difficulty": 5}),
    ),
)

FIXTURES = Path(__file__).parents[1] / "fixtures/providers"
YOU_FREE = "https://api.you.com/mcp/free"
YOU_HITS = [
    KeywordSearchHit(f"https://example.test/{i}", f"Example page {i}", f"Synthetic excerpt {i}.")
    for i in range(1, 11)
]
REFLECTION = "private-option-value"


def academic_adapter(
    registration: AcademicProviderRegistration,
    executor: HttpExecutor | RecordingJsonExecutor,
    case: OperationCase,
    *,
    api_key: str = "PRIVATE_AUTH",
) -> AcademicSearchProvider:
    credentials = {}
    if registration.authentication != "none":
        credentials["api_key"] = SecretValue(api_key)
    if registration.contact != "none":
        credentials["contact_email"] = SecretValue("contact@example.test")
    adapter = registration.factory(executor=executor, api_url=case.api_url, **credentials)
    assert isinstance(adapter, AcademicSearchProvider)
    return adapter


def web_adapter(
    registration: WebProviderRegistration,
    executor: HttpExecutor | RecordingJsonExecutor,
    case: OperationCase,
) -> object:
    settings: dict[str, object] = {"api_url": case.api_url}
    if registration.name in {"apify", "tinyfish"}:
        settings = {
            "search_api_url": "https://api.example.test/custom-search",
            "fetch_api_url": "https://api.example.test/custom-fetch",
        }
    if registration.name == "brightdata":
        settings.update(search_zone="search-zone", fetch_zone="fetch-zone")
    if registration.requires_api_key or registration.name == "youcom":
        settings["secret"] = SecretValue("PRIVATE_AUTH")
    return registration.factory(name=registration.name, http_executor=executor, **settings)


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
    assert request.method == case.method
    assert request.url.copy_with(query=None) == origin + case.path
    for name, value in case.headers.items():
        assert request.headers.get_list(name) == [value]
    if not case.headers or "X-No-Cache" in case.headers:
        assert "authorization" not in request.headers
        assert "x-api-key" not in request.headers
    if case.method == "GET":
        assert request.content == b""
        assert request.url.params.multi_items() == list(expected.items())
        assert request.url.query == urlencode(expected).encode("ascii")
        return
    assert not request.url.query
    assert request.headers["content-type"] == "application/json"
    actual = json.loads(request.content, object_pairs_hook=unique_fields)
    # Python equality alone cannot tell false from zero or an integer from a float.
    assert json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True)


def assert_youcom_rpc(request: httpx.Request, tool: str, arguments: dict[str, object]) -> str:
    assert request.method == "POST"
    assert str(request.url) == YOU_FREE
    assert request.headers.get_list("content-type") == ["application/json"]
    assert request.headers.get_list("accept") == ["application/json, text/event-stream"]
    assert request.headers.get_list("mcp-protocol-version") == ["2026-07-28"]
    assert request.headers.get_list("mcp-method") == ["tools/call"]
    assert request.headers.get_list("mcp-name") == [tool]
    assert not {"authorization", "x-api-key", "cookie", "mcp-session-id"} & request.headers.keys()
    body = json.loads(request.content, object_pairs_hook=unique_fields)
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
