# Error handling for explicit provider request options

Draft for review · 2026-12-18 · [Approved architecture](../architectures/20261218-provider-defaults.md) · [v9.0.0 baseline](https://github.com/Dingxingdi/agent-search-gateway/commit/877ccce425d7f61ee2383a4d27b8e2d221415680)

## 1. Failure boundaries

An omitted optional setting is valid. The gateway sends no value for it. An explicit value receives the same checks even if it equals a previous default. Never restore an old value, discard an invalid field, or repeat a failed request with different options to make it succeed.

Use the existing error codes, response envelope and exit conventions. This design changes the handling of missing optional fields and the approved ZenRows mode rule. It preserves the [unified Search and Fetch failure contract](20261216-unified-search.md) elsewhere.

| Where the problem is detected | Outcome | Work allowed |
|---|---|---|
| Invalid TOML, missing active requirement or invalid configured field | `ConfigFailure` with `config_error` | Doctor reports a failed check. Daemon startup stops before dispatch. No rewrite of user files. |
| Invalid CLI syntax | Usage error, exit 2 | Do not echo rejected arguments or open the socket. |
| Invalid CLI JSON or option structure | Safe error on stderr, exit 1, empty stdout | No socket request. |
| Invalid MCP tool arguments | `INVALID_PARAMS` | No daemon call. A subsequent adapter or daemon failure uses the existing `isError=true` mapping. |
| Invalid socket frame, selection or known option conflict in an invocation | `bad_request` | Reject the entire request before starting any provider. |
| Valid Search selection with no compatible input binding | `no_search_providers` | Do not widen the selection or write an empty result as a substitute. |
| A provider refuses a locally valid field, times out or returns an unusable envelope | Existing execution failure for that attempt | Apply existing retries, credential fallback and operation-specific recovery. |
| Unexpected failure preparing a request | Existing sanitized internal failure boundary, normally `protocol_error` | Discard the unfinished plan. Never submit unchecked input. |

## 2. Configuration and request validation

### Configuration

Both `doctor` and `start` use `load_toml` and `resolve_config`. A name such as `required_defaults` identifies fields the operator must supply. It never authorizes a replacement value.

1. Preserve existing syntax, removed-key, credential, capability and operation checks. Continue to reject native settings under a credential and removed top-level spellings even when a replacement also exists. If a dotted example lands under a credential, keep the credential-level rejection.
2. Validate each explicit operation object independently. Apply known shape and field checks even for disabled operations. Only enforce activation requirements when the relevant capability is enabled. A future request cannot repair invalid configuration.
3. Validate the configured options against every eligible credential transport and its bound endpoint keys. Check OA defaults for each enabled member with its own protected contact. Do not reserve credentials or call an upstream API to determine whether an option is valid.
4. Report a safe configuration path and the expected constraint. For example, `web_providers.linkup.extra_body.search.depth is required`. Never quote the value or reproduce a TOML line. Doctor retains independent directory checks and its existing health-check scope. Configuration failure keeps exit 1 and startup cleanup. Status retains its separate socket check.

| Setting | Omitted | Present |
|---|---|---|
| Linkup Search `depth` | Fail only when Search is enabled. A supplied request depth cannot satisfy startup. | Accept the existing four values. Validate an explicit value even when the Search switch is off. |
| Unpaywall `contact_email_env` | Required on each enabled member. | A disabled resolver accepts a valid reference without reading its value. An enabled resolver requires the referenced value. Keep contact data out of native options. |
| Optional operation or individual native field | No error and no insertion. An empty native object is a valid input. | Validate what is present. Keep existing support for native extensions without a comprehensive vendor allowlist. |

### Before executing a request

The daemon remains authoritative for direct socket callers. Preserve existing validation order, including `empty_query`, `invalid_url` and the shutdown gate.

1. Resolve all Search selectors, including any added defaults, or normalize the Fetch URL and validate the alias map. Reject unknown targets even when their override is empty. Preserve the current bare-name, family-prefix and overlap rules. OA settings are configuration only.
2. For each entry, work on fresh owned data. Check the configured layer, then the override's structure, controls, protected paths and transport restrictions. Merge only explicit fields. Validate the effective combination before planning calls. A constraint may span the two layers.
3. A missing field skips its individual check. Test membership before indexing. Preserve `false`, zero, empty strings and empty arrays wherever the field permits them. Explicit native JSON null remains a literal only where accepted. It cannot erase a configured key. No truthiness fallback, coercion or implicit clamping.
4. Validate selected entries even if a later input check would skip them. Preserve target-specific encoding checks and pure input binding. An unsupported input form can skip a valid binding. For example, Linkup fast with a question alone has no compatible input. An invalid depth rejects the plan.
5. Convert known native validation failures through `OptionError` into `ConfigFailure` for TOML or `InputFailure` for requests. Keep the fixed request diagnostic `Invalid provider options`. Unexpected indexing errors and collisions between gateway and native fields indicate defects. Do not catch broad exceptions and reinterpret them as omission.

Preserve the 32-level native object/array bound, duplicate-key rejection where raw input is available, finite JSON checks, non-null query scalars, endpoint bindings, the 65,536 encoded-query bound and socket frame limits. Preserve the existing exception for an oversized derived secondary goal. Never truncate or drop a user-supplied setting to fit.

On rejection, do not advance a credential cursor, charge quota, start any model or provider, join shared work, read or mutate a result cache, admit a URL or create a result file. Request IDs, safe diagnostics and cleanup retain their existing lifecycle.

## 3. Adapter decisions

### Independent optional fields

| Operation | Accept | Reject locally |
|---|---|---|
| Firecrawl Search | Neither, either or both of `limit` and `highlights`. Preserve `highlights=false`. | A supplied limit that is not an integer in 1–100, a Boolean used as an integer, a non-Boolean highlights flag or an attempt to enable Search scraping. |
| Firecrawl Fetch | Omitted `formats` and `parsers`, either field alone, or both. An explicit empty parser list disables both parsers. | Empty formats, non-lists, duplicates, wrong element types or unsupported members. Keep formats limited to `markdown` and `rawHtml`, parsers to `pdf` and `image`. |
| arXiv Search | Any subset of `max_results`, `sortBy`, `sortOrder`, including none. Preserve the compiled query. | Non-integer, Boolean or out-of-range counts (1–100), sort keys outside `relevance`, `submittedDate`, `lastUpdatedDate`, orders outside `ascending`, `descending`, or attempts to replace the compiled input. |
| open-webSearch | Engines alone, limit alone, both, or neither. Keep order and explicit limits. | An empty list, a non-array, a non-string member or a blank engine. Do not inject 50, infer engine availability or silently cap a supplied limit. |
| Baidu Qianfan and Zhihu | Missing branch settings, an empty branch or an explicit subset. Build each request from its own data. | Unknown branch names, non-object branches or changes to protected inputs. A malformed branch stops the whole plan before either call. |
| You.com | A setting compatible with every eligible REST or free MCP member. Count may be absent. | An override that conflicts with a possible transport, even when a different member would run first. Keep MCP envelopes and authentication private. |

The other counts, sorting choices, extraction effort, response lengths and nested settings in the [migration inventory](../architectures/20261218-provider-defaults.md#32-provider-integration) follow the same omission rule. Do not manufacture parents for absent settings. Preserve existing bounds for fields with local validation. A provider's undocumented or account-specific restriction can still cause an execution failure.

### ZenRows across layers and credentials

Apply the rule to Search and Fetch separately. Keep output selectors, target URLs, authentication and executable actions protected. Only the native `mode` key changes its status.

| Effective inputs | Decision |
|---|---|
| Mode absent | Do not add a mode. Validate other options under their normal rules. |
| Explicit `mode="auto"` alone | Send the setting once. |
| A supplied `mode` value other than the exact string `"auto"`, including null | Reject at the owning boundary. |
| Auto with `js_render` or `premium_proxy` in the same operation | Reject by presence, even when a manual flag is false. A false flag still occupies a query key. |
| TOML supplies one side and a request supplies the other | Reject the request before dispatch. Keep the valid configuration available for later calls. |
| A static endpoint binds a key that a supplied field attempts to override | Retain the endpoint-collision error. Do not rewrite credentials or select a different member to avoid it. |

Check combinations against each actual eligible destination, including fixed query names that would be sent alongside supplied fields. For example, a member with a bound `js_render` cannot receive `mode="auto"`. Keep endpoint data private. Never combine unrelated query pairs from separate members into one imaginary request. Keep vendor-specific rules in the ZenRows adapter.

### Firecrawl PDF results

Compute the PDF decision once for the attempted Fetch and use it for response diagnostics and parsing. Preserve the absence of a field on the wire. Keep this decision local to the attempt so concurrent calls and retries cannot change each other.

| Effective `parsers` | Meaning for the response |
|---|---|
| Absent | Follow the existing v2 endpoint's default PDF parsing behavior. Allow usable extracted text. |
| List containing `"pdf"` | Expect parsed text. Preserve the ordinary content checks. |
| `[]` or a list excluding `"pdf"` | Treat an identified unparsed PDF as an unusable provider response. Preserve MIME type normalization, including parameters on `application/pdf`. The raw file must not reach Judge, the URL store or the user as text. |

Empty content, an invalid envelope or an unparsed PDF is an adapter execution failure. Preserve credential and Fetch fallback. Never treat a PDF parser choice as evidence that a returned body is usable. Never enable a parser, add a format or repeat the request with alternate options as recovery. An attempt may already have incurred charges.

## 4. Failures after dispatch

| Situation | Required outcome |
|---|---|
| Upstream rejects a locally valid option or an omitted value | Preserve status classification and the original request settings. An ordinary HTTP 400 does not earn a same-member HTTP retry. Existing pool rules can still allow credential fallback. |
| Retryable status, network timeout or credential failure | Apply existing response inspection, retry budgets, `Retry-After`, physical-attempt accounting and pool limits. Reuse the same option snapshot and rebuild only attempt-specific data such as authentication. |
| One Search invocation or remote branch fails | Retain completed siblings in the established order. A completed empty batch counts. If every scheduled invocation fails, return `all_providers_failed` without publishing a result. Keep finalization failures distinct from empty results. |
| Fetch receives valid options for a cached URL | Validate before cache reuse or joining singleflight. Valid options never force refresh. An invalid follower cannot affect the leader. If new retrieval is needed with no Fetch provider, return `no_url_fetch_providers`. |
| Fetch exhausts providers | Execution failures alone yield `all_providers_failed` and leave the URL retryable. If at least one scheduled body was semantically rejected and none succeeded, retain the existing successful unavailable response and terminal state. |
| Fetch dependency fails | Preserve Judge, cleaning, safety and focus failure boundaries. Do not spend another Web attempt to compensate for a failed Judge stage. |
| OA enrichment fails for a DOI | Preserve the paper and existing metadata, continue other lookups and leave the failed lookup uncached. A normal no-match remains distinct. |
| Owner is cancelled | Propagate cancellation, drain owned work, release reservations and preserve shared-work cancellation rules. Never start fallback on cancellation or replay after a lost response. |

## 5. Diagnostics and migration

- Preserve private-option handling from the first observable event through failure causes and fallback. A nonempty explicit option object remains private even when its value matches a removed default. An internal empty branch wrapper must not change that classification.
- Use trusted paths, operation names and fixed failure categories where safe. Keep rejected input, credentials, contacts, URLs with query strings, raw option keys and values, reflected messages and private previews out of diagnostics. A diagnostic failure must not change a business outcome.
- Missing optional fields and possible price changes are documented migration effects. They do not cause runtime warnings, retries or new errors. Explain how to pin previous settings and restart. Preserve explicitly configured old values, including old template choices. Never change an operator's file or introduce a silent compatibility fallback.
