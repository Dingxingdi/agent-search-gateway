# Unified Search and Fetch Implementation Plan

**Goal:** Let one `search` request send the right input to each selected Web, academic, LLM and Agent source, collect every successful batch into one typed result and preserve the state that `fetch` can reuse.

**Architecture:** [docs/designs/architectures/20261216-unified-search.md](../architectures/20261216-unified-search.md)

**Error handling:** [docs/designs/error-handlings/20261216-unified-search.md](../error-handlings/20261216-unified-search.md)

**Testing:** [docs/designs/testings/20261216-unified-search.md](../testings/20261216-unified-search.md)

---

## Starting point and limits

Work in `design-unified-search-20261216`. The three designs are at `c1c35dbb457e2d46ed2d306940c9be60bfdc468e` on the v8.0.0 code at `6fae8bd258fe3b0691f16e299c82c1c1f4b5c553`. Paths start at the worktree root. Line numbers refer to that code. Follow the named symbols after they move.

The old name `keyword-search` describes a gateway entry point. Today `SearchOrchestrator.keyword_search` sends one stripped string to every selected Web adapter. The endpoint, request mode and output contract determine what that string means. For instance, [Linkup](https://docs.linkup.so/pages/documentation/endpoints/search/best-practices.md) changes retrieval behavior with depth. [Brave](https://api-dashboard.search.brave.com/documentation) offers Web Search, LLM Context and Answers separately. Keep the existing Web endpoint and raw result contract in both cases. Distinguish a provider's input recommendation, gateway fallback and model-generated output throughout the change.

This is one breaking migration. Keep all current services, native transports, independent provider pools, management commands, both CLI executables and the daemon. Keep every surviving assertion in [architecture Section 3.6](../architectures/20261216-unified-search.md#36-preservation-of-shipped-behavior). Leave [#57](https://github.com/Dingxingdi/agent-search-gateway/issues/57) and [#148](https://github.com/Dingxingdi/agent-search-gateway/issues/148) open. Exclude new providers, answer APIs, model discovery, query rewriting or translation, additional extraction, cross-namespace quota sharing, persistent caches, refresh, TTLs, URL variants, ranking, result caps and early return. Leave historical designs, release versions and deployment settings alone.

## File map and sequence

| Tasks | Location and responsibility |
|---|---|
| 1–3 | `src/agent_search_gateway/models.py` and new `src/agent_search_gateway/search_request.py` own the four fields. New `src/agent_search_gateway/orchestrators/search_plan.py` resolves ordered names and positions without I/O. |
| 4–10 | New `src/agent_search_gateway/providers/search_inputs.py` holds pure shared choices. Registrations, local adapter policies, `provider_options.py` and `providers/pooled.py` bind one request and validate members. New `tests/support/search_input_cases.py` independently describes the wire cases. |
| 11–14 | `config.py` parses alias defaults. `providers/llm/options.py`, `llm/stages.py`, `providers/llm/common.py` and the Agent harness keep invocation settings and diagnostics private. The planner prepares every call before scheduling. |
| 15–19 | `request_ids.py` and `result_writer.py` publish once. `orchestrators/search.py` coordinates staged results, cancellation and admission. `orchestrators/paper.py` retains the one academic finalizer. `runtime.py` assembles their existing resources. |
| 20–25 | `protocol.py`, `daemon.py`, `cli.py`, `mcp/adapter.py` and `mcp/server.py` switch together with the new configuration, fixtures and tests. Remove the superseded public and model-paper paths after their replacements are covered. |
| 26–31 | Exercise Fetch invariants, all four families, extension and privacy. Migrate user docs, live drivers and installed-wheel checks. |

Keep new code behind internal seams until the clients, daemon and configuration can switch together. Tasks 20–25 form a single mergeable change. Move each affected fixture and its callers in the same edit as their contract. Never route a new request through an old command, publish both protocols, accept an obsolete field as an unrestricted request or silently select the first legacy default. If a dependent test needs a later migration step, bring that specific edit forward. Steps 4 and 5 of each coupled task close only once dependent clients have switched and the full suite is green. Do not leave a broken suite between commits.

## Worktree checks and test discipline

Run in the existing worktree before implementation. Use the LocalHost change summary to check for concurrent edits. Record the actual revision, Python version, test counts, skips and any baseline failures. The 7,153 selected v8 cases in the design are historical context only.

```bash
git branch --show-current
git rev-parse HEAD
git merge-base --is-ancestor c1c35dbb457e2d46ed2d306940c9be60bfdc468e HEAD
uv sync --locked --all-groups --extra mcp
export WEB_SEARCH_RUN_INTEGRATION=0
uv run --extra mcp python --version
uv run --extra mcp pytest -q
```

Expect the named branch, the spec in its ancestry, a locked worktree-local environment and a passing offline suite. Repeat the environment setting in fresh shells. Do not change the installed gateway, real configuration or running daemon. Use temporary homes, stub secrets, Unix sockets, loopback MCP, HTTPX MockTransport and the existing local fake executable. Make any unexpected provider I/O fail the test.

Each task starts with one named example. Repeat its five steps for each remaining behavior and each new matrix row separately. Run one parameter ID at a time while developing. Use a real boundary, or assert the missing callable on its existing module inside the test before using it. A collection error, typo or broken fixture proves nothing. If a baseline assertion already passes, keep it green. Exercise the new behavior through the closest changed boundary. Record any non-green full run and fix the cause before closing a task. Each Step 5 repeats the full suite, which includes the named test. Keep a failing assertion inside the test body for a new interface. For instance, first check for the new type on the existing models module, then construct it and assert the normalization result in that same test.

Track the original test and assertion, its replacement, or the specific approved reason to retire it in review notes. Compare equivalent single-term or qualified calls on both sides of the migration. Record actual outgoing fields, admitted URLs and body pairs, paper metadata, exact ordered rows, logical invocations, branches, physical attempts, quota charges, OA lookups and Fetch stages separately. Use handwritten expectations and deep snapshots at call entry. Keep barriers and clocks in test support. Timeouts only guard against hangs.

## Contracts shared by the tasks

These are proposed internal names in the style of the existing frozen dataclasses. Keep the base package free of MCP imports. Below, K means the joined keyword expression and Q means the trimmed question.

| Contract | Meaning |
|---|---|
| `SearchEntry(model, extra_body)` | `model` is an optional string. `extra_body` is an optional `NativeOptions`. An absent field is represented internally by `None`. Reject explicit null wrappers. An empty native object remains present. |
| `SearchRequest(keywords, question, providers, include_others)` | Optional tuple of strings, optional string, optional mapping from exact selector to tuple of `SearchEntry`, optional strict boolean. Preserve absent fields across the socket. Only apply the false default during selection. |
| `parse_search_request(fields) -> SearchRequest` | Shared, pure validation of the named business fields. Translate input failures at each boundary. Keep `URLFetchRequest`, `ShutdownRequest`, `SuccessResponse` and `ErrorResponse`. |
| `SearchKey` and `Selected` | A key is a pair of family and configured alias. A selection carries the key, original zero-based array index and one entry. An implicit call uses index 0. |
| `SearchInputs(terms, question)` | Two optional strings. Join the trimmed terms once. Both missing is already an input error. |
| `BoundSearch(query, options)` | String and optional `PreparedOptions`. A missing binding means input incompatibility. A simple provider without a policy can accept a plain query only. |
| `PreparedOptions` | Retain `values` and `private`. Carry any immutable secondary text or per-branch choices separately from user-editable native values. Keep all text and nested options out of repr. |
| `prepare_calls` | Synchronous. Use ordered provider references, configured invocations and protocol pairs. Return a tuple of typed `WebCall`, `AcademicCall`, `LLMCall` or `AgentCall`. Each carries key and ordinal. Native calls carry the existing provider plus a binding. Model calls carry a fresh invocation plus the question. |
| `SearchOrchestrator.search(request: SearchRequest, *, request_id: str) -> str` | Async. Validate, prepare, await every scheduled call, reduce in order and return the absolute path. Keep the internal `FetchOrchestrator.url_fetch` method. |
| `WebBatch` and `PaperBatch` | A successful batch owns a tuple of staged Web hits or a tuple of `PaperSearchHit`. Empty tuples count. Wrap provider failures separately. Shared defects and owner cancellation propagate. |
| `ResultWriter.write_mixed_results(web_records, paper_records, *, request_id) -> Path` | Final signature. The one output kind is `search`. The existing typed serializers own both row shapes. |

Keep registration order for capability discovery and TOML declaration order for enabled calls within a family. Never key a call, an option snapshot or an outcome by bare alias alone. A frozen wrapper still needs deep copies at mutable boundaries.

### Task 1: Normalize one information need without changing its syntax

**Files:**

- Create: `src/agent_search_gateway/search_request.py`, `tests/unit/test_search_request.py`
- Modify: `src/agent_search_gateway/models.py:109-164`
- Test: `tests/unit/test_search_request.py`
- Read: `src/agent_search_gateway/provider_options.py:59-143`, `tests/unit/test_search_request_selectors.py`

- [ ] **Step 1: Write the failing test**

Add `test_preserves_literal_keyword_elements_and_question`. Pass `["  \"graph  sampling\"  ", "site:example.org", "-ads"]` and `"  How does A+B work?  "` to the gateway request parser. Assert tuple order, literal quotes, the double space and the trimmed question. Check the original input remains untouched.

- [ ] **Step 2: Run the test to verify it fails**

```bash
uv run --extra mcp pytest -q tests/unit/test_search_request.py::test_preserves_literal_keyword_elements_and_question
```

Expected failure — the request model only has separate query and prompt variants and no common parser can represent both.

- [ ] **Step 3: Implement the smallest change**

```text
parse_search_request(fields)
    allow only keywords, question, providers, include_others
    validate each supplied input, including Unicode encodability
    trim only the outside of each term and question
    reject non-list keywords, empty list, non-strings, null or blank supplied text
    if neither input is present raise InputFailure(EMPTY_QUERY, fixed message)
    return SearchRequest with normalized tuple and question
```

Repeat with one quoted expression, Unicode, operators, leading dash, K alone, Q alone and a malformed second input. Reject unsupported fields even when a usable input exists. Preserve a deliberate single keyword string as one element of the list. Keep request data out of exception chains. Retain the old types until callers move.

- [ ] **Step 4: Verify the target and full suite**

```bash
uv run --extra mcp pytest -q tests/unit/test_search_request.py::test_preserves_literal_keyword_elements_and_question
uv run --extra mcp pytest -q tests/unit/test_search_request.py tests/unit/test_provider_options.py
uv run --extra mcp pytest -q
```

Expect the named behavior, its related cases and the offline suite to pass.

- [ ] **Step 5: Refactor while green**

Keep parsing independent of provider settings and transport dependencies. Re-run `uv run --extra mcp pytest -q` and expect all offline tests to pass.

### Task 2: Validate arrays and preserve omission at every wrapper

**Files:**

- Modify: `src/agent_search_gateway/models.py:109-164`, `src/agent_search_gateway/search_request.py`
- Test: `tests/unit/test_search_request.py`, `tests/unit/test_provider_options.py`
- Read: `src/agent_search_gateway/provider_options.py:103-174`

- [ ] **Step 1: Write the failing test**

Add `test_repeated_entries_preserve_absence_and_native_depth`. Decode `{"llm:main":[{},{"extra_body":{}},{"model":"x"},{"model":"x"}]}` through `strict_json_loads` and pass it as `providers` with Q and explicit `include_others=false`. Expect four distinct entries, a difference between omitted and empty options, and a present false flag.

- [ ] **Step 2: Run the test to verify it fails**

```bash
uv run --extra mcp pytest -q tests/unit/test_search_request.py::test_repeated_entries_preserve_absence_and_native_depth
```

Expected failure — the flat v8 map has no ordered per-call wrapper or durable field-presence information.

- [ ] **Step 3: Implement the smallest change**

```text
when present, require providers to be a nonempty object
    keep each nonblank UTF-8 selector exactly as received
    require a nonempty list of objects allowing only model and extra_body
    require a supplied model to be a nonblank encodable string
    validate_native independently at each supplied extra_body root
    store owned SearchEntry objects, preserving duplicates and object presence
require type(include_others) is bool when supplied
map malformed structure or OptionError to a fixed BAD_REQUEST
```

Exercise empty wrappers, arrays in the wrong place, explicit nulls, blank keys, incompatible element types, scalar coercion, nested duplicate keys including escaped spellings, nonfinite numbers, invalid Unicode and native depth 32/33. Test accepted native nulls inside objects separately. Mutate source and sibling lists after parsing. Keep family permissions for daemon resolution. Fetch still uses its existing options map.

- [ ] **Step 4: Verify the target and full suite**

```bash
uv run --extra mcp pytest -q tests/unit/test_search_request.py::test_repeated_entries_preserve_absence_and_native_depth
uv run --extra mcp pytest -q tests/unit/test_search_request.py tests/unit/test_provider_options.py
uv run --extra mcp pytest -q
```

Expect the named behavior, its related cases and the offline suite to pass.

- [ ] **Step 5: Refactor while green**

Reuse the raw JSON decoder and native copier. Avoid applying their depth limit to the request wrapper. Re-run `uv run --extra mcp pytest -q` and expect all offline tests to pass.

### Task 3: Resolve every selector before adding defaults

**Files:**

- Create: `src/agent_search_gateway/orchestrators/search_plan.py`, `tests/orchestrators/test_search_plan.py`
- Modify: `src/agent_search_gateway/errors.py:7-21`
- Test: `tests/orchestrators/test_search_plan.py`, `tests/unit/test_errors.py`
- Read: `src/agent_search_gateway/orchestrators/search.py:200-279`, `tests/runtime/test_request_filtering.py`

- [ ] **Step 1: Write the failing test**

Add `test_bare_alias_expands_in_config_order_before_include_others`. Build an ordered inventory with Web first, Web Valyu, academic Valyu and LLM main. Supply two empty entries under bare `valyu` and set `include_others=true`. Expect first[0], Web Valyu[0,1], academic Valyu[0,1], main[0]. Reverse the JSON key order in a second explicit selection.

- [ ] **Step 2: Run the test to verify it fails**

```bash
uv run --extra mcp pytest -q tests/orchestrators/test_search_plan.py::test_bare_alias_expands_in_config_order_before_include_others
```

Expected failure — family-specific selectors can find at most one namespace and cannot preserve distinct ordinals.

- [ ] **Step 3: Implement the smallest change**

```text
resolve_selection(ordered_keys, request)
    for each supplied selector
        partition once on ":" if its first segment is a recognized namespace
        match exact alias in that family, otherwise match the entire bare name
        reject empty remainder, no enabled match or any previously claimed key
        associate the array with every matched key
    walk enabled keys in web, academic, llm, agent order
        emit each named entry in array order
        for an unnamed key emit [{}] only if providers absent or include_others true
    return the ordered selections before input compatibility checks
```

Check unknown, wrong-case, disabled, Fetch-only and OA names, both overlap orders with both flag values, disjoint qualified arrays, a disabled Valyu peer, repeated equal entries, aliases containing colons and `llm:web:main` for an alias literally named `web:main`. An unrecognized prefix remains part of a bare alias. Preserve no-map behavior with either flag. Introduce `ErrorCode.NO_SEARCH_PROVIDERS` serialized as `no_search_providers` for the later empty-plan decision. Keep Fetch codes unchanged.

- [ ] **Step 4: Verify the target and full suite**

```bash
uv run --extra mcp pytest -q tests/orchestrators/test_search_plan.py::test_bare_alias_expands_in_config_order_before_include_others
uv run --extra mcp pytest -q tests/orchestrators/test_search_plan.py tests/unit/test_errors.py
uv run --extra mcp pytest -q
```

Expect the named behavior, its related cases and the offline suite to pass.

- [ ] **Step 5: Refactor while green**

Use the same ordered key inventory for selection and preparation. Keep matches out of error messages. Re-run `uv run --extra mcp pytest -q` and expect all offline tests to pass.

### Task 4: Bind a query on the existing pooled provider

**Files:**

- Create: `src/agent_search_gateway/providers/search_inputs.py`, `tests/providers/test_search_inputs.py`
- Modify: `src/agent_search_gateway/providers/registry.py:16-33`, `src/agent_search_gateway/providers/academic/registry.py:15-27`, `src/agent_search_gateway/providers/pooled.py:39-105`, `src/agent_search_gateway/provider_options.py:32-38`, `src/agent_search_gateway/runtime.py:520-578`
- Test: `tests/providers/test_search_inputs.py`, `tests/runtime/test_provider_options.py`, `tests/runtime/test_pooled_providers.py`
- Read: `src/agent_search_gateway/providers/contracts.py:60-111`, `src/agent_search_gateway/config.py:316-350`

- [ ] **Step 1: Write the failing test**

Add `test_registration_binds_effective_settings_once_without_reserving`. Use a test Web registration with nested defaults, an override and two members. Have its pure binder choose Q using the effective setting. Prepare, then fail the first member and let the second succeed. Assert one binding, no member activity during planning, the same query twice and distinct intact copies.

- [ ] **Step 2: Run the test to verify it fails**

```bash
uv run --extra mcp pytest -q tests/providers/test_search_inputs.py::test_registration_binds_effective_settings_once_without_reserving
```

Expected failure — the pooled facade currently accepts a target selected elsewhere and never consults a registration about input.

- [ ] **Step 3: Implement the smallest change**

```text
add a pure bind_search function to WebProviderRegistration and AcademicProviderRegistration
    arguments are SearchInputs, prepared options and the bound search policy
    return BoundSearch or None
pass the function to each existing facade during Runtime assembly
prepare_search(inputs, entry) on a facade
    validate the allowed wrapper, then prepare_options("search", entry.extra_body or {})
    run the registration binder exactly once
    if eligible, check target-dependent constraints on the bound snapshot via validate_members
    return the binding without reserving a credential
when options are present call provider.search(binding.query, effective_options=binding.options)
otherwise call provider.search(binding.query) exactly once
```

Define reusable prefer-question, prefer-terms and require-terms functions. Flexible and question-first share the same code but retain distinct recorded evidence. Make the ordinary choice prefer-question. For providers with no option policy, reject supplied native options and use an ordinary single-string call for an omitted override. Keep the explicit v8 call path for plain test providers. Add non-repr `goal: str | None` and immutable `branch_queries: tuple[tuple[str, str], ...]` to `PreparedOptions` with neutral defaults. Only a binder sets them. Keep provider_options independent of the request models. Define the binding types in providers/search_inputs.py and pass them through the two registration types. Keep them out of `values` and generic serialization. Carry endpoint query **names** only, never credentials. Preserve Fetch and OA methods and the separate transport checks.

- [ ] **Step 4: Verify the target and full suite**

```bash
uv run --extra mcp pytest -q tests/providers/test_search_inputs.py::test_registration_binds_effective_settings_once_without_reserving
uv run --extra mcp pytest -q tests/providers/test_search_inputs.py tests/runtime/test_provider_options.py tests/runtime/test_pooled_providers.py
uv run --extra mcp pytest -q
```

Expect the named behavior, its related cases and the offline suite to pass.

- [ ] **Step 5: Refactor while green**

Separate static option preparation from validation of the final target. Share the latter with existing v8 validation where appropriate. Never catch TypeError to retry a different calling convention. Re-run `uv run --extra mcp pytest -q` and expect all offline tests to pass.

### Task 5: Make Linkup depth required for enabled Search and bind it per entry

**Files:**

- Modify: `src/agent_search_gateway/providers/web/linkup.py:42-85`, `src/agent_search_gateway/providers/defaults.py:71-80`, `src/agent_search_gateway/config.py:276-312`, `src/agent_search_gateway/config.py:353-399`, `config.example.toml:61-69`, `tests/support/provider_option_cases.py:867-890`
- Test: `tests/unit/test_config_web_providers.py`, `tests/providers/web/test_linkup.py`, `tests/providers/test_search_inputs.py`, `tests/providers/test_provider_options.py`, `tests/providers/test_provider_response_decoding.py`, `tests/providers/web/test_search_result_tolerance.py`, `tests/runtime/test_runtime_assembly.py`, `tests/doctor/test_config.py`
- Docs: `docs/designs/architectures/20261216-unified-search.md`

- [ ] **Step 1: Write the failing test**

Add `test_enabled_linkup_requires_explicit_search_depth`. Resolve otherwise valid enabled Linkup credentials without `extra_body.search.depth`. Expect `config_error` naming `web_providers.linkup.extra_body.search.depth`. Repeat with a Fetch-only registration and expect success.

- [ ] **Step 2: Run the test to verify it fails**

```bash
uv run --extra mcp pytest -q tests/unit/test_config_web_providers.py::test_enabled_linkup_requires_explicit_search_depth
```

Expected failure — the current policy supplies standard implicitly and the config resolver returns early if extra_body is absent.

- [ ] **Step 3: Implement the smallest change**

```text
move depth = "standard" from Linkup's native defaults into the example search table
declare the required setting and allowed values beside Linkup's policy
check missing required defaults for enabled Search even with no extra_body table
reject a supplied invalid depth during policy validation
bind flash or fast to terms only
bind standard or deep to question then terms
compose q and fixed outputType=searchResults at the adapter
```

Use an adapter-owned required-default check called generically for enabled registrations. Do not require Search defaults merely because Fetch is active, including when endpoint keys exist. Check the [POST schema](https://docs.linkup.so/pages/documentation/endpoints/search/reference.md). In fixtures, supply standard explicitly to direct adapter and pooled calls that used the implicit value. Preserve the wire baseline and the protected-field, malformed-item, lazy decoding and private-option assertions. Exercise Q with fast then deep, both inputs in reverse completion order, flash/standard, invalid depth on a skipped entry and forbidden `outputType`. No request can repair a missing configured default.

- [ ] **Step 4: Verify the target and full suite**

```bash
uv run --extra mcp pytest -q tests/unit/test_config_web_providers.py::test_enabled_linkup_requires_explicit_search_depth
uv run --extra mcp pytest -q tests/unit/test_config_web_providers.py tests/providers/web/test_linkup.py tests/providers/test_provider_options.py tests/providers/test_provider_response_decoding.py tests/providers/web/test_search_result_tolerance.py tests/runtime/test_runtime_assembly.py
uv run --extra mcp pytest -q
```

Expect the named behavior, its related cases and the offline suite to pass.

- [ ] **Step 5: Refactor while green**

Keep the depth enum and the mode rule local to Linkup. Use one shared valid setup for the existing Linkup test probes. Re-run `uv run --extra mcp pytest -q` and expect all offline tests to pass.

### Task 6: Require one literal expression for Parallel and arXiv

**Files:**

- Modify: `src/agent_search_gateway/providers/defaults.py:105-114`, `src/agent_search_gateway/providers/web/parallel.py:54-105`, `src/agent_search_gateway/providers/web/parallel.py:135-147`, `src/agent_search_gateway/providers/academic/defaults.py:21-31`
- Test: `tests/providers/test_search_inputs.py`, `tests/providers/web/test_parallel.py`, `tests/providers/academic/test_arxiv.py`, `tests/providers/test_provider_options.py`
- Read: `src/agent_search_gateway/providers/academic/arxiv.py:45-82`, `src/agent_search_gateway/providers/academic/arxiv.py:172-210`

- [ ] **Step 1: Write the failing test**

Add `test_parallel_uses_one_expression_and_distinct_objective`. Use terms `["graph", "sampling"]` with Q on the registered Parallel adapter. Inspect the actual JSON sent to `/v1/search`. Expect `search_queries=["graph sampling"]`, one derived `objective` equal to Q and one HTTP attempt.

- [ ] **Step 2: Run the test to verify it fails**

```bash
uv run --extra mcp pytest -q tests/providers/test_search_inputs.py::test_parallel_uses_one_expression_and_distinct_objective
```

Expected failure — v8 only passes the primary string and has no place for a distinct question.

- [ ] **Step 3: Implement the smallest change**

```text
when terms absent return no binding
for Parallel bind one expression, keeping mode and advanced_settings checks
    derive a goal only when question differs and objective has no explicit value
    put the allowed goal in the core JSON alongside search_queries
for arXiv send the expression unchanged to its existing compiler
    validate encoded parameters through the provider's own _search_params path
```

Use [Parallel v1 guidance](https://docs.parallel.ai/search/best-practices.md) over generic objective-only examples. Test 5,000 and 5,001 characters on a derived objective. Respect presence in the configured or overridden native object, including a permitted explicit null. Keep primary and explicit values intact. Exercise Q alone, identical text, operators, quoted phrases, empty quoted groups, configured arXiv fields, OR within a term, AND between groups and an unrepresentable literal. Preserve that compiler failure as an invocation error. The terms-only arXiv rule is a gateway choice. No second query or broader retry.

- [ ] **Step 4: Verify the target and full suite**

```bash
uv run --extra mcp pytest -q tests/providers/test_search_inputs.py::test_parallel_uses_one_expression_and_distinct_objective
uv run --extra mcp pytest -q tests/providers/test_search_inputs.py tests/providers/web/test_parallel.py tests/providers/academic/test_arxiv.py
uv run --extra mcp pytest -q
```

Expect the named behavior, its related cases and the offline suite to pass.

- [ ] **Step 5: Refactor while green**

Share only the terms requirement and distinct-goal predicate. Keep compilation and native field names in their adapters. Re-run `uv run --extra mcp pytest -q` and expect all offline tests to pass.

### Task 7: Keep derived context separate from caller options and encoded budgets

**Files:**

- Modify: `src/agent_search_gateway/providers/web/tinyfish.py:46-109`, `src/agent_search_gateway/providers/web/deepseek.py:118-164`, `src/agent_search_gateway/providers/defaults.py:95-104`, `src/agent_search_gateway/providers/defaults.py:321-329`, `src/agent_search_gateway/providers/pooled.py:61-89`, `src/agent_search_gateway/providers/search_inputs.py`
- Test: `tests/providers/test_search_inputs.py`, `tests/providers/web/test_tinyfish.py`, `tests/providers/web/test_deepseek.py`, `tests/providers/test_provider_options.py`, `tests/runtime/test_provider_options.py`
- Read: `src/agent_search_gateway/provider_options.py:144-156`, `src/agent_search_gateway/config.py:316-334`

- [ ] **Step 1: Write the failing test**

Add `test_tinyfish_omits_only_the_derived_purpose_that_overflows_one_member`. Prepare K and Q against two valid TinyFish member endpoints with different static query lengths. Choose the second so the final encoded size with the derived purpose is 65,537 bytes and the primary request fits. Assert one common binding without the derived field, even after credential fallback.

- [ ] **Step 2: Run the test to verify it fails**

```bash
uv run --extra mcp pytest -q tests/providers/test_search_inputs.py::test_tinyfish_omits_only_the_derived_purpose_that_overflows_one_member
```

Expected failure — there is no per-entry secondary field or all-member decision about a derived addition.

- [ ] **Step 3: Implement the smallest change**

```text
choose terms then question as primary for TinyFish and DeepSeek
derive only if both exist and differ
    TinyFish uses purpose only if absent from native and bound endpoint fields
    DeepSeek uses an internal ori_question, forbidden through extra_body
check native length before adding a derived value, never slice the string
validate the primary request and then the augmented form on eligible members
    only a size overflow attributable solely to the derived value may remove it
    use the same final snapshot for preflight, send, retry and fallback
let each adapter compose its core fields separately from approved native fields
```

Check [TinyFish purpose](https://docs.tinyfish.ai/tinysearch/api/search) at 2,000/2,001 characters and [DeepSeek ori_question](https://api-docs.deepseek.com/zh-cn/guides/search/) at 128/129. Test a user-supplied purpose, configured goal, identical inputs, one form, percent-encoded Unicode and a valid primary at 65,536 bytes. Keep explicit values subject to their normal validation, including rejection of oversized encoded overrides. Never turn a generic option error into a retry without the field. Ensure derived text cannot appear in request previews or reflected provider errors. Preserve private diagnostics, separate TinyFish endpoints, DeepSeek summary fallback, returned content handling, `need_content` protection and disabled body previews.

**Compatibility note.** The current [DeepSeek English reference](https://api-docs.deepseek.com/guides/search/) and Chinese reference list 1–10,000 characters for `query` and 1–128 for `ori_question`. The v8 adapter and architecture Section 3.3 deliberately keep the gateway's primary limit at 128 for this migration. Check 128 success and 129 invocation failure before HTTP with a successful sibling. Do not label the local limit as a current upstream restriction.

- [ ] **Step 4: Verify the target and full suite**

```bash
uv run --extra mcp pytest -q tests/providers/test_search_inputs.py::test_tinyfish_omits_only_the_derived_purpose_that_overflows_one_member
uv run --extra mcp pytest -q tests/providers/test_search_inputs.py tests/providers/web/test_tinyfish.py tests/providers/web/test_deepseek.py tests/runtime/test_provider_options.py
uv run --extra mcp pytest -q
```

Expect the named behavior, its related cases and the offline suite to pass.

- [ ] **Step 5: Refactor while green**

Keep one URL builder for validation and execution. Use a narrow length check to distinguish optional overflow from malformed explicit settings. Re-run `uv run --extra mcp pytest -q` and expect all offline tests to pass.

### Task 8: Preserve native branch ownership and per-attempt inputs

**Files:**

- Modify: `src/agent_search_gateway/providers/web/zhihu.py:101-196`, `src/agent_search_gateway/providers/defaults.py:215-221`, `src/agent_search_gateway/providers/defaults.py:266-272`
- Test: `tests/providers/test_search_inputs.py`, `tests/providers/web/test_zhihu.py`, `tests/providers/web/test_baiduqianfan.py`, `tests/providers/test_provider_options.py`
- Read: `src/agent_search_gateway/providers/web/baiduqianfan.py:101-164`, `src/agent_search_gateway/providers/web/baiduqianfan.py:213-270`

- [ ] **Step 1: Write the failing test**

Add `test_zhihu_preflights_the_two_queries_it_actually_sends`. Use distinct K and Q, disjoint native branch settings and a retried site call. Inspect decoded `Query` on each attempt. Expect K for `zhihu_search` and Q for `global_search`, a fresh timestamp per relevant attempt and one logical result in site/global order.

- [ ] **Step 2: Run the test to verify it fails**

```bash
uv run --extra mcp pytest -q tests/providers/test_search_inputs.py::test_zhihu_preflights_the_two_queries_it_actually_sends
```

Expected failure — both validation and sending currently use the same target for both Zhihu branches.

- [ ] **Step 3: Implement the smallest change**

```text
Zhihu binds site = terms or question, global = question or terms
    keep branch strings on the immutable binding
    use the same lookup in validate_query and search before constructing branch options
    retain per-branch URLs, timestamp callbacks, concurrency and merge order
Baidu Qianfan binds question or terms for both existing branches
    keep Web messages[0].content and Agentic query under the adapter
```

Check K alone, Q alone, both, asymmetric encoded limits, both completion orders, empty success, one failure, both failures and cancellation while both are live. Verify independent branch options and response parsing including cards and multimodal resources. A branch is never a second selected provider. Keep the Baidu adapter unchanged where its one query already covers both fields. Preserve cancel-and-drain on repeated cancellation.

- [ ] **Step 4: Verify the target and full suite**

```bash
uv run --extra mcp pytest -q tests/providers/test_search_inputs.py::test_zhihu_preflights_the_two_queries_it_actually_sends
uv run --extra mcp pytest -q tests/providers/test_search_inputs.py tests/providers/web/test_zhihu.py tests/providers/web/test_baiduqianfan.py
uv run --extra mcp pytest -q
```

Expect the named behavior, its related cases and the offline suite to pass.

- [ ] **Step 5: Refactor while green**

Keep branch names, request signatures, validators and retry-time timestamps inside their own adapters. Re-run `uv run --extra mcp pytest -q` and expect all offline tests to pass.

## Independent request matrix for Tasks 9–10

Use [architecture Section 3.3 and its official links](../architectures/20261216-unified-search.md#33-provider-owned-input-selection) for the rationale. Use [testing Section 3](../testings/20261216-unified-search.md#3-what-each-provider-receives) for the oracle. In the test data, write literal expected values for K alone, Q alone and both. For example use K = `graph sampling` and Q = `Which studies compare graphs?`. A dash means zero reservations and zero sends. The table describes primary inputs. Add the precise secondary assertions from Tasks 6–7.

| Namespace and registration | K only | Q only | Both | What to inspect |
|---|---|---|---|---|
| Web · `tavily`, `firecrawl`, `anysearch`, `scrapegraphai`, `open_websearch`, `nimble`, `apify` | K | Q | Q | JSON `query`, source and output constraints, existing engines and limits |
| Web · `brave`, `brightdata`, `scrape_do`, `zenrows`, `decodo`, `scrapingdog`, `scraperapi`, `serpapi` | K | Q | Q | Compare each native field, nested Google URL or plugin input with its operation case. Preserve the parser and response mode |
| Web · `yuanbao`, `doubao` | K | Q | Q | `Query` on SearchPro and Web Search, existing page and `SearchType` behavior |
| Web · `exa`, `youcom`, `keenable`, `langsearch`, `context_dev` | K | Q | Q | Documented question preference. Preserve highlights, explicit objectives, snippets, REST/MCP and input bounds |
| Web · `tinyfish`, `valyu`, `deepseek` | K | Q | K | `query`, optional secondary field where applicable, Web-only Valyu sources |
| Web · `parallel` | K | — | K | One-element `search_queries` plus permitted goal |
| Web · `linkup` | K | — for flash/fast, Q otherwise | K for flash/fast, Q otherwise | Effective depth, `q` and fixed `outputType` |
| Web · `zhihu` | K/K | Q/Q | K/Q | Site then global, distinct branch options |
| Web · `baiduqianfan` | K/K | Q/Q | Q/Q | Web then Agentic, one provider invocation |
| Academic · `arxiv` | K | — | K | Existing compiled `search_query` |
| Academic · `semantic_scholar`, `openalex`, `dblp`, `valyu` | K | Q | K | Relevance `query`, `search`, XML `q`, dataset `query` respectively |
| Academic · `crossref`, `core` | K | Q | Q | Free-text `query` and canonical works `q` |
| Configured LLM and Agent Search aliases | — | Q | Q | Existing Web framing and user question only |

For the flexible rows, choosing Q when both exist is the gateway convention. A string field named `query` is insufficient evidence of an upstream preference. For new registrations require the official endpoint reference, independent wire expectations and all input modes. Keep all documentation lookups out of runtime and tests.

### Task 9: Cover the Web registry on the wire

**Files:**

- Create: `tests/support/search_input_cases.py`, `tests/providers/test_search_input_matrix.py`
- Modify: `src/agent_search_gateway/providers/defaults.py:38-333`
- Test: `tests/providers/test_search_input_matrix.py`, `tests/providers/test_provider_options.py`, `tests/providers/web/test_youcom.py`, `tests/providers/web/test_valyu.py`, `tests/providers/web/test_search_result_tolerance.py`
- Read: `tests/support/provider_option_cases.py:261-1860`, `src/agent_search_gateway/providers/web/youcom.py:168-224`, `src/agent_search_gateway/providers/web/brave.py:81-99`

- [ ] **Step 1: Write the failing test**

Add `test_web_valyu_prefers_terms_with_both_inputs`. Run registered Web Valyu through its pool and HTTP executor with both forms. Assert one `/v1/search` POST, `query=K`, `search_type=web` and the existing Web hit shape.

- [ ] **Step 2: Run the test to verify it fails**

```bash
uv run --extra mcp pytest -q tests/providers/test_search_input_matrix.py::test_web_valyu_prefers_terms_with_both_inputs
```

Expected failure — the ordinary prefer-question binding would send Q to Valyu.

- [ ] **Step 3: Implement the smallest change**

```text
set the Web Valyu registration to prefer terms
use prefer-question for flexible and question-first registrations
retain the previously installed special bindings
for each independent Web case
    construct a real member using synthetic credentials and MockTransport
    bind and execute exactly once if compatible
    compare method, path, ordered query pairs or JSON, headers, mode and returned hit
    verify the unused text is absent except for allowed secondary fields
```

Run the three inputs for every Web registration. Include operators, double quotes, multiple internal spaces, Unicode, `+%&` and a leading dash. Decode each URL layer once. Preserve Google organic routing, Firecrawl Web-only discovery without scrape options, Exa and Keenable caller objectives, LangSearch snippets, Tavily identity, DeepSeek content boundaries, Apify envelopes, both Decodo forms, Yuanbao pages, Doubao limits and the existing Open WebSearch engines. Exercise You.com REST and keyless MCP with correlated JSON, SSE, wrong IDs, invalid controls and credential fallback. Keep one chosen input across transports. No unsolicited answer, summary, rewrite, scrape or Fetch.

- [ ] **Step 4: Verify the target and full suite**

```bash
uv run --extra mcp pytest -q tests/providers/test_search_input_matrix.py::test_web_valyu_prefers_terms_with_both_inputs
uv run --extra mcp pytest -q tests/providers/test_search_input_matrix.py tests/providers/test_provider_options.py tests/providers/web
uv run --extra mcp pytest -q
```

Expect the named behavior, its related cases and the offline suite to pass.

- [ ] **Step 5: Refactor while green**

Share fixture loading and request recording with existing support where useful. Never derive expected text or field values from a production binder. Re-run `uv run --extra mcp pytest -q` and expect all offline tests to pass.

### Task 10: Cover academic requests and detect missing registrations

**Files:**

- Modify: `src/agent_search_gateway/providers/academic/defaults.py:21-84`, `tests/support/search_input_cases.py`, `tests/providers/test_search_input_matrix.py`
- Test: `tests/providers/test_search_input_matrix.py`, `tests/providers/academic/test_registry_defaults.py`, `tests/providers/test_provider_options.py`, `tests/providers/test_provider_response_decoding.py`
- Read: `src/agent_search_gateway/providers/academic/openalex.py:91-117`, `src/agent_search_gateway/providers/academic/core.py:59-85`, `tests/support/provider_option_cases.py:1247-1581`

- [ ] **Step 1: Write the failing test**

Add `test_openalex_uses_literal_terms_on_the_existing_search_parameter`. With both inputs, capture the OpenAlex request and require K in `search`, the original projection and credential settings, and no semantic search or second call.

- [ ] **Step 2: Run the test to verify it fails**

```bash
uv run --extra mcp pytest -q tests/providers/test_search_input_matrix.py::test_openalex_uses_literal_terms_on_the_existing_search_parameter
```

Expected failure — a generic question-first selection would change the conjunction on this endpoint.

- [ ] **Step 3: Implement the smallest change**

```text
assign prefer-terms to Semantic Scholar, OpenAlex, DBLP and academic Valyu
keep Crossref and CORE flexible, arXiv terms-required
enumerate Web for_stage("search") and academic list_in_registration_order()
compare unique (family, alias) keys with both the input table and search subset of CASES
reject duplicate rows before collapsing to a set
exercise all three inputs and compare each returned PaperSearchHit
```

Verify relevance versus bulk operators, no hyphen rewriting, DBLP prefix/XML handling, CORE `/search/works/`, native Crossref filters, and academic Valyu `search_type=proprietary` with `included_sources=["academic"]`. Keep the two Valyu credentials, source identities and abstract rules independent. Confirm 29 + 7 registrations, 108 base combinations, four Linkup depths and separate branch/transport variants. Retain all 24 Web Fetch operation cases and exclude resolvers. Re-run tolerant malformed-item and rejected-envelope tests, status-before-decode, Bright Data precedence and one lazy JSON/XML value or failure per physical response. Each retry gets a fresh context.

- [ ] **Step 4: Verify the target and full suite**

```bash
uv run --extra mcp pytest -q tests/providers/test_search_input_matrix.py::test_openalex_uses_literal_terms_on_the_existing_search_parameter
uv run --extra mcp pytest -q tests/providers/test_search_input_matrix.py tests/providers/academic tests/providers/test_provider_options.py tests/providers/test_provider_response_decoding.py tests/providers/test_http_executor.py
uv run --extra mcp pytest -q
```

Expect the named behavior, its related cases and the offline suite to pass.

- [ ] **Step 5: Refactor while green**

Keep counts as baseline checks in tests only. Use explicit source references for any future change to a binding. Re-run `uv run --extra mcp pytest -q` and expect all offline tests to pass.

### Task 11: Read one complete Search default per configured model alias

**Files:**

- Modify: `src/agent_search_gateway/config.py:690-735`, `src/agent_search_gateway/config.py:767-784`, `src/agent_search_gateway/config.py:812-945`, `src/agent_search_gateway/config.py:957-1054`, `src/agent_search_gateway/providers/llm/options.py:10-52`
- Test: `tests/unit/test_config_llm.py`, `tests/unit/test_config_agent.py`, `tests/providers/llm/test_options.py`
- Read: `src/agent_search_gateway/config.py:1091-1127`, `src/agent_search_gateway/providers/llm/openai_chat.py:51-71`

- [ ] **Step 1: Write the failing test**

Add `test_alias_search_tables_opt_in_once_in_declaration_order`. Parse a temporary TOML with one Fetch-only alias, two searchable LLM aliases and an Agent with an empty Search table. Call the new declaration readers on actual TOML data. Expect one invocation per participating alias in declaration order and a missing Agent model represented by None.

- [ ] **Step 2: Run the test to verify it fails**

```bash
uv run --extra mcp pytest -q tests/unit/test_config_llm.py::test_alias_search_tables_opt_in_once_in_declaration_order
```

Expected failure — the resolver looks only at the two standalone provider lists.

- [ ] **Step 3: Implement the smallest change**

```text
walk llm_providers and agent_providers with their existing alias order
    for aliases with a search key, require a single table
    LLM accepts model and optional extra_body, Agent accepts optional model only
    build owned LLMInvocation and AgentInvocation defaults with the parent alias
    retain separate provider references and safe setting paths for diagnostics
validate complete defaults against their protocol pair and harness
retain ResolvedLLMConfig.search_invocations and ResolvedAgentConfig.search_invocations as tuples
```

Use small internal readers that Task 24 will connect to the existing resolvers. Reject an array of tables, null or wrong type, extra keys including a nested provider selector, missing/blank LLM model, invalid Agent model, Chat model/messages collisions, session controls on the native protocols and absent, boolean or nonpositive Anthropic `max_tokens`. Keep valid native tool declarations and the existing boundary between trusted configuration and request overrides. Cover failures even if a request could supply the missing setting. Preserve unused-alias and Fetch semantics, including a public pool or all four stage-specific pools.

- [ ] **Step 4: Verify the target and full suite**

```bash
uv run --extra mcp pytest -q tests/unit/test_config_llm.py::test_alias_search_tables_opt_in_once_in_declaration_order
uv run --extra mcp pytest -q tests/unit/test_config_llm.py tests/unit/test_config_agent.py tests/providers/llm/test_options.py
uv run --extra mcp pytest -q
```

Expect the named behavior, its related cases and the offline suite to pass.

- [ ] **Step 5: Refactor while green**

Factor alias and model checks without rerouting Fetch tables through the Search parser. Keep executable and credential settings on the connection. Re-run `uv run --extra mcp pytest -q` and expect all offline tests to pass.

### Task 12: Apply LLM model overrides before serialization and keep them private

**Files:**

- Modify: `src/agent_search_gateway/models.py:81-93`, `src/agent_search_gateway/providers/llm/options.py:55-82`, `src/agent_search_gateway/providers/llm/common.py:116-313`, `src/agent_search_gateway/llm/stages.py:119-129`, `src/agent_search_gateway/llm/stages.py:168-255`, `src/agent_search_gateway/providers/pooled.py:240-254`
- Test: `tests/providers/llm/test_options.py`, `tests/observability/test_provider_option_privacy.py`, `tests/unit/test_input_limits.py`, `tests/runtime/test_pooled_providers.py`
- Read: `src/agent_search_gateway/providers/llm/openai_chat.py`, `src/agent_search_gateway/providers/llm/openai_responses.py`, `src/agent_search_gateway/providers/llm/anthropic_messages.py`, `src/agent_search_gateway/providers/llm/gemini_interactions.py`

- [ ] **Step 1: Write the failing test**

Add `test_request_model_only_is_serialized_but_hidden_on_retry`. Choose an enabled alias and a model absent from TOML. Submit one model-only entry through the real preparation and protocol client. Capture a retryable response echoing the model, then a success. Both physical bodies must use the requested model. Inspect events, previews and causes for the marker.

- [ ] **Step 2: Run the test to verify it fails**

```bash
uv run --extra mcp pytest -q tests/providers/llm/test_options.py::test_request_model_only_is_serialized_but_hidden_on_retry
```

Expected failure — the old selector filters configured models and the current privacy flag depends only on a nonempty options override.

- [ ] **Step 3: Implement the smallest change**

```text
prepare an independent copy of the configured invocation
    replace its model when the entry supplies one and retain model_supplied by presence
    merge entry.extra_body through prepare_llm_invocation with the configured pair
    reject extra_body.model and other protocol-specific controls even if values match
preserve the request privacy marker through replace, preparation and credential fallback
use safe projected metadata before the first stage and protocol log
serialize the actual model and Web messages before reserving a member
reuse fitted bytes for the same invocation and isolate mutable member arguments
```

Repeat for OpenAI Chat and Responses, Anthropic Messages and Gemini Interactions. Verify the exact system/user boundaries, native tools, retries and rejection without a fallback model. Exercise model equal to default, private options without model, model plus options, permitted null, recursive merge, list replacement and no inherited sibling change. Keep `options_supplied` semantics and add a non-repr `model_supplied` flag. The private path covers either request marker. Retain configured-option privacy where applicable, including suppressed arbitrary keys. Keep plain Fetch protocol settings, previews and model selection independent. Verify `input_budget_unfit` before credential use and an eligible sibling still completing.

- [ ] **Step 4: Verify the target and full suite**

```bash
uv run --extra mcp pytest -q tests/providers/llm/test_options.py::test_request_model_only_is_serialized_but_hidden_on_retry
uv run --extra mcp pytest -q tests/providers/llm tests/unit/test_input_limits.py tests/observability/test_provider_option_privacy.py tests/runtime/test_pooled_providers.py
uv run --extra mcp pytest -q
```

Expect the named behavior, its related cases and the offline suite to pass.

- [ ] **Step 5: Refactor while green**

Use one safe projection for attempts, retries, completions and failures. Never redact the actual serialized model or returned application text. Re-run `uv run --extra mcp pytest -q` and expect all offline tests to pass.

### Task 13: Pass one safe Agent model argument and protect process diagnostics

**Files:**

- Modify: `src/agent_search_gateway/models.py:89-93`, `src/agent_search_gateway/llm/stages.py:145-166`, `src/agent_search_gateway/providers/agent/antigravity_cli.py:264-305`, `src/agent_search_gateway/providers/agent/antigravity_cli.py:318-515`, `src/agent_search_gateway/observability.py:348-414`
- Test: `tests/providers/agent/test_antigravity_cli.py`, `tests/providers/agent/test_antigravity_lifecycle.py`, `tests/observability/test_agent_event_logging.py`, `tests/unit/test_agent_stages.py`, `tests/orchestrators/test_agent_search_deadline.py`
- Read: `src/agent_search_gateway/providers/contracts.py:19-20`, `src/agent_search_gateway/runtime.py:608-634`, `tests/support/agent_cli.py`

- [ ] **Step 1: Write the failing test**

Add `test_private_agent_model_is_one_argument_and_never_previewed`. Run the existing fake executable with a request model marker. Inspect its captured argv and simulate a terminal error reflecting the marker. Verify exactly one `--model` value, fixed executable, Web prompt and no marker in any diagnostic or escaping failure.

- [ ] **Step 2: Run the test to verify it fails**

```bash
uv run --extra mcp pytest -q tests/providers/agent/test_antigravity_cli.py::test_private_agent_model_is_one_argument_and_never_previewed
```

Expected failure — the harness logs its model and currently projects the prompt and captured stdout without request-model provenance.

- [ ] **Step 3: Implement the smallest change**

```text
validate model as data before process launch, rejecting blank, control and flag-like Agent values
derive a fresh AgentInvocation with model_supplied by presence
    omitted override uses the configured model, or no --model for the harness default
use a task-local diagnostic context for the existing two-argument AgentTextRunner
    set before preparing prompt, reset in finally after owned cleanup
    suppress private model, prompt projector, output preview and reflected error fields
keep fixed argv and create_subprocess_exec under the original gate and deadline
```

Reject Agent `extra_body` even when empty, executable or environment overrides and unsafe model values without any process. Keep the configured executable/path validation, temporary directory, curated proxy environment, rate permit timing, quota wait, prompt bytes, timeout margin, stdout/stderr caps, exit checks and process-group cleanup. Exercise launch cancellation, active readers, double cancellation during cleanup, missing default, equal-to-default override and a later nonprivate call. A failed invocation never starts another Agent process to change models.

- [ ] **Step 4: Verify the target and full suite**

```bash
uv run --extra mcp pytest -q tests/providers/agent/test_antigravity_cli.py::test_private_agent_model_is_one_argument_and_never_previewed
uv run --extra mcp pytest -q tests/providers/agent tests/observability/test_agent_event_logging.py tests/unit/test_agent_stages.py tests/orchestrators/test_agent_search_deadline.py
uv run --extra mcp pytest -q
```

Expect the named behavior, its related cases and the offline suite to pass.

- [ ] **Step 5: Refactor while green**

Reuse the existing context management pattern. Keep process lifetime ownership inside the harness and exclude request data from task names. Re-run `uv run --extra mcp pytest -q` and expect all offline tests to pass.

### Task 14: Preflight the complete plan before spending quota

**Files:**

- Modify: `src/agent_search_gateway/orchestrators/search_plan.py`, `src/agent_search_gateway/providers/pooled.py:43-105`, `src/agent_search_gateway/providers/llm/options.py:55-82`
- Test: `tests/orchestrators/test_search_plan.py`, `tests/orchestrators/test_provider_options.py`, `tests/runtime/test_provider_options.py`, `tests/providers/test_provider_options.py`
- Read: `src/agent_search_gateway/provider_options.py:346-429`, `src/agent_search_gateway/providers/academic/arxiv.py:172-183`, `src/agent_search_gateway/providers/web/youcom.py:165-193`

- [ ] **Step 1: Write the failing test**

Add `test_invalid_last_incompatible_entry_blocks_all_cost`. Supply K, include other enabled providers and name an LLM with a final `extra_body.model`. Although the LLM lacks Q, assert `bad_request`. Compare each pool cursor, gate, reservation, attempted request, Agent launch, OA call, store and result directory with the initial snapshot.

- [ ] **Step 2: Run the test to verify it fails**

```bash
uv run --extra mcp pytest -q tests/orchestrators/test_search_plan.py::test_invalid_last_incompatible_entry_blocks_all_cost
```

Expected failure — selection alone can skip the incompatible alias or start valid siblings before the invalid override is checked.

- [ ] **Step 3: Implement the smallest change**

```text
prepare_calls(request, enabled sources and protocol pairs)
    create SearchInputs from the joined terms and question
    resolve all selections first
    for each Selected in plan order
        reject extra_body.model as a request override before any compatibility skip
        Web or academic rejects top-level model, prepares native options then binds
        LLM validates model and native body before requiring question
        Agent validates model and forbids extra_body before requiring question
        skip only a missing form, retaining the original ordinal for all others
        append a frozen typed call referring to the existing provider or invocation
    convert known option or selection errors to safe BAD_REQUEST
    allow unexpected implementation defects to propagate
    when no calls remain raise NO_SEARCH_PROVIDERS
    return the complete tuple before creating tasks
```

Move the bad override among the last item, last provider, skipped source, shared bare Valyu with a one-family-only option and a transport used only on fallback. Test depth 32/33, protected ancestors, endpoint fields, controls, credential/proxy changes, 65,536/65,537 encoded bytes including compiled and static parts. Preserve the v8 boundary for primary-only upstream input failures and the LLM serializer budget. Test no sources, a qualified miss, Q-only arXiv, K-only models, explicit incompatible with `include_others` and mixed compatible entries. Repeated identical entries remain separate. For a valid empty plan use the fixed message “No enabled search provider can use the supplied inputs and selection.” For any known invalid entry assert bad_request, a fixed message and zero work, including implicit defaults. A reserved request ID may be released.

- [ ] **Step 4: Verify the target and full suite**

```bash
uv run --extra mcp pytest -q tests/orchestrators/test_search_plan.py::test_invalid_last_incompatible_entry_blocks_all_cost
uv run --extra mcp pytest -q tests/orchestrators/test_search_plan.py tests/orchestrators/test_provider_options.py tests/runtime/test_provider_options.py tests/providers/test_provider_options.py
uv run --extra mcp pytest -q
```

Expect the named behavior, its related cases and the offline suite to pass.

- [ ] **Step 5: Refactor while green**

Separate structural input errors from native errors and internal defects. Prove the planner contains no provider-name dispatch and touches no mutable client state. Re-run `uv run --extra mcp pytest -q` and expect all offline tests to pass.

### Task 15: Reserve and publish a single typed Search result

**Files:**

- Modify: `src/agent_search_gateway/request_ids.py:12-15`, `src/agent_search_gateway/request_ids.py:42-96`, `src/agent_search_gateway/result_writer.py:131-205`
- Test: `tests/unit/test_result_writer.py`, `tests/unit/test_request_ids.py`, `tests/daemon/test_daemon_request_ids.py`
- Read: `src/agent_search_gateway/models.py:37-69`, `src/agent_search_gateway/result_writer.py:18-122`

- [ ] **Step 1: Write the failing test**

Add `test_mixed_writer_publishes_one_typed_web_only_search`. Write a single Web record with ID `12ab34cd` and no papers. Expect absolute `search-12ab34cd.jsonl` and exactly `{"type":"web","url":"https://example.org/a","abstract":"A"}` followed by one newline.

- [ ] **Step 2: Run the test to verify it fails**

```bash
uv run --extra mcp pytest -q tests/unit/test_result_writer.py::test_mixed_writer_publishes_one_typed_web_only_search
```

Expected failure — the current mixed writer accepts only llm or agent kinds and single-family writers omit the type.

- [ ] **Step 3: Implement the smallest change**

```text
add search to the reserved result kinds and active/existing collision checks
allow the new coordinator to call write_mixed_results with search as its output kind
validate the eight lowercase hex digits
serialize all mixed Web rows and all mixed paper rows before creating the file
reuse exclusive _write_serialized and return only after a successful close
```

Exercise paper-only output with all identifier fields, dates, source order, topic lists, citations, direct PDF, license, nullable OA state and status. Check Unicode compact bytes, mixed order and zero-byte success. Force active-ID collision, existing Search path, exclusive-create race, serialization failure, interrupted write, close failure and cleanup failure. Only remove the partial file this invocation created. Keep the initiating error. Keep the old internal writer callers working until Task 25 removes their kind arguments and untagged code.

- [ ] **Step 4: Verify the target and full suite**

```bash
uv run --extra mcp pytest -q tests/unit/test_result_writer.py::test_mixed_writer_publishes_one_typed_web_only_search
uv run --extra mcp pytest -q tests/unit/test_result_writer.py tests/unit/test_request_ids.py tests/daemon/test_daemon_request_ids.py
uv run --extra mcp pytest -q
```

Expect the named behavior, its related cases and the offline suite to pass.

- [ ] **Step 5: Refactor while green**

Use the same filename function for reservation, writing and later MCP validation. Keep one owner of exclusive creation. Re-run `uv run --extra mcp pytest -q` and expect all offline tests to pass.

### Task 16: Stage whole invocation results without publishing partial hits

**Files:**

- Modify: `src/agent_search_gateway/orchestrators/search.py:56-74`, `src/agent_search_gateway/orchestrators/search.py:508-553`, `src/agent_search_gateway/orchestrators/search.py:623-795`, `src/agent_search_gateway/orchestrators/paper.py:134-197`
- Create: `tests/orchestrators/test_unified_search.py`
- Test: `tests/orchestrators/test_unified_search.py`, `tests/orchestrators/test_keyword_search_pipeline.py`, `tests/orchestrators/test_paper_search_pipeline.py`, `tests/orchestrators/test_llm_search.py`, `tests/unit/test_llm_search_parser.py`
- Read: `src/agent_search_gateway/llm_search_parser.py:12-48`, `src/agent_search_gateway/search_result_urls.py`, `src/agent_search_gateway/providers/contracts.py:23-56`

- [ ] **Step 1: Write the failing test**

Add `test_invalid_web_batch_cannot_admit_an_earlier_valid_body`. Run a bound Web call returning a valid candidate followed by a wrong-type hit. Have a sibling return one valid URL. Inspect the staged outcomes before reduction. The first fails as a unit, the sibling remains usable and the store is untouched.

- [ ] **Step 2: Run the test to verify it fails**

```bash
uv run --extra mcp pytest -q tests/orchestrators/test_unified_search.py::test_invalid_web_batch_cannot_admit_an_earlier_valid_body
```

Expected failure — the individual pipelines do not expose a common typed, effect-free outcome for all four families.

- [ ] **Step 3: Implement the smallest change**

```text
run one prepared call under its trusted key and ordinal
    Web invokes existing member contract, validates list and stages each KeywordSearchHit
    academic reuses list and PaperSearchHit checks from _run_provider
    LLM and Agent call their existing Web stage with question, then parse_search_markdown
    map parsed SearchRecord objects to Web staging with no body or API-only redirect rewriting
return a WebBatch or PaperBatch only after full validation
keep provider execution and parser failures local to that call
```

Retain native envelope checks and supported item tolerance. For Web API hits unwrap recognized redirects before checking the abstract, skip invalid recognized wrappers, keep opaque ones, trim snippet then title, and skip empty abstracts. Preserve strict non-string and invalid eligible URL failures. Blank or invalid UTF-8 body strings count as absent. Test wrong list containers and items in both native families. Keep `## Result` with an empty abstract as successful empty, missing headings or malformed blocks as a failed model invocation. A model DOI link remains Web. Keep candidate counts, safe reasons and redacted failures.

- [ ] **Step 4: Verify the target and full suite**

```bash
uv run --extra mcp pytest -q tests/orchestrators/test_unified_search.py::test_invalid_web_batch_cannot_admit_an_earlier_valid_body
uv run --extra mcp pytest -q tests/orchestrators/test_unified_search.py tests/orchestrators/test_keyword_search_pipeline.py tests/orchestrators/test_paper_search_pipeline.py tests/unit/test_llm_search_parser.py tests/unit/test_search_result_urls.py
uv run --extra mcp pytest -q
```

Expect the named behavior, its related cases and the offline suite to pass.

- [ ] **Step 5: Refactor while green**

Share the current staging and parsing routines. Do not reparse Web markdown, convert it to a paper or treat a failed batch as an empty one. Re-run `uv run --extra mcp pytest -q` and expect all offline tests to pass.

### Task 17: Wait for every scheduled call and drain only owned work

**Files:**

- Modify: `src/agent_search_gateway/orchestrators/search.py:108-158`, `src/agent_search_gateway/orchestrators/search.py:307-373`, `src/agent_search_gateway/orchestrators/search.py:422-453`, `src/agent_search_gateway/observability.py:348-414`
- Test: `tests/orchestrators/test_unified_search.py`, `tests/orchestrators/test_agent_search_deadline.py`, `tests/runtime/test_credential_pool.py`, `tests/runtime/test_pooled_providers.py`, `tests/runtime/test_rate_gate.py`, `tests/providers/test_http_executor.py`
- Read: `tests/support/controlled.py`, `src/agent_search_gateway/credential_pool.py`, `src/agent_search_gateway/providers/web/baiduqianfan.py:118-134`

- [ ] **Step 1: Write the failing test**

Add `test_late_unique_source_blocks_publication_until_settled`. Start two controlled native calls plus two model entries. Release a hit, an empty list and a failure. Keep the unique URL pending. Assert all eligible calls entered, no writer, URL or OA activity occurred and the search is pending. Release the last call and compare the original plan order.

- [ ] **Step 2: Run the test to verify it fails**

```bash
uv run --extra mcp pytest -q tests/orchestrators/test_unified_search.py::test_late_unique_source_blocks_publication_until_settled
```

Expected failure — the v8 orchestrators gather within separate operations and cannot join a single ordered plan.

- [ ] **Step 3: Implement the smallest change**

```text
create one owned task per fully prepared call with its invocation context
    record one terminal success, empty, failure or cancellation event per scheduled call
wait for all outcomes in original plan order
    a typed provider failure contributes no batch
    count each successful batch, including an empty one
    no completed batch after scheduling means ALL_PROVIDERS_FAILED
on owner cancellation or an unexpected coordinator error
    cancel unfinished owned tasks once and await cleanup even on a second cancellation
    propagate the original cancellation or defect without publication
```

Repeat with the last task failing and with reversed and interleaved releases. Test only empty plus failure, all failed plus skips, a broken coordinator and a malformed batch plus success. Use one and two slots on the same alias with per-entry release events. A queued call cannot block unrelated aliases. With `ManualClock` assert exact deadlines, 408/429/5xx and transport retry, valid/malformed Retry-After, ordinary 400, provider inspection precedence and same-member retry versus credential fallback. Empty success ends fallback. Cancel while waiting, reserved, streaming, running both branches or launching/reading a child. Check spent attempts, waiters, permits, cleanup and successful reuse. Never promote a cancelled workflow to partial success.

- [ ] **Step 4: Verify the target and full suite**

```bash
uv run --extra mcp pytest -q tests/orchestrators/test_unified_search.py::test_late_unique_source_blocks_publication_until_settled
uv run --extra mcp pytest -q tests/orchestrators/test_unified_search.py tests/runtime/test_credential_pool.py tests/runtime/test_pooled_providers.py tests/runtime/test_rate_gate.py tests/providers/test_http_executor.py
uv run --extra mcp pytest -q
```

Expect the named behavior, its related cases and the offline suite to pass.

- [ ] **Step 5: Refactor while green**

Use a trusted (family, alias, original ordinal) context around each call so existing stage, branch and retry logs can be joined to its terminal event. Reset it on every exit. Keep retries and timeout ownership with the current executors. Keep provider exceptions distinct from failures of the ordered collection loop. Re-run `uv run --extra mcp pytest -q` and expect all offline tests to pass.

### Task 18: Admit every Web contribution before suppressing duplicate output

**Files:**

- Modify: `src/agent_search_gateway/orchestrators/search.py:75-107`, `src/agent_search_gateway/orchestrators/search.py:160-199`, `src/agent_search_gateway/orchestrators/search.py:422-453`, `src/agent_search_gateway/orchestrators/paper.py:23-39`
- Test: `tests/orchestrators/test_unified_search.py`, `tests/orchestrators/test_keyword_search_state.py`, `tests/academic/test_paper_aggregator_merge.py`, `tests/academic/test_oa_enrichment_concurrency.py`, `tests/academic/test_cached_oa_resolver.py`
- Read: `src/agent_search_gateway/url_store.py:39-77`, `src/agent_search_gateway/academic/aggregator.py:94-110`, `src/agent_search_gateway/academic/enrichment.py:24-75`, `src/agent_search_gateway/academic/cached_resolver.py`

- [ ] **Step 1: Write the failing test**

Add `test_suppressed_web_landing_keeps_late_body_and_paper_metadata`. Feed metadata-only P, a later Web candidate for P, and OpenAlex plus CORE hits for a single canonical DOI landing at P. Expect one typed paper with academic abstract, both source IDs and direct PDF. The store must retain the first Web abstract and the later pair at NEED_JUDGE.

- [ ] **Step 2: Run the test to verify it fails**

```bash
uv run --extra mcp pytest -q tests/orchestrators/test_unified_search.py::test_suppressed_web_landing_keeps_late_body_and_paper_metadata
```

Expected failure — the old family flows deduplicate independently and can publish both landing rows or miss the late body.

- [ ] **Step 3: Implement the smallest change**

```text
SearchOrchestrator.search(request, *, request_id)
    validate_request_id, prepare_calls, collect every scheduled outcome
    visit successful Web batches in Web, LLM, Agent order, then entry and source order
        call admit_candidate for a usable pair, otherwise admit, before testing seen URLs
        remember first-seen normalized Web URLs in order
    flatten all successful academic batches in declaration and entry order
    call finalize_paper_hits once for that union with the shared aggregator, resolver and store
    compute landing URLs from the emitted PaperRecord objects only
    read committed Web abstracts in first-seen order excluding those landing URLs
    call write_mixed_results once and return the absolute path as str
```

Use the Search kind from Task 15 until it becomes the sole writer signature. Exercise distinct URLs with identical titles, PDF-only equality, alternate links, two distinct papers sharing P, an invalid academic record, a body arriving after an abstract, conflicting strong IDs, sparse/weak matches, normalized DOI/arXiv and source priority. Preserve paper title fallback on admission. No cross-type content merge. Keep OA lookup after aggregation, only fill missing fields, leave PDF/alternate landing out of the store, coalesce equivalent DOIs, cache no-match and success, retry after uncached failure, test eviction and fully enriched records. Cancel a follower, cancel a shared leader with another live workflow, then cancel the owner. Retain committed state on later finalization, serialization or writer failure. No partial file or fake empty result.

- [ ] **Step 4: Verify the target and full suite**

```bash
uv run --extra mcp pytest -q tests/orchestrators/test_unified_search.py::test_suppressed_web_landing_keeps_late_body_and_paper_metadata
uv run --extra mcp pytest -q tests/orchestrators/test_unified_search.py tests/orchestrators/test_keyword_search_state.py tests/academic tests/unit/test_url_store.py tests/unit/test_result_writer.py
uv run --extra mcp pytest -q
```

Expect the named behavior, its related cases and the offline suite to pass.

- [ ] **Step 5: Refactor while green**

Retain the existing per-URL lock and DOI cache. Keep result suppression a final projection over committed data. Re-run `uv run --extra mcp pytest -q` and expect all offline tests to pass.

### Task 19: Assemble one coordinator over the existing runtime resources

**Files:**

- Modify: `src/agent_search_gateway/runtime.py:321-363`, `src/agent_search_gateway/runtime.py:388-482`, `src/agent_search_gateway/runtime.py:520-578`, `src/agent_search_gateway/orchestrators/search.py:75-107`
- Test: `tests/runtime/test_runtime_assembly.py`, `tests/runtime/test_academic_runtime_assembly.py`, `tests/runtime/test_agent_runtime_assembly.py`, `tests/runtime/test_runtime_resources.py`, `tests/runtime/test_request_filtering.py`, `tests/runtime/test_new_web_runtime_assembly.py`, `tests/runtime/test_provider_options.py`
- Read: `src/agent_search_gateway/runtime.py:131-228`, `src/agent_search_gateway/runtime.py:608-648`, `src/agent_search_gateway/scheduler/llm.py`, `src/agent_search_gateway/scheduler/fetch.py`

- [ ] **Step 1: Write the failing test**

Add `test_runtime_search_reuses_members_across_entries_and_fetch`. Build an offline Runtime with explicit Web, academic, Agent and LLM defaults, plus one Fetch-only LLM. Run two entries on a searchable alias while Fetch needs Judge. Observe the same client, capacity and fallback counters. Only searchable aliases appear in the plan.

- [ ] **Step 2: Run the test to verify it fails**

```bash
uv run --extra mcp pytest -q tests/runtime/test_runtime_assembly.py::test_runtime_search_reuses_members_across_entries_and_fetch
```

Expected failure — Runtime currently owns a second paper orchestrator and the main search object has no academic provider list.

- [ ] **Step 3: Implement the smallest change**

```text
use resolved configuration order to build the enabled catalog
    pass existing Web and academic facades, protocol pairs and searchable model defaults
    pass shared LLMStages, URLStore, ResultWriter, OA resolver and PaperAggregator
    derive paper source priority from academic registrations only for unified Search
    retain one client pool per existing namespace and one Agent runner per alias
leave FetchScheduler, FetchLLMScheduler and the runtime resource owner in place
```

Use typed resolved defaults in this focused test before the TOML switch. Verify one pool across a dual-capability Web registration, isolated Web/academic Valyu pools, no duplicate transports or quotas, Fetch order, stage pools, proxy/direct TLS handling, input limits and alias-based Agent gate. Verify no implicit model from a Fetch reference. Exercise failed construction after some clients exist, cancellation, repeated close and preservation of the original startup failure. Disconnect the redundant paper orchestrator once its last caller moves in Tasks 21–25.

- [ ] **Step 4: Verify the target and full suite**

```bash
uv run --extra mcp pytest -q tests/runtime/test_runtime_assembly.py::test_runtime_search_reuses_members_across_entries_and_fetch
uv run --extra mcp pytest -q tests/runtime tests/scheduler tests/orchestrators/test_unified_search.py
uv run --extra mcp pytest -q
```

Expect the named behavior, its related cases and the offline suite to pass.

- [ ] **Step 5: Refactor while green**

Build provider references once per runtime. Keep all option material and selected models local to each invocation. Re-run `uv run --extra mcp pytest -q` and expect all offline tests to pass.

## Public migration and associated tests

Use a single coordinated switch. Start with the smallest pending test for each boundary and take its callers with it. Work from the core outward. A positive helper or injected-client test can run before the public entry point changes. For example, prove the new payload builder with a materialized request, then change both codec directions and the dispatch fixture in one edit. Use real old-name rejection tests at the moment of removal. Keep a passing test for every behavior that already works.

| v8 stimulus | Equivalent surviving test stimulus |
|---|---|
| Single Web or database query with one alias | One literal `keywords` element and `{"web:alias":[{}]}` or `{"academic:alias":[{}]}` |
| Unfiltered family-only result fixture | Enable only that family or select all of its participating aliases explicitly. Add a separate unfiltered test for all eligible families |
| Several configured entries on the same alias | One complete alias default plus explicit entries preserving each old model and differing options. Start each entry from that same default |
| Old model-only selection | Explicitly name the aliases and models for the equivalent calls. Add a test that a previously unknown model is sent. Retire discovery of aliases by model |
| One provider override while retaining others | Name its array and set `include_others=true`. Verify no extra implicit call for that alias |
| Web and generated paper branches | Web prompt plus real academic adapters for cross-family behavior. Delete exclusively generated-paper expectations after moving shared assertions |
| Fetch | Change CLI and MCP operation names and the frame type only. Preserve URL, nullable focus on the socket, options and text |

Example canonical socket frame for the new CLI and MCP tests, with no added defaults on the wire.

```json
{"type":"search","keywords":["GRPO","DAPO"],"question":"Compare the published evidence on GRPO and DAPO","providers":{"web:tavily":[{"extra_body":{"max_results":8}}],"academic:arxiv":[{}],"llm:main":[{"model":"small"},{"model":"large"}]},"include_others":false}
```

All four entries must run if enabled and eligible. The final two share one alias. The two term elements form one expression for those using K.

### Task 20: Round-trip strict Search and Fetch frames

**Files:**

- Modify: `src/agent_search_gateway/models.py:109-164`, `src/agent_search_gateway/protocol.py:32-159`, `src/agent_search_gateway/protocol.py:203-269`, `src/agent_search_gateway/search_request.py`
- Test: `tests/unit/test_protocol_codec.py`, `tests/unit/test_socket_client.py`, `tests/unit/test_search_request_selectors.py`, `tests/unit/test_errors.py`
- Read: `src/agent_search_gateway/protocol.py:161-200`, `src/agent_search_gateway/protocol.py:276-305`

- [ ] **Step 1: Write the failing test**

Add `test_search_frame_round_trips_entries_and_explicit_false`. Decode the example frame, compare its typed request with a manually constructed one and re-encode. Repeat without optional fields. Verify explicit false, empty native object, duplicate entries and omitted fields stay distinguishable.

- [ ] **Step 2: Run the test to verify it fails**

```bash
uv run --extra mcp pytest -q tests/unit/test_protocol_codec.py::test_search_frame_round_trips_entries_and_explicit_false
```

Expected failure — the decoder reports an unknown type and the old encoder has no providers array.

- [ ] **Step 3: Implement the smallest change**

```text
Request becomes SearchRequest | URLFetchRequest | ShutdownRequest
decode UTF-8 with strict_json_loads before any field extraction
    search passes all fields except type to parse_search_request
    fetch requires type, url and focus including null, plus optional options
    shutdown has its existing exact key set
encode present fields only, preserving list order and wrapping each entry separately
translate known shape failures to BAD_REQUEST and absent inputs to EMPTY_QUERY
preserve strict response envelopes including the new code
```

Test malformed UTF-8, duplicate raw keys at every level, escaped equivalents, unknown fields, nonfinite numbers, surrogates, invalid shapes, obsolete operation names, `scope`, `prompt`, `query`, flat selectors and Search `options`. Fragment a multibyte character, concatenate valid/invalid/oversized frames, and check recovery after the delimiter. Exercise 1 MiB exactly before newline and one over with one rejection. Keep the 8 MiB response boundary, no implicit business timeout, explicit timeout, truncated reply, malformed envelope, unknown code and unavailable-daemon paths. Preserve frozen/slotted request checks and verify that no prepared call or credentials cross the socket.

- [ ] **Step 4: Verify the target and full suite**

```bash
uv run --extra mcp pytest -q tests/unit/test_protocol_codec.py::test_search_frame_round_trips_entries_and_explicit_false
uv run --extra mcp pytest -q tests/unit/test_protocol_codec.py tests/unit/test_socket_client.py tests/unit/test_search_request_selectors.py tests/unit/test_errors.py
uv run --extra mcp pytest -q
```

Expect the named behavior, its related cases and the offline suite to pass.

- [ ] **Step 5: Refactor while green**

Keep one raw-object decoder and one Search shape validator. Preserve the streaming discard state and connection cleanup. Re-run `uv run --extra mcp pytest -q` and expect all offline tests to pass.

### Task 21: Dispatch one daemon workflow and retain shutdown behavior

**Files:**

- Modify: `src/agent_search_gateway/daemon.py:47-109`, `src/agent_search_gateway/daemon.py:128-159`, `src/agent_search_gateway/daemon.py:372-542`, `src/agent_search_gateway/runtime.py:321-362`, `src/agent_search_gateway/runtime.py:442-482`, `tests/support/acceptance.py:83-386`
- Test: `tests/daemon/test_daemon_dispatch.py`, `tests/daemon/test_daemon_request_ids.py`, `tests/daemon/test_daemon_debug.py`, `tests/daemon/test_daemon_shutdown.py`, `tests/daemon/test_agent_shutdown.py`, `tests/runtime/test_runtime_resources.py`
- Read: `src/agent_search_gateway/daemon.py:201-371`, `src/agent_search_gateway/daemon.py:549-632`, `src/agent_search_gateway/request_ids.py:48-96`

- [ ] **Step 1: Write the failing test**

Add `test_one_search_frame_owns_one_id_and_one_workflow`. Use a temporary Unix socket and an instrumented runtime. Submit one multi-entry Search. Observe one method call with the complete typed request, one bound ID shared by children and exactly one path. Verify active registrations and the ID are released after success and failure.

- [ ] **Step 2: Run the test to verify it fails**

```bash
uv run --extra mcp pytest -q tests/daemon/test_daemon_dispatch.py::test_one_search_frame_owns_one_id_and_one_workflow
```

Expected failure — _dispatch and RuntimeLike currently enumerate four search workflows and use separate paper dispatch.

- [ ] **Step 3: Implement the smallest change**

```text
route search to await runtime.search_orchestrator.search(request, request_id=request_id)
route fetch to await runtime.fetch_orchestrator.url_fetch(url, focus, options=options)
preserve shutdown handling and request ID reservation around business dispatch
compute private workflow status safely for all selected defaults and explicit entries
    cover both model families, native options and potential OA enrichment
    never rely on a valid completed plan for early failures
retain safe GatewayError envelopes and map unexpected defects to PROTOCOL_ERROR
release active workflow ownership in finally
```

Preserve privacy before logging any failure, even if binding or finalization fails. Prevent reflected arbitrary provider exceptions, chains or raw overrides from escaping. Migrate runtime doubles and the three builders in `tests/support/acceptance.py`. Exercise listener ownership, stale socket, live socket, probe timeout, partial startup cleanup, client disconnect after send, no replay, graceful drain, `daemon_shutting_down` for new decoded work, forced cancellation after the grace interval and restart with fresh memory. Check owner cancellation releases leases, locks, IDs, children and active task registrations before runtime close.

- [ ] **Step 4: Verify the target and full suite**

```bash
uv run --extra mcp pytest -q tests/daemon/test_daemon_dispatch.py::test_one_search_frame_owns_one_id_and_one_workflow
uv run --extra mcp pytest -q tests/daemon tests/runtime/test_runtime_resources.py tests/unit/test_socket_client.py
uv run --extra mcp pytest -q
```

Expect the named behavior, its related cases and the offline suite to pass.

- [ ] **Step 5: Refactor while green**

Keep socket lifetime separate from the workflow’s cancellation semantics. Remove the obsolete paper dispatch protocol. Re-run `uv run --extra mcp pytest -q` and expect all offline tests to pass.

### Task 22: Expose exactly two business commands on both CLI executables

**Files:**

- Modify: `src/agent_search_gateway/cli.py:53-218`, `src/agent_search_gateway/cli.py:298-335`, `tests/support/acceptance.py`, `tests/acceptance/test_gateway_workflows.py`, `tests/acceptance/test_provider_options.py`, `tests/acceptance/test_search_cost_arxiv_proxy_cli.py`, `tests/acceptance/test_deepseek.py`, `tests/acceptance/test_apify.py`, `tests/acceptance/test_nimble_context_valyu.py`, `tests/acceptance/test_zenrows_decodo.py`
- Test: `tests/cli/test_cli.py`, `tests/acceptance/test_gateway_workflows.py`, `tests/acceptance/test_provider_options.py`, `tests/acceptance/test_debug_and_doctor.py`
- Read: `pyproject.toml:46-49`, `src/agent_search_gateway/orchestrators/fetch.py:37-69`

- [ ] **Step 1: Write the failing test**

Add `test_cli_search_forwards_terms_question_and_invocations_once`. Pass both forms, a providers JSON object and `--include-others` to the real parser and run_command with a capturing socket client. Assert one SearchRequest, the returned absolute path alone on stdout, empty stderr and status 0.

- [ ] **Step 2: Run the test to verify it fails**

```bash
uv run --extra mcp pytest -q tests/cli/test_cli.py::test_cli_search_forwards_terms_question_and_invocations_once
```

Expected failure — build_parser currently rejects the search command and uses positional family-specific inputs.

- [ ] **Step 3: Implement the smallest change**

```text
register search with --keywords nargs="+", --question, one --providers JSON and --include-others
    disable abbreviation so --provider cannot parse as --providers
    preserve flag absence, use strict_json_loads and the shared parser
register fetch URL [FOCUS] [--options JSON]
    retain the existing focus reordering for --options and --options= forms
    preserve map-only Fetch options, existing management commands and --version
suppress raw argv in usage errors before root or child parser failure
route typed requests through the existing socket and stdout/stderr boundary
```

Check help, attached `--keywords=-literal`, literal quotes, options before/after terms, a single expression with internal spaces and focus on either side of Fetch options. Reject unsupported commands/flags, repeated JSON flags and missing flag values at exit 2. Invalid JSON, malformed business values, both inputs missing and daemon failures return 1 with empty stdout. Use private markers in abbreviated flags, sys.argv and syntax errors. Assert no socket call on local failure. Preserve Fetch text and stop/doctor/status/version behavior. Convert acceptance targets to qualified maps, keep exact attempt counts, typed row comparisons and real daemon assertions. Migrate CLI-dependent docs checks in Task 29 in the same change.

- [ ] **Step 4: Verify the target and full suite**

```bash
uv run --extra mcp pytest -q tests/cli/test_cli.py::test_cli_search_forwards_terms_question_and_invocations_once
uv run --extra mcp pytest -q tests/cli/test_cli.py tests/acceptance/test_gateway_workflows.py tests/acceptance/test_provider_options.py tests/acceptance/test_search_cost_arxiv_proxy_cli.py
uv run --extra mcp pytest -q
```

Expect the named behavior, its related cases and the offline suite to pass.

- [ ] **Step 5: Refactor while green**

Centralize single-use JSON argument handling without allowing Search shorthand. Keep both CLI entry points on the same parser. Re-run `uv run --extra mcp pytest -q` and expect all offline tests to pass.

### Task 23: Publish strict MCP schemas and safely read the sole result kind

**Files:**

- Modify: `src/agent_search_gateway/mcp/server.py:23-151`, `src/agent_search_gateway/mcp/adapter.py:31-244`, `tests/mcp/_support.py`, `tests/mcp/test_entrypoint.py`, `tests/mcp/test_shared_daemon.py`
- Test: `tests/mcp/test_server.py`, `tests/mcp/test_adapter.py`, `tests/mcp/test_result_files.py`, `tests/mcp/test_stdio.py`, `tests/mcp/test_streamable_http.py`, `tests/mcp/test_shared_daemon.py`
- Read: `src/agent_search_gateway/mcp/__main__.py`, `src/agent_search_gateway/mcp/server.py:153-198`

- [ ] **Step 1: Write the failing test**

Add `test_mcp_lists_only_search_and_fetch_with_nonnullable_search_fields`. List tools and inspect the actual schemas. Expect exactly `search` and `fetch`, strict known fields, nonempty arrays and provider map, strict entry objects and no Search null wrappers. Call the example through the real adapter and compare the captured frame with Task 20.

- [ ] **Step 2: Run the test to verify it fails**

```bash
uv run --extra mcp pytest -q tests/mcp/test_server.py::test_mcp_lists_only_search_and_fetch_with_nonnullable_search_fields
```

Expected failure — the current server advertises five operations and different filter and scope schemas.

- [ ] **Step 3: Implement the smallest change**

```text
define strict Search argument and entry shapes inside the MCP module
    retain field presence when dumping, including explicitly supplied false and {}
    apply shared shape validation without inferring absent values or provider names
unknown tool or invalid shape -> INVALID_PARAMS with a fixed message
valid business call -> adapter sends the corresponding typed request once
    for Search read the validated result_filename("search", request_id) in a worker thread
    for Fetch use literal text
project business and adapter failures to fixed isError=true text by safe code
```

Test omission separately from explicit null, strict booleans, nested invalid numbers, no input as the fixed `empty_query` business outcome, provider-specific option rejection by the daemon and ignored raw daemon messages. Do not claim to detect duplicate keys already lost in a materialized object. Require exact basename and parent, absolute path, no traversal, directory and file no-follow, lstat/fstat identity, regular files, valid UTF-8 and descriptor cleanup. Check wrong prefix, trailing slash, symlink, replacement, missing file, invalid bytes, empty text block and zero replay after read failure. Repeat through STDIO and Streamable HTTP. Retain transport setup, session isolation, cancellation and independent client lifetimes.

- [ ] **Step 4: Verify the target and full suite**

```bash
uv run --extra mcp pytest -q tests/mcp/test_server.py::test_mcp_lists_only_search_and_fetch_with_nonnullable_search_fields
uv run --extra mcp pytest -q tests/mcp tests/unit/test_socket_client.py
uv run --extra mcp pytest -q
```

Expect the named behavior, its related cases and the offline suite to pass.

- [ ] **Step 5: Refactor while green**

Use one schema for both transports and one file reader. Keep extras lazy for the base CLI. Re-run `uv run --extra mcp pytest -q` and expect all offline tests to pass.

### Task 24: Activate alias defaults in Doctor and startup and migrate real fixtures

**Files:**

- Modify: `src/agent_search_gateway/config.py:812-945`, `src/agent_search_gateway/config.py:957-1054`, `config.example.toml:11-16`, `config.example.toml:449-558`, `README.md:81-100`, `tests/runtime/test_academic_runtime_assembly.py`, `tests/runtime/test_agent_runtime_assembly.py`, `tests/runtime/test_new_web_runtime_assembly.py`, `tests/runtime/test_pooled_providers.py`, `tests/runtime/test_request_filtering.py`, `tests/runtime/test_runtime_assembly.py`, `tests/runtime/test_runtime_resources.py`, `tests/providers/llm/test_options.py`, `tests/providers/llm/test_anthropic_messages.py`, `tests/providers/llm/test_openai_responses.py`, `tests/providers/llm/test_gemini_interactions.py`, `tests/acceptance/test_credential_pool_fetch_state.py`, `tests/acceptance/test_llm_provider_failover.py`, `tests/acceptance/test_agent_search_workflows.py`, `tests/mcp/test_shared_daemon.py`
- Test: `tests/doctor/test_config.py`, `tests/doctor/test_no_network.py`, `tests/doctor/test_independence.py`, `tests/unit/test_config_llm.py`, `tests/unit/test_config_agent.py`, `tests/unit/test_config_provider_options.py`, `tests/docs/test_documented_config.py`, `tests/docs/test_installation_template.py`, `tests/status/test_status.py`
- Read: `src/agent_search_gateway/doctor.py`, `src/agent_search_gateway/status.py`, `src/agent_search_gateway/daemon.py:292-348`

- [ ] **Step 1: Write the failing test**

Add `test_doctor_rejects_mixed_search_defaults_before_runtime`. Write valid new defaults and a legacy list containing a private value to a temporary configuration. Run Doctor and exercise daemon startup against that same file. Expect a safe migration hint, config_error on startup, independent Doctor checks and no provider construction or Search.

- [ ] **Step 2: Run the test to verify it fails**

```bash
uv run --extra mcp pytest -q tests/doctor/test_config.py::test_doctor_rejects_mixed_search_defaults_before_runtime
```

Expected failure — the active readers still take the legacy lists and the connection key allowlists omit search.

- [ ] **Step 3: Implement the smallest change**

```text
reject removed search_llm and search_agent list declarations even when empty, repeated or mixed
    name the corresponding llm_providers.<alias>.search or agent_providers.<alias>.search
    advise choosing one complete default and requesting repetitions explicitly
read Task 11 defaults in resolve_llm_config and resolve_agent_config
add search to the relevant connection key allowlists only
resolve the union of searchable LLM aliases and Fetch references once
validate complete defaults and transport settings with accurate setting paths
keep Fetch stage paths, strategies, credential paths and all old unrelated migrations
replace the example and all active and commented protocol blocks together
```

Exercise old-only and mixed lists, invalid tables, missing model or depth, invalid native protocol values, unused aliases, Fetch-only aliases and default Agent harness behavior. Test startup cleanup, incomplete settings that overrides could mask, and `status` with invalid TOML. Doctor retains its existing independent checks including the separately configured Open WebSearch health probe. Do not add provider probes or model discovery. Test duplicate TOML keys via load_toml and distinguish parser-level rejection from a well-formed legacy list.

Update the version-matched README template check, including its failure cases. Replace the required `search_llm.providers` example check with validation of the example's nested model. Retain `fetch_llm.providers`, connection, retry, version, temporary file and concurrent-install safeguards. Update old `global_default_llm` migration guidance. Keep commented native protocol options and real tool settings. Move multi-model tests to explicit arrays, including the different `primary` variants in `tests/acceptance/test_llm_provider_failover.py:901-944` and the generated TOML in `tests/acceptance/test_agent_search_workflows.py:68-109`. Remove invalid assumptions about `raw.pop("search_llm")` in Task 30 at this switch.

- [ ] **Step 4: Verify the target and full suite**

```bash
uv run --extra mcp pytest -q tests/doctor/test_config.py::test_doctor_rejects_mixed_search_defaults_before_runtime
uv run --extra mcp pytest -q tests/doctor tests/status tests/unit/test_config_llm.py tests/unit/test_config_agent.py tests/unit/test_config_provider_options.py tests/runtime tests/providers/llm tests/docs/test_documented_config.py tests/docs/test_installation_template.py
uv run --extra mcp pytest -q
```

Expect the named behavior, its related cases and the offline suite to pass.

- [ ] **Step 5: Refactor while green**

Keep Doctor and startup on one resolver. Avoid mutation of input TOML, precomputed transport policies or Fetch invocations. Re-run `uv run --extra mcp pytest -q` and expect all offline tests to pass.

### Task 25: Retire old operations while moving the remaining behavioral assertions

**Files:**

- Modify: `src/agent_search_gateway/orchestrators/search.py:75-622`, `src/agent_search_gateway/orchestrators/paper.py:40-197`, `src/agent_search_gateway/runtime.py:331-482`, `src/agent_search_gateway/llm/prompts.py:72-103`, `src/agent_search_gateway/llm/stages.py:130-150`, `src/agent_search_gateway/models.py:109-164`, `src/agent_search_gateway/errors.py:7-21`, `src/agent_search_gateway/request_ids.py:12-45`, `src/agent_search_gateway/result_writer.py:18-189`, `tests/support/agent_search.py`, `tests/support/acceptance.py`, `tests/unit/test_input_limits.py`, `tests/unit/test_agent_stages.py`, `tests/unit/test_llm_stages.py`, `tests/orchestrators/test_llm_search.py`, `tests/orchestrators/test_agent_search_deadline.py`, `tests/orchestrators/test_provider_options.py`, `tests/observability/test_agent_event_logging.py`, `tests/observability/test_provider_event_logging.py`, `tests/observability/test_provider_option_privacy.py`
- Test: `tests/acceptance/test_gateway_workflows.py`, `tests/orchestrators/test_scoped_llm_search.py`, `tests/orchestrators/test_agent_search.py`, `tests/orchestrators/test_llm_invocation_selection.py`, `tests/orchestrators/test_agent_provider_model_filtering.py`, `tests/orchestrators/test_llm_provider_model_filtering.py`, `tests/orchestrators/test_keyword_provider_filtering.py`, `tests/orchestrators/test_paper_provider_filtering.py`, `tests/orchestrators/test_keyword_search_pipeline.py`, `tests/orchestrators/test_paper_search_pipeline.py`, `tests/unit/test_llm_search_parser.py`
- Retire: `src/agent_search_gateway/paper_search_parser.py`, `tests/unit/test_paper_search_parser.py`, `tests/unit/test_llm_paper_stage.py`

- [ ] **Step 1: Write the failing test**

Add `test_retired_scope_cannot_start_model_paper_work`. Send retired family names and old scope-bearing requests directly and through each frontend. Expect no dispatch. Then send the equivalent eligible question with an academic target and one model. Assert one Web prompt, no paper prompt or additional model call, and a real structured academic row.

- [ ] **Step 2: Run the test to verify it fails**

```bash
uv run --extra mcp pytest -q tests/acceptance/test_gateway_workflows.py::test_retired_scope_cannot_start_model_paper_work
```

Expected failure — any remaining old dispatch accepts the removed input or the fixture still generates papers from models. If already rejected, preserve that check and red-test the first uncovered surviving assertion in the table below.

- [ ] **Step 3: Implement the smallest change**

```text
move each shared assertion to SearchRequest and the surviving pipeline
remove old public handlers, old request and scope types and four family-only empty-provider codes
remove separate search actions, model filter discovery and duplicate paper orchestrator ownership
retain finalize_paper_hits and typed academic staging
remove dedicated model paper generators, parser and model paper fixtures
specialize write_mixed_results and result_filename to the sole search kind
keep internal provider stage labels, KeywordSearchHit and URLFetchRequest where still useful
```

Apply the migration ledger below before deleting a test. Replace untagged byte assertions with exact typed JSONL and assert the new name. Keep synthetic credential, deadline, protocol, resource and privacy coverage. Remove obsolete references in all test doubles and imports. Preserve source-specific academic identity code even if an old test used a generated paper to reach it. Remove dead code only after its surviving callers have moved.

- [ ] **Step 4: Verify the target and full suite**

```bash
uv run --extra mcp pytest -q tests/acceptance/test_gateway_workflows.py::test_retired_scope_cannot_start_model_paper_work
uv run --extra mcp pytest -q tests/orchestrators tests/acceptance tests/observability tests/daemon tests/mcp tests/unit
uv run --extra mcp pytest -q
```

Expect the named behavior, its related cases and the offline suite to pass.

- [ ] **Step 5: Refactor while green**

Prune unused selectors, untagged serializers and obsolete kind arguments. Preserve internal names that describe a provider stage or an upstream tool. Re-run `uv run --extra mcp pytest -q` and expect all offline tests to pass.

### Assertion migration ledger

Use this as an index into the old files. For every affected assertion record the replacement node ID or narrow retirement reason before sign-off.

| Original at v8 | Destination and invariant |
|---|---|
| `tests/orchestrators/test_scoped_llm_search.py:121-229` | Tasks 12, 14 and 17. A bad last option prevents all work. Preserve per-entry settings, unlimited concurrency and the shared model pool. |
| `tests/orchestrators/test_scoped_llm_search.py:230-335` | Tasks 15–18 and 27. Preserve one-call Web behavior, parser failure isolation, mixed ordering, partial success and empty versus all failed. Retire explicit scope equivalence, generated paper formatting and untagged bytes. |
| `tests/orchestrators/test_agent_search.py:18-91` and lines 92–148 | Tasks 13, 16 and 18. Preserve order, whole-batch checks, empty success and aggregation of valid or wholly filtered records using an academic source. Retire the Agent paper prompt. |
| `tests/orchestrators/test_agent_search.py:149-259` | Tasks 17 and 27. Run different families for the original partial-result matrix and repeated Agent entries for the shared gate at limits 1 and 2. |
| `tests/unit/test_llm_paper_stage.py`, `tests/unit/test_paper_search_parser.py`, `tests/unit/test_input_limits.py:486-510` | Keep privacy, parser failure, system framing and exact byte-budget assertions on Web stages and `tests/unit/test_llm_search_parser.py`. Remove the 16-line model-paper format, synthetic paper source tags and only the retired prompt row. |
| `tests/orchestrators/test_llm_invocation_selection.py` and the four provider-filtering files in Task 25 | Tasks 3, 12–14 and 19. Retain no expansion, exact alias matching, immutable repeated calls, no selection leakage and independent Fetch. Replace filter-by-model assertions with explicit override tests and rejection of old flags. |
| `tests/acceptance/test_gateway_workflows.py:835-1513` | Keep recognized Google goto rewriting specific to Web API ingestion. Keep model Web and native paper URLs unchanged. Retain Zhihu branch outcomes, Yuanbao summaries and Fetch identity. Remove only generated-paper rows. |
| `tests/runtime/test_agent_runtime_assembly.py:267-310` and `tests/mcp/test_shared_daemon.py:537-704` | Verify academic priority with real sources. Replace model paper priority and scope with ordered arrays, model override, exact targets and ordinary partial failures. |

Do not mechanically replace internal `paper_search` stage strings in diagnostics, `tests/fixtures/providers/valyu/paper_search.json`, the HTTP decoding benchmark, upstream MCP tool names or the private `url_fetch` Python method. Negative migration tests and previous changelog entries legitimately contain old names.

### Task 26: Exercise Fetch on both sides of Search and every failure boundary

**Files:**

- Modify: `tests/acceptance/test_credential_pool_fetch_state.py`, `tests/acceptance/test_llm_provider_failover.py`, `tests/acceptance/test_gateway_workflows.py`, `tests/mcp/test_shared_daemon.py`
- Test: `tests/mcp/test_shared_daemon.py`, `tests/orchestrators/test_keyword_search_state.py`, `tests/orchestrators/test_url_fetch_admission.py`, `tests/orchestrators/test_url_fetch_flow.py`, `tests/orchestrators/test_url_fetch_singleflight.py`, `tests/scheduler/test_fetch_capacity.py`, `tests/scheduler/test_fetch_outcomes.py`
- Read: `src/agent_search_gateway/orchestrators/fetch.py:37-217`, `src/agent_search_gateway/url_store.py:28-124`, `src/agent_search_gateway/scheduler/fetch.py`, `src/agent_search_gateway/scheduler/llm.py`

- [ ] **Step 1: Write the failing test**

Add `test_fetch_reuses_suppressed_candidate_across_frontends`. Give a Search landing page a valid body pair and suppress its Web row with a paper. Fetch that URL from another frontend on the same daemon. Require one Judge and one Safety, no retrieval or cleaning, then no additional body work on repeat.

- [ ] **Step 2: Run the test to verify it fails**

```bash
uv run --extra mcp pytest -q tests/mcp/test_shared_daemon.py::test_fetch_reuses_suppressed_candidate_across_frontends
```

Expected failure — a path that drops the Web body before admission retrieves P again. Keep this as a regression if Task 18 already preserves it.

- [ ] **Step 3: Implement the smallest change**

```text
drive the existing url_fetch through the public fetch contract
    normalize URL, trim focus, validate applicable overrides before reuse or joining
    share only equal normalized URL and focus, retain the leader's valid options
    serialize distinct focuses on one URL and let other URLs progress
observe each committed state and physical attempt using the real scheduler
fix only a demonstrated integration regression at its owning boundary
```

Repeat with direct access before Search, after daemon restart, a malformed follower and ready/unavailable cache entries with fresh options. Race metadata-only admission and candidate admission with a paused Fetch in both orders. Metadata fills a blank abstract immediately. Candidates wait, re-read under the lock and fill only NEED_FETCH, including after a failed Fetch. Preserve whole pairs and terminal states. Cancel followers and leaders independently, then resume from the last committed stage. Run the table below using controlled stage outcomes. Do not change scheduler policy or cache keys.

- [ ] **Step 4: Verify the target and full suite**

```bash
uv run --extra mcp pytest -q tests/mcp/test_shared_daemon.py::test_fetch_reuses_suppressed_candidate_across_frontends
uv run --extra mcp pytest -q tests/scheduler tests/orchestrators/test_url_fetch_singleflight.py tests/orchestrators/test_keyword_search_state.py tests/acceptance/test_credential_pool_fetch_state.py tests/acceptance/test_llm_provider_failover.py tests/mcp/test_shared_daemon.py
uv run --extra mcp pytest -q
```

Expect the named behavior, its related cases and the offline suite to pass.

- [ ] **Step 5: Refactor while green**

Keep the existing URL state machine intact. Share deterministic setup between the direct and post-Search variants. Re-run `uv run --extra mcp pytest -q` and expect all offline tests to pass.

| Fetch stimulus | Required observation |
|---|---|
| Invalid URL plus invalid options | `invalid_url` first. Invalid applicable options on a valid URL produce `bad_request` even on a cache hit |
| Rejected cached pair | Discard both fields, resume Web retrieval. A rejected fresh candidate may advance to another provider |
| Only execution failures | `all_providers_failed`, no unavailable marker. When retrieval is necessary with no source, keep `no_url_fetch_providers` |
| Semantic rejection and exhausted alternatives, even with execution failures | Successful existing unavailable text and terminal state |
| Judge dependency failure | Web capacity already released. Exhaust eligible LLM failover, stop with `llm_stage_failed` and spend no more Web attempts |
| Cleaning or Safety execution failure | Preserve the committed stage for retry and withhold unchecked text |
| Safety explicitly rejects | Mark unavailable and return its existing text as success |
| Focus generation fails | Keep the ready body usable and return the stage error |

## Four-family acceptance fixture

Use a fresh temporary daemon for each Search variant. Keep the same daemon for its subsequent Fetch. Use one member per target, one attempt per branch, enough capacity for seven simultaneous invocations and a different configured model for `llm:main`. Keep Fetch dependency models separate in the counters.

```json
{"keywords":["graph","sampling"],"question":"Which studies evaluate sampling methods for graphs?","providers":{"llm:main":[{"model":"small"},{"model":"large"}]},"include_others":true}
```

Use the following controlled data. P is `https://example.org/paper`. The fake Web registrations should still run through real pools. Give every invocation independent entered and release events.

| Target | Response |
|---|---|
| `web:first` | A with abstract `First A`, then P with `Web P`, both metadata only |
| `web:late` | P with `Later P`, raw `Raw study` and content `Clean study`, then the unique B |
| `academic:openalex` | Native result with id `https://openalex.org/W2741809807`, title `Graph sampling`, DOI `10.1000/shared`, inverted abstract index `{"Academic":[0],"P":[1]}`, landing P and direct PDF `https://example.org/paper.pdf` in `primary_location` |
| `academic:core` | Native work 123456 with the same title, `10.1000/SHARED`, author `A. Author`, repository name `Archive` and `citationCount=3`. Let the adapter construct its own CORE URL |
| `llm:main` entry 0 | Valid Web markdown for C then duplicate A with a different abstract |
| `llm:main` entry 1 | One upstream model rejection with no retry or other member |
| `agent:helper` | Valid Web markdown for D from the fake executable |
| OA resolver | One resolution of `10.1000/shared` with `is_open_access=true`, status `gold`, license `cc-by`, a different landing page and alternate PDF. Keep the original landing and direct PDF |

Use B, C and D as their respective abstracts. Handwrite this expected JSONL with a final newline. Verify every field independently of the serializer.

```jsonl
{"type":"web","url":"https://example.org/a","abstract":"First A"}
{"type":"web","url":"https://example.org/b","abstract":"B"}
{"type":"web","url":"https://example.org/c","abstract":"C"}
{"type":"web","url":"https://example.org/d","abstract":"D"}
{"type":"paper","title":"Graph sampling","authors":["A. Author"],"abstract":"Academic P","identifiers":{"doi":"10.1000/shared","arxiv_id":"","semantic_scholar_id":"","openalex_id":"W2741809807","dblp_key":"","core_id":"123456"},"published_date":null,"updated_date":null,"url":"https://example.org/paper","pdf_url":"https://example.org/paper.pdf","venue":"Archive","topics":[],"citation_counts":{"core":3},"is_open_access":true,"oa_status":"gold","license":"cc-by","sources":["openalex","core"]}
```

### Task 27: Prove the complete ordered union across all clients

**Files:**

- Create: `tests/support/unified_search.py`, `tests/acceptance/test_unified_search.py`
- Modify: `tests/mcp/test_shared_daemon.py`, `tests/acceptance/test_llm_provider_failover.py`, `tests/acceptance/test_agent_search_workflows.py`
- Test: `tests/acceptance/test_unified_search.py`, `tests/mcp/test_shared_daemon.py`, `tests/acceptance/test_gateway_workflows.py`
- Read: `tests/support/controlled.py`, `tests/support/agent_cli.py`, `tests/support/acceptance.py`, `src/agent_search_gateway/academic/aggregator.py:359-468`

- [ ] **Step 1: Write the failing test**

Add `test_seven_calls_yield_five_rows_and_one_reusable_paper_body`. Run the fixture above with `web:late` held after every other call settles. Assert no result file, admission, stage work or OA resolution yet. Release it. Compare the single file and cross-client Fetch with the handwritten expectations.

- [ ] **Step 2: Run the test to verify it fails**

```bash
uv run --extra mcp pytest -q tests/acceptance/test_unified_search.py::test_seven_calls_yield_five_rows_and_one_reusable_paper_body
```

Expected failure — an incomplete integration loses B, P’s candidate, source metadata or the distinction between invocation count and output count. If the expected union already holds, retain it and exercise the next uncovered ordering.

- [ ] **Step 3: Implement the smallest change**

```text
start all seven logical invocations and verify the configured main model was never called
release six then one and compare results after the final barrier
assert exactly two Web, two database, two LLM attempts and one Agent launch in this fixture
verify six completed logical calls, one failed, zero uses of the default main model
count the subsequent single OA lookup separately
verify A, B, C, D, then P and no additional JSONL or diagnostic rows
inspect P at NEED_JUDGE with Web P and the complete later body pair
fetch through a different client with affirmative Judge and Safety then fetch again
```

Run both CLI names, a direct frame, STDIO and Streamable HTTP with fresh state. CLI and direct socket receive the path. MCP text must equal the bytes decoded from its local result. The PDF and alternate landing never enter the store through enrichment. Require `Clean study` and no Web retrieval or extra cleaning. Reverse and interleave release order, including the failed invocation last. Repeat with one LLM slot using independent release events instead of a seven-way barrier. Change the paper landing URL to keep Web P too, fail OA to retain the paper, omit the body to require retrieval, make both model entries succeed with different URLs and reverse completion, then disable `include_others` for exactly two calls. Check the corresponding counts and URL state on each run.

- [ ] **Step 4: Verify the target and full suite**

```bash
uv run --extra mcp pytest -q tests/acceptance/test_unified_search.py::test_seven_calls_yield_five_rows_and_one_reusable_paper_body
uv run --extra mcp pytest -q tests/acceptance/test_unified_search.py tests/mcp/test_shared_daemon.py tests/acceptance/test_llm_provider_failover.py tests/acceptance/test_agent_search_workflows.py
uv run --extra mcp pytest -q
```

Expect the named behavior, its related cases and the offline suite to pass.

- [ ] **Step 5: Refactor while green**

Keep the fixture deterministic across clients. Reuse expected bytes, never the production selection, aggregation, normalization or writer code to build them. Re-run `uv run --extra mcp pytest -q` and expect all offline tests to pass.

### Task 28: Prove extension and privacy across overlapping requests

**Files:**

- Modify: `tests/support/unified_search.py`, `tests/acceptance/test_unified_search.py`, `tests/mcp/test_shared_daemon.py`, `tests/observability/test_provider_option_privacy.py`, `tests/acceptance/test_debug_and_doctor.py`
- Test: `tests/acceptance/test_unified_search.py`, `tests/observability/test_provider_option_privacy.py`, `tests/observability/test_provider_diagnostics.py`, `tests/observability/test_agent_event_logging.py`, `tests/runtime/test_pooled_providers.py`, `tests/mcp/test_shared_daemon.py`
- Read: `tests/providers/test_provider_options.py:1597-1641`, `src/agent_search_gateway/providers/diagnostics.py`, `src/agent_search_gateway/providers/http.py`, `src/agent_search_gateway/observability.py:370-414`

- [ ] **Step 1: Write the failing test**

Add `test_unfamiliar_registration_routes_without_shared_code_changes`. Insert one unfamiliar Web alias in an isolated test registry. Reach it from CLI and MCP through the real daemon with both inputs and a second unchanged source. First use the flexible choice, then an adapter-local mode requiring terms. Observe default discovery, explicit selection, missing input and exact wire values.

- [ ] **Step 2: Run the test to verify it fails**

```bash
uv run --extra mcp pytest -q tests/acceptance/test_unified_search.py::test_unfamiliar_registration_routes_without_shared_code_changes
```

Expected failure — a hard-coded routing list will omit the new alias or ignore its local mode. A passing extension test requires no production change.

- [ ] **Step 3: Implement the smallest change**

```text
register only the test factory, capabilities, policy and binder
try an invalid override on the incompatible entry and assert no cost
overlap two requests, force one retry and a credential switch
    snapshot the original physical payloads, then mutate a nested value in a failing fake
    compare the fallback, sibling, concurrent request, Fetch stage and later default
correlate one terminal event per scheduled call with request ID, family, alias and ordinal
verify redaction before the first event and before any escaping error
```

Run distinct synthetic model and native key/value markers, an equal-to-default model, option-only diagnostics, reflected errors, prompt output, malformed JSON and process failure. Inspect DEBUG and normal streams, structured events, input/output previews, causes and contexts, CLI stderr, safe socket errors and MCP text. No private marker, raw URL query, argv, credentials or arbitrary selector may leak. Keep genuine successful payloads intact. Cover a failing diagnostic projector and an unaffected later plain call. Distinguish skips, empty results, failures and cancellation. Check branch, retry, rejection and timing counters. A provider should need no change to orchestration, CLI, schemas, codec, deduplication or peer adapters. If evidence shows a gap, run a focused failing case at its owner in Tasks 4, 12–14, 17 or 21 before changing it.

- [ ] **Step 4: Verify the target and full suite**

```bash
uv run --extra mcp pytest -q tests/acceptance/test_unified_search.py::test_unfamiliar_registration_routes_without_shared_code_changes
uv run --extra mcp pytest -q tests/acceptance/test_unified_search.py tests/observability tests/runtime/test_pooled_providers.py tests/mcp/test_shared_daemon.py
uv run --extra mcp pytest -q
```

Expect the named behavior, its related cases and the offline suite to pass.

- [ ] **Step 5: Refactor while green**

Keep synthetic capabilities and mutation probes entirely in tests. Review for provider-name branches outside adapter registrations. Re-run `uv run --extra mcp pytest -q` and expect all offline tests to pass.

### Task 29: Make the migration executable from every current user guide

**Files:**

- Docs: `README.md:31-158`, `README.md:208-1279`, `README.md:1287-1401`, `docs/public-interface.md:5-430`, `docs/site/index.html:176-176`, `docs/youcom-free-mcp.md:42-42`, `config.example.toml:11-16`, `config.example.toml:449-558`, `CHANGELOG.md:9-10`
- Test: `tests/docs/test_documented_config.py`, `tests/docs/test_installation_contract.py`, `tests/docs/test_installation_template.py`, `tests/docs/test_open_source_contract.py`
- Read: `config.youcom-free.fragment.toml`, `scripts/build_docs.py`, `CONTRIBUTING.md:44-54`

- [ ] **Step 1: Write the failing test**

Add `test_documented_unified_search_examples_parse_to_the_stated_calls`. Extract the current README, public-interface and HTML examples with shell quoting and HTML entities decoded. Parse them with the actual CLI or MCP validators. Assert the qualified targets, entry order, expected call counts and Fetch focus/options. Resolve the complete sample with stub settings.

- [ ] **Step 2: Run the test to verify it fails**

```bash
uv run --extra mcp pytest -q tests/docs/test_documented_config.py::test_documented_unified_search_examples_parse_to_the_stated_calls
```

Expected failure — the existing guide and site still demonstrate family commands, old selectors, scope and untagged result files.

- [ ] **Step 3: Implement the smallest change**

```text
replace runnable business examples and tool listings with search and fetch
show both query forms, literal operators, include_others, repeated models and qualified names
show one nested Search default, required Linkup depth and untouched Fetch pools
document all old-to-new mappings and explicit rejections in a migration section
update result names, exact typed examples, error codes and cost and privacy guidance
add a breaking entry under Unreleased with a working link to the migration
```

Use the concrete examples below. Explain broader unfiltered fan-out, duplicate entry cost, the absence of model-only discovery, optional Agent model, private overrides and no arbitrary executable changes. Show replacement of both old lists and choosing one complete default deliberately. Document how to retain all sources with `include_others`. Distinguish source retrieval and generated Web records from structured academic results. Explain URL-only suppression with preserved candidate data. Include deployment of matching clients and daemon, backup and manual config migration, Doctor, restart and status. Retain all v8 option migrations, Fetch-stage examples, direct Fetch, management, proxy, rate, installation and version-matched template safeguards. Check help output and the actual site sample. Leave historical notes and public version numbers intact.

- [ ] **Step 4: Verify the target and full suite**

```bash
uv run --extra mcp pytest -q tests/docs/test_documented_config.py::test_documented_unified_search_examples_parse_to_the_stated_calls
uv run --extra mcp pytest -q tests/docs tests/cli/test_cli.py tests/mcp/test_server.py
uv run --extra mcp pytest -q
```

Expect the named behavior, its related cases and the offline suite to pass.

- [ ] **Step 5: Refactor while green**

Keep the authoritative command and configuration definitions in the public interface. Keep examples short and check every stated effect with real validators. Re-run `uv run --extra mcp pytest -q` and expect all offline tests to pass.

### Examples to exercise in Task 29

The commands below are parser fixtures. Do not run the unfiltered examples against live services.

```bash
asg search --keywords GRPO DAPO --question 'Compare the published evidence on GRPO and DAPO'
asg search --keywords '"retrieval evaluation"' --providers '{"academic:arxiv":[{}]}'
asg search --keywords=-literal --providers '{"web:brave":[{}]}'
asg search --keywords graph sampling --providers '{"web:parallel":[{"extra_body":{"objective":"Find benchmark reports"}}]}' --include-others
asg search --question 'Which sources compare graph sampling methods?' --providers '{"llm:main":[{"model":"small"},{"model":"large"}]}'
asg fetch https://example.org/paper --options '{"tavily":{"extract_depth":"basic"}}' 'evaluation method'
```

Combine these fragments with existing connection settings in a temporary configuration. Verify that the same alias may also appear under `[[fetch_llm.providers]]` without acquiring any Search override.

```toml
[web_providers.linkup.extra_body.search]
depth = "standard"

[llm_providers.main.search]
model = "small"
extra_body = { temperature = 0.2 }

[agent_providers.helper.search]
# The configured harness supplies its own model when omitted.
```

### Task 30: Migrate opt-in live drivers without expanding their cost

**Files:**

- Modify: `tests/integration/_live_nimble_context_valyu.py`, `tests/integration/test_live_context_dev.py`, `tests/integration/test_live_nimble.py`, `tests/integration/test_live_valyu.py`, `tests/integration/test_live_brightdata.py`, `tests/integration/test_live_deepseek.py`, `tests/integration/test_live_zenrows_decodo.py`, `tests/integration/test_live_apify.py`, `tests/integration/test_live_langsearch.py`
- Test: `tests/unit/test_live_nimble_context_valyu_validation.py`, `tests/unit/test_brightdata_live_evidence.py`, `tests/unit/test_deepseek_live_evidence.py`, `tests/unit/test_zenrows_decodo_live_evidence.py`, `tests/unit/test_live_langsearch_validation.py`, `tests/unit/test_live_smoke_validation.py`, `tests/unit/test_live_baiduqianfan_validation.py`, `tests/unit/test_live_preview_budget_validation.py`
- Read: `tests/integration/test_installation_smoke.py`, `tests/support/installation_smoke.py`, `tests/integration/test_live_tavily_and_openai.py`

- [ ] **Step 1: Write the failing test**

Add `test_live_valyu_drivers_target_disjoint_search_namespaces`. Use offline captures for L5 and L7. Inspect CLI arguments, decoded selection, isolated configuration and result validation. Require one `web:valyu` or one `academic:valyu` entry respectively, with the correct Web or dataset request.

- [ ] **Step 2: Run the test to verify it fails**

```bash
uv run --extra mcp pytest -q tests/unit/test_live_nimble_context_valyu_validation.py::test_live_valyu_drivers_target_disjoint_search_namespaces
```

Expected failure — the live helper distinguishes the two paths using the removed keyword-search and paper-search command names.

- [ ] **Step 3: Implement the smallest change**

```text
carry operation and expected family separately in each case
for search build one qualified provider array and omit include_others
for fetch retain a disposable configuration with the intended source and dependencies
remove alias Search tables when the installation needs only inert Fetch settings
validate search-<id>.jsonl, matching row type, recorded transport and actual counts
keep opt-in guards before startup or network use
```

Keep validation for partial responses, evidence provenance, URL identity, secret filtering, provider cost, offline negative cases and debug-preview budgets. Check dynamic frame names as well as literal commands. Leave direct-adapter live tests that never use retired public operations unchanged. The normal run must skip external probes. A separately authorized live run uses `WEB_SEARCH_RUN_INTEGRATION=1`, disposable paths, a small explicit target and no synthetic failure or secret probes on real services. Report unavailability, skips, logical calls and physical cost separately.

- [ ] **Step 4: Verify the target and full suite**

```bash
uv run --extra mcp pytest -q tests/unit/test_live_nimble_context_valyu_validation.py::test_live_valyu_drivers_target_disjoint_search_namespaces
uv run --extra mcp pytest -q tests/unit/test_live_nimble_context_valyu_validation.py tests/unit/test_brightdata_live_evidence.py tests/unit/test_deepseek_live_evidence.py tests/unit/test_zenrows_decodo_live_evidence.py tests/unit/test_live_langsearch_validation.py tests/unit/test_live_smoke_validation.py tests/integration
uv run --extra mcp pytest -q
```

Expect the named behavior, its related cases and the offline suite to pass.

- [ ] **Step 5: Refactor while green**

Centralize qualified test argument construction only in the shared drivers. Keep provider-specific acceptance evidence independent of the code being exercised. Re-run `uv run --extra mcp pytest -q` and expect all offline tests to pass.

### Task 31: Exercise the installed wheel in base and MCP environments

**Files:**

- Modify: `tests/mcp/wheel_smoke.py:54-101`, `tests/mcp/wheel_smoke.py:185-235`
- Test: `tests/docs/test_installation_contract.py`, `tests/unit/test_package_metadata.py`, `tests/mcp/test_entrypoint.py`
- Read: `.github/workflows/ci.yml:39-171`, `pyproject.toml:35-49`, `tests/support/installation_smoke.py`

- [ ] **Step 1: Write the failing test**

Add `test_installed_command_examples_match_unified_parser`. Exercise the installed-command example set through the actual parser with isolated paths, then run the wheel commands below against the updated package and the old smoke driver. Require the same help and exit behavior from both binaries, one typed LangSearch result, one literal Fetch and exactly two MCP tools.

- [ ] **Step 2: Run the test to verify it fails**

```bash
uv run --extra mcp pytest -q tests/docs/test_installation_contract.py::test_installed_command_examples_match_unified_parser
```

Expected failure — the old wheel probe expects keyword-search help, a keyword filename, an untyped row, a url_fetch frame and five tools. The smoke run must expose this drift even if source imports work.

- [ ] **Step 3: Implement the smallest change**

```text
adapt the CLI parity probe for search --help, an actual syntax error such as a missing --keywords value and daemon absence
    use search --keywords with an explicit web:langsearch map in the offline daemon fixture
    verify one search event, absolute filename, discriminator and snippet
send fetch with focus=null for the raw frame and keep focused CLI text assertions
list ["fetch", "search"] in sorted order and call search with a keywords list
retain isolated imports, base install dependency checks, SDK cleanup and safe missing-daemon text
```

Keep the existing CI job invocation and arguments. Test help, `--version`, start, missing extras, both executable names, package provenance, the optional MCP dependency boundary and clean STDIO EOF. Use the actual installed interpreter in each isolated environment. Rebuild and rerun both smoke modes after the edits. Never install over the user's existing tools.

- [ ] **Step 4: Verify the target and full suite**

```bash
uv run --extra mcp pytest -q tests/docs/test_installation_contract.py::test_installed_command_examples_match_unified_parser
uv run --extra mcp pytest -q tests/docs tests/unit/test_package_metadata.py tests/mcp/test_entrypoint.py
uv run --extra mcp pytest -q
```

Expect the named behavior, its related cases and the offline suite to pass.

- [ ] **Step 5: Refactor while green**

Keep wheel testing independent of checkout imports and run the final verification below. Record both smoke results explicitly. Re-run `uv run --extra mcp pytest -q` and expect all offline tests to pass.

## Final verification for implementation

Use a fresh build output location if `dist` already contains wheels from earlier work. Never delete another contributor's artifacts. The smoke example below assumes exactly one fresh wheel in `dist`. If needed, build with `uv build --out-dir "$new_directory"` in a newly allocated directory and point the wheel glob there.

```bash
uv sync --locked --all-groups --extra mcp
uv run --extra mcp ruff format --check src tests scripts
uv run --extra mcp ruff check .
uv run --extra mcp mypy src tests scripts
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v
uv run --group docs --extra mcp python scripts/build_docs.py
test -f site/index.html
test -f site/api/agent_search_gateway.html
uv build
```

Expect clean formatting, lint and strict typing, the complete offline suite passing, both documentation pages and fresh sdist and wheel. Resolve or account for every difference from the baseline, including newly skipped tests. The following reproduces the two wheel checks in isolated tool directories. Run it from the worktree root.

```bash
uv run --extra mcp python - <<'PY'
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

wheel, = Path("dist").glob("*.whl")
for mode in ("base", "mcp"):
    with TemporaryDirectory(prefix="asg-wheel-") as scratch:
        tools = Path(scratch) / "tools"
        binaries = Path(scratch) / "bin"
        env = dict(os.environ, UV_TOOL_DIR=str(tools), UV_TOOL_BIN_DIR=str(binaries))
        requirement = str(wheel.resolve())
        if mode == "mcp":
            requirement = "agent-search-gateway[mcp] @ " + wheel.resolve().as_uri()
        subprocess.run(["uv", "tool", "install", requirement], env=env, check=True)
        python = tools / "agent-search-gateway" / "bin" / "python"
        subprocess.run(
            [str(python), "tests/mcp/wheel_smoke.py", "--mode", mode, "--bin-dir", str(binaries)],
            env=env,
            check=True,
        )
PY
```

Expect `base wheel smoke passed` and `mcp wheel smoke passed`. Retain the Linux Python 3.11–3.14 and macOS 3.12 test matrix, dependency audit, sensitive URL checks, secret scan, package and docs checks. Record actual CI results separately from local evidence. No tag, version bump, package upload or deployment is part of this plan.

## Review checklist

| Requirement or prior fix | Tasks and evidence |
|---|---|
| Architecture Sections 3.1–3.2, error handling Sections 2–4, testing Section 4. Selection, isolation and correct cost (#88, #120, #131, #146) | 1–5, 11–14, 19–24, 28. Preserve exact selectors, all-entry validation, known-error/no-call snapshots, ordered repeated arrays, explicit models and the single configured default. |
| Architecture Sections 3.3, 3.7 and testing Section 3. Registry ownership, discovery and response tolerance (#43, #44, #46, #49, #56, #59, #108, #117, #132, #141) | 4–10, 16, 28. Check the independent 108 base cases, branch and transport variants, no implicit extraction and one unfamiliar registration across clients. |
| Architecture Section 3.4 and error handling Section 5. Recall, branches, credentials and retries (#27, #47, #48, #55, #73, #77, #79, #93, #99, #101, #102, #104, #106, #107, #112, #144) | 6–10, 12–14, 16–19, 21, 27–28. Verify late contributions, deadline and cancellation behavior, branch and attempt counts and lazy decoding. |
| Architecture Section 3.5, error handling Section 6, testing Sections 2 and 5. Identity, OA and admission (#4, #51, #74, #95, #120, #134, #144) | 15–19, 23, 26–27. Compare the exact five rows, DOI count, initial and final P state, collisions, cleanup and post-failure admissions. |
| Architecture Sections 4–5, error handling Section 7. Direct Fetch, deferred processing and singleflight (#10, #45, #112, #123, #128) | 19–24, 26–27. Preserve all Fetch outcomes, focus placement, caller sharing, terminal reuse and release before Judge. |
| Error handling Section 8 and testing Sections 5–6. Model and Agent privacy, budgets and lifetime (#8, #50, #54, #90, #95, #104, #126) | 11–14, 16–17, 21, 25, 28. Inspect actual bodies or argv separately from all diagnostic surfaces. Keep usable output intact. |
| Architecture Sections 3.6 and 6, testing Sections 1, 6–7. Frontends, packaging, Doctor and status (#9, #40, #108, #115, #138) | 15, 19–25, 29–31. Check rejected legacy inputs, migration ledger, current docs, strict transports, both installed modes and management independence. |

Record revision, commands, interpreter, active and skipped coverage, surviving assertion mappings, deliberate removals and deviations. Include exact Search and Fetch observations from Task 27 and zero-cost evidence from Task 14. Treat a lost source, changed cache transition, new charge, leaked value or missing retained assertion as a defect to investigate before reporting completion.
