# Explicit Provider Request Options Implementation Plan

**Goal:** Send optional Web, academic and open-access provider fields only when the operator or caller supplies them, and explain how to restore previous behavior and assess its cost.

**Architecture:** [docs/designs/architectures/20261218-provider-defaults.md](../architectures/20261218-provider-defaults.md)

**Error handling:** [docs/designs/error-handlings/20261218-provider-defaults.md](../error-handlings/20261218-provider-defaults.md)

**Testing:** [docs/designs/testings/20261218-provider-defaults.md](../testings/20261218-provider-defaults.md)

---

## Start from the reviewed design

Use the existing `design-provider-defaults-20261218` worktree. The specifications are at `4dd2e29005e494c0675e854a1504fc55a7c7f72b` on the v9.0.0 runtime at `877ccce425d7f61ee2383a4d27b8e2d221415680`. Paths start at the worktree root. Line ranges refer to that revision. Follow symbols if lines move.

A request for `graph` through Brave currently includes `count=10`. After this change a plain call sends only `q=graph`. A configured 10 still sends 10. An entry asking for 3 sends 3 once. A later plain call uses 10 only on the configured instance. Test the HTTP request or MCP arguments for every such decision.

Leave [#151](https://github.com/Dingxingdi/agent-search-gateway/issues/151) separate. Keep activation, names, selector overlap, declaration order, fan-out, model invocations, endpoint versions, authentication, pools, proxy settings, input budgets, timeout and retry rules, Fetch order and cache identities. Preserve all gateway-owned inputs, projections and restrictions. No new protocol, flags, startup calls, vendor schema catalogue, pricing code, user-file rewrite or version bump.

## File map and order

| Tasks | Owners and responsibilities |
|---|---|
| 1–6 | Cover Web adapters and the separate academic Valyu route. Start a test-only inventory in `tests/support/provider_default_cases.py` and exercise it through `tests/runtime/test_provider_defaults.py`. Keep the independent direct matrix in `tests/support/provider_option_cases.py` and `tests/providers/test_provider_options.py`. |
| 7–8 | `src/agent_search_gateway/providers/web/firecrawl.py` owns optional Search and Scrape checks and the invocation-local PDF decision. |
| 9–11 | Academic adapters own query fields. `tests/orchestrators/test_provider_options.py` and `tests/orchestrators/test_search_plan.py` check encoded boundaries and admission. Keep OA separate. |
| 12–15 | Baidu's child policies, open-webSearch's validator and ZenRows' URL builder have separate sources of implicit fields. Bind ZenRows endpoint constraints through the existing Web registration hooks. |
| 16 | After the last declaration is gone, retire the internal value layer in `src/agent_search_gateway/provider_options.py` together with its synthetic consumers. |
| 17–20 | Review each endpoint and cost in `docs/provider-rate-limits.md`. Migrate `config.example.toml` and its install tests. Publish opt-in examples, upgrade paths and public documentation together. |
| Final checks | Reconcile the operation and path inventories, run offline, packaging and site checks, then record evidence separately from the baseline. |

Within `src/agent_search_gateway/`, keep `config.py`, `runtime.py`, `providers/pooled.py`, the schedulers and protocol as integration boundaries. Their existing code already validates configurations, prepares independent entries, checks actual destinations and manages resource lifetimes. Change one of these owners only for a reproduced failure in its own contract. Keep `providers/defaults.py` and `providers/academic/defaults.py` as registries.

## Baseline and test procedure

Confirm the branch and inspect the change summary for concurrent edits. Use the task environment, synthetic credentials, temporary homes, loopback sockets, event barriers, deterministic responses and `httpx.MockTransport`. Fail on unexpected I/O. Keep operator files, the installed gateway and running daemons untouched.

```bash
git branch --show-current
git rev-parse HEAD
git merge-base --is-ancestor 4dd2e29005e494c0675e854a1504fc55a7c7f72b HEAD
uv --version
uv sync --locked --group dev --extra mcp
uv run --locked --extra mcp python --version
```

The branch should match and the ancestry command should exit 0. Run the following 22 files before changing production code and repeat them at the end.

```bash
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

On 2026-12-18 at `4dd2e29` the planning run passed 1,832 tests in 10.69 s with uv 0.12.1 and Python 3.12.13. It used `WEB_SEARCH_RUN_INTEGRATION=0 PYTHONDONTWRITEBYTECODE=1 uv run --offline --isolated --locked --group dev --extra mcp pytest -p no:cacheprovider -q` with the same files. This establishes the v9 baseline only. Do not freeze a future test count.

Before altering a provider request, confirm the endpoint and required inputs using the source review in Task 17. Resolve uncertainty about any required field first. Keep the Task 17 documentation review separate from the offline tests.

Each task starts with one small failing assertion. Run that single case, record the expected wire difference or rejected input, then change its owner. Repeat the five steps for each additional behavior in that task, one parameter at a time. A typo, collection error, missing fixture or unexpected network call is a setup failure. Keep already passing preservation tests as controls. Never make them fail artificially. Update outdated expectations in the same increment as their provider. Preserve each former assertion with explicit input. Step 4 and every Step 5 require all offline cases to pass with only documented skips. Investigate unexpected skips or warnings before continuing.

## Independent migration inventory

The task column assigns every path to its first failing test. One row is one operation. Each entry in the last column is a separate path relative to `extra_body.<operation>`. For each path the left value reproduces v9 and the right value is a test override. These are synthetic test data. Only verified examples belong in the template.

| Task | Family | Registration | Operation | Path and values, former → override |
|---|---|---|---|---|
| 1 | web | brave | search | `count` 10 → 3 |
| 2 | web | anysearch | search | `max_results` 10 → 4 |
| 2 | web | keenable | search | `max_results` 10 → 6 |
| 2 | web | langsearch | search | `count` 10 → 5 |
| 3 | web | linkup | fetch | `extractImages` false → true |
| 4 | web | youcom | search | `count` 10 → 7 |
| 5 | web | nimble | search | `max_results` 10 → 6, `search_depth` "lite" → "standard" |
| 5 | web | context_dev | search | `numResults` 10 → 4 |
| 5 | web | context_dev | fetch | `sharedParams.mainContentOnly` true → false |
| 6 | web | valyu | search | `max_num_results` 10 → 6, `response_length` 1000 → 800 |
| 6 | academic | valyu | search | `max_num_results` 10 → 7, `response_length` 1000 → 500 |
| 6 | web | valyu | fetch | `extract_effort` "normal" → "high", `response_length` "short" → "long" |
| 7 | web | firecrawl | search | `limit` 10 → 1, `highlights` true → false |
| 8 | web | firecrawl | fetch | `formats` ["markdown"] → ["rawHtml"], `parsers` [] → ["pdf"] |
| 9 | academic | arxiv | search | `max_results` 10 → 8, `sortBy` "relevance" → "submittedDate", `sortOrder` "descending" → "ascending" |
| 10 | academic | semantic_scholar | search | `limit` 10 → 5 |
| 10 | academic | openalex | search | `per_page` 10 → 4 |
| 10 | academic | dblp | search | `h` 10 → 3 |
| 11 | academic | crossref | search | `rows` 10 → 7, `sort` "relevance" → "published", `order` "desc" → "asc" |
| 11 | academic | core | search | `limit` 10 → 8, `offset` 0 → 12 |
| 12 | web | baiduqianfan | search | `web_search.edition` "standard" → "pro", `web_search.resource_type_filter` A → B, `agentic_search.count` 10 → 4 |
| 13 | web | open_websearch | search | `limit` 50 → 7, originally conditional on an engine list |
| 14 | web | zenrows | search | `mode` "auto" → "auto", conflict with a manual flag |
| 14 | web | zenrows | fetch | `mode` "auto" → "auto", conflict with a manual flag |

Baidu A is `[{"type":"web","top_k":20},{"type":"image","top_k":10},{"type":"video","top_k":10}]`. B is `[{"type":"web","top_k":4}]`. Keep list order. In TOML use inline tables such as `[{ type = "web", top_k = 4 }]`. Count a whole array once. The first 20 operations account for 31 paths. The last four add 3 + 1 + 2 for 37 paths in 24 operations. Parallel's sample settings and the engine list have separate compatibility cases. Keep the 11 removed-key `MIGRATIONS` independent.

## Implementation tasks

### Task 1: Establish the request comparison with Brave

**Files:**

- Create: `tests/support/provider_default_cases.py`, `tests/runtime/test_provider_defaults.py`
- Modify: `src/agent_search_gateway/providers/web/brave.py:55`
- Modify: `tests/support/provider_option_cases.py:608-626`, `tests/providers/web/test_brave.py:31`, `tests/acceptance/test_provider_options.py:241-289`, `tests/orchestrators/test_provider_options.py:165-216,791-814`
- Test: `tests/providers/test_provider_options.py:1439-1507,1690-1763`, `tests/runtime/test_provider_options.py:46-122`, `tests/support/search_input_cases.py:144-216`

- [ ] **Step 1: Write the failing test**

Change just the Brave omitted expectation in `CASES` to `{"q": "graph"}`. Use the direct call with its fixture. Expect a single query pair and the existing subscription header. Check the following plain call too. Build each additional test using the recipe below before changing the corresponding behavior.

- [ ] **Step 2: Run the test to verify it fails**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q 'tests/providers/test_provider_options.py::test_operation_options[omitted-web-brave-search]' -x
```

Expect an extra `("count", "10")` pair. Save this mismatch before changing `search_policy`.

- [ ] **Step 3: Make the smallest change that satisfies the test**

Delete just the Brave count declaration. Keep the query path, target, header, projection and URL budget. Correct the synthetic expected query and the literal `q=topic&hidden-feature=hidden%2Fname+%2B%25%26` across the three private attempts. In both orchestrator tests remove `&count=10` from the unconfigured prefix when computing padding. Assert the 65,536-byte boundary and rejection at 65,537 for the larger fallback URL.

Build the following test support incrementally, starting with Brave. Each subsequent adapter task adds its rows and runs the same checks. Use the first new path's omission as a red test before its adapter changes.

- `V9_FIELDS` is an immutable sequence of test records with `key: CaseKey`, `path: tuple[str, ...]`, `former: object`, `override: object` and `toml_value: str` for the configured probe. Use a tuple of path components for nested fields. Store fresh copies on use. Keep explicit companion fields and operation-specific expected wire structures in tests. Start with `(("web", "brave", "search"), ("count",), 10, 3, "10")`.
- `test_provider_default_path` in the new runtime file uses stable IDs such as `web-brave-search-count`. A second parametrization groups records by `CaseKey` for the complete v9 request. Keep the old `test_operation_cases_equal_registered_capabilities` and all five probes in `test_operation_options`. Use `OperationCase`, fixture bytes and `assert_request` from the existing support files. Never call a merge helper or inspect production defaults to construct expectations.
- Use an independently written minimal test TOML with the inert LLM and Fetch stages from `tests/runtime/test_provider_options.py`, only the capability under test, one synthetic member and the case's endpoint. Mirror the synthetic auth/contact choices in `tests/support/search_input_cases.py:153-185`, including the optional keyed Scholar case and the Crossref/OpenAlex contact cases. Respect keyless providers. Put dotted assignments above credentials. Pass the file through `load_toml`, `resolve_config` with all registries and `Runtime.build` with a recording client factory. Check that neither credential options nor adapter factory arguments contain native fields. Close the runtime even on failure.
- For Search use `parse_search_request` with a qualified selector and an array of entries. Pass the resulting `SearchEntry` to the pooled `prepare_search(SearchInputs(case.target, None), entry)` and send that binding through `search`. For Fetch normalize the target, use `prepare_selected_options` with an exact alias map and `target=url`, then call the real pooled `fetch` with `effective_options`. For each typed facade, narrow it to `PooledWebProvider` or `PooledAcademicProvider` before calling its preparation methods. Use the orchestration and client cases below to cover selection, publication and cache reuse separately.

```text
For each path run two independent instances
  no pin     → plain, request-only former value, plain, request-only alternate, plain
  TOML pin   → plain, one override, plain
Compare every send to a handwritten core plus only the expected explicit fields
Compare all follow-ups to their own original requests
For each operation also send all of its old fields together
Check input snapshots, independent mutable children and no cross-operation fields
```

Compare entire JSON trees with duplicate-key detection and type-sensitive serialization. Compare GET path, ordered pairs and encoded bytes, including blank values, repeated fixed pairs, spaces, Unicode, `+`, `%` and `&`. Keep explicit literals for proxy encoding. Verify response values separately. For a former value of false, zero or an empty list, assert presence and type.

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests/runtime/test_provider_defaults.py tests/providers/test_provider_options.py tests/providers/test_search_input_matrix.py tests/providers/web/test_brave.py tests/acceptance/test_provider_options.py tests/orchestrators/test_provider_options.py
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

Expect `q=graph`, `q=graph&count=10` and `q=graph&count=3` in their respective cases. No override escapes its call. All existing operations still have independent expectations.

- [ ] **Step 5: Refactor with the suite green**

Reuse recording and comparison helpers. Keep the migration data separate from the old removed-key table and the installed template. Keep padding independent of the serializer under test.

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

### Task 2: Remove unsolicited JSON result counts

**Files:**

- Modify: `src/agent_search_gateway/providers/web/anysearch.py:58`, `src/agent_search_gateway/providers/web/keenable.py:102`, `src/agent_search_gateway/providers/web/langsearch.py:70`
- Modify: `tests/support/provider_default_cases.py`, `tests/support/provider_option_cases.py:521-545,941-969,1045-1069`
- Test: `tests/providers/web/test_anysearch.py:33`, `tests/providers/web/test_keenable.py:38-52,277`, `tests/providers/web/test_langsearch.py:380`, `tests/acceptance/test_credential_pool_fetch_state.py:51-83`
- Test: `tests/integration/test_live_langsearch.py:88`, `tests/unit/test_live_langsearch_validation.py:81`, `tests/mcp/wheel_smoke.py:112-166`, `tests/runtime/test_provider_defaults.py`

- [ ] **Step 1: Write the failing test**

For AnySearch expect `{"query":"graph","format":"json"}`. Repeat independently for Keenable and LangSearch with just `query`. For each adapter add its direct and runtime cases, including a synthetic sibling, explicit 10, a smaller count and a new plain call.

- [ ] **Step 2: Run the test to verify it fails**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q 'tests/providers/test_provider_options.py::test_operation_options[omitted-web-anysearch-search]' -x
```

Expect the old `max_results` in AnySearch and Keenable, then an extra `count` in LangSearch when each case is introduced.

- [ ] **Step 3: Make the smallest change that satisfies the test**

Remove each corresponding `defaults=` argument. Retain AnySearch's format and Keenable's existing Fetch query transport. Keep LangSearch metadata only and its explicit Fetch workflow. Migrate the direct and synthetic requests, the LangSearch retry and acceptance fixtures, the opt-in driver's exact request check, its offline validator and the installed-wheel responder. Keep strict request comparison and the same response evidence. The wheel check selects LangSearch with another provider enabled.

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests/runtime/test_provider_defaults.py tests/providers/test_provider_options.py tests/providers/test_search_input_matrix.py tests/providers/web/test_anysearch.py tests/providers/web/test_keenable.py tests/providers/web/test_langsearch.py tests/acceptance/test_credential_pool_fetch_state.py tests/unit/test_live_langsearch_validation.py
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

All three omit the count when absent and forward explicit counts once. The simulated live check succeeds offline. Run the installed wheel later.

- [ ] **Step 5: Refactor with the suite green**

Rename misleading tests that say a count is always sent. Keep response parsing, headers, error shape, and provider-specific validation in their current files.

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

### Task 3: Separate Linkup Fetch choices from required Search depth

**Files:**

- Modify: `src/agent_search_gateway/providers/web/linkup.py:46-73,141-155`
- Modify: `tests/support/provider_default_cases.py`, `tests/support/provider_option_cases.py:875-940`
- Test: `tests/providers/web/test_linkup.py:56`, `tests/unit/test_config_web_providers.py:15-73`, `tests/providers/test_search_inputs.py:104-160`, `tests/unit/test_config_provider_options.py:353-374`

- [ ] **Step 1: Write the failing test**

A Fetch-only member receives `url` and `includeRawContent=true`. Test that an explicit `extractImages=false` still reaches it and a request for true changes only that call. Enabling Search without configured depth must still fail even if a later request could supply one.

- [ ] **Step 2: Run the test to verify it fails**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q 'tests/providers/test_provider_options.py::test_operation_options[omitted-web-linkup-fetch]' -x
```

Expect an extra `extractImages=false`. Existing required-depth tests should stay green.

- [ ] **Step 3: Make the smallest change that satisfies the test**

Remove only the Fetch declaration. Preserve `required_defaults=("depth",)`, the exact `web_providers.linkup.extra_body.search.depth is required` path and the four depth values. Keep `outputType="searchResults"`. Check flash/fast require terms, while standard/deep prefer an available question. A question-only fast call skips. An invalid depth fails before input binding, including an explicit invalid setting on a disabled capability.

Exercise Doctor and startup with an invalid file, synthetic environment and independent directory failures. Expect `ConfigFailure` / `config_error`, exit 1, no assembly or configuration rewrite. Preserve separate Status socket checks, startup cleanup and the existing open-webSearch-only health scope for valid Doctor runs.

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests/runtime/test_provider_defaults.py tests/providers/test_provider_options.py tests/providers/test_search_input_matrix.py tests/providers/web/test_linkup.py tests/unit/test_config_web_providers.py tests/unit/test_config_provider_options.py tests/providers/test_search_inputs.py tests/doctor tests/status tests/runtime/test_runtime_resources.py
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

Fetch works independently. Search depth remains mandatory only on activation. Disabled settings still undergo shape checks. The diagnostic identifies the constraint without exposing a supplied value.

- [ ] **Step 5: Refactor with the suite green**

Reuse the existing Linkup binding and config tests. Keep activation checks, credentials and the input preference functions unchanged.

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

### Task 4: Keep You.com Search arguments identical across REST and free MCP

**Files:**

- Modify: `src/agent_search_gateway/providers/web/youcom.py:167-243`
- Modify: `tests/support/provider_default_cases.py`, `tests/support/provider_option_cases.py:354-392`, `tests/providers/test_provider_options.py:135-286`, `tests/providers/test_search_input_matrix.py:170-215`
- Test: `tests/providers/web/test_youcom.py:150,705`, `tests/runtime/test_new_web_runtime_assembly.py:1000-1043`, `tests/acceptance/test_gateway_workflows.py:1920`, `tests/observability/test_provider_diagnostics.py:1094`, `tests/unit/test_live_smoke_validation.py:132`
- Inspect: `src/agent_search_gateway/providers/web/_youcom_mcp.py`, `tests/support/search_input_cases.py:216-270`, `config.youcom-free.fragment.toml`

- [ ] **Step 1: Write the failing test**

Start with `{"query":"graph"}` in the REST baseline. For the same valid inputs check the free `you-search` arguments with JSON and event-stream replies. Extend the existing fallback test so the first member can fail in either direction for the same operation. Cover a pinned count, request-only 10, override 7 and omission.

- [ ] **Step 2: Run the test to verify it fails**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q 'tests/providers/test_provider_options.py::test_operation_options[omitted-web-youcom-search]' -x
```

Expect an extra count in the body and the tool call. An existing “REST Search first, free Fetch first” pair alone cannot demonstrate both Search fallback directions.

- [ ] **Step 3: Make the smallest change that satisfies the test**

Delete the Search count declaration. Keep one `arguments` object composed from the selected query and prepared values. Never inject a second count in the MCP envelope. Retain unique RPC IDs, method, tool name, headers, authentication isolation and the free endpoint classifier. Preserve `you-extract`'s singular URL and REST Contents' `urls` and Markdown formats.

Update the named wire expectations and the recorded free smoke inputs. Exercise both member orders and both reply formats with fixed failures. Verify an MCP-reserved key fails before a REST-first pool selects a credential. Keep the existing no-key and optional-key behavior. Check that the synthetic field and a former count suppress previews where appropriate and that the plain follow-up returns to ordinary endpoint diagnostics.

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests/runtime/test_provider_defaults.py tests/providers/test_provider_options.py tests/providers/test_search_input_matrix.py tests/providers/web/test_youcom.py tests/runtime/test_new_web_runtime_assembly.py tests/acceptance/test_gateway_workflows.py tests/observability/test_provider_diagnostics.py tests/unit/test_live_smoke_validation.py
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

Each Search attempt carries the same explicit count or none. A fallback uses its own authentication only. No extra request, RPC field, preview or automatic switch to an unconfigured paid member appears.

- [ ] **Step 5: Refactor with the suite green**

Share `assert_youcom_rpc` and the existing reply fixtures between transport directions. Preserve the exact envelope assertions and the independent Fetch cases.

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

### Task 5: Preserve Nimble discovery and Context.dev's nested projection

**Files:**

- Modify: `src/agent_search_gateway/providers/web/nimble.py:49`, `src/agent_search_gateway/providers/web/context_dev.py:59-63`
- Modify: `tests/support/provider_default_cases.py`, `tests/support/provider_option_cases.py:1070-1196`, `tests/acceptance/test_nimble_context_valyu.py:30-52`
- Test: `tests/providers/web/test_nimble.py:60-61`, `tests/providers/web/test_context_dev.py:56-81,262`, `tests/providers/test_provider_options.py:1072-1130`, `tests/unit/test_live_nimble_context_valyu_validation.py`
- Inspect: `tests/integration/_live_nimble_context_valyu.py:32,63-111`

- [ ] **Step 1: Write the failing test**

Expect a plain Context.dev Fetch to contain only `url` and `formats={"markdown":true}`. A language-only `sharedParams` must stay language-only. Check a pinned false and two overlapping language overrides on the same pool. Then test Context.dev Search and both Nimble fields independently.

- [ ] **Step 2: Run the test to verify it fails**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q 'tests/providers/test_provider_options.py::test_operation_options[omitted-web-context_dev-fetch]' -x
```

Expect a manufactured `sharedParams.mainContentOnly`. Nimble currently supplies both count and depth. A count-only input still gets a depth.

- [ ] **Step 3: Make the smallest change that satisfies the test**

Remove these three policy declarations. Keep `/v1/web/search` with its native `numResults` spelling and `/v1/web/scrape` with the required Markdown projection. Retain Nimble's `query`, `full_content=false`, `include_answer=false` and its existing Extract formats.

Keep the concurrent test with an explicit sibling. Add the missing-parent and sibling-only variants. Check empty-object merging, preservation of false, and rejection of a scalar replacing a protected ancestor. Update the matching `_SEARCH` and `_FETCH` constants in the acceptance suite. The opt-in driver imports them. Verify the contract computed by that driver using its offline unit tests.

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests/runtime/test_provider_defaults.py tests/providers/test_provider_options.py tests/providers/test_search_input_matrix.py tests/providers/web/test_nimble.py tests/providers/web/test_context_dev.py tests/acceptance/test_nimble_context_valyu.py tests/unit/test_live_nimble_context_valyu_validation.py
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

No empty parent or depth appears through omission. Explicit siblings and operation-specific formats survive. Nimble still exposes discovery metadata only.

- [ ] **Step 5: Refactor with the suite green**

Keep only the independently declared request expectations and the existing fixtures. Avoid a field-name translator or a new Context.dev endpoint.

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

### Task 6: Exercise the three Valyu operations without changing selectors

**Files:**

- Modify: `src/agent_search_gateway/providers/web/valyu.py:61-73`, `src/agent_search_gateway/providers/academic/valyu.py:56`
- Modify: `tests/support/provider_default_cases.py`, `tests/support/provider_option_cases.py:1197-1255,1556-1590`
- Test: `tests/providers/web/test_valyu.py:56-57,301-305`, `tests/providers/academic/test_valyu.py:50-51`, `tests/providers/test_provider_options.py:1133-1186`
- Test: `tests/runtime/test_academic_runtime_assembly.py:143-144`, `tests/orchestrators/test_provider_options.py:632-681`, `tests/orchestrators/test_search_plan.py:34-80`, `tests/acceptance/test_nimble_context_valyu.py:42-63,321-368`

- [ ] **Step 1: Write the failing test**

Start with `academic:valyu` overriding only `response_length`. Assert an exact body with query, proprietary route, academic sources and that field. Exercise the reverse, then web-only, academic-only and both enabled. Use different hosts so a route or pool mix-up is visible. Repeat both selector and invocation orders.

- [ ] **Step 2: Run the test to verify it fails**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests/orchestrators/test_provider_options.py::test_valyu_overrides_do_not_cross_categories -x
```

Expect an unrequested `max_num_results` on the academic call and `response_length` on the Web call when their expectations are changed.

- [ ] **Step 3: Make the smallest change that satisfies the test**

Remove the two fields from each Search policy and both tuning fields from Web Fetch. Add all six independent migration paths. Keep `search_type="web"` separate from `search_type="proprietary"` with `included_sources=["academic"]`. Keep synchronous Contents with `urls` and `summary`, `screenshot`, `async` set to false. Verify results, body mapping and protected fields. Keep the existing preference for terms with both inputs.

Update only the corresponding constant entries and recorded paper request in the acceptance suite. Exercise a bare `valyu` selecting both matches, qualified disjoint selectors and the existing overlap error. Check declaration and array order, distinct pool identity and isolation between concurrent Web Search, academic Search and Fetch. Never share options by bare name.

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests/runtime/test_provider_defaults.py tests/providers/test_provider_options.py tests/providers/test_search_input_matrix.py tests/providers/web/test_valyu.py tests/providers/academic/test_valyu.py tests/runtime/test_academic_runtime_assembly.py tests/orchestrators/test_provider_options.py tests/orchestrators/test_search_plan.py tests/unit/test_search_request_selectors.py tests/acceptance/test_nimble_context_valyu.py tests/unit/test_live_nimble_context_valyu_validation.py
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

All three send just their own core and explicit fields. A bare selector still reaches each enabled match. Each qualified request affects only its own family.

- [ ] **Step 5: Refactor with the suite green**

Keep independent expected routes and source identifiers. Share setup for credential variants without introducing a new naming or quota policy.

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

### Task 7: Make Firecrawl Search fields independently optional

**Files:**

- Modify: `src/agent_search_gateway/providers/web/firecrawl.py:90-95,109-126,151-188`
- Modify: `tests/support/provider_default_cases.py`, `tests/support/provider_option_cases.py:1643-1672`
- Test: `tests/providers/web/test_firecrawl.py:225-375,512-543`, `tests/unit/test_config_web_providers.py:1790-1888`, `tests/providers/test_provider_options.py:1805-1847`
- Test: `tests/acceptance/test_search_cost_arxiv_proxy_cli.py:303-351`, `tests/acceptance/test_deepseek.py:213-214,900-901`

- [ ] **Step 1: Write the failing test**

Expect `{"query":"query","sources":["web"]}` on a plain Search. Add separate cases for limit alone, highlights alone and both. Include 1, 100 and false. Reject Booleans as counts, floats, 0, 101, null and non-Boolean highlights in both layers. Keep disabled-config validation.

- [ ] **Step 2: Run the test to verify it fails**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q 'tests/providers/test_provider_options.py::test_operation_options[omitted-web-firecrawl-search]' -x
```

The recorded JSON contains limit and highlights. A later missing-key exception would point to an unguarded validator.

- [ ] **Step 3: Make the smallest change that satisfies the test**

Remove the Search pair. Guard the checks independently.

```text
if limit is present → require an integer other than bool in 1..100
if highlights is present → require bool
compose query and sources=["web"] with the explicit fields
```

Keep the existing protected names including scraping, actions, callbacks, sources and output controls. Preserve description metadata and discard even unsolicited page bodies at Search time. Update synthetic and direct cases as well as mixed DeepSeek/Firecrawl calls. The unchanged old template still explicitly sets both values until Task 18.

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests/runtime/test_provider_defaults.py tests/providers/test_provider_options.py tests/providers/test_search_input_matrix.py tests/providers/web/test_firecrawl.py tests/unit/test_config_web_providers.py tests/acceptance/test_search_cost_arxiv_proxy_cli.py tests/acceptance/test_deepseek.py
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

All four combinations reach Search with accurate JSON types. Invalid fields fail locally. No Search hit seeds a Firecrawl body or starts Judge.

- [ ] **Step 5: Refactor with the suite green**

Keep the field checks local and keep the historical migration keys. Preserve explicit custom tests and the Search-only body prohibition.

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

### Task 8: Separate Firecrawl Scrape omission from disabling PDF parsing

**Files:**

- Modify: `src/agent_search_gateway/providers/web/firecrawl.py:42-67,98-106,127-132,205-227`
- Modify: `tests/support/provider_default_cases.py`, `tests/support/provider_option_cases.py:1673-1707`
- Test: `tests/providers/web/test_firecrawl.py:36-105,225-260,419-587`, `tests/unit/test_config_web_providers.py:1790-1888`
- Test: `tests/acceptance/test_search_cost_arxiv_proxy_cli.py:336-399`, `tests/acceptance/test_deepseek.py:1108,1152,1206`, `tests/providers/test_provider_response_decoding.py`
- Inspect: `tests/support/web_diagnostics.py`, `src/agent_search_gateway/providers/web/common.py`

- [ ] **Step 1: Write the failing test**

Add `test_omitted_parsers_accept_extracted_pdf_without_sending_options`. Use a real adapter with the existing parsed PDF fixture shape and `Application/PDF; version=1.4`. Call Fetch without choices. Assert a usable candidate, a successful diagnostic and a request containing only `url`.

Cross omitted formats, Markdown, raw HTML and both orders with omitted parsers, `[]`, PDF, image and both parsers. Validate arrays independently. Reject empty formats, unsupported strings, duplicates, non-lists, non-strings and parser objects. Keep explicit `[]` distinguishable from omission.

- [ ] **Step 2: Run the test to verify it fails**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests/providers/web/test_firecrawl.py::test_omitted_parsers_accept_extracted_pdf_without_sending_options -x
```

Expect the old empty-parser decision to reject the extracted PDF. Check the extra `formats` and `parsers` independently in the direct matrix.

- [ ] **Step 3: Make the smallest change that satisfies the test**

Retain the existing empty-body and raw-PDF protections as regression tests before changing the decision. In particular, the acceptance case with Base64 in `markdown` and no options must still fall back. Simply treating every nonblank PDF response as parsed would expose binary data.

```text
For each present option validate the existing string allowlist and uniqueness
  formats → nonempty subset of markdown, rawHtml
  parsers → subset of pdf, image, possibly empty
Remove both policy values
body ← compose_parameters({"url": str(url)}, options.values)
pdf_parser_enabled ← parsers absent OR validated list contains "pdf"
Capture this boolean once in fetch's existing parse closure
For diagnostics and final parsing use the same closure and decoded response
  require successful envelope and object data
  normalize MIME before the first semicolon, trim and case-fold
  reject an identified PDF when parsing was disabled
  reject missing usable content and identifiable raw PDF data even when enabled
  retain rawHtml/markdown mapping for usable content
```

Cover the existing `rawBase64`-only response, PDF bytes represented as text and the Base64 PDF signature in either candidate field. Use a bounded check of an identified file signature if the existing guard misses one. Avoid general Base64 guessing or another response decode. Preserve the failure's safe empty classification. A PDF MIME type alone with extracted text and parsing enabled is valid.

Interleave the two requests in the current retry test with events. Make one parsed and one explicitly disabled with `parsers=[]`. The later plain call must now accept the usable PDF. Check each physical body, diagnostic order, malformed envelopes and non-PDF HTML. Retain the real second-provider fallback test. Assert zero binary markers in Judge calls, stored candidates or user output. Do not resend with a different format.

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests/runtime/test_provider_defaults.py tests/providers/test_provider_options.py tests/providers/test_search_input_matrix.py tests/providers/web/test_firecrawl.py tests/unit/test_config_web_providers.py tests/acceptance/test_search_cost_arxiv_proxy_cli.py tests/acceptance/test_deepseek.py tests/providers/test_provider_response_decoding.py
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

The omitted and PDF-enabled cases accept usable extraction. An identified unparsed PDF remains an execution failure. The next valid provider can succeed. Diagnostics agree with parsing for each attempt.

- [ ] **Step 5: Refactor with the suite green**

Keep the decision inside the Fetch invocation. Share the existing parse function and isolate only the smallest response guard needed by the raw-data tests. Leave scheduler semantics intact.

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

### Task 9: Decouple arXiv pagination and sorting from the compiler

**Files:**

- Modify: `src/agent_search_gateway/providers/academic/arxiv.py:120-192`
- Modify: `tests/support/provider_default_cases.py`, `tests/support/provider_option_cases.py:1304-1366`
- Test: `tests/providers/academic/test_arxiv.py:43-80,226-363,402-433,573-648`, `tests/unit/test_config_academic_providers.py:655-790,1113-1142`, `tests/unit/test_config_provider_options.py:44-93`
- Test: `tests/orchestrators/test_search_plan.py:425-445`, `tests/orchestrators/test_provider_options.py:293-332`, `tests/acceptance/test_search_cost_arxiv_proxy_cli.py:450-537`

- [ ] **Step 1: Write the failing test**

A plain `graph` call sends only `search_query=(ti:graph OR abs:graph)` after decoding. Parametrize the eight subsets of `max_results`, `sortBy` and `sortOrder`. Include a sort-key-only call with `query_fields=["abs"]`, both count endpoints and a request-only order. A malformed option must reject even a question-only arXiv entry that would be skipped.

- [ ] **Step 2: Run the test to verify it fails**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q 'tests/providers/test_provider_options.py::test_operation_options[omitted-academic-arxiv-search]' -x
```

The old request contains three extra pairs. A single sort field also triggers two unasked-for siblings.

- [ ] **Step 3: Make the smallest change that satisfies the test**

Remove the three values and guard each validation with membership. Keep a strict non-Boolean integer in 1–100, `relevance` / `submittedDate` / `lastUpdatedDate`, and `ascending` / `descending`. Reject invalid values independently. Leave `query_fields` as ordered compiler configuration. Preserve protected `search_query`, response mode, escaping, terms-only eligibility, one logical request, feed order and no local slicing.

Replace the plain and synthetic GET expectations. Keep custom settings explicit. Recompute `&foo=` and `&pad=` prefixes without the removed fields. With a static query measure the complete encoded URL. Otherwise follow the existing HTTPX parameter bound. Exercise exact fit and one byte over. An unrepresentable literal still fails this provider before HTTP and permits a successful sibling. It is distinct from a locally invalid option.

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests/runtime/test_provider_defaults.py tests/providers/test_provider_options.py tests/providers/test_search_input_matrix.py tests/providers/academic/test_arxiv.py tests/unit/test_config_academic_providers.py tests/unit/test_config_provider_options.py tests/orchestrators/test_search_plan.py tests/orchestrators/test_provider_options.py tests/acceptance/test_search_cost_arxiv_proxy_cli.py
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

All eight subsets preserve the compiled expression and only explicit settings. Known option errors are safe. Compiler failures and encoded overflow keep their separate outcomes.

- [ ] **Step 5: Refactor with the suite green**

Reuse existing Atom fixtures and query assertions. Keep expected strings independent from `_compile_query` and preserve the unmodified custom and migration cases.

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

### Task 10: Remove three academic count fields and protect OA enrichment

**Files:**

- Modify: `src/agent_search_gateway/providers/academic/semantic_scholar.py:68`, `src/agent_search_gateway/providers/academic/openalex.py:64`, `src/agent_search_gateway/providers/academic/dblp.py:72`
- Modify: `tests/support/provider_default_cases.py`, `tests/support/provider_option_cases.py:1256-1303,1422-1468,1522-1555`, `tests/providers/test_provider_options.py:399-425`
- Test: `tests/providers/academic/test_semantic_scholar.py:88`, `tests/providers/academic/test_openalex.py:65,179-192`, `tests/providers/academic/test_dblp.py:38`, `tests/providers/academic/test_unpaywall.py:32-144`
- Test: `tests/academic/test_cached_oa_resolver.py:24-66,162-338`, `tests/academic/test_oa_enrichment.py`, `tests/academic/test_oa_enrichment_concurrency.py`, `tests/runtime/test_provider_options.py:186-258`
- Inspect: `src/agent_search_gateway/runtime.py:545-601`, `src/agent_search_gateway/providers/academic/unpaywall.py:74-138`, `src/agent_search_gateway/academic/cached_resolver.py`

- [ ] **Step 1: Write the failing test**

Keep the Semantic Scholar test's explicit 5 and configured 20. Make its last independent request exactly `query` and `fields`. Repeat for OpenAlex with and without contact and DBLP with `format=xml`. Exercise a response containing more than ten papers, including repeated DOI variants, and check all eligible papers enter the existing aggregation path.

- [ ] **Step 2: Run the test to verify it fails**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests/providers/test_provider_options.py::test_semantic_scholar_limit_is_encoded_once -x
```

The third call includes `limit=10`. OpenAlex and DBLP expose analogous extra pairs when their rows are added.

- [ ] **Step 3: Make the smallest change that satisfies the test**

Remove `limit`, `per_page` and `h` from the three policies. Preserve fields, `search`, `q`, XML, API key requirements and optional contact. Update matching plain and synthetic probes. Reuse the normal OA path to prove what happens after an upstream page changes size.

- With enabled Unpaywall, capture normalized DOI and the member's protected contact, first alone and then with an explicit `extra_body.resolve` query scalar. Use synthetic addresses. Check each member's bound parameters and final encoding. Attempts to override DOI, contact or static query keys fail during configuration.
- On equivalent DOI spellings hold the first HTTP response until a follower joins. Expect one lookup and a later hit with no HTTP. Retain cached 404/no-match and closed outcomes. A failed or timed-out lookup stays uncached and the paper survives with existing metadata. Retry it on a later miss. Exercise leader and follower cancellation.
- Preserve no resolver and no DOI paths. Keep request-level OA overrides unavailable. Keep the successful direct PDF when enrichment has no stronger data.

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests/runtime/test_provider_defaults.py tests/providers/test_provider_options.py tests/providers/test_search_input_matrix.py tests/providers/academic/test_semantic_scholar.py tests/providers/academic/test_openalex.py tests/providers/academic/test_dblp.py tests/providers/academic/test_unpaywall.py tests/academic tests/runtime/test_provider_options.py tests/runtime/test_academic_runtime_assembly.py
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

Counts are optional. The projection, protected contacts, DOI coalescing, admission and best-effort outcomes remain intact. Only a cache miss reaches a resolver.

- [ ] **Step 5: Refactor with the suite green**

Reuse the existing pooled Unpaywall test helpers with an explicitly prepared configuration when needed. Keep the OA operation outside the 60 Search/Fetch fixtures.

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

### Task 11: Remove Crossref sorting and CORE pagination

**Files:**

- Modify: `src/agent_search_gateway/providers/academic/crossref.py:47`, `src/agent_search_gateway/providers/academic/core.py:43`
- Modify: `tests/support/provider_default_cases.py`, `tests/support/provider_option_cases.py:1367-1421,1469-1521`
- Test: `tests/providers/academic/test_crossref.py:51-76`, `tests/providers/academic/test_core.py:54`, `tests/orchestrators/test_provider_options.py:245-290,451-504`, `tests/mcp/test_shared_daemon.py:358-377`

- [ ] **Step 1: Write the failing test**

A partial Crossref configuration with rows and sort has no order. Check plain calls with and without `mailto`, single-field calls and full pins. CORE sends `q` alone unless configured. Verify explicit offset zero remains one query value, including when overriding an existing nonzero offset.

- [ ] **Step 2: Run the test to verify it fails**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q 'tests/providers/test_provider_options.py::test_operation_options[configured-academic-crossref-search]' -x
```

Expect the extra `order=desc`. The plain path also adds rows and sort. CORE adds both limit and offset.

- [ ] **Step 3: Make the smallest change that satisfies the test**

Delete the two policy declarations. Preserve the works paths, trailing slash where present, response projections, authentication and contact rules. Keep typed values until URL serialization.

Update the configured Crossref case, its plain and synthetic variants, and the rows-only orchestrator expectation. In the shared daemon test assert exactly query, the requested rows and filter across the four frontends. Remove legacy pairs from the size-test prefix, preserving both static endpoint and params-only boundary cases. Keep CORE offset zero in explicit tests and remove it from the plain and synthetic cases.

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests/runtime/test_provider_defaults.py tests/providers/test_provider_options.py tests/providers/test_search_input_matrix.py tests/providers/academic/test_crossref.py tests/providers/academic/test_core.py tests/orchestrators/test_provider_options.py tests/mcp/test_shared_daemon.py
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

A missing setting stays absent on direct and pooled requests. The inventory now contains 31 paths and 20 operations. Explicit former tuples and partial overrides still round-trip.

- [ ] **Step 5: Refactor with the suite green**

Retain ordered-pair assertions, even when dictionary equality would pass. Keep transport encoding and contact ownership in their existing components.

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

### Task 12: Remove Baidu Qianfan branch values while retaining both calls

**Files:**

- Modify: `src/agent_search_gateway/providers/web/baiduqianfan.py:39-69,101-120,214-226,266-270`
- Modify: `tests/support/provider_default_cases.py`, `tests/support/provider_option_cases.py:243-313`, `tests/runtime/test_provider_defaults.py`
- Test: `tests/providers/web/test_baiduqianfan.py:27-110`, `tests/providers/test_provider_options.py:1189-1400,1617-1687`, `tests/providers/test_search_input_matrix.py:49-97`, `tests/providers/test_search_inputs.py:410-425,496-506`, `tests/providers/web/test_zhihu.py`, `tests/runtime/test_rate_gate.py`
- Inspect: `src/agent_search_gateway/providers/web/zhihu.py:48-75,107-145`, `tests/support/search_input_cases.py:54-62,106-111`

- [ ] **Step 1: Write the failing test**

Change the existing two-destination assertion to expect only `messages` and `search_source="baidu_search_v2"` for Web and only `query` for Agentic. Send omitted, empty, Web-only, Agentic-only and both branches. Keep a malformed second branch after a valid first one. For Zhihu retain analogous coverage of `zhihu_search` and `global_search`.

- [ ] **Step 2: Run the test to verify it fails**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests/providers/web/test_baiduqianfan.py::test_baiduqianfan_search_posts_both_official_payloads -x
```

Expect Web edition and a three-element filter plus Agentic count. Both requests must already have been observed for the omission case.

- [ ] **Step 3: Make the smallest change that satisfies the test**

Remove the values on `_WEB_POLICY` and `_AGENTIC_POLICY`. Keep `_SEARCH_CONTROLS`. Allow the existing empty branch objects for routing. Reject unknown keys, non-object branches and protected inputs before dispatch.

```text
full operation path → select web_search or agentic_search
validate that branch's own object and overlay only its explicit fields on its core
send both calls under the existing shared gate
group captured requests by destination path, then assert response order separately
```

Keep the explicit `edition="standard"` in the override expectation at the former line 284 after removing it from `_BAIDU_WEB`. Assert list B replaces list A atomically. A bare call on the same instance sends neither filter nor count. No empty parent is serialized. Keep the outer privacy flag distinct from the routing containers.

Reverse completion with the existing event barrier. Preserve fixed branch order, per-branch inputs, partial success, a completed empty branch, both-failed handling, 429 limits and cancellation draining both tasks. Keep Zhihu's per-attempt timestamp refresh and exact query spelling. Do not change Zhihu production logic.

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests/runtime/test_provider_defaults.py tests/providers/test_provider_options.py tests/providers/test_search_input_matrix.py tests/providers/web/test_baiduqianfan.py tests/providers/web/test_zhihu.py tests/providers/test_search_inputs.py tests/runtime/test_rate_gate.py tests/unit/test_live_baiduqianfan_validation.py
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

The three new paths belong to one operation. Both calls still run on a valid entry and neither runs for an invalid branch. Plain calls keep ordinary diagnostics.

- [ ] **Step 5: Refactor with the suite green**

Match requests by path even in the input matrix. Keep the independent branch fixtures and test ordered results separately from HTTP completion order.

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

### Task 13: Stop adding a result limit when engines are selected

**Files:**

- Modify: `src/agent_search_gateway/providers/web/open_websearch.py:81-100`
- Modify: `tests/support/provider_default_cases.py`, `tests/support/provider_option_cases.py:1820-1844`, `tests/providers/test_search_input_matrix.py:136-147`
- Test: `tests/providers/web/test_open_websearch.py:31-119,457-519`, `tests/runtime/test_new_web_runtime_assembly.py:402-468`, `tests/acceptance/test_gateway_workflows.py:1851`, `tests/observability/test_provider_diagnostics.py:722`, `tests/docs/test_documented_config.py:1589-1659`
- Inspect: `tests/integration/test_live_new_web_providers.py:177-204`, `tests/unit/test_config_web_providers.py:1218-1278`

- [ ] **Step 1: Write the failing test**

The direct matrix's configured probe supplies only `engines=["bing","duckduckgo"]`. Expect exactly query and engines. Repeat in a request with no configuration. The bare omission probe already passes in v9. Include a list with duplicate and opaque names, and a list changed after preparation.

- [ ] **Step 2: Run the test to verify it fails**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q 'tests/providers/test_provider_options.py::test_operation_options[configured-web-open_websearch-search]' -x
```

Expect an extra `limit=50` specifically when engines are present. A test omitting engines entirely cannot detect this behavior.

- [ ] **Step 3: Make the smallest change that satisfies the test**

Remove `fields.setdefault("limit", 50)`. Retain validation of a nonempty list of nonblank strings, exact order, spelling and duplicates. Never infer availability or cap an explicit budget. Exercise neither, engines only, limit only, explicit engines plus 50, override 7 and the next call. With engines-only configuration the follow-up has no limit. With a configured 50 it returns to 50. Keep Fetch free of both Search options.

Use engines as the trigger in this inventory row. Preserve both retry attempts without an automatic limit. Until Task 18 the old example still has the engine list, so change that example's outgoing assertion now. Keep the opt-in driver's existing two engines without adding a limit. Correct its README description in Task 20.

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests/runtime/test_provider_defaults.py tests/providers/test_provider_options.py tests/providers/test_search_input_matrix.py tests/providers/web/test_open_websearch.py tests/runtime/test_new_web_runtime_assembly.py tests/acceptance/test_gateway_workflows.py tests/observability/test_provider_diagnostics.py tests/docs/test_documented_config.py tests/unit/test_config_web_providers.py
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

A list alone remains a list alone through configuration, entry preparation, HTTP retries and the next call. Only an explicit value restores 50.

- [ ] **Step 5: Refactor with the suite green**

Rename tests that imply automatic limits. Leave daemon lifecycle, engine health and partial-failure diagnostics unchanged.

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

### Task 14: Make ZenRows adaptive mode explicit on both routes

**Files:**

- Modify: `src/agent_search_gateway/providers/web/zenrows.py:9-15,63-81,177-191`
- Modify: `tests/support/provider_default_cases.py`, `tests/support/provider_option_cases.py:450-470`, `tests/providers/test_provider_options.py:941-995,1572-1589`, `tests/runtime/test_provider_defaults.py`
- Test: `tests/providers/web/test_zenrows.py:29-125,588-750`, `tests/acceptance/test_zenrows_decodo.py:68-104`, `tests/integration/test_live_zenrows_decodo.py:93-138`, `tests/unit/test_zenrows_decodo_live_evidence.py:41-60,152-212`
- Inspect: `src/agent_search_gateway/providers/web/common.py:35-56,111-116`

- [ ] **Step 1: Write the failing test**

Start with the Search GET case. Remove the expected outer mode pair and keep `extract=auto`. Repeat for Fetch with `response_type=markdown`. Add explicit auto to TOML, the request or both. Also send manual settings alone. Check raw bytes and ordered decoded pairs and separately decode the Google target or original Fetch URL.

- [ ] **Step 2: Run the test to verify it fails**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q 'tests/providers/test_provider_options.py::test_operation_options[omitted-web-zenrows-search]' -x
```

Expect a stray `mode=auto`. The former protection list also rejects an explicit auto. Preserve a failing positive test for that transition.

- [ ] **Step 3: Make the smallest change that satisfies the test**

Remove only `("mode",)` from the reserved paths and remove the literal mode in `_request_url`. The shared Search/Fetch policy can point to one adapter-local validator.

```text
if "mode" is present and its value differs from the exact string "auto" → OptionError
if mode and either js_render or premium_proxy are present → OptionError
Search core ← apikey, encoded Google target, extract="auto"
Fetch core  ← apikey, normalized target, response_type="markdown"
compose core with explicit options once, preserve endpoint query and URL size checks
```

Reject null, other strings or casing, objects, lists and Booleans. Check same-object conflicts and both TOML/request orders, including a manual flag set to false. Invalid TOML cannot be repaired by a valid request. Keep valid choices independent between Search and Fetch. Never strip a manual flag. In the proxy controls test move mode to the constrained-field cases, retaining the protections for targets, auth, output, callbacks and actions.

Update the synthetic byte strings, acceptance assertions and opt-in guard to expect three distinct ordinary outer keys. Retain duplicate detection, origin, encoding and inner-query checks. Keep explicit auto covered as one additional pair. Compare the old explicit settings by key and the new raw bytes in composition order. A manually supplied mode follows the core. Preserve Decodo unchanged.

Finish `V9_FIELDS`. Assert uniqueness of `(key, path)` before grouping, exact operation membership against `CASES`, 31 ordinary paths in 20 operations and the three additional sources giving 37 in 24. Add a complete former-request check per operation. Include the engine trigger. Complete Task 15 before landing the mode change.

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests/runtime/test_provider_defaults.py tests/providers/test_provider_options.py tests/providers/test_search_input_matrix.py tests/providers/web/test_zenrows.py tests/providers/web/test_zenrows_decodo_redaction.py tests/acceptance/test_zenrows_decodo.py tests/unit/test_zenrows_decodo_live_evidence.py
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

Both omitted URLs carry only required fields and any bound endpoint pairs. Explicit auto appears once. Invalid combinations fail before HTTP. The test-only migration inventory is complete.

- [ ] **Step 5: Refactor with the suite green**

Share one validator across both operations. Keep exact encoding checks for special characters and the retry cases. Retain the independent selectors for response parsing.

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

### Task 15: Check each ZenRows destination before scheduling or cache reuse

**Files:**

- Modify: `src/agent_search_gateway/providers/web/zenrows.py:63-99,177-191`, `src/agent_search_gateway/providers/defaults.py:140-149`
- Test: `tests/unit/test_config_provider_options.py:242-374`, `tests/runtime/test_provider_options.py:186-258`, `tests/orchestrators/test_provider_options.py:110-244`, `tests/orchestrators/test_url_fetch_singleflight.py:157-245`
- Test: `tests/acceptance/test_provider_options.py:117-388`, `tests/observability/test_provider_option_privacy.py:191-325,668-709`, `tests/acceptance/test_zenrows_decodo.py:796-1006`
- Inspect: `src/agent_search_gateway/providers/registry.py:17-32`, `src/agent_search_gateway/config.py:255-274,322-358,395-412`, `src/agent_search_gateway/providers/pooled.py:63-129`, `src/agent_search_gateway/runtime.py:529-537`

- [ ] **Step 1: Write the failing test**

Add `test_zenrows_fallback_manual_flag_conflicts_with_explicit_auto`. Configure two members in fill-first order, first plain, second with a percent-encoded `js_render` name and false value in its endpoint. Place an entry with `mode="auto"` after a valid entry. Expect `InputFailure`, `bad_request` and exactly `Invalid provider options`. Record zero dispatches, selections, reservations, quota/rate usage, model launches, URL admissions and files. Repeat for Fetch before accessing a ready record or joining active work.

- [ ] **Step 2: Run the test to verify it fails**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests/orchestrators/test_provider_options.py::test_zenrows_fallback_manual_flag_conflicts_with_explicit_auto -x
```

After Task 14 the union of endpoint names catches identical-key collisions. It misses conflicts between two different keys, so the request can proceed. Use a recording transport with safe replies to make the failed assertion observable.

- [ ] **Step 3: Make the smallest change that satisfies the test**

Use the existing per-member classification seam. The union `endpoint_query_keys` still reserves names and informs TinyFish. It cannot establish which keys coexist on one endpoint. Keep both functions below in the ZenRows adapter. A single `api_url` serves both routes.

```text
ZenRowsAdapter.transport_kind(options: Mapping[str, object], has_api_key: bool) -> str
  examine only the fixed query before the fragment, parse_qsl with blank values retained
  classify a member by presence of exact decoded mode and manual names
  return a fixed tag for plain, automatic, manual or incompatible
  incompatible covers a non-auto bound mode or auto with a manual control on that member
  return no URL, credentials, arbitrary key names or values

_validate_transport(fields: NativeOptions, kind: str) -> None
  reject incompatible via a fixed OptionError
  reject automatic member plus explicit manual key
  reject manual member plus explicit mode
  validate each other member independently
```

Use `transport_kind=ZenRowsAdapter.transport_kind` on the registration and `validate_transport=_validate_transport` on its shared policy. Keep the Task 14 check for native-only values. Use the same local check for an unpooled adapter's actual endpoint during URL construction if it has fixed keys. Do not mutate or rebuild a configured query. Retain the generic same-name rejection for both explicit layers. A caller cannot supply a name already bound by any eligible endpoint. No provider-name checks belong in shared code.

- Exercise a conflict on just the second member, then swap order, swap which side supplies mode, and repeat with `premium_proxy`, blank bindings and both operations. Check bound auto and manual on one member versus auto on A and manual on B with no native controls. The latter is valid. Preserve unrelated repeated and blank pairs byte for byte.
- A conflict between TOML and a bound key must fail `resolve_config`, Doctor and startup with a safe operation path. A request-only conflict leaves the configuration, cache and cursor intact. Verify the next valid selection and a valid follower sharing the leader's snapshot. Different focuses still serialize per URL.
- Test a retryable status, a bounded retry with `Retry-After`, a terminal ordinary 400 and fallback using the real executor. Compare every physical request allowing only the intentional per-member endpoint and auth differences. No same-member retry of the 400, option stripping or cancellation replay. Use events to interleave a private explicit former value with a plain sibling. Check quota release and cancellation cleanup.
- Use distinct harmless markers in endpoint queries, nested native fields and reflected errors. Inspect logs, exceptions and their causes, diagnostic previews, CLI stderr and MCP errors. Confirm no option fields are appended to result rows. Preserve genuine user-facing provider content. Keep an explicit former value private from the first event. A subsequent unconfigured plain request uses the normal diagnostics for that adapter. ZenRows retains its own preview restrictions. Keep single decoding and business results even when diagnostics fail.

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests/unit/test_config_provider_options.py tests/runtime/test_provider_options.py tests/orchestrators/test_provider_options.py tests/orchestrators/test_url_fetch_singleflight.py tests/acceptance/test_provider_options.py tests/observability/test_provider_option_privacy.py tests/acceptance/test_zenrows_decodo.py tests/providers/test_provider_response_decoding.py tests/providers/web/test_zenrows.py
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

Real combinations fail at the correct boundary. Independent destinations do not produce a false conflict. Private data stays absent, cancellation drains work and valid Fetch reuse remains unchanged.

- [ ] **Step 5: Refactor with the suite green**

Keep raw query parsing local and short-lived. Use the same presence rule for native and bound combinations. Keep only fixed classification tags in the existing transport tuple and leave the generic validator, cache keys and quota manager independent of the vendor.

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

### Task 16: Retire the value layer from OperationPolicy

**Files:**

- Modify: `src/agent_search_gateway/provider_options.py:18-36,359-444`
- Modify: `tests/unit/test_provider_options.py:121-261`, `tests/unit/test_config_provider_options.py:139-168`, `tests/providers/test_provider_options.py:1510-1551`
- Modify: `tests/providers/test_search_inputs.py:63-101`, `tests/runtime/test_provider_options.py:284-428`, `tests/support/unified_search.py:536-622`
- Test: `tests/acceptance/test_unified_search.py:70-142`, `tests/mcp/test_shared_daemon.py`, `tests/providers/llm/test_options.py`, `tests/orchestrators/test_search_plan.py`
- Inspect: `src/agent_search_gateway/config.py:277-319,377-402,661-699`, `src/agent_search_gateway/providers/llm/options.py`, `src/agent_search_gateway/daemon.py:82-100,358-399`

- [ ] **Step 1: Write the failing test**

Add `test_operation_policy_has_constraints_without_a_value_layer`. Check the dataclass fields exclude `defaults` and still include `required_defaults`. Confirm `prepare_options(OperationPolicy(), {}, {})` returns `PreparedOptions({}, False)`, a configured or request-only false remains present and private, and a request cannot supply a missing configured requirement. Use a synthetic registration to show this works without selecting a known provider.

- [ ] **Step 2: Run the test to verify it fails**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests/unit/test_provider_options.py::test_operation_policy_has_constraints_without_a_value_layer -x
```

The dataclass still declares `defaults`. First check that Tasks 1–15 eliminated every production constructor argument. Keep collection working until this assertion demonstrates the old contract.

- [ ] **Step 3: Make the smallest change that satisfies the test**

Migrate the synthetic consumers in this same increment. Preserve what each test proves.

| Test area | Explicit replacement |
|---|---|
| Unit merge tests | Put age, labels, items and repeated references in the configured tree. Expect an empty tree for two omissions. Exercise object/scalar transitions, mutation isolation and literal null. |
| Validator side effects | Replace the synthetic limit injector with a validation-only case and preserve the invalid nested value and protected-collision rechecks. Exercise branch wrappers separately. |
| Custom academic and OA registration | Put the desired limit in the test's `extra_body.search` and `extra_body.resolve`. Keep the credential dictionaries free of native options. |
| Synthetic palette | Check palette only when supplied. Assert empty/public omission and explicit light plus alpha in configuration. Preserve canvas protection, override and private repr checks. |
| Search binder and reserved Fetch | Put limit 3 into the corresponding configured object with settings or format. Retain member mutation, sibling fields and one binding per call. |
| Runtime paper member | Configure limit 5 alongside format on the academic entry. Retain the independent Web transport test. |
| Ochre extension | Move flexible mode and region to the test provider's `extra_body.search`. Retain the binder, failed-member mutation, CLI/MCP and retry tests. Assert ordinary preview recovery on a genuinely unconfigured provider. |

```text
resolve_options(policy, configured, override) -> NativeOptions
  config ← _checked_layer(policy, configured)
  request ← _checked_layer(policy, override)
  enforce policy.missing_default(config) against configuration alone
  check each layer's query objects against endpoint_query_keys
  if request has fields
    validate configured query shapes and validators on an independent copy
    _overlay(config, request)
  return _validate_effective(policy, config)
prepare_options → validate all eligible transports on copies
return PreparedOptions(values, private=bool(configured or override))
```

Remove the dataclass field, the initial read and the redundant defaults overlay. Preserve named signatures, `field` for other dataclass members, final structural checks, `merge_request_options` for LLMs, `compose_parameters` and collision-as-defect behavior. Keep configured validation independent, including transport checks during configuration. Never accept null wrappers by coercing inputs with `or {}`. Arrays and scalars replace, an empty object preserves object siblings and supported JSON null is literal. Never derive privacy from generated branch wrappers. Keep goal and branch fields owned by the binders.

Run all existing controls for finite JSON, raw duplicate keys, UTF-8, depth 32/33, non-null scalar queries, protected children and ancestors, reserved transport controls and unchanged spelling. Preserve all 11 removed-key errors including disabled and old-plus-new settings. Re-check a valid override against invalid TOML and an invalid later entry whose inputs are ineligible. Keep the oversized derived secondary-goal exception for TinyFish. Explicit user settings are never shortened.

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests/unit/test_provider_options.py tests/unit/test_config_provider_options.py tests/providers/test_search_inputs.py tests/runtime/test_provider_options.py tests/runtime/test_provider_defaults.py tests/providers/test_provider_options.py tests/orchestrators/test_search_plan.py tests/acceptance/test_unified_search.py tests/mcp/test_shared_daemon.py tests/providers/llm/test_options.py
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

The internal value layer is gone. Required settings and explicit privacy remain. All migration cases and extension, model and branch tests pass.

- [ ] **Step 5: Refactor with the suite green**

Use a targeted search for `policy.defaults` and `defaults=` in `src` and `tests`. Inspect each match, including multiline constructors. Keep `required_defaults`, configuration terminology, registry module names and the separate LLM path. Remove stale comments about conditional values. No compatibility property or replacement defaults dictionary is needed.

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

### Task 17: Review the actual endpoints and document the cost of each choice

**Files:**

- Modify: `docs/provider-rate-limits.md:11-60`, `tests/docs/test_documented_config.py:311-359`
- Test: `tests/docs/test_documented_config.py`, `tests/providers/test_provider_options.py:1439-1507`
- Inspect: `src/agent_search_gateway/providers/defaults.py:39-342`, `src/agent_search_gateway/providers/academic/defaults.py:22-105`, `tests/support/provider_option_cases.py:269-1870`
- Docs: `docs/designs/architectures/20261218-provider-defaults.md:75-144`, `docs/designs/architectures/20261216-unified-search.md`, `docs/youcom-free-mcp.md`

- [ ] **Step 1: Write the failing test**

Add `test_native_option_review_covers_registered_operations`. Read a dedicated “Native request options and costs” section and compare its keys with the registry capabilities, academic Search registrations and OA resolver registration. Start with one missing operation. Reject duplicates, missing dispositions, claims without a verification date and absent links for published choices. Leave the existing 38-name quota reference test intact.

- [ ] **Step 2: Run the test to verify it fails**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests/docs/test_documented_config.py::test_native_option_review_covers_registered_operations -x
```

Expect the new section to be missing. The existing quota table has no per-operation decision on what to include.

- [ ] **Step 3: Make the smallest change that satisfies the test**

Before editing the template, read the linked endpoint and billing material in architecture sections 3.3–3.4 and check each against the version, method, transport and response shape in the adapter. Use the actual review date. Resolve any question about a required input before that adapter's request changes. A missing optional reference means omit the suggestion and explain the uncertainty. Preserve support for explicit data.

Add one compact review section separate from the technical rate table. Record family, registration, operation, endpoint, important choices or reason for exclusion, omission consequences, billing condition and unit, plan, dated sources. Distinguish free allowances, pay-as-you-go, account-specific and unpublished terms. Include confirmed rates or multipliers where published. Separate paid retries and downstream calls from the number of logical requests. Check both branches and alternate transports within each operation. For consistency group the 61 rows by these sets.

| Family | Operations to review | Registrations |
|---|---|---|
| Web | Search and Fetch, 22 × 2 | tavily, firecrawl, exa, linkup, tinyfish, parallel, brightdata, scrape_do, zenrows, decodo, scrapingdog, scrapegraphai, scraperapi, doubao, youcom, keenable, open_websearch, nimble, context_dev, valyu, apify, deepseek |
| Web | Search only, 7 | brave, anysearch, serpapi, yuanbao, zhihu, baiduqianfan, langsearch |
| Web | Fetch only, 2 | scrapingant, jina |
| Academic | Search, 7 | arxiv, semantic_scholar, openalex, dblp, crossref, core, valyu |
| OA | Resolve, 1 | unpaywall |

Review the following consequences against the cited references. Recheck before release. Use the verified terms in the guide and keep runtime behavior independent of future price changes.

- Compare Linkup's four Search depths, allowed inputs, result budget, Fetch mode and JS rendering. Check Nimble's omitted standard depth against lite, and Extract driver pricing. Flag cost increases on omission for Nimble and Parallel. Confirm Parallel's four modes, `advanced_settings.max_results` and charges beyond ten.
- Verify Firecrawl Search range, default PDF/image behavior, per-page PDF cost and the file-size boundary with parsers off, including files above 10 MB. Check Tavily Search depth and Extract billing per successful URL group. Cover both Valyu Search families, the prior ten versus documented five, dataset rates and Contents normal/auto/high.
- Check Baidu editions and which support image/video allocations, Agentic count, open-webSearch shared daemon budget and installed-engine availability. Separate You.com REST from free MCP. Use the legacy Context.dev `/v1/web/search` reference. Never advertise the newer endpoint's `limit` as an alias.
- Check Brave, AnySearch, LangSearch, Keenable and DeepSeek counts and their actual billing units. Review Exa retrieval types and scraping/rendering choices on Scrape.do, ScraperAPI, Decodo and ZenRows. Record adaptive-credit variability and forbiddance of conflicting manual flags. Review every remaining row even where the answer is no qualifying example.
- Apply the intersection of vendor and local limits, particularly arXiv 1–100. Document page-size and OA-volume effects for scholarly sources. Preserve missing optional contacts and keyless modes. Keep the existing appendix limited to ScrapingDog and ScrapeGraphAI.

Correct the present-tense LangSearch count and ZenRows adaptive claims in the rate reference. Scope the existing row parser to its own section if necessary. Preserve historical verification dates of unchanged quota facts. Keep current option evidence separate from those dates.

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests/docs/test_documented_config.py tests/docs/test_open_source_contract.py tests/providers/test_provider_options.py
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

The review covers 39 registrations, 38 distinct names and 61 operations. The existing rates and appendix tests still pass. A human can trace every included choice or exclusion to a specific operation and source.

- [ ] **Step 5: Refactor with the suite green**

Link from the sample and migration guide to this one review section. Keep tests offline and focused on coverage, actionable warnings and examples. Avoid fixed prices, remote fetches in tests or a production catalogue.

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

### Task 18: Make the active template minimal and preserve historical pins

**Files:**

- Modify: `config.example.toml:12-18,33-47,63-72,112-134,266-279,366-380,439-448`
- Modify: `tests/docs/test_documented_config.py:46-126,846-1050,1589-1708`, `tests/docs/test_installation_template.py:75-87,117-137`
- Test: `tests/unit/test_config_academic_providers.py`, `tests/unit/test_config_web_providers.py`, `tests/providers/web/test_parallel.py`, `tests/docs/test_installation_contract.py`
- Inspect: `tests/support/provider_option_cases.py:90-112`, `src/agent_search_gateway/config.py:538-590,661-699`, `src/agent_search_gateway/providers/web/parallel.py:95-135`

- [ ] **Step 1: Write the failing test**

Add `test_template_has_only_required_native_settings`. Parse the repository file and enumerate active native assignments under Web, academic and OA tables. Expect exactly `web_providers.linkup.extra_body.search.depth = "standard"`. Preserve `query_fields` as a separate compiler setting. Assert disabled Unpaywall names its contact variable and resolves when that environment entry is deliberately absent. Enable it without the value and expect `config_error`. Supply a stub and expect success.

- [ ] **Step 2: Run the test to verify it fails**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests/docs/test_documented_config.py::test_template_has_only_required_native_settings -x
```

Expect extra Firecrawl, Parallel, open-webSearch and arXiv settings. The existing Unpaywall reference is commented. The helper that populates every environment name can conceal this failure.

- [ ] **Step 3: Make the smallest change that satisfies the test**

Use a semantic snapshot of the v9 selection, order, switches, endpoint settings, credential references and gates, proxy choices, LLM and Agent trees, Fetch stages, input limits and retry values. Reuse existing policy tests. Do not compare the whole file as text.

```text
remove active Firecrawl Search and Fetch tables and their tuning values
replace Linkup child table with extra_body.search.depth = "standard" in its owner
remove Parallel mode and both policy subtables, preserving its credentials
remove the active open_websearch engines table and outdated automatic-limit claim
remove arXiv native count/sort table, retain query_fields and courtesy gates
keep Unpaywall disabled, activate contact_email_env = "UNPAYWALL_CONTACT_EMAIL"
leave optional contact and authentication examples commented
```

Keep 29 Web, seven academic and one OA entry representing 57 operations. Check enabled flags individually. Keep the unchanged fresh template as the source in the installation tests. Check the parsed installed copy and the existing no-overwrite, interrupted-install and competing-writer guarantees.

Update `test_example_http_options_reach_runtime_requests` to create the arXiv options object explicitly in its custom case. The new plain case has the Firecrawl query/sources, URL alone on Scrape and compiled arXiv query alone. Add a separate explicit historical case. Preserve the custom values, proxy/TLS assertions and client cleanup.

Split the Parallel example test into a fresh configuration and an independent v9 fixture. Pin `mode="turbo"` and `advanced_settings.fetch_policy` under Search and Fetch. Use `max_age_seconds`, `timeout_seconds` and `disable_cache_fallback` of `(3600, 15, false)` and `(600, 30, true)` respectively. Expect the old `PARALLEL_EXAMPLE_SEARCH` and `PARALLEL_EXAMPLE_FETCH` unchanged. The new plain Search sends `search_queries` alone with terms only. Extract still sends `urls` and `advanced_settings.full_content=true`.

Replace the engine example's assumption of a live table with separate fresh, old engines-only and pinned-50 inputs. Keep the exact original ordered list as historical test data. Keep existing Doctor tests that enable a complete template and only probe the self-hosted daemon's health. Stub this endpoint.

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests/docs/test_documented_config.py tests/docs/test_installation_template.py tests/docs/test_installation_contract.py tests/unit/test_config_academic_providers.py tests/unit/test_config_web_providers.py tests/providers/web/test_parallel.py tests/providers/web/test_open_websearch.py tests/doctor
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

The fresh and installed examples resolve independently. No native choice beyond required Linkup depth is active. Active resolution still requires a contact per OA member. The old explicit settings reproduce their original requests.

- [ ] **Step 5: Refactor with the suite green**

Share semantic checks between the repository and installed templates. Avoid global string replacement, credential edits outside the sample and programmatic fallback to former options.

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

### Task 19: Make each high-impact example independently usable

**Files:**

- Modify: `config.example.toml:12-448`, `tests/docs/test_documented_config.py:46-126,846-865,1589-1659`
- Create: `tests/support/provider_option_examples.py` for the reviewed paths, values, any required companions and exact expected outbound differences
- Test: `tests/docs/test_installation_template.py`, `tests/runtime/test_provider_defaults.py`, `tests/providers/test_provider_options.py`
- Docs: `docs/provider-rate-limits.md`, `docs/designs/architectures/20261218-provider-defaults.md:75-138`

- [ ] **Step 1: Write the failing test**

Add `test_commented_native_options_match_review`. Start with one verified Fetch parser example. Scan only Web, academic and OA contexts. Require an exact match between the commented assignments and an independent reviewed list keyed by family, name, operation and path. Detect duplicates before converting to a set. Add `test_uncommented_option_reaches_only_its_operation` for each accepted example.

- [ ] **Step 2: Run the test to verify it fails**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests/docs/test_documented_config.py::test_commented_native_options_match_review -x
```

Expect missing reviewed assignments after the active tables have been removed. A check over an empty discovered list would give a false pass.

- [ ] **Step 3: Make the smallest change that satisfies the test**

Choose a short list using Task 17's evidence. Put each complete dotted assignment just after the provider switches and before the first credential or child header. Keep comments close to the field. Do not redeclare an existing table. Prefer one usable line for arrays of objects. A dependent choice needs a complete valid group. Keep mutually exclusive choices separate.

- Retain active Linkup depth and explain flash, fast, standard and deep, including keyword requirements, effect and cost. Review `maxResults`, Fetch mode and rendering. Include the confirmed high-impact choices for Firecrawl limit and parsers, Nimble depth, Parallel mode and result budget, both ZenRows routes, multi-engine selection and explicit 50. Keep the engine list independent of limit. Show the old list in migration guidance if shortening it here.
- Apply the same filter to both Valyu searches, Contents effort, Baidu branch options, Tavily Search and Extract depths, other provider budgets, rendering and academic page sizes. Include only verified fields supported by this adapter. Skip cosmetic controls, ordering, locales, dates, generic timeouts and cache tuning. Keep historical parity recipes for less important fields in the README. Leave minimal entries where no control qualifies.
- For every choice explain exact spelling, operation, supported choices and effects or range, consequences of omission, charge unit, condition, free versus paid usage and confirmed amounts or variability. Keep uncertainty explicit. Highlight costlier omission for Nimble, Parallel and Firecrawl. Describe optional settings without promising bill, quality or availability.

```text
collect lines of the form "# extra_body.<operation>.<path> = <complete value>"
associate each with its actual provider header, never the most recent credentials table
for each reviewed assignment or dependent group
  start again from original text and remove only the selected comment markers
  parse the complete TOML, compare the semantic change with handwritten expected data
  enable only the tested capability as necessary and supply its synthetic environment
  resolve_config → Runtime.build with every HTTP client intercepted
  send the chosen operation and compare the captured request to the reviewed expectation
  assert other operations, other providers and every credential table are unchanged
  close the runtime
```

Check the same example through the actual template endpoint and test credentials. Preserve target encoding and the operation baseline, including the required Linkup depth. Route mocked replies by path, branch and transport. Reuse the fixture responses from `CASES` without deriving expected settings from the parsed sample. Exercise optional-only, mutually exclusive and invalid combined edits separately. Keep the negative example for a dotted option mistakenly placed in credentials. Assert stable warning concepts and source references without enforcing volatile price strings.

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests/docs/test_documented_config.py tests/docs/test_installation_template.py tests/runtime/test_provider_defaults.py tests/providers/test_provider_options.py tests/unit/test_config_provider_options.py
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

Every reviewed edit parses, resolves and sends only the intended fields. Required inputs stay visible, the untouched file stays minimal and invalid combinations fail locally. Both activated and untouched examples are exercised.

- [ ] **Step 5: Refactor with the suite green**

Keep line discovery separate from test expectations. Reuse the established fixtures and runtime builder. Check adjacent comments for clarity, useful units and dependencies. Avoid inserting controls just to make providers look alike.

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

### Task 20: Publish a verifiable upgrade guide and align public contracts

**Files:**

- Modify: `README.md:138-183,355-382,420-435,482-516,522-562,626-747,1103-1188,1314-1320`
- Modify: `docs/public-interface.md:23-44,76-101,132-155`, `docs/site/index.html:168-178`, `CHANGELOG.md:9-11`
- Test: `tests/docs/test_documented_config.py:704-843,1540-1659`, `tests/docs/test_installation_contract.py:72-100,243-272`, `tests/docs/test_open_source_contract.py:64-72`
- Inspect: `src/agent_search_gateway/cli.py:92-128`, `src/agent_search_gateway/mcp/server.py:50-65`, `docs/youcom-free-mcp.md`, `config.youcom-free.fragment.toml`, `docs/provider-rate-limits.md`

- [ ] **Step 1: Write the failing test**

Add `test_provider_default_migration_reproduces_v9_requests`. Parse a new README section named `## Migrating provider request options`. Compare the path/value pairs of its TOML recipes with the independent 37-path inventory, plus the separate old Parallel policies and engines example. Exercise representative plain, pinned and overridden requests with the same mock transports used for the template. Assert a breaking `Unreleased` notice, a working link from the public contract and site, restart instructions and warnings about omitted settings.

- [ ] **Step 2: Run the test to verify it fails**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests/docs/test_documented_config.py::test_provider_default_migration_reproduces_v9_requests -x
```

Expect the new upgrade guide to be absent. Existing prose still lists an adapter-default layer, automatic engine limit, automatic ZenRows mode, and old Firecrawl and arXiv defaults.

- [ ] **Step 3: Make the smallest change that satisfies the test**

Put the new section after the v8 migration table and before Commands. Explain manual edits in an existing table before credentials. Use a standalone TOML fragment with full dotted keys in the new section and explain how to adapt each path inside an existing provider table. Avoid duplicate headers in the edited file. Keep tests that parse the previous commands and examples scoped to their original sections, including the unique arXiv and engine snippets.

1. Explain the two layers for Web, academic and OA. Start with configured fields. Each Search entry or Fetch alias independently overrides its own copy. Absent in both means omitted upstream. Explain recursive merge, whole-array replacement, valid false/zero, supported null, required inputs, protected fields and privacy. Retain separate LLM and Agent rules, OA configuration-only, validation before reuse, same URL/focus sharing and no forced refresh.
2. Distinguish an existing file with omissions, an existing file with explicit sample choices and a fresh template. Show all old values from the table above including Baidu's complete array, both Valyu namespaces, Firecrawl `parsers=[]`, arXiv sorting, Context.dev nesting and CORE offset zero. For open-webSearch, show engines-only, `extra_body.search.limit = 50` and a per-entry 7. Show both `extra_body.search.mode = "auto"` and `extra_body.fetch.mode = "auto"` for ZenRows and exclude manual flags. Show the two explicit Parallel policies and turbo separately from adapter defaults.
3. Correct the provider chapters and price caveats, including LangSearch count, Nimble depth, Parallel omissions, PDF parsing and OCR, ZenRows output versus access mode, academic result size and OA calls. Mark intentional arXiv pins as historical choices. Show the disabled Unpaywall contact reference. Align the opt-in open-webSearch check with the actual two-engine input. Link the dated evidence. Distinguish local limits, supplier charging and costs on fallback.
4. Keep the `### Provider options migration` anchor and its 11 v8 mappings, label historical omission behavior by version, and preserve v9's unified-search instructions. Keep all earlier changelog sections and release links. Add a concise breaking entry under `## [Unreleased]` linking `README.md#migrating-provider-request-options`. Tell users to review pins, run `asg doctor` and restart matching daemon and clients. Never auto-edit the installed file.
5. Add a current migration link alongside the site's v8/v9 history. Retain the valid Parallel command, tag references and installation contract. Audit CLI/MCP descriptions and free MCP docs. Edit only inaccurate text. The existing `include_others` default invocation remains legitimate. Keep flags, schema, selection and SDK behavior unchanged.

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests/docs tests/cli/test_cli.py tests/mcp/test_server.py tests/mcp/test_shared_daemon.py tests/acceptance/test_search_cost_arxiv_proxy_cli.py tests/acceptance/test_unified_search.py
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

The migration fixtures reproduce the legacy fields, the current example remains opt-in and every public surface agrees. Matching CLI, MCP and socket requests have the same native behavior. Historical links and tagged installation instructions remain valid.

- [ ] **Step 5: Refactor with the suite green**

Use one authoritative migration table and one dated evidence section. Check every heading, relative link and parsed TOML, CLI and MCP example. Remove conflicting present-tense claims without editing prior designs or historical release notes.

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests
```

## Final acceptance

Run the 22-file command from the baseline again with the new cases in those files, followed by the new migration suite and the boundary checks below. Use this table to review existing coverage while working on the corresponding tasks. Add a missing assertion to the indicated suite before changing its owner. Where an existing guard already passes, retain it and report the result.

| Boundary | Evidence required | Tests |
|---|---|---|
| Configuration and admission, Tasks 3, 9, 15, 16 | Bad TOML, a credential-level native option, missing required data, removed keys, unsupported operations or a fallback conflict fail safely. Doctor still checks directories, start stops before dispatch and cleans up, Status stays separate. | `tests/unit/test_config_provider_options.py`, `tests/doctor/test_independence.py`, `tests/doctor/test_no_network.py`, `tests/doctor/test_open_websearch_health.py`, `tests/runtime/test_runtime_resources.py`, `tests/status/test_status.py` |
| CLI and MCP, Tasks 4, 11, 15, 20 | CLI usage errors exit 2. Malformed JSON or structures exit 1 with empty stdout and safe stderr. Neither opens a socket. MCP argument failures use `INVALID_PARAMS` without contacting the daemon. Later business errors use `isError=true`. A valid call still works afterward. | `tests/cli/test_cli.py:253-294,426-543`, `tests/mcp/test_server.py:129-322`, `tests/mcp/test_stdio.py`, `tests/mcp/test_streamable_http.py`, `tests/mcp/test_shared_daemon.py` |
| Direct socket, Tasks 9, 15, 16 | Preserve `empty_query`, `invalid_url` and shutdown precedence. Bad frames, unknown targets even with empty overrides, overlapping selectors and invalid native combinations map to `bad_request`. Respect the 1 MiB UTF-8 frame bound. A following frame succeeds. Unexpected preparation defects stay sanitized, normally `protocol_error`. | `tests/unit/test_protocol_codec.py:269-394`, `tests/daemon/test_daemon_dispatch.py`, `tests/daemon/test_daemon_shutdown.py`, `tests/daemon/test_daemon_request_ids.py` |
| Planning, Tasks 3, 6, 9, 15 | Validate every entry, including defaults added by `include_others` and entries incompatible with the supplied inputs. Abort before any provider, model, admission, cache, result file, credential rotation or quota. Preserve the derived Parallel objective, TinyFish purpose, DeepSeek ori_question and branch inputs with their v9 bounds. | `tests/providers/test_search_input_matrix.py`, `tests/providers/test_search_inputs.py`, `tests/unit/test_search_request_selectors.py`, `tests/orchestrators/test_search_plan.py:288-445`, `tests/orchestrators/test_provider_options.py` |
| Search outcomes, Tasks 6–12 | No runnable calls → `no_search_providers`. A completed empty batch is successful. Preserve sibling results, deterministic order, deduplication, body admission, normalized DOI enrichment and one typed result publication. All failed → `all_providers_failed` without a file. A later writer failure preserves existing admission semantics and publishes no partial file. | `tests/orchestrators/test_unified_search.py:174-249,649-755`, `tests/unit/test_result_writer.py`, `tests/acceptance/test_unified_search.py`, `tests/academic/test_cached_oa_resolver.py`, `tests/academic/test_oa_enrichment.py` |
| Fetch, Tasks 8, 14, 15 | Validate before ready, terminal and in-flight reuse. A valid follower cannot change the leader. No provider on a miss → `no_url_fetch_providers`. Execution-only exhaustion → retryable `all_providers_failed`. A semantic rejection with no success retains the successful unavailable result. Judge failure stops Web fallback. Keep cleaning, safety, focus recovery and shared cancellation. | `tests/orchestrators/test_url_fetch_singleflight.py`, `tests/orchestrators/test_url_fetch_admission.py`, `tests/orchestrators/test_url_fetch_flow.py`, `tests/scheduler/test_fetch_outcomes.py`, `tests/acceptance/test_zenrows_decodo.py:870-1005` |
| Attempts and privacy, Tasks 1, 4, 8, 12, 15, 16 | Bound retry and credential fallback work independently. Check physical permits, regenerated authentication, one decode per response and no replay on cancellation or disconnection. Sanitization includes exception context and earlier events. Diagnostic faults never change the business outcome. | `tests/providers/test_http_executor.py`, `tests/providers/test_provider_response_decoding.py`, `tests/runtime/test_pooled_providers.py`, `tests/observability/test_provider_option_privacy.py`, `tests/acceptance/test_provider_options.py`, `tests/mcp/test_shared_daemon.py:1186-1338` |

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests/runtime/test_provider_defaults.py tests/providers/test_provider_options.py tests/providers/academic/test_unpaywall.py
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q tests/cli tests/mcp tests/daemon tests/doctor tests/status tests/academic tests/scheduler tests/orchestrators tests/observability tests/docs
uv run --locked --extra mcp ruff format --check src tests scripts
uv run --locked --extra mcp ruff check .
uv run --locked --extra mcp mypy src tests scripts
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -v
uv run --locked --group docs --extra mcp python scripts/build_docs.py
uv build
```

Expect zero command failures. Confirm the 60 Search/Fetch cases × five original probes, OA coverage, all 37 paths, both branch pairs and both You.com transports. All new and unchanged offline suites must pass, including LLM and Agent workflows. Report expected opt-in skips separately. Check `site/index.html` and `site/api/agent_search_gateway.html`, rendered version, working migration anchors, sdist and wheel. Use the worktree's disposable build outputs only. `scripts/build_docs.py` replaces `site/`.

Check the newly built wheel with and without MCP in separate temporary tool directories as in `.github/workflows/ci.yml:128-151`. This recipe expects a single wheel from this build in `dist/`. If older files exist, point it at the exact new wheel without removing other builds.

```bash
WEB_SEARCH_RUN_INTEGRATION=0 python3 - <<'PY'
from pathlib import Path
from subprocess import run
from tempfile import TemporaryDirectory
import os

wheel, = Path("dist").glob("*.whl")
for mode in ("base", "mcp"):
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        tools = root / "tools"
        bins = root / "bin"
        env = dict(os.environ, UV_TOOL_DIR=str(tools), UV_TOOL_BIN_DIR=str(bins))
        requirement = str(wheel.resolve())
        if mode == "mcp":
            requirement = "agent-search-gateway[mcp] @ " + wheel.resolve().as_uri()
        run(["uv", "tool", "install", requirement], check=True, env=env)
        run([bins / "agent-search-gateway", "--help"], check=True, env=env)
        run([bins / "agent-search-gateway", "start", "--help"], check=True, env=env)
        run([tools / "agent-search-gateway/bin/python", "tests/mcp/wheel_smoke.py",
             "--mode", mode, "--bin-dir", bins], check=True, env=env)
PY
```

Expect `base wheel smoke passed` and `mcp wheel smoke passed`. Keep the CI matrix on Ubuntu Python 3.11–3.14 and macOS Python 3.12, plus the existing quality, audit, docs, packaging and sensitive-URL checks. Identify any combinations not exercised locally. Preserve the release workflow.

Record the actual implementation revision, tools, commands, failures that demonstrated the missing behavior, counts, skips and outstanding checks. Summarize ordinary, nested, branch, conditional and URL cases separately. Include the operation review date and any unverified examples excluded. Report optional live evidence separately only if independently run. Mock sends establish what leaves the gateway. They cannot predict a vendor's future behavior, retrieval quality or charges.
