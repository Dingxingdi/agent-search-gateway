"""Exercise former defaults through real configuration, pooled providers and HTTP."""

from collections import Counter
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from agent_search_gateway.config import load_toml, resolve_config
from agent_search_gateway.contracts.inputs import SearchInputs
from agent_search_gateway.contracts.options import (
    NativeOptions,
    OptionError,
    PreparedOptions,
    prepare_selected_options,
)
from agent_search_gateway.providers.academic.defaults import (
    build_default_academic_registry,
    build_default_oa_resolver_registry,
)
from agent_search_gateway.providers.academic.registry import AcademicProviderRegistry
from agent_search_gateway.providers.defaults import build_default_registry
from agent_search_gateway.providers.pooled import PooledAcademicProvider, PooledWebProvider
from agent_search_gateway.providers.registry import ProviderRegistry
from agent_search_gateway.runtime import Runtime
from agent_search_gateway.search_request import parse_search_request
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.url_normalization import normalize_url
from tests.support.provider_default_cases import OPEN_WEBSEARCH_ENGINES, V9_FIELDS, V9Field
from tests.support.provider_option_cases import CASES, CaseKey, OperationCase
from tests.support.search_input_cases import FIXTURES, assert_request

_INERT_STAGES = """
[providers.llm]
type = "llm"
protocol = "openai"
api_endpoint = "chat_completions"
credentials = [{ api_url = "https://llm.test", api_key_env = "LLM" }]

[fetch_llm]
providers = [{ provider = "llm", model = "test" }]

[retry]
max_attempts = 1
"""


def _fields(rows: tuple[V9Field, ...], *, alternate: bool = False) -> NativeOptions:
    fields: NativeOptions = {}
    for row in rows:
        parent = fields
        for name in row.path[:-1]:
            child = parent.setdefault(name, {})
            assert isinstance(child, dict)
            parent = child
        assert row.path[-1] not in parent
        parent[row.path[-1]] = deepcopy(row.override if alternate else row.former)
    return fields


def _expected(case: OperationCase, explicit: NativeOptions) -> NativeOptions:
    if case.method == "GET":
        return {**case.baseline, **{k: str(v) for k, v in explicit.items()}}
    return {**case.baseline, **explicit}


def _containers(value: object) -> Iterator[int]:
    if isinstance(value, (list, dict)):
        yield id(value)
        for child in value.values() if isinstance(value, dict) else value:
            yield from _containers(child)


@contextmanager
def _check_snapshot(options: PreparedOptions, *inputs: object) -> Iterator[None]:
    before = deepcopy(options)
    owned = set(_containers(options.values))
    for value in inputs:
        assert owned.isdisjoint(_containers(value))
    yield
    assert options == before


async def _send(runtime: Runtime, key: CaseKey, supplied: NativeOptions) -> object:
    family, name, operation = key
    target = CASES[key].target
    if operation == "fetch":
        [fetch] = runtime.web_fetch_providers
        assert isinstance(fetch, PooledWebProvider)
        url = normalize_url(target)
        options = prepare_selected_options([fetch], "fetch", {name: supplied}, target=url)[name]
        with _check_snapshot(options, supplied, fetch._configured):
            return await fetch.fetch(url, effective_options=options)

    if family == "academic":
        [paper] = runtime.academic_search_providers
        assert isinstance(paper, PooledAcademicProvider)
        search: PooledAcademicProvider | PooledWebProvider = paper
    else:
        [web] = runtime.web_search_providers
        assert isinstance(web, PooledWebProvider)
        search = web
    fields: dict[str, object] = {"interface": family}
    if supplied:
        fields["extra_body"] = supplied
    request = parse_search_request(
        {
            "keywords": [target],
            "providers": {name: [fields]},
        }
    )
    assert request.providers is not None
    [entry] = request.providers[name]
    binding = search.prepare_search(SearchInputs(target, None), entry)
    assert binding is not None and binding.options is not None
    with _check_snapshot(binding.options, supplied, entry.extra_body, search._configured):
        return await search.search(binding.query, effective_options=binding.options)


@asynccontextmanager
async def _runtime(
    home: Path, key: CaseKey, pins: tuple[V9Field, ...]
) -> AsyncIterator[tuple[Runtime, list[httpx.Request]]]:
    family, name, operation = key
    case = CASES[key]
    web = ProviderRegistry()
    academic = AcademicProviderRegistry()
    oa = build_default_oa_resolver_registry()
    if family == "academic":
        source = build_default_academic_registry().require(name)
        factory = Mock(wraps=source.factory)
        academic.register(replace(source, factory=factory))
        interface = "academic"
        keyed = source.authentication != "none"
        contact = source.contact != "none"
        kwargs = {"executor", "api_url"}
        if keyed:
            kwargs.add("api_key")
        if contact:
            kwargs.add("contact_email")
    else:
        adapter = build_default_registry().require(name)
        factory = Mock(wraps=adapter.factory)
        web.register(replace(adapter, factory=factory))
        interface = "web" if operation == "search" else "fetch"
        keyed = adapter.requires_api_key or name == "youcom"
        contact = False
        kwargs = {"name", "http_executor", "api_url"}
        if keyed:
            kwargs.add("secret")

    table = f"providers.{name}"
    lines = [_INERT_STAGES, f"[{table}]", f"{interface}.enabled = true"]
    for row in pins:
        lines.append(f"{interface}.extra_body.{'.'.join(row.path)} = {row.toml_value}")
    lines.extend([f"[[{table}.credentials]]", f'api_url = "{case.api_url}"'])
    if keyed:
        lines.append('api_key_env = "KEY"')
    if contact:
        lines.append('contact_email_env = "CONTACT"')
    home.mkdir()
    path = home / "config.toml"
    path.write_text("\n".join(lines), encoding="utf-8")
    raw = load_toml(path)
    before = deepcopy(raw)
    config = resolve_config(
        raw,
        web,
        {"LLM": "llm", "KEY": "PRIVATE_AUTH", "CONTACT": "contact@example.test"},
        academic_registry=academic,
        oa_resolver_registry=oa,
    )
    [provider] = (p for p in config.providers if p.name == name)
    [member] = provider.credentials
    assert member.options == {"api_url": case.api_url}
    assert list(provider.interfaces) == [interface]
    configured = _fields(pins)
    assert next(iter(provider.interfaces.values())).extra_body == configured

    directory = FIXTURES / "academic" if family == "academic" and name != "valyu" else FIXTURES
    branches = (case,) if case.second_branch is None else (case, case.second_branch)
    responses = {branch.path: branch.response_bytes(directory / name) for branch in branches}
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=responses[request.url.path])

    transport = httpx.MockTransport(respond)
    runtime = await Runtime.build(
        config,
        RuntimePaths.from_home(home),
        registry=web,
        academic_registry=academic,
        oa_resolver_registry=oa,
        http_client_factory=lambda **_: httpx.AsyncClient(transport=transport),
    )
    try:
        factory.assert_called_once()
        assert not factory.call_args.args
        assert set(factory.call_args.kwargs) == kwargs
        yield runtime, requests
        assert raw == before
        assert next(iter(provider.interfaces.values())).extra_body == configured
    finally:
        await runtime.aclose()


async def _exercise(
    home: Path,
    key: CaseKey,
    pins: tuple[V9Field, ...],
    overrides: tuple[NativeOptions, ...],
) -> None:
    case = CASES[key]
    configured = _fields(pins)
    second = case.second_branch
    branches = (case,) if second is None else (case, second)
    result = case.result
    if second is not None:
        assert isinstance(result, list) and isinstance(second.result, list)
        result = [*result, *second.result]
    async with _runtime(home, key, pins) as (runtime, requests):

        async def check(supplied: NativeOptions) -> dict[str, tuple[httpx.URL, bytes]]:
            snapshot = deepcopy(supplied)
            assert await _send(runtime, key, supplied) == result
            assert supplied == snapshot
            by_path = {request.url.path: request for request in requests}
            assert len(by_path) == len(requests) == len(branches)
            for branch in branches:
                explicit = {**configured, **snapshot}
                if second is not None:
                    name = branch.path.rsplit("/", 1)[1]
                    fields = explicit.get(name, {})
                    assert isinstance(fields, dict)
                    explicit = fields
                assert_request(by_path[branch.path], branch, _expected(branch, explicit))
            requests.clear()
            return {path: (request.url, request.content) for path, request in by_path.items()}

        first = await check({})
        for override in overrides:
            await check(override)
            assert await check({}) == first


def test_provider_default_inventory() -> None:
    paths = [(row.key, row.path) for row in V9_FIELDS]
    assert len(set(paths)) == len(paths) == 37
    ordinary = {
        ("web", "brave", "search"): 1,
        ("web", "anysearch", "search"): 1,
        ("web", "keenable", "search"): 1,
        ("web", "langsearch", "search"): 1,
        ("web", "linkup", "fetch"): 1,
        ("web", "youcom", "search"): 1,
        ("web", "nimble", "search"): 2,
        ("web", "context_dev", "search"): 1,
        ("web", "context_dev", "fetch"): 1,
        ("web", "valyu", "search"): 2,
        ("web", "valyu", "fetch"): 2,
        ("web", "firecrawl", "search"): 2,
        ("web", "firecrawl", "fetch"): 2,
        ("academic", "valyu", "search"): 2,
        ("academic", "arxiv", "search"): 3,
        ("academic", "semantic_scholar", "search"): 1,
        ("academic", "openalex", "search"): 1,
        ("academic", "dblp", "search"): 1,
        ("academic", "crossref", "search"): 3,
        ("academic", "core", "search"): 2,
    }
    additional = {
        ("web", "baiduqianfan", "search"): 3,
        ("web", "open_websearch", "search"): 1,
        ("web", "zenrows", "search"): 1,
        ("web", "zenrows", "fetch"): 1,
    }
    counts = Counter(row.key for row in V9_FIELDS)
    assert len(ordinary) == 20 and sum(ordinary.values()) == 31
    assert counts == ordinary | additional
    assert len(counts) == 24
    assert counts.keys() <= CASES.keys()


@pytest.mark.parametrize("operation", ["search", "fetch"])
@pytest.mark.parametrize("flag", ["js_render", "premium_proxy"])
async def test_zenrows_manual_options_and_conflicts(
    tmp_path: Path, operation: str, flag: str
) -> None:
    key = ("web", "zenrows", operation)
    case = CASES[key]
    auto = next(row for row in V9_FIELDS if row.key == key)
    manual = V9Field(key, (flag,), False, True, "false")
    await _exercise(tmp_path / "manual", key, (), ({flag: True}, {flag: False}))
    for pin, conflict in ((auto, manual), (manual, auto)):
        async with _runtime(tmp_path / pin.path[0], key, (pin,)) as (runtime, requests):
            with pytest.raises(OptionError):
                await _send(runtime, key, _fields((conflict,)))
            assert not requests
            assert await _send(runtime, key, {}) == case.result
            [request] = requests
            assert_request(request, case, _expected(case, _fields((pin,))))


@pytest.mark.parametrize("row", V9_FIELDS, ids=lambda row: "-".join((*row.key, *row.path)))
async def test_provider_default_path(tmp_path: Path, row: V9Field) -> None:
    rows = (row,)
    former = _fields(rows)
    alternate = _fields(rows, alternate=True)
    if row.key == OPEN_WEBSEARCH_ENGINES.key:
        trigger = (OPEN_WEBSEARCH_ENGINES,)
        engines = _fields(trigger)
        await _exercise(
            tmp_path / "entry",
            row.key,
            (),
            (engines, _fields(trigger, alternate=True), {**engines, **alternate}),
        )
        await _exercise(tmp_path / "engines", row.key, trigger, (former, alternate))
        await _exercise(tmp_path / "both", row.key, trigger + rows, (alternate,))
    await _exercise(tmp_path / "plain", row.key, (), (former, alternate))
    await _exercise(tmp_path / "pinned", row.key, rows, (deepcopy(alternate),))


@pytest.mark.parametrize("key", dict.fromkeys(row.key for row in V9_FIELDS), ids="-".join)
async def test_complete_v9_request(tmp_path: Path, key: CaseKey) -> None:
    rows = tuple(row for row in V9_FIELDS if row.key == key)
    if key == OPEN_WEBSEARCH_ENGINES.key:
        rows = (OPEN_WEBSEARCH_ENGINES, *rows)
    await _exercise(tmp_path / "complete", key, (), (_fields(rows),))
