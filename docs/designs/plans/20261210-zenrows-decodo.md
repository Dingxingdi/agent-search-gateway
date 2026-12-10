# ZenRows Fetch + Extract and Decodo Web Data API Implementation Plan

**Goal:** Replace ZenRows and Decodo with current native Search and Markdown Fetch integrations, retaining their existing provider IDs and shared gateway behavior.

**Architecture:** [docs/designs/architectures/20261210-zenrows-decodo.md](../architectures/20261210-zenrows-decodo.md)

**Error handling:** [docs/designs/error-handlings/20261210-zenrows-decodo.md](../error-handlings/20261210-zenrows-decodo.md)

**Testing:** [docs/designs/testings/20261210-zenrows-decodo.md](../testings/20261210-zenrows-decodo.md)

---

## Execution context

- Date: 2026-12-10.
- Worktree: /home/agent/agent-search-gateway/.worktrees/design-zenrows-decodo-20261210.
- Branch: design-zenrows-decodo-20261210. Continue in this worktree; do not create another or switch/reset a shared checkout.
- Planning HEAD: e925a23, containing the three supplied specs.
- Production baseline: 634c16c (v5.1.0).
- Global instructions were loaded through LocalHost. No project-root, worktree-root, or deeper AGENTS.md was found in the inspected task tree. Reload applicable instructions if the executing session has not already loaded them.
- Restore CODEXPRO_TOOL_*_PROXY only in the per-command environment when network verification requires it; never print proxy values or change global proxy configuration.
- All paths below are relative to the worktree unless explicitly absolute. All deliverables remain there. Use explicit LocalHost workspace IDs, exact-file staging, and expected_sha256 when editing existing files. Leave .ai-bridge, other worktrees, user configuration, and existing daemon processes alone.
- This document is a plan. Its unchecked execution steps do not claim implementation, offline test success, or live API success.

Issue [#22](https://github.com/Dingxingdi/agent-search-gateway/issues/22) originally proposed a separate ZenRows SERP endpoint. The supplied architecture supersedes that mechanism with Fetch + Extract at the same /v1/ endpoint. Follow the supplied architecture: do not introduce a second endpoint option.

### Implementation boundaries

Production changes are confined to:

1. src/agent_search_gateway/providers/web/zenrows.py — replace its entire implementation.
2. src/agent_search_gateway/providers/web/decodo.py — replace its entire implementation.
3. src/agent_search_gateway/providers/defaults.py — enable ZenRows Search in its existing registration.

The replacement is built from the current contracts and new tests. Remove old API-specific code and assertions; do not preserve a dormant legacy implementation or add compatibility fallbacks. Keep class names, constructor arguments, provider IDs, registration order, required authentication, and the sole provider option api_url.

Reuse the existing configuration, SecretValue, HTTP executor, retry policy, credential pools, member gates, URL admission, scheduler, persistence, and Fetch LLM pipeline. No dependency/version changes, new public options, shared production edits, HTML conversion, polling, network redirect resolution, alternate engine, pagination, account quota polling, or CLI/MCP/socket changes.

### Current code facts that constrain the implementation

| Boundary | Verified code and consequence |
|---|---|
| Adapter construction | runtime.py::_web_adapter passes name, secret, http_executor and member options. Both new constructors keep the keyword arguments name and api_url (strings), secret (a SecretValue), and http_executor (an HttpRequester). |
| Search result | contracts.py::KeywordSearchHit is a frozen value object: url, title="", snippet="", raw_content="", content="". Populate only the first three fields. |
| Fetch result | contracts.py::URLFetchCandidate contains raw_content and content; it has no URL/status field. Return identical Markdown text in both fields. |
| URL identity | search_result_urls.py::unwrap_search_result_url handles absolute Google /goto wrappers. Direct-target wrappers unwrap, recognized CAES tokens remain opaque, and invalid recognized wrappers are rejected. The adapter only supplies the narrowly required Google origin for exact /goto? results. |
| Request arguments | common.py::HttpRequester has request_json and request_text, but their protocol signatures do not expose params. Build the complete ZenRows URL using nested URL encoding. Do not expand the protocol because the concrete executor happens to accept params. |
| JSON diagnostics | request_json supports response_diagnostics and preview_bodies=False. Its diagnostics callback is best effort. Keep functional envelope validation in the adapter's actual parser. |
| Text diagnostics | request_text returns str and supports response_diagnostics, not response_inspector, response_decoder, or preview_bodies. A diagnostic callback cannot functionally reject a Fetch response. Do not use callback side effects to recover headers or drive acceptance. |
| Config validation | Existing resolver/constructor rules reject missing active secrets and invalid nonempty-string/member-policy values. They do not implement general URL scheme/host validation. Preserve this existing policy; do not add a new URL validator or registration hook. An omitted required api_url can fail during existing adapter construction. |
| Disabled examples | Both flags false means resolved credentials=(); missing environment variables are not resolved. Validate raw example fields separately from explicitly enabled credential resolution. |
| Shared pool | Runtime creates one PooledWebProvider per logical provider and places the same object in enabled Search/Fetch lists. No new pool or stage gate is needed. |
| Provider selection | --provider filters Search commands. url-fetch has no --provider. Use a configuration with only the intended Fetch provider enabled when proving live dispatch. |
| Acceptance transport | The old endpoint-to-response mapping helper strips query parameters. ZenRows operations share /v1/, so use a small test-local handler that distinguishes extract=auto from response_type=markdown. |

### Confirmed file map

| Action | Exact paths | Responsibility |
|---|---|---|
| Replace | src/agent_search_gateway/providers/web/zenrows.py; src/agent_search_gateway/providers/web/decodo.py | Native requests, strict envelopes, per-record mapping, native Markdown, adapter-local diagnostics. |
| Modify | src/agent_search_gateway/providers/defaults.py | ZenRows ProviderCapabilities(search=True, fetch=True), retaining all other registration properties. |
| Replace/extend | tests/providers/web/test_zenrows.py; tests/providers/web/test_decodo.py | Current request, parsing, text, failure, and representative real-executor contracts. |
| Modify | tests/providers/web/test_search_result_tolerance.py | Replace legacy Decodo envelopes/records and add ZenRows/current Decodo cases to candidate-count and diagnostic coverage. |
| Modify | tests/providers/test_registry.py; tests/unit/test_config_web_providers.py; tests/runtime/test_runtime_assembly.py | Capabilities, existing validation semantics, stage switches, pool assembly and shared member accounting. |
| Modify | config.example.toml; README.md; docs/public-interface.md; docs/provider-rate-limits.md; tests/docs/test_documented_config.py | Opt-in examples, migration/usage guidance, accurate limits and dates, executable documentation contracts. |
| Create | tests/acceptance/test_zenrows_decodo.py | Real Runtime/daemon/CLI behavior with MockTransport, URL admission, Fetch state and fallback. |
| Create | tests/integration/test_live_zenrows_decodo.py | Four isolated opt-in real API checks with safe per-operation evidence. |
| Create | tests/unit/test_zenrows_decodo_live_evidence.py | Offline tests proving that the live evidence checks reject false positives. |
| Read/reuse | tests/support/http.py; tests/support/web_diagnostics.py; tests/support/logging.py; tests/acceptance/test_search_cost_arxiv_proxy_cli.py; tests/acceptance/test_apify.py; tests/integration/test_live_apify.py; tests/integration/_live_nimble_context_valyu.py | Existing test infrastructure and lifecycle patterns. Check the exact exported helpers before using them. |

No new fixture directory is needed by default: synthetic inline envelopes and text are sufficient. The baseline has no tests/fixtures/providers/zenrows or tests/fixtures/providers/decodo directories. Add sanitized fixture files only if a verified response shape cannot be explained clearly inline. Do not copy real supplier payloads.

### TDD and verification convention

For each behavior row in a task, perform Steps 1–5 before moving to the next row: write one focused test, observe the intended assertion failure, add minimal code, verify, then refactor. Use genuine behavior assertions and real adapters; use HTTPX MockTransport to isolate the network. Never add test-only methods to production code.

An already satisfied shared invariant is a regression check, not a reason to manufacture a failure or change shared production code. Red is required before implementing changed behavior. Tests must fail for the requested missing behavior, not broken imports, typos, fixture mistakes, or unrelated environment errors.

Commands below run from the worktree. The per-task full suite means the affected component suite shown there. Run the repository-wide offline and packaging gates once at the final checkpoint, and repeat only when a concrete change invalidates that evidence. Do not run the entire live directory.

## Task 1: Replace ZenRows with native Search and Fetch happy paths

**Files:**

- Replace: src/agent_search_gateway/providers/web/zenrows.py.
- Replace: tests/providers/web/test_zenrows.py.
- Read: src/agent_search_gateway/providers/web/common.py; src/agent_search_gateway/providers/contracts.py; tests/support/http.py.
- Docs: architecture §§3, 6; testing ZS1–ZS4, F1, F3, F9–F10; references R1–R3 below.

- [ ] **Step 1: Write the failing test**

Start with test_zenrows_search_uses_native_extract. Construct the real adapter with RecordingHttpExecutor and a synthetic complete-enough response containing html plus parsed.organic_results, unrelated groups, and two ordered url/title/snippet records. Call search with a query such as "异步 C++ & x=50%?" and compare the complete list to KeywordSearchHit values with empty body fields.

Independently decode the outer URL and its nested Google URL. Assert method GET, stage search, configured origin plus exactly /v1/, and the exact parameter set {apikey, url, mode, extract}. The nested Google URL must be https://www.google.com/search with only q equal to the original query after decoding. No language, country, result count, page, or body.

After that cycle, add test_zenrows_fetch_uses_native_markdown, using a normalized URL containing its own query/escaped characters and a nonblank Markdown response. Assert GET /v1/, stage fetch, the exact outer set {apikey, url, mode, response_type}, mode=auto, response_type=markdown, no JSON body or extra headers, and exact text in both candidate fields.

Parameterize each operation over origins with/without a trailing slash and representative query characters. Keep expected values independent of production URL-building helpers.

- [ ] **Step 2: Run the test to verify it fails**

Run each selected test as it is added:

~~~bash
uv run --locked --extra mcp pytest tests/providers/web/test_zenrows.py::test_zenrows_search_uses_native_extract -v
uv run --locked --extra mcp pytest tests/providers/web/test_zenrows.py::test_zenrows_fetch_uses_native_markdown -v
~~~

Expected: the Search contract is missing; the old Fetch request lacks mode=auto and uses the old trailing-path expectation. Verify these actual mismatches before replacing code.

- [ ] **Step 3: Implement the minimum current contract**

Remove the old module implementation and API-specific tests, retaining the public class/constructor identity. Implement fresh:

~~~text
constructor:
    validate api_url with the existing configured_string rule
    retain name, origin, SecretValue, HttpRequester

search(query):
    google_url = fixed Google search origin/path + urlencode({"q": query})
    request_url = endpoint(origin, "/v1/") with separately encoded
                  apikey, google_url, mode="auto", extract="auto"
    payload = request_json("GET", request_url, stage="search", preview_bodies=False)
    require response object -> parsed object -> organic_results list
    map ordered organic records to KeywordSearchHit
    return metadata-only hits

fetch(normalized_url):
    request_url = same endpoint with apikey, str(normalized_url),
                  mode="auto", response_type="markdown"
    markdown = request_text("GET", request_url, stage="fetch")
    require nonblank string
    return URLFetchCandidate(raw_content=markdown, content=markdown)
~~~

Use the shared endpoint/validators and existing candidate helpers where applicable. Keep the original nonblank text, including surrounding formatting; validation may inspect strip() without replacing the returned content. Reveal the secret only while constructing a request. The two replacement operations are completed in this task before taking a checkpoint; do not commit a half-replaced provider.

- [ ] **Step 4: Verify green and the affected suite**

~~~bash
uv run --locked --extra mcp pytest tests/providers/web/test_zenrows.py -v
uv run --locked --extra mcp pytest tests/providers/test_registry.py -v
~~~

Expected: current adapter tests pass; the existing fetch-only registry assertion still passes at this intermediate point and will deliberately change in Task 6. No adapter invokes another HTTP request for parsing or redirects.

- [ ] **Step 5: Refactor while green**

Keep URL construction in a small adapter-local helper only if Search and Fetch need the same code. Do not add generic endpoint abstractions or modify common.py. Re-run the ZenRows module after a refactor.

## Task 2: ZenRows envelope tolerance, narrow goto handling, and candidate accounting

**Files:**

- Modify: src/agent_search_gateway/providers/web/zenrows.py.
- Modify: tests/providers/web/test_zenrows.py; tests/providers/web/test_search_result_tolerance.py.
- Read: src/agent_search_gateway/providers/diagnostics.py; src/agent_search_gateway/search_result_urls.py.
- Docs: error handling §§4, 7; testing ZS5–ZS12 and §3.

- [ ] **Step 1: Write the failing test**

Add the following test-sized cases individually:

| Proposed test | Setup and expected result |
|---|---|
| test_zenrows_search_absolutizes_only_exact_relative_goto | Return /goto?url=<encoded destination>, a relative goto carrying a valid synthetic opaque token from the existing URL tests, absolute URLs, /other?url=..., //other.example/path, and /goto-other?... . Only a string beginning exactly /goto? gets https://www.google.com prepended; preserve every remaining character. Absolute wrappers remain wrappers at the adapter boundary. |
| test_zenrows_search_rejects_malformed_envelope | Non-object root, missing/null/non-object parsed, missing/null/non-list organic_results each raise ExecutionFailure; none become []. |
| test_zenrows_search_returns_metadata_only | Ignore html, AI overview, shopping, related questions, and record body-like fields. Missing/null title/snippet become ""; wrong non-null types cause only that record to be skipped. |
| test_zenrows_search_preserves_valid_records_and_counts | Mixed non-object/missing URL/blank URL/non-string URL/bad metadata records preserve the valid order and correct rejection counts. Valid empty and all-rejected lists return []. |
| test_zenrows_search_reports_documented_failure | Use only a documented error discriminator from R4; reject an actual provider-error envelope with safe scalar diagnostics. Do not treat arbitrary fields inside organic records as API failures. |

Add a ZenRows factory/envelope to the applicable generic candidate-count/tolerance cases. Absolute URLs in the generic matrix retain rewritten=0; each accepted relative-prefix rewrite increments the adapter-local rewritten count once. Central destination unwrapping and rejection counts are verified separately in Task 8.

- [ ] **Step 2: Verify the intended failures**

~~~bash
uv run --locked --extra mcp pytest tests/providers/web/test_zenrows.py -k 'goto or envelope or metadata or counts or documented_failure' -v
uv run --locked --extra mcp pytest tests/providers/web/test_search_result_tolerance.py -k zenrows -v
~~~

Expected: each newly required mapping, failure distinction, or accounting assertion fails before its code is added. Pure shared invariants that already hold remain green without implementation churn.

- [ ] **Step 3: Implement the minimal adapter-local parsing**

Use require_object, require_list, non_empty_string, optional_string, failure, and CandidateCounts/candidate_rejection_reason. Enforce the outer envelope before iterating. Catch only the existing per-record ExecutionFailure while mapping, skip that record, and continue; propagate cancellation.

Use an adapter-local record loop for ZenRows so the narrow prefix transformation and CandidateCounts remain in one place. Validate with the common helpers, construct a new frozen KeywordSearchHit, and use counts.accept(rewritten=was_relative_goto). Log one candidate summary after the loop. Do not prefilter invalid items, mutate upstream records, or expand the shared helper's signature.

Separate an envelope validator from the response diagnostics callback so the callback can classify the same documented envelope without logging a second candidate summary. Functional validation must not depend on the callback succeeding.

- [ ] **Step 4: Verify green**

~~~bash
uv run --locked --extra mcp pytest tests/providers/web/test_zenrows.py -v
uv run --locked --extra mcp pytest tests/providers/web/test_search_result_tolerance.py -v
~~~

Expected: valid empty/partial results stay successful, malformed envelopes fail, all existing unrelated adapter tolerance cases pass, and adapter mapping makes one intended request.

- [ ] **Step 5: Refactor while green**

Remove duplicated envelope checks only within zenrows.py. Keep central URL helpers untouched. Re-run the same suites if refactored.

## Task 3: Replace Decodo with `Bearer` Web Data API requests and direct Markdown

**Files:**

- Replace: src/agent_search_gateway/providers/web/decodo.py.
- Replace: tests/providers/web/test_decodo.py.
- Modify: tests/providers/web/test_search_result_tolerance.py::_decodo_payload and Decodo-specific parameter rows.
- Docs: architecture §§3, 6; testing DS1–DS4, F2–F3, F9–F10; references R5–R7.

- [ ] **Step 1: Write the failing test**

First add test_decodo_search_uses_web_data_api, with status="done" and search_results entries containing link/title/description. Call the real adapter with an unchanged Unicode/punctuation query. Assert POST at configured origin + /v1/search, stage search, the documented `Bearer` authorization scheme using the synthetic SecretValue, JSON body exactly {"query": original_query}, and ordered metadata-only hits.

Next add test_decodo_fetch_uses_web_data_api_markdown. Assert POST /v1/scrape, stage fetch, the same `Bearer` authentication, JSON body exactly {"url": str(normalized_url), "markdown": True}, and an unchanged nonblank text response in both candidate fields. Parameterize origins with/without a trailing slash.

- [ ] **Step 2: Verify red**

~~~bash
uv run --locked --extra mcp pytest tests/providers/web/test_decodo.py::test_decodo_search_uses_web_data_api -v
uv run --locked --extra mcp pytest tests/providers/web/test_decodo.py::test_decodo_fetch_uses_web_data_api_markdown -v
~~~

Expected: the old /v2/scrape, `Basic` authentication, Google template request, and nested parser do not satisfy the new assertions. Observe each mismatch before replacing the corresponding behavior.

- [ ] **Step 3: Implement the minimum replacement**

Delete the old implementation and old nested-status/template tests. Retain the public constructor identity with HttpRequester and existing configured_string behavior.

~~~text
search(query):
    POST endpoint(origin, "/v1/search")
         headers=authorization_headers_from_secret
         body={"query": query}, stage="search", preview_bodies=False
    require object and status == "done"
    select and validate the ranked array (Task 4 completes the decision matrix)
    map link -> url, title -> title, description -> snippet
    leave body fields empty

fetch(normalized_url):
    POST endpoint(origin, "/v1/scrape")
         same `Bearer` header
         body={"url": str(normalized_url), "markdown": True}, stage="fetch"
    require nonblank response text
    return URLFetchCandidate(markdown, markdown)
~~~

Do not set target, parse, headless, proxy_pool, main_content, successful_status_codes, localization, page, limit, or any legacy field. Do not truncate query input or reinterpret the configured key as a `Basic` token.

Replace _decodo_payload with a current envelope and update its records from url/desc to link/description wherever the test specifically models Decodo. Remove the nested results/status_code=12000/inner-status expectations only for Decodo. Leave Parallel, TinyFish, and every unrelated provider fixture/assertion intact. Generic records shared by several adapters may carry both url/link and snippet/description.

- [ ] **Step 4: Verify green and shared tolerance**

~~~bash
uv run --locked --extra mcp pytest tests/providers/web/test_decodo.py -v
uv run --locked --extra mcp pytest tests/providers/web/test_search_result_tolerance.py -v
~~~

Expected: new native requests and mapping pass; no remaining Decodo test requires a legacy success envelope or `Basic` authentication. Existing provider cases stay green.

- [ ] **Step 5: Refactor while green**

Use a small header property/helper and existing validators. Reuse keyword_hits_from_results with url_key="link": project each dict into fresh link/title/snippet fields without filtering invalid items, preserve non-dict items and cardinality, and retain the original description type for validation. Do not broaden common.py.

## Task 4: Decodo status and ranked-array precedence

**Files:**

- Modify: src/agent_search_gateway/providers/web/decodo.py.
- Modify: tests/providers/web/test_decodo.py; tests/providers/web/test_search_result_tolerance.py.
- Docs: error handling §5; testing DS5–DS13.

- [ ] **Step 1: Write one failing behavior at a time**

| Proposed test | Setup/action/expected outcome |
|---|---|
| test_decodo_search_accepts_current_array_variants | status="done" with either search_results or organic produces the same link/title/description mapping. |
| test_decodo_search_prefers_present_search_results | Both keys exist: populated and empty search_results each take precedence over organic. |
| test_decodo_search_rejects_malformed_preferred_array | Preferred key is null, scalar, or object while organic is valid: fail instead of silently falling back. |
| test_decodo_search_requires_done_status | Missing, null, wrong-type, failed, pending, and unknown statuses fail without polling or another adapter request. A failed response with a scalar message is provider_response; malformed status/envelope is invalid_envelope. |
| test_decodo_search_requires_a_ranked_array | Neither key, invalid selected organic, or non-object root fails rather than returning []. |
| test_decodo_search_skips_only_invalid_records | Mixed malformed link/title/description values preserve valid order and counts. Missing/null optional metadata becomes "". Empty/all-rejected arrays return []. |
| test_decodo_search_does_not_truncate_query | A query longer than the documented upstream cap is sent unchanged; synthetic upstream rejection takes the ordinary failure path. |
| test_decodo_search_ignores_unrelated_result_fields | rank, original_link, outline, extensions, top_stories and answer_box do not become hits or page bodies. |

Use real HttpJsonExecutor + MockTransport for HTTP-200 business failure and diagnostic checks; lightweight RecordingHttpExecutor suffices for pure mapping/request shape.

- [ ] **Step 2: Verify the targeted failures**

~~~bash
uv run --locked --extra mcp pytest tests/providers/web/test_decodo.py -k 'variants or prefers or malformed or requires or skips or truncate or unrelated' -v
~~~

Expected: any uncovered status/precedence case fails for that behavior, with no fixture/import errors. Existing correct cases are retained as regression evidence.

- [ ] **Step 3: Implement the minimal decision tree**

~~~text
require response object
require status to be a valid string
if status != "done":
    raise typed failure
    use provider_response for documented failed status
    include only safe documented scalar diagnostics

if "search_results" in response:
    results = require_list(response["search_results"])
else:
    results = require_list(response.get("organic"))

for each result in results, in original order:
    require object and nonblank string link
    optional_string(title), optional_string(description)
    isolated invalid record -> count rejection and continue
    otherwise -> KeywordSearchHit(link, title, description)
return hits, including valid empty list
~~~

Use key presence, not truthiness or an "or" expression. The current direct official page documents failed; an older Context7 snapshot still says faulted. The strict success predicate remains status=="done", so unknown values are rejected without inventing compatibility behavior. Do not use the older snapshot to drop search_results support.

- [ ] **Step 4: Verify green**

~~~bash
uv run --locked --extra mcp pytest tests/providers/web/test_decodo.py tests/providers/web/test_search_result_tolerance.py -v
~~~

Expected: both documented current variants pass, preferred malformed data cannot be concealed, valid empty data is successful, and metadata remains body-free.

- [ ] **Step 5: Refactor while green**

Share only the adapter's pure envelope selection between actual parsing and diagnostics. Do not make diagnostic classification a prerequisite for success or log the same candidate set twice.

## Task 5: Native text failure boundaries, transport reuse, and secret redaction

**Files:**

- Modify: tests/providers/web/test_zenrows.py; tests/providers/web/test_decodo.py; tests/providers/web/test_search_result_tolerance.py.
- Modify if a new failing adapter contract requires it: src/agent_search_gateway/providers/web/zenrows.py; src/agent_search_gateway/providers/web/decodo.py.
- Read/reuse: tests/support/web_diagnostics.py; tests/support/logging.py; tests/providers/test_http_executor.py; tests/providers/test_bounded_http_executor.py.
- Docs: error handling §§3, 6–7; testing F4–F8, F11, §2.4.

- [ ] **Step 1: Write focused failing tests or existing-policy regressions**

| Test family | Required assertion |
|---|---|
| Native text validation | Blank/whitespace response and HTTP 204 never yield a candidate; valid Markdown containing JSON/code remains accepted unchanged. No JSON-looking-text heuristic. |
| Outer failure | HTTP 401/402/403/404 with a body cannot produce Search hits or a Fetch candidate and does not retry the same member at transport level. Keep ZenRows 402 AUTH004 separate from 429. |
| Bounded retry | Representative 408/429/5xx then success and exhaustion use the configured attempt count; include Decodo outer 612/613 under the existing numeric >=500 rule. No provider-specific retry policy or rendering escalation. |
| Transport/cancellation | Representative timeout/connection failure follows the shared policy; asyncio cancellation propagates and does not trigger another call/member. |
| Decode and envelopes | Invalid JSON Search is the executor's PROTOCOL_ERROR; adapter envelope/business failures retain their existing typed failure and diagnostic category. |
| Safe diagnostics | Correct semantic/response fields and CandidateCounts for empty, partial, malformed, and provider-error responses; diagnostic-only RuntimeError cannot corrupt success; cancellation is not swallowed. |
| Redaction | At DEBUG, synthetic keys, `Bearer` values, full authenticated ZenRows URLs, and encoded key variants are absent from formatted logs and surfaced failure messages. Search previews are suppressed; no adapter body dumps. |

Use HttpJsonExecutor with an actual AsyncClient(MockTransport(...)) for these behaviors. Set bounded short/zero test backoffs, register a synthetic key with the real SecretRedactor as Runtime would, and assert meaningful result/error/attempt observations. Reuse assert_text_fetch_diagnostics for its compatible cases.

Do not duplicate the full generic transport matrix. Do not add a response inspector to TextRequester, pass unsupported arguments, or expect a diagnostics callback to throw a functional Fetch error.

**F11 is a contract gate:** current documentation demonstrates direct Markdown, while generic Decodo scrape examples describe a different JSON representation. In Task 10 observe the actual Markdown response and any documented target/error signal. A verified vendor envelope or unfinished/error response must not count as accepted page content. A material discrepancy requires reconciling the design and adding its failing adapter-local test before claiming completion. No undocumented header/body signature, arbitrary page-text matching, or alternate request format may be invented to pass this case.

- [ ] **Step 2: Run focused failures**

~~~bash
uv run --locked --extra mcp pytest tests/providers/web/test_zenrows.py tests/providers/web/test_decodo.py -k 'empty or http or retry or timeout or cancellation or diagnostic or redaction or markdown' -v
uv run --locked --extra mcp pytest tests/providers/web/test_search_result_tolerance.py -k 'zenrows or decodo' -v
~~~

Expected: missing adapter validation/classification fails precisely. Tests of existing transport behavior may already pass; preserve them without changing shared infrastructure.

- [ ] **Step 3: Implement only demonstrated adapter changes**

Use failure with stable local messages; select safe documented scalar fields with safe_diagnostic_fields/best_effort_diagnostics. Ensure actual parsing still rejects malformed envelopes if diagnostics throw. Let the executor perform non-2xx rejection, JSON decoding, Retry-After, retries and timeouts.

Do not classify 612/613 by adding new shared error enums or expanding shared diagnostic validation. Do not persist or log raw response bodies or authenticated URLs. Keep conditional F11 work bounded by verified evidence and the architecture.

- [ ] **Step 4: Verify green and transport regressions**

~~~bash
uv run --locked --extra mcp pytest tests/providers/web/test_zenrows.py tests/providers/web/test_decodo.py tests/providers/web/test_search_result_tolerance.py -v
uv run --locked --extra mcp pytest tests/providers/test_http_executor.py tests/providers/test_bounded_http_executor.py -v
~~~

Expected: focused adapter tests and generic transport suites pass. The adapter makes no independent retry, redirect probe, or token-decoding network call.

- [ ] **Step 5: Refactor while green**

Keep diagnostics pure and small. Remove duplicate tests that merely mirror generic retry implementation. Re-run affected suites after any cleanup.

## Task 6: Register ZenRows Search and verify existing config/runtime assembly

**Files:**

- Modify: src/agent_search_gateway/providers/defaults.py::build_default_registry.
- Modify: tests/providers/test_registry.py::test_default_registry_preserves_existing_provider_contracts.
- Modify: tests/unit/test_config_web_providers.py.
- Modify: tests/runtime/test_runtime_assembly.py.
- Read: src/agent_search_gateway/config.py; src/agent_search_gateway/runtime.py; src/agent_search_gateway/providers/registry.py.
- Docs: architecture §§4–6; testing §3 and A11–A12.

- [ ] **Step 1: Write the failing capability/config tests**

Change the existing ZenRows capability expectations from (False, True) to (True, True) in the registry test and all-provider runtime matrix. Remove only ("zenrows", "enable_search") from the unsupported-capability test.

Extend the keyed-provider config cases with ZenRows and Decodo and add missing focused rows:

- Search-only, Fetch-only, both enabled, both disabled.
- Active missing key/empty key-env/member list failures; disabled provider does not resolve a missing secret and has empty resolved credentials.
- Existing empty/wrong-type api_url and invalid member-limit behavior; custom nonblank origins remain configurable. Do not assert a new strict URL policy.
- Multiple credentials retain order; an invalid later active member is not silently ignored.
- Unknown options, including a proposed second endpoint, are rejected.
- credential_strategy, use_proxy, max_concurrency and rate_limits retain existing semantics.

Runtime assertions must show each enabled Search/Fetch facade is the same logical pool, contains the real expected adapter types, and closes owned clients. Reuse the existing shared-gate tests and keep behavior-specific concurrent dispatch for Task 9.

- [ ] **Step 2: Verify red**

~~~bash
uv run --locked --extra mcp pytest tests/providers/test_registry.py -v
uv run --locked --extra mcp pytest tests/unit/test_config_web_providers.py -k 'zenrows or decodo' -v
uv run --locked --extra mcp pytest tests/runtime/test_runtime_assembly.py -k 'enabled_adapters or logical_provider or share_one_rate_gate' -v
~~~

Expected: ZenRows capability/enablement assertions fail while its registration is fetch-only. Decodo's pre-existing dual capability and shared config behavior remain regression checks.

- [ ] **Step 3: Make the minimal production change**

Set ZenRows ProviderCapabilities(search=True, fetch=True) in its existing registration. Preserve its factory, position, required-key policy and allowed_config_keys=frozenset({"api_url"}). Leave the Decodo registration unchanged.

Do not add validate_config hooks: these are explicit registration fields, not auto-discovered adapter methods, and the supplied design keeps existing config semantics. Do not edit shared config.py, runtime.py, registry.py, pool or gate code to satisfy new tests.

- [ ] **Step 4: Verify the complete affected suites**

~~~bash
uv run --locked --extra mcp pytest tests/providers/test_registry.py tests/unit/test_config_web_providers.py tests/runtime/test_runtime_assembly.py -v
uv run --locked --extra mcp pytest tests/runtime/test_pooled_providers.py tests/runtime/test_provider_proxy.py -v
~~~

Expected: all pass. Registration counts/order and unrelated providers remain identical. Search and Fetch use the same existing logical provider/pool and member policies.

- [ ] **Step 5: Refactor tests only where useful**

Use existing parameter groups instead of duplicating whole config/runtime test harnesses. Keep enabled behavior separate from disabled/default-example behavior. Re-run any changed test module.

## Task 7: Publish opt-in examples and current usage/rate documentation

**Files:**

- Modify: config.example.toml; README.md; docs/public-interface.md; docs/provider-rate-limits.md.
- Modify: tests/docs/test_documented_config.py.
- Docs: architecture §§3, 6–7; error handling §§2–3; testing §3; references R1–R11.

- [ ] **Step 1: Write failing documentation contracts**

Assert both provider tables exist with both flags false, credentials-array layout, current origins/env names, and their documented member gates. Check raw TOML even while disabled, then make an explicitly enabled copy before asserting resolved credentials or secrets.

Update these existing contracts deliberately:

- test_example_provider_selection_omits_only_requested_templates: example provider count changes from 26 to 28.
- test_example_config_and_readme_document_all_new_provider_contracts: omitted providers become only ScrapingDog/ScrapeGraphAI; ZenRows capabilities and README row become yes/yes. Separate capabilities from example flags. Do not index disabled resolved credentials.
- test_new_web_provider_examples_are_disabled_and_complete and opt-in capability tests: include the two entries with their limits; do not reuse an exact endpoint/env-only member-shape expectation unchanged.
- test_example_input_limits_and_provider_rate_policies: verify the new gates through raw TOML or an enabled copy; its disabled-provider skip otherwise misses them.
- test_documented_rate_reference_covers_registered_non_llm_providers: only ZenRows/Decodo review dates change to 2026-12-10. Keep 37 unique names, 38 registrations, and registry sizes [30, 7, 1].
- Add a focused assertion that the optional-provider appendix contains only scrapingdog and scrapegraphai templates.
- Preserve test_example_timeout_does_not_change_runtime_default and unrelated document dates/settings.

- [ ] **Step 2: Verify red**

~~~bash
uv run --locked --extra mcp pytest tests/docs/test_documented_config.py -v
~~~

Expected: missing examples, old capability row, old dates or appendix membership fail. Do not "fix" disabled credentials by turning examples on.

- [ ] **Step 3: Update only current configuration and docs**

Add the following member-scoped examples:

~~~toml
[web_providers.zenrows]
enable_search = false
enable_fetch = false

[[web_providers.zenrows.credentials]]
api_url = "https://api.zenrows.com"
api_key_env = "ZENROWS_API_KEY"
max_concurrency = 5

[web_providers.decodo]
enable_search = false
enable_fetch = false

[[web_providers.decodo.credentials]]
api_url = "https://data.decodo.com"
api_key_env = "DECODO_API_KEY"
rate_limits = [{ requests = 10, period_seconds = 1 }]
~~~

Explain how to append another credentials member and use existing credential_strategy/use_proxy fields. Variable names are examples resolved through api_key_env, never hardcoded adapter lookups.

Update the README capability/omission statements, public interface guidance and rate rows/appendix:

- Both providers support independent Search and Fetch; Search remains URL/title/snippet metadata only.
- api_url is one configured origin without an API suffix; the adapter owns the suffix.
- Decodo users migrate manually to the Web Data API origin and API key; an old `Basic` token is not interchangeable. No silent migration or legacy fallback.
- Enable the desired stage(s), supply the chosen environment variable and restart the user's daemon when applying configuration. Implementation/live tests themselves use private daemons.
- Search selection uses --provider; isolated Fetch selection comes from enable_fetch configuration.
- ZenRows uses mode=auto without manual js_render/premium_proxy. Describe the supplied spec's 1–25 credit range and Free concurrency-5 guidance with its official reference and review date.
- Decodo sends no headless/proxy_pool overrides; explain default proxy-cost/rendering implications and the Free-plan 10 requests/second starting guidance.
- Member gates do not enforce combined account credits or throughput across keys/processes. Account/endpoint limits remain authoritative.
- Document latency budgets (ZenRows up to 180 seconds, Decodo synchronous connection up to 150 seconds), possible upstream work after cancellation, and Decodo billable error cases. Keep runtime defaults and the existing example timeout unchanged.
- Remove only these two optional appendix blocks and stale active-endpoint/`Basic` guidance; retain the other two providers and historical designs unchanged.

Use direct primary references below for claims. Distinguish migration prose from executable current configuration; a historical endpoint mentioned to explain migration is not a supported runtime endpoint.

- [ ] **Step 4: Verify green and documentation build**

~~~bash
uv run --locked --extra mcp pytest tests/docs/test_documented_config.py -v
uv run --locked --group docs --extra mcp python scripts/build_docs.py
~~~

Expected: documentation contracts pass and the site builds. Do not commit generated site files or unrelated formatting as part of this integration.

- [ ] **Step 5: Refactor prose/tests while green**

Remove duplicate explanations and stale four-provider wording. Keep source documentation authoritative and preserve historical spec text. Re-run documented-config tests after any edit.

## Task 8: Prove Search selection, central URL processing and stage boundaries

**Files:**

- Create: tests/acceptance/test_zenrows_decodo.py.
- Read/reuse: tests/acceptance/test_search_cost_arxiv_proxy_cli.py; tests/acceptance/test_gateway_workflows.py; tests/acceptance/test_apify.py.
- Production fixes only if a newly failing contract demands them: the two adapter files or the ZenRows registration.
- Docs: testing A1–A4, A10–A11.

- [ ] **Step 1: Write a failing acceptance scenario**

Build short isolated RuntimePaths(tmp_path/"config.toml", tmp_path/"daemon.sock", tmp_path/"results"). Reuse _gateway, _filtering_cli and _successful_path with real adapters/runtime/private daemon. Use synthetic environment entries. Do not use the fake provider assemblies in tests/support/acceptance.py for these integration claims.

Create a small test-local MockTransport handler:

~~~text
if expected ZenRows origin + "/v1/":
    exact extract params -> synthetic parsed.organic_results
    exact markdown params -> synthetic text
elif expected Decodo origin + "/v1/search":
    exact `Bearer`/body -> synthetic current Search JSON
elif expected Decodo origin + "/v1/scrape":
    exact `Bearer`/body -> synthetic text
elif expected local test LLM endpoint:
    delegate to existing _completion helper
else:
    fail unexpected request
~~~

Add these scenario families one at a time:

| Proposed test | Meaningful result |
|---|---|
| test_explicit_search_then_fetch (Search portion) | Parameterize target provider; both Search providers are available but only the --provider target is called. Written rows contain url/abstract, store is NEED_FETCH with empty body fields, and no Fetch or LLM call occurred during Search. |
| test_default_search_and_central_urls | With both enabled, use Events/barrier to demonstrate fan-out. A ZenRows relative goto and a Decodo direct URL resolve to one normalized destination. Include recognized opaque and invalid wrappers; preserve opaque identity, reject invalid ones, and make no Google redirect request. |
| test_default_search_preserves_successful_sibling | One provider fails and the other returns valid metadata; successful admitted results survive. All-provider failure retains the existing aggregate error. |
| test_stage_enablement | Four flag combinations produce the correct runtime lists/dispatch; a disabled stage is never called and an explicitly selected disabled Search provider uses existing selection failure. |

For default dedup, do not assert which concurrent provider "wins" a duplicate unless the current contract requires it. Assert the final normalized identity and state.

- [ ] **Step 2: Run the targeted acceptance test**

~~~bash
uv run --locked --extra mcp pytest tests/acceptance/test_zenrows_decodo.py -k 'search or central or stage' -v
~~~

Expected: a newly exposed adapter or registration gap fails on request/result/state. If Tasks 1–6 already satisfy a case, record the green integration evidence and do not change production merely to obtain red.

- [ ] **Step 3: Wire the minimal real integration**

Keep the production SearchOrchestrator, normalization, unwrapping, abstraction, deduplication, result writer and store intact. Repair only an actual adapter/request boundary mismatch. Extend the existing test-local helper instead of inventing a shared harness.

- [ ] **Step 4: Verify the affected acceptance and URL suites**

~~~bash
uv run --locked --extra mcp pytest tests/acceptance/test_zenrows_decodo.py -v
uv run --locked --extra mcp pytest tests/acceptance/test_gateway_workflows.py tests/orchestrators/test_keyword_search_pipeline.py tests/orchestrators/test_keyword_provider_filtering.py -v
~~~

Expected: exact provider selection, normal default fan-out, central wrapper handling, and metadata-only state all pass.

- [ ] **Step 5: Refactor while green**

Factor only repetitive test setup within the new file. Use bounded Events and release held requests in finally; avoid timing sleeps. Keep URL implementation ownership unchanged.

## Task 9: Prove Fetch identity, cache, fallback, focus, and shared member gates

**Files:**

- Modify: tests/acceptance/test_zenrows_decodo.py.
- Read/reuse: tests/acceptance/test_apify.py; tests/runtime/test_pooled_providers.py; tests/runtime/test_new_web_runtime_assembly.py; tests/orchestrators/test_url_fetch_flow.py; tests/support/controlled.py.
- Production fixes, if required by a failing boundary assertion: only the two adapters.
- Docs: testing A5–A10, A12; error handling §§3, 6.

- [ ] **Step 1: Write one focused acceptance case**

| Proposed test family | Scenario and assertions |
|---|---|
| test_explicit_search_then_fetch (Fetch portion) | Before starting the private daemon, configure both Search providers and only the intended Fetch provider. After metadata admission in Task 8, fetch that normalized URL and assert actual supplier request, judge/safety progression, READY state and output. For the goto case, fetch the resolved destination, not a separately invented alias. |
| test_direct_fetch_cache_and_focus | Initially no stored record. Direct Fetch succeeds through the real scheduler and normal body path. Parameterize focus; mock only LLM responses through _completion. A focused result leaves the full accepted body in READY state. A subsequent non-focused Fetch returns the full body without another provider/LLM call. |
| test_member_fallback_or_successful_empty | Two credentials and fill_first make selection deterministic. Terminal HTTP/business/envelope failure reaches the second eligible member. Successful empty/mixed/all-rejected Search does not switch credentials. Assert actual member origin/key identity in memory and that failed bodies never enter storage or downstream prompts. |
| test_provider_fallback_or_exhaustion | With explicit fetch_order, first supplier execution failure or judge rejection gives the peer its normal opportunity. Only accepted peer content is persisted. All execution failures retain ALL_PROVIDERS_FAILED and NEED_FETCH; all semantic rejections produce the existing unavailable outcome and UNAVAILABLE. |
| test_shared_member_gate | Same logical Search/Fetch facade; hold member 1 Search with an Event and max_concurrency=1. Fetch uses the eligible second member rather than bypassing the held capacity. Release in finally and confirm reservations drain. Parameterize both suppliers. |

Separate member fallback from provider fallback; do not accidentally let an unrelated provider supply the supposed target-provider success. Cover body-error, business-error and malformed-response representatives without recreating exhaustive scheduler/timing suites.

- [ ] **Step 2: Run the focused cases**

~~~bash
uv run --locked --extra mcp pytest tests/acceptance/test_zenrows_decodo.py -k 'fetch or fallback or empty or gate' -v
~~~

Expected: real request/state/ordering assertions expose any remaining integration gap. Existing core behavior can be green immediately; no shared production edit follows merely from adding coverage.

- [ ] **Step 3: Make only minimal boundary fixes**

Use the same _gateway and private daemon with a test-local transport. Keep normal FetchScheduler/FetchOrchestrator, cheap checks, content judgment, safety, focus, persistence and cache behavior. Never write a fake READY record to make a Fetch test pass.

Use existing member gates, limits and credential strategies. Do not add per-stage pools or adapter-owned cache. Do not mock whole adapters, the scheduler, or URLStore in these acceptance tests.

- [ ] **Step 4: Verify green and the relevant regressions**

~~~bash
uv run --locked --extra mcp pytest tests/acceptance/test_zenrows_decodo.py -v
uv run --locked --extra mcp pytest tests/runtime/test_pooled_providers.py tests/orchestrators/test_url_fetch_admission.py tests/orchestrators/test_url_fetch_flow.py tests/orchestrators/test_url_fetch_singleflight.py -v
~~~

Expected: direct and Search-derived Fetch, READY cache, failure states, focus and normal fallback all pass. Real supplier calls remain fully mocked in this offline layer.

- [ ] **Step 5: Refactor while green**

Reuse the existing LLM completion helper and minimal local case configuration. Leave exhaustive shared cancellation, timing, proxy/TLS and socket coverage with their current suites.

## Task 10: Build safe live evidence checks, then verify four real operations

**Files:**

- Create: tests/integration/test_live_zenrows_decodo.py.
- Create: tests/unit/test_zenrows_decodo_live_evidence.py.
- Read/reuse: tests/integration/test_live_apify.py; tests/integration/_live_nimble_context_valyu.py; tests/integration/test_live_langsearch.py; tests/unit/test_live_nimble_context_valyu_validation.py; tests/unit/test_live_langsearch_validation.py.
- Docs: testing §5, L1–L4 and F11; official references below.

- [ ] **Step 1: Write failing offline tests for evidence criteria**

Keep real-call opt-in decorators on the four live cases, not on a whole module containing offline tests. Define a small test-local _Probe, _run_case and _verified_output interface, following the existing live suites. The offline evidence module imports those helpers and drives them with synthetic HTTPX responses.

Add test_evidence_rejects_false_positive parameter cases for:

- No vendor request, wrong provider/stage/method/origin/path/auth, or unapproved extra request fields.
- HTTP-200 Search with wrong envelope, empty ranked array, only unusable links, or no corresponding admitted metadata.
- Fetch starting from READY cache or no actual intended provider request.
- Nonblank supplier body without an accepted READY record/output; response/store/output digest mismatch.
- A known JSON scrape envelope or documented failure response masquerading as Markdown, using confirmed contract data rather than a broad JSON-text ban.
- Missing key before any HTTP client is constructed.
- Setup/request/cleanup failure, cancellation, and safe error output with no synthetic credential or authenticated URL.

Also add test_private_workflow_evidence for positive Search/Fetch cases through the real Runtime/private daemon with MockTransport. These establish the helper's correctness without spending API credits.

- [ ] **Step 2: Verify red without real network**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest tests/unit/test_zenrows_decodo_live_evidence.py -v
~~~

Expected: evidence checks fail on the precise false positive until implemented. Test modules must import/collect correctly before assessing red; do not mistake missing helper imports for a useful failure.

- [ ] **Step 3: Implement the minimal isolated live harness**

Use the real resolve_config/Runtime.build/CLI route and _private_daemon cleanup pattern. Reuse _admitted for Search output/store validation. Build short private RuntimePaths. Do not use _filtering_cli for real requests: its fixed two-second timeout is inappropriate. Invoke cli.run_command with an independent bounded test deadline.

Use these test-only budgets with the existing retry schema:

| Provider | retry.max_attempts | retry.request_timeout_seconds | Per-case overall test deadline |
|---|---:|---:|---:|
| zenrows | 1 | 200 | 240 seconds |
| decodo | 1 | 170 | 210 seconds |

The one-attempt live policy bounds spending; deterministic Task 5 covers the shared retry behavior. If an operator deliberately increases attempts, update evidence/deadline arithmetic together and clear per-attempt observations. Never accept stale success from an earlier attempt. There is no new operation_timeout configuration field.

Resolve environment-referenced ZENROWS_API_KEY / DECODO_API_KEY without printing values. Recheck presence at execution time: the earlier spec's missing-variable observation is not a permanent fact. When live opt-in is set but a required key is missing, report that operation's blocker; do not silently count a skip as success.

Use HTTPX request/response event hooks through the test client factory:

~~~text
request hook:
    verify intended method, origin/path, stage-identifying fields, auth and input in memory
    reject wrong dispatch before sending it
    record only safe provider/stage/known endpoint/attempt identity

response hook:
    read response using aread()
    re-raise transport read failures; preserve cancellation
    inspect current JSON shape or direct text representation
    retain only allowlisted status/shape/variant/count/length/digest observations
    never retain raw request URL, headers, key, payload or sensitive query text in evidence

verified output:
    Search -> admitted count > 0, expected NEED_FETCH metadata, empty body fields
    Fetch -> uncached target, real target request, verified direct Markdown,
             accepted READY record and output matching observed body
    reject missing evidence, cache reuse, wrong dispatch, empty Search and schema mismatch
~~~

The documented Decodo response-header page currently lists task/traffic headers, not a target-success header. Do not invent one. Record any target-status signal only when documented and actually present. Direct text plus successful outer status and accepted body is the documented path; it is not permission to ignore an observed error envelope.

If live evidence reveals a material mismatch in response format or a discriminator that the str-only production interface cannot use, keep F11/L2/L4 blocked and reconcile the architecture before expanding code. A test-only observer does not solve a production validation gap.

Mock unrelated LLM stages with the established accepted StageDecision behavior when isolating vendor cost; disclose this in evidence. Do not mock vendor transport in the real-call cases.

- [ ] **Step 4: Verify green offline, then execute the four independent gates**

First run:

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest tests/unit/test_zenrows_decodo_live_evidence.py tests/integration/test_live_zenrows_decodo.py -v
~~~

Expected: all offline evidence tests pass; exactly the real-call cases are skipped due to explicit opt-out. These skips are not live success.

Define the live cases as test_live_search and test_live_fetch, each parameterized with IDs zenrows and decodo. Then run one operation at a time:

~~~bash
WEB_SEARCH_RUN_INTEGRATION=1 uv run --locked --extra mcp pytest 'tests/integration/test_live_zenrows_decodo.py::test_live_search[zenrows]' -v -rs
WEB_SEARCH_RUN_INTEGRATION=1 uv run --locked --extra mcp pytest 'tests/integration/test_live_zenrows_decodo.py::test_live_fetch[zenrows]' -v -rs
WEB_SEARCH_RUN_INTEGRATION=1 uv run --locked --extra mcp pytest 'tests/integration/test_live_zenrows_decodo.py::test_live_search[decodo]' -v -rs
WEB_SEARCH_RUN_INTEGRATION=1 uv run --locked --extra mcp pytest 'tests/integration/test_live_zenrows_decodo.py::test_live_fetch[decodo]' -v -rs
~~~

| Gate | Required positive evidence |
|---|---|
| L1 | Actual ZenRows GET /v1/ Extract request, parsed.organic_results, at least one normally admitted usable URL, safe classification/count of ordinary/relative-goto/opaque links. |
| L2 | Actual ZenRows GET /v1/ Markdown request on an uncached public target; direct nonblank Markdown accepted through the normal body path. |
| L3 | Actual Decodo POST /v1/search, status=done, actual search_results/organic variant identified, at least one admitted usable URL. |
| L4 | Actual Decodo POST /v1/scrape with markdown=true on an uncached target; direct Markdown and any exposed documented status evidence verified; accepted body matches output/store. |

Use a small nonsensitive query such as Python asyncio documentation and a known public target such as https://example.org. Only the target Search or Fetch stage/provider is enabled. Search uses --provider; Fetch uses its isolated configuration.

Normally spend one intended request per gate. A valid empty Search permits at most one bounded alternative query; keep separate evidence and report that extra attempt. Do not add outer retry loops for account/quota/network/schema failures. An optional Search-result Fetch may validate real goto identity after the independent gates; report it separately and do not chase opaque redirects.

Record provider, operation, safe endpoint identity, attempts, status/shape, admitted count or accepted body length, whether LLM stages were mocked, and PASS or a precise blocker. Missing credentials, account restriction, quota, transport failure, empty results, schema mismatch, or skipped tests are distinct non-passes. Do not persist raw supplier payloads or secrets.

- [ ] **Step 5: Refactor only with demonstrated need**

If actual response evidence requires an adapter-local correction within scope, add its synthetic failing contract test, make the minimum correction, re-run affected offline suites and only the invalidated live gate. Do not weaken live checks to obtain green. Leave all four outcomes individually visible.

## Final execution gate

This is verification and handoff after the implementation tasks, not a reason to invent additional production changes.

### Environment and offline checks

Initialize the task worktree environment once before Task 1 using the locked dependency set; reuse it for the final gate:

~~~bash
uv sync --locked --all-groups --extra mcp
~~~

Run the repository's verification chain, preserving current lockfile and dependency versions:

~~~bash
uv run --extra mcp ruff format --check src tests scripts
uv run --extra mcp ruff check .
uv run --extra mcp mypy src tests scripts
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v
uv audit --locked --preview-features audit-command
uv run --group docs --extra mcp python scripts/build_docs.py
uv build
~~~

Expected: format/lint/type checks, full offline tests, audit, docs and package build succeed. The repository's CI obtains locking through uv sync --locked; task-local commands above additionally use uv run --locked. The audit may require network access but must not trigger vendor API calls.

Verify site/index.html and site/api/agent_search_gateway.html exist and that site/index.html has no unresolved {{PROJECT_VERSION}} placeholder. Inspect through LocalHost read/search, not noisy shell file-dumping commands.

### Isolated wheel/CLI/MCP checks

Follow the existing CI wheel smoke instead of adding provider-specific MCP behavior. Require exactly one freshly built wheel. Use task-owned tool directories; never overwrite the user's installed tool:

~~~bash
asg_verify_root="$(mktemp -d /tmp/asg-zd-verify.XXXXXX)"
UV_TOOL_DIR="$asg_verify_root/base-tools" UV_TOOL_BIN_DIR="$asg_verify_root/base-bin" uv tool install --force dist/*.whl
"$asg_verify_root/base-bin/agent-search-gateway" --help
"$asg_verify_root/base-bin/agent-search-gateway" start --help
"$asg_verify_root/base-tools/agent-search-gateway/bin/python" tests/mcp/wheel_smoke.py --mode base --bin-dir "$asg_verify_root/base-bin"
~~~

Construct the MCP requirement from that exact absolute wheel path:

~~~text
agent-search-gateway[mcp] @ file:///absolute/path/to/the-built-wheel.whl
~~~

Then, in the same task shell context or with the verified absolute task path explicitly supplied:

~~~bash
UV_TOOL_DIR="$asg_verify_root/mcp-tools" UV_TOOL_BIN_DIR="$asg_verify_root/mcp-bin" uv tool install --force "$asg_mcp_wheel_requirement"
"$asg_verify_root/mcp-tools/agent-search-gateway/bin/python" tests/mcp/wheel_smoke.py --mode mcp --bin-dir "$asg_verify_root/mcp-bin"
~~~

Set asg_mcp_wheel_requirement to the concrete requirement above before running it; it is a task-local variable, not a new project setting. The existing wheel smoke covers canonical/asg CLI parity, private daemon behavior, base-install optional-dependency errors, and MCP stdio/tool/cleanup behavior. Do not change the shared installed CLI or reuse its daemon.

### Scope, committed snapshots and handoff

- [ ] Review the diff through LocalHost show_changes. The only changed production paths must be the two adapters and defaults.py. Confirm no changes to dependencies, version, shared HTTP/config/pool/URL/store/scheduler/LLM/protocol code, unrelated providers or historical specs.
- [ ] Confirm current implementation/tests no longer support old Decodo `Basic`/template/nested results or a separate ZenRows SERP endpoint. Historical design text is intentionally retained.
- [ ] Ensure all spec case IDs in the coverage table below have implementation/test evidence or an explicit live/contract blocker. Do not mark F11 complete solely because a nonblank string was returned.
- [ ] Stage only this task's verified paths and commit coherent changes with a concrete message, for example feat: rebuild ZenRows and Decodo integrations. Do not use git add . or rewrite existing commits/branches.
- [ ] After the implementation commit, run the sensitive URL check against the actual committed snapshot:

~~~bash
python scripts/check_sensitive_urls.py --base 634c16c --head HEAD
~~~

The script scans committed URLs for userinfo; it does not scan unstaged edits or establish query-key/DEBUG redaction. Task 5's sentinel checks remain required. The separate CI TruffleHog action and full platform matrix are not implicitly covered by this local command.

- [ ] Report actual commands/results, the local OS/Python version, and each L1–L4 result/blocker. Current CI also covers Ubuntu Python 3.11–3.14 and macOS 3.12; one local run must not be reported as all platforms passing.
- [ ] Deliver locally with the worktree path and commit ID. Stop after requested implementation/verification handoff; publishing a PR or sending external comments is a separate workflow.

## Coverage and consistency review

| Supplied requirement | Plan location |
|---|---|
| Clean replacement; three production files; same IDs/options/order; no shared redesign | Execution boundaries; Tasks 1, 3, 6; final scope review |
| ZS1–ZS4: nested encoding, endpoint, organic mapping, absolute links | Task 1 |
| ZS5–ZS10: narrow goto, optional metadata, empty/partial/all-rejected results | Task 2; central behavior in Task 8 |
| ZS11–ZS12: invalid envelopes, vendor failures, decoding, safe diagnostics | Tasks 2 and 5 |
| DS1–DS4: `Bearer`, native paths, current arrays, metadata mapping | Tasks 3 and 4 |
| DS5–DS13: precedence, status, malformed/empty/tolerant mapping, unchanged query, diagnostics | Tasks 4 and 5 |
| F1–F3 and F9–F10: native text request/response, configured origin, omitted extra knobs | Tasks 1 and 3 |
| F4–F8: blank/204/HTTP/business failure, JSON/code text, requested identity | Task 5; state/identity in Task 9 |
| F11: verified response representation and actual error/status discriminator | Tasks 5 and 10; explicit contract gate |
| Transport, retry, quota-vs-rate, timeouts, cancellation, safe counts/redaction | Task 5; runtime/member evidence in Tasks 6 and 9 |
| Registry/config/defaults/credentials/multiple members/unchanged common switches | Task 6 |
| Current opt-in docs, env/origins/gates, migration/restart, appendix and date/count contracts | Task 7 |
| A1–A4: explicit/default Search, fan-out, central goto/opaque/invalid, partial success | Task 8 |
| A5–A6: Search then Fetch/direct/cache | Task 9 |
| A7–A10: member/provider fallback, execution-vs-semantic outcomes, valid empty success | Tasks 8 and 9 |
| A11–A12: independent enablement, shared member gate, focus | Tasks 6, 8 and 9 |
| L1–L4: independent real dispatch, positive evidence, safe diagnostics and bounded spend | Task 10 |
| Full offline/quality/docs/package/CLI/MCP/sensitive URL and platform reporting | Final execution gate |

Type consistency checks for implementation:

- Both adapters keep the same constructor keywords and HttpRequester protocol.
- search(query: str) returns list[KeywordSearchHit]; fetch(url: NormalizedURL) returns URLFetchCandidate.
- ZenRows uses url/title/snippet; Decodo uses link/title/description. Neither populates Search body fields.
- Both text operations return the identical original Markdown in raw_content/content.
- Decodo success is status=="done"; ranked-array selection uses presence of search_results before organic.
- Runtime owns all pool/member state; adapters never reach into URLStore or CLI paths.
- Test helper names and live test node IDs used above must match the implementations added in Task 10.
- Every scenario marked conditional on live evidence remains explicitly conditional until that evidence exists.

## Primary references and source precedence

The three supplied specs define scope. Planning rechecked the issue, current source contracts, and the relevant official API pages on 2026-12-10. The documentation-lookup workflow resolved /llmstxt/zenrows_llms_txt and /websites/help_decodo through Context7; direct official pages take precedence where its indexed snippets lag (notably Decodo's newer search_results variant and failed status).

| ID | Primary source | Used for |
|---|---|---|
| R1 | [ZenRows Google Search scraper](https://www.zenrows.com/scrape/google-search) | Current Extract contract and organic/goto fields. |
| R2 | [ZenRows Markdown](https://docs.zenrows.com/fetch/features/markdown.md) | Native direct Markdown representation. |
| R3 | [ZenRows Adaptive Stealth Mode](https://docs.zenrows.com/fetch/features/adaptive-stealth-mode.md) | mode=auto and mutually exclusive manual render/proxy parameters. |
| R4 | [ZenRows error codes](https://docs.zenrows.com/api-error-codes.md) | Documented terminal/rate/credit failure meanings. |
| R5 | [Decodo Search parameters](https://help.decodo.com/docs/web-data-api-search-parameters) | `Bearer` Search, current ranked arrays, status, fields and upstream query cap. |
| R6 | [Decodo Markdown](https://help.decodo.com/docs/web-data-api-markdown-response) | Native synchronous Markdown request/representation. |
| R7 | [Decodo migration](https://help.decodo.com/docs/web-data-api-migration-guide) | Current origin/key and migration guidance. |
| R8 | [Decodo response headers](https://help.decodo.com/docs/web-data-api-response-headers), [status codes](https://help.decodo.com/docs/web-data-api-status-codes), [response codes](https://help.decodo.com/docs/web-data-api-response-codes.md) | Verified response/error signals; no invented Markdown target-status header. |
| R9 | [Decodo synchronous requests](https://help.decodo.com/docs/web-data-api-scrape-real-time-requests), [scrape parameters](https://help.decodo.com/docs/web-data-api-scrape-parameters) | Sync connection budget and default scrape behavior. |
| R10 | [ZenRows pricing](https://docs.zenrows.com/first-steps/pricing.md), [Fetch reference](https://docs.zenrows.com/fetch/api-reference.md) | Supplied spec's cost/concurrency/time guidance; recheck when publishing current docs. |
| R11 | [Decodo billing](https://help.decodo.com/docs/web-data-api-billing.md), [public Web plan](https://decodo.com/scraping/web) | Supplied spec's billable-error and plan-throughput guidance; recheck when publishing current docs. |

Implementation evidence must distinguish supplier documentation from observed live behavior. All execution checkboxes remain pending at plan publication.
