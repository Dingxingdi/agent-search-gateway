# Error handling for unified search and fetch

**Draft for review** · 2026-12-16 · [Architecture](../architectures/20261216-unified-search.md) · [v8.0.0 baseline](https://github.com/Dingxingdi/agent-search-gateway/commit/6fae8bd258fe3b0691f16e299c82c1c1f4b5c553)

## 1. What the caller observes

One Search request can schedule many independent invocations. Validate the whole request before spending quota. Once execution starts, keep every completed batch, including an empty one. Publish one result only after all scheduled work settles and finalization succeeds.

| Condition | Outcome | Effect |
|---|---|---|
| A configured Search default is incomplete or uses a removed setting | `config_error` | Doctor reports the problem. The daemon cannot start with that configuration |
| Both search inputs are omitted | `empty_query` | No calls or result file |
| Malformed input, invalid selector or invalid override | `bad_request` at the daemon | Reject the entire request before dispatch |
| Valid selection, but no enabled invocation can use the supplied input | `no_search_providers` | No calls or result file. Never broaden the selection |
| At least one invocation was scheduled and all failed | `all_providers_failed` | No result file |
| At least one invocation completed, with or without hits | Success if finalization succeeds | One JSONL file containing the surviving rows. Zero rows is valid |
| One optional open-access (OA) lookup fails | Keep the paper | Preserve its existing metadata and continue the other lookups |
| Shared finalization or result publication fails | Preserve a safe typed failure, otherwise `protocol_error` | No successful path or substitute empty result |
| Workflow cancellation | Propagate cancellation | Drain owned work. Never turn incomplete work into partial success |

Use the existing `GatewayError` classes and `ok`, `error` and `message` failure envelope. The only new public code proposed here is `NO_SEARCH_PROVIDERS`, serialized as `no_search_providers`. It replaces the four family-specific no-provider outcomes for the unified operation. A useful fixed message is “No enabled search provider can use the supplied inputs and selection.” Update the daemon, socket decoder, CLI and MCP mapping together. Keep Fetch error codes unchanged.

## 2. Configuration and migration

Doctor and startup use the same configuration resolver. Apply the [existing option rules](20261215-provider-options.md) to one default per enabled registration. Validate declarations without a search, model discovery, a credential reservation or a live probe of native options. Preserve Doctor's separate checks, its failure exit status and the independent `status` socket check.

- Reject legacy `search_llm.providers` and `search_agent.providers` lists, including coexistence with the new tables. Point to `llm_providers.<alias>.search` or `agent_providers.<alias>.search`. Explain that the operator chooses one default and can send multiple invocations in a request. Never select the first entry or edit TOML.
- A missing Search table on an LLM or Agent leaves that alias outside Search. A present LLM Search table requires a nonblank default `model` and all required protocol settings, including a positive Anthropic `max_tokens` where applicable. The Agent harness keeps its optional model. Leave Fetch LLM invocation lists, stage selection and fallback intact.
- An enabled adapter with a missing required native default fails configuration. For example, report the missing `web_providers.linkup.extra_body.search.depth`. Let the adapter enforce its own allowed values and protect `outputType`. A later request cannot repair the configuration. Keep optional native defaults optional.
- Preserve existing credential, endpoint, proxy, quota, operation, input-budget and transport checks. Identify a safe setting path or expected shape without printing TOML lines, supplied values or credentials. On partial startup failure, close acquired resources under their existing owner and retain the original failure. Preserve socket ownership checks.

## 3. Frontends and socket

| Boundary | Handling |
|---|---|
| CLI syntax | Keep usage errors at exit 2 for unsupported commands, flags and missing flag arguments. Suppress raw argument echoes. Both CLI executables use the same parser |
| CLI input and execution | Invalid JSON, invalid object shape or locally detected input errors fail before sending. For these and daemon failures, exit 1, write a safe message to stderr and leave stdout empty |
| MCP over STDIO and Streamable HTTP | Reject unknown tools and invalid argument structure with `INVALID_PARAMS`. Report adapter and daemon failures as `isError=true` with fixed safe messages. Never forward arbitrary daemon text or validation traces |
| Socket request | Require strict UTF-8 JSON, the exact fields for `search`, `fetch` or `shutdown`, and the existing 1 MiB limit before the newline. Reject malformed frames with `bad_request`. Report an oversized frame once, discard through its delimiter and process later frames normally |
| Socket response | Retain the 8 MiB response limit and strict envelope checks. An unknown code, bad shape, truncated response or explicit response timeout remains a protocol failure. Preserve the distinct unavailable-daemon path and the absence of an implicit business timeout |

Reject removed operations and legacy Search arguments, including `scope`, `prompt`, flat provider or model flags and the old Search `options` map. Do not silently reinterpret them as an unrestricted search. Preserve Fetch's optional focus and `options`, including the nullable `focus` field in the socket frame. Deploy matching clients and daemon.

Detect duplicate JSON keys wherever raw keys remain available, including nested objects in CLI JSON and direct socket frames. A materialized MCP object can no longer reveal a duplicate discarded by its decoder. Recheck normalized arguments at the daemon. Preserve the shutdown gate for decoded business requests and return `daemon_shutting_down` while draining.

## 4. Validation before dispatch

The coordinator owns selection and failure scope. Each provider owns native field rules, input preference and any validation specific to its transport. The coordinator never branches on provider names. Use the same pure binding for validation and execution so the effective mode and query cannot change between them.

1. **Validate shape.** A supplied `keywords` value must be a nonempty array of nonblank strings. A supplied `question` must be a nonblank string. Trim the outside of each string. Reject explicit nulls, blank members and malformed inputs even if the other input is usable. When both fields are absent use `empty_query`. Require a real boolean for `include_others`. Reject empty provider maps, empty invocation arrays, non-object entries and unknown invocation fields.
2. **Resolve the full selection.** Match exact, case-sensitive names against enabled Search registrations. A bare alias selects every enabled match. A qualified key selects only its namespace and exact alias. Reject a key with no enabled match, a duplicate key or any overlap between resolved registrations. Do this before adding unnamed defaults, even with `include_others=true`. A Fetch-only alias and an OA resolver cannot be targeted as Search providers.
3. **Prepare every selected entry independently.** Use the adapter defaults, configured values and this entry's overrides in that order. Merge objects recursively, replace arrays and scalars and preserve permitted native nulls. A top-level `model` is valid only for LLM and Agent calls. Only Web, academic and LLM invocations accept `extra_body`. Reject blank or unsafe model values and attempts to set a model through native options. Never require a request model to be in a configured model list.
4. **Validate known constraints.** Apply the provider's operation policy, protocol checks, protected paths and transport restrictions. Validate explicit overrides even on entries that may lack compatible input. Preserve UTF-8 and finite JSON checks, the 32-level native container limit measured from each native root, and the 65,536-byte encoded query bound where applicable. Never count the invocation wrapper as native depth. Reject unsupported encodings, conflicting control fields, endpoint or credential overrides and attempts to replace adapter-owned query fields.
5. **Bind and check the actual request.** Apply the [input rules](../architectures/20261216-unified-search.md#33-provider-owned-input-selection) using this entry's effective settings. Skip only a binding missing its required form. Validate target-dependent option encoding for all eligible members before reserving any of them. If only an automatically derived optional field exceeds its bound, omit that field and preserve the valid primary query. Never trim a supplied option to fit, synthesize missing input or silently retry another input form.
6. **Decide once for the whole plan.** A known request validation error anywhere returns `bad_request`. An unexpected preparation defect is an internal failure. Discard the unfinished plan in either case. If validation succeeds but no calls remain, return `no_search_providers`. Otherwise schedule every prepared call. Keep provider-specific execution limits and the serialized LLM input budget at their existing invocation boundary.

A rejected plan can allocate and release a request ID and record safe diagnostics. It must not acquire a credential, advance a pool cursor, consume quota, start a process, send a request, join shared work, populate a cache, admit a URL or create a result file.

### Examples with enabled providers

| Inputs and selection | Expected behavior |
|---|---|
| Only a question, `{"academic:arxiv":[{}]}` | The binding needs terms. Return `no_search_providers` without sending the question elsewhere |
| Only a question, `{"web:linkup":[{"extra_body":{"depth":"fast"}},{"extra_body":{"depth":"deep"}}]}` | Skip the first entry. Execute the second once. Never add an implicit third call |
| Both inputs, `{"valyu":[{}],"academic:valyu":[{}]}` with both registrations enabled | Reject the overlap before either call. Separate qualified keys would be disjoint |
| A valid Web entry followed by an LLM entry containing `extra_body.model` | Reject all entries before cost, including unnamed defaults added by `include_others` |
| A question with `{"llm:main":[{"model":"a"},{"model":"b"}]}` | Issue both independently. An upstream refusal of the first model has no effect on the second |

## 5. Failures during execution

### Calls, retries and branches

One eligible array entry for one resolved registration is one logical invocation. Even identical entries run independently. Keep the registration's existing pool, capacity, credential rotation, selection budgets and rate windows. Physical attempts, including retries and branch requests, retain their existing accounting. A repeated entry creates no new quota. The same bare alias resolving in two namespaces must not combine their pools.

- Keep transport timeouts, response limits, status and header precedence, inspector decisions and retry budgets inside the existing provider and `HttpExecutor`. Use one lazy JSON or XML decoding result or failure per physical response. Reuse it for inspection, parsing and diagnostics. Build a fresh context on retry.
- Preserve ordinary HTTP retry handling for 408, 429 and statuses of 500 or higher, eligible transport failures, applicable `Retry-After` and provider-specific classifications. An ordinary 400 does not trigger a same-member HTTP retry. An execution failure may still permit another member under the existing pool rules. Never retry by stripping options, switching models, reverting to a configured default or catching `TypeError` to guess an adapter signature.
- Adapters retain their own internal branches. For Zhihu and Baidu Qianfan, preserve concurrent branches, stable merge order, empty completions, partial success and sibling cleanup. Refresh signed timestamps on the appropriate attempts. A failed branch cannot erase its successful sibling. Only the resulting invocation outcome enters the coordinator.
- For LLM and Agent Search, retain the Web prompt, serializer or fixed executable, parser, deadline and output checks. An unfit serialized LLM input remains a local stage failure with reason `input_budget_unfit` before credential use. A remote model rejection, malformed model response or Agent execution failure affects just that invocation. Keep process cleanup and proxy handling. Never start a paper-generation branch or a second process as recovery.

### Where invalid results are discarded

| Level | Decision |
|---|---|
| Native response | Preserve each adapter's existing envelope checks and tolerance for malformed items. A rejected envelope is a failed invocation. A valid empty response is complete |
| Web hit | Unwrap recognized Google redirects first. Skip a recognized invalid redirect. Use a trimmed snippet, then title. Skip hits with neither. Treat blank or non-UTF-8 body strings as absent without discarding usable metadata |
| Web batch | A non-list result, wrong hit type, non-string field or URL normalization failure on an otherwise usable hit fails that batch. Stage the entire batch before any admission so its earlier hits do not leak into the store |
| Academic batch | Require a list of `PaperSearchHit` values before aggregation. Preserve adapter and aggregator filtering rules. A wrong container or item type fails just that invocation |
| LLM or Agent output | Use the existing restricted Web parser. A parser failure is a failed invocation. A URL resembling a DOI does not create a paper |

Wait for all scheduled invocations under the existing limits, including a slow source after another source succeeds. Count successful batches across all four families together. A skipped entry contributes neither a failure nor a completion. A failed invocation contributes no rows. If the only completion is an empty list, publish a zero-byte result file. If every scheduled invocation failed, return `all_providers_failed` without calling the writer. A failure of the coordinator itself must never be classified as an empty provider response.

## 6. Aggregation, cancellation and publication

### Shared state

Process completed Web batches in Web, LLM and Agent order, then configuration order, array position, branch and source order. For each accepted hit, admit metadata or a complete body candidate before deduplicating output. Keep the first nonblank abstract. For a body, recheck the record under the existing URL lock. Only `NEED_FETCH` can accept a new candidate and move to `NEED_JUDGE`. Preserve raw and cleaned fields from one hit. Never replace a pending candidate, regress an in-progress Fetch, overwrite terminal state or run Fetch stages during Search.

Pass successful academic batches together to `finalize_paper_hits` once. Preserve source priority, normalized identifiers, strong-ID conflicts and conservative matching on weaker evidence. A recoverable resolver failure must not drop a paper. Enrich only missing fields on eligible records, coalesce normalized DOI lookups and keep the existing bounded cache. Cache successful resolutions and ordinary no-match results. Leave failed lookups uncached. Admit the paper landing URL with the abstract or title. A PDF link remains metadata.

Suppress a Web row only when its normalized URL matches a published paper landing URL or an earlier Web row. Keep all distinct aggregated papers, even if two share a landing URL. Keep the paper payload intact. A suppressed Web row may supply the only reusable body. For example, if the first Web hit supplies metadata, a slower hit for that URL supplies a body and a paper uses that landing URL, publish the paper and retain the candidate for Fetch. No completion order should change that outcome.

### Cancellation and shutdown

- Propagate cancellation of the owning workflow. Cancel and await outstanding owned tasks, including nested branch work and availability waiters. Run existing Agent process cleanup. Release locks, reservations, request IDs and active-workflow registrations on all exits. Do not refund physical attempts already spent or fall back to another credential on cancellation.
- Preserve shielded followers. Cancelling a follower must not cancel the leader. If a shared OA leader is cancelled, a live follower may continue with its original paper. Cancellation of the follower's own workflow still propagates. Clean up shared entries so later callers can try again.
- A disconnected client may leave the daemon working. Never replay a request solely because a socket closed or the response was lost. During shutdown, keep the grace period and cleanup of remaining workflows before closing runtime resources.

### Result publication

Reserve one request ID for the workflow. Retain collision checks for active IDs and existing result files, including the new `search-<request_id>.jsonl` name with eight lowercase hexadecimal digits. Serialize typed Web rows followed by full paper rows through the mixed writer before creating the target exclusively. Never truncate a pre-existing file. Return a path only after the write and close succeed.

On cancellation or failure during writing, attempt to remove only the incomplete file created by this write. Preserve the initiating error even if cleanup fails. Keep previously committed URL state and completed OA cache entries on a later failure. Never publish a subset to hide an aggregation or serialization defect. A lost response does not invalidate a completed file.

CLI Search success prints only the absolute path. MCP validates the absolute path, exact basename, resolved parent, regular file type, no-follow open and descriptor identity before returning UTF-8 JSONL text. A missing, swapped, unsafe or undecodable file produces a safe MCP error without exposing the path or restarting Search. A valid empty file returns an empty text block. Fetch success always carries literal text.

## 7. Fetch under its new name

Keep the current Fetch state machine and scheduler. Direct Fetch still accepts a valid HTTP or HTTPS URL without a prior Search. Normalize the URL first (`invalid_url` on failure), trim focus and validate all applicable options before cache reuse or joining an active request (`bad_request` on invalid options). A rejected follower cannot affect the leader.

Valid calls with equal normalized URL and focus share the leader's result, even with different valid options. Different focuses serialize on the same URL. Keep URL-only body state. Valid options never force a refresh. Preserve the scheduler's availability budgets, reservation cleanup and release of Web capacity before Judge.

| Condition | Existing behavior to retain |
|---|---|
| Cached candidate fails a cheap check or Judge rejects it | Discard both candidate fields and return to `NEED_FETCH`. Try the ordinary scheduler |
| A new Web candidate fails a cheap check or Judge rejects it | Continue among remaining Web providers. If none succeeds and any scheduled candidate was semantically rejected, mark `UNAVAILABLE` and return the existing successful unavailable message, even if other attempts failed |
| A new Web provider raises an execution error | Keep ordinary credential and provider fallback. Execution failures alone end in `all_providers_failed` without marking the URL unavailable |
| Web retrieval is required and no Fetch provider is enabled | Return `no_url_fetch_providers`. A usable cached candidate or terminal state can avoid retrieval |
| Judge execution fails after applicable LLM failover | Stop this path. Preserve the stage failure. Never spend another Web attempt to repair a failed Judge dependency |
| Cleaning or Safety execution fails | Preserve the last committed stage for a later Fetch. Never return unchecked content |
| Safety explicitly rejects content | Mark `UNAVAILABLE` and return the existing unavailable message as success |
| Focus summary fails on a ready record | Return the stage error. Keep the ready body usable for later calls |

Retain `llm_stage_failed` for the existing stage failure paths and the distinction between execution failure and explicit rejection. Search model overrides must never change the model, settings or fallback list used by Fetch.

## 8. Diagnostics and isolation

Keep one request ID across selection, provider activity, finalization and publication. Identify a scheduled invocation by its trusted family, configured alias and array position. Retain existing stage, branch, attempt, status, safe reason, candidate counts and timing where available. Make skipped input, empty completion, execution failure and caller cancellation distinguishable in diagnostics. Keep diagnostic rows out of Search JSONL and Fetch text.

- Treat a request-supplied model as private even when `extra_body` is absent or the model equals the configured default. Carry that fact through preparation, retries, credential fallback and failure handling. Protect both the LLM and Agent paths, including logs that currently report a configured model and process arguments. Use one validated argument with the fixed executable. Never construct a shell command from request data.
- Preserve the existing option privacy rules for configured defaults and request overrides. Filter before the first diagnostic and before constructing a failure that can escape. Suppress private input and response previews, arbitrary option names and values, reflected provider messages, full request URLs, credentials, raw command lines and sensitive exception chains. Preserve safe provider-specific classifications. A diagnostic projection failure must never change a business outcome.
- Keep independent option snapshots for siblings, retries and later requests. One private invocation cannot disable redaction on another or mutate the configured default. Keep unrelated safe diagnostics available. Report request mistakes with fixed field or shape guidance without quoting rejected selectors, model strings, native payloads or parser input.

The [architecture preservation table](../architectures/20261216-unified-search.md#36-preservation-of-shipped-behavior) identifies the baseline behaviors to carry forward.
