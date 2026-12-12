# Error Handling: Separate Configuration Doctor and Daemon Status (Issue #40)

## 1. Scope and principles

This specification accompanies [the architecture design](../architectures/20261212-doctor-status.md). It separates Gateway configuration/dependency diagnostics from Gateway socket liveness without changing the existing daemon lifecycle, business error taxonomy or protocol.

- Doctor reports pre-start readiness, aggregates independent checks and fails if any applicable preflight check fails. Gateway socket state is not a doctor check.
- Status reports a point-in-time local socket probe result, exits 0 only when the connection succeeds, and exits 1 for every other classified result or unexpected internal exception.
- Status neither repairs nor starts/stops the daemon. It does not read configuration, resolve credentials, probe providers, create runtime directories, send a business request, write result files or initialize runtime resources.
- The existing `SocketState`, `SocketProbeResult` and `probe_unix_socket` are authoritative. No new socket states, retries, error-code enums or protocol errors are introduced.
- Both commands retain concise, normalized operator-facing diagnostics without exposing credentials or unexpected tracebacks.

## 2. Status classification and CLI output

The status handler maps the shared probe result to one line on stdout followed by a newline and the specified exit code. Classified outcomes leave stderr empty. The exact message wording is operator-facing; the 0/1 behavior is the documented automation contract.

| Probe result | Condition under the existing probe | Output (stdout) | Exit |
|---|---|---|---:|
| LIVE | Existing Unix socket accepts a connection and the probe completes | `[ok] daemon running` | 0 |
| MISSING | Socket path absent at inspection or disappears before the connection is opened | `[info] daemon not running` | 1 |
| REFUSED | Connection to an inspected socket raises ConnectionRefusedError | `[fail] daemon socket is stale or refusing connections: <path>` | 1 |
| NOT_SOCKET | lstat identifies a non-socket path, including a regular file, directory or symbolic link | `[fail] daemon socket path is not a Unix socket: <path>` | 1 |
| TIMEOUT | Connection establishment raises TimeoutError, including expiry of the existing connection timeout | `[fail] daemon socket did not respond in time: <path>` | 1 |
| OS_ERROR | Other OSError during inspection or connection (e.g. permission denied) | `[fail] unable to inspect daemon socket: <safe reason>` | 1 |

The missing-socket informational prefix deliberately does **not** imply successful status. A refused connection is evidence of an unavailable listener, not conclusive proof that the path can safely be removed. A timeout or inspection error does not establish that the daemon has stopped. LIVE means an accepting socket at the expected path, not authenticated daemon identity or confirmed business/provider readiness.

The handler reuses the probe's default two-second connection timeout. It does not add a retry, change the existing connection-close behavior, or claim a two-second end-to-end deadline. No probe is performed for a path already classified as missing, not a socket, or failing inspection; the existing probe determines the connection attempt.

## 3. Doctor failure isolation

Remove the Gateway socket result from the doctor report altogether; do not downgrade it to informational, skip it conditionally, or add a placeholder. Remove the obsolete socket-probe injection seam and mapping from doctor.

| Situation | Doctor behavior |
|---|---|
| Missing, malformed or invalid configuration | Preserve existing safe configuration failure and independent directory checks. Skip dependency health probes when no valid resolved configuration is available. |
| Missing/invalid required environment or credential configuration | Preserve existing configuration resolution and error reporting; do not fall through to Gateway socket inspection. |
| Runtime parent, results or logs directory is not writable/creatable | Preserve existing failed directory diagnostic, safe OS reason and independent check aggregation. Directory probe cleanup failures remain failures. |
| open-webSearch absent or both capabilities disabled | Preserve the existing no-HTTP behavior. |
| Valid configuration with enabled open-webSearch | Preserve one applicable credential-free health probe per configured member, existing timeout/body bounds, validation, safe errors and independent member reporting. Any failed dependency probe still fails doctor. |
| Gateway socket missing, accepting, refused, wrong type, timed out or otherwise inaccessible | Do not inspect or report socket state. If the other preflight checks pass, doctor exits 0 regardless of that state. An independently invalid socket **parent directory** remains a filesystem readiness failure. |

The remaining report format, check order and exit aggregation stay unchanged: any FAIL yields 1, otherwise 0. The existing doctor internal-exception handling stays unchanged. No new provider validation, health-check retry, credential verification request, or automatic remediation is in scope.

## 4. Unexpected errors, cancellation and input handling

- A status runner/probe raising an unexpected ordinary Exception (or returning an unsupported state that raises an internal error in the handler) follows the new CLI-local internal-error path: write exactly `[fail] status internal error\n` to stderr and return 1. Do not include the exception text, traceback, a fake classified result, or a daemon protocol ErrorResponse. Map the result before writing stdout so an unexpected probe/classification error produces no normal status line.
- The existing CLI doctor runner's unexpected Exception handling remains `[fail] doctor internal error` on stderr, exit 1.
- Do not catch BaseException or convert asyncio cancellation, KeyboardInterrupt or process termination into a normal socket state. Leave interruption/cleanup behavior to the existing asyncio/probe/CLI mechanisms. No new signal handlers or cancellation retries.
- Preserve argparse behavior: unknown flags, extra arguments or other invalid syntax are usage errors (normally exit 2), not daemon status results. The 0/1 contract concerns a valid status invocation.
- Do not introduce special output-stream recovery; terminal I/O failures follow existing CLI conventions. Successful delivery of output cannot be guaranteed if stdout/stderr themselves fail.

## 5. Safe diagnostics and side effects

- Preserve the old socket-check message wording for classified outcomes. Reuse `normalize_log_reason` unchanged to fold whitespace and truncate path/message text (300-character bound for the OS reason with fallback "OS error"; 1000-character bound for the diagnostic message body). Preserve a single physical output line; the renderer adds its prefix and trailing newline. General secret-pattern redaction and comprehensive filtering of non-whitespace control characters are outside this change. Credential access isolation and the fixed unexpected-error output remain separate requirements below and in section 4.
- The status handler has no permission to delete, replace, chmod or otherwise repair any socket path. Leave stale socket and invalid-path filesystem entries untouched; do not create absent directories. An actual local connection is observable by the listening process, but the existing probe sends no business frame and closes the connection on success.
- Status is independent of config file content and process environment credentials. It must not call doctor, any HTTP client, provider, runtime assembly, daemon factory, business request client or debug logging bootstrap. It must not cause any paid provider operation or mutate in-memory URL state.
- Preserve the existing doctor directory probe's temporary write and cleanup behavior and the existing open-webSearch dependency check; do not describe doctor as strictly filesystem-read-only or universally offline.

## 6. Lifecycle compatibility and failure prevention

| Scenario | Required behavior |
|---|---|
| Healthy configuration, missing or stale Gateway socket | Doctor can succeed; status reports MISSING or REFUSED and exits 1. Only existing start logic may handle stale cleanup. |
| Invalid or deleted config while Gateway still accepts connections | Status exits 0; doctor independently fails configuration readiness. |
| open-webSearch dependency unhealthy while Gateway is running | Doctor retains its health failure; status may still exit 0. |
| Socket path changes during probing | Report the state observed by the existing probe; no extra retries or cleanup. Do not claim an atomic or durable liveness guarantee. |
| Another process already listens at the expected socket | Status reports LIVE under the agreed connect-only contract; no identity verification or protocol ping is added. |
| Start encounters refused socket | Preserve existing device/inode/type recheck and stale unlink policy, including startup failures if identity changed or removal failed. |
| Start encounters live, timed-out, invalid-type or OS-error socket | Preserve existing startup failure classification and messages. |
| Stop with no daemon | Preserve existing informational success; do not adopt status's non-running exit code for stop. |
| Business CLI/MCP request errors | Preserve current error codes, retry/fallback behavior and output contracts. |

No production changes outside the architecture's scope should be introduced to compensate for these diagnostic changes. Update current documentation and affected tests to reflect the removal of the old doctor socket output. Historical designs may continue to describe the historical behavior.

## 7. Acceptance criteria

- All six existing socket states map to the specified output and exit code; unexpected status errors are concise and isolated.
- Status probes independently of config validity and external dependency health. Missing/stale/invalid entries remain unmodified; real live probes send no business bytes.
- Doctor never opens a Gateway socket connection or bases success/failure on Gateway socket state; independent directory and dependency failures still matter.
- Start/stop behavior and the shared probe remain unchanged. Existing diagnostics do not leak secrets or introduce additional protocol/error types.
- Any unrelated regression discovered during implementation must be reported, not silently addressed by expanding this change or weakening assertions.
