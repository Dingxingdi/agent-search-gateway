# Error handling — dblp v1, Decodo results and provider discovery

**Approved · 2026-12-23 · Base `d71f1c2` (v11.1.0) · [Issue #156](https://github.com/Dingxingdi/agent-search-gateway/issues/156)**

The [approved architecture](../architectures/20261223-dblp-decodo-status.md) defines the public interfaces. This document fixes the outcomes when a local status query, an upstream operation or a single record fails. Keep the existing gateway error codes. The provider inventory reports enabled interfaces only. A successful status call says nothing about the next network request.

## 1. Status has two independent outcomes

The CLI's existing exit code answers whether a listener accepted the connection. An inventory requires a second fact, a valid status reply on that same connection. Model these separately. The reader returns a socket classification and an optional validated provider map. The empty map is a valid observation. Keep an unavailable map distinct from an empty map throughout the adapter, renderer and tests.

### 1.1 Results by phase

| Observation | CLI output | Exit | MCP outcome |
| --- | --- | --- | --- |
| Socket absent at inspection or disappears before connection | `[info] daemon not running` | 1 | Success with `{"running":false,"providers":{}}` |
| Refused connection | `[fail] daemon socket is stale or refusing connections: <path>` | 1 | Indeterminate status error |
| File, directory, symlink or other non-socket entry | `[fail] daemon socket path is not a Unix socket: <path>` | 1 | Indeterminate status error |
| Connect timeout | `[fail] daemon socket did not respond in time: <path>` | 1 | Indeterminate status error |
| Other inspection or connect OS error | `[fail] unable to inspect daemon socket: <reason>` | 1 | Indeterminate status error |
| Connected and a valid nonempty inventory arrives | `[ok] daemon running`, then `Enabled providers:` and one line per name | 0 | Success with `running=true` and the full validated map |
| Connected and the daemon has no public interfaces | `[ok] daemon running`, then `Enabled providers: (none)` | 0 | Success with `{"running":true,"providers":{}}` |
| Connected but the daemon rejects status, is shutting down, sends an invalid reply or fails to answer | `[ok] daemon running`, then `[info] provider list unavailable` | 0 | Inventory error, with a distinct safe shutdown message when confirmed |

CLI classified lines end with newlines on stdout and leave stderr empty. Preserve the socket probe's existing normalized reason and message limits. The success prefix retains the existing listener check, which cannot prove the identity of the process. A refused or timed-out connection does not justify deleting an entry. A connection that breaks **after** acceptance remains a live observation with unknown inventory. Never print partial rows.

MCP produces exactly one text block. Emit validated JSON text on success with `isError=false`. For a valid invocation with an operational failure return `isError=true` and a fixed message.

| Condition | Proposed MCP text |
| --- | --- |
| Indeterminate status | `Unable to determine gateway status. Check the local daemon.` |
| Inventory unavailable, including an older daemon | `Provider list unavailable. Check that the daemon is running a compatible version.` |
| Valid `daemon_shutting_down` error frame | `daemon_shutting_down: The daemon is shutting down.` |

A missing socket is a normal answer to this particular tool. Preserve the existing daemon-unavailable errors for Search and Fetch. Only the local status reader can synthesize `running=false` for a missing socket. No other process may send that as a successful wire reply.

### 1.2 Input and discovery

- Both CLI aliases accept plain `status`. Unknown options, provider arguments or extra positional arguments use the existing sanitized argparse usage error on stderr, exit 2. No socket access. General help, subcommand help and version remain independent of the daemon.
- MCP `status` accepts omitted arguments or `{}`. Reject extra keys and wrong shapes as invalid parameters before opening a socket. Perform an explicit dispatch for each tool. A malformed status call cannot accidentally invoke Fetch. Do not echo rejected arguments.
- MCP `tools/list` always describes the same three tools. A stopped daemon, incompatible version, unreadable TOML or absent credentials cannot prevent discovery. A client that cached the old two-tool catalog may need to refresh its tools after upgrading the MCP server.
- Keep existing Search and Fetch validators and error precedence. In particular, empty Search input still reaches `empty_query`. Unknown names, disabled interfaces and invalid override shapes retain their existing rejection path. Updating the descriptions does not change the schema's validation rules for these two tools.

### 1.3 Socket lifecycle and wire validation

1. Inspect the path without following symlinks. Use one connection with the existing two-second connection limit. Keep daemon startup conflict detection on its original connect-and-close path. Only explicit status queries send the read-only control frame.
2. Send exactly one newline-terminated `{"type":"status"}`. Apply one additional two-second budget shared by writing, draining and receiving the reply. A peer that sends a few bytes at a time cannot reset it. Do not reconnect or inherit a provider's request timeout. The two budgets do not promise a two-second end-to-end CLI runtime.
3. On the daemon, reject malformed control frames or extra fields with `bad_request`. If shutdown has begun, return the existing `daemon_shutting_down` error. Read the immutable view under the existing lifecycle guard and release the guard before socket I/O. Never enter business dispatch, reserve a request ID, create result files, inspect credentials, launch providers or initiate shutdown.
4. Use the existing NDJSON limits (1 MiB request, 8 MiB response), UTF-8, strict JSON parsing and outer response validation. If the escaped answer cannot fit the response frame, fail the inventory without truncating it. On the client, deal with EOF, a missing newline, an oversized frame, a broken pipe, a reset, timeout or malformed peer data as inventory unavailable after connection.
5. For a success, require exactly an outer boolean `ok=true` and string `text`. Parse the inner text separately with `strict_json_loads`. Accept precisely `running` set to the boolean `true` and a `providers` object. Check nonblank colon-free names, valid Unicode and nonempty arrays of distinct strings drawn from `web`, `academic` and `fetch`. Reject duplicate keys at either level, numeric booleans, extra fields, invalid entries and unsupported labels. Preserve valid name case and spelling. Reject the entire response on one bad row.
6. Treat any valid daemon error as an inventory error. The v11.1.0 decoder replies `bad_request` to the new frame. Avoid blaming the tool caller for that reply or asserting a particular version from the error alone. Never read the local TOML as a fallback. It might belong to a different configuration generation.
7. Close the writer on success, failure and cancellation. Bound the close wait, avoid an unbounded wait after timeout, and keep cleanup errors from discarding a fully validated response. Propagate task cancellation and interruption. Never return cached data, a second status request or a false offline observation in response to cancellation.

A new CLI can still report the old daemon's liveness. An old CLI can connect and disconnect from a new daemon without sending bytes. The new daemon must accept this EOF without starting any workflow. A transient loss of the daemon between calls is visible on the next explicit query.

### 1.4 Safe display

Only the daemon's projection of the public interfaces may be serialized. No entire configuration, credential, endpoint, invocation, environment reference, model name, rate metadata, file path or diagnostic object enters the provider map. A provider used for both internal and public roles exposes only its public labels. An internal-only model and an OA resolver disappear from the map.

Render simple CLI aliases literally. For unusual names use JSON string quoting and ASCII escapes so embedded line breaks, terminal escapes, invisible formatting controls and surrounding whitespace cannot forge a row. Preserve the actual alias in MCP JSON. A configured alias is public data. Users should avoid putting secrets into it. The client validates syntax and shape without trying to infer whether a public name is a secret.

Never relay a peer's free-form error text or malformed frame to MCP or CLI output. Preserve existing fixed unexpected-error boundaries. The CLI emits `[fail] status internal error` alone on stderr and exits 1 for an unexpected internal exception. MCP emits its existing generic tool error. Avoid retaining user arguments or peer payloads in exception chains and logs. Diagnostics may identify a phase and a fixed failure category.

## 2. Shared provider failure policy

The existing execution layers own different decisions. Preserve that division for both adapters.

| Owner | Failure or outcome | Decision |
| --- | --- | --- |
| Configuration and input validation | Invalid TOML, missing active credentials, invalid limit definitions or protected option conflicts | Keep current startup or request errors. Do not make a discovery request to repair configuration. |
| Search planner | Missing required form for an otherwise valid selection | Skip the incompatible call. If none can run, report `no_search_providers`. Reject invalid explicit selections before dispatch. |
| `HttpExecutor` | Transport failure, timeout, HTTP 408, 429 or any status of 500 or higher | Keep the configured attempt limit, rate admission, bounded exponential backoff and existing `Retry-After` override. Each real attempt consumes its normal permit. |
| `HttpExecutor` | Other unsuccessful HTTP statuses, including redirects, 400, 401, 402, 403 and 404 | End this member's HTTP attempts. Never retry by guessing another endpoint or changing the supplied options. |
| Adapter | Non-retryable malformed payload or provider-declared failure after an HTTP success | Raise the existing typed failure. Never turn that failure into an empty successful batch or a second decoder-initiated request. |
| Credential pool | Member exhausted with `ExecutionFailure`, including `ProtocolFailure` | Preserve existing fallback to other configured, untried members within the selection budget. A successful empty list ends the invocation. |
| Search orchestrator | Some planned invocations fail | Retain successful batches in plan order, including a valid empty batch. If none succeeds, return `all_providers_failed` without publishing a file. |
| Fetch scheduler | A provider fails to produce a usable candidate | Continue the existing eligible-provider selection. An execution failure and a content rejection have different final outcomes, described in section 4.3. |

One invocation can therefore fail with `protocol_error` internally while the caller receives a successful aggregate from other providers. If every successful batch is empty, the CLI prints the path of a zero-byte JSONL file and MCP returns an empty string. An unexpected program defect or task cancellation must continue through the orchestration cleanup path. Never retry cancelled work or report it as success.

## 3. dblp publication search

### 3.1 Response classification

Make decisions in HTTP, XML envelope, then record order. Keep the adapter's current validation and public error vocabulary. Distinguish challenges from other malformed responses in the isolated verification evidence without imposing HTML detection on shared XML clients.

| Observation | Outcome |
| --- | --- |
| HTTP 429, including an HTML response body | Rate limit. Give the outer HTTP status precedence. Respect the existing attempt budget, retry delay and cooldown. |
| HTTP 403 with an HTML verification page | Terminal HTTP rejection for this member. The isolated check may additionally record an HTML or challenge indicator. |
| HTTP 200 containing an HTML page | A well-formed HTML root fails envelope validation. Malformed HTML fails XML decoding. Both are protocol failures. Do not scrape, retry against another hostname or simulate zero hits. |
| Empty body, malformed XML, or a missing `result` root or direct `hits` child | Preserve `ProtocolFailure` with the existing decode or invalid-envelope category. |
| Valid `result/hits`, zero `hit` elements | Successful empty result. No fallback call or provider outage. |
| Valid envelope with malformed records | Keep good records. Apply current row rejection reasons and counts. If all records fail local mapping, report the rejected count separately from upstream zero hits. |

For each row use the existing normalized key or the key recovered from a recognized record URL. Drop a row missing usable title, URL or identity. Preserve optional DOI, author, venue and date tolerance. Do not rewrite record links to the API hostname. Read the original explicit request endpoint as supplied. After an endpoint error, recommend the documented manual migration or disabling the interface when appropriate. Never silently install a different endpoint.

### 3.2 Quota and retry evidence

A valid finite `Retry-After` delay or recognized HTTP date replaces ordinary backoff on a retryable response. A past date yields a zero-second delay. For HTTP 429 the shared gate also records the delay when present, including on a terminal attempt. Missing or invalid values leave ordinary retry timing intact. Do not introduce an independent sleep or adjust the gate from `RateLimit` remaining counters.

The credential controls pacing whether the user supplies an application identifier or omits it. If the user removes `app` and keeps the higher identified limits, the server may answer 429. Document how to change both rate settings together. The runtime never guesses a new rate profile from the request. The version synchronization check applies to the repository template only. A copied older configuration does not cause a version mismatch at startup.

In the opt-in check, preserve status, normalized media type, safe numeric quota windows, any usable retry delay, request count, envelope and mapping counts. Inspect only bounded data already received. A generic HTML response can be classified as HTML. Reserve a challenge label for positive verification markers. Do not claim that a malformed XML response proves a bot check. Never store the verification page, full URL, raw headers, free-form errors or request values in new evidence. Never deliberately exhaust the anonymous or identified limits.

## 4. Decodo

### 4.1 Search envelope

Use the existing JSON decoder, diagnostic callback and parser. A 2xx response containing invalid JSON is a protocol failure. Require an object with a string `status` equal to `done` before evaluating the ranked arrays. A `failed` status retains the provider-declared failure classification. Missing, ill-typed or other statuses follow the existing invalid-response path. A nonempty results array cannot rescue an unsuccessful status.

| `search_results` | `organic` | Decision |
| --- | --- | --- |
| Nonempty array | Any or absent | Project updated rows only. |
| Empty array | Even a populated array | Successful empty batch. |
| Present but null, scalar or object | Any or absent | Reject the envelope. Do not silently switch versions. |
| Absent | Array, including empty | Use the legacy projector. |
| Absent | Missing or wrong type | Reject the envelope. |

Make the same array decision in diagnostic and result paths. Determine the format per response. Preserve the result even when best-effort diagnostics fail. User-supplied options stay subject to existing validation. If a backend ignores an older field or rejects an optional control, never strip it and resubmit a potentially billable request.

### 4.2 Snippet-level recovery

Resolve the following cases **inside the updated Decodo projection**. Preserve the shared web candidate validator.

| Updated `outline` | `description` | Snippet passed on |
| --- | --- | --- |
| `[" A ", null, "A", "B", "", "a"]` | `"A"` | `"A B a"` |
| `["A", "B"]` | Missing or malformed | `"A B"` |
| Absent, null, a string, another non-array or `[]` | `"Fallback"` | `"Fallback"` |
| `[null, 7, {}, "  "]` | `"Fallback"` | `"Fallback"` |
| No usable entry | Missing or null | Existing empty snippet. The common pipeline can use the title. |
| No usable entry | Non-null non-string | Preserve the existing row rejection. |

Keep nonblank UTF-8 strings, strip outer whitespace and remove exact repeats in first-seen order. Ignore unusable entries individually, including lone surrogate escapes that cannot be encoded. Do not coerce objects, split strings into characters, collapse internal whitespace, stringify nulls or append a duplicate description. A legacy `organic` row always uses `description`, even when an unrelated `outline` is present.

Keep row and batch failures distinct. A missing or blank link, a non-object row or an invalid title still follows the adapter's per-item rejection path. An empty snippet and title leave no usable abstract. Known malformed redirect wrappers retain the current skip behavior. An ordinary invalid URL with usable metadata still fails that provider's staging under the existing URL policy. No merged snippet can become page content or populate the Fetch body cache.

### 4.3 Fetch and post-processing

Retain `_fetch_content`. Reject empty text. Preserve nonempty Markdown and unmarked page JSON as page content. A leading brace by itself is insufficient evidence of a Decodo wrapper. Continue the current handling of ordinary JSON syntax errors, non-syntax decoder failures and bounded inspection at the decoder depth limit.

A recognized native result must have one row, a nonblank task ID, an integer status excluding booleans, a completed 2xx status other than 202 or 204, and nonblank string content. Reject malformed, incomplete, deeply nested identified or failed envelopes as execution failures. Never return a rejected wrapper as a page. An inner 429 on a successful outer HTTP response does not create an HTTP retry or a shared rate cooldown.

A Fetch options map cannot select a provider or bypass cache, authorization and content checks. Preserve the existing outcomes when the scheduler or a later stage decides the result.

- No enabled or applicable Fetch provider when one is needed yields `no_url_fetch_providers`.
- Exhaustion with only execution failures yields `all_providers_failed`. Do not mark a URL permanently unavailable merely because a transport or decoder failed.
- After all candidates are exhausted, at least one semantic rejection preserves the existing unavailable result. A safety rejection also returns the existing unavailable message. MCP delivers that literal text as a successful tool result.
- Failure of a required model stage keeps the existing `llm_stage_failed` path. Never return unapproved content or use a focused summary to replace the stored page.

## 5. Diagnostics and evidence boundaries

Keep Search and Fetch privacy rules, including private-option suppression and Decodo Search body-preview suppression. Never add raw upstream snippets, native error messages, API keys, request options or full URLs to the new status path or verification summaries. Do not use a diagnostic exception as a retry signal. Use existing candidate counters and sanitized classifications. Verify updated Search with independent examples when a live account returns `organic`. Report which branch actually ran.

### Baseline observations

On 2026-12-23, eleven offline cases exercised the **unmodified** adapters and HTTP executor at `d71f1c2` using an in-memory transport and recorded sleep calls.

- Six dblp cases covered a valid empty result, HTML under 200, broken XML, HTML under 403, 429 followed by success with a three-second instructed delay, and two 429 responses with a malformed initial delay and 0.25-second backoff.
- Five Decodo cases covered a failed status under 200, empty and invalid preferred arrays with available legacy data, a nested 429 under 200, and an unmarked JSON page.
- A separate decoder check confirmed `bad_request` for the new control frame against v11.1.0.

These checks establish current behavior. The new status reader, CLI and MCP rendering, and updated outline logic still require implementation and validation. No real rate limit was induced.
