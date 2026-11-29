# Error Handling: Nimble, Context.dev, Valyu and asg CLI alias

- Date: 2026-11-29
- Status: Approved; pending implementation
- Base: v3.2.0 / 26c7fa7
- Architecture: ../architectures/20261129-nimble-context-dev-valyu-asg.md
- Testing: ../testings/20261129-nimble-context-dev-valyu-asg.md

## 1. Ownership and invariants

Reuse existing transport, retry, credential pools, validation and diagnostics. The four new adapters own vendor-specific request construction, business/envelope validation, candidate mapping and best-effort diagnostics. Web adapters use JsonRequester and existing Web failure helpers; Academic Valyu uses AcademicHttpExecutor and protocol_failure. HTTP executor owns physical attempts, timeout and decoding. Credential pool owns member selection and terminal-failure fallback. Existing orchestrators own URL admission, normalization, deduplication, paper aggregation, explicit Fetch processing and public outcomes.

No new public error codes, exception classes, global limits, retry or cooldown policies, SDK retries, cross-category credential coordination or billing tracking. The asg entry point uses the identical main function and failure semantics as the original CLI.

## 2. Configuration and selection

| Condition | Handling |
|---|---|
| Absent/disabled provider | No upstream dispatch |
| Missing required enabled credential | Existing configuration failure |
| Invalid endpoint, capability, strategy or member limits | Existing configuration validation |
| Unavailable explicitly selected provider | Existing provider selection error |
| Valyu enabled in only one category | Respect independent Web/Academic configuration |
| No eligible member or exhausted wait budget | Existing pool admission failure |
| Invalid/unadmitted Fetch URL | Existing input/admission failure; no upstream request |
| Already prepared URL | Existing applicable Fetch short-circuit |
| Context.dev query outside documented upstream constraint | Provider-local failure; no silent truncation or public schema change |

Doctor remains an existing configuration check; no new vendor network probe.

## 3. Transport, retry and fallback

| Outcome | Handling |
|---|---|
| HTTP 400/401/402/403/404 and other non-retryable non-2xx statuses | Existing terminal HTTP failure without HTTP-level retry |
| HTTP 408/429 | Existing bounded retry, including supported Retry-After |
| HTTP 5xx | Existing bounded retry |
| Network/connection/timeout errors | Existing retryable-exception classification |
| Invalid JSON | Existing executor decode failure |
| HTTP success but failed vendor business status | Existing typed execution failure after adapter validation; no new retry loop |
| Terminal member execution failure | Existing fallback to eligible unattempted credentials |
| All eligible members fail | Existing provider failure; orchestrator determines fallback or aggregate outcome |
| Cancellation | Propagate cancellation and release reservations/resources; no retry or fallback |

Each physical attempt, including retries, consumes the configured member permits. ProtocolFailure is already an ExecutionFailure subclass. A valid empty or partial Search result is success and does not trigger member fallback. Independent Valyu pools may overcommit a shared upstream quota; operators allocate limits across categories. Cross-category sharing is deferred to issue #119. Local request limits are not billing limits. Backoff does not guarantee replenishment of exhausted credits.

## 4. Vendor response validation

Validate documented business outcomes in addition to HTTP status. Verify exact field names, types, status values and optionality against official schemas and live smoke before finalizing fixtures. Do not invent vendor conventions.

### 4.1 Nimble

- Search: require object envelope and results array. Missing/wrong-type envelope or documented business failure raises ExecutionFailure. Valid arrays, including empty arrays, proceed to candidate mapping. Ignore unsolicited answers and full page bodies.
- Extract: require documented success status, correct data envelope and nonblank textual Markdown. Explicit failed status, absent/malformed required fields or incompatible echoed URL raises ExecutionFailure. Synchronous extraction only; no polling or extra attempts inside the adapter.

### 4.2 Context.dev

- Search: require documented result array and successful envelope; invalid envelopes or business failures raise ExecutionFailure. Ignore unsolicited content/highlights.
- Scrape: require the documented Markdown result, markdown.success true and nonblank textual markdown.data. HTTP success or success of another output format does not establish Markdown success.
- Validate returned URL where documented. If the successful single-URL response does not echo an identity, association by the request contract is acceptable only after verifying that contract; do not fabricate an echoed URL. Explicit incompatible identity fails.

### 4.3 Valyu Web and Academic Search

- Require object envelope, exact boolean success true and results array. Missing, false or wrong-type success and malformed arrays are failures, not empty success.
- Valid arrays with nonfatal warnings preserve usable results. Valid empty/partial arrays are successful.
- Web uses the existing failure helper; Academic uses protocol_failure. Academic validates documented paper/source metadata and never maps generic proprietary records as papers.

### 4.4 Valyu Contents

- Require success true, valid results array, matching requested URL, documented per-result success and nonblank textual content.
- Missing matching result, invalid/failed status, blank content or incompatible returned/final URL raises ExecutionFailure. Do not choose the first item without matching identity.
- Use existing normalized URL matching where compatible; verify precise per-result status schema in live smoke. Do not introduce new redirect-equivalence rules or bypass admission.

## 5. Candidate handling

### Web Search

Use existing require_object, non_empty_string, optional_string and CandidateCounts where suitable. Reject malformed records and absent/blank/wrong-type URLs. Missing/null optional textual metadata defaults to empty string; wrong non-null types follow existing Web adapter validation. Preserve order. Orchestration retains normalization, URL validity, deduplication, title fallback and admission. Map only documented title/snippet metadata; raw_content and content stay empty regardless of upstream body text. No automatic Fetch or cleaning. Never fabricate discovery metadata.

### Academic Valyu

Use existing as_mapping, text, parse_iso_date, string_tuple, nonnegative_int, map_paper_candidates and reject_item helpers where suitable. Reject non-paper or malformed candidates, missing/blank/wrong-type result ID, missing title or invalid landing URL. Use source valyu and the actual upstream result id as source_id; never substitute a transaction ID, response position, or synthesized identifier. An opaque or chunk-level result ID is not a reason to reject an otherwise valid paper candidate; whole-paper granularity and cross-query ID stability are not required. Map DOI/arXiv ID only from explicit metadata or unambiguous identifier URLs with existing normalizers. Optional missing/invalid metadata defaults to empty or None as appropriate; omit unverifiable identifiers rather than pass malformed values into aggregation. Existing identity conflict handling is unchanged. Do not map generic content/description into abstract unless explicitly established as the actual abstract. Do not issue per-hit enrichment calls; existing optional OA enrichment continues unchanged.

### Common

Reject individual invalid candidates rather than the entire valid array. A valid empty or all-rejected array returns []; partial success returns surviving records. Report candidate counts and preserve accepted order. Neither empty nor partial success causes credential switching. Missing strong paper IDs may reduce deduplication within or across providers; distinct Valyu result IDs with insufficient bibliographic evidence can leave duplicate papers. Sparse metadata is an accepted quality limitation.

## 6. Fetch and aggregate outcomes

Only return a nonempty textual URLFetchCandidate associated with the requested admitted URL. Explicit mismatched identity, provider business failure or missing content is an execution failure. Do not treat a business error string as Markdown. Reuse existing scheduler reservations and member/provider fallback. Existing Fetch orchestrator retains body judgment, cleaning, focus and storage. Adapter success does not guarantee final content acceptance. Search never triggers this Fetch pipeline.

Preserve existing partial-success, all-provider-failure, output writing, CLI exit and MCP public error contracts. No failed/mismatched Fetch content may populate another URL's body state.

## 7. Observability and redaction

Use existing diagnostics categories (decode, invalid_envelope, provider_response; success/error/unknown semantic outcomes), safe_diagnostic_fields, best_effort_diagnostics and selected_error_fields where appropriate. Select only known scalar provider status/code/message fields, with existing truncation/redaction. Never expose secrets, arbitrary nested payloads, raw headers or unbounded upstream bodies in custom diagnostics. Diagnostic-only errors must not invalidate valid results or swallow cancellation.

Emit existing provider_candidates_summary for parsed arrays with correct stage/adapter phase, counts and allowed rejection reasons; retain paper_candidate_rejected where applicable. Existing provider/category/member attribution, request/response previews and redaction remain unchanged. No new event taxonomy, diagnostic schema or public billing fields. Fixtures and live smoke summaries contain no actual authentication values.

## 8. Acceptance and scope

Verify these cases in the companion testing spec. No modifications to errors.py, retry.py, credential_pool.py, rate_limit.py, concurrency.py, providers/http.py, shared diagnostics, orchestrators, models, CLI or MCP production code. Any verified upstream incompatibility requiring a material scope change returns to architecture review. No implementation or live-provider execution is part of this design step.
