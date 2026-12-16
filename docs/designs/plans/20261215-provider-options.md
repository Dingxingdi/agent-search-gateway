# Provider-Specific API Options Implementation Plan

**Goal:** Let users set native defaults per provider operation and override them per CLI or MCP request while preserving selection, credentials, result contracts and URL reuse.

**Architecture:** [docs/designs/architectures/20261215-provider-options.md](../architectures/20261215-provider-options.md)

**Error handling:** [docs/designs/error-handlings/20261215-provider-options.md](../error-handlings/20261215-provider-options.md)

**Testing:** [docs/designs/testings/20261215-provider-options.md](../testings/20261215-provider-options.md)

---

## Scope and starting point

Implement [#131](https://github.com/Dingxingdi/agent-search-gateway/issues/131) in `design-provider-options-20261215`. The three approved designs are in commit `a0e113904f3a1d863bdedaeb76c82654ba9178a3` on application baseline `621b1c30fceb971f014e65bef407edf633821be2` (v7.2.0). All file paths refer to this worktree. Line ranges identify code at the baseline. Use the named symbols after earlier tasks move lines.

**Breaking change.** The approved architecture §1 supersedes the issue's original compatibility requirement for exactly 11 provider settings. Reject their old locations, including on disabled registrations. Keep required gateway fields, existing defaults and the wire meaning of each migrated value. Academic filters in the issue comment use native fields. Parallel `objective` is the first end-to-end example. No common filter language or API-specific CLI flags.

**Out of scope.** No changes to Agent, credentials as a source of native options, provider choice, quotas, new API calls, custom transports, output schemas or storage. [#143](https://github.com/Dingxingdi/agent-search-gateway/issues/143) owns content variants and [#139](https://github.com/Dingxingdi/agent-search-gateway/issues/139) owns refresh. A valid override can have no effect when a cached result wins or a different provider runs.

## Change map and order

| Tasks | Responsibility | Boundary to verify |
|---|---|---|
| 1–3 | Pure JSON, merge, protection and targeting in `src/agent_search_gateway/provider_options.py` | No registry, SDK, HTTP or config import. Public input becomes a map exactly once |
| 4–6 | Per-call privacy, policies, registration, resolution, Runtime and pooled forwarding | Only selected members get prepared fields. No native option becomes a constructor keyword |
| 7–10 | Four migrations, one provider at a time, with the corresponding config and fixture edits | All 11 old paths fail with instructions. Equivalent new TOML sends the old requests |
| 11–17 | Remaining Web and academic boundaries and the registry coverage test | 29 Web Search + 24 Web Fetch + 7 academic Search = 60 logical operations |
| 18 | OA defaults inside the shared resolver | Same public `resolve(doi)`, same normalized DOI cache |
| 19–20 | All-target search admission and Fetch before singleflight | A bad last target produces zero side effects. Different valid Fetch options can share a leader |
| 21–22 | Protocol-aware LLM overrides, byte fitting and private diagnostics | Preserve duplicate invocations, branch semantics and Fetch stages |
| 23–25 | NDJSON, daemon, CLI, MCP and real local frontend peers | Publish options only after the corresponding workflows can consume them |
| 26–28 | User documentation, failure and concurrency checks, repository verification | Migration, transport parity, privacy and regressions are demonstrable |

Follow the order above. The adapter rollout across Tasks 5–17 is one coordinated interface change. Keep each enabled policy and its adapter together. Run the complete typing gate after the last built-in is wired. Never ship a partially populated registry or a request field that can be silently ignored.

## Execution rules and baseline

Use the existing checkout. Before changing code, check its branch and unrelated edits, then run these commands from the worktree root. Use a worktree-local environment and temporary daemon paths. Keep tests offline by default.

```bash
git branch --show-current
git rev-parse HEAD
uv sync --locked --all-groups --extra mcp
export WEB_SEARCH_RUN_INTEGRATION=0
uv run --extra mcp python --version
uv run --extra mcp pytest -q
```

Expect the named branch, the implementation starting revision and the existing offline suite passing. The plan commit follows the spec commit. Record actual counts and any pre-existing failures. Re-export the integration flag in a new shell. Leave the installed user config, running daemon and release settings untouched.

For each task, introduce only its first named behavior, observe the specified assertion fail, implement that behavior and verify it. Repeat the five steps for each additional behavior or table row before moving on. Run an individual parameter ID first when a test is parameterized. A collection error, wrong fixture, unexpected network request or bad keyword call is not a useful red test. For a new interface, start with a meaningful assertion through an existing boundary or a contract assertion inside the test before calling the new interface. Keep already-passing baseline and acceptance checks as regressions. Do not break working behavior to manufacture a failure.

Use real `resolve_config`, registrations, `Runtime`, Unix sockets and HTTPX `MockTransport` wherever the boundary matters. Use recording executors only for focused call shapes. Snapshot nested inputs immediately. Handwrite the expected bodies, ordered query pairs, results and protected cases independently of production policies and encoders. Reject stray I/O. Use events, bounded waits, `ManualClock` and cleanup in `finally`. Never assert elapsed sleeps. Keep new test fixtures in the worktree and use only synthetic secrets.

## Internal contracts to keep consistent

These are proposed internal names. Use the existing Python 3.11 style and strict mypy settings.

| Name | Type and ownership |
|---|---|
| `NativeOptions` | `dict[str, object]` after recursive JSON validation. A single native object, with ordinary mutable copies only at owned boundaries |
| `OptionsMap` | `dict[str, NativeOptions]` keyed by exact alias. An absent request field becomes a fresh empty map |
| `OperationPolicy` | Adapter-owned defaults, protected path tuples and an optional pure validator for the effective object. A conditional default may be applied on the fresh owned object. No template or HTTP details |
| `OptionError` | Fixed local validation reason and optional trusted path tokens. Translate only at the owning boundary. Unexpected exceptions keep the internal-error path |
| `resolve_options(policy, configured, override) -> NativeOptions` | Check sources, recursively merge into fresh fields, then apply policy constraints. Never include core fields, credentials or wrappers |
| `compose_parameters(core, native) -> NativeOptions` | Deep disjoint union with an independent collision guard, including protected ancestors |
| `PreparedOptions` | Frozen carrier with `values: NativeOptions` excluded from repr and `private: bool`. The flag is separate from serialized parameters. Only built-in defaults means false. Nonempty new TOML or request fields mean true even when equal to defaults |
| `operation_policies` / `extra_body` | Registration mapping and resolved non-repr mapping, both keyed by operation. Keep `ResolvedCredential.options` and provider `.options` for their old integration settings |
| `prepare_options(operation, override) -> PreparedOptions` | Synchronous pure method on the eligible logical provider. Keep it separate from the physical member protocols. Bind validated config snapshots at assembly |
| `options` / `effective_options` | Workflow keyword `options: OptionsMap \| None = None` takes the canonical map. Member keyword `effective_options: PreparedOptions \| None = None` takes only one prepared slice. A missing member argument means built-in defaults |
| `LLMInvocation` | Keep `extra_body: Mapping[str, object]`. A trailing non-repr `options_supplied: bool = False` marks request overrides. Existing config-only invocation behavior is independent |

In the following tasks, omitted maps use the empty value only after distinguishing absence from a supplied JSON null. A frozen container does not freeze its children. Copy descendants on input and preparation, give each invocation an independent object and compose fresh outbound parameters on every member attempt.

### Task 1: Decode raw JSON strictly and bound each native object

**Files:**

- Create: `src/agent_search_gateway/provider_options.py`, `tests/unit/test_provider_options.py`
- Modify: `src/agent_search_gateway/protocol.py:129-146`
- Test: `tests/unit/test_protocol_codec.py`
- Docs: Error handling §4, testing U07–U08 and B06.

- [ ] **Step 1: Write the failing test**

Send the raw bytes `{"type":"keyword_search","query":"one","qu\u0065ry":"two"}` to `decode_request_frame`. Assert one `BAD_REQUEST` with neither input in its message, then decode a good frame. Repeat inside objects and arrays including the future options document. Test native-object validation with string and nonstring keys, whitespace, unpaired surrogates, booleans, dates, datetimes, times, NaN, Infinity, an overflowed exponent and serializer-rejected integers.

- [ ] **Step 2: Verify the expected failure**

```bash
uv run --extra mcp pytest -q tests/unit/test_protocol_codec.py::test_duplicate_escaped_request_key_is_bad_request
```

The current decoder silently takes the last query. The test must show that it returned a request instead of a safe error.

- [ ] **Step 3: Implement the smallest passing change**

```text
strict_json_loads(text) -> object
  reject repeated decoded names while iterating object_pairs_hook
  reject nonstandard constants and floats that overflow to infinity
  translate expected JSON, UTF-8, recursion and numeric conversion faults safely

validate_native(value) -> NativeOptions
  require a real object and count it as container level 1
  check key spelling is nonblank and keys and strings encode as UTF-8
  count containers in lists as well as objects before descending
  reject level 33, non-JSON types and non-finite or unencodable numbers
  return owned JSON containers without coercing types
```

In the socket codec, use the raw decoder on request frames only. Reuse it for CLI option text in Task 24. Keep response parsing independent. Check parser exhaustion without placing arbitrary source text or the parser exception in a failure. Test mixed arrays/objects at 31, 32 and 33 levels and exceptionally deep raw input. Transport and alias wrappers never consume the native depth allowance.

- [ ] **Step 4: Verify the change and run the full suite**

```bash
uv run --extra mcp pytest -q tests/unit/test_protocol_codec.py::test_duplicate_escaped_request_key_is_bad_request &&
uv run --extra mcp pytest -q tests/unit/test_provider_options.py tests/unit/test_protocol_codec.py &&
uv run --extra mcp pytest -q
```

Expect escaped duplicates to fail, 31/32 to pass, 33 to fail safely and a later frame to work. The full offline suite must pass.

- [ ] **Step 5: Refactor with tests green**

Keep raw parsing separate from validating an already materialized SDK object. Share finite-number and UTF-8 checks without using permissive JSON conversions. Rerun both checks below and expect both to pass.

```bash
uv run --extra mcp pytest -q tests/unit/test_protocol_codec.py::test_duplicate_escaped_request_key_is_bad_request && uv run --extra mcp pytest -q
```

### Task 2: Merge native layers and protect structural paths

**Files:**

- Modify: `src/agent_search_gateway/provider_options.py`
- Test: `tests/unit/test_provider_options.py`
- Docs: Architecture §§3 and 6, testing U01–U06 and U09.

- [ ] **Step 1: Write the failing test**

Use a synthetic policy with `{"tuning":{"age":600,"labels":["default"]}}`, config setting age to 3600 and request replacing labels with `[]`. Assert the exact dict and types. Mutate the result and repeat. Add separate tests for omitted and empty objects, new objects, object/scalar changes, zero, false, empty string, explicit null, arrays of objects and siblings reused across concurrent calls.

- [ ] **Step 2: Verify the expected failure**

```bash
uv run --extra mcp pytest -q tests/unit/test_provider_options.py::test_nested_override_retains_sibling_and_replaces_array
```

The current package lacks a resolver that can preserve the configured sibling while replacing the list. An in-test contract assertion may introduce the pure function without a collection import failure.

- [ ] **Step 3: Implement the smallest passing change**

```text
walk each supplied source before overlay
  reject secret or gateway controls and adapter paths even on equal values
  reserve an entire protected subtree and reject non-object ancestors
overlay(defaults, configured), then overlay(that copy, override)
  descend only into two objects, replace all other pairs with fresh values
apply the operation validator to the private effective object
recheck JSON, depth, representability and policy invariants
compose core with native by descending only through shared object parents
  on any real leaf collision raise a fixed internal error before I/O
```

Use exact tuple paths, including traversal of objects in lists. Check known credential, token, contact, endpoint, proxy, cookie and header aliases case- and separator-insensitively at their applicable locations. Include `api_key`, `apikey`, `x-api-key`, `token` and environment-reference controls. Forbid gateway strategy, quota, retry and routing overrides without banning legitimate native fields by substring. Protect semantic aliases and callbacks in local policies. Keep unrelated `query` leaves, native casing and literal dotted keys unless that encoder really interprets them as aliases. Never expand environment variables, open files or interpret actions.

Test collision with an intentionally missing declaration. This is an integration defect, outside ordinary validation and credential fallback. Reject replacing a protected ancestor with null, array or scalar. Allow an unprotected sibling. Run config validation on its own even if a later override would fix it.

- [ ] **Step 4: Verify the change and run the full suite**

```bash
uv run --extra mcp pytest -q tests/unit/test_provider_options.py::test_nested_override_retains_sibling_and_replaces_array &&
uv run --extra mcp pytest -q tests/unit/test_provider_options.py &&
uv run --extra mcp pytest -q
```

Expect deep copies, correct exact types, independently invalid layers rejected and an undeclared core overlap blocked before sending. The full offline suite must pass.

- [ ] **Step 5: Refactor with tests green**

Keep the module standard-library-only. Distinguish the fixed internal collision from user-facing OptionError. Do not treat a key allowlist as upstream API validation. Rerun both checks below and expect both to pass.

```bash
uv run --extra mcp pytest -q tests/unit/test_provider_options.py::test_nested_override_retains_sibling_and_replaces_array && uv run --extra mcp pytest -q
```

### Task 3: Normalize public input once and validate canonical targets separately

**Files:**

- Modify: `src/agent_search_gateway/provider_options.py`
- Test: `tests/unit/test_provider_options.py`
- Docs: Error handling §3 and testing B03–B04.

- [ ] **Step 1: Write the failing test**

For selector `tavily`, assert `{"max_results":5}` and `{"tavily":{"max_results":5}}` yield the same map. Use a native field named `tavily` inside the matching wrapper. With another object key under a selector, assert it remains a native nested field. Repeat at the depth boundary in both forms.

- [ ] **Step 2: Verify the expected failure**

```bash
uv run --extra mcp pytest -q tests/unit/test_provider_options.py::test_explicit_alias_wrapper_is_consumed_once
```

The current code has no shared normalization contract. A second wrap would nest the alias twice or reject a valid native field.

- [ ] **Step 3: Implement the smallest passing change**

```text
normalize_options(provider, supplied_object) -> OptionsMap
  require an object
  if selector is absent, validate_options_map(supplied_object)
  if selector occurs, require that sole key with an object value
  otherwise wrap the whole native object under the normalized selector
  validate each native root independently and return fresh objects

validate_targets(options, selected_names)
  compare exact names before ignoring any empty slices
  reject any excess key using a fixed message
```

Callers handle omission separately. Reject null, scalars, arrays, malformed matching wrappers and matching wrappers with siblings. No implicit provider for a model-only filter, one enabled provider or Fetch. Neither a map nor a shorthand selects providers. Empty outer maps need no wire field. Preserve `{"foreign":{}}` until admission checks. Validate canonical maps directly on the socket. Never try to infer shorthand there.

- [ ] **Step 4: Verify the change and run the full suite**

```bash
uv run --extra mcp pytest -q tests/unit/test_provider_options.py::test_explicit_alias_wrapper_is_consumed_once &&
uv run --extra mcp pytest -q tests/unit/test_provider_options.py tests/unit/test_search_request_selectors.py &&
uv run --extra mcp pytest -q
```

Both public forms normalize identically. Foreign or wrong-case canonical names remain rejectable and shorthand never routes a field to another provider. The full offline suite must pass.

- [ ] **Step 5: Refactor with tests green**

Keep selector trimming in existing client helpers. Share only targeting and object validation between CLI and MCP. Rerun both checks below and expect both to pass.

```bash
uv run --extra mcp pytest -q tests/unit/test_provider_options.py::test_explicit_alias_wrapper_is_consumed_once && uv run --extra mcp pytest -q
```

### Task 4: Make transport diagnostics private per affected call

**Files:**

- Modify: `src/agent_search_gateway/providers/http.py:194-372`, `src/agent_search_gateway/providers/http.py:384-765`, `src/agent_search_gateway/providers/http.py:869-965`
- Modify: `src/agent_search_gateway/providers/diagnostics.py:102-173`, `src/agent_search_gateway/providers/web/common.py:17-49`, `src/agent_search_gateway/providers/academic/common.py:21-56`
- Modify: `tests/support/http.py:51-228`, `tests/providers/web/test_zhihu.py:190-211`
- Create: `tests/observability/test_provider_option_privacy.py`
- Test: `tests/providers/test_http_executor.py`, `tests/providers/test_bounded_http_executor.py`, `tests/observability/test_provider_diagnostics.py`
- Test: `tests/observability/test_body_preview.py`
- Docs: Error handling §§5–6, testing A07, F03 and §5.2.

- [ ] **Step 1: Write the failing test**

Use a real `HttpExecutor`, debug recording logger and MockTransport. Echo distinct raw and encoded markers in request fields, query, body, response error code/type/message, media type and inspector diagnostics. Start with a 429 then success. Assert no marker in the first structured event, rendered logs, retry fields, exception args or diagnostics. Preserve attempt number, status, sizes and safe categories. In the same executor overlap a normal call with an allowed visible preview.

- [ ] **Step 2: Verify the expected failure**

```bash
uv run --extra mcp pytest -q tests/observability/test_provider_option_privacy.py::test_private_attempt_discards_echo_before_first_event
```

Existing JSON preview suppression alone leaves echoed diagnostic fields visible. Text and XML lack the public forwarding switch.

- [ ] **Step 3: Implement the smallest passing change**

```text
pass private_options=False through JSON, text, XML and _request_response
forward preview_bodies on text and XML as on JSON
effective preview = existing preview permission AND NOT private_options
before each emit or failure copy, reduce private diagnostics to trusted fields
keep inspector retryability, status, retry delay and response decoding independent
```

Use an explicit privacy marker separate from the existing preview preference. Filter before `http_attempt_completed`, response extraction, inspector merges, custom decode failures, retry callbacks and terminal failures. Restrict values to validated local categories and counts, trusted identities, elapsed time, attempts, byte counts and actual status. Omit uncontrolled URLs, headers, media strings, provider codes/types/messages and exception chains. Do not copy arbitrary `exc.args` or `exc.message` back into private failures. A failed projection yields no detail. Keep semantic classification intact.

Update both requester protocols, the recording executors and local overrides together. Snapshot exact kwargs and nested values in tests. Exercise plain text, XML, standard JSON, custom decoder, bounded failure, cancellation and a transport exception with a reflected URL. Keep the existing attempt-local `ResponseContext`, inspector precedence, retry policy and stricter adapter preview opt-outs.

- [ ] **Step 4: Verify the change and run the full suite**

```bash
uv run --extra mcp pytest -q tests/observability/test_provider_option_privacy.py::test_private_attempt_discards_echo_before_first_event &&
uv run --extra mcp pytest -q tests/observability tests/providers/test_http_executor.py tests/providers/test_bounded_http_executor.py tests/providers/test_provider_response_decoding.py &&
uv run --extra mcp pytest -q
```

Private calls contain no markers. Normal calls still emit permitted diagnostics and successful standard responses still decode once. The full offline suite must pass.

- [ ] **Step 5: Refactor with tests green**

Use one trusted-field projection before all private emissions. Keep HTTP unaware of provider names, option values and merge rules. Rerun both checks below and expect both to pass.

```bash
uv run --extra mcp pytest -q tests/observability/test_provider_option_privacy.py::test_private_attempt_discards_echo_before_first_event && uv run --extra mcp pytest -q
```

### Task 5: Attach policies to registrations and prove the Tavily boundary

**Files:**

- Modify: `src/agent_search_gateway/providers/registry.py:15-28`, `src/agent_search_gateway/providers/defaults.py:38-46`, `src/agent_search_gateway/providers/academic/registry.py:12-35`
- Modify: `src/agent_search_gateway/providers/web/tavily.py:79-166`, `src/agent_search_gateway/provider_options.py`
- Create: `tests/support/provider_option_cases.py`, `tests/providers/test_provider_options.py`
- Test: `tests/providers/test_registry.py`, `tests/providers/web/test_tavily.py`, `tests/support/http.py`
- Docs: Architecture §§3–4, testing §§3.1 and 4.1.

- [ ] **Step 1: Write the failing test**

Assert that the real Tavily registration exposes exactly Search and Fetch policies. Resolve one Search slice and send a nested synthetic option through the real adapter. Expect only `query` plus those fields. Fetch must send `urls` and only its own native fields. Verify method, endpoint, selected credential, result mapping and a rejected target alias. Register an unfamiliar test provider with a nested protected leaf and a custom validator.

- [ ] **Step 2: Verify the expected failure**

```bash
uv run --extra mcp pytest -q tests/providers/test_provider_options.py::test_tavily_search_forwards_only_native_fields
```

The baseline has capabilities and factory keys only. Neither operation declares a policy or accepts a native slice.

- [ ] **Step 3: Implement the smallest passing change**

```text
append default-empty operation_policies to all three registration dataclasses
define Search and Fetch policies alongside TavilyAdapter
register supported policies in build_default_registry
search(query, *, effective_options=None)
  obtain built-in defaults if omitted, otherwise use this slice
  compose_parameters({"query": query}, values) -> json_body
fetch(url, *, effective_options=None)
  compose_parameters({"urls": [str(url)]}, values) -> json_body
pass private_options from the carrier to the executor
```

Keep registration order, positional constructor compatibility and credential key calculations intact. Keep core alias declarations local, including singular/plural targets that could redirect a request. Generate no HTTP template. Use the existing JSON and Fetch diagnostics.

Start an independent test case inventory indexed by `(category, registration_name, operation)`. Each case owns its fixture, expected request, safe synthetic field, protected example and expected result. Grow it with each adapter task. The final equality assertion belongs in Task 17. Verify one no-option call after each probe.

- [ ] **Step 4: Verify the change and run the full suite**

```bash
uv run --extra mcp pytest -q tests/providers/test_provider_options.py::test_tavily_search_forwards_only_native_fields &&
uv run --extra mcp pytest -q tests/providers/test_provider_options.py tests/providers/test_registry.py tests/providers/web/test_tavily.py &&
uv run --extra mcp pytest -q
```

Both Tavily operations preserve their baseline when omitted. A synthetic registration works without shared dispatch edits. The full offline suite must pass.

- [ ] **Step 5: Refactor with tests green**

Share only preparation and disjoint composition. Leave endpoints, headers, method, parser and actual field decisions with Tavily. Rerun both checks below and expect both to pass.

```bash
uv run --extra mcp pytest -q tests/providers/test_provider_options.py::test_tavily_search_forwards_only_native_fields && uv run --extra mcp pytest -q
```

### Task 6: Validate config and bind native defaults to logical providers

**Files:**

- Modify: `src/agent_search_gateway/config.py:26-35`, `src/agent_search_gateway/config.py:119-134`, `src/agent_search_gateway/config.py:221-309`
- Modify: `src/agent_search_gateway/config.py:337-357`, `src/agent_search_gateway/config.py:441-582`, `src/agent_search_gateway/config.py:1059-1064`
- Modify: `src/agent_search_gateway/runtime.py:490-558`, `src/agent_search_gateway/providers/pooled.py:27-90`, `src/agent_search_gateway/providers/contracts.py:64-102`
- Modify: `src/agent_search_gateway/provider_options.py`, `tests/support/fakes.py:23-96`, `tests/runtime/test_pooled_providers.py:62-128`
- Modify: `tests/scheduler/test_fetch_capacity.py`, `tests/scheduler/test_fetch_outcomes.py`, `tests/orchestrators/test_keyword_search_state.py`
- Modify: `tests/orchestrators/test_paper_search_pipeline.py`, `tests/orchestrators/test_url_fetch_singleflight.py`, `tests/observability/test_provider_event_logging.py`
- Modify: `tests/providers/web/test_search_result_tolerance.py`
- Create: `tests/unit/test_config_provider_options.py`, `tests/runtime/test_provider_options.py`
- Test: `tests/unit/test_config_web_providers.py`, `tests/unit/test_config_academic_providers.py`, `tests/runtime/test_runtime_assembly.py`
- Test: `tests/runtime/test_academic_runtime_assembly.py`, `tests/runtime/test_runtime_resources.py`, `tests/doctor/test_config.py`
- Read: `src/agent_search_gateway/runtime.py:226-269`, `src/agent_search_gateway/runtime.py:302-315`, `src/agent_search_gateway/credential_pool.py:203-269`
- Read: `src/agent_search_gateway/doctor.py:230-254`, `src/agent_search_gateway/daemon.py:260-318`
- Docs: Architecture §§5.1–5.2, error handling §2, testing C05–C06 and F01–F03.

- [ ] **Step 1: Write the failing test**

Resolve a Tavily table with different Search and Fetch defaults, two credentials and a recording transport. Assert both credential option dictionaries still hold only integration arguments. Call the pooled provider directly with no kwargs. Force first-member failure and observe identical fields with the other credential. Permute a synthetic registration, disabled operation, unknown enabled provider, unknown disabled Web provider, credential subtable and unsupported operation.

- [ ] **Step 2: Verify the expected failure**

```bash
uv run --extra mcp pytest -q tests/runtime/test_provider_options.py::test_tavily_defaults_reach_pool_but_never_factory_kwargs
```

Config currently reports an unknown provider key for a valid operation table. Neither the resolved provider nor the pooled facade carries defaults.

- [ ] **Step 3: Implement the smallest passing change**

```text
resolve provider table
  reject registered removed spellings before unknown-key reporting
  take extra_body out before collecting Web options or academic raw_options
  require a mapping of supported operations to native objects
  validate each independently with resolve_options(policy, configured, {})
  store owned configured fields separately from computed defaults
  resolve existing credential settings and check all eligible transport constraints
Runtime binds registration policies and the matching provider snapshot to each facade
prepare_options(operation, override)
  resolve fresh effective fields and retain the separate privacy flag
  check every relevant transport before selection can reserve anything
pool execution
  if no prepared slice was supplied, prepare bound defaults before invoke
  close over a private snapshot and give each attempted member its own copy
  forward first and budget unchanged for fetch_reserved
```

Add trailing non-repr `extra_body` mappings to resolved Web, academic and OA records. Update both callers of `_resolve_academic_entry`. Keep operation declarations separate from `allowed_config_keys`. Reject any option table without a registered policy, unsupported operations even when disabled, and `extra_body` inside credentials. Retain existing disabled-provider and proxy, authentication, zone, rate, strategy, quota and endpoint checks. Disabled supported operations validate with no requirement to materialize credentials. Check transport variants with pure declarations and safe transport facts, never clients or secrets. Convert expected `OptionError` to `ConfigFailure(CONFIG_ERROR)` with a static path. Sanitize TOML parse errors including malformed bytes without printing source. Retain startup cleanup and doctor directory checks.

Add keyword-only `effective_options` to the Web, academic and reserved Fetch protocols and their doubles. Do not add preparation to the runtime-checkable physical protocols used by `isinstance`. Use a separate structural protocol for logical preparation. For providers with a bound policy, validate and pass the prepared slice even when only configured values apply. A raw test or custom provider with no policy may still run with no options via its existing single-argument call. Reject an explicitly targeted provider without a policy before dispatch. For unbound no-option calls, omit the entry from the prepared mapping and forward the original one-argument call. Never catch `TypeError` and retry to detect support. Keep existing `.calls` assertions and store independent snapshots separately. Leave the public OA signature untouched until binding its fixed defaults in Task 18.

- [ ] **Step 4: Verify the change and run the full suite**

```bash
uv run --extra mcp pytest -q tests/runtime/test_provider_options.py::test_tavily_defaults_reach_pool_but_never_factory_kwargs &&
uv run --extra mcp pytest -q tests/unit/test_config_provider_options.py tests/runtime tests/doctor tests/scheduler tests/orchestrators &&
uv run --extra mcp pytest -q
```

Default and retry calls match, no native field is in member kwargs and invalid configuration builds no HTTP client. Existing pooled selection and cleanup regressions stay green. The full offline suite must pass.

- [ ] **Step 5: Refactor with tests green**

Consolidate the operation-table split and binding helper. Keep declaration inputs independent of Runtime and retain existing single-pool sharing for Web Search and Fetch. Rerun both checks below and expect both to pass.

```bash
uv run --extra mcp pytest -q tests/runtime/test_provider_options.py::test_tavily_defaults_reach_pool_but_never_factory_kwargs && uv run --extra mcp pytest -q
```

## Migration and adapter test rules

For Tasks 7–10 first write the independent old-request fixture from the v7.2.0 tests. Compare migrated config to that fixture. Test the old location alone, with equal and conflicting replacements, and on a disabled provider. Require the full static old path and replacement once, no value echo, unchanged file bytes, doctor failure with exit 1 and startup failure before serving. Run the same domain checks on a native override. Each task removes that family's former factory fields and edits the corresponding section of `config.example.toml` and dependent tests together. Preserve provider settings before opening native subtables and keep every `[[...credentials]]` table fully qualified.

| Provider root | Removed key | New path under that root | Omission |
|---|---|---|---|
| `web_providers.parallel` | `mode` | `extra_body.search.mode` | Absent |
| `web_providers.parallel` | `search_fetch_policy` | `extra_body.search.advanced_settings.fetch_policy` | Absent |
| `web_providers.parallel` | `extract_fetch_policy` | `extra_body.fetch.advanced_settings.fetch_policy` | Keep `full_content=true` |
| `web_providers.firecrawl` | `search_limit` | `extra_body.search.limit` | 10 |
| `web_providers.firecrawl` | `search_highlights` | `extra_body.search.highlights` | true |
| `web_providers.firecrawl` | `scrape_formats` | `extra_body.fetch.formats` | `["markdown"]` |
| `web_providers.firecrawl` | `scrape_parsers` | `extra_body.fetch.parsers` | `[]` |
| `web_providers.open_websearch` | `engines` | `extra_body.search.engines` | No engines or conditional limit |
| `academic_providers.arxiv` | `max_results` | `extra_body.search.max_results` | 10 |
| `academic_providers.arxiv` | `sort_by` | `extra_body.search.sortBy` | `relevance` |
| `academic_providers.arxiv` | `sort_order` | `extra_body.search.sortOrder` | `descending` |

For **every operation** in Tasks 7–17 add the same five independent probes as Tavily. Check omission, config only, an override retaining an omitted sibling, a new synthetic field at its legal destination and protected input rejection with no send. Check method, endpoint, native name and type, credential source, multiplicity, parser invariants and result mapping. Verify the next call has the original defaults. Tests use controlled HTTPX transports and never send synthetic options live.

Each adapter defines its policies and registers only its actual capabilities. Extend `search` or `fetch` with the Task 5 keyword, bind built-in defaults on direct omission and compose **once** at the current call site. Pass the privacy flag on every relevant HTTP path, including nested request helpers. Keep preexisting preview restrictions. Test malformed and partial responses with existing fixtures. For privacy at the adapter boundary, remove reflected details from a private parser failure before the error can reach the credential pool. Preserve its typed classification, retryable flag and safe reason. Cover direct adapter calls as well as pooled calls. In particular, `selected_error_fields` and `diagnostic_fields_from_failure` can contain upstream echoes even after HTTP previews are suppressed. A policy protects each parser's required fields and known alternate inputs, routing, callbacks and executable actions even when those keys are absent from the baseline request. Ordinary representable fields remain open.

### Task 7: Move Parallel Search and Extract settings into independent policies

**Files:**

- Modify: `src/agent_search_gateway/providers/web/parallel.py:84-215`, `src/agent_search_gateway/providers/defaults.py:38-239`, `src/agent_search_gateway/config.py:273-308`
- Modify: `tests/unit/test_config_web_providers.py`, `tests/runtime/test_runtime_assembly.py`, `tests/providers/test_registry.py`
- Modify: `tests/docs/test_documented_config.py:775-791`, `tests/support/provider_option_cases.py`, `tests/providers/test_provider_options.py`
- Test: `tests/providers/web/test_parallel.py`, `tests/unit/test_config_provider_options.py`, `tests/doctor/test_config.py`
- Test: `tests/cli/test_cli.py`
- Docs: `config.example.toml:95-115`
- Docs: Testing §2.1, C01 and A01.

- [ ] **Step 1: Write the failing test**

On a disabled registered Parallel table set `mode` with a private value. Assert one `CONFIG_ERROR` naming `web_providers.parallel.extra_body.search.mode` without that value. Cover both old policies independently. Capture Search and Extract from the migrated example. Also run a request where 15 becomes 8 and true becomes false while 3600 survives.

- [ ] **Step 2: Verify the expected failure**

```bash
uv run --extra mcp pytest -q tests/unit/test_config_provider_options.py::test_parallel_legacy_mode_names_the_new_path
```

The old field is currently accepted and may be deferred to the adapter constructor. The new spelling is absent from the diagnostic.

- [ ] **Step 3: Implement the smallest passing change**

```text
classify the three old paths before unknown-key handling
Search core = {"search_queries": [query]}
Fetch core = {"urls": [url], "advanced_settings": {"full_content": true}}
validate Search mode and the operation's nested fetch_policy when present
compose core and native recursively, preserving advanced_settings siblings
```

Reuse the existing mode and closed policy checks in `src/agent_search_gateway/providers/web/parallel.py:39-81` as pure adapter validators. Accept exactly `turbo`, `fast`, `basic`, `advanced`. Omission differs from explicit null. Exercise 599/600, strict integer age, numeric timeout (no bool), boolean fallback, unknown policy key and malformed ancestors. Reject even equal `full_content` and ancestor replacement. Keep the example's independent defaults and no implied limit. Update tests that currently expect these fields in credential kwargs or late Runtime errors. Assert both the constructor boundary and one prepared wire call.

- [ ] **Step 4: Verify the change and run the full suite**

```bash
uv run --extra mcp pytest -q tests/unit/test_config_provider_options.py::test_parallel_legacy_mode_names_the_new_path &&
uv run --extra mcp pytest -q tests/providers/web/test_parallel.py tests/unit/test_config_web_providers.py tests/runtime/test_runtime_assembly.py tests/docs/test_documented_config.py tests/providers/test_provider_options.py &&
uv run --extra mcp pytest -q
```

All three migration rows reject their old form. The omitted Search body contains only search_queries and Extract still requests full content. The full offline suite must pass.

- [ ] **Step 5: Refactor with tests green**

Keep only one policy validator for the two nested policies. Never interpret a provider timeout as a daemon timeout. Rerun both checks below and expect both to pass.

```bash
uv run --extra mcp pytest -q tests/unit/test_config_provider_options.py::test_parallel_legacy_mode_names_the_new_path && uv run --extra mcp pytest -q
```

### Task 8: Move Firecrawl defaults and make PDF decisions local to the call

**Files:**

- Modify: `src/agent_search_gateway/providers/web/firecrawl.py:80-211`, `src/agent_search_gateway/providers/defaults.py:38-239`, `src/agent_search_gateway/config.py:188-218`
- Modify: `src/agent_search_gateway/config.py:273-309`, `tests/unit/test_config_web_providers.py`, `tests/acceptance/test_search_cost_arxiv_proxy_cli.py:182-280`
- Modify: `tests/docs/test_documented_config.py:590-750`, `tests/providers/test_registry.py`
- Modify: `tests/support/provider_option_cases.py`, `tests/providers/test_provider_options.py`
- Test: `tests/providers/web/test_firecrawl.py`, `tests/unit/test_config_provider_options.py`, `tests/doctor/test_config.py`
- Test: `tests/cli/test_cli.py`
- Docs: `config.example.toml:24-38`
- Docs: Testing C02, A02 and F02.

- [ ] **Step 1: Write the failing test**

Assert the registration has a Fetch policy. Make two uncached calls through one real adapter for different URLs with and without `parsers=["pdf"]`. Hold both responses with events and release in reverse order. Feed the same controlled PDF envelope. Check the success and empty classification in both diagnostics and final parsing, even on retry. Run the four migration rows and independent Search checks.

- [ ] **Step 2: Verify the expected failure**

```bash
uv run --extra mcp pytest -q tests/providers/web/test_firecrawl.py::test_concurrent_fetches_keep_independent_pdf_parser_decisions
```

The baseline keeps the parser selection on the adapter and cannot express two choices on concurrent calls.

- [ ] **Step 3: Implement the smallest passing change**

```text
Search defaults = {"limit":10, "highlights":true}
Search core = {"query":query, "sources":["web"]}
Fetch defaults = {"formats":["markdown"], "parsers":[]}
Fetch core = {"url":url}
pdf_parser_enabled = "pdf" in effective parsers
capture that boolean in this request's diagnostic callback and final _parse_fetch
```

Move domain checks out of `config._validate_firecrawl_options` into Firecrawl's operation policies. Test limit 0/1/100/101 and boolean misuse, strict highlights, duplicate items, supported case-sensitive formats `markdown` and `rawHtml`, parsers `pdf` and `image`, empty formats invalid, empty parsers valid. Keep JSON arrays. Protect Search sources and metadata-only behavior, including unsupported scraping switches. Migrate the table, direct constructors, docs assertions and acceptance inputs. Retain normal unparsed-PDF fallback and body selection.

- [ ] **Step 4: Verify the change and run the full suite**

```bash
uv run --extra mcp pytest -q tests/providers/web/test_firecrawl.py::test_concurrent_fetches_keep_independent_pdf_parser_decisions &&
uv run --extra mcp pytest -q tests/providers/web/test_firecrawl.py tests/acceptance/test_search_cost_arxiv_proxy_cli.py tests/unit/test_config_web_providers.py tests/observability/test_provider_diagnostics.py tests/docs/test_documented_config.py &&
uv run --extra mcp pytest -q
```

The parser-enabled call accepts usable text and the other rejects unparsed PDF bytes. Search still emits metadata only. All four old paths fail with guidance. The full offline suite must pass.

- [ ] **Step 5: Refactor with tests green**

Share one parse function between diagnostic and final consumers. Keep mutable request settings off self. Rerun both checks below and expect both to pass.

```bash
uv run --extra mcp pytest -q tests/providers/web/test_firecrawl.py::test_concurrent_fetches_keep_independent_pdf_parser_decisions && uv run --extra mcp pytest -q
```

### Task 9: Make Open WebSearch engines and its conditional limit operation-local

**Files:**

- Modify: `src/agent_search_gateway/providers/web/open_websearch.py:71-207`, `src/agent_search_gateway/providers/defaults.py:38-239`, `src/agent_search_gateway/config.py:273-309`
- Modify: `tests/observability/test_provider_diagnostics.py:514-715`, `tests/support/fakes.py:140-156`
- Modify: `tests/unit/test_config_web_providers.py`, `tests/providers/test_registry.py:211-225`, `tests/runtime/test_new_web_runtime_assembly.py:400-495`
- Modify: `tests/acceptance/test_gateway_workflows.py:1355-1413`, `tests/integration/test_live_new_web_providers.py:145-234`, `tests/docs/test_documented_config.py:1310-1378`
- Modify: `tests/support/provider_option_cases.py`, `tests/providers/test_provider_options.py`
- Test: `tests/providers/web/test_open_websearch.py`, `tests/unit/test_config_provider_options.py`, `tests/doctor/test_config.py`
- Test: `tests/cli/test_cli.py`
- Docs: `config.example.toml:247-258`
- Docs: Testing C03 and C05.

- [ ] **Step 1: Write the failing test**

Run Search with engines in TOML and an explicit limit of 7 prepared for one call. Expect exactly 7, then 50 next time. Omit both to expect only `query`. Test limit alone, preserved engine order, duplicates and nonblank strings with spaces. Exercise disabled old and invalid new settings.

- [ ] **Step 2: Verify the expected failure**

```bash
uv run --extra mcp pytest -q tests/runtime/test_new_web_runtime_assembly.py::test_engines_default_limit_yields_to_explicit_limit
```

Today configured engines always set 50 in the constructor-based path and the new operation table is unavailable.

- [ ] **Step 3: Implement the smallest passing change**

```text
if engines is present, require a nonempty list of nonblank strings
if engines is present and limit is absent, add 50 to the effective copy
compose Search with query and Fetch with url in separate JSON objects
```

Validate before Runtime for disabled registered operations too. Replace tests expecting constructor `TypeError` or skipped engine validation. Preserve an independent invalid-factory test for resource cleanup. Update raw example assertions, the manual pooled acceptance setup and the opt-in integration helper that currently passes `engines=` to the constructor. Keep the existing health probe and account-free behavior independent.

- [ ] **Step 4: Verify the change and run the full suite**

```bash
uv run --extra mcp pytest -q tests/runtime/test_new_web_runtime_assembly.py::test_engines_default_limit_yields_to_explicit_limit &&
uv run --extra mcp pytest -q tests/providers/web/test_open_websearch.py tests/runtime/test_new_web_runtime_assembly.py tests/doctor/test_open_websearch_health.py tests/acceptance/test_gateway_workflows.py tests/docs/test_documented_config.py &&
uv run --extra mcp pytest -q
```

The engine list is unchanged, the explicit limit wins and Fetch receives no Search fields. All invalid cases fail before client creation. The full offline suite must pass.

- [ ] **Step 5: Refactor with tests green**

Compute the conditional default after the merge to avoid persisting a derived value in the resolved config. Rerun both checks below and expect both to pass.

```bash
uv run --extra mcp pytest -q tests/runtime/test_new_web_runtime_assembly.py::test_engines_default_limit_yields_to_explicit_limit && uv run --extra mcp pytest -q
```

### Task 10: Preserve the arXiv compiler while migrating native query settings

**Files:**

- Modify: `src/agent_search_gateway/providers/academic/arxiv.py:111-225`, `src/agent_search_gateway/providers/academic/defaults.py:21-64`, `src/agent_search_gateway/config.py:378-415`
- Modify: `src/agent_search_gateway/config.py:496-516`, `tests/unit/test_config_academic_providers.py`, `tests/providers/academic/test_registry_defaults.py:45-55`
- Modify: `tests/acceptance/test_search_cost_arxiv_proxy_cli.py:302-411`, `tests/docs/test_documented_config.py:590-750`, `tests/support/provider_option_cases.py`
- Modify: `tests/providers/test_provider_options.py`
- Test: `tests/providers/academic/test_arxiv.py`, `tests/unit/test_config_provider_options.py`, `tests/doctor/test_config.py`
- Test: `tests/cli/test_cli.py`
- Docs: `config.example.toml:345-357`
- Docs: Testing C04, C06 and §4.1.

- [ ] **Step 1: Write the failing test**

Set provider `query_fields=["abs"]` and the new search options to 8, `submittedDate` and `ascending`. Capture the exact HTTPX parameter pairs for a quoted query and the XML result. Compare against the independent old request. Attempt to override the compiled query, compiler settings and response mode. Exercise all three migration diagnostics.

- [ ] **Step 2: Verify the expected failure**

```bash
uv run --extra mcp pytest -q tests/unit/test_config_provider_options.py::test_migrated_arxiv_sorting_preserves_compiled_query
```

The current registry treats the native fields as constructor arguments and rejects the migrated table.

- [ ] **Step 3: Implement the smallest passing change**

```text
retain ordered unique query_fields at provider level with ti and abs validation
Search defaults = {"max_results":10, "sortBy":"relevance", "sortOrder":"descending"}
core.search_query = _compile_query(query, self._query_fields)
compose into request_xml(params=...) before HTTPX performs encoding
```

Require an integer 1–100 excluding bool. Check 0/1/100/101 and exact sort domains `relevance`, `submittedDate`, `lastUpdatedDate` and `ascending`, `descending`. Move the old validations to the local policy. Keep credential options limited to the endpoint. Reject unrepresentable query structures during preflight. Preserve compiler failures for unrepresentable user queries as source-specific failures. Migrate direct calls and sample assertions with real native casing. Reuse `wire_decode_counts` for the XML response.

- [ ] **Step 4: Verify the change and run the full suite**

```bash
uv run --extra mcp pytest -q tests/unit/test_config_provider_options.py::test_migrated_arxiv_sorting_preserves_compiled_query &&
uv run --extra mcp pytest -q tests/providers/academic/test_arxiv.py tests/providers/academic/test_registry_defaults.py tests/unit/test_config_academic_providers.py tests/acceptance/test_search_cost_arxiv_proxy_cli.py tests/docs/test_documented_config.py &&
uv run --extra mcp pytest -q
```

The same compiled expression and one of each native parameter are sent. XML parses once and invalid compiler input still leaves successful siblings available. The full offline suite must pass.

- [ ] **Step 5: Refactor with tests green**

Share only the scalar/query-shape check with other query policies. Keep arXiv domain choices and query compilation local. Rerun both checks below and expect both to pass.

```bash
uv run --extra mcp pytest -q tests/unit/test_config_provider_options.py::test_migrated_arxiv_sorting_preserves_compiled_query && uv run --extra mcp pytest -q
```

### Task 11: Place academic limits and filters at each source boundary

**Files:**

- Modify: `src/agent_search_gateway/providers/academic/semantic_scholar.py:57-171`, `src/agent_search_gateway/providers/academic/crossref.py:36-173`, `src/agent_search_gateway/providers/academic/openalex.py:53-142`
- Modify: `src/agent_search_gateway/providers/academic/core.py:32-133`, `src/agent_search_gateway/providers/academic/dblp.py:57-157`, `src/agent_search_gateway/providers/academic/valyu.py:46-115`
- Modify: `src/agent_search_gateway/providers/academic/defaults.py:21-64`, `tests/support/provider_option_cases.py`, `tests/providers/test_provider_options.py`
- Test: `tests/providers/academic/test_semantic_scholar.py`, `tests/providers/academic/test_crossref.py`, `tests/providers/academic/test_openalex.py`
- Test: `tests/providers/academic/test_core.py`, `tests/providers/academic/test_dblp.py`, `tests/providers/academic/test_valyu.py`
- Test: `tests/runtime/test_academic_runtime_assembly.py`, `tests/providers/academic/test_registry_defaults.py`
- Read: `src/agent_search_gateway/providers/academic/common.py:21-56`
- Docs: Testing §§2.2, 4.1 and A06.

- [ ] **Step 1: Write the failing test**

Prepare Semantic Scholar with configured limit 20, request limit 5 and year 2020-2024. Capture query pairs preserving blanks. Require exactly one limit of 5, the year, unchanged query and projection, then 20 without an override and 10 without config. Parameterize the remaining sources using the table below. Check filter text containing Unicode, plus, space, percent and ampersand.

- [ ] **Step 2: Verify the expected failure**

```bash
uv run --extra mcp pytest -q tests/providers/test_provider_options.py::test_semantic_scholar_limit_is_encoded_once
```

The current limit is fixed at 10. The unmodified registration cannot merge source-specific parameters.

- [ ] **Step 3: Implement the smallest passing change**

| Source | Protected data and destination | Existing native defaults |
|---|---|---|
| Semantic Scholar | HTTPX params `query`, `fields`, optional key header | `limit=10` |
| Crossref | Params `query`, credential `mailto` even when absent | `rows=10`, `sort=relevance`, `order=desc` |
| OpenAlex | Params `search`, optional `mailto`, required bearer auth | `per_page=10` |
| CORE | Params `q` and auth header | `limit=10`, `offset=0` |
| DBLP | XML request params `q`, `format=xml` | `h=10` |
| Academic Valyu | JSON `query`, `search_type=proprietary`, `included_sources=["academic"]` | `max_num_results=10`, `response_length=1000` |

```text
prepare with the source's operation policy
keep projection, authentication, contact and source routing outside the overlay
compose with core then pass one params mapping or JSON object to the current method
map the existing paper fixture through the unchanged parser
```

Keep native per-source spellings. Query scalars follow the existing encoder. A list is valid only where the adapter explicitly supports its wire convention, with exact repeated-key assertions. Reject unrepresentable lists, nulls and nested objects before I/O. JSON allows representable nested values. Cover authentication-present and anonymous variants. Check DBLP XML and shared JSON decode counts with diagnostics.

- [ ] **Step 4: Verify the change and run the full suite**

```bash
uv run --extra mcp pytest -q tests/providers/test_provider_options.py::test_semantic_scholar_limit_is_encoded_once &&
uv run --extra mcp pytest -q tests/providers/test_provider_options.py tests/providers/academic tests/runtime/test_academic_runtime_assembly.py &&
uv run --extra mcp pytest -q
```

All seven academic sources including arXiv have cases. Only the intended source receives its filters. The full offline suite must pass.

- [ ] **Step 5: Refactor with tests green**

Share representability checks where encodings agree. Keep per-source parameter names, projections and defaults local. Rerun both checks below and expect both to pass.

```bash
uv run --extra mcp pytest -q tests/providers/test_provider_options.py::test_semantic_scholar_limit_is_encoded_once && uv run --extra mcp pytest -q
```

### Task 12: Separate Web JSON defaults from required parser inputs

**Files:**

- Modify: `src/agent_search_gateway/providers/web/exa.py:33-170`, `src/agent_search_gateway/providers/web/linkup.py:35-144`, `src/agent_search_gateway/providers/web/anysearch.py:48-88`
- Modify: `src/agent_search_gateway/providers/web/yuanbao.py:63-138`, `src/agent_search_gateway/providers/web/doubao.py:112-262`, `src/agent_search_gateway/providers/web/langsearch.py:60-126`
- Modify: `src/agent_search_gateway/providers/web/nimble.py:39-149`, `src/agent_search_gateway/providers/web/context_dev.py:49-143`, `src/agent_search_gateway/providers/web/valyu.py:51-191`
- Modify: `src/agent_search_gateway/providers/defaults.py:38-239`, `tests/support/provider_option_cases.py`, `tests/providers/test_provider_options.py`
- Test: `tests/providers/web/test_exa.py`, `tests/providers/web/test_linkup.py`, `tests/providers/web/test_anysearch.py`
- Test: `tests/providers/web/test_yuanbao.py`, `tests/providers/web/test_doubao.py`, `tests/providers/web/test_langsearch.py`
- Test: `tests/providers/web/test_nimble.py`, `tests/providers/web/test_context_dev.py`, `tests/providers/web/test_valyu.py`
- Test: `tests/acceptance/test_nimble_context_valyu.py`, `tests/runtime/test_new_web_runtime_assembly.py`
- Docs: Testing §4.1, A06 and F02.

- [ ] **Step 1: Write the failing test**

Use the same alias `valyu` in the two categories. Interleave distinct Web Search, academic Search and Web Fetch overrides. Compare all three captured bodies with handwritten expectations, then submit a clean control. Complete each remaining row as an individual red/green cycle.

- [ ] **Step 2: Verify the expected failure**

```bash
uv run --extra mcp pytest -q tests/providers/test_provider_options.py::test_web_and_academic_valyu_keep_separate_options
```

Web Valyu currently sends only hardcoded fields. It has no independent policy for either operation.

- [ ] **Step 3: Implement the smallest passing change**

| Registration | Search | Fetch |
|---|---|---|
| `exa` | Protect `query` and `contents.highlights=true` while allowing legal siblings | Protect `urls` and `text=true` |
| `linkup` | Core `q` and `outputType=searchResults`, default `depth=standard` | Preserve URL and required raw content. Keep `extractImages=false` by default |
| `anysearch` | Protect `query` and `format=json`, default `max_results=10` | Unsupported |
| `yuanbao` | Preserve `Query` casing and input | Unsupported |
| `doubao` | Protect `Query` and `SearchType=web` | Protect `Url` |
| `langsearch` | Core `query`, default `count=10` | Unsupported |
| `nimble` | Core query and metadata-only settings. Preserve `max_results=10`, `search_depth=lite`, `full_content=false`, `include_answer=false` on omission | Keep target and Markdown format |
| `context_dev` | Core query, default `numResults=10` | Keep URL and `formats.markdown=true`, default `sharedParams.mainContentOnly=true` |
| Web `valyu` | Keep query and Web source, defaults `max_num_results=10` and `response_length=1000` | Keep `urls`, synchronous content result, summary and screenshot restrictions. Preserve normal effort and short length by default |

```text
for each supported operation in the table
  declare the protected input and parser paths in the local policy
  move overridable literals to defaults, resolve once per target
  compose_parameters(protected_core, effective_options.values) -> json_body
  forward private_options and the original result callbacks
``` Move overridable literals out of core so an intentional override cannot create duplicate fields. Exercise nested siblings and scalar replacement of a protected parent. Keep metadata contracts and do not add body requests. Reject unsupported operation tables.

- [ ] **Step 4: Verify the change and run the full suite**

```bash
uv run --extra mcp pytest -q tests/providers/test_provider_options.py::test_web_and_academic_valyu_keep_separate_options &&
uv run --extra mcp pytest -q tests/providers/test_provider_options.py tests/providers/web tests/providers/academic/test_valyu.py tests/acceptance/test_nimble_context_valyu.py &&
uv run --extra mcp pytest -q
```

The 15 Web operations in this group are independent of academic settings. Responses retain current field mapping and partial-result handling. The full offline suite must pass.

- [ ] **Step 5: Refactor with tests green**

Extract repeated pure logic only. No central provider-name branching or shared list of native optional parameters. Rerun both checks below and expect both to pass.

```bash
uv run --extra mcp pytest -q tests/providers/test_provider_options.py::test_web_and_academic_valyu_keep_separate_options && uv run --extra mcp pytest -q
```

### Task 13: Keep JSON inputs independent of decoding and preview restrictions

**Files:**

- Modify: `src/agent_search_gateway/providers/web/scrapegraphai.py:52-182`, `src/agent_search_gateway/providers/web/apify.py:28-152`, `src/agent_search_gateway/providers/web/deepseek.py:109-220`
- Modify: `src/agent_search_gateway/providers/web/jina.py:8-35`, `src/agent_search_gateway/providers/defaults.py:38-239`, `tests/support/provider_option_cases.py`
- Modify: `tests/providers/test_provider_options.py`
- Test: `tests/providers/web/test_scrapegraphai.py`, `tests/providers/web/test_apify.py`, `tests/providers/web/test_deepseek.py`
- Test: `tests/providers/web/test_jina.py`, `tests/acceptance/test_apify.py`, `tests/acceptance/test_deepseek.py`
- Test: `tests/providers/test_provider_response_decoding.py`
- Read: `tests/support/response_decoding.py`
- Docs: Testing A07 and §5.2.

- [ ] **Step 1: Write the failing test**

Add an ordinary nested field to DeepSeek Search. Assert it survives beside the exact query, no body is requested, no preview is projected and the normal result maps once. Repeat Fetch with its own marker. Then test the remaining registrations, including the JSON-to-text path.

- [ ] **Step 2: Verify the expected failure**

```bash
uv run --extra mcp pytest -q tests/providers/test_provider_options.py::test_deepseek_native_fields_preserve_metadata_and_private_previews
```

These adapters build their entire input as literals and cannot forward a separate object.

- [ ] **Step 3: Implement the smallest passing change**

```text
DeepSeek -> protect query or url, retain existing 1–128 query and URL length/userinfo checks
Apify -> protect actor endpoints, query or url, and Fetch Markdown formats
ScrapeGraphAI -> protect query or url and formats=[{"type":"markdown"}] on Fetch
Jina -> Fetch only, protect url, preserve X-No-Cache header and text response
```

Use the current endpoints, authentication, limits, response checks and metadata behavior. DeepSeek and Apify keep their stricter preview settings on plain requests too. Retain Apify's original URL, target status and nonblank Markdown checks. Pass the privacy flag into Jina's `request_text`. Assert synthetic input affects no headers, parser or result metadata. Check malformed and partial payloads with `wire_decode_counts` for the standard JSON routes.

- [ ] **Step 4: Verify the change and run the full suite**

```bash
uv run --extra mcp pytest -q tests/providers/test_provider_options.py::test_deepseek_native_fields_preserve_metadata_and_private_previews &&
uv run --extra mcp pytest -q tests/providers/test_provider_options.py tests/providers/web/test_scrapegraphai.py tests/providers/web/test_apify.py tests/providers/web/test_deepseek.py tests/providers/web/test_jina.py tests/providers/test_provider_response_decoding.py tests/acceptance/test_deepseek.py &&
uv run --extra mcp pytest -q
```

Seven more operations forward only the intended fields. Existing target checks, decode counts and suppression remain intact. The full offline suite must pass.

- [ ] **Step 5: Refactor with tests green**

Keep response projection and option composition independent. Retain the existing text and custom decoder paths. Rerun both checks below and expect both to pass.

```bash
uv run --extra mcp pytest -q tests/providers/test_provider_options.py::test_deepseek_native_fields_preserve_metadata_and_private_previews && uv run --extra mcp pytest -q
```

### Task 14: Encode query and mixed transports once at the existing builder

**Files:**

- Modify: `src/agent_search_gateway/providers/web/brave.py:44-110`, `src/agent_search_gateway/providers/web/serpapi.py:18-45`, `src/agent_search_gateway/providers/web/tinyfish.py:36-117`
- Modify: `src/agent_search_gateway/providers/web/keenable.py:91-214`, `src/agent_search_gateway/providers/defaults.py:38-239`, `tests/support/provider_option_cases.py`
- Modify: `tests/providers/test_provider_options.py`
- Test: `tests/providers/web/test_brave.py`, `tests/providers/web/test_serpapi.py`, `tests/providers/web/test_tinyfish.py`
- Test: `tests/providers/web/test_keenable.py`, `tests/providers/web/test_search_result_tolerance.py`, `tests/runtime/test_new_web_runtime_assembly.py`
- Docs: Testing §4.1 and A05.

- [ ] **Step 1: Write the failing test**

Capture raw bytes and ordered decoded pairs for a Brave query and native field containing `雪 +%&` and a blank string. Expect one query, one effective count, correct auth and no embedded unescaped separator. Check unsupported nested values before sending. Repeat for both mixed adapters in opposite directions.

- [ ] **Step 2: Verify the expected failure**

```bash
uv run --extra mcp pytest -q tests/providers/test_provider_options.py::test_brave_query_values_survive_one_encoding
```

The existing Brave builder supplies only q and count. A supplied additional key is absent.

- [ ] **Step 3: Implement the smallest passing change**

```text
Brave Search   -> core q, default count=10, urlencode once
SerpApi Search -> core engine=google, q and credential api_key, urlencode once
TinyFish       -> Search query string uses query, Fetch JSON owns urls and Markdown mode
Keenable       -> Search JSON owns query and defaults max_results=10, Fetch query owns url
```

Compose before the existing URL encoder. Preserve TinyFish's separate endpoints and its link/image output choices. Keep optional exact scalar casing and the existing boolean conventions. Reject query shapes with no defined representation and names the actual encoder interprets as aliases of protected keys. No Python container repr, raw concatenation of option text or second encoding. Verify legal nested JSON on the opposite operation and forbid unsupported Fetch on Brave and SerpApi.

- [ ] **Step 4: Verify the change and run the full suite**

```bash
uv run --extra mcp pytest -q tests/providers/test_provider_options.py::test_brave_query_values_survive_one_encoding &&
uv run --extra mcp pytest -q tests/providers/test_provider_options.py tests/providers/web/test_brave.py tests/providers/web/test_serpapi.py tests/providers/web/test_tinyfish.py tests/providers/web/test_keenable.py &&
uv run --extra mcp pytest -q
```

All six operations produce the expected destinations and exact key multiplicity, including a subsequent plain request. The full offline suite must pass.

- [ ] **Step 5: Refactor with tests green**

Factor the shared scalar shape check into the common pure helper only if the callers agree on it. Keep URL construction in each adapter. Rerun both checks below and expect both to pass.

```bash
uv run --extra mcp pytest -q tests/providers/test_provider_options.py::test_brave_query_values_survive_one_encoding && uv run --extra mcp pytest -q
```

### Task 15: Protect proxy targets, credential bindings and output modes

**Files:**

- Modify: `src/agent_search_gateway/providers/web/brightdata.py:88-244`, `src/agent_search_gateway/providers/web/scrape_do.py:20-58`, `src/agent_search_gateway/providers/web/zenrows.py:53-149`
- Modify: `src/agent_search_gateway/providers/web/decodo.py:127-200`, `src/agent_search_gateway/providers/web/scrapingdog.py:20-58`, `src/agent_search_gateway/providers/web/scraperapi.py:20-60`
- Modify: `src/agent_search_gateway/providers/web/scrapingant.py:23-89`, `src/agent_search_gateway/providers/defaults.py:38-239`, `tests/support/provider_option_cases.py`
- Modify: `tests/providers/test_provider_options.py`
- Test: `tests/providers/web/test_brightdata.py`, `tests/providers/web/test_scrape_do.py`, `tests/providers/web/test_zenrows.py`
- Test: `tests/providers/web/test_decodo.py`, `tests/providers/web/test_scrapingdog.py`, `tests/providers/web/test_scraperapi.py`
- Test: `tests/providers/web/test_scrapingant.py`, `tests/providers/web/test_zenrows_decodo_redaction.py`, `tests/acceptance/test_zenrows_decodo.py`
- Test: `tests/runtime/test_provider_proxy.py`
- Docs: Testing A05, F03 and §5.2.

- [ ] **Step 1: Write the failing test**

Record a Bright Data search using credential-bound zones and an additional outer JSON field. Parse the embedded Google URL separately. Assert only the original `q` and `brd_json=1` are there. Attempt to supply the zone, URL, format and their known aliases. Repeat using different members and custom API roots. Verify unsupported operations cannot enable Search for ScrapingAnt.

- [ ] **Step 2: Verify the expected failure**

```bash
uv run --extra mcp pytest -q tests/providers/test_provider_options.py::test_brightdata_options_cannot_enter_embedded_google_url
```

There is no policy that composes additional fields at the outer provider boundary while protecting both URLs.

- [ ] **Step 3: Implement the smallest passing change**

| Registration | Placement and protected inputs |
|---|---|
| Bright Data | Outer JSON for both operations. Preserve member zone, URL, raw format, Fetch markdown data format, text response and Search inspector |
| Scrape.do | Query. Preserve token and Search `q` or Fetch `url` and Markdown output |
| ZenRows | Compose outer query inside `_request_url` before encoding. Preserve `apikey`, embedded URL, `mode=auto`, Search `extract=auto` and Fetch `response_type=markdown` |
| Decodo | JSON `query` or `url` with `markdown=true`. Keep the existing custom Fetch text decoder and private Search preview |
| Scrapingdog / ScraperAPI | Query `api_key` and `query` or `url`. Preserve each existing endpoint and text Fetch handling |
| ScrapingAnt | Fetch only. Query `url` and `x-api-key` with its current response path |

```text
build the inner target exactly once from the real query or normalized URL
build protected outer fields with this member's auth, zone and fixed outputs
compose_parameters(outer_core, native) -> json_body or the existing query encoder
send to the configured provider endpoint with the current inspector and decoder
```

Check actual credential endpoint query bindings, method and outer pairs for every member. Merge into an owned mapping, never arbitrary Python keyword expansion into URL helpers. Test normal and debug error responses reflecting values. Reuse existing redaction tests and verify rate gates and inspection continue on retries.

- [ ] **Step 4: Verify the change and run the full suite**

```bash
uv run --extra mcp pytest -q tests/providers/test_provider_options.py::test_brightdata_options_cannot_enter_embedded_google_url &&
uv run --extra mcp pytest -q tests/providers/test_provider_options.py tests/providers/web tests/acceptance/test_zenrows_decodo.py tests/runtime/test_provider_proxy.py &&
uv run --extra mcp pytest -q
```

All 13 proxy operations retain their target, transport and output controls and keep queries out of diagnostics. The full offline suite must pass.

- [ ] **Step 5: Refactor with tests green**

Keep embedded search URL builders independent of outer API fields. Avoid expanding user fields into an executor signature. Rerun both checks below and expect both to pass.

```bash
uv run --extra mcp pytest -q tests/providers/test_provider_options.py::test_brightdata_options_cannot_enter_embedded_google_url && uv run --extra mcp pytest -q
```

### Task 16: Validate You.com once for every eligible transport

**Files:**

- Modify: `src/agent_search_gateway/providers/web/youcom.py:131-441`, `src/agent_search_gateway/providers/defaults.py:38-239`, `tests/support/provider_option_cases.py`
- Modify: `tests/providers/test_provider_options.py`, `src/agent_search_gateway/providers/registry.py:15-28`, `src/agent_search_gateway/config.py:221-309`
- Modify: `src/agent_search_gateway/providers/pooled.py:27-74`
- Test: `tests/providers/web/test_youcom.py`, `tests/runtime/test_optional_credentials.py`, `tests/runtime/test_new_web_runtime_assembly.py`
- Test: `tests/runtime/test_provider_options.py`
- Read: `src/agent_search_gateway/providers/web/_youcom_mcp.py:28-56`, `config.youcom-free.fragment.toml`
- Docs: Testing A04, C05 and F03.

- [ ] **Step 1: Write the failing test**

Build a mixed REST/Free pool with fixed ordering. Fail the first member and let the second succeed. Compare Search count and an ordinary marker across REST JSON and MCP `params.arguments`. Run Fetch in reverse, then JSON and SSE success and error responses. Correlate generated RPC IDs rather than fixing them. Reject an invalid transport-specific control before either member is reserved.

- [ ] **Step 2: Verify the expected failure**

```bash
uv run --extra mcp pytest -q tests/providers/test_provider_options.py::test_youcom_member_fallback_preserves_arguments_and_rpc_metadata
```

Neither the REST body nor the tool arguments currently accept per-call additions. A valid override cannot survive credential fallback.

- [ ] **Step 3: Implement the smallest passing change**

```text
reuse _use_free_mcp for eligible transport facts at config resolution
validate against every eligible member, including alternatives on fallback
Search core query and native count default 10 apply to REST and you-search
Fetch core REST urls + formats=["markdown"] or you-extract url
compose only native fields inside the actual body's argument object
tool_request(rpc_id, tool_name, composed_arguments) builds the unchanged envelope
```

Keep both target spellings reserved on both transports. Reject method, id, tool name, params, arguments, metadata and header controls. Preserve the exact official endpoint rules, authentication split, protocol headers, `_meta`, response size bound, isolated client defaults, custom decoder and private previews. Bind only safe transport information to validators. A disabled supported operation needs no live member or API key to validate its declaration.

- [ ] **Step 4: Verify the change and run the full suite**

```bash
uv run --extra mcp pytest -q tests/providers/test_provider_options.py::test_youcom_member_fallback_preserves_arguments_and_rpc_metadata &&
uv run --extra mcp pytest -q tests/providers/test_provider_options.py tests/providers/web/test_youcom.py tests/runtime/test_optional_credentials.py tests/runtime/test_provider_options.py tests/docs/test_documented_config.py &&
uv run --extra mcp pytest -q
```

Each member places the same logical options inside its existing transport. The RPC envelope, result parser, stream correlation and key policy are unchanged. The full offline suite must pass.

- [ ] **Step 5: Refactor with tests green**

Keep the transport decision in the adapter. Reuse the existing RPC builder unchanged. Rerun both checks below and expect both to pass.

```bash
uv run --extra mcp pytest -q tests/providers/test_provider_options.py::test_youcom_member_fallback_preserves_arguments_and_rpc_metadata && uv run --extra mcp pytest -q
```

### Task 17: Isolate concurrent native branches and close the registry matrix

**Files:**

- Modify: `src/agent_search_gateway/providers/web/baiduqianfan.py:41-274`, `src/agent_search_gateway/providers/web/zhihu.py:65-182`, `src/agent_search_gateway/providers/defaults.py:38-239`
- Modify: `tests/support/provider_option_cases.py`, `tests/providers/test_provider_options.py`
- Test: `tests/providers/web/test_baiduqianfan.py`, `tests/providers/web/test_zhihu.py`, `tests/providers/test_registry.py`
- Test: `tests/providers/academic/test_registry_defaults.py`, `tests/providers/test_provider_response_decoding.py`, `tests/observability/test_provider_event_logging.py`
- Read: `src/agent_search_gateway/providers/academic/defaults.py:21-64`
- Docs: Testing §§4.1–4.2, A03 and F07.

- [ ] **Step 1: Write the failing test**

Start a Baidu Search with two distinct branch markers, then only one. Assert both calls still execute, with exactly the intended marker on each. Supply a malformed second branch, non-object or unknown branch and verify neither starts. Repeat for Zhihu, reverse completion and force one failed source. Cancel during both calls and verify finalizers complete.

- [ ] **Step 2: Verify the expected failure**

```bash
uv run --extra mcp pytest -q tests/providers/test_provider_options.py::test_baidu_branches_receive_only_their_own_fields
```

There is no branch-level input boundary. The current helpers take only the query or branch name.

- [ ] **Step 3: Implement the smallest passing change**

```text
Baidu Search allows exactly web_search and agentic_search as optional object keys
  protect web messages and search source, retain edition and resource filter defaults
  protect agentic query, default count=10
Zhihu Search allows exactly zhihu_search and global_search as optional object keys
  protect Query and existing authorization/timestamp headers
  compose and urlencode each branch separately
validate both branch policies before scheduling
pass a distinct branch object to each helper, run both even if a branch is absent
retain original result order, partial success, double failure and cancellation cleanup
```

Ensure the native root still counts toward the 32 levels. Guard private branch failure logs at their source. Preserve per-attempt header regeneration. Finish with `test_operation_cases_equal_registered_capabilities`. Independently enumerate expected case keys from Web `list_in_registration_order()` plus capability booleans and academic registry entries. Compare that set to both the actual per-registration policies and the independent test inventory. Assert no duplicate fixtures or stale operations. Count 31 Web registrations, 29+24 Web operations and seven academic searches. Count branches and You.com variants separately. Include providers absent from the sample config. Check unsupported operations on every registration and run strict typing over the completed member signature changes.

- [ ] **Step 4: Verify the change and run the full suite**

```bash
uv run --extra mcp pytest -q tests/providers/test_provider_options.py::test_baidu_branches_receive_only_their_own_fields &&
uv run --extra mcp pytest -q tests/providers/test_provider_options.py tests/providers tests/runtime/test_pooled_providers.py tests/observability/test_provider_event_logging.py && uv run --extra mcp mypy src tests scripts &&
uv run --extra mcp pytest -q
```

All 60 case keys and registration policies correspond one-to-one. The four branches obey their own policies and typing passes. The full offline suite must pass.

- [ ] **Step 5: Refactor with tests green**

Remove any rollout-only scaffolding. Preserve each adapter’s established cancellation handling and avoid generic fan-out inside the shared option resolver. Rerun both checks below and expect both to pass.

```bash
uv run --extra mcp pytest -q tests/providers/test_provider_options.py::test_baidu_branches_receive_only_their_own_fields && uv run --extra mcp pytest -q
```

### Task 18: Bind fixed Unpaywall defaults inside the DOI cache

**Files:**

- Modify: `src/agent_search_gateway/providers/academic/unpaywall.py:58-94`, `src/agent_search_gateway/providers/academic/defaults.py:53-64`, `src/agent_search_gateway/providers/contracts.py:98-103`
- Modify: `src/agent_search_gateway/runtime.py:540-558`, `src/agent_search_gateway/providers/pooled.py:83-90`, `tests/runtime/test_academic_runtime_assembly.py`
- Modify: `tests/providers/academic/test_unpaywall.py`, `tests/academic/test_cached_oa_resolver.py`
- Test: `tests/unit/test_config_provider_options.py`, `tests/academic/test_oa_enrichment.py`, `tests/academic/test_oa_enrichment_concurrency.py`
- Test: `tests/runtime/test_pooled_providers.py`
- Read: `src/agent_search_gateway/academic/cached_resolver.py`, `src/agent_search_gateway/academic/enrichment.py`, `src/agent_search_gateway/orchestrators/paper.py:22-38`
- Docs: Architecture §5.10, error handling §5 and testing §4.3.

- [ ] **Step 1: Write the failing test**

Enable one resolver with `extra_body.resolve` and a synthetic noncolliding query field. Issue concurrent eligible DOI lookups differing in spelling. Capture one encoded canonical DOI path, the member email exactly once and the additional field. Follow with a hit, normal negative, transient error then success and a cancelled waiter. Test a disabled invalid table as well as attempts to replace identity or email.

- [ ] **Step 2: Verify the expected failure**

```bash
uv run --extra mcp pytest -q tests/runtime/test_academic_runtime_assembly.py::test_unpaywall_defaults_apply_only_to_cache_misses
```

The registered OA resolver has no resolve policy and the outgoing query contains only email.

- [ ] **Step 3: Implement the smallest passing change**

```text
register only resolve and reject alternate DOI, contact and auth inputs
resolve and snapshot configured defaults for this Runtime once
CachedOAResolver -> PooledOAResolver.resolve(doi) -> selected member
  internally supply the fixed prepared slice on a physical miss
  quote the normalized DOI as today and combine email with validated query fields
```

Keep `OAResolver.resolve(doi)` on the public facade, cache and enrichment code. Use a separate internal member protocol with keyword-only `effective_options` on the registered Unpaywall implementation. Pass the fixed slice from the pool facade. Preserve unconfigured one-argument calls for existing resolver doubles. Do not inject native keys through `_vendor_adapter`. Preserve 404/no-match caching, coalescing, distinct shared lookup cancellation, failure isolation, transient retry and paper admission. Test coverage for this configuration-only operation is separate from the 60-case matrix. Reject an OA alias supplied as a paper request target in Task 19.

- [ ] **Step 4: Verify the change and run the full suite**

```bash
uv run --extra mcp pytest -q tests/runtime/test_academic_runtime_assembly.py::test_unpaywall_defaults_apply_only_to_cache_misses &&
uv run --extra mcp pytest -q tests/academic tests/providers/academic/test_unpaywall.py tests/runtime/test_academic_runtime_assembly.py tests/runtime/test_pooled_providers.py &&
uv run --extra mcp pytest -q
```

Only physical lookups receive the fixed parameters. Cached outcomes avoid I/O, transient errors remain retryable and all papers survive best-effort failures. The full offline suite must pass.

- [ ] **Step 5: Refactor with tests green**

Keep defaults inside the current resolver lifetime. Do not change cache keys or per-record enrichment interfaces. Rerun both checks below and expect both to pass.

```bash
uv run --extra mcp pytest -q tests/runtime/test_academic_runtime_assembly.py::test_unpaywall_defaults_apply_only_to_cache_misses && uv run --extra mcp pytest -q
```

## Admission, scheduling and delivery

The daemon already invokes separate keyword, paper, LLM and Fetch methods. Keep those boundaries. The mandatory order is strict frame decoding, shutdown rejection, existing request validation and selection, whole-selection preparation, then execution. Never place input validation inside a coroutine already passed to `gather` or a callback already inside `CredentialPool.invoke`. Keep request-ID and resource cleanup active on every exit.

### Task 19: Preflight complete keyword and academic selections before fan-out

**Files:**

- Modify: `src/agent_search_gateway/orchestrators/search.py:97-170`, `src/agent_search_gateway/orchestrators/search.py:569-638`, `src/agent_search_gateway/orchestrators/paper.py:59-159`
- Modify: `src/agent_search_gateway/providers/pooled.py:27-82`, `src/agent_search_gateway/provider_options.py`
- Create: `tests/orchestrators/test_provider_options.py`
- Test: `tests/orchestrators/test_keyword_provider_filtering.py`, `tests/orchestrators/test_paper_provider_filtering.py`, `tests/orchestrators/test_keyword_search_pipeline.py`
- Test: `tests/orchestrators/test_paper_search_pipeline.py`, `tests/runtime/test_request_filtering.py`, `tests/runtime/test_provider_options.py`
- Read: `src/agent_search_gateway/orchestrators/paper.py:22-38`, `src/agent_search_gateway/credential_pool.py:203-269`, `src/agent_search_gateway/url_store.py`
- Read: `src/agent_search_gateway/result_writer.py`
- Docs: Architecture §§5.6–5.7, testing §§2.2–2.3, B04, F01–F03 and F08.

- [ ] **Step 1: Write the failing test**

Select two real logical providers with a valid first slice and an invalid protected input on the last. Assert safe `InputFailure(BAD_REQUEST)` and compare pool cursor, rate and capacity, HTTP attempts, URL store, result directory and OA calls to a clean control. Repeat with an invalid migrated value, an unencodable query object, a disabled or foreign alias with an empty slice and OA name. A valid follow-up must acquire the same first member as the control.

- [ ] **Step 2: Verify the expected failure**

```bash
uv run --extra mcp pytest -q tests/orchestrators/test_provider_options.py::test_invalid_last_target_prevents_first_provider_from_starting
```

The current orchestrators transition directly from selection to gather. There is no option admission barrier protecting the entire selection.

- [ ] **Step 3: Implement the smallest passing change**

```text
keyword_search / paper_search(..., *, request_id, provider=None, options=None)
  validate the existing request and select exactly as today
  validate_targets(canonical map, all selected names)
  in selection order prepare every eligible target with its own search override or {}
  translate only OptionError to InputFailure(BAD_REQUEST) before creating tasks
  gather _run_keyword_pipeline or _run_provider with (target, query, prepared slice)
  pass effective_options to each search call, retain ordinary aggregation
```

Use a concrete list or tuple for the preflight results. Do not interleave preparation and coroutine creation. Keep the existing no-provider codes, empty query and selector errors. Check no-selector maps never narrow selection. With Scholar 20 and Crossref 7, request only Scholar `{"limit":5,"year":"2020-2024"}`. Both run. Crossref keeps its own rows, sort, order and contact. Repeat after omission, then with an exact selector. Exercise same-name Valyu across categories. Keep URL deduplication, natural body admission, order, paper enrichment and JSONL identical.

After successful preflight, an ordinary upstream 400 on one member follows existing fallback, with no same-member retry or removal of the field. Verify a completed empty list still counts and only zero completed pipelines produces `ALL_PROVIDERS_FAILED`. Guard private diagnostic propagation through both provider failure loggers.

- [ ] **Step 4: Verify the change and run the full suite**

```bash
uv run --extra mcp pytest -q tests/orchestrators/test_provider_options.py::test_invalid_last_target_prevents_first_provider_from_starting &&
uv run --extra mcp pytest -q tests/orchestrators tests/runtime/test_provider_options.py tests/runtime/test_request_filtering.py tests/academic &&
uv run --extra mcp pytest -q
```

Local failures have zero observable execution effects. A valid request can still partially succeed after an upstream rejection. The full offline suite must pass.

- [ ] **Step 5: Refactor with tests green**

Share the small synchronous target preparation operation with Fetch. Keep selection logic and pipeline-specific outcomes in their existing owners. Rerun both checks below and expect both to pass.

```bash
uv run --extra mcp pytest -q tests/orchestrators/test_provider_options.py::test_invalid_last_target_prevents_first_provider_from_starting && uv run --extra mcp pytest -q
```

### Task 20: Validate Fetch before cache reuse and pass the leader’s selected slice

**Files:**

- Modify: `src/agent_search_gateway/orchestrators/fetch.py:36-166`, `src/agent_search_gateway/scheduler/fetch.py:23-92`, `src/agent_search_gateway/scheduler/fetch.py:164-195`
- Modify: `src/agent_search_gateway/providers/pooled.py:40-72`, `tests/orchestrators/test_url_fetch_singleflight.py`, `tests/orchestrators/test_url_fetch_admission.py`
- Modify: `tests/scheduler/test_fetch_outcomes.py`, `tests/scheduler/test_fetch_capacity.py`
- Test: `tests/orchestrators/test_url_fetch_flow.py`, `tests/acceptance/test_credential_pool_fetch_state.py`, `tests/runtime/test_singleflight.py`
- Test: `tests/runtime/test_pooled_providers.py`
- Read: `src/agent_search_gateway/concurrency.py`, `src/agent_search_gateway/url_store.py`, `tests/support/controlled.py`
- Docs: Architecture §5.9, error handling §§2 and 5, testing F04–F08.

- [ ] **Step 1: Write the failing test**

Hold an uncached valid leader, join a valid follower with the same normalized URL/focus and a different marker, then submit an invalid follower targeting a missing provider. Bound the await and assert immediate safe rejection without a join, new URL admission, cancellation or reservation. Release the leader. Compare results and captured bodies. Repeat with a different focus.

- [ ] **Step 2: Verify the expected failure**

```bash
uv run --extra mcp pytest -q tests/orchestrators/test_url_fetch_singleflight.py::test_invalid_override_cannot_join_a_valid_fetch_leader
```

Fetch currently enters singleflight immediately after URL/focus normalization. There is no per-caller check before joining.

- [ ] **Step 3: Implement the smallest passing change**

```text
FetchScheduler.prepare_fetch_options(options) -> dict[str, PreparedOptions]
  validate targets against all enabled candidates, prepare each Fetch slice
url_fetch(url, focus=None, *, options=None)
  normalize URL and focus, prepare before SingleflightGroup.do
  capture prepared map only in the leader closure for (normalized URL, normalized focus)
_serialized_url_fetch -> _prepare_content -> _fetch_candidate
  pass prepared explicitly only to the NEED_FETCH path
fetch_until_accepted(url, *, prepared=...) -> _attempt -> fetch_reserved
  pick by selected.provider.name and pass only effective_options for that attempt
  keep the same first reservation, SelectionBudget and finally release
```

Support current direct scheduler callers by preparing bound defaults when `prepared` is omitted. Distinguish an explicitly empty set of candidates from missing arguments. An empty map with no enabled provider may reuse cached content. Only a physical need for a new body raises `NO_URL_FETCH_PROVIDERS`. A nonempty unknown map fails even over a ready record.

Exercise READY, UNAVAILABLE and Search-supplied NEED_JUDGE bodies. A rejected cached body uses the actual Fetch settings. On provider switches use the next slice. Within a member retry preserve the first slice. Test execution-only exhaustion (retryable URL), cheap-check/Judge rejection plus execution failure (semantic unavailable), Judge dependency stop, explicit Safety rejection, stage exceptions and focus summaries. Keep no options in store keys or stage prompts. Cancel a waiting follower, leader, capacity waiter and backoff. Confirm flight, lock, waiter, reservation and later progress.

- [ ] **Step 4: Verify the change and run the full suite**

```bash
uv run --extra mcp pytest -q tests/orchestrators/test_url_fetch_singleflight.py::test_invalid_override_cannot_join_a_valid_fetch_leader &&
uv run --extra mcp pytest -q tests/orchestrators/test_url_fetch_singleflight.py tests/orchestrators/test_url_fetch_flow.py tests/orchestrators/test_url_fetch_admission.py tests/scheduler tests/acceptance/test_credential_pool_fetch_state.py &&
uv run --extra mcp pytest -q
```

Only the leader’s values appear on the wire. Valid cached hits and semantic state transitions are unchanged. An invalid follower cannot inherit success. The full offline suite must pass.

- [ ] **Step 5: Refactor with tests green**

Pass explicit function arguments through the existing state machine. Keep the scheduler free of new mutable request fields and leave URLStore unchanged. Rerun both checks below and expect both to pass.

```bash
uv run --extra mcp pytest -q tests/orchestrators/test_url_fetch_singleflight.py::test_invalid_override_cannot_join_a_valid_fetch_leader && uv run --extra mcp pytest -q
```

### Task 21: Validate effective LLM options against each protocol contract

**Files:**

- Modify: `src/agent_search_gateway/models.py:80-85`, `src/agent_search_gateway/config.py:663-678`, `src/agent_search_gateway/config.py:708-749`
- Modify: `src/agent_search_gateway/config.py:854-875`, `src/agent_search_gateway/providers/llm/openai_chat.py:12-72`, `src/agent_search_gateway/providers/llm/common.py:306-325`
- Create: `src/agent_search_gateway/providers/llm/options.py`, `tests/providers/llm/test_options.py`
- Test: `tests/unit/test_config_llm.py`, `tests/providers/llm/test_openai_chat.py`, `tests/providers/llm/test_openai_responses.py`
- Test: `tests/providers/llm/test_anthropic_messages.py`, `tests/providers/llm/test_gemini_interactions.py`
- Read: `src/agent_search_gateway/providers/llm/openai_responses.py:18-28`, `src/agent_search_gateway/providers/llm/anthropic_messages.py:19-28`, `src/agent_search_gateway/providers/llm/gemini_interactions.py:19-29`
- Docs: Architecture §3, error handling §§2 and 4, testing C06 and §4.3.

- [ ] **Step 1: Write the failing test**

Resolve an Anthropic invocation containing `max_tokens=64` and nested vendor defaults. Override a sibling only, then the budget. Assert 64 is inherited in the first case and a positive override wins in the second. Reject zero, true and missing config defaults before any request. Use the same tests against a duplicate alias/model with a different budget.

- [ ] **Step 2: Verify the expected failure**

```bash
uv run --extra mcp pytest -q tests/providers/llm/test_options.py::test_anthropic_partial_override_inherits_required_max_tokens
```

There is no operation to prepare a new invocation with protocol checks. Validating a partial override as a complete Anthropic body would also reject the first case.

- [ ] **Step 3: Implement the smallest passing change**

```text
prepare_llm_invocation(invocation, protocol, endpoint, override) -> LLMInvocation
  for a supplied override validate the new source, including secrets and reserved paths
  overlay onto the already valid invocation's own deep copy
  validate the complete body for the selected protocol
  return a fresh invocation with extra_body and options_supplied
```

Keep the validation helper pure, depending on models and common options only. Use `options_supplied=bool(override)`. Skip new request constraints for untouched aliases, but preserve deep ownership per selected invocation. For a nonempty override, validate the new layer, check protected paths and validate the merged JSON under the native depth limit. Apply existing protocol rules to the complete effective invocation. Keep legacy invocation configuration on its own validation path. Share the existing native rule table without creating a config/client import cycle. Keep `native_llm_option_error` import compatibility where needed. Validate required config independently across Search, public Fetch and stage pools. Keep Chat's separate reserved `model` and `messages` check and runtime defense. Preserve the legacy config-only boundary, including `test_llm_extra_body_and_unused_fields_keep_their_existing_boundary`. Do not retroactively apply the new request-only secret or depth restrictions to existing config-only invocations. Reject protected fields in a new layer before a merge, even when equal. Never let a request repair invalid mandatory config.

| Protocol pair | Preserve existing constraints |
|---|---|
| `openai / chat_completions` | Own model and messages. Keep distinct Chat checks |
| `openai / responses` | Protect model, input, instructions, conversation, previous response ID and background options |
| `anthropic / messages` | Protect model, system, messages. Positive integer max_tokens and false-only stream |
| `gemini / interactions` | Protect model, input, system_instruction, previous interaction, continuation and agent controls |

For Responses and Interactions keep `stream`, `store` and `background` false-only. Treat legitimate false flags as such when a client already supplies `store=false`. Preserve hosted tools and config-only Fetch pool validation. Hide extra bodies and the internal flag from representations. Leave `AgentInvocation` alone.

- [ ] **Step 4: Verify the change and run the full suite**

```bash
uv run --extra mcp pytest -q tests/providers/llm/test_options.py::test_anthropic_partial_override_inherits_required_max_tokens &&
uv run --extra mcp pytest -q tests/providers/llm tests/unit/test_config_llm.py tests/unit/test_llm_stages.py &&
uv run --extra mcp pytest -q
```

Valid partial overrides inherit their own protocol defaults. Protected fields and invalid effective parameters are rejected without contacting a client. The full offline suite must pass.

- [ ] **Step 5: Refactor with tests green**

Keep the protocol rule source singular and free of concrete client imports. Avoid treating a configured alias as a protocol name. Rerun both checks below and expect both to pass.

```bash
uv run --extra mcp pytest -q tests/providers/llm/test_options.py::test_anthropic_partial_override_inherits_required_max_tokens && uv run --extra mcp pytest -q
```

### Task 22: Prepare ordered LLM invocations before either scope branch and fit private bytes

**Files:**

- Modify: `src/agent_search_gateway/runtime.py:414-423`, `src/agent_search_gateway/orchestrators/search.py:66-95`, `src/agent_search_gateway/orchestrators/search.py:342-367`
- Modify: `src/agent_search_gateway/orchestrators/search.py:547-567`, `src/agent_search_gateway/providers/llm/common.py:111-150`, `src/agent_search_gateway/providers/llm/common.py:175-254`
- Modify: `src/agent_search_gateway/providers/llm/common.py:259-296`, `tests/orchestrators/test_llm_invocation_selection.py`, `tests/orchestrators/test_scoped_llm_search.py`
- Modify: `tests/runtime/test_pooled_providers.py`, `tests/observability/test_provider_option_privacy.py`
- Test: `tests/orchestrators/test_llm_provider_model_filtering.py`, `tests/unit/test_input_limits.py`, `tests/acceptance/test_llm_provider_failover.py`
- Test: `tests/scheduler/test_llm.py`, `tests/providers/llm/test_options.py`
- Read: `src/agent_search_gateway/input_limits.py:175-206`, `src/agent_search_gateway/llm/stages.py:79-145`, `src/agent_search_gateway/providers/pooled.py:108-157`
- Read: `src/agent_search_gateway/runtime.py:590-599`
- Docs: Architecture §5.8, testing §4.3 and F01–F03, F08.

- [ ] **Step 1: Write the failing test**

Use an ordinary first alias and a last alias with a protocol-forbidden override. Select `scope=all` and require `BAD_REQUEST` with no stage calls, selection, output, URL admission or OA activity. Then use two identical alias/model pairs with different defaults and a second model. Observe ordered independent effective settings in web, paper and all, both with and without model intersection.

- [ ] **Step 2: Verify the expected failure**

```bash
uv run --extra mcp pytest -q tests/orchestrators/test_scoped_llm_search.py::test_one_invalid_invocation_rejects_both_all_scope_branches
```

The selection currently sends the original invocation tuple straight to the shared text workflow.

- [ ] **Step 3: Implement the smallest passing change**

```text
Runtime supplies alias -> (protocol, api_endpoint) from config.llm.providers
llm_search validates prompt, scope, alias/model intersection first
validate_targets against the surviving aliases
build one fresh prepared invocation per selected entry, preserving duplicates and order
complete all preparation before _text_search or its gather
feed the same effective settings to both branches without sharing mutable edits
```

Do not turn invocations into a dictionary by alias. Preserve unmatched selector and `NO_LLM_SEARCH_PROVIDERS` errors. In `ProtocolLLMClient.prepare_request` use the merged invocation in the existing encoder. Disable preview projection before fitting when `options_supplied` and suppress HTTP previews via `private_options`. Never enumerate arbitrary keys in `_protocol_metadata`. Sanitize protocol decode failures before retry details, provider and stage loggers receive them. Retain safe config-only diagnostics.

Compare prepared body bytes just inside and outside the budget for all four protocols. Allow only existing message fitting. Keep native fields whole. Unfit input stays `LLM_STAGE_FAILED` with `input_budget_unfit` and zero reservations or HTTP attempts for that invocation. Verify identical prepared bytes across protocol retries, HTTP retries and member fallback with member-specific auth. Check single-branch success, both branches failed and preserved mixed records. With the same alias in Fetch, verify Judge, cleaning, Safety and focus use their own defaults. No override reaches OA or the Agent harness.

- [ ] **Step 4: Verify the change and run the full suite**

```bash
uv run --extra mcp pytest -q tests/orchestrators/test_scoped_llm_search.py::test_one_invalid_invocation_rejects_both_all_scope_branches &&
uv run --extra mcp pytest -q tests/orchestrators/test_llm_invocation_selection.py tests/orchestrators/test_scoped_llm_search.py tests/providers/llm tests/runtime/test_pooled_providers.py tests/acceptance/test_llm_provider_failover.py tests/unit/test_input_limits.py tests/observability/test_provider_option_privacy.py &&
uv run --extra mcp pytest -q
```

Both branches see the same effective parameters. Unrelated invocations retain their defaults. Unfit input and upstream failures retain their pipeline classifications. The full offline suite must pass.

- [ ] **Step 5: Refactor with tests green**

Keep protocol metadata separate from values. Use the current pooled prepare-before-invoke path and reuse the existing byte fitter. Rerun both checks below and expect both to pass.

```bash
uv run --extra mcp pytest -q tests/orchestrators/test_scoped_llm_search.py::test_one_invalid_invocation_rejects_both_all_scope_branches && uv run --extra mcp pytest -q
```

### Task 23: Carry canonical maps across NDJSON and daemon dispatch

**Files:**

- Modify: `src/agent_search_gateway/models.py:107-159`, `src/agent_search_gateway/protocol.py:49-146`, `src/agent_search_gateway/protocol.py:149-228`
- Modify: `src/agent_search_gateway/daemon.py:46-79`, `src/agent_search_gateway/daemon.py:340-500`, `tests/unit/test_protocol_codec.py`
- Modify: `tests/daemon/test_daemon_dispatch.py`, `tests/daemon/test_daemon_debug.py`, `tests/daemon/test_daemon_request_ids.py`
- Modify: `tests/daemon/test_daemon_shutdown.py`
- Test: `tests/unit/test_search_request_selectors.py`, `tests/unit/test_socket_client.py`, `tests/daemon/test_agent_shutdown.py`
- Read: `src/agent_search_gateway/protocol.py:233-291`, `src/agent_search_gateway/errors.py`, `src/agent_search_gateway/request_ids.py`
- Docs: Architecture §§5.5 and 6, testing B04–B07 and F07.

- [ ] **Step 1: Write the failing test**

Decode the raw Parallel request from testing §2.1 and assert an actual `KeywordSearchRequest` with one `parallel` wrapper, then encode it again. Parameterize all four requests. Include an explicit identical alias nested as a native field, `focus:null`, literal non-ASCII contents, default scope elision and omitted maps. Compare pre-change no-option frames byte for byte.

- [ ] **Step 2: Verify the expected failure**

```bash
uv run --extra mcp pytest -q tests/unit/test_protocol_codec.py::test_canonical_options_round_trip_without_rewrapping
```

The current strict request schemas reject the options member. A direct URL Fetch encoding also returns before optional fields can be appended.

- [ ] **Step 3: Implement the smallest passing change**

```text
append options: OptionsMap = field(default_factory=dict, repr=False) on four requests
extend only their exact allowed key sets
  absent -> {}, supplied -> validate_options_map with no public shorthand
  preserve required URL and required nullable focus
encode nonempty outer maps only, preserve the legacy order and conditional fields
_dispatch_business retains shutdown and workflow tracking
_invoke_workflow passes options by keyword to the matching workflow only
```

Preserve unknown-key rejection. Keep Agent and shutdown strict even for `options={}`. Test null, scalars, flat shorthand, duplicate names, non-finite values and foreign canonical keys. Keep malformed frames as `BAD_REQUEST` and policy failures as safe `ErrorResponse` after selection. Do not misclassify empty queries, invalid URLs, no-provider cases, shutdown, protocol or timeout errors.

Measure compact encoded UTF-8 bytes before newline including the wrapper. Send 1 MiB − 1, 1 MiB and 1 MiB + 1, split the oversize input across chunks and append good frames after malformed and excessive input. Keep exactly one rejection per invalid frame and the independent 8 MiB response limit. No truncation. Update all daemon doubles and verify released IDs and active-work tracking on success, input errors, exceptions and cancellation.

Exercise unexpected preflight exceptions with secret markers in debug mode. Return the existing generic `PROTOCOL_ERROR`. Suppress unsafe traceback text at the failure boundary for affected requests, including new config defaults even without a map. Keep safe unmodified debug behavior covered by `test_daemon_debug.py`. Pass an explicit safe privacy indication or use a sanitized preflight boundary for config-only errors. Never attach raw exception text to a public error.

- [ ] **Step 4: Verify the change and run the full suite**

```bash
uv run --extra mcp pytest -q tests/unit/test_protocol_codec.py::test_canonical_options_round_trip_without_rewrapping &&
uv run --extra mcp pytest -q tests/unit/test_protocol_codec.py tests/unit/test_search_request_selectors.py tests/unit/test_socket_client.py tests/daemon &&
uv run --extra mcp pytest -q
```

Four schemas round-trip, old bytes remain stable, an oversized frame cannot poison a following request and daemon errors remain safe. The full offline suite must pass.

- [ ] **Step 5: Refactor with tests green**

Share map decoding and conditional serialization without allowing URL Fetch to access a provider attribute or letting Agent inherit options. Rerun both checks below and expect both to pass.

```bash
uv run --extra mcp pytest -q tests/unit/test_protocol_codec.py::test_canonical_options_round_trip_without_rewrapping && uv run --extra mcp pytest -q
```

### Task 24: Add one safe CLI flag on the four supported commands

**Files:**

- Modify: `src/agent_search_gateway/cli.py:51-139`, `src/agent_search_gateway/cli.py:221-259`, `tests/cli/test_cli.py:87-207`
- Modify: `tests/acceptance/test_search_cost_arxiv_proxy_cli.py:52-120`
- Test: `tests/unit/test_protocol_codec.py`, `tests/unit/test_provider_options.py`, `tests/observability/test_provider_option_privacy.py`
- Docs: Architecture §§5.3 and 6, testing §§2.1–2.3 and B01, B03–B04, B07.

- [ ] **Step 1: Write the failing test**

Use `_invoke_selector_cli` with a trimmed Parallel selector and a JSON field `objective`. Compare the typed request to the full map form. Check all four commands, a model-only filter, two providers, a single eligible provider without a selector and positional Fetch focus. Compare stdout, stderr, exit and call count. Start with an assertion that the supported subcommand advertises the flag.

- [ ] **Step 2: Verify the expected failure**

```bash
uv run --extra mcp pytest -q tests/cli/test_cli.py::test_options_shorthand_sends_one_canonical_map
```

Argparse rejects the new flag and can include the supplied JSON in an unrecognized-argument error.

- [ ] **Step 3: Implement the smallest passing change**

```text
build_parser adds --options JSON once on keyword, paper, llm search and url-fetch
reject a second occurrence, missing argument or unsupported command with safe usage, exit 2
_request_from_args
  keep query, prompt, URL, focus, scope and selector normalization
  when supplied, strict_json_loads -> normalize_options(provider or None, value)
  translate known parsing and shape errors to safe InputFailure before client
  construct the typed request using options=...
```

Prevent argparse from echoing arguments, including repeated flags, `--options=...` and accidental positional consumption on unsupported commands. Exercise invalid JSON, escaped duplicates, excessive nesting, null, arrays, ambiguous wrappers and unpaired surrogates. Require exit 1, empty stdout, safe stderr and zero socket requests for object errors. Keep usage errors at 2, daemon input errors at 1 and existing unavailable/timeout behavior. Preserve Agent, doctor, status, start and stop.

Use the temporary Runtime in `_gateway` to run CLI Search and Fetch. Compare the actual outbound Parallel body to the independent reference below. Verify the next request uses configured values, then use a fresh URL to check Fetch has independent defaults. CLI success still returns a path or literal text. Show map syntax, selector shorthand, map-only Fetch, lack of provider selection and a no-secrets warning in command help.

- [ ] **Step 4: Verify the change and run the full suite**

```bash
uv run --extra mcp pytest -q tests/cli/test_cli.py::test_options_shorthand_sends_one_canonical_map &&
uv run --extra mcp pytest -q tests/cli tests/acceptance/test_search_cost_arxiv_proxy_cli.py tests/unit/test_protocol_codec.py &&
uv run --extra mcp pytest -q
```

Exactly one canonical map reaches the client. Invalid inputs never contact the socket. No private marker occurs in usage, stderr or stdout. The full offline suite must pass.

- [ ] **Step 5: Refactor with tests green**

Share the flag action and safe parser error path. Keep normalization in the common module and client output formatting unchanged. Rerun both checks below and expect both to pass.

```bash
uv run --extra mcp pytest -q tests/cli/test_cli.py::test_options_shorthand_sends_one_canonical_map && uv run --extra mcp pytest -q
```

### Reference request for Tasks 24 and 25

Use a disposable configuration with Search `mode="turbo"` and `advanced_settings.fetch_policy` containing `max_age_seconds=3600`, `timeout_seconds=15`, `disable_cache_fallback=true`. Keep Fetch settings distinct. Run this command through the temporary test daemon.

```bash
asg keyword-search "retrieval" --provider parallel --options '{"objective":"Find benchmark reports","advanced_settings":{"fetch_policy":{"timeout_seconds":8,"disable_cache_fallback":false}}}'
```

The equivalent MCP arguments and canonical request frame have the same map. Add only `"type":"keyword_search"` to the following object for the direct socket.

```json
{
  "query": "retrieval",
  "provider": "parallel",
  "options": {
    "parallel": {
      "objective": "Find benchmark reports",
      "advanced_settings": {
        "fetch_policy": {"timeout_seconds": 8, "disable_cache_fallback": false}
      }
    }
  }
}
```

Expect one POST to the configured Search endpoint per call. Compare the complete JSON object independently.

```json
{
  "search_queries": ["retrieval"],
  "mode": "turbo",
  "objective": "Find benchmark reports",
  "advanced_settings": {
    "fetch_policy": {
      "max_age_seconds": 3600,
      "timeout_seconds": 8,
      "disable_cache_fallback": false
    }
  }
}
```

The next unmodified Search omits `objective` and restores 15 and true. A configuration without Search defaults sends only `search_queries`. An uncached Extract uses its own policy with `advanced_settings.full_content=true`.

### Task 25: Publish strict MCP schemas and verify CLI, socket, stdio and HTTP parity

**Files:**

- Modify: `src/agent_search_gateway/mcp/server.py:22-121`, `src/agent_search_gateway/mcp/adapter.py:49-68`, `src/agent_search_gateway/mcp/adapter.py:138-218`
- Modify: `tests/mcp/test_server.py:29-254`, `tests/mcp/test_adapter.py`, `tests/mcp/test_shared_daemon.py`
- Modify: `tests/mcp/test_stdio.py`, `tests/mcp/test_streamable_http.py`, `tests/docs/test_installation_contract.py:128-151`
- Test: `tests/mcp/test_result_files.py`, `tests/mcp/test_entrypoint.py`
- Read: `tests/mcp/_support.py:31-223`, `src/agent_search_gateway/mcp/__main__.py`
- Docs: `docs/public-interface.md:27-43`
- Docs: Architecture §5.4, testing B02–B04, B07 and §6.

- [ ] **Step 1: Write the failing test**

Change the exact expected discovery properties first. Assert five tools, four optional non-null object fields, strict top-level keys, unchanged required, scope and nullable fields, and no options on Agent. Compare actual `GatewayAdapter` calls and the CLI request objects. Exercise SDK-materialized dictionaries as received.

- [ ] **Step 2: Verify the expected failure**

```bash
uv run --extra mcp pytest -q tests/mcp/test_server.py::test_discovery_tool_contract
```

The current schemas lack options. LLM and Agent share a single prompt argument model and would both gain the field if that model were modified in place.

- [ ] **Step 3: Implement the smallest passing change**

```text
add options: dict[str, object] with Field(default_factory=dict) to Query and Fetch
derive a distinct LLM prompt schema, leave Agent on the original prompt model
dispatch LLM before its base type and pass options only to supported methods
GatewayAdapter trims selectors, normalizes public options exactly once and builds requests
call_tool translates shape or wrapper OptionError to fixed MCPError(INVALID_PARAMS)
daemon BAD_REQUEST -> existing safe AdapterFailure and isError=true
```

Use field-presence tracking for omission on an explicit selector so an omitted field never creates a wrapper. Reject explicit null at the schema. For direct adapter calls distinguish omitted arguments from user-supplied null. Catch local option validation outside the broad execution failure handler. Ensure SDK validation cannot echo invalid option instances before the fixed server error is applied. Test this through both actual transports. Keep arbitrary daemon text out of MCP errors, mention selectors, scope and options in the safe mapping and preserve result path/kind checks. Check error recovery with the same session. Update the patched adapter method signature in the unexpected-error test.

Update the four exact public signature rows and the matching installation contract in the same change. Use `keyword_search(query, provider=null, options={})`, `paper_search(query, provider=null, options={})`, `llm_search(prompt, scope="web", provider=null, model=null, options={})` and `url_fetch(url, focus=null, options={})`. Update tool descriptions with targeting, cache behavior and the warning against secrets. Document `options={}` as an optional object, never nullable. Keep `agent_search(prompt, scope="web", provider=null, model=null)` unchanged. Keep examples outside the signature table so the table assertion sees exactly five rows.

Start one temporary daemon using the existing shared-daemon fixture pattern. Send the reference through CLI, raw socket, real stdio and Streamable HTTP. Repeat an academic source override, LLM selection and a Fetch map. Use distinct cold URLs for independent physical Fetch assertions and repeat a warm one to prove reuse. Check identical native parameters, CLI result path vs exact MCP JSONL bytes, Fetch literal text, error flags, one call per intended operation and no option metadata in outputs or filenames. Test malformed input with zero RPC, valid but ineligible target with a safe daemon error, and recovery after each.

- [ ] **Step 4: Verify the change and run the full suite**

```bash
uv run --extra mcp pytest -q tests/mcp/test_server.py::test_discovery_tool_contract &&
uv run --extra mcp pytest -q tests/mcp tests/docs/test_installation_contract.py tests/cli tests/daemon &&
uv run --extra mcp pytest -q
```

All four public tools work over both frontends. Agent remains strict and the two error classes produce the expected protocol or tool outcome. The full offline suite must pass.

- [ ] **Step 5: Refactor with tests green**

Keep shared normalization out of socket decoding. Preserve transport lifetimes, file security checks, cancellation and the five-tool inventory. Rerun both checks below and expect both to pass.

```bash
uv run --extra mcp pytest -q tests/mcp/test_server.py::test_discovery_tool_contract && uv run --extra mcp pytest -q
```

### Task 26: Publish the breaking migration and runnable user examples

**Files:**

- Docs: `README.md:301-501`, `README.md:612-711`, `README.md:986-1062`
- Docs: `docs/public-interface.md:19-161`, `docs/public-interface.md:287-289`, `CHANGELOG.md:9-11`
- Docs: `config.example.toml`
- Modify: `tests/docs/test_documented_config.py`, `tests/docs/test_installation_contract.py`
- Read: `config.youcom-free.fragment.toml`, `docs/youcom-free-mcp.md`, `CONTRIBUTING.md`
- Docs: Architecture §§1, 3 and 6, testing §6.

- [ ] **Step 1: Write the failing test**

Assert all 11 old and new paths in a migration section and a breaking entry under Unreleased. Parse each new TOML example into a minimal valid table using `tomllib` and `resolve_config` with `_stub_environment`. Parse runnable CLI snippets with `shlex.split` and the real parser, then check typed requests. Validate MCP examples against discovery. Exercise both example configurations, including the Free You.com fragment.

- [ ] **Step 2: Verify the expected failure**

```bash
uv run --extra mcp pytest -q tests/docs/test_documented_config.py::test_provider_option_migration_and_examples_match_runtime
```

The old guide still teaches constructor spellings and treats some optional API fields or fixed counts as unavailable. It lacks per-request native options and migration guidance.

- [ ] **Step 3: Implement the smallest passing change**

```text
document defaults < operation config < request and disjoint protected core
show a native Parallel objective and nested one-field override
show a multi-provider map, academic year and limit, LLM search and Fetch map
show configuration-only OA and existing invocation-level Fetch LLM settings
compare each old path to its single replacement, exact casing and omission behavior
```

Document strict optional objects, depth and request frame bounds, duplicate handling, null as a literal on supporting transports, whole-array replacement, no deletion and no cross-provider translation. Clarify shorthand ambiguity, exact case matching and models without providers. Explicitly cover Baidu and Zhihu wrappers, mixed credential transports, cache hits, unavailable state, leader wins, fallback and normalized focus. Fetch has no provider selector or refresh guarantee. Explain why an upstream rejection may still yield partial results.

Update provider notes with their actual default behavior including Open WebSearch's conditional limit, arXiv compiler settings, and fixed output controls. Do not mark upstream acceptance, cost or freshness as guaranteed. No secrets in options. Accepted fields go to upstream providers and command arguments may be visible in shell history or process lists. Explain preview limits and separate configuration credentials. Recommend matching CLI, daemon, MCP and sample versions, manually migrating the file, running doctor, then restarting. Preserve working invocation-level examples. Mark the breaking change in the changelog and future PR without editing release metadata or historical docs. The repository's versioning policy treats a public configuration break as a major release. Leave release selection and publishing to the release workflow.

- [ ] **Step 4: Verify the change and run the full suite**

```bash
uv run --extra mcp pytest -q tests/docs/test_documented_config.py::test_provider_option_migration_and_examples_match_runtime &&
uv run --extra mcp pytest -q tests/docs tests/doctor tests/cli tests/mcp/test_server.py &&
uv run --extra mcp pytest -q
```

Every sample resolves without live credentials or traffic, all 11 mappings are present, signatures match and obsolete keys occur only in intentional migration, history or rejection examples. The full offline suite must pass.

- [ ] **Step 5: Refactor with tests green**

Keep a single detailed migration table and link to it from shorter sections. Preserve the existing installation examples and packaging contract. Rerun both checks below and expect both to pass.

```bash
uv run --extra mcp pytest -q tests/docs/test_documented_config.py::test_provider_option_migration_and_examples_match_runtime && uv run --extra mcp pytest -q
```

### Task 27: Prove isolation through failures, retries and debug reporting

**Files:**

- Create: `tests/acceptance/test_provider_options.py`
- Modify: `tests/observability/test_provider_option_privacy.py`
- Test: `tests/acceptance/test_debug_and_doctor.py`, `tests/acceptance/test_credential_pool_fetch_state.py`, `tests/acceptance/test_llm_provider_failover.py`
- Test: `tests/runtime/test_credential_pool.py`, `tests/runtime/test_rate_gate.py`, `tests/daemon/test_daemon_request_ids.py`
- Test: `tests/daemon/test_daemon_shutdown.py`
- Read: `src/agent_search_gateway/providers/diagnostics.py:102-173`, `src/agent_search_gateway/providers/http.py:384-765`, `src/agent_search_gateway/providers/pooled.py:27-157`
- Read: `src/agent_search_gateway/orchestrators/search.py:547-567`, `src/agent_search_gateway/orchestrators/paper.py:160-177`, `src/agent_search_gateway/scheduler/fetch.py:309-336`
- Read: `src/agent_search_gateway/llm/stages.py:203-255`, `src/agent_search_gateway/daemon.py:478-500`, `src/agent_search_gateway/observability.py:370-418`
- Read: `tests/support/controlled.py`, `tests/support/logging.py`, `tests/support/response_decoding.py`
- Docs: Testing §§2.3, 5.1–5.2, F01–F08. Error handling §§5–7.

- [ ] **Step 1: Write the failing test**

Overlap two requests on a single Runtime, using a gate after preparation. One request carries nested synthetic keys, a list value and an encoded query marker echoed in a controlled failure. The other carries no options. Complete in reverse order. Capture raw LogRecord fields before formatting and the rendered normal/debug output. Assert no private markers in either channel, even during credential fallback. Assert useful ordinary diagnostics still appear. Run one plain follow-up.

- [ ] **Step 2: Verify the expected failure**

```bash
uv run --extra mcp pytest -q tests/acceptance/test_provider_options.py::test_private_retry_and_plain_sibling_do_not_share_diagnostics
```

An incomplete privacy boundary exposes a marker or suppresses a permitted sibling diagnostic. If prior tasks already eliminate both failures, record this as regression coverage and proceed without an artificial production edit.

- [ ] **Step 3: Implement the smallest passing change**

```text
for each row below start from independent temp paths and hand-written expectations
  snapshot request, URL/DOI state, calls, result paths, admission and pool counters
  drive the selected event order with ControlledProvider and ManualClock
  release barriers in finally and inspect available capacity and remaining tasks
  compare the next unmodified call with the clean run
```

| Probe | Required observation |
|---|---|
| Bad last target, then a good request | No provider, LLM, quota, cursor change, output, OA lookup, URL admission, cache mutation or flight on local error |
| 408, 429, 5xx, timeout, nonretryable inspector and ordinary 400 | Existing inspector priority, Retry-After/backoff, deadlines, physical counts and same-member retry policy. Ordinary 400 can fall through to another credential. No field stripping |
| Two simultaneous prepared values, reversed completion | Separate defaults, slices and retries. Member change affects authentication alone within compatible transports |
| Fetch rejection or exhaustion, ready/unavailable/NEED_JUDGE | Correct semantic precedence and stage outcomes, no forced refresh or unchecked content |
| Follower, leader, capacity and retry cancellation, shutdown | No extra attempt or fallback, no poisoned record, no orphan tasks and IDs, locks and gates released |
| Empty completed source, partial result, all failed | Preserve existing success and failure aggregation and result paths |

Run marker probes through malformed CLI/MCP and raw frames, stale TOML and doctor, protected paths, unexpected preflight failure, HTTP success, errors, XML/text, custom MCP responses, LLM protocol retry and reflected malformed payloads. Check parsed failures, tracebacks, request repr, tools, JSONL and result paths with unrelated success text. Check raw and percent-encoded forms, key names and mock credentials. Include a configuration-only native option and a plain config-only LLM control. Assert no change in source mappings, shared adapters or URL/DOI identities.

If a real assertion fails, isolate it first and fix the earliest leaking or state-changing producer in the preceding owning task. Recheck its no-option control. Preserve the existing request and response decoders, HTTP inspection, pool and cancellation logic. Never solve a leak by removing required return content or disabling global logging.

- [ ] **Step 4: Verify the change and run the full suite**

```bash
uv run --extra mcp pytest -q tests/acceptance/test_provider_options.py::test_private_retry_and_plain_sibling_do_not_share_diagnostics &&
uv run --extra mcp pytest -q tests/acceptance tests/observability tests/runtime tests/daemon tests/orchestrators tests/scheduler &&
uv run --extra mcp pytest -q
```

No marker escapes. State and attempt counts match the corresponding control across retries and cancellation. Successful empty, partial and failed outcomes remain distinct. The full offline suite must pass.

- [ ] **Step 5: Refactor with tests green**

Consolidate fixtures only where observed requests are still independent of production helpers. Keep assertions on real effects and deterministic ordering. Rerun both checks below and expect both to pass.

```bash
uv run --extra mcp pytest -q tests/acceptance/test_provider_options.py::test_private_retry_and_plain_sibling_do_not_share_diagnostics && uv run --extra mcp pytest -q
```

### Task 28: Verify a site example against the parser and close the acceptance checks

**Files:**

- Docs: `docs/site/index.html:149-179`
- Modify: `tests/docs/test_installation_contract.py:57-71`
- Test: `tests/docs/test_documented_config.py`, `tests/mcp/test_server.py`, `tests/providers/test_provider_options.py`
- Test: `tests/unit/test_config_provider_options.py`
- Read: `scripts/build_docs.py:24-59`, `.github/workflows/ci.yml`, `pyproject.toml:73-87`
- Read: `CONTRIBUTING.md:24-42`
- Docs: Testing §6. No release, upload or public issue action is part of this change.

- [ ] **Step 1: Write the failing test**

Extract the new example from the landing template, HTML-unescape and tokenize it, then use `build_parser` and `_request_from_args` to compare a canonical request. Check that it links to the migration guide and does not present the historical installation tag as having this feature.

- [ ] **Step 2: Verify the expected failure**

```bash
uv run --extra mcp pytest -q tests/docs/test_installation_contract.py::test_site_options_example_builds_a_canonical_request
```

The site currently contains installation and navigation only. There is no runnable provider-option example.

- [ ] **Step 3: Implement the smallest passing change**

```text
read the new landing-page example and decode HTML entities
tokenize the displayed command, remove only the executable name
parse the remaining arguments through the actual CLI
assert request.options == {"parallel":{"objective":"Find benchmark reports"}}
assert the migration link matches the README heading
```

Add a short HTML-escaped Search example with explicit `--provider parallel` and a native `objective`, plus a version-matched migration link. Keep the historical install example and existing cards. Change only the source template. Run the full checks below after the focused cycle. Verify the generated landing page and internal reference in the task worktree without committing generated files.

- [ ] **Step 4: Verify the change and run the full suite**

```bash
uv run --extra mcp pytest -q tests/docs/test_installation_contract.py::test_site_options_example_builds_a_canonical_request &&
uv run --extra mcp pytest -q tests/docs tests/mcp/test_server.py tests/providers/test_provider_options.py tests/unit/test_config_provider_options.py &&
uv run --extra mcp pytest -q
```

The displayed command parses into the same canonical map as the CLI tests. The existing site and installation checks still pass. The full offline suite must pass.

- [ ] **Step 5: Refactor with tests green**

Reuse the documentation example parser where possible. Keep the template self-contained. Rerun both checks below and expect both to pass.

```bash
uv run --extra mcp pytest -q tests/docs/test_installation_contract.py::test_site_options_example_builds_a_canonical_request && uv run --extra mcp pytest -q
```

### Required final verification

Run from the implementation worktree, with the same environment used for the tests. Use a Python 3.11+ shell environment with uv available. The docs builder regenerates the local `site/` output. Keep generated artifacts out of the change.

```bash
uv sync --locked --all-groups --extra mcp
uv run --extra mcp ruff format --check src tests scripts
uv run --extra mcp ruff check .
uv run --extra mcp mypy src tests scripts
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v
uv run --group docs --extra mcp python scripts/build_docs.py
test -s site/index.html && test -s site/api/agent_search_gateway.html
```

All commands must exit 0. Expect no formatting or lint differences, no mypy errors, no offline failures and both generated pages present. Preserve the CI matrix on Ubuntu Python 3.11–3.14 and macOS Python 3.12. Record locally executed combinations separately from CI coverage.

Live checks are optional and outside the offline proof. If opted in, use an isolated daemon configuration, a real supported value, low request volume and only the intended providers. A useful set is Parallel `objective`, an academic limit and one fresh URL with only one eligible Fetch provider. Set `WEB_SEARCH_RUN_INTEGRATION=1` only for selected live tests. Existing connectivity tests do not prove option delivery. Never send synthetic unknown fields, secret markers or deliberate invalid inputs to a live service. Record skips and upstream limitations explicitly.

Report the implementation revision, interpreter, actual commands, passed/failed/skipped counts, 60-case inventory difference, 11-row migration results, concurrency observations, privacy assertions and untested live paths. A missing capability, protected-field bypass, invalid-request side effect, cross-target contamination, secret exposure, no-option regression or failed required check blocks acceptance. Keep implementation evidence separate from this plan.

## Design coverage and consistency review

| Design requirement | Implementing tasks and observable proof |
|---|---|
| Architecture §§1–4, testing U01–U09 | 1–6. Strict JSON, exact map boundary, deep merge, path checks, isolated carrier, independent fake registration and credential kwargs |
| Architecture §§5.1–5.2, C01–C06 | 5–10, 16, 18, 21, 26. Doctor/start rejection, disabled operations, defaults, all credential variants and all 11 migrations |
| Architecture §§5.3–5.5, B01–B07 | 1, 3, 23–25. Usage vs input vs RPC errors, normalized requests, byte limits, recovery and real frontend peers |
| Testing §§2.1–2.3 and 4.1–4.2, A01–A07 | 5, 7–17, 19, 24–25. Handwritten body/query oracles, registry equality, alternate endpoints and branch isolation |
| Architecture §§5.6–5.7 and 5.10 | 11–12, 18–19. Selected Web and paper targets, OA lifetime, deduplication, staged records and ordered completion |
| Architecture §5.8 and testing §4.3 | 18, 21–22. Four LLM protocols, duplicate invocations, fitting, prepared retry bytes, internal Fetch and Agent isolation |
| Architecture §5.9, F04–F07 | 6, 20, 23, 27. Scheduler slices, semantic precedence, URL-only persistence, leader/follower rules and cleanup |
| Error handling §§1–7, F01–F03, F08 and testing §5.2 | 1–6, 16–25, 27. Safe errors, preflight, ordinary HTTP failures, debug markers and concurrent controls |
| Architecture §6 and testing §6 | 7–10, 23–28. Compatible omitted frames, public examples and results, changelog and repository checks |

The common resolver returns native fields only. Public clients pass `options` as an alias map, pooled calls pass `effective_options` as one `PreparedOptions` value, and Fetch carries its prepared map only until a provider is selected. LLM uses a copied `LLMInvocation.extra_body`. OA accepts no request map. Planning review covered the three design documents, the 37 numbered test cases, every registered Web and academic operation, OA, the four LLM protocol pairs and all 11 migrations. The steps above describe future implementation and verification. No unchecked item represents completed runtime testing.
