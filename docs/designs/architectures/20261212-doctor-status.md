## Architecture: Separate Gateway Configuration Doctor and Daemon Status

Issue: [#40 — Add daemon status command](https://github.com/Dingxingdi/agent-search-gateway/issues/40)

Baseline: v6.0.1 (b14ff0a).

### 1. Scope & Assumptions

#### In Scope

- Restrict `doctor` to pre-start configuration, environment, filesystem readiness and the existing enabled open-webSearch dependency health checks.
- Add a standalone `agent-search-gateway status` command for the Gateway's own local Unix socket.
- Report running, stopped, stale/refused, invalid socket type, timeout and other probe errors. Exit 0 only for a live socket, otherwise 1.
- Reuse the existing socket probe and runtime path resolution; update CLI, documentation and regression/acceptance tests.

#### Todo

- No active application-level ping, process identity verification, PID tracking, provider readiness reporting, automatic repair, service supervision, JSON output or additional CLI flags in this change.
- No changes to startup/shutdown behavior, socket protocol, search/fetch orchestration, runtime assembly, provider integration or MCP behavior.

#### Assumptions

- The Gateway remains a foreground process using the existing local Unix-domain socket.
- Configuration readiness and Gateway daemon liveness are independent. A valid configuration does not imply a running daemon; a live daemon need not have a valid current on-disk configuration.
- The existing open-webSearch HTTP health check concerns a configured dependency, not the Gateway itself. Preserve its existing enabling conditions, validation, bounds and failure semantics.
- A successful socket connection is evidence of an accepting local listener at the expected path, not proof of Gateway identity, business-request readiness, provider health or future availability.
- The user's confirmed contract uses the project's ordinary 0/1 exit codes and read-only status inspection.

---

### 2. Architecture Summary

Keep the CLI as the local command dispatcher. Remove the final Unix socket probe and its status mapping from `doctor.run_doctor`, preserving all its preflight checks and report semantics. Add an independent `status.py` command handler that consumes only the socket path and invokes the existing `socket_probe.probe_unix_socket` once, renders a concise diagnostic, and returns a success/failure exit code. The daemon continues to use the same socket probe for startup collision handling and stale-socket cleanup. Neither the daemon nor the business request protocol needs to change.

---

### 3. Design Decisions

#### Runtime Model

##### Separate preflight and liveness checks

- Description: `doctor` validates TOML, resolved configuration, credential/environment requirements, directory writability/creatability and configured open-webSearch health. Remove `SocketProbe`, the `socket_probe` parameter, socket probe imports, the final probe call and the private `_socket_check` mapping from `doctor.py`. Retain `DoctorCheck`, `DoctorStatus`, `DoctorReport`, existing rendering, and aggregation.
- Rationale: Configuration can be checked before the Gateway starts, and its results must not depend on the Gateway listener's runtime state. The runtime directory checks still matter for startup.
- Trade-offs: Users who relied on doctor reporting the Gateway socket must now invoke status separately. A stale socket or an occupied socket path alone does not cause doctor failure; startup may still refuse an incompatible path. Existing diagnostics should be explicitly documented as changing scope.
- Rejected Alternatives:
  - Add status while retaining the doctor socket probe: duplicates responsibility and makes doctor depend on Gateway liveness.
  - Remove all filesystem checks from doctor: would lose important pre-start readiness diagnostics.

##### Independent lightweight local handler

- Description: Register a no-argument `status` subcommand in `cli.build_parser`. Handle it in `cli.run_command` before business request construction. The handler in `status.py` accepts only `paths.socket_file`, a text output stream and an injectable socket probe; it neither resolves config nor initializes Runtime, providers, or daemon. It returns an integer exit code directly.
- Rationale: The existing socket probe exposes all required states. A single-purpose module isolates status policy from doctor report types and the business protocol. Passing only a path makes the intended dependency boundary explicit.
- Trade-offs: One small new module and CLI dispatch branch are necessary; no general diagnostic framework or shared report hierarchy is warranted. CLI module import behavior is unchanged; lightweight here means no configuration parsing, runtime initialization or provider calls during status execution.
- Rejected Alternatives:
  - Call doctor and filter its output: still performs unrelated checks, including conditional HTTP health calls.
  - Send a new request through the daemon protocol: requires server changes and compatibility handling for older running daemons without improving the agreed socket-liveness contract.

#### Interface / Protocol

##### Preserve diagnostics, adopt liveness exit semantics

- Description: Render exactly one classified status line for a normal probe result, using the former doctor socket wording and prefixes. Only LIVE exits 0; MISSING exits 1 even though its line is informational. Other probe failures exit 1. Expected classified outcomes are printed to stdout, as with doctor diagnostic reports; unexpected exceptions are handled by the CLI with a fixed concise stderr message and exit 1. Normal `doctor` exit semantics remain unchanged (1 for any FAIL, otherwise 0).
- Rationale: Retains familiar human-facing diagnostics while allowing scripts to use status as a liveness predicate. The exit code—not the prefix or message—is the automation contract.
- Trade-offs: Non-running and probe failure are not distinguishable by exit code alone; this is deliberate under the agreed 0/1 scheme. Output wording is operator-facing and may evolve as documented.
- Rejected Alternatives:
  - Exit 0 for an absent socket: prevents the command from serving as a simple running predicate.
  - Introduce separate codes per failure: unnecessary additional interface complexity.

#### State Management / Storage

##### Reuse the socket probe without owning runtime state

- Description: Call `probe_unix_socket(socket_file)` once with the existing default connection timeout. Keep its existing lstat, Unix-socket type validation, connection, close, and classification behavior. Status does not inspect PID files, create directories, send business frames, unlink paths, start/stop processes, persist results or retry. `ForegroundDaemon._prepare_socket_path` remains the sole owner of its existing startup collision and stale-socket recovery policy.
- Rationale: One existing probe provides a common interpretation of socket state for startup and status, without granting status lifecycle ownership.
- Trade-offs: Results are a point-in-time snapshot; the process/socket may change immediately after probing. An unrelated listener on the expected Unix socket can look live. A connect-only probe is intentionally not a protocol health check. The existing timeout bounds connection establishment; this design does not introduce a separate end-to-end deadline.
- Rejected Alternatives:
  - Check only whether the socket file exists: would incorrectly report stale sockets as live.
  - Automatically delete refused socket paths: mutates state and races with startup; existing startup logic already handles cleanup and identity checks.

#### Provider Integration

##### Preserve external dependency checks

- Description: Keep the conditional existing open-webSearch credential-free GET /health checks in doctor; do not move them into status or introduce new provider checks. Keep current config-resolution and health-response validation unchanged.
- Rationale: These checks belong to pre-start dependency readiness, distinct from Gateway liveness.
- Trade-offs: Doctor is not strictly offline for enabled open-webSearch; cloud credential validity, quota and business readiness are not established. Status remains local even when open-webSearch is enabled or down.
- Rejected Alternatives:
  - Move open-webSearch health into status: mixes external dependency health with Gateway liveness.
  - Remove the existing health check: contradicts the confirmed dependency-check boundary.

#### Security / Observability

##### Keep inspection non-mutating and diagnostics safe

- Description: Preserve the existing socket type check, do not follow a non-socket path as a socket, send no business frames, reuse diagnostic normalization for path/reason text, and emit no raw unexpected exception traceback. Do not inspect provider secrets, daemon memory or external endpoints from status. Doctor retains its existing safe reporting and temporary directory probe cleanup.
- Rationale: Status needs only a local connection probe; no credentials or side effects are needed. Normalization preserves single-line operator diagnostics.
- Trade-offs: Fixed error wording is less detailed for unexpected failures but prevents arbitrary exception content from reaching the console. A local connection may be observed by the daemon as an empty connection.

#### Future Migration

##### Document the scope change explicitly

- Description: Update README usage (doctor before start, status in another terminal), command lists and diagnostic explanations, and `docs/public-interface.md` with the new command/exit contract and the removal of the doctor socket status line. Preserve historical design documents. Move socket-specific tests from doctor to status and update existing doctor/CLI/acceptance/documentation tests affected by the scope change.
- Rationale: The old doctor behavior was documented; users and tests need an explicit migration path rather than an implicit output change.
- Trade-offs: This is an intentional user-visible change to doctor and a new CLI command. No compatibility alias or deprecated doctor flag is needed for the agreed scope.

---

### 4. Component Catalog

| Component | Purpose | Key Responsibilities | Public Interfaces | Dependencies | Owns State? | Data-Flow Role |
|---|---|---|---|---|---|---|
| `cli.py` | Command boundary | Parse status, dispatch locally, handle unexpected exceptions | Public CLI; internal `build_parser`, `run_command` | argparse, RuntimePaths, doctor, status, existing daemon/client | No | Dispatcher |
| `doctor.py` | Preflight diagnostic | Resolve config, check directories and applicable open-webSearch health; aggregate and render | Internal `run_doctor`, `render_doctor`, `DoctorReport` | config, registries, paths, existing health client | No persistent state | Validator / renderer |
| `status.py` (new) | Gateway liveness diagnostic | Invoke socket probe, map state to one line and exit code | Internal `run_status(socket_file, *, stdout, socket_probe=...)` | pathlib, typing, socket_probe, diagnostic normalization | No | Probe coordinator / renderer |
| `socket_probe.py` (unchanged) | Low-level socket inspection | lstat, type check, timed connect, close, classify | Internal `probe_unix_socket`, `SocketProbeResult`, `SocketState` | asyncio, stat, pathlib | No | Local adapter |
| `paths.py` (unchanged) | Runtime paths | Resolve configured filesystem locations from home | Internal `RuntimePaths.default/from_home` | pathlib | Immutable path values | Source |
| `daemon.py` (unchanged) | Foreground process lifecycle | Existing startup/shutdown and safe stale-socket recovery | Existing `ForegroundDaemon.start` and shutdown protocol | Existing runtime and shared socket probe | Yes; daemon-owned runtime/socket | Lifecycle coordinator |

Status must not import doctor or daemon. Doctor must not invoke the Gateway socket probe. Both CLI commands terminate before the existing business request client path.

---

### 5. Data Flow

#### 5.1 `agent-search-gateway doctor`

```text
CLI parse doctor -> RuntimePaths.default -> run_command
try:
    doctor.run_doctor(paths, environ):
        configuration_checks = load/resolve config and collect safe checks
        if config invalid:
            retain failure and skip external dependency health checks
        check socket parent, result and log directories (even on config failure)
        for each resolved enabled open-webSearch credential:
            execute existing bounded health check
            append success or failure
        return DoctorReport(checks)  # no Gateway socket probe
except unexpected Exception:
    CLI writes "[fail] doctor internal error" to stderr
    return 1
CLI render_doctor(report, stdout)
return 1 if any FAIL else 0
```

#### 5.2 `agent-search-gateway status`

```text
CLI parse status -> RuntimePaths.default -> run_command
try:
    status.run_status(paths.socket_file, stdout):
        result = await socket_probe.probe_unix_socket(socket_file)
        if LIVE:       line = "[ok] daemon running"; exit_code = 0
        elif MISSING:  line = "[info] daemon not running"; exit_code = 1
        elif REFUSED:  line = "[fail] daemon socket is stale or refusing connections: <path>"; exit_code = 1
        elif TIMEOUT:  line = "[fail] daemon socket did not respond in time: <path>"; exit_code = 1
        elif NOT_SOCKET:
                       line = "[fail] daemon socket path is not a Unix socket: <path>"; exit_code = 1
        elif OS_ERROR: line = "[fail] unable to inspect daemon socket: <safe reason>"; exit_code = 1
        else:          raise internal error
        write normalized single line to stdout
        return exit_code
except unexpected Exception:
    CLI writes "[fail] status internal error" to stderr
    return 1
```

No daemon request envelope or configuration read occurs along this path. Cancellation is not converted into a classified socket state by the status handler.

#### 5.3 `start` / `stop` (unchanged boundary)

```text
CLI start -> ForegroundDaemon.start
    existing startup path preparation invokes the shared socket probe
    MISSING: proceed
    LIVE / TIMEOUT / NOT_SOCKET / OS_ERROR: existing startup failure
    REFUSED: existing identity recheck and stale-socket removal
             if identity changed or removal failed: existing startup failure
    assemble runtime and bind/listen as before

CLI stop -> existing ShutdownRequest through the existing protocol
    absent daemon: existing informational success
    otherwise: existing shutdown response/error handling
```

The new status handler is not used by start or stop. Doctor is not a mandatory gate automatically executed by start.

---

### 6. Interfaces & Contracts

#### Public CLI contract

| Command | Meaning | Success (0) | Failure (1) |
|---|---|---|---|
| `agent-search-gateway doctor` | Configuration and dependency readiness | No failed preflight check | Any failed preflight check or unexpected internal error |
| `agent-search-gateway status` | Gateway socket liveness | LIVE | MISSING, REFUSED, NOT_SOCKET, TIMEOUT, OS_ERROR or unexpected internal error |

No new flags; no provider selection for status. Existing argparse usage-error behavior remains unchanged (including exit 2 for invalid CLI syntax). The status command's 0/1 contract applies to valid invocations. Status diagnostics use stdout for classified states and stderr for unexpected internal errors. Documentation should recommend checking exit codes instead of parsing human-readable text.

#### Internal interfaces

- `async run_doctor(paths: RuntimePaths, *, environ: Mapping[str, str], directory_probe: DirectoryProbe = ...) -> DoctorReport`: remove the obsolete socket probe argument; retain existing config/filesystem/dependency behavior.
- `async run_status(socket_file: Path, *, stdout: TextIO, socket_probe: Callable[[Path], Awaitable[SocketProbeResult]] = probe_unix_socket) -> int`: call the existing probe exactly once and render its classified state. No shared report dataclass is needed. The CLI may inject a status runner for isolated dispatch tests, consistent with its existing doctor runner seam.
- `SocketProbeResult(state, identity, reason)`: unchanged; status uses state and safe reason, never mutates or unlinks based on identity. The shared probe, enum and default timeout stay unchanged.

#### Compatibility boundaries

- Gateway socket location remains `~/.cache/agent-search-gateway-cli/daemon.sock`.
- No change to request/response models, socket wire protocol, result files, configuration schema or daemon-owned state.
- Existing consumers of doctor must migrate Gateway runtime checks to status; the remaining doctor check order and exit aggregation are preserved.
- The internal removed doctor injection seam is not a new public interface. Update all repository tests and references using it.
