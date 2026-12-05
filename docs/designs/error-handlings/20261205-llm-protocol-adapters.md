# Error Handling: LLM Protocol Adapters (Issue #8)

- Issue: https://github.com/Dingxingdi/agent-search-gateway/issues/8
- Baseline: v4.0.0 / 909a797.
- Date: 2026-12-05.
- Architecture: ../architectures/20261205-llm-protocol-adapters.md (approved).
- Existing error contract: ../error-handlings/20261130-llm-provider-failover.md.
- Status: draft for user review; no production implementation changes.

## 1. Error model and ownership

Use the existing error taxonomy and the existing boundaries between configuration, local preparation, HTTP execution, adapter protocol decoding, credential selection, Fetch candidate selection and domain validation. The new adapters introduce native response validation, not new retry policies, fallback policies, public error codes or transport mechanisms.

| Failure boundary | Existing owner | Required behavior |
|---|---|---|
| Invalid referenced alias, protocol pair, required/owned invocation fields or credentials | Config / Doctor / Runtime | ConfigFailure with CONFIG_ERROR; reject configuration before requests |
| Local request preparation, alias mismatch, unsupported input roles, invalid direct invocation or input budget failure | Adapter preflight | ExecutionFailure with LLM_STAGE_FAILED; no HTTP, protocol retry or credential fallback |
| Network timeout, transport exception, HTTP error status, rate permit timeout | HttpJsonExecutor / existing rate gates | Existing status classification, HTTP retry, Retry-After and terminal failure semantics |
| Invalid JSON envelope, invalid native output structure, unsuccessful generation termination, unusable native completion | Adapter protocol execution | ProtocolFailure with PROTOCOL_ERROR; existing protocol retry policy |
| Terminal execution failure of a physical credential | CredentialPool | Existing credential fallback only after existing applicable retry budget |
| Terminal invocation execution failure or invalid stage result | FetchLLMScheduler | Existing candidate fallback; no new outer retry |
| Valid JSON object with invalid stage schema | LLMStages / FetchLLMScheduler | Existing stage validation failure; no return to credential/protocol retry |
| Legitimate stage decision including ok=false | LLMStages / FetchOrchestrator | Accept as business result; no LLM fallback |
| Task cancellation / shutdown | Existing caller, pool and daemon | Propagate and clean up; never convert to ordinary retryable failure |
| Unexpected programming error | Existing exception boundary | Propagate; do not catch arbitrary exceptions and relabel them as provider errors |

These boundaries are determined by execution phase and existing exception types, not by matching human-readable exception strings. In particular, a preflight ExecutionFailure is not a credential failure. HTTP failures are not converted into ProtocolFailure merely because the response also contains a vendor error envelope.

The existing OpenAI Chat Completions contract, including its current content extraction, validation timing, logging and error/retry behavior, is the regression baseline. The new native-protocol validation rules below do not retroactively tighten Chat behavior.

## 2. Configuration, startup and Doctor

### 2.1 Deterministic local validation

Extend the current referenced-alias resolution rules. An alias is identified by its existing name, and its pair must be one of openai/chat_completions, openai/responses, anthropic/messages or gemini/interactions.

After resolving the referenced aliases, validate all native invocations in Search, public Fetch and each of the four stage pools, even when a public invocation is shadowed by a stage-specific candidate for a particular stage. Do not deduplicate Search invocations or alter pool precedence. A currently unreferenced alias must continue to follow the existing resolver behavior; do not require its missing environment variables or make it active.

| Problem | Required outcome |
|---|---|
| Unsupported protocol/endpoint combination, missing or invalid referenced alias/credential/model | Existing configuration failure, identifying safe config path |
| Native extra_body is not a mapping | Existing invocation configuration failure |
| Anthropic max_tokens missing, null, zero, negative, non-integer or boolean | Configuration failure; report the required positive integer parameter, no default or coercion |
| Responses extra_body contains model, input or instructions | Configuration failure, even if value matches gateway-owned value |
| Anthropic extra_body contains model, messages or system | Configuration failure, even if value matches gateway-owned value |
| Interactions extra_body contains model, input or system_instruction | Configuration failure, even if value matches gateway-owned value |
| Responses/Interactions store supplied with any value other than literal false | Configuration failure; omitted or literal false produces a false value in the request |
| Native stream supplied with any value other than literal false | Configuration failure; no SSE |
| Responses/Interactions background supplied with any value other than literal false | Configuration failure; no background job |
| Responses conversation, previous_response_id or background_options supplied; Interactions previous_interaction_id, continuation_token or agent supplied | Configuration failure, including explicit null; no session/state dependency |
| Other native generation and server-side tool options | Pass through as configured; do not add a model/parameter/tool capability catalogue or comprehensive vendor schema validator |
| Existing Chat reserved model/messages collision | Preserve current preflight validation timing and error classification |

Use a single pure validation rule source for the new protocols so that configuration checks and direct adapter use cannot disagree. Validation messages should identify the invocation path/index and invalid field name where useful, without embedding values, full extra_body, credentials or arbitrary upstream text. Required keys and types are validated, not silently repaired. Remote provider capability or entitlement validation remains the provider's responsibility.

### 2.2 Assembly and Doctor

Doctor already uses resolve_config and reports configuration failures. Reuse that path without adding LLM connectivity, model availability, billing or credential probes. A valid Doctor result is not proof of upstream availability.

Runtime selects a factory using the resolved pair and builds one physical adapter per credential. An unsupported pair reaching Runtime through a manually constructed resolved config must fail explicitly through the existing configuration/assembly boundary, not default to Chat. If assembly fails, reuse existing resource cleanup; do not skip invalid referenced members or accept a partially initialized runtime. No new shutdown work or provider session handles.

## 3. Local request preparation

- Validate the invocation/alias match, supported role/message shape and native options before constructing the request. New adapters must handle the current leading system + user text shape and plain user-only calls. Unsupported sequences or non-text values fail explicitly rather than losing system instructions or flattening unrelated roles. Preserve the existing Chat behavior.
- Use the actual serialized native body for the existing byte-fitting algorithm, preserving the protected portions of TruncatableMessage and all non-truncatable configuration. Recompute the full wire body when testing each fitting candidate; do not truncate serialized JSON, remove native options, change model or lower max_tokens automatically.
- On local unfit, preserve ExecutionFailure(LLM_STAGE_FAILED, reason=input_budget_unfit) and existing safe size diagnostics. Other deterministic preparation violations use the existing LLM_STAGE_FAILED boundary with a fixed, safe message. Do not introduce new public error codes.
- PreparedInput contains only serialized request content and existing preview/size metadata. The same prepared body is valid across credentials of the selected alias, not across different protocols or invocations. Authentication headers and endpoint selection belong to the physical adapter.
- A Fetch preflight failure terminates that stage under the already approved Issue #7 semantics, even when another candidate might produce a smaller request. If a reservation has been obtained, release it; an unsent request does not consume a rate permit. Search treats the same local failure as an independent invocation failure, following its current partial-success rules.
- No additional fallback behavior is introduced for local preparation errors.

## 4. HTTP and protocol execution

### 4.1 Transport failures: unchanged

HttpJsonExecutor continues to own actual POST execution, per-request rate permits, request timeout, retryable HTTP/transport classification and Retry-After. Examples include current retryable 408/429/5xx cases and current nonretryable authentication/other client errors; this document does not introduce a parallel status-code table.

A non-successful HTTP response remains the existing typed HTTP execution failure, with any vendor-specific diagnostic extraction used only for safe reporting. For a successful HTTP response, executor JSON decoding and native output validation determine whether the completion is usable. Non-JSON successful responses use the existing decode ProtocolFailure. Never call an SDK, poll a remote resource, send a tool result or issue an untracked retry.

### 4.2 Native success criteria and terminal states

For new protocols a successful HTTP status alone is insufficient. Require a mapping envelope, the documented successful terminal state, a structurally valid selected text output and a nonblank joined string. Do not return provider reasoning, annotations, tool arguments/results, metadata, refusal text or raw JSON envelopes as generated text.

| Protocol | Acceptable terminal completion | Expected failure |
|---|---|---|
| OpenAI Chat Completions | Unchanged existing choices[0].message.content semantics | Unchanged existing ProtocolFailure conditions |
| OpenAI Responses | Top-level status completed, completed assistant output message(s), usable output_text | Missing/unknown/non-completed status; error or incomplete completion; invalid/missing output; refusal output or client-side continuation required; no usable text |
| Anthropic Messages | stop_reason end_turn or stop_sequence, assistant message, usable text content blocks | Missing/unknown stop_reason; max_tokens or model_context_window_exceeded truncation; tool_use or pause_turn; refusal; malformed content; no usable text |
| Gemini Interactions | Top-level status completed, final usable model_output step(s) in pinned steps envelope | Missing/unknown/non-completed status, including in_progress, requires_action, failed, cancelled, incomplete; malformed/absent steps; pending client action; no final usable text |

Status checks use actual response fields, not substring searches in text. Missing or unexpected required terminal fields fail closed at the protocol boundary. A top-level non-null provider error envelope is not a successful completion even if other fields contain text. An upstream cancelled status is an upstream result failure; it is not Python task cancellation.

For a successful terminal envelope:

**OpenAI Responses**
- Inspect output array items in order, never assume that output[0] is the assistant message.
- Require message items selected as output to have assistant role and completed status. Ignore reasoning items and server-managed tool items as text sources.
- Explicit commentary messages are not final output. If final_answer phase messages exist, use them; otherwise use completed assistant messages with absent/null phase (older compatible REST responses). Do not require phase for compatible responses.
- Extract output_text blocks from the selected message(s), joining text in wire order without inventing separators. Do not depend on the SDK-only output_text property.
- Explicit refusal blocks in the selected output, or unresolved client-side calls/approval requests such as function_call, custom_tool_call, computer_call or mcp_approval_request, make the response unusable. Do not accept an earlier partial message in their place. Completed server-managed search/tool operations with valid final output are allowed.

**Anthropic Messages**
- Require the documented assistant message shape and content array. Accept end_turn, or stop_sequence when the invocation explicitly configured a custom stop sequence and usable output is present.
- Join the final answer’s text blocks in wire order. Each server tool call or result starts a new answer segment. Discard text from before that boundary and require usable text after the last tool exchange. Skip thinking, redacted thinking and other non-text metadata when joining the selected blocks.
- A client tool request, pause_turn, refusal or token/context limit is not a finished usable text result, even when partial text exists. Do not send continuation requests or increase token limits. A completed server-managed tool operation with valid final text is allowed.

**Gemini Interactions**
- Require status=completed and the steps array for the approved Api-Revision; do not fall back to legacy outputs/candidates or SDK convenience fields.
- Select the final model_output text segment: the last model_output step and any immediately preceding contiguous model_output steps belonging to that terminal segment, in wire order. Do not concatenate preliminary model output separated by thought/tool steps into the final result. Ignore user_input, thought, server-side search calls/results and metadata as text sources.
- Some documented REST examples omit per-step status; top-level completed is required, while missing per-step status is allowed. If the selected step exposes a terminal status, it must indicate completion (done in the pinned schema).
- Extract only typed text content blocks. A pending function call or action requiring client continuation is not a successful completion. An empty or non-text terminal output is a failure; do not fall back to an earlier nonempty step. Completed server-side tools followed by valid final output remain supported.

In all new extractors, type-check the envelope/containers and the fields actually consumed. Malformed required fields, malformed selected content blocks or non-string text values become typed ProtocolFailure, not leaked IndexError/KeyError/TypeError. Valid unconsumed metadata and unknown typed non-text items need not be schema-validated. Do not invent a full vendor response validator, require unrelated usage/ID metadata or infer error from arbitrary generated prose.

Provider refusal/non-completion means no valid completion of the requested stage, not a gateway Judge or Safety decision. Never translate it to a fabricated ok value, soften the gateway's Safety validation, or publish partial data. Existing dependency-failure handling remains unchanged.

References for the wire terminal fields:
- https://developers.openai.com/api/reference/resources/responses/methods/create
- https://platform.claude.com/docs/en/api/messages/create
- https://platform.claude.com/docs/en/build-with-claude/handling-stop-reasons
- https://aistudio.google.com/docs/migrate-to-interactions
- https://aistudio.google.com/api-reference/interactions-api/create-interaction

### 4.3 JSON completion and stage schema

complete_json uses the exact same text extraction path as complete_text. After successful extraction, use the existing json.loads behavior and require an object/mapping at the top level. Invalid JSON, top-level arrays/scalars/null and empty output are protocol failures. Do not strip code fences, extract a JSON-looking substring, silently coerce values, add repair prompts or issue an extra correction call.

After a valid object is returned from the credential pool, LLMStages retains its current validation of boolean ok and optional string reason. An invalid decision object is a stage validation error, not a protocol decode error; it can reach the existing Fetch candidate fallback, but never the earlier credential/protocol retry. An actual ok=false is a valid result and must stop LLM candidate selection. The same rule applies to content_clean/focus_summary validation through their existing stage contracts.

Search and paper-search continue to parse their existing restricted result Markdown at their existing boundary. A valid native text response is not necessarily a valid Search result. Do not move Search parser failures into the native adapter or create a Fetch-style fallback for Search.

## 5. Retry, fallback and state transitions

### 5.1 Retry ownership and limits

The common execution implementation must preserve the existing nested retry scopes:

1. HttpJsonExecutor owns the existing transport/HTTP retry policy. Every actual HTTP send uses existing rate accounting.
2. The shared adapter operation retries ProtocolFailure with the existing retry_async policy, sleep/backoff and protocol_attempt logging. It reuses the same prepared body for that invocation/credential; no new session, prompt mutation or parameter escalation. Terminal HTTP ExecutionFailure is not retried again as a protocol failure.
3. CredentialPool owns fallback among unattempted credentials of the selected alias. It sees the terminal typed failure after the applicable existing retry path.
4. FetchLLMScheduler owns candidate fallback after terminal invocation execution or expected stage validation failure. A new alias rebuilds native content from the original gateway messages. It uses the existing stage/public ordering, shared cursors, SelectionBudget and deduplication. Search invocations run independently with no Fetch scheduler participation.

This keeps the existing nested retry budget semantics rather than introducing new total-attempt multiplication factors, an extra outer retry loop or a cross-stage deadline. Already-sent requests are not refunded. Do not change RetryPolicy defaults or classify errors differently by protocol beyond native response validation.

### 5.2 Cancellation and cleanup

- Reuse the existing reservation ownership, pool invoke/release, cancellation checkpoints, HTTP resource stack and join cleanup. Do not add detached jobs, pollers, continuation tasks, protocol-specific semaphores or independent timeouts.
- Actual asyncio.CancelledError propagates during preparation/await, rate wait, send, protocol retry sleep, credential fallback or candidate fallback. It is never wrapped as ProtocolFailure or ExecutionFailure, and must not initiate an additional send.
- Expected native parse failures must not become untyped programming exceptions; unexpected implementation defects still propagate rather than being swallowed by a catch-all retry handler.
- Preserve the representative error and safe diagnostics under the current Issue #7 policy. No new public aggregate error type.

### 5.3 Fetch state and Search result semantics

The approved Issue #7 error-handling spec remains normative. New protocols are transparent to the existing orchestrators and URL state machine.

| Current Fetch operation | On a valid result | On all candidate failures / cancellation |
|---|---|---|
| Cached Judge | Existing accept/reject transitions | Preserve NEED_JUDGE and candidate |
| Fresh Web candidate Judge | Accept or reject through existing Fetch flow | Preserve NEED_FETCH; do not continue Web provider fallback because of LLM dependency failure |
| Content Clean | Commit existing clean result; continue to Safety | Preserve NEED_CLEAN and prior committed data |
| Safety | ok=true -> READY; ok=false -> UNAVAILABLE | Preserve NEED_SAFETY; no fabricated decision |
| Focus Summary | Return existing request-level summary | Preserve READY; do not silently return unrequested raw content |

No repeat of already successful stages within the invocation fallback, no extra Web Fetch caused by protocol changes, and no rollback of previously committed snapshots. All Search modes retain the current partial-success/all-provider-failure, filtering, ordering, aggregation, parser and enrichment semantics.

## 6. Observability and sensitive-data protection

Retain existing event names, scopes, identity and safe fields. In particular preserve llm_protocol_attempt_started, provider_retrying (retry_scope=protocol), llm_protocol_completed and existing transport/stage/candidate events. Preserve existing Chat diagnostics and regression expectations.

Use the existing diagnostic extraction allowlist. Native extractors can supply only bounded, structured existing fields such as category, semantic_result, response_kind, upstream_status, upstream_type, upstream_code and upstream_message. Do not overload numeric HTTP status with a vendor string. Examples:
- Malformed envelope or selected output structure: invalid_envelope; semantic_result unknown/error.
- Explicit native failure/non-completion: provider_response; semantic_result error; safe upstream status/type.
- Invalid extracted JSON: invalid_json.
- Empty/blank terminal output: empty_output or the existing invalid_envelope convention where needed for Chat.
- Successful terminal native output: success, response_kind object.

Diagnostic extraction is best effort and must never change the primary result, retry decision or cancellation behavior. Use existing best_effort_diagnostics and safe diagnostic fields. Keep fixed local exception messages; do not stringify full upstream payloads, request bodies, native tool arguments, credential values, extra_body values or remote session IDs into errors.

Use the current SecretValue, registered-value redaction and preview projector for Authorization, x-api-key and x-goog-api-key authentication. The native adapters construct headers only at execution; no credentials in request URLs, query strings, prepared bodies or public messages. Test reflected configured credentials in upstream errors, exception rendering and body previews. Any demonstrated gap in existing redaction must be fixed narrowly using the current sanitizer; no independent logging or raw secret diagnostics. Do not log complete provider response bodies beyond the existing bounded and sanitized preview mechanism.

Keep existing public CLI/MCP error mappings and error codes; diagnostic-only metadata is not part of new domain results. The new adapters cannot mark content safe, admit a URL, or alter search result formats.

## 7. Acceptance criteria for error design

- Existing Chat errors/retries and Issue #7 fallback/state tests remain valid.
- Each new native adapter distinguishes transport failures, malformed envelopes, nonterminal/truncated/refused outputs, client-continuation requirements, missing/blank text, JSON protocol errors and stage validation errors at their correct boundary.
- Config/Doctor reject deterministic invalid native options without sending network requests; direct adapter preflight obeys the same native validation rules.
- Completed server-side tool results are not confused with client-side continuation or final text; successful native outputs reach the existing business validation and parsers.
- Retry counts, rate permits, credential/candidate order, capacity release, cancellation and safe representative errors preserve the existing contract, including cross-protocol Fetch fallback.
- No new runtime error category, scheduler, state transition, external dependency, automatic parameter repair, or hidden network request is necessary.
- All failure and security assertions are covered by deterministic tests; the following testing spec will define the concrete matrix and commands.
