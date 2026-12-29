"""Synthetic evidence and an offline exercise of both private-daemon paths."""

import json
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from agent_search_gateway.cli import commands as cli
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.storage.url_store import URLStore
from agent_search_gateway.url_normalization import normalize_url
from tests.integration import test_live_brightdata as live
from tests.integration.test_live_deepseek import _body, _Rejected

_KEY = "synthetic-key-marker"
_ZONE = "synthetic-zone-marker"
_TEXT = "# synthetic-content-marker\n"
_SEARCH = {"organic": [{"link": "https://example.org/", "description": "synthetic-snippet"}]}


def _request(stage: str, origin: str = live._BASE) -> httpx.Request:
    fields = {"zone": _ZONE, "format": "raw"}
    if stage == "search":
        fields["url"] = "https://www.google.com/search?q=Python+asyncio+documentation&brd_json=1"
    else:
        fields.update(url=live._TARGET, data_format="markdown")
    return httpx.Request(
        "POST", origin + "/request", headers={"Authorization": f"Bearer {_KEY}"}, json=fields
    )


def test_no_http_cannot_prove_native_success() -> None:
    with pytest.raises(_Rejected, match="no_native_dispatch"):
        live._Probe("search").verify_native()


@pytest.mark.parametrize("stage", ["search", "fetch"])
@pytest.mark.parametrize("mutation", ["origin", "stage", "authorization", "zone", "method"])
async def test_wrong_request_is_blocked_before_send(stage: str, mutation: str) -> None:
    request = _request(stage)
    if mutation == "origin":
        request = _request(stage, "https://api.brightdata.com")
    if mutation == "stage":
        request = _request("fetch" if stage == "search" else "search")
    if mutation == "authorization":
        del request.headers["authorization"]
    if mutation == "method":
        request.method = "GET"
    with pytest.raises(_Rejected, match="request_contract"):
        await live._Probe(stage).request(request, _KEY, "other" if mutation == "zone" else _ZONE)


@pytest.mark.parametrize(
    ("stage", "response", "category"),
    [
        ("search", httpx.Response(429, json=_SEARCH), "throttling"),
        ("fetch", httpx.Response(403, text=_TEXT), "authentication_or_refusal"),
        ("search", httpx.Response(200, text="invalid"), "schema_mismatch"),
        ("search", httpx.Response(200, json={"organic": {}}), "schema_mismatch"),
        ("search", httpx.Response(200, json={"error": {}, **_SEARCH}), "declared_error"),
        ("search", httpx.Response(200, json={"organic": []}), "no_usable_results"),
        ("search", httpx.Response(200, json={"organic": [{}]}), "no_usable_results"),
        (
            "search",
            httpx.Response(200, json={"organic": [{"link": "bad", "title": "x"}]}),
            "no_usable_results",
        ),
        (
            "search",
            httpx.Response(200, headers={"X-Brd-Error-Code": "captcha"}, json=_SEARCH),
            "header_failure",
        ),
        ("fetch", httpx.Response(200, text=" \t\n"), "empty_fetch"),
    ],
)
async def test_native_failure_cannot_prove_success(
    stage: str, response: httpx.Response, category: str
) -> None:
    probe = live._Probe(stage)
    await probe.request(_request(stage), _KEY, _ZONE)
    await probe.response(response)
    with pytest.raises(_Rejected, match=category):
        probe.verify_native()


@pytest.mark.parametrize(
    ("mutation", "category"),
    [
        ("cached", "preexisting_record"),
        ("wrong_digest", "fetch_content_mismatch"),
        ("wrong_stdout", "fetch_content_mismatch"),
        ("rejected", "fetch_not_ready"),
        ("cli", "cli_failure"),
        ("no_adapter", "adapter_mismatch"),
    ],
)
async def test_fetch_native_success_does_not_imply_gateway_success(
    mutation: str, category: str, tmp_path: Path
) -> None:
    probe = live._Probe("fetch")
    await probe.request(_request("fetch"), _KEY, _ZONE)
    await probe.response(httpx.Response(200, text=_TEXT))
    probe.verify_native()
    probe.uncached_before = mutation != "cached"
    if mutation != "no_adapter":
        probe.adapter_count = 1
        probe.adapter_body = _body(_TEXT)
    store = URLStore()
    url = normalize_url(live._TARGET)
    store.get_or_create(url)
    text = "Different\n" if mutation == "wrong_digest" else _TEXT
    store.accept_candidate(url, raw_content=text, content=text)
    if mutation != "rejected":
        store.mark_ready(url)
    stdout = "Different\n" if mutation == "wrong_stdout" else text
    with pytest.raises(_Rejected, match=category):
        probe.verify_gateway(store, tmp_path, int(mutation == "cli"), stdout, "")


def _source() -> dict[str, object]:
    return {
        "providers": {
            "other": {},
            "brightdata": {
                "use_proxy": False,
                "search_zone": _ZONE,
                "fetch_zone": "overridden",
                "credentials": [
                    {
                        "api_url": "https://custom.example.test",
                        "api_key_env": "TEST_WEB",
                        "fetch_zone": _ZONE,
                        "max_concurrency": 3,
                        "rate_limits": [{"requests": 2, "period_seconds": 5}],
                    },
                    {"api_key_env": "UNRELATED"},
                ],
            },
        },
    }


@pytest.mark.parametrize("stage", ["search", "fetch"])
async def test_live_entry_skips_only_missing_brightdata_prerequisites(
    stage: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    paths = RuntimePaths(tmp_path / "config.toml", tmp_path / "daemon.sock", tmp_path / "results")
    with (
        patch.object(RuntimePaths, "default", return_value=paths),
        patch.object(live, "os", environ={}) as environment,
        patch.object(live, "_run_case", side_effect=AssertionError("unexpected dispatch")),
    ):
        with pytest.raises(pytest.skip.Exception, match="zero attempts"):
            await live._live(stage, tmp_path, caplog)
        for source in ("[providers.other]", "[providers.brightdata]\ncredentials = []"):
            paths.config_file.write_text(source, encoding="utf-8")
            with pytest.raises(pytest.skip.Exception, match="zero attempts"):
                await live._live(stage, tmp_path, caplog)
        account = '[[providers.brightdata.credentials]]\napi_key_env = "TEST_WEB"\n'
        zones = 'search_zone = "search"\nfetch_zone = "fetch"'
        paths.config_file.write_text(account + zones, encoding="utf-8")
        with pytest.raises(pytest.skip.Exception, match="zero attempts"):
            await live._live(stage, tmp_path, caplog)
        environment.environ["TEST_WEB"] = _KEY
        paths.config_file.write_text(account, encoding="utf-8")
        with pytest.raises(pytest.skip.Exception, match="zero attempts"):
            await live._live(stage, tmp_path, caplog)
        for source in ("[", "[providers.brightdata]\ncredentials = 1", account + "fetch_zone = 1"):
            paths.config_file.write_text(source, encoding="utf-8")
            with pytest.raises(pytest.fail.Exception, match="zero attempts"):
                await live._live(stage, tmp_path, caplog)


@pytest.mark.parametrize("stage", ["search", "fetch"])
async def test_isolated_simulation_is_safe_and_disclosed(
    stage: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = _source()
    before = deepcopy(source)
    config = live._resolved(stage, source, {"TEST_WEB": _KEY})
    assert before == source
    provider, postprocessor = config.providers
    assert provider.kind == "native" and postprocessor.kind == "llm"
    assert [row.interface for row in postprocessor.instances] == ["processing"]
    (member,) = provider.http_credentials
    assert provider.name == "brightdata" and not provider.use_proxy
    assert [row.interface for row in provider.instances] == [
        "web" if stage == "search" else "fetch"
    ]
    assert member.api_key_env == "TEST_WEB" and member.max_concurrency == 3
    assert member.rate_policy.windows[0].requests == 2
    assert dict(member.options) == {
        "api_url": "https://ub.api.brightdata.com",
        "search_zone": _ZONE,
        "fetch_zone": _ZONE,
    }
    assert config.retry.max_attempts == 1
    if stage == "fetch":
        assert config.fetch_order == (InstanceKey("brightdata", "fetch"),)

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url == "https://ub.api.brightdata.com/request"
        assert json.loads(request.content) == json.loads(_request(stage).content)
        if stage == "search":
            return httpx.Response(200, json=_SEARCH)
        return httpx.Response(200, text=_TEXT, headers={"x-brd-error-code": "captcha"})

    paths = RuntimePaths(tmp_path / "config.toml", tmp_path / "daemon.sock", tmp_path / "results")
    with patch.object(cli, "run_command", wraps=cli.run_command) as command:
        report = await live._run_case(stage, config, paths, transport=httpx.MockTransport(respond))
    command.assert_awaited_once()
    assert command.await_args is not None
    args = command.await_args.args[0]
    assert args.command == stage
    if stage == "search":
        assert json.loads(args.providers) == {"brightdata": [{"instance": "web"}]}
        assert args.keywords == ["Python asyncio documentation"]
        assert args.question is args.include_others is None
    assert report["simulated"] is True and report["cleanup"] is True
    assert report["native"] == "success" and report["adapter_count"] == 1
    assert report["gateway"] == "verified" and report["accepted"] == 1
    assert report["requests"] == report["responses"] == 1
    assert report["llm_stages_mocked"] == (["judge", "safety"] if stage == "fetch" else [])
    assert not paths.socket_file.exists() and not paths.config_file.exists()
    output = capsys.readouterr().out
    assert json.loads(output) == report
    assert "://" not in output
    for marker in (_KEY, _ZONE, "synthetic-content", "synthetic-snippet", "custom.example.test"):
        assert marker not in output
    with pytest.raises(_Rejected, match="simulated"):
        live._verify_live(report)


@pytest.mark.parametrize("stage", ["search", "fetch"])
async def test_a_second_attempt_invalidates_prior_http_success(stage: str) -> None:
    probe = live._Probe(stage)
    await probe.request(_request(stage), _KEY, _ZONE)
    response = (
        httpx.Response(200, json=_SEARCH) if stage == "search" else httpx.Response(200, text=_TEXT)
    )
    await probe.response(response)
    probe.verify_native()
    with pytest.raises(_Rejected, match="request_contract"):
        await probe.request(_request(stage), _KEY, _ZONE)
    with pytest.raises(_Rejected, match="request_contract"):
        probe.verify_native()


async def test_rejected_http_status_is_safe_through_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = live._resolved("fetch", _source(), {"TEST_WEB": _KEY})
    paths = RuntimePaths(tmp_path / "config.toml", tmp_path / "daemon.sock", tmp_path / "results")
    transport = httpx.MockTransport(lambda _: httpx.Response(429, text=_TEXT))
    report = await live._run_case("fetch", config, paths, transport=transport)
    assert report["cleanup"] is True
    assert report["requests"] == report["responses"] == 1
    assert report["status"] == 429 and report["native"] == "throttling"
    assert report["gateway"] != "verified" and report["accepted"] == 0
    assert report["adapter_count"] == 0
    assert "synthetic-content" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("statuses", "codes", "status", "code"),
    [
        (["429"], ["captcha"], 429, "captcha"),
        (["200", _KEY], ["timeout", _ZONE], "duplicate", "duplicate"),
        ([_KEY], [_ZONE], "invalid", "unknown"),
        ([], ["bad," + _KEY], "missing", "invalid"),
        ([], [], "missing", "missing"),
    ],
)
async def test_search_header_failure_reports_only_safe_categories(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    statuses: list[str],
    codes: list[str],
    status: int | str,
    code: str,
) -> None:
    config = live._resolved("search", _source(), {"TEST_WEB": _KEY})
    paths = RuntimePaths(tmp_path / "config.toml", tmp_path / "daemon.sock", tmp_path / "results")
    headers = [("X-Brd-Status-Code", value) for value in statuses]
    headers.extend(("X-Brd-Error-Code", value) for value in codes)
    headers.append(("X-Brd-Error", _KEY + _ZONE))
    transport = httpx.MockTransport(lambda _: httpx.Response(200, headers=headers, text=_TEXT))
    report = await live._run_case("search", config, paths, transport=transport)
    assert report["native"] == report["gateway"] == "header_failure"
    assert report["cleanup"] and report["accepted"] == report["adapter_count"] == 0
    output = capsys.readouterr().out
    assert json.loads(output)["header_failure"] == {
        "upstream_status": status,
        "error_code": code,
        "error_present": True,
    }
    for marker in (_KEY, _ZONE, "synthetic-content"):
        assert marker not in output
