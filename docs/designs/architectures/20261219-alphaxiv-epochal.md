# Architecture for alphaXiv and Epochal

Approved · 2026-12-19 · [alphaXiv #57](https://github.com/Dingxingdi/agent-search-gateway/issues/57) · `design-alphaxiv-epochal-20261219` · base `a630a16` (v10.0.0)

## 1. Scope and assumptions

### In scope

Add two opt-in providers to the existing CLI and MCP `search` and `fetch` commands. Keep the current selection, result types and failure boundaries. Ship examples, tuning guidance, quota notes and contract tests with the adapters.

| Registration | Enabled by | Calls |
|---|---|---|
| `academic_providers.alphaxiv` | `enabled` | MCP `lookup_paper` and, when both inputs are supplied, `discover_papers` |
| `web_providers.alphaxiv` | `enable_fetch` | MCP `get_paper_content` on matching paper URLs, always with `fullText=true` |
| `web_providers.epochal` | Independent `enable_search` and `enable_fetch` | Live REST Search and Fetch |

### Deferred work

Time Portal, new commands, model-generated queries, translation, research assistants, account operations, automatic PDF downloads and changes to alias or shared quota policy stay out of scope. Preserve [#119](https://github.com/Dingxingdi/agent-search-gateway/issues/119) and [#151](https://github.com/Dingxingdi/agent-search-gateway/issues/151) as separate decisions. Existing installations need no migration.

### Assumptions

The upstream contracts below were checked on 2026-12-19. The design uses public documentation. Verify the authenticated alphaXiv request sequence, result text and no-match messages during implementation. No live Search or Fetch requests were made for this design.

## 2. Architecture summary

Reuse the two provider registries, credential pools, `HttpExecutor`, paper aggregator and Fetch scheduler. Most code lives in the new adapters. The shared path needs three small changes. Preserve keyword boundaries through binding, apply existing required-setting checks to enabled academic Search, and allow a Fetch registration to decline a URL before reserving capacity. Vendor names and URL rules stay outside the orchestrators. There is no new public schema, dependency, service, cache or ranking pass.

## 3. Design decisions

### Search inputs and provider isolation

**Keep both forms of keywords.** Today `prepare_plan` joins normalized terms with spaces. Retain that expression exactly and also pass the immutable keyword tuple to `SearchInputs` in an optional, non-printing field. The alphaXiv binder passes the tuple and supplied question to its adapter through private prepared state. Reuse `PreparedOptions.goal` for the question and add a non-printing optional keyword tuple. Keep provider arguments separate from user-overridable fields. A joined expression cannot reconstruct a phrase such as `open-domain QA`. The cost is one extra tuple reference at each boundary. Existing binders continue using the same expression and question.

| Supplied inputs per Search entry | alphaXiv | Epochal |
|---|---|---|
| Keywords | One lookup with the joined expression | Joined expression |
| Question | Skip | Question |
| Both | One lookup and one discovery, independently | Question |
| Neither | Existing request validation rejects the request | Same |

Lookup treats the expression as one named target. Discovery uses the normalized array in order and the original trimmed question even when it equals the joined expression. Keep casing, inner whitespace and operators. Generate no missing input. Avoid splitting a multiword term or issuing one lookup per token. A topic can yield weak lookup matches. Both tools still run when eligible to preserve recall.

**Keep the two calls inside one academic invocation.** Use the existing dual-branch pattern from Zhihu and Baidu Qianfan. Concurrent calls share one logical member reservation. Each HTTP attempt passes its configured rate gate, including retries. Settle both, preserve a valid empty result, retain a successful sibling and clean up tasks on cancellation. Use a stable discovery-then-lookup order so richer papers lead, independent of latency. A partial success completes that invocation without replaying the successful tool on another key. Only a complete execution failure can advance the credential pool. This favors bounded spending over independently retrying a failed branch on a new account.

**Use existing paper identity.** Map records with a verified paper link, stable source ID and title to `PaperSearchHit`. Prefer the canonical paper identifier from the landing link over a result-local handle. Populate `arxiv_id` only from a verified arXiv identity and use existing version normalization for merging. Keep alphaXiv-only IDs source-local. Preserve explicit publication dates and bibliographic fields where present. Never turn a preview, organization list or vote count into a complete abstract, authors or citation count. Let the shared aggregator merge complementary records. Sparse records are preferable to extra per-hit lookups.

### Transport, authentication and options

**Use one private alphaXiv helper for the three tools.** Send fixed, allowlisted tool names to the configured MCP endpoint with Bearer authentication. Use the documented stateless Streamable HTTP protocol (revision `2025-11-25`), request IDs, bounded SSE/JSON decoding and text content blocks. Route every request through the injected executor with the custom decoder, body previews off and inherited client defaults disabled. Follow the existing 8 MiB limit for outbound MCP responses and fail over on overflow without treating partial text as complete. Check the RPC ID, error envelope and tool error flag before consuming text. Keep parsing local to each tool. A text block may contain ordinary text. Match known empty-result messages precisely and treat unknown payloads as protocol failures. You.com's private client uses a different protocol revision and response contract. Leave it and the inbound MCP server unchanged. This keeps the optional MCP server package optional for CLI users at the cost of maintaining a small outbound decoder.

**Use native option policy.** Require `academic_providers.alphaxiv.extra_body.search.difficulty` when enabling academic Search. Reuse `OperationPolicy.required_defaults` and the enabled Search check already used for Linkup. Preserve validation of supplied settings on disabled tables. Validate the configured number in [1, 10] and any override independently. Reject booleans. A request cannot repair an invalid configuration. Keep `difficulty`, `prioritize`, `published_after` and `published_before` at the native Search option root. Pass them only to discovery. Lookup receives only `query`. This requires one setting at activation but keeps every input combination usable without a hidden effort choice. Keep `url`, `query`, `keywords`, `question`, `fullText`, tool choice, JSON-RPC controls and authentication protected. Expose no alphaXiv Fetch tuning fields.

**Use direct Epochal Live REST.** Append `/v1/search` or `/v1/fetch` to the configured origin, send JSON by POST with `x-api-key`, and use the existing JSON response context. Apply `prefer_question`. Respect the 1–1,000 character query limit without truncation. Project `results[].url`, `title` and `snippet` to ranked Web hits. Keep discovery metadata-only and protect `include_text`. An explicit Fetch retrieves one URL. This keeps Search payloads small at the cost of a separate request for the body. Accept nonblank Markdown only on `status=success`. A page error inside HTTP 200 must permit Fetch fallback. Do not expose raw error messages as page text.

### Fetch scheduling and state

**Filter at candidate construction.** Carry an optional pure `supports_url(NormalizedURL) -> bool` from the Web registration to its pooled facade. Providers without the predicate remain eligible, including existing test doubles. Validate options against enabled providers before the cache lookup as today. Only when a body is needed, filter before creating a selection budget, waiting, reserving a credential or sending HTTP. If none qualify, raise the existing `no_url_fetch_providers` failure in the scheduler without caching a rejection. Retain the current ready-provider selection, `fetch_order`, pool fallback and timeout budgets. Other providers require no code edits.

**Match a paper link locally.** Use the parsed normalized HTTP(S) URL. Keep the path checks in the alphaXiv adapter. Match exact hosts and the entire path. Accept arXiv paper pages at `arxiv.org/abs/{id}` and `arxiv.org/pdf/{id}` and alphaXiv pages at `alphaxiv.org/abs/{id}`, including the official www forms. Handle the versioned IDs and PDF suffix used by existing arXiv results. Preserve a requested version when preparing the upstream URL. Validate the paper portion separately from the route. Reuse modern arXiv ID validation where applicable. Cover additional alphaXiv-native forms only when verified as paper links. The current identity normalizer removes versions and expects a PDF suffix on PDF links, so it cannot decide eligibility by itself.

Reject lookalike hosts, userinfo, unexpected ports, unrelated paths, encoded separators and extra query data from this adapter. Other eligible providers can still fetch the original URL. Do not resolve redirects or issue a probe to classify a URL. Direct Fetch works without a prior Search. A URL from another provider can qualify, while a publisher PDF or DOI can remain ineligible regardless of provenance.

**Keep one record per normalized URL.** Send only the eligible paper URL and `fullText=true`. Map usable extracted text or Epochal Markdown to both `URLFetchCandidate.raw_content` and `content` so readable text avoids unnecessary rewriting. Judgment and safety still apply, with cleaning only for raw-only candidates. A missing-paper message is a failed retrieval. Never store it as content. Preserve fallback on a rejected body and the existing terminal behavior on LLM dependency failure. Keep the optional focus summary, cache and singleflight keys unchanged.

A ready body, an earlier eligible provider or a busy alphaXiv credential can prevent a new alphaXiv call. To prefer paper text on a cache miss, put `alphaxiv` first in `web_providers.fetch_order`. Normal coverage of other URLs is unchanged. Fetching a landing URL and fetching its PDF are still two separate cache keys.

### Configuration, privacy and documentation

**Ship disabled examples.** Add the following tables to their matching template sections, preserving all existing ordering. Credentials remain independently configurable per namespace. The alphaXiv tables may name the same environment variable. They use distinct local pools and may draw on the same remote allowance. Epochal shares one local pool between its enabled Web operations. No provider performs startup searches or balance checks.

The following excerpt shows only the switches and native settings. Add an ordered credentials array to each table in the template. Use these environment variable names in the sample without storing key values.

| Parent table | Credential member `api_url` | Environment name for `api_key_env` |
|---|---|---|
| `academic_providers.alphaxiv` | `https://api.alphaxiv.org/mcp/v1` | `ALPHAXIV_API_KEY` |
| `web_providers.alphaxiv` | `https://api.alphaxiv.org/mcp/v1` | `ALPHAXIV_API_KEY` |
| `web_providers.epochal` | `https://api.epochal.com` | `EPOCHAL_API_KEY` |

```toml
[academic_providers.alphaxiv]
enabled = false
# Required when enabled. A middle effort for a typical topical question.
extra_body.search.difficulty = 5
# Favor recent work without excluding older results.
# extra_body.search.prioritize = "recency"

[web_providers.alphaxiv]
enable_search = false
enable_fetch = false

[web_providers.epochal]
enable_search = false
enable_fetch = false
# Stay within the first pricing tier. More than ten can cost more.
# extra_body.search.num_results = 10
# Shorten snippets for a smaller context budget.
# extra_body.search.max_snippet_characters = 1000
# Cap returned text. A longer page may be truncated.
# extra_body.fetch.max_characters = 100000
```

**Document recommendations at the point of use.** Keep required values visible and optional examples commented. Only the enabled operation and explicitly supplied options affect an outbound call. None of these tuning suggestions become Python defaults. Label example values as starting points. Document the following guidance with source dates in the same implementation change.

| Operation | Starting point and tuning | Allowance and cost |
|---|---|---|
| alphaXiv Search | Use a single title or method name for lookup (up to 10 candidates). For discovery, provide precise keywords and a short English question. Try difficulty 3 for a focused request, 5 for general discovery or 8 for broader work. Higher effort can take more rounds and time. Use `prioritize` for recency, historical impact or popularity. Its omission keeps the upstream balance. Only supply inclusive `published_after` or `published_before` dates for hard cutoffs. | One tool call for keywords, two with both inputs, zero for question alone. Model-backed discovery uses assistant quota. The server also gates lookup and reading on the remaining allowance. No published per-call debit or difficulty-to-credit formula was found. Avoid promising a fixed daily count. |
| alphaXiv Fetch | A qualifying URL makes one full-text tool call if the scheduler selects it. Skip unsupported URLs locally. | Allowance exhaustion can block reading. No automatic model report or extra discovery call. Existing Fetch LLM work has its own costs. |
| Epochal Live Search | Omit `num_results` for the current 10, or set 1–20 explicitly. Use `max_snippet_characters` (1–10,000) to bound context. Omitting it lets the service size snippets. | USD 5 per 1,000 successful searches up to 10 results, plus USD 1 per 1,000 searches per additional result above 10. At 15 results the listed rate is USD 10 per 1,000. Shorter snippets save context without changing the unit price. |
| Epochal Live Fetch | Omit `max_characters` for the current 100,000, or choose 1–1,000,000. Explain truncation and upstream cached or stale copies. | USD 1 per 1,000 successful reads. A successful cached or stale copy is billable. A page error in a 200 response is unbilled. |

Epochal lists USD 10 monthly free credit for Basic and the monthly credit before Developer overages. Organization limits are plan-specific and shared across keys. The explicit environment value `keyless` enables limited free Live use per IP, capped at 10 results and 100,000 Fetch characters. Missing credentials must never opt users into keyless service. Explain the stored-copy and data-retention implications before sending sensitive URLs. Leave undocumented frequency limits unset. Retries, repeated entries, credential failover, provider fallback, optional DOI enrichment and Fetch LLM stages can increase usage independently.

Update `config.example.toml`, `README.md`, `docs/public-interface.md`, `docs/provider-rate-limits.md` and the unreleased changelog together. Show isolated Search examples, direct Fetch, how to prefer alphaXiv, and which flags or keys are required. Preserve prior migration recipes. Extend the existing registry, template, documentation and request tests. Verify that real configuration examples produce the documented arguments and that all four new operation rows have dated sources. Never pin a vendor's current price as a runtime constant.

**Keep diagnostics bounded.** Resolve secrets from the configured environment names at the existing boundary. Log operation, branch, status category, counts and duration. Keep credentials, prompts, raw RPC messages, fetched text and arbitrary error strings out of diagnostics. Reuse existing redaction and invocation context. This leaves less payload detail for debugging, so retain sanitized response fixtures for parser verification.

## 4. Component catalog

| Component | Purpose and responsibility | Interface | Dependencies | State owner | Data flow |
|---|---|---|---|---|---|
| Registries and config | Declare capabilities, validate active requirements and bind credentials | Existing registrations and operation policies | TOML, environment | Resolved config | Input validation |
| Search planner and pooled providers | Preserve keyword boundaries, bind eligible calls and isolate overrides | `SearchInputs`, `BoundSearch`, `PreparedOptions` | Registrations and credential pools | Per-call copies | Dispatch |
| alphaXiv academic adapter | Choose tools, settle branches and map records | `search` → paper hits | Private alphaXiv helper | Per invocation | Paper source |
| alphaXiv Web adapter | Recognize URLs and request full text | `supports_url`, `fetch` | Private alphaXiv helper | None across requests | Body source |
| Private alphaXiv helper | Frame and decode authenticated tool calls | Fixed tool arguments → validated text | `HttpExecutor` | Request ID | Protocol boundary |
| Epochal Web adapter | Read ranked metadata or Markdown | `search`, `fetch` | `HttpExecutor` | None across requests | Web and body source |
| Search orchestrator and paper finalizer | Retain plan order, deduplicate, enrich and admit landings | Existing typed batches → mixed results | Aggregator, OA resolver, store and writer | Existing runtime stores | Merge and output |
| Fetch scheduler and orchestrator | Filter eligible providers, select a ready pool and validate the body | Existing Fetch request → text | Pools, URL store and LLM stages | Existing URL state and singleflight | Selection and output |

## 5. Data flow

### 5.1 Startup and doctor

```text
CLI start or doctor → resolve the existing registries, TOML and credentials
    validate supplied option shapes and protected keys even when disabled
    if an active provider lacks a required setting or credential
        report the configuration path and stop activation
    if doctor
        preserve existing checks, with no new upstream probes
    else
        build the enabled pools and bind policies, search inputs and URL predicates
        on assembly failure unwind the existing runtime resources
```

### 5.2 Search from CLI or MCP

```text
CLI or MCP → daemon → parse_search_request → prepare_plan
    validate selectors and options for every entry before any paid work
    if invalid return the existing input error
    bind both joined terms and the normalized keyword tuple
    skip incompatible entries, return no_search_providers if the plan is empty
    run eligible provider entries concurrently in the existing orchestrator
        for alphaXiv reserve one academic pool member
            start lookup with the joined terms
            if question is present also start discovery with the tuple, question and discovery options
            classify a documented no-match as a completed empty branch
            on timeout or protocol failure keep any successful sibling
            if all attempted branches failed use normal member failover
            on cancellation cancel and join remaining branches, propagate cancellation
            return mapped paper hits in fixed branch order
        for Epochal reserve a Web pool member
            send one Live Search with the bound query and merged native options
            map ranked results or surface a provider failure through the pool
    if all providers failed return all_providers_failed without a result file
    reduce successful batches in plan order and admit Web hits
    aggregate papers, retain direct PDFs and perform configured DOI enrichment
    if enrichment fails keep the discovered record
    admit paper landing URLs using the abstract or title and write mixed results
    CLI returns the result path, MCP returns the existing JSONL text
```

### 5.3 Fetch from CLI or MCP

```text
CLI or MCP → daemon → FetchOrchestrator.url_fetch
    normalize URL and focus, validate options for enabled Fetch providers
    if invalid return the existing input error before cache access
    join identical work and serialize by normalized URL
    reuse stored content or unavailable state, judge any stored candidate
    if provider work is needed
        FetchScheduler applies URL predicates before reservations
        if no eligible providers raise no_url_fetch_providers
        while eligible providers remain
            select a ready pool by existing order and capacity rules
            alphaXiv sends the paper URL and fullText=true
            Epochal sends the URL and explicit native Fetch settings
            on timeout, missing content or page failure use normal pool and provider fallback
            if cheap checks or judgment reject the candidate try the next provider
            if a required LLM stage itself fails propagate llm_stage_failed
            on acceptance stop selecting providers
        on exhaustion preserve existing semantic versus execution failure handling
    clean raw-only content when needed and check safety before marking it ready
    return the existing unavailable message when rejected by safety
    return readable content or the requested focus summary
```

## 6. Interfaces and contracts

### Public usage

With the relevant operations enabled, the following commands use only existing flags. An alias selects a logical invocation. Fetch options never select a provider.

```bash
asg search --keywords DDPM --providers '{"academic:alphaxiv":[{}]}'
asg search --keywords RAG 'open-domain QA' --question 'Which RAG methods improve open-domain QA?' --providers '{"academic:alphaxiv":[{"extra_body":{"difficulty":5}}]}'
asg search --question 'Which datasets cover battery recycling?' --providers '{"web:epochal":[{"extra_body":{"num_results":10}}]}'
asg fetch https://arxiv.org/abs/1706.03762
```

### Internal boundaries

The second example produces one `lookup_paper` with `query="RAG open-domain QA"` and one `discover_papers` with `keywords=["RAG","open-domain QA"]`, the supplied question and difficulty 5. Neither the question nor discovery controls reach lookup. A bare `alphaxiv` search selects only the enabled academic registration because the Web registration is Fetch-only. Existing `web` and `paper` result schemas and the URL-based cache remain unchanged.

### Source record

Checked 2026-12-19. Recheck links, option ranges, published prices and actual tool responses before releasing the integrations.

- [alphaXiv MCP tools, inputs, quota and transport](https://www.alphaxiv.org/docs/mcp) and [arXiv identifier format](https://info.arxiv.org/help/arxiv_identifier.html)
- [Epochal Live Search](https://docs.epochal.com/docs/search) and [Live Fetch](https://docs.epochal.com/docs/fetch)
- [Epochal pricing](https://docs.epochal.com/docs/get-started/pricing), [organization rate limits](https://docs.epochal.com/docs/get-started/rate-limits) and [keyless access](https://docs.epochal.com/docs/get-started/keyless)
