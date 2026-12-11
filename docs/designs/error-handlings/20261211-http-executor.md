# Error Handling: HTTP Executor Naming Refactor (Issue #28)

## 1. Scope and invariants

This design accompanies [the architecture specification](../architectures/20261211-http-executor.md). The change is a direct internal class rename from `HttpJsonExecutor` to `HttpExecutor`, not a change to error handling. The existing `providers/http.py` method bodies, error classes, retry policy, loggers, callbacks and resource cleanup are the authoritative behavior. The table below records invariants to verify, not a replacement policy.

No new exceptions, error codes, retry branches, fallback rules or user-visible error messages are introduced.

## 2. Existing failure classification to preserve

| Situation | Existing handling (unchanged) | Required regression invariant |
|---|---|---|
| Rate permit wait exceeds budget | `_wait_for_rate()` raises `ExecutionFailure` with the existing namespace-specific code and reason `rate_limit_wait_timeout` | No HTTP send for the denied attempt; retain current budget, event and error propagation |
| HTTP 408, 429 or status >= 500 | `_RetryableStatus` within the shared retry budget; valid `Retry-After` overrides backoff | Same attempt count, delay selection, physical rate permits and terminal `HttpStatusFailure` |
| Other non-2xx HTTP status (including 3xx) | Existing status rejection after the shared retry operation, unless an existing provider inspector classifies the response differently | Same terminal status, diagnostics and lack of ordinary status-based retry |
| HTTPX timeout or transport exception | Existing retry policy; exhaustion maps to `ExecutionFailure(ALL_PROVIDERS_FAILED, ... HTTP transport failure)` | Same timeout configuration, cause, attempt count and transport classification |
| Provider inspector declares a failure | Existing `ProviderResponseFailure` and its `retryable` flag determine retry; terminal failure preserves provider code, message, reason and safe diagnostics | Preserve inspector precedence, existing delay jitter and diagnostics; do not infer failure from new rules |
| Invalid JSON or custom decoder raises ValueError | `ProtocolFailure(PROTOCOL_ERROR, ... response was not valid JSON)` outside the retry loop | No new retry for decoding failure; preserve cause and failure event |
| Custom decoder raises ExecutionFailure | Existing decoder-specific diagnostic merge and propagation | Same exception semantics and safe fields; do not translate a provider protocol error into a transport retry |
| Bounded successful response exceeds byte cap or has unsupported encoding | Existing `ProtocolFailure`; response stream is closed using the remaining attempt budget | Same bounds, deadline, no extra retry and cleanup behavior |
| Bounded response deadline expires | Existing conversion to HTTPX `ReadTimeout` and shared retry classification | Same timing scope, cleanup and terminal mapping |
| Invalid transport invocation (e.g. invalid byte cap, mutually exclusive body arguments, response hooks incompatible with bounded read) | Existing validation errors | Preserve exact validation and ordering; no extra catch or coercion |
| Successful text, including empty or whitespace-only text | Existing string return and text diagnostics; the adapter retains responsibility for semantic acceptance | Do not add JSON parsing, a rejection rule or a retry at the transport boundary |
| Cancellation | Existing cancellation propagation and cleanup | Do not suppress cancellation, turn it into provider failure or initiate new retries |
| Diagnostics extraction / body preview failure | Existing best-effort diagnostics and preview suppression boundaries | No additional logging, exposure of upstream bodies or behavioral changes |

Provider-specific inspector precedence and bounded-response exceptions to inspector invocation remain as currently implemented. Retry, decoding and cleanup ordering are intentionally not normalized between request modes.

## 3. Observability and security

Keep the same module and logger construction, event names, log levels, safe fields, endpoint sanitization and timing calculations. Preserve `http_attempt_started`, `http_attempt_completed`, `http_retrying`, `http_failed`, `provider_response_diagnostic`, and rate-limit events, along with existing request/response body-preview handling. Existing credential redaction, diagnostic filtering, preview truncation and incomplete-body behavior must not change.

Only the concrete Python class identifier changes. A Python traceback, annotation representation or class introspection may naturally show the new name. This is not a new public error contract.

## 4. Integration behavior

- Web, Academic, OA and LLM adapter exceptions continue through their existing credential-pool and orchestrator paths. Credential failover, provider fallback, partial-success handling, final error mapping and result/cache behavior remain unchanged.
- Runtime retains its existing client ownership and cleanup. The executor constructor, `aclose()` and all other methods are unchanged.
- Do not introduce a compatibility alias or an import-time fallback for the old class. Python code importing the obsolete internal symbol must update its import; the public CLI, MCP, configuration and output contracts do not change.

## 5. Refactor-specific failure prevention and acceptance

| Refactor risk | Prevention / verification |
|---|---|
| Old import, annotation or construction left behind | Migrate all executable references atomically; search source and tests for the old identifier and require zero remaining matches |
| Stale string-based monkeypatch target | Update targets together with imports; run runtime, acceptance and MCP tests exercising patched assembly |
| Accidental behavioral edits during replacement | Review the production diff against the implementation base; reversing the class-name replacement must reproduce the original production content |
| Accidental changes to test expectations or fixtures | Restrict test/support changes to corresponding references and run existing regressions; retain all assertions and mocks except necessary renamed symbols |
| New-name collision | Verify there are no conflicting declarations or references in the implementation base; baseline inspection found none |
| Regression in HTTP failure, redaction or cleanup | Run existing real-executor tests with mocked transport and integration/acceptance coverage as specified by the testing design |

Any unrelated failing test must be reported and distinguished from a regression introduced by the rename. Do not weaken tests or expand the production change to fix unrelated issues without a separate decision.

Historical design documents and the new specifications can intentionally reference the old name; they are not runtime dependencies. The implementation must not claim behavioral equivalence until verification has been performed.
