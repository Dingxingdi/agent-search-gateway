# Testing explicit provider request options

Draft for review · 2026-12-18 · [Architecture](../architectures/20261218-provider-defaults.md) · [Error handling](../error-handlings/20261218-provider-defaults.md) · [v9.0.0 baseline](https://github.com/Dingxingdi/agent-search-gateway/commit/877ccce425d7f61ee2383a4d27b8e2d221415680)

## 1. Acceptance rule

Observe the request the adapter actually sends. Every optional tuning field absent from both the configuration and the invocation must be absent at the vendor boundary. Every valid explicit setting must reach its intended destination exactly once, even if it equals a former default. Repeat an unmodified invocation on the same instance and confirm that the override is gone.

Use synthetic credentials, local socket fixtures, fixed responses and recording transports. Keep real provider traffic and paid model calls out of the default suite. Compare request structures independently of production code. A successful response alone cannot detect a silently restored field.

## 2. Coverage and independent expectations

Use `tests/support/provider_option_cases.py` and `tests/providers/test_provider_options.py` as the primary request matrix. Derive the set of supported operations from the registries and capability flags. Compare that set to the independently declared cases. Never generate expected fields from a production policy, a merge helper or the current sample.

| Scope at the base revision | Coverage | How to count |
|---|---:|---|
| Web Search | 29 | One case per supported Web registration |
| Web Fetch | 24 | Include Fetch-only registrations |
| Academic Search | 7 | Keep academic Valyu separate from Web Valyu |
| OA resolution | 1 | Exercise Unpaywall through the dedicated resolver and enrichment tests |
| Total | 61 | 60 Search/Fetch operations plus OA. Two native branches or alternate transports add checks within their operation. |
| Represented by the template | 57 | ScrapingDog and ScrapeGraphAI remain outside the sample, with Search and Fetch checked for both. |

Maintain a test-only migration inventory keyed by family, registration, operation and native path. Use the [approved values](../architectures/20261218-provider-defaults.md#32-provider-integration) as fixtures so a removed production declaration cannot erase its own test. Count an array as one option and count a nested field by its full path.

- The 20 v9 policies with static settings account for 31 paths. Include both Valyu families and Context.dev's nested `sharedParams.mainContentOnly`.
- Add Baidu Qianfan's three branch paths, open-webSearch's conditional limit, and the ZenRows mode on Search and Fetch. This gives **37 option paths across 24 operations**. Check the explicit engine case as well as plain omission.
- Track the old Parallel sample assignments separately. They were already absent from an unconfigured adapter. Preserve independent cases for the former sample and the new minimal sample.

### Probe sequence

| Probe | Input | Exact assertion |
|---|---|---|
| Omitted | Required fields and valid core inputs only | The request contains the expected core fields. No optional default, null placeholder, empty query pair or manufactured parent survives. |
| Explicit former value | Supply each former value alone, with any required companions | The exact field is present with the original type. Omitted siblings stay absent. Repeat with the complete v9 settings to reproduce the old request semantics. |
| Configured | One native value in TOML, no request override | Resolve the whole file through the runtime and capture the adapter request. No native field appears in credential or constructor arguments. |
| Override | Change one value, preserve a sibling and replace an array | Only this entry changes. Array order is preserved. The original input trees and later entries are unchanged. |
| Synthetic | Safe unfamiliar field at a valid transport location | Preserve spelling, nesting and supported values. No unrelated native settings appear. |
| Protected | Supply a protected path, its child or an incompatible parent | Reject before sending, including when the attempted value equals the protected value. |

For every changed path, exercise omission, explicit TOML, a request-only value and a per-call override of configured data. When the only legal value is `auto`, repeat it explicitly and use a conflicting manual setting for the negative case. Exercise each path through a fresh follow-up call with no override.

Retain `test_operation_cases_equal_registered_capabilities` and the existing five probes in `test_operation_options`. Add migration coverage alongside them. Preserve the direct-call baseline and test pooled calls through the public input paths. Keep Linkup Search's required depth in the baseline and provide OA contact through credentials.

For JSON compare full bodies and types. For query transports check the path, ordered pairs, repeated or blank static bindings, and exact encoding of spaces, Unicode, `+`, `%` and `&`. Check the embedded Google URL separately from outer service parameters. For free MCP inspect tool arguments and the unchanged RPC envelope on JSON and event-stream responses. Identify concurrent branch requests by destination so completion order cannot affect assertions.

## 3. Tests most likely to catch regressions

### Missing values and explicit choices

| Area | Scenarios and expected observations |
|---|---|
| Firecrawl Search | Cover all four presence combinations for limit and highlights. Include false, 1 and 100. Reject Boolean limits, out-of-range limits and invalid highlight types. Preserve Web sources and the Search-time scraping restriction. |
| Firecrawl Fetch | Cross omitted formats and valid explicit formats with omitted parsers, `[]`, PDF only, image only and both. Reject empty formats, wrong types, duplicates and unsupported parser objects. Check the exact body and the returned candidate independently. |
| PDF responses | With omitted parsers or explicit PDF parsing, accept usable parsed text. With PDF disabled, reject an identified raw PDF before Judge or URL admission. Cover MIME parameters, missing usable text, malformed envelopes and fallback. Interleave opposite parser choices on one adapter. Diagnostics and the final parser must agree for each attempt. |
| arXiv | Exercise all eight subsets of count, sort key and order. Preserve compiled queries and explicit `query_fields`. Check valid endpoints of the gateway's 1–100 range, reject Booleans and invalid enums, and keep upstream order without local slicing. |
| open-webSearch | Engines supplied only in TOML or only in the request must not add a limit. Check limit alone, both fields, explicit 50, override 7, a later plain call, engine order and invalid lists. Fetch must receive neither Search field. |
| ZenRows | Check both operations without mode, with explicit auto and with valid manual settings. Preserve Search `extract=auto`, Fetch Markdown, target escaping and auth. Check raw URL bytes as well as decoded pairs. Reject other mode values and conflicts with either manual flag, even false, in one layer or split in either order. |
| Baidu Qianfan and Zhihu | Cover omitted, empty, one-branch and both-branch overrides. Both existing requests still run. Check each body or query separately. Keep branch-specific inputs, ordering, partial success, retry timestamps where applicable and cancellation. |
| Linkup and Valyu | Linkup depth remains required only for enabled Search. Keep keyword-only depth rules and independent Fetch settings. For Valyu, check Web-only, academic-only and both enabled. Preserve each route, selector matching, pools and native fields under the existing naming rules. |
| Other registrations | Apply the migration fixture to every count, sort, response length, extraction effort and main-content setting. For unaffected operations compare complete requests with the existing baseline. Keep query, URL, projection and output-format protections. |

### Admission, failure and isolation

1. In `tests/unit/test_provider_options.py` and the configuration suites, replace synthetic `OperationPolicy(defaults=...)` fixtures with explicit configuration. Retain the separate required-key checks. Exercise recursive object merge, empty objects, literal JSON nulls where supported, exact types for zero and false, empty arrays, control paths, invalid parents, native depth 32/33 and encoded-query boundaries. Retain all 11 historical removed-key diagnostics. A valid override cannot repair bad TOML.
2. In the runtime and orchestration tests, exercise endpoint collisions and all eligible transports before reservation. Include a ZenRows conflict that appears only on a fallback member, plus two members carrying independent static settings that never collide on one request. Check both orders of Web and academic Valyu and both You.com REST/free MCP fallback directions. Keep static URL data private.
3. Put an invalid entry after a valid entry, including a selected entry lacking compatible inputs. Assert the appropriate failure and zero dispatch, reservations, quota use, model launches, URL admissions and files. Invalid Fetch options must fail before reusing ready content or joining an active call. A valid follower cannot alter the leader's options. Keep the existing behavior of equal URLs with different focuses.
4. Drive retries through the real executor with mock responses. Compare every physical request after accounting for member credentials and per-attempt authentication. For an ordinary 400, assert no same-member HTTP retry and no replay with fields removed. Check a retryable response, bounded attempts, credential fallback, then a plain sibling. Synchronize concurrent calls with events or barriers and compare the resulting snapshots.
5. Preserve typed outcomes for no usable Search input, no eligible provider, successful empty results, partial success, all executions failing and publication failure. For Fetch, distinguish an unusable provider response, semantic rejection and Judge failure. Keep unavailable-state transitions, stage recovery and cancellation cleanup. For OA test configured options on a normalized DOI cache miss, hit, coalesced requests, ordinary no-match and uncached failure. A failed enrichment must leave the paper intact.
6. In the privacy suite use unique harmless markers in private options and reflected responses. Inspect logs, exception chains, diagnostic fields and CLI/MCP errors for leaks. An explicit former default remains private. A subsequent plain request resumes normal diagnostics. Keep the existing restrictions on sensitive previews and the single-decode behavior on retries.

## 4. Configuration examples and cost disclosures

Extend `tests/docs/test_documented_config.py` and the installation template checks. Read the repository template as TOML, then pass an independent copy through the real resolver with synthetic environment values. Test the file an operator would edit.

- With all comments intact, assert that the only active native request setting across Web, academic and OA is Linkup Search depth. Preserve the provider selection, enabled switches, LLM and Agent objects, limits, proxy choices and retry settings. Confirm the disabled Unpaywall entry names its contact variable without needing a value. Enabling it without the contact must fail.
- Collect each documented optional assignment in provider context and compare the paths to a reviewed test inventory. Activate one example at a time, or a documented dependent group together. Resolve it, enable its relevant capability with test credentials, and verify the intended operation and outbound fields. No example may silently become a credential property, duplicate a table, affect another operation or depend on an unrelated commented header.
- Exercise mutually exclusive choices separately. Keep a negative case for invalid combinations. Verify TOML comment placement and parseability without comparing the entire file byte for byte.
- Preserve the old Parallel example fixture as an explicit configuration and assert the old Search and Fetch requests. For a fresh sample verify no mode or fetch policy appears, while Fetch retains required full content. For an upgraded engine list with no explicit limit, document and test the difference from v9. Pinning 50 restores the former budget.
- Review each provider against the exact API and transport it uses. Record which high-impact knobs qualify or why none do. Check the available choices, short explanations, accepted ranges, omission behavior, rates or cost conditions, billing units, source links and verification date. Check warnings for expensive omissions, including Nimble, Parallel and Firecrawl. Keep free and paid terms distinct. An unknown price must never imply free use. Keep cosmetic options out of the sample.
- Check that the README, public interface, changelog and relevant help or site text agree on precedence, upgrade effects, explicit settings and restart steps. Keep costs and the accuracy of endpoint references under human review. Automated tests should validate examples and required warnings without live documentation requests or perpetual assertions about today's prices.

## 5. Verification and evidence

### Before implementation

Start with the current fixtures at `877ccce`. Confirm the existing request matrix passes. Demonstrate the new omission and compatibility cases fail for the intended reasons before changing production logic. Capture a short failure summary. Keep exact per-field assertions when revising older expectations. A test that expected an old implicit field should still exercise that field explicitly.

**Recorded baseline, 2026-12-18.** The 22 files below passed on the unchanged v9.0.0 runtime in a locked, isolated environment with the MCP extra and live integration disabled. All 1,832 cases passed. This includes the earlier 327-case subset. Several v9 assertions deliberately require the old implicit values. Passing this baseline does not establish the proposed behavior.

### After implementation

Use the locked development dependencies with the MCP extra. Repeat the focused run from the task worktree with the added cases.

```bash
uv sync --locked --group dev --extra mcp
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q \
  tests/unit/test_provider_options.py tests/unit/test_config_provider_options.py \
  tests/providers/test_provider_options.py tests/providers/test_search_input_matrix.py \
  tests/providers/web/test_firecrawl.py tests/providers/academic/test_arxiv.py \
  tests/providers/web/test_open_websearch.py tests/providers/web/test_zenrows.py \
  tests/providers/web/test_baiduqianfan.py tests/providers/academic/test_unpaywall.py \
  tests/runtime/test_provider_options.py tests/orchestrators/test_provider_options.py \
  tests/observability/test_provider_option_privacy.py tests/docs/test_documented_config.py \
  tests/acceptance/test_provider_options.py tests/acceptance/test_unified_search.py \
  tests/unit/test_search_request_selectors.py tests/providers/test_search_inputs.py \
  tests/runtime/test_new_web_runtime_assembly.py tests/orchestrators/test_url_fetch_singleflight.py \
  tests/acceptance/test_search_cost_arxiv_proxy_cli.py tests/academic/test_cached_oa_resolver.py
```

Run the complete offline suite, including CLI and MCP transports, Doctor, the daemon, scheduling, caching, aggregation, install contracts and unchanged LLM and Agent behavior. Preserve the repository's supported CI matrix and packaging checks.

```bash
uv run --locked --extra mcp ruff format --check src tests scripts
uv run --locked --extra mcp ruff check .
uv run --locked --extra mcp mypy src tests scripts
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -v
uv run --locked --group docs --extra mcp python scripts/build_docs.py
uv build
```

Report the revision, versions, commands, counts, skips and any unmet checks. Distinguish pre-change evidence from post-change results. Record coverage of ordinary policies, branch options, conditional values and URL composition. If live checks are separately run, isolate their cost and report only safe pass/fail evidence. Mock requests establish what the gateway sends. They cannot guarantee future vendor behavior, search quality or a bill.
