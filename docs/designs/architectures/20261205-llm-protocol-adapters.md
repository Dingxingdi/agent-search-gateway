# Architecture: LLM Protocol Adapters (Issue #8)

- Issue: https://github.com/Dingxingdi/agent-search-gateway/issues/8
- Baseline: v4.0.0 / 909a797; preserve Issue #7 (Fetch LLM provider pools and failover).
- Date: 2026-12-05
- Status: draft for user review.

## 1. Scope & Assumptions

### In Scope

- Retain the OpenAI-compatible Chat Completions adapter; add native OpenAI Responses, Anthropic Messages and Gemini Interactions adapters.
- Cover all existing Fetch LLM stages (judge, safety, content_clean, focus_summary) and Search LLM operations (llm_search, llm_paper_search) through the existing text/JSON contracts.
- Reuse configuration shape, credential pools, provider pools, quota/rate gates, HTTP executor, input byte fitting, protocol retries, diagnostics and resource ownership. No new dependencies.
- Validate referenced protocol/endpoint pairs and required/owned parameters; document native configuration; exercise deterministic adapter contracts, runtime assembly, mixed-protocol Search and cross-protocol Fetch failover.

### Todo / Out of Scope

- Gemini GenerateContent, Vertex AI, Bedrock, OAuth/workspace authentication extensions, additional provider protocols, streaming/SSE, background jobs, persistent conversations, client-side tool execution, agent polling, multimodal inputs/outputs and new public result formats.
- Automatic search-tool injection, translation of native options into a universal schema, automatic JSON mode/schema injection, default output token limits or API capability discovery.
- Changes to scheduler policies, prompts, CLI/MCP, Search parsing, URL state, credential rotation or retry policies.

### Assumptions

- Current stage prompt builders produce a single system instruction and user message. Native adapters must cover these inputs and plain user-only calls; unsupported role sequences fail explicitly before transport rather than silently dropping instructions. This is a single-turn text feature, not a general multi-turn API.
- All credentials in one alias share a protocol/endpoint; each has its own base URL, environment-resolved credential, limits and executor.
- The user selects model and native options per invocation. Anthropic requires a positive integer max_tokens in extra_body, without a gateway default. Native search tools are opt-in.
- API compatibility is defined by documented REST wire formats, not SDK convenience properties.

## 2. Architecture Summary

Runtime resolves the existing alias protocol/endpoint pair to one of four first-party adapters, one instance per physical credential, then wraps each alias in the unchanged PooledLLMClient. FetchLLMScheduler and LLMStages operate on the existing generic invocation and prepared-client contracts; Search retains independent parallel invocations. A small common execution implementation factors the current OpenAI Chat flow into protocol-independent request preparation, byte fitting, protocol retry, JSON-object parsing, logging and executor delegation. Each independent adapter owns its endpoint, authentication headers, native request mapping, envelope diagnostics and text extraction. No adapter depends on another adapter. Config and Runtime are the only upstream integration points.

## 3. Design Decisions

### Runtime Model

#### D1. One common execution flow, four independent adapters

- Description: Extract shared mechanics from providers/llm/openai_chat.py into providers/llm/common.py. Common execution owns complete_text, complete_json, prepared variants, prepare_request, logging, close and common protocol error construction. Concrete clients supply only endpoint/authentication, request mapping, response diagnostics and text extraction hooks. Keep the OpenAIChatCompletionsClient import path, constructor signature and behavior unchanged.
- Rationale: One implementation of serialization, byte fitting, protocol retries and JSON validation prevents divergence. Runtime and upper layers depend on the structural contract rather than an OpenAI class.
- Trade-offs: Existing Chat needs refactoring and regression coverage. Keep hooks narrow; avoid a new framework, registry hierarchy or transport layer.
- Rejected alternatives: Copy the full Chat client three times (duplication); derive other native clients from Chat (coupling); add vendor SDKs (duplicate transport and change quota/retry ownership).

### Interface / Protocol

#### D2. Reuse the configuration schema and invocation contract

- Description: Support exactly (openai, chat_completions), (openai, responses), (anthropic, messages), (gemini, interactions). Both fields remain required at alias level. Existing credentials array, api_url, api_key_env, credential_strategy, use_proxy and rate/concurrency options are unchanged. Search, public Fetch and stage-specific invocation lists preserve fields, ordering and inheritance rules.
- Rationale: LLMProviderConfig already contains protocol and api_endpoint; extending current validation and dispatch is sufficient.
- Trade-offs: Users must specify the correct pair; no autodetection.
- Rejected alternatives: New provider schema or inference from alias/model name (ambiguous and breaks existing alias semantics).

#### D3. Keep native extra_body invocation-local

- Description: Pass through native parameters without translating, merging between invocations or injecting tools. Require Anthropic max_tokens to be a positive integer (excluding bool), with no default. Validate each configured invocation against its referenced alias across Search, public and stage-specific Fetch pools. Preserve unreferenced-alias resolution behavior. Reject collisions with gateway-owned native input fields and execution modes outside the new protocols' scope. Use one pure validation rule source for new protocols (e.g. in config.py, reused by common preflight and returning a safe validation problem); config.py must not import concrete adapters or the HTTP execution layer. Preserve Chat extra_body collision behavior and validation timing (model/messages reserved at preflight).
- Rationale: Existing invocation-local extra_body provides the desired flexibility. Startup and Doctor can identify deterministic invalid configurations without network calls.
- Trade-offs: Options are protocol-specific; upstream remains authoritative for model capabilities, supported options and limits.
- Rejected alternatives: Global max_tokens, automatic tools/JSON-format injection and silent defaults (hidden behavior and costs); allowing overrides of gateway-owned prompts/models.

| Protocol | Owned fields (reject collisions) | Additional constraints |
|---|---|---|
| OpenAI Responses | model, input, instructions | store must be false if supplied and is emitted as false; stream/background if present must be false; reject conversation, previous_response_id and background_options |
| Anthropic Messages | model, messages, system | max_tokens required, positive int; stream if present must be false |
| Gemini Interactions | model, input, system_instruction | store must be false if supplied and is emitted as false; stream/background if present must be false; reject previous_interaction_id, continuation_token and agent |

These constraints implement the synchronous stateless scope, not a vendor-option allowlist. Model-specific generation, reasoning and supported server-side tools remain native pass-through. The gateway does not execute client-side tool calls or continue an unfinished interaction. The error-handling spec will detail exact terminal-status behavior.

#### D4. Prepared requests stay generic

- Description: Add prepare_request(invocation, messages) -> PreparedInput to PreparedLLMClient in providers/contracts.py. Remove the cast to OpenAIChatCompletionsClient from Runtime; use the first credential's structural prepare_request callback. Common preparation validates alias/extra_body and fits the original TruncatableMessage sequence using the selected protocol's real serialized JSON body. Rebuild native content from each candidate sequence during fitting; preserve system instructions, protected prefixes/suffixes and non-truncatable options. Return the existing PreparedInput.
- Rationale: Prepared bytes can be reused across credentials within one alias, but a different alias prepares its own protocol body from original messages.
- Trade-offs: Only supported text inputs fit this contract. Non-text/stateful interactions need a separate future design.
- Rejected alternatives: Reuse bytes across different protocol aliases, truncate vendor JSON directly, add native fields to LLMInvocation.

### State Management / Storage

#### D5. Stateless synchronous semantics

- Description: No new gateway state, storage, response IDs or polling. Responses and Interactions explicitly emit store=false and do not link previous interactions. Accept synchronous terminal results only; no background, streaming or client tool loops. This is not a guarantee of zero provider-side logging or retention.
- Rationale: Existing credential/provider fallback relies on self-contained requests, not remote state bound to a credential.
- Trade-offs: No stateful conversation or asynchronous continuation features.
- Rejected alternatives: Persist response IDs or introduce a remote session manager (outside Issue #8).

### Provider Integration

#### D6. Native mapping at the adapter boundary

- Description: Use the existing HTTPX executor. Append the fixed endpoint suffix to credential.api_url.rstrip('/') as Chat does; api_url is a base URL, not a full endpoint. Keep model and base URL configurable. Resolve authentication from the existing SecretValue and transmit it only in the appropriate request header.
- Rationale: Keep credential construction and transport consistent; configured proxies may implement the selected native protocol.
- Trade-offs: A proxy must implement the selected wire format. Protocol revision changes require explicit adapter maintenance.
- Rejected alternatives: Infer the API format from the model, auto-switch endpoints or fall back via an SDK.

| Protocol / endpoint | POST suffix | Authentication and version headers (names only) | Native body mapping | Response text source |
|---|---|---|---|---|
| openai / chat_completions | /v1/chat/completions | Authorization (Bearer scheme) | Existing model, messages, extra_body | Existing choices[0].message.content |
| openai / responses | /v1/responses | Authorization (Bearer scheme) | model, instructions (system), input (user text), store=false, native extra_body | Completed assistant message items in output; output_text content parts (not SDK-only top-level output_text) |
| anthropic / messages | /v1/messages | x-api-key; anthropic-version (2023-06-01) | model, optional system string, messages with user role/content, native extra_body including max_tokens | content text blocks |
| gemini / interactions | /v1beta/interactions | x-goog-api-key; Api-Revision (2026-05-20) | model, optional system_instruction, input (user text), store=false, native extra_body | completed model_output steps; text content blocks |

The existing executor supplies the JSON Content-Type. Preserve text order within the selected output; skip reasoning/thoughts, tool call/result blocks, annotation/citation metadata and non-text blocks. Do not parse reasoning or raw payloads as output. Validate completed status/stop reason and nonblank text for new protocols; reject refusal-only, partial/incomplete or unresolved client-tool responses rather than accepting them as a successful stage. For JSON stages, use existing strict JSON-object parsing; stage-specific ok/reason validation stays in LLMStages. No automatic Markdown-fence stripping or output repair. Preserve the existing Chat extraction semantics.

Reference documents:
- https://developers.openai.com/api/reference/resources/responses/methods/create
- https://platform.claude.com/docs/en/api/http/messages
- https://platform.claude.com/docs/en/api/overview
- https://aistudio.google.com/docs/migrate-to-interactions
- https://aistudio.google.com/docs/get-started
- https://aistudio.google.com/api-reference/interactions-api/create-interaction

Pin the Gemini Api-Revision shown in Google's REST examples for the steps schema, not a rolling default or legacy outputs envelope. Pin the documented compatible Anthropic Messages API version. Do not add version/header configuration knobs in this issue.

### Concurrency / Scheduling

#### D7. Existing credential pools, provider pools and retry layers

- Description: Runtime._build_llm_clients selects the concrete factory by (protocol, api_endpoint), calls unchanged _HTTPAssembly.build_pool and wraps with PooledLLMClient. Each alias shares one preparation contract while credentials keep their own executor, identity and limits. Fetch retains stage-first/public fallback, availability, round_robin/fill_first and lease cleanup. Search retains independent parallel invocation and request filtering.
- Rationale: No new protocol-specific scheduling requirement; Issue #7 already sits at the correct abstraction boundary.
- Trade-offs: Native calls remain subject to existing request timeouts and retry budgets, including server-side search operations.
- Rejected alternatives: Separate provider-specific schedulers, limits, retry or fallback strategies.

### Security / Observability

#### D8. Preserve redaction and diagnostics

- Description: Use existing environment resolution, SecretValue, redactor, preview projector, safe diagnostic extraction, credential labels, event names and retry scopes. Never include credential values in URLs, query strings, bodies or PreparedInput. Native envelope diagnostics supply safe structured categories and existing allowlisted upstream fields, not arbitrary response dumps or extra_body values. Verify reflected configured credentials (including the new header types) are redacted in errors, previews and logs. Extend a sanitizer only if a focused security test demonstrates a necessary gap.
- Rationale: Different authentication headers must not weaken the existing secret-handling contract.
- Trade-offs: Diagnostics remain bounded; no raw debugging output.
- Rejected alternatives: Vendor-specific loggers, URL credentials or unrestricted upstream errors.

### Future Migration

#### D9. Backward-compatible Chat configuration

- Description: Existing valid Chat configuration, public interfaces, prompts and results remain unchanged. Document four supported pairs and commented native alias/invocation examples. Do not activate new aliases, require additional environment variables by default, rewrite historical design documents or add dependencies.
- Rationale: Extend compatibility without imposing migration.
- Trade-offs: New native protocols impose their own required parameters and synchronous execution constraints.
- Rejected alternatives: Automatically replace Chat with Responses or rewrite existing config.

## 4. Component Catalog

| Component | Purpose | Responsibilities | Interfaces | Dependencies | Owns state? | Data-flow role |
|---|---|---|---|---|---|---|
| config.py | Config resolution | Pair and invocation validation, existing credential resolution | resolve_llm_config, LLMProviderConfig, pure validation helper | models, existing config helpers | No runtime state | Validator |
| Runtime | Client assembly | Dispatch pair, instantiate per credential, wrap alias | _llm_adapter, _build_llm_clients | config, contracts, concrete adapters, _HTTPAssembly | Existing resource ownership | Coordinator |
| providers/contracts.py | Structural interfaces | Text/JSON and prepared execution contract; expose prepare_request | LLMClient, PreparedLLMClient, ReservableLLMClient | models, input limit types | No | Boundary |
| providers/llm/common.py | Shared execution | Validate/fit body, execute, retry protocol failures, decode JSON, log and close | Existing complete_* and prepare_request, small native hooks | HTTP executor, retry, config validation, input_limits, diagnostics | Immutable per-credential settings | Transformer/executor |
| OpenAIChatCompletionsClient | Existing protocol | Preserve Chat payload, auth, extraction and diagnostics | Existing constructor + common contract | common, HTTP facilities | Per-credential settings | Adapter |
| OpenAIResponsesClient | Responses | Map system/user and parse native output | Common contract | common, HTTP facilities | Per-credential settings | Adapter |
| AnthropicMessagesClient | Messages | Map system/messages and parse text blocks | Common contract | common, HTTP facilities | Per-credential settings | Adapter |
| GeminiInteractionsClient | Interactions | Map instruction/input, pin revision and parse model output steps | Common contract | common, HTTP facilities | Per-credential settings | Adapter |
| PooledLLMClient / CredentialPool | Alias facade and selection | Reserve, reuse prepared bytes within alias, credential fallback | Existing methods | PreparedLLMClient, rate/capacity gates | Existing cursors and leases | Coordinator |
| HttpJsonExecutor | Transport | HTTP, permits, retries, preview, diagnostics | request_json | HTTPX, retry/rate helpers | Existing HTTP resources | Executor |
| LLMStages / FetchLLMScheduler / Search orchestrators | Existing business path | Prompts, selection, validation and parsing | Unchanged | LLM contracts, existing prompts/scheduler | Existing only | Coordinator/validator |

The config and Runtime know the pair during resolution/assembly. Scheduler, stages, orchestrators, pooled clients, credential pool and public domain models do not branch on vendor protocols. No concrete adapter calls another.

### Expected file boundary

Production (8 files):
- Add src/agent_search_gateway/providers/llm/common.py
- Add src/agent_search_gateway/providers/llm/openai_responses.py
- Add src/agent_search_gateway/providers/llm/anthropic_messages.py
- Add src/agent_search_gateway/providers/llm/gemini_interactions.py
- Modify src/agent_search_gateway/providers/llm/openai_chat.py
- Modify src/agent_search_gateway/providers/contracts.py
- Modify src/agent_search_gateway/config.py
- Modify src/agent_search_gateway/runtime.py

Tests: add tests/providers/llm/test_{openai_responses,anthropic_messages,gemini_interactions}.py; extend tests/unit/test_config_llm.py, tests/runtime/test_runtime_assembly.py and tests/acceptance/test_llm_provider_failover.py; extend existing Chat/documentation tests as needed. Include mixed-protocol Search coverage using existing harnesses.

Configuration/docs: config.example.toml, README.md, docs/public-interface.md, CHANGELOG.md. Historical specs remain unchanged. This is the expected minimal boundary, not an arbitrary file-count cap. Necessary security/correctness changes demonstrated by tests may expand it narrowly and must be explained.

Not expected to change: llm/stages.py, llm/prompts.py, models.py, scheduler/, orchestrators/, credential_pool.py, providers/pooled.py, providers/http.py, input_limits.py, concurrency.py, rate_limit.py, retry.py, doctor.py, cli.py, daemon.py, mcp/, pyproject.toml, uv.lock.

## 5. Data Flow

### 5.1 Startup and Doctor configuration

```text
resolve_config -> resolve_llm_config
  resolve search/public/stage invocation lists as before
  resolve only referenced aliases and their credentials
  if unsupported pair or invalid credential: raise existing ConfigFailure
  for each configured invocation in each pool:
      if native required/owned fields or mode constraints invalid:
          raise ConfigFailure with safe config path
  return existing ResolvedLLMConfig

Doctor:
  use existing resolve_config
  if ConfigFailure: report configuration invalid
  else: existing local credential/environment checks
  do not add LLM network probes

Runtime:
  for each resolved alias:
      choose adapter factory by pair (no autodetection)
      _HTTPAssembly.build_pool:
          construct each credential executor and concrete adapter
          if assembly fails: existing cleanup/failure path
      PooledLLMClient(pool, first.prepare_request)
  assemble existing scheduler, stages and orchestrators
```

### 5.2 URL Fetch LLM stages (CLI/MCP share daemon)

```text
existing FetchOrchestrator / LLMStages:
  construct stage messages
  FetchLLMScheduler selects/reserves available stage/public candidate
  if no available candidate: wait/timeout using existing SelectionBudget
  client.prepare_request(invocation, original_messages):
      validate alias and native options
      fit actual serialized native body
      if local validation/unfit: terminate stage as existing preflight failure
  try:
      PooledLLMClient.complete_*_reserved:
          credential pool selects physical adapter
          common execution calls HttpJsonExecutor with native headers/body
          executor applies current HTTP retry/rate policy
          adapter validates envelope and extracts text
          if protocol failure: existing protocol retry
          if JSON operation: strict JSON-object parse; invalid => protocol retry
          if retries exhausted: existing credential fallback
      validate output with existing LLMStages validator
      if legitimate ok=false: return business rejection; do not fail over
      return successful decision/text
  except execution/validation failure:
      scheduler applies existing candidate fallback
      next alias prepares from original messages in its own format
      if candidates exhausted: propagate existing stage failure
  on cancellation: propagate and release reservations as before
```

### 5.3 LLM Search / Paper Search (CLI/MCP share daemon)

```text
existing Search/Paper orchestrator:
  select configured invocations with unchanged request filters
  fan out independent invocations; do not use Fetch failover
  LLMStages constructs existing restricted Markdown prompt
  for each invocation:
      PooledLLMClient.complete_text prepares per-alias wire body
      on local preflight error: invocation failure
      execute through existing pool and common adapter
      on HTTP/protocol/credential failure: existing independent failure handling
      on nonempty valid text: existing parser / paper enrichment
      on invalid restricted format: existing parser failure
  aggregate partial successes / all-provider failure as before
  cancellation/timeouts: existing Search behavior
```

### 5.4 Shutdown

```text
existing Runtime.aclose:
  release owned HTTP resources via existing resource stack
  adapter aclose delegates to executor when directly called
  no new sessions, remote interaction objects, background tasks or shutdown flows
```

## 6. Interfaces & Contracts

### Public configuration (migration-stable)

Keep existing alias tables and credentials. Configure the alias protocol and api_endpoint using D2. Supply the respective base URL (OpenAI https://api.openai.com, Anthropic https://api.anthropic.com, Gemini https://generativelanguage.googleapis.com) and environment-variable reference as existing configuration requires. Each invocation still selects provider, model and optional extra_body. For Anthropic the extra_body mapping must contain max_tokens, e.g. an explicitly selected value of 8192. This is an example only, not a default. Search tools and generation options are explicit native extra_body fields. Commented examples must not activate new aliases.

### Internal contract (migration-stable)

```python
ChatMessage = Mapping[str, str]

# unchanged
LLMInvocation(provider: str, model: str, extra_body: Mapping[str, object])
LLMClient.complete_text(invocation, messages) -> str  # async
LLMClient.complete_json(invocation, messages) -> Mapping[str, object]  # async

# existing prepared execution plus structural preparation method
PreparedLLMClient.prepare_request(invocation, messages) -> PreparedInput
PreparedLLMClient.complete_text_prepared(invocation, messages, prepared) -> str  # async
PreparedLLMClient.complete_json_prepared(invocation, messages, prepared) -> Mapping[str, object]  # async
```

PreparedInput retains its existing bytes, original_bytes, input_truncated and preview metadata. No header, credential value, native object, protocol field or remote response ID is added. Prepared bytes belong to the selected invocation/alias protocol and credential pool.

### Internal native request/response contracts

| Protocol | Minimal request shape (conceptual) | Successful text shape |
|---|---|---|
| Chat (unchanged) | model, messages, native extra_body | choices[0].message.content |
| Responses | model, optional instructions, input, store=false, validated native extra_body | status=completed; output message content type=output_text |
| Messages | model, optional system, messages, max_tokens, validated native extra_body | successful terminal stop_reason; content type=text |
| Interactions | model, optional system_instruction, input, store=false, validated native extra_body | status=completed; model_output steps, text content |

Responses and Interactions explicitly send store=false even when the user omits it. Pass-through parameters must not overwrite owned inputs or switch execution mode. Outputs normalize only to the existing text or JSON-object contract. Native response objects, tool results, citation metadata, usage data and remote IDs do not enter gateway domain models.
