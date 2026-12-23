# Architecture — DeepSeek Search and Fetch through Vercel AI Gateway

**Approved · 2026-12-22 · Base `0382b69` · [Issue #98](https://github.com/Dingxingdi/agent-search-gateway/issues/98)**

A user with Vercel credits can opt into DeepSeek web search and page retrieval by replacing the endpoint and key reference on a `deepseek` credential. If a compatible service later exposes the native DeepSeek HTTP APIs, the user can switch back by editing the same two values. Keep every Vercel-specific production decision in one removable module.

## 1. Scope and assumptions

### In scope

- Extend the existing `deepseek` provider. Keep its independent `web.enabled` and `fetch.enabled` switches, credential selection, key quotas, request options and output types.
- Route by the selected credential's endpoint. Pin the actual search text or normalized URL. Consume only a verified server tool result.
- Ask Vercel to try two models in order. Report failed model attempts even if the operation succeeds on the second model.
- Document the opt-in configuration, tool charges, privacy implications and limits of this temporary integration.

### Boundaries

The [native DeepSeek design](20261213-deepseek.md) and the current implementation remain the baseline for every other origin. Keep the current query bound, optional original-question binding, summary preference and deferred body handling. Search never adds a Fetch call. The [maintainer clarification for #98](https://github.com/Dingxingdi/agent-search-gateway/pull/160#issuecomment-7978088476) supersedes the original request for page bodies on every search.

No second provider ID, public model or backend setting, new CLI/MCP option, shared transport abstraction, SDK dependency, Node.js process, price lookup or local model retry loop. Keep the public provider contracts and the pure-Python installation unchanged.

### Operating assumptions

The integration uses the non-streaming HTTP protocol used by Vercel's AI SDK. Its schema can change. The selection was verified with public data on 2026-12-22. The model list represents a reviewed price and availability snapshot. It cannot enforce future pricing. The trial restrictions of the fallback apply whenever users opt into this route.

## 2. Architecture summary

The runtime continues to create a `DeepSeekAdapter` for each credential. On the Vercel route, the adapter passes the already validated, composed operation to `providers/web/_deepseek_vercel.py`. That module uses the injected `JsonRequester` and returns the inner DeepSeek object. The two routes rejoin **before** the existing Search and Fetch response parsers. Everything from hit validation through result writing, candidate judgment and cache reuse follows the same path as today.

## 3. Design decisions

### 3.1 Runtime and endpoint selection

**Check active credentials before restart.** During review, the [preflight check](https://github.com/Dingxingdi/agent-search-gateway/pull/160#issuecomment-7978127335) exposed a gap between `doctor` and startup. The existing DeepSeek registration now uses `transport_kind` so both commands check each active member, leaving disabled members alone. The hook and adapter constructor use the same private classifier. The adapter stores the route once per member. A private flag gates the two send sites. The helper imports only existing shared dependencies and never imports the adapter, runtime, CLI or scheduler. This leaves a small branch in each operation and avoids registering another provider or branching in shared configuration code.

| Configured base | Behavior |
| --- | --- |
| `https://ai-gateway.vercel.sh` | Select the Vercel route. Allow the root slash and explicit default port 443. |
| Same host with HTTP, credentials in the authority, another port, a non-root path, query or fragment | Reject before network I/O. Configuration errors identify the credential index and fields. Direct construction reports the supported origin. Never silently retry against a different origin. |
| Any other valid host | Keep native DeepSeek URL joining, including custom path prefixes. A Vercel hostname in a path, query, subdomain or suffix cannot activate Vercel. |

Parse the actual host using the HTTP client's URL semantics. Compare the complete host case-insensitively and use a fixed HTTPS destination for the selected route. A string search or suffix match could select the wrong protocol. Requiring the origin means users must remove endpoint suffixes such as `/v1` when copying a Chat Completions base.

### 3.2 Provider integration and protocol

**Use one tool per operation.** The private module builds a fresh request for the selected operation. It passes the effective native parameters through an explicit field mapping, keeping generated prompt text, model IDs, tool choice and routing settings under adapter control. The extra field mapping prevents a native option from becoming an arbitrary gateway control. Newly introduced upstream options will need review before this route can honor them.

**Return the inner object.** A matched tool result supplies `{"results": [...]}` or `{"content": "...", "title": "..."}`. Discard the rest of the model envelope. Returning the native shape keeps URL handling, partial search results, abstract selection and Fetch validation in one place. A strict match can reject an otherwise readable model answer. Accepting it would give the model control over the result data. The OpenAI-compatible Chat Completions response does not expose these raw results. Using the SDK in a subprocess would introduce another installation, timeout and cancellation boundary.

### 3.3 Model routing, scheduling and cost

Use one ordered tuple inside the private module. Set the first model in the model ID header and pass only the remainder to Vercel's `providerOptions.gateway.models`.

| Role | Model ID | Reason and constraint |
| --- | --- | --- |
| Primary | `recursive/flint-v1.1` | Passed both operations with zero inference cost in the probes. |
| Fallback | `nvidia/nemotron-3.5-lightning-free` | Passed both operations. NVIDIA records prompts and outputs and restricts this endpoint to trial use. |

Vercel owns model failover within one request. The existing HTTP executor owns physical attempts, rate admission, retryable statuses, cooldowns and timeouts. The credential pool owns member fallback. A server-side model attempt does not acquire another local quota permit. Each physical HTTP retry still does. Propagate cancellation immediately. Keep no per-model state, new timers or cross-request suppression.

The fixed list has no automatic paid-model fallback and needs maintenance if a model changes. `has: ["free", "tool-use"]` rejected both tested models. Use only `has: ["tool-use"]` with the reviewed list. An HTTP success with no usable tool result fails that member. A second client-side model attempt could repeat a billable Search or Fetch. Existing retries or other configured members can still incur costs, including native DeepSeek charges when the user has explicitly enabled a native credential.

### 3.4 State, storage and output

Use request-local data for model attempts, call pairing and the extracted result. Discard prompts, tool envelopes, reasoning and generated text after use. The adapter writes no files and maintains no cache. Search passes real page bodies through the existing candidate path. A cached candidate must still pass judgment. Reuse avoids a paid Fetch when it succeeds, while rejection can still require a new Fetch. The URL store and result writer retain their current responsibilities.

### 3.5 Security and observability

Use the selected member's `SecretValue` only when constructing the authentication header. Keep the shared proxy and no-redirect behavior. Disable request and response previews for this transport and preserve option privacy. Do not log prompts, tool arguments, queries, URLs, raw errors, pages, generated text, headers or credentials.

Use the executor's existing `response_diagnostics` callback to observe each available JSON response, including HTTP failures before retry. Read `providerMetadata.gateway.routing.modelAttempts` through the shared `ResponseContext`. Emit one structured `WARNING` per failed model entry, including an earlier failure followed by a success. Report the operation, known model, safe reason, observed next model if present and a reminder to review the list. Use only known IDs and safe scalar classifications. Do not infer retirement from a transient status or blame a specific model for an unassigned network fault.

Diagnostics remain best effort and independent of acceptance. Missing routing details cannot erase a valid result. A missing or invalid tool result still merits an operation warning even if the model request otherwise succeeded. Avoid duplicate reporting of the same failure in the parser. This approach uses the current logger, with reduced detail when the upstream provides no routing evidence.

### 3.6 Removal

Switch credentials away from the Vercel origin before removing support. Remove the DeepSeek `transport_kind` binding in `providers/defaults.py`. Delete `_deepseek_vercel.py` and remove its import, classification hook and send branches from `deepseek.py`. Remove the three dedicated tests and the Vercel-specific configuration and usage guidance. Preserve historical changelog entries. Run the existing native and custom-origin tests. No dependency, registry, cache, config schema or wire-format migration is needed.

## 4. Component catalog

| Component | Responsibility and interface | Dependencies | State and data flow |
| --- | --- | --- | --- |
| Existing config resolver and runtime | Resolve each active credential and construct the registered factory | Provider catalog, environment, quota index | Own the resolved configuration and shared key limits. Supply one adapter per member. |
| `DeepSeekAdapter` (modified) | `bind_search`, `search`, `fetch`. Validate the original input, compose options, select the send path and parse native results | Existing native helpers and the private module | Retains member settings and route choice. Produces hits or a candidate. |
| `_deepseek_vercel.py` (new) | Classify the endpoint, encode the tool, inspect routing, verify the pair and extract the payload | Injected JSON executor, shared error and logging helpers | Immutable constants and request-local values only. Translates one operation in each direction. |
| `HttpExecutor` and `ResponseContext` | `request_json` with the normal JSON decoder and an attempt-local diagnostic callback | HTTP client, retry policy, rate gate | Own physical requests and response decoding. Share one decoded envelope with diagnostics. |
| `PooledWebProvider` and credential pool | Select or reserve credentials and manage execution failures | Native adapters, scheduler budgets | Own selections, reservations and release. Never select Vercel models. |
| Search and Fetch orchestrators | Search planning, ordered aggregation, URL locking and content preparation | Fetch scheduler, URL store, post-processing stages and result writer | Keep the existing request and cache state. See provider types only. |
| CLI and MCP | Submit the same daemon requests as today and deliver the existing outputs | Local socket and result reader | No Vercel configuration or response processing at either entry point. |

## 5. Data flow

The pseudocode shows existing public flows around the only new decision points. It describes ownership and ordering, without prescribing new shared APIs.

### 5.1 Daemon startup and configuration

```text
on daemon startup or restart:
    resolve the provider table, active environment references and key limits
    check each active DeepSeek origin as in doctor
    if configuration or an active secret is invalid:
        return the existing sanitized configuration error
    if both DeepSeek interfaces are disabled:
        skip DeepSeek runtime construction and secret lookup
    otherwise for each resolved DeepSeek member:
        runtime constructs DeepSeekAdapter with its executor, api_url and secret
        classify the base once inside the adapter
        if the reserved Vercel host has an invalid base:
            reject construction before sending a request
        bind the adapter to the existing member and quota
    serve requests without a model catalog probe or other Vercel startup call
```

### 5.2 Search through CLI or MCP

```text
CLI search or MCP search:
    parse SearchRequest and send it to the daemon, or return the usual input error
    SearchOrchestrator prepares the plan and collects eligible calls concurrently
    for each DeepSeek web call:
        prefer normalized terms, falling back to the question as today
        bind an eligible distinct original question as secondary context
        inside credential_pool.invoke for each selected member:
            validate a nonblank query of 1–128 characters without rewriting it
            compose protected query fields and effective native options
            if Vercel: payload = run the Search tool as in 5.4
            else:      payload = existing POST to /v1/tools/search
            parse results using the existing DeepSeek parser
            if malformed envelope: fail the member
            if empty results: return a successful empty batch
            otherwise retain valid siblings and natural bodies, preserving rank
        on exhaustion record the failed call, keeping independent successful batches
    if no batch succeeded: return the existing all-providers-failed error
    admit web hits in plan order and merge paper results under current rules
    write mixed results and return the path to CLI or file contents to MCP
    on cancellation: cancel outstanding calls and release resources
```

### 5.3 Fetch through CLI or MCP

```text
CLI fetch or MCP fetch:
    validate URLFetchRequest and send it to the daemon, or return the usual input error
    FetchOrchestrator prepares options and locks the normalized URL
    resume URLStore state:
        READY or UNAVAILABLE: use the existing terminal response
        NEED_JUDGE: judge the cached pair and reuse it if accepted
                    on rejection discard it and proceed to NEED_FETCH
        NEED_FETCH: let FetchScheduler select eligible providers in configured order
            for a selected DeepSeek member:
                enforce the existing URL length and userinfo checks
                compose the normalized URL and effective options
                if Vercel: payload = run the Fetch tool as in 5.4
                else:      payload = existing POST to /v1/tools/fetch
                parse the candidate with the existing DeepSeek Fetch parser
                on execution failure: allow normal member and provider fallback
            let the scheduler judge candidates and report its outcome
            on execution exhaustion: fail and leave retrieval retryable
            on semantic exhaustion: store UNAVAILABLE
            on acceptance: store the accepted pair
        NEED_CLEAN or NEED_SAFETY: run the existing required stages until terminal
    on stage error: propagate the existing failure without a model retry
    return safe content or the requested focus summary, or the unavailable message
    on timeout or cancellation: release the reservation and URL lock as today
```

### 5.4 Shared Vercel exchange inside the selected member

```text
map validated operation fields into one tool configuration
if any effective field cannot be represented: fail the member before sending
build the non-streaming request described in section 6
try:
    call the injected request_json once, with previews disabled
    on each available response, report failed model attempts from routing metadata
    let the executor handle transient HTTP errors, timeouts and rate admission
on cancellation: propagate immediately
on terminal HTTP, transport or decode error: propagate the existing safe failure
if a provider error, tool error, missing pair, ambiguous output or mismatched input:
    warn using safe categories and fail the member without a local model retry
otherwise return the paired tool result to the existing operation parser
```

## 6. Interfaces and contracts

### 6.1 Public configuration

For an isolated Vercel trial, replace the endpoint and environment reference in the existing member. Leave the shipped provider disabled and show the alternative in comments. Do not add a second active credential to the template.

| Location | Field | Example value |
| --- | --- | --- |
| `[providers.deepseek]` | `web.enabled`, `fetch.enabled` | Enable each interface independently as needed. |
| `[[providers.deepseek.credentials]]` | `api_url` | `https://ai-gateway.vercel.sh` |
| Same credential | `api_key_env` | `AI_GATEWAY_API_KEY` (the name of an environment variable) |

The environment reference is configurable. A Vercel-only member requires no DeepSeek-issued key.

Existing proxy, rate, concurrency and credential settings remain available. A native member can coexist with a Vercel member if the user chooses both. Never reuse a failed member's key against the other endpoint. Existing Fetch post-processing requirements still apply.

### 6.2 Private request contract

Use `POST https://ai-gateway.vercel.sh/v4/ai/language-model`. The following values describe the protocol exercised in the probes.

| Element | Value |
| --- | --- |
| Authentication | Use the selected member with the Bearer scheme and send `ai-gateway-auth-method` with value `api-key`. |
| Protocol | JSON, `ai-gateway-protocol-version: 0.0.1`, `ai-language-model-specification-version: 4` |
| Model | `ai-language-model-id` set to the primary ID, `ai-language-model-streaming: false` |
| Prompt | One user message with a text part. Ask for one invocation of the single named tool with the JSON-encoded target, followed by a minimal acknowledgment. Treat model text as untrusted. |
| Tool | One provider tool. Set `type` to `provider`, `id` to `gateway.<name>`, and `name` to `deepseek_search` or `deepseek_fetch`. Put pinned parameters in `args`. |
| Controls | `toolChoice.type = "required"`, `maxOutputTokens = 3072`, `providerOptions.gateway.has = ["tool-use"]`, `providerOptions.gateway.models` contains the backup only. |

Use the tested token ceiling to allow reasoning before the call. A token ceiling cannot guarantee a particular price. The tool configuration is authoritative even though the prompt contains the same target.

| Effective input | Vercel tool arguments |
| --- | --- |
| Search | Set `query` exactly and pin `needContent=false` to preserve metadata mode. Map an eligible `ori_question` to `oriQuestion`. Forward explicit integer `count` in 1–50 and supported `localization` as the search tool permits. |
| Fetch | Set `url` to the exact normalized target. The current tool accepts no additional Fetch fields. |

Do not merge arbitrary native fields into the Vercel envelope or silently discard incompatible options. Reject unsupported values on this member before network I/O. Native members keep their existing parameter behavior.

### 6.3 Private response contract

1. Require an object with a `content` array. Find one server-executed `tool-call` and its single successful `tool-result` by matching nonempty `toolCallId` and expected `toolName`. Require `providerExecuted=true` on the call. Reject contradictory execution flags, conflicting calls, tool errors or failed results. Ignore text and reasoning parts regardless of order.
2. Read the call's structured input, decoding its JSON string form if necessary. Require exact equality of the returned `query` or `url` with the target sent. Reject missing, malformed or changed targets. Never parse assistant text as a substitute.
3. Read only the matched part's `result` object. Search uses its `results` array, including a legitimate empty array. Fetch uses its nonblank UTF-8 page `content`. The result is tied to the requested page by the call ID and target. A Fetch result does not have to repeat the URL.
4. Return to the current native parser. Search yields `KeywordSearchHit` values with summary or snippet as abstract input and genuine page text only in `raw_content`. Fetch yields `URLFetchCandidate(raw_content=body, content=body)`. Never publish a Vercel envelope, model identity or routing metadata in these results.

### 6.4 Evidence and limits

Direct HTTP feasibility checks on 2026-12-22 used public inputs. Both listed models returned matching Search and Fetch pairs. Each successful standalone check reported one tool invocation at USD 0.00075. A deliberately missing primary produced recorded failed attempts followed by a successful Search on Flint and, in a separate probe, a successful Fetch on Nemotron. A missing model header returned HTTP 400. These checks exercised the wire protocol independently of repository code. They do not establish an uptime guarantee or constitute implementation acceptance.

Vercel lists each DeepSeek operation at USD 0.75 per 1,000 billable calls. Model tokens, including tool context, are priced separately. An accepted upstream operation can incur costs even if the gateway later rejects the data. The current USD 5 monthly free tier covers eligible models only. The user must review availability and pricing when maintaining the tuple. Failed-model warnings cannot detect a price change on a successful request.

Disclose the trial-only fallback and data exposure in the opt-in example and documentation. The prompt, target and tool output can reach Vercel and the serving model provider. NVIDIA logs prompts and outputs on its free endpoint. Keep sensitive, production and business-critical use off this trial route.

### 6.5 Implementation footprint

| Area | Expected files relative to the worktree |
| --- | --- |
| Production | Modify `src/agent_search_gateway/providers/web/deepseek.py`. Add `src/agent_search_gateway/providers/web/_deepseek_vercel.py`. Bind the active-member hook in the existing `providers/defaults.py` entry. |
| Dedicated tests | Add `tests/providers/web/test_deepseek_vercel.py`, `tests/acceptance/test_deepseek_vercel.py` and `tests/integration/test_live_deepseek_vercel.py`. |
| Examples and guidance | Update `config.example.toml`, `README.md`, `docs/public-interface.md`, `docs/provider-rate-limits.md` and `CHANGELOG.md`. |

### 6.6 References reviewed on 2026-12-22

- [DeepSeek Search](https://api-docs.deepseek.com/api/search/) and [Fetch](https://api-docs.deepseek.com/api/fetch/). The native reference now permits longer queries. The current adapter and Vercel tool use the 128-character bound. Changing native limits is outside this issue.
- [Vercel search and fetch tools, parameters and billing](https://vercel.com/docs/ai-gateway/models-and-providers/web-search), [model fallbacks](https://vercel.com/docs/ai-gateway/models-and-providers/model-fallbacks) and [gateway pricing](https://vercel.com/docs/ai-gateway/pricing).
- [Gateway SDK transport](https://github.com/vercel/ai/blob/main/packages/gateway/src/gateway-language-model.ts) and [tool result reference](https://ai-sdk.dev/providers/ai-sdk-providers/ai-gateway). The SDK protocol is an internal compatibility dependency.
- [Flint v1.1](https://vercel.com/ai-gateway/models/recursive/flint-v1.1) and [Nemotron 3.5 Lightning Free usage restrictions](https://vercel.com/ai-gateway/models/nvidia/nemotron-3.5-lightning-free).
