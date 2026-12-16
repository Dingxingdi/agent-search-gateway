# Error handling for provider-specific API options

Approved design, pending implementation · 2026-12-15 · [Issue #131](https://github.com/Dingxingdi/agent-search-gateway/issues/131) · [Architecture](../architectures/20261215-provider-options.md) · Base `621b1c3` (v7.2.0)

## 1. Where a failure belongs

An error the gateway can detect in a configuration or request must be reported before any affected provider runs. A valid native field that an upstream service refuses remains a failure of that provider. This distinction prevents wasted attempts and preserves partial results when only one external service fails.

| Example | Owner and result | Effect |
|---|---|---|
| Old `web_providers.parallel.mode` still present | Config resolution raises `ConfigFailure(CONFIG_ERROR)` and identifies the replacement path | Doctor reports failure. Start refuses the configuration |
| Invalid JSON in CLI `--options` | CLI reports a safe input error | No socket request |
| MCP `options` is an array | Tool argument validation returns `INVALID_PARAMS` | No socket request |
| A canonical map names an ineligible provider or overrides a protected field | Daemon returns `BAD_REQUEST` | No selected provider runs, including otherwise valid targets |
| An upstream API rejects a new native option with an ordinary HTTP 400 | Existing HTTP failure, pool and orchestration rules apply | Other successful pipelines may still return results |
| A valid Fetch override accompanies a cached ready body | Normal successful Fetch | No provider call or refresh guarantee |
| A helper crashes unexpectedly during preflight | Existing internal failure boundary returns a sanitized `PROTOCOL_ERROR` | No fallback to unvalidated input |

Use the current `ErrorCode` enum and response envelope. Uppercase names below refer to enum members. The wire values remain lowercase. No new public reason field, result record, exit convention or error tool is required.

## 2. Validation order and side effects

### Configuration

1. Both `doctor` and daemon startup load TOML and call `resolve_config`. Preserve syntax, required-field, credential, proxy, capability, pool, quota and input-limit checks. Option defaults never satisfy missing gateway configuration. Keep unknown top-level and credential fields subject to their existing rules.
2. Inspect each registered provider's old option paths before generic unknown-key reporting. Reject each removed spelling from the architecture migration table even when the provider is disabled, the new spelling is absent or both values are equal. An old field and its replacement together produce one migration diagnostic for that old field. Never choose a winner or rewrite the file.
3. Extract `extra_body` before constructor keyword assembly. Web supports the registered subset of `search` and `fetch`, academic supports `search`, and OA supports `resolve`. A supported but disabled operation may have validated defaults. An unsupported operation cannot. An unknown disabled provider retains the old behavior when no options are supplied. Reject new option tables without a registered operation policy. Never accept `extra_body` under a credential.
4. Keep LLM `extra_body` on the invocation. Validate the configured invocation independently of any future request, including required protocol fields. Retain stage and pool fallback rules. Keep Agent configuration outside this mechanism.
5. Validate each native object, then its combination with adapter defaults. Validate applicable transport constraints for every eligible credential when transports differ. This uses declarations and pure validators. Do not contact providers, acquire credentials or build a live HTTP client to validate options.

A configuration failure is terminal for that configuration. Doctor records a failed configuration check, keeps its normal directory checks and returns exit 1. Its existing eligible health probes remain separate from native option validation. Startup exits with failure and retains the normal cleanup of partially assembled resources. A request cannot repair invalid defaults.

For example, the migration diagnostic can say `web_providers.parallel.mode was removed. Move it to web_providers.parallel.extra_body.search.mode.` Keep this guidance static. Never interpolate the old or new value. A malformed TOML file may report safe location information without reproducing its source line.

### Request admission

Perform all local option checks before launching concurrent branches, even if the application normally tolerates a failed provider. The client checks syntax for usability. The daemon remains authoritative for direct socket callers and runtime-dependent checks.

```text
decode the request using the exact schema for its command
if the frame or option map is malformed -> BAD_REQUEST
if the daemon is rejecting new business requests -> DAEMON_SHUTTING_DOWN
validate existing query, prompt, scope, URL and selectors in their current order
select the existing eligible providers or LLM invocations
if the existing selector checks fail -> preserve their existing error
validate every canonical alias against the selected targets
for each target in stable selection order
    get only that target's override, otherwise an empty object
    check its shape, secret restrictions and protected paths
    merge adapter defaults, configured defaults and this override into fresh values
    validate effective constraints, branch boundaries and representable wire shapes
    keep a private prepared value for this invocation
if any option check fails -> discard prepared values and return BAD_REQUEST
only then start search pipelines or enter Fetch singleflight
```

- Keep the existing `EMPTY_QUERY`, `INVALID_URL` and search `NO_*_PROVIDERS` outcomes. An unmatched explicit selector against a nonempty eligible set remains `BAD_REQUEST`. A valid request with no overrides follows the existing execution path.
- For Fetch, the eligible set is the enabled Fetch list. A nonempty map targeting a disabled or missing provider fails before cache lookup. With no options and no Fetch providers, keep the ability to reuse stored content. Return `NO_URL_FETCH_PROVIDERS` only when a new provider call is needed.
- On local rejection there is no provider request, credential reservation, cursor advance, quota consumption, retry, provider fallback, result file, OA lookup, URL admission, cache mutation or singleflight join. Existing request-ID allocation, safe workflow diagnostics and cleanup are permitted. An invalid follower cannot join a valid flight, cancel the leader or inherit its success.
- Use a small internal validation exception or equivalent typed result with a fixed failure category and safe path tokens. Convert it to `ConfigFailure` or `InputFailure` at the owning boundary. Never let it enter `CredentialPool.invoke` as an `ExecutionFailure` or become a collected branch exception inside `asyncio.gather`.

## 3. CLI, MCP and socket contracts

| Boundary | Required handling |
|---|---|
| CLI parsing | Allow exactly one `--options` on keyword, paper, LLM search and URL Fetch. Keep argparse usage errors such as missing flag arguments or unsupported flags at exit 2. Suppress raw argument echoes for rejected options, including unsupported commands and repeated flags. |
| CLI object validation | Invalid JSON, illegal shape or ambiguous wrapper fails before `send_request`. Print a short safe message to stderr, leave stdout empty and use `EXIT_ERROR` (1). Never print a JSON parser exception containing the original document. |
| MCP server | Keep strict per-tool arguments and reject unsupported fields. Malformed options, mixed wrappers and options on `agent_search` produce `MCPError(INVALID_PARAMS)` with a fixed message. Keep LLM-only options out of the Agent prompt model. |
| MCP adapter | For a daemon rejection use the existing `AdapterFailure` and `isError=true` result. The safe `BAD_REQUEST` mapping should mention options alongside selectors and scope. Do not forward arbitrary daemon text or validation errors. Keep normal file-read and socket error handling. |
| Socket codec | Accept only the normalized provider map on the four supported request types. Reject shorthand on the socket, unknown envelope fields and options on Agent or shutdown. Preserve required `url_fetch.focus`, including null. Omit empty options when encoding. |
| Daemon and CLI response | Encode semantic input failures as `ErrorResponse(ErrorCode.BAD_REQUEST, safe_message)`. The CLI prints the safe message and exits 1. Existing socket unavailability, response timeout, framing and shutdown behavior remains in force. |

### Targeting examples

Both clients normalize once. The socket decoder only validates the normalized form. No provider alias is inferred from a model, upstream field, URL or the number of enabled providers.

| Explicit selector | Public options | Result |
|---|---|---|
| None | `{"tavily":{"max_results":5}}` | Keep the map. Other selected providers keep their own defaults |
| None | `{"max_results":5}` | Reject. Each outer value must be an object |
| `tavily` | `{"max_results":5}` | Wrap once under `tavily` |
| `tavily` | `{"tavily":{"max_results":5}}` | Accept the matching wrapper exactly once |
| `tavily` | `{"tavily":{},"max_results":5}` | Reject mixed wrapper and native fields |
| `tavily` | `{"tavily":5}` | Reject malformed matching wrapper |
| Only an LLM model | `{"temperature":0.2}` | Reject. No provider selector, so use an alias map |
| Any supported command | `null`, an array or a scalar | Reject. Only omission or an object is valid |

With a selector, a top-level key matching it is reserved for the explicit wrapper. To pass a native field with that exact name, nest it inside the wrapper. Other unwrapped keys are native fields for the selected target, even if their values are objects. A different name in that shorthand cannot reliably be distinguished from a native object. Never route it to another provider. Document this ambiguity. In contrast, a foreign **canonical map entry** always fails the daemon's target check, even when its value is empty. Validate target names before discarding empty slices.

For LLM aliases, validate the override independently against every selected invocation and its own defaults. If any invocation is invalid, reject the entire request before either branch of `scope=all`. Preserve duplicate invocations. No LLM search override is forwarded to internal Fetch stages, Agent search or OA.

## 4. Value, merge and field protection rules

### Structural checks

- Decode raw JSON strictly where the gateway owns decoding. Detect duplicate object names at all levels before conversion to a dictionary, including duplicates expressed with JSON escapes. Treat repeated `--options` as invalid. TOML duplicate definitions follow the parser. An MCP SDK that has already materialized an object cannot recover duplicate keys. Validate the received object without claiming duplicate detection before that boundary.
- Use JSON-compatible objects, arrays, strings, booleans, finite numbers and explicit null where the native destination supports it. Require nonblank string field names and valid UTF-8 text. Reject unpaired surrogates, unsupported TOML dates and times, non-finite values including overflowed floats and numeric values rejected by the serializer. Do not coerce numeric strings, booleans or dates. A boolean does not satisfy an integer constraint.
- For the new option inputs, the proposed limit is 32 nested object/array levels in each provider's native object, counting that object as level 1. Check before recursive work and again on the effective object. Exclude the alias map and transport envelope from the count. Use the same rule for the two public forms. Preserve existing LLM-only configuration behavior without a request override. Catch expected depth, decoding and encoding failures narrowly at parser boundaries. Avoid converting unrelated runtime errors to input errors.
- Retain the 1 MiB limit on the encoded request frame before the newline, including the normalized map. Do not split a request or truncate options. Reject an oversized frame once, discard through its delimiter and continue with the next frame. Keep the existing response limit. The LLM request-body budget is a separate limit applied to the actual prepared body.
- Validate JSON compatibility and the selected transport separately. A nested object is valid for JSON. For query parameters, allow only values with a defined encoding in the existing adapter. Reject unsupported nulls, arrays or nested structures before dispatch. Never serialize Python representations, splice raw query text, double-encode or silently drop fields. Protect keys already owned by a URL, path or query builder.

### Merge and conflicts

Check each input source before merging. Compute a fresh effective object, preserving omitted siblings and replacing arrays as a unit. An empty array, zero, an empty string and false are explicit values subject to validation. Null never removes a field. Reject a protected input even if the attempted value matches the gateway value or would later be replaced. A legal request override of a configured optional value is normal.

Use structural paths, including object members inside arrays. Preserve original spelling on output. For reserved-name checks, handle known case and separator variants of credentials and aliases accepted by the transport. Keep comparisons scoped to their actual path. Ordinary native casing and distinct field names must survive. Never interpret a literal dotted key as implicit nesting. Reject a path alias when the adapter's encoder would resolve it to the same protected destination.

| Field class | Policy |
|---|---|
| Authentication and routing | Protect credentials, authentication aliases, contact identities, endpoints, proxy settings, headers and cookies. Include query authentication such as `api_key`, `apikey`, `token` and `x-api-key`. Reject sensitive nested inputs. Do not resolve files, environment variables or credentials from option values. |
| Core business inputs | Each operation reserves its own query, URL(s), DOI, model, prompt/messages, target selectors and alternate spellings that change the target. Never infer a global ban on every key called `query` or `limit` at every depth. |
| Parser and protocol invariants | Protect required projections, output modes, fixed source restrictions, tool identity, RPC envelope and gateway-owned workflow controls. Reject known callback or executable-action fields outside the supported operation. Keep these declarations with the adapter. |
| Optional fields already validated | Preserve their validated domains at both configuration and request boundaries. Apply checks to the merged object when sibling fields are relevant. |
| Other native fields | Accept structurally valid, representable fields without a gateway-wide allowlist. An upstream service may ignore or reject a field. Do not invent a successful local validation of its upstream semantics. |

A path such as Parallel Fetch `advanced_settings.full_content` reserves that value and its descendants. Reject replacing `advanced_settings` with a scalar, array or null. Permit the sibling `advanced_settings.fetch_policy`. The final composer must refuse an unexpected core collision before sending that call. A missed declaration discovered only after preflight is an internal integration defect. Fail closed, never overwrite protected data, never resend without options and do not misreport successful local validation as a provider response.

### Existing operation-specific checks

| Operation | Required rules |
|---|---|
| Parallel | Supplied `mode` must be one of `turbo`, `fast`, `basic`, `advanced`. Omission leaves it out. Preserve the existing closed fetch-policy object. Its optional `max_age_seconds` is an integer at least 600, `timeout_seconds` is numeric and `disable_cache_fallback` is boolean. These fields do not change gateway timeout or cache policy. |
| Firecrawl | Search `limit` is an integer from 1 to 100 and `highlights` is boolean. Fetch `formats` is a nonempty, duplicate-free list of `markdown` or `rawHtml`. `parsers` is a duplicate-free list of `pdf` or `image` and may be empty. Use the same effective parser selection for diagnostics and final parsing, including retries. |
| Open WebSearch | Explicit `engines` must be a nonempty list of nonblank strings. Omission retains the current upstream default. Keep the conditional limit rule from the architecture. |
| arXiv | Keep gateway `query_fields` validation for the query compiler. Native `max_results` is an integer from 1 to 100. `sortBy` accepts `relevance`, `submittedDate` or `lastUpdatedDate`. `sortOrder` accepts `ascending` or `descending`. Protect compiled `search_query`. |
| Multi-transport or branched adapters | Check applicable credential variants before dispatch. You.com Free accepts only tool arguments inside its existing envelope. Baidu Qianfan and Zhihu each accept only their own declared branch objects under Search. Unknown optional fields inside a valid branch follow the ordinary native policy. Reject unknown branches, malformed branches and attempts to change their owned inputs before starting either branch. |
| LLM search | Keep Chat Completions' protected model and messages, native protocol forbidden fields, existing false-only flags and Anthropic's positive integer `max_tokens` requirement. A partial override may inherit that value. Validate the effective invocation before scheduling. Keep existing LLM configuration syntax. |

The public configuration migration table lives in the architecture. Moved names are rejected in their old locations. A native key that happens to match an old gateway spelling on an unrelated provider is governed by that provider's own policy.

## 5. Failures after validation

### HTTP, credentials and provider execution

1. Pass only the target's validated parameters to its adapter. Keep authentication per selected member. Do not mutate defaults or the prepared values during encoding, diagnostics or retries. A provider switch receives the new provider's own values.
2. Preserve `HttpExecutor` inspection and response decoding order. An applicable inspector's `ProviderResponseFailure.retryable` controls retry classification. For the ordinary status path, the current HTTP policy retries 408, 429 and statuses at least 500, plus its existing transport and timeout exceptions. Preserve rate gates, attempt budgets, backoff and applicable Retry-After handling. Keep bounded response, decode failure and custom protocol behavior.
3. An ordinary HTTP 400 does not trigger a same-member HTTP retry. Once translated to `ExecutionFailure`, it can still cause the existing credential pool to try an unattempted member. Do not change that policy based on free-form upstream messages. Do not retry by removing an option, reverting to configuration defaults or rewriting a query.
4. Leave LLM preparation and protocol retry ownership intact. A merged body that cannot fit the existing input budget still follows `LLM_STAGE_FAILED` with `input_budget_unfit` at preparation. Do not truncate native options or reserve a credential to fix an unfit input. The enclosing search continues to apply its ordinary pipeline aggregation rules.
5. Never catch arbitrary `TypeError` to infer whether an adapter accepts options and issue a second call. An invalid internal call signature is a defect. Keep ordinary parser failures, invalid candidates, file-write failures and socket errors in their existing boundaries.

### Search, Fetch and OA outcomes

| Outcome | Required handling |
|---|---|
| One keyword or paper provider fails upstream | Keep completed pipelines in existing order. A completed empty list still counts as a completed pipeline. If none complete, return `ALL_PROVIDERS_FAILED`. Preserve deduplication and result formats. |
| A selected LLM pipeline or one branch of `scope=all` fails | Preserve existing branch aggregation. Return a mixed result if at least one branch completes. Return `ALL_PROVIDERS_FAILED` when both branches fail. |
| Fetch finds a ready body or an unavailable record | Reuse the existing result. Never force a provider call because options were present. Valid followers share the leader's result for the same normalized URL and normalized focus. |
| Fetch provider execution fails | Try remaining candidates under existing scheduling rules. Execution failures alone end in `ALL_PROVIDERS_FAILED` without marking the URL unavailable. |
| Fetch candidates fail content checks | Continue normal fallback. If none is accepted and at least one semantic failure occurred, the scheduler returns semantic failure even alongside execution failures. Mark unavailable and return the existing `UNAVAILABLE_MESSAGE`. |
| Fetch LLM stage or Safety fails | Preserve the distinction between an execution error and explicit content rejection. An explicit Safety rejection marks unavailable. A stage exception follows the existing stage-specific path. Never skip a required check, return unchecked content or use provider options as an alternative focus instruction. |
| OA provider fails or times out | Keep best-effort per-DOI isolation and preserve the paper. Cache only successful resolutions and normal no-match outcomes. Do not cache an exception as a negative match. Preserve eligibility, normalized DOI identity and follower behavior. |

The URL store remains keyed only by normalized URL. An earlier accepted body or unavailable state can affect requests with different valid options. This is the deliberate scope decision tracked by [#143](https://github.com/Dingxingdi/agent-search-gateway/issues/143).

### Cancellation and cleanup

Propagate caller cancellation through the existing task, pool, scheduler and daemon cleanup paths. Never use cancellation as a reason to try another provider or credential. Preserve shielded singleflight followers, leader cleanup and the existing OA distinction between caller cancellation and cancellation of a shared lookup. Release reservations, rate waiters, URL locks and request IDs on all paths. Never write a partial option object back to configuration, a shared adapter, URLStore or a cache key.

## 6. Diagnostics and privacy

Treat options as untrusted input on successful calls and failed calls alike. A field may contain sensitive free text even when its name looks harmless. Pass credentials only through the existing credential configuration. Operator documentation must warn that CLI arguments may be visible in shell history or process listings and that upstream providers receive the accepted values.

- **Before transport.** Render fixed categories and known-safe paths only. Examples include `Invalid provider options. Expected an object.` and `Parallel Fetch cannot override advanced_settings.full_content.` Use a generic message for unknown aliases and arbitrary keys. Never include raw arguments, JSON fragments, configuration values, untrusted key names, model dumps or exception strings in a message. Exclude option maps from dataclass representations. Preserve an actionable old-to-new path for each known migration.
- **HTTP and prepared input.** Carry a per-call indication of user-supplied options separately from the parameters. Keep it across retries and credential fallback. Suppress request and response previews for affected calls, including JSON, text, XML, custom MCP envelopes and prepared LLM input. Extend the existing preview switch to text and XML forwarding. Suppress preview projection at LLM preparation as well as final logging. Keep stricter provider settings in effect. Do not disable ordinary no-option logging globally.
- **Diagnostic propagation.** Filter potentially echoed values before the first log event and before copying diagnostics into failures. The existing diagnostic field names alone cannot guarantee safety. Omit free-form upstream messages, reflected codes or types, full request URLs, raw response bodies, untrusted option names and exception chains that might include values. Cover retry callbacks, branch failures, HTTP diagnostics, `extra_body_keys` in LLM metadata, workflow exceptions with debug tracebacks and downstream reports. Use structural counts, trusted operation identifiers, validated local reason categories, status, timing, byte counts and attempt numbers instead. If sanitization fails, omit the detail without changing the business outcome.
- **Compatibility.** Keep existing LLM configuration-only behavior and its trusted static diagnostics where safe. Request overrides must never reveal arbitrary keys through the prior LLM key-list logging path. Preserve results that are ordinary application content. Never add option metadata to search JSONL or Fetch output.

## 7. Review criteria

- A locally invalid option on the last selected target prevents the first target from starting. No input failure becomes a credential fallback, a partial search success or a cached unavailable URL.
- A structurally valid option rejected only by the service follows the current HTTP, pool and workflow rules. No attempt silently drops the requested override.
- CLI, MCP and direct socket inputs agree on targeting and effective values. Error presentation follows the boundary table. A failed NDJSON frame does not poison the next valid request.
- With distinct sentinel strings in nested names, values and echoed upstream errors, no sentinel appears in gateway-generated diagnostics, public errors, exception details or debug previews. Verify both successful and failed attempts.
- A subsequent unmodified request sees unchanged defaults and ordinary admission behavior. Existing cancellation, resource release, cache identity and result formats remain intact.
