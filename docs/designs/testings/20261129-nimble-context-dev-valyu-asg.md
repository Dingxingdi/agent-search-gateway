# Testing: Nimble, Context.dev, Valyu and asg CLI alias

- Date: 2026-11-29
- Status: Approved; pending implementation
- Base: v3.2.0 / 26c7fa7
- Architecture: ../architectures/20261129-nimble-context-dev-valyu-asg.md
- Error handling: ../error-handlings/20261129-nimble-context-dev-valyu-asg.md

## 1. Strategy

Follow current pytest, HTTPX MockTransport, synthetic fixture, recording requester and isolated daemon conventions. Add focused tests at the new adapter boundaries and extend existing registry, configuration, runtime, acceptance, documentation and wheel checks. Reuse the generic infrastructure regression suite instead of replicating all retry/rate/concurrency/cancellation combinations for each new vendor.

Ordinary CI is offline and must not depend on live credentials, network access, external billing balances or an existing daemon. Live verification is explicitly opt-in. No user configuration, shared daemon, installed tool environment or unrelated process is to be modified.

Seven supported adapter operations are required: three Web searches, three single-URL fetches and Valyu paper search. All seven must have deterministic offline coverage and separate live verification evidence or a documented live blocker.

## 2. Adapter unit tests

Expected new files:

- tests/providers/web/test_nimble.py
- tests/providers/web/test_context_dev.py
- tests/providers/web/test_valyu.py
- tests/providers/academic/test_valyu.py
- Synthetic JSON fixtures under tests/fixtures/providers/ for the new vendors where useful.

Use verified official response contracts and synthetic values; do not construct fixtures that merely confirm an unverified guess. Resolve exact endpoint/schema discrepancies before considering an adapter complete. A material divergence from the approved design requires review.

### 2.1 Common Web Search contract (parameterize across three adapters where useful)

| ID | Case | Expected |
|---|---|---|
| W1 | Normal query, including Unicode and punctuation | Exactly one POST per successful attempt, correct configured base/path/auth/stage and unchanged query |
| W2 | Base with trailing slash or compatible path prefix | Existing endpoint helper joins correctly |
| W3 | Multiple well-formed results | Map URL/title/snippet into ordered KeywordSearchHit list |
| W4 | Missing/null optional metadata | Empty string; no invented metadata; existing title fallback downstream |
| W5 | Extra body, answer, highlight, trace or billing fields | No public schema expansion; raw_content and content remain empty |
| W6 | Valid empty results array | Successful [] |
| W7 | Mixed malformed records, invalid field types, missing/blank URLs | Retain valid candidates in order, report accepted/rejected counts |
| W8 | Valid array with all malformed records | Successful []; distinct rejection counts |
| W9 | Non-object root, missing/null/wrong-type results, documented explicit business failure | Existing ExecutionFailure, not empty success |
| W10 | Invalid JSON or terminal HTTP failure | Existing HTTP executor behavior |
| W11 | Diagnostics classification and diagnostic-only failure | Correct safe classifications; diagnostic failures do not alter valid results |

Assert exactly the intended vendor request options, including omitted expensive features. Do not expect adapters to own cross-provider URL deduplication or admission.

### 2.2 Common Web Fetch contract (all three adapters)

| ID | Case | Expected |
|---|---|---|
| F1 | Successful single-URL request | Correct POST endpoint, auth, stage and precisely one requested URL |
| F2 | Documented success with nonempty Markdown/text | URLFetchCandidate with nonempty expected body |
| F3 | HTTP 2xx with vendor business failure | ExecutionFailure |
| F4 | Missing, null, blank or wrong-type body | ExecutionFailure |
| F5 | Malformed required envelope/status, wrong-type status, absent matching result | ExecutionFailure |
| F6 | Explicit mismatched or invalid returned URL; incompatible final URL where exposed | ExecutionFailure; never return another URL's body |
| F7 | Equivalent normalized URL | Accept under existing normalization; no new equivalence rules |
| F8 | Unsolicited extra results or formats | Only verified matching result/required format may be used |
| F9 | Non-2xx, invalid JSON, safe diagnostics | Existing transport/decoder and failure conventions |
| F10 | No extra requests, polling, crawl or AI summary | One intended synchronous request per physical attempt |

Where the upstream single-URL success schema does not echo the target, verify that request/response association follows its documented contract; test an explicit mismatched identity wherever a returned identity is supported.

### 2.3 Vendor-specific cases

| Vendor / operation | Required assertions |
|---|---|
| Nimble Search | /v2/search; Lite mode, max_results 10, full_content false, include_answer false; description mapping and ignored unexpected answer/content |
| Nimble Extract | /v2/extract; Markdown format only; exact documented successful status; failed, pending or invalid business status; data.markdown missing/blank/wrong type; returned URL association |
| Context.dev Search | /v1/web/search; numResults 10; no enabled markdownOptions/highlightsOptions; description mapping; documented query constraint without silent truncation |
| Context.dev Scrape | /v1/web/scrape; Markdown enabled, main content requested; strict documented per-format success and markdown.data validation; other format success is insufficient |
| Valyu Web Search | /v1/search; search_type web, max_num_results 10, approved response bound; no url_only or answer call; exact boolean success and results array; nonfatal warnings preserve successful results |
| Valyu Contents | /v1/contents; one URL, synchronous mode, normal effort, short response, summary/screenshot disabled; exact documented per-result status and identity matching; reject incompatible final_url |
| Valyu Paper Search | /v1/search; proprietary search restricted to verified academic source preset, max_num_results 10, approved response bound; no fast/url-only or per-hit requests; explicit paper metadata filtering |

Vendor-specific request field names, payload nesting, result status values and academic preset membership must follow verified API contracts. If a documented option is incompatible with live service behavior, record evidence rather than relaxing the contract or changing the core API silently.

### 2.4 Valyu Academic candidate contract

| ID | Case | Expected |
|---|---|---|
| P1 | Ordinary query and successful academic response | Correct route/auth/stage and academic-only filter; query unchanged; one request |
| P2 | Paper with nonempty upstream result ID, title, valid landing URL and full supported metadata | Correct PaperSearchHit mapping; source valyu |
| P3 | Paper with required identity fields but no optional metadata | Valid hit; optional fields use existing defaults |
| P4 | Supported DOI and arXiv metadata/explicit identifier URL | Existing normalizers produce canonical IDs |
| P5 | Invalid/unverifiable optional DOI, arXiv ID, publication date, citation count or authors | Omit invalid optional data without poisoning a valid hit; no fabricated metadata |
| P6 | Missing/blank/wrong-type result ID or title; missing/invalid landing URL | Reject candidate; do not substitute transaction IDs, positions or invented IDs. An otherwise valid paper with an opaque result ID is accepted |
| P7 | Non-paper proprietary item or unverified paper classification | Reject, even when other fields look usable |
| P8 | Generic content/description returned instead of real abstract | Do not populate abstract from generic text |
| P9 | Mixed valid and invalid records, including all-rejected and empty arrays | Preserve valid order; successful partial/empty result and accurate counts |
| P10 | Missing/false/string/numeric success; malformed results envelope | Existing ProtocolFailure, not success |
| P11 | Nonfatal warnings with successful response | Retain valid candidates |
| P12 | Safe diagnostics and no additional enrichment call | Existing counters/redaction; no novel error codes or fields |

Use the existing academic helper and aggregation behavior. Assert valid papers are accepted by PaperAggregator, not merely that a dataclass can be constructed.

## 3. Registry, configuration, runtime and pool tests

Extend the existing focused suites instead of introducing a second registry/config framework.

| Existing file or suite | Required coverage |
|---|---|
| tests/providers/test_registry.py | Append exactly nimble, context_dev and valyu registrations; correct factories, required auth, both capabilities, api_url option; old order unchanged |
| tests/providers/academic/test_registry_defaults.py | Append valyu with required auth, no contact requirement and api_url option; old order unchanged |
| tests/unit/test_config_web_providers.py | Disabled example, independent Search/Fetch flags, correct credential environment reference, member arrays and invalid config behavior |
| tests/unit/test_config_academic_providers.py | Independent Academic Valyu enablement, required credential, accepted existing options and invalid config behavior |
| tests/runtime/test_new_web_runtime_assembly.py | Generic factory construction, member endpoint/executor/gate injection, one logical provider for multiple credentials, Search/Fetch same pool and existing fetch order |
| tests/runtime/test_academic_runtime_assembly.py | Generic construction and configured ordering; Valyu Academic only when enabled; member executor/gate |
| tests/runtime/test_pooled_providers.py or equivalent focused runtime coverage | Successful empty/partial list does not switch member; terminal failure follows existing fallback; eligible retry attempts are counted by existing member gate |
| tests/doctor/test_no_network.py and existing doctor/config suites | Generic missing-credential validation, separate Valyu entries, safe output; no vendor network probe |

Exercise Web-only Valyu, Academic-only Valyu and both enabled in the same config. For the combined case, reuse one synthetic environment reference but assert distinct category pools, distinct member gate state and correctly selected operation-specific adapters. A failure or exhausted local member gate in one category must not mutate the other's independent state. Preserve shared Web Search/Fetch pool behavior. This verifies the approved temporary independence, not the cross-category quota solution deferred to issue #119.

Use representative integration of real adapter + existing pool with MockTransport for success/fallback; rely on the existing generic suites for exhaustive retry, rotation, fill_first, concurrency, cancellation, proxy/TLS and rate-per-attempt behavior.

## 4. Workflow and public contract coverage

Extend existing tests/acceptance and tests/orchestrators coverage with representative end-to-end fixtures and reuse the existing isolated daemon test harness.

- For each new Web provider, enable and explicitly select it; verify the search result is staged/admitted through the ordinary path and does not populate body state or invoke Fetch/clean/LLM.
- Follow a search admission with an explicit Fetch using the selected new provider; verify normal scheduler and content-processing paths, result file/output contract, and no unrelated live or mock provider call.
- Exercise a URL not admitted by the existing rules; assert no new provider request. Verify mismatched/failed/blank Fetch candidates cannot populate body state, and existing fallback handles failure.
- Valyu paper-search with explicit provider selection must use only the Academic adapter, not its Web adapter. A mixed academic provider test verifies existing strong-identifier merge (DOI/arXiv) with another provider, metadata completion when identities match, and safe independent output when optional identifiers are missing. Do not alter the existing merge algorithm or require deduplication without matching identity.
- Existing optional OA processing remains unchanged; disable it for focused live checks unless explicitly testing OA. Existing configured processing is mocked where needed.
- Verify disabled/unselected providers do not receive operations. Default fan-out with enabled providers retains existing selection semantics.
- Cover partial success with another healthy provider, total failure, and valid zero results using existing result/error contracts.
- Run existing CLI/MCP tests to show the unchanged protocol; do not create new MCP routes or duplicate the entire transport matrix.

## 5. asg packaging and installed-command tests

Add a metadata assertion for [project.scripts]: asg and agent-search-gateway both target agent_search_gateway.cli:main; agent-search-gateway-mcp remains unchanged. Extend tests/mcp/wheel_smoke.py (already used by package CI for base and MCP extra installations) to check the installed asg executable, rather than relying on shell aliases or a source-tree invocation.

| Case | Expected |
|---|---|
| Built wheel installed into isolated base tool environment | Canonical CLI, asg and MCP script exist; asg resolves into the same installed tool environment |
| Wheel with MCP extra installed separately | Same asg and canonical behavior; existing MCP tests still pass |
| Both commands with --help, --version, start --help, representative business-command help | Equal exit codes and canonical help/version output; no extra dependencies |
| Both commands with malformed arguments or missing daemon in isolated environment | Same exit code and applicable stdout/stderr diagnostic |
| Representative existing daemon-backed operation through each command | Same request semantics and result schema; use isolated daemon and mocked provider, not a second live billing request merely to prove alias equivalence |

Keep base install free of optional MCP imports. Canonical program name remains intentional. Do not rename CLI constants, daemon socket or cache paths. Reuse existing CI wheel smoke invocations; no workflow change is required if extending its existing test script suffices.

## 6. Documentation and full offline regression

Update exact provider order/count/capability assertions where affected, including tests/docs/test_documented_config.py, existing installation contract tests and other actual maintained enumerations. Assert example config remains opt-in, uses the correct environment reference names and independent Valyu category tables, and documents account-specific rate policy with reliable sources. If there is no verified fixed upstream limit, do not invent a rate-window example. Clarify that bounded local response size is not an upstream billing guarantee, and note issue #119.

Run the repository's current locked CI verification, including full offline pytest suite, ruff lint and format, mypy, documentation build, sensitive-URL/secret checks and base/MCP wheel smoke. Use existing CI commands and supported Python versions. For local verification report the actual versions and checks run; do not claim unexecuted platform matrix jobs passed.

Review the final diff: four new production adapter modules, two additive existing registry changes, the script entry and approved documentation/config/test changes. No changes to core runtime, HTTP, credential pool, CLI implementation, public models, aggregation, MCP or dependencies. No unrelated formatting/release/version changes. Any needed exception to that boundary must be justified and approved.

## 7. Opt-in live smoke

Expected files: tests/integration/test_live_nimble.py, test_live_context_dev.py and test_live_valyu.py, or equally focused parameterized integration tests consistent with the current suite. Follow WEB_SEARCH_RUN_INTEGRATION=1 and existing bounded evidence conventions. Verify presence of configured environment references without displaying values. Use provider-specific selection, isolated temporary configuration/runtime/daemon paths and small nonsensitive queries. Do not alter the installed user configuration or stop another daemon.

| ID | Operation | Positive evidence |
|---|---|---|
| L1 | Nimble keyword-search | Real successful upstream request and at least one usable URL-bearing discovery hit |
| L2 | Nimble url-fetch | Admitted known URL, genuine Extract success, matching identity and nonempty Markdown |
| L3 | Context.dev keyword-search | Real Search success, usable metadata and no enabled per-hit scrape/highlights |
| L4 | Context.dev url-fetch | Genuine Scrape Markdown success, matching/verified association and nonempty text |
| L5 | Valyu keyword-search | Web-restricted successful Search with usable title/URL metadata |
| L6 | Valyu url-fetch | Genuine single-URL Contents success with validated result status and nonempty text |
| L7 | Valyu paper-search | Academic-only real Search, at least one accepted paper with a nonempty upstream result ID, title and valid landing URL; report observed optional fields and DOI/arXiv quality |

Use existing CLI flags (including --provider where supported) for provider-selective search; for Fetch, enable only the target Fetch provider in the isolated config so the selected provider cannot be masked by fallback. Admit a known suitable URL through the existing test-supported workflow, not by bypassing admission in production. Mock existing Fetch LLM stages and disable unrelated providers/OA where appropriate to isolate the intended upstream request and avoid other paid calls. Verify actual upstream operation rather than accepting a cached body or another provider's result as a pass.

For paper search, verify the academic preset and actual returned paper/source types under the available account; require a nonempty upstream result ID, nonempty title and valid landing URL, and at least one matching record accepted by the real aggregator. Record counts of required and optional fields, not arbitrary raw payloads. Preserve the existing DOI/arXiv and conservative bibliographic matching behavior. The vendor documents a result ID, not a whole-paper identity; do not require whole-paper granularity or a repeat query to establish stability. Missing optional metadata may reduce deduplication but does not fail L7. Missing required metadata, incorrect paper/source classification, or no usable paper still fails L7.

A valid empty search is API success but not positive retrieval evidence. Use a bounded alternative query if needed. Respect existing retries and configured account limits. Do not repeatedly spend credits to overcome an unavailable service. Missing key, access restriction, insufficient credits, network failure, schema mismatch or unexpected empty results must be reported separately as an honest blocker for that operation. A passing offline mock is not a substitute for positive live evidence.

Never include actual credentials, sensitive URL parameters, private account details or unbounded body text in fixtures, test output or design/verification documents. Report safe status classifications, invocation counts and result counts using existing redaction.

## 8. Acceptance criteria

- Deterministic offline coverage for all seven operations, strict required envelope/status validation and correct tolerant candidate mapping.
- New registrations and disabled example configuration are valid; current runtime constructs separate Valyu category pools and no new core mechanism.
- Search never auto-fetches/cleans; explicit Fetch follows existing URL admission and content processing; academic results fit existing PaperSearchHit and aggregation contracts.
- Installed asg is functionally equivalent to canonical CLI in both wheel installation modes, with MCP behavior unchanged.
- All applicable offline tests and repository quality/package/documentation checks pass; report actual checks.
- Positive live evidence for each operation when service and credentials permit, otherwise report the specific unresolved live limitation. Unverified required academic identity or endpoint contract is not silently treated as confirmed.
- Production diff stays within the approved minimal scope; issue #119 remains deferred.
- This document specifies testing only. No implementation or live test execution is claimed at brainstorming stage.
