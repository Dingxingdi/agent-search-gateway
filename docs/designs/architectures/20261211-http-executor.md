# Architecture: HTTP Executor Naming Refactor (Issue #28)

## 1. Scope & Assumptions

### In Scope

- Resolve [Issue #28](https://github.com/Dingxingdi/agent-search-gateway/issues/28) and the deferred naming work in `docs/designs/architectures/20260822-multi-web-providers.md`.
- Rename the shared concrete class `HttpJsonExecutor` to `HttpExecutor` in the existing `providers/http.py` module. Migrate every executable import, construction, annotation, type check and string-based patch target referring to the old class in one change.
- Keep `request_json()`, `request_text()`, `_request_response()`, constructor parameters, return types, callbacks and behavior exactly as they are.
- Update affected tests and any current documentation actually referencing the old symbol. Preserve historical designs and plans as historical records.

### Todo / Out of Scope

- No new generic `request()` API, response-mode enum, additional response format, transport abstraction, alias, deprecation layer, dependency, file move or provider capability.
- No changes to adapter implementations, requester protocols, credential-pool selection, scheduling, rate limits, retry/timeout semantics, diagnostics, logging, caches, configuration, CLI, MCP or socket contracts.
- No unrelated cleanup. Any future change to transport behavior must be justified independently.

### Assumptions

- Baseline: local `main` at `634c16c` (v5.1.0); the implementation must re-evaluate the reference inventory if the task branch advances.
- The shared implementation is already generalized: both public request methods call the same private HTTP execution boundary. The JSON method also supports an optional custom response decoder.
- The documented compatibility policy does not promise a stable Python SDK (`docs/public-interface.md`). The user approved a direct rename without a compatibility alias. The only intentional externally inspectable Python-level change is the internal class identifier (including its import name and name-based introspection).
- No new user-facing feature or migration step is required.

## 2. Architecture Summary

Keep the existing runtime composition and transport boundary unchanged. `Runtime` constructs an HTTP executor for each credential using the existing `_HTTPAssembly.build_pool()` path, passes it to Web, Academic, OA and LLM adapters, and retains existing resource ownership. The concrete class becomes `HttpExecutor`. Adapters still select `request_json()` or `request_text()` through their existing contracts; both delegate to `_request_response()`, which coordinates the existing HTTP client, rate permits, retry/status handling and observability. The rename is a source-level migration, not a new transport or change to the request path.

## 3. Design Decisions

### Interface / Protocol

#### Rename the concrete class only

- Description: Define `class HttpExecutor` in the same module and replace references to the old concrete class. Do not create an alias for the old name. Keep all method signatures and bodies intact.
- Rationale: `HttpExecutor` describes the existing JSON, custom-decoded and text capabilities without implying a specific response encoding. A single canonical name resolves the issue without redundant interfaces.
- Trade-offs: Internal Python clients that import the old name must update their imports; many existing tests need mechanical reference updates. This is accepted because Python imports are not the project's stable public SDK.
- Rejected alternatives:
  - Keep an old-name alias: reduces immediate import edits but preserves ambiguous naming and duplicate supported symbols.
  - Add a unified `request(response_mode=...)` interface: changes contracts and test doubles without adding a needed capability.

#### Preserve narrow requester protocols

- Description: Keep `JsonRequester`, `TextRequester` and `HttpRequester` unchanged, including their signatures and location. Do not replace narrow protocol annotations with concrete executor annotations.
- Rationale: Existing adapters and structural test doubles already depend only on the capability they require.
- Trade-offs: The separate method signatures remain as they are, including differences in optional arguments; aligning them would be a separate API change.
- Rejected alternative: consolidate the protocols or rename the JSON-only and text-only recording executors; neither is necessary to rename the concrete implementation.

### Runtime Model / Provider Integration

#### Maintain existing construction and ownership

- Description: Update the import, construction, Callable annotations and casts in `runtime.py`, plus the concrete annotation/import in `providers/llm/common.py`. Leave credential-specific clients, rate gates, resources and provider factories unchanged.
- Rationale: Central assembly already serves Web, Academic, OA and LLM providers. It is the existing composition root, not a reason to add another factory or dependency.
- Trade-offs: All existing composition and client-lifecycle behavior is retained; no independent improvement to those components is attempted.
- Rejected alternative: move the executor into a new transport package or split it into JSON/Text implementations; would add module churn or risk duplicating shared policies.

### Concurrency / Scheduling, Security, Observability, State and Storage

#### Preserve all behavior

- Description: Keep the existing transport method bodies and dependencies unchanged, including rate-permit acquisition, retry scheduling, Retry-After handling, timeouts, cancellation, bounded response reads, diagnostics, redaction, body-preview policy and logging. No configuration, persistence, scheduling or state migrations.
- Rationale: The name mismatch is independent of these mechanisms. Avoiding changes to them is the strongest regression-control measure.
- Trade-offs: This refactor cannot fix unrelated defects or add features.
- Rejected alternative: use this rename as an opportunity to redesign transport or normalize JSON/text error behavior; such changes are not required by the issue and would expand the risk surface.

### Future Migration / Documentation

#### Migrate executable references atomically

- Description: Change the declaration and references together, including runtime/test monkeypatch strings, type checks and any references in current maintained documentation. Historical specs/plans are left intact; this spec records the old-to-new naming decision. Do not alter test assertions except where their target name must change.
- Rationale: Avoid mixed naming and ensure tests exercise the actual renamed implementation rather than a compatibility path.
- Trade-offs: The expected diff spans many tests despite the very small semantic change. Historical documents still contain the name that was correct when written.
- Rejected alternative: phased migration with aliases or rewriting historical records; neither is required for an atomic internal change.

#### Expected change inventory

All paths relative to the repository root:

| Production file | Required change |
|---|---|
| `src/agent_search_gateway/providers/http.py` | Class declaration only |
| `src/agent_search_gateway/runtime.py` | Import, constructor call, annotations and casts |
| `src/agent_search_gateway/providers/llm/common.py` | Import and executor annotation |

Baseline search found 12 matching production-code lines in these three files and 59 affected test/support files:

| Test area | Files |
|---|---:|
| `tests/providers/` | 32 |
| `tests/runtime/` | 7 |
| `tests/integration/` | 5 |
| `tests/acceptance/` | 3 |
| `tests/support/` | 3 |
| `tests/scheduler/` | 3 |
| `tests/observability/` | 2 |
| `tests/orchestrators/` | 2 |
| `tests/academic/` | 1 |
| `tests/mcp/` | 1 |

All executable changes are name substitutions, not rewrites. The existing `RecordingJsonExecutor`, `RecordingTextExecutor`, and `RecordingHttpExecutor` remain unchanged. No production file is added, removed or moved. The inventory is descriptive of the baseline, not a requirement to touch files lacking an actual reference. Current README, public-interface, provider-rate-limits, maintainer and site source documentation contain no old-class references in the baseline inspection, so no mechanical rewrite of those documents is required. The three new design specifications document this change.

## 4. Component Catalog

| Component | Purpose | Key Responsibilities | Public Interfaces | Dependencies | Owns State? | Data-Flow Role |
|---|---|---|---|---|---|---|
| `Runtime` / `_HTTPAssembly` | Compose provider resources | Build credential-specific clients, gates, executors, adapters and pools | Existing runtime assembly methods (internal) | Provider config/registry, credential pool, HTTP client factory, executor | Existing resource ownership | Coordinator |
| `JsonRequester` / `TextRequester` / `HttpRequester` | Narrow structural contracts | Expose existing JSON/text capabilities | Existing protocol methods | Existing request/response callback types | No | Interface boundary |
| Web / Academic / OA / LLM adapters | Provider-specific protocol translation | Request construction, response mapping and provider diagnostics | Existing adapter interfaces | Existing requesters/executor | Existing adapter state | Transformer |
| `HttpExecutor` (formerly `HttpJsonExecutor`) | Shared HTTP execution boundary | Rate permits, requests, retries, timeout, status and response processing, safe events | Existing constructor, `request_json()`, `request_text()`, `input_preview_projector()` | `httpx.AsyncClient`, retry policy, RateGate, observability | Existing injected client, policy, gate, logger and timing functions | Transport coordinator |
| `httpx.AsyncClient` | Physical HTTP I/O | Send requests and return responses | Existing HTTP client interface | Existing transport configuration | Existing client/connection state | I/O boundary |
| Existing orchestrators / pools | Dispatch work and handle outcomes | Existing provider/credential selection, fallback, result processing | Existing search/fetch/LLM contracts | Existing adapters and scheduling | Existing state | Coordinator |

Adapters must not gain new knowledge of executor internals. The executor must not gain new provider-specific business logic.

## 5. Data Flow

There are no new user entry points. The following describes the unchanged shared transport seams reached through existing Search, Fetch, Academic/OA and LLM paths. Error mapping and exact callback ordering remain defined by the existing implementation; pseudocode summarizes it rather than introducing a replacement algorithm.

### 5.1 Runtime construction

```text
Runtime existing startup:
    _HTTPAssembly.build_pool(namespace, provider, create_adapter):
        for credential in provider.credentials:
            create/register existing AsyncClient
            create existing capacity and rate gates
            executor = HttpExecutor(client, retry, provider_name=..., rate_gate=..., ...)
            adapter = create_adapter(credential, executor)
            add existing CredentialMember(adapter, capacity, rate)
        if no members:
            raise existing ConfigFailure
        return existing CredentialPool and first adapter
    on construction failure or cancellation:
        retain existing Runtime cleanup and failure propagation
```

### 5.2 JSON and custom-decoded response

```text
Existing orchestrator / credential pool selects adapter
    adapter prepares provider request
    adapter or existing LLM client calls HttpExecutor.request_json(...)
        _request_response(...):
            execute existing retry policy and acquire rate permit per physical attempt
            send with existing timeout, headers, body and optional response byte cap
            if provider inspector reports a failure:
                follow existing provider failure / retry classification
            if HTTP or transport/timeout failure:
                follow existing status / transport retry classification and terminal mapping
            if cancelled:
                propagate cancellation with existing cleanup
            return existing successful response and diagnostics context
        decode with response.json() or supplied response_decoder
        if decode or decoder-declared execution failure:
            preserve existing ProtocolFailure / ExecutionFailure and safe diagnostics
        else:
            return decoded value
    adapter maps result or propagates existing failure
    existing pool / orchestrator processes success or fallback as before
```

### 5.3 Text response

```text
Existing Web / Academic path selects text-capable adapter
    adapter prepares provider request
    adapter calls HttpExecutor.request_text(...)
        create existing text diagnostic callback
        _request_response(...):
            use same existing shared transport/retry/rate/timeout/status path
            if terminal failure or cancellation:
                propagate existing outcome
            else:
                return successful response
        return response.text
    adapter maps text, HTML or XML as appropriate
    existing pool / orchestrator processes success, rejection or fallback as before
```

## 6. Interfaces & Contracts

### Internal symbol migration

```python
# Before:
from agent_search_gateway.providers.http import HttpJsonExecutor
# After:
from agent_search_gateway.providers.http import HttpExecutor
```

Same module, no alias. All constructor and method parameters, defaults, keyword-only constraints, return types, failure types and callback semantics are preserved exactly. In particular:

| Contract | Change |
|---|---|
| Concrete internal class name | `HttpJsonExecutor` → `HttpExecutor` |
| `request_json(...)` | Existing signature and object result unchanged |
| `request_text(...)` | Existing signature and string result unchanged |
| `input_preview_projector()` | Existing signature and behavior unchanged |
| `_request_response(...)` | Existing private signature, tuple result and semantics unchanged |
| Requester Protocols and recording fakes | Unchanged |
| Runtime/Provider ownership, public CLI/MCP/config/results | Unchanged |
| Error classes, codes and messages, event names and fields | Unchanged |

### Acceptance boundary

The production diff must be explainable solely by the new class name and corresponding references. Executable code and test/support code must contain no remaining old symbol references. Historical documentation and the new specs may intentionally mention the old name. Existing type checking, lint, unit and integration/acceptance regression coverage must continue to pass; separate error-handling and testing specifications define the detailed verification. No new Python public SDK contract is introduced.
