# Architecture: Response decoding, OA enrichment, distribution, and Bright Data migration

- Date: 2026-12-14
- Base: 0474d8907898eac3ae765a790ee1cac22478927e (v7.1.0, includes DeepSeek PR #141)
- Worktree: design-performance-distribution-20261213
- Status: Approved design, pending implementation
- Issues: [#96](https://github.com/Dingxingdi/agent-search-gateway/issues/96), [#51](https://github.com/Dingxingdi/agent-search-gateway/issues/51), [#41](https://github.com/Dingxingdi/agent-search-gateway/issues/41)
- Companion specs: ../error-handlings/20261214-performance-distribution.md and ../testings/20261214-performance-distribution.md.

## 1. Scope & Assumptions

### In Scope

- #96: centralize standard HTTP JSON/XML body decoding in HttpExecutor, share the decoded representation between response inspectors, diagnostics, and the normal adapter path, including the newly merged DeepSeek Search and Fetch. Preserve observable behavior; this is a performance refactoring, not a redesign of provider business logic.
- #51: reduce redundant OA lookups after paper aggregation with a shared, daemon-lifetime bounded LRU, concurrent resolution of different eligible DOIs, and single-flight coalescing of equal normalized DOIs. Skip only records whose existing fields make resolution a no-op.
- #41: add PyPI Trusted Publishing to the existing tagged release workflow and document end-user PyPI, direct Git, checkout, and optional MCP installation, exact-version configuration template acquisition, upgrades and uninstall.
- Bright Data: update the example API origin to https://ub.api.brightdata.com and document manual migration of existing configurations; verify Search and Fetch against the new origin.
- One worktree, one design/implementation plan and one PR; logically separated commits for review and regression isolation.

### Todo / Out of Scope

No new runtime dependency, public command, configuration key, persistent cache, URLStore schema, new OA resolver, provider API feature, SDK integration, rate-pool redesign, generic scheduler rewrite, automatic user-config migration, release-version automation, or historical PyPI backfill. Do not redesign nested model-output parsing, special wire protocols, result mapping, or the security body-preview scanner as part of #96. No actual production release is authorized by approval of this design.

### Assumptions

- The maintainer explicitly replaced #51's original TTL requirement with daemon lifetime plus capacity eviction. Positive and negative cached results may therefore become stale until eviction/restart; the implementation/PR must explicitly reconcile this changed acceptance criterion rather than claim TTL support.
- The selected OA policy is C (all distinct eligible DOIs may run concurrently using current credential/rate/capacity machinery); no new OA-specific fixed semaphore or rate policy.
- The current Runtime uses max_connections=None and optional per-credential max_concurrency. Existing daily rate limits do not imply a connection/concurrency bound. See the concurrency decision below.
- The PyPI publisher and GitHub environment must be configured by the authorized maintainer before the first real publication. The design does not assume that the package name is reserved or that OIDC has already been validated.
- Bright Data's current SERP and Web Unlocker references use the same new POST origin/path. Keep the existing protocol until targeted live validation demonstrates a necessary difference; no claim of live compatibility is made in this phase.
- Baseline source and issue contracts govern behavior, including provider-specific diagnostics, DeepSeek privacy restrictions, and existing release/prerelease version mapping.

## 2. Architecture Summary

The existing daemon, CLI/MCP interfaces, Runtime assembly, orchestrators, credential pools, provider adapters, aggregation and output contracts remain in place. HttpExecutor owns one request-attempt-local decoded body and exposes its result through an internal read-only response context used by inspectors/diagnostics and by its normal request methods. A single CachedOAResolver wraps the already shared PooledOAResolver at Runtime assembly; both paper-producing orchestrators reach it through the existing aggregate -> enrich -> admit path. Release automation adds an isolated OIDC PyPI publication path using the same checked and attested wheel/sdist as GitHub Release. Bright Data origin migration is a configuration/documentation change, independent of the generic transport refactoring.

## 3. Design Decisions

### Runtime Model / HTTP Response Boundary

#### HttpExecutor owns standard decoding and per-attempt state (#96)

- Description: Create an internal ResponseContext[T] (name may follow local conventions) per received HTTP response/physical attempt. It contains only the metadata needed by existing callbacks and an executor-owned lazy decode slot: not attempted, successfully decoded (including JSON null), or failed with the original decoder exception. Accessing its payload obtains the shared decoded representation; the first demand invokes the selected standard decoder, subsequent demands reuse the value or failure. The normal request method obtains that same value. No standard inspector/diagnostic may call response.json(), json.loads on the same wire body, or ET.fromstring itself. The executor retains the raw HTTPX response internally. Return the context from the successful response boundary so decoding state is not lost between _request_response and request_json/request_xml.
- Rationale: The current implementation executes inspectors/diagnostics against raw httpx.Response before standard request_json calls response.json(); arXiv and DBLP decode XML in diagnostics and again after request_text. Merely skipping diagnostics or adding a provider-owned memoizer would leave the duplicated responsibility in place.
- Trade-offs: Many internal callback signatures and test fakes must migrate together; shared mutable JSON/XML data must be treated as read-only by diagnostic/inspection code. There is a small context/slot allocation. Keep the slot local and release it with its attempt; no global or cross-request decoded-response cache.
- Rejected alternatives: Monkey-patching or subclassing httpx.Response, raw-response extensions as an implicit global convention, parsing in each provider, eagerly parsing every error or text response, changing diagnostic requirements based on DEBUG, or caching by URL/body hash.

#### Preserve the existing HTTP decision order

- Description: Keep request building, rate permit/credential acquisition, transport/body bounds and cleanup, response metadata, header/body inspector execution, best-effort diagnostics, HTTP retry/status decision, and final adapter processing in their current relative order. For ordinary JSON, the inspector/diagnostic may be first consumer of the executor's lazy slot; normal success consumption is after HTTP acceptance. Failed decode is recorded as data in the slot, not a newly raised HTTP failure before the original control point. Standard request_json continues the existing ValueError -> ProtocolFailure conversion and handling of other exceptions at the existing boundary. A status error or inspector failure retains precedence even if optional diagnostic decoding fails. A new attempt has a new context and diagnostics; never reuse a previous attempt's payload or exceptions.
- Rationale: #96 explicitly requires unchanged malformed-body, retry, HTTP 200 business error, 404/no-match and debug-off behavior. This also avoids unneeded decoding on paths such as Unpaywall 404 or unread non-success bounded responses.
- Trade-offs: Decode cannot simply be moved unconditionally before status handling. The existing status/inspector/diagnostic distinctions and exception mapping must be represented explicitly in the internal design.
- Rejected alternatives: A catch-all decoder failure before HTTP status, retrying malformed bodies that were not previously HTTP-retryable, disabling diagnostic extraction for non-2xx or when DEBUG is off.

#### Separate standard JSON, XML, text and genuinely custom codecs

- Description: Standard JSON uses the same HTTPX JSON decoder/encoding and options as the current response.json() path. XML uses ET.fromstring(response.text) once via an internal request_xml method returning the parsed Element; do not silently switch text/bytes decoding or parser security behavior. arXiv and DBLP retain their provider-specific envelope checks and exact ProtocolFailure text, cause type and diagnostic classification. Their diagnostics consume the shared root or parse failure, and their normal paths validate/map the same root; final XML parse-failure mapping remains adapter-side after status acceptance, with the old text-diagnostic defaults/overlays preserved. Plain request_text retains its text semantics and does not decode JSON or XML. Retain the existing raw-response custom decoder extension for Decodo Fetch and You.com MCP: invoke the custom decoder once at its established post-status success boundary, preserve diagnostic deferral and bounded-response behavior, and do not invoke the default JSON parser on these custom wire formats. Custom decoder rules are supplied by the adapter; execution and lifetime remain in HttpExecutor.
- Rationale: Response syntax/transport decoding and provider-specific envelope validation are different responsibilities. XML is currently a special use of request_text, while the custom fetch/MCP paths have materially different parsing, error and security contracts.
- Trade-offs: Internal requester protocols need a small XML capability and compatible callback typing. Special codecs remain necessary and are not a reason to expose raw-response parsing to standard callbacks.
- Rejected alternatives: One parser selected from untrusted Content-Type, forcing all responses into JSON, treating XML envelope errors as transport failures, removing Decodo's special integer/depth behavior, or replacing You.com MCP JSON/SSE framing with default JSON.

### Provider Integration

#### Migrate all affected internal HTTP callbacks, not selected examples

- Description: Update HttpExecutor callback types plus Web common helpers (JsonRequester, TextRequester, HttpRequester, JSON search/fetch diagnostics), AcademicHttpExecutor/common helpers, LLM common diagnostics and every built-in adapter with matching inspectors/diagnostics. Inventory at the v7.1.0 base: Web AnySearch, Apify, Baidu Qianfan, Brave, Bright Data, ContextDev, Decodo Search, DeepSeek, Doubao, Exa, Firecrawl, Keenable, LangSearch, Linkup, Nimble, OpenWebSearch, Parallel, ScrapeDo, ScraperAPI, ScrapingAnt, ScrapingDog, ScrapeGraphAI, SerpApi, Tavily, TinyFish, Valyu, You.com REST, Yuanbao, ZenRows Search, Zhihu (including adapters delegating to shared helpers); academic arXiv, DBLP, CORE, Crossref, OpenAlex, Semantic Scholar, Valyu, Unpaywall; LLM OpenAI-compatible Chat, OpenAI Responses, Anthropic Messages and Gemini Interactions through their common/native helpers. Check all registered providers and both capabilities, not just direct response.json() matches. Body-reading inspectors in Baidu Qianfan, Doubao, Keenable, OpenWebSearch and You.com REST must use the same decoded payload as diagnostics/business mapping; Bright Data header inspection retains case-insensitive/multi-value header semantics. Adapt header-only, text-only and special-codec paths only where the internal callback contract actually requires it. Jina Reader text, Antigravity subprocess output and independent nested payload/model-output JSON parsing are not duplicate standard HTTP body decoding.
- Rationale: Duplicate decoding is a cross-adapter boundary problem. In particular, some inspectors also decode JSON, so replacing only diagnostics would leave three-way duplication.
- Trade-offs: Broad migration and test-fake updates; preserve provider-specific data validation, mapping, acceptance, request formats and logging, without combining all provider parsers into one generic business mapper.
- Rejected alternatives: Fix only providers listed in #96; transparent monkey-patching to avoid changing callbacks; changing candidate parsing/validation rules for unrelated performance gains.

#### DeepSeek is included in the new baseline

- Description: Migrate providers/web/deepseek.py _http_status_diagnostics, _search_response_diagnostics and _fetch_response_diagnostics to the common response context. For both /v1/tools/search and /v1/tools/fetch, share standard JSON body decode across diagnostics and normal mapping; preserve the native non-2xx diagnostic allowlist and HTTP-200 error envelope. Keep query validation, URL length/userinfo checks, summary/snippet precedence, optional natural raw_content, Markdown content validation, per-record UTF-8 rejection, endpoint paths, configuration, and preview_bodies=False. Do not change Search's default no-active-body behavior or Fetch's returned body contract.
- Rationale: DeepSeek PR #141 added the same duplication through its own JSON callbacks and common fetch helper. It is not an exceptional codec.
- Trade-offs: Additional tests are necessary for HTTP status failures and privacy even though no DeepSeek behavior change is intended.
- Rejected alternatives: Exclude the new provider, use raw body logging to diagnose it, change its request parameters, or introduce any alternative DeepSeek backend.

#### Bright Data origin migration

- Description: Change only the example credential origin in config.example.toml from https://api.brightdata.com to https://ub.api.brightdata.com and update its documentation/config-contract assertions. Preserve BrightDataAdapter construction from configured api_url, POST /request, existing SERP zone and raw Google JSON request, Web Unlocker raw Markdown request, Bearer authentication, upstream-header handling, retry policy and rate settings. Do not hardcode an origin in the adapter or rewrite existing user configurations. Document editing only the existing credential's api_url and restarting the foreground daemon. Validate both operations on the new origin; if a request/response protocol difference is observed, document evidence and review before extending this migration.
- Rationale: The adapter already consumes a configurable origin; the new official references show both endpoints on ub.api.brightdata.com.
- Trade-offs: Existing installations need an explicit config edit; retaining custom origins is intentional. A live test may be limited by credentials, zone or balance.
- Rejected alternatives: Automatic config-file rewrite, redirect fallback to the old domain, changing request body format without evidence, modifying other providers.

### State Management / Storage

#### One daemon-lifetime resolver cache (#51)

- Description: Add a CachedOAResolver implementing the existing OAResolver protocol, wrapping PooledOAResolver once during Runtime._build_oa_resolver or immediately after construction. The same instance is injected into PaperSearchOrchestrator and SearchOrchestrator; disabled resolver remains None. Cache key is canonical DOI using existing normalize_doi; keep resolver identity isolated by instance. An OrderedDict LRU stores only frozen OAResolution values or None returned by a successful no-match resolution. Explicit membership distinguishes a negative cache hit from a miss; move a hit/write to MRU, evict LRU when capacity exceeds 10,000 entries. No TTL, no disk, no new user config; capacity is an internal default and injectable in tests. Cache is not a PaperRecord cache and never stores exceptions, HTTP response objects, raw bodies or credential values. A valid is_open_access=False OAResolution is a successful resolution, while an Unpaywall 404 maps to None. Normalize/validate input without changing invalid DOI failures. Only successful logical results from the pooled resolver may enter the LRU; 429, timeout, transport, auth, malformed envelope and other raised failures never become cross-request negative entries.
- Rationale: Both existing paper finalization paths already share the same resolver. Wrapping outside the credential pool avoids cache fragmentation by credential and avoids acquiring quota/transport on hits. Cache lifetime matches the existing daemon-local state model.
- Trade-offs: Memory grows up to the fixed entry capacity; DOI resolution can be stale for a long-running daemon. The agreed lifetime policy deliberately replaces #51's TTL/freshness requirement. Restart or eviction is the refresh mechanism; no claim of bounded freshness.
- Rejected alternatives: Per-enrichment-only or per-credential caches, Redis/SQLite, TTL timestamps, unbounded cache, caching transient failures, storing entire paper records.

#### Conservative enrichment skip and unchanged merge

- Description: In academic/enrichment.py, mark a record eligible only when it has a normalized DOI and at least one of pdf_url, is_open_access, oa_status, or license is missing under the same truthiness/null rules used by _apply_resolution. A non-None PDF URL, non-None boolean is_open_access (True or False), nonempty OA status, and nonempty license together mean resolution cannot change any field; skip that record. Do not infer completeness from a PDF URL alone or invent provenance from the record's sources list. If records share a DOI, only incomplete records need lookup; apply the result independently to each eligible record. Preserve _apply_resolution's existing first/nonmissing-field precedence and never overwrite existing fields; landing URL, identifiers, ordering, admission, and output schema are unchanged.
- Rationale: This is the approved conservative policy A and is exactly equivalent to a no-op under the current fill-only enrichment contract. The current aggregate model does not provide per-field authority/provenance.
- Trade-offs: Records with only a PDF URL or missing license can still cause lookups on the first cache miss. Complete fields are not a claim of externally verified OA accuracy.
- Rejected alternatives: Skip all PDF-bearing papers, infer OA status from DOI/arXiv prefix, overwrite metadata, add field-provenance schema or URL verification requests.

### Concurrency / Scheduling

#### Coalesce same DOI; concurrently resolve different DOIs

- Description: Deduplicate eligible canonical DOIs per enrichment call, preserving first-occurrence order. Schedule one coroutine per distinct DOI concurrently and collect independent outcomes before mapping records in their original order. Reuse concurrency.SingleflightGroup for cross-request coalescing in CachedOAResolver, with an LRU recheck inside the leader factory. The group leader calls the pooled resolver once; followers share its result or ordinary failure. Write positive/no-match values before releasing the single-flight result; remove in-flight entries on all terminal paths. Use the existing per-DOI/request best-effort exception containment, retaining the original record on ordinary failure. Own and join all child coroutines within the search; do not leave detached network tasks. Cancellation of a caller propagates and joins its children; a follower cancellation must not cancel the leader or other followers. Existing SingleflightGroup cancels the shared future if its leader is cancelled: ensure a still-live unrelated OA follower does not become a cancelled search (rejoin a replacement lookup after cleanup, or isolate that cancelled shared lookup as a noncached failed DOI); prefer reuse without changing Fetch single-flight behavior. Preserve the existing cancellation contract for the cancelling request. Detailed cancellation branches are locked in the error-handling companion spec.
- Rationale: Remove serial network latency, share equal DOI work across simultaneous direct/LLM/Agent searches, and reuse the already available primitive without a second scheduler.
- Trade-offs: First-time searches may send many distinct DOIs concurrently. Runtime currently creates HTTPX clients with max_connections=None; a credential without max_concurrency has no capacity gate. The configured 100000/86400 sliding window is a request-count limit, not an in-flight connection bound. This is the explicitly selected C policy: no added OA-specific cap, and existing optional max_concurrency/rate_limits/min_interval_seconds remain the controls. Distinct misses may consume resources proportional to the result set; cache capacity bounds completed values, not simultaneous requests. Single-flight changes which caller owns the shared provider attempt.
- Rejected alternatives: Retain serial resolution, add a hardcoded 10-DOI semaphore, construct a new rate limiter, launch untracked tasks, use a global lock around network awaits, change generic credential-pool semantics.

### Security / Observability

#### Keep payloads and exceptions out of diagnostic output

- Description: Treat response context and cached decoded values as internal, non-serializable implementation data. Do not include their repr, raw headers, decoded payload, exception text or full body in diagnostic fields/logs. Existing best_effort_diagnostics, safe_diagnostic_fields, bounded text, URL/credential redaction, candidate counts and preview_bodies options remain authoritative. The bounded DEBUG body-preview/redaction scanner remains an independent security projection over raw bytes; it is not a second complete standard JSON/XML payload decode and must not be replaced with dumping the shared object. HTTP status, provider failure and WARNING retry diagnostics remain available with DEBUG off. Inspectors/diagnostics must not mutate shared decoded structures; audit any provider parser they reuse. Preserve actual HTTP attempt logs and classifications; cache hit/leader/follower observability, if added, contains only safe resolver/stage/outcome fields or counts, never raw DOI or metadata.
- Rationale: Reducing parse CPU is not a reason to widen logging, skip required failure diagnostics or weaken safe handling of private content (particularly DeepSeek and You.com MCP).
- Trade-offs: Raw-body redaction/projection and independent business-envelope validation may still consume time; #96 promises one equivalent wire-format decode per response, not that all downstream transformations run once or that end-to-end latency halves.
- Rejected alternatives: Logging cached payloads, using DEBUG as a correctness gate, comparing raw secret-bearing URLs in benchmarks, passing decoded objects to the logger.

### Distribution / Release Engineering

#### Preserve checked artifacts and add isolated Trusted Publishing (#41)

- Description: Reuse .github/workflows/release.yml's tag trigger, version verification (SemVer -> PEP 440), locked checks, uv build, immutable distribution artifact, provenance job and GitHub Release job. Add a separate ubuntu-latest PyPI publish job depending on successful build and provenance; download the same wheel/sdist without rebuilding or installing them. Use official pypa/gh-action-pypi-publish pinned to a reviewed full commit SHA, environment name pypi, job-local id-token: write, no username/password/token or repository code execution in the privileged job. Keep top-level permissions empty and existing GitHub Release contents: write/provenance scopes separate. Preserve action pinning and existing concurrency group by release tag. Keep both tag pushes and workflow_dispatch, requiring manual publication from protected main and an exact existing allowed release tag. Checkout the full refs/tags/<tag> ref rather than an ambiguous branch name; verify HEAD is the tag's commit and existing version declarations match before building. Protect release tags/maintainer workflow changes via repository rules; environment allows release tag pattern and main for manual retries. No PyPI uploads from PR, branch push, CI or Pages jobs. Do not enable publish before the maintainer's Trusted Publisher configuration is ready.
- Rationale: Existing release pipeline already has the necessary build/verification boundary; Trusted Publishing uses scoped short-lived OIDC credentials, not long-lived tokens.
- Trade-offs: First live publication depends on PyPI project ownership/name availability, OIDC/environment permissions and network availability; local unit tests cannot certify that identity exchange.
- Rejected alternatives: Long-lived PyPI token, publishing from arbitrary branches/PRs, installing the project or running untrusted build scripts in an OIDC-enabled publish job, separate independent PyPI rebuild, automatic publication of old tags.

#### Immutable versions and manual retry

- Description: Before publication, verify exact package version and filenames/hashes of the built wheel and sdist against any existing release files from PyPI's version-specific JSON API. Absent version/files are eligible; already-present files with matching SHA-256 may be treated as completed, and only missing files are uploaded. A mismatching digest, unexpected release file set, malformed index response or unverifiable lookup fails closed rather than silently accepting different bytes. Put compatibility verification in the read-only build/validation boundary before either destination can replace assets; the PyPI job checks the current state again before upload and verifies complete expected files after upload. Keep skip-existing disabled for production, and do not move/reuse version tags or delete PyPI files. Retry the failed job with the original verified artifacts where available; manual dispatch rebuilds and must pass the same immutable-file check. If original bytes cannot be reproduced/recovered, use a new version rather than overwrite a published one. Reuse existing GitHub Release create/update behavior only for compatible distributions. The verification logic uses standard-library hashing/JSON and checked-in tests or small fixed workflow code, never dynamically executes uploaded files.
- Rationale: The existing manual workflow can retry after partial release failure, but PyPI filenames/versions are immutable. Blind skip-existing can falsely report a successful release of different artifacts.
- Trade-offs: PyPI metadata availability becomes a fail-closed release precondition; same-version builds are not assumed byte-reproducible, and artifact retention may restrict retry. Cross-destination publication is not atomic; a partial release is recoverable only with compatible artifacts or a new version.
- Rejected alternatives: Blind skip-existing, clobber already published distribution bytes, force-move tags, treat a version number alone as proof of identical contents, hide partial publication failures.

#### End-user installation and version-matched template

- Description: In README and maintained docs site, present PyPI (once published) as the recommended uv tool installation; include latest stable, pinned PEP 440 version, optional '[mcp]' extra, direct Git installation pinned to a repository release tag, and existing checkout installation. Test commands in isolated UV_TOOL_DIR/UV_TOOL_BIN_DIR, including both CLI aliases and optional MCP entry point. Document uv tool upgrade/reinstall/version selection/uninstall according to source and explicit version constraints; stop the foreground daemon before upgrading/uninstalling and restart it afterwards when needed. Preserve existing user's config and result paths; explain daemon-local state is cleared by restart. Keep locked developer/CI instructions separate. Template policy A: obtain config.example.toml from the exact installed release tag at the official GitHub repository (e.g. raw.githubusercontent.com/Dingxingdi/agent-search-gateway/vX.Y.Z/config.example.toml), mapping prerelease version to its real Git tag. Create the usual config path only if absent, never overwrite existing config; no packaged template or new init command. Include the existing GitHub Release wheel/sdist alternative and document publisher setup and verification in RELEASING.md and repository-settings.md. Do not claim PyPI installation is live until a real publication is verified; document the Git path as usable independently.
- Rationale: Complete the distribution path without introducing runtime/config changes or a dependency on a source checkout.
- Trade-offs: Template acquisition requires access to GitHub for a new config, and a tool environment resolves package dependencies independently of the repo uv.lock. Users must choose a compatible version and preserve local configuration.
- Rejected alternatives: Package resources for config templates, new asg init command, modifying local config on upgrade, replacing uv sync --locked in CI, claiming reproducible dependency resolution from installed packages.

## 4. Component Catalog

| Component | Purpose | Key responsibilities | Internal/public interface | Dependencies | State owner | Data-flow role |
|---|---|---|---|---|---|---|
| HttpExecutor + internal ResponseContext | Single HTTP/codec boundary | Transport, rate/retry decisions, one selected body decode, safe diagnostics | request_json -> object; request_xml -> Element; request_text -> str; response context callbacks (internal) | HTTPX, stdlib XML, current retry/rate/diagnostic helpers | One decode slot per received attempt | Boundary / transformer |
| Web / Academic / LLM provider adapters | Native provider protocol | Construct requests; inspect/classify shared payload; validate/map native fields | Existing provider protocols; internal response callbacks | Requester protocols, native validators | Existing adapter-local config only | Source / mapper |
| Special response decoders | Nonstandard wire formats | Decodo Fetch and You.com MCP custom parsing | Existing internal raw-response decoder hook | Existing protocol helpers | Per attempt | Transformer |
| CachedOAResolver | Shared OA result reuse | Canonical DOI, LRU, single-flight, success/no-match admission | OAResolver.resolve(doi) -> OAResolution or None (internal) | OrderedDict, normalize_doi, SingleflightGroup, PooledOAResolver | One completed LRU + in-flight group per Runtime | Cache / coordinator |
| enrich_paper_records + finalize_paper_hits | Common paper enrichment | Eligibility, concurrent unique-DOI resolution, failure isolation, deterministic fill | Existing internal functions | PaperAggregator, OAResolver, URLStore | Only per-call outcomes | Coordinator |
| Runtime / CredentialPool / RateGate | Assemble and schedule existing providers | Shared resolver injection, credential limits, existing lifecycle | Existing internal runtime contracts | Existing registry, capacity and HTTP resources | Daemon-scoped | Coordinator |
| BrightDataAdapter / example config | Existing native Search/Fetch | Use configured new origin with unchanged request protocol | Existing Web provider protocols / TOML api_url | HttpExecutor, user credentials and zones | No new state | Source |
| Release build / provenance jobs | Verify and build one artifact set | Tag/version validation, locked gates, distribution/hash verification, attestations | Workflow artifacts / version metadata | uv, existing CI and actions | Per release run | Validator / producer |
| GitHub Release / PyPI publish jobs | Publish checked artifacts | Destination-scoped permissions and immutable file compatibility | Existing GitHub Release plus PyPI Trusted Publisher | Build/provenance, pinned actions, PyPI environment | External release records | Sink |
| Installation / maintainer docs | End-user and operator instructions | Source selection, extras, version-matched template, upgrade/remove | Documentation only | Published packages and Git tags | None | Guidance |

## 5. Data Flow

### 5.1 Gateway startup and shutdown

```text
Runtime.build(config):
    build existing HTTP clients, adapters, credential pools and gates
    if configured OA resolver:
        pooled = existing PooledOAResolver(credential_pool)
        resolver = CachedOAResolver(pooled, capacity=10000)
    else:
        resolver = None
    inject same resolver into SearchOrchestrator and PaperSearchOrchestrator
    return Runtime with unchanged other components
    on startup failure/cancellation: use existing resource cleanup

daemon shutdown:
    stop/cancel and join request-owned work via existing lifecycle
    close existing HTTP clients
    release Runtime, resolver LRU and in-flight references
    next Runtime starts empty; no persistence or restore
```

### 5.2 HTTP-backed Keyword Search, Fetch, Academic Search, OA and LLM calls

```text
orchestrator -> existing provider/credential selection -> adapter.request_*(...)
HttpExecutor for each existing HTTP attempt:
    acquire existing rate permit and send request
    on transport/cancellation/size/read failure:
        existing cleanup, log, exception and retry decision; do not decode incomplete body
    context = new ResponseContext(response, selected codec)
    inspector(context) if previously eligible
        may access shared JSON payload; classify existing provider failures
    diagnostics(context) at existing normal/deferred point
        metadata or shared payload; decode error handled under existing best-effort rules
        sanitize and merge fields exactly as before
    if inspector failure: existing retry/terminal decision
    else if retryable status: existing backoff/Retry-After with this attempt's safe fields
    else if unacceptable status: existing HttpStatusFailure
    else: return accepted context

request_json / request_xml / request_text:
    normal path reads context.payload (reuse value/error; no second decode)
    special custom decoder executes once at its existing accepted-success point
    preserve exact decode/protocol exception mapping and log ownership
adapter:
    existing native validation and business error rules
    map to existing KeywordSearchHit / URLFetchCandidate / PaperSearchHit /
        OAResolution / LLM output as appropriate
    preserve normal candidate rejection and caller fallback
orchestrator:
    unchanged aggregation, ranking, URLStore/Fetch stages and output
```

A retry always creates a fresh context even if a test transport returns the same response instance. For XML, provider envelope validation and adapter-specific protocol errors still occur at their original logical positions; for bounded/custom responses, never consume an unaccepted/unread body to satisfy a new decoder.

### 5.3 Paper Search and paper-producing LLM / Agent Search

```text
PaperSearchOrchestrator or SearchOrchestrator:
    collect existing academic/generated hits
    finalize_paper_hits:
        records = PaperAggregator.aggregate(hits)
        if resolver is None: enriched = records copy
        else:
            eligible = records with DOI and missing at least one enrichable field
            unique_keys = stable unique normalized DOIs from eligible records
            concurrently resolve all unique_keys:
                CachedOAResolver.resolve(key):
                    if key in LRU: return value (including None), mark MRU
                    join existing SingleflightGroup(key)
                    leader:
                        recheck LRU after acquiring leadership
                        value = await PooledOAResolver.resolve(key)
                            -> existing credential/rate/capacity/HTTP machinery
                        if successful OAResolution or None:
                            insert value, evict oldest if necessary
                        return shared value
                    ordinary failure: propagate to enrichment, never cache
                    own cancellation: propagate, cleanup; followers do not cancel leader
                per DOI ordinary failure: record no enrichment for this call only
                cancelling search: cancel/join its outstanding work, re-raise
            enriched = original records mapped in original order
                eligible + resolution: existing _apply_resolution fills missing fields
                otherwise: original record
        admit existing landing URLs using existing title/abstract rules
        write same paper output contract
```

### 5.4 Tag-triggered or manual release

```text
release workflow:
    accept supported version tag push, or workflow_dispatch from main for existing tag
    read-only build job:
        checkout exact tag; verify tag/commit and declared version
        locked checks, dependency audit, documentation build, tests
        uv build -> one wheel + one sdist
        compare any existing PyPI release filenames/digests
        if incompatible or unverifiable: fail without publication
        upload verified distributions
    provenance job:
        download same artifact, attest
        if failure: no destination publication
    GitHub Release job: existing scoped create/update of compatible artifacts
    PyPI publish job (environment pypi, OIDC, only pinned actions/fixed verification):
        download same distributions, recheck existing PyPI files
        if mismatch or lookup failure: fail loudly
        if missing files: publish only missing bytes via Trusted Publishing
        if all exact files present: no duplicate upload
        verify exact expected release files; fail if incomplete
    if either destination fails: workflow reports failure; document partial state
    retry failed job using retained artifact; manual rerun must revalidate same version
```

### 5.5 Install, configure, upgrade and Bright Data migration

```text
user:
    choose verified PyPI release, tagged Git URL, GitHub distribution or checkout
    uv tool install <requirement, optionally mcp extra>
    if install fails: uv reports failure, no daemon/config auto-repair
    verify installed version and entry points
    if config absent: obtain template from matching official tag, create once
    set existing provider options/environment references
    for existing Bright Data config using old origin:
        edit only desired api_url; keep key/zone/limits and custom origins
    doctor -> start foreground daemon -> status (existing semantics)
    for upgrade/uninstall: stop daemon, use documented uv command
    preserve local config; re-run doctor/start as appropriate
```

## 6. Interfaces & Contracts

### Internal HTTP contract (conceptual, names may follow repository conventions)

```python
# Read-only consumer view; decoding is owned by HttpExecutor.
class ResponseContext[T]:
    status_code: int
    is_success: bool
    headers: HeaderView              # same existing case/multi-value semantics
    body_empty: bool                 # for available buffered body only

    @property
    def payload(self) -> T:
        ...  # lazy decode slot; returns same object or raises original decode error

ResponseDiagnosticExtractor = Callable[[ResponseContext[...]], Mapping[str, object]]
ResponseInspector = Callable[[ResponseContext[...]], ProviderResponseFailure | None]
# Custom ResponseDecoder retains the existing raw-response hook only for special codecs.
# Implementation syntax must remain compatible with Python >=3.11.
```

A decoded JSON null is a successful value, not an empty slot. The default codec is selected by the internal request method, not inferred from Content-Type. Error/unsupported/unread cases retain the existing eligibility and exception semantics. Context is not public, persistent, printable or a transport response replacement; it must not be serialized/logged. Do not expose a standard raw JSON/XML decode API to ordinary diagnostics. Diagnostic consumers may inspect/validate, not mutate payload.

### Internal OA contract

```python
# Existing OAResolver protocol is unchanged.
name: str
async def resolve(doi: str) -> OAResolution | None: ...
```

Only a returned valid resolution or definitive no-match is cached; exceptions are not. One normalized key, one cached result per resolver instance, 10,000 completed entries maximum. The existing immutable PaperRecord and OAResolution definitions, field precedence and public JSONL formats are not changed.

### Public compatibility / release contract

- No CLI/MCP signatures, flags, exit codes, protocol messages, TOML schema, native provider request contracts, result schema, retry classifications, or safe response diagnostic field contract change for #96. Timing/resource usage may improve. #51 intentionally changes OA network work and freshness until eviction/restart, while preserving deterministic record mapping.
- Both CLI names, optional MCP entry point and existing Python >=3.11 / Unix-like support remain unchanged. PyPI distribution name is agent-search-gateway; package/tag versions follow the existing mapping, including rc/pre tags. Package publishing is conditional on the configured Trusted Publisher, not a token.
- Bright Data example uses the new configured origin. Existing user files and arbitrary custom origins are not modified by installation or runtime.
- Required acceptance gates: all repository checks, decode-call regression counts and representative before/after measurements, OA cache/concurrency/ordering/cancellation tests, release/installation contract tests and isolated install checks, targeted DeepSeek/Bright Data Search and Fetch live validation. Record unavailable external prerequisites explicitly rather than treating them as passes. Error details and test cases are specified separately.

## References

- Source base: v7.1.0, 0474d89; providers/http.py, providers/diagnostics.py, providers/web/common.py, providers/academic/common.py, providers/web/deepseek.py, providers/academic/arxiv.py, providers/academic/dblp.py, academic/enrichment.py, orchestrators/paper.py, orchestrators/search.py, runtime.py, concurrency.py and providers/pooled.py.
- Existing release contract: .github/workflows/release.yml, scripts/verify_release_version.py, RELEASING.md, tests/docs/test_installation_contract.py, tests/docs/test_open_source_contract.py.
- PyPI: https://docs.pypi.org/trusted-publishers/adding-a-publisher/ ; https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/ ; https://docs.pypi.org/trusted-publishers/using-a-publisher/ ; https://docs.pypi.org/api/json/ ; https://github.com/pypa/gh-action-pypi-publish .
- Bright Data: https://docs.brightdata.com/api-reference/rest-api/serp/serp-api ; https://docs.brightdata.com/api-reference/rest-api/unlocker/unlock-website .
