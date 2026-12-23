# Architecture — dblp v1, Decodo results and provider discovery

**Approved · 2026-12-23 · Base `d71f1c2` (v11.1.0) · [Issue #156](https://github.com/Dingxingdi/agent-search-gateway/issues/156)**

Three user-visible changes belong in this release. Searches can use dblp's dedicated API, Decodo can return more of each search snippet, and an agent can ask the running gateway which names and interfaces it accepts. The exact English tool descriptions and CLI help appear in [section 6.3](#63-mcp-tool-copy) and [section 6.4](#64-cli-help-copy).

## 1. Scope and assumptions

### In scope

- Change the dblp publication endpoint in the adapter default and example configuration. Identify the application explicitly in the example. Document complete identified and anonymous rate settings, existing-install migration, and what the checks actually establish.
- Keep both Decodo Search response formats and the current Markdown Fetch path. Merge the updated Search snippets and document the two optional request controls, limits, and costs.
- Extend `asg status` and its long alias. Add a zero-argument `status` MCP tool. Share one read-only daemon request. Describe Search and Fetch independently, including examples, defaults, cost implications, and return formats. Keep the tools discoverable offline.
- Update public contracts, examples, release guidance, existing assertions and opt-in checks that encode the old behavior. Historical specifications retain their original meaning.

### Boundaries

Keep Search and Fetch argument acceptance, provider selection, retry ownership, quota identity, URL state, aggregation, result storage and MCP transports intact. No user-file edits, automatic endpoint rewriting, new credentials, version bump, provider health requests, model discovery, daemon polling, change notifications or dynamic tool schemas. An agent chooses its own workflow. Status is optional for ordinary searches and direct Fetch calls.

### Evidence and limits

| Check on 2026-12-23 | Observation | Design consequence |
| --- | --- | --- |
| Three isolated v1 GETs through the existing dblp adapter, spaced at least three seconds apart, `h=2` and one attempt per query | HTTP 200 and XML for all three. Two queries returned two usable hits each. The aggregator retained their titles, keys and record links. A synthetic unmatched query yielded zero hits. | Reuse the XML path. This small sample supports migration. It cannot establish long-term availability or the behavior of a live 429. |
| The two anonymous requests and one request identifying `agent-search-gateway_11.1.0` | The anonymous policy advertised 10/10 s, 60/60 s and 600/86,400 s. The identified policy advertised 20/10 s and 120/60 s without a daily window. | Encode these observed windows and the [published pacing guidance](https://blog.dblp.org/2026/12/16/introducing-our-new-dedicated-home-for-automated-api-access-to-dblp/) in the template. Do not interpret remaining counts as policy. |
| One Decodo Search and one Fetch through the current adapter | HTTP 200 for both. The Search key returned 8 `organic` rows. A single native Fetch result produced 156 characters matching the public example page. | Preserve legacy behavior. The updated Search branch needs independent documented fixtures. This account has yet to demonstrate that branch live. |
| Local CLI parser and MCP STDIO discovery | Help lacks the Search output path and the meaning of `focus`. The MCP tools have no individual field descriptions. | Add static help and per-field descriptions. Only an explicit status call needs the live list. |

## 2. Architecture summary

The daemon constructs a small immutable list of public interfaces from the same resolved declarations that build its successful runtime. A strict local `status` request exposes just this list. A shared client validates the reply and gives each frontend a typed result. The CLI renders human-readable text. MCP returns one JSON text block. Both continue using their existing Search and Fetch paths. The only provider-specific production changes are the dblp endpoint default and Decodo's Search projection.

## 3. Design decisions

### 3.1 Provider integration and release maintenance

#### dblp publication search

Use `https://api.dblp.org/v1/search/publ/api` when the adapter receives no endpoint. Pass any explicit `api_url` through unchanged, including the former official URL. Keep `q`, `format=xml`, current request option validation and the existing `result/hits/hit/info` mapping. Retain the key attribute and record-URL fallback, DOI extraction, title handling, and ordinary `https://dblp.org/rec/…` landing links. The API host change applies only to requests. An existing installation needs a manual edit and daemon restart.

Use the following replacement in `config.example.toml`. Place the option before the credential array so it belongs to the interface.

```toml
[providers.dblp]
academic.enabled = true
academic.extra_body.app = "agent-search-gateway_11.1.0"
# academic.extra_body.h = 10

[[providers.dblp.credentials]]
api_url = "https://api.dblp.org/v1/search/publ/api"
min_interval_seconds = 0.5
rate_limits = [
  { requests = 20, period_seconds = 10 },
  { requests = 120, period_seconds = 60 },
]
# For anonymous access, remove academic.extra_body.app above and replace
# both active rate settings with the following settings.
# min_interval_seconds = 1
# rate_limits = [
#   { requests = 10, period_seconds = 10 },
#   { requests = 60, period_seconds = 60 },
#   { requests = 600, period_seconds = 86400 },
# ]
```

The existing option composer carries `app` as a query parameter. The template opts in. The adapter never invents an identifier. Leave the page size to dblp unless explicitly set. Advise operators using custom endpoints to review the identifier and limits before copying. Rate windows belong to the credential, apply to each real attempt, and remain daemon-local. An individual request override cannot switch those windows. A restart loses local history. Other clients may share an upstream limit.

Add the template value to step 1 of `RELEASING.md`. At release preparation set it to `agent-search-gateway_` plus the exact Python package version, including any prerelease suffix. Extend the existing template contract in `tests/support/template_config.py` to check this against the canonical `__version__` and retain the narrow assertion on other explicitly set options. The existing release checks already compare package and project versions. This catches drift without a second runtime version source or an installer that rewrites user TOML. Copied configurations retain their old identifier until their owners update it.

Replace the blanket README warning with the measured v1 result and its limits, directions for editing the existing tables, and the `academic.enabled = false` workaround. Do not silently return to the old website after failures. Keep HTML challenge responses on the protocol-failure path, HTTP 429 on shared retry and cooldown handling, and a well-formed empty `hits` container on the successful zero-hit path. The opt-in checker should separately report HTML or a recognizable challenge page, malformed XML, HTTP 429 with any valid retry delay, and valid empty XML. Use response metadata and bounded in-memory checks. Report only a classification and safe counts. A parse error alone does not prove a challenge. Never force a live rate-limit failure.

### 3.2 Decodo Search and Fetch

Keep the origin `https://data.decodo.com`, Bearer Web Data API key, independent opt-in switches and shared per-key rate configuration. Choose the format from each response. No account detection call, version cache or deprecated credential fallback.

1. Require the existing Search success status `done`. Choose `search_results` by **key presence**, even when empty. Only when absent use `organic`. Validate that the selected value is an array. Carry that choice to the projector instead of guessing the format from each row.
2. For updated rows, take a list-valued `outline`. Retain strings only, trim the ends, discard blank strings, and deduplicate by exact trimmed value in first-seen order. Preserve case, punctuation and internal whitespace. Join survivors with one space. This makes the existing single snippet useful to every consumer without creating a new result field.
3. If no usable string survives, use the existing `description` path. For legacy rows always use `description`, even with an `outline`. Leave missing, null or invalid fallback values to the current optional-string and candidate-validation rules. Never prepend `description` to a usable outline. The [updated API](https://help.decodo.com/docs/web-data-api-search-parameters) uses the first snippet as that field.
4. Retain the shared `link`, `title`, snippet validator, per-row tolerance, counts and URL admission. An outline is search metadata, never a cached page body. The extra text can increase downstream tokens. No additional request is needed.

```json
{"status":"done","search_results":[{"link":"https://example.org/","title":"Example","description":"First.","outline":[" First. ","","First.",null,"Second."]}]}
```

The example yields one snippet, `First. Second.`. If this row came from `organic`, the snippet would be `First.`.

Retain `POST /v1/scrape` with normalized URL and `markdown=true`. Preserve plain Markdown and native single-result decoding, including safe handling of page text resembling JSON. The existing option path accepts the two controls below. Add these lines inside the existing provider table before its credentials, leaving both commented.

```toml
# Updated Search accepts 1–20 results, with an upstream default of 10.
# web.extra_body.limit = 20
# Real-time universal Fetch can omit navigation, headers, footers and sidebars.
# fetch.extra_body.main_content = true
```

Update `docs/provider-rate-limits.md` and the user guides with the account split and verification date. [Updated Search](https://help.decodo.com/docs/web-data-api-search-introduction) accepts `geo` and `gl` with `geo` taking precedence. It ignores legacy `page`, `locale`, `uule`, `url` and `input_encoding` options. Never simulate pagination. Preserve existing gateway-protected fields. [Main content](https://help.decodo.com/docs/web-data-api-scrape-parameters) defaults off and can remove useful links.

The [billing table](https://help.decodo.com/docs/web-data-api-billing) lists USD 1 per 1,000 updated Search requests at 10 requests/s on every plan. Legacy Search ranges from USD 0.40 to 0.75 per 1,000. On the free and USD 19 plans, standard/premium Fetch rates per 1,000 are USD 0.50/1.00 without JS and USD 0.75/1.50 with JS. Cite the billing rules for billable outcomes and larger plans. Keep the sample's shared 10/s starting point separate from any guarantee about an individual account. Changes to these two optional fields leave the gateway's default payloads intact.

### 3.3 Runtime and state ownership

**Project the loaded declarations once.** In `Runtime.build` derive a tuple of `(name, interfaces)` pairs from `config.providers` in declaration order. For each provider, intersect its resolved `interfaces` keys with the ordered public set `web`, `academic`, `fetch`. Drop empty intersections. Preserve spelling and case. Retain a public interface on a provider also used internally. Include native, custom LLM and Agent providers by the same rule. Publish the tuple only with a successfully built runtime. Extend the daemon's `RuntimeLike` contract and its test doubles.

`active` alone is insufficient. A model used only for post-processing may be active. A resolver may expose only `resolve`. Neither belongs in the list. The list reports enablement, independent of a particular query, URL, quota, cooldown, subscription, credential count and Fetch scheduling order. Include Fetch-only providers, even when they support only some URLs. Describe `fetch` as a capability. It cannot be used in a Search selector or as a way to pin Fetch.

The runtime retains one small copy of the names and labels until shutdown. Re-reading disk could expose uncommitted edits and fail when a frontend lacks the daemon's environment. Looking at the installed registry would include disabled providers. Deriving the list from one user-supplied search would lose enabled interfaces incompatible with that input.

### 3.4 Local protocol, lifecycle and compatibility

**One explicit request.** Add a frozen `StatusRequest` to `models.Request` and a strict `{"type":"status"}` branch to both directions of `protocol.py`. Use the existing NDJSON connection, response envelope and size bounds. Reject additional fields. Check shutdown state in `ForegroundDaemon._dispatch` before returning the public projection. Handle this control request outside `_dispatch_business`. It never reserves a search ID, enqueues a workflow, reads a URL, starts a provider, consumes permits or changes shutdown behavior. Keep the synchronous projection access short and perform socket I/O outside the state lock.

**Keep the meaning of the CLI liveness exit code.** Today the socket probe connects and closes without writing. For status only, retain the checked connection long enough to exchange one control frame. Factor the existing socket inspection and connection classification in `socket_probe.py` so startup can still use the original connect-and-close path with no writes. Share the existing encoding, bounded line read and response parser from `protocol.py` with the status exchange. Preserve the ordinary `send_request` interface and all existing business timeouts. A probe followed by a second connection could observe two different daemon generations.

The existing two-second connection timeout still applies. Bound the additional control exchange (write, drain and response) to two seconds in total, once. Close the writer on every path, bound cleanup and propagate cancellation. The additional wait is the trade-off for listing providers. The timeout is local and independent of upstream HTTP settings. Keep the socket's non-following file-type check. Never repair or remove a socket path from either status frontend.

**One shared reader, two renderers.** Put the validated provider view and read-only query in `status.py` or an equally small dependency-free sibling if needed to avoid an import cycle. Return the socket classification plus an optional validated inventory. Distinguish an empty inventory from an unavailable one. Preserve the existing CLI first line, exit status, diagnostics and streams for each socket state. After a successful connection print the inventory or an explicit unavailability line. A live legacy listener can therefore retain exit 0 while indicating that the inventory could not be obtained. CLI consumers parsing the entire old single line must migrate. MCP callers need reliable data, so a live but invalid or unsupported response yields a safe tool error. See [section 6.2](#62-status-results).

**Keep discovery static.** CLI help and MCP `tools/list` require neither gateway configuration nor a live socket. Only `status` queries the list. Both STDIO and Streamable HTTP use the same MCP registration. Adding a third tool changes the catalog once at upgrade. Restart the MCP server and refresh the client tool list for that upgrade. An existing session can then request a fresh inventory after a daemon restart without changing the descriptions. There is no background refresh or mandatory status preflight.

### 3.5 Privacy, rendering and validation

Construct status data by copying only public names and the three allowed interface labels. Never serialize providers or their attributes and then try to redact them. Exclude model names, credentials, environment identifiers, addresses, endpoint URLs, proxy details, Fetch stages, options, quota state and logs. Public aliases are visible to every connected client. Advise operators to use non-sensitive aliases. Preserve the existing MCP transport trust boundary.

Parse the inner status JSON strictly using the project's duplicate-key checks. Validate both levels before rendering, including name rules and control of interface labels. Never forward arbitrary peer text. Match names exactly. In CLI rows display simple names as-is and JSON-quote unusual names with control characters escaped so a name cannot inject a status line or terminal sequence. Serialize the same exact name as a JSON key in MCP. Treat aliases as data. Avoid new logs of the inventory or raw responses.

### 3.6 Agent-facing contracts

Keep the command-line parser and MCP input schemas static. Use shared short descriptions where the semantics coincide. Put format-specific details in the corresponding frontend. Explain the at-least-one-input rule in prose and preserve the existing `empty_query` path. Adding a schema constraint that rejected an empty call before the common parser would change the error contract. Add descriptions to every Search and Fetch field, including nested selectors. Preserve existing types, strictness and null handling. Use a strict empty object for the new status tool.

The default advice favors coverage. Actual dispatch still depends on enabled providers and usable inputs, and broader selection may cost more. Neither tool description prescribes an order between Search and Fetch. Never embed the current inventory in help, schema enums or descriptions.

## 4. Component catalog

Paths below are relative to `src/agent_search_gateway/` unless marked otherwise.

| Component | Responsibility and interface | Dependencies | Owned state | Role |
| --- | --- | --- | --- | --- |
| `providers/academic/dblp.py` | Build the configured GET, validate XML and map `PaperSearchHit` | Academic executor, option policy, normalizers | Endpoint per adapter | Source and mapper |
| `providers/web/decodo.py` | Discriminate arrays, project updated snippets and retain `URLFetchCandidate` decoding | Existing HTTP and web helpers | Existing connection fields only | Source and mapper |
| `runtime.py` | Build immutable public names and interfaces alongside the orchestrators | Resolved provider declarations | One inventory per daemon lifetime | Producer |
| `models.py` and `protocol.py` | Carry `StatusRequest` and strictly frame replies | Existing response types and JSON codec | Per-connection decoder only | Wire boundary |
| `daemon.py` | Admit a read-only control request while running | Runtime view and lifecycle lock | Existing lifecycle | Dispatcher |
| `socket_probe.py` and `status.py` | Inspect, connect once, validate inventory and render CLI lines | Local Unix socket and protocol primitives | Per-call result | Reader and validator |
| `cli.py` | Help, static examples and unchanged command routing | Standard library parser, status runner | None | CLI boundary |
| `mcp/server.py` and `mcp/adapter.py` | Static three-tool catalog, explicit dispatch, JSON text rendering | Existing optional SDK and shared reader | Existing connection context | MCP boundary |
| Root example config, guides and template contract | Publish opt-ins, migration and package-matched dblp identifier | TOML, package version, documented limits | Versioned example only | Release boundary |

## 5. Data flow

### 5.1 Start, inspect, stop and reload

```text
start [--debug]
  use the existing socket ownership probe without sending a control frame
  if the path cannot be acquired, follow the current startup failure policy
  resolve TOML and credentials once
  if invalid, fail startup without exposing any inventory
  build runtime resources and public pairs in declaration order
  if assembly fails, clean up and publish no runtime
  serve requests with the completed runtime until shutdown

doctor
  use its existing independent configuration, directory and dependency checks
  report failures through doctor, leaving the running inventory untouched

stop
  use the existing shutdown request and drain policy
  if already stopped, retain the current successful CLI outcome
  discard in-memory state with the runtime
  the next start rebuilds the inventory from the latest valid configuration
```

### 5.2 Help, discovery and explicit status

```text
CLI help or MCP tools/list
  render static definitions and examples without a socket or configuration
  return immediately

CLI status or MCP status
  if arguments supplied, reject locally before touching the socket
  inspect the socket path and attempt one bounded connection
  if missing, return the offline result for this frontend
  if refused, invalid, timed out or inaccessible, classify and report safely
  on connection, send only the status request
    daemon validates the type and exact fields
    if shutting down, return the existing shutdown error
    otherwise serialize the immutable public inventory as SuccessResponse.text
  if no valid reply within the exchange budget, report inventory unavailable
  otherwise parse the envelope and strictly validate the inventory
  if valid, format the complete result for this frontend, including an empty list
  on cancellation, propagate it
  always close the connection
```

### 5.3 Search through CLI or MCP

```text
parse and normalize inputs, validate providers, interfaces and overrides
if invalid, return the existing frontend error without provider I/O
build a call plan, skipping incompatible inputs
if no calls can run, return no_search_providers
for each planned call under normal concurrency and quota rules
  for dblp, prefer the terms and compose q and XML format with effective options
    GET the selected URL using the existing executor
    on 429, apply Retry-After or ordinary bounded backoff within the attempt budget
    on terminal HTTP error or timeout, fail this invocation
    on malformed XML or invalid envelope, fail this invocation
    otherwise map valid records or return successful empty hits
  for Decodo, POST /v1/search with the bound query and allowed options
    on transport failure or timeout, follow existing HTTP policy
    on invalid status or array, fail this invocation
    otherwise project snippets according to the chosen key and validate rows
  for other providers, follow existing paths
if every invocation failed, return all_providers_failed
otherwise admit web results, aggregate papers and run configured OA enrichment
write the usual mixed JSONL file, including the zero-byte success case
CLI returns its absolute path
MCP validates and reads that file, returning its text or a safe read error
```

### 5.4 Fetch through CLI or MCP

```text
validate the HTTP(S) URL, trim focus and prepare the optional provider map
if invalid, reject the call even when a cached body exists
use existing URL serialization, cache and configured provider order
if Decodo is selected for an eligible URL
  POST /v1/scrape with URL, markdown=true and permitted options
  decode plain Markdown or a validated native single result
  on timeout, rejection or invalid content, retain the existing retry/fallback path
if providers cannot produce an accepted body, preserve the existing error or unavailable result
apply the normal content and safety stages for the stored state
if rejected, return the existing unavailable message
if focus is nonblank, return a model-generated summary for this call
otherwise return the accepted text
if a required model stage fails, preserve llm_stage_failed
```

## 6. Interfaces and contracts

### 6.1 Internal status protocol

The new local request is a single JSON object followed by a newline.

```json
{"type":"status"}
```

The daemon uses the existing success envelope. The `text` string contains a JSON object with exactly `running` and `providers`. Only a running daemon can send a successful reply. A protocol example with one dual-interface provider follows.

```json
{"ok":true,"text":"{\"running\":true,\"providers\":{\"valyu\":[\"web\",\"academic\"]}}"}
```

Require literal `true` on the wire, a string-keyed map and a nonempty array of distinct known public labels for every included name. Allow an empty map. Preserve exact nonblank, colon-free names. Reject unknown fields, malformed frames and duplicate keys. The internal frame remains private to the matching gateway programs. No protocol version negotiation is needed.

### 6.2 Status results

The following CLI and MCP examples show the same hypothetical daemon. They make no promises about installed names. Either CLI name accepts `status` without additional flags.

```text
[ok] daemon running
Enabled providers:
  tavily  web, fetch
  arxiv   academic
  dblp    academic
  valyu   web, academic, fetch
  decodo  web, fetch
```

```json
{
  "running": true,
  "providers": {
    "tavily": ["web", "fetch"],
    "arxiv": ["academic"],
    "dblp": ["academic"],
    "valyu": ["web", "academic", "fetch"],
    "decodo": ["web", "fetch"]
  }
}
```

The MCP success payload is one `TextContent` holding JSON, with `isError=false`. Whitespace is illustrative. The MCP adapter formats a validated object and omits `outputSchema` as for the other tools. Keep the input schema at `{"type":"object","properties":{},"additionalProperties":false}`. Accept an empty argument object or omitted arguments. Unknown fields are invalid parameters. Explicitly dispatch all three names so a status call cannot fall through to Fetch.

| Observation | CLI stdout and exit | MCP result |
| --- | --- | --- |
| Valid reply, zero public interfaces | Existing success line, then `Enabled providers: (none)`, exit 0 | `{"running":true,"providers":{}}` |
| Missing socket | `[info] daemon not running`, exit 1 | `{"running":false,"providers":{}}` as a successful observation |
| Refused, invalid socket, connect timeout or OS error | Existing classified diagnostic, exit 1 | Safe tool error indicating status could not be determined |
| Connected, inventory unknown, incompatible or timed out | Original liveness line, then `[info] provider list unavailable`, exit 0 | Safe tool error, without an invented empty map |

Preserve existing unexpected-error and cancellation handling. An accepting listener alone cannot establish gateway identity. A valid inventory cannot establish provider health. A future caller needing that distinction should consume the indicated state, never infer it by counting rows.

### 6.3 MCP tool copy

The following English text is the proposed copy delivered by `tools/list`. Each field description belongs on its JSON Schema property, including the nested entry fields. Keep the same copy across STDIO and Streamable HTTP. Example names are conditional on enablement.

#### `search`

> Find web sources and academic papers for one information need. Supply keywords, a question, or both. For broad coverage, supply both concise terms and a complete question. Omit providers by default. This runs every enabled search interface that can use the input. Use status for exact provider names and enabled interfaces. Omitting interface in an entry tries all enabled search interfaces for that name, which can increase costs. Return JSONL text with web and paper rows, or an empty string for no results. Snippets can be incomplete and generated results may be unverified. Keep secrets out of queries and options.

| Property | Description |
| --- | --- |
| `keywords` | Nonempty array of nonblank terms for one search expression. Use key concepts, names and qualifiers. Terms are joined with spaces. Some sources, including arXiv, require keywords. |
| `question` | One nonblank natural-language question with the context and constraints for the same search. LLM and Agent searches require it. Calls missing their required input are skipped. |
| `providers` | Optional object mapping each exact, case-sensitive provider name to a nonempty array of call entries. Each entry can make separate calls. By default only named providers run when this object is supplied. Omit unused fields. If dblp is enabled, `{"dblp":[{"interface":"academic"}]}` selects its academic interface. |
| `providers.*[].interface` | Select web or academic for this entry. Leave it out to try both where enabled. Check that any overrides apply to every selected interface. |
| `providers.*[].model` | Model override for this LLM or Agent call. Put it directly in the entry. Native search providers reject model overrides. |
| `providers.*[].extra_body` | Provider-specific options for this call, merged over its configured defaults. Supported for native and LLM searches. Agent searches reject this field. |
| `include_others` | With providers set, pass true to also run eligible providers whose names you omitted. Defaults to false for an explicit selection. This leaves the interfaces selected for named providers unchanged. |

Example of broad discovery.

```json
{"keywords":["graph neural networks","molecular properties"],"question":"How do graph neural networks predict molecular properties?"}
```

Example of one academic call when `dblp` is enabled.

```json
{"keywords":["graph neural networks"],"providers":{"dblp":[{"interface":"academic","extra_body":{"h":5}}]}}
```

#### `fetch`

> Fetch an HTTP(S) URL directly, including a URL you already know. Omit focus for the accepted page text. Supply focus for a model-generated summary about that topic. The result is text and may report that the URL is unavailable. The gateway can reuse cached content. Use status to find enabled Fetch providers. Native or LLM options are keyed by exact provider name and cannot select a provider, change post-processing or bypass the cache. Never include secrets.

| Property | Description |
| --- | --- |
| `url` | One absolute HTTP or HTTPS URL. You can supply it without a prior search. |
| `focus` | Topic or question for a focused summary. Omit it, pass null or leave it blank to receive the accepted content without this summary step. |
| `options` | Object mapping exact provider names to Fetch option objects. Values apply only if the gateway tries that provider. Use objects directly, without Search entry arrays or an extra_body wrapper. For enabled Decodo Fetch, use `{"decodo":{"main_content":true}}` to request main content. |

Example of an option override when Decodo Fetch is enabled.

```json
{"url":"https://example.org/","options":{"decodo":{"main_content":true}}}
```

#### `status`

> Check the local gateway and list enabled provider names and interfaces. Takes no arguments. Returns JSON text with running and providers. Use web and academic for Search selection. The fetch label indicates Fetch support. The list reflects the configuration loaded by the daemon. This read-only check makes no upstream requests and cannot verify provider health or remaining quota.

Example input is `{}`. The short property examples are part of the schema copy. Use the complete requests above in documentation and acceptance checks, keeping full transcripts out of the tool list.

### 6.4 CLI help copy

Both `asg` and `agent-search-gateway` use the canonical program name in generated usage. Preserve argparse's built-in help, version and error behavior. The blocks specify English copy and examples. Whitespace may wrap to the terminal width. Each command summary also serves as its subcommand description.

#### Top-level help

```text
Search the web and academic literature, fetch a URL, or inspect the local gateway.

  start    Run the gateway daemon in the foreground.
  stop     Stop the local gateway daemon.
  doctor   Check configuration, required settings and local dependencies.
  status   Show daemon status and all enabled public provider interfaces.
  search   Find web sources and papers. Print the absolute JSONL result file path.
  fetch    Read an HTTP(S) URL directly. Print the accepted text or a focused summary.

Search and Fetch require a running daemon. Use 'asg COMMAND --help' for examples and options.
```

#### `asg search --help`

```text
Find web sources and papers. Print the absolute JSONL result file path.

Supply --keywords, --question, or both. For broad coverage, provide both for the
same information need and omit --providers. Each enabled search interface that
can use the input runs once by default. Broader searches can incur extra charges.
Read the file at the printed path for web and paper rows. An empty file means no
results. Snippets may be incomplete and generated results may be unverified.

--keywords TERM [TERM ...]
    Concise terms joined with spaces into one expression. Required by some
    sources such as arXiv. Use --keywords=-literal for a leading dash.
--question QUESTION
    A complete natural-language question with context and constraints.
    Required by LLM and Agent searches. Incompatible calls are skipped.
--providers JSON
    Map each exact provider name to an array of entries, for example
    '{"name":[{"interface":"web"}]}'. Use 'asg status' for actual names.
    Only named providers run by default with this option. Choose web or academic.
    Omit interface to try all enabled search interfaces for that name.
    Multiple entries can trigger multiple calls. Set model on an LLM or Agent
    entry and extra_body on a native or LLM entry where supported.
--include-others
    Also run eligible providers whose names were omitted. Keep named providers
    limited to their selected interfaces.

Never include secrets. Arguments may appear in shell history and process listings.

Examples
  asg search --keywords "graph neural networks" molecules --question "How do graph models predict molecular properties?"
  asg search --keywords databases --providers '{"dblp":[{"interface":"academic","extra_body":{"h":5}}]}'

The second example requires an enabled dblp academic interface.
```

#### `asg fetch --help`

```text
Read an HTTP(S) URL directly. Print the accepted text or a focused summary.

url
    Absolute HTTP or HTTPS URL. A prior search is optional.
focus
    Optional topic or question for a model-generated summary. Omit it for the
    accepted page text. A URL can also return an unavailable message.
--options JSON
    Set native or LLM Fetch options by exact provider name. Use a map only,
    for example '{"name":{"field":1}}'. See 'asg status' for enabled names.
    The map does not select providers, change post-processing or bypass cached
    content. Options apply only when that provider is tried.

Never include secrets. Arguments may appear in shell history and process listings.

Examples
  asg fetch https://example.org/
  asg fetch https://example.org/ "What is this domain used for?"
  asg fetch https://example.org/ --options '{"decodo":{"main_content":true}}'

The last example requires an enabled Decodo Fetch interface.
```

#### Status and management details

| Invocation | Additional help under the command summary |
| --- | --- |
| `asg status` | Reads the running daemon's provider names and enabled web, academic and fetch interfaces. Takes no arguments. Makes no upstream calls. The list does not indicate provider health or remaining quota. |
| `asg start --debug` | Enable debug logging for this daemon. Keep diagnostic output private. |
| `asg stop` | An already stopped daemon also counts as success. |
| `asg doctor` | Checks the current configuration independently of daemon status. An enabled open-webSearch dependency may receive a health check. |

Preserve the optional MCP launcher's offline help. Describe `--transport` as “Use stdio (default) or streamable-http.” Describe `--host` as “HTTP bind address (default 127.0.0.1).” Describe `--port` as “HTTP port from 1 to 65535 (default 8765).” State that host and port apply only to HTTP. Keep existing binding restrictions and warnings.

### 6.5 Documentation and compatibility checks

Update `README.md`, `docs/public-interface.md`, `docs/provider-rate-limits.md`, `config.example.toml`, `RELEASING.md`, integration guidance and release notes together. Include a sample showing that enabled `fetch` does not allow direct provider selection. Update the previous two-tool and socket-only discovery assertions in CLI, MCP, installation, wheel and acceptance tests while preserving their offline, privacy and lifecycle checks.

The Decodo live evidence checker currently builds expected snippets from `description` alone. Update that independent expectation for the selected array, including invalid rows and title fallback. Avoid calling the production projection from the checker. For dblp, isolate the provider, disable OA enrichment for the probe, limit page size, and record safe counts and rate-policy evidence. Do not load-test either endpoint or infer updated Decodo coverage from an `organic` response.
