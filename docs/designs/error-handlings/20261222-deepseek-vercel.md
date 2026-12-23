# Error handling — DeepSeek through Vercel AI Gateway

**Approved · 2026-12-22 · Base `0382b69` · [Issue #98](https://github.com/Dingxingdi/agent-search-gateway/issues/98)**

This document applies to the Vercel path in the [approved architecture](../architectures/20261222-deepseek-vercel.md). The [native DeepSeek error policy](20261213-deepseek.md) continues to govern direct API requests and the shared inner parser. Keep the existing public error codes, quota handling, CLI output and MCP responses.

## 1. Decide the outcome at the right layer

A model can fail inside an HTTP 200 response that still contains a valid tool result from the backup. A successful model can also return no usable tool data. Evaluate these facts independently.

| Evidence | Owner | Outcome |
| --- | --- | --- |
| Failed entry in `modelAttempts` | Vercel selects the next model. The private module reports the failure. | Emit a warning even when the backup succeeds. Continue evaluating the returned response. |
| Timeout, transport failure or non-2xx status | Existing `HttpExecutor` | Apply the normal physical request policy. Forward terminal failure to the pool. |
| 2xx, valid paired result | Private module, then existing DeepSeek parser | Accept only the native payload. A prior failed model does not invalidate it. |
| 2xx, tool failure or no trustworthy result | Private module | Warn and fail this member. Never start another model call in Python. |
| Valid payload rejected later by normal candidate checks | Existing Search or Fetch pipeline | Preserve partial results, judgment, fallback and cache behavior. Do not label it a model outage. |

The configured order is `recursive/flint-v1.1` followed by `nvidia/nemotron-3.5-lightning-free`. Supply that order to Vercel once per logical operation. No additional paid host, local model loop, speculative second request, cross-request blacklist or price probe.

## 2. Before dispatch

| Condition | Handling |
| --- | --- |
| Disabled provider or disabled interface | Preserve existing eligibility and secret resolution. No startup probe. |
| Missing active key, invalid configured credential or invalid quota policy | Keep the existing configuration failure. Never quote the key or a rejected endpoint. |
| Exact Vercel host with an unsupported scheme, userinfo, nondefault port, path other than the root, query or fragment | `doctor` and startup reject the active member at configuration resolution with the credential index and field names. Direct adapter construction still reports the required origin. Both paths use `CONFIG_ERROR` and never switch to native mode. |
| Other valid host, including a Vercel substring in a different hostname or path | Retain existing native endpoint handling. Never attach Vercel model headers or tool instructions. |
| Invalid public input, disabled selection or protected request field | Keep current request validation and option policy. No Vercel-specific public error. |
| Blank query, query outside 1–128 characters, URL exceeding 8,192 characters or URL with userinfo | Keep the existing member-local validation before sending. No truncation, rewrite or silent stripping. |
| An effective option cannot be represented by the selected tool | Fail this member before network I/O. Use a fixed local reason. Never promote extra fields into headers, prompts, routing, model or tool controls. |

Allow only the mappings in the architecture. In particular, reject booleans and out-of-range values for an explicit Search count. Keep native options on other credentials unchanged. Do not issue a model-failure warning for a client-side validation error.

## 3. HTTP attempts, retries and cancellation

Use the normal JSON path of the injected `JsonRequester`. Observe each available response via `response_diagnostics` on the existing `ResponseContext`. Diagnostics can see routing evidence on an error response before the executor retries or raises. Leave status decisions to the executor. Do not manually decode the outer HTTP body again.

| Outer event | Same-member behavior |
| --- | --- |
| 408, 429 or status at least 500 | Existing bounded retries and backoff. Respect the executor's parsed `Retry-After`. A 429 with a usable delay updates the shared key gate as today. |
| Other non-2xx, including redirects, 400, 401, 402, 403 and 404 | No HTTP retry on this member. No redirect following, key substitution, implicit top-up or endpoint change. |
| HTTP timeout or transport exception | Use existing timeout, retry limits and rate admission. Propagate a terminal execution failure. An unknown outcome may already have incurred a charge. |
| 2xx with malformed JSON | Preserve the executor's `ProtocolFailure` and `PROTOCOL_ERROR` at the member boundary. No synthetic empty result. |
| Local selection budget or quota wait exhausted | Leave selection and failure classification with the existing pool and scheduler. |
| Cancellation | Re-raise immediately. Let existing context managers release reservations, tasks and URL locks. No warning that a model was retired. |

Only the outer HTTP event and existing transport exceptions control HTTP retries. A nested 429 or 503 in a failed model attempt is diagnostic evidence only. It cannot trigger a second request or defer the entire credential when the outer response succeeded. A new physical attempt consumes the normal local permit. Internal Vercel attempts never acquire separate local permits.

## 4. Verify a successful response

Apply these checks in order. Stop at the first rejection and use a fixed safe failure through existing `ExecutionFailure` helpers. Keep the more specific warning reasons local to the private module. Do not enlarge the shared diagnostic allowlist.

1. **Envelope.** Require an object with a `content` array. Reject an upstream error, a tool error or a failed result. Ignore text and reasoning for data extraction. A model-written JSON string cannot become a search result or page body.
2. **Pair.** Require one expected server-executed call and one corresponding successful result. Match both tool names and the same nonblank string `toolCallId`. Require `providerExecuted` to be true on the call. Reject contradictory flags, extra or conflicting calls, missing IDs, mismatched results and ambiguous pairs. Do not assume array indices.
3. **Target.** Accept a structured input object or its JSON object string representation. Reject undecodable, missing or ambiguous input. Match `query` or `url` exactly against the value sent after the existing request normalization. Never attempt a fuzzy comparison or a second normalization to rescue a mismatch.
4. **Payload.** Extract only the paired `result` object. Route it through the shared native parser. Preserve the native outcomes below.

| Inner result | Consequence |
| --- | --- |
| Search has an empty `results` array | Valid empty batch. No automatic retry, model warning or Fetch. |
| Search has malformed rows alongside valid ones | Preserve native per-row rejection and candidate counts. Keep usable siblings. Normal staging rules still apply. |
| Search has no results array or reports an error | Fail this member. An invalid envelope cannot masquerade as an empty search. |
| Fetch returns nonblank, UTF-8-encodable page text | Pass the existing candidate through judgment and safety. No requirement for a repeated URL or Markdown punctuation. |
| Fetch returns an error, blank content, an invalid type or unencodable text | Fail this member. Never substitute a page title, model answer or snippet. |

A `finishReason` or a model success flag alone cannot prove tool success. A length cutoff that leaves no complete verified pair is a failure. A complete usable pair remains usable if only the trailing model response was truncated. Neither branch initiates an adapter-level replay.

## 5. Warnings that survive successful fallback

### 5.1 Model attempts

On each decoded response, inspect `providerMetadata.gateway.routing.modelAttempts` once. Use the [Vercel model attempt fields](https://vercel.com/docs/ai-gateway/models-and-providers/model-fallbacks) as optional observations. Real probes included a missing primary with an empty provider-attempt list and an unsuccessful model with nested statuses 200 and 400 before a successful backup.

- Emit one `logging.WARNING` event named `vercel_model_failed` for each model entry whose `success` is explicitly false. Process the final failed entry too. Do not emit once per nested provider attempt or repeat the same entry when parsing the result.
- Match `canonicalSlug` to the two configured IDs using exact comparison. Log the local constant for a match and `unknown` for an unrecognized or absent identity. Never echo arbitrary upstream identifiers. The original requested model is insufficient to identify the failed attempt.
- Include `provider=deepseek`, the current `stage`, `model`, a local `reason` and `action=review_model_list`. Include `fallback` only for an observed next entry with a recognized ID. It identifies the next attempt and does not assert that it succeeded. Omit it on exhaustion.
- Inspect only validated integer status codes from 100 to 599. Use the last observed non-success code in the failed entry. Keep this optional field distinct from the outer status. Never log the provider's error string or infer a reason from free text.
- Skip malformed entries without a boolean outcome. If a usable result arrives without routing details, deliver it. No guess about which models failed. If every recorded model failed, emit each corresponding warning and still let status and payload processing determine the operation outcome.

| Evidence on a failed entry | Local warning reason | Maintenance guidance |
| --- | --- | --- |
| Empty provider-attempt list or a verified 404 | `model_unavailable` | Check eligibility and the current model ID. The observation alone cannot establish retirement. |
| 429 | `model_rate_limited` | Check rate limits before changing the list. |
| 408 or 5xx | `model_transient_failure` | Look for recurrence before changing the list. |
| Other 4xx | `model_request_rejected` | Check request compatibility and account access. |
| Missing or inconclusive details | `model_attempt_failed` | Review the attempt without claiming a cause. |

Example after the first model fails and Vercel tries the second. Normal request identifiers and timestamps are omitted here.

```text
WARNING provider=deepseek stage=search event=vercel_model_failed action=review_model_list fallback=nvidia/nemotron-3.5-lightning-free model=recursive/flint-v1.1 reason=model_unavailable
```

Warnings concern observed failures. A silent price change, a model never attempted or a response lacking attempt evidence cannot be detected by this mechanism.

### 5.2 Operation failures

When a successful HTTP response has no usable tool result, emit one `vercel_tool_failed` warning for the rejected operation. Use a small local category such as `missing_result`, `tool_error`, `ambiguous_pair`, `target_mismatch` or `invalid_payload`. A failure to decode the outer response remains an executor protocol failure. The native branch retains its own diagnostics.

A model-attempt warning describes a different event from an unusable final result. If a failed primary is followed by an unusable backup response, both events are useful. Keep one owner for each. A valid fallback does not produce a tool-failure warning. When no model can be identified, record the operation without attributing it to the primary. Outer credential, balance and transport errors stay with the existing HTTP diagnostics.

### 5.3 Privacy and delivery

Call the project `log_event` helper with `exc_info=False`. The existing formatter attaches request and credential context and applies redaction. Do not add handlers or write to CLI results, MCP output or result files. With `agent-search-gateway start --debug`, the existing handlers write warnings to stderr and the rotating `~/.cache/agent-search-gateway-cli/logs/debug.log`. Ordinary startup does not create or append that file.

Keep body previews disabled. Preserve the private-options protections and avoid retaining decoder exceptions containing reflected input. Do not include credentials, request headers, queries, page URLs, tool arguments, model text, reasoning, page bodies, response fragments or raw exception text in new fields or public errors. Validate diagnostic fields independently of upstream objects. A logging or metadata extraction failure cannot change business success, retryability or cancellation.

## 6. Return control to the existing gateway

- **Credential pool.** A terminal member failure may advance to another eligible configured credential. Each uses its own secret and endpoint. Native and Vercel credentials can coexist. Never send the same failed member's key to an alternative origin.
- **Search.** Once credentials are exhausted, the call fails independently. Preserve all successful batches in plan order, including valid empty batches. If every call fails, keep `ALL_PROVIDERS_FAILED`. No rejected tool result reaches the URL store or output writer.
- **Fetch.** Exhausted credentials return control to the scheduler. Preserve normal peer selection. Pure execution exhaustion leaves the URL retryable. A downstream semantic rejection retains the scheduler's existing semantic-failure rules, including mixed outcomes. Never mark a URL unavailable solely because a model or HTTP request failed.
- **Post-processing.** A Judge, Clean, Safety or focus-summary failure follows the current stage policy. Never retry Vercel to repair a downstream stage. Existing URL locking and cached content rules stay intact.

## 7. Review examples

| Observed sequence | Expected result |
| --- | --- |
| Flint fails, Nemotron returns matching results, outer 200 | One warning naming Flint and the observed backup. Normal search output. |
| Flint and Nemotron both fail, outer 400 | Two model warnings when both failures are recorded. No same-member HTTP retry. The pool may select another credential. |
| Failed model has nested 429, backup succeeds, outer 200 | Model warning for the failed entry. No local 429 cooldown from the nested status. |
| Outer 429 with retry delay, then a valid pair | Shared cooldown and bounded retry. Per-model warnings only where failure evidence exists. |
| Outer 200 contains plausible JSON only in model text | One tool warning and member failure. No direct second model request. |
| Missing routing metadata, valid empty Search result | Successful empty batch without fabricated warnings. |
| Outer 200 contains content for a different Fetch target | Reject before candidate admission. No page text in diagnostics. |
