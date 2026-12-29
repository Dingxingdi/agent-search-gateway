import asyncio
import json
import tomllib
from contextlib import aclosing
from dataclasses import replace
from io import StringIO
from pathlib import Path
from typing import cast

import httpx
import pytest

from agent_search_gateway.cli.commands import run_status
from agent_search_gateway.config.resolve import ResolvedConfig, resolve_config
from agent_search_gateway.contracts.inventory import (
    PublicInstance,
    PublicInventory,
    PublicProvider,
    encode_inventory,
    parse_inventory,
)
from agent_search_gateway.daemon.socket_probe import SocketProbeResult, SocketState
from agent_search_gateway.daemon.status import StatusObservation
from agent_search_gateway.providers.native.registry import builtin_definitions
from agent_search_gateway.runtime.bindings import build_bindings
from agent_search_gateway.runtime.inventory import public_inventory
from tests.support.http import recording_response_transport
from tests.support.instance_config import PROCESSOR_TOML, PUBLIC_POOL_TOML, unused_web

_NOTE = (
    "Read-only snapshot. Restart after configuration changes. "
    "This list does not indicate health or remaining quota.\n"
)


@pytest.mark.parametrize(
    ("state", "providers", "expected_output", "expected_exit"),
    [
        (
            SocketState.LIVE,
            (
                PublicProvider(
                    "A_1-.x",
                    "agent",
                    (
                        PublicInstance("default", "web"),
                        PublicInstance("papers", "academic", model="chosen"),
                        PublicInstance("page", "fetch"),
                    ),
                ),
            ),
            "[ok] daemon running\nEnabled public instances:\n"
            '  provider="A_1-.x" type=agent instance="default" interface=web\n'
            '  provider="A_1-.x" type=agent instance="papers" interface=academic model="chosen"\n'
            '  provider="A_1-.x" type=agent instance="page" interface=fetch\n' + _NOTE,
            0,
        ),
        (
            SocketState.LIVE,
            (),
            "[ok] daemon running\nEnabled public instances: (none)\n" + _NOTE,
            0,
        ),
        (
            SocketState.LIVE,
            None,
            "[ok] daemon running\n[info] provider list unavailable\n"
            "Check that CLI, MCP server and daemon versions match. "
            "Check which Agent instances are enabled before restarting the daemon.\n",
            0,
        ),
        (SocketState.MISSING, None, "[info] daemon not running\n", 1),
        (
            SocketState.REFUSED,
            None,
            "[fail] daemon socket is stale or refusing connections: /tmp/gateway.sock\n",
            1,
        ),
        (
            SocketState.NOT_SOCKET,
            None,
            "[fail] daemon socket path is not a Unix socket: /tmp/gateway.sock\n",
            1,
        ),
        (
            SocketState.TIMEOUT,
            None,
            "[fail] daemon socket did not respond in time: /tmp/gateway.sock\n",
            1,
        ),
        (
            SocketState.OS_ERROR,
            None,
            "[fail] unable to inspect daemon socket: denied\n",
            1,
        ),
    ],
)
async def test_status_maps_classified_state_once(
    state: SocketState,
    providers: PublicInventory | None,
    expected_output: str,
    expected_exit: int,
    capsys: pytest.CaptureFixture[str],
) -> None:
    socket_file = Path("/tmp/gateway.sock")
    stdout = StringIO()
    calls: list[Path] = []

    async def read(path: Path) -> StatusObservation:
        calls.append(path)
        return StatusObservation(SocketProbeResult(state, reason="denied"), providers)

    exit_code = await run_status(socket_file, stdout=stdout, status_reader=read)

    assert exit_code == expected_exit
    assert stdout.getvalue() == expected_output
    assert capsys.readouterr().err == ""
    assert calls == [socket_file]


@pytest.mark.parametrize(
    ("state", "socket_file", "reason", "expected_body"),
    [
        pytest.param(
            SocketState.OS_ERROR,
            Path("/tmp/gateway.sock"),
            " \r\ndenied\t" + "x" * 301,
            "unable to inspect daemon socket: denied " + "x" * 292 + "…",
            id="reason-whitespace-and-300-character-bound",
        ),
        pytest.param(
            SocketState.OS_ERROR,
            Path("/tmp/gateway.sock"),
            "denied\x1b[2J\u202e",
            r"unable to inspect daemon socket: denied\x1b[2J\u202e",
            id="reason-terminal-controls",
        ),
        pytest.param(
            SocketState.REFUSED,
            Path("/tmp/\x1b[31m"),
            "",
            r"daemon socket is stale or refusing connections: /tmp/\x1b[31m",
            id="path-terminal-controls",
        ),
        pytest.param(
            SocketState.REFUSED,
            Path("/tmp/\r\nnested\t" + "x" * 1100),
            "",
            "daemon socket is stale or refusing connections: /tmp/ nested " + "x" * 938 + "…",
            id="path-whitespace-and-1000-character-body-bound",
        ),
    ],
)
async def test_status_normalizes_reason_and_path(
    state: SocketState, socket_file: Path, reason: str, expected_body: str
) -> None:
    stdout = StringIO()
    calls: list[Path] = []

    async def read(path: Path) -> StatusObservation:
        calls.append(path)
        return StatusObservation(SocketProbeResult(state, reason=reason), None)

    exit_code = await run_status(socket_file, stdout=stdout, status_reader=read)

    assert exit_code == 1
    assert stdout.getvalue() == f"[fail] {expected_body}\n"
    assert stdout.getvalue().count("\n") == 1
    assert len(stdout.getvalue().removeprefix("[fail] ").removesuffix("\n")) <= 1000
    assert calls == [socket_file]


async def test_status_empty_os_reason_uses_fallback() -> None:
    stdout = StringIO()

    async def read(_path: Path) -> StatusObservation:
        return StatusObservation(SocketProbeResult(SocketState.OS_ERROR), None)

    exit_code = await run_status(Path("/tmp/gateway.sock"), stdout=stdout, status_reader=read)

    assert exit_code == 1
    assert stdout.getvalue() == "[fail] unable to inspect daemon socket: OS error\n"


@pytest.mark.parametrize(
    ("failure_kind", "error_type"), [("state", ValueError), ("probe", RuntimeError)]
)
async def test_status_unexpected_probe_or_state_propagates(
    failure_kind: str, error_type: type[Exception]
) -> None:
    socket_file = Path("/tmp/gateway.sock")
    stdout = StringIO()
    calls: list[Path] = []
    probe_error = RuntimeError("probe failed\nsecond line")

    async def read(path: Path) -> StatusObservation:
        calls.append(path)
        if failure_kind == "probe":
            raise probe_error
        return StatusObservation(SocketProbeResult(cast(SocketState, "unsupported")), None)

    with pytest.raises(error_type) as raised:
        await run_status(socket_file, stdout=stdout, status_reader=read)

    if failure_kind == "probe":
        assert raised.value is probe_error
    assert stdout.getvalue() == ""
    assert calls == [socket_file]


async def test_status_cancellation_propagates() -> None:
    socket_file = Path("/tmp/gateway.sock")
    stdout = StringIO()
    calls: list[Path] = []
    cancellation = asyncio.CancelledError()

    async def read(path: Path) -> StatusObservation:
        calls.append(path)
        raise cancellation

    with pytest.raises(asyncio.CancelledError) as raised:
        await run_status(socket_file, stdout=stdout, status_reader=read)

    assert raised.value is cancellation
    assert stdout.getvalue() == ""
    assert calls == [socket_file]


@pytest.mark.parametrize(
    "name", [" x ", 'a"b', "x\n[ok] forged", "x\x1b[31m", "x\u202e", "论文", "长" * 1200]
)
async def test_status_unusual_alias_is_one_lossless_ascii_row(name: str) -> None:
    stdout = StringIO()

    async def read(_path: Path) -> StatusObservation:
        return StatusObservation(
            SocketProbeResult(SocketState.LIVE),
            (PublicProvider(name, "native", (PublicInstance(name, "web", endpoint=name),)),),
        )

    code = await run_status(Path("/tmp/gateway.sock"), stdout=stdout, status_reader=read)

    assert code == 0
    quoted = json.dumps(name, ensure_ascii=True)
    assert stdout.getvalue() == (
        "[ok] daemon running\nEnabled public instances:\n"
        f"  provider={quoted} type=native instance={quoted} interface=web endpoint={quoted}\n"
        + _NOTE
    )
    assert stdout.getvalue().isascii()
    row = stdout.getvalue().splitlines()[2]
    assert json.loads(row.split(" endpoint=", 1)[1]) == name


async def _snapshot(config: ResolvedConfig, *, enabled: int) -> PublicInventory:
    transport, sent = recording_response_transport(500, b"")

    def factory(**kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=transport)

    async with aclosing(await build_bindings(config, http_client_factory=factory)) as bindings:
        assert len(bindings.directory) == enabled
        snapshot = public_inventory(bindings.directory)
    assert sent == []
    return snapshot


@pytest.mark.parametrize("field", ["endpoint", "protocol", "command", "credentials"])
def test_agent_private_or_invalid_fields_reject_the_entire_inventory(field: str) -> None:
    row = {"interface": "web"}
    payload = {
        "running": True,
        "providers": {
            "zenrows": {
                "type": "native",
                "instances": {"page": {"interface": "fetch", "endpoint": "fetch"}},
            },
            "antigravity": {
                "type": "agent",
                "instances": {"auto": row},
            },
        },
    }
    assert parse_inventory(json.dumps(payload)) is not None
    row[field] = "private"
    assert parse_inventory(json.dumps(payload)) is None


async def test_inventory_roundtrip_requires_the_exact_llm_fields() -> None:
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    data["providers"].update(
        {
            "jina": {
                "credentials": [{"api_url": "https://reader.test"}],
                "instances": [{"name": "read", "interface": "fetch", "endpoint": "reader"}],
            },
            "shared": {
                "type": "llm",
                "credentials": [{"api_url": "https://private.test", "api_key_env": "POST_KEY"}],
                "instances": [
                    {
                        "name": "web",
                        "interface": "web",
                        "protocol": "openai",
                        "endpoint": "responses",
                        "model": "first",
                    },
                    {
                        "name": "papers",
                        "interface": "academic",
                        "protocol": "anthropic",
                        "endpoint": "messages",
                        "model": "second",
                        "extra_body": {"max_tokens": 99},
                    },
                ],
            },
            "antigravity": {
                "credentials": [{}],
                "instances": [{"name": "auto", "interface": "web"}],
            },
        }
    )
    config = resolve_config(data, builtin_definitions(), {"POST_KEY": "synthetic"})
    snapshot = await _snapshot(config, enabled=5)
    encoded = encode_inventory(snapshot)
    payload = json.loads(encoded)
    providers = payload["providers"]
    assert list(providers) == ["jina", "shared", "antigravity"]
    assert providers["jina"] == {
        "type": "native",
        "instances": {"read": {"interface": "fetch", "endpoint": "reader"}},
    }
    assert providers["antigravity"] == {
        "type": "agent",
        "instances": {"auto": {"interface": "web"}},
    }
    rows = providers["shared"]["instances"]
    assert list(rows) == ["web", "papers"]
    assert rows == {
        "web": {
            "interface": "web",
            "protocol": "openai",
            "endpoint": "responses",
            "model": "first",
        },
        "papers": {
            "interface": "academic",
            "protocol": "anthropic",
            "endpoint": "messages",
            "model": "second",
        },
    }
    assert parse_inventory(encoded) == snapshot
    del rows["papers"]["protocol"]
    assert parse_inventory(json.dumps(payload)) is None


async def test_inventory_exposes_public_instances_in_declaration_order() -> None:
    credentials = [{"api_url": "https://private.test", "api_key_env": "KEY"}]
    data = {
        "providers": {
            "tavily": {
                "credentials": credentials,
                "instances": [
                    {
                        "interface": "web",
                        "endpoint": "search",
                        "name": "fast",
                        "enabled": True,
                        "extra_body": {"search_depth": "basic"},
                    },
                    {
                        "interface": "web",
                        "endpoint": "search",
                        "name": "deep",
                        "enabled": True,
                        "extra_body": {"search_depth": "advanced"},
                    },
                    {
                        "interface": "web",
                        "endpoint": "search",
                        "name": "disabled",
                        "enabled": False,
                    },
                    {
                        "interface": "fetch",
                        "endpoint": "extract",
                        "name": "basic",
                        "enabled": True,
                        "extra_body": {"extract_depth": "basic"},
                    },
                    {
                        "interface": "fetch",
                        "endpoint": "extract",
                        "name": "advanced",
                        "enabled": True,
                        "extra_body": {"extract_depth": "advanced"},
                    },
                ],
            },
            "valyu": {
                "credentials": credentials,
                "instances": [
                    {
                        "endpoint": "search",
                        "name": "papers",
                        "enabled": True,
                        "interface": "academic",
                    },
                    {"endpoint": "search", "name": "general", "enabled": True, "interface": "web"},
                ],
            },
            "jina": {
                "credentials": [{"api_url": "https://reader.test"}],
                "instances": [
                    {"name": "reader", "interface": "fetch", "endpoint": "reader", "enabled": True}
                ],
            },
            "openai_main": {
                "type": "llm",
                "credentials": credentials,
                "instances": [
                    {
                        "protocol": "openai",
                        "endpoint": "chat_completions",
                        "name": "papers",
                        "enabled": True,
                        "model": "local_model",
                        "interface": "academic",
                    },
                    {
                        "protocol": "openai",
                        "endpoint": "chat_completions",
                        "name": "processor",
                        "enabled": True,
                        "model": "local_model",
                        "interface": "processing",
                    },
                ],
            },
            "antigravity": {
                "credentials": [{"command": "agy", "max_concurrency": 1}],
                "instances": [{"interface": "web", "name": "general", "enabled": True}],
            },
        },
        "fetch": {
            "order": [
                {"provider": "tavily", "instance": "basic"},
                {"provider": "jina"},
                {"provider": "tavily", "instance": "advanced"},
            ]
        },
        "fetch_llm": {"providers": [{"provider": "openai_main", "instance": "processor"}]},
    }
    expected = {
        "tavily": {
            "type": "native",
            "instances": {
                "fast": {"endpoint": "search", "interface": "web"},
                "deep": {"endpoint": "search", "interface": "web"},
                "basic": {"endpoint": "extract", "interface": "fetch"},
                "advanced": {"endpoint": "extract", "interface": "fetch"},
            },
        },
        "valyu": {
            "type": "native",
            "instances": {
                "papers": {"endpoint": "search", "interface": "academic"},
                "general": {"endpoint": "search", "interface": "web"},
            },
        },
        "jina": {
            "type": "native",
            "instances": {"reader": {"endpoint": "reader", "interface": "fetch"}},
        },
        "openai_main": {
            "type": "llm",
            "instances": {
                "papers": {
                    "interface": "academic",
                    "protocol": "openai",
                    "endpoint": "chat_completions",
                    "model": "local_model",
                }
            },
        },
        "antigravity": {"type": "agent", "instances": {"general": {"interface": "web"}}},
    }
    config = resolve_config(data, builtin_definitions(), {"KEY": "synthetic"})
    snapshot = await _snapshot(config, enabled=10)
    encoded = encode_inventory(snapshot)
    assert parse_inventory(encoded) == snapshot
    payload = json.loads(encoded)
    assert payload == {"running": True, "providers": expected}
    assert list(payload["providers"]) == list(expected)
    assert list(payload["providers"]["valyu"]["instances"]) == ["papers", "general"]
    assert list(payload["providers"]["tavily"]["instances"]) == [
        "fast",
        "deep",
        "basic",
        "advanced",
    ]
    payload["providers"]["openai_main"]["instances"]["papers"]["model"] = "tampered"
    assert json.loads(encode_inventory(snapshot)) == {"running": True, "providers": expected}


@pytest.mark.parametrize("shared_pool", [True, False])
async def test_inventory_excludes_internal_providers_and_keeps_explicit_models(
    shared_pool: bool,
) -> None:
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    providers = data["providers"]
    providers["unpaywall"] = {
        "credentials": [{"api_url": "https://oa.test", "contact_email_env": "CONTACT"}],
        "instances": [{"name": "doi", "interface": "resolve", "endpoint": "doi", "enabled": True}],
    }
    catalog = dict(builtin_definitions())
    if shared_pool:
        providers["local"]["instances"].append(unused_web())
        expected = {
            "local": {
                "type": "llm",
                "instances": {
                    "unused-web": {
                        "interface": "web",
                        "protocol": "openai",
                        "endpoint": "responses",
                        "model": "unused",
                    }
                },
            }
        }
    else:
        catalog["other"] = replace(catalog["jina"], name="other")
        providers["other"] = {
            "credentials": [{"api_url": "https://reader.test"}],
            "instances": [
                {"interface": "fetch", "endpoint": "reader", "name": " x:y\n", "enabled": True}
            ],
        }
        providers["antigravity"] = {
            "credentials": [{}],
            "instances": [{"interface": "web", "name": "web", "enabled": True, "model": "chosen"}],
        }
        expected = {
            "other": {
                "type": "native",
                "instances": {" x:y\n": {"interface": "fetch", "endpoint": "reader"}},
            },
            "antigravity": {
                "type": "agent",
                "instances": {"web": {"interface": "web", "model": "chosen"}},
            },
        }

    config = resolve_config(data, catalog, {"CONTACT": "a@test.org", "POST_KEY": "synthetic"})
    snapshot = await _snapshot(config, enabled=3 if shared_pool else 4)
    encoded = encode_inventory(snapshot)
    assert json.loads(encoded) == {"running": True, "providers": expected}
    assert parse_inventory(encoded) == snapshot
