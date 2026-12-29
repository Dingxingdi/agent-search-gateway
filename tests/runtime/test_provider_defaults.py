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

from agent_search_gateway.config.loader import load_toml
from agent_search_gateway.config.resolve import resolve_config
from agent_search_gateway.contracts.inputs import SearchInputs
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.options import NativeOptions, OptionError, PreparedOptions
from agent_search_gateway.contracts.requests import FetchOverrides, parse_search_request
from agent_search_gateway.errors import InputFailure
from agent_search_gateway.fetch.options import FetchPreflight
from agent_search_gateway.providers.native.pooled import PooledAcademicProvider, PooledWebProvider
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime.assembly import Runtime
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.url_normalization import normalize_url
from tests.support.endpoint_cases import CaseKey
from tests.support.provider_default_cases import (
    OPEN_WEBSEARCH_ENGINES,
    V9_FIELDS,
    V9Field,
)
from tests.support.provider_option_cases import CASES, OperationCase
from tests.support.search_input_cases import FIXTURES, assert_request

_INERT_STAGES = """
[providers.llm]
type = "llm"
credentials = [{ api_url = "https://llm.test", api_key_env = "LLM" }]

[[providers.llm.instances]]
name = "processing"
protocol = "openai"
endpoint = "chat_completions"
interface = "processing"
model = "test"
enabled = true

[fetch_llm]
providers = [{ provider = "llm", instance = "processing" }]

[retry]
max_attempts = 1
"""


def _fields(rows: tuple[V9Field, ...], *, alternate: bool = False) -> NativeOptions:
    fields: NativeOptions = {}
    for row in rows:
        parent = fields
        for name in row.option_path[:-1]:
            child = parent.setdefault(name, {})
            assert isinstance(child, dict)
            parent = child
        assert row.option_path[-1] not in parent
        parent[row.option_path[-1]] = deepcopy(row.override if alternate else row.former)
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
    name, endpoint, interface = key
    target = CASES[key].target
    selected = InstanceKey(name, endpoint)
    search = runtime.bindings.directory[selected].target
    if interface == "fetch":
        assert isinstance(search, PooledWebProvider)
        url = normalize_url(target)
        options = FetchPreflight(runtime.bindings.fetch_view).prepare_fetch_options(
            {name: FetchOverrides(extra_body=supplied)}, url=url
        )[selected]
        with _check_snapshot(options, supplied, search._configured):
            return await search.fetch(url, effective_options=options)

    assert isinstance(search, PooledAcademicProvider | PooledWebProvider)
    fields: dict[str, object] = {"instance": endpoint}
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
    prepared = search.prepare_search_options(entry.extra_body)
    binding = search.bind_prepared_search(SearchInputs(target, None), prepared)
    assert binding is not None and binding.options is not None
    with _check_snapshot(binding.options, supplied, entry.extra_body, search._configured):
        return await search.search(binding.query, effective_options=binding.options)


@asynccontextmanager
async def _runtime(
    home: Path, key: CaseKey, pins: tuple[V9Field, ...]
) -> AsyncIterator[tuple[Runtime, list[httpx.Request]]]:
    name, endpoint, interface = key
    case = CASES[key]
    catalog = dict(builtin_definitions())
    source = catalog[name]
    operation = source.endpoints[endpoint]
    binding = operation.bindings[interface]
    factory = Mock(wraps=binding.factory)
    wrapped = replace(binding, factory=factory)
    observed = replace(operation, bindings={**operation.bindings, interface: wrapped})
    catalog[name] = replace(source, endpoints={**source.endpoints, endpoint: observed})
    keyed = source.authentication != "none" or name == "youcom"
    contact = source.contact != "none"
    if interface == "academic":
        kwargs = {"executor", "api_url"}
        if keyed:
            kwargs.add("api_key")
        if contact:
            kwargs.add("contact_email")
    else:
        kwargs = {"name", "http_executor", "api_url"}
        if keyed:
            kwargs.add("secret")

    table = f"providers.{name}"
    lines = [
        _INERT_STAGES,
        f"[[{table}.instances]]",
        f'name = "{endpoint}"',
        f'endpoint = "{endpoint}"',
        f'interface = "{interface}"',
        "enabled = true",
    ]
    for row in pins:
        lines.append(f"extra_body.{'.'.join(row.option_path)} = {row.toml_value}")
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
        catalog,
        {"LLM": "llm", "KEY": "PRIVATE_AUTH", "CONTACT": "contact@example.test"},
    )
    [provider] = (p for p in config.providers if p.name == name)
    [member] = provider.http_credentials
    assert member.options == {"api_url": case.api_url}
    [instance] = provider.instances
    assert instance.interface == interface and instance.key == InstanceKey(name, endpoint)
    configured = _fields(pins)
    assert instance.defaults == configured

    directory = FIXTURES / "academic" if interface == "academic" and name != "valyu" else FIXTURES
    response = case.response_bytes(directory / name)
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=response)

    transport = httpx.MockTransport(respond)
    runtime = await Runtime.build(
        config,
        RuntimePaths.from_home(home),
        http_client_factory=lambda **_: httpx.AsyncClient(transport=transport),
    )
    try:
        factory.assert_called_once()
        assert not factory.call_args.args
        assert set(factory.call_args.kwargs) == kwargs
        yield runtime, requests
        assert raw == before
        assert instance.defaults == configured
    finally:
        await runtime.aclose()


async def _exercise(
    home: Path,
    key: CaseKey,
    pins: tuple[V9Field, ...],
    overrides: tuple[NativeOptions, ...],
) -> None:
    configured = _fields(pins)
    case = CASES[key]
    async with _runtime(home, key, pins) as (runtime, requests):

        async def check(supplied: NativeOptions) -> tuple[httpx.URL, bytes]:
            snapshot = deepcopy(supplied)
            assert await _send(runtime, key, supplied) == case.result
            assert supplied == snapshot
            [request] = requests
            assert_request(request, case, _expected(case, {**configured, **snapshot}))
            requests.clear()
            return request.url, request.content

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
    bindings = {row.binding for row in V9_FIELDS}
    assert len(bindings) == 25 and bindings <= CASES.keys()


@pytest.mark.parametrize("operation", ["search", "fetch"])
@pytest.mark.parametrize("flag", ["js_render", "premium_proxy"])
async def test_zenrows_manual_options_and_conflicts(
    tmp_path: Path, operation: str, flag: str
) -> None:
    auto = next(row for row in V9_FIELDS if row.key == ("web", "zenrows", operation))
    key = auto.binding
    case = CASES[key]
    manual = V9Field(auto.key, (flag,), False, True, "false")
    await _exercise(tmp_path / "manual", key, (), ({flag: True}, {flag: False}))
    for pin, conflict in ((auto, manual), (manual, auto)):
        async with _runtime(tmp_path / pin.path[0], key, (pin,)) as (runtime, requests):
            with pytest.raises(InputFailure if operation == "fetch" else OptionError):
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
    if row.binding == OPEN_WEBSEARCH_ENGINES.binding:
        trigger = (OPEN_WEBSEARCH_ENGINES,)
        engines = _fields(trigger)
        await _exercise(
            tmp_path / "entry",
            row.binding,
            (),
            (engines, _fields(trigger, alternate=True), {**engines, **alternate}),
        )
        await _exercise(tmp_path / "engines", row.binding, trigger, (former, alternate))
        await _exercise(tmp_path / "both", row.binding, trigger + rows, (alternate,))
    await _exercise(tmp_path / "plain", row.binding, (), (former, alternate))
    await _exercise(tmp_path / "pinned", row.binding, rows, (deepcopy(alternate),))


@pytest.mark.parametrize("key", dict.fromkeys(row.binding for row in V9_FIELDS), ids="-".join)
async def test_complete_v9_request(tmp_path: Path, key: CaseKey) -> None:
    rows = tuple(row for row in V9_FIELDS if row.binding == key)
    if key == OPEN_WEBSEARCH_ENGINES.binding:
        rows = (OPEN_WEBSEARCH_ENGINES, *rows)
    await _exercise(tmp_path / "complete", key, (), (_fields(rows),))
