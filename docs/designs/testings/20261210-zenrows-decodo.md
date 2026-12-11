# Testing: ZenRows and Decodo

- Date: 2026-12-10
- Status: Design, pending final spec approval
- Base: 634c16c (v5.1.0)
- Architecture: ../architectures/20261210-zenrows-decodo.md
- Error handling: ../error-handlings/20261210-zenrows-decodo.md

## 1. Strategy and boundaries

Reuse pytest, HTTPX MockTransport, synthetic fixtures, isolated runtime/daemon, existing test helpers and opt-in live integration conventions. Replace legacy adapter-specific assertions with tests of the current synchronous API contracts. Do not keep legacy successful-response fixtures as supported behavior. Extend existing shared tests only where the changed capabilities or newly documented configuration require it.

The three layers are deterministic adapter/config unit tests, end-to-end mocked gateway acceptance, and four independent real API smoke checks. Default CI remains offline without vendor keys, network access or billing. Run real calls only in the opt-in live suite. Never modify the user's installed config, reuse an active shared daemon, alter shared processes or persist unsanitized vendor responses. Existing generic tests remain responsible for exhaustive retry, scheduling, quota, cancellation, cache and public interface behavior.

## 2. Adapter contract tests

Rewrite tests/providers/web/test_zenrows.py and tests/providers/web/test_decodo.py. Extend tests/providers/web/test_search_result_tolerance.py for both current response shapes. Use exact documented fields; add sanitized fixtures under tests/fixtures/providers/ only if useful. Verify request method/path, stage, authentication, encoded parameters/body and exact response mapping using synthetic credentials and independent expected values. No fake positive live evidence.

### 2.1 ZenRows Keyword Search

| ID | Scenario | Expected |
|---|---|---|
| ZS1 | Ordinary query, Unicode, spaces, punctuation, plus sign, ampersand and percent | GET configured origin + /v1/; decoded outer url is the Google Search URL with the exact original q after a second decoding step; apikey, mode=auto, extract=auto; no unintended params |
| ZS2 | Custom configured origin with/without trailing slash | Both operations use that origin with exactly one /v1/ suffix; never contact the legacy SERP host |
| ZS3 | Multiple valid parsed.organic_results entries | Ordered URL/title/snippet hits, raw_content/content empty; ignore unrelated groups and extra data |
| ZS4 | Absolute ordinary and Google goto URLs | Preserve adapter-level URL; central unwrapping remains separate |
| ZS5 | Exact root-relative /goto? with encoded destination or recognized opaque token | Add fixed Google origin without changing query or decoding the token |
| ZS6 | Other relative URL, ambiguous network-path reference or unrelated path | No broad joining or invented origin; existing admission rejects invalid URL |
| ZS7 | Missing/null optional metadata | Empty-string defaults, no invented metadata |
| ZS8 | Empty array | Successful empty list |
| ZS9 | Mixed malformed records; missing, blank or non-string URL; wrong-type non-null metadata | Skip only malformed records, preserve valid record order and candidate counts |
| ZS10 | All malformed records | Successful empty list; no new member retry solely for this result |
| ZS11 | Non-object root, missing/null/wrong-type parsed or organic_results; documented business error | Typed execution failure, safe diagnostics, not empty success |
| ZS12 | Invalid JSON, outer HTTP failures, diagnostics-only exception | Existing decoder/transport semantics; diagnostic-only errors do not change valid result |

Assert one intended Search call per successful physical attempt, no implicit Fetch, no separate redirect HTTP calls, no deprecated SERP endpoint and no manual proxy/render escalation.

### 2.2 Decodo Keyword Search

| ID | Scenario | Expected |
|---|---|---|
| DS1 | Ordinary/Unicode query with punctuation | POST configured origin + /v1/search; Bearer authentication; JSON query only, exact original string |
| DS2 | Custom origin with/without trailing slash | Correct configured origin/path, no legacy /v2/scrape call or Basic token |
| DS3 | status=done with search_results | Map each link/title/description to URL/title/snippet; retain order and empty body fields |
| DS4 | status=done with organic only | Same mapping; current documented alternate response shape |
| DS5 | Both arrays present, including an empty search_results | Prefer search_results; empty preferred array stays empty |
| DS6 | Both arrays present with malformed search_results | Typed failure rather than silently falling back to organic |
| DS7 | Missing/invalid status, status=failed, unknown/nonterminal status | Typed execution failure; no poll or additional request |
| DS8 | status=done but selected array absent/null/wrong type; non-object root | Typed failure, not zero-hit success |
| DS9 | Missing/null title or description; extra rank, outline, original_link, extensions | Empty-string defaults for optional metadata; ignore extra fields |
| DS10 | Mixed malformed records and all-rejected array | Existing skip/count semantics; valid results survive, all rejected returns empty |
| DS11 | Valid empty array in either response shape | Success, no automatic member fallback |
| DS12 | Overlong query rejected upstream | Original query transmitted unchanged; ordinary provider failure, no truncation, rewriting or legacy retry |
| DS13 | Invalid JSON, explicit vendor failure, outer HTTP failures, diagnostics-only exception | Existing typed errors, safe diagnostics and best-effort behavior |

No extra engine, locale, pagination, result-count controls or legacy template parameters. Do not turn descriptions into page bodies.

### 2.3 Native Markdown Fetch (both adapters)

| ID | Scenario | Expected |
|---|---|---|
| F1 | ZenRows normal URL with nested query string, including encoded characters | GET configured /v1/ with apikey, url, mode=auto and response_type=markdown; exact requested normalized URL after parameter decoding |
| F2 | Decodo normal URL | POST configured /v1/scrape with Bearer; JSON url and markdown=true only |
| F3 | Direct nonblank Markdown | URLFetchCandidate with same text in raw_content and content |
| F4 | Whitespace-only or empty body, HTTP 204 | ExecutionFailure, not a candidate |
| F5 | Documented upstream failure/error or unfinished response | Existing HTTP or typed adapter failure, as appropriate; no polling or allowed-error-status requests |
| F6 | Non-2xx outer HTTP response containing body | Never return body as successful candidate |
| F7 | Legitimate Markdown including embedded JSON/code | Do not reject based on body appearance alone |
| F8 | Normal target redirect when vendor exposes direct Markdown | Preserve requested URL identity; no new aliases or network calls |
| F9 | Custom endpoint/trailing slash | Correct configured origin, no legacy fallback or additional endpoint |
| F10 | Optional provider defaults | No manual js_render, premium_proxy, headless, proxy_pool, main_content, successful_status_codes or extra format knobs |
| F11 | JSON scrape envelope or documented success-status discriminator inconsistent with intended Markdown representation | Reject using verified contract-specific discriminator where available; never knowingly accept a vendor error as page content |

F11 depends on the actual current Markdown contract: verify direct text and any documented target-status metadata with live evidence. Do not invent an undocumented response field or infer HTTP status from page wording. Reconcile material incompatibility with the approved architecture before expanding scope. Reuse the existing text requester; no new transport abstraction.

### 2.4 Representative transport and diagnostic checks

Use existing real HttpJsonExecutor with MockTransport where needed, not only stubbed requesters. Parameterize representative Search and Fetch paths for each provider without duplicating the shared infrastructure matrix.

- HTTP 401/402/403/404 terminal cases do not retry the same member at the transport layer. Test ZenRows quota/credit exhaustion separately from rate limiting. HTTP 408/429/5xx use existing retry behavior; include representative Decodo 612/613 outer statuses under the existing numeric classification.
- Recoverable 429/5xx followed by success and exhausted retries retain existing attempt accounting and rate gate behavior; terminal member failures reach the existing pool fallback path. Cover timeout/transport failures and cancellation using current helpers.
- Verify parser failures, empty/partial results, provider status failures and malformed envelopes retain correct diagnostic categories and existing CandidateCounts. Confirm safe scalar diagnostics and that a diagnostics-only failure cannot corrupt a valid result or swallow cancellation.
- Capture DEBUG logs and exception messages with a synthetic credential; check no exposed key, authorization value or raw authenticated URL, including encoded representations. Search JSON preview suppression follows the architecture; text uses existing safe logging behavior. No adapter-added body dumps. No unsanitized live evidence in fixtures.

## 3. Registry, configuration, documentation and assembly

| Existing suite | Required changes |
|---|---|
| tests/providers/test_registry.py | ZenRows now Search + Fetch; Decodo unchanged; retain both IDs, registration order, required authentication, factory and api_url option set; no second endpoint keys |
| tests/unit/test_config_web_providers.py | Remove old ZenRows unsupported-Search assertion; cover independent Search/Fetch switches, disabled entries, member key and base URL validation, multiple members and unknown options via existing resolver |
| tests/runtime/test_runtime_assembly.py | Correct ZenRows capability assertion; representative runtime assembly/dispatch coverage through existing tests and focused acceptance below |
| tests/docs/test_documented_config.py | Both providers present in example set; both disabled by default; correct credential variable names and origins, limit guidance and Search + Fetch capability; update date/coverage assertions and optional-provider appendix checks |
| tests/providers/web/test_search_result_tolerance.py | Replace legacy Decodo response fixtures and add ZenRows; valid empty, mixed and all-rejected records, diagnostic counts and malformed-envelope failure |

Verify that missing required active credentials fail using existing configuration/startup behavior, disabled entries do not require active secrets, and Search and Fetch share the existing logical provider and credential pool. Configurable member gates and credential_strategy/use_proxy continue to work; no new policy or fields. Explicitly retain unrelated providers and their settings. Recommended example gates are not hardcoded service policy. Documentation must distinguish the new Decodo API key from the old Basic token, explain opt-in/restart behavior, avoid deprecated endpoints and note account-specific cost/time/limit caveats. Historical specs remain untouched.

## 4. End-to-end mocked acceptance

Add tests/acceptance/test_zenrows_decodo.py using real adapters, production Runtime/private daemon, existing CLI/protocol helpers, HTTPX MockTransport, isolated temp paths and mocked unrelated LLM stages as appropriate. Prefer parameterized cases across both providers. Assert genuine request paths/parameters, output content and URL store state rather than merely a successful exit status.

| ID | Scenario | Expected |
|---|---|---|
| A1 | Explicit keyword-search --provider for each provider | Only selected enabled provider queried; metadata admitted and written, no Fetch or LLM body preparation |
| A2 | Default Search with both providers and/or existing peer | Existing fan-out, normalization, deduplication and sibling partial success |
| A3 | ZenRows relative goto and Decodo direct URL refer to same destination | Existing central unwrapping yields one normalized target; subsequent Fetch uses that identity; no separate redirect request |
| A4 | Recognized opaque goto and invalid wrapper | Existing opaque identity preserved, invalid redirect rejected; no new central URL semantics |
| A5 | Search then explicit URL Fetch for each provider | Existing scheduler, judgment, body state and output; selected Fetch provider verified by actual request |
| A6 | Direct URL Fetch without prior Search; repeat once accepted | Existing direct-fetch entry point works; repeat short-circuits without additional provider call |
| A7 | Terminal HTTP/business failure or malformed body, another eligible credential | Existing member fallback and shared pool behavior; valid member succeeds, failed body not persisted |
| A8 | First Fetch provider fails or candidate is rejected; eligible peer | Existing fetch_order/scheduler fallback and content judgment; no invalid body committed |
| A9 | All providers fail or semantic rejection exhausts candidates | Existing aggregate failure or unavailable semantics |
| A10 | Empty/partial valid Search and multiple members | No credential switch merely for a successful empty list or skipped malformed records |
| A11 | Search-only, Fetch-only, both enabled and disabled configurations | No dispatch for a disabled stage, unchanged selection behavior |
| A12 | Representative shared credential gate across Search and Fetch; Fetch focus | Existing shared member accounting and normal optional focus processing, not a new provider-specific workflow |

Use existing tests for exhaustive shared gate timing, proxy/TLS, cancellation, LLM and socket behaviors; add only focused integration assertions needed to establish these adapters use them correctly.

## 5. Opt-in live verification

Add tests/integration/test_live_zenrows_decodo.py following the existing WEB_SEARCH_RUN_INTEGRATION=1 convention, private daemon and evidence checks used by current live provider suites. Use existing environment-referenced credentials (recommended names ZENROWS_API_KEY and DECODO_API_KEY), no value output. Do not alter user config or existing daemon. Enable only the intended Search or Fetch operation in an isolated configuration; configure sufficient existing request and operation budgets consistent with documented upstream timeouts and account limits. Do not change default global budgets for this feature.

| ID | Actual operation | Required positive evidence |
|---|---|---|
| L1 | ZenRows keyword-search --provider zenrows | Actual current Extract request; documented JSON result shape; at least one usable URL-bearing result admitted by normal pipeline; record whether absolute/relative goto or opaque results occurred |
| L2 | ZenRows url-fetch of uncached known public URL | Actual Markdown request to ZenRows; successful response and nonblank readable Markdown accepted by the existing body path |
| L3 | Decodo keyword-search --provider decodo | Actual /v1/search request; status=done and identify current returned array variant; at least one usable URL-bearing admitted result |
| L4 | Decodo url-fetch of uncached known public URL | Actual /v1/scrape Markdown request; verify direct text representation, documented business/target success evidence where exposed, nonblank accepted body |

Use small nonsensitive queries (for example Python asyncio documentation) and stable public targets (for example example.org). For Fetch enable only the target provider and avoid cache. Mock unrelated LLM stages if required to isolate actual API dispatch and cost; report that explicitly. Where feasible, test one admitted Search URL through Fetch to establish URL identity, particularly when ZenRows returns goto wrappers; this is supplementary to the four required independent checks. No external network redirect probe for opaque Google tokens.

Bound expenditure: one intended request per operation plus existing bounded retries; a valid empty Search may use one bounded alternative query but is not positive retrieval evidence. No repeated retries outside the shared policy merely to turn failure into success. Record attempt count, stage, endpoint identity without query credentials, safe status/response shape, admitted hit count or accepted body length. Never persist actual keys, authenticated URLs, raw vendor payload or sensitive query details. Distinguish positive evidence from mock results, empty results, skipped tests, account restriction, exhausted quota, network failure or schema mismatch. If actual response differs materially, capture minimal sanitized evidence and reconcile the design; do not report a pass by weakening the check.

The earlier LocalHost process check did not detect the proposed key variables. Recheck availability at execution time without printing values. A missing key or failing real operation is an explicit operation-specific acceptance blocker, not a successful smoke test. Verify evidence criteria offline where useful so cached results, unrelated dispatch or empty Search cannot masquerade as a live success.

## 6. Regression and final acceptance criteria

- Current API contracts implemented and deterministic tests pass for both Search and Fetch; no supported legacy API path or Basic authentication.
- Both registry capabilities and opt-in example configuration are correct; existing registration counts/order and unrelated providers remain unchanged.
- Search metadata-only behavior, existing URL unwrap/dedup, credential/member fallback, Fetch scheduler/cache/direct-fetch and downstream LLM processing remain intact.
- All four live smoke checks have positive evidence, or report each actual blocker distinctly. Offline mocks are necessary but do not satisfy live verification.
- Run the repository's applicable locked verification commands, including full offline pytest, Ruff check and format check, Mypy, documentation build, sensitive URL checks and package/CLI/MCP regressions as required by current CI. Report actual commands, results and any skipped platform-specific checks; do not claim tests not run.
- Review diff against approved production scope: only two adapter replacements and ZenRows registration capability change. Configuration, docs and tests limited to the approved integration. No shared production edits, unrelated formatting, dependency changes or version bump. Additional fixtures only when justified and sanitized.
- No tests, implementation or real calls are claimed to have been executed during this brainstorming step.
