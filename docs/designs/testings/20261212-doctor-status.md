# Testing: Separate Configuration Doctor and Daemon Status (Issue #40)

## 1. Objective and scope

Verify the [architecture](../architectures/20261212-doctor-status.md) and [error-handling specification](../error-handlings/20261212-doctor-status.md) against the implementation base (initially v6.0.1, b14ff0a). Establish that doctor preflight readiness and Gateway daemon socket liveness are independently observable. Preserve existing startup/shutdown behavior, provider dependency checks, socket probe behavior, and business request contracts.

Use the repository's existing pytest setup, fixtures, asynchronous test patterns and isolated runtime paths. Reuse the existing socket tests rather than introducing a new test framework. No paid provider calls or external network probes are needed for this diagnostic-only change. All open-webSearch HTTP responses in these tests are controlled by existing mocks. Never use, stop or restart another agent's actual daemon, real home configuration or shared tool installation.

## 2. Status unit and real-socket tests

Move the status-specific assertions from `tests/doctor/test_socket.py` to `tests/status/test_socket.py` (or an equivalent single status test module). Reuse the existing low-level tests in `tests/unit/test_socket_probe.py` unchanged. A parameterized handler-level test supplies each existing SocketProbeResult to the injectable probe, records the exact path and call count, and verifies one classified stdout line, a trailing newline, and the expected return code. Use synthetic reason values and tmp_path rather than credentials or personal paths.

| State | Expected stdout line | Exit |
|---|---|---:|
| LIVE | `[ok] daemon running` | 0 |
| MISSING | `[info] daemon not running` | 1 |
| REFUSED | `[fail] daemon socket is stale or refusing connections: <path>` | 1 |
| NOT_SOCKET | `[fail] daemon socket path is not a Unix socket: <path>` | 1 |
| TIMEOUT | `[fail] daemon socket did not respond in time: <path>` | 1 |
| OS_ERROR | `[fail] unable to inspect daemon socket: <safe reason>` | 1 |

Retain real Unix socket coverage through the migrated tests:

- Missing parent/path: returns 1; neither parent nor socket, results or log directories are created.
- Listening socket: use an asyncio Unix server and a bounded event to observe the connection. Status returns 0, the handler receives exactly an empty byte string (no business frame), the connection closes, and the socket remains available. Close only test-owned resources in finally blocks.
- Stale socket: bind a test-owned Unix socket, close it without listening/unlinking, then run status. Returns 1; compare lstat device/inode and type before/after to prove the entry was not removed or replaced.
- Invalid type: existing regular file remains byte-identical; directory and symlink cases remain untouched and the symlink target is not contacted. These cases return 1.
- Timeout and OS-error states: inject results/connector failures deterministically; keep the existing low-level timeout tests as the authority for the two-second default connection behavior and timeout/close classification. Do not add timing-sensitive two-second sleeps to handler tests.
- Disappearing socket: reuse the shared probe classification for FileNotFoundError during connect; verify missing maps to exit 1. If the existing low-level suite does not exercise this branch, a focused test may use an injected connector rather than changing the production probe.
- Normalization: inject reason and path text containing CR, LF or tabs, plus long synthetic text. Verify the existing whitespace folding, exactly one physical output line, the 300-character OS-reason bound and the 1000-character diagnostic-message-body bound. Empty reason uses "OS error". Reuse `normalize_log_reason` unchanged; no general secret-pattern redaction or comprehensive filtering of non-whitespace control characters is required. Verify credential access isolation and suppression of unexpected exception details separately in sections 4 and 5.
- Cancellation: an injected probe raises asyncio.CancelledError; status propagates it without printing a normal outcome or retrying. Unsupported state or ordinary unexpected exception must not be mapped to LIVE or MISSING; CLI tests cover the fixed internal-error output.

Use short isolated Unix socket paths if the platform's pathname length limit would be exceeded by the test temporary directory. Do not introduce OS-specific production changes to accommodate a test path.

## 3. Doctor regression and independence

Inventory every executable reference to the removed doctor socket_probe argument, SocketProbe alias, _socket_check helper, and old socket diagnostics in the actual implementation base. Remove only obsolete doctor-specific dependencies and expectations. Keep the shared socket_probe module and its existing tests.

| Existing suite | Required migration or invariant |
|---|---|
| `tests/doctor/test_config.py` | Remove injected missing-socket helpers/arguments and old final socket assertion. Preserve config missing/parse/resolve failures, exact per-member labels, legacy config rejection, credential redaction and check aggregation. |
| `tests/doctor/test_credential_limits.py` | Remove obsolete socket injection; retain all configured/unlimited limit assertions. |
| `tests/doctor/test_filesystem.py` | Remove obsolete socket injection; preserve directory failure aggregation, temporary probe cleanup, and no lasting runtime artifacts. |
| `tests/doctor/test_rendering.py` | Use a non-socket synthetic informational check when exercising the existing report INFO/OK exit contract. Preserve deterministic rendering, failure aggregation and sanitization. |
| `tests/doctor/test_no_network.py` | Keep existing no-runtime/no-HTTP assertions where open-webSearch is absent/disabled; ensure doctor never opens a Gateway Unix socket. |
| `tests/doctor/test_open_websearch_health.py` | Remove expected Gateway socket lines and update test names where they described the former combined check. Preserve every health status, malformed response, timeout, size limit, credential-free request and per-member assertion. |
| `tests/doctor/test_socket.py` | Move socket state/output tests to status; do not leave tests that expect doctor to probe or report Gateway liveness. |

Add one focused parameterized independence regression with a valid minimal test configuration, valid synthetic environment and no enabled open-webSearch. Exercise missing, live, stale and wrong-type Gateway socket paths with a valid writable parent. Doctor returns the same successful configuration/filesystem findings (apart from natural path/creatability differences), emits no Gateway liveness diagnostic, and does not connect to the listening socket. A forbidden asyncio Unix connector and, where useful, an event/recording handler provide positive evidence of no connection. Retain entries and test-owned listener identity. Use real temp directory checks rather than making all probes succeed artificially.

An independently invalid/unwritable socket parent remains a doctor filesystem failure. A stale or invalid socket entry under a valid parent is not such a failure. Missing/invalid configuration still fails doctor even with an accepting socket; no valid config is required for status.

## 4. CLI dispatch and diagnostic contracts

Extend `tests/cli/test_cli.py` using the existing `build_parser`, `run_command`, injected runners and StringIO pattern.

- Parsing accepts exactly the standalone no-argument status command. Unknown options, extra arguments and unsupported provider flags remain argparse usage errors. Include status in the normal help/command-list checks as applicable.
- Dispatch passes only paths.socket_file, stdout and any declared test seam to the status runner. Preserve the returned exit code and classified stdout; no request construction, business client, doctor runner, daemon factory, runtime build, debug logging configuration, environment/credential resolution or provider call is made.
- A runner that raises an ordinary exception containing a synthetic secret/multiline detail produces exactly `[fail] status internal error\n` on stderr, empty normal stdout and exit 1. Assert that the exception text and traceback are absent. Cancellation is not swallowed.
- Doctor dispatch keeps its existing environ injection/default semantics, rendering and exit code. Replace the outdated synthetic Gateway INFO line in the CLI rendering fixture with an unrelated synthetic informational check; do not delete failure-path assertions.
- Existing start, stop and search/fetch command parsing, errors and dispatch remain unchanged. In particular, stop with an absent daemon still returns 0 and does not use status's failure code.

For negative side-effect tests, install forbidden callables at actual execution seams (not only unused import names), so invoking config loaders, HTTP client construction, Runtime.build, daemon factory, business send_request/client, or directory/health probes fails the test. Prove the real status runner executes, rather than only testing a mock runner that returns success.

## 5. Integration and acceptance

Extend `tests/acceptance/test_debug_and_doctor.py` with an isolated local Unix listener or a test-owned ForegroundDaemon with existing fake runtime support. Reuse the existing valid config helper and mocked HTTP health setup. Use the real CLI parser, real doctor runner and real status runner without replacing them by canned return values.

| Scenario | Doctor result | Status result |
|---|---|---|
| Valid configuration, absent Gateway socket | 0; no Gateway socket diagnostic | 1; missing |
| Valid configuration, listening Gateway socket | 0; no Gateway socket diagnostic | 0; live |
| Valid configuration, stale socket or wrong-type entry | 0; no Gateway socket diagnostic | 1; matching failure |
| Missing/malformed/invalid configuration, live socket | 1; appropriate configuration failure | 0; live |
| Enabled open-webSearch health failure, live Gateway socket | 1; dependency failure | 0; live, no HTTP request from status |

For cases with a listener, record connections and bytes, assert that doctor never connects and status sends no business frame. For missing/stale/invalid states, verify no new runtime artifacts or entry mutation. For invalid config and absent credentials, fail the test if status reads/resolves config or constructs an HTTP client; verify doctor still independently reports the relevant failure. For dependency health failure, count mock requests and verify doctor makes exactly the applicable health requests while status makes none. Keep all existing per-member, output-redaction and directory cleanup assertions.

Update existing acceptance expectations rather than weakening their other checks:

- `test_doctor_cli_enabled_open_websearch_reports_health_without_runtime`: health is the last applicable check, no subsequent Gateway socket line; retain exact request and status/exit assertions.
- `test_doctor_cli_acceptance_is_local_aggregating_and_side_effect_free`: successful and failing reports no longer contain the old Gateway socket line; retain existing configuration/environment/directory/no-artifact assertions.
- `tests/acceptance/test_llm_provider_failover.py::test_legacy_disk_config_is_rejected_by_doctor_and_daemon_before_binding`: retain invalid-config and daemon-start failure/no-bind behavior, remove the obsolete combined-output requirement and assert no Gateway socket diagnostic.

Regression suites: keep `tests/unit/test_socket_probe.py`, `tests/unit/test_socket_client.py`, `tests/daemon/` (including live collision, stale recovery and timeout preservation), existing business CLI/acceptance workflows, and `tests/mcp/` unchanged unless an assertion explicitly depends on the migrated doctor output. The full deterministic suite protects the unchanged protocol, provider and runtime contracts.

## 6. Documentation and structural acceptance

- Update `README.md` and `docs/public-interface.md`: distinguish pre-start doctor from post-start status, describe the 0/1 contract for valid status invocations, conditional open-webSearch checks, connect-only liveness limits, and migration away from the old doctor socket diagnostic. Include the status command wherever current command listings or applicable filter restrictions are documented. Do not rewrite historical design files.
- Update `tests/docs/test_installation_contract.py` and any affected documentation tests to assert the new operational contract, including status usage and exit behavior, rather than preserving obsolete wording as a doctor requirement.
- Review the production diff: expected changes are `cli.py`, `doctor.py` and new `status.py`. The existing socket probe, daemon, runtime, protocol, provider, MCP and configuration schemas remain unchanged.
- Search executable source/tests for obsolete doctor-specific socket-probe references. Do not demand removal of the shared probe or of intentional historical/specification references. Status must not import doctor/daemon or call config/runtime/provider/business-protocol paths. Doctor no longer imports or invokes the Gateway probe.
- Inspect actual changed paths, run whitespace checks, and report any additional production changes rather than silently broadening the scope.

## 7. Verification commands

Run in the implementation task worktree using the locked project environment, isolated test homes and existing CI conventions:

```bash
uv sync --locked --group dev --extra mcp
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/status tests/doctor tests/cli tests/unit/test_socket_probe.py tests/unit/test_socket_client.py tests/daemon tests/acceptance/test_debug_and_doctor.py tests/acceptance/test_llm_provider_failover.py tests/docs
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q
uv run --extra mcp ruff format --check src tests scripts
uv run --extra mcp ruff check .
uv run --extra mcp mypy src tests scripts
git diff --check
```

Targeted and full deterministic regression runs are mandatory. Use the final module path if it differs from the suggested test module names. Report actual pass/fail/skip counts; skipped opt-in live tests are not executed successes. Existing CI documentation, wheel/installation smoke and supported platform/version jobs remain applicable; verify the new status command is available in the packaged CLI using an isolated temporary tool environment if local package verification is performed. Do not install over the shared user tool.

A real external-provider smoke is not required: no provider adapter, provider request path or external health-check implementation changes. Real Unix socket acceptance already verifies the feature's live local dependency. No tests should target the user's actual running Gateway or consume paid provider quotas.

## 8. Acceptance and reporting

All six classified states and the CLI unexpected-error path must satisfy the documented output/exit contract. The isolation tests must show both directions of independence, including real socket behavior and the preserved external dependency check. Stale/invalid paths must remain untouched. Existing startup/shutdown and business contracts must pass deterministic regression. Report the executed commands, results, changed paths and blockers; distinguish pre-existing failures from changes introduced by this feature rather than suppressing or weakening unrelated assertions.

This is a design document only. No implementation changes or test executions are claimed by the drafting of this specification.
