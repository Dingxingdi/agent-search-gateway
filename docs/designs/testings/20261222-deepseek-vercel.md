# Testing — DeepSeek through Vercel AI Gateway

**Approved · 2026-12-22 · Base `0382b69` · [Issue #98](https://github.com/Dingxingdi/agent-search-gateway/issues/98)**

This specification covers the [architecture](../architectures/20261222-deepseek-vercel.md) and [error handling](../error-handlings/20261222-deepseek-vercel.md). The [native DeepSeek tests](20261213-deepseek.md) remain the compatibility baseline. The HTTP probes recorded in the architecture establish protocol feasibility only. Acceptance requires exercising the implemented adapter.

## 1. Scope and isolation

The main regression case is a successful Search or Fetch on the backup model. The user must receive the verified result and a warning about the failed primary. Prove both outcomes with one recorded outbound request. Independently exercise HTTP retries and credential changes so their cost and log records are distinguishable.

| Dedicated file | Boundary | Evidence |
| --- | --- | --- |
| `tests/providers/web/test_deepseek_vercel.py` | Real adapter, recording requester and real HTTP executor over mock transport | Wire contract, pairing, native parser parity, diagnostics and physical sends |
| `tests/acceptance/test_deepseek_vercel.py` | Real configuration, private daemon, CLI and runtime with mocked upstreams | Selection, credentials, stored results, Fetch state and cleanup |
| `tests/integration/test_live_deepseek_vercel.py` | Two separately selectable, opt-in adapter calls | Real Search and Fetch over the configured Vercel route |

Keep Vercel fixtures local to these files. Reuse existing HTTP recorders, runtime helpers, logging capture and manual clocks. Construct synthetic messages independently of production builders and use distinct markers for the expected result, assistant text, reasoning, secrets and rejected data. Reject unplanned destinations in every mock. Default collection and offline runs must need no provider credentials or network.

## 2. Route and request contract

Use the registered DeepSeek factory and `RecordingJsonExecutor` for request assertions. Check actual method, destination, headers, parsed JSON, local options and send count. Do not compare a request with a second call to the builder under test.

| Case | Required observation |
| --- | --- |
| Exact HTTPS origin, mixed-case host, optional root slash or explicit 443 | Only `POST https://ai-gateway.vercel.sh/v4/ai/language-model`. No startup, catalog or SDK request. |
| Reserved host with HTTP, userinfo, nondefault port, non-root path including `/v1`, query or fragment | Active construction fails with sanitized `CONFIG_ERROR`. Zero sends. |
| Official origin, custom prefix, near-match host or a Vercel string in a different origin's path | Preserve native suffixes `/v1/tools/search` and `/v1/tools/fetch`, authentication and native fields. No model headers, envelope or added `need_content`. |
| Both operations on Vercel | Exactly the selected member's Bearer credential. Check `ai-gateway-auth-method` is `api-key`, protocol `0.0.1`, specification `4`, non-streaming mode and disabled body previews. |
| Model selection | Header `ai-language-model-id` selects `recursive/flint-v1.1`. The only backup in `providerOptions.gateway.models` is `nvidia/nemotron-3.5-lightning-free`. Require exactly `["tool-use"]` in `has`, required tool choice and 3,072 output tokens. |
| Prompt and arguments | Exactly one user message, one named provider tool and the matching `gateway.deepseek_search` or `gateway.deepseek_fetch` ID. Quotes, Unicode and instruction-like text survive JSON encoding as data. Verify the pinned target independently of prompt wording. |

### Search

- Exercise keyword preference, question-only fallback and a distinct original question. Check the 128 and 129 character boundaries for both inputs. Keep a valid query intact when the secondary question is too long. Omit duplicate or absent context. Preserve option privacy.
- Accept nonblank queries of 1 through 128 characters. Reject blank and overlong queries before dispatch. Verify exact `query`, eligible `oriQuestion` and explicit `needContent=false`. Absent optional arguments stay absent.
- Check effective provider and request options, including integer `count` values 1 and 50 and supported `localization`. Reject 0, 51, booleans, fractional and string counts, invalid localization and unmappable options. Protected fields retain existing validation. No override may inject a model, prompt, tool or routing field.

### Fetch

- Pass the exact normalized URL as the sole argument, including legitimate `@` characters in the path or query. Exercise normalized lengths 8,192 and 8,193 and userinfo, including an empty userinfo component.
- Reject overlong targets, userinfo and unsupported effective options before sending. For either operation, a member-local validation failure consumes no HTTP permit, emits no model warning and leaves eligible alternatives available.

## 3. Trust only the paired result

Parameterize the common envelope cases over Search and Fetch. Surround a valid pair with misleading text and reasoning, vary part positions, and test both object and JSON-string call inputs. Match the exact target and tool name with a shared nonblank call ID and `providerExecuted=true` on the call.

| Change to a known good response | Required observation |
| --- | --- |
| Supply the identical inner object directly to native DeepSeek and inside the Vercel pair | Equal typed hits or Fetch candidates, ordering, text and candidate counts. No model output or routing fields leak through. |
| Omit the pair, return only plausible JSON in text, truncate mid-call or supply a tool error | One failed operation. No result, local replay or text fallback. |
| Wrong tool, absent or mismatched ID, missing execution proof, contradictory flag, duplicate call or competing result | Reject the entire operation, even when one result looks usable. |
| Malformed input, changed query or a different URL resolving to a similar page | Reject before admission. Never repair the mismatch using output text. |
| Truncate only trailing assistant prose after a complete valid pair | Preserve the verified result. |
| Search returns an empty array, mixed rows or all rejected rows | Keep native empty success, valid siblings, rank and rejection counts. Verify summary preference, snippet fallback and genuine page content only in `raw_content`. |
| Fetch returns plain text or Markdown without a URL | Preserve the original UTF-8 body in both candidate fields, including whitespace. |
| Inner error alongside data, missing results array, blank, mistyped or unencodable Fetch content | Reject with the existing member failure. No synthetic empty result or cached page. |

## 4. Model warnings, retries and privacy

Use `HttpExecutor`, `httpx.MockTransport`, a controlled clock and the existing response decoding spy. Count physical sends, quota admissions and events separately. Inspect structured warnings by event and stage, independent of log formatting. Decode each outer JSON response once in the production path.

| Recorded sequence | Expected evidence |
| --- | --- |
| Flint succeeds, or a valid response omits routing details | One send and normal output. No inferred failure. |
| Flint fails with empty provider attempts, Nemotron succeeds | One send, one permit, valid output and one `vercel_model_failed` WARNING naming Flint, the observed backup, `model_unavailable` and `action=review_model_list`. |
| A failed entry has multiple provider attempts, including 200 then 400 | One model warning with `model_request_rejected`. No duplicate from the parser. |
| Nested 429 or 503 followed by success under HTTP 200 | Correct rate-limit or transient warning. No HTTP retry or shared cooldown. |
| Both model entries explicitly fail under HTTP 400 | Two warnings in order, including the last failure with no invented next model. One physical send. Normal terminal member failure. |
| Successful HTTP response, failed primary and unusable final tool result | One model warning plus one `vercel_tool_failed` warning. Verify the local reason for a missing result, tool error, ambiguous pair, target mismatch or invalid payload. No additional model request. |
| Unknown slug, malformed status, absent boolean outcome or damaged routing metadata | Emit `unknown` for an unrecognized failed identity, use a safe generic reason for inconclusive evidence and skip unproven failures. Preserve valid data. |
| Outer 429 with a valid retry delay followed by success | Respect the shared key gate, including a sibling operation on that key. Two sends and two admissions. Preserve any observed model warning from the first response. |
| Outer 408, 5xx, timeout or transport failure | Existing bounded retries and per-send admission. Verify exhaustion. No attribution to a model without evidence. |
| Redirect, 400, 401, 402, 403, 404 or malformed JSON on 200 | No redirect or same-member retry. Preserve status errors and the distinct `PROTOCOL_ERROR` for undecodable JSON. |

Inject a failing diagnostic callback and verify the underlying outcome is unchanged. Cancellation must propagate. Inspect structured records and the complete formatted debug output, including error paths. Check that the new warnings have the expected stage, provider, safe scalar fields and no exception trace. Exercise ordinary and private options. Exclude secret markers, headers, prompts, input URLs, queries, page text, generated content and untrusted error fields from diagnostics and public errors. Use temporary paths for any log files.

## 5. Runtime acceptance and removal

Reuse the private daemon and temporary `RuntimePaths` approach from `tests/acceptance/test_deepseek.py`. Route every external dependency through mock transport, including Fetch post-processing. Inspect the ordered requests, CLI result files and URL records independently.

1. **Opt in.** Prove the example still disables both DeepSeek interfaces and defines one native credential when only the enablement switches change. With both switches off, require no secret. With only the Vercel member enabled, require only its chosen provider key. Test a missing key, Web only, Fetch only, both and explicit `--provider deepseek` selection. A disabled interface sends nothing.
2. **Search then Fetch.** A fallback success yields ordinary Search rows. Metadata alone never starts Fetch. An explicit Fetch goes through judgment and safety and a repeated ready URL reuses cached data. A genuine Search body accepted by the judge avoids retrieval. Rejecting it permits normal Fetch. Assert no envelope, model prose or warning in user results.
3. **Fallback boundaries.** Give native and Vercel members distinct secrets. Exercise both orders with the first member failing. Check the exact destination and credential of every request. A valid empty Search stops rotation. Preserve a successful peer in plan order on exhaustion and return `ALL_PROVIDERS_FAILED` only when every call fails.
4. **State and cleanup.** A mismatched Fetch result never enters the store as content. Execution exhaustion leaves the URL retryable. Verify a later success, semantic rejection and a post-processing failure without replaying the tool. Cancel an in-flight operation and prove a later request can acquire the same key and URL. Close the daemon and clients.
5. **Removal.** Reconfigure the same provider for a custom native origin and rerun both operations with no Vercel requirements. Review the diff against architecture §6.5. The only production change outside the DeepSeek adapter and its private helper is the `transport_kind` binding in the existing DeepSeek registration. Verify `doctor` and startup reject an invalid second active member and skip the origin check when both interfaces are off. Preserve the shared resolver and registry APIs, executor, logging, CLI, MCP, dependencies and lockfile. Leave the native suites independent of the private helper.

## 6. Opt-in live checks

Use the worktree's `config.example.toml` through `tests/support/live_config.py`. Call `build_live_config` for `deepseek` and just `web` or `fetch`, with one attempt. Override only the selected member's origin and key reference for Vercel. Bind `direct_adapters` to the observed HTTP client and pass the resolved options. Do not load a personal provider configuration, require a native DeepSeek key or call a live postprocessor.

- Gate each live test on `WEB_SEARCH_RUN_INTEGRATION=1` and a nonblank `AI_GATEWAY_API_KEY`. Skip before sending when either is missing. Collection must never read the key or open a client.
- Use public, non-sensitive inputs such as a Python documentation query and `https://example.org/`. Each test allows one outbound POST. Before sending, independently verify the exact destination, operation, selected credential, target, tool and two-model order. Block additional sends and redirects. Use explicit checks that remain effective under Python optimization. Close the client on all exits and bound the test duration.
- Verify a completed response and a matching server-executed pair independently of the production extractor. Require at least one usable Search hit traceable to a returned row and a nonblank Fetch body matching the received page. Use counts and in-memory comparisons. Do not depend on rank, exact page wording, the primary succeeding, an exact price or mandatory routing metadata.
- Exercise the live guards offline with a synthetic transport, including absent opt-in, missing key, wrong host, attempted second send and plausible assistant-only output. Keep these tests in the dedicated files with no external traffic.
- Report Search and Fetch separately. Capture only safe status, attempt count, result count or byte length and observed known model outcomes. Distinguish a skip, blocked dispatch, upstream rejection, timeout and contract failure. Never print raw payloads or secrets, including in assertion failures.

The two live operations can spend credits even with free models. A single outbound request can contain multiple upstream attempts. Keep forced model failures and retry scenarios offline. Review trial privacy and current pricing before using real data. A successful probe cannot establish that a model is still free.

## 7. Verification after implementation

Run from the task worktree. Start with the dedicated files and the unchanged native tests, then run the repository checks. Keep live access off during both offline suites.

```bash
uv sync --locked --group dev --extra mcp
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q \
  tests/providers/web/test_deepseek.py tests/providers/web/test_deepseek_vercel.py \
  tests/acceptance/test_deepseek.py tests/acceptance/test_deepseek_vercel.py \
  tests/integration/test_live_deepseek_vercel.py \
  tests/unit/test_deepseek_live_evidence.py tests/unit/test_live_config.py
uv run --locked --extra mcp ruff format --check src tests scripts
uv run --locked --extra mcp ruff check .
uv run --locked --extra mcp mypy src tests scripts
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q
uv run --locked --group docs --extra mcp python scripts/build_docs.py
```

For the two real operations, select just the dedicated file and the live test names.

```bash
WEB_SEARCH_RUN_INTEGRATION=1 uv run --locked --extra mcp pytest -q -rs -s \
  tests/integration/test_live_deepseek_vercel.py -k 'test_live_deepseek_vercel_search or test_live_deepseek_vercel_fetch'
```

Check the example, README, public interface, rate limits and changelog for consistent opt-in, billing and fallback guidance. Record offline results, native regressions, documentation checks and each live outcome separately. Report skips and blockers explicitly. Neither a mock success nor a skipped real call establishes live compatibility.

## 8. Implementation probe record

The [contributor's report for PR #160](https://github.com/Dingxingdi/agent-search-gateway/pull/160) records the two opt-in adapter probes below. The maintainer did not repeat these billable calls during review.

| Probe | POSTs | HTTP | Observed model | Match against the paired tool result |
| --- | ---: | ---: | --- | --- |
| Search | 1 | 200 | `recursive/flint-v1.1` | 5 hits matched returned rows |
| Fetch | 1 | 200 | `recursive/flint-v1.1` | Both candidate fields matched the 1,300-byte UTF-8 body |

The [probe code](../../../tests/integration/test_live_deepseek_vercel.py) verifies the tool name, execution flag, call ID and target independently of the adapter. The command in §7 prints the safe per-operation measurements when explicitly enabled. Counts and page length can change. The tests compare the current results with their own responses.
