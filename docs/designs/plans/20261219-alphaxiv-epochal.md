# alphaXiv and Epochal Implementation Plan

**Goal:** Add opt-in alphaXiv academic Search and paper-only Fetch plus Epochal Live Web Search and Fetch to the existing CLI and MCP workflows, preserving provider isolation, quota accounting and result contracts.

**Architecture:** [docs/designs/architectures/20261219-alphaxiv-epochal.md](../architectures/20261219-alphaxiv-epochal.md)

**Error handling:** [docs/designs/error-handlings/20261219-alphaxiv-epochal.md](../error-handlings/20261219-alphaxiv-epochal.md)

**Testing:** [docs/designs/testings/20261219-alphaxiv-epochal.md](../testings/20261219-alphaxiv-epochal.md)

---

## Starting point

Work in `design-alphaxiv-epochal-20261219`. Paths and line numbers use design commit `b6a3307df6d8aeca88ac17d9d32b6678a9170d21` over v10.0.0 (`a630a16`). Follow the named symbols when line numbers move. Keep existing user files, other worktrees and running daemons untouched. Commit only files belonging to these tasks.

With keywords `["RAG", "open-domain QA"]` and question `Which RAG methods improve open-domain QA?`, two selected Search providers yield two logical invocations and three tool or REST calls on the first attempt. No body is fetched at this point.

| Request for one entry per provider | alphaXiv lookup | alphaXiv discovery | Epochal Search |
|---|---|---|---|
| Keywords | `{"query":"RAG open-domain QA"}` | Skip | Same expression as lookup |
| Question | Skip | Skip | Supplied question |
| Both | Same lookup | Original two terms, question and explicit effort | Supplied question |
| Neither | No dispatch | `empty_query` at the daemon | No dispatch |

## Change map

| Work | Ownership |
|---|---|
| 1–3 | Carry an immutable tuple through the existing binder, reuse the active Search requirement check, and carry a URL predicate to the Fetch scheduler. Keep all three changes independent of vendor names. |
| 4–5 | `src/agent_search_gateway/providers/web/epochal.py` owns both Live JSON operations and native field checks. |
| 6–7 | `src/agent_search_gateway/providers/_alphaxiv_mcp.py` owns authenticated outbound calls and strict framing. `tests/support/alphaxiv.py` records tool calls for the parser, binding and documentation tests. |
| 8–9 | `src/agent_search_gateway/providers/web/alphaxiv.py` owns URL eligibility and extracted paper text. |
| 10–12 | `src/agent_search_gateway/providers/academic/alphaxiv.py` owns Search options, binding, paper mapping and branch settlement. |
| 13 | Verify the real transport and pool contracts, including privacy and cancellation, before enabling either integration. |
| 14–15 | Append the registrations. Extend the independent operation, input, decoding, template and cost inventories in the same increment as each provider. |
| 16–19 | Exercise effective settings, public examples, the installed clients, paper merging and the URL state machine. |
| 20 | Validate the opt-in evidence checks offline. Run the final verification procedure and report outstanding uncertainties. |

Keep `src/agent_search_gateway/providers/http.py`, `src/agent_search_gateway/credential_pool.py`, the paper aggregator, OA resolver, result writer, public protocol, inbound MCP server and You.com implementation as existing boundaries. No new dependencies, commands, selection policy, quota sharing, ranking pass, model query generation, translation, automatic PDF downloads, account checks, Time Portal or version change. Leave [#119](https://github.com/Dingxingdi/agent-search-gateway/issues/119) and [#151](https://github.com/Dingxingdi/agent-search-gateway/issues/151) separate.

## Test procedure

Run from the worktree root in Bash. Check the branch, ancestry and pending changes before edits. When using a fresh shell, define `asg_pytest` again or substitute the exact command in its body. Use a short temporary home for Unix sockets.

```bash
git branch --show-current
git merge-base --is-ancestor b6a3307df6d8aeca88ac17d9d32b6678a9170d21 HEAD
uv --version
export UV_PROJECT_ENVIRONMENT=.venv
uv sync --locked --all-groups --extra mcp
asg_pytest() {
  WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --group dev --extra mcp python -m pytest "$@"
}
```

Expect the task branch, successful ancestry check and locked environment. Repeat the [20-file baseline](../testings/20261219-alphaxiv-epochal.md#recorded-pre-change-baseline) before editing. The planning run on 2026-12-19 at `b6a3307` used the exact offline command in that section, uv 0.12.1 and CPython 3.12.3. All 1,827 cases passed in 13.46 s. This measures existing behavior only. The offline flag assumes a populated cache.

For each task, use the named first test as the entry point. Add the other cases one behavior at a time, repeating Steps 1–5. Record the failing assertion and cause before the corresponding change. The Step 4 command reruns the new case with its neighbors, then the entire offline suite. Expect both runs to pass, with live tests collected and skipped. Treat import, collection, environment and syntax errors as setup defects. For a brand-new module, keep its first import local to the behavior test, distinguish just the missing component from broken transitive imports, and verify the actual request or outcome once it exists. Keep already passing invariants as regression checks. Never weaken them to manufacture a failure.

Use synthetic credentials and `httpx.MockTransport` under a real `HttpExecutor`. Assert from the captured transport outside branch tasks so swallowed mock assertions cannot masquerade as partial success. Restrict mocks to I/O, clocks and observation. Use event barriers with bounded waits for interleavings. Use a fresh response per attempt. Keep expected payloads independent of production builders and compare JSON types strictly, including Booleans. No test-only production hooks.

## Evidence needed for alphaXiv parsing

Review the [MCP contract](https://www.alphaxiv.org/docs/mcp) and [arXiv identifiers](https://info.arxiv.org/help/arxiv_identifier.html) before Tasks 6–12. The public contract gives the structure of successful lists and describes single-line outcomes without specifying their exact wording. It does not verify a particular authenticated exchange.

- Store only minimal sanitized layouts and their provenance. Label each as documented, synthetic or verified against an authenticated response. Use synthetic paper prose, never real bodies, keys, raw user prompts or unredacted envelopes. Keep verified variants, including negative outcomes, under separate case names in the relevant tool fixture. Record provenance in `tests/fixtures/providers/alphaxiv/contract.md`.
- Build the deterministic cases first. Before finalizing a literal no-match or missing-body rule, match it to a verified whole response for that exact tool. Keep unknown Search output a typed failure. Do not guess English strings or classify every one-line paper as missing.
- Use Task 20's gated checks to verify the actual handshake, message boundaries and both positive branches. Reuse existing verified samples or a separately targeted opt-in observation for negative formats when available. Do not repeatedly query for a particular outcome. Mark unavailable formats unverified and report the remaining risk. Feed verified differences back into the relevant failing fixture before adjusting the parser. Keep unrelated tasks moving.

## Shared Search and Fetch behavior

### Task 1: Preserve keyword boundaries alongside the existing expression

**Files:**

- Modify: `src/agent_search_gateway/providers/search_inputs.py:10-20`
- Modify: `src/agent_search_gateway/provider_options.py:38-45`
- Modify: `src/agent_search_gateway/orchestrators/search_plan.py:192-211`
- Test: `tests/orchestrators/test_search_plan.py:482-517`
- Test: `tests/providers/test_search_inputs.py:201-208`
- Read: `src/agent_search_gateway/search_request.py:25-32,61-80`

- [ ] **Step 1: Write the failing test**

Pass `[" RAG ", "open-domain QA", "RAG"]` through `parse_search_request` and `prepare_plan` with an unfamiliar recording binder. Assert it sees `("RAG", "open-domain QA", "RAG")`, the unchanged joined expression and trimmed question. Add a second request whose single term produces the same expression. Check inner whitespace, quotes, operators, Unicode, omission and the existing two-argument constructors. Confirm `repr` of inputs, options and bound calls hides all text.

- [ ] **Step 2: Run the test to verify it fails**

```bash
asg_pytest -q tests/orchestrators/test_search_plan.py::test_planner_preserves_keyword_boundaries
```

The binder currently receives only the joined expression and question, so it cannot distinguish the two tuples.

- [ ] **Step 3: Implement the smallest change**

```text
Append keywords: tuple[str, ...] | None = field(default=None, repr=False)
    to SearchInputs and after branch_queries on PreparedOptions.
prepare_plan keeps the exact terms join and builds
    SearchInputs(terms, request.question, keywords=request.keywords).
Keep BoundSearch(query, options) and existing binders unchanged.
Only the new academic binder will copy keywords into its own prepared state.
```

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
asg_pytest -q tests/orchestrators/test_search_plan.py tests/providers/test_search_inputs.py tests/providers/test_search_input_matrix.py && asg_pytest -q
```

- [ ] **Step 5: Refactor with passing tests**

Keep normalization in `parse_search_request`. Remove any second split or public schema change. Run `asg_pytest -q` again. Expect the focused case and both offline runs to pass with only the usual opt-in skips.

### Task 2: Require configured academic Search settings only when active

**Files:**

- Modify: `src/agent_search_gateway/config.py:277-319,378-385,593-620`
- Test: `tests/unit/test_config_provider_options.py:95-140,417-442`
- Read: `src/agent_search_gateway/provider_options.py:19-36,401-432`
- Read: `src/agent_search_gateway/providers/academic/registry.py:16-30`

- [ ] **Step 1: Write the failing test**

Register a synthetic `AcademicProviderRegistration` with `OperationPolicy(required_defaults=("difficulty",))`. Give it valid credentials and no Search object. Expect `ConfigFailure` with `config_error` and the complete missing path. Repeat with an empty Search table. Disabled omission must succeed, a supplied invalid value must fail even if disabled, and a valid override must never repair a missing or invalid configured requirement. Keep Linkup and OA controls.

- [ ] **Step 2: Run the test to verify it fails**

```bash
asg_pytest -q tests/unit/test_config_provider_options.py::test_enabled_academic_search_requires_configured_default
```

The academic path strips required keys for structural checks and currently lacks the Web path's activation check. Expect a missing exception.

- [ ] **Step 3: Implement the smallest change**

```text
Extract the enabled Search policy check from _resolve_one_web_provider.
After _resolve_extra_body, if Search is enabled and the policy exists:
    missing = policy.missing_default(extra_body.get("search", {}))
    if present, raise _config_error with {label}.extra_body.search.{missing}.
Call it at the original Web site and for enabled AcademicProviderRegistration
    in _resolve_academic_entry, before resolving members. Exclude OAResolverRegistration.
Keep _config_policy, per-layer checks, transport validation and error ordering.
```

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
asg_pytest -q tests/unit/test_config_provider_options.py tests/unit/test_config_academic_providers.py tests/doctor/test_config.py && asg_pytest -q
```

- [ ] **Step 5: Refactor with passing tests**

Use one policy-based check and no test for a provider name. Preserve Linkup's exact error path. Run `asg_pytest -q` again. Expect all offline tests to pass.

### Task 3: Decline unsupported URLs before allocating Fetch capacity

**Files:**

- Modify: `src/agent_search_gateway/providers/registry.py:17-36`
- Modify: `src/agent_search_gateway/providers/pooled.py:46-62,135-159`
- Modify: `src/agent_search_gateway/runtime.py:514-543`
- Modify: `src/agent_search_gateway/scheduler/fetch.py:45-102`
- Test: `tests/scheduler/test_fetch_capacity.py:53-110,602-650`
- Test: `tests/runtime/test_provider_options.py:46-124`
- Test: `tests/orchestrators/test_url_fetch_admission.py:84-177`
- Read: `src/agent_search_gateway/orchestrators/fetch.py:37-52,98-123,143-168`

- [ ] **Step 1: Write the failing test**

Use a first provider declining the URL and a second provider with no predicate. Count budget construction, reservations, capacity waits, permits and sends. Only the second may have any. With all declining, expect `NO_URL_FETCH_PROVIDERS` before selection and `NEED_FETCH` on a subsequent attempt. Exercise a custom Web registration through `Runtime.build`. Check that an invalid override for a declining provider still fails before store access. Warm READY and UNAVAILABLE records need no eligibility check.

- [ ] **Step 2: Run the test to verify it fails**

```bash
asg_pytest -q tests/scheduler/test_fetch_capacity.py::test_ineligible_provider_spends_no_selection_budget
```

Currently each provider gets a budget and the first ready provider can take the job even if it declares itself ineligible.

- [ ] **Step 3: Implement the smallest change**

```text
Append supports_url: Callable[[NormalizedURL], bool] | None = None to WebProviderRegistration.
Pass the callback by keyword when Runtime constructs PooledWebProvider.
Add an optional keyword to _PooledProvider.__init__ and store the callback as _supports_url. Expose supports_url(url)
    on PooledWebProvider, defaulting to True when the callback is absent.
In fetch_until_accepted after preparing options, evaluate the optional predicate
    with getattr(provider, "supports_url", None) for legacy providers.
Build _Candidate(provider, SelectionBudget(...)) only for eligible providers in order.
If the initial list is empty, raise ExecutionFailure(ErrorCode.NO_URL_FETCH_PROVIDERS, fixed_message).
Keep the existing while loop, exhausted-outcome precedence and wait cleanup intact.
```

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
asg_pytest -q tests/scheduler/test_fetch_capacity.py tests/scheduler/test_fetch_outcomes.py tests/runtime/test_provider_options.py tests/orchestrators/test_url_fetch_admission.py && asg_pytest -q
```

- [ ] **Step 5: Refactor with passing tests**

Leave `provider_names` and `prepare_fetch_options` unfiltered. Keep `ReservableFetchProvider` unchanged so existing doubles remain valid. Keep vendor rules out of the scheduler. Run `asg_pytest -q` again. Expect all offline tests to pass.

## Epochal Live REST

### Task 4: Send one metadata-only Epochal Live Search

**Files:**

- Create: `src/agent_search_gateway/providers/web/epochal.py`
- Create: `tests/providers/web/test_epochal.py`
- Create: `tests/fixtures/providers/epochal/search.json`
- Test: `tests/providers/test_provider_response_decoding.py:81-117`
- Read: `src/agent_search_gateway/providers/web/common.py:24-56,125-170,259-297`
- Read: `src/agent_search_gateway/orchestrators/search.py:381-525`
- Docs: `https://docs.epochal.com/docs/search`

- [ ] **Step 1: Write the failing test**

Bind with `prefer_question` and exercise the real adapter against a configured prefix ending in a slash. Expect one authenticated POST with only `{"query": ...}`, ranked URL/title/snippet hits, and empty body fields even when the source supplies text, entities or billing details. Exercise 1, 1,000 and 1,001 Unicode characters. Overlength must fail just this invocation before HTTP. Test `num_results` at 1, 10, 11 and 20, `max_snippet_characters` at 1 and 10,000, and neighbors, floats, strings and Booleans on each layer.

- [ ] **Step 2: Run the test to verify it fails**

```bash
asg_pytest -q tests/providers/web/test_epochal.py::test_search_sends_only_the_bound_query_by_default
```

There is no Epochal operation to send the expected minimal payload. A default count, a truncated query or admitting incidental text must also fail the assertion.

- [ ] **Step 3: Implement the smallest change**

```text
Define EpochalAdapter(*, name, api_url, secret: SecretValue, http_executor: JsonRequester).
Give search_policy protected gateway inputs, include_text even when false, response
    controls and OUT_OF_BAND_ACTIONS. Validate only supplied integer limits with type(x) is int.
async search(query: str, *, effective_options: PreparedOptions | None = None) -> list[KeywordSearchHit]:
    reject blank or length outside 1..1000 with a fixed execution failure
    use prepared values or prepare_options(search_policy, {}, {})
    request_json POST endpoint(api_url, "/v1/search"), stage="search", x-api-key,
        compose_parameters({"query": query}, values), preview_bodies=False,
        private_options=True, inherit_client_defaults=False
    read standard ResponseContext.payload in diagnostics and reuse the executor result
    reject declared errors or an invalid object/results array using fixed safe failures
    use keyword_hits_from_results with the adapter logger, leaving URL staging to Search
```

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
asg_pytest -q tests/providers/web/test_epochal.py tests/providers/test_provider_response_decoding.py tests/orchestrators/test_keyword_search_pipeline.py && asg_pytest -q
```

- [ ] **Step 5: Refactor with passing tests**

Check `wire_decode_counts` is `[1]` even at DEBUG. Cover missing/null/wrong results, malformed root/JSON, declared error, valid empty, mixed and all-rejected arrays. Preserve title fallback, wrapper handling and atomic staging of a nonblank but invalid URL. Keep native optional passthrough and forbid core overrides. Run `asg_pytest -q` again. Expect all offline tests to pass.

### Task 5: Distinguish an Epochal page failure from a readable body

**Files:**

- Modify: `src/agent_search_gateway/providers/web/epochal.py`
- Create: `tests/fixtures/providers/epochal/fetch.json`
- Test: `tests/providers/web/test_epochal.py`
- Test: `tests/providers/test_provider_response_decoding.py:81-117`
- Read: `src/agent_search_gateway/providers/web/common.py:59-89,300-313`
- Docs: `https://docs.epochal.com/docs/fetch`

- [ ] **Step 1: Write the failing test**

Return HTTP 200 with `status="error"`, a convincing `content` value and `page_error.http_status_code=503`. With a multi-attempt policy expect one send, a typed failure and zero Judge or store input. Test missing/unknown status, contradictory success plus error, malformed JSON, missing/non-string/blank content and invalid UTF-8 including an escaped lone surrogate. Check live, cached, stale and truncated successes preserve whitespace and the requested URL even if `final_url` differs.

- [ ] **Step 2: Run the test to verify it fails**

```bash
asg_pytest -q tests/providers/web/test_epochal.py::test_fetch_rejects_page_error_despite_deceptive_content
```

A success determined by HTTP status or content alone would return the deceptive page. Require an explicit success envelope.

- [ ] **Step 3: Implement the smallest change**

```text
Add fetch_policy protecting url, urls, response controls and out-of-band operations.
Check supplied max_characters with the same integer validator, range 1..1000000.
Protect the gateway query, question, keywords, target and include_text across both operations.
async fetch(url: NormalizedURL, *, effective_options: PreparedOptions | None = None) -> URLFetchCandidate:
    POST endpoint(api_url, "/v1/fetch"), stage="fetch", with the same private JSON settings
    compose_parameters({"url": str(url)}, values) includes no omitted limits
    reject declared errors, page_error or any status other than "success"
    require a nonblank UTF-8-encodable content string, keep the original value
    return URLFetchCandidate(content, content)
Classify JSON responses via the shared context. Keep page faults out of HTTP retry decisions.
```

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
asg_pytest -q tests/providers/web/test_epochal.py tests/providers/test_provider_response_decoding.py tests/orchestrators/test_url_fetch_flow.py && asg_pytest -q
```

- [ ] **Step 5: Refactor with passing tests**

Share the two private request paths where identical. Test omitted, 1, 1,000,000, 0, 1,000,001, non-integer and Boolean limits, private diagnostics, exact auth and one decode. Leave caching, freshness, pricing and retries outside the adapter. Run `asg_pytest -q` again. Expect all offline tests to pass.

## alphaXiv outbound MCP

### Task 6: Frame authenticated alphaXiv calls and correlate replies

**Files:**

- Create: `src/agent_search_gateway/providers/_alphaxiv_mcp.py`
- Create: `tests/providers/test_alphaxiv_mcp.py`
- Create: `tests/support/alphaxiv.py`
- Create: `tests/fixtures/providers/alphaxiv/contract.md`
- Read: `src/agent_search_gateway/providers/http.py:235-349,517-589,882-925`
- Read: `src/agent_search_gateway/providers/web/_youcom_mcp.py:14-81`
- Docs: `https://www.alphaxiv.org/docs/mcp`

- [ ] **Step 1: Write the failing test**

Use an injected executor and two overlapping requests on the same test endpoint. The recorder reads `params.name`, `params.arguments` and `id`, echoes the ID, and releases replies in reverse order. Test ordinary JSON and SSE with valid notifications followed by a terminal reply. Verify one POST per tool, unique IDs across logical calls, protocol version, Bearer sentinel, exact JSON types and no inherited query, cookies, auth or extra headers. Record protocol setup separately if required by verified evidence.

- [ ] **Step 2: Run the test to verify it fails**

```bash
asg_pytest -q tests/providers/test_alphaxiv_mcp.py::test_stateless_call_matches_only_its_own_reply
```

No shared alphaXiv call can yet recover the correct text for two independent IDs on one endpoint. The You.com codec uses a different revision and payload contract.

- [ ] **Step 3: Implement the smallest change**

```text
Define private call_tool(executor: HttpExecutor, *, api_url: str, secret: SecretValue,
    stage: str, tool: ToolName, arguments: Mapping[str, object]) -> str as async.
ToolName permits lookup_paper, discover_papers and get_paper_content only.
Build one fresh JSON-RPC 2.0 string id per call and fixed tools/call params {name, arguments}.
POST the full configured URL with Bearer auth, application/json body,
    Accept: application/json, text/event-stream and MCP-Protocol-Version: 2025-11-25.
Use executor.request_json(response_decoder=decode_for_this_id,
    max_response_bytes=8 * 1024 * 1024, preview_bodies=False,
    private_options=True, inherit_client_defaults=False).
Return validated text in block order, preserving paper whitespace and observed boundaries.
Do not read ResponseContext.payload in custom mode or create a session, SDK client or retry loop.
```

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
asg_pytest -q tests/providers/test_alphaxiv_mcp.py tests/providers/test_bounded_http_executor.py tests/providers/web/test_youcom.py && asg_pytest -q
```

- [ ] **Step 5: Refactor with passing tests**

Keep `HttpExecutor` as the helper type. The narrower `AcademicHttpExecutor` protocol lacks the custom decoder parameters. Keep the recorder's expected arguments independent of production and preserve multiple attempts per ID. Document sample provenance and leave the inbound MCP dependency optional. Run `asg_pytest -q` again. Expect all offline tests to pass.

### Task 7: Reject incomplete, oversized and ambiguous MCP responses

**Files:**

- Modify: `src/agent_search_gateway/providers/_alphaxiv_mcp.py`
- Test: `tests/providers/test_alphaxiv_mcp.py`
- Test: `tests/providers/test_provider_response_decoding.py:574-617`
- Read: `tests/providers/test_bounded_http_executor.py:36-84,368-408,489-529,738-765`
- Read: `src/agent_search_gateway/providers/http.py:143-170,853-925`

- [ ] **Step 1: Write the failing test**

Send a valid SSE result, then a second terminal response. Expect protocol failure even if the first has usable text. Add LF and CRLF, multi-line data, comments, valid notifications, incomplete final event, notification-only, malformed JSON, missing/wrong ID or revision, mixed result/error, invalid error objects, unsupported blocks/media/encoding, invalid UTF-8, non-Boolean `isError` and plausible text beside a declared error. Exercise a buffered and streamed exact 8 MiB success and a one-byte overflow after a valid prefix.

- [ ] **Step 2: Run the test to verify it fails**

```bash
asg_pytest -q tests/providers/test_alphaxiv_mcp.py::test_rejects_second_terminal_reply_after_valid_sse_result
```

An early-return decoder could publish the first frame. Require one complete matching result and a closed stream, with no partial text on failure.

- [ ] **Step 3: Implement the smallest change**

```text
Select JSON or SSE from the media type. Decode bytes strictly and reject invalid JSON.
For SSE, join data lines per completed event and separate valid notifications.
Validate all envelopes, requiring jsonrpc="2.0", matching terminal ID,
    exactly one terminal reply and exactly one of result or error.
For a valid RPC error or true tool error, raise ProviderResponseFailure with
    retryable=False and fixed diagnostics, ignoring any plausible text.
For malformed envelopes, flags, blocks or absent text, raise ProtocolFailure.
Validate strings as UTF-8. Translate parser exceptions outside the catch block.
Let the bounded executor enforce identity encoding, total bytes, deadline and close.
```

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
asg_pytest -q tests/providers/test_alphaxiv_mcp.py tests/providers/test_bounded_http_executor.py tests/providers/test_provider_response_decoding.py && asg_pytest -q
```

- [ ] **Step 5: Refactor with passing tests**

Use `json_decode_calls` to verify no standard JSON decode for the custom codec. Cover overflow causing member failover and zero decoder calls on overflow. Keep the HTTP success size limit and stream ownership in the executor. Run `asg_pytest -q` again. Expect all offline tests to pass.

## alphaXiv paper Fetch

### Task 8: Recognize paper URLs without consulting the network

**Files:**

- Create: `src/agent_search_gateway/providers/web/alphaxiv.py`
- Create: `tests/providers/web/test_alphaxiv.py`
- Read: `src/agent_search_gateway/url_normalization.py:33-49`
- Read: `src/agent_search_gateway/academic/normalization.py:55-85`
- Docs: `https://info.arxiv.org/help/arxiv_identifier.html`

- [ ] **Step 1: Write the failing test**

Normalize `https://arxiv.org/pdf/1706.03762v2.pdf` and check the adapter's pure predicate. Parameterize HTTP(S), exact hosts and www forms, `/abs/1706.03762` on both services and arXiv `/pdf/1706.03762` with and without version or PDF suffix. Reject a publisher PDF, DOI, ordinary page, lookalike/subdomain, userinfo, unexpected port, unrelated path, missing/invalid ID, extra component, encoded separator and nonempty query. Include alphaXiv `/pdf/` and arXiv `/abs/{id}.pdf` as negatives.

- [ ] **Step 2: Run the test to verify it fails**

```bash
asg_pytest -q tests/providers/web/test_alphaxiv.py::test_accepts_versioned_pdf_without_losing_the_version
```

Generic URL normalization alone accepts unrelated sites, and applying `normalize_arxiv_id` to the whole URL loses a version and misses suffixless PDFs.

- [ ] **Step 3: Implement the smallest change**

```text
Define AlphaXivFetchAdapter.supports_url(url: NormalizedURL) -> bool as a static method.
Split the normalized URL, require the exact approved authority and route.
Reject unexpected authority details and extra query data without decoding path separators.
Full-match the route and paper portion. Permit a .pdf suffix only on arXiv /pdf/.
Validate the isolated modern ID with normalize_arxiv_id and retain the requested spelling.
Admit another alphaXiv-native ID form only with verified paper-link evidence.
Use no HTTP, redirect resolution, search history, DNS, credential or URL-store lookup.
```

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
asg_pytest -q tests/providers/web/test_alphaxiv.py tests/unit/test_url_normalization.py tests/scheduler/test_fetch_capacity.py && asg_pytest -q
```

- [ ] **Step 5: Refactor with passing tests**

Keep the predicate deterministic and preserve the normalized request separately from canonical paper identity. Leave the shared URL and ID normalizers alone. Run `asg_pytest -q` again. Expect all offline tests to pass.

### Task 9: Retrieve only full extracted text for eligible papers

**Files:**

- Modify: `src/agent_search_gateway/providers/web/alphaxiv.py`
- Create: `tests/fixtures/providers/alphaxiv/content.json`
- Test: `tests/providers/web/test_alphaxiv.py`
- Test: `tests/providers/test_provider_response_decoding.py:574-617`
- Read: `tests/support/alphaxiv.py`
- Read: `src/agent_search_gateway/providers/contracts.py:32-36,75-83`

- [ ] **Step 1: Write the failing test**

Use a versioned public paper URL and a whitespace-sensitive text fixture. Assert a single `get_paper_content`, the exact URL with version, `fullText is True`, no report request and both candidate fields equal to the original paper. Reject `fullText` true and false, `url`, RPC controls and every nonempty Fetch option at config and request boundaries. Check an empty object, a direct unsupported call, a verified whole missing-paper or no-text response, blank/invalid text, a real paragraph mentioning that message and legitimate one-line prose.

- [ ] **Step 2: Run the test to verify it fails**

```bash
asg_pytest -q tests/providers/web/test_alphaxiv.py::test_fetch_uses_only_url_and_boolean_full_text
```

There is no usable full-text candidate yet. A missing-text notice, AI report substitute or rewritten version must never satisfy the test.

- [ ] **Step 3: Implement the smallest change**

```text
Implement AlphaXivFetchAdapter(*, name, api_url, secret: SecretValue, http_executor: HttpExecutor).
Attach fetch_policy with an empty-only validator. Preserve the existing fetch signature.
Reject an ineligible direct target before sending. Use call_tool(stage="fetch",
    tool="get_paper_content", arguments={"url": str(url), "fullText": True}).
Reject a verified whole missing-body message or unusable text as a typed execution failure.
Return URLFetchCandidate(text, text) without trimming, fetching another format or changing keys.
Pass all body acceptance decisions to the existing Fetch pipeline.
```

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
asg_pytest -q tests/providers/web/test_alphaxiv.py tests/providers/test_alphaxiv_mcp.py tests/providers/test_provider_response_decoding.py tests/orchestrators/test_url_fetch_flow.py && asg_pytest -q
```

- [ ] **Step 5: Refactor with passing tests**

Share the same predicate for direct guard and registration. Do not duplicate the transport, infer missing text from line count, or fall back to an abstract. Keep unverified message cases visible in the evidence log. Run `asg_pytest -q` again. Expect all offline tests to pass.

## alphaXiv academic Search

### Task 10: Bind academic effort and intact Search inputs

**Files:**

- Create: `src/agent_search_gateway/providers/academic/alphaxiv.py`
- Create: `tests/providers/academic/test_alphaxiv.py`
- Test: `tests/providers/test_search_inputs.py:201-208`
- Read: `src/agent_search_gateway/provider_options.py:346-439`
- Read: `src/agent_search_gateway/providers/pooled.py:63-85,201-210`
- Read: `src/agent_search_gateway/providers/academic/common.py:20-34`
- Docs: `https://www.alphaxiv.org/docs/mcp`

- [ ] **Step 1: Write the failing test**

Build `PooledAcademicProvider` with the adapter's binder and policy, a configured difficulty of 5 and one entry overriding it to 3. Use a question equal to the joined expression and two original terms. Assert the bound `query`, `goal`, `keywords` and `values` independently, including the untouched next entry. A terms-only binding keeps lookup, a question-only binding skips after validation. No reservation, writer or transport work may occur while binding.

- [ ] **Step 2: Run the test to verify it fails**

```bash
asg_pytest -q tests/providers/academic/test_alphaxiv.py::test_discovery_keeps_question_equal_to_joined_terms
```

The generic binders neither carry a discovery tuple nor preserve the secondary question under all conditions needed here.

- [ ] **Step 3: Implement the smallest change**

```text
Define AlphaXivProvider.name = "alphaxiv" and search_policy with required_defaults=("difficulty",).
Reserve query, queries, keywords, question, url, fullText, SEARCH_RESPONSE_CONTROLS,
    tool/name variants, JSON-RPC envelope, arguments, _meta, protocol and session controls.
Use existing authentication/endpoint/header checks. Also reject accept, content-type,
    MCP protocol, method, name and session headers, including alternate spellings.
Keep JSON body policies free of query_paths so optional query overflow logic cannot drop goal.
When present, difficulty is a finite int or float in [1,10], excluding bool.
prioritize accepts "default", "historical", "recency" or "popular" when supplied.
Validate published_after and published_before as exact YYYY-MM-DD strings with real
    calendar dates. Require after <= before on the effective pair. Never inject a date.
bind_search(inputs, options, policy) -> BoundSearch | None:
    require prepared options. Skip if inputs.terms is absent.
    return BoundSearch(inputs.terms, replace(options, keywords=inputs.keywords,
        goal=inputs.question, private=True)) without calling distinct_goal or splitting terms.
```

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
asg_pytest -q tests/providers/academic/test_alphaxiv.py tests/providers/test_search_inputs.py tests/unit/test_config_provider_options.py && asg_pytest -q
```

- [ ] **Step 5: Refactor with passing tests**

Test 1, 5, 10, 4.5, neighboring invalid values, strings, null, infinities, NaN and Booleans. Include a leap day, noncanonical dates, equal bounds, reversed overlay and invalid config repaired by an override. Use `OperationPolicy.validate` for supplied fields and `required_defaults` for presence. Preserve ordinary native options separately from bound data. Run `asg_pytest -q` again. Expect all offline tests to pass.

### Task 11: Map one alphaXiv lookup to stable paper records

**Files:**

- Modify: `src/agent_search_gateway/providers/academic/alphaxiv.py`
- Create: `tests/fixtures/providers/alphaxiv/lookup.json`
- Test: `tests/providers/academic/test_alphaxiv.py`
- Read: `tests/support/alphaxiv.py`
- Read: `src/agent_search_gateway/providers/academic/common.py:81-151`
- Read: `src/agent_search_gateway/providers/contracts.py:38-56`
- Read: `src/agent_search_gateway/academic/normalization.py:55-85,160-177`
- Read: `src/agent_search_gateway/academic/aggregator.py:123-201,359-434`

- [ ] **Step 1: Write the failing test**

Call the bound provider with multiple keywords and no question. Send back a ranked, sanitized lookup list with an exact match, a versioned paper, a bad record and a second good record. Assert only `{"query":"RAG open-domain QA"}` reaches one lookup even with discovery settings present. Reuse a local handle for two different papers in independent replies. Check that IDs stay distinct and a verified arXiv identity merges across versions.

- [ ] **Step 2: Run the test to verify it fails**

```bash
asg_pytest -q tests/providers/academic/test_alphaxiv.py::test_lookup_uses_one_expression_and_stable_link_identity
```

The provider cannot yet turn a lookup text block into ranked `PaperSearchHit` values. Splitting on words, using a rank or carrying a discovery setting into the call must fail.

- [ ] **Step 3: Implement the smallest change**

```text
Implement AlphaXivProvider(executor: HttpExecutor, *, api_url: str, api_key: SecretValue).
async search(query: str, *, effective_options: PreparedOptions | None = None) -> list[PaperSearchHit]:
    require the resolved configured options. Never synthesize effort.
    use call_tool(stage="paper_search", tool="lookup_paper", arguments={"query": query})
    classify verified whole-tool no-match as [] and unknown layout as protocol_failure
    parse only recognized entries, then map_paper_candidates(name, items, map_item, logger=...)
map_item returns (PaperSearchHit | None, fixed_reason):
    require nonblank title, genuine paper landing and stable identity
    prefer verified canonical link ID over a rank or local handle, preserve landing URL
    set source="alphaxiv" and source_id, use arxiv_id only for verified arXiv works
    retain explicit bibliographic data and dates. Leave missing optional values at hit defaults.
```

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
asg_pytest -q tests/providers/academic/test_alphaxiv.py tests/providers/academic/test_arxiv.py tests/orchestrators/test_paper_search_pipeline.py && asg_pytest -q
```

- [ ] **Step 5: Refactor with passing tests**

Keep opaque IDs source-local. Count missing titles, invalid links and missing identities separately. A recognized all-rejected collection returns `[]` with counts. Unrecognized text, including quota notices, fails. Avoid per-hit lookups, guessed PDF links and new public identifiers. Run `asg_pytest -q` again. Expect all offline tests to pass.

### Task 12: Run discovery and lookup together and settle in fixed order

**Files:**

- Modify: `src/agent_search_gateway/providers/academic/alphaxiv.py`
- Create: `tests/fixtures/providers/alphaxiv/discovery.json`
- Test: `tests/providers/academic/test_alphaxiv.py`
- Read: `tests/support/alphaxiv.py`
- Read: `src/agent_search_gateway/providers/web/zhihu.py:139-199`
- Read: `src/agent_search_gateway/orchestrators/search.py:201-226`
- Read: `src/agent_search_gateway/credential_pool.py:208-274`
- Read: `src/agent_search_gateway/concurrency.py:16-27`

- [ ] **Step 1: Write the failing test**

Hold both requests behind events until both have started under one member. Complete in both orders. Require separate IDs, one lookup, one discovery and identical discovery-first hits before aggregation. For `["RAG", "open-domain QA"]` check the exact two-element JSON array, supplied question, configured or overridden effort and only explicitly supplied optional fields. Repeat with a single phrase, equal question, quotes, Unicode, duplicates and operators. A preview, organization list and vote count must leave `abstract`, `authors` and `citation_count` unset.

- [ ] **Step 2: Run the test to verify it fails**

```bash
asg_pytest -q tests/providers/academic/test_alphaxiv.py::test_both_inputs_start_two_tools_and_return_discovery_first
```

Lookup alone never reaches the discovery barrier. A serialized implementation times out at the barrier and a completion-order reducer returns inconsistent hits.

- [ ] **Step 3: Implement the smallest change**

```text
If only terms are supplied, keep the direct lookup path.
When both inputs are supplied, require the preserved nonempty tuple and compose
    {"keywords": list(options.keywords), "question": options.goal} with options.values.
Start discovery and lookup as sibling tasks inside the same academic member.
Parse discovery's own verified list or empty response. Reuse only common paper mapping.
Collect typed branch outcomes independently, wait for both, reduce discovery then lookup.
If any branch completes (including []), append its hits and log each failed sibling once.
If all fail, propagate one sanitized execution failure in stable branch order.
On cancellation, cancel pending children once, shield the join through repeated cancellation,
    then re-raise. Release the member only after all branch finalizers finish.
```

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
asg_pytest -q tests/providers/academic/test_alphaxiv.py tests/providers/web/test_zhihu.py tests/providers/web/test_baiduqianfan.py tests/runtime/test_credential_pool.py && asg_pytest -q
```

- [ ] **Step 5: Refactor with passing tests**

Test all pairs of hits, verified empty and failure. Include both directions of empty plus failure, lookup-only failure, all failed, parser drift and one partial-failure event. Use independent no-match recognizers by tool. Keep the existing coordinator and pool responsible for publication and member selection. Run `asg_pytest -q` again. Expect all offline tests to pass.

## Recovery and diagnostics

### Task 13: Verify physical attempts, cleanup and private diagnostics

**Files:**

- Test: `tests/providers/academic/test_alphaxiv.py`
- Test: `tests/providers/test_alphaxiv_mcp.py`
- Test: `tests/providers/web/test_alphaxiv.py`
- Test: `tests/providers/web/test_epochal.py`
- Test: `tests/observability/test_provider_option_privacy.py:191-319,390-538,668-704`
- Modify: `src/agent_search_gateway/providers/_alphaxiv_mcp.py`
- Modify: `src/agent_search_gateway/providers/academic/alphaxiv.py`
- Modify: `src/agent_search_gateway/providers/web/alphaxiv.py`
- Modify: `src/agent_search_gateway/providers/web/epochal.py`
- Read: `tests/runtime/test_credential_pool.py:16-147,362-401`
- Read: `src/agent_search_gateway/providers/diagnostics.py:102-184`
- Read: `src/agent_search_gateway/rate_limit.py:66-92,154-183`

- [ ] **Step 1: Write the failing test**

Have discovery return a reflected tool error while lookup succeeds. Use distinct markers for credentials, input, option, RPC text, headers and body. Check raw DEBUG fields, rendered logs, failure args, diagnostics, causes and contexts. Require branch, counts, safe category/reason and timing without raw messages or body previews. Repeat with no overrides on both Web adapters, a second credential, a throwing diagnostic extractor and cancellation. Inspect legitimate success content separately.

- [ ] **Step 2: Run the test to verify it fails**

```bash
asg_pytest -q tests/observability/test_provider_option_privacy.py::test_alphaxiv_partial_failure_preserves_only_safe_branch_diagnostics
```

Catch any lost branch classification, retained marker or unexpected replay. If the earlier adapter tasks already satisfy a check, keep that check as evidence and make no speculative edits.

- [ ] **Step 3: Implement the smallest change**

```text
Use existing invocation and credential context, fixed tool labels and local reasons.
Filter diagnostic_fields_from_failure(..., private_options=True) and safe_failure_reason.
Keep provider_partial_failure, candidate counts, elapsed time and HTTP attempt events.
Never interpolate remote prose or chain parser exceptions into public execution failures.
For both transports use private_options=True and preview_bodies=False on every attempt.
Use only HttpExecutor for same-member retry. Raise typed execution failures for the pool.
Keep each cancelled task's finalizer joined before handing capacity back.
```

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
asg_pytest -q tests/providers/academic/test_alphaxiv.py tests/providers/test_alphaxiv_mcp.py tests/providers/web/test_alphaxiv.py tests/providers/web/test_epochal.py tests/observability/test_provider_option_privacy.py tests/runtime/test_credential_pool.py tests/runtime/test_rate_gate.py && asg_pytest -q
```

- [ ] **Step 5: Refactor with passing tests**

Run each row of the following table with controlled time, the real rate gate and a recording transport. Fix only a reproduced defect in its owning adapter. Keep a subsequent successful request as the final assertion. Run `asg_pytest -q` again. Expect all offline tests to pass.

| Condition | Expected observations |
|---|---|
| Retryable timeout/transport, 408, 429 with valid or malformed `Retry-After`, 5xx | Existing bounded retry and shared header or backoff delay. A two-tool call has one reservation and two initial permits. A retry of only one branch adds one permit. Same tool arguments on every attempt. |
| Redirect, 400, 401, 402, 403, 404, 422 or terminal protocol error | Zero same-member replay. Never forward the credential to a redirect. An exhausted single operation can try each untried member once. A successful or empty sibling ends member selection. |
| Both tools fail, then another credential succeeds or exhausts | One selection per member, two first attempts per combined entry per member, no effort downgrade, keyless switch, extra lookup or balance probe. |
| Local wait expiration | Keep `rate_limit_wait_timeout` where applicable and the existing attempt budgets. The initial rate budget is task-bound. Never transfer one mutable budget to both concurrent children. |
| Cancel during a permit wait, dispatch, SSE read, decoding boundary or backoff | No new retry, fallback, file or partial body. Cancel again while a child finalizer waits. Check stream closure, joined siblings and waiters, returned reservation and fresh success. |
| Diagnostics fail | Preserve the real outcome. Let cancellation propagate. Assert `upstream_body_preview` fields are absent or null and no marker is retained in partial failures or public errors. |

## Registration and inventory checkpoints

Tasks 14 and 15 are the only default registry changes. Several tests compare the registries to other files by exact set equality. Add the corresponding independent case rows, disabled template and dated reference rows together at each checkpoint. The intermediate row is for local verification. Publish only the final totals.

Use Task 16’s independent alphaXiv reservation case as a first failing test for Task 14. Keep that first configuration limited to the two alphaXiv registrations. Use the first Epochal switch case in Task 16 and the mixed scenarios in Tasks 18 and 19 as acceptance tests for Task 15. Start each test before its corresponding registration, then return to those sections for the remaining variants. Do not introduce a test requiring Epochal while only alphaXiv is registered.

| Checkpoint | Web / Academic / OA | Web Search / Fetch | Operation cases | Search rows × 3 | Rate names / cost rows | Sample Web / operations |
|---|---|---|---:|---|---|---|
| v10 | 31 / 7 / 1 | 29 / 24 | 60 | 36 × 3 = 108 | 38 / 61 | 29 / 57 |
| Both alphaXiv registrations | 32 / 8 / 1 | 29 / 25 | 62 | 37 × 3 = 111 | 39 / 63 | 30 / 59 |
| Add Epochal | 33 / 8 / 1 | 30 / 26 | 64 | 38 × 3 = 114 | 40 / 65 | 31 / 61 |

Compare names, order, factories and capabilities before totals. Preserve all existing relative positions, including Apify and DeepSeek. Anchor the old tail at indices 28–30 and check the entire new suffix. The final 42 registrations have 40 distinct names because both Valyu and alphaXiv span namespaces. Keep all 37 v9 paths in `tests/runtime/test_provider_defaults.py` and `tests/support/provider_default_cases.py` unchanged.

For both checkpoints, update the named files below. Avoid copying or generating expected values from a registry under test.

| Exact file and baseline lines | Required change |
|---|---|
| `tests/providers/test_registry.py:255-311` and `tests/runtime/test_runtime_assembly.py:412-451` | Extend ordered Web capabilities and keep old configured runtime assertions. |
| `tests/support/provider_option_cases.py:115-142,251-263,1519-1551` and `tests/providers/test_provider_options.py:1542-1610,1660-1675,1798-1871` | Add distinct `_case_key(family, name, operation)` entries with independent baselines, fixtures and probes. Preserve `set(CASES) == expected`, exact supported policy sets, protected-input rejection, private attempt metadata and the post-override baseline. Account for the new providers’ always-private HTTP attempts even on omitted options. |
| `tests/support/search_input_cases.py:24-42,66-144` and `tests/providers/test_search_input_matrix.py:42-99,219-288` | Keep each registered Search operation once across terms, question and both. Check skips spend no reservations. Leave two-path Zhihu and Baidu Qianfan tests intact. |
| `tests/providers/test_provider_response_decoding.py:81-117,574-617,659-666` | Reconcile `test_registered_web_capabilities_match_wire_cases` with the concrete custom-codec and single-decode tests added above. Never count an untested exemption. |
| `tests/support/template_config.py:37-126` and `tests/docs/test_documented_config.py:55-132,162-240,425-605,1910-1921` | Extend ordered tables, required native settings, all-enabled checks, dates, signature sets and totals. Keep only ScrapingDog and ScrapeGraphAI outside the sample. Exercise newly disabled academic tables explicitly in the in-memory rate test before indexing members. |
| `tests/support/provider_option_examples.py:25-77,80-166` | Preserve old examples. Add each new commented option independently. Use real binding for discovery. Keep endpoint-based checks for ordinary REST requests. |
| `docs/provider-rate-limits.md:3-54,62-109` and its Fetch-only and academic tables | Supply seven cells per rate row, nine per operation row. Include linked primary sources and review date. Use a `POST` endpoint with a `Require`, `Suggest` or `Skip` decision, omission behavior and costs. Check `## Native request options and costs` by family, alias and operation. |

### Task 14: Register independent academic and Fetch-only alphaXiv providers

**Files:**

- Modify: `src/agent_search_gateway/providers/academic/defaults.py:3-17,77-89`
- Modify: `src/agent_search_gateway/providers/defaults.py:1-39,328-342`
- Modify: `config.example.toml:446-459,535-545`
- Test: `tests/providers/academic/test_registry_defaults.py:15-48`
- Test: `tests/providers/test_registry.py:255-311`
- Test: `tests/runtime/test_runtime_assembly.py:412-451`
- Test: `tests/support/provider_option_cases.py:115-142,251-263`
- Test: `tests/providers/test_provider_options.py:1542-1610,1798-1871`
- Test: `tests/support/search_input_cases.py:24-42,127-144`
- Test: `tests/providers/test_search_input_matrix.py:42-46,219-288`
- Test: `tests/providers/test_provider_response_decoding.py:659-666`
- Test: `tests/support/template_config.py:37-126`
- Test: `tests/support/provider_option_examples.py:25-77,80-166`
- Test: `tests/docs/test_documented_config.py:55-132,425-605,1910-1921`
- Docs: `docs/provider-rate-limits.md:3-54,110-145`

- [ ] **Step 1: Write the failing test**

Expect `alphaxiv` immediately after academic Valyu, and as a Fetch-only Web entry after DeepSeek. Check both factories, auth requirements, policy names and callback wiring. Add independent operation rows for `("academic","alphaxiv","search")` and `("web","alphaxiv","fetch")` and an academic input row. Walk the intermediate checkpoint above. Assert no changes to the OA registry.

- [ ] **Step 2: Run the test to verify it fails**

```bash
asg_pytest -q tests/providers/academic/test_registry_defaults.py::test_default_academic_registry_has_exact_order_factories_and_requirements
```

The academic name list ends with Valyu and Web has no matching predicate. The extra operation and input rows expose missing registration before a call can run.

- [ ] **Step 3: Implement the smallest change**

```text
Append AcademicProviderRegistration with AlphaXivProvider, _ALLOWED_OPTIONS,
    authentication="required", contact="none", search policy and bind_search.
Append WebProviderRegistration with AlphaXivFetchAdapter, ProviderCapabilities(False, True),
    {"api_url"} as the allowed-key frozenset, required auth, fetch policy and supports_url.
Add disabled [web_providers.alphaxiv] and [academic_providers.alphaxiv] at section ends.
Put extra_body.search.difficulty = 5 and commented prioritize = "recency" before academic credentials.
Use enabled = false for academic and both Web flags false. Give each its own ordered credentials array with api_url https://api.alphaxiv.org/mcp/v1
    and api_key_env naming ALPHAXIV_API_KEY. Do not add an undocumented limit.
Add one rate row spanning both families, one Academic Search cost row for both tools
    and one Web Fetch row. Use the source and guidance in Task 17.
```

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
asg_pytest -q tests/providers/academic/test_registry_defaults.py tests/providers/test_registry.py tests/providers/test_provider_options.py tests/providers/test_search_input_matrix.py tests/providers/test_provider_response_decoding.py tests/runtime/test_runtime_assembly.py tests/docs/test_documented_config.py tests/docs/test_installation_template.py && asg_pytest -q
```

- [ ] **Step 5: Refactor with passing tests**

Use `tests/support/alphaxiv.py` for same-path replies. Configure the fixture endpoint with its full `/mcp/v1` path and mirror the template path in the example test. In the matrix, give `SearchInputs` the intact test tuple. Dispatch the alphaXiv case before the one-request unpack and before reading static REST fixtures. Use keyed tool observations for both probes and examples. Leave `OperationCase.second_branch` dedicated to the existing two-path Web cases. Run `asg_pytest -q` again. Expect all offline tests to pass.

For academic probes, bind a real question plus keywords for the configured, override and synthetic checks. Omission means only the required 5 is configured. Vary effort and priority in the next probes. Assert an unchanged lookup alongside the discovery payload and check a fresh invocation. For alphaXiv Fetch, use `{}` for the baseline, exercise rejection of nonempty synthetic/configured/request fields before sending, and confirm a subsequent plain call still contains exactly the two fixed arguments. Do not represent tool names as user-selectable branch objects.

### Task 15: Register Epochal with independent Search and Fetch switches

**Files:**

- Modify: `src/agent_search_gateway/providers/defaults.py:1-39,328-342`
- Modify: `config.example.toml:446-459`
- Test: `tests/providers/test_registry.py:255-311`
- Test: `tests/runtime/test_runtime_assembly.py:412-451`
- Test: `tests/support/provider_option_cases.py:115-142,251-263`
- Test: `tests/providers/test_provider_options.py:1542-1610,1798-1871`
- Test: `tests/support/search_input_cases.py:66-119`
- Test: `tests/providers/test_search_input_matrix.py:42-99,273-288`
- Test: `tests/providers/test_provider_response_decoding.py:659-666`
- Test: `tests/support/template_config.py:37-126`
- Test: `tests/support/provider_option_examples.py:25-77,80-166`
- Test: `tests/docs/test_documented_config.py:55-132,425-605,1910-1921`
- Docs: `docs/provider-rate-limits.md:3-54,62-109`

- [ ] **Step 1: Write the failing test**

Expect `epochal` once after Web alphaXiv with Search and Fetch, mandatory key, no URL predicate and `prefer_question`. Add the two REST cases with synthetic auth, configured fields, an overriding entry, a nested synthetic field and a rejected protected override. Assert fresh calls revert to baseline, optional fields stay absent, both endpoints suppress previews and the final checkpoint matches.

- [ ] **Step 2: Run the test to verify it fails**

```bash
asg_pytest -q tests/providers/test_registry.py::test_epochal_appends_one_dual_capability_registration
```

The Web suffix is missing Epochal. The final inventory needs exactly one more Search provider and one more Fetch provider.

- [ ] **Step 3: Implement the smallest change**

```text
Append WebProviderRegistration for EpochalAdapter with ProviderCapabilities(True, True),
    frozenset({"api_url"}), required key, search/fetch policies and prefer_question.
Use the normal Web facade for both operations. Keep the single shared pool.
Append [web_providers.epochal] disabled for both switches, then commented examples for
    search.num_results = 10, search.max_snippet_characters = 1000 and fetch.max_characters = 100000
    under extra_body, each with a tuning note before the credential array.
Set member api_url to https://api.epochal.com and api_key_env to EPOCHAL_API_KEY.
Add one dated rate row and two Live operation rows with Task 17's sources and guidance.
Exercise both endpoints via the existing REST case helpers. Use K, Q, Q in the input matrix.
```

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
asg_pytest -q tests/providers/test_registry.py tests/runtime/test_runtime_assembly.py tests/providers/test_provider_options.py tests/providers/test_search_input_matrix.py tests/providers/test_provider_response_decoding.py tests/docs/test_documented_config.py tests/docs/test_installation_template.py tests/runtime/test_provider_defaults.py && asg_pytest -q
```

- [ ] **Step 5: Refactor with passing tests**

Resolve the updated example and a copy with the three new tables removed without either environment variable. Compare enabled lists, order, proxies, limits, credential endpoints and old options. Keep the template's active native settings exactly Linkup depth and academic alphaXiv difficulty. Run `asg_pytest -q` again. Expect all offline tests to pass.

## Runtime and user documentation

### Task 16: Prove activation, preflight and independent reservations

**Files:**

- Test: `tests/unit/test_config_provider_options.py:95-140,417-442`
- Test: `tests/doctor/test_config.py:337-352,462-494`
- Test: `tests/runtime/test_academic_runtime_assembly.py:100-160`
- Test: `tests/runtime/test_provider_options.py:60-124,388-425`
- Test: `tests/orchestrators/test_search_plan.py:262-322,351-427`
- Test: `tests/acceptance/test_provider_options.py:117-240,342-389`
- Read: `src/agent_search_gateway/runtime.py:174-226,382-475,514-575`
- Read: `src/agent_search_gateway/config.py:220-275,538-620,1163-1190`

- [ ] **Step 1: Write the failing test**

Resolve the actual template in memory with these providers isolated and synthetic stage dependencies. Enable academic alphaXiv with one key and a capacity of one. Hold both tools, then Fetch a paper under the same environment reference with a separate Web member. It must run without waiting for academic capacity. Change one endpoint and limit on the next configuration to check routing. Conversely, hold an Epochal Search and assert the shared Web member blocks Fetch until released. Check both shared and separate environment references.

- [ ] **Step 2: Run the test to verify it fails**

```bash
asg_pytest -q tests/runtime/test_academic_runtime_assembly.py::test_alphaxiv_namespaces_reserve_independent_members
```

The first run in Task 14 exposes a missing academic registration. The first Epochal case in Task 15 exposes the absent Web registration. Once those are wired, treat any wrong routing or extra reservation as an integration failure. Keep already passing invariants.

- [ ] **Step 3: Implement the smallest change**

```text
Use resolve_config with explicit Web, academic and OA registries, then Runtime.build
    with those registries, temporary RuntimePaths and recording client factory.
Test every alphaXiv activation pair and every Epochal (enable_search, enable_fetch) pair.
Verify config_error for a missing active reference and bad defaults, including when an
    override could repair them. Disabled valid entries resolve no secrets. Web alphaXiv
    needs no difficulty and rejects enable_search. Keyless requires the explicit env value.
Check start and doctor with zero new probes, then teardown and assembly failure cleanup.
Exercise real planner requests and compare selected keys, skipped entries and transport counts.
Keep changes in the registration, policy or assembly owner only if its test demonstrates a defect.
```

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
asg_pytest -q tests/unit/test_config_provider_options.py tests/doctor/test_config.py tests/runtime/test_academic_runtime_assembly.py tests/runtime/test_provider_options.py tests/runtime/test_runtime_resources.py tests/orchestrators/test_search_plan.py tests/acceptance/test_provider_options.py && asg_pytest -q
```

- [ ] **Step 5: Refactor with passing tests**

Preserve existing doctor health checks. Run the preflight cases below through a fresh runtime. Close clients in a finalizer even if a barrier or assertion fails. Run `asg_pytest -q` again. Expect all offline tests to pass.

| Preflight case | Expected result before paid work |
|---|---|
| `alphaxiv` or `academic:alphaxiv` with both namespaces enabled | Exactly the same academic selection. `web:alphaxiv`, a disabled target or overlapping bare and qualified selectors produces `bad_request`. |
| Repeated entries, valid override and `include_others` | Preserve config and array order, distinct ordinals, no option leakage across invocations or members, one logical reservation per eligible entry. Include defaults only for unclaimed eligible aliases. |
| Question alone | Skip alphaXiv with no reservation. Alone it yields `no_search_providers` with no file. Epochal still runs when eligible. |
| No fields, blank supplied keyword or invalid URL | Respect `empty_query`, `bad_request` and `invalid_url` respectively. No transport or publication. |
| Last selected entry is invalid, even when ineligible | Return `bad_request` for protected fields, invalid merged dates or range errors. No earlier Web, academic, OA, LLM or Agent work and no writer call. |
| Valid public input exceeding Epochal's limit | Fail just that invocation with zero Epochal sends. Keep another successful provider's results. Do not convert this to a global validation error. |

### Task 17: Publish executable examples, tuning and quota guidance

**Files:**

- Modify: `README.md:235-237,303-374,401-414,626-664,1194-1209,1284-1323,1395-1485`
- Modify: `docs/public-interface.md:23-46,76-111,185-204,328-342`
- Modify: `docs/provider-rate-limits.md:3-54,62-148,157-165`
- Modify: `config.example.toml:446-459,535-545`
- Modify: `CHANGELOG.md:9-11`
- Test: `tests/docs/test_documented_config.py:55-132,425-519,689-751,1511-1607`
- Test: `tests/support/provider_option_examples.py:25-77,80-166`
- Read: `tests/support/template_config.py:80-126`

- [ ] **Step 1: Write the failing test**

Read the new provider sections, extract the actual commands and run `build_parser`, `_request_from_args` and the bound runtime against mock transports. Check selectors, exact arguments, the direct Fetch target and the priority example. Uncomment one native suggestion at a time via `_uncomment`. Compare parsed TOML, all member arrays and sibling operations to an independently edited copy, then verify actual calls by tool/ID or endpoint. Change effort from 5 to 8 and remove it on enabled academic Search in separate cases.

- [ ] **Step 2: Run the test to verify it fails**

```bash
asg_pytest -q tests/docs/test_documented_config.py::test_alphaxiv_and_epochal_examples_reach_the_documented_operations
```

The guide currently lacks these commands and still lists the old inventory. A direct `search(case.target)` alone cannot verify the documented discovery override.

- [ ] **Step 3: Implement the smallest change**

```text
Add separate alphaXiv and Epochal sections outside the six existing unified examples.
Update Web capabilities and academic list, both count summaries, enable flags, credential
    environment names, full MCP endpoint versus REST origin, activation and restart guidance.
Show isolated Search, both inputs, direct Fetch, fetch_order and the limits of --options.
Keep the previous migrations and optional examples. Add a concise opt-in entry under Unreleased.
Teach the example harness to bind terms + question, assert unchanged lookup alongside
    configured discovery, and assert no optional Epochal fields appear on baseline calls.
Check the two rate rows and four operation rows against the source review below.
```

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
asg_pytest -q tests/docs/test_documented_config.py tests/docs/test_installation_template.py tests/docs/test_open_source_contract.py tests/runtime/test_provider_defaults.py && asg_pytest -q
```

- [ ] **Step 5: Refactor with passing tests**

Keep one authoritative pricing discussion with links from the sample and guides. Assert thresholds, warning topics, dated links and omission semantics without hardcoding changing prices in Python. Run `asg_pytest -q` again. Expect all offline tests to pass.

Use these commands in the guide with the corresponding operations enabled. Set `fetch_order = ["alphaxiv", "epochal"]` in the existing `[web_providers]` table to prefer paper text on a cache miss. Enabled unlisted providers remain available. To isolate a Fetch, enable only its intended provider in the test configuration.

```bash
asg search --keywords DDPM --providers '{"academic:alphaxiv":[{}]}'
asg search --keywords RAG 'open-domain QA' --question 'Which RAG methods improve open-domain QA?' --providers '{"academic:alphaxiv":[{"extra_body":{"difficulty":5}}]}'
asg search --question 'Which datasets cover battery recycling?' --providers '{"web:epochal":[{"extra_body":{"num_results":10}}]}'
asg fetch https://arxiv.org/abs/1706.03762
asg fetch https://example.org/ --options '{"epochal":{"max_characters":100000}}'
```

Use the following review notes from 2026-12-19. Recheck before release and date the published rows to the actual review. Where a provider changes its contract, surface the discrepancy before changing user-visible behavior.

| Operation and primary references | What the user needs to know |
|---|---|
| [alphaXiv Search](https://www.alphaxiv.org/docs/mcp) | One named target for lookup, up to ten candidates. For discovery supply specific keywords and a short English question. The gateway preserves the supplied language. Try effort 3 for focused work, 5 for general discovery or 8 for broader retrieval. Higher effort can take more rounds. Explain all four priorities and inclusive calendar cutoffs. Omission leaves prioritization upstream. Explain zero/one/two tool counts by input, assistant quota for model-backed discovery, and allowance gating for lookup and reading. No verified debit formula or guaranteed daily count. |
| [alphaXiv Fetch](https://www.alphaxiv.org/docs/mcp) | Direct reads depend on the exact URL, cache state and available capacity. A selected paper call always requests full text. No Fetch tuning, report substitution, PDF download or hidden discovery. Shared upstream allowance can block either independent local pool. |
| [Epochal Live Search](https://docs.epochal.com/docs/search) and [pricing](https://docs.epochal.com/docs/get-started/pricing) | Omission currently gives ten results and service-sized snippets. The 1–20 result limit affects cost, while 1–10,000 snippet characters affects context. At review, USD 5 per 1,000 successful searches through ten results, then USD 1 per 1,000 per extra result. Fifteen results give USD 10 per 1,000. Keep `include_text` protected. |
| [Epochal Live Fetch](https://docs.epochal.com/docs/fetch) and [pricing](https://docs.epochal.com/docs/get-started/pricing) | Omission currently caps Markdown at 100,000 characters. Allow 1–1,000,000 and explain truncation. A successful read costs USD 1 per 1,000, including cached or stale copies. A page error inside 200 is unbilled. Gateway rejection after upstream success does not reverse billing. |

Explain [organization limits](https://docs.epochal.com/docs/get-started/rate-limits) across keys and the Basic USD 10 monthly credit and Developer credit before overages. [Keyless](https://docs.epochal.com/docs/get-started/keyless) is an explicit environment value `keyless` with shared per-IP use and caps of ten results and 100,000 characters. No fallback to it or local clamping. Warn that Fetch can store and reuse page copies, especially for access-bearing URLs. Check retention terms before sending sensitive targets. Separate tool calls, HTTP attempts and actual charges. Mention repeated entries, retries after a possibly billed timeout, failover, fallback, DOI enrichment and Fetch LLM stages. Leave unknown frequency limits unset.

## End-to-end checks

### Task 18: Prove ordered mixed results through the installed CLI and MCP

**Files:**

- Modify: `tests/support/unified_search.py:46-100,463-502,640-657`
- Test: `tests/acceptance/test_unified_search.py:29-142`
- Read: `tests/mcp/_support.py`
- Read: `tests/mcp/test_stdio.py`
- Read: `src/agent_search_gateway/orchestrators/search.py:134-226,461-525`
- Read: `src/agent_search_gateway/orchestrators/paper.py:20-34`
- Read: `src/agent_search_gateway/academic/aggregator.py:93-109,359-434`
- Read: `src/agent_search_gateway/academic/enrichment.py:24-75`
- Read: `src/agent_search_gateway/result_writer.py:71-143`

- [ ] **Step 1: Write the failing test**

Use a fresh short home per client and completion order, `ForegroundDaemon`, installed `asg`, `http_frontend` and MCP `call_tool`. Set academic order to arXiv then alphaXiv. Serve a real Atom-shaped item with a versioned ID, explicit DOI, author, abstract and direct PDF. Return the same work from both tools plus a distinct paper. Epochal returns the winning arXiv landing and a unique Web hit. Build expected UTF-8 JSONL bytes independently using the existing literal-row pattern.

- [ ] **Step 2: Run the test to verify it fails**

```bash
asg_pytest -q tests/acceptance/test_unified_search.py::test_alphaxiv_arxiv_and_epochal_publish_identical_ordered_rows
```

The first run in Task 15 cannot resolve Epochal. Later, missing aliases despite registration point to harness assembly. Compare the first divergent row or observed request before editing code.

- [ ] **Step 3: Implement the smallest change**

```text
Add a focused scenario alongside the existing seven-call scenario.
Supply build_default_academic_registry() and build_default_oa_resolver_registry()
    to both resolve_config and Runtime.build for this scenario, along with the Web registry.
The current _registered_gateway supplies only the Web registry to resolve_config.
    Preserve its other callers and its synthetic KEY environment mapping.
Use event barriers for independent initial calls and release in both orders.
After collection, permit the configured DOI lookup for missing OA metadata.
Expect one unique Web row first, then the merged and distinct paper rows.
Assert sources ["arxiv","alphaxiv"], canonical ID and DOI, retained direct PDF,
    complementary fields, stable ordering and no fabricated alphaXiv identifier.
Compare actual CLI result file bytes to the independent literal and MCP text encoded as UTF-8.
Check admitted landing records and no PDF record until an explicit, separate Fetch.
On a duplicate landing, retain the previously admitted Web snippet. For a unique paper,
    admit its abstract or title only. Keep direct PDF metadata on OA success or failure.
```

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
asg_pytest -q tests/acceptance/test_unified_search.py tests/orchestrators/test_unified_search.py tests/orchestrators/test_paper_search_pipeline.py tests/mcp/test_stdio.py tests/acceptance/test_provider_options.py && asg_pytest -q
```

- [ ] **Step 5: Refactor with passing tests**

Vary OA failure, mixed failures, empty success, total failure and recovery on the next request. Compare the results directory before and after each case. Preserve the original harness and shared merge rules. Add no special vendor logic to the coordinator. Run `asg_pytest -q` again. Expect all offline tests to pass.

Check a valid empty branch plus a failed sibling produces a successful zero-byte file when all other results are empty. An entirely failed plan produces `all_providers_failed` with no new file. A Web batch containing one good result and a usable-looking invalid URL fails before admitting either, while a valid paper sibling still publishes. Verify zero Fetch, Judge, Safety or model calls during Search. Retain cancellation and writer failures as separate failures, never empty successes. Check public errors for markers through both frontends.

### Task 19: Verify Fetch recovery and state across both providers

**Files:**

- Test: `tests/orchestrators/test_url_fetch_admission.py:84-177`
- Test: `tests/orchestrators/test_url_fetch_flow.py:113-229,378-578,734-900`
- Test: `tests/orchestrators/test_url_fetch_singleflight.py:157-387,456-583`
- Test: `tests/scheduler/test_fetch_outcomes.py:306-385,488-571`
- Test: `tests/acceptance/test_unified_search.py:29-67`
- Read: `src/agent_search_gateway/orchestrators/fetch.py:37-177,194-216`
- Read: `src/agent_search_gateway/scheduler/fetch.py:54-103,174-299`
- Read: `src/agent_search_gateway/url_store.py:33-124`

- [ ] **Step 1: Write the failing test**

Use real, pooled adapters, fresh stores and controlled LLM stages. Put alphaXiv before Epochal. Start with a verified missing-body fixture or a typed tool failure, then successful Epochal Markdown. Require only the second body reaches Judge and Safety, no cleaner runs, and `READY` contains that exact text. Repeat for direct input, a stored landing and a URL supplied by another provider. Cover unsupported URLs, an earlier accepted provider and a busy higher-priority pool.

- [ ] **Step 2: Run the test to verify it fails**

```bash
asg_pytest -q tests/orchestrators/test_url_fetch_flow.py::test_missing_paper_falls_back_without_judging_the_notice
```

The initial run in Task 15 lacks the fallback provider. A notice entering Judge, a skipped safety check, duplicate send or premature UNAVAILABLE is a failure even when the final text looks plausible.

- [ ] **Step 3: Implement the smallest change**

```text
Validate options for every enabled target before singleflight and cache access.
Exercise the existing (normalized URL, normalized focus) leader and per-URL lock.
On NEED_FETCH, count predicate, budget, wait, permit, reservation, branch and HTTP observations.
Exhaust eligible credentials before provider fallback on execution failure.
For a real candidate, run cheap_check and Judge. Fall through on semantic rejection.
Accept both readable fields, skip NEED_CLEAN and require Safety before READY.
Run focus_summary only on accepted safe text. Keep normalized landing and PDF keys separate.
Assert the state and next-call behavior in the table below, using existing public failures.
```

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
asg_pytest -q tests/orchestrators/test_url_fetch_admission.py tests/orchestrators/test_url_fetch_flow.py tests/orchestrators/test_url_fetch_singleflight.py tests/scheduler/test_fetch_capacity.py tests/scheduler/test_fetch_outcomes.py tests/acceptance/test_unified_search.py && asg_pytest -q
```

- [ ] **Step 5: Refactor with passing tests**

Reuse the existing state-machine tests for generic behavior. Add provider-specific cases only where the observed input, eligibility, cost or fallback differs. Release held events and join all owned tasks. Run `asg_pytest -q` again. Expect all offline tests to pass.

| Situation | Observable behavior |
|---|---|
| Only unsupported provider, or all eligible executions fail | `no_url_fetch_providers` or `all_providers_failed` respectively. No body or negative cache. Later work can retry. |
| Negative cheap check or Judge | Try next logical provider. If all alternatives fail after a rejection, semantic rejection wins. Return `UNAVAILABLE_MESSAGE` and cache `UNAVAILABLE`. |
| Safety rejects an accepted body | Terminal unavailable result without another provider. Cached READY and UNAVAILABLE avoid new sends. Bad options still fail before cache or follower reuse. |
| Exhausted Judge, Safety or focus stage | Preserve `llm_stage_failed` and the last committed state. Resume at that boundary. A failed summary never returns the full body. |
| Same normalized URL and focus, different focus, leader cancellation | Identical requests share work. Distinct focuses serialize and reuse ready content. Cancellation leaves no stuck reservation, follower or lock. A later valid request works. |

## Live evidence

### Task 20: Build opt-in live evidence without spending quota in the default suite

**Files:**

- Create: `tests/integration/test_live_alphaxiv_epochal.py`
- Create: `tests/unit/test_alphaxiv_epochal_live_evidence.py`
- Read: `tests/integration/test_live_deepseek.py:115-208,271-403,662-688`
- Read: `tests/unit/test_deepseek_live_evidence.py:124-181,233-271,572-678`
- Read: `src/agent_search_gateway/providers/http.py:254-266,532-542`
- Docs: `docs/designs/testings/20261219-alphaxiv-epochal.md:140-153`

- [ ] **Step 1: Write the failing test**

Simulate a combined search with useful lookup hits and failed discovery. The public invocation succeeds, but the live checker must mark discovery unverified. Repeat with a zero-hit positive probe, unavailable message, abstract-only paper, wrong tool or flag, duplicate send, missing key, rejected URL, deceptive page error, incomplete cleanup and simulated transport labeled as live. Import and collect without reading credentials or constructing any client.

- [ ] **Step 2: Run the test to verify it fails**

```bash
asg_pytest -q tests/unit/test_alphaxiv_epochal_live_evidence.py::test_a_surviving_lookup_cannot_prove_discovery
```

An aggregate-success check would certify the failed branch and an unavailable Fetch message. Require independent positive evidence before reporting success.

- [ ] **Step 3: Implement the smallest change**

```text
Gate four targeted async tests on WEB_SEARCH_RUN_INTEGRATION == "1".
Resolve only the intended env reference inside each opted-in test. Use one member,
    max_attempts=1, bounded deadlines, isolated RuntimePaths and a fresh URL store.
Instrument exact requests with a guard before dispatch. For bounded MCP use a request-only
    hook or a transparent transport/decoder observer. Never install an HTTPX response hook,
    consume a stream early or bypass the production decoder.
Record branch, attempts, status class, counts or length and timing. Verify actual admission
    or usable text separately. Keep evidence free of raw inputs, headers and bodies.
Close owned runtime resources and verify no remaining tasks or socket. Report gaps by category.
```

- [ ] **Step 4: Verify the focused cases and the full suite**

```bash
asg_pytest -q tests/unit/test_alphaxiv_epochal_live_evidence.py tests/integration/test_live_alphaxiv_epochal.py && asg_pytest -q
```

- [ ] **Step 5: Refactor with passing tests**

Keep independent positive and negative controls small. The focused offline run must pass the units and collect four opt-in skips. Keep simulated results separate from live evidence and report skipped or blocked probes explicitly. Run `asg_pytest -q` again. Expect all offline tests to pass.

## Final verification

- [ ] Repeat the 20 baseline files plus the new tests and affected inventory checks. Reuse the offline Bash function defined above. The new tests must collect without credentials. Expect all offline cases to pass. Review the reason for every skip.

```bash
asg_pytest -q \
  tests/unit/test_config_provider_options.py tests/providers/test_registry.py \
  tests/providers/academic/test_registry_defaults.py tests/providers/test_search_input_matrix.py \
  tests/providers/test_provider_options.py tests/providers/test_bounded_http_executor.py \
  tests/providers/web/test_youcom.py tests/runtime/test_provider_defaults.py \
  tests/runtime/test_provider_options.py tests/orchestrators/test_search_plan.py \
  tests/orchestrators/test_paper_search_pipeline.py tests/orchestrators/test_url_fetch_admission.py \
  tests/orchestrators/test_url_fetch_flow.py tests/orchestrators/test_url_fetch_singleflight.py \
  tests/scheduler/test_fetch_capacity.py tests/scheduler/test_fetch_outcomes.py \
  tests/observability/test_provider_option_privacy.py tests/docs/test_documented_config.py \
  tests/acceptance/test_unified_search.py tests/acceptance/test_provider_options.py \
  tests/providers/test_alphaxiv_mcp.py tests/providers/academic/test_alphaxiv.py \
  tests/providers/web/test_alphaxiv.py tests/providers/web/test_epochal.py \
  tests/unit/test_alphaxiv_epochal_live_evidence.py tests/integration/test_live_alphaxiv_epochal.py \
  tests/providers/test_provider_response_decoding.py tests/providers/test_search_inputs.py \
  tests/runtime/test_runtime_assembly.py tests/runtime/test_academic_runtime_assembly.py \
  tests/doctor/test_config.py tests/docs/test_installation_template.py
```

- [ ] Run the repository checks from [CONTRIBUTING.md](../../../CONTRIBUTING.md) with the locked environment. Expect successful format, lint, type, offline suite and site build. Resolve any failure at its source. Review generated changes and leave unrelated files untouched.

```bash
uv sync --locked --all-groups --extra mcp
uv run --locked --extra mcp ruff format --check src tests scripts
uv run --locked --extra mcp ruff check .
uv run --locked --extra mcp mypy src tests scripts
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q
uv run --locked --group docs --extra mcp python scripts/build_docs.py
```

- [ ] Keep real calls separate. With live checks opted in, run just the four tests below. Use isolated runtime paths, fresh state and one intended member per operation. Keep all unrelated sources and OA disabled. Where a full Fetch flow needs LLM stages, use isolated controlled stage responses and label them clearly, or itemize any separately authorized real stage usage. Never touch the user's running daemon.

```bash
WEB_SEARCH_RUN_INTEGRATION=1 uv run --locked --extra mcp pytest -q -s --tb=short \
  tests/integration/test_live_alphaxiv_epochal.py::test_live_alphaxiv_search \
  tests/integration/test_live_alphaxiv_epochal.py::test_live_alphaxiv_fetch \
  tests/integration/test_live_alphaxiv_epochal.py::test_live_epochal_search \
  tests/integration/test_live_alphaxiv_epochal.py::test_live_epochal_fetch
```

| Probe | Positive evidence |
|---|---|
| Combined alphaXiv Search | One lookup for a named method and one discovery with that keyword and a precise question. Verify the actual arguments in memory, authenticated exchange, two distinct IDs and usable results from each tool. |
| alphaXiv Fetch | Known public arXiv paper. Verify `get_paper_content`, Boolean `fullText=true` and genuine extracted text beyond a landing abstract. |
| Epochal Live Search | One authenticated request in the first price tier with at least one admitted URL and usable metadata. |
| Epochal Live Fetch | One public URL, actual successful native status, usable Markdown, accepted body and recorded live/cached/stale classification. |

The initial smoke set targets five tool or REST operations. Account separately for protocol setup and LLM calls. Missing credentials, denial, exhausted allowance, unexpected shape, an empty positive probe, unavailable text or incomplete cleanup cannot pass as verified. Avoid load tests, deliberate quota exhaustion and repeating a billing failure to obtain a pass. If the verified exchange differs, add a minimal sanitized regression case, repair its adapter and repeat the offline checks.

- [ ] Report the implementation revision, platform and versions, exact commands, RED causes, pass/fail/skip counts, unresolved formats and remaining gaps. For live evidence keep only safe operation names, timings, attempt counts, status classes, counts, body lengths, source class and cleanup outcomes. Report local simulation, live verification and remote CI separately. Never copy raw payloads or credentials into the report.

## Coverage review

| Design requirement | Owning tasks |
|---|---|
| Activation, disabled settings, independent credentials, doctor and inventory | 2, 14–16 |
| Preserved inputs, complete preflight and branch arguments | 1, 4, 10–12, 14–16 |
| MCP wire contract, record identity, quotas, retries and cancellation | 6–7, 11–13, 20 |
| Epochal status, metadata projection, body fidelity and one decode | 4–5, 13, 15, 18–20 |
| URL eligibility, cache, fallback, singleflight and stage recovery | 3, 8–9, 16, 19 |
| Ordered publication, OA, public errors, privacy and compatibility | 11–13, 16, 18–19 |
| Dated price guidance, runnable examples, baseline and opt-in evidence | 14–17, 20 and final verification |
