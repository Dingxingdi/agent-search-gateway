# Doctor and Status Separation Implementation Plan

**Goal:** Keep `doctor` focused on configuration, environment, filesystem and configured dependency readiness, and add an independent `status` command whose exit code reports whether the Gateway Unix socket accepts a connection.

**Architecture:** `docs/designs/architectures/20261212-doctor-status.md`

**Error handling:** `docs/designs/error-handlings/20261212-doctor-status.md`

**Testing:** `docs/designs/testings/20261212-doctor-status.md`

---

## Context and execution boundary

- Issue: [#40 — Feature: Add daemon status command](https://github.com/Dingxingdi/agent-search-gateway/issues/40).
- Worktree: `/home/agent/agent-search-gateway/.worktrees/design-doctor-status-20261212`.
- Branch: `design-doctor-status-20261212`. Reuse this worktree; do not create another worktree or switch another checkout.
- Planning snapshot: `05d20761553cb6ee650f5c6fd8e46741b4660a37`; production baseline: `b14ff0a3d3430d4475ec910ebd079a92c3b173db` (v6.0.1). The worktree was clean before this plan. Record implementation HEAD before editing; the plan commit will advance HEAD without changing production.
- Global `/home/agent/.codex/AGENTS.md` applies. Neither the main repository nor this worktree has a root `AGENTS.md`; no nested instructions were found in the inspected worktree.
- Use explicit LocalHost workspace IDs. Read each existing file immediately before editing and pass its SHA-256 as `expected_sha256`; reconcile concurrent changes instead of overwriting them.
- Keep artifacts and verification records on this host. Do not modify shared configuration, installed user tools, another agent's daemon, or `.ai-bridge`.
- Execute Tasks 1–6 in order. Do not start implementation as part of the planning task. Do not edit the approved specifications or historical designs.
- No provider adapter, business request, configuration schema, MCP, startup/shutdown, version or dependency changes are required. Do not add a protocol ping, PID tracking, repair, retries, JSON output, status flags or a diagnostic framework.

### Existing execution paths

The CLI parses commands and resolves `RuntimePaths`. `start` constructs `ForegroundDaemon`; the daemon owns runtime assembly, provider/orchestrator resources, in-memory URL state, the Unix listener and shutdown. Business commands construct existing request models and use `send_request`.

`doctor` already branches before business request construction. It resolves configuration, checks the socket parent/results/log directories, checks enabled open-webSearch members, then appends a Gateway socket result. The final append and its doctor-specific types/mapping are the coupling being removed.

`socket_probe.probe_unix_socket` already performs `lstat`, rejects non-socket entries, bounds connection establishment, closes the successful connection without writing a frame, and returns one of six states. Startup uses the same probe but owns collision handling and stale-entry recovery. Status will consume the probe without acquiring that lifecycle responsibility.

## Confirmed file structure

All paths below are relative to the worktree. Line references are navigation aids for the planning snapshot; use function names after edits move lines.

### Production and current documentation

| Action / file | Responsibility |
|---|---|
| Create `src/agent_search_gateway/status.py` | One asynchronous local handler: call the probe once, classify before writing, normalize one diagnostic line, return an integer exit code. |
| Modify `src/agent_search_gateway/cli.py` | Add parser registration near lines 53–56, a status runner type/default near lines 44–46 and 145–156, and local dispatch before line 210's business request construction. |
| Modify `src/agent_search_gateway/doctor.py` | Remove Gateway socket imports, `SocketProbe`, the `socket_probe` parameter/final append and `_socket_check`; update the module description. Preserve all preflight/dependency checks and report types. |
| Modify `README.md` | Update installation workflow, diagnostics, Commands and provider/model filter exclusions. |
| Modify `docs/public-interface.md` | Document the separate diagnostic interfaces, migration, exit/stream contracts and connect-only limitations. |
| Modify `CHANGELOG.md` | Add status and the intentional doctor scope change under `[Unreleased]`, as required by the public-interface policy. No release/version bump. |

### Tests

| Action / file | Responsibility |
|---|---|
| Create `tests/status/__init__.py` | Match the existing diagnostic test package layout. |
| Create `tests/status/test_status.py` | Handler mapping, exact invocation count/path, normalized output, fallback, unexpected state/error and cancellation. |
| Move/adapt `tests/doctor/test_socket.py` to `tests/status/test_socket.py` | Real listener, missing/stale/invalid entries, connection EOF and filesystem non-mutation. Retire the old doctor socket expectations after their status replacements pass. |
| Modify `tests/unit/test_socket_probe.py` | Add only the uncovered connect-time `FileNotFoundError` regression. Preserve all existing low-level tests and production probe code. |
| Modify `tests/cli/test_cli.py` | Status parsing/dispatch/isolation/errors; migrate the synthetic doctor INFO fixture. |
| Create `tests/doctor/test_independence.py` | Real socket-state independence for doctor, including a forbidden connection seam. |
| Modify `tests/doctor/test_config.py` | Remove obsolete injection/helpers and migrate socket-tail indexes while preserving failure aggregation and credential checks. |
| Modify `tests/doctor/test_credential_limits.py` | Remove obsolete socket injection/helper; preserve all limit summaries. |
| Modify `tests/doctor/test_filesystem.py` | Remove obsolete injection/helper; preserve cleanup and aggregation; add focused cleanup-failure regression if making that specified branch explicit. |
| Modify `tests/doctor/test_rendering.py` | Replace Gateway INFO example with a non-socket informational check; preserve report semantics. |
| Modify `tests/doctor/test_no_network.py` | Extend the real doctor no-Gateway-connection guarantee without weakening existing Runtime/HTTP/subprocess restrictions. |
| Modify `tests/doctor/test_open_websearch_health.py` | Remove old trailing Gateway output assumptions while keeping every dependency-health assertion. |
| Modify `tests/acceptance/test_debug_and_doctor.py` | Migrate existing expectations and add both directions of doctor/status independence with real parser/runners. |
| Modify `tests/acceptance/test_llm_provider_failover.py` | Remove the obsolete missing-socket requirement from legacy-config rejection only. |
| Modify `tests/docs/test_installation_contract.py` | Assert the new operational and public-interface documentation contracts. |
| Modify `tests/docs/test_documented_config.py` | Add status to the documented-command regex/set and preserve exact parser parity. |

Read-only reference/regression inputs include `src/agent_search_gateway/paths.py`, `src/agent_search_gateway/socket_probe.py`, `src/agent_search_gateway/daemon.py`, `src/agent_search_gateway/observability.py`, `src/agent_search_gateway/config.py`, `src/agent_search_gateway/runtime.py`, `src/agent_search_gateway/protocol.py`, `tests/doctor/_support.py`, `tests/conftest.py`, `tests/unit/test_socket_client.py`, `tests/daemon/`, `tests/mcp/`, `pyproject.toml`, `uv.lock`, `.github/workflows/ci.yml` and `scripts/build_docs.py`. Their production behavior must remain unchanged.

## Interfaces and implementation rules

### Typed boundaries

Keep these interfaces consistent throughout the tasks:

```python
async def run_status(
    socket_file: Path,
    *,
    stdout: TextIO,
    socket_probe: Callable[[Path], Awaitable[SocketProbeResult]] = probe_unix_socket,
) -> int: ...

StatusRunner = Callable[..., Awaitable[int]]
# New keyword-only run_command argument:
# status_runner: StatusRunner = run_status

async def run_doctor(
    paths: RuntimePaths,
    *,
    environ: Mapping[str, str],
    directory_probe: DirectoryProbe = ...,
) -> DoctorReport: ...
```

The ellipsis above denotes the existing directory-probe default, which must be preserved. Status receives only `paths.socket_file` and `stdout` from the CLI, with its own optional probe seam for handler tests. Do not pass configuration, environment or the full `RuntimePaths` into the status handler. Status imports neither doctor nor daemon. Doctor retains `DoctorStatus.INFO`: credential-limit summaries still use it.

### Classified output contract

| State | stdout, before the final newline | Exit |
|---|---|---:|
| LIVE | `[ok] daemon running` | 0 |
| MISSING | `[info] daemon not running` | 1 |
| REFUSED | `[fail] daemon socket is stale or refusing connections: <path>` | 1 |
| NOT_SOCKET | `[fail] daemon socket path is not a Unix socket: <path>` | 1 |
| TIMEOUT | `[fail] daemon socket did not respond in time: <path>` | 1 |
| OS_ERROR | `[fail] unable to inspect daemon socket: <safe reason>` | 1 |

Classified outcomes leave stderr empty. Normalize OS reason to at most 300 characters, using `OS error` for an empty reason; normalize the complete message body to at most 1000 characters. Add the prefix and one newline after normalization. Map the state explicitly before writing; unsupported values must raise, not fall through to OS_ERROR or MISSING.

The CLI catches ordinary `Exception` from status and writes exactly `[fail] status internal error\n` to stderr with exit 1. Do not echo the exception or traceback. Do not catch `BaseException`; cancellation/interruption propagates. Keep argparse usage errors at 2. Keep absent-daemon `stop` success at 0.

### Observed specification gap: normalization is not secret redaction

The testing specification, section 2, asks for a sensitive-looking fragment recognized by the existing normalization helper and broad control-character removal. Actual `observability.normalize_log_reason` at lines 177–185 only folds whitespace using `split/join` and truncates text. It does not recognize secret patterns or remove every non-whitespace control character, such as ESC. The old doctor socket formatter has the same limitation.

This plan preserves the architecture's existing normalization contract and production scope. Test CR/LF/tab folding, the 300/1000 bounds, empty-reason fallback and one physical output line. Verify credential protection separately through status's absence of configuration/credential access and the CLI's fixed unexpected-error message. Do not place a marker beyond the truncation boundary and call its disappearance “redaction.”

The literal sensitive-fragment/control-character acceptance item in testing section 2 is **PENDING**: the current helper cannot satisfy it. This is an identified spec gap, not an implemented or passing guarantee. A clarification has been requested from the user: retain the existing normalization contract and narrow that wording, or define an additional formatting policy. Until the user resolves it, do not report full specification acceptance, waive the item, or infer approval from the other tests passing. Independent implementation work and this planning-document commit can proceed. Do not silently invent a sanitizer, inspect environment secrets or modify shared observability behavior; record the eventual decision and align this plan's tests before declaring the feature complete.

### Test execution discipline

Use the locked worktree environment:

```bash
uv sync --locked --group dev --extra mcp
```

Run each new behavior through RED, GREEN and refactor individually; parameterized cases are a sequence of behaviors, not permission to implement untested extras. For a newly introduced module, load it inside the first test and convert its absence into an explicit assertion/`pytest.fail`, rather than accepting an import/collection error as RED. Once the module exists, simplify to normal imports.

Existing-behavior regressions and verification-only tasks may pass on their first run. Record that honestly and do not manufacture failures or change production to justify a regression test. Run each task's affected suites after changes; run the full deterministic suite once the complete change is coherent in Task 6, and repeat it only after a relevant subsequent change/failure.

Use short explicit Unix paths such as `RuntimePaths(tmp_path / "config.toml", tmp_path / "s.sock", tmp_path / "results")`. The repository's Darwin basetemp shortening does not eliminate every pathname-length risk. If necessary use a test-owned short temporary directory following the existing MCP fixture pattern; do not change production paths.

---

### Task 1: Add the independent status handler and migrate socket behavior tests

**Files:**

- Create: `src/agent_search_gateway/status.py`.
- Create: `tests/status/__init__.py`, `tests/status/test_status.py`.
- Move/adapt: `tests/doctor/test_socket.py` to `tests/status/test_socket.py`.
- Modify: `tests/unit/test_socket_probe.py` (one missing branch only).
- Read: `src/agent_search_gateway/socket_probe.py`, `src/agent_search_gateway/observability.py`.

- [ ] **Step 1: Write the failing handler test, then extend one behavior at a time**

Start with `test_status_maps_classified_state_once`. Use `StringIO`, a synthetic socket path and an async injected probe returning an actual `SocketProbeResult`. Record every received path. Assert the exact line including newline, returned integer, and `calls == [socket_file]`. Add all six rows from the contract table. MISSING must assert 1 even though its prefix is INFO.

Then add:

- `test_status_normalizes_reason_and_path`: CR/LF/tab and long injected path/reason text; 300-character reason and 1000-character message-body bounds; exact single-line output. Use injected paths for long text, not oversized real socket filenames.
- `test_status_empty_os_reason_uses_fallback`: empty reason renders `OS error`.
- `test_status_unexpected_probe_or_state_propagates`: ordinary probe exception and unsupported state propagate before any stdout write. A narrowly scoped `typing.cast` can create the invalid state fixture.
- `test_status_cancellation_propagates`: probe raises `asyncio.CancelledError`; handler neither writes nor retries.

These tests exercise the real handler; only the local probe boundary is substituted for deterministic state/error cases.

- [ ] **Step 2: Run the new behavior and verify the expected RED**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/status/test_status.py::test_status_maps_classified_state_once
```

Initially expect an explicit missing-handler assertion. After the module exists, each newly added state/formatting case must fail on its intended missing behavior before the corresponding code is added. Syntax errors, collection errors and broken fixtures are not acceptable evidence.

- [ ] **Step 3: Implement only the handler contract and migrate the real socket tests**

Domain flow:

```text
await the injected/default probe exactly once with socket_file
select prefix, message and integer exit from the six explicit SocketState values
for OS_ERROR, normalize reason to 300 characters and use safe empty fallback
for an unsupported state, raise an internal error before any write
normalize message body to 1000 characters
write one prefixed line with one trailing newline
return the selected exit code
```

Use the existing probe defaults; no timeout argument override, retry, directory creation, unlink, business frame or resource assembly. Do not use `DoctorReport` or a shared report hierarchy.

Migrate the three old doctor socket tests only after their status equivalents execute successfully. Split their combined failure test into focused cases. Remove the old `_ok_directory` and doctor/config setup from the migrated tests. Add the following real-resource evidence, reusing the existing Unix-server/Event/finally pattern:

| Suggested test | Setup and assertions |
|---|---|
| `test_status_missing_does_not_create_runtime_artifacts` | Absent socket and parent; return 1; parent/results/logs/debug log remain absent. |
| `test_status_live_sends_no_business_frame` | Real asyncio listener; record handler entry immediately, then bytes and EOF with a bounded Event; return 0, exactly one connection, `received == [b""]`, socket identity/listener retained. |
| `test_status_stale_socket_preserves_entry` | Bind a test socket, close without unlink/listen; compare lstat device/inode/type before and after; return 1 and leave entry intact. |
| `test_status_invalid_path_preserves_entry` | Parameterize regular file, directory with sentinel, and symlink to a live test socket; preserve bytes/entry identity/readlink, return 1, never contact the symlink target. |

Close only test-owned server/handler resources in `finally`; unlink only in test cleanup after preservation assertions. Do not run a second status call merely to prove the listener survived, because that invalidates the one-connection assertion.

Add `test_socket_probe_disappearing_socket_is_missing` to the existing low-level test file: let a real test-owned bound socket satisfy lstat, inject a connector raising `FileNotFoundError`, and assert MISSING with no identity. This is existing-behavior regression coverage, not a production probe change. Keep the short deterministic timeout/OS-error and writer-close tests unchanged.

- [ ] **Step 4: Verify handler and real socket coverage is green**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/status tests/unit/test_socket_probe.py
```

Expected: all six output/exit rows, bounded normalization, cancellation, unexpected-state behavior and real-resource preservation pass. The connection test observes EOF with no application bytes. No external network is needed.

- [ ] **Step 5: Refactor while preserving the contract**

Remove obsolete doctor-only helpers from the moved tests, simplify the temporary import guard, and share only genuinely repeated test setup. Do not add a generic diagnostics abstraction or a new production state type. Rerun the command from Step 4 after any refactor.

### Task 2: Register and dispatch status locally in the CLI

**Files:**

- Modify: `src/agent_search_gateway/cli.py` (`build_parser`, runner type aliases, `run_command`).
- Modify: `tests/cli/test_cli.py`.
- Read: `src/agent_search_gateway/status.py`, `src/agent_search_gateway/paths.py`.

- [ ] **Step 1: Write the failing parser/dispatch tests**

Add `test_status_parser_accepts_standalone_command`; catch the old parser's `SystemExit` and turn it into a clear failure. Extend existing parser matrices with status: extra positional argument, `--provider`, `--model`, `--debug`, subcommand-local version and unsupported `--json` remain usage errors (2). Add status to the normal command enumeration/help assertions.

Add `test_status_runs_locally_and_preserves_runner_result`, parameterized for 0/1. An injected async runner accepts exactly a `Path` and keyword-only `stdout`, records those objects, writes one classified line, and returns the case's code. Pass forbidden business client, daemon factory, doctor runner and logging configurer directly through their actual `run_command` parameters.

Add real-runner coverage `test_status_does_not_load_configuration_or_runtime`: use the default status runner and a missing test socket, absent/malformed config and empty or read-forbidden environment mapping. Forbid request construction, configuration load/resolve, HTTP construction, `Runtime.build`, directory/dependency probes and the other CLI seams. Assert the exact MISSING output/1 and no artifacts. Do not satisfy this test with a canned status runner.

Add `test_status_internal_failure_is_concise` for an ordinary runner exception containing a synthetic marker and newline; assert `(1, "", "[fail] status internal error\n")` as code/stdout/stderr, with an actual newline in the expected string. Add a real-handler wrapper with an invalid probe state to verify the same CLI boundary. Add `test_status_cancellation_propagates` with empty output streams.

- [ ] **Step 2: Run the new CLI behavior to establish RED**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/cli/test_cli.py -k status
```

Expected first failure: status is not registered. Subsequent new tests must expose missing local dispatch or error handling, not an unrelated business/configuration setup error.

- [ ] **Step 3: Implement parser registration and the local branch**

Add `status` as a no-argument subparser. Import `run_status`, add `StatusRunner = Callable[..., Awaitable[int]]`, and add the keyword-only `status_runner=run_status` default.

Before `_request_from_args`:

```text
if command is status:
    try:
        return await status_runner(paths.socket_file, stdout=stdout)
    except Exception:
        write "[fail] status internal error" to stderr using the existing CLI writer
        return EXIT_ERROR
```

Do not resolve environment/configuration for this branch. Leave main's path resolution and module imports as they are; “lightweight” concerns execution, not a new lazy-import project. Leave the existing doctor, start, stop and business branches intact.

Use explicit injected callables for CLI default-argument seams. For lower-level guards, patch the names actually looked up during execution, including imported config aliases where applicable. Merely replacing a function's module name after a default argument captured it is insufficient.

- [ ] **Step 4: Verify the whole CLI suite**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/cli tests/status
```

Expected: exact classified stdout and internal-error stderr; status's non-running exit 1; unchanged stop-without-daemon exit 0; unchanged search/fetch requests, start/debug handling and doctor environment semantics.

- [ ] **Step 5: Refactor with dispatch boundaries intact**

Keep status's single branch alongside doctor. Reuse `_write_text` for CLI internal errors, without making status import CLI or doctor. Keep parser rejection tests in the existing relevant matrices. Rerun Step 4 after changes.

### Task 3: Remove Gateway liveness from doctor and migrate all dependent assertions

**Files:**

- Modify: `src/agent_search_gateway/doctor.py`.
- Create: `tests/doctor/test_independence.py`.
- Modify: `tests/doctor/test_config.py`, `tests/doctor/test_credential_limits.py`, `tests/doctor/test_filesystem.py`, `tests/doctor/test_rendering.py`, `tests/doctor/test_no_network.py`, `tests/doctor/test_open_websearch_health.py`.
- Modify: `tests/cli/test_cli.py` (doctor fixture only).
- Modify: `tests/acceptance/test_debug_and_doctor.py`, `tests/acceptance/test_llm_provider_failover.py` (existing expectations).
- Read: `tests/doctor/_support.py`.

- [ ] **Step 1: Write the failing doctor independence regression**

Add `test_doctor_is_independent_of_gateway_socket_state`, parameterized over missing, live, stale and regular-file entries under a valid writable socket parent. Use `write_valid_config`, `environment_name`, synthetic environment data and the real directory probes; no enabled open-webSearch.

Assert successful and equivalent preflight findings for all cases, with no Gateway liveness line, preserved socket entry identity/bytes and no listener connection. Distinguish natural writable/creatable directory messages if layouts differ; preferably create the same parent in all four cases.

To make the no-connection assertion real, temporarily forbid `asyncio.get_running_loop().create_unix_connection` during doctor only and record listener handler entries. The old probe's default connector was captured at function definition, so patching only `asyncio.open_unix_connection` is not enough. Restore the patch before any later status probe and close test resources normally.

Add focused regressions for invalid socket parent still failing doctor and invalid configuration still failing with a live listener. Preserve independent directory checks after a configuration failure. Exclude only the Gateway's six socket diagnostics, not every occurrence of `daemon`: open-webSearch retains that word.

- [ ] **Step 2: Run the independence test and inspect the correct RED**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/doctor/test_independence.py
```

Expected on the old implementation: missing/live cases expose the unwanted socket result or connection attempt; stale/regular cases incorrectly make doctor fail. A failure caused by an unwritable parent or malformed synthetic config is a fixture error.

- [ ] **Step 3: Remove only the old doctor socket responsibility and migrate callers**

In `doctor.py`, remove the socket import at baseline line 26, `SocketProbe` at line 57, parameter at line 153, append at line 169, and `_socket_check` at lines 336–357. Remove now-unused `Awaitable`; keep `asyncio`, `normalize_log_reason`, `_safe_os_reason`, all report types and `_healthy_daemon_response` (the latter checks open-webSearch).

Retain execution order: configuration checks, three directory checks, applicable per-member open-webSearch checks, report return. Do not add an early return on configuration failure. Do not replace the removed socket result with INFO, an “unchecked” placeholder or a new flag.

Apply the exact migration inventory:

| File | Required updates |
|---|---|
| `tests/doctor/test_config.py` | Remove `_missing_socket`, socket imports and 11 old `socket_probe=` calls. Replace final-INFO assumptions near lines 29, 36, 285, 316 with meaningful config/directory assertions. Change `checks[-4:-1]` near 172 to the final three directory checks for that invalid-config case; remove line 176's socket check. |
| `tests/doctor/test_credential_limits.py` | Remove the helper/import and the call's socket keyword near line 40; preserve configured/unlimited summaries. |
| `tests/doctor/test_filesystem.py` | Remove the helper/import and socket keyword near line 80. Preserve writable/creatable checks, cleanup, non-directory/dangling-symlink behavior and failure aggregation. |
| `tests/doctor/test_rendering.py` | Replace `daemon not running` with a synthetic non-socket INFO message in setup and expected output. Preserve INFO+OK exit 0 and any-FAIL exit 1. |
| `tests/doctor/test_open_websearch_health.py` | Change the single-health position `[-2]` to the final check; remove socket elements from health/malformed/oversized-body tuples; change two-member `[-3:-1]` to final two health checks. Rename the former missing-Gateway masking test to describe health failure determining exit. |
| `tests/cli/test_cli.py` | Update only the synthetic INFO fixture and exact output in `test_doctor_runs_locally_renders_all_checks_and_uses_report_exit_code`. Keep environment/default/internal-error cases. |
| `tests/acceptance/test_debug_and_doctor.py` | In the enabled-open-webSearch test, health is the last line. In both successful and failing local aggregate cases, replace required missing-socket output with absence of Gateway diagnostics. Preserve config bytes and no-artifact checks. |
| `tests/acceptance/test_llm_provider_failover.py` | In `test_legacy_disk_config_is_rejected_by_doctor_and_daemon_before_binding`, retain configuration failure and no-bind expectations, replace only the obsolete combined Gateway-line assertion. |

There are 15 old doctor `socket_probe=` call sites: 11 config, one credential-limits, one filesystem, two in the moved socket tests. The moved tests now inject into status; executable doctor calls must have none.

Preserve every existing open-webSearch test: enabling/disabled conditions, one GET per member, no credentials/body/redirects, URL validation, timeout/deadline, 64 KiB body bound, precise envelope, per-member ordering, cancellation and cleanup. Keep all Runtime/HTTP/subprocess guards in the no-network suite.

The current filesystem tests cover successful cleanup but not an explicit cleanup-unlink failure. If adding `test_doctor_directory_probe_cleanup_failure_is_reported`, inject failure only for the test-owned temporary probe's unlink, assert FAIL/safe reason, then restore unlink and clean that test file in `finally`. Treat its initial pass as existing-behavior regression evidence; do not alter production cleanup semantics.

- [ ] **Step 4: Verify all doctor and affected existing acceptance contracts**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/doctor tests/cli tests/status tests/acceptance/test_debug_and_doctor.py tests/acceptance/test_llm_provider_failover.py
```

Expected: doctor is independent of Gateway entry state; real directory/configuration/dependency failures still return 1; all existing health bounds and per-member diagnostics remain green. No old doctor seam or final socket expectation survives.

- [ ] **Step 5: Refactor only migrated diagnostics/tests**

Remove dead helpers/imports, prefer semantically selected checks where a tail index would remain fragile, and keep existing test names unless their meaning changed. Do not generalize the directory/dependency checks or rename unrelated functions. Rerun Step 4 after changes.

### Task 4: Verify both directions of independence through the real CLI

**Files:**

- Modify: `tests/acceptance/test_debug_and_doctor.py`.
- Read: `tests/doctor/_support.py`, `tests/unit/test_socket_client.py`, `tests/acceptance/test_llm_provider_failover.py`.
- Production: no additional changes expected after Tasks 1–3.

- [ ] **Step 1: Write the acceptance scenarios before making any further production change**

Use three focused functions with real `build_parser`, `run_command`, default doctor runner and default status runner:

1. `test_doctor_and_status_are_independent_of_gateway_socket_state`.
2. `test_status_is_independent_of_invalid_configuration`.
3. `test_status_is_independent_of_open_websearch_health_failure`.

Reuse the existing valid-config helper and the existing open-webSearch `httpx.MockTransport` request-recording pattern. A test-owned Unix listener is sufficient; do not start a real provider runtime.

| Scenario | Doctor exit | Status exit / state |
|---|---:|---|
| Valid config + missing socket | 0 | 1 / MISSING |
| Valid config + live listener | 0 | 0 / LIVE |
| Valid config + stale entry | 0 | 1 / REFUSED |
| Valid config + regular file, directory, or symlink to a live socket | 0 | 1 / NOT_SOCKET |
| Missing config + live listener | 1 | 0 / LIVE |
| Malformed TOML + live listener | 1 | 0 / LIVE |
| Syntactically valid but semantically invalid config + live listener | 1 | 0 / LIVE |
| Missing required environment value + live listener | 1 | 0 / LIVE |
| Enabled open-webSearch returns 503 + live listener | 1 | 0 / LIVE |

For cases where `socket_file` itself names a live listener, record handler entry before awaiting bytes. The symlink-to-listener row must instead observe zero connections throughout. During doctor forbid the actual Unix connection seam; assert no connections. After restoring the guard, status must produce one connection and exactly an empty byte string at EOF. Use bounded events, never fixed sleeps. Confirm stale/invalid entries using lstat identity/type and file/symlink content, not merely `exists()`.

For invalid config cases, first let real doctor report the failure; then, inside a separate patch context for status only, forbid actual config load/resolve, credential reads, HTTP client construction, Runtime, doctor/directory/health, daemon factory, business request/client and debug-bootstrap seams. The real status handler must still succeed.

For dependency failure, count the exact applicable GET(s) made by doctor. During status forbid HTTP construction and assert request count has not increased. Preserve existing output-redaction and no-artifact assertions.

- [ ] **Step 2: Run and interpret failures honestly**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/acceptance/test_debug_and_doctor.py -k "doctor_and_status or status_is_independent"
```

These are cross-component regressions after feature-level RED/GREEN. They may already pass. If a case fails, identify the missing promised boundary before touching production; do not weaken it or turn the real runners into stubs.

- [ ] **Step 3: Make only the minimal correction exposed by a failing contract**

Allowed corrections remain in `status.py`, the local CLI branch or removal of obsolete doctor coupling. Improve test resource cleanup if the fixture itself is faulty. Do not change the shared probe, daemon lifecycle, configuration resolution or HTTP health implementation to satisfy this matrix.

- [ ] **Step 4: Run acceptance plus adjacent lifecycle regressions**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/acceptance/test_debug_and_doctor.py tests/acceptance/test_llm_provider_failover.py tests/acceptance/test_nimble_context_valyu.py tests/unit/test_socket_probe.py tests/unit/test_socket_client.py tests/daemon
```

Expected: the matrix passes, the existing REST-credential doctor check still makes no external request, live-socket startup collision/stale recovery/timeout preservation remain unchanged, and stop/business client behavior remains green.

- [ ] **Step 5: Refactor test setup without hiding evidence**

Use local test helpers only where multiple cases share real setup/cleanup. Keep connection counts, received bytes, request counts and entry-preservation assertions visible at the acceptance level. Rerun affected tests after refactoring.

### Task 5: Document the migration and update executable documentation contracts

**Files:**

- Modify: `README.md`.
- Modify: `docs/public-interface.md` (Diagnostic interfaces).
- Modify: `CHANGELOG.md` (`[Unreleased]`).
- Modify: `tests/docs/test_installation_contract.py`.
- Modify: `tests/docs/test_documented_config.py`.

- [ ] **Step 1: Write/update failing documentation contract tests**

Extend `test_readme_separates_end_user_tool_install_from_locked_development` to require standalone status usage. Extend or split `test_readme_documents_debug_and_doctor_operational_contract`: preserve DEBUG and open-webSearch assertions, then test doctor/status wording in their own documented sections so an unrelated mention cannot satisfy the contract.

Add checks for pre-start doctor, status from another terminal after foreground start, status LIVE=0/other=1 including informational MISSING, classified stdout/internal-error stderr, migration of the old doctor socket line, conditional dependency health, configuration independence and connect-only limitations. Check `docs/public-interface.md` as well as README.

In `test_example_config_loads_with_stub_secrets_and_readme_commands_match_cli_help`, add `status` to both the regex near line 784 and expected command set near line 790; retain exact equality with parser choices. Preserve the provider/model filter example test.

- [ ] **Step 2: Run the documentation tests and verify the intended RED**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/docs/test_installation_contract.py tests/docs/test_documented_config.py
```

Expected: new status/migration documentation is missing or command parity fails. Keep unrelated configuration and installation assertions intact.

- [ ] **Step 3: Update current documentation and the changelog**

Describe this workflow clearly: run doctor after configuring; run start in a foreground terminal; run status in another terminal. Add status to Commands and to the non-applicable provider/model filter list. The `asg` alias uses the same entry point, so it inherits status without a separate implementation.

Doctor still checks environment/configuration, directory readiness and applicable open-webSearch endpoints. A stale/invalid Gateway entry under a good parent no longer fails doctor. Configuration failure still fails doctor even with a live listener; an unhealthy open-webSearch dependency can fail doctor while status succeeds. Doctor is neither universally offline nor strictly filesystem-read-only.

Status connects once to the normal Unix socket and reports a point-in-time accepting listener. It needs no valid current config, sends no business frame, creates no directory, and repairs nothing. A live result does not prove Gateway identity, provider health, business readiness or future availability. The existing two seconds bounds connection establishment, not the entire command.

Document all six classifications, 0/1 for valid invocations, ordinary argparse usage errors, and that scripts should use exit codes rather than parse wording. Explain that the missing-socket INFO prefix still has status exit 1. State the intentional migration from doctor's former Gateway socket line. Keep existing stop semantics.

Under `[Unreleased]`, add an Added entry for status and a Changed entry for doctor's scope/migration. The repository treats documented interface changes as compatibility-sensitive; record the change explicitly without selecting a release version in this implementation task. Leave historical designs and approved specs unchanged.

- [ ] **Step 4: Run documentation and CLI parity tests**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/docs tests/cli
```

Expected: documented command set equals parser commands including status; current documentation accurately assigns each diagnostic and exit contract; all existing debug, installation, MCP and configuration documentation checks pass.

- [ ] **Step 5: Review wording and remove misleading leftovers**

Search current README/public-interface/changelog for doctor/socket/liveness claims. Keep historical descriptions intact, but remove current claims that doctor probes the Gateway. Make every `daemon` reference clear about Gateway versus open-webSearch. Do not describe normalization as arbitrary secret redaction. Rerun Step 4 after changes affecting asserted text.

### Task 6: Complete deterministic verification, scope review and implementation handoff

**Files:**

- Verify: all changed paths above.
- Read: `.github/workflows/ci.yml`, `pyproject.toml`, `uv.lock`, `tests/mcp/wheel_smoke.py`, `scripts/build_docs.py`.
- Production: no new behavior planned.

- [ ] **Step 1: Use the completed acceptance suite as the gate**

This is a verification task, not a request to invent another failing test. Check the coverage matrix below and the explicitly recorded normalization gap. Inspect actual changed files using LocalHost `show_changes`; do not assume the plan's file inventory still matches concurrent work.

Search `src` and `tests` for `run_doctor`, `socket_probe=`, `SocketProbe`, `_socket_check`, `daemon not running` and the old socket messages. Classify results: shared probe/daemon/status references are legitimate; doctor-specific seams and liveness expectations are not. Keep doctor INFO and open-webSearch daemon messages.

- [ ] **Step 2: Run targeted then full deterministic regression**

Run each command separately in the worktree:

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/status tests/doctor tests/cli tests/unit/test_socket_probe.py tests/unit/test_socket_client.py tests/daemon tests/acceptance/test_debug_and_doctor.py tests/acceptance/test_llm_provider_failover.py tests/docs
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q
uv run --extra mcp ruff format --check src tests scripts
uv run --extra mcp ruff check .
uv run --extra mcp mypy src tests scripts
git diff --check
```

Expected: all deterministic tests and static checks pass. Record actual pass/fail/skip counts. Opt-in live-provider skips are not executed successes. Do not weaken unrelated assertions or expand production scope to hide baseline failures.

- [ ] **Step 3: Resolve only concrete failures and preserve existing CI coverage**

For a new functional defect, add or identify the smallest failing behavioral test, correct only its owning component, and rerun its affected suite before repeating the full gate if the correction can affect it. Formatting/type fixes must remain within the change. Report unrelated failures separately.

Existing CI documentation, wheel, Linux Python 3.11–3.14, macOS Python 3.12, dependency-audit and security jobs remain applicable; no workflow change is required for this feature.

If performing local docs/package verification, use the existing commands:

```bash
uv sync --locked --group docs --extra mcp
uv run --group docs --extra mcp python scripts/build_docs.py
uv build
```

Keep generated artifacts on this host and out of the source commit unless already required by repository policy. Restore the locked dev environment before later test/static checks if syncing another group removed tools.

For installed entry-point verification, use new test-owned temporary `UV_TOOL_DIR` and `UV_TOOL_BIN_DIR`, with base and MCP-extra wheel installs as in CI. Execute `agent-search-gateway status --help` and `asg status --help` there, expecting exit 0 and matching canonical help. Never install over the shared user tool or query the user's real socket.

Do not append a classified status failure to the existing generic `tests/mcp/wheel_smoke.py::_check_cli_parity` failure table: that table assumes nonzero failures use stderr, while status's classified failure uses stdout. No MCP smoke framework edit is needed. If testing an installed missing-socket result beyond help, use a separate isolated child-process fixture and exact code/stdout/stderr assertions.

A real external-provider smoke is not required: all changed execution paths are local diagnostics, and preserved HTTP health behavior uses MockTransport. Do not spend provider quota or start/stop a shared daemon for this change.

- [ ] **Step 4: Review structure, side effects and the final diff**

Confirm production changes are exactly `cli.py`, `doctor.py` and new `status.py`. Confirm `socket_probe.py`, daemon, runtime, protocol/models, paths, providers, configuration schemas, MCP and dependencies are unchanged. If any extra production change exists, explain the actual requirement instead of silently extending scope.

Confirm no status import of doctor/daemon, no runtime/config/provider/HTTP/business initialization on the status path, and no Gateway probe import/call in doctor. Confirm no status-owned state, cleanup, retry or new flags. Review that only intended docs/tests changed and that removal of old tests preserved their behavioral coverage.

- [ ] **Step 5: Record and commit only the reviewed implementation scope**

Report commands, pass/fail/skip counts, real-socket evidence, changed files and unresolved issues. Explicitly keep the normalization acceptance item PENDING until the user approves its narrowed wording or an agreed stronger policy is implemented and verified; do not report all specifications satisfied while it remains pending. Distinguish local validation from CI jobs not run locally. Stage explicit intended paths, review the staged diff and run `git diff --cached --check` so newly added files are included. Commit only reviewed scope and accurately identify any remaining acceptance limitation. Do not include unrelated staged work, publish a PR, close the issue or operate the user's running service as part of these tasks.

## Specification coverage and plan self-review

| Requirement | Task / evidence |
|---|---|
| Standalone local status; path-only interface; one existing probe call | Tasks 1–2; exact injected path/count and real-runner CLI isolation. |
| Six states; LIVE-only success; stdout versus stderr; invalid syntax | Tasks 1–2; exact result table, CLI internal errors and parser rejection matrices. |
| Unexpected state, exception and cancellation are not normal classifications | Tasks 1–2; no partial stdout, fixed CLI error, cancellation propagation. |
| Read-only status, no business bytes, no stale/invalid repair | Tasks 1 and 4; real listener EOF, lstat/byte/readlink preservation, absent-artifact checks. |
| Doctor config/environment/directory behavior independent of Gateway | Task 3; real entry-state matrix and actual Unix connector guard; Task 4 CLI integration. |
| Invalid config still aggregates directories; invalid parent still fails | Task 3; existing suites and focused independence cases. |
| Existing open-webSearch health enabling, member labels, bounds and failures | Task 3 existing health suite; Task 4 HTTP count/failure independence. |
| Doctor report INFO/OK/FAIL and environment/internal-error semantics retained | Task 3 rendering/CLI migration and existing tests. |
| Shared probe and start/stop/business/MCP semantics preserved | Tasks 1, 2, 4 and 6; low-level disappearance regression, lifecycle suites and full deterministic suite. |
| Current docs, migration, command parity and compatibility record | Task 5; README, public interface, changelog and both documentation-test files. |
| Existing normalization limits | Task 1 formatting tests; observed gap above explicitly excludes unsupported generic redaction claims. |
| Sensitive-fragment/control-character wording in testing spec | **PENDING user clarification.** The existing helper does not satisfy the literal item. Do not declare full specification acceptance until approved wording or an implemented/verified stronger policy resolves it. |
| Type/interface consistency | `run_status(Path, *, stdout, socket_probe) -> int`; `StatusRunner -> Awaitable[int]`; doctor loses only its obsolete socket seam. |

Planning validation is limited to reading the specs/source/tests, checking this task/file/contract mapping and reviewing the plan. This document does not claim that implementation, automated tests, a daemon smoke or CI has already run.
