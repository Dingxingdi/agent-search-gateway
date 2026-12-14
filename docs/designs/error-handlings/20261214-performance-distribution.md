# Error Handling: Response decoding, OA enrichment, distribution, and Bright Data migration

- Date: 2026-12-14
- Base: 0474d8907898eac3ae765a790ee1cac22478927e (v7.1.0, includes DeepSeek PR #141)
- Status: Approved design, pending implementation
- Architecture: ../architectures/20261214-performance-distribution.md (maintainer approved)
- Testing: ../testings/20261214-performance-distribution.md (maintainer approved)
- Issues: #96, #51, #41; Bright Data origin migration

## 1. Ownership and invariants

The approved architecture is the source of scope and state ownership. Use the existing exception classes, codes, messages, retry/fallback policies, diagnostic fields, public CLI/MCP contracts, and daemon cleanup mechanisms. Do not introduce a new public error code or change a provider's business acceptance rules merely to optimize decoding. Internal helpers may distinguish outcomes needed to preserve those rules.

- HttpExecutor owns physical HTTP attempts, selected wire-format decoding, per-attempt state, safe transport/response diagnostics, and HTTP retry/terminal decisions. Provider inspectors and diagnostic extractors own native semantic interpretation; adapters own native validation and projection. CredentialPool owns member fallback and the LLM client owns its existing protocol retry layer.
- CachedOAResolver owns only canonical-DOI successful/no-match cache entries and coalescing. Enrichment owns per-DOI ordinary-failure isolation and deterministic record filling. The existing daemon workflow owns cancellation and shutdown.
- Release verification/build and provenance own artifact identity; separate GitHub Release and PyPI jobs own their destinations. OIDC failure is not solved by weaker authentication or by claiming publication success.
- Bright Data migration changes an example configuration value. It does not add a fallback host, rewrite an operator's configuration, or alter native error handling.
- No new runtime dependency, new retry budget, new configuration option, forced user-config migration, extra OA rate limit, or persistence. The explicitly approved exception to #51's original TTL acceptance criterion is documented: cache refresh is eviction or daemon restart, not elapsed time.

## 2. #96 — Standard HTTP response decoding

### 2.1 Per-attempt state and decode outcomes

Each received attempt has a fresh executor-owned response context. Keep the three states UNDECODED, VALUE and ERROR distinct, including a successful JSON null (VALUE(None)). The first eligible consumer accesses the selected codec; later consumers get the same value or original decoding failure. Cache ordinary decoder exceptions only for the scope of that context; do not memoize cancellation or process-control BaseExceptions. No per-provider, cross-request, or response-instance-global decode state.

| Condition | Required handling |
|---|---|
| Complete response, no consumer needs decoding | Leave UNDECODED; do not force a parse for logging |
| Valid standard JSON, including null, scalars, arrays and objects | One HTTPX-equivalent decode per attempt; pass the same value to consumers, leaving envelope validation to the existing adapter |
| Valid XML | One ET.fromstring(response.text) call per attempt; preserve the existing text decoding and native envelope checks |
| Decoder raises ValueError, including JSONDecodeError or applicable Unicode decode failures | Record ERROR; diagnostics/inspectors handle their existing exceptions; re-raise at the original normal-decode boundary if the HTTP attempt is accepted |
| Other ordinary decoder exception (for example RecursionError) | Reuse the failure, but do not broaden the normal decode exception mapping or retry classification; existing best-effort diagnostic containment remains |
| Decoder, transport, or caller cancellation | Propagate cancellation, honor existing cleanup; never turn it into empty success, ordinary decode error or a retained cross-attempt value |
| A new HTTP attempt, even if a fake transport reuses an HTTPX response object | New slot and safe diagnostic fields; previous payload, failure and diagnostic values are unreachable from the new slot |
| Diagnostic callback mutates decoded payload | Regression defect; migrate/audit callback as a read-only consumer rather than copy or silently change the business result |

No new raw-body validation or JSON/XML codec options. Preserve existing size and encoding checks, native custom codecs, and ordinary provider error text. The shared representation must not be serialized to logs, included in diagnostic metadata, stored in URLStore, or exposed through public contracts.

### 2.2 Error precedence and retry ownership

The optimization must not reorder the logical decisions. The key distinction is that the first demand may happen during inspection or diagnostics, but decoding failure is not automatically the terminal HTTP outcome.

```text
for existing physical HTTP attempt:
    acquire existing credential/rate budget
    send / buffer / enforce existing response restrictions
    if transport or bounded-read failure or cancellation:
        execute current cleanup and failure/retry branch
        do not force a decode of incomplete content
    create response context for this attempt
    try:
        run existing eligible inspector
        # inspector may consume payload or header metadata
    finally:
        run eligible best-effort diagnostics at the existing point
        merge selected fields and transport metadata under current precedence
    if inspector returned ProviderResponseFailure:
        raise that failure with its existing retryable flag and safe reason
    if current status is HTTP-retryable:
        existing _RetryableStatus -> retry or terminal HttpStatusFailure
    if response is not acceptable:
        existing terminal HttpStatusFailure
    else:
        accepted context -> normal request_* decode/result
        then existing provider validation and projection
```

Use the current source semantics (providers/http.py at the base) if a simplified pseudocode branch is insufficient.

| Outcome | Exception / decision that must remain |
|---|---|
| Request selection or rate-permit timeout before send | Existing pool/gate ExecutionFailure and diagnostics, no HTTP decode |
| Transport timeout or httpx.TransportError | Existing bounded HTTP retry; terminal ExecutionFailure with existing transport category/type; no stale response fields from earlier attempts |
| Response byte limit, unsupported encoding, bounded read ProtocolFailure | Existing ProtocolFailure and safe byte counts; no inspector or normal decoder on incomplete body |
| Inspector returns ProviderResponseFailure | Inspector's current retryable flag, safe reason, status and diagnostic classification control; current jitter/backoff for retryable inspector failure |
| Inspector itself raises unexpectedly | Preserve current propagation/classification and diagnostic finally behavior; do not convert arbitrary bugs into successful diagnostics |
| HTTP 408, 429 or >=500 (unless current inspector handling takes precedence) | Current status retry with existing Retry-After parsing/backoff, rate permit per physical attempt, terminal HttpStatusFailure on exhaustion |
| Other non-2xx status (unless inspector takes precedence) | Current terminal HttpStatusFailure; no new retry |
| Non-2xx response with malformed or absent JSON/XML | Status/inspector outcome remains authoritative; optional decode only when current diagnostics would demand it; no new ProtocolFailure that masks the status |
| 2xx standard JSON, invalid syntax | Existing request_json ValueError -> ProtocolFailure(PROTOCOL_ERROR, provider/stage + "response was not valid JSON") with original cause, existing diagnostics and http_failed ownership; do not add a same-member HTTP retry |
| 2xx valid syntax, invalid native envelope or declared business failure | Existing adapter/inspector exception, safe fields and native retry/fallback policy; no new global business error classifier |
| Valid empty candidate array or all individually rejected candidates | Existing success and candidate-count semantics; not a decode failure |
| ProtocolFailure in LLM output handling | Existing LLM protocol retry and credential fallback; not a new HttpExecutor retry |
| Cancellation during retry sleep, capacity acquisition, transport or cleanup | Existing cancellation path and resource release; no subsequent attempt because of memoized state |

When the shared decoder raises in diagnostics, current provider-level ValueError/ProtocolFailure handling and best_effort_diagnostics still govern classification. If an ordinary diagnostic-only callback fails unexpectedly, best_effort_diagnostics returns empty safe fields as before; it must not replace the primary failure or abort an otherwise accepted response. Do not catch CancelledError in ordinary best-effort error handling.

Maintain the existing distinctions between physical HTTP retries, LLM protocol retries, credential fallback, and orchestrator/provider fallback. No new retry counter, global cooldown, or response-based implicit rate policy. Do not convert provider errors into a different class to make the new context simpler.

### 2.3 Diagnostic merge, privacy and DEBUG-off behavior

The baseline in providers/http.py and providers/diagnostics.py is normative.

- Preserve the normal inspector -> diagnostic -> status decision order, including the inspector finally path. Preserve existing eligibility and defer_diagnostic behavior for custom decoders.
- On the normal path, selected diagnostic fields are merged with inspector-approved fields; authoritative transport metadata (status/http_status/response_bytes/content_type) cannot be overwritten. Keep the current category/semantic_result overrides for bounded non-success responses, provider failures, and misleading non-2xx success claims.
- On custom-decoder accepted responses, retain the existing deferred diagnostic merge, failure fields/category/semantic_result rules, and http_failed ownership. Do not insert a generic extra decode event or change whether a failure is logged in the executor or adapter.
- On standard JSON normal-decode ValueError, retain the existing ProtocolFailure and diagnostic assignment/logging behavior, including cases where an extractor did not set a decode category; preserve source behavior rather than normalize fields opportunistically.
- Do not gate diagnostic extraction on DEBUG. WARNING status/transport retry events and terminal failures must still have the same required safe fields when DEBUG is off. Keep existing inspector-specific event levels, such as DEBUG provider-header retry events, rather than raising/lowering them.
- Preserve current allowlists, bounded diagnostic text, URL/credential redaction, no arbitrary upstream messages, and response body preview policy. Never log response-context repr, raw payload, parser exception text, unfiltered response headers, DOI, credentials, prompts, model answers or raw fetched bodies as new diagnostics. Existing authorized bounded/redacted body previews remain unchanged; DeepSeek and You.com MCP retain preview_bodies=False.
- Diagnostic callback misuse of shared mutable values is a regression. Do not alter results by destructive normalization, and do not implement a broad deep-copy workaround that defeats the optimization.
- Counts and elapsed timings can differ as work is reduced; fields, classifications, exception behavior and logical attempt/event ownership must remain stable. Tests compare deterministic fields and ignore naturally variable timing.

### 2.4 XML and special decoder cases

| Path / condition | Required handling |
|---|---|
| arXiv invalid XML (ET.ParseError) | Same ProtocolFailure with detail "response was not valid Atom XML", category=decode, semantic_result=unknown, response_kind=unknown, and ET.ParseError cause; normal failure at adapter boundary after accepted HTTP status |
| arXiv valid XML but root not Atom feed | Same ProtocolFailure with detail "response Atom envelope was invalid", category=invalid_envelope, semantic_result=unknown, response_kind=xml |
| DBLP invalid XML (ET.ParseError) | Same ProtocolFailure with detail "response was not valid XML", category=decode, semantic_result=unknown, response_kind=unknown, and ET.ParseError cause |
| DBLP valid XML but root is not result or lacks hits | Same ProtocolFailure with detail "response XML envelope was invalid", category=invalid_envelope, semantic_result=unknown, response_kind=xml |
| arXiv request URL cannot be constructed | Existing adapter InvalidURL mapping; do not widen the catch to other errors |
| XML non-2xx with parse error or invalid envelope | Existing diagnostic classification if requested, but terminal outer HTTP status/inspector failure wins |
| XML diagnostic classification | Preserve existing request_text defaults and provider-specific overrides, even when introducing request_xml; do not make valid empty feed an error |
| Plain text / Markdown (e.g. Jina, Bright Data Fetch, ZenRows Fetch) | Existing text emptiness and status semantics; no automatic JSON/XML parse based on content type or leading characters |
| Decodo Fetch | Retain custom text/JSON discrimination, integer parsing, shallow projection fallback, depth-limit failures and native envelope checks; custom decoder only at current accepted-success boundary, not default response.json() |
| You.com MCP | Retain existing JSON/SSE framing, strict JSON constants, response-ID/error validation, bounded response/deadline/cleanup, no-preview policy and deferred safe diagnostics; no default JSON decode of SSE or unread non-success body |
| Nested JSON strings (Yuanbao, LLM model output), subprocess JSON and DEBUG redaction scanner | Separate existing representations/operations; do not replace them with shared wire-body decode or change their error behavior |

The XML adapter may catch the raw ET.ParseError from the internal request_xml boundary and construct exactly the prior adapter ProtocolFailure; diagnostics use the shared parse error/root to classify without another parse. Never change a valid XML parse into an HTTP-level retry. Preserve Python 3.11+ compatibility.

### 2.5 Provider-specific regression hotspots, including DeepSeek

Body-consuming inspectors (Baidu Qianfan, Doubao, Keenable, OpenWebSearch, You.com REST) must share the decoded value/failure with their diagnostics and normal mapper. Preserve each inspector's status eligibility, exact native code tests and retryable decisions. Bright Data retains multi-value and case-insensitive header inspection, its existing legacy safe fields and explicit retry policy; no inference from arbitrary error strings.

DeepSeek is part of v7.1.0 and both capabilities are in scope. Its existing dedicated architecture and error-handling contracts remain normative (../error-handlings/20261213-deepseek.md).

| DeepSeek condition | Required handling |
|---|---|
| Invalid local Search length/nonblank constraint, Fetch URL length or userinfo | Same fixed provider-local failure before HTTP; do not log rejected query/URL |
| HTTP 400, 401, 402, 403, 404, 413 | Existing non-retryable HTTP classification, not empty Search/Fetch or synthetic OA no-match |
| HTTP 408, 429, >=500 | Existing HTTP retry/status policy; safe upstream code/type extraction from shared JSON when available |
| Non-2xx invalid/missing error body | Preserve http_status/error fields without requiring a valid JSON body to raise the status failure |
| Non-2xx error object | Only existing documented scalar code/type allowlist; no message/param/raw payload |
| 2xx error envelope or malformed non-null error | Existing provider_response or invalid_envelope handling, no extra HTTP retry |
| 2xx malformed JSON | Existing normal JSON ProtocolFailure |
| Search candidate invalid metadata/UTF-8, optional raw_content | Existing item rejection and safe candidate counts; summary/snippet selection and no-active-body request remain unchanged |
| Fetch empty or invalid UTF-8 content | Existing provider failure; no success with unusable Markdown |
| Both capabilities | Keep preview_bodies=False; no additional provider secrets/content in diagnostic events or raised text |

All remaining registered adapters and capabilities use their base-specific decisions, not the DeepSeek table as a universal policy. A migration that changes a provider's native result/error/retry contract must be treated as a regression.

## 3. #51 — OA enrichment, LRU and concurrency

### 3.1 Classification, eligibility and cache admission

The cache is outside the credential pool and keyed by existing normalize_doi. Both direct academic search and generated paper search share it. Do not introduce a cache-wide lock held across network awaits.

| Condition | Cache and enrichment behavior |
|---|---|
| Resolver disabled | Return a copy of the existing record sequence; no lookup |
| Record has no DOI | Keep unchanged; no lookup |
| PDF URL present, is_open_access is not None (True or False), OA status and license nonempty | Keep unchanged; no lookup, irrespective of record source; fill-only resolution cannot change it |
| Any of those fields missing | Resolve canonical DOI once per logical enrichment call and share across concurrent requests; apply existing fill-only merge to each eligible record |
| Nonempty invalid DOI reaching a direct resolver call | Do not manufacture a canonical key or cache a result; preserve underlying invalid DOI failure. Aggregated records already follow canonical DOI rules |
| LRU hit with OAResolution | Move to MRU; apply missing fields only; no credential/rate/HTTP work |
| LRU hit with None | Move to MRU; return definitive no-match, no HTTP work; distinguish from missing key by membership |
| Upstream returns valid OAResolution with is_open_access=False or incomplete optional fields | Successful resolution; cache exact frozen resolution, not a synthetic miss; do not invent a PDF/license |
| Unpaywall HTTP 404 | Existing HttpStatusFailure -> None in UnpaywallResolver; normal definitive no-match, cache it; no new provider/credential retry after successful None |
| HTTP 401/403/429/5xx, connection/timeout, rate/selection failure, invalid envelope or other ordinary resolver failure | Existing HTTP retry and credential fallback first. On terminal exception, isolate failed DOI within this enrichment; retain all its original records and continue other DOIs. Do not cache None or any exception across requests |
| Malformed response that previously raised a protocol failure | Same failure; never cache as negative/no-match |
| LRU exceeds 10,000 completed entries | Evict least recently used entry; a later access is a normal miss; in-flight keys are not entries |
| Time elapsed | No expiry and no periodic refresh by design; eviction or restart allows new lookup |
| New daemon/Runtime | Empty cache and in-flight state; no persistent restore |

Per-call outcomes may include an ordinary failed lookup so the same DOI is not tried repeatedly within the same enrichment invocation. That per-call outcome is not a cross-request negative cache entry. Preserve _apply_resolution field precedence and exact PaperRecord order, identifiers, landing URL admission and result output. No partial OA failure is allowed to discard a previously valid paper.

### 3.2 Concurrency, exception isolation and cancellation

All distinct eligible DOI lookups are scheduled concurrently (approved C). Reuse existing per-credential max_concurrency, rate_limits, min_interval_seconds, selection and timeout budgets; no fixed extra semaphore. A daily quota alone is not a concurrency bound; document this trade-off without silently adding a different limit or retry policy.

Use the existing SingleflightGroup for equal-key cross-request coalescing. Its follower waits via asyncio.shield(future); its leader executes the factory in the owning task, cancels the shared future when the leader is cancelled, and cleans the entry in finally. Retain that behavior for existing Fetch consumers. For OA, handle the distinction between cancellation of the current caller and cancellation of another caller's shared lookup explicitly.

| Event | Required outcome |
|---|---|
| Two or more callers miss the same canonical DOI concurrently | Exactly one current leader enters the pooled resolver; followers await its result; recheck the LRU inside the leader factory to avoid a cache-miss/leadership race |
| Leader succeeds or returns definitive None | Admit to LRU before resolving shared result; followers observe same value; no duplicate physical lookup beyond existing retry/fallback |
| Leader raises an ordinary failure | Followers receive failed lookup; all still-live enrichments retain original matching records. No cross-request cache write; cleanup allows a later search to retry |
| A follower's own task is cancelled | Propagate its CancelledError and clean that request's child tasks. Shielding prevents cancellation of the shared future or unrelated leader/followers |
| Leader's own task is cancelled | Propagate cancellation to the owning search, release credential/capacity resources, remove in-flight entry; no failed/negative cache write |
| Still-live OA follower receives CancelledError solely because a different leader was cancelled | Treat this shared lookup as a noncached ordinary OA enrichment failure for that follower only; retain its record and finish its other DOIs. Do not cancel the follower's unrelated search or immediately spin on the cancelled future. A later search can retry after cleanup |
| Several other DOI lookups succeed while one fails | Preserve successes and failures independently; final output order is input order, not completion order |
| Parent search cancellation or daemon shutdown | Cancel and join owned outstanding lookup coroutines before propagating cancellation; no detached tasks or leaked leases/futures; existing daemon grace/cancel/join then Runtime.aclose order remains |
| Cancellation after a successful completed cache commit | A valid completed resolution may remain cached; do not admit a result from an aborted/failed lookup. Never roll back another caller's successful cache value |

For the still-live follower case, implement an OA-local distinction using the existing on_leader/on_follower role callbacks and the current task's cancellation state (or an equally explicit compatible mechanism). If a follower observes shared-future cancellation without its own pending cancellation, propagate an internal ordinary failed-lookup signal to enrichment; it must not be returned from CachedOAResolver as a successful None. If its own task is cancelled, re-raise CancelledError. A leader's CancelledError is not converted by this adapter. Do not change the generic SingleflightGroup's Fetch cancellation semantics or spawn a background retry to mask cancellation.

Own lookup tasks within enrich_paper_records. For example, collect one child task per unique DOI, use a per-DOI ordinary-exception wrapper, and gather results. On cancellation or unexpected orchestration exit, cancel unfinished children and await their settlement (using existing cancellation-safe cleanup conventions, including join_cleanup where needed). Propagate the initiating cancellation after cleanup; ordinary exceptions from individual lookups must not cancel unrelated siblings. Do not rely on gather alone to clean up siblings after an exceptional exit. No long-lived task is attached to the resolver cache.

Maintain safe logical enrichment outcome logs separately from actual HTTP/credential attempt logs. Do not manufacture a physical HTTP completion for a cache hit or follower. Existing ordinary failure categories/reasons and provider_failed/paper_enrichment_failed information remain safe and distinguish a resolver failure from definitive no-match; any additional cache/single-flight markers contain only safe stage/provider/outcome/count fields, never raw DOI, resolution metadata or exception text.

### 3.3 Resource ownership and stale-data disclosure

The LRU lives with the configured Runtime, including both paper-producing orchestrators; no static module-level cache survives replacement. Completed values are immutable OAResolution or None, not references to HTTP responses or exceptions. The daemon already waits/cancels and joins active workflows before closing the Runtime clients (daemon.py at the base); owned lookup coroutines must fit that shutdown boundary. No independent daemon service, background cleanup timer or on-disk cache.

The approved no-TTL policy is intentionally different from the original #51 text. Stale positive and negative metadata can persist in a long-running daemon until eviction or restart. Document this behavior in the spec/PR and reconcile issue acceptance criteria before claiming #51 resolved. Do not add a hidden TTL or cache transient failures to improve apparent hit rates.

## 4. #41 — PyPI publication and installation

### 4.1 Release prerequisites and failure ownership

The existing version verification script, CI gates, build and provenance remain authoritative. New PyPI publishing depends on their success, uses the exact checked wheel/sdist and its own pypi Environment/short-lived OIDC authorization. Do not add publication to ordinary CI, PRs, or untrusted branches. Manual workflow_dispatch remains available from protected main for a valid exact release tag, subject to the approved compatibility rules.

| Condition | Handling |
|---|---|
| No release tag, invalid tag pattern/version, ambiguous branch vs tag, missing tag, tag/HEAD mismatch or mismatch between declared versions | Fail before artifact build/publication; checkout explicit refs/tags/<tag> and verify the actual commit and version. Treat user-controlled tag input as data, not executable shell text |
| Manual dispatch from an unauthorized ref | Reject before privileged publication; environment must not grant access to arbitrary branches |
| Locked sync/audit/format/lint/type-check/test/docs/build failure | Fail build gate; neither destination receives new artifacts |
| Missing, unexpected, or incomplete distribution artifact; provenance failure | Fail the corresponding gate; do not publish unverified/rebuilt files |
| PyPI project name unavailable, Pending Publisher not configured, GitHub environment mismatch, OIDC token or Trusted Publisher authentication rejected | PyPI job fails with safe actionable operator guidance. Maintainer corrects configuration; no API-token/password fallback, no guessed successful release |
| Environment approval/protection prevents a run | Respect protection; report publication as blocked, not completed. Operator may correct legitimate environment configuration through its authorized controls |
| Network/TLS/index response failure | Fail closed on unverifiable artifact identity. Do not bypass TLS, relax provenance or infer that a missing response means a version does not exist |

The initial release is an external operational gate. No actual upload, account modification, or release/tag creation is authorized by this brainstorming step. Before the first real publication, confirm the authorized PyPI Trusted Publisher tuple (project, owner, repository, workflow, environment) and GitHub deployment rules. Do not advertise PyPI as currently installable until an actual release is verified.

### 4.2 Existing release identity, partial publication and retry

The approved architecture includes compatibility verification for immutable same-version PyPI files, not just a version-number comparison. The release build/validation job computes the expected filename and SHA-256 for the one wheel and one sdist. Use the version-specific PyPI JSON API and exact expected distribution set. Validate response shape, version/file metadata and digests; the expected name/version must be tied to the tagged package, not arbitrary user-supplied index data. Treat external metadata as data only. The PyPI job rechecks using fixed trusted verification logic before upload and verifies the completed expected release afterward; it does not run downloaded project code or obtain broader repository privileges.

| Existing remote state | Required decision |
|---|---|
| PyPI version-specific lookup returns definitive 404 | No existing version files; may proceed if all other prerequisites pass. This is not proof of package-name ownership |
| Version response shows none of the expected files and no unexpected files | Eligible to publish expected distributions if verified version metadata is valid |
| Some expected files exist, matching digest | Publish only missing expected files; retain existing bytes; verify complete set after upload |
| All expected files exist and match digest | Already complete for PyPI, no duplicate upload; still verify identity and report accurately |
| Same filename but different SHA-256, unexpected file, malformed/mismatched metadata, ambiguous lookup | Fail closed; do not clobber GitHub assets with incompatible distributions or attempt to overwrite PyPI. Investigate provenance and tag/version identity |
| Index status other than definitive not-found, malformed JSON, timeout, unavailable TLS or digest missing | Fail closed, no assumption that upload is safe |
| PyPI file race, duplicate response or failed/partial upload | Recheck on the next explicitly authorized retry; fail the current job when publication cannot be verified. Do not blindly enable skip-existing |
| GitHub Release success but PyPI failure | GitHub assets may already be visible; workflow fails overall, report the exact partial state. Fix PyPI issue and rerun failed job with retained verified artifacts if possible |
| PyPI success but GitHub Release failure | PyPI version may already be immutable/visible; workflow fails overall. Retry GitHub publication with the compatible verified artifact, do not delete PyPI or move the tag |
| Manual dispatch rebuild differs from already published PyPI bytes | Stop; use the original verified artifacts if available or publish a new version through the normal release process. Same version alone does not imply identical bytes |
| Post-upload verification fails or incomplete set remains | Fail publication verification; distinguish potentially published files from confirmed complete release; no unsafe automatic overwrite or deletion |

Before either destination publishes incompatible bytes, perform the approved read-only compatibility check. Keep the existing GitHub Release create/update path for compatible distributions. Cross-destination publication is not atomic, and concurrent external publisher activity can race verification; the workflow must report partial state, not promise transactional rollback. The concurrency group continues to serialize runs for the same tag. Recheck PyPI state immediately before publication and afterwards; do not force-move or reuse published tags, delete remote releases, or use a long-lived token to bypass errors. GitHub release reruns must obey the existing repository release policy.

Privilege separation: top-level permissions stay empty; build remains read-only; provenance has only existing attestation scopes; GitHub Release owns contents:write; PyPI owns only its necessary OIDC permission and the pypi Environment. Use a reviewed commit-pinned official publisher and verified artifacts, do not interpolate untrusted tag/index text into executable code, and do not run project build/install scripts in the privileged publish job. Expose only safe artifact identity and error status in logs, never OIDC bearer tokens or secrets.

### 4.3 Installation, configuration template and lifecycle errors

| Condition | User-facing handling |
|---|---|
| Package/version not on PyPI, or PyPI publishing not yet verified | Explain availability; use documented official tagged Git or GitHub distribution/checkout path. No claim that v7.1.0 is already published |
| Invalid requirement/version/tag or unsupported Python/OS | Existing uv resolver/platform/build errors; document supported Python >=3.11 and Unix-like environments; do not add auto-repair |
| Missing MCP extra or MCP startup dependency | Existing optional-entry-point/dependency behavior; document installation with the mcp extra rather than silently add it to base dependencies |
| Exact release-tag config template download fails or tag is not known | Stop the template acquisition, explain the source/version requirement and use matching official checkout/release source as appropriate. Do not silently fetch main or overwrite with an unrelated version |
| Existing configuration file | Preserve it; no download/write over it and no reset on upgrade/uninstall. Explain manual migration of settings as needed |
| Download/write interrupted, incomplete template or missing required configuration | Do not leave a partial file in place as the user's config; use a temporary file plus successful install-if-absent operation in the documented procedure. Existing doctor diagnoses configuration errors |
| Upgrade/uninstall with running foreground daemon | Document orderly stop first, then uv operation; no automatic daemon kill, hidden restart or config cleanup |
| Doctor/start/status failure after installation | Existing CLI behavior and error/exit codes; installation is not proof provider credentials or daemon readiness are correct |

Keep explicit version/extra/source selection and developer/CI uv sync --locked guidance separate. The documentation may explain that a tool environment resolves dependencies independently of uv.lock. Do not package the config resource, add asg init, change CLI behavior, or expose credentials through example commands.

## 5. Bright Data — new API origin

| Condition | Handling |
|---|---|
| New install copies current example | api_url points to https://ub.api.brightdata.com; same POST /request protocol and independently enabled Search/Fetch zones |
| Existing config uses old or custom api_url | Preserve exactly as configured. Document manual old-origin migration and daemon restart; no runtime rewrite, host substitution, or redirect fallback |
| New origin fails DNS/TLS/transport | Existing retry and provider fallback, terminal safe failure. Do not weaken TLS or automatically send credentials to another origin |
| Invalid/expired key, missing/unusable zone, insufficient balance, quota restriction | Existing configuration, HTTP status and Bright Data native inspection behavior. Separate credential/account limitations from an endpoint migration regression |
| New endpoint returns changed HTTP status, headers, envelope or content type | Preserve existing diagnostics and fail/succeed by current native protocol rules. Record sanitized evidence; if an actual contract change is required, review that narrow extension instead of silently redesigning the adapter |
| Empty/invalid Search envelope, malformed candidate, empty Fetch body | Existing native failure/rejection behavior; no change from #96 migration |
| Smoke test cannot run or response is rejected by later gateway stages | Record which layer was validated, exact safe status/failure category, and any missing prerequisite; do not claim a fully successful live Search/Fetch |

Verify both Search and Fetch on the new host with the existing configured credential/zone setup and isolated test configuration during implementation. Do not modify the operator's actual config or print any credential, zone secret, request body or full fetched content. Existing custom origins must still work under deterministic adapter tests. Provider-specific Bright Data upstream status/header errors and retryable code rules from the baseline remain intact.

## 6. Compatibility and acceptance boundaries

- #96 is behavior-preserving. Any unexpected change in public result, error/exit code, native provider acceptance, HTTP/protocol/member retry, no-match handling, or safe diagnostic contract is a blocking regression even if decode counts improve.
- #51 changes only the intended amount/order of OA network work, cache freshness and logical completion timing. Preserve paper result ordering and fill-only mapping; a cache/shared failure must never make all paper search results fail solely because enrichment failed. Own cancellation remains exceptional, not ordinary success.
- #41 introduces an external publication path and documentation. Local verification cannot establish the first production OIDC exchange or current PyPI package availability; record that explicitly until a real authorized release is verified.
- Bright Data and DeepSeek require targeted real-provider checks in addition to deterministic regression tests. Account/zone/balance/network blocks must be disclosed; do not treat mocks as evidence of current upstream connectivity.
- The testing companion will define fault injection, baseline-vs-new assertions, decode call counts and before/after measurements, cancellation interleavings, isolated install and release verification cases, and repository gates. This error-handling document does not authorize implementation, publishing, or modifying live account settings.

## References

- Approved architecture: ../architectures/20261214-performance-distribution.md.
- Base behavior: providers/http.py, providers/diagnostics.py, providers/web/common.py, providers/web/deepseek.py, providers/web/brightdata.py, providers/web/decodo.py, providers/web/_youcom_mcp.py, providers/academic/arxiv.py, providers/academic/dblp.py, providers/academic/unpaywall.py, providers/llm/common.py, credential_pool.py, concurrency.py, academic/enrichment.py, academic/normalization.py, runtime.py, daemon.py, errors.py.
- DeepSeek existing error contract: ../error-handlings/20261213-deepseek.md.
- Release baseline: .github/workflows/release.yml, scripts/verify_release_version.py, RELEASING.md, docs/maintainers/repository-settings.md.
