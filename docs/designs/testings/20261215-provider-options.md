# Test design for provider-specific API options

Approved design, pending implementation · 2026-12-15 · [Issue #131](https://github.com/Dingxingdi/agent-search-gateway/issues/131) · Base `621b1c3` (v7.2.0)

[Architecture](../architectures/20261215-provider-options.md) · [Error handling](../error-handlings/20261215-provider-options.md)

## 1. What the tests must prove

Trace a configured value and a per-request override through real selection, merging, transport encoding and result handling. The decisive evidence is the exact request received by a controlled transport, the absence of unintended calls, and the result observed by the caller. A green merge-helper test alone cannot establish those properties. This document specifies checks for implementation. It records no execution results.

- Use pytest, pytest-asyncio, temporary runtime paths, Unix sockets, stub credentials, static fixtures and HTTPX mock transports. Keep the ordinary suite offline. Fail on unexpected I/O. Keep real provider calls behind the existing integration opt-in.
- Start with failing regression cases. Keep v7.2.0 expected requests and result fixtures for callers with no added options. For each migrated key capture the expected old request separately, then compare the new configuration to that expectation. The intentional failure of stale TOML is a separate assertion.
- Handwrite the expected native body or ordered query pairs for each probe. Never derive expected values with the production merge, policy or encoder being tested. Ignore only explicitly volatile fields such as generated RPC IDs and timestamps, checking their shape and correlation separately.
- Reuse `tests/support/http.py` for focused adapter calls. Extend recording executors and provider fakes with the new signatures. Snapshot nested inputs at each call so later mutation cannot rewrite evidence. Use the real `HttpExecutor` over `httpx.MockTransport` for encoded URLs, prepared LLM input, retries, preview suppression, decoding and credential selection.
- Use the runtime and daemon pattern in `tests/acceptance/test_search_cost_arxiv_proxy_cli.py`, the peers in `tests/mcp/_support.py`, and events plus `ManualClock` in `tests/support/controlled.py`. Release waiters in cleanup. Use bounded waits to catch hangs and events to determine ordering. No assertions based on real sleep durations.

## 2. Reference cases across layers

### 2.1 Parallel Search and nested overrides

Set `web_providers.parallel.extra_body.search.mode` to `turbo`. Configure `advanced_settings.fetch_policy` with `max_age_seconds=3600`, `timeout_seconds=15` and `disable_cache_fallback=true`. Configure Fetch with an independently recognizable policy. Submit the same Search via CLI shorthand, MCP wrapped input and canonical socket input.

```bash
asg keyword-search "retrieval" --provider parallel --options '{"objective":"Find benchmark reports","advanced_settings":{"fetch_policy":{"timeout_seconds":8,"disable_cache_fallback":false}}}'
```

```json
{
  "type": "keyword_search",
  "query": "retrieval",
  "provider": "parallel",
  "options": {
    "parallel": {
      "objective": "Find benchmark reports",
      "advanced_settings": {
        "fetch_policy": {"timeout_seconds": 8, "disable_cache_fallback": false}
      }
    }
  }
}
```

Expect exactly one POST to the configured Parallel Search endpoint per invocation. The decoded JSON must equal the following object.

```json
{
  "search_queries": ["retrieval"],
  "mode": "turbo",
  "objective": "Find benchmark reports",
  "advanced_settings": {
    "fetch_policy": {
      "max_age_seconds": 3600,
      "timeout_seconds": 8,
      "disable_cache_fallback": false
    }
  }
}
```

Assert the credential remains authoritative, the gateway wrapper is absent, and the result has the existing URL/abstract contract. On the next unmodified call expect 15, true and no objective. Without any defaults expect only `search_queries`. A subsequent uncached Fetch must use its own policy and preserve `advanced_settings.full_content=true`.

### 2.2 Independent academic sources

Run a paper search with Semantic Scholar configured for 20 results and Crossref for 7 rows. Supply `{"semantic_scholar":{"limit":5,"year":"2020-2024"}}` without a selector. Both sources run. Parse the final query pairs with blank values preserved. Semantic Scholar receives exactly one limit of 5, the year, its original query and required projection. Crossref receives 7 rows with its own sort, order and contact handling. It receives neither the year nor the other source's limit. The next call restores 20. Without configuration the original limit is 10. Preserve paper identity, order, enrichment and JSONL fields. Repeat with an exact selector and shorthand to prove selection still narrows the calls.

### 2.3 Distinguish local rejection from upstream failure

Prepare a valid first provider and an invalid last one. Use a protected core input, an invalid migrated value and an unsupported query object in separate runs. Expect one local rejection and zero provider attempts across the entire selection. Then send a structurally valid synthetic field to a mock that responds with an ordinary 400. With a single credential and no retries on that response, the other provider's completed results still reach the caller. Repeat with two credentials to distinguish member fallback from HTTP retry. No attempt may silently strip the field.

## 3. Unit and boundary matrices

### 3.1 Shared functions and policies

Use a synthetic operation policy with unfamiliar names, a nested protected leaf and a validator supplied by the test. It must work without adding a provider-specific import, name or dispatch branch to the shared module. Check the dependency direction during review and exercise adding a synthetic registration. Keep test data independent of production policy tables.

| ID | Exercise | Expected observations |
|---|---|---|
| U01 | Defaults only, configuration only, request only, all layers, empty object, absent map | Request wins over configuration, configuration wins over adapter defaults. Missing siblings survive |
| U02 | Nested objects, arrays of objects, explicit empty arrays, zero, false and empty string | Arrays replace fully, ordinary falsy values survive. Test values and exact types so false cannot accidentally pass as zero |
| U03 | Scalar/object type change, literal null on a supporting JSON path and a rejecting query path | Apply the declared constraint. Null never deletes a lower-layer value or the entire options object |
| U04 | Mutate returned lists and dictionaries, then reuse the same defaults for another alias, request and retry | No aliasing of inputs, prepared outputs or siblings. No mutable object shared between distinct invocations |
| U05 | Supply a protected leaf, an equal value, a protected subtree or an array, scalar or null replacing a protected ancestor | Reject before merging. A non-conflicting sibling survives recursive composition. Deliberately omit a declaration to exercise the final core collision guard without sending the call |
| U06 | Nested credential aliases, header and endpoint controls, array-member keys, alternate target spellings and transport-specific path aliases | Reject known restricted paths. Preserve ordinary native key casing, unrelated same-name leaves and literal dotted keys with no path semantics |
| U07 | Raw duplicate keys including escaped duplicates, non-finite numbers, overflowed floats, unpaired surrogates, TOML dates, nonstring or blank keys | Fail at the earliest owning parser or validator. Test already-decoded MCP objects separately. Do not expect an SDK to recover discarded duplicate keys |
| U08 | 31, 32 and 33 nested containers counting the native root as level 1, mixed arrays and objects, excessive parser depth | First two pass the new depth guard, third fails cleanly. Wrapper depth is excluded. Verify both public forms and recovery after failure |
| U09 | Unknown ordinary field, potentially colliding gateway spelling in a valid native location, invalid defaults masked by an override | Send the ordinary field unchanged, retain policy-specific timeouts and reject invalid defaults independently |

### 3.2 Configuration, doctor and migration

Build a table of all 11 old-to-new paths from the architecture. Exercise each old path alone, alongside an equal or different replacement, and on a disabled registered provider. Expect a safe migration hint with the correct old and new paths, a failed doctor check, exit 1 for invalid startup and no edits to the input file. For migrated TOML compare the emitted request with the independent pre-migration fixture. Use the exact operation and native casing.

| ID | Provider or boundary | Required cases |
|---|---|---|
| C01 | Parallel, 3 paths | Mode omitted, all four valid choices, invalid choice. Search and Extract policies independent. Age 599/600, numeric timeout, boolean fallback and closed policy keys |
| C02 | Firecrawl, 4 paths | Limits 0/1/100/101 and boolean misuse. Strict highlights. Allowed format/parser lists, duplicate items, empty formats rejected and empty parsers accepted |
| C03 | Open WebSearch, 1 path | Absent engines omits the conditional limit. Supplied list defaults to 50. Explicit limit wins. Reject empty list, blank members and wrong types |
| C04 | arXiv, 3 paths | Native max_results boundaries 0/1/100/101, sortBy and sortOrder choices. Preserve query_fields in its compiler location and verify compiled search_query |
| C05 | Scope and credentials | Reject unknown operations, options under credentials and unregistered operation policies. Validate supported disabled operations without requiring their credentials. Preserve endpoint, proxy, credential strategy, zone, rate and enablement checks |
| C06 | Config assembly | Exercise config resolution through doctor and Runtime. Assert native fields never enter factory keyword arguments or credential overrides. Keep configured LLM invocation tables, required native constraints and Fetch pools unchanged |

Cover both TOML and request validation for every applicable domain. Include the example configuration with synthetic environment values and the alternate You.com configuration. Keep existing Open WebSearch health checks mocked and separate from option validation.

### 3.3 CLI, MCP, NDJSON and daemon

| ID | Boundary | Assertions |
|---|---|---|
| B01 | CLI | One JSON object on keyword, paper, LLM search and URL Fetch. Preserve positional arguments including focus. Reject a repeated or missing flag value and unsupported commands as usage errors (2). Invalid JSON or object shape exits 1, empty stdout and no socket write |
| B02 | MCP discovery | Update exact input schemas in `tests/mcp/test_server.py`. Five tools remain. Only the four supported tools gain optional object-valued options. Keep strict top-level keys, required and nullable fields, Agent schema and output contracts |
| B03 | Normalization | Compare CLI and MCP generated request objects for an explicit selector with shorthand and matching wrapper, multiple aliases, a single enabled provider without a selector, a model-only filter and Fetch. Wrap exactly once. A nested native field matching the selector requires the long form. Reject mixed or malformed matching wrappers |
| B04 | Selection | No selector requires an alias map. Never infer a selector from the map. An unwrapped nested field under an explicit selector stays native. A foreign canonical alias, disabled target or case mismatch fails even with an empty slice. Never silently prune a bad target |
| B05 | Socket | Round-trip all four canonical request types. Check byte-for-byte old frames without options, required nullable Fetch focus, strict Agent and shutdown frames and no shorthand rewrapping. Reject unknown envelope keys. Compare encoded UTF-8 frames at 1 MiB minus one byte, exactly 1 MiB and one byte above, excluding newline |
| B06 | Decoder recovery | Split an oversized frame across chunks and concatenate malformed then valid frames. Assert one bad_request per bad frame and process the next valid request. Preserve the separate response limit |
| B07 | Errors | Malformed MCP input returns INVALID_PARAMS without RPC. Daemon policy rejection returns a safe tool error with isError true. Preserve invalid URL, empty query, unmatched selectors, no-provider and shutting-down behavior. Verify the next valid request succeeds |

Exercise real stdio and Streamable HTTP frontends with local peers. Compare a complete Search and Fetch round trip through the same temporary daemon used by CLI. CLI Search returns a path, MCP Search returns the exact JSONL content, and Fetch returns text. Assert identical upstream parameters across inputs. No options appear in result metadata or filenames.

## 4. Adapter coverage

### 4.1 Inventory and transport

Maintain parameterized test cases keyed by category, registered name and operation. Compare the set of case keys against the built-in registries at test time, including providers omitted from the example config. Fail on missing or stale cases. Check extra branch and transport variants separately. The v7.2.0 baseline contains 31 Web registrations with 29 Search and 24 Fetch capabilities. Seven academic Search capabilities bring the total to 60 logical Web/academic operations. OA and the four LLM protocol combinations have separate coverage.

| Web registrations | Search destination | Fetch destination |
|---|---|---|
| `tavily`, `firecrawl`, `exa`, `linkup`, `parallel`, `brightdata`, `decodo`, `scrapegraphai`, `doubao`, `open_websearch`, `nimble`, `context_dev`, `valyu`, `apify`, `deepseek` | JSON | JSON |
| `scrape_do`, `zenrows`, `scraperapi`, `scrapingdog` | Query | Query |
| `tinyfish` | Query | JSON |
| `keenable` | JSON | Query |
| `youcom` | REST JSON or MCP arguments | REST JSON or MCP arguments |
| `brave`, `serpapi` | Query | Unsupported |
| `anysearch`, `yuanbao`, `langsearch` | JSON | Unsupported |
| `baiduqianfan` | Two JSON branches | Unsupported |
| `zhihu` | Two query branches | Unsupported |
| `jina` | Unsupported | JSON |
| `scrapingant` | Unsupported | Query |

| Academic registrations | Search destination | Protected examples |
|---|---|---|
| `arxiv`, `dblp` | Query with XML response | Compiled search or query and required XML format |
| `semantic_scholar`, `openalex`, `crossref`, `core` | Query with JSON response | Query, projection, authentication and contact where applicable |
| `valyu` | JSON | Query, academic source selection and search type |

For every supported pair, exercise omission, configuration-only, request override, a non-colliding synthetic field and a protected input. The synthetic field tests forwarding only, using mock transport. Never send it live. Inspect method, endpoint, credential source, native field name, type, placement, exact multiplicity and fixed response mode. Validate normal mapping with the existing success fixture. Inspect raw query bytes as well as decoded pairs for Unicode, space, plus, percent, ampersand and repeated keys. Check that nested JSON survives and ambiguous query encodings fail before I/O. For unsupported operations, reject configuration and confirm selectors cannot enable them.

### 4.2 High-risk integration cases

| ID | Target | Specific regression check |
|---|---|---|
| A01 | Parallel | Use section 2.1. Attempt to replace full_content directly and through an ancestor. Verify fetch_policy siblings still merge and Search does not affect Extract |
| A02 | Firecrawl | Overlap two uncached Fetches on different URLs through one adapter, one with PDF parsing enabled and one without. Reverse completion order. Feed controlled PDF responses and verify diagnostics and final parsing see each call's effective flag. Preserve metadata-only Search |
| A03 | Baidu Qianfan and Zhihu | Supply distinct markers for web_search and agentic_search, then for zhihu_search and global_search. Capture both branches and verify no cross-delivery. One omitted branch still executes with defaults. Reject a malformed branch before either starts. Preserve original request headers, result order, cancellation and partial success |
| A04 | You.com | Cover REST and free MCP Search/Fetch, JSON and SSE responses, unique correlated IDs, required metadata, limits and private previews. Modify tool arguments only. Invalid envelope controls cannot change the method, identifier, tool, headers or target. Check fallback across compatible member transports |
| A05 | Proxies and custom URLs | Preserve credential-bound Bright Data zone, embedded target URLs, ZenRows extraction controls, query credentials and required formats. Inspect outer and embedded query separately. Do not let option values become endpoints or headers |
| A06 | Valyu and category isolation | Configure Web and academic `valyu` with distinct values. Interleave both requests and verify source restrictions and per-category defaults. Preserve independent Web Fetch values |
| A07 | DeepSeek and decoder regression | Preserve existing input and response limits, privacy controls and metadata-only Search. Reuse `tests/support/response_decoding.py` to check shared standard JSON/XML decoding with diagnostics enabled. Retain custom-codec and text behavior |

### 4.3 LLM and OA

Run the same invocation scenarios through OpenAI Chat Completions, OpenAI Responses, Anthropic Messages and Gemini Interactions with protocol-appropriate payloads. Protect each protocol's owned inputs and restricted flags. Check a positive inherited Anthropic max_tokens, a valid override and invalid zero or boolean. A missing required default cannot be repaired by the request.

- Use duplicate aliases with different models, duplicate provider/model pairs with distinct defaults, and unrelated aliases. Assert ordered per-invocation copies, correct intersection with the model selector and no mutation. Check web, paper and all scopes. One invalid selected invocation prevents both branches from launching. Upstream failure in just one branch retains the other branch.
- Capture the actual prepared bytes with and without overrides at the input budget boundary. Fit messages under the existing policy, leave native fields complete and retain the original unfit classification with zero HTTP attempts for that invocation. Assert identical prepared bodies on protocol and HTTP retries with the right member credentials.
- Verify no override reaches internal Judge, content cleaning, Safety or focus summary calls, even if they use the same LLM alias. Keep Agent execution and its environment unchanged.
- Exercise `unpaywall` with configuration-only resolve options on an eligible DOI. Verify the contact and DOI remain protected, concurrent requests coalesce, and successful or normal negative lookups retain existing caching. A transient failure preserves the paper and the next lookup can retry. No request-level OA target is accepted.

## 5. Concurrency, failures and privacy

### 5.1 Controlled workflows

| ID | Controlled sequence | Required observations |
|---|---|---|
| F01 | Repeat section 2.3 with the bad target last, a clean control run and then a valid follow-up | On local failure no HTTP or LLM call, pool selection or cursor movement, quota use, result file, OA lookup, URL admission or flight. The valid follow-up selects the same first member as the control |
| F02 | Two simultaneous requests for one provider with distinct nested values. Block both after preparation, release in reverse order and then make a plain request | Each physical attempt gets only its own values. Configuration, snapshots, defaults and the final request remain unchanged |
| F03 | Inject a retryable HTTP status then success, timeout, non-retryable inspector result, exhausted first credential then second member | Match existing attempt counts, delays, budgets and releases. No option loss. Check authentication separately from option equality. Preserve inspector precedence over generic status decisions |
| F04 | A Fetch candidate fails execution and the next accepts. Repeat with cheap-check or Judge rejection, only execution failures, mixed rejection and exhaustion, and Judge dependency failure | Each attempted provider gets only its slice. Preserve scheduler precedence. Execution-only exhaustion leaves the URL retryable. Final semantic failure marks unavailable. Judge dependency failure retains the existing stop rule |
| F05 | Warm a ready record, an unavailable record and a Search-supplied body independently. Supply distinct valid Fetch overrides | Preserve URL-only reuse, prior unavailable state and cached candidate judgment. A valid cached body can avoid all upstream Fetch calls. Rejected cached content proceeds with the actual Fetch request's settings |
| F06 | Hold a Fetch leader. Join a valid follower with the same normalized URL and focus but different options. Submit an invalid follower and later a different focus | Only the leader's options reach the provider. Valid follower shares the result. Invalid follower fails before joining. Different focus follows the existing distinct flight and body reuse policy |
| F07 | Cancel a follower, a leader, a task awaiting capacity and a request in retry backoff. Exercise daemon shutdown | Cancellation does not initiate retries, fallback or a cache write of invalid data. Assert waiter cleanup, restored capacity, lock and request-ID release and no orphan tasks. A fresh request can progress |
| F08 | Successful empty list plus failed source, all pipelines failed, explicit Safety rejection and stage execution exception | Preserve successful empty results, all_providers_failed aggregation, unavailable message on explicit Safety rejection and existing stage failure classification. No unchecked content escapes |

Use counters at the scheduler, pool, transport and result writer. Compare before/after state, including absence of a new URL record. Observing no HTTP requests alone cannot prove quota, cache and scheduler isolation.

### 5.2 Leakage checks

Use distinct synthetic markers in a nested key, value, array member, query string, invalid input, reflected error field and mock credential. Inspect both structured log records and rendered output in normal and debug modes. Use fixtures whose normal result text is unrelated to the markers.

1. Trigger malformed CLI and MCP input, old TOML, invalid direct frames, a protected nested path and an unexpected preflight exception. Assert safe status and useful fixed diagnostics. No marker appears in stdout, stderr, doctor output, daemon responses, tool error data, tracebacks or request representations.
2. Exercise success, HTTP failure, semantic rejection, retry, member fallback and malformed response, including text/XML, prepared LLM input and You.com Free. Echo markers through mock error details. Inspect preview events, LLM key metadata, HTTP, credential, provider and workflow events. Check raw and encoded marker forms. Preserve useful counts, local reasons, attempts and status.
3. Make a no-option request concurrently and another afterward. Their permitted diagnostic behavior must remain available. Preserve existing config-only LLM behavior and stricter DeepSeek and You.com Free suppression. Confirm no option object is appended to JSONL, Fetch output, cache identity or result paths.

## 6. Documentation, verification and acceptance

### Documentation contracts

- Resolve `config.example.toml` using the existing stub environment. Exercise the README and site snippets through the real parser after implementation. Verify all 11 migration paths, operation-specific TOML placement and a clear breaking-change note. Keep old spellings only in intentional migration examples, fixtures and historical documents.
- Update the exact MCP signatures checked by `tests/docs/test_installation_contract.py` and schema assertions in `tests/mcp/test_server.py` together. Keep Agent unchanged. Check CLI help, shorthand ambiguity, Fetch map-only syntax, cache behavior, the lack of cross-provider translation and the warning against secrets in options.
- Preserve working invocation-level LLM samples and independent provider selection. Exercise no-option results against the baseline and assert that examples neither mix credentials with native settings nor depend on live services.

### Commands for the implementation worktree

Run the narrow failing cases and their regressions first. Then run the repository checks from the worktree root with the MCP extra. The integration flag below keeps the default pytest run offline.

```bash
uv sync --locked --all-groups --extra mcp
uv run --extra mcp ruff format --check src tests scripts
uv run --extra mcp ruff check .
uv run --extra mcp mypy src tests scripts
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v
uv run --group docs --extra mcp python scripts/build_docs.py
```

Keep the existing CI coverage for Ubuntu Python 3.11–3.14 and macOS Python 3.12. If running live checks, select only opted-in cases with `WEB_SEARCH_RUN_INTEGRATION=1`. Use a real supported parameter, a disposable configuration and a small request count. A useful smoke set includes Parallel objective, one academic result limit and one uncached Fetch with a single enabled provider. Never send synthetic unknown fields, secret markers or deliberate failures to live services. Record skips and provider-side limitations separately. Live search rankings and varying webpage content cannot prove the exact bytes sent.

### Evidence for review

Report tested revision, interpreter, actual commands, passed/failed/skipped counts, registry differences, migration coverage, concurrency and privacy results and any unverified live paths. Use sanitized summaries. Treat a missing supported operation, failed no-option regression, cross-target leak, protected-field bypass, local failure with side effects, credential disclosure or a failing required repository check as a blocker. Do not infer completed execution from this test design.
