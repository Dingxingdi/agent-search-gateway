# Testing alphaXiv and Epochal

Approved · 2026-12-19 · [Approved architecture](../architectures/20261219-alphaxiv-epochal.md) · [Approved error handling](../error-handlings/20261219-alphaxiv-epochal.md) · [Issue #57](https://github.com/Dingxingdi/agent-search-gateway/issues/57)

## 1. Acceptance criteria

A user who keeps the current configuration should see the same request counts, selected providers, result ordering and cache behavior. Enabling a new operation should send exactly the documented inputs to its own endpoint. The tests must prove when each upstream tool runs, when it stays idle and what survives a partial failure.

Use the existing fixtures, mock transports, temporary runtime paths, real provider registries and public clients. Exercise the concrete adapters through `HttpExecutor`. Record requests at the transport boundary and compare them with independent expectations. Keep credentials synthetic, default test runs offline and existing providers' assertions intact. Use events and controlled clocks for concurrency, retries and timeouts.

## 2. Registration and configuration

Check membership and order before comparing counts. Append new registrations and keep every old capability and relative position. Web alphaXiv is Fetch-only. Academic alphaXiv and Web Epochal each supply one Search operation. A second tool within one academic invocation never creates another public provider.

| Inventory | v10.0.0 | With the two providers |
|---|---:|---:|
| Web registrations | 31 | 33 |
| Academic registrations | 7 | 8 |
| OA resolvers | 1 | 1 |
| Web Search / Web Fetch capabilities | 29 / 24 | 30 / 26 |
| Web and academic operation cases | 60 | 64 |
| Search operations × three input combinations | 36 × 3 = 108 | 38 × 3 = 114 |
| Unique names in the rate reference | 38 | 40 |
| Operation rows in the cost reference, including OA | 61 | 65 |
| Example Web registrations / total template operations | 29 / 57 | 31 / 61 |

Extend `tests/support/provider_option_cases.py`, `search_input_cases.py` and the existing inventory checks. The current academic test helper unpacks a single request. Give alphaXiv a focused recorder that distinguishes tool names at the same path and matches each reply to its request ID. Preserve single-request assertions for other academic sources and existing branch tests for Zhihu and Baidu Qianfan. Keep the 37 historical v9 option checks unchanged.

- Resolve the original configuration and the updated example without either new environment variable. All new capabilities start disabled. Verify the old enabled set, Fetch order, endpoint settings, proxies and limits.
- Enable each registration alone, both alphaXiv registrations together, and all four Epochal switch combinations. Assert that Fetch-only alphaXiv needs no discovery setting, and `web:alphaxiv` cannot select Search. A bare `alphaxiv` and `academic:alphaxiv` each reach the same single academic registration. Check overlap rejection, repeated entries and `include_others`.
- Use independent credential arrays for alphaXiv Search and Fetch, including a shared environment reference. Verify separate reservations and limits. Verify a single Epochal pool for its two Web operations. A missing active reference fails configuration. Only an explicitly configured keyless value selects that service. Check that start and doctor add zero new upstream probes.
- Exercise the existing omitted, configured, request override, synthetic and protected option cases. Where an operation has no tunable fields, assert rejection of unsupported fields and unchanged fixed arguments. Send a fresh request after an override and verify no value leaks to another entry, branch, member or operation.

## 3. Search requests and results

### Inputs and call counts

Use `["RAG", "open-domain QA"]` and the question `Which RAG methods improve open-domain QA?` with both providers enabled. Count tool calls by name independently from physical HTTP attempts. The following counts assume one entry per provider and no retries.

| Input | Lookup calls | Discovery calls | Epochal Search calls | Expected arguments |
|---|---:|---:|---:|---|
| Keywords | 1 | 0 | 1 | Both requests use the single expression `RAG open-domain QA`. |
| Question | 0 | 0 | 1 | Epochal uses the question. alphaXiv consumes no reservation. |
| Both | 1 | 1 | 1 | Lookup uses the expression. Discovery receives the two-element array, question and configured difficulty. Epochal uses the question. |
| Neither | 0 | 0 | 0 | The daemon reports `empty_query`. |

Repeat with a single multiword term, literal quotes, operators, Unicode, repeated keywords, inner whitespace and a supplied question equal to the joined terms. Assert that the normalized array survives binding. Check exact outbound arguments, including omission of optional fields. No discovery settings reach lookup. No generated query, translation, content download or Fetch LLM work occurs during Search. With only alphaXiv selected and only a question, expect `no_search_providers` and no file.

### alphaXiv

- Exercise the real MCP decoder with JSON and SSE fixtures. Verify POST to the configured endpoint, Bearer authentication using a sentinel, protocol revision, the RPC method, distinct request IDs and the exact tool arguments. Use the original keyword order. Disallow injected tool names, credentials, transport metadata and overrides of core inputs.
- Check effort values 1, 5, 10 and a finite in-range fractional value. Reject booleans, non-finite values, strings, out-of-range values and a missing active setting. Cover the documented priority choices, invalid dates, a leap day, equal bounds and bounds reversed by a request overlay. A malformed last entry, even an ineligible one, leaves all upstream counters and the writer untouched.
- Hold both branches until both have started. Release them in both orders. Require identical discovery-first output before aggregation. Cover hits, verified empty replies and failures in both directions, including one empty success plus one error. A successful sibling prevents replay on another credential. When both fail, exercise failover and exhaustion.
- Verify that a correct paper ID and link survive version normalization. Keep opaque source IDs local. Reject unusable records individually. Confirm that an ordinal never becomes an identifier and an abstract preview never becomes a full abstract. Exercise result-local handles reused across independent searches.
- Reject malformed JSON, a mismatched or missing ID, conflicting terminal replies, an incomplete SSE frame, invalid UTF-8, an unsupported content block, RPC errors and `isError=true` alongside plausible text. Separate notifications from the reply. Check a valid response at 8 MiB and failure one byte over, including streamed overflow. Reject a changed unrecognized layout. Pin verified no-match formats separately for each tool.

### Epochal

Capture POST requests to `/v1/search` with the configured authentication header. Check queries of 1, 1,000 and 1,001 characters. The last case sends no Epochal request and leaves another successful provider intact. Check result counts 1, 10, 11 and 20, snippet limits 1 and 10,000, both neighboring invalid values and boolean rejection. Ensure omission sends no tuning values. Reject `include_text` and core query overrides.

Test a valid empty list, mixed good and malformed items, all rejected items, missing results, a declared error and a malformed root. Preserve ranking, snippet-to-title fallback, URL handling and existing batch failure behavior. Reject extra Web body admission from snippets or incidental upstream text. Assert one native JSON decode per response even with diagnostics enabled.

## 4. Fetch eligibility, validation and fallback

Use a fresh store for each independent case. Put alphaXiv first, then a general Fetch provider. Instrument eligibility, credential selection, waits, rate permits, HTTP sends, body validation and URL state. Repeat with an already admitted landing URL, a direct Fetch without Search and a link discovered by a different provider.

| Target or condition | Required observation |
|---|---|
| `https://arxiv.org/abs/1706.03762`, `https://arxiv.org/pdf/1706.03762`, `https://www.alphaxiv.org/abs/1706.03762` | Each can select alphaXiv. Only `url` and the Boolean `fullText=true` reach `get_paper_content`. |
| Versioned arXiv link, including `/pdf/1706.03762v2.pdf` | The requested version survives upstream preparation. The original normalized URL remains the cache key. |
| Publisher PDF, DOI link, ordinary page, lookalike host, userinfo, unexpected port, extra query data, encoded separator or unrelated route | Zero alphaXiv reservations, waits, permits, requests and probes. The ordinary provider can still serve the original URL. |
| Only alphaXiv enabled, with an unsupported valid URL | `no_url_fetch_providers` when a body is required. The URL remains retryable. |
| Ready or unavailable record | Preserve existing state and avoid upstream dispatch. Invalid options still fail before reuse. |
| Earlier provider already accepted, or alphaXiv unavailable while a later pool is ready | Respect normal priority and readiness. URL eligibility alone never forces a call. |

Test `fullText` overrides of both true and false in configuration and per-request options. Both are rejected. A verified no-paper or no-text message, malformed result or blank body advances through the normal fallback path. A genuine paper containing similar words retains its text. Do not accept an AI report as a substitute or silently request another format.

For Epochal, verify `/v1/fetch`, a single URL, the exact explicitly supplied `max_characters` and its omission. Test 1 and 1,000,000, out-of-range values and booleans. A valid live, cached, stale or truncated success provides readable content and keeps the requested URL key. Test HTTP 200 with `status=error`, including a deceptive content field and an inner 5xx. No inner status starts an HTTP retry. Unknown status, invalid content and page errors never reach the Judge or the body store.

For both providers, verify preservation of the returned text in both candidate fields, no redundant cleaning of ready-to-read text, and the normal Judge and safety checks. Exercise rejection followed by success, execution-only exhaustion and subsequent retry, semantic rejection followed by exhaustion, safety rejection and an exhausted LLM stage. Preserve singleflight leadership, focus summaries, per-URL serialization and cancellation cleanup. Returning an unavailable message must never count as a successful live body read.

## 5. End-to-end behavior, cost and privacy

1. Add a compact scenario to the existing unified acceptance harness. Drive the same request through the installed CLI and MCP using an isolated daemon and mock upstreams. Combine both alphaXiv tools, an arXiv hit for the same work, a unique paper and Epochal Web results. Include a landing URL duplicate and a unique Web hit. Assert the exact ordered JSONL bytes, merged source list and identifiers, complementary metadata, and suppression of only the duplicate Web row. Reverse completion order and compare. Verify normal OA enrichment and recoverable OA failure, landing-only admission and separate PDF Fetch.
2. Cover mixed failures, all-empty success and complete execution failure. Check the zero-byte success file, absence of files on failure, lack of admission from failed batches and recovery of the next request. Leave unrelated LLM, Agent, You.com, Valyu and other provider cases unchanged.
3. With controlled timers and a recording transport, verify eligible timeout, HTTP 408, 429 with valid and malformed `Retry-After`, and 5xx recovery. Test terminal 400, 401, 402, 403 and 422 without same-member retries. Count a two-tool Search as one logical reservation and two first attempts. A retry of one branch consumes one additional permit. Repeated entries, another credential or Fetch fallback can add requests. No silent change of arguments, credential mode or model may reduce an error to a success.
4. Cancel while a sibling is waiting, reading SSE or backing off. Assert that pending branches and waiters settle, incomplete bodies are discarded, reservations return and no further attempt starts. A subsequent valid request must still succeed.
5. Use distinct synthetic markers for inputs, credentials, options, raw provider errors and body text. Inspect DEBUG events, partial-failure diagnostics, exception chains and public error output. Confirm safe classifications and counts survive, while sentinels and body previews stay out of diagnostics. Inspect normal successful output separately because the user is entitled to the requested content.

## 6. Documentation acceptance

- Exercise the actual template and README commands against mock transports. In `tests/docs/test_documented_config.py`, uncomment each new suggestion in isolation. Compare the parsed TOML, captured outgoing fields, unaffected operations and credential arrays. For alphaXiv discovery examples, supply both inputs through binding. Record requests by MCP tool and ID because the endpoint path alone cannot separate them.
- Assert that active native settings in the example contain exactly the required Linkup depth and alphaXiv difficulty. Preserve all previous commented choices. Prove that setting the example effort to another valid value takes effect and omission on enabled academic alphaXiv fails. Prove that no optional Epochal field is silently inserted.
- Check the capability lists, selectors, disabled defaults, priority example, protected fields and migration notes in the README, public-interface guide, sample and unreleased changelog. Check dated source links and the four added operation rows in the rate and cost reference. Keep one rate-reference entry for the two alphaXiv namespaces.
- Review the guidance against [alphaXiv MCP](https://www.alphaxiv.org/docs/mcp), [Epochal Search](https://docs.epochal.com/docs/search), [Fetch](https://docs.epochal.com/docs/fetch), [pricing](https://docs.epochal.com/docs/get-started/pricing), [keyless access](https://docs.epochal.com/docs/get-started/keyless) and [rate limits](https://docs.epochal.com/docs/get-started/rate-limits). Distinguish the number of tool calls from assistant quota units. Check the ten-result price threshold, an above-threshold example, cached versus failed reads, per-IP and organization limits, and the possibility of additional LLM and retry costs. Avoid freezing changing prices in Python assertions.

## 7. Verification and evidence

### Recorded pre-change baseline

On 2026-12-19 the following focused run completed on `a630a16` (v10.0.0) with CPython 3.12.3 in the design worktree. All 1,827 tests across 20 files passed in 15.89 seconds. No implementation changes or live provider calls were part of that run. The uv offline switch presumes a populated dependency cache.

```bash
WEB_SEARCH_RUN_INTEGRATION=0 UV_PROJECT_ENVIRONMENT=.venv uv run --offline --locked --group dev --extra mcp python -m pytest -q --tb=no --disable-warnings \
  tests/unit/test_config_provider_options.py \
  tests/providers/test_registry.py \
  tests/providers/academic/test_registry_defaults.py \
  tests/providers/test_search_input_matrix.py \
  tests/providers/test_provider_options.py \
  tests/providers/test_bounded_http_executor.py \
  tests/providers/web/test_youcom.py \
  tests/runtime/test_provider_defaults.py \
  tests/runtime/test_provider_options.py \
  tests/orchestrators/test_search_plan.py \
  tests/orchestrators/test_paper_search_pipeline.py \
  tests/orchestrators/test_url_fetch_admission.py \
  tests/orchestrators/test_url_fetch_flow.py \
  tests/orchestrators/test_url_fetch_singleflight.py \
  tests/scheduler/test_fetch_capacity.py \
  tests/scheduler/test_fetch_outcomes.py \
  tests/observability/test_provider_option_privacy.py \
  tests/docs/test_documented_config.py \
  tests/acceptance/test_unified_search.py \
  tests/acceptance/test_provider_options.py
```

### Implementation checks

Add failing cases for the new behavior before changing production logic. Record the initial failures and their causes. Repeat the focused run with the new tests included, then run the repository checks in the task worktree. The full suite must collect the provider-specific tests even when no live credentials exist.

```bash
uv sync --locked --all-groups --extra mcp
uv run --locked --extra mcp ruff format --check src tests scripts
uv run --locked --extra mcp ruff check .
uv run --locked --extra mcp mypy src tests scripts
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q
uv run --locked --group docs --extra mcp python scripts/build_docs.py
```

### Opt-in live checks

Keep real calls behind the existing `WEB_SEARCH_RUN_INTEGRATION=1` switch in the targeted integration tests. Use a temporary configuration, isolated runtime paths, one intended credential per operation, one attempt, bounded timeouts and no unrelated providers. Use fresh URL state. Do not start or stop the user's existing daemon.

| Probe | Evidence of a usable result |
|---|---|
| Combined alphaXiv Search with a named method and a precise question | Observe one lookup and one discovery with the correct arguments. Record both branch outcomes independently. One surviving branch cannot prove that the other works. |
| alphaXiv Fetch of a known public arXiv paper | Verify the actual selected tool, `fullText=true` and usable paper text beyond the landing-page abstract. |
| Epochal Live Search | Observe one native request within the first result tier and at least one admitted URL with usable metadata. |
| Epochal Live Fetch | Observe one native read of a public page with successful status and usable Markdown. Record whether the source was live, cached or stale. |

The initial smoke set targets five tool or REST operations before any protocol setup or Fetch LLM work. Verify the actual MCP exchange and obtain sanitized examples of valid, empty and missing-body replies during implementation. Where a real example is unavailable, label the relevant format unverified. Avoid repeatedly calling a service to obtain a particular response. No load testing, artificial quota exhaustion or retrying a billing failure to obtain a pass.

Report revision, commands, platform, pass/fail/skip counts and remaining gaps. For live evidence record only safe operation names, timings, attempt counts, status classes, parsed counts or body lengths and cleanup outcomes. Missing credentials, upstream refusal, exhausted allowance, unexpected schema or an empty result on a positive probe need explicit reporting. Keep mock coverage, real provider evidence and remote CI status separate.
