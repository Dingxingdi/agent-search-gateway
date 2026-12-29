"""Opt-in Bright Data probes. Never emit request fields, responses or exception details."""

import asyncio
import io
import json
import logging
import os
import re
from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode

import httpx
import pytest

from agent_search_gateway.cli import commands as cli
from agent_search_gateway.cli.parser import build_parser
from agent_search_gateway.config.loader import load_toml
from agent_search_gateway.config.resolve import ResolvedConfig
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.contracts.options import PreparedOptions
from agent_search_gateway.contracts.results import (
    KeywordSearchHit,
    StageDecision,
    URLFetchCandidate,
)
from agent_search_gateway.errors import InputFailure
from agent_search_gateway.providers.native.brightdata.request import (
    _RECOVERABLE_SEARCH_CODES,
    BrightDataFetch,
    BrightDataSearch,
    _bounded_header,
    _search_upstream_status,
)
from agent_search_gateway.providers.response import ResponseHeaders
from agent_search_gateway.runtime.assembly import Runtime
from agent_search_gateway.search.urls import (
    InvalidSearchResultRedirect,
    unwrap_search_result_url,
)
from agent_search_gateway.storage.paths import RuntimePaths
from agent_search_gateway.storage.url_store import URLStatus, URLStore
from agent_search_gateway.url_normalization import NormalizedURL, normalize_url
from tests.integration.test_live_deepseek import (
    _Body,
    _body,
    _digest,
    _http_category,
    _pair_digest,
    _Rejected,
    _unique_object,
)
from tests.integration.test_live_langsearch import _search_argv
from tests.integration.test_live_zenrows_decodo import _private_daemon, _timed_out
from tests.runtime.conftest import only_member
from tests.support.live_config import build_live_config

_BASE = "https://ub.api.brightdata.com"
_ENDPOINT = _BASE + "/request"
_QUERY = "Python asyncio documentation"
_TARGET = "https://example.org/"


def _header_failure(headers: httpx.Headers) -> dict[str, int | str]:
    """Classify a rejected search without retaining upstream messages or arbitrary codes."""
    view = ResponseHeaders(headers)
    status, invalid_status = _search_upstream_status(view)
    code, invalid_code = _bounded_header(view, "x-brd-error-code", 64)
    status_label = "missing" if not invalid_status else "invalid"
    if len(view.get_list("x-brd-status-code")) > 1:
        status_label = "duplicate"
    safe_code = "missing" if not invalid_code else "invalid"
    if len(view.get_list("x-brd-error-code")) > 1:
        safe_code = "duplicate"
    elif code is not None:
        safe_code = code if code in _RECOVERABLE_SEARCH_CODES else "unknown"
    return {
        "upstream_status": status if status is not None else status_label,
        "error_code": safe_code,
        "error_present": any(view.get_list("x-brd-error")),
    }


def _pairs(rows: list[Any]) -> dict[str, str]:
    """Project only usable native records, retaining first-seen digests in result order."""
    pairs: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        link, title, snippet = (row.get(key) for key in ("link", "title", "description"))
        if not isinstance(link, str) or any(
            value is not None and not isinstance(value, str) for value in (title, snippet)
        ):
            continue
        abstract = (snippet or "").strip() or (title or "").strip()
        if abstract:
            try:
                url = str(normalize_url(unwrap_search_result_url(link)))
                pairs.setdefault(_digest(url), _pair_digest(url, abstract))
            except (InputFailure, InvalidSearchResultRedirect, UnicodeError):
                continue
    return pairs


@dataclass
class _Probe:
    stage: str
    requests: int = 0
    responses: int = 0
    endpoint: str | None = None
    status: int | None = None
    native: str = "no_native_dispatch"
    header_failure: dict[str, int | str] | None = None
    received: int = 0
    pairs: dict[str, str] = field(default_factory=dict)
    body: _Body | None = None
    adapter_count: int = 0
    adapter_body: _Body | None = None
    adapter_pairs: dict[str, str] = field(default_factory=dict)
    uncached_before: bool | None = None

    async def request(self, request: httpx.Request, key: str, zone: str) -> None:
        """Reject any alternate route or duplicate attempt before sending credentials."""
        self.requests += 1
        self.native = "request_contract"
        expected = {"zone": zone, "format": "raw"}
        if self.stage == "search":
            expected["url"] = "https://www.google.com/search?" + urlencode(
                {"q": _QUERY, "brd_json": "1"}
            )
        elif self.stage == "fetch":
            expected.update(url=_TARGET, data_format="markdown")
        else:
            raise _Rejected("unknown_operation")
        try:
            fields = json.loads(request.content, object_pairs_hook=_unique_object)
        except (ValueError, RecursionError):
            raise _Rejected("request_contract") from None
        if (
            self.requests != 1
            or request.method != "POST"
            or str(request.url) != _ENDPOINT
            or request.headers.get_list("authorization") != [f"Bearer {key}"]
            or fields != expected
        ):
            raise _Rejected("request_contract")
        self.endpoint = _ENDPOINT
        self.native = "transport_failure"

    async def response(self, response: httpx.Response) -> None:
        self.responses += 1
        if self.responses != 1 or self.requests != 1 or self.native != "transport_failure":
            self.native = "response_count"
            raise _Rejected(self.native)
        self.status = response.status_code
        await response.aread()
        if not response.is_success:
            self.native = _http_category(response.status_code)
            return
        if self.stage == "fetch":
            self.native = "empty_fetch"
            if response.text.strip():
                self.body = _body(response.text)
                self.native = "success"
            return
        headers = response.headers
        statuses = headers.get_list("x-brd-status-code")
        if (
            "x-brd-error-code" in headers
            or any(headers.get_list("x-brd-error"))
            or (statuses and (len(statuses) != 1 or not re.fullmatch(r"2[0-9]{2}", statuses[0])))
        ):
            self.native = "header_failure"
            self.header_failure = _header_failure(headers)
            return
        self.native = "schema_mismatch"
        try:
            root = json.loads(response.content, object_pairs_hook=_unique_object)
        except (ValueError, RecursionError):
            return
        if not isinstance(root, dict):
            return
        if root.get("error") is not None:
            self.native = "declared_error"
            return
        if isinstance(rows := root.get("organic"), list):
            self.received = len(rows)
            self.pairs = _pairs(rows)
            self.native = "success" if self.pairs else "no_usable_results"

    def verify_native(self) -> None:
        if self.native != "success":
            raise _Rejected(self.native)
        if (
            self.requests != 1
            or self.responses != 1
            or self.endpoint != _ENDPOINT
            or self.status is None
            or not 200 <= self.status < 300
        ):
            raise _Rejected("unverified_dispatch")
        if self.stage == "search":
            if not self.pairs or len(self.pairs) > self.received:
                raise _Rejected("no_usable_results")
        elif self.stage != "fetch" or self.body is None or self.body.utf8_bytes <= 0:
            raise _Rejected("empty_fetch")

    def observe_adapter(self, runtime: Runtime, stack: ExitStack) -> None:
        """Observe the real member's return before the gateway processes or rejects it."""
        interface = "web" if self.stage == "search" else "fetch"
        bound = runtime.bindings.directory[InstanceKey("brightdata", interface)]
        adapter = only_member(bound.target).adapter.require_web(("request", interface))

        async def observed_search(
            query: str, *, effective_options: PreparedOptions | None = None
        ) -> list[KeywordSearchHit]:
            hits = await search(query, effective_options=effective_options)
            self.adapter_count = len(hits)
            self.adapter_pairs = _pairs(
                [{"link": h.url, "title": h.title, "description": h.snippet} for h in hits]
            )
            return hits

        async def observed_fetch(
            url: NormalizedURL, *, effective_options: PreparedOptions | None = None
        ) -> URLFetchCandidate:
            candidate = await fetch(url, effective_options=effective_options)
            if candidate.raw_content == candidate.content and candidate.content.strip():
                self.adapter_body = _body(candidate.content)
                self.adapter_count = 1
            return candidate

        if self.stage == "search" and isinstance(adapter, BrightDataSearch):
            search = adapter.search
            stack.enter_context(patch.object(adapter, "search", observed_search))
        elif self.stage == "fetch" and isinstance(adapter, BrightDataFetch):
            fetch = adapter.fetch
            stack.enter_context(patch.object(adapter, "fetch", observed_fetch))
        else:
            raise _Rejected("wrong_adapter")

    def verify_gateway(
        self, store: URLStore, results_dir: Path, code: int, stdout: str, stderr: str
    ) -> int:
        self.verify_native()
        if self.stage == "fetch" and self.uncached_before is not True:
            raise _Rejected("preexisting_record")
        if (
            not self.adapter_count
            or self.adapter_body != self.body
            or self.adapter_pairs != self.pairs
        ):
            raise _Rejected("adapter_mismatch")
        if code or stderr:
            raise _Rejected("cli_failure")
        if self.stage == "search":
            return self._verify_results(store, results_dir, stdout)
        record = store.get(normalize_url(_TARGET))
        if record is None or record.status is not URLStatus.READY:
            raise _Rejected("fetch_not_ready")
        if (
            record.url != normalize_url(_TARGET)
            or record.raw_content != record.content
            or _body(record.content) != self.body
            or stdout != record.content + ("" if record.content.endswith("\n") else "\n")
        ):
            raise _Rejected("fetch_content_mismatch")
        return 1

    def _verify_results(self, store: URLStore, directory: Path, stdout: str) -> int:
        path = Path(stdout.removesuffix("\n"))
        if (
            not path.is_absolute()
            or stdout != f"{path}\n"
            or path.parent != directory
            or not re.fullmatch(r"search-[0-9a-f]{8}\.jsonl", path.name)
            or path.is_symlink()
        ):
            raise _Rejected("result_path_mismatch")
        pairs: list[tuple[str, str]] = []
        try:
            with path.open(encoding="utf-8", newline="\n") as results:
                for line in results:
                    row = json.loads(line, object_pairs_hook=_unique_object)
                    if (
                        not isinstance(row, dict)
                        or set(row) != {"type", "url", "abstract"}
                        or row["type"] != "web"
                    ):
                        raise ValueError
                    url = normalize_url(row["url"])
                    record = store.get(url)
                    if (
                        str(url) != row["url"]
                        or record is None
                        or record.abstract != row["abstract"]
                        or record.status is not URLStatus.NEED_FETCH
                        or record.content
                        or record.raw_content
                    ):
                        raise ValueError
                    pairs.append((_digest(str(url)), _pair_digest(str(url), record.abstract)))
            if pairs != list(self.pairs.items()):
                raise ValueError
        except (OSError, ValueError, TypeError, InputFailure, RecursionError):
            raise _Rejected("result_file_mismatch") from None
        return len(pairs)


class _MissingPrerequisite(_Rejected):
    """No configured account is available for the opt-in probe."""


def _resolved(stage: str, source: Mapping[str, object], env: Mapping[str, str]) -> ResolvedConfig:
    """Copy only one member. Normal resolution merges shared zones and its overrides."""
    providers = source.get("providers", {})
    if not isinstance(providers, dict):
        raise _Rejected("invalid_configuration")
    if "brightdata" not in providers:
        raise _MissingPrerequisite("missing_configuration")
    provider = providers["brightdata"]
    if not isinstance(provider, dict) or not isinstance(provider.get("credentials"), list):
        raise _Rejected("invalid_configuration")
    for member in provider["credentials"]:
        if not isinstance(member, dict):
            raise _Rejected("invalid_configuration")
        ref = member.get("api_key_env")
        if not isinstance(ref, str) or not ref.strip():
            raise _Rejected("invalid_configuration")
        effective = {**provider, **member}
        zones = [effective.get(name, "") for name in ("search_zone", "fetch_zone")]
        if not all(isinstance(zone, str) for zone in zones):
            raise _Rejected("invalid_configuration")
        placeholders = {"", "example_serp_zone", "example_unlocker_zone"}
        if all(zone.strip() not in placeholders for zone in zones) and env.get(ref, "").strip():
            break
    else:
        raise _MissingPrerequisite("missing_key_or_zones")

    # Only account-specific settings come from the selected user member.
    # Never forward this credential to an arbitrary endpoint from a local file.
    settings = {
        field: effective[field]
        for field in (
            "api_key_env",
            "search_zone",
            "fetch_zone",
            "max_concurrency",
            "rate_limits",
            "min_interval_seconds",
        )
        if field in effective
    }
    return build_live_config(
        InstanceKey("brightdata", "web" if stage == "search" else "fetch"),
        {ref: env[ref]},
        attempts=1,
        timeout=30,
        credential=settings,
        use_proxy=provider.get("use_proxy"),
    )


class _ObservedClient(httpx.AsyncClient):
    """Runtime joins each close but absorbs errors. Require a completed transport close."""

    close_completed = False

    async def aclose(self) -> None:
        await super().aclose()
        self.close_completed = True


async def _run_case(
    stage: str,
    config: ResolvedConfig,
    paths: RuntimePaths,
    *,
    transport: httpx.MockTransport | None = None,
) -> dict[str, Any]:
    probe = _Probe(stage)
    (provider,) = (p for p in config.providers if p.kind == "native")
    (member,) = provider.http_credentials
    secret, zone = member.api_key, member.options[stage + "_zone"]
    if secret is None or not isinstance(zone, str):
        raise _Rejected("missing_key_or_zones")
    clients: list[_ObservedClient] = []
    stdout, stderr = io.StringIO(), io.StringIO()
    accepted = 0
    gateway = "setup_failure"
    cleanup_failed = daemon_finished = False
    clock = asyncio.get_running_loop().time
    deadline = clock() + 60

    async def request(req: httpx.Request) -> None:
        await probe.request(req, secret.reveal(), zone)

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        if transport is not None:
            kwargs["transport"] = transport
        client = _ObservedClient(**kwargs)
        clients.append(client)
        client.event_hooks["request"].append(request)
        client.event_hooks["response"].append(probe.response)
        return client

    def cleanup_failure() -> None:
        nonlocal cleanup_failed
        cleanup_failed = True

    try:
        async with asyncio.timeout_at(deadline - 45):
            runtime = await Runtime.build(config, paths, http_client_factory=factory)
        async with (
            asyncio.timeout_at(deadline),
            _private_daemon(
                runtime,
                paths,
                stop_deadline=deadline - 1,
                deadline=deadline,
                on_timeout=cleanup_failure,
                on_failure=cleanup_failure,
            ),
        ):
            gateway = "workflow_failure"
            async with asyncio.timeout_at(deadline - 5):
                with ExitStack() as observers:
                    probe.observe_adapter(runtime, observers)
                    argv = _search_argv("brightdata", _QUERY, "web")
                    if stage == "fetch":
                        argv = ["fetch", _TARGET]
                        for name in ("judge", "safety"):
                            observers.enter_context(
                                patch.object(
                                    runtime.fetch_orchestrator._stages,
                                    name,
                                    AsyncMock(return_value=StageDecision(ok=True)),
                                )
                            )
                        probe.uncached_before = runtime.store.get(normalize_url(_TARGET)) is None
                        if not probe.uncached_before:
                            raise _Rejected("preexisting_record")
                    args = build_parser().parse_args(argv)
                    code = await cli.run_command(args, paths, stdout=stdout, stderr=stderr)
        daemon_finished = True
        accepted = probe.verify_gateway(
            runtime.store, paths.results_dir, code, stdout.getvalue(), stderr.getvalue()
        )
        gateway = "verified"
    except _Rejected as error:
        gateway = str(error)
    except Exception as error:
        if _timed_out(error):
            gateway = "timeout"
    cleanup = (
        daemon_finished
        and not cleanup_failed
        and not paths.socket_file.exists()
        and bool(clients)
        and all(client.is_closed and client.close_completed for client in clients)
        and clock() < deadline
    )
    report = {
        "provider": "brightdata",
        **asdict(probe),
        "endpoint": _ENDPOINT.removeprefix(_BASE) if probe.endpoint == _ENDPOINT else None,
        "gateway": gateway,
        "accepted": accepted,
        "cleanup": cleanup,
        "llm_stages_mocked": ["judge", "safety"] if stage == "fetch" else [],
        "simulated": transport is not None,
    }
    print(json.dumps(report, sort_keys=True))
    return report


def _verify_live(report: dict[str, Any]) -> None:
    if report["simulated"] is not False:
        raise _Rejected("simulated_evidence")
    if report["gateway"] != "verified" or not report["cleanup"]:
        raise _Rejected("unverified_workflow")


async def _live(stage: str, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.CRITICAL + 1)
    try:
        path = RuntimePaths.default().config_file
        if not path.exists():
            pytest.skip(f"brightdata {stage} missing_configuration (zero attempts)")
        config = _resolved(stage, load_toml(path), os.environ)
    except _MissingPrerequisite as error:
        pytest.skip(f"brightdata {stage} {error} (zero attempts)")
    except _Rejected as error:
        pytest.fail(f"brightdata {stage} {error} (zero attempts)", pytrace=False)
    except Exception:
        pytest.fail(f"brightdata {stage} configuration_failure (zero attempts)", pytrace=False)
    paths = RuntimePaths(tmp_path / "config.toml", tmp_path / "daemon.sock", tmp_path / "results")
    try:
        _verify_live(await _run_case(stage, config, paths))
    except _Rejected as error:
        pytest.fail(f"brightdata {stage} {error}", pytrace=False)


_opt_in = pytest.mark.skipif(
    os.environ.get("WEB_SEARCH_RUN_INTEGRATION") != "1", reason="live provider tests are opt-in"
)


@_opt_in
async def test_live_brightdata_search(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    await _live("search", tmp_path, caplog)


@_opt_in
async def test_live_brightdata_fetch(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    await _live("fetch", tmp_path, caplog)
