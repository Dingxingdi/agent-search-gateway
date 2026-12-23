# Testing — dblp v1, Decodo results and provider discovery

**Approved · 2026-12-23 · Base `d71f1c2` · [Issue #156](https://github.com/Dingxingdi/agent-search-gateway/issues/156)**

The [architecture](../architectures/20261223-dblp-decodo-status.md) defines the public examples and the [error handling design](../error-handlings/20261223-dblp-decodo-status.md) defines the failure matrix. These are proposed checks for implementation. Section 7 identifies the baseline already measured.

## 1. What an agent can do from the descriptions

Use two separate views of the same task. Give a reviewer only the rendered CLI help for one pass and only the actual MCP tool catalog, including nested property descriptions, for the other. Change the fixture aliases between passes. Supply the scenario and let the reviewer call `status` when useful. Hide the expected answers, configuration, project guides and implementation. Retain the real native names needed by the documented examples.

Have the reviewer write the call, predict its scope and explain what to read next. Replay the inputs against a private daemon with recorded fake providers. An equivalent command or JSON object is fine. Record the misunderstood field and revise its description if the scope, cost or result is surprising. This checks usability without making a model's exact wording or a paid model call a CI dependency.

| Task given to the reviewer | Expected behavior to check independently |
| --- | --- |
| Find sources for a broad research question across the available services. | Use concise keywords and a complete question about the same need. Terms form one expression. Omit provider selection. Expect all eligible enabled search interfaces, potentially several billable calls. |
| Use just the academic interface of a named dual-interface provider. | Look up the exact, case-sensitive name if needed. Use an array containing one academic entry. Observe exactly one academic call. Omitting the interface in a separate control also runs web where enabled. |
| Keep that restriction and add all other eligible providers. | Set `include_others` or `--include-others`. The named provider's web interface stays excluded. Multiple entries for one name can add calls. |
| Request five dblp records when enabled. Change a model for one model-backed search. | Put `h` under the dblp entry's `extra_body`. Put `model` directly on an LLM or Agent entry. Check native and LLM option merging, rejection of a model on native search and rejection of extra options on Agent search. |
| Read a known page, then ask about one topic on it. | Direct Fetch works before Search. Omitted, null where supported or blank focus gives accepted text. A meaningful focus requests a model-generated summary. Preserve the stored page. Identify the unavailable message as a possible result. |
| Ask for main content if Decodo happens to fetch the page. | Use `{"decodo":{"main_content":true}}` as the options map. Do not wrap it in an array or `extra_body`. Demonstrate another provider winning and a cache hit. The option cannot force a call or skip safety checks. |
| Consume a mixed search and a successful empty search. | Read the absolute file path printed by the CLI and inspect the file. Read MCP's JSONL text directly. Check `web` and `paper` rows, zero bytes versus an empty string, and the warning about incomplete snippets or unverified generated answers. |
| A long-lived client needs the enabled names after a daemon restart. | Use plain `status`. Interpret `fetch` as a capability. Explain why enablement alone says nothing about health, remaining quota or model availability. |

### Automated checks on the same cases

- Exercise both `asg` and `agent-search-gateway`. Capture top-level help, version and help for start, stop, doctor, status, search and fetch. Cover the optional MCP launcher, transport defaults, host and port restrictions and existing warnings. Check doctor and status separately. Normalize wrapping for copy assertions. Parse the actual shell examples with shell tokenization and the real parser, including quoting and `--keywords=-literal`. Execute the documented requests with synthetic responses.
- Inspect `tools/list` through STDIO and Streamable HTTP. Expect exactly `search`, `fetch` and `status`. Resolve nested schema references and check every field described in architecture section 6.3. Keep existing Search and Fetch types, required fields, null handling and rejection behavior. No provider inventory enums, no added output schema. Enforce an empty object with `additionalProperties=false` for status.
- Use spies that fail on configuration reads, socket access or outbound calls during discovery. Repeat with malformed TOML, missing environment and a stopped daemon. Verify that descriptions never embed the live inventory. Assert zero polling, automatic preflight calls or list-change notifications. A Search or Fetch call still makes only its own daemon request.
- Compare the constructed requests and actual call sets. Cover keyword-only, question-only and combined input. arXiv needs keywords. LLM and Agent searches need a question. Check skipped incompatible calls, `no_search_providers` when none qualify, `empty_query` on empty Search, and existing rejection of unknown names, disabled interfaces, `fetch` as a search interface and malformed overrides. Check that examples and errors expose no secrets.

Extend `tests/cli/test_cli.py`, `tests/mcp/` and the unified Search and Fetch acceptance cases. Use the existing parser, adapter and daemon boundaries so copy which parses but selects the wrong calls fails the checks.

## 2. The running daemon owns the provider list

### Projection and a long-lived session

Build a resolved fixture with native, LLM, Agent, mixed internal/public, Fetch-only, disabled, internal-only and resolver-only providers. Scramble the input interface order and include two credentials for one name. Assert exact declaration order, one row per visible name and labels in `web`, `academic`, `fetch` order. Exercise an empty projection. Check that the immutable view becomes reachable only after a successful runtime build. Update daemon test doubles with the same read-only view.

1. Start daemon A with private runtime paths. Discover the tools once. Keep the same MCP connection open and compare explicit status to both CLI aliases.
2. Edit the test configuration to B without restarting. Also try unreadable or invalid TOML and remove a required variable from the frontend only. Each explicit query still sees A. Force a cooldown, an incompatible search input and a busy workflow. None removes an enabled interface.
3. Stop A and query during the missing-socket interval. Start B on the same path. The next explicit query in the same session sees B without a timer, new tool list or MCP restart. Repeat for STDIO and Streamable HTTP. A client with only the old two-tool catalog needs a one-time refresh on upgrade.
4. Count socket connections, control frames and provider calls. Check no work between requests. Verify no business dispatch, request ID allocation, queue entry, result file, cache change, quota permit, provider call or shutdown transition due to status. Race a request with shutdown and check the existing lifecycle guard. A blocked writer must leave the guard free.

### Protocol and compatibility

Extend `tests/unit/test_protocol_codec.py`, socket probe and client tests, `tests/daemon/test_daemon_dispatch.py` and `tests/status/`. Use a real temporary Unix socket for connection counts and scripted streams or a controlled clock for delays.

- Round-trip a frozen request. Check exactly one `{"type":"status"}` plus newline on the checked connection. Reject extra request keys with `bad_request`. Keep the startup probe and an old connect-and-close client at zero bytes. Test the existing Search, Fetch and stop frames unchanged.
- Decode the outer response and its JSON text independently. Accept only boolean `ok=true` and string `text` for success. Require exactly boolean `running=true` and a providers object inside. An empty map is valid. Reject duplicate keys in either layer, extra fields, false or numeric running flags, blank or colon-containing names, invalid Unicode, empty or repeated labels, wrong types and unknown labels. Include one bad entry after a good entry. No partial inventory escapes.
- Test invalid UTF-8, escaped lone surrogates, missing newline, early EOF, malformed JSON and frames at and beyond the existing 1 MiB request and 8 MiB response limits. Include a reply that overflows after escaping. Never silently truncate.
- Separate the two-second connect limit from the single additional two-second budget for write, drain and read. Simulate slow fragments, timeout, broken pipe, reset, stalled close and cancellation. Verify one connection attempt, bounded cleanup on every path, preservation of a completed reply on cleanup failure and propagation of cancellation.

### Frontend outcomes

Turn every row of error handling section 1.1 into a parameterized check of exact stdout, stderr, exit code, MCP text and `isError`. Also check the following distinctions.

| Observation | CLI | MCP |
| --- | --- | --- |
| Missing socket, including disappearance during connect | Exit 1, daemon not running | Successful `running=false` with an empty map |
| Refused, non-socket, symlink, connect timeout or inspection error | Existing diagnostic and exit 1, path untouched | Safe indeterminate-status error |
| Valid listener and inventory | Exit 0, original running line plus all rows or `Enabled providers: (none)` | One successful JSON text block, `running=true` |
| Listener accepts but rejects the request, times out or sends a bad reply | Exit 0, original running line plus `[info] provider list unavailable` | Safe tool error. Distinguish confirmed shutdown from the old decoder's `bad_request`. |
| Extra argument or wrong shape | Sanitized usage on stderr and exit 2 | Invalid parameters. Omitted arguments and `{}` succeed. |

Invalid inputs must never reach the socket or fall through to Fetch. Inject unexpected exceptions and check the fixed internal error boundaries. Seed private fields and malformed peer replies with distinct markers and check output and logs. Verify exact alias round-trips in JSON and safe CLI quoting of spaces, line breaks, escape sequences and invisible controls. Keep valid public aliases visible.

## 3. dblp migration

Use `tests/providers/academic/test_dblp.py`, academic runtime assembly, provider defaults and the documented configuration tests. Capture outbound requests with an in-memory transport.

- With no endpoint, expect a GET to `https://api.dblp.org/v1/search/publ/api`. Pass explicit legacy and custom endpoints through unchanged, including on failure. Check query encoding, `format=xml`, optional `h` and the absence of an invented `app`. Protect existing reserved fields. Confirm no implicit request to another host.
- Parse the shipped template. Verify academic enablement, one identified application parameter and its placement outside credentials. In `tests/support/template_config.py` compare `agent-search-gateway_` plus the canonical `__version__` exactly, including prerelease suffixes. A stale template value and an unrelated extra default must fail the contract. A copied older identifier remains valid at runtime.
- Resolve both documented profiles in separate temporary copies. Check the identified 0.5 s interval and windows of 20/10 s and 120/60 s. Remove the application option and replace both rate settings for anonymous use. Expect 1 s and windows of 10/10 s, 60/60 s and 600/86,400 s. With a fake clock verify admission at the boundaries and that a per-call option override cannot switch the credential's gate.
- Check mixed-content titles, multiple authors, optional metadata, DOI from `ee`, explicit key and key recovery from the record URL. Verify the ordinary `https://dblp.org/rec/` link survives aggregation. Cover one rejected row among good rows, all rows rejected, and a valid empty `result/hits`. Compare received, rejected and admitted counts.
- Replay empty bodies, malformed XML, missing direct hits, HTML under 200 and 403, and an HTML body under 429. Assert the HTTP decision before decoding. In the isolated evidence checker, distinguish generic HTML, positive challenge markers, invalid XML and valid zero hits.

## 4. Decodo Search and Fetch

Extend `tests/providers/web/test_decodo.py`, the Decodo acceptance and redaction cases, and `tests/unit/test_zenrows_decodo_live_evidence.py`. Keep fixtures small and synthetic. Alternate both formats in one run to expose accidental version caching.

### Search array and snippet

Check Bearer authentication with a dummy key and `POST /v1/search` with only `query` by default. Require `status=done` first. Exercise failed, missing, unexpected and ill-typed statuses, non-object JSON and invalid JSON. Run the full array matrix in error handling section 4.1 through parsing and diagnostics. A present empty `search_results` wins over populated `organic`. A present null or malformed value fails. Only absence allows legacy rows.

Use the same link and title `T` for the following independent expected abstracts.

| Selected array | Outline | Description | Expected public abstract or rejection |
| --- | --- | --- | --- |
| `search_results` | `[" A ",null,"A","B","","a"]` | `"A"` | `A B a` |
| `search_results` | `["A  B",{},7,["X"],"C"]` | `"Different"` | `A  B C` with the inner double space retained |
| `search_results` | One unencodable lone surrogate followed by `"Good"` | Object | `Good` |
| `search_results` | Missing, scalar, null, empty or all unusable | `" Fallback "` | `Fallback` |
| `search_results` | Empty | Missing or null | `T` via the shared title fallback |
| `search_results` | Empty | Object | Reject the row |
| `organic` | `["Ignore"]` | `"Legacy"` | `Legacy` |

Assert candidate snippets separately from final title fallback. Check non-object rows, bad titles, blank links, no usable metadata, a malformed redirect wrapper and an ordinary invalid URL with metadata. Preserve per-row skips versus staging failure, order, counts, URL deduplication and body-cache isolation. An outline must never be available as a fetched page.

Independently compute expected URL and abstract pairs in the live checker, respecting array choice, fallback, row admission and first accepted URL. Compare ordered digests in memory. Do not import the production snippet helper. A fixture where only the second snippet differs must catch a description-only implementation. A deliberately wrong legacy result must fail too. Keep the ZenRows control cases intact.

### Fetch and optional controls

Capture `POST /v1/scrape` with normalized URL and `markdown=true`. Keep both interfaces opt-in and preserve the shared per-key gate. Verify that commented `limit` and `main_content` add no default fields. Explicit examples send 20 for updated Search and true for real-time universal Fetch only. Retain existing protected-field checks. No version probe, simulated pagination or reissue with options stripped.

Cover nonempty Markdown, ordinary JSON page text, syntax errors and bounded inspection of deep input. For identified native envelopes check one row, nonblank task ID, integer status excluding booleans, completed 2xx except 202 and 204, and nonblank content. Test invalid row counts and deeply nested marked failures. An inner 429 on HTTP 200 cannot start an HTTP retry or shared cooldown. Check Fetch continuation, `no_url_fetch_providers`, execution exhaustion, semantic and safety rejection, and `llm_stage_failed` with fake stages.

## 5. Shared failure and privacy checks

Run the retry cases through the existing HTTP executor and rate gate with a deterministic clock. Count actual attempts and credential selections. Exercise transport failure, timeout, 408, 429 and 5xx, plus terminal redirects and other 4xx. Check finite seconds, future and past HTTP dates, invalid or absent `Retry-After` and a valid delay above the ordinary backoff cap. Verify 429 cooldown even at terminal exhaustion. Changing remaining counters must not schedule sleeps.

Only untried configured members can take over within the existing budget. A successful empty batch ends that invocation. Combine one failed provider with a successful empty batch, two successful batches finishing out of order, and all failures. Verify output in plan order and `all_providers_failed` without a published file for total failure. Exercise cancellation and cleanup separately.

Capture sanitized diagnostics for success, malformed responses, upstream rejection and failing diagnostic callbacks. Seed keys, private options, URLs and response bodies with test markers. Verify body-preview suppression, no raw values in new evidence or status output and no extra retries due to diagnostics.

## 6. Opt-in network evidence

Keep offline collection independent of credentials and network access. Exercise the observers first with fake transports, including a wrong destination, unexpected request field, extra attempt and missing credential. Fail a disallowed send before network I/O. Use one selected provider and interface at a time, private runtime paths, bounded timeouts, one attempt per case and synthetic model stages. Disable OA lookup and any unrelated upstream traffic.

- Add an isolated `tests/integration/test_live_dblp.py`. Use the example-based config builder for an identified request with `h=2`. For the anonymous cases remove `app` in a fresh template copy and replace both rate settings before resolution. An empty override would leave the template value in place. Allow only GET to the v1 endpoint with `q`, `format=xml`, `h=2` and the expected identifier only when selected.
- Make at most three dblp requests spaced at least three seconds apart. Use one positive query per profile and one synthetic unmatched query. Stop on throttling or a challenge. Require usable titles, keys and record links for positive evidence and an actual empty envelope for zero-hit evidence. Flag changed search data separately. Never force a quota error or pin a live ranking.
- Reuse the exact Decodo nodes below. Allow only the expected origin `https://data.decodo.com`, path and minimal body for the selected operation. Keep one Search and one uncached Fetch at most. Compare Search pairs and Fetch body, ready record and CLI output in memory. Record the actual array observed. If the account returns `organic`, report updated Search as fixture-only. Do not repeat paid requests to obtain a different format.

After implementation, select the probes explicitly.

```bash
WEB_SEARCH_RUN_INTEGRATION=1 uv run --locked --extra mcp pytest -q tests/integration/test_live_dblp.py
WEB_SEARCH_RUN_INTEGRATION=1 uv run --locked --extra mcp pytest -q \
  'tests/integration/test_live_zenrows_decodo.py::test_live_search[decodo]' \
  'tests/integration/test_live_zenrows_decodo.py::test_live_fetch[decodo]'
```

Report date, operation, attempt count, HTTP status, normalized media type, safe outcome and shape, numeric rate windows or retry delay when available, and relevant counts. Keep raw headers, queries, URLs, content, credentials, native errors and comparison digests out of the report. Record unavailable coverage explicitly.

## 7. Regression and release checks

On 2026-12-23 the focused offline run at `d71f1c2` passed 945 tests across the dblp and Decodo adapters, status, protocol codec, CLI, MCP server and Decodo live-evidence unit tests. Collection confirmed both Decodo node IDs above without sending requests. The earlier network observations are in architecture section 1. These measurements cover the original checkout only.

For each changed behavior, use a regression case that fails on the baseline and passes with the change. In particular the old adapter default, missing second snippet, two-tool catalog and connect-only status must each be distinguishable from the intended result. Preserve the old zero-write assertion for startup. Update full-line status expectations in acceptance and installation tests, the MCP schema assertions, `tests/mcp/wheel_smoke.py`, the template guard and the old dblp rate and URL assertions. Keep historical design documents intact.

Check `README.md`, `docs/public-interface.md`, `docs/provider-rate-limits.md`, `config.example.toml`, `RELEASING.md`, integration guidance and release notes together. Verify manual endpoint migration and restart, the disable switch, both rate profiles, release identifier synchronization, Decodo account differences, dated pricing and optional settings, static discovery and the distinction between absent, empty and unavailable inventory. Ensure help examples execute with the documented prerequisites.

Run the repository checks in the implementation worktree.

```bash
uv sync --locked --group dev --extra mcp
uv run --locked --extra mcp ruff format --check src tests scripts
uv run --locked --extra mcp ruff check .
uv run --locked --extra mcp mypy src tests scripts
WEB_SEARCH_RUN_INTEGRATION=0 ASG_RUN_INSTALLATION_SMOKE=0 uv run --locked --extra mcp pytest -q
uv run --locked --group docs --extra mcp python scripts/build_docs.py
uv build
```

Use the CI Python matrix and isolated base and MCP wheel checks. Keep base CLI help independent of the optional MCP package. Verify offline discovery of all three tools in the MCP installation. Report offline results, description review findings, packaging results and live coverage separately. A skipped network case provides no live evidence.
