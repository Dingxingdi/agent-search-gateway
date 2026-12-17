# Test design for unified search and fetch

**Draft for review** · 2026-12-16 · [Architecture](../architectures/20261216-unified-search.md) · [Error handling](../error-handlings/20261216-unified-search.md) · [v8.0.0 baseline](https://github.com/Dingxingdi/agent-search-gateway/commit/6fae8bd258fe3b0691f16e299c82c1c1f4b5c553)

## 1. What must survive the migration

Test the request received by each provider, the calls that never happened, the ordered rows seen by the caller and the state a later Fetch can reuse. The main risk is losing a source, a body or a fallback while still returning a plausible result. Use controlled responses so the expected union is known exactly. Live search rankings cannot establish that property.

This document specifies tests for implementation. The 7,153 passing cases recorded in the architecture describe selected v8 suites only. Track changed assertions against the [issue and PR history](../architectures/20261216-unified-search.md#36-preservation-of-shipped-behavior). A passing count alone cannot demonstrate preservation.

| Treatment | Existing coverage | Required action |
|---|---|---|
| Keep | Adapter fixtures, HTTP, pools, OA, paper identity, URL state, Fetch stages, diagnostics, Doctor and status | Preserve behavioral assertions. Adjust setup and names only where the public contract or runtime wiring changed |
| Move | Keyword and academic pipelines, model filters, scoped LLM and Agent workflows, CLI, MCP, socket, result files and package smoke tests | Drive the new entry point. Retain call counts, order, failures, state transitions, quotas, privacy and cancellation assertions |
| Retire narrowly | Dedicated model paper prompts and parsers, standalone model discovery, old operation names, scope, multiple configured Search invocations and untagged rows | Remove only assertions that depend on the retired contract. Cover rejection or the specified replacement. Keep shared behavior exercised elsewhere |

In particular, inspect `tests/orchestrators/test_scoped_llm_search.py` and `tests/orchestrators/test_agent_search.py` assertion by assertion. Move concurrency, shared limits, success with an empty list, failure isolation and Web-before-paper ordering to mixed real families. Move same-provider model cases to repeated request entries. Preserve payload privacy from `tests/unit/test_llm_paper_stage.py` and `tests/unit/test_paper_search_parser.py` on the remaining Web path. Keep all academic database and aggregation tests.

For comparable v8 cases, use a single keyword element, a question or a qualified selection with the same effective configuration. Compare recorded requests, accepted URLs, paper fields, committed candidate pairs and attempts. Check the new filename and discriminator explicitly. No compatibility shim or second daemon is needed. Record the old assertion, its new test or a specific retirement reason in the implementation review.

### Test fixtures

- Run pytest with temporary runtime paths, stub credentials, local Unix sockets, loopback MCP, mock HTTP and the existing fake Agent executable. Fail on unexpected provider I/O. Never depend on the operator's configuration or cached files.
- Reuse `tests/support/controlled.py` for barriers and manual time, `tests/support/acceptance.py` for the daemon, and `tests/support/provider_option_cases.py` for independent wire expectations. Capture deep copies when a call starts. Handwrite expected request fields and rows. Never build expected values with the selector, merger, normalizer or writer under test.
- Distinguish logical invocations from provider branches, physical attempts, quota charges, OA lookups and Fetch stages. Keep separate counters. Use event ordering for concurrency assertions. A timeout is only a guard against a stuck test.

## 2. One request that exercises all four families

Use a fresh daemon per run. Register only the six Search aliases below with enough capacity for every invocation to enter. Only `llm:main` has explicit overrides. Give it a configured default model distinct from both overrides.

```json
{
  "keywords": ["graph", "sampling"],
  "question": "Which studies evaluate sampling methods for graphs?",
  "providers": {
    "llm:main": [{"model": "small"}, {"model": "large"}]
  },
  "include_others": true
}
```

Use distinct HTTPS URLs on `example.org` with paths `/a`, `/b`, `/c`, `/d` and `/paper`. The letters below denote those Web URLs. P denotes the paper landing page. Configure Web and academic providers in the order shown within each family.

| Target | Controlled outcome |
|---|---|
| `web:first` | A followed by P. Both have metadata only |
| `web:late` | P with another snippet and a usable raw and cleaned body pair, then B. This is the only source of B |
| `academic:openalex` | Paper at P with DOI `10.1000/shared`, title, abstract, OpenAlex ID and a direct PDF |
| `academic:core` | Same canonical DOI with different case, a CORE ID and complementary metadata. Leave OA fields missing |
| `llm:main`, first entry | Valid Web output for C followed by a duplicate of A |
| `llm:main`, second entry | Upstream rejects the model. Use a single member with no applicable retry |
| `agent:helper` | Valid Web output for D |

1. Hold all seven logical invocations at a barrier. Verify two calls on the LLM alias and zero calls with its configured default. The two academic calls use their native source adapters. Neither model path receives a paper prompt.
2. Release every call except `web:late`. Assert the request is pending, the writer has not run and there are no admissions or OA lookups yet. Release the last source and repeat with reversed and interleaved completion orders. In each run, keep a different invocation pending and check that publication waits for it, even when the last invocation fails.
3. Expect exactly one file and five ordered records. Four `web` rows contain A, B, C, D in that order, with the first abstract for A. One `paper` row contains P with both sources and identifiers, the academic abstract and the direct PDF. Assert the entire typed payload. Resolve the normalized DOI once and fill only missing fields. Neither the PDF nor a resolver-suggested alternate landing page enters the URL store through enrichment.
4. Assert that P retains the first Web abstract and the later candidate pair in `NEED_JUDGE`. No judgment, cleaning, safety check or extraction ran during Search. Fetch P through another frontend. With affirmative Judge and Safety responses, return the cached cleaned text with no Web retrieval or additional cleaning. Repeat Fetch and verify no repeated body stages.
5. Vary one fact at a time. Give the paper a different landing URL and expect the Web row for P too. Make OA fail and retain the paper. Remove the body and expect normal Fetch retrieval. Make both model calls succeed and give each a unique URL to prove array order beats completion order. Disable `include_others` and expect only the two model calls.

This case protects the late unique result in [#55](https://github.com/Dingxingdi/agent-search-gateway/issues/55) and the distinction between deduplicating a row and admitting its content. Reuse the same expected rows across CLI, STDIO and Streamable HTTP with fresh state. Run the cross-frontend Fetch assertion on the same daemon as its Search.

## 3. What each provider receives

### Independent input matrix

Maintain cases keyed by namespace and registration in tests. Compare the keys in both directions with the Search capabilities in the runtime registries and the Search cases in `tests/support/provider_option_cases.py`. Reject duplicates, omissions and stale cases. The baseline has 29 Web and seven academic registrations, giving 108 basic input combinations before mode and transport variants. Keep the 24 existing Web Fetch operation cases separate. Neither the inventory nor these counts belong in the coordinator.

For every row, use distinctive terms K and a different question Q. Run K alone, Q alone and both. K is one expression formed by joining individually trimmed elements with one space. Check the actual encoded field, request count and absence of the unused text, allowing only the documented secondary fields below. A dash means no invocation, no credential acquisition and no charge for this registration.

| Family and registrations | K alone | Q alone | Both |
|---|---|---|---|
| Web flexible · `tavily`, `firecrawl`, `brave`, `anysearch`, `brightdata`, `scrape_do`, `zenrows`, `decodo`, `scrapingdog`, `scrapegraphai`, `scraperapi`, `serpapi`, `yuanbao`, `doubao`, `open_websearch`, `nimble`, `apify` | K | Q | Q |
| Web question first · `exa`, `youcom`, `keenable`, `langsearch`, `context_dev` | K | Q | Q |
| Web terms first · `tinyfish`, `valyu`, `deepseek` | K | Q | K |
| Web · `parallel` | K | — | K |
| Web · `linkup` with `flash` or `fast` | K | — | K |
| Web · `linkup` with `standard` or `deep` | K | Q | Q |
| Web · `zhihu` site / global | K / K | Q / Q | K / Q |
| Web · `baiduqianfan` Web / Agentic | K / K | Q / Q | Q / Q |
| Academic · `arxiv` | K | — | K |
| Academic · `semantic_scholar`, `openalex`, `dblp`, `valyu` | K | Q | K |
| Academic · `crossref`, `core` | K | Q | Q |
| Every configured LLM and Agent Search alias | — | Q | Q |

The [architecture input tables](../architectures/20261216-unified-search.md#33-provider-owned-input-selection) link to official endpoint documentation. Keep the distinction between an explicit recommendation and the gateway's default preference for Q. Require an endpoint reference and independent expected examples for a changed or new binding. Do not fetch documentation during tests or infer a preference from a field named `query`.

### Wire assertions

- Capture the real method, endpoint, encoded query pairs or JSON, response mode and branch-specific fields through `HttpExecutor` with `httpx.MockTransport`. Include literal quotes, operators, embedded spaces, Unicode, plus, percent, ampersand and an expression starting with a dash. Confirm one encoding and one expression. Preserve the arXiv field compiler and quoted groups. No rewriting, translation or extra search is permitted.
- Inspect Parallel's single-element `search_queries` and optional `objective`, TinyFish's `purpose` and DeepSeek's protected `ori_question`. With distinct K and Q, check the permitted derived values. With identical text or one input, avoid automatic duplication. Explicit Parallel and TinyFish goals take precedence. Leave Exa and Keenable objectives under native option control. Exercise the exact limit and one over for a derived field. Only the overlong derived field may be omitted. Preserve DeepSeek's primary input limit and protected content controls.
- Run different Linkup depths in one array and reverse their completion order. With Q alone, `fast` is skipped and `deep` is called once. With K and Q, examine both `q` values and fixed `outputType`. Reject invalid depth before any sibling runs.
- Preserve native branch order, per-branch overrides and partial success for Zhihu and Baidu Qianfan. Verify timestamp regeneration on the applicable retries. Run You.com through REST and keyless MCP, including correlated JSON and SSE replies. Verify that a credential switch preserves the bound input and the correct protocol.
- Keep Web and academic Valyu credentials, source restrictions, options and hit types separate. Preserve Firecrawl discovery cost, LangSearch snippets, Apify envelopes, DeepSeek returned content, TinyFish endpoints, CORE's canonical works path, Semantic Scholar envelope diagnostics, Yuanbao page handling and Tavily extraction identity. No Search invocation adds a scrape, answer call or a Fetch to supply missing metadata.
- Replay the existing malformed and partial fixtures, including proxy and Bright Data status/header precedence. Count lazy JSON and XML decoding successes and failures per physical response. Inspection, parsing and diagnostics reuse one result. A retry receives a new response context.
- For OpenAI Chat, OpenAI Responses, Anthropic Messages, Gemini Interactions and the Agent harness, inspect the serialized user input or captured argv. Q stays in the existing Web prompt. Check fixed system framing, selected model, serialized budgets, response parsing, proxy handling, output limits and child cleanup. A model-generated DOI URL remains a Web record.

### Extension check

Use the synthetic registration pattern in `tests/providers/test_provider_options.py`. Insert a test-only Web adapter with an unfamiliar alias into an isolated registry. Test a flexible binding, then a mode-dependent binding through CLI and MCP against the real daemon. Check default discovery, qualified targeting, missing input, invalid options before cost, retries with stable arguments and an unchanged sibling. The fixture supplies its own policy and binding. Review the change for provider-name branches in the coordinator, CLI, MCP schema and socket codec. An ordinary new provider should require no edits to peer adapters or shared orchestration.

## 4. Selection, defaults and cost

### Configuration and migration

Run the actual TOML loader and resolver, Doctor and startup against temporary paths. Use the example configuration with stub credentials. Check valid defaults, startup failure cleanup, static migration hints, Doctor's independent checks and `status` without working provider configuration.

- Verify that a missing Search table leaves an LLM or Agent out of discovery. Require one complete default when present. Cover a missing or blank LLM model, missing required protocol values, the optional Agent model and an enabled Linkup without `depth`. Prove that request settings cannot repair a broken default. Preserve unrelated optional defaults and all Fetch LLM stages.
- Reject legacy Search invocation lists on their own, in combination with the replacement tables and with repeated aliases. Reject an array in place of a single configured default. Never choose an entry implicitly. Keep unrelated configuration migrations from [the provider options tests](20261215-provider-options.md).
- Start a Search and a Fetch using the same LLM connection. Override the Search model, fail it and run another Search with no override. Assert the original Search default, Fetch models, configured stage order and fallback remain intact. A Fetch-only alias remains unavailable as a Search target.

### Selection cases

Use the real planner with instrumented registrations. Assert the ordered list of family, alias, original array position, bound input and prepared values. Reverse JSON key order separately from request array order. The configured order controls provider precedence.

| Request variant | Expected plan or failure |
|---|---|
| No `providers`, either value of `include_others` or omitted | One call per enabled, compatible Search registration. Exclude disabled, Fetch-only and OA registrations |
| One explicit key with `[{}]`, flag omitted or false | Exactly one default for each matched compatible registration. No other providers |
| One key with two identical entries and `include_others=true` | Exactly two calls per compatible match and one per unnamed compatible source. No extra default for a named source |
| Bare `valyu` with two entries and both registrations enabled | Four calls if all are eligible. With one namespace disabled, only its enabled counterpart participates |
| Qualified `web:valyu` and `academic:valyu` | Independent arrays and policies. One key may have two entries while the other has one |
| Bare and qualified keys overlap, even with different settings | `bad_request` before cost. Test both object orders and both flag values |
| Unknown, disabled, wrong-case, blank or Fetch-only selector | `bad_request` even with `include_others=true`. A miss cannot expand to all providers |
| Alias containing a colon or a reserved prefix | Split a recognized qualification once. Match the complete remaining alias exactly |
| A compatible and an incompatible binding | Dispatch only compatible entries. An incompatible named entry never regains an implicit default |
| Only Q for `academic:arxiv`, only K for a model alias, or no enabled sources without explicit selection | `no_search_providers` with no result file. A valid but empty plan is distinct from a misspelled target |
| Both inputs omitted | `empty_query`. A supplied malformed input alongside a usable one still fails validation |

### Preflight and isolation

Apply the [validation order](../error-handlings/20261216-unified-search.md#4-validation-before-dispatch) to three placements of an invalid field. Put it in the last array entry, the last selected provider and an entry lacking compatible input. Also use one bare alias whose override is valid for just one of two matching registrations. Assert rejection before any provider runs. Inspect pool cursors, reservations, active gates, attempt counters, subprocess launches, OA calls, URL snapshots and result directory. All remain unchanged. Request-ID reservation and release may occur.

- Cover empty maps and arrays, wrong wrappers, nulls, unknown keys, blank model names, non-boolean flags, protected paths and parent replacements. Reject `extra_body.model`, Web or academic model overrides, Agent `extra_body`, executable substitutions and attempts to change routing, credentials, response shape or rate limits.
- Keep v8 option cases for omitted versus explicitly supplied fields, recursive object merge, replaced arrays and scalars, permitted literal nulls, validation across all credential transports and isolated deep copies. Test native container depth 32 and 33 and complete encoded query sizes 65,536 and 65,537 bytes, including static endpoint fields and compiled input where applicable.
- Mutate a nested value in a fake member before it fails. Compare the fallback member's captured value, a sibling entry, a concurrent request and a later default request. Repeat with distinct branch settings and a per-call model absent from TOML. It must reach the selected upstream model without discovery or substitution. Use a real protocol rejection to distinguish it from a locally invalid field.
- Force a provider-specific query limit and an unfit serialized LLM body. Preserve invocation-level failure, including `input_budget_unfit` before LLM credential use. Allow a valid sibling to finish. A malformed override detected in preflight fails the entire request.

## 5. Failure isolation, state and resource ownership

### Outcomes across invocations

Exercise outcomes both within one repeated alias and across families. Check exact rows, terminal events, file count and store effects. Apply the same rules to an adapter with multiple internal branches before combining independent invocations.

| Controlled outcomes | Expected result |
|---|---|
| One hit, one timeout, one empty list | One file with the hit. Await all three |
| A successful empty list and an execution failure | One zero-byte file, CLI path and empty MCP text |
| All scheduled invocations fail, with or without skipped entries | `all_providers_failed`. No writer, admissions or OA work |
| Valid Web hit followed by a structurally invalid hit in the same batch, plus a healthy sibling | Discard the entire failed batch, including the earlier hit. Keep the sibling |
| Valid list with all items skipped by supported filtering | Successful empty completion. Preserve the existing rejection reasons |
| Unexpected planner, shared aggregation or writer error | Safe typed error or `protocol_error`. No successful result or fabricated empty list |
| Owning task cancelled after one provider finishes | Cancellation propagates. Drain pending work and publish no partial result |

Retain recognized Google redirect unwrapping and rejection before abstract checks, opaque wrapper behavior, snippet-to-title fallback, strict bad-type and invalid-URL handling, and metadata retention with unusable body strings. Malformed model output fails its invocation. Keep the existing Web parser's behavior for valid empty output. Exercise a partially malformed native envelope separately from a structurally invalid typed batch.

### Concurrency and retry checks

Use `ControlledProvider`, `ManualClock` and explicit cancellation points. Repeat the mixed search with one slot on the LLM pool. Replace the seven-way barrier with individual entry and release events so the queued invocation can start. Assert that two entries share the same capacity limit, a blocked registration does not stop a different one, and calls still contribute in stable order. Run overlapping requests from CLI and MCP against the same daemon.

- Compare attempted members, timestamps, wait budgets, retry delays and physical charges for rate waiting, transport failure, 429 with valid and malformed `Retry-After`, retryable server errors, ordinary 400 and provider-specific classifications. Preserve the difference between same-member HTTP retry and fallback to another credential. A successful empty response never starts a fallback.
- Cancel during rate waiting, after reservation, during HTTP streaming, during both native branches, while launching or reading an Agent process, during OA resolution and while waiting for the URL lock. Assert cleanup of owned tasks, readers, child processes, reservations, waiters, IDs and locks. Already spent attempts remain charged. Exercise a second cancellation during cleanup and a subsequent successful request.
- Disconnect one socket after send. Confirm no automatic replay and let the daemon finish independently. Test graceful drain, rejection of new business requests with `daemon_shutting_down`, forced cancellation after the existing grace period, startup failure cleanup and restart with a fresh in-memory store.

### Academic identity and shared URL state

- Retain the fixtures in `tests/academic/` for DOI and arXiv normalization, source-native IDs, contradictory strong IDs, conservative fingerprint matches, sparse records, source priority and citation counts. A shared landing URL alone cannot merge two distinct papers. A Web URL equal only to a PDF, title-derived guess or alternate URL stays visible. Academic admission uses the landing URL and falls back to the title when needed.
- Overlap two requests for the same eligible normalized DOI. Expect a single in-flight lookup. Cover completed results, normal no-match caching, uncached failure followed by recovery, eviction and records already complete. Cancel one follower and keep the leader alive. Cancel a shared leader and keep an independently live follower's paper. Cancelling the owning workflow must still propagate.
- Reuse `tests/orchestrators/test_keyword_search_state.py`. Race a metadata-only hit and a candidate against a paused direct Fetch. Metadata can fill a missing abstract without waiting for body processing. A candidate must wait, reread the committed state and fill only `NEED_FETCH`. Exercise both arrival orders, another URL progressing independently and the case where a Fetch failed before a later Search supplies a body. Never combine the raw field from one hit with the cleaned field from another.

### Fetch regression cases

Drive the existing scheduler through `fetch`. Exercise direct access before Search, after Search, after a daemon restart and from a different frontend. Keep the assertions in `tests/orchestrators/test_url_fetch_singleflight.py` and `tests/scheduler/test_fetch_outcomes.py`.

| Setup | Assertions |
|---|---|
| Equal normalized URL and focus, different valid options | One leader, shared result. A malformed follower fails before joining. Different focuses serialize. Distinct URLs can progress concurrently |
| A ready or unavailable record with fresh options | Validate options before reuse. Reuse terminal state with no forced Web refresh |
| Cached candidate rejected | Discard both fields and resume ordinary Web retrieval. A rejected Web candidate may advance to the next provider |
| Judge dependency fails | Web capacity is already released. Exhaust eligible Judge failover and stop. No extra Web attempt and no unavailable marker |
| Only execution errors, no enabled Fetch source, or mixed semantic and execution failures | Respectively `all_providers_failed`, `no_url_fetch_providers` when retrieval is needed, or the successful unavailable text after semantic rejection and exhaustion |
| Cleaning or Safety fails, Safety explicitly rejects, or focus generation fails | Preserve the committed stage on execution failure. Explicit rejection marks unavailable. Failed focus leaves the ready body usable |
| Follower or leader cancelled | A cancelled follower leaves the leader running. A cancelled leader releases the URL and a later request resumes from the last committed stage |

## 6. Public contracts and diagnostics

Run equivalent operations through both CLI executable names, the direct socket, MCP STDIO and MCP Streamable HTTP. Reuse `tests/mcp/test_shared_daemon.py` to verify cross-client state and limits. Compare decoded requests, ordered content and errors at each layer. Exercise a single family and mixed families.

| Boundary | Checks |
|---|---|
| CLI | Help, quoted terms, attached leading-dash input, `--providers` JSON, `--include-others` and optional Fetch focus on either side of `--options`. Usage errors exit 2. Invalid JSON and business failures exit 1 with empty stdout. Search success prints only the absolute path. Fetch returns text |
| MCP | List exactly `search` and `fetch` with strict schemas. Unknown tools and invalid shapes yield `INVALID_PARAMS`. Business and adapter failures give safe `isError=true`. Return JSONL text including empty text, or literal Fetch text. Retain session isolation and transport settings |
| Migration | Reject legacy commands, tool names, frames, `scope`, `prompt`, flat selectors and Search `options` without dispatch. Preserve Fetch `options` and the socket's nullable `focus`. Check shutdown and management commands separately |
| Codec and socket | Fragment UTF-8 frames, concatenate frames and recover after invalid or oversized input. Test escaped duplicate keys where raw JSON is available, lone surrogates, non-finite values and unknown fields. Exercise the 1 MiB request boundary before newline and 8 MiB response limit. Keep unknown error, truncated response, explicit timeout and no implicit business timeout cases |
| Result file | Assert `search-<eight lowercase hex digits>.jsonl` and exact compact typed rows, including one-family output. Pre-create a collision. Check exclusive creation, serialization before create, partial-write cleanup, no deletion of an existing file and preserved admissions on failure |
| MCP result reader | Exercise wrong basename, traversal, wrong parent, symlink, nonregular file, replacement between stat and open, missing file and invalid UTF-8. Preserve descriptor cleanup and safe errors. Never replay Search after a read failure |

Use distinct synthetic markers for a request model without options, a model equal to its default, private native keys and values, reflected upstream errors and Agent output. Inspect CLI errors, socket failures, MCP responses, workflow events, HTTP retries, previews, process diagnostics and exception chains, including DEBUG. No private marker may appear in gateway diagnostics or error output. Keep genuine application content intact. Correlate by request ID, trusted family, alias and original entry position. Verify one terminal outcome per scheduled invocation, accurate branch and physical attempt accounting, safe reasons and unaffected diagnostics on a plain follow-up call.

## 7. Verification during implementation

Run focused failing cases before each change and repeat them after the change. Then run the repository checks from the worktree root with the MCP extra.

```bash
uv sync --locked --all-groups --extra mcp
uv run --extra mcp ruff format --check src tests scripts
uv run --extra mcp ruff check .
uv run --extra mcp mypy src tests scripts
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v
uv run --group docs --extra mcp python scripts/build_docs.py
uv build
```

- Preserve the existing CI test matrix, package checks, audit and secret checks. Exercise the built wheel in both base and MCP modes using `tests/mcp/wheel_smoke.py`. Update its old Fetch frame, tool list and sample call. Retain `asg` parity, base installation without importing MCP dependencies, and the safe daemon-unavailable message.
- Resolve example TOML with stub settings. Run current README, help, installation and public-interface examples through the real parsers. Verify migration notes, new typed rows, request arrays, one default per alias and the change from model filtering to a per-call override. Leave historical designs unchanged.
- Keep live tests opt-in with `WEB_SEARCH_RUN_INTEGRATION=1`. Migrate the live drivers and their offline validation tests. If run, use a disposable configuration, explicit qualified targets and small requests. Avoid unbounded provider fan-out, synthetic failure probes and secret markers on real services. Report unavailable services, skips and cost-relevant call counts separately.
- For review, record the revision, interpreter, commands, results, skipped coverage, migrated assertions and approved retirements. Include the observed invocation and attempt counts, exact ordered union and later Fetch behavior from section 2. Investigate any missing source, changed state, unexpected charge, leaked override or lost assertion before claiming equivalence.
