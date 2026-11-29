# Nimble, Context.dev, Valyu and asg CLI Alias Implementation Plan

**Goal:** Add opt-in Nimble and Context.dev Web Search/Fetch, Valyu Web Search/Fetch and Academic Search, and an installed `asg` command that invokes the existing CLI unchanged.

**Architecture:** `docs/designs/architectures/20261129-nimble-context-dev-valyu-asg.md`

**Error handling:** `docs/designs/error-handlings/20261129-nimble-context-dev-valyu-asg.md`

**Testing:** `docs/designs/testings/20261129-nimble-context-dev-valyu-asg.md`

---

## Working context and execution rules

- Worktree: `/home/agent/agent-search-gateway/.worktrees/design-nimble-context-dev-valyu-asg-20261129`.
- Branch: `design-nimble-context-dev-valyu-asg-20261129`.
- Planning baseline: `cf52942bf541fa919264c07545326f3f2fd9fe69`, containing the three approved specifications on top of `26c7fa7` / v3.2.0.
- Reuse this worktree. Preserve other agents' changes, use a freshly read SHA-256 for existing-file edits, and never stop a shared daemon or modify installed user configuration.
- This document is a plan. Its unchecked implementation steps and verification commands have **not** been executed by the planning task.
- New production Python files are exactly the four adapters below. Existing production Python edits are limited to the two default registries. Packaging adds one script target. Keep dependencies and version unchanged.
- Cross-category credential/quota coordination remains deferred to [issue #119](https://github.com/Dingxingdi/agent-search-gateway/issues/119). Do not implement it as part of a failing Valyu isolation test.

### TDD cadence

For each new behavior, add one focused test, run it and observe the expected missing behavior, implement the smallest change, run the relevant component suite, and refactor with that suite green. Repeat this cycle for each case listed in a task; do not write a whole implementation before running its tests.

For a new adapter module, keep its first behavioral test collectable before the module exists: an import-availability assertion inside the test can identify the missing feature before importing the class. Once the module exists, remove the temporary availability guard during refactoring and retain the request/result assertions. Do not count a syntax error, misspelled import, missing pytest plugin or unrelated environment error as RED.

Use `RecordingJsonExecutor` for exact outbound requests and mapping. It records a second unexpected request as a failure, but does not execute response-diagnostic callbacks. Use the real `HttpJsonExecutor` plus `httpx.MockTransport` for transport, diagnostics, retry and credential fallback assertions. Use existing fake LLM stages only at the LLM boundary; keep the adapter, pool, orchestrator and result writer real in integration tests.

Unchanged infrastructure regression cases may already pass once a provider is registered. Record that as regression evidence; do not break or refactor working core code to manufacture a RED step. Run focused component suites during development and the complete offline repository/package checks at the final gate.

All commands below run from the worktree root. Prefix ordinary pytest runs with `WEB_SEARCH_RUN_INTEGRATION=0`; real credentials must never turn an ordinary regression run into paid network traffic.

## Confirmed file structure and responsibilities

| Production/configuration file | Responsibility / change |
|---|---|
| Create `src/agent_search_gateway/providers/web/nimble.py` | `NimbleAdapter`: vendor request, envelope, metadata and Markdown mapping only |
| Create `src/agent_search_gateway/providers/web/context_dev.py` | `ContextDevAdapter`: provider-local query bound, Search and Scrape mapping |
| Create `src/agent_search_gateway/providers/web/valyu.py` | `ValyuAdapter`: web-only Search and single-URL Contents |
| Create `src/agent_search_gateway/providers/academic/valyu.py` | `ValyuProvider`: academic-scoped Search and verified paper metadata |
| Modify `src/agent_search_gateway/providers/defaults.py` | Append three Web registrations after `langsearch`; preserve prior order |
| Modify `src/agent_search_gateway/providers/academic/defaults.py` | Append Academic Valyu after `core`; leave OA registration intact |
| Modify `pyproject.toml` | Add `asg = "agent_search_gateway.cli:main"` under `[project.scripts]` |
| Modify `config.example.toml` | Four disabled provider tables with existing credential-array schema |
| Modify `README.md`, `docs/public-interface.md`, `docs/provider-rate-limits.md`, `CHANGELOG.md` | Capabilities, opt-in usage, limits, alias and release-note entry |

Tests and fixtures are assigned exact paths in the tasks. Prefer existing focused registry/config/runtime suites; keep new operation tests in their vendor modules. A focused acceptance module and focused live modules are appropriate because they exercise the new adapters rather than the existing fake-only acceptance runtime.

Do not modify `config.py`, `runtime.py`, `cli.py`, `daemon.py`, `doctor.py`, `protocol.py`, `models.py`, `errors.py`, `credential_pool.py`, `rate_limit.py`, `concurrency.py`, `retry.py`, `src/agent_search_gateway/providers/http.py`, `src/agent_search_gateway/providers/contracts.py`, shared diagnostics/helpers, `src/agent_search_gateway/academic/aggregator.py`, `src/agent_search_gateway/academic/normalization.py`, `orchestrators/`, `scheduler/`, or production `mcp/` to complete this plan. A verified incompatibility needing a material expansion must return to architecture review.

### Existing contracts to reuse

- Web constructors: `__init__(*, name: str, api_url: str, secret: SecretValue, http_executor: JsonRequester) -> None`. Reference the injection shape in `src/agent_search_gateway/providers/web/exa.py`, and the empty-body Search mapping in `src/agent_search_gateway/providers/web/langsearch.py`. Exa's Search body population is **not** the intended new-provider behavior.
- Web methods: `search(query: str) -> list[KeywordSearchHit]`, `fetch(url: NormalizedURL) -> URLFetchCandidate`. Their actual definitions are asynchronous.
- Academic constructor: `__init__(executor: AcademicHttpExecutor, *, api_key: SecretValue, api_url: str = "https://api.valyu.ai") -> None`; class `name = "valyu"`. Runtime passes `executor` by keyword, so retain that parameter name.
- Academic method: `async search(query: str) -> list[PaperSearchHit]`.
- `URLFetchCandidate` has only `raw_content` and `content`, no URL field. Validate response identity **before** returning it.
- Web helpers in `src/agent_search_gateway/providers/web/common.py`: `endpoint`, `failure`, `require_object`, `require_list`, `non_empty_string`, `optional_string`, `normalized_match`, `candidate_rejection_reason`, `selected_error_fields`, `parse_fetch_with_diagnostics`, `fetch_response_diagnostics`.
- `keyword_hits_from_results` expects a field named `snippet`, not `description`. Map vendor metadata locally; do not change the shared helper's interface.
- Academic helpers in `src/agent_search_gateway/providers/academic/common.py`: `join_url`, `protocol_failure`, `as_mapping`, `as_list`, `text`, `string_tuple`, `parse_iso_date`, `nonnegative_int`, `map_paper_candidates`.
- `map_paper_candidates(provider, items, map_item, *, logger)` calls a mapper returning `tuple[PaperSearchHit | None, str]`, emits rejection events and one summary. Do not emit a duplicate summary.
- Use existing allowed rejection reasons such as `invalid_record_shape`, `missing_required_field`, `invalid_url` for Academic items. Do not invent a `non_paper` reason or extend the diagnostics taxonomy.
- Web `failure` returns `ExecutionFailure` with `ALL_PROVIDERS_FAILED`; Academic `protocol_failure` returns `ProtocolFailure`. Transport JSON decoding and HTTP retry remain executor responsibilities.
- `Runtime.build(config, paths, *, http_client_factory=...)` creates one Web facade for Search/Fetch and separate `build_pool("web", ...)` / `build_pool("academic", ...)` calls. The four adapters should fit this existing assembly.

## Upstream contracts and verification checkpoints

Planning checked official references on 2026-11-29 using documentation-lookup / Context7 and primary documentation:

- [Nimble Python SDK](https://github.com/nimbleway/nimble-python), [Search OpenAPI](https://docs.nimbleway.com/api-reference/search/search.md), [Extract OpenAPI](https://docs.nimbleway.com/api-reference/extract/extract.md).
- [Context.dev Search](https://docs.context.dev/api-reference/web-scraping/search), [Scrape](https://docs.context.dev/api-reference/web-scraping/scrape), [Markdown guide](https://docs.context.dev/scrape/markdown).
- [Valyu Search](https://docs.valyu.ai/api-reference/endpoint/search), [Contents](https://docs.valyu.ai/api-reference/endpoint/contents), [OpenAPI](https://docs.valyu.ai/api-reference/openapi.json).

The approved request bodies below remain the implementation target. Validate exact payloads with the bounded live tests before reporting each operation complete. Nimble's SDK documents `include_answer`, while the retrieved Search OpenAPI does not list it; retain the approved false setting for the initial contract test and explicitly verify its acceptance in smoke. Do not silently delete a specified option or enable answer generation to make a request pass.

Valyu's current SearchResult schema explicitly supplies optional `authors: list[str]`, `abstract`, `doi`, `citation_count` and `publication_date`. It does not establish a dedicated `arxiv_id` or `venue` mapping: derive arXiv only from a supported unambiguous identifier URL, and leave unverified fields at their existing defaults. Its result `id` is documented as a result identifier, typically a URL. Preserve it as `source_id`; whole-paper granularity and cross-query stability are not guaranteed and are not acceptance requirements (user-approved correction on 2026-11-29).

| Operation | Route | Exact approved JSON body, using the received query / admitted URL |
|---|---|---|
| Nimble Search | `POST /v2/search` | `{"query": query, "max_results": 10, "search_depth": "lite", "full_content": false, "include_answer": false}` |
| Nimble Extract | `POST /v2/extract` | `{"url": str(url), "formats": ["markdown"]}` |
| Context.dev Search | `POST /v1/web/search` | `{"query": query, "numResults": 10}` |
| Context.dev Scrape | `POST /v1/web/scrape` | `{"url": str(url), "formats": {"markdown": true}, "sharedParams": {"mainContentOnly": true}}` |
| Valyu Web Search | `POST /v1/search` | `{"query": query, "search_type": "web", "max_num_results": 10, "response_length": 1000}` |
| Valyu Contents | `POST /v1/contents` | `{"urls": [str(url)], "extract_effort": "normal", "summary": false, "screenshot": false, "async": false, "response_length": "short"}` |
| Valyu Academic | `POST /v1/search` | `{"query": query, "search_type": "proprietary", "included_sources": ["academic"], "max_num_results": 10, "response_length": 1000}` |

Nimble/Context.dev use `Authorization: Bearer ...`; both Valyu adapters use `X-API-Key`. Web stages are `search` / `fetch`; Academic uses `paper_search`. Preserve the string received by the adapter; the existing orchestrator's query trimming remains unchanged.

## Implementation tasks

### Task 1: Nimble metadata-only Search

**Files:**

- Create: `src/agent_search_gateway/providers/web/nimble.py`
- Create: `tests/providers/web/test_nimble.py`
- Create: `tests/fixtures/providers/nimble/search.json`
- Reference: `src/agent_search_gateway/providers/web/langsearch.py`, `tests/support/http.py`, `tests/support/web_diagnostics.py`
- Docs: Architecture D3/D7/D9; testing W1–W11 and the Nimble Search row.

- [x] **Step 1: Write the failing test**

Start with `test_nimble_search_posts_metadata_only_request`: construct the adapter directly with a recording requester and a complete synthetic success envelope. Search a Unicode/punctuation query. Assert exactly one POST, joined base/path, Bearer auth, `stage="search"`, the exact body above, ordered URL/title/description mapping and both body fields empty.

Add one behavior per cycle: base ending in slash/path prefix; absent/null optional text; unexpected answer/content ignored even when its type is invalid; empty/mixed/all-rejected arrays; invalid root/results; documented business failure; accurate candidate counts. Wrong non-null title/description types reject that item, not its valid neighbors.

- [x] **Step 2: Run test to verify it fails**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest tests/providers/web/test_nimble.py::test_nimble_search_posts_metadata_only_request -v
```

Expected: the missing Nimble adapter behavior is reported by the test, not an unrelated collection error. Later cases must fail on their own request/mapping/envelope assertion before the corresponding implementation.

- [x] **Step 3: Describe the minimal implementation**

```text
store injected name/base/SecretValue/JsonRequester
send one request_json(POST, endpoint(base, "/v2/search"), stage="search",
                      Bearer header, exact metadata-only body)
validate documented failure envelope; require root object and results list
for each item:
    validate URL string and optional title/description using Web helpers
    append KeywordSearchHit(url, title, description) with default empty bodies
    count accepted or existing candidate_rejection_reason(item, "url")
emit one provider_candidates_summary and return surviving hits
```

Keep diagnostics as a small module-local extractor where the generic search extractor does not match the vendor envelope. Reuse safe/best-effort diagnostics. Do not construct an HTTP client or retry inside the adapter.

- [x] **Step 4: Run test to verify it passes (and component suite)**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest tests/providers/web/test_nimble.py tests/providers/web/test_langsearch.py -v
```

Expected: all added cases and the reference adapter regressions pass. Add MockTransport cases for decode/nonretryable HTTP, diagnostics classification, redaction and diagnostic-only exceptions; use generic executor tests for exhaustive retry behavior.

- [x] **Step 5: Refactor (keep tests green)**

Keep parsing and response diagnostics consistent without parsing twice into externally visible events. Avoid a new vendor-common framework. Re-run the Step 4 command.

### Task 2: Nimble synchronous Markdown Extract

**Files:**

- Modify: `src/agent_search_gateway/providers/web/nimble.py` from Task 1
- Modify: `tests/providers/web/test_nimble.py`
- Create: `tests/fixtures/providers/nimble/extract.json`
- Reference: `src/agent_search_gateway/providers/web/common.py` and `src/agent_search_gateway/providers/web/exa.py`
- Docs: Architecture D3/D7; error handling §4.1/§6; testing F1–F10.

- [x] **Step 1: Write the failing test**

Add `test_nimble_fetch_requires_successful_matching_markdown`. With an admitted/normalized target, require a single Markdown-only Extract request and a candidate whose two body fields contain the returned text.

Cycle through `status="success"` versus documented failure/pending states and wrong types; absent/invalid data; missing/null/blank/non-string Markdown; absent/invalid/mismatched required returned URL; normalized-equivalent URL; unsolicited HTML; transport/decode failures. A successful status plus a nonmatching final URL must fail. Do not accept a queued task or poll for completion.

- [x] **Step 2: Run test to verify it fails**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest tests/providers/web/test_nimble.py -k fetch -v
```

Expected: Fetch is not implemented or fails the newly specified strict success/body/identity check.

- [x] **Step 3: Describe the minimal implementation**

```text
send one POST /v2/extract with the single target and formats=["markdown"]
require object; require exact status "success"
require the documented returned url to normalized_match the target
require data object and nonempty string data.markdown
return URLFetchCandidate(raw_content=markdown, content=markdown)
```

Use `parse_fetch_with_diagnostics` / `fetch_response_diagnostics` around the same side-effect-free parser if suitable. Business failures carry only allowlisted status/code/message diagnostics. Do not introduce redirect equivalence, browser options, polling or a fallback format.

- [x] **Step 4: Run test to verify it passes (and component suite)**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest tests/providers/web/test_nimble.py tests/providers/test_http_executor.py -v
```

Expected: Search remains metadata-only, strict Extract tests pass, diagnostic-only failure preserves successful parsing, and only the executor performs physical retries.

- [x] **Step 5: Refactor (keep tests green)**

Remove duplicated local envelope checks where useful, retain one request per physical attempt, and re-run Step 4.

### Task 3: Context.dev Search and provider-local query boundary

**Files:**

- Create: `src/agent_search_gateway/providers/web/context_dev.py`
- Create: `tests/providers/web/test_context_dev.py`
- Create: `tests/fixtures/providers/context_dev/search.json`
- Reference: `src/agent_search_gateway/providers/web/langsearch.py`, `tests/support/http.py`
- Docs: Architecture D4/D7; error handling §2/§4.2; testing W1–W11.

- [x] **Step 1: Write the failing test**

Start with `test_context_dev_search_posts_metadata_only_request`, asserting the exact two-field body, Bearer auth, correct prefix joining, query preservation and description mapping with empty bodies. Specifically assert the absence of `markdownOptions` and `highlightsOptions`.

Add `test_context_dev_search_rejects_query_over_500_characters` with 500/501-character boundary cases and a valid Unicode query. The out-of-range query raises the existing Web execution failure before sending any request; it must not be truncated or turned into a new public input rule. Also test empty direct-adapter input according to the documented 1-character lower bound.

Cover optional metadata, mixed/empty/all-rejected results, wrong envelope types, documented `error_code`/message failure, successful partial results, unsolicited Markdown/highlights and safe diagnostics.

- [x] **Step 2: Run test to verify it fails**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest tests/providers/web/test_context_dev.py -k search -v
```

Expected: the adapter behavior is missing; each subsequent boundary case fails before the corresponding check exists.

- [x] **Step 3: Describe the minimal implementation**

```text
validate the received query against the documented 1..500 character bound
send one POST /v1/web/search with query and numResults=10
validate the documented successful object/results envelope and explicit failures
map URL/title/description with existing Web helpers and CandidateCounts
ignore unsolicited page content/highlights; return discovery hits only
```

Keep Context-specific failure interpretation local. Do not require an invented top-level `success` field, reject a valid partial result solely for being partial, or add public query options.

- [x] **Step 4: Run test to verify it passes (and component suite)**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest tests/providers/web/test_context_dev.py tests/providers/web/test_nimble.py -v
```

Expected: all Search cases pass; the oversized query makes zero HTTP calls and other adapters' query contracts remain intact.

- [x] **Step 5: Refactor (keep tests green)**

Keep the length check and vendor envelope validation inside this module. Re-run Step 4; do not alter shared input limits or the parser.


### Task 4: Context.dev synchronous Markdown Scrape

**Files:**

- Modify: `src/agent_search_gateway/providers/web/context_dev.py` from Task 3
- Modify: `tests/providers/web/test_context_dev.py`
- Create: `tests/fixtures/providers/context_dev/scrape.json`
- Reference: `src/agent_search_gateway/providers/web/common.py`
- Docs: Architecture D4/D7; error handling §4.2; testing F1–F10.

- [x] **Step 1: Write the failing test**

Add `test_context_dev_fetch_requires_markdown_success`. Assert the exact single-URL Scrape body and nonempty expected candidate content.

Add separate cases for `markdown.success` absent/null/false/`1`/`"true"`, another successful format with failed Markdown, missing/non-object Markdown envelope, invalid/blank data, a non-object root, and an explicitly incompatible or invalid returned URL. Accept existing normalized-equivalent identities. Test any documented no-echo single-URL response only after confirming the response association contract; absence is not permission to ignore an explicitly returned bad identity.

- [x] **Step 2: Run test to verify it fails**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest tests/providers/web/test_context_dev.py -k fetch -v
```

Expected: the missing Fetch implementation or the particular missing strict per-format check fails.

- [x] **Step 3: Describe the minimal implementation**

```text
send one POST /v1/web/scrape for the normalized target
enable formats.markdown and sharedParams.mainContentOnly only
validate the required envelope and any documented returned target identity
require markdown object and markdown.success is True
require markdown.data is a nonblank string
return URLFetchCandidate with that verified Markdown in both body fields
```

HTTP success, HTML success, metadata, or an error message is insufficient. Keep the parser side-effect-free for reuse by the existing Fetch diagnostic helpers. No scrape-to-search fallback, extra formats or browser actions.

- [x] **Step 4: Run test to verify it passes (and component suite)**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest tests/providers/web/test_context_dev.py tests/providers/test_http_executor.py -v
```

Expected: Fetch failures remain typed, no unrelated body is returned, diagnostics use safe classifications, and the query-limit/Search cases remain green.

- [x] **Step 5: Refactor (keep tests green)**

Keep business validation separate from best-effort diagnostic formatting and re-run Step 4. Do not alter normalization rules.

### Task 5: Valyu web-only Search

**Files:**

- Create: `src/agent_search_gateway/providers/web/valyu.py`
- Create: `tests/providers/web/test_valyu.py`
- Create: `tests/fixtures/providers/valyu/web_search.json`
- Reference: `src/agent_search_gateway/providers/web/langsearch.py`, `src/agent_search_gateway/providers/diagnostics.py`
- Docs: Architecture D5/D7/D9; error handling §4.3; testing W1–W11.

- [x] **Step 1: Write the failing test**

Add `test_valyu_search_posts_web_only_request`, asserting X-API-Key, unchanged query, exact bounded body and a single request. Use an envelope with `success: true`, ordered results and an optional warning. Assert URL/title/description mapping and empty body fields even when upstream supplies content.

Add separate cases for every wrong `success` value, including `1`, `"true"` and missing; malformed root/results; empty/mixed/all-rejected arrays; invalid optional field types; valid warnings; correct count events; diagnostics failure that preserves a valid result. Exact request equality excludes `url_only`, fast mode, AI answer calls and per-hit Contents requests.

- [x] **Step 2: Run test to verify it fails**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest tests/providers/web/test_valyu.py -k search -v
```

Expected: the missing Web Valyu implementation, then the specific absent envelope/candidate behavior, causes the failure.

- [x] **Step 3: Describe the minimal implementation**

```text
send POST /v1/search with search_type="web" and response_length=1000
require object; require root["success"] is True; require results list
preserve valid success when only nonfatal warnings are present
map URL/title/description to discovery-only hits, rejecting individual invalid items
emit one search/adapter candidate summary
```

Use an adapter-local business-aware diagnostic extractor. A generic "results is a list" classifier would misclassify `success: false` plus an array. Select only safe scalar error/status fields. Bounded returned text is not a billing limit and must not be described as one.

- [x] **Step 4: Run test to verify it passes (and component suite)**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest tests/providers/web/test_valyu.py tests/providers/web/test_langsearch.py tests/observability/test_provider_diagnostics.py -v
```

Expected: strict boolean validation, tolerant item handling, warning preservation and safe diagnostics all pass without modifying shared observability.

- [x] **Step 5: Refactor (keep tests green)**

Reuse local request headers and envelope parsing only where their contracts are identical. Do not import the future Academic Valyu adapter or add a shared Valyu base class. Re-run Step 4.

### Task 6: Valyu synchronous single-URL Contents

**Files:**

- Modify: `src/agent_search_gateway/providers/web/valyu.py` from Task 5
- Modify: `tests/providers/web/test_valyu.py`
- Create: `tests/fixtures/providers/valyu/contents.json`
- Reference: `src/agent_search_gateway/providers/web/exa.py` and `src/agent_search_gateway/providers/web/common.py`
- Docs: Architecture D5/D7; error handling §4.4/§6; testing F1–F10.

- [x] **Step 1: Write the failing test**

Add `test_valyu_fetch_uses_matching_successful_contents_result`. Include an unsolicited other result before the matching one to prove that selecting the first result is insufficient. Assert exactly one requested URL, synchronous normal extraction, summary/screenshot disabled, short response, X-API-Key and `stage="fetch"`.

Cycle through root `success` wrong types/false/missing; wrong results type; no matching result; matching result `status` missing/invalid/`failed`/`not_found`; missing/null/blank/object content; explicit invalid or incompatible returned URL; explicit incompatible `final_url`; normalized-equivalent URL/final URL; valid extra results. Do not accept an async job envelope.

- [x] **Step 2: Run test to verify it fails**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest tests/providers/web/test_valyu.py -k fetch -v
```

Expected: Fetch is absent or the newly tested identity/status/body invariant fails.

- [x] **Step 3: Describe the minimal implementation**

```text
POST /v1/contents once with the approved one-URL synchronous body
require object, exact root success True and results list
locate a valid result whose returned url normalized_matches the requested target
require that result's status == "success"
if final_url is present, validate it with the same existing normalization
require nonblank textual content
return the associated text in URLFetchCandidate; otherwise raise Web failure
```

Ignore unsolicited entries as possible sources of content; never use their bodies for the target. A missing or invalid matching result is failure. Preserve the existing URL-equivalence policy even if the vendor documents looser redirect heuristics. Reuse Fetch diagnostic helpers and executor HTTP/decode handling.

- [x] **Step 4: Run test to verify it passes (and component suite)**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest tests/providers/web/test_valyu.py tests/providers/test_http_executor.py -v
```

Expected: only verified matching successful text is returned; no polling, extra extraction, AI request or SDK retry occurs. Existing Search tests remain green.

- [x] **Step 5: Refactor (keep tests green)**

Share only module-local checks that preserve both operations' exact semantics. Re-run Step 4.

### Task 7: Valyu Academic request, envelope and minimum paper identity

**Files:**

- Create: `src/agent_search_gateway/providers/academic/valyu.py`
- Create: `tests/providers/academic/test_valyu.py`
- Create: `tests/fixtures/providers/valyu/paper_search.json`
- Reference: `src/agent_search_gateway/providers/academic/core.py`, `src/agent_search_gateway/providers/academic/common.py`, `tests/support/http.py`, `tests/support/academic_diagnostics.py`
- Docs: Architecture D6; error handling §4.3/§5; testing P1/P3/P6/P7/P9–P12.

- [x] **Step 1: Write the failing test**

Add `test_valyu_paper_search_posts_academic_only_request`. Use a synthetic academic paper result containing the documented required response fields, a nonempty illustrative upstream result ID, title, landing URL and `source_type="paper"`. Assert the complete request body, stage, auth, custom base prefix, one request and a minimal `PaperSearchHit(source="valyu", ...)`.

Then test exact boolean success, root/results types, empty success, successful warnings, non-paper classifications and explicit generic Web provenance, missing/blank/wrong-type native ID/title/URL, invalid URL scheme/host/port, and mixed valid/invalid order. The minimal valid paper without optional metadata must survive the real `PaperAggregator(["valyu"]).aggregate(hits)`.

For P6, reject missing, blank or wrong-type result IDs, titles or invalid landing URLs. Accept opaque upstream result IDs for otherwise valid paper candidates; do not invent a chunk discriminator, synthesize IDs, or require whole-paper granularity.

- [x] **Step 2: Run test to verify it fails**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest tests/providers/academic/test_valyu.py::test_valyu_paper_search_posts_academic_only_request -v
```

Expected: the Academic adapter is missing, then each newly introduced identity or envelope check fails until implemented.

- [x] **Step 3: Describe the minimal implementation**

```text
construct ValyuProvider with injected executor, SecretValue and api_url
POST join_url(base, "v1/search"), stage="paper_search", X-API-Key
send exact proprietary / academic-preset request
as_mapping(root); require success is True; as_list(results), else protocol_failure
map_paper_candidates("valyu", results, _map_item, logger=module_logger):
    require dict and documented paper classification consistent with academic provenance
    read native id/title/url with text()
    reject missing/invalid result id, title or url
    validate landing URL with normalize_url()
    return PaperSearchHit(source="valyu", source_id=native_id, title=title, url=url), ""
```

Use the actual upstream `id`, not a transaction ID, array index, synthesized hash or guessed chunk-to-paper transformation. Fixtures represent the documented result-ID contract. Distinct result IDs for one paper may be merged via DOI/arXiv or existing conservative bibliographic matching; sparse records may remain duplicated. No production identity change or stability repeat is required. Catch the expected URL input failure for a bad candidate, not cancellation or arbitrary errors.

A module-local response diagnostic extractor must check `success is True`; do not reuse `json_candidates_diagnostics` alone for a business-status envelope. Preserve the existing `ProtocolFailure` contract and allowlisted candidate reasons.

- [x] **Step 4: Run test to verify it passes (and component suite)**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest tests/providers/academic/test_valyu.py tests/providers/academic/test_core.py tests/academic/test_paper_aggregator_identity.py -v
```

Expected: valid minimum papers are accepted by aggregation; non-papers and invalid required identity are rejected per item; empty/all-rejected lists are successful; business/envelope failures are ProtocolFailure.

- [x] **Step 5: Refactor (keep tests green)**

Use the existing mapper for counts and rejection logs once. Keep this module independent of `src/agent_search_gateway/providers/web/valyu.py`. Re-run Step 4.

### Task 8: Valyu optional bibliographic mapping and safe Academic diagnostics

**Files:**

- Modify: `src/agent_search_gateway/providers/academic/valyu.py` from Task 7
- Modify: `tests/providers/academic/test_valyu.py`
- Reference: `src/agent_search_gateway/academic/normalization.py`, `src/agent_search_gateway/academic/aggregator.py`, `src/agent_search_gateway/providers/diagnostics.py`, `tests/support/academic_diagnostics.py`
- Docs: Architecture D6/D9; error handling §5/§7; testing P2/P4/P5/P8/P12.

- [x] **Step 1: Write the failing test**

Add `test_valyu_paper_search_maps_explicit_bibliographic_fields`. Extend a synthetic paper with documented `authors`, `abstract`, `doi`, `publication_date` and `citation_count`. Assert exact existing Python types and canonical identifiers, then run actual aggregation.

Add distinct cases for a supported arXiv landing URL and DOI URL; malformed or unrelated identifier URLs; invalid DOI/arXiv values; invalid calendar dates; null or wrong-type optional values; authors containing invalid elements; citation count `0` versus negative/string/bool. An explicit abstract maps; generic `content` or `description` alone does not.

Use real HTTP transport for diagnostic classification/redaction and ordinary diagnostic-extractor exceptions. Use `event_fields`, `assert_candidate_counts` and `assert_private_payload_absent` from the existing Academic support module. Do not reuse its narrowly hardcoded `assert_json_candidates` fixture expectations for this different matrix.

- [x] **Step 2: Run test to verify it fails**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest tests/providers/academic/test_valyu.py::test_valyu_paper_search_maps_explicit_bibliographic_fields -v
```

Expected: the required-identity-only implementation lacks the asserted optional mapping. Add malformed optional-field tests before broadening the mapper.

- [x] **Step 3: Describe the minimal implementation**

```text
authors = string_tuple(documented authors)
abstract = text(documented abstract) only
published_date = parse_iso_date(publication_date)
citation_count = nonnegative_int(citation_count)  # preserve 0; reject bool
doi = normalize_doi(explicit DOI) or ""
arxiv_id = normalize_arxiv_id(unambiguous supported identifier URL) or ""
use supported identifier URL as DOI fallback only when normalization succeeds
leave venue/pdf/updated date/OA/topics/license and other unverified fields at defaults
return the existing PaperSearchHit fields without adding a public identifier
```

If a later verified schema explicitly supplies additional supported metadata, map it with its actual type and a focused failing test; do not invent field names or make a per-result request. Bad nonempty identifiers and wrong date types can cause the aggregator to discard an otherwise valid paper, so invalid optional values must be cleared at this boundary.

Keep business diagnostics scalar, bounded and best-effort. Do not swallow cancellation. Reject malformed candidates without invalidating the whole successful results list.

- [x] **Step 4: Run test to verify it passes (and component suite)**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest tests/providers/academic/test_valyu.py tests/academic/test_identifier_normalization.py tests/academic/test_paper_aggregator_identity.py tests/academic/test_paper_aggregator_merge.py -v
```

Expected: exact optional values map correctly; invalid optional data does not poison valid minimum identity; generic page text remains outside abstract; counts and safe diagnostics are accurate.

- [x] **Step 5: Refactor (keep tests green)**

Keep any helper private and focused. Reuse existing normalizers, leave the public PaperIdentifiers model and aggregation algorithm intact, and re-run Step 4.


### Task 9: Register the four integrations and verify existing runtime/workflows

**Files:**

- Modify: `src/agent_search_gateway/providers/defaults.py:5-30,194-200`
- Modify: `src/agent_search_gateway/providers/academic/defaults.py:3-15,44-45`
- Modify: `tests/providers/test_registry.py`
- Modify: `tests/providers/academic/test_registry_defaults.py`
- Modify: `tests/unit/test_config_web_providers.py`
- Modify: `tests/unit/test_config_academic_providers.py`
- Modify: `tests/runtime/test_new_web_runtime_assembly.py`
- Modify: `tests/runtime/test_academic_runtime_assembly.py`
- Modify: `tests/runtime/test_pooled_providers.py`
- Modify: `tests/doctor/test_config.py`, `tests/doctor/test_no_network.py`
- Create: `tests/acceptance/test_nimble_context_valyu.py`
- Modify: `tests/orchestrators/test_paper_provider_filtering.py`, `tests/orchestrators/test_paper_search_pipeline.py`
- Reference: `src/agent_search_gateway/runtime.py:164-216,238-260,282-295,463-510`, `tests/runtime/conftest.py`, `tests/acceptance/test_gateway_workflows.py`, `tests/support/fakes.py`
- Docs: Architecture D1/D7/D8/D9/D10; testing §3/§4.

This task connects already-tested adapters to the existing system. Keep the initial registry test RED before adding registration entries. The remaining scenarios are integration regressions, not justification to redesign the core.

- [x] **Step 1: Write the failing test**

Add `test_new_rest_providers_are_registered_in_approved_order` to the Web registry suite. Before registration, assert the missing names explicitly so the failure identifies the absent feature. Verify 29 Web registrations and the exact suffix:

```python
["baiduqianfan", "langsearch", "nimble", "context_dev", "valyu"]
```

Every new Web entry uses its own factory, both capabilities, required auth and `frozenset({"api_url"})`. Update the existing `registrations[24:]` assertion while retaining the entire prior prefix/order. The Academic test expects the existing six names followed by `valyu`, its own factory, auth `"required"`, contact `"none"`, and `api_url` only.

Add focused integration cases in the listed files, using synthetic config and real default factories:

| Area | Cases / observable assertions |
|---|---|
| Config | Independent Search/Fetch flags; Academic enabled separately; required enabled credentials; two credential members; accepted existing strategy/proxy/member options; existing invalid options/limits/endpoint cases; absence of implicit limits |
| Runtime | Custom member base URL and actual executor injection; one logical provider for multiple credentials; Search/Fetch facade identity for one Web provider; existing configured Fetch order and appended fallback order |
| Category selection | Web-only Valyu, Academic-only Valyu, both enabled with the same synthetic `VALYU_API_KEY` reference; each operation reaches its correct adapter and request shape |
| Pool state | Web and Academic pools/member gates are distinct; reserve Web capacity, prove Academic can still execute, and release with `await reservation.release()` in `finally`; also prove consuming a configured rate window or failing a Web member does not consume/select Academic members |
| Fallback | With `fill_first` and two distinct mock member hosts, empty, partial and all-rejected successful results use only the first member; terminal HTTP or business failure uses existing next-member fallback |
| Physical retry | One representative HTTP 429 then success uses the same selected member/executor and existing per-attempt gates; do not duplicate every generic retry/cancellation/proxy permutation per vendor |
| Doctor | Generic credential checks distinguish the two Valyu categories, redact keys and send no new vendor health/network request |

For pool tests, use `only_member` / `configured_capacity` where appropriate and existing controlled clocks/events. Do not wait through real long rate windows. An explicit limit in a test is not a new default.

Add public workflow cases to the new acceptance module using the existing isolated daemon pattern, `Runtime.build(..., http_client_factory=...)`, MockTransport and test-only LLM fakes:

1. Parameterize the three Web providers. Invoke selected keyword search through the normal CLI/daemon path, read its result file and verify the existing `{"url", "abstract"}` record shape, title fallback, normalized deduplication/admission, empty stored body and `NEED_FETCH` state. Fetch/clean/LLM must not run during Search.
2. Follow that admission with explicit Fetch while only that provider's Fetch flag is enabled. Verify the actual Extract/Scrape/Contents request and the ordinary judgment/cleaning/focus/storage/output path. Do not replace the new adapter with a fake.
3. An unadmitted URL sends zero provider requests. Failed/mismatched/blank extraction cannot populate body state; a representative next-provider fallback may then produce the valid body.
4. Disabled and unselected providers receive no request. Default fan-out over enabled providers retains existing semantics. Cover one healthy plus one failed provider, all failed, and valid zero results in both Web and Academic orchestration, reusing the existing focused suites.
5. Selected Valyu paper search uses only Academic Valyu. With another Academic provider, verify DOI/arXiv merge and metadata completion, and independent output when neither strong nor complete weak identity matches. For the sparse case avoid an accidental same-title/year/author weak match. Assert existing `sources` and `identifiers`, never a new public Valyu ID.
6. Disable OA in focused tests, and run existing OA regression separately. Do not introduce a new per-hit enrichment request.

Use existing CLI/MCP contract suites for transport parity; no new MCP route or full transport matrix is needed.

- [x] **Step 2: Run test to verify it fails**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest tests/providers/test_registry.py::test_new_rest_providers_are_registered_in_approved_order -v
```

Expected: `nimble`, `context_dev` and `valyu` are absent before the default-registry edit. Run the Academic counterpart likewise. For subsequent already-green infrastructure cases, record regression evidence rather than claiming a fabricated initial failure.

- [x] **Step 3: Describe the minimal implementation**

```text
import the three completed Web adapters
append their WebProviderRegistration entries after langsearch
import Academic ValyuProvider
append AcademicProviderRegistration("valyu", ValyuProvider,
                                     _ALLOWED_OPTIONS, "required", "none") after core
let the existing config parser, runtime factory and pooled facades do the rest
```

Do not add a vendor branch to runtime/config/doctor or modify pooling. If a test identifies an adapter constructor or mapping mismatch, fix that new adapter with a targeted test. Keep Web and Academic Valyu separate even when their environment reference is identical.

- [x] **Step 4: Run test to verify it passes (and component suite)**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest tests/providers tests/runtime tests/unit/test_config_web_providers.py tests/unit/test_config_academic_providers.py tests/doctor tests/acceptance/test_nimble_context_valyu.py tests/orchestrators/test_paper_provider_filtering.py tests/orchestrators/test_paper_search_pipeline.py -v
```

Expected: registrations, real assembly, correct requests, state isolation and workflow assertions pass. Full documentation-count contracts are updated in Task 10 before the repository-wide gate.

- [x] **Step 5: Refactor (keep tests green)**

Keep adapter factories independent, reuse existing test utilities and parameterize only truly identical cases. Do not build a second test/runtime framework. Re-run Step 4 after any refactor.

### Task 10: Disabled configuration examples and accurate capability documentation

**Files:**

- Modify: `config.example.toml`
- Modify: `README.md`
- Modify: `docs/public-interface.md`
- Modify: `docs/provider-rate-limits.md`
- Modify: `CHANGELOG.md`
- Modify: `tests/docs/test_documented_config.py`
- Modify: `tests/docs/test_installation_contract.py`
- Reference: `tests/docs/test_documented_config.py:142-168,360,609-641,909`
- Docs: Architecture D8/D10/§6/§7; testing §6.

- [x] **Step 1: Write the failing test**

Extend existing documented-config tests to expect all four new disabled tables, exact base URLs and environment reference names, and independent enablement. For Academic Valyu, add an explicit enabled test: the existing template loop only enables Web entries and Unpaywall.

Update the provider-selection fixture's 22 Web templates to 25, keeping all previous entries. Update the rate-reference contract to cover **36 unique provider names**, while documentation accurately states **37 registrations = 29 Web + 7 Academic + 1 OA**. Retain one Valyu rate-table row covering both categories. This keeps the existing name-set coverage test valid instead of accidentally dropping or double-counting an entry.

Extend installation documentation assertions for the installed alias without rewriting canonical command examples. Do not alter the existing CI invocation/matrix assertions.

- [x] **Step 2: Run test to verify it fails**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest tests/docs/test_documented_config.py tests/docs/test_installation_contract.py -v
```

Expected: the newly required provider examples, names/counts and alias documentation are not yet present.

- [x] **Step 3: Describe the minimal implementation**

Add the existing-schema credential arrays:

| Table | Initial flags | Credential base | `api_key_env` |
|---|---|---|---|
| `web_providers.nimble` | `enable_search=false`, `enable_fetch=false` | `https://sdk.nimbleway.com` | `NIMBLE_API_KEY` |
| `web_providers.context_dev` | both false | `https://api.context.dev` | `CONTEXT_DEV_API_KEY` |
| `web_providers.valyu` | both false | `https://api.valyu.ai` | `VALYU_API_KEY` |
| `academic_providers.valyu` | `enabled=false` | `https://api.valyu.ai` | `VALYU_API_KEY` |

Use `[[...credentials]]`, with `api_url` and `api_key_env` in the member table, following the current example. Omit unverified member rate/concurrency values; optional unset limits remain unset. Do not auto-enable new providers or change installed user configuration.

In README/public-interface/rate reference/changelog, document:

- Three Web capability rows and a separate Academic capability entry.
- Explicit `--provider nimble`, `--provider context_dev`, `--provider valyu` for the applicable **search** commands.
- Fetch provider selection through isolated/configured Fetch enablement/order; `url-fetch --provider` is unsupported.
- Metadata-only gateway Search, explicit Fetch and sparse Academic metadata; Valyu standard Search may retrieve/charge upstream content even when discarded locally.
- Valyu's independent category pools and issue #119; local response size/request limits are not a shared billing cap.
- Four opt-in tables and daemon restart after changing configuration.
- `asg` installed with the package, same main function/help naming/version/lifecycle/paths/errors, canonical CLI and MCP unchanged; no `asg-mcp`.
- The current release's normal Unreleased changelog entry, without changing the version.

Use source-backed account/plan policies in the rate reference. A reliable published fixed limit may be documented, but do not invent a numeric window when the source only describes account-specific limits. Update checked-date expectations for the three new names to the actual implementation verification date, while preserving older rows' dates. Do not update `docs/site/index.html` unless a real maintained enumeration is found; none was identified during planning.

- [x] **Step 4: Run test to verify it passes (and component suite)**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest tests/docs tests/unit/test_config_web_providers.py tests/unit/test_config_academic_providers.py -v
```

Expected: disabled examples load without new keys; enabling each entry requires its proper credential; Web/Academic Valyu remain separate; all documentation names/counts and existing installation contracts agree.

- [x] **Step 5: Refactor (keep tests green)**

Use one clear Valyu rate row with both category policies rather than duplicating the name and breaking the set-based contract. Remove redundant documentation while preserving the billing/identity limitations. Re-run Step 4.

### Task 11: Package-level asg alias and installed-command parity

**Files:**

- Modify: `pyproject.toml:46-48`
- Modify: `tests/unit/test_package_metadata.py`
- Modify: `tests/mcp/wheel_smoke.py`
- Reference: `tests/mcp/wheel_smoke.py:22-29,71-125`, `tests/acceptance/test_gateway_workflows.py:76-116`, `.github/workflows/ci.yml:128-148`
- Docs: Architecture D2; testing §5; alias documentation from Task 10.

- [x] **Step 1: Write the failing test**

Add `test_console_scripts_share_cli_entrypoint` using `tomllib` to assert:

```python
scripts["agent-search-gateway"] == scripts["asg"] == "agent_search_gateway.cli:main"
scripts["agent-search-gateway-mcp"] == "agent_search_gateway.mcp.__main__:main"
```

Extend the existing wheel smoke script, which already runs in separate base and MCP-extra installations:

1. Locate `asg` in the provided bin directory and verify resolution into that tool environment. Check each executable against its own expected installed path; the two generated script files need not be the same file.
2. Run canonical and alias with `--help`, `--version`, `start --help`, `keyword-search --help`, malformed arguments, and a missing-daemon keyword request. Compare applicable `(returncode, stdout, stderr)`; both keep the canonical program name.
3. Start a private daemon with an installed `Runtime`, an existing LangSearch MockTransport and inert/test-only LLM behavior. Run the same selected keyword request through each installed executable, asserting provider/query semantics and result JSONL schema/content. Validate each generated output path separately instead of comparing random filenames.
4. Keep base-mode optional-import rejection, production-import provenance and the existing MCP checks.

The wheel script runs under `-I`, outside the source-tree import path. Do not import pytest or `tests.mcp._support`: the latter imports MCP/uvicorn and would contaminate the base installation. A small standard-library/installed-runtime helper inside `wheel_smoke.py` is sufficient. Use `await asyncio.to_thread(_run, ...)` for synchronous subprocess calls while the private daemon runs on the event loop.

- [x] **Step 2: Run test to verify it fails**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest tests/unit/test_package_metadata.py::test_console_scripts_share_cli_entrypoint -v
```

Expected: the `asg` script entry is absent. Build/install the pre-change wheel in a fresh isolated tool directory when validating the new installed-command assertion; it should fail because the executable is missing, not because a global alias happened to exist.

- [x] **Step 3: Describe the minimal implementation**

```toml
[project.scripts]
agent-search-gateway = "agent_search_gateway.cli:main"
agent-search-gateway-mcp = "agent_search_gateway.mcp.__main__:main"
asg = "agent_search_gateway.cli:main"
```

No wrapper, parser branch, shell alias, daemon rename, new path or MCP alias is needed. Keep the existing wheel CI calls; extending the invoked script already covers both installation modes.

- [x] **Step 4: Run test to verify it passes (and component suite)**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest tests/unit/test_package_metadata.py tests/cli/test_cli.py tests/docs/test_installation_contract.py tests/mcp/test_entrypoint.py -v
```

Then execute **both** isolated wheel modes using the exact commands in the final package gate below. Expected: the installed alias exists, resolves correctly, matches canonical behavior for success and failure, and base install still avoids optional MCP imports.

- [x] **Step 5: Refactor (keep tests green)**

Keep daemon startup/cleanup bounded and stop only the helper's own daemon. Reuse the wheel script's existing runner/environment functions. Re-run Step 4 and the affected wheel modes if the helper changes.


### Task 12: Bounded live harnesses with offline evidence validation

**Files:**

- Create: `tests/integration/test_live_nimble.py`
- Create: `tests/integration/test_live_context_dev.py`
- Create: `tests/integration/test_live_valyu.py`
- Create: `tests/unit/test_live_nimble_context_valyu_validation.py`
- Reference: `tests/integration/test_live_langsearch.py`, `tests/unit/test_live_langsearch_validation.py`, `tests/cli/test_cli.py`, `tests/acceptance/test_gateway_workflows.py`
- Docs: Testing L1–L7 and §7; error handling §8.

- [x] **Step 1: Write the failing test**

Write offline tests for the new harness before making any real request. Start with `test_nimble_live_search_requires_positive_retrieval`, using an injected MockTransport and isolated paths to prove that HTTP success with an empty result is not reported as positive retrieval. Keep the test collectable while its harness is absent, as in the earlier adapter tasks.

Exercise each operation's evidence collector with synthetic success and failure. Validate:

- Missing environment reference is reported without displaying its value; no attempt occurs.
- Endpoint, method and complete request body guards catch unexpected operations, per-hit extraction, non-academic paper requests, or accidental answer/highlights options.
- CLI-to-private-daemon execution reaches the intended real adapter; Fetch cannot pass using a cached body or another provider.
- Safe HTTP/status/count evidence resets per physical attempt; a prior success status cannot mask a later network failure.
- An empty primary Search allows at most one bounded alternate query; transport/auth/credit/schema failures do not trigger a new business query.
- Fetch requires admitted identity, the expected vendor success signal and nonempty matched text.
- Academic success requires at least one paper accepted by the real aggregator, with a nonempty upstream result ID, valid title/landing URL and matching paper provenance. No whole-paper ID granularity or repeat-stability check is required.
- Deadline exhaustion includes retry/backoff time, cancels owned work and cleans up the private daemon/runtime without touching another process.
- Diagnostics contain no credential values, arbitrary response bodies, sensitive URL parameters or account details.

Parameterize shared evidence rules where useful, while retaining vendor-specific payload/status assertions. This test module exercises test-harness behavior; it must not add methods to production classes.

- [x] **Step 2: Run test to verify it fails**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest tests/unit/test_live_nimble_context_valyu_validation.py::test_nimble_live_search_requires_positive_retrieval -v
```

Expected: the requested evidence rule is not yet implemented. A missing service key, blocked network or skipped integration test is not the expected RED.

- [x] **Step 3: Describe the minimal implementation**

Follow the existing LangSearch harness's isolated configuration, safe evidence, injected client factory, bounded `_run(..., budget=90)` and cleanup pattern. The new modules are opt-in under `WEB_SEARCH_RUN_INTEGRATION=1`; their offline validation remains runnable with that flag off. Reuse a small local test helper only if it removes actual repeated orchestration; do not create a production live-test framework.

```text
build isolated config and temporary RuntimePaths
enable only the operation's target provider; disable unrelated/OA providers
check presence of required environment references without printing secrets
construct actual Runtime and private ForegroundDaemon with injectable transport
run actual CLI request using the existing CLI syntax
collect redacted physical-attempt/status/result evidence
validate operation-specific positive evidence
finish within one wall-clock budget, closing only owned resources
```

For Search, pass the existing provider selector. For Fetch, there is no `--provider`: enable only the target Fetch provider, admit a known suitable URL through the test-supported admission workflow, and use a fresh store so no cached body can satisfy the test. Fixture admission in the isolated test is permitted; production admission enforcement remains unchanged. Task 9 separately covers Search → admission → explicit Fetch end to end.

Mock existing Fetch LLM stages and keep OA disabled to avoid unrelated paid calls. Evidence must show the vendor request and parse outcome, not merely the final CLI return code. Do not require a network-generated LLM summary to prove extraction.

Use these separately reported tests/evidence labels:

| Label | Live test | Required positive evidence |
|---|---|---|
| L1 | `test_live_nimble_search` | Real `/v2/search`, exact metadata-only request, at least one usable URL-bearing discovery hit; stored Search bodies empty |
| L2 | `test_live_nimble_fetch` | Fresh admitted URL, real `/v2/extract`, exact successful status, compatible identity and nonempty Markdown |
| L3 | `test_live_context_dev_search` | Real `/v1/web/search`, no per-hit Markdown/highlights options, usable metadata hit |
| L4 | `test_live_context_dev_fetch` | Real `/v1/web/scrape`, Markdown success and nonempty text with echoed or verified single-URL association |
| L5 | `test_live_valyu_search` | Real `/v1/search`, `search_type="web"`, strict successful envelope and usable title/URL metadata |
| L6 | `test_live_valyu_fetch` | Real `/v1/contents`, one URL, matching successful result, accepted final identity and nonempty textual content |
| L7 | `test_live_valyu_paper_search` | Real proprietary/academic-only request, actual paper/source classification, nonempty result ID/title/valid landing URL, accepted aggregate records and recorded optional-field quality |

For L7, require a successful academic-only request, real paper/source classification and at least one matching accepted aggregate record with a nonempty upstream result ID, nonempty title and valid landing URL. Record counts of accepted records with native IDs and optional authors/abstract/date/DOI/arXiv fields, without dumping payloads. Opaque result IDs and missing optional metadata do not fail L7. Do not synthesize an ID or relax the paper predicate. A valid empty primary response may use one bounded alternate query; no repeat for cross-query stability is required. Existing aggregation stays unchanged.

A service/key/plan/credit/network/schema/empty-result problem must be classified for the specific operation. Preserve ordinary executor retries within the deadline. No unbounded reruns or extra modes are authorized by the smoke plan.

- [x] **Step 4: Run test to verify it passes (and component suite)**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest tests/unit/test_live_nimble_context_valyu_validation.py tests/unit/test_live_langsearch_validation.py -v
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest tests/integration/test_live_nimble.py tests/integration/test_live_context_dev.py tests/integration/test_live_valyu.py -v
```

Expected: deterministic harness validation passes without vendor traffic; all seven live tests are skipped while opt-in is off. Run the actual live operations only at the live gate below, after offline/package verification.

- [x] **Step 5: Refactor (keep tests green)**

Keep evidence helpers small, callbacks best-effort and cleanup bounded. Retain independent L1–L7 results even when common harness code is shared. Re-run Step 4.

## Final verification gates

These gates validate the completed implementation; they are not instructions to execute production work during this planning task. Resolve an observed failure within the approved boundary, re-run the affected check, then proceed. Do not repeatedly rerun unrelated suites after a docs-only correction.

### Gate A: Complete offline tests, quality and dependency review

Run from the target worktree with the integration flag explicitly off. Use the repository's locked environment and existing tools; do not alter a shared interpreter or unrelated checkout.

```bash
uv sync --locked --group dev --extra mcp
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp ruff format --check src tests scripts
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp ruff check .
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp mypy src tests scripts
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -v
uv audit --locked --preview-features audit-command
```

Record exit status and meaningful failure/skipped counts. A vulnerability/network failure in the audit is a separate unresolved gate, not an excuse to change dependencies or `uv.lock` silently.

The full offline run includes existing selection, retries, proxy/TLS, cancellation, diagnostics, admission, body lifecycle, Academic aggregation/OA, CLI and MCP regressions. There is no new MCP feature requiring a separate provider-specific MCP matrix. Add a focused regression only for a concrete uncovered behavior.

### Gate B: Documentation and isolated wheel installations

Build and check generated documentation:

```bash
uv run --locked --group docs --extra mcp python scripts/build_docs.py
uv run --locked --group docs --extra mcp python - <<'PY'
from pathlib import Path

for name in ("site/index.html", "site/api/agent_search_gateway.html"):
    target = Path(name)
    assert target.is_file(), name
    assert "{{PROJECT_VERSION}}" not in target.read_text(encoding="utf-8"), name
print("Documentation output and version substitution verified.")
PY
```

Use an isolated output directory and separate uv tool roots for base and MCP-extra installs. The following Python wrapper intentionally passes argument lists to subprocesses, avoiding shell expansion of wheel paths. It creates only its own temporary directory under this worktree, removes that directory on exit, and does not reinstall the user's global command.

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp python - <<'PY'
import os
from pathlib import Path
import subprocess
import tempfile

repo = Path.cwd()
smoke = repo / "tests/mcp/wheel_smoke.py"

def run(args, *, env=None):
    subprocess.run(args, cwd=repo, env=env, check=True)

with tempfile.TemporaryDirectory(prefix=".asg-wheel-verify-", dir=repo) as temporary:
    root = Path(temporary)
    dist = root / "dist"
    run(["uv", "build", "--out-dir", str(dist)])
    wheels = list(dist.glob("*.whl"))
    assert len(wheels) == 1, f"Expected one built wheel, found {len(wheels)}"
    wheel = wheels[0].resolve()
    for mode in ("base", "mcp"):
        tool_dir = root / mode / "tools"
        bin_dir = root / mode / "bin"
        bin_dir.mkdir(parents=True)
        env = os.environ.copy()
        env.update(
            UV_TOOL_DIR=str(tool_dir),
            UV_TOOL_BIN_DIR=str(bin_dir),
            WEB_SEARCH_RUN_INTEGRATION="0",
        )
        requirement = (
            str(wheel)
            if mode == "base"
            else f"agent-search-gateway[mcp] @ {wheel.as_uri()}"
        )
        run(["uv", "tool", "install", "--force", requirement], env=env)
        python = tool_dir / "agent-search-gateway/bin/python"
        assert python.is_file(), f"Missing installed interpreter for {mode}"
        run(
            [str(python), str(smoke), "--mode", mode, "--bin-dir", str(bin_dir)],
            env=env,
        )
        print(f"Installed wheel smoke passed: {mode}")
PY
```

Expected: one wheel and sdist build successfully; each installed `asg` and canonical executable resolves inside its own environment; help/version/parser/lifecycle/business behavior passes; base remains independent of optional MCP imports; MCP-extra retains its existing smoke behavior. The wheel script's current isolated child process/import-provenance checks remain in force.

Use the existing CI definition unchanged for its platform/Python matrix and pinned secret-scanning action. Local checks on one interpreter do not establish that Ubuntu 3.11/3.12/3.13/3.14 and macOS 3.12 all passed.

### Gate C: Seven bounded, separately reported live operations

The user has already supplied provider environment variables. Check that each configured reference exists without printing it; no extra permission request is needed for the specified bounded smoke tests. Do not run the whole live integration suite: it would invoke unrelated providers.

After Gates A/B, run only the three new files with opt-in enabled:

```bash
WEB_SEARCH_RUN_INTEGRATION=1 uv run --locked --extra mcp pytest tests/integration/test_live_nimble.py tests/integration/test_live_context_dev.py tests/integration/test_live_valyu.py -v -rPs
```

The `-rPs` report includes passing tests' captured safe evidence and skip reasons, so one run supplies the L1–L7 evidence without another paid invocation. The harness must select the intended search provider and restrict Fetch configuration as described in Task 12. Do not add a nonexistent pytest or Fetch `--provider` option. Network commands in LocalHost may use the existing `CODEXPRO_TOOL_*_PROXY` settings temporarily where necessary; do not change global proxy/ngrok settings or print credential-bearing environment variables.

Record L1–L7 individually with:

- Operation, provider/category and tested exact endpoint contract.
- Safe HTTP/business classification, number of physical attempts and usable/accepted result count.
- For Search: metadata and empty-body evidence; for Fetch: target association and nonempty extraction; for Academic: actual paper provenance, nonempty result IDs, and optional/strong identifier quality.
- Positive evidence or a precise unresolved blocker. A valid empty response is API success but not positive retrieval evidence.

If a required contract remains unverified, keep that operation explicitly incomplete. Authentication/credit/service problems do not justify enabling another vendor mode, changing the approved payload, relaxing validation or spending repeatedly.

### Gate D: Review the final change boundary and deliver evidence

- Confirm exactly four new production modules and only the two approved registry edits among existing production Python files.
- Confirm `pyproject.toml` adds one alias only; dependencies, version, lockfile, canonical CLI/MCP targets and runtime paths are unchanged.
- Check all new example tables are disabled and no installed configuration or unrelated process was altered.
- Confirm Search bodies stay empty, Fetch rejects failed/mismatched text, and Valyu category pools remain independent with issue #119 deferred.
- Inspect the actual diff and whitespace using the normal review tools. Do not stage another agent's changes.
- Use the existing sensitive-URL checker after the intended changes are committed; it scans commit snapshots, not uncommitted files:

```bash
uv run --locked --extra mcp python scripts/check_sensitive_urls.py --base cf52942bf541fa919264c07545326f3f2fd9fe69 --head HEAD
```

The CI secret-scanning action is an additional gate; do not claim it ran locally unless it actually did. Report actual local/CI evidence and any outstanding live/identity limitations.

Deliver implementation artifacts at their absolute LocalHost paths. Do not upload or copy them into ChatGPT, Library or another environment. Once the requested local work and its applicable acceptance checks are complete, stop.

## Specification coverage and consistency checklist

| Specification requirement | Planned implementation / verification |
|---|---|
| D1: independent registry-driven adapters; unchanged core contracts | Tasks 1–9; Gate D diff boundary |
| D2: installed package alias with unchanged CLI and MCP semantics | Task 11; base/MCP wheel checks in Gate B |
| D3: Nimble Search and Extract exact request/response contract | Tasks 1–2; L1/L2 |
| D4: Context.dev Search bound, metadata-only Search and explicit Scrape | Tasks 3–4; L3/L4 |
| D5: Valyu web-only Search and strict single-URL Contents | Tasks 5–6; L5/L6 |
| D6: separate Academic request, paper identity, sparse typed metadata | Tasks 7–8; Task 9 aggregation/selection; L7 |
| D7: URL admission, discovery/body separation, explicit processing | Task 9 acceptance workflow; L1–L6 evidence |
| D8: per-category pools, existing member retry/fallback/rate/capacity | Task 9 observable pool tests; no issue #119 implementation |
| D9: transport ownership, safe diagnostics, cancellation, no new doctor probe | Tasks 1–9; Gate A |
| D10: additive opt-in configuration and unchanged installed state | Task 10; Tasks 9/11; Gate D |
| Error handling §2: credential/config/selection errors | Task 9 config/doctor/selection; Task 11 CLI errors |
| Error handling §3: HTTP retries, terminal failures and fallback | Adapter HTTP tests plus Task 9 pooled transport tests |
| Error handling §4–§6: required envelope/status/URL identity; tolerant items; aggregate outcomes | Tasks 1–8; Task 9 partial/all-failed/zero cases |
| Error handling §7: scalar/bounded diagnostics, counts, redaction and best effort | Adapter transport diagnostics and Task 12 evidence validation |
| W1–W11 / F1–F10 | Tasks 1–6, using the same approved request table and existing Web types |
| P1–P12 | Tasks 7–8, actual `PaperAggregator`, existing identifier types and allowlisted reasons |
| Testing §3–§4: registry/config/runtime/workflows/public contract | Task 9; existing OA/MCP regressions in Gate A |
| Testing §5–§6: installed commands, docs, quality, packages | Tasks 10–11; Gates A/B/D |
| Testing §7 / L1–L7: genuine operation evidence or explicit blocker | Task 12; Gate C |

Before marking implementation complete, verify these cross-task invariants:

- [x] All seven requests use the same documented payloads in adapters, fixtures, request guards and live checks.
- [x] `URLFetchCandidate` identity is validated before construction; no invented URL member.
- [x] Web failures remain `ExecutionFailure`; Academic protocol failures remain `ProtocolFailure`; ordinary transport/retry/cancellation contracts are preserved.
- [x] Optional Academic types match the current dataclass; native IDs stay internal in `source_id`; `sources` retains provider names and no new public identifier is introduced.
- [x] Existing helpers' real signatures are used; no duplicate summary event or unsupported candidate rejection reason.
- [x] Registry/config/docs distinguish 37 registrations from 36 unique provider names.
- [x] Wheel smoke executes installed code in both dependency modes and covers a real private-daemon operation with mocked upstream.
- [x] Seven live outcomes are reported honestly, including upstream field/identity uncertainties.
- [x] All actual changes remain in the approved worktree and scope.

## Original execution record — 2026-11-29

This record preserves the original L7 failure under the superseded whole-paper ID requirement. See the acceptance correction and subsequent verification below.

Tasks 1–12 are implemented in the designated worktree. Gates A and B passed. Gate C produced six verified live operations and one explicit, unresolved Academic identity-granularity requirement (L7); the implementation must not be described as seven-operation live acceptance.

### Implementation and review

- Tasks 1–9: four independent adapters, both registry extensions, required native identity and optional bibliography mapping, configuration/runtime/pool regressions, and private-daemon workflow tests are complete.
- Task 10: all four disabled configuration tables, provider and alias documentation, public-interface documentation, the Unreleased changelog and documentation assertions are complete. The three previously blocked public files were updated using the user's authorized Bash workflow with SHA-256 checks and exact replacements. The former 12 documentation/configuration failures are resolved.
- Task 11: the installed `asg` entry point targets the same CLI main function. Source tests and both isolated installed-wheel modes passed, including canonical/alias behavior and an actual private-daemon operation using a mocked upstream.
- Task 12: bounded live harnesses and offline evidence validation are complete. The harness regression has 83 passes (64 new-provider cases and 19 existing LangSearch cases). All seven live operations were subsequently executed once; no alternate business query or stability repeat was made in this run.

Independent review found no actionable production defects. The paper merge regression was strengthened to associate each DOI/arXiv identifier and distinct abstract with its exact Semantic Scholar record. Two L7 harness defects were found and corrected with regression tests: conflicting accepted DOI/arXiv identities must reject a stability match, and a valid empty primary academic search permits one bounded alternate query before any separate stability repeat. Re-review confirmed both corrections. The final Task 10 documentation/configuration review found no issues; component tests verified literal environment-reference names that the connector masks during review.

Two test-layout adjustments were necessary: `tests/providers/web/__init__.py` prevents the two planned `test_valyu.py` files from colliding during default pytest collection, and the existing runtime registry golden was extended with the three appended Web registrations. Doctor's two added no-network/category-label/redaction checks are in the new acceptance module.

### Offline and package evidence

The source environment is Linux WSL2 x86_64 with Python 3.12.3. The isolated wheel installations used Linux x86_64 and Python 3.14.6; the MCP installation had SDK 2.3.0. The CI platform/Python matrix and CI secret-scanning action were not run locally.

| Check | Result |
|---|---|
| Locked environment synchronization | Passed |
| Repository Ruff format check | Passed; 284 files |
| Repository Ruff lint | Passed |
| Repository mypy | Passed; 280 source files |
| Final documentation/configuration component | 1,437 passed |
| Final full offline pytest, default import mode | **6,716 passed, 28 skipped, 0 failed** in 75.77 seconds |
| Locked dependency audit | Passed; no known vulnerabilities or adverse project statuses in 49 packages |
| Documentation rebuild after the final README changes | Passed |
| Generated index/API files and version substitution | Passed |
| Isolated base wheel | Passed: installed executable provenance, command parity and private-daemon LangSearch operation |
| Isolated MCP-extra wheel | Passed: the same CLI parity/business checks and existing MCP checks |
| Production/package diff boundary | Passed: four new adapter modules, two registry edits, and one console-script alias |
| Whitespace review | No trailing whitespace in the reviewed tracked additions; new Python files pass Ruff formatting and seven new JSON fixtures passed their whitespace check |

The wheel and quality checks preceded the final documentation-only repair; their covered production, package-entry-point, dependency and test-helper code has not changed. The full offline suite and documentation build were rerun after that repair.

### Seven-operation live evidence

All operations used the specified POST endpoints and guarded request bodies through the actual CLI, private daemon and adapters. Each made one physical vendor request, returned HTTP 200, and closed its owned client/daemon resources successfully. Fetch used a fresh admitted URL and mocked only its existing LLM processing stages.

| Label | Operation and endpoint | Physical attempts | Accepted results | Outcome |
|---|---|---:|---:|---|
| L1 | Nimble Search, `/v2/search` | 1 | 10 | Verified metadata retrieval; stored Search bodies empty |
| L2 | Nimble Extract, `/v2/extract` | 1 | 1 | Verified target association and nonempty Markdown |
| L3 | Context.dev Search, `/v1/web/search` | 1 | 9 | Verified metadata retrieval; stored Search bodies empty |
| L4 | Context.dev Scrape, `/v1/web/scrape` | 1 | 1 | Verified target association and nonempty Markdown |
| L5 | Valyu Web Search, `/v1/search` | 1 | 10 | Verified title/URL metadata; stored Search bodies empty |
| L6 | Valyu Contents, `/v1/contents` | 1 | 1 | Verified target association and nonempty textual content |
| L7 | Valyu Academic Search, `/v1/search` | 1 | 2 | **Unresolved `identity_granularity`; live test failed** |

The live pytest results were Nimble **2 passed**, Context.dev **2 passed**, and Valyu **2 passed, 1 failed**. The L7 response contained 10 upstream results; the real aggregator accepted two paper records. Both accepted records had authors, explicit abstracts, publication dates and arXiv identifiers; one had a DOI. Neither had sufficient evidence that its native ID identifies the complete paper. Whole-paper granularity must be established before stability, so the harness correctly made no repeat request and does not claim stable native identity. This remains the sole unverified live contract; no production identity rule or request mode was relaxed.

Safe captured evidence is retained locally under `.pytest_cache/asg-live-20261129/` in `nimble.txt`, `context_dev.txt` and `valyu.txt`. These ignored files contain endpoint/status/count evidence and test outcomes, not credential values or upstream response dumps.

### Final scope and delivery

All changes are in this worktree. The four new example tables are disabled. Provider registration totals are 37 (29 Web, 7 Academic, 1 OA), covering 36 distinct names. Valyu's Web and Academic pools remain independent; upstream shared-quota coordination remains deferred to issue #119.

The production version, dependencies, lockfile, CLI implementation, runtime, HTTP layer, credential pools, public models, aggregation and CI definition are unchanged. The final review confirms the four new production modules, two registry edits and the single console-script entry. No installed user configuration or unrelated process was changed.

The commit-snapshot sensitive-URL check is run against the committed HEAD after saving this record; its actual result and commit identity belong to the final handover evidence. CI results are not inferred from local verification. L7's identity-granularity limitation remains explicit regardless of the commit check outcome.

## Acceptance correction and re-verification — 2026-11-29

The user approved accepting Valyu's documented result ID as the existing internal `source_id` without requiring whole-paper identity or cross-query stability. Only the test harness, its regression tests, and the relevant design/public-interface documentation changed. Production adapters, request parameters, aggregation, registration and public models remain unchanged. The original failure above is historical evidence under the superseded criterion, not a current acceptance blocker.

The revised L7 requires positive retrieval through the real academic-only request, at least one matching accepted paper record, valid title/landing URL, a nonempty upstream result ID and correct provenance. Optional metadata is counted but not mandatory. Opaque IDs and sparse papers can pass. Distinct result IDs may leave duplicates when strong identifiers and conservative bibliographic matching are unavailable. The revised harness does not repeat a successful query for stability; it still permits one bounded alternate after an empty response and rejects malformed or unusable records.

| Verification | Result |
|---|---|
| New regression cases before harness correction | 9 failed, 2 passed, 54 deselected (expected RED for the revised criterion and provenance checks) |
| Focused harness, adapter, aggregation and documentation tests | 204 passed |
| Ruff format / lint | Passed (284 formatted files) |
| mypy | Passed (280 source files) |
| Full offline pytest with integration disabled | 6,717 passed, 28 skipped, 0 failed |
| Revised L7 real Academic Search | 1 passed; one physical POST, HTTP 200, 10 upstream results, 2 accepted papers |
| L7 metadata coverage | native result ID 2/2, authors 2/2, abstract 2/2, publication date 2/2, arXiv ID 2/2, DOI 1/2 |
| Prior L1–L6 real evidence | Six passed; unchanged production contracts, no additional requests |

The revised L7 completed cleanup successfully and is verified under the approved result-ID contract. All seven live operation acceptance requirements are now satisfied across the original and revised runs. Whole-paper granularity and cross-query ID stability remain unverified and are not requirements. The separate evidence file is `.pytest_cache/asg-live-20261129/valyu-paper-revised.txt`; previous live evidence is retained. The README already accurately warns that opaque IDs do not establish whole-paper identity or cross-query stability. A further README wording edit was refused by the dedicated edit tool's content guard; the approved clarification about possible duplicate papers is present in the public-interface documentation and design specifications. No README write was forced. No CI platform matrix or CI secret-scanning result is inferred.
