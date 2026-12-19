# Error handling for alphaXiv and Epochal

Approved · 2026-12-19 · [Approved architecture](../architectures/20261219-alphaxiv-epochal.md) · [v10.0.0 baseline](https://github.com/Dingxingdi/agent-search-gateway/commit/a630a16e9be01e4a7bf9555f03fec8d9165b825a)

## 1. What the caller observes

Keep the [unified Search and Fetch contract](20261216-unified-search.md) and the [native option rules](20261218-provider-defaults.md). The adapters classify their own responses. Existing pools, schedulers and orchestrators decide recovery and publication. No new public error code, output field, command or retry loop is needed.

| Situation | Result | Side effects |
|---|---|---|
| Invalid configuration or a missing active requirement | `config_error` | Doctor reports the invalid path. Startup stops before provider dispatch. |
| Invalid selection, protected field or invalid locally checked override | `bad_request` | Reject the entire request before scheduling. Fetch validates options even on cache hits. |
| No Search input or an invalid Fetch URL | `empty_query` or `invalid_url` | No upstream attempt. Invalid supplied Search values retain `bad_request`. |
| No eligible Search call after binding | `no_search_providers` | No result file. Keep the caller's selection. |
| At least one Search invocation completes, including an empty list | Normal successful Search | Publish one ordered result file. A completely empty success produces a zero-byte file. |
| All scheduled Search invocations fail | `all_providers_failed` | No result file or admission from failed batches. |
| A body is needed and no Fetch provider supports the URL | `no_url_fetch_providers` | Skip all reservations. Keep the URL retryable. |
| Every eligible Fetch provider fails before body validation | `all_providers_failed` | Keep the URL retryable. |
| Fetch exhausts alternatives after at least one body rejection, or safety rejects the accepted body | Existing successful unavailable message | Preserve the existing `UNAVAILABLE` state. |

Preserve earlier CLI usage and JSON checks, MCP argument validation and socket error mapping. A remote MCP tool error belongs to the alphaXiv adapter. It reaches the caller only through the gateway's normal aggregate outcome.

## 2. Validate before spending quota

- Require credentials only for active registrations. Academic alphaXiv and Web alphaXiv are independent. Enabling only Fetch needs no discovery setting. Epochal requires an explicit credential value for either operation. A missing credential cannot silently select the shared keyless service.
- Validate supplied configuration even when disabled. Require the configured `extra_body.search.difficulty` for enabled academic alphaXiv using the same active-operation check as Linkup. Accept finite numbers from 1 through 10, excluding booleans. A request cannot supply a missing configuration requirement. Limit `prioritize` to the documented choices. Validate supplied publication bounds as calendar dates and reject reversed effective ranges. Equal dates form a valid inclusive day.
- For Epochal, locally check supplied integer ranges for `num_results` (1–20), `max_snippet_characters` (1–10,000) and `max_characters` (1–1,000,000). Reject booleans. Omission leaves the field absent. Keep plan and IP limits upstream. Do not use the credential value to silently clamp requests.
- Keep inputs, target URL, authentication, headers, endpoints, tool names, RPC controls and result shape under adapter control. Reject overrides of `fullText` even when true, and protect Epochal `include_text`. Validate each configured layer and the merged request before dispatch. A malformed last entry blocks even otherwise runnable calls.
- Valid question-only input skips alphaXiv after option checks. With keywords alone, send only a lookup. With both inputs, never create keywords by splitting the question, omit a supplied question or rewrite non-English input. An Epochal query longer than 1,000 characters fails that invocation before HTTP, preserving other providers' results. This is an endpoint constraint, independent of public request validation.

## 3. Transport, credentials and cost

Use the injected `HttpExecutor` for all three alphaXiv tools and both Epochal endpoints. Preserve per-attempt timeouts, response cleanup and the existing rate gates. Never follow a redirect with a credential. Each physical attempt, including a retry or a concurrent branch, consumes its own local rate permit. Local concurrency still counts logical operations per member.

| Failure | Same-member treatment | Next decision |
|---|---|---|
| Transport timeout, eligible transport error, HTTP 408, 429 or 5xx | Existing bounded attempt count and backoff. A valid `Retry-After` selects the shared delay. | On exhaustion record the branch or operation failure. |
| Other non-2xx status, including 400, 401, 402, 403, 404 and 422 | Terminal HTTP failure on this member. | Apply existing credential failover only when the logical operation fails. |
| Local rate-wait budget expires | Preserve `rate_limit_wait_timeout` and the existing selection budget. | Release capacity and continue through the existing pool or scheduler. |
| Invalid protocol, declared tool error or unusable successful response | Record a typed execution failure. No adapter retry. | Preserve a successful sibling or use the normal failover path. |
| Cancellation during wait, dispatch, decoding or backoff | Propagate cancellation after cleanup. | Never initiate a retry, another key or another provider on behalf of cancelled work. |

Distinguish same-member retry from member failover. The pool can try each unattempted member once on terminal execution failure. Keep the original arguments on every attempt. No downgrade in effort, switch to keyless mode, alternate tool, balance probe or automatic body request. Exhausted account or organization credit may affect several keys. A timeout can occur after billable work. Document this alongside the recommended settings.

## 4. alphaXiv MCP

### Frame and tool validation

Use the configured endpoint, revision and fixed tool names from the architecture. Bound the successful response to 8 MiB through the existing executor. An oversized response, unsupported encoding, invalid UTF-8, incomplete event, malformed JSON, conflicting final responses, missing final reply or mismatched ID fails the call. Never parse the beginning of a truncated response as a result. Keep valid notifications separate from the terminal response.

Validate the JSON-RPC envelope before inspecting text. Require exactly one result or error. A valid RPC error or `isError=true` is a provider-declared failure, even if a text block resembles a paper. A malformed error, non-boolean error flag, missing required text or unsupported result shape is a protocol failure. Never salvage an arbitrary URL or page body from error prose.

### Search branches

| Lookup | Discovery | Outcome for this member |
|---|---|---|
| Hits or verified no-match | Ineligible | Use lookup alone. |
| Failure | Ineligible | Fail the invocation on this member. |
| Hits or verified no-match | Hits or verified no-match | Return discovery records followed by lookup records in their original order. |
| Failure | Hits or verified no-match | Keep discovery, record one partial failure. |
| Hits or verified no-match | Failure | Keep lookup, record one partial failure. |
| Failure | Failure | Raise one sanitized execution failure with a deterministic primary reason. Normal member failover may run both branches on another key. |

Start eligible siblings together and settle both. An empty success plus a failed sibling is still a completed empty invocation. Never replay a successful branch to repair the other. Cancel and join unfinished tasks on cancellation, including repeated cancellation during cleanup. Release the member only after branch cleanup.

Recognize no-match text only from a verified whole-response format for the corresponding tool. Unknown one-line output, quota notices and unrecognizable document layouts fail the branch. Within a recognized list, reject individual records lacking a usable title, stable paper identity or valid paper link. Count rejections and preserve usable siblings. Use the existing academic mapping rule for a recognized collection containing only rejected items. A response-local rank cannot become a stable identifier. Never infer authors, citations or a full abstract from unrelated metadata. Keep the shared paper merge, OA fallback and landing-only admission unchanged.

### Full-text retrieval

On a cache miss requiring provider work, apply the approved URL rules before allocating a selection budget or reserving capacity. An ineligible URL consumes no alphaXiv quota. Skip only that provider. If all providers are filtered out, report the existing no-provider error before the scheduler can mistake an empty candidate list for exhausted attempts.

An eligible request always uses `get_paper_content` with `fullText=true`. A verified no-paper or no-text message, blank text, invalid text encoding or a tool failure supplies no candidate. Return a typed failure through the pool and allow the next eligible Fetch provider. Match verified messages as complete responses. Line count alone cannot distinguish a status message from an extracted paper. Preserve ordinary prose, including a paper that mentions a diagnostic phrase, and subject it to the existing body checks. Do not retry with an AI report, synthesize a PDF link, or treat the landing-page abstract as a successful read.

Before finalizing the parser, verify sanitized examples of lookup, discovery, no-match and missing-body output. The [official tool reference](https://www.alphaxiv.org/docs/mcp) describes single-line outcomes without guaranteeing their literal text. A guessed English substring cannot safely classify them.

## 5. Epochal Live

### Search

Reuse the shared response context. A malformed root, a declared error, or missing, null or non-array `results` fails the invocation. A valid empty array succeeds. Project the ordinary URL, title and snippet through the existing Web helpers. Skip malformed items with counters, retain the order of valid siblings and allow the existing title fallback. A structurally valid array whose individual items are all rejected follows the current empty-candidate rule. Existing redirect handling, batch validation and admission still apply. An otherwise usable hit with a URL that fails normalization still fails the batch at staging, before any admission. No body, entity metadata, billing information or diagnostic text enters the search result as a substitute snippet.

### Fetch

| Successful HTTP response | Adapter decision |
|---|---|
| `status=success` with usable Markdown | Preserve the original text in both body fields and use the requested normalized URL as the state key. |
| Valid success with `source=cached`, `source=stale` or `truncated=true` | Use the same body checks. Do not fetch again automatically or create a new cache key. Document freshness and length limits. |
| `status=error` with `page_error`, even with a nonempty body | Provider retrieval failure. Ignore all body text and allow fallback. An inner origin status never triggers the outer HTTP retry loop. |
| Missing or unknown status, contradictory error response, invalid JSON or wrong body type | Fail the response. Never stringify an object or use `page_error.message` as content. |
| Missing, blank or non-UTF-8 content on success | Fail without producing a candidate. Keep other providers eligible. |

Use the documented [Search](https://docs.epochal.com/docs/search) and [Fetch](https://docs.epochal.com/docs/fetch) contracts. A no-page response and a successful stale read have different [billing outcomes](https://docs.epochal.com/docs/get-started/pricing). Avoid inferring billing from HTTP 200 or from the gateway's final acceptance.

## 6. Shared state, recovery and diagnostics

1. Keep Fetch option validation before cache access. Preserve the normalized URL and focus keys, serialization and singleflight behavior. Existing ready or unavailable state may complete the request without any eligible provider.
2. A transport, parsing, missing-paper or page error leaves the URL eligible for future attempts. Exhaust member fallback before moving to another provider. Never admit a vendor's error text into the body store or send it to the Judge.
3. Once a real candidate exists, a failed cheap check or negative Judge decision advances to another provider. If none succeeds, preserve the scheduler's semantic-rejection precedence over other execution failures. A safety rejection after acceptance remains terminal. An exhausted LLM dependency follows the existing stage failure path. Preserve the last committed stage for retry and never substitute the full text for a failed focus summary.
4. The Search coordinator waits for all scheduled invocations. Each successful batch retains its place. Skips and failures contribute no rows. Cancellation and publication defects stay distinct from successful empty results. Preserve current cleanup, writer and daemon shutdown behavior.
5. Use existing attempt, branch, partial-failure, rejection and timing events. Emit only fixed local reasons, sanitized the same way as other providers. Suppress request and response previews for these adapters. Never copy credentials, user input, raw tool output, upstream error prose or page text into logs, result rows for errors, exception arguments or chained parser exceptions. Apply private diagnostic filtering on every attempt. Diagnostic extraction must never replace the actual outcome or swallow cancellation.

The implementation should cover these distinctions with deterministic fixtures before live checks. The design introduces no network probe on startup and no change to the shared HTTP retry policy.
