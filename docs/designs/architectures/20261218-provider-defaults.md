# Architecture for explicit provider request options

Draft for review · 2026-12-18 · branch `design-provider-defaults-20261218` · base `877ccce425d7f61ee2383a4d27b8e2d221415680` (v9.0.0)

## 1. Scope and assumptions

A person who leaves an optional provider setting commented out should be able to predict whether the gateway sends it. For a native tuning field, an absent value in both TOML and the request means the field is absent from the upstream request. A provider can then apply its own policy. An explicit value remains authoritative even if it matches a former gateway default.

### In scope

- Apply this rule to Web Search and Fetch, academic Search, and OA resolution. Audit all 31 Web registrations, seven academic registrations and one OA resolver. Keep the existing template selection of 29 Web, seven academic and one OA entry. ScrapingDog and ScrapeGraphAI stay in their existing appendix.
- Remove static values, branch-specific settings and conditional additions. Keep a single documented way to supply settings through the existing native option paths. Mark the impact on existing configurations as a behavior change.
- Show required inputs as active settings. Offer a small set of commented choices that materially affect retrieval depth, candidate count, source coverage, rendering or document extraction. Explain the cost of leaving a field out as well as the cost of opting in.

### Out of scope

- [#151](https://github.com/Dingxingdi/agent-search-gateway/issues/151) tracks naming. Preserve selectors, overlapping-name behavior, family prefixes, activation, source identity, fan-out and credential pools. Never rename either Valyu registration.
- Leave LLM and Agent configuration and execution alone, including Fetch LLM invocations. Preserve the enabled provider set, endpoint bindings, auth, quotas, proxy behavior, timeouts, input budgets, retries, Fetch order and cache identity.
- No new CLI flags, MCP schemas, automatic migration, provider requests at startup, central catalogue of vendor schemas, cost estimator or live pricing dependency. No API or endpoint upgrades.

## 2. Architecture summary

Keep policy local to the adapter. Configuration supplies the starting object for each operation. A request can overlay that object on an independent copy. Shared code validates and merges objects. The adapter combines the result with the inputs and protected fields needed to fulfill its existing contract. The observable boundary is the final URL, HTTP query, JSON body or MCP tool arguments. A change to the example alone cannot enforce that boundary.

## 3. Design decisions

### 3.1 Runtime model and ownership

**Omission is a first-class case.** Remove the internal `OperationPolicy.defaults` field and its merge step once production declarations and synthetic test policies have migrated. Begin `resolve_options` with an owned, checked copy of the configured object or an empty object. Keep `required_defaults` separate. That tuple names configuration obligations and never supplies values. Retain the existing LLM merge path. No dispatch by provider name in the shared resolver.

- Validate configuration independently. A request may not rescue an invalid configuration. Check both supplied layers, protected paths, reserved transport controls, native shapes, endpoint query collisions, allowed transports and final encoding limits as today.
- Overlay the request recursively. Arrays and scalars replace, including valid `false`, zero, empty strings and empty arrays. An empty object retains existing siblings. Preserve supported nested JSON nulls as literal values. Do not interpret null as deletion. Leave explicit endpoint query parameters intact.
- Derive privacy from explicit inputs as today. An explicit former default can suppress diagnostic previews even if the outbound parameters match v9. Preserve redaction, per-entry isolation and validation before reservations, retries and cache lookup.
- Keep ordinary optional-field validators free of value injection. A missing field skips its field check. A present invalid value must still fail. Internal empty containers used to split a multi-branch provider are allowed and never appear as synthetic vendor options.

**Trade-off.** Omitted fields can change behavior when the upstream service changes. A user who needs stability pins the desired fields. Copying today's upstream defaults into Python would hide the same choice again. Keeping the old values only in an active sample would break the expectation for new installations and leave existing files on a different path.

### 3.2 Provider integration

The table records the v9 values to remove, including values outside the main registration policy. It doubles as a migration guide for users who want to reproduce a previous request. None of the values in this table should silently return through a constructor, serializer, alternate transport or retry.

| Provider | Operation | Previously sent without user input | Required action |
|---|---|---|---|
| Firecrawl | Search | `limit=10`, `highlights=true` | Validate each independently. Keep Web sources and metadata-only Search. |
| Firecrawl | Fetch | `formats=["markdown"]`, `parsers=[]` | Allow either field alone or neither. Distinguish omitted parsers from an empty list. |
| Linkup | Fetch | `extractImages=false` | Omit. Keep raw content for Fetch and the separate required Search depth. |
| Brave, You.com, LangSearch | Search | `count=10` | Omit in queries, JSON and You.com free MCP arguments. |
| AnySearch, Keenable | Search | `max_results=10` | Retain each adapter's existing transport. |
| Nimble | Search | `max_results=10`, `search_depth="lite"` | Omit both. Preserve the discovery-only response contract. |
| Context.dev | Search and Fetch | `numResults=10` and `sharedParams.mainContentOnly=true` respectively | Do not manufacture an empty parent object. Preserve explicit siblings and the Markdown output selector. |
| Web and academic Valyu | Search | `max_num_results=10`, `response_length=1000` | Remove independently in both adapters. Keep the Web and academic routes distinct. |
| Web Valyu | Fetch | `extract_effort="normal"`, `response_length="short"` | Keep synchronous content extraction and its existing response shape. |
| arXiv | Search | `max_results=10`, `sortBy="relevance"`, `sortOrder="descending"` | Validate only supplied fields. Keep the query compiler and its gateway-owned `query_fields`. |
| Semantic Scholar, OpenAlex, DBLP | Search | `limit=10`, `per_page=10`, `h=10` respectively | Omit the counts and retain required input and projections. |
| Crossref | Search | `rows=10`, `sort="relevance"`, `order="desc"` | Omit all three. Keep optional contact handling. |
| CORE | Search | `limit=10`, `offset=0` | Omit both. Preserve the works endpoint. |
| Baidu Qianfan | Search branches | Web `edition="standard"` and `resource_type_filter` with Web 20, image 10 and video 10. Agentic `count=10` | Remove both branch policies' values. Keep both calls, their own input fields, independent overrides and partial success. |
| open-webSearch | Search | `limit=50` whenever `engines` was supplied without a limit | Delete the conditional insertion, including when engines come only from a request. Keep nonempty list validation and exact order. |
| ZenRows | Search and Fetch | `mode="auto"` composed directly into both URLs | Treat this cost and retrieval choice as explicit. Keep the target, authentication and output controls protected. |

The first 13 rows cover 31 static settings across 20 operation policies, counting the two Valyu families separately. The final three rows cover other sources of implicit values. Parallel's `mode="turbo"` and its two fetch policies come from the **sample**. Remove their active assignments there. Never remove a user's explicit policies.

#### What remains under gateway control

Keep query, URL, DOI, credentials, routing, transport and output contracts in their current owners. This includes Valyu's Web `search_type` and academic `included_sources`, Firecrawl's Web-only search, Linkup's result shape, Parallel's required full-text Fetch projection, DBLP XML and Semantic Scholar fields. Preserve restrictions on actions, callbacks, asynchronous jobs and unexpected paid answer or body requests. The configurable field set must not grow merely because a vendor labels a protected input optional.

The v9 input binding is separate. A caller's distinct question can still provide Parallel `objective`, TinyFish `purpose` or DeepSeek `ori_question` under existing rules. Preserve explicit native values where allowed and retain current input eligibility, query escaping and length handling. These values derive from user input. Do not invent a goal.

**ZenRows exception to the old protection list.** Its [OpenAPI](https://www.zenrows.com/openapi.json) marks `mode` optional. Allow only explicitly supplied `"auto"` for that key and reject combinations with `js_render` or `premium_proxy` in the effective settings. Preserve the existing encoding and endpoint query protections. Keep `extract=auto` on Search and `response_type=markdown` on Fetch. The former chooses the response parser, whereas `mode` chooses how the service accesses the page. Users may see fewer successful page retrievals without adaptive access. The migration note must show both explicit operation paths to recover it.

**Firecrawl PDF handling.** Make the response decision once per invocation and share it between diagnostics and final parsing. Derive it without mutating the request. An absent `parsers` follows the [v2 Scrape contract](https://docs.firecrawl.dev/api-reference/endpoint/scrape.md) with PDF parsing enabled. Explicit `[]` or a list without `"pdf"` disables PDF parsing. Keep the existing parser and format allowlists, reject invalid lists and preserve fallback on empty or unparsed data. Never admit raw PDF bytes as text. Do not synthesize `parsers` or `formats` to simplify the parser.

**Trade-off.** A few adapter-specific decisions remain necessary because a valid result has a different shape in each protocol. A global pass removing all literal values would break routing, response projections and credential handling. No new provider-specific logic belongs in the shared merger.

### 3.3 Configuration and documentation

**Keep required values visible.** An enabled Linkup Search requires a configured `depth` even if a request supplies one. A Fetch-only Linkup configuration does not. Retain the sample's `"standard"` choice and explain all four depths. Keep connection settings in credentials. For the disabled Unpaywall example, show the existing required `contact_email_env` reference as an active line containing the environment variable name only. Retain `enabled = false` and do not resolve the variable until enabled. Keep genuinely optional credential examples commented. No changes to actual user files.

**Make uncommenting one setting safe.** Prefer native dotted keys at the start of the owning provider table, before any credentials or child tables. A user can remove one comment marker without accidentally placing a key under a credential or creating a duplicate table. Do not combine dotted definitions and a second declaration of the same TOML table. For arrays of objects, show a complete usable value. For a setting that requires another option, explain the dependency and show a valid combination.

**Select for impact.** Favor depth, mode, result budgets, multi-source coverage, rendering and effective document parsing. Skip display fields, cosmetic formatting, sort order, locale and date filters, generic timeouts and cache tuning. Do not add a knob to every provider for symmetry. A field can stay supported even if it does not earn a place in the sample. Put historical parity recipes for less important fields in the README.

Each included option needs an exact operation and spelling, accepted choices and effects or a numeric range, the omission behavior and a nearby cost warning. Name the billed unit and condition, distinguish free tiers from pay-as-you-go and include verified rates or multipliers when published. Warn when omission itself selects the pricier behavior. If a rate varies by plan or is unpublished, say so. Do not infer a surcharge or free usage. Use the current endpoint reference and pricing page, record the date in the supporting documentation, and recheck before release. Skip an unverified optional example. Resolve any uncertainty about a required field before changing its request.

The following fragments illustrate the layout. Existing switches and credential tables remain in the full template.

```toml
[web_providers.linkup]
enable_search = true
enable_fetch = true
# Required for Search. flash and fast use keywords. standard and deep can use a question.
# flash is quickest, fast improves one-pass retrieval, standard handles broader topics.
# deep repeats searches for coverage. It costs more per request.
# Published USD per request 0.005–0.006 for flash/fast/standard, 0.050–0.055 for deep.
extra_body.search.depth = "standard"
# Maximum results, 1–20. Omission lets Linkup choose its default of 10.
# extra_body.search.maxResults = 10

[web_providers.nimble]
enable_search = false
enable_fetch = false
# lite returns snippets. Omission selects standard with richer content.
# Pay-as-you-go per 1,000 successful searches is USD 1.10 for lite or USD 5 for standard.
# Either depth uses one call on the free plan. Uncomment to retain v9's lighter request.
# extra_body.search.search_depth = "lite"

[web_providers.firecrawl]
enable_search = true
enable_fetch = true
# PDF and image OCR are on when omitted. Select "pdf" for text or "image" for OCR.
# Include both names to use both. An empty list disables both.
# PDF parsing costs 1 credit per page. With [] a PDF costs 1 credit per file up to
# 10 MB and 1 per page above 10 MB. Base64 alone may trigger another Fetch provider.
# extra_body.fetch.parsers = []
```

**Trade-off.** Comments can drift. Keep linked evidence and migration detail in one documentation section and keep the executable example short. No generated data, API schema imports, pricing lookups at runtime or provider-specific top-level aliases.

### 3.4 Evidence for selection and migration

Checked on 2026-12-18. Published rates can change. Recheck each documented field against the exact endpoint, plan and wire transport during template preparation. A field in a marketing example or another version is insufficient evidence.

| Area | Evidence and user-facing consequence |
|---|---|
| Linkup | [Search](https://docs.linkup.so/pages/documentation/endpoints/search/reference.md) requires `depth`. [Fetch](https://docs.linkup.so/pages/documentation/endpoints/fetch/reference.md) supports `mode` for retrieval difficulty and `renderJs` for JavaScript. Flag the higher range for Pro in [pricing](https://www.linkup.so/pricing). Keep keyword requirements for flash and fast. |
| Nimble | [v2 Search](https://docs.nimbleway.com/api-reference/search/search.md) defaults to standard. [Pricing](https://docs.nimbleway.com/nimble-sdk/admin/pricing.md) distinguishes free allowances, paid depth and the more expensive max [Extract driver](https://docs.nimbleway.com/nimble-sdk/web-tools/extract/quickstart.md). The gateway still returns discovery metadata. |
| Firecrawl | Keep [Search](https://docs.firecrawl.dev/api-reference/endpoint/search.md) limit 1–100 available. Explain [Scrape](https://docs.firecrawl.dev/api-reference/endpoint/scrape.md) omission, PDF cost and image OCR. Only the supported list of strings is eligible. Do not advertise parser objects, Search scraping or unsupported formats. |
| Parallel | [Search v1](https://docs.parallel.ai/api-reference/search/web.md) defaults to advanced. At [published rates](https://docs.parallel.ai/getting-started/pricing.md) turbo and fast cost USD 1 per 1,000 requests, basic and advanced USD 5. Results beyond ten cost extra. The budget is `advanced_settings.max_results`. Explain speed versus depth. Remove the sample's active search and extract fetch policies without changing explicit overrides. |
| Tavily | [Search](https://docs.tavily.com/documentation/api-reference/endpoint/search.md) defaults to basic. Advanced costs two credits, compared with one for basic, fast or ultra-fast. [Extract](https://docs.tavily.com/documentation/api-reference/endpoint/extract.md) advanced improves handling of embedded content and tables at two credits per five successful URLs versus one for basic. |
| Valyu | [OpenAPI](https://docs.valyu.ai/api-reference/openapi.json) gives a default of five results versus ten previously requested. [Search](https://docs.valyu.ai/api-reference/endpoint/search.md) charges per returned result, with dataset-specific rates. [Contents](https://docs.valyu.ai/api-reference/endpoint/contents.md) can choose extraction automatically instead of the old HTTP-only choice. Explain normal, auto and high. |
| Baidu Qianfan | [Web Search](https://cloud.baidu.com/doc/qianfan-api/s/Jmwbl4qxs) has optional edition and resource counts. Omitting the resource filter loses the explicit image and video allocation. Editions have distinct pricing and supported modalities. [Agentic](https://cloud.baidu.com/doc/qianfan-api/s/Xmtidc3fg) has its own count. Do not imply that a missing branch option disables a request. |
| open-webSearch | The [daemon documentation](https://github.com/Aas-ee/open-webSearch#readme) describes a shared default result count of ten. Explain why an explicit larger count can help when selecting many engines. Keep 50 as a commented suggestion subject to the installed daemon. Engine availability varies. |
| Web result budgets | [Brave](https://api-dashboard.search.brave.com/api-reference/web/search/get) defaults to 20. [AnySearch](https://www.anysearch.com/docs/api-endpoints/v1-search.md), [LangSearch](https://docs.langsearch.com/api/web-search-api), [Keenable](https://docs.keenable.ai/api-reference/search.md) and [You.com REST](https://you.com/docs/api-reference/search/v1-search.md) have separate limits. Do not copy REST terms to free MCP. [DeepSeek](https://api-docs.deepseek.com/zh-cn/guides/search/) documents a count independent of the per-request price. |
| Search strength and Fetch | Check [Exa types](https://exa.ai/docs/reference/search.md) against [pricing](https://exa.ai/pricing), [Keenable modes](https://docs.keenable.ai/credits.md), [Scrape.do](https://scrape.do/documentation/), [ScraperAPI](https://docs.scraperapi.com/getting-started/quick-start/credits-and-requests-costs), [Decodo](https://help.decodo.com/docs/web-data-api-scrape-introduction.md) and [ZenRows](https://docs.zenrows.com/fetch/features/adaptive-stealth-mode.md) rendering. ZenRows auto can cost 1–25 credits. Never recommend incompatible controls together. |
| Academic | The [arXiv API](https://info.arxiv.org/help/api/user-manual.html) can handle larger counts than the gateway's 1–100 constraint. Use the intersection. [Semantic Scholar](https://api.semanticscholar.org/graph/v1/swagger.json), [OpenAlex](https://help.openalex.org/api/paging/), [DBLP](https://dblp.org/faq/How%2Bto%2Buse%2Bthe%2Bdblp%2Bsearch%2BAPI.html) and [Crossref](https://www.crossref.org/documentation/retrieve-metadata/rest-api/tips-for-using-the-crossref-rest-api/) can return larger pages after removing the previous ten-item setting. Account for downstream OA work. |
| Context.dev | The [changelog](https://docs.context.dev/changelog.md) documents the original `numResults`. The [newer Search reference](https://docs.context.dev/api-reference/web-scraping/search.md) describes `/v1/search` with `limit`. Retain the gateway's `/v1/web/search` path. Never translate one into the other. [Scrape](https://docs.context.dev/api-reference/web-scraping/scrape.md) can include more surrounding material after dropping the main-content-only preference. |

Check the remaining supported operations against their endpoint references even when no v9 default exists. For a service with no qualifying controls, keep its example minimal. The provider inventory in the [unified Search design](20261216-unified-search.md) and [provider rate reference](../../provider-rate-limits.md) are starting points for finding sources. Request quotas alone cannot establish prices. Record the evidence and exclusions per operation in the documentation review.

### 3.5 Compatibility, privacy and scheduling

Document this as a breaking change in omission behavior. An existing TOML assignment is intentional, including a value originally copied from a template. Do not strip settings by value, auto-edit a live file or fetch new defaults. Old files with omitted fields can change behavior on upgrade. New copies also lose the sample's explicit Parallel and engine choices. Show both cases and explicit ways to pin the previous behavior before restarting.

Update the example, README, public interface, any conflicting CLI/MCP help or site copy, and the changelog together. Keep the v8 and v9 migration history identifiable by version. Do not overwrite previous design records. Changes apply to a running daemon after restart. Preserve independent per-invocation copies, credential failover, retries, quota acquisition and existing aggregation. No new cache variants, cross-call mutable state, logging of raw options, account probes or background work.

## 4. Component catalog

Paths are relative to `src/agent_search_gateway/` unless marked otherwise.

| Component | Purpose and responsibility | Interface | Depends on | State and data flow |
|---|---|---|---|---|
| Root `config.example.toml` and docs | Present valid required settings and opt-in choices | Existing TOML paths | Verified API and billing references | Documentation only. Never an implicit runtime source |
| `config.py`, `doctor.py`, `daemon.py` | Load the operator's file, validate fields, enforce activation rules | `load_toml`, `resolve_config`, `run_doctor` | Registries and option validation | Resolved configuration owned by the daemon |
| `provider_options.py` | Copy, validate, merge and compose native data | `OperationPolicy`, `resolve_options`, `prepare_options`, `compose_parameters` | Operation rules supplied by adapters | Stateless transformer. No registry imports |
| `runtime.py`, `providers/pooled.py` | Bind policies and configuration once, prepare each call separately | `Runtime.build`, `prepare_search`, `prepare_options` | Credentials, registered adapters, existing quota manager | Pools own resources and configuration snapshots. Attempts receive isolated values |
| CLI, MCP and socket protocol | Accept existing inputs and transmit valid requests | Search `providers`, Fetch `options` | Shared parsers and daemon | Unchanged request boundaries |
| Search plan, Fetch scheduler and OA cache | Resolve eligible calls, preserve ordering and reuse | `prepare_plan`, `prepare_fetch_options`, `resolve` | Prepared providers and existing stores | Per-request plan, URL state and DOI cache retain their owners |
| Web and academic adapters | Own native syntax, inputs, projections, routing and response handling | Search, Fetch or resolve on existing contracts | Prepared values and shared HTTP executor | Build a fresh request. Never store per-call values on the adapter |

## 5. Data flow

The following flows describe the changed decision points. Existing timeout, retry and cancellation boundaries remain in their current components.

### 5.1 Doctor and startup

```text
doctor or start → load_toml(user file) → resolve_config(registries, environment)
  check credentials, operations, explicit values, active requirements and endpoint bindings
  on invalid input
    doctor → include the configuration failure and run independent checks
    start → report configuration failure before provider assembly
  on success
    doctor → retain the existing diagnostics and exit without a search
    start → Runtime.build binds configured values and policies to pools
      if assembly fails → release owned resources and report failure
      otherwise → serve requests with the validated snapshot
```

### 5.2 CLI and MCP Search

```text
CLI --providers or MCP providers → shared Search parsing → socket → daemon
  invalid frame or shape → existing input failure
  SearchOrchestrator → prepare_plan → resolve_selection
  for each selected Web or academic entry
    copy its own configured search fields and merge the entry's extra_body
    check protected paths, final values, input eligibility and transport bounds
    incompatible input → skip this binding under current rules
    invalid options or selector → reject before dispatch
  preserve LLM and Agent preparation and current empty-plan handling
  run eligible calls under existing limits
    adapter → compose owned inputs with only the explicit native fields
    failed attempt or timeout → current retry and credential fallback policy
    exhausted provider → existing failure or partial-success handling
    successful results → preserve ordering, deduplicate, enrich and write results
  return the result path or existing failure
```

### 5.3 CLI and MCP Fetch

```text
CLI --options or MCP options → socket → daemon → FetchOrchestrator.url_fetch
  normalize URL and prepare each candidate's own configured and requested fields
  invalid options or target → reject before cache lookup
  use existing single-flight and URL state
    reusable content or terminal state → complete without a redundant provider call
    retrieval needed → scheduler.fetch_until_accepted
      attempt the provider with its own prepared values
      transport error, timeout or bad content → existing retry or next candidate
      no accepted body → preserve existing unavailable behavior
  preserve safety, cleaning, focus handling and final output
```

### 5.4 OA resolution inside academic enrichment

```text
academic aggregation → normalized DOI eligible for OA enrichment
  no resolver or no eligible DOI → keep the merged record
  cached or in-flight lookup → reuse the existing decision
  cache miss → resolve using configured resolve fields, DOI and protected contact
  failure or timeout → preserve existing best-effort outcome and cache policy
  success → merge the OA result under the existing rules
```

## 6. Interfaces and contracts

| Operation | Configured fields | Request-specific fields |
|---|---|---|
| Web Search | `web_providers.<name>.extra_body.search` | Each selected CLI `--providers` or MCP `providers` entry's `extra_body` |
| Academic Search | `academic_providers.<name>.extra_body.search` | Same per-entry contract with separate source identity |
| Web Fetch | `web_providers.<name>.extra_body.fetch` | The corresponding alias in CLI `--options` or MCP `options` |
| OA resolver | `oa_resolvers.<name>.extra_body.resolve` | None |

| Case | What the vendor receives |
|---|---|
| No native option in either layer | Only adapter-owned inputs and protocol fields |
| Explicit `extra_body.search.max_results = 10` | Exactly that count, even when it matches the vendor default |
| Two entries, only the first overrides a field | First uses the override. Second starts again from configuration |
| Only `engines` supplied in TOML or Search entry | Engines with no generated limit |
| TOML sets `limit=50` and the entry sets `limit=7` | 7 for this entry. A later unmodified call still uses 50 |
| Only Firecrawl Fetch `parsers=[]` | Empty array, no generated `formats` |
| Only arXiv `sortBy` supplied | Compiled query and `sortBy` with no added count or order |
| No branch override for Baidu Qianfan | Both existing requests, each with its own core inputs only |
| You.com retry across transports | Same explicit settings in the REST body or MCP tool arguments, without an injected count |
| No OA options | Existing DOI and contact only. No new public OA options input |

The acceptance boundary is the request that leaves the adapter. Compare exact URL parameters, JSON objects and free MCP arguments. For every row above, cover omission, a single explicit value, independent operation settings and a later call without an override.
