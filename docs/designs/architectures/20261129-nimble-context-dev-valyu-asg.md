# Architecture: Nimble, Context.dev, Valyu and asg CLI alias

- Date: 2026-11-29
- Status: Approved; pending implementation
- Base commit: 26c7fa7 (v3.2.0)
- Branch: design-nimble-context-dev-valyu-asg-20261129
- Companion specifications: ../error-handlings/20261129-nimble-context-dev-valyu-asg.md and ../testings/20261129-nimble-context-dev-valyu-asg.md
- Constraint: minimal intrusion, low coupling, reuse existing provider infrastructure.

## 1. Scope & Assumptions

### In Scope

| Provider | keyword_search | url_fetch | paper_search |
|---|---|---|---|
| nimble | yes | yes | no |
| context_dev | yes | yes | no |
| valyu | yes | yes | yes |

- Three Web registrations and one Academic registration; four adapter modules. Append to existing registration order.
- Add the installed console command asg targeting the existing CLI main function. Retain canonical CLI, MCP entry point, package and public protocol.
- One synchronous REST request per physical attempt. No gateway-initiated per-hit fetching, automatic cleaning, synthesis, crawl or recursive search during keyword search. Explicit URL Fetch retains current admission and processing.
- Update configuration, capability documentation, rate-limit reference and tests. New providers are opt-in.

### Todo / Out of Scope

- Cross-category shared quotas, concurrency, availability and cooldown: https://github.com/Dingxingdi/agent-search-gateway/issues/119. Valyu Web and Academic pools remain independent.
- Context.dev also documents a Scholar endpoint; the approved scope is Web Search and Scrape only. No Context.dev academic registration.
- No SDK, new provider framework, new runtime special cases, billing-balance tracking, asynchronous extraction jobs, AI Answer/DeepResearch, browser actions, or new public query options.
- No new PaperRecord fields, changes to academic aggregation or admission, or per-hit enrichment requests beyond existing configured OA workflow.
- No asg-mcp alias, shell alias, daemon renaming or parser changes.

### Assumptions / Sources

- Nimble official Python SDK describes REST base https://sdk.nimbleway.com, Bearer authentication, POST /v2/search, POST /v2/extract, search result metadata and synchronous extraction status/data envelope. Source: https://github.com/nimbleway/nimble-python (Context7 library /nimbleway/nimble-python).
- Context.dev documents https://api.context.dev, Bearer authentication, POST /v1/web/search and /v1/web/scrape, metadata search when markdown/highlights are not enabled, and per-format Markdown success/data. Sources: https://docs.context.dev/api-reference/web-scraping/search ; https://docs.context.dev/api-reference/web-scraping/scrape ; https://docs.context.dev/search/page-content (Context7 library /websites/context_dev).
- Valyu documents https://api.valyu.ai, X-API-Key authentication, POST /v1/search and /v1/contents, source selection, curated academic preset, response length and per-URL Contents status. Sources: https://docs.valyu.ai/api-reference/endpoint/search ; https://docs.valyu.ai/api-reference/endpoint/contents ; https://github.com/valyuai/skills (Context7 library /valyuai/skills).
- References checked during brainstorming on 2026-11-29. Exact live payloads, dataset permissions, usable paper records, optional metadata and account-specific limits require implementation-time verification. The [Valyu OpenAPI schema](https://docs.valyu.ai/api-reference/openapi.json) documents `id` as a result identifier, not a guaranteed whole-paper or cross-query stable identifier. No live API tests have been run.
- Web admission requires a valid URL plus nonempty snippet or title. Successful empty/partial candidate lists do not constitute credential failures.
- PaperAggregator requires source, nonempty source_id and title, and a valid landing URL. Other PaperSearchHit fields are optional. DOI and arXiv identifiers enable cross-provider merging. Generic native source IDs are already accepted; no additional public identifier field is needed.

## 2. Architecture Summary

The existing CLI (including its new packaging alias) and both MCP transports retain the same daemon request paths. Web and Academic registries declare capabilities and factories; generic config/runtime builds credential-member adapters and injected executors. Web Search and Fetch share each Web provider's pool, while Valyu Academic Search has a separate pool even when configured with the same environment variable. Each adapter translates one vendor's REST interface into the existing KeywordSearchHit, URLFetchCandidate or PaperSearchHit contract. Orchestrators retain admission, scheduling, aggregation, explicit Fetch processing, result writing and failure semantics.

## 3. Design Decisions

### Runtime Model

#### D1 — Independent registry-driven adapters
- Description: Add providers/web/nimble.py (NimbleAdapter), providers/web/context_dev.py (ContextDevAdapter), providers/web/valyu.py (ValyuAdapter) and providers/academic/valyu.py (ValyuProvider). Append Web registrations to providers/defaults.py with search and fetch capabilities, required authentication and only api_url as vendor option. Append Academic Valyu to providers/academic/defaults.py with required authentication, no contact requirement and api_url as vendor option. Web constructors follow ExaAdapter (name, api_url, secret, http_executor); Academic follows existing authenticated academic adapters (executor, keyword-only api_url and api_key).
- Rationale: The generic factory and runtime already support these signatures and capability shapes.
- Trade-off: Four small modules; minor duplicated vendor auth/envelope parsing is acceptable to preserve independence.
- Rejected alternatives: Multi-category adapter, new provider abstraction, vendor branches in existing shared code, or Academic depending on Web adapter.

### Interface / Protocol

#### D2 — Package-level CLI alias
- Description: Register asg with target agent_search_gateway.cli:main in pyproject.toml under project.scripts. Same flags, positional arguments, exit status, daemon socket, result locations and stdout/stderr. Preserve canonical name in argparse help, version and daemon start instructions.
- Rationale: Both installed scripts execute the same function without another parser or wrapper.
- Trade-off: asg help still displays agent-search-gateway; users manage any unrelated executable naming collision in their own environment.
- Rejected alternatives: Shell alias, separate wrapper, CLI rename, additional MCP alias or separate state paths.

### Provider Integration

#### D3 — Nimble Web Search / Extract
- Description: Bearer authentication. Search POST /v2/search with query, max_results 10, search_depth lite, full_content false and include_answer false. Map results[].url/title/description to KeywordSearchHit URL/title/snippet and ignore unsolicited page bodies. Fetch POST /v2/extract with the admitted URL and formats containing markdown only. Require documented success status, compatible URL identity and nonempty data.markdown. Use synchronous extraction and existing vendor defaults except explicit output settings.
- Rationale: Discovery-oriented search and separate markdown extraction align with current interfaces.
- Trade-off: No deep search, answers or driver/browser tuning. Vendor retrieval and billing still apply.
- Rejected alternatives: Agent API, SDK with another retry mechanism, HTML-only extraction, screenshots.

#### D4 — Context.dev Web Search / Scrape
- Description: Bearer authentication. Search POST /v1/web/search with query and numResults 10, omit markdownOptions and highlightsOptions. Map results[].url/title/description. Fetch POST /v1/web/scrape with url, formats.markdown true and sharedParams.mainContentOnly true. Require compatible URL identity, markdown.success true and nonempty markdown.data. HTTP success alone is insufficient. Handle documented 500-character search query constraint at provider boundary; do not silently alter query or public schema.
- Rationale: Native metadata-only discovery avoids extra page reads.
- Trade-off: No automatic highlights, other formats or scraping fallback.
- Rejected alternatives: Combined search-and-scrape, AI extraction, altering core query contracts.

#### D5 — Valyu Web Search / Contents
- Description: X-API-Key authentication. Search POST /v1/search with query, search_type web, max_num_results 10 and proposed response_length 1000 characters per result. Use standard ranked search: documented url_only mode returns URLs without full extraction and skips reranking; metadata required for existing admission is not guaranteed. Map URL/title/description and discard page content. Require success true and results array; nonfatal upstream warnings do not turn a successful response into failure.
- Description (Fetch): POST /v1/contents with one admitted URL, extract_effort normal, screenshot false, summary false, synchronous mode and response_length short (documented 25,000 characters). Require success true and a matching result with status success and nonempty textual content. If final_url is present and incompatible with the requested URL under existing normalization, reject rather than store unrelated content.
- Rationale: Web-only source selection excludes specialist data from the Web result path. Single-URL extraction without AI augmentation matches Fetch.
- Trade-off: Standard Valyu search retrieves content upstream and may charge for it even if the gateway discards the body. A response-length cap does not guarantee a billing cap. URL-only search should not be selected without evidence that it preserves metadata. Short Fetch may truncate long pages; no automatic extra retrieval.
- Rejected alternatives: Search all sources, invent metadata for URL-only results, call Contents for every hit, Answer/DeepResearch or async jobs.

#### D6 — Valyu Academic Search
- Description: Separate Academic adapter; POST /v1/search with query, search_type proprietary, included_sources containing only the documented academic preset, max_num_results 10 and proposed response_length 1000. Do not enable fast_mode or url_only. Accept results established as papers by documented source/type metadata (e.g. source_type paper); exclude books, patents, non-paper financial data and generic Web results. No per-hit enrichment.
- Mapping: source is valyu; source_id is the nonempty upstream result id; title and URL from corresponding result fields; parse publication_date when valid. Map authors, DOI, arXiv ID, abstract, venue and other optional fields only when reliably and explicitly provided. Canonical DOI/arXiv ID can be extracted from an unambiguous identifier URL using existing normalization. Do not treat generic content/description as the abstract or invent metadata. Invalid or absent optional fields use existing defaults. Verify usable paper candidates and the actual aggregate output in live smoke; do not require the result ID to identify a whole paper or remain stable across queries.
- Rationale: Existing AcademicSearchProvider accepts a string and returns PaperSearchHit candidates. Existing aggregator accepts optional missing metadata and generic native source IDs.
- Trade-off: Coverage and metadata depend on dataset and account. Missing DOI/arXiv IDs can reduce deduplication: distinct result IDs for the same paper may leave duplicate records when the existing conservative bibliographic fallback cannot match them. Native Valyu result IDs remain internal; no new PaperIdentifiers field. Permission warnings may reduce recall.
- Rejected alternatives: Search all proprietary sources and guess paper type, reuse Web adapter, add a full-text field, synthesize bibliography, or fetch each candidate.

### State Management / Storage

#### D7 — Preserve URL admission and body lifecycle
- Description: Web Search hits have empty raw_content and content even if upstream sends text. Orchestrator owns normalization, deduplication and admission. Fetch returns a textual URLFetchCandidate for the requested URL; upstream Markdown may populate both candidate body fields, following existing adapter convention. Existing explicit Fetch workflow owns judgment, cleaning, focus and storage. Academic aggregation and configured OA enrichment remain unchanged. No new persistent state.
- Rationale: Preserve discovery/reading separation and avoid bypassing admission.
- Trade-off: Explicit Fetch may be necessary even when Search returned text upstream.
- Rejected alternatives: Pre-populate body cache or bypass admission.

### Concurrency / Scheduling

#### D8 — Independent category pools (approved)
- Description: Existing credential arrays, optional per-member rate_limits, min_interval_seconds and max_concurrency, provider use_proxy and credential_strategy. Web Search and Fetch share one pool for each Web provider. Valyu Web and Academic separately resolve and use their own pools; both may reference the same environment variable. Physical retries use selected member controls; terminal member failures follow existing fallback. No implicit global/default limits or billing balance tracking.
- Rationale: Runtime already calls build_pool for separate web/academic categories. No runtime or pool changes.
- Trade-off: When upstream shares quota across interfaces, local independent limits may overcommit it. Operators allocate limits across entries. Deferred to issue #119.
- Rejected alternatives: Automatic key matching, global cap, cross-category pool redesign, duplicating retry/limit logic in adapters.

### Security / Observability

#### D9 — Existing transport and diagnostic boundaries
- Description: Resolve environment references through SecretValue; send credentials only via injected HTTP executor. Reuse retry, proxy/TLS, cancellation, common validators, safe diagnostics, CandidateCounts, redaction and preview limits. Keep vendor business status interpretation local. No additional network probe in doctor.
- Rationale: Existing security and observability mechanisms cover authenticated REST.
- Trade-off: Native usage/trace details are not added to public results. Detailed failures are specified in companion error-handling spec.
- Rejected alternatives: SDK-managed client, logging arbitrary credentials/headers, unbounded raw payloads or CLI/MCP making vendor calls directly.

### Future Migration

#### D10 — Additive, opt-in
- Description: New example tables disabled; independent Web Search/Fetch flags and Academic enabled flag. Environment variable names NIMBLE_API_KEY, CONTEXT_DEV_API_KEY and VALYU_API_KEY; both Valyu entries may reference the same environment variable. Existing config remains valid; users opt in and restart daemon. Installed package provides asg automatically.
- Rationale: No surprise network calls or migration.
- Trade-off: Explicit enablement is required.
- Rejected alternatives: Enable on upgrade or automatically rewrite installed config.

## 4. Component Catalog

| Component | Purpose / responsibilities | Interface | Dependencies | Owns state? | Role |
|---|---|---|---|---|---|
| Canonical CLI and asg | Submit same commands | cli:main | Existing daemon client | No new state | Entry / delivery |
| MCP | Existing tools and transports | Existing public tool schemas | Daemon client | Existing transport state | Entry / delivery |
| Web / Academic registries | Declare capabilities/factories | Existing registration classes | Four adapters | Registration metadata | Factory / validator |
| Config / Runtime | Validate, construct members | Existing configuration and assembly | Registry, environment, executors | Existing resources | Assembly |
| Credential pools | Admission, rate, fallback | Existing pooled facades | Member gates, executors, adapters | Existing category-local state | Coordinator |
| NimbleAdapter | Nimble Search/Extract mapping | async search / fetch | JsonRequester, Web helpers | Immutable config only | Transformer |
| ContextDevAdapter | Context Search/Scrape mapping | async search / fetch | Same existing contracts | Immutable config only | Transformer |
| ValyuAdapter | Valyu Web Search/Contents mapping | async search / fetch | Same existing contracts | Immutable config only | Transformer |
| ValyuProvider | Academic hit mapping | async search | AcademicHttpExecutor, academic helpers | Immutable config only | Transformer |
| HTTP executor | Request, retry, gates, safe logs | request_json | HTTPX, retry and member policies | Existing resources | Transport |
| Search/Fetch/Paper orchestrators | Selection, admission, fetch processing, paper aggregation | Existing business operations | Pools, stores, LLM/OA where configured | Existing request state | Coordinator |
| URL store / PaperAggregator / result writer | Admit/store, merge and return standard records | Existing contracts | Normalized candidates | Existing state only | Sink / transformer |

Adapters know only their upstream and existing contracts. Neither Valyu adapter depends on the other.

## 5. Data Flow

### 5.1 Installation / configuration / daemon lifecycle / doctor

```text
installation exposes canonical CLI and asg to cli.main
on invocation:
    same parser and dispatch
    if invalid args: existing parser failure
    if start/stop/status/doctor: existing lifecycle/configuration path
    else: send same daemon request; return existing result or failure
runtime resolves both registries
for each enabled registration:
    validate capabilities/options/credential references
    if invalid: existing config failure
    build member adapter, executor, gate and category pool
disabled/absent registrations remain inactive
doctor uses existing checks and redaction; no new upstream probe
```

### 5.2 Keyword search

```text
CLI/MCP -> daemon -> Search orchestrator
validate query and select providers
for each selected enabled Web provider:
    pool selects eligible credential member
    try:
        adapter sends single vendor search through existing executor
        executor applies member gates, HTTP retry and JSON handling
        if terminal transport / business / envelope failure: raise existing failure
        for each result:
            if malformed or missing URL: count rejection; continue
            map URL/title/snippet; body fields empty
        return valid hits (including [])
    except terminal member failure:
        existing fallback to another eligible unattempted member, else propagate
    orchestrator normalizes, deduplicates and admits eligible URLs with abstract
    do not trigger automatic Fetch or cleaning
return existing aggregate result, partial-success or aggregate failure
```

### 5.3 URL fetch

```text
CLI/MCP -> daemon -> Fetch orchestrator
if unadmitted, invalid or already prepared URL:
    existing rejection or short-circuit
else:
    existing scheduler selects Fetch-capable providers in configured order
    reserve credential member under existing policy
    try:
        adapter sends one synchronous request for admitted URL
        executor applies existing gates and retry
        if terminal transport / business / envelope / identity / empty-body failure:
            raise existing execution failure
        return candidate with verified nonempty text
    except terminal member failure:
        existing credential fallback and Fetch provider fallback
    existing body judgment / cleaning / focus / storage where applicable
return current fetch result or failure
```

### 5.4 Paper search

```text
CLI/MCP -> daemon -> Paper search orchestrator
validate query and select academic providers
if valyu Academic enabled and selected:
    independent Academic pool selects member
    try:
        send one academic-scoped search through existing executor
        if terminal HTTP/decode/business/envelope failure: raise existing failure
        for each result:
            if non-paper or missing/invalid result id, title or landing URL:
                count rejection; continue
            map explicit supported bibliographic metadata
            leave unknown optional fields empty
        return list[PaperSearchHit] (possibly empty)
    except terminal member failure:
        existing credential fallback or provider failure
aggregate with other selected academic hits using existing PaperAggregator
perform existing OA enrichment if configured
return existing PaperRecord results or failure
```

## 6. Interfaces & Contracts

### Stable interfaces
- Web Search: async search(query: str) -> list[KeywordSearchHit].
- Web Fetch: async fetch(url: NormalizedURL) -> URLFetchCandidate.
- Academic Search: async search(query: str) -> list[PaperSearchHit].
- Public CLI flags, daemon wire protocol, MCP tool schemas, result schema, admission and aggregation rules remain unchanged.

### Vendor request shapes (synthetic; no credentials)

| Operation | POST route | Proposed JSON body |
|---|---|---|
| Nimble Search | /v2/search | {"query":"example","max_results":10,"search_depth":"lite","full_content":false,"include_answer":false} |
| Nimble Extract | /v2/extract | {"url":"https://example.org/","formats":["markdown"]} |
| Context.dev Search | /v1/web/search | {"query":"example","numResults":10} |
| Context.dev Scrape | /v1/web/scrape | {"url":"https://example.org/","formats":{"markdown":true},"sharedParams":{"mainContentOnly":true}} |
| Valyu Web Search | /v1/search | {"query":"example","search_type":"web","max_num_results":10,"response_length":1000} |
| Valyu Contents | /v1/contents | {"urls":["https://example.org/"],"extract_effort":"normal","summary":false,"screenshot":false,"async":false,"response_length":"short"} |
| Valyu Paper Search | /v1/search | {"query":"example","search_type":"proprietary","included_sources":["academic"],"max_num_results":10,"response_length":1000} |

Use configured base and existing URL joining, correct operation stage, injected auth and executor. Proposed defaults and precise payloads must be verified during implementation; material incompatibilities require design review, not invented metadata or core contract changes.

### Configuration contract

Use existing table and credential-array schema.

| Table | Initial enablement | Member api_url | Environment reference name |
|---|---|---|---|
| web_providers.nimble | both flags false | https://sdk.nimbleway.com | NIMBLE_API_KEY |
| web_providers.context_dev | both flags false | https://api.context.dev | CONTEXT_DEV_API_KEY |
| web_providers.valyu | both flags false | https://api.valyu.ai | VALYU_API_KEY |
| academic_providers.valyu | enabled false | https://api.valyu.ai | VALYU_API_KEY |

In config.example.toml, use the existing api_key_env field for these names, never credential values. Use documented plan-specific member limits and cite policy sources in docs/provider-rate-limits.md. When no reliable fixed limit is published, omit and document that fact instead of inventing one. These examples do not guarantee unrestricted upstream access. Valyu's two tables intentionally build separate pools.

## 7. Expected Change Surface

- New four production modules listed in D1.
- Existing Python production changes: providers/defaults.py and providers/academic/defaults.py only (imports and registration). Add console script in pyproject.toml. No dependency additions.
- Update config.example.toml, README.md, docs/provider-rate-limits.md, docs/public-interface.md, CHANGELOG.md and maintained capability/count enumerations where applicable.
- Add focused adapter tests, fixtures and opt-in live smoke tests. Update relevant registry/config/runtime/documentation assertions and tests/mcp/wheel_smoke.py to verify installed asg. Detailed test inventory belongs in testing spec and implementation plan.
- No changes to config.py, runtime.py, cli.py, daemon.py, doctor.py, protocol.py, models.py, credential_pool.py, rate_limit.py, concurrency.py, retry.py, providers/http.py, providers/contracts.py, academic/aggregator.py, academic/normalization.py, orchestrators/, scheduler/ or production mcp/.
- Any evidence requiring a material change outside the approved boundary must return to architecture review.
