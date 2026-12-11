# Architecture: ZenRows Fetch + Extract and Decodo Web Data API

- Date: 2026-12-10
- Base: 634c16c (v5.1.0)
- Status: Design, pending final spec approval
- Issue: [#22](https://github.com/Dingxingdi/agent-search-gateway/issues/22)
- Companion specs: ../error-handlings/20261210-zenrows-decodo.md and ../testings/20261210-zenrows-decodo.md

## 1. Scope & Assumptions

### In Scope

Replace the existing ZenRows and Decodo adapters and their old API-specific tests as new integrations. Keep provider IDs and registration order. Both expose independently enabled keyword Search and URL Fetch using current official synchronous HTTP APIs. Fulfill the capability objective of issue #22; the previously proposed dedicated ZenRows SERP host is superseded by native Fetch + Extract on one endpoint. Publish opt-in multi-credential examples, migration/usage documentation, rate guidance and tests. Remove these two from the optional-provider appendix, leaving ScrapingDog and ScrapeGraphAI unchanged.

### Todo / Out of Scope

No legacy endpoint, legacy token, compatibility switch, automatic migration, new provider ID, provider-specific configuration knobs, pagination, Crawl, Map, Batch, Browser, academic search, vendor SDK/MCP or account-wide billing control. No changes to shared configuration, transport, retry, limits, credential pool, URL processing, scheduling, storage, LLM pipeline or public CLI/MCP/socket protocols.

### Assumptions

Official references were reviewed on 2026-12-10. One configurable base URL and one API key suffice per member. Decodo Web Data API keys and old Basic tokens are not interchangeable. Live response evidence for all four operations, including usable URLs, is required during implementation. The earlier LocalHost environment check did not find the two proposed variable names; record a blocked live gate if credentials remain unavailable. No live success is claimed by this design.

## 2. Architecture Summary

Replace two stateless provider adapters in place. Runtime constructs the existing per-provider Web credential pool from enabled members. Search maps native organic results to metadata-only candidates; existing SearchOrchestrator performs redirect handling, normalization, deduplication and admission. Fetch retrieves native Markdown and returns a text candidate for normal scheduler and pipeline processing. Retry, capacity, diagnostics, credential fallback and all core state stay in their existing owners.

## 3. Design Decisions

### Runtime Model / Interface

#### Keep the existing provider IDs and protocols

- Description: Change ZenRows registration to search=True and fetch=True. Decodo already has both capabilities. Both continue to accept api_url as the sole vendor-specific configuration key.
- Rationale: Existing Registry, Config Resolver and Runtime already support these contracts; no new plumbing.
- Trade-offs: Existing Decodo users must manually update the base URL and use a new Web Data API key.
- Rejected alternatives: new provider IDs or legacy/current dual implementations; duplicates functionality contrary to the agreed clean replacement.

### Provider Integration

#### ZenRows native Google Search Extract

- Description: GET configured origin + /v1/ with apikey, url (Google Search URL with independently URL-encoded q), mode=auto and extract=auto. Read parsed.organic_results; map url, title and snippet to KeywordSearchHit. Preserve order. Only for an exact root-relative /goto? result prepend the Google origin used for the request (https://www.google.com). Absolute links stay unchanged; do not manufacture destinations for other relative forms. Central unwrap_search_result_url handles absolute recognized wrappers.
- Rationale: Official current Google Search scraper returns structured data and recommends Adaptive Stealth Mode, with no local HTML parser.
- Trade-offs: Protected searches can cost more credits and take longer. Recognized opaque Google tokens remain opaque under existing policy; no guarantee of canonical destination recovery.
- Rejected alternatives: deprecated SERP host/autoparse, second endpoint config, local HTML parser, network redirect resolution, broad URL joining, custom token decoding or changes to the central URL helper. Do not hardcode country, language, result count or pagination.

#### ZenRows native Markdown Fetch

- Description: GET the same configured /v1/ with apikey, normalized target url, mode=auto and response_type=markdown. Use the documented direct Markdown text response, require nonblank text and return URLFetchCandidate.
- Rationale: Native Markdown fulfills Fetch; Adaptive Stealth Mode is officially recommended for varied sites and avoids adapter-level protection retries.
- Trade-offs: Provider-side adaptation may increase cost/time. Successful Fetch/Extract requests can use 1–25 credits; document this. Do not set manual js_render or premium_proxy alongside auto mode.
- Rejected alternatives: local HTML conversion, arbitrary-page structured Extract rather than full body, manual protection-tier escalation.

#### Decodo native Web Data API Search

- Description: POST configured origin + /v1/search, Bearer authentication, body containing only query. Require status=done; read search_results when present, otherwise organic. Both are documented current endpoint variants, not legacy compatibility. If both appear, prefer search_results; reject malformed selected data rather than hiding it. Map link/title/description to URL/title/snippet and ignore unrelated groups, rank, original_link, outline and extensions. Do not truncate queries; the newer upstream backend documents a 2048-character cap.
- Rationale: Dedicated native Search avoids the old Google template and nested scraper response.
- Trade-offs: No explicit localization, limit or page controls; different keys may be served by the two current variants.
- Rejected alternatives: legacy /v2/scrape, Basic authentication, /v1/scrape with google_search target, accepting only one of the currently documented variants.

#### Decodo native Markdown Fetch

- Description: POST configured origin + /v1/scrape, Bearer authentication, body containing requested url and markdown=true. Use the documented direct Markdown response, require nonblank text. Omit headless, proxy_pool, main_content and successful_status_codes; verify actual response and any documented target status metadata in live validation.
- Rationale: Official Markdown mode supplies the required body without HTML parsing or a normal JSON scrape envelope.
- Trade-offs: Decodo defaults to premium proxy pricing and does not explicitly enable JavaScript rendering; hard pages can fall through to other providers using the existing scheduler.
- Rejected alternatives: force cheap proxy or headless without a demonstrated requirement, treat JSON envelope as Markdown, use legacy endpoint fallback.

### State Management / Storage

#### Preserve existing admission and body ownership

- Description: Search returns URL/title/snippet only, never body content. SearchOrchestrator owns unwrap_search_result_url, normalize_url, abstract selection, deduplication and admission. FetchScheduler and FetchOrchestrator own cache/direct fetch, judgment, fallback and body persistence.
- Rationale: Vendor response fields and URL shapes must not leak into core state.
- Trade-offs: Existing recognized opaque Google wrapper identity may remain a distinct URL and subsequently fail Fetch.
- Rejected alternatives: adapter-owned cache, implicit fetching during Search, persisted vendor envelopes, new redirect alias table.

### Concurrency / Scheduling

#### Reuse shared Web pools and member limits

- Description: Existing credential_strategy, use_proxy, max_concurrency, rate_limits and retry/fallback semantics stay unchanged. Both example operation flags are false. Recommend ZenRows Free-tier concurrency 5 and Decodo Free-plan starting rate 10 requests per second, subject to account and endpoint verification.
- Rationale: Official ZenRows pricing publishes five concurrent requests for Free. Decodo current public plan publishes 10 requests/s for Free.
- Trade-offs: Local member gates do not enforce shared account credits, billing or limits across multiple keys. Users must lower/adjust limits to account terms.
- Rejected alternatives: hardcoded gates, new stage-specific pools, dynamic quota polling or new billing policy.

### Security / Observability

#### Retain the existing secret and diagnostic boundaries

- Description: Use existing SecretValue only at request construction; ZenRows uses query authentication and Decodo Bearer headers. Reuse shared URL/key redaction and diagnostic taxonomy, safe scalar fields, typed failures, CandidateCounts and response diagnostics. Suppress JSON Search body previews where supported; Fetch uses existing text transport/redaction, with no additional raw payload logging. Verify DEBUG and failure redaction and use sanitized test evidence.
- Rationale: No provider-specific logging subsystem or core transport changes required.
- Trade-offs: Raw supplier response details are not promoted into diagnostic fields.
- Rejected alternatives: new logging formats, printing keys or full vendor responses, new transport abstraction.

### Future Migration

#### Publish current configurations, preserve historical records

- Description: Update the current example, README, public interface and rate reference. Document Decodo new origin/token, opt-in flags, daemon restart and cost/limit guidance. Preserve historical specs and unrelated providers.
- Rationale: Current usage and rate docs should be authoritative while earlier decisions remain historical.
- Trade-offs: Existing manually configured Decodo users must migrate explicitly.
- Rejected alternatives: automatic configuration rewriting, silent legacy endpoint substitution or retroactive spec edits.

## 4. Component Catalog

| Component | Purpose | Key Responsibilities | Interface | Dependencies | Owns State? | Data-Flow Role |
|---|---|---|---|---|---|---|
| ZenRowsAdapter | Vendor boundary | Auth, nested URL encoding, Extract parser, narrow goto absolutization, Markdown | search(query), fetch(url) | HttpRequester, common validators, domain contracts | Member options only | Adapter |
| DecodoAdapter | Vendor boundary | Bearer auth, current result variants/status, Markdown | search(query), fetch(url) | HttpRequester, common validators, domain contracts | Member options only | Adapter |
| build_default_registry | Advertise provider capabilities | ZenRows Search flag; keep IDs/options/order | Existing registry API | Both adapters | Registration map | Registry |
| Config Resolver / Runtime | Assembly | Validate flags/members, instantiate adapters and pools | Existing config/startup | Registry and SecretValue | Runtime state | Validator/coordinator |
| HttpJsonExecutor | Transport | Requests, decoding, retry, timeout, gates, diagnostics | request_json, request_text | HTTPX, shared policy | Existing transport state | Transport |
| Credential pool | Member dispatch | Capacity, selection, fallback | Existing provider protocols | Member adapters | Existing pool state | Coordinator |
| SearchOrchestrator | Admission | Redirect handling, normalization, abstract, dedup | Existing keyword search | Pools, URL store, writer | Existing operation state | Coordinator |
| FetchScheduler / FetchOrchestrator | Retrieval and persistence | Cache/direct fetch, member/provider fallback, judgment, state | Existing url-fetch | Pools, store, LLM stages | Existing operation state | Coordinator/sink |

Adapters do not know about CLI/MCP, URLStore, result files, LLM stages or cross-provider selection. Core code does not know vendor fields, auth placement or Google query construction.

## 5. Data Flow

### 5.1 Startup

    Operator enables either stage, supplies credentials and restarts daemon
    Registry -> existing capabilities and option schema
    Resolver -> validate members and required key
        if invalid: existing config/startup failure
        if disabled: no dispatch and no required key resolution
    Runtime -> construct existing adapter/member pool
        if invalid: existing startup failure
        else: expose enabled Search/Fetch lists

### 5.2 Keyword Search

    Existing input validation / provider selection
        if invalid/disabled: existing input or selection failure
    SearchOrchestrator -> enabled/selected provider pools
    Pool -> select eligible member and gates
        ZenRows: GET /v1/ Extract
        Decodo: POST /v1/search
        HttpJsonExecutor -> bounded retry and JSON decode
        if terminal transport/envelope/business failure:
            raise typed failure -> existing member fallback
        else:
            map organic entries to metadata
            malformed individual entry -> skip and count
            ZenRows exact relative goto -> absolute Google wrapper
            return hits (empty array permitted)
    SearchOrchestrator -> unwrap -> normalize -> abstract -> dedup/admission
        if invalid redirect/URL/metadata: existing rejection
        if provider exhausted: preserve successful siblings
        if all fail: existing aggregate outcome

### 5.3 Direct or subsequent URL Fetch

    FetchOrchestrator -> existing input and READY/UNAVAILABLE cache checks
        if short circuit applies: existing cached result
        else FetchScheduler -> enabled provider ordering/capacity
            pool -> eligible member
            ZenRows GET /v1/ Markdown
            Decodo POST /v1/scrape Markdown
            transport -> existing retry/status/text handling
            if terminal HTTP/business failure or blank body:
                existing member then provider fallback
            else URLFetchCandidate(markdown, markdown)
                existing cheap_check/judge/safety pipeline
                if rejected: existing fallback
                else: persist under normalized requested URL
            if exhausted: existing failure/semantic unavailable outcome

Cancellation propagates. No adapter-level polling, independent retries or URL resolution.

## 6. Interfaces & Contracts

### Public configuration (unchanged schema)

| Provider | Example api_url | Environment-variable name | Suggested Free member gate |
|---|---|---|---|
| zenrows | https://api.zenrows.com | ZENROWS_API_KEY | max_concurrency: 5 |
| decodo | https://data.decodo.com | DECODO_API_KEY | rate_limits: 10 requests / 1 second |

Both tables use existing credentials arrays, with both enable_search and enable_fetch false by default. Variable names are recommendations, not hardcoded lookups. API suffixes belong to adapters; configured origins omit /v1. Existing shared switches and additional members retain their semantics.

### External contracts (adapter-local)

| Operation | Method/path | Request | Successful response |
|---|---|---|---|
| ZenRows Search | GET /v1/ | apikey, url, mode=auto, extract=auto | parsed.organic_results array with url/title/snippet |
| ZenRows Fetch | GET /v1/ | apikey, url, mode=auto, response_type=markdown | Nonblank Markdown text |
| Decodo Search | POST /v1/search | Bearer; query | status=done, search_results or organic array with link/title/description |
| Decodo Fetch | POST /v1/scrape | Bearer; url, markdown=true | Nonblank Markdown text |

Validate native required fields and business status, not just HTTP success. Malformed envelope is not empty success. Ignore extra fields; skip isolated invalid records following existing conventions.

### Internal contracts (unchanged)

    async def search(self, query: str) -> list[KeywordSearchHit]: ...
    async def fetch(self, url: NormalizedURL) -> URLFetchCandidate: ...

KeywordSearchHit contains URL/title/snippet with empty body fields; URLFetchCandidate holds raw_content and content.

### Expected implementation files

- Production: src/agent_search_gateway/providers/web/zenrows.py, decodo.py; src/agent_search_gateway/providers/defaults.py.
- Config/current docs: config.example.toml, README.md, docs/public-interface.md, docs/provider-rate-limits.md.
- Existing tests: tests/providers/web/test_zenrows.py, test_decodo.py, test_search_result_tolerance.py; tests/providers/test_registry.py; tests/unit/test_config_web_providers.py; tests/runtime/test_runtime_assembly.py; tests/docs/test_documented_config.py.
- Targeted new tests: tests/acceptance/test_zenrows_decodo.py and tests/integration/test_live_zenrows_decodo.py, plus sanitized fixtures if useful. Reuse existing test infrastructure; organization may be refined during planning.
- No new or shared production files expected. Material live contract incompatibility requires reconciliation with the approved design before expanding scope.

## 7. Primary official references (reviewed 2026-12-10)

- ZenRows: [Google Search scraper](https://www.zenrows.com/scrape/google-search), [Markdown](https://docs.zenrows.com/fetch/features/markdown.md), [Adaptive Stealth Mode](https://docs.zenrows.com/fetch/features/adaptive-stealth-mode.md), [API index](https://docs.zenrows.com/llms.txt), [pricing/concurrency](https://docs.zenrows.com/first-steps/pricing.md), [errors](https://docs.zenrows.com/api-error-codes.md).
- Decodo: [migration](https://help.decodo.com/docs/web-data-api-migration-guide), [Search parameters/results](https://help.decodo.com/docs/web-data-api-search-parameters), [Markdown response](https://help.decodo.com/docs/web-data-api-markdown-response), [Scrape parameters](https://help.decodo.com/docs/web-data-api-scrape-parameters), [response codes](https://help.decodo.com/docs/web-data-api-response-codes.md), [billing](https://help.decodo.com/docs/web-data-api-billing.md), [public plan throughput](https://decodo.com/scraping/web).
