import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path
from urllib.parse import urlencode

import httpx
import pytest

from agent_search_gateway.concurrency import CapacityGate
from agent_search_gateway.contracts.execution import NativeAdapters
from agent_search_gateway.contracts.inputs import SearchInputs
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.options import OptionError, prepare_options
from agent_search_gateway.credentials.pool import CredentialMember, CredentialPool
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ErrorCode, ExecutionFailure, ProtocolFailure
from agent_search_gateway.providers.http import HttpExecutor
from agent_search_gateway.providers.native.arxiv.query import ArxivProvider
from agent_search_gateway.providers.native.pooled import PooledAcademicProvider
from agent_search_gateway.providers.native.registry import builtin_definitions
from tests.support.academic_diagnostics import (
    academic_response,
    assert_candidate_counts,
    assert_private_payload_absent,
    assert_response_classification,
)
from tests.support.http import RecordingJsonExecutor, recording_response_transport

FIXTURES = Path(__file__).parents[2] / "fixtures" / "providers" / "academic" / "arxiv"


_DEFAULT_FIELDS = ("ti", "abs")
_GRAPH_TRANSFORMERS = "(ti:graph OR abs:graph) AND (ti:transformers OR abs:transformers)"


def _registered_arxiv(adapter: ArxivProvider) -> PooledAcademicProvider:
    registration = builtin_definitions()["arxiv"].endpoints["query"].bindings["academic"]
    assert registration.policy is not None
    return PooledAcademicProvider(
        CredentialPool(
            "academic",
            "arxiv",
            [CredentialMember(NativeAdapters({("query", "academic"): adapter}))],
        ),
        key=InstanceKey("arxiv", "query"),
        adapter_key=("query", "academic"),
        policies={"search": registration.policy},
        bind_search=registration.bind_search,
    )


async def test_arxiv_binds_one_expression_for_configured_fields() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, text='<feed xmlns="http://www.w3.org/2005/Atom"/>')

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="arxiv")
        provider = _registered_arxiv(ArxivProvider(executor, query_fields=("abs", "ti")))
        terms = '-graph "" "图 + 50% &" OR'
        binding = provider.bind_prepared_search(
            SearchInputs(terms, "question?"), provider.prepare_search_options(None)
        )
        assert binding is not None
        assert binding.query == terms
        assert await provider.search(binding.query, effective_options=binding.options) == []

    [request] = requests
    assert request.method == "GET"
    expected = {
        "search_query": '(abs:-graph OR ti:-graph) AND (abs:"图 + 50% &" OR ti:"图 + 50% &")'
        ' AND (abs:"OR" OR ti:"OR")',
    }
    assert request.url.query == urlencode(expected).encode("ascii")


def test_arxiv_requires_terms_and_validates_compiled_size() -> None:
    provider = _registered_arxiv(ArxivProvider(RecordingJsonExecutor([])))
    assert (
        provider.bind_prepared_search(
            SearchInputs(None, "question?"), provider.prepare_search_options(None)
        )
        is None
    )
    with pytest.raises(OptionError):
        provider.bind_prepared_search(
            SearchInputs("a " * 2500 + "b", "question?"), provider.prepare_search_options(None)
        )


@pytest.mark.parametrize("terms", ['""', '"open'], ids=["empty", "unrepresentable"])
async def test_arxiv_compiler_failure_remains_an_invocation_error(terms: str) -> None:
    executor = RecordingJsonExecutor([])
    provider = _registered_arxiv(ArxivProvider(executor))
    binding = provider.bind_prepared_search(
        SearchInputs(terms, "question?"), provider.prepare_search_options(None)
    )
    assert binding is not None
    with pytest.raises(ProtocolFailure):
        await provider.search(binding.query, effective_options=binding.options)
    assert executor.requests == []


@pytest.mark.parametrize(
    ("query", "fields", "expected"),
    [
        ("graph", _DEFAULT_FIELDS, "(ti:graph OR abs:graph)"),
        ("graph transformers", _DEFAULT_FIELDS, _GRAPH_TRANSFORMERS),
        (
            '"graph neural networks"',
            _DEFAULT_FIELDS,
            '(ti:"graph neural networks" OR abs:"graph neural networks")',
        ),
        (
            '"graph neural networks" molecular',
            _DEFAULT_FIELDS,
            '(ti:"graph neural networks" OR abs:"graph neural networks")'
            " AND (ti:molecular OR abs:molecular)",
        ),
        ("graph transformers", ("ti",), "(ti:graph) AND (ti:transformers)"),
        ('"graph   neural"  molecular', ("abs",), '(abs:"graph   neural") AND (abs:molecular)'),
        (
            " \t图谱\nstate-of-the-art ",
            ("abs", "ti"),
            "(abs:图谱 OR ti:图谱) AND (abs:state-of-the-art OR ti:state-of-the-art)",
        ),
        ('"graph\tmodel"', ("ti",), '(ti:"graph\tmodel")'),
        ("graph\x0b\x0c\x1ftransformers", _DEFAULT_FIELDS, _GRAPH_TRANSFORMERS),
        ("图谱🪐", ("ti",), "(ti:图谱🪐)"),
        ('"graph \\alpha model"', ("ti",), '(ti:"graph \\alpha model")'),
        (r"TeX\alpha", ("ti",), r"(ti:TeX\alpha)"),
        ("end\\", ("ti",), "(ti:end\\)"),
        (" \\\\ ", ("ti",), "(ti:\\\\)"),
        ('"graph model\\"', ("ti",), '(ti:"graph model\\ ")'),
        ("au:x\\\\", ("abs",), '(abs:"au:x\\\\ ")'),
        ("(q)\\", ("ti",), '(ti:"(q)\\ ")'),
        ("AND OR ANDNOT NOT", ("ti",), '(ti:"AND") AND (ti:"OR") AND (ti:"ANDNOT") AND (ti:"NOT")'),
        ("au:example", _DEFAULT_FIELDS, '(ti:"au:example" OR abs:"au:example")'),
        ("(graph)", ("abs",), '(abs:"(graph)")'),
        ("50% %22", ("abs",), '(abs:"50%") AND (abs:"%22")'),
        ("graph?", _DEFAULT_FIELDS, '(ti:"graph?" OR abs:"graph?")'),
        ("A*", ("ti",), '(ti:"A*")'),
        ("a?b", ("abs",), '(abs:"a?b")'),
        ("a*b", ("ti",), '(ti:"a*b")'),
        ("&&", ("ti",), '(ti:"&&")'),
        ("||", ("abs",), '(abs:"||")'),
        ("a&&b", ("ti",), '(ti:"a&&b")'),
        ("a||b", ("abs",), '(abs:"a||b")'),
        ('"graph? A* a&&b a||b"', ("ti",), '(ti:"graph? A* a&&b a||b")'),
        ("graph?\\", ("ti",), '(ti:"graph?\\ ")'),
        ("a&&b\\", ("abs",), '(abs:"a&&b\\ ")'),
        ('"submittedDate:[2020 to 2021]"', ("ti",), '(ti:"submittedDate:[2020 to 2021]")'),
        ('"submittedDate:[20 TO 21]"', ("ti",), '(ti:"submittedDate:[20 TO 21]")'),
        ("LastUpdatedDate:example", ("ti",), '(ti:"LastUpdatedDate:example")'),
        ('"" graph ""', _DEFAULT_FIELDS, "(ti:graph OR abs:graph)"),
    ],
)
async def test_arxiv_query_compiler(query: str, fields: tuple[str, ...], expected: str) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, text='<feed xmlns="http://www.w3.org/2005/Atom"/>')

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="arxiv")
        await ArxivProvider(executor, query_fields=fields).search(query)

    [request] = requests
    assert request.method == "GET"
    assert request.url.params["search_query"] == expected


@pytest.mark.parametrize("query", ["", "\t \n", '""', ' "" \t "" '])
async def test_arxiv_query_compiler_no_searchable_terms(query: str) -> None:
    executor = RecordingJsonExecutor([])
    with pytest.raises(ProtocolFailure) as caught:
        await ArxivProvider(executor).search(query)
    assert caught.value.code is ErrorCode.PROTOCOL_ERROR
    assert executor.requests == []


@pytest.mark.parametrize(
    "query",
    [
        'a"b',
        'a""b',
        '"open',
        'end"',
        r"a\"b",
        '""open',
        '"graph""model"',
        '" edge"',
        '"edge\t"',
        '"line\nbreak"',
        '"carriage\rreturn"',
        "lastUpdatedDate:example",
        '"prefixlastUpdatedDate:suffix"',
        '"submittedDate:[2020 TO 2021]"',
        '"prefix submittedDate:[20-0 TO ２０２１] suffix"',
        "unpaired\ud800",
        "graph\x00model",
        "graph\x01model",
        "graph\x08model",
        '"graph\x0bmodel"',
        '"graph\x0cmodel"',
        "graph\x0emodel",
        '"graph\x1fmodel"',
        "graph\ufffemodel",
        '"graph\uffffmodel"',
    ],
)
async def test_arxiv_unrepresentable_literal_fails_before_http(query: str) -> None:
    executor = RecordingJsonExecutor([])
    with pytest.raises(ProtocolFailure) as caught:
        await ArxivProvider(executor).search(query)
    assert caught.value.code is ErrorCode.PROTOCOL_ERROR
    assert caught.value.message == "arxiv/paper_search: query contains an unrepresentable literal"
    assert executor.requests == []


async def test_arxiv_rejects_oversized_encoded_query_before_transport() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, text='<feed xmlns="http://www.w3.org/2005/Atom"/>')

    query = " ".join(["a", "b", "c"] * 900)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="arxiv")
        with pytest.raises(ProtocolFailure) as caught:
            await ArxivProvider(executor).search(query)

    assert caught.value.code is ErrorCode.PROTOCOL_ERROR
    assert caught.value.message == "arxiv/paper_search: request URL could not be constructed"
    assert requests == []


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"max_results": 1},
        {"sortBy": "submittedDate"},
        {"sortOrder": "ascending"},
        {"max_results": 100, "sortBy": "lastUpdatedDate"},
        {"max_results": 8, "sortOrder": "descending"},
        {"sortBy": "relevance", "sortOrder": "ascending"},
        {"max_results": 10, "sortBy": "relevance", "sortOrder": "descending"},
    ],
)
async def test_arxiv_independent_search_options(fields: dict[str, object]) -> None:
    transport, requests = recording_response_transport(200, (FIXTURES / "search.xml").read_bytes())
    async with httpx.AsyncClient(transport=transport) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="arxiv")
        provider = _registered_arxiv(ArxivProvider(executor, query_fields=["abs"]))
        binding = provider.bind_prepared_search(
            SearchInputs("graph", None), provider.prepare_search_options(fields)
        )
        assert binding is not None
        await provider.search(binding.query, effective_options=binding.options)

    [request] = requests
    assert request.url.query == urlencode({"search_query": "(abs:graph)", **fields}).encode("ascii")


@pytest.mark.parametrize("empty_response", [False, True])
async def test_arxiv_uses_configured_search_options(empty_response: bool) -> None:
    requests: list[httpx.Request] = []
    body = (
        '<feed xmlns="http://www.w3.org/2005/Atom"/>'
        if empty_response
        else (FIXTURES / "search.xml").read_text()
    )

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, text=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        executor = HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name="arxiv")
        provider = ArxivProvider(executor, query_fields=["abs"])
        options = prepare_options(
            provider.search_policy,
            {"max_results": 25, "sortBy": "submittedDate", "sortOrder": "ascending"},
            {},
        )
        hits = await provider.search('图谱 "neural networks" 50% %22', effective_options=options)

    assert len(hits) == (0 if empty_response else 1)
    [request] = requests
    assert request.method == "GET"
    assert request.url.path == "/api/query"
    expected = {
        "search_query": '(abs:图谱) AND (abs:"neural networks") AND (abs:"50%") AND (abs:"%22")',
        "max_results": "25",
        "sortBy": "submittedDate",
        "sortOrder": "ascending",
    }
    assert dict(request.url.params) == expected
    assert request.url.query == urlencode(expected).encode("ascii")


async def test_arxiv_preserves_upstream_results_without_client_sort_or_truncation() -> None:
    body = """<feed xmlns="http://www.w3.org/2005/Atom">
      <entry><id>https://arxiv.org/abs/2402.00002</id><title>Z first</title>
        <published>2024-02-02</published></entry>
      <entry><id>https://arxiv.org/abs/2401.00001</id><title>A second</title>
        <published>2024-01-01</published></entry>
    </feed>"""
    executor = RecordingJsonExecutor([body])

    options = prepare_options(
        ArxivProvider.search_policy,
        {},
        {"max_results": 1, "sortBy": "submittedDate", "sortOrder": "ascending"},
    )
    hits = await ArxivProvider(executor).search("graph", effective_options=options)

    assert [hit.source_id for hit in hits] == ["2402.00002", "2401.00001"]
    assert [hit.title for hit in hits] == ["Z first", "A second"]
    [request] = executor.requests
    assert request.params is not None
    assert request.params["max_results"] == 1


@pytest.mark.parametrize("custom_options", [False, True])
async def test_runtime_arxiv_options_reach_real_http_request(
    tmp_path: Path, custom_options: bool
) -> None:
    from agent_search_gateway.runtime.assembly import Runtime
    from agent_search_gateway.storage.paths import RuntimePaths
    from tests.support.native_config import resolve_with_postprocessor

    options: dict[str, object] = (
        {
            "query_fields": ["abs"],
            "instances": [
                {
                    "name": "query",
                    "interface": "academic",
                    "endpoint": "query",
                    "enabled": True,
                    "extra_body": {
                        "max_results": 25,
                        "sortBy": "submittedDate",
                        "sortOrder": "ascending",
                    },
                }
            ],
        }
        if custom_options
        else {
            "instances": [
                {"name": "query", "interface": "academic", "endpoint": "query", "enabled": True}
            ]
        }
    )
    resolved = resolve_with_postprocessor(
        {
            "providers": {
                "arxiv": {
                    "credentials": [{"api_url": "https://arxiv.example.test/query"}],
                    **options,
                }
            }
        },
        {},
    )
    requests: list[httpx.Request] = []
    body = (FIXTURES / "search.xml").read_text()

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, text=body)

    runtime = await Runtime.build(
        resolved,
        RuntimePaths.from_home(tmp_path),
        http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    try:
        provider = runtime.bindings.directory[InstanceKey("arxiv", "query")].target
        assert isinstance(provider, PooledAcademicProvider)
        assert provider.name == "arxiv"
        hits = await provider.search('图谱 "neural networks" 50% %22')
    finally:
        await runtime.aclose()

    assert [hit.source_id for hit in hits] == ["2401.12345"]
    [request] = requests
    assert request.method == "GET"
    assert request.url.host == "arxiv.example.test"
    assert request.url.path == "/query"
    expected = {
        "search_query": (
            '(abs:图谱) AND (abs:"neural networks") AND (abs:"50%") AND (abs:"%22")'
            if custom_options
            else '(ti:图谱 OR abs:图谱) AND (ti:"neural networks" OR abs:"neural networks")'
            ' AND (ti:"50%" OR abs:"50%") AND (ti:"%22" OR abs:"%22")'
        ),
    }
    if custom_options:
        expected.update(max_results="25", sortBy="submittedDate", sortOrder="ascending")
    assert dict(request.url.params) == expected
    assert request.url.query == urlencode(expected).encode("ascii")


async def test_arxiv_honors_shared_retry_after() -> None:

    requests: list[httpx.Request] = []
    delays: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(429, headers={"Retry-After": "5"}, request=request)
        return httpx.Response(200, text=(FIXTURES / "search.xml").read_text(), request=request)

    async def sleep(delay: float) -> None:
        delays.append(delay)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        executor = HttpExecutor(
            client,
            RetryPolicy(2, 0.25, 2.0, 30.0),
            provider_name="arxiv",
            sleep=sleep,
        )
        hits = await ArxivProvider(executor).search("graph transformers")

    assert len(requests) == 2
    assert requests[0].url == requests[1].url
    assert requests[0].url.params["search_query"] == _GRAPH_TRANSFORMERS
    assert delays == [5.0]
    assert len(hits) == 1
    assert hits[0].arxiv_id == "2401.12345"
    assert hits[0].title == "Example arXiv Paper"
    assert hits[0].authors == ("Alice Example", "Bob Example")


async def test_arxiv_maps_atom_feed_and_isolates_malformed_entry() -> None:
    executor = RecordingJsonExecutor([(FIXTURES / "search.xml").read_text()])
    provider = ArxivProvider(executor)

    hits = await provider.search("graph transformers")

    assert len(hits) == 1
    hit = hits[0]
    assert hit.source == "arxiv"
    assert hit.source_id == "2401.12345"
    assert hit.arxiv_id == "2401.12345"
    assert hit.title == "Example arXiv Paper"
    assert hit.authors == ("Alice Example", "Bob Example")
    assert hit.abstract == "Example abstract."
    assert hit.doi == "10.1000/arxiv.example"
    assert hit.published_date == date(2024, 1, 2)
    assert hit.updated_date == date(2024, 2, 3)
    assert hit.topics == ("cs.AI", "cs.LG")
    assert hit.url == "https://arxiv.org/abs/2401.12345v2"
    assert hit.pdf_url == "https://arxiv.org/pdf/2401.12345v2.pdf"

    [request] = executor.requests
    assert request.method == "GET"
    assert request.stage == "paper_search"
    assert request.response_mode == "xml"
    assert request.headers is None
    assert request.params == {"search_query": _GRAPH_TRANSFORMERS}


async def test_arxiv_malformed_xml_envelope_is_protocol_failure() -> None:
    executor = RecordingJsonExecutor([(FIXTURES / "malformed.xml").read_text()])
    with pytest.raises(ProtocolFailure) as caught:
        await ArxivProvider(executor).search("query")
    assert caught.value.code is ErrorCode.PROTOCOL_ERROR


@pytest.mark.parametrize(
    "key",
    [
        "search_query",
        "query_fields",
        "query",
        "id_list",
        "format",
        "response_mode",
        "response_format",
        "output",
        "callback",
        "callback_url",
        "callbackUrl",
        "webhook",
        "webhook_url",
        "webhookUrl",
        "actions",
    ],
)
def test_arxiv_protects_compiler_inputs_and_atom_response(key: str) -> None:
    fields = {key: "private-marker"}
    for configured, override in [(fields, {}), ({}, fields)]:
        with pytest.raises(OptionError, match="Protected"):
            prepare_options(ArxivProvider.search_policy, configured, override)


@pytest.mark.parametrize("pooled", [False, True])
async def test_arxiv_private_parser_error_does_not_retain_reflected_detail(pooled: bool) -> None:
    marker = "private-future-value"
    fields: dict[str, object] = {"futureFilter": marker}
    executor = RecordingJsonExecutor([ET.ParseError(marker)])
    adapter = ArxivProvider(executor)
    with pytest.raises(ProtocolFailure) as caught:
        if pooled:
            source = PooledAcademicProvider(
                CredentialPool(
                    "academic",
                    "arxiv",
                    [
                        CredentialMember(
                            NativeAdapters({("query", "academic"): adapter}), CapacityGate(1)
                        )
                    ],
                ),
                key=InstanceKey("arxiv", "query"),
                adapter_key=("query", "academic"),
                policies={"search": adapter.search_policy},
                extra_body={"search": fields},
            )
            await source.search("query")
        else:
            options = prepare_options(adapter.search_policy, {}, fields)
            await adapter.search("query", effective_options=options)
    [request] = executor.requests
    assert request.private_options
    failure = caught.value
    assert failure.message == "arxiv/paper_search: response was not valid Atom XML"
    assert marker not in repr((vars(failure), failure.__cause__, failure.__context__))


async def test_arxiv_http_failure_propagates_without_adapter_retry() -> None:
    failure = ExecutionFailure(ErrorCode.ALL_PROVIDERS_FAILED, "transport")
    executor = RecordingJsonExecutor([failure])
    with pytest.raises(ExecutionFailure):
        await ArxivProvider(executor).search("query")
    assert len(executor.requests) == 1


@pytest.mark.parametrize(
    "case", ["valid", "mixed", "all_invalid", "empty", "decode", "wrong_root", "wrong_namespace"]
)
async def test_xml_provider_reports_response_and_candidate_diagnostics(
    caplog: pytest.LogCaptureFixture, case: str
) -> None:
    import logging

    caplog.set_level(logging.DEBUG)
    body = (
        (FIXTURES / "search.xml").read_text().replace("Example abstract.", "PRIVATE_XML_BODY café")
    )
    root = ET.fromstring(body)
    entries = root.findall("{http://www.w3.org/2005/Atom}entry")
    if case == "valid":
        root.remove(entries[1])
    elif case == "all_invalid":
        root.remove(entries[0])
    elif case == "empty":
        for entry in entries:
            root.remove(entry)
    body = ET.tostring(root, encoding="unicode")
    if case == "decode":
        body = (FIXTURES / "malformed.xml").read_text() + "PRIVATE_XML_BODY"
    elif case == "wrong_root":
        body = "<html><body>PRIVATE_HTML_BODY captcha validation</body></html>"
    elif case == "wrong_namespace":
        body = '<feed xmlns="urn:wrong"><entry>PRIVATE_XML_BODY</entry></feed>'
    invalid_envelope = case in ("decode", "wrong_root", "wrong_namespace")
    received = {"valid": 1, "mixed": 2, "all_invalid": 1, "empty": 0}.get(case, 0)
    accepted = int(case in ("valid", "mixed"))
    rejected = received - accepted
    response = httpx.Response(
        200,
        content=body.encode("utf-16"),
        headers={"content-type": "application/atom+xml; charset=utf-16"},
    )
    async with academic_response("arxiv", response=response) as executor:
        provider = ArxivProvider(executor)
        if invalid_envelope:
            with pytest.raises(ProtocolFailure) as caught:
                await provider.search("query")
            assert caught.value.code is ErrorCode.PROTOCOL_ERROR
            assert caught.value.message == (
                "arxiv/paper_search: response was not valid Atom XML"
                if case == "decode"
                else "arxiv/paper_search: response Atom envelope was invalid"
            )
        else:
            assert len(await provider.search("query")) == accepted

    records = assert_response_classification(
        caplog,
        response,
        case,
        response_kind="unknown" if case == "decode" else "xml",
        invalid_envelope=invalid_envelope,
        content_type="application/atom+xml",
    )
    assert_candidate_counts(
        records,
        "arxiv",
        received,
        accepted,
        {"missing_required_field": rejected} if rejected else {},
        summary_expected=not invalid_envelope,
    )
    assert_private_payload_absent(records)


@pytest.mark.parametrize("custom_options", [False, True])
async def test_arxiv_registry_constructs_resolved_search_options(custom_options: bool) -> None:
    from tests.support.native_config import resolve_with_postprocessor

    binding = builtin_definitions()["arxiv"].endpoints["query"].bindings["academic"]
    options: dict[str, object] = (
        {
            "query_fields": ["abs", "ti"],
            "instances": [
                {
                    "name": "query",
                    "interface": "academic",
                    "endpoint": "query",
                    "enabled": True,
                    "extra_body": {
                        "max_results": 100,
                        "sortBy": "lastUpdatedDate",
                        "sortOrder": "ascending",
                    },
                }
            ],
        }
        if custom_options
        else {
            "instances": [
                {"name": "query", "interface": "academic", "endpoint": "query", "enabled": True}
            ]
        }
    )
    credential = {"api_url": "https://arxiv.example.test/query"} if custom_options else {}
    [config, _] = resolve_with_postprocessor(
        {"providers": {"arxiv": {"credentials": [credential], **options}}},
        {},
    ).providers
    executor = RecordingJsonExecutor([(FIXTURES / "search.xml").read_text()])
    provider = binding.factory(executor=executor, **config.credentials[0].options)
    assert isinstance(provider, ArxivProvider)
    assert provider._query_fields == (("abs", "ti") if custom_options else ("ti", "abs"))
    policy = binding.policy
    assert policy is not None
    prepared = prepare_options(policy, config.instances[0].defaults, {})
    assert len(await provider.search("graph transformers", effective_options=prepared)) == 1
    [request] = executor.requests
    assert request.private_options is custom_options
    assert request.url == (
        "https://arxiv.example.test/query"
        if custom_options
        else "https://export.arxiv.org/api/query"
    )
    expected: dict[str, object] = {
        "search_query": (
            "(abs:graph OR ti:graph) AND (abs:transformers OR ti:transformers)"
            if custom_options
            else _GRAPH_TRANSFORMERS
        ),
    }
    if custom_options:
        expected.update(max_results=100, sortBy="lastUpdatedDate", sortOrder="ascending")
    assert request.params == expected


@pytest.mark.parametrize("enabled", [False, True])
def test_arxiv_resolved_options_snapshot_lists_before_factory(enabled: bool) -> None:
    from tests.support.native_config import resolve_with_postprocessor

    fields = ["abs", "ti"]
    table = {
        "instances": [
            {"name": "query", "interface": "academic", "endpoint": "query", "enabled": enabled}
        ],
        "query_fields": fields,
        "credentials": [{}],
    }
    binding = builtin_definitions()["arxiv"].endpoints["query"].bindings["academic"]
    [config, _] = resolve_with_postprocessor({"providers": {"arxiv": table}}, {}).providers
    assert table["query_fields"] == ["abs", "ti"]
    if not enabled:
        assert config.credentials == () and not config.instances[0].enabled
        table["instances"] = [{"name": "query", "interface": "academic", "endpoint": "query"}]
        config, _ = resolve_with_postprocessor({"providers": {"arxiv": table}}, {}).providers
    fields.clear()

    provider = binding.factory(executor=RecordingJsonExecutor([]), **config.credentials[0].options)

    assert isinstance(provider, ArxivProvider)
    assert provider._query_fields == ("abs", "ti")


def test_arxiv_constructor_snapshots_mutable_query_fields() -> None:
    fields = ["abs", "ti"]
    provider = ArxivProvider(RecordingJsonExecutor([]), query_fields=fields)
    fields[:] = ["ti"]
    assert provider._query_fields == ("abs", "ti")
