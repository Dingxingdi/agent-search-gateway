# Testing: LLM Protocol Adapters (Issue #8)

- Issue: https://github.com/Dingxingdi/agent-search-gateway/issues/8
- Baseline: v4.0.0 / 909a797.
- Date: 2026-12-05.
- Architecture: ../architectures/20261205-llm-protocol-adapters.md.
- Error handling: ../error-handlings/20261205-llm-protocol-adapters.md.
- Status: testing design for user review. This document specifies implementation acceptance, not completed test results.

## 1. Goals and strategy

- Prove native wire-level interoperability for OpenAI Responses, Anthropic Messages and Gemini Interactions through the existing LLM text/JSON and prepared execution contracts; preserve the existing OpenAI Chat behavior.
- Prove correct protocol selection, configuration validation and native invocation options without changing the configuration shape.
- Demonstrate actual Runtime, PooledLLMClient, CredentialPool, HttpJsonExecutor and FetchLLMScheduler integration across protocols, including request fitting, shared quota, retries, cancellation and fallback.
- Verify all four Fetch stages and both Search modes preserve the existing business contracts, state transitions, error mapping and result formats.
- Verify existing secret handling with the new native authentication headers. No new provider-specific scheduler or retry behavior.

Use pytest, pytest-asyncio, httpx.MockTransport, synthetic configuration/environment mappings, existing logging helpers, ManualClock or controlled sleeps, and existing temporary RuntimePaths/daemon/socket acceptance harnesses. Keep default tests offline, deterministic and isolated from the user's actual configuration, running daemon, credentials and provider accounts. Prefer parameterized tests or small reusable test helpers for shared behavior; each protocol must have independent expected request/response fixtures derived from its documented wire format. Do not use the production encoder/extractor itself to generate its expected results. No third-party SDK/test framework or new network dependency.

## 2. Test placement

| Layer | Expected file(s) | Responsibility |
|---|---|---|
| Native adapter contracts | Add tests/providers/llm/test_openai_responses.py, test_anthropic_messages.py, test_gemini_interactions.py | Exact wire mapping, extraction, local validation, failure, retry and byte fitting |
| Chat regression / common execution | Existing tests/providers/llm/test_openai_chat.py, extend only as needed | Preserve original public constructor, payload bytes, errors and observability; common behavior is exercised through concrete adapters |
| Configuration | tests/unit/test_config_llm.py | Supported pairs, required/owned/mode fields, every invocation context, compatibility |
| Runtime / credential integration | tests/runtime/test_runtime_assembly.py; existing pooled/resource tests | Correct factory, one client per credential, shared alias pool, cleanup |
| Fetch acceptance / Search integration | tests/acceptance/test_llm_provider_failover.py, existing Search harnesses | Cross-protocol execution and real fallback, stages, Search modes, public errors |
| Documentation / Doctor | tests/docs/test_documented_config.py and existing tests/doctor/ as necessary | Commented examples, local config rejection, no new probes |
| Observability / scheduling regression | Existing tests/observability/, tests/scheduler/, tests/runtime/, tests/orchestrators/ | Retain full prior regression coverage; focused additions only if needed |

File names are expected placement, not an instruction to duplicate test fixtures or rewrite unrelated existing tests. Extend current tests when useful. Do not remove unrelated assertions, reduce coverage, weaken existing Chat expectations or add skips to mask failures. Do not refactor production scheduling merely to facilitate tests.

## 3. Configuration / Runtime / Doctor

### 3.1 Positive configuration matrix

Parameterize all four protocol/endpoint pairs: openai/chat_completions, openai/responses, anthropic/messages, gemini/interactions. Build valid aliases with synthetic credentials and arbitrary model names, including base URLs for compatible proxies. Assert:

- Both pair fields remain required and selected exactly; alias and model names do not determine protocol.
- Search, public Fetch and each stage-specific Fetch invocation accept the appropriate native options. Anthropic uses explicit positive max_tokens; other protocols accept omitted extra_body.
- Existing invocation ordering, duplicate Search entries, Fetch identity/deduplication, stage shadowing, provider_strategy, credential_strategy, per-credential rates/concurrency and use_proxy are unchanged. Native extra_body is invocation-local and copied with existing semantics; no cross-invocation inheritance or mutation.
- Responses and Interactions accept omitted store or literal false; all new protocols accept explicit false stream; Responses/Interactions accept explicit false background. Native options such as supported tools, generation parameters and output controls survive resolution unchanged.
- An unreferenced native alias with missing credential environment values does not become active or force credential resolution; preserve existing unreferenced-alias checks.
- Legacy valid Chat config resolves identically; existing invalid legacy configuration checks remain in place.

### 3.2 Negative matrix

Use ConfigFailure with CONFIG_ERROR. Assert safe path/index and the relevant invalid field, not exact full message wording. Exercise each native validation rule both through resolved configuration and through direct adapter preflight with the corresponding existing ExecutionFailure boundary.

| Case | Required cases and assertion |
|---|---|
| Protocol and endpoint | Unsupported protocol, mismatched known pair, missing/empty/wrong-type pair field; reject rather than falling back to Chat |
| Invocation/credential | Unknown alias, missing/blank model, extra_body not a mapping, invalid/missing referenced credential; preserve existing errors |
| Anthropic max_tokens | Missing, null (programmatic config), zero, negative, bool, float, string; reject without coercion/default; positive int accepted |
| Native owned keys | Responses model/input/instructions; Messages model/messages/system; Interactions model/input/system_instruction, including duplicate-value and null cases |
| Stateless mode | Responses/Interactions store true, numeric false-equivalent, string and null; reject; omitted/false remains valid |
| Execution mode | Each new protocol stream true or non-bool; Responses/Interactions background true or non-bool; reject |
| Stateful/agent inputs | Responses conversation, previous_response_id, background_options; Interactions previous_interaction_id, continuation_token, agent; reject presence, including null |
| Direct preflight | Alias mismatch, unsupported role sequence, invalid text values and native fields; no send or retry |
| Chat compatibility | Existing model/messages collision remains the existing preflight error, not a newly introduced startup rejection |

Cover invalid native options at each of the six config locations: Search, public Fetch and all four stage-specific Fetch pools. Include a public candidate shadowed in one stage to prove startup does not ignore its invalid parameters. Avoid taking the complete Cartesian product of every malformed value and all locations: use a full rule matrix plus a representative invalid native invocation at each location. Validation must not include native option values or credential values in the exception/log.

### 3.3 Actual runtime assembly

Use the current injected HTTP-client factory with MockTransport; no replacement of the adapter factory or pooled clients for the core integration tests.

- For all four pairs, resolve a mixed config, construct Runtime, call each actual pooled alias client and assert the observed endpoint, header names/authentication scheme and native payload identify the selected protocol. Use the same model string across protocols to prove dispatch depends on the pair rather than model name.
- Include two credentials for one native alias, with different base URLs and synthetic credentials, referenced by multiple models and both Search/Fetch. Verify one physical adapter/executor per credential, one pool per alias, correct sharing of rate/capacity resources and correct credential selection; no new global limit.
- Assert no coupling to the Chat implementation is required to prepare or execute a native call; public methods remain callable through the existing structural contracts. Exercise both complete_text/complete_json and explicit prepared variants through the pool.
- Unsupported protocol pair in a manually assembled resolved config fails via existing ConfigFailure/cleanup path, including after an earlier valid resource was created. Verify created HTTP resources close according to existing lifecycle guarantees, and no partially initialized Runtime becomes available.
- Preserve existing proxy/TLS, timeout, close/partial-failure, credential selection and runtime resource tests.

### 3.4 Doctor and docs

Use the existing Doctor configuration harness and no-network guards. Valid mixed configuration is accepted locally; invalid native configuration fails via the same config resolver and safe diagnostics. Doctor does not make an LLM request or check remote model entitlement, balance or credentials.

Keep the active configuration in config.example.toml valid with its existing required environment references. New alias/invocation examples are commented, not activated. Validate documented examples using synthetic environment mappings, including the four protocol pairs, correct base URLs, explicit Anthropic max_tokens and native Search tools. Verify no automatic search or JSON-output options appear in requests merely because a documented example contains them.

## 4. Native adapter contract matrix

### 4.1 Exact outgoing HTTP

Each native test must inspect requests recorded by MockTransport. Use arbitrary alias/model names, a base URL with and without trailing slash, a non-ASCII and escaped text fixture, native extra_body including nested structures, and the current stage prompt builders.

| Protocol | Required wire assertions |
|---|---|
| Chat regression | POST /v1/chat/completions; original Bearer scheme, model/messages/extra_body and exact existing serialization |
| Responses | POST /v1/responses; Bearer scheme; model, optional instructions, input, store=false, native extra_body |
| Messages | POST /v1/messages; x-api-key and anthropic-version fixed to the approved version; model, optional system, user messages, explicit max_tokens and native extra_body |
| Interactions | POST /v1beta/interactions; x-goog-api-key and Api-Revision fixed to the approved revision; model, optional system_instruction, input, store=false, native extra_body |

Assert HTTP method, URL path and base URL composition, JSON Content-Type, correct header with synthetic credential, absence of credentials in URL/query/body and other irrelevant vendor auth headers. Assert full decoded body equality against an independent expected payload (not only selected keys), including no Chat-only fields in native requests and no automatically added tools, schema, response format, default output limit or state IDs. Compare actual serialized bytes with independently encoded expected JSON where required by the existing byte budget. Exercise current system+user prompts and user-only input (omitted optional system field). Ensure the caller's messages and extra_body remain unchanged.

Prepared and non-prepared execution must yield equivalent wire bodies and outcomes. Native prepared body bytes can be reused for a second credential of the same alias while endpoint/authentication correctly change. Never reuse the first alias's native body when switching protocol.

### 4.2 Text extraction

Use literal native envelope fixtures, not an SDK object or a mock returning extracted text. Assert result string exactly, including wire order and whitespace; no fabricated separators.

| Adapter | Success fixtures |
|---|---|
| Responses | Completed assistant output_text; multiple typed text parts; reasoning before final output; server-managed search call and annotations; explicit commentary vs final_answer phase, and legacy absent/null phase |
| Messages | Assistant end_turn with text; multiple text blocks mixed with thinking/redacted_thinking; completed server-managed search tool metadata and final text; configured stop_sequence with usable output |
| Interactions | Completed steps envelope with text; thought/user input and search call/result steps; final contiguous model_output segment with multiple parts; preliminary output separated by tool/think steps excluded; documented omitted and valid done per-step status |

Assert no reasoning, tool arguments/results, annotations, refusal text, commentary or earlier preliminary output leaks into the result. Text strings may contain ordinary JSON or Markdown without being interpreted as a vendor failure merely because of their contents. Validate all terminal status and selected shape requirements in the error-handling spec; do not require unrelated usage/ID metadata. The new tests do not tighten Chat's existing behavior.

### 4.3 Protocol failure fixtures

Run parameterized failures using native envelopes with HTTP 200. Assert existing ProtocolFailure(PROTOCOL_ERROR) and correct retry behavior; never untyped indexing/type errors for malformed consumed fields.

- Common: non-object payload, non-JSON HTTP body, explicit native error envelope despite text, missing/wrong-type required output container, malformed selected content block, text with wrong type, missing/unknown required status and empty/blank/non-text terminal output. Test valid unknown typed non-text metadata does not need a full schema validator.
- Responses: non-completed status including incomplete/failed/in_progress/cancelled; non-assistant or incomplete selected message; refusal block; client-side function/custom/computer call or approval requirement, including when earlier text exists; commentary-only output; SDK-style top-level output_text without the native output array.
- Messages: missing/unknown stop_reason, max_tokens or context-window truncation, refusal, tool_use and pause_turn, including usable-looking partial text; stop_sequence without configured custom stop sequence; malformed assistant/content structure.
- Interactions: non-completed status including requires_action/in_progress/failed/cancelled/incomplete; invalid present per-step status; legacy outputs or candidates envelope instead of steps; pending client call; empty final segment with earlier nonempty model output; malformed selected text.
- Include at least one success after a malformed/native failure within the same protocol retry budget for every new protocol, plus exhaustion cases. Validate that a provider-reported cancelled status is treated as upstream failure, distinct from actual task cancellation.

### 4.4 JSON and business validation separation

For each new protocol, wrap a valid JSON object in its own successful text envelope and assert complete_json returns the decoded object. Cover invalid JSON, fenced JSON, arrays, strings, numbers, null, whitespace-only content. Invalid extracted JSON or non-object content must follow protocol retry; no repair requests, coercion, fence stripping or automatic schema injection.

A valid object missing boolean ok or with a non-string reason must leave the adapter successfully and fail only through the existing stage validator. Valid ok=false must be returned as a business result; not a protocol error or failover trigger. Both conditions require actual stage-level integration coverage (Section 7), not a fake stage returning predetermined outcomes.

### 4.5 Shared input budget and local preparation

For each new adapter, adapt the existing Chat input limit tests:

- At-limit and below-limit request bodies equal the independently serialized native request, with no unnecessary truncation; original_bytes equals actual untruncated size.
- Oversized TruncatableMessage containing multibyte characters, quotes, newlines and backslashes fits the full serialized native body under the configured byte limit. Verify JSON parses, protected system instruction, prefix, suffix and user focus remain intact, the marker is present, and native options/model are preserved.
- Include protected-content/extra_body/model size that cannot fit, and unencodable input, using a request handler that fails if called. Assert existing LLM_STAGE_FAILED/input_budget_unfit, safe size diagnostics and no HTTP send or protocol retry.
- Native protocol overhead differs across aliases. For cross-protocol fallback, assert each request is independently fitted from original messages, not from an already truncated body for the failed alias.
- No credential value is embedded in PreparedInput bytes or preview metadata. Prepared bytes remain stable across same-alias credential retry and fallback.

## 5. Retry, resource and cancellation tests

Reuse existing RetryPolicy, injected sleep/clock, rate gate and cancellation harnesses. No long real sleep or nondeterministic scheduling assumptions; use asyncio.Event/barriers and bounded watchdogs.

| Scenario | Required observation |
|---|---|
| 503/429 with retryable HTTP behavior, then success | Existing HTTP retry count/backoff/Retry-After; same credential and body; no added protocol retry |
| Terminal nonretryable HTTP error (e.g. 401) | Existing HttpStatusFailure or typed HTTP failure, no protocol reinterpretation; same existing credential fallback behavior |
| HTTP 200 with invalid native envelope or invalid extracted JSON, then success | Existing protocol retry count, stable body and correct protocol_attempt metadata |
| Exhausted protocol retry | Existing terminal ProtocolFailure, followed only by eligible credential/Fetch fallback |
| Nested HTTP then protocol retry | Assert exact ordered actual sends with configured small budgets; no new retry scope |
| Rate wait timeout | Existing timeout classification and no send without a permit; no protocol-specific limit |
| Native request preflight failure after reservation | No network send or rate permit, capacity released; no next Fetch candidate |
| Cancellation during HTTP or protocol retry sleep | Actual CancelledError, no additional send, existing lease cleanup |
| Unexpected local programming exception | Propagates through existing boundary; no fabricated retryable provider failure |

Parameterize representative HTTP/protocol retry and cancellation coverage across the three native adapters. Use real gates in quota/capacity integration cases. Preserve the existing tests for cancellation at selection/reservation/rate wait and other Issue #7 boundaries; adding native adapters does not require duplicating that scheduler test matrix.

## 6. Security and diagnostics

Using existing structured_test_logger, SecretRedactor, preview configuration and synthetic credential sentinels:

- Record protocol started/retrying/completed and HTTP response diagnostics for each new protocol. Assert existing event names, retry scopes, attempt counts, alias/model/credential attribution, response kind and safe upstream diagnostic fields. Use existing classifications; preserve Chat's exact established event expectations.
- Reflected native upstream errors may contain the configured credential in error text, JSON fields and malformed response content. Exercise logging and enabled bounded body previews, including the new x-api-key and x-goog-api-key header spellings. Assert the configured sentinel is absent from all rendered logs and public error messages; ensure previews use existing redaction, not a raw dump. Use synthetic values only.
- Local configuration/preflight failures containing a sensitive extra_body value must not reveal that value. Raw native envelopes, headers and remote session IDs must not enter public CLI/MCP failures or returned domain models.
- Native diagnostic extraction failures remain best effort: malformed optional diagnostic metadata cannot change a valid primary result; ordinary extraction failure does not swallow real task cancellation.
- If a test exposes an existing sanitizer gap specifically introduced by the new wire shapes, fix that gap in the existing sanitizer and add a targeted regression. Do not expand production scope otherwise.

## 7. End-to-end integration and regression

### 7.1 Mixed-protocol Fetch and failover

Extend the existing offline gateway harness using resolved config, actual Runtime, real scheduler/pools/executor/adapter/URLStore, daemon socket and CLI; mock only upstream network requests. Assert actual outbound path, credential order, model, body and invocation options, not just a mocked method's return.

- Successful workflow: keyword-search admission -> Web Fetch -> Judge -> Content Clean -> Safety -> READY -> Focus Summary. Use different protocol aliases for the four LLM stages (one of each supported pair) so both JSON and text paths are exercised; adapter contract tests independently cover both operations for each native adapter. Confirm existing public output and cached URL snapshots; cached re-fetch does not send unnecessary calls.
- Nested failure: a preferred native Judge candidate has two physical credentials. Exhaust the configured HTTP/protocol failure budget on the first and a terminal failure on the second, then fall back to a public candidate using a different protocol. Assert exact send sequence; same-alias prepared content preserved; new protocol reconstructs its own body from original prompt, with its own invocation-local options. Web Fetch happens once; successful later stages complete normally.
- Parameterize a compact real mixed-protocol scheduler/pool path to ensure each native protocol can be a failing primary and a successful fallback. Preserve stage/public precedence and no retry of completed stages.
- Valid JSON with invalid stage schema causes invocation fallback without protocol retry or second credential attempt. A valid ok=false causes no LLM fallback and preserves the existing Judge/Safety business consequences. For provider refusal, incomplete output or all-candidates failure, assert existing dependency-failure handling, never a fabricated negative decision.
- At least one representative mixed-protocol all-candidates failure/cancellation retains the last committed URL snapshot. Reuse existing Issue #7 tests for the full NEED_JUDGE / NEED_FETCH / NEED_CLEAN / NEED_SAFETY / READY matrix; do not change state transitions or introduce another Web Fetch after Judge dependency failure.

### 7.2 Mixed-protocol Search

Using the existing Search integration/acceptance harness, configure mixed Chat and native aliases for llm-search and llm-paper-search. Parameterize or group fixtures to exercise each native protocol in both Search modes. Use existing valid restricted result Markdown fixtures and paper enrichment harness, not native citations as a substitute for parsed output.

- Assert independent invocations, existing provider/model filters, duplicate entries, ordering/provenance, partial success and all-provider failure. A valid native completion with malformed restricted Markdown fails at the existing Search parser boundary, not adapter retry.
- Assert protocol-specific tools and native options only appear when explicitly configured in extra_body; Fetch options are not inherited.
- Search never enters the Fetch scheduler, changes Fetch cursor, or triggers Fetch fallback. In at least one actual shared native alias concurrency test, Search holds the only credential capacity while a preferred Fetch candidate is unavailable; another protocol's public candidate is selected. Release capacity and verify the preferred alias is used again. Existing rate/concurrency/no-global-limit tests remain normative.
- CLI/MCP results and errors retain their existing schema. Existing MCP, CLI, daemon and request-filtering tests run unchanged except for targeted test fixture updates justified by the agreed contract.

## 8. Implementation acceptance commands

Follow CONTRIBUTING.md and current CI. Run from the dedicated worktree after implementation:

```bash
uv run --extra mcp pytest -q tests/providers/llm tests/unit/test_config_llm.py tests/runtime/test_runtime_assembly.py tests/acceptance/test_llm_provider_failover.py tests/docs/test_documented_config.py tests/doctor
uv run --extra mcp ruff format --check src tests scripts
uv run --extra mcp ruff check .
uv run --extra mcp mypy src tests scripts
uv run --extra mcp pytest -v
uv run --group docs --extra mcp python scripts/build_docs.py
```

Use the project's existing CI configuration and supported Python matrix; distinguish locally executed checks from CI-only verification. Check generated docs/build outputs using the existing repository conventions; do not commit incidental generated artifacts or dependency changes. Do not enable live integration tests by default. Optional real API smoke tests, if separately requested for configured credentials, must be narrowly scoped and reported separately, with exact protocol/model, sanitized outcomes and request counts. Do not claim real-provider acceptance from mock results. No need to spend provider credits merely to satisfy deterministic contract acceptance.

## 9. Completion gate

- Three new protocol adapter contract suites pass; unchanged Chat regression tests pass.
- Configuration validation, Doctor, real runtime assembly, cross-protocol Fetch and mixed Search tests pass with no unexpected network access.
- Exact native request mapping, strict final output extraction, required fields, byte limits, retry classification/counts, cancellation, capacity cleanup and secret protection verified.
- Existing full test suite, format, lint, strict type checking and docs build pass, or any genuine environmental limitation is explicitly documented with the actual command and output.
- No new runtime dependency, global cap, retry loop, public schema change or unrelated refactor. Review the expected eight-file production boundary; any necessary extension must be justified by correctness/security evidence.
- Test evidence is collected after implementation. The brainstorming phase only creates and reviews the three design documents; it does not modify production code or claim tests were executed.
