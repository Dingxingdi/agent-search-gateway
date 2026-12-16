# Architecture of provider-specific API options

Approved design, pending implementation · 2026-12-15 · [Issue #131](https://github.com/Dingxingdi/agent-search-gateway/issues/131)

Base `621b1c30fceb971f014e65bef407edf633821be2` (v7.2.0) · Worktree `design-provider-options-20261215`

## 1. Scope & Assumptions

### In scope

Give each supported provider operation one native options object. Users set defaults in TOML and agents override individual fields through CLI or MCP. Upstream names, casing and nesting survive the round trip. CLI, MCP and the daemon agree on targeting. Provider selection, cost controls and public results retain their existing contracts.

| Operation | Configuration | Request overrides | Scope of one object |
|---|---|---|---|
| Keyword search | `web_providers.<name>.extra_body.search` | Yes | One Web provider |
| URL fetch | `web_providers.<name>.extra_body.fetch` | Yes, provider map only | One eligible Web provider if attempted |
| Paper search | `academic_providers.<name>.extra_body.search` | Yes | One academic source |
| LLM search | Existing `[[search_llm.providers]]` entry's `extra_body` | Yes | Each selected invocation of that alias |
| OA resolution | `oa_resolvers.<name>.extra_body.resolve` | Configuration only | Resolver calls on cache misses |
| Fetch LLM stages | Existing public and stage-specific invocation `extra_body` | Configuration only | Existing invocation and pool |

Agent search retains its current command, arguments and harness. It has no new options input. The category and operation are implied by the command or tool. A Web and an academic provider named `valyu` have independent defaults and targets. There is no implicit broadcast to other operations.

### Deferred and out of scope

- [#143](https://github.com/Dingxingdi/agent-search-gateway/issues/143) tracks content variants. [#139](https://github.com/Dingxingdi/agent-search-gateway/issues/139) tracks refresh policies. This change leaves cache identity and freshness intact.
- No provider selection via options, new Fetch selector, generic filter vocabulary, cross-provider conversion, automatic query rewriting, new upstream call, custom HTTP templates, arbitrary headers, user-supplied executable, session storage or new result format.
- Support the operations already implemented by the registered adapters. There is no promise that an upstream API accepts every option or that an unsupported feature can be simulated locally.

### Assumptions and compatibility

The maintainer approved a breaking change to the original #131 compatibility requirement. Move optional **native** Web and academic API settings to `extra_body` in one release. Reject the removed spellings even when used alone. Retain gateway settings, authentication, required connection fields, existing validation constraints and LLM invocation syntax. A configuration with no removed fields and no new options must keep its current behavior. Migrating the old fields with equivalent values must preserve the original upstream request semantics. List this change explicitly in release notes and the future PR.

## 2. Architecture Summary

The daemon selects providers as it does today. Before launching any selected operation, it resolves each target's defaults and overrides through the same pure merge and validation functions. A provider receives only its own effective options. Its adapter constructs protected inputs and places the combined parameters into the existing JSON body, query string or tool arguments. The HTTP executor handles transport and response decoding. All decisions about a specific API stay with its adapter or protocol. Adding a provider requires no branch or registration in the shared option code.

## 3. Design Decisions

### Runtime model

#### A shared algorithm with adapter-owned constraints

- **Decision.** Add a small dependency-free `provider_options.py` alongside `models.py`. Keep a JSON object type, structural validation, target normalization, recursive merge, protected-path checks and safe composition there. It has no imports from provider implementations, configuration loading, HTTP, scheduling or orchestration. It never dispatches by provider, endpoint, model or native business field.
- **Reason.** Merging two objects is identical across APIs. Deciding whether a path controls a response shape requires knowledge of the parser. Existing registrations can reference an adapter-owned operation policy containing defaults, protected paths and an optional pure validator. The policy does not describe endpoints, authentication, request templates or response extraction.
- **Trade-off.** Every relevant adapter boundary and its test doubles must participate once. Ordinary new upstream fields thereafter pass through without edits. A central switch, a complete API field allowlist and injecting options inside `HttpExecutor` each force unrelated code to understand provider semantics.

#### One request-local value per target

- **Decision.** Extract `extra_body` separately during config resolution, before collecting integration keys or building `ResolvedCredential.options`. Preserve strict constructor and credential keyword checks. Keep an immutable-by-ownership operation mapping on each resolved provider. Runtime binds these defaults and adapter policy to each logical pooled provider. A pure prepare step resolves a fresh effective object before any credential reservation. Never put native fields into `_vendor_adapter(**kwargs)`.
- **Reason.** A credential can change on retry. Request parameters belong to the invocation and must survive retries without mutating other invocations.
- **Trade-off.** Copying nested values costs time proportional to their size. It avoids per-request adapter construction, shared instance mutation and task-local implicit state. Materialize ordinary dicts and lists for serialization. A frozen dataclass alone cannot protect nested lists.

### Interface and protocol

#### Targeting and shorthand

- **Decision.** CLI accepts one JSON object via `--options`. MCP accepts a typed object via `options`. Without an explicit `provider`, the outer keys are exact, case-sensitive aliases, even with one enabled provider or an LLM model filter. Supplying a map never narrows the selection. With an explicit provider, accept the native object directly. Also accept the long form when its sole key is the selector and its value is an object. Reserve that wrapper at this boundary and reject a matching wrapper mixed with siblings. Otherwise interpret the contents as native fields, without guessing from nested values. The shorthand is unavailable for URL fetch.
- **Reason.** A single CLI/MCP helper converts both forms to `{alias: native_object}` exactly once. Only this map crosses the internal socket. A request already decoded from the socket must never be wrapped again.
- **Trade-off.** A top-level object named exactly like the selected alias is ambiguous. The explicit wrapper wins. To send that native field, put it inside the long form. No registry lookup in the CLI or MCP client is needed. The daemon rejects map entries outside the selected namespace before execution.
- **Isolation.** For keyword, paper and LLM searches, select with existing filters first. For Fetch, validate against all enabled Fetch candidates before looking up the URL. A valid override for a candidate that is never attempted has no effect. Unknown aliases, disabled targets, unsupported operations and mismatched canonical maps fail locally. Upstream rejection of an ordinary unknown parameter retains the existing provider-failure behavior.

#### Merge semantics

- **Decision.** Process adapter defaults, configured values and request overrides in that order. Recursively merge object pairs. Replace arrays and scalar values wholesale, including `false`, zero, empty strings and empty arrays. Omission retains the lower layer. An empty object contributes no changes to an existing object. A supplied different type replaces an ordinary value only if it passes applicable constraints. JSON `null` is a literal where supported, never a deletion instruction. The outer options object and each target must be objects.
- **Reason.** A one-field override must preserve its siblings. Validate each input for protected paths before merging. Validate the effective object for dependencies and constraints afterward. A request cannot repair an invalid configuration.
- **Trade-off.** There is no universal unset operator. Whole-object replacement would lose defaults. Array concatenation would make it impossible to remove an unwanted entry.
- **Protection.** Core inputs are outside the precedence chain. A protected path reserves its subtree and disallows replacing any ancestor with a non-object. Allow unrelated siblings. Compose the native options and core recursively into a fresh object, rejecting any actual collision as a second check. Never silently overwrite a conflict. Authentication is attached only by the adapter using its selected credential.

### Provider integration

#### Keep the transport choice at the call site

- **Decision.** `extra_body` describes API fields. Each adapter decides where its object belongs. Pass plain JSON-compatible nested values into JSON or tool arguments. For query transports merge **before** the existing encoder, preserve key casing, encode once and keep native scalar/list conventions. A nested query value needs an adapter-supported encoding. Reject shapes that have no such encoding instead of stringifying a Python object.
- **Reason.** Brave builds a URL with `urlencode`, Semantic Scholar uses `params`, and You.com Free creates a JSON-RPC envelope. No shared HTTP injection point can infer all three destinations safely.
- **Trade-off.** Special transports need small local integration points. Keep the current URL construction, response inspectors, per-attempt `ResponseContext`, diagnostics and retry logic. Never expose arbitrary request construction to the caller.

| Existing call site | Adapter responsibility | Reusable option behavior |
|---|---|---|
| Tavily and DeepSeek | Protect the actual query or target URL(s) for the operation | Compose JSON at the existing call |
| Parallel | Own `search_queries`, `urls` and Fetch `advanced_settings.full_content` | Allow nested `advanced_settings.fetch_policy` with existing validation and sibling preservation |
| Firecrawl | Keep Search web sources and metadata contract. Use the effective Fetch PDF parser flag in both diagnostics and final parsing | Validate migrated fields locally. Capture the flag in the per-call callback, never on the adapter instance |
| Open WebSearch | When effective `engines` is present, default `limit` to 50 unless supplied. Preserve omission when both are absent | Apply the conditional default locally without forcing a global limit |
| arXiv | Compile `search_query` from the query and gateway `query_fields`. Keep XML decoding | Apply native `max_results`, `sortBy` and `sortOrder` |
| Semantic Scholar, DBLP, Crossref, OpenAlex, CORE | Protect search inputs, required projections, response format and contact data | Allow per-source counts such as `limit`, `h`, `rows` and `per_page`, plus native filters and sorting |
| Web and academic Valyu | Preserve category-specific routing and source restrictions | Resolve defaults independently even for the same name |
| You.com | REST uses JSON. Free MCP merges only inside tool arguments. Protect both target spellings and tool metadata | Never modify the JSON-RPC envelope. Use the same logical options on credential fallback |
| Baidu Qianfan | One Search launches two existing branches. Scope native objects under `web_search` and `agentic_search` within `extra_body.search` and the matching request object | Each branch gets only its own fields. Keep current branch ordering and partial failure semantics |
| Zhihu | Scope query fields under `zhihu_search` and `global_search` within `extra_body.search` and the matching request object. Keep `Query` and request headers gateway-owned | Validate both branches before starting either, encode each branch separately and preserve result order |
| Bright Data, ZenRows and other proxy APIs | Protect target URLs, credentials, zones, required output format and embedded search URL construction | Merge at the outer provider API boundary only |
| Unpaywall | Keep DOI path and credential contact email authoritative | Bind configuration once inside the cached resolver boundary |

This table illustrates the integration rules. Cover every enabled capability in the Web and academic registries, including JSON, text and XML response paths. Registered operation support is distinct from maintaining a list of optional API fields.

#### LLM and internal calls

- **Decision.** Keep the invocation as the LLM configuration unit. After the current alias/model intersection, create a per-call copy of each selected `LLMInvocation` with its own merged `extra_body`. Preserve ordering, duplicates, required options and per-protocol protections. Reuse existing protocol validation, including Chat Completions' separate reserved-field checks, before preparing input. Feed the merged body into the existing byte-budget calculation. `scope=all` uses the same effective invocation settings in both branches.
- **Reason.** Two entries can share an alias while differing in model or defaults. Applying one alias override must preserve each entry's independent defaults. Search overrides never change a Fetch LLM stage, OA lookup or Agent harness.
- **Trade-off.** One alias override affects all its selected invocations. Use the existing model filter to narrow them. No per-index override syntax or new model discovery. Config-only OA defaults remain constant for the lifetime of `CachedOAResolver(PooledOAResolver(...))`, so normalized DOI cache identity is still sufficient.

### State management and concurrency

#### Preserve URL identity and provider scheduling

- **Decision.** Keep `URLStore` keyed by normalized URL and Fetch singleflight keyed by normalized URL plus normalized focus. Admit Search candidates exactly as today. Validate request options before joining a flight. Only the leader's options reach the scheduler, and only on a physical Fetch. A cached candidate, ready record or unavailable record can avoid provider I/O entirely.
- **Reason.** The maintainer deferred option-aware identity. Options are instructions for a provider call, with no guarantee of a call, new content, provider choice or cache invalidation.
- **Trade-off.** Concurrent requests with distinct valid options may share one result. Different focus values can still reuse a body. A fallback provider applies its own settings and may return different content. Document these effects prominently. Keep existing URL locking, Judge, cleaning, Safety, focus summarization and unavailable-state behavior.
- **Scheduling.** Pass prepared options explicitly across `fetch_until_accepted`, the selected attempt and `fetch_reserved`. Pass only the selected slice to the pool member. Retain reservation release, deadlines, physical attempt accounting and retry/fallback order. A retry within a provider reuses its inputs. A switch to another provider selects a different slice. No changes to quota management, credential selection, storage schema or result persistence.

### Security and observability

#### Keep options out of the control plane

- **Decision.** Validate independently at config and daemon boundaries with shared rules. Accept finite JSON values with string keys. Reject TOML-only dates/times, non-finite numbers, malformed shapes, unsafe depth and duplicate keys where raw input is available. Retain the existing 1 MiB NDJSON request limit including options. Keep MCP strict and separate the LLM and Agent prompt schemas.
- **Protection.** Reject authentication, credential references, endpoint changes, header/cookie injection, proxy and gateway controls, and fields that bypass the operation's input or parser. Check key variants and nested inputs including objects in lists. Adapter-owned rules cover native aliases, alternate query inputs, callbacks, unsupported output modes and executable actions. Do not expand environment variables or read files from option values. Preserve ordinary native options whose spelling only resembles a gateway setting, such as Parallel's nested policy timeout.
- **Reason.** The generic code validates structure and enforces supplied paths. Adapter policies own semantic restrictions even when no current default is present. Existing fixed-domain checks on migrated fields stay in force. Other native keys need no local registration. The provider determines their validity.
- **Trade-off.** A new upstream feature with side effects may require a policy update. An open set of fields cannot guarantee upstream semantics, cost or detection of arbitrary secrets. Document that options must contain no secrets and CLI arguments may be externally visible.

#### Limit diagnostic exposure

- **Decision.** Use existing error codes and safe messages. Never log the options object, raw arguments, values, query strings, prepared bodies, untrusted keys or upstream error echoes from options. Mark calls carrying new options for preview suppression using the existing HTTP preview control, extending text/XML forwarding where needed. Apply the same protection to retry diagnostics and LLM metadata. Keep existing stricter suppressions and ordinary no-option diagnostics. Record safe operation, known alias, counts and reason categories.
- **Reason and cost.** Existing debug logging can read serialized request and response bodies. Redacting only the CLI input misses them. Suppressing unsafe detail reduces diagnostic information but keeps transport independent of option semantics. Continue returning normal application content through the established result path.

### Migration

#### One spelling per optional native field

- **Decision.** Replace the following provider-relative paths. Provide actionable migration errors, update `config.example.toml`, README, public interface, site examples, CLI help, MCP descriptions and changelog. Keep the user's files untouched. Document restart and matching client/daemon versions.
- **Reason and cost.** A single native spelling prevents conflicting configuration sources. This requires an explicit migration for users of any removed field. No compatibility alias, silent fallback or automatic rewrite. Preserve defaults even when a migrated field is omitted.

| Provider | Removed path | New provider-relative path | Omitted behavior |
|---|---|---|---|
| Parallel | `mode` | `extra_body.search.mode` | Omit the field |
| Parallel | `search_fetch_policy` | `extra_body.search.advanced_settings.fetch_policy` | Omit policy |
| Parallel | `extract_fetch_policy` | `extra_body.fetch.advanced_settings.fetch_policy` | Omit policy, keep full content |
| Firecrawl | `search_limit` | `extra_body.search.limit` | 10 |
| Firecrawl | `search_highlights` | `extra_body.search.highlights` | true |
| Firecrawl | `scrape_formats` | `extra_body.fetch.formats` | ["markdown"] |
| Firecrawl | `scrape_parsers` | `extra_body.fetch.parsers` | [] |
| Open WebSearch | `engines` | `extra_body.search.engines` | Omit engines and conditional limit |
| arXiv | `max_results` | `extra_body.search.max_results` | 10 |
| arXiv | `sort_by` | `extra_body.search.sortBy` | relevance |
| arXiv | `sort_order` | `extra_body.search.sortOrder` | descending |

Keep `academic_providers.arxiv.query_fields` at its current location. It controls the gateway's query compiler and has no native field of that name. Keep Bright Data zone bindings, endpoint and credential configuration, proxy policy, enablement, limits and ordering in their existing locations. Keep LLM `extra_body` on each invocation. Do not add `extra_body` to credential tables or accept it as a source of constructor arguments.

## 4. Component Catalog

All module names below are relative to `src/agent_search_gateway/`. New helper names describe proposed interfaces.

| Component | Purpose | Key responsibilities | Public interfaces | Dependencies | Owns state? | Data-flow role |
|---|---|---|---|---|---|---|
| `provider_options.py` | Common semantics | Normalize targeting, validate JSON, check paths, copy, merge and compose | `normalize_options`, `resolve_options`, `compose_parameters` | Standard library and supplied constraints | No | Transformer and validator |
| `config.py`, registrations | Startup contract | Separate API defaults from connection settings and reject old syntax | `resolve_config`, operation policies | Common functions and adapter declarations | Resolved snapshots | Source and validator |
| `cli.py`, `mcp/server.py`, `mcp/adapter.py` | External callers | Parse JSON or typed objects, expand shorthand, preserve responses | Four commands and tools | Models, common functions, socket client | One call | Input and output boundaries |
| `models.py`, `protocol.py`, `daemon.py` | Local transport | Carry canonical maps, validate frames, dispatch | Four request types, NDJSON | Models and existing errors | Request lifetime | Protocol boundary |
| `runtime.py`, `providers/pooled.py` | Assembly and credentials | Bind operation policy to logical provider, pass prepared values to each member | Prepare, search, fetch, reserved fetch, resolve | Registries and existing pools | Defaults and pooled members | Coordinator |
| Search and paper orchestrators | Targeted fan-out | Select, prepare all selected targets, aggregate and write | `keyword_search`, `paper_search`, `llm_search` | Providers, stages, store and writer | Call-local slices | Coordinator |
| Fetch orchestrator and scheduler | Content lifecycle | Preflight before reuse, bind selected slice per attempt | `url_fetch`, `fetch_until_accepted` | URL store, stages, providers | Existing flights and budgets | Coordinator |
| Provider adapters and LLM clients | Native API behavior | Define constraints, compose and encode one request, parse its response | Provider protocols and prepared LLM input | Shared helpers and executor | Existing connection settings only | Transformer |
| `providers/http.py` | Transport | Execute requests, gate previews, preserve decoding | JSON, text and XML request methods | HTTP client and retry policy | Attempt-local context | I/O boundary |
| URL store, cached OA resolver and result writer | Reuse and output | Preserve URL/DOI identity, admission and JSONL formats | Existing APIs | Existing stores, resolver, files | Existing entries and results | State owners and sinks |

## 5. Data Flow

Pseudocode names the existing entry points and proposed helper responsibilities. Sections 5.3 and 5.4 both enter 5.5. The daemon invokes exactly one workflow in 5.6–5.9. Section 5.10 is shared by paper-producing paths.

### 5.1 CLI doctor

```text
cli.run_command -> run_doctor -> _configuration_checks
  try load_toml and resolve_config with existing registries
    split native tables from gateway settings
    check supported operations, migration, protected paths and configured constraints
  catch ConfigFailure -> record safe failure, omit configured provider probes
  run directory checks and existing eligible Open WebSearch health probe
  if health probe fails or times out -> report probe failure
  render DoctorReport and return report.exit_code
```

### 5.2 CLI start

```text
cli.run_command -> ForegroundDaemon.start -> _create_runtime
  resolve the same configuration as doctor
  if invalid -> CONFIG_ERROR, do not serve requests
  try Runtime.build
    bind policies and defaults separately from member constructor settings
    construct pools, shared cached OA resolver, stages, URL store and orchestrators
  catch assembly failure -> release acquired resources and fail startup
  serve NDJSON until normal shutdown or cancellation, retaining existing cleanup
```

### 5.3 CLI business commands

```text
cli.build_parser -> _request_from_args
  parse --options once as a JSON object on the four supported commands
  normalize selectors, normalize_options(provider, object), build typed request
  if invalid -> safe stderr and nonzero exit without sending a frame
  try protocol.send_request -> daemon (5.5)
  catch unavailable socket, protocol failure or configured timeout -> existing CLI error
  if ErrorResponse -> safe stderr, nonzero exit
  else print search result path or Fetch text and return success
```

### 5.4 MCP business tools

```text
mcp.server.call_tool -> strict per-tool argument model
  if unknown tool, invalid arguments or options on agent_search -> INVALID_PARAMS
  _dispatch -> GatewayAdapter method -> normalize_options -> typed request
  try GatewayAdapter._execute -> protocol.send_request -> daemon (5.5)
    if ErrorResponse -> existing safe AdapterFailure translation
    if url_fetch -> return text
    else validate result path and read the expected JSONL kind
  catch adapter, socket, timeout or result read failure -> safe error tool result
  catch unexpected exception -> generic error tool result
```

### 5.5 Internal NDJSON and daemon dispatch

```text
NDJSONDecoder.feed -> decode_request_frame -> exact per-type schema
  if oversized, invalid JSON, wrong option shape or unsupported key -> BAD_REQUEST
  if shutdown or agent_search -> unchanged path, options forbidden
  reserve and bind request id, reject if shutting down
  try _dispatch_business -> _invoke_workflow -> selected orchestrator
    preserve existing query, prompt, URL, scope and selector validation
    if option map has foreign targets or any local policy fails -> BAD_REQUEST
    otherwise return SuccessResponse(workflow result)
  catch GatewayError -> ErrorResponse(existing code, safe message)
  catch cancellation -> propagate after cleanup
  catch unexpected exception -> existing internal failure translation
  finally release active workflow tracking and request id
```

### 5.6 Keyword search

```text
SearchOrchestrator.keyword_search -> select enabled Web providers by exact alias
  if no enabled providers -> NO_KEYWORD_SEARCH_PROVIDERS
  if selector misses -> BAD_REQUEST
  prepare each selected search slice before asyncio.gather
  gather _run_keyword_pipeline -> pooled search -> member.search -> adapter -> HTTP
    on timeout or execution failure -> existing retry and credential fallback
    on exhausted provider failure -> retain failure alongside other outcomes
  if no completed pipeline -> ALL_PROVIDERS_FAILED
  stage valid hits, admit natural body candidates or metadata to URLStore in order
  deduplicate normalized URLs and return ResultWriter.write_results path
```

### 5.7 Paper search

```text
PaperSearchOrchestrator.paper_search -> select enabled academic sources
  if none enabled -> NO_ACADEMIC_SEARCH_PROVIDERS
  if selector misses -> BAD_REQUEST
  prepare each selected academic search slice before asyncio.gather
  gather _run_provider -> pooled search -> member.search -> native JSON or query request
    on exhausted timeout, upstream rejection or parse failure -> retain provider failure
  if no completed source -> ALL_PROVIDERS_FAILED
  flatten completed lists in selection order -> finalize_paper_hits (5.10)
  return ResultWriter.write_paper_results path
```

### 5.8 LLM search

```text
SearchOrchestrator.llm_search -> _select_llm_invocations(provider, model)
  if no configured invocations -> NO_LLM_SEARCH_PROVIDERS
  if invalid selection or scope -> BAD_REQUEST
  prepare a separate merged invocation per match, validate all before fan-out
  _text_search -> web and/or paper branch -> LLMStages -> existing LLM client
    prepare input with merged body under existing byte budget
    if unfit, timed out after retries or unusable response -> existing pipeline failure
    parse usable output, admit web metadata or finalize papers (5.10)
  if every requested branch failed -> ALL_PROVIDERS_FAILED
  return existing web, paper or mixed result path with current partial-success rules
```

### 5.9 URL Fetch

```text
FetchOrchestrator.url_fetch -> normalize URL and focus -> prepare eligible Fetch slices
  if invalid options -> BAD_REQUEST before cache lookup
  if existing flight for (URL, focus) -> await its result
  leader acquires URL serialization and reads URLStore
    if NEED_JUDGE -> judge cached candidate and accept or transition to NEED_FETCH
    if NEED_FETCH and no eligible provider -> NO_URL_FETCH_PROVIDERS
    if NEED_FETCH -> FetchScheduler.fetch_until_accepted(URL, prepared slices)
      reserve by existing availability/order and pass selected slice to fetch_reserved
      on timeout or rejection -> existing retry, budget and fallback rules
      if execution exhausted -> ALL_PROVIDERS_FAILED
      if semantic failure -> mark unavailable
      if accepted -> commit candidate and continue
    if required -> clean and check Safety, retaining existing stage failure handling
    if UNAVAILABLE -> return existing unavailable message
    if READY -> return content or existing focus summary
  on cancellation or exception -> retain existing reservation, lock and flight cleanup
```

### 5.10 Shared paper finalization and OA resolution

```text
finalize_paper_hits -> aggregator.aggregate -> enrich_paper_records
  if resolver absent or record ineligible -> preserve record
  otherwise CachedOAResolver.resolve(normalized DOI)
    on hit or joined flight -> reuse existing result
    on miss -> PooledOAResolver -> member with fixed resolve defaults and protected contact
    on timeout or resolver failure -> retain existing best-effort enrichment behavior
  admit landing URLs with existing abstract/title fallback and return records
```

## 6. Interfaces & Contracts

### Public configuration and request examples

These TOML fragments extend existing provider entries. Credentials, enablement and the rest of the required configuration are omitted.

```toml
[web_providers.parallel.extra_body.search]
mode = "turbo"

[web_providers.parallel.extra_body.search.advanced_settings.fetch_policy]
max_age_seconds = 3600
timeout_seconds = 15

[web_providers.firecrawl.extra_body.fetch]
formats = ["markdown"]
parsers = []

[academic_providers.semantic_scholar.extra_body.search]
limit = 20
```

```bash
asg keyword-search "retrieval" --provider parallel --options '{"objective":"Find benchmark reports","advanced_settings":{"fetch_policy":{"timeout_seconds":8}}}'
asg keyword-search "retrieval" --options '{"parallel":{"mode":"fast"},"tavily":{"max_results":5}}'
asg paper-search "retrieval" --provider semantic_scholar --options '{"limit":5}'
asg llm-search "retrieval" --provider openai_main --options '{"temperature":0.2}'
asg url-fetch https://example.org/ --options '{"firecrawl":{"parsers":["pdf"]}}'
```

The first command has the following equivalent MCP `keyword_search` arguments.

```json
{
  "query": "retrieval",
  "provider": "parallel",
  "options": {
    "objective": "Find benchmark reports",
    "advanced_settings": {"fetch_policy": {"timeout_seconds": 8}}
  }
}
```

### Internal transport

Append a default-empty, non-repr options map to `KeywordSearchRequest`, `PaperSearchRequest`, `LLMSearchRequest` and `URLFetchRequest`. Elide empty options on encoding. Preserve existing required fields including `url_fetch.focus` even when null. Omitted options decode to an empty map. Other request types stay strict. The client sends the following normalized request.

```json
{
  "type": "keyword_search",
  "query": "retrieval",
  "provider": "parallel",
  "options": {
    "parallel": {
      "objective": "Find benchmark reports",
      "advanced_settings": {"fetch_policy": {"timeout_seconds": 8}}
    }
  }
}
```

### Adapter boundary

The resulting Parallel Search JSON body has no gateway envelope. The query remains authoritative and the override changes one nested field.

```json
{
  "search_queries": ["retrieval"],
  "mode": "turbo",
  "objective": "Find benchmark reports",
  "advanced_settings": {
    "fetch_policy": {"max_age_seconds": 3600, "timeout_seconds": 8}
  }
}
```

For the paper example, the resulting query parameters retain the gateway's `query` and `fields` projection, with one `limit=5`. The next unmodified request uses 20. Without the TOML entry it uses 10. No value is written back to provider state.

### Internal call contracts and outputs

- The shared resolver accepts operation policy, configuration and one target's override. Its result contains effective native fields only. Composition with protected inputs is a separate pure operation. Each adapter serializes the result using its existing transport.
- Extend the Web and academic protocols, their implementations and the reserved Fetch path with an explicit keyword-only effective-options argument. Keep single-argument calls valid with omitted options. Migrate test doubles with the signatures. Avoid catching `TypeError` and sending a second request to probe capability.
- Keep OA's external `resolve(doi)` contract and LLM's existing invocation interface. No config or options object appears in public records, URLStore, cache identity, result filenames, success envelopes, error envelopes or MCP tool output metadata.
