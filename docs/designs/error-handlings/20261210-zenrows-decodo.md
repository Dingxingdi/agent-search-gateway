# Error Handling: ZenRows and Decodo

- Date: 2026-12-10
- Status: Design, pending final spec approval
- Base: 634c16c (v5.1.0)
- Architecture: ../architectures/20261210-zenrows-decodo.md
- Testing: ../testings/20261210-zenrows-decodo.md

## 1. Ownership and invariants

The adapters own native request construction, response parsing, documented business-status checks and candidate construction. The existing HTTP executor owns timeouts, status failures, retry, decoding and transport diagnostics. The existing credential pool owns member selection and terminal failure fallback. SearchOrchestrator, FetchScheduler and FetchOrchestrator own admission, cross-provider outcomes, content judgment and storage. Reuse existing typed failures and safe diagnostic helpers. No new error codes, public errors, retry algorithm, provider-specific cooldown, core quota policy or additional adapter-level HTTP attempts.

Search must not turn a malformed response into a successful empty list. Conversely, valid empty organic results and arrays with individually rejected records follow existing empty/partial-result behavior; they do not by themselves trigger another credential attempt. Fetch must not return an empty body or a known upstream failure as a valid candidate.

## 2. Configuration and selection

| Condition | Handling |
|---|---|
| Provider absent or both flags disabled | No dispatch; no mandatory active key resolution |
| Missing required active member key, invalid endpoint or member policy | Existing configuration/startup failure |
| Independently enable Search or Fetch | Existing capability and stage selection; both providers declare both capabilities |
| Invalid input or explicitly selected disabled/unknown Search provider | Existing input/selection failure |
| No eligible member, exhausted capacity wait budget | Existing pool failure |
| Known or previously unsearched valid URL | Existing direct Fetch path; no new Search prerequisite |
| Existing cached state applies | Existing READY/UNAVAILABLE behavior |

Do not add legacy endpoint compatibility checks, account verification calls, automatic config migration or doctor network probes. An old Decodo key or endpoint is not translated; users migrate to the documented new origin and credentials. Upstream rejection follows ordinary failure handling. Existing global HTTP and operation time budgets remain unchanged; docs should note official ZenRows requests can take up to 180 seconds and Decodo synchronous scrape connections up to 150 seconds. Test with sufficient existing configurable time budgets where appropriate, rather than silently changing defaults.

## 3. Transport, retry and fallback

| Outer HTTP or execution outcome | Handling |
|---|---|
| HTTP 400, 401, 402, 403, 404, 413, 422 or other non-retryable non-2xx | Existing terminal HTTP failure; no new HTTP-level retry |
| HTTP 408 or 429 | Existing bounded retry and Retry-After policy where supported |
| HTTP status >= 500, including Decodo 524/612/613 when returned as outer HTTP status | Existing bounded retry; do not special-case new vendor codes |
| Timeout/connection/transport exception | Existing retryable exception classification and time budgets |
| JSON decoding error on Search | Existing PROTOCOL_ERROR from executor |
| HTTP success but malformed Search envelope or explicit business failure | Adapter ExecutionFailure with safe diagnostics; no extra HTTP retry |
| HTTP success but incomplete or invalid Fetch body | Adapter ExecutionFailure; no asynchronous polling |
| Terminal member failure | Existing fallback to eligible unattempted members |
| Provider exhausted | Existing Search partial/all-failed or Fetch fallback/aggregate outcome |
| Cancellation | Propagate; release local reservations/resources according to existing policy; no retry or fallback |

A ZenRows credit exhaustion (for example HTTP 402 AUTH004) is not a concurrency limit (HTTP 429). Treat it as a terminal HTTP failure under current policy; do not retry the same member to spend credits or wait for the billing period. Decodo HTTP 429 uses the existing rate path; neither adapter interprets plan quota as a new local gate. Each physical attempt consumes existing configured permits. ZenRows may retain upstream concurrency slots after local cancellation; document this caveat, do not change the gateway's cancellation semantics.

Do not request alternate engines, legacy endpoints, automatic adapter-level rendering escalations, allowed error-status bodies, or async tasks as fallback. ZenRows mode=auto may perform its own server-side adaptation; that does not create extra gateway attempts. Decodo non-2xx target/API error pages may still be billable depending on upstream rules; successful billing is not gateway content acceptance.

## 4. ZenRows Search

| Condition | Handling |
|---|---|
| Non-object JSON, missing/null/wrong-type parsed or organic_results | ExecutionFailure; invalid envelope |
| Explicit documented vendor failure/refusal | ExecutionFailure; provider response failure, safe scalar code if available |
| Valid parsed.organic_results array | Map records independently, preserve vendor order |
| Valid empty array | Successful empty list |
| Non-object record, absent/blank/wrong-type url or invalid non-null metadata field type | Skip record and count existing rejection reason |
| Missing or null title/snippet | Existing empty-string defaults |
| Exact root-relative /goto? link | Prepend fixed Google origin used for Search; preserve query string for existing central handling |
| Absolute result link | Preserve it as returned; no local redirect unwrapping |
| Other relative/malformed link | No speculative URL join or target reconstruction; existing URL admission rejects invalid candidate |
| Mixed valid and invalid records | Return valid candidates; no failure of whole provider |
| All individually invalid records | Existing successful empty candidate behavior |

Do not decode a CAES token or chase redirects over HTTP. The existing SearchOrchestrator calls unwrap_search_result_url before normalize_url, abstract selection and deduplication. Recognized direct-target wrappers use the destination; recognized opaque wrappers keep their original identity; invalid recognized redirects are rejected. No changes to that contract. Only URL/title/snippet are populated; AI Overview, shopping, related questions, raw content and other vendor groups are ignored.

## 5. Decodo Search

| Condition | Handling |
|---|---|
| Non-object JSON, missing/invalid status | ExecutionFailure; invalid envelope |
| status=failed, including HTTP 200 | ExecutionFailure; provider_response, optionally safe documented scalar message |
| Other unknown status | ExecutionFailure; do not assume success or poll |
| status=done and search_results field present | Validate and use search_results (including empty array) |
| status=done and search_results absent | Validate and use organic |
| Both ranked arrays present | Prefer search_results; malformed preferred array must not be concealed by organic |
| Neither array present or selected field null/wrong type | ExecutionFailure; not empty success |
| Valid ranked array | Map link/title/description to URL/title/snippet in returned order |
| Individual malformed record | Skip and count using existing candidate conventions |
| Missing/null title or description | Existing empty-string defaults |
| Empty or all-rejected array | Successful empty list |

Both result-array names are current documented Web Data API variants. No old nested Google template parsing. Do not convert search snippets or outline into full page content. Do not truncate input to satisfy an upstream query cap; upstream rejection follows ordinary failure handling.

## 6. Fetch

Both adapters request the native synchronous Markdown representation (ZenRows response_type=markdown, Decodo markdown=true) and use the documented text response contract. Reuse the existing shared text path; validate a nonblank body and return URLFetchCandidate with raw_content and content set to that same Markdown. Outer non-2xx status is handled by the HTTP executor before candidate construction. Do not set parameters that ask either vendor to return content on unsuccessful target status. HTTP 204 or whitespace-only response is an execution failure, not an admitted empty body.

Distinguish documented provider error/unfinished responses from Markdown when the actual current contract provides such a discriminator. Do not guess undocumented status headers, infer target status from an arbitrary page's wording or treat normal JSON scrape envelopes as Markdown. Live validation must verify both the direct Markdown representation and any target-status/error signal actually exposed by that representation; if verified evidence requires a different adapter-local parser, reconcile it with the architecture before implementation. Avoid indiscriminately rejecting pages that legitimately contain JSON-looking text.

A valid transport response is not a guarantee of meaningful content. Existing cheap_check, judge, URL safety, storage and fallback behavior remain in control. Ordinary target redirects do not create new storage aliases; retain the requested normalized URL identity. If a recognized opaque Google wrapper cannot be fetched, use normal member/provider fallback; no new redirect network call. No failed or rejected body is promoted to ready state. No new LLM behavior.

## 7. Diagnostics, redaction and evidence

- Reuse existing HTTP diagnostics (status, stage, attempt, timing), existing provider_response, invalid_envelope, decode and candidate rejection categories, and adapter-level CandidateCounts. Prefer common helpers over duplicate telemetry. Report only allowlisted scalar error fields when meaningful; no arbitrary nested payloads, raw headers or vendor response dumps.
- Never include the key, the Authorization header value, raw query-authenticated ZenRows request URL, opaque redirect token as a credential, or raw vendor error payload in custom diagnostic messages. Use existing secret redaction and safe endpoint logging. Verify that DEBUG logs and failures redact the actual synthetic test key, including encoded forms. JSON Search uses existing preview suppression where supported; native text Fetch uses existing redacted transport behavior, with no adapter-added body logging.
- Diagnostic-only classification must not mutate successful parsing, replace original errors or swallow cancellation. Preserve existing reason attribution, including central URL rewrite/rejection counts.
- Live tests must use configured credentials without printing them or persisting unsanitized responses. Record provider/stage, success or safe failure category and minimal evidence. A missing key, account restriction, upstream failure or unverified response shape is a blocked live acceptance gate, not a passing result.

## 8. Acceptance boundaries

Exercise the conditions above through adapter unit tests, existing registration/config and candidate-tolerance suites, end-to-end mocked acceptance and isolated real API smoke tests. Confirm no changes to shared errors, HTTP retry, rate gates, credential pool, URL handling, orchestrators, scheduler, storage, public schemas or unrelated providers. The design phase does not claim that live requests or production implementation have passed.

Official references (checked 2026-12-10): [ZenRows error codes](https://docs.zenrows.com/api-error-codes.md), [Fetch reference](https://docs.zenrows.com/fetch/api-reference.md), [Decodo Search parameters](https://help.decodo.com/docs/web-data-api-search-parameters), [Decodo response codes](https://help.decodo.com/docs/web-data-api-response-codes.md), [status codes](https://help.decodo.com/docs/web-data-api-status-codes), [response headers](https://help.decodo.com/docs/web-data-api-response-headers), [synchronous scrape](https://help.decodo.com/docs/web-data-api-scrape-real-time-requests), [Markdown](https://help.decodo.com/docs/web-data-api-markdown-response).
