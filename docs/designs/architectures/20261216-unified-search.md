# Architecture of unified search and fetch

**Draft for architecture review** · 2026-12-16 · [v8.0.0 baseline](https://github.com/Dingxingdi/agent-search-gateway/commit/6fae8bd258fe3b0691f16e299c82c1c1f4b5c553) · Worktree `design-unified-search-20261216`

## 1. Scope & assumptions

An agent can describe one information need with search terms, a question, or both. The gateway searches all eligible sources concurrently, waits for their results and returns the union after deduplication. A slow source may contribute the only result that answers the question. A successful provider never displaces a different provider from the search.

### In scope

- Make `search` and `fetch` the two business operations in the CLI and both MCP transports. Keep the two CLI executables, daemon ownership, management commands and socket architecture.
- Resolve provider selection, optional inputs, repeated requests and per-request overrides in the daemon. Keep one complete search default per enabled provider in each namespace.
- Route Web, LLM and Agent results through the Web result path. Only academic database adapters produce paper records. Keep independent aggregation and suppress Web rows with the same normalized landing URL as an emitted paper.
- Retire the four old search operations, the old public Fetch name, dedicated model paper generation and `scope` in one breaking release. Document migration and diagnose invalid configuration. Preserve unrelated configuration.

### Boundaries

- Rename Fetch only. Preserve direct access to unknown URLs, focus, Fetch options, credentials, ordering, stage pools, judgment, cleaning, safety, caching, cancellation and output. Preserve Fetch's use of any LLM alias also used by Search.
- Leave [alphaXiv #57](https://github.com/Dingxingdi/agent-search-gateway/issues/57) and [multiple configured defaults #148](https://github.com/Dingxingdi/agent-search-gateway/issues/148) open. No new upstream services, answer APIs, query generation, translation, result ranking, quota sharing across namespaces, persistent state, URL variants, TTLs or early stopping.
- The baseline has 29 Web search registrations and seven academic registrations. Fetch-only adapters and OA resolvers stay outside selection. These counts are checks on the migration, never constants in routing code.
- A *request* in a provider array is one logical invocation. Existing branch calls, retries and credential fallback may each perform more than one physical operation.

## 2. Architecture summary

The CLI and MCP normalize syntax into the same typed request. A single daemon search coordinator resolves names, asks each registered provider how to use the inputs with its effective settings, then launches independent calls. Existing provider clients retain transport, protocol, resource and quota ownership. The coordinator consumes completed batches in stable order. It retains Web body candidates, aggregates all academic hits together, enriches the merged papers and writes one typed JSONL stream. It never calls the old commands or concatenates their files.

## 3. Design decisions

### 3.1 Public interface and selection

**Decision.** Expose four search arguments. Their transport spellings and an example are in [section 6](#6-interfaces-and-contracts).

| Argument | Meaning | Omission |
|---|---|---|
| `keywords` | Ordered list of nonblank terms or phrases describing one search | No keyword input |
| `question` | One nonblank natural-language information need | No question input |
| `providers` | Object keyed by provider selector, each value a nonempty array of invocation objects | One default invocation for every enabled, input-compatible provider |
| `include_others` | Boolean. Add compatible, enabled providers absent from the explicit selection | `false` when a selection is present |

At least one search input must be available. Trim outer whitespace without rewriting internal spaces, case, operators or explicit quotes. Treat a missing input differently from a malformed one. Preserve an existing literal search by passing it as one keyword element. Multiple keyword elements belong to the same request. They never independently increase the call count.

Use exact, case-sensitive names in `web`, `academic`, `llm` and `agent`. Resolve a bare alias to all enabled search registrations with that name. Thus `valyu` can select both Web and academic sources. `academic:valyu` targets only the latter. Split a qualified selector once at its recognized prefix, preserving the remainder as the configured alias. A qualified key can also address an alias whose name starts with a reserved prefix. Resolve overlaps before dispatch. Reject a duplicate key or overlapping bare and qualified selections for the same registration. The caller can specify two qualified keys when their options differ.

An array replaces the single implicit call for its target. `[{}]` runs that default once. Two identical entries intentionally run twice. Each item starts from an independent copy of the same configured defaults. Never add an extra default for a named provider, including when `include_others` is true. Unnamed providers added by that flag receive no overrides. An empty explicit map or array is invalid, so a caller cannot accidentally expand an empty selection to every provider.

**Rationale and cost.** A single provider can run several models or depths without positional inheritance, shared mutation or accidental multiplication. Request arrays can increase cost. The array is the explicit choice to incur that cost. Keep rate, capacity and request-size protections. Do not introduce a hidden per-search result limit or silently coalesce identical entries.

### 3.2 Configuration and request preparation

**Decision.** Retain Web and academic enablement, credential tables and `extra_body.search`. Represent each LLM or Agent search default by one `[llm_providers.<alias>.search]` or `[agent_providers.<alias>.search]` table. Its presence opts that alias into Search. A Fetch-only LLM stays out of Search. Keep `fetch_llm`, stage-specific pools, OA settings and each provider's connection configuration intact.

- A configured LLM search requires a nonblank `model`. Keep optional `extra_body` and protocol checks such as positive Anthropic `max_tokens`. The Agent harness retains its optional model and configured fallback to the harness default. Agent invocations accept only `model`.
- Validate complete defaults with `doctor` and at daemon startup. Missing user-controlled required native settings are configuration errors even if a request could supply them. For example, move [Linkup's required `depth` value](https://docs.linkup.so/pages/documentation/endpoints/search/reference.md) into the example configuration and require it for enabled Linkup search. Keep `outputType=searchResults` under adapter control. Keep optional adapter defaults, including optional options introduced in v8. Each adapter owns its required fields and validation.
- Allow `extra_body` on Web, academic and LLM calls. Recursively merge objects, replace scalars and arrays, preserve omitted values and honor allowed native nulls literally. Reuse `OperationPolicy`, the current preparation and validation functions, and their transport-specific checks. Preserve the distinction between omission and an explicitly supplied native field.
- A top-level invocation `model` selects the actual model for this call on an enabled LLM or Agent alias. It may be absent from TOML. It overrides the default before protocol preparation. Retain argument safety for the Agent process. Never let `extra_body.model` override the model. A provider may reject a requested model, which fails only that invocation. Do not probe model lists or silently retry a different model.
- Protect credentials, routing, URLs, control fields, response shape and adapter-owned inputs. Preserve option isolation across attempts, credentials, siblings, concurrent searches, Fetch stages and later requests. A model override is request data. Avoid echoing it through diagnostics, argument errors, derived names or option previews.

**Rationale and cost.** One complete default supports unattended searches. A second configured list creates ambiguous inheritance for a single override. Request-local model choice supersedes the old model filter. Migration must describe that distinction explicitly.

### 3.3 Provider-owned input selection

**Decision.** Attach a pure input preparation function to the existing search registration or its adapter policy. Supply the normalized input pair and the effective settings of exactly one invocation. It selects input once before dispatch and supplies the same values to preflight and execution, including retries. Existing single-string adapters still receive a string. An adapter that needs extra context or branch-specific text can carry it in a typed, request-local binding. The adapter alone builds native fields. It must neither inspect other providers nor mutate cached policies.

**Reason and trade-off.** A central list of names would make every new provider a change to orchestration. Reuse small selectors for common cases. Keep special modes, query compilers, branch planning, parameter names and protocol checks beside the adapter. A public API field named `query` alone gives no evidence of input preference.

#### Reading the input tables

These are design decisions informed by the linked official documentation, checked on 2026-12-16. The classifications describe the gateway's choice of text. They make no assertion about internal models. A recommended shape does not by itself prove that another string is invalid.

| Selection | Only terms | Only question | Both |
|---|---|---|---|
| Flexible | Terms | Question | Question by gateway convention when the docs give no preference |
| Question first | Terms | Question | Question |
| Terms first | Terms | Question | Terms |
| Terms required | Terms | Skip | Terms |
| Question required | Skip | Question | Question |
| By depth or branch | Use the adapter rules below | Use the adapter rules below | Use the adapter rules below |

Terms mean the supplied elements, trimmed and joined with a single space for one query field. Preserve literal operator syntax. Do not auto-quote list elements, split a question into terms, invent synonyms or synthesize prompts. A question may be a concise natural-language description. Web and academic providers with a free-text input can consume the single supplied form unless their binding explicitly requires the other form. The arXiv compiler's terms-only choice is a gateway constraint to avoid a long accidental conjunction. Each configured Search LLM and Agent requires `question` and uses it as the user portion of the existing Web prompt.

Where the provider documents a separate goal field, retain any explicit native value supplied through v8 options, including a configured value unless overridden. For term-based Parallel and TinyFish queries, fill an otherwise absent `objective` or `purpose` from a distinct supplied question. DeepSeek’s `ori_question` remains protected from arbitrary options and is populated internally only alongside distinct terms. Exa and Keenable retain their own explicit `objective` options. Avoid copying identical text into two fields or inventing a larger research goal. Validate the actual encoded request and budget before sending. Preserve the existing failure boundary for the provider’s own limits. If a derived optional field alone exceeds its native bound, omit that field and preserve the valid primary query. Never silently truncate caller-supplied native values. A secondary field cannot bypass a length, privacy or transport constraint.

#### Web search

| Registration and official source | Input | Contract and rationale |
|---|---|---|
| [`tavily`](https://docs.tavily.com/documentation/best-practices/best-practices-search) | Flexible | Send one concise `query`. The guide uses phrases and whole questions. Do not request an answer. |
| [`firecrawl`](https://docs.firecrawl.dev/features/search.md) | Flexible | Use `query` with Web sources. Preserve highlights and the ban on Search-time scrape options. |
| [`exa`](https://exa.ai/docs/search/best-practices.md) | Question first | Describe the desired pages in `query`. The optional `objective` conveys the wider task. Retain highlights. |
| [`linkup`](https://docs.linkup.so/pages/documentation/endpoints/search/best-practices.md) | By depth | Resolve effective `depth` first. `flash` and `fast` require terms in this design. `standard` and `deep` prefer a question in `q` and can use a short lookup. Keep `outputType=searchResults`. |
| [`brave`](https://api-dashboard.search.brave.com/api-reference/web/search/get) | Flexible | Preserve the Web Search `q` and its operators. There is no automatic switch to LLM Context or Answers. |
| [`anysearch`](https://www.anysearch.com/docs/api-endpoints/v1-search.md) | Flexible | Pass a single general `query`. Keep JSON output and native routing. |
| [`tinyfish`](https://docs.tinyfish.ai/tinysearch/api/search) | Terms first | TinySearch describes terse terms in `query` and an optional task description in `purpose`. Preserve separate Search and Fetch URLs. |
| [`parallel`](https://docs.parallel.ai/api-reference/search/web.md) | Terms required | `/v1/search` requires `search_queries`. Send one complete keyword expression in an array. Use a question as optional `objective`. Keep existing policy and mode checks. |
| [`brightdata`](https://docs.brightdata.com/products/serp-api/query-parameters/google) | Flexible | Preserve Google `q`, JSON extraction, SERP zone and organic results. |
| [`scrape_do`](https://scrape.do/documentation/google-scraper-api/search/) | Flexible | Use the existing Google Search plugin and its ordinary organic results. |
| [`zenrows`](https://www.zenrows.com/scrape/google-search) | Flexible | Preserve the encoded Google search URL and the organic result projection. |
| [`decodo`](https://help.decodo.com/docs/web-data-api-search-introduction.md) | Flexible | Use the Web Data search endpoint and its `query`. Preserve both supported response envelopes. |
| [`scrapingdog`](https://www.scrapingdog.com/documentation/google-search-api/) | Flexible | Pass through a normal Google search expression, including supported operators. |
| [`scrapegraphai`](https://docs.scrapegraphai.com/services/search.md) | Flexible | Use `query`. Keep the native extraction prompt separate from the search question. |
| [`scraperapi`](https://docs.scraperapi.com/structured-data-endpoints/search-and-insights/google/google-serp-api) | Flexible | Use the structured Google Search route with its native query field. |
| [`serpapi`](https://serpapi.com/search-api) | Flexible | Keep `engine=google` and `q`. The reference permits ordinary Google input. |
| [`yuanbao`](https://cloud.tencent.com/document/product/1806/121811) | Flexible | SearchPro takes one `Query`. Keep existing page decoding and snippet selection. |
| [`zhihu`](https://developer.zhihu.com/docs?key=zhihu_search) | By branch | Site Search documents keyword input. Prefer terms there. Use the flexible rule for [Global Search](https://developer.zhihu.com/). Preserve the two branches and independent timestamp refresh. |
| [`doubao`](https://docs.volcengine.com/docs/networked-search/networked-search?lang=zh) | Flexible | Pass a single `Query` to `web_search`. Honor provider limits and the adapter-owned `SearchType=web`. Do not implicitly enable rewriting or summaries. |
| [`youcom`](https://you.com/docs/api-reference/search/v1-search.md) | Question first | Use natural language for REST. Use the same logical input for [the free MCP route](https://you.com/docs/agents/mcp-server.md). Preserve argument boundaries, response validation and credential fallback. |
| [`keenable`](https://docs.keenable.ai/api-reference/search) | Question first | Prefer a plain-language description. Keep `query` distinct from the optional [broader objective](https://docs.keenable.ai/products/search). |
| [`open_websearch`](https://github.com/Aas-ee/open-webSearch) | Flexible | One daemon query with the configured engines and limits. The gateway does not infer or change engine selection from query text. |
| [`baiduqianfan`](https://cloud.baidu.com/doc/qianfan-api/s/Jmwbl4qxs) | By branch | Use one input message for Web Search under the flexible rule. Prefer the question for [Agentic Search](https://cloud.baidu.com/doc/qianfan/s/Ymttv7y41), which handles longer and colloquial requests. Preserve per-branch options and existing resource parsing. |
| [`langsearch`](https://docs.langsearch.com/reference/search-api-guide.md) | Question first | The [API reference](https://docs.langsearch.com/api/web-search-api) describes natural language. The guide also demonstrates short terms. Keep the existing snippet path. |
| [`nimble`](https://docs.nimbleway.com/api-reference/search/search.md) | Flexible | Pass one `query`. Keep existing depth handling, content restrictions and answer suppression. |
| [`context_dev`](https://docs.context.dev/api-reference/web-scraping/search.md) | Question first | Use the Web Search plain-language `query` and retain the adapter’s input bounds. Operators remain valid. |
| [`valyu`](https://docs.valyu.ai/search/prompting) | Terms first | Use a focused expression under `search_type=web`. The prompting guide recommends leading with keywords even for semantic retrieval. Do not inject Boolean syntax. |
| [`apify`](https://apify.com/apify/web-search) | Flexible | Pass the original search text to the Web Search Actor. Respect operators and its result envelope. |
| [`deepseek`](https://api-docs.deepseek.com/zh-cn/guides/search/) | Terms first | Preserve query operators and the 1–128 character limit. With both inputs, reserve the optional `ori_question` for the original question. Keep `need_content` protected and prefer a usable summary over the snippet. |

The Google result adapters use the flexible rule because [Google’s guidance](https://support.google.com/websearch/answer/134479?hl=en-DO) includes questions and search terms. A SERP response shape does not establish a keyword-only contract. For Parallel, follow the required request schema and [version-specific guidance](https://docs.parallel.ai/search/best-practices.md) for `/v1/search` over generic examples of objective-only searches. Each element of `search_queries` is a search expression. A pair of terms describing one topic remains one expression.

#### Academic search

| Registration and official source | Input | Contract and rationale |
|---|---|---|
| [`arxiv`](https://info.arxiv.org/help/api/user-manual.html) | Terms required | Feed the existing compiler its literal expression. Keep quoted groups, per-term field alternatives, AND between terms and configured fields. No silent broadening or second search. |
| [`semantic_scholar`](https://webflow.semanticscholar.org/product/api/tutorial) | Terms first | Use the relevance endpoint’s [plain-text query](https://api.semanticscholar.org/api-docs/). The tutorial calls this keyword retrieval. Do not import bulk search operators or silently rewrite hyphens. |
| [`openalex`](https://developers.openalex.org/guides/searching) | Terms first | The current `search` treats adjacent words as AND. Preserve the query syntax, projection and authentication. Do not switch to `search.semantic`. |
| [`dblp`](https://dblp.org/faq/How%2Bto%2Buse%2Bthe%2Bdblp%2Bsearch%2BAPI.html) | Terms first | Retain prefix matches and [space-separated conjunctions](https://dblp.org/faq/How%2Bto%2Buse%2Bthe%2Bdblp%2Bsearch.html) in `q`. Keep XML handling. |
| [`crossref`](https://github.com/Crossref/rest-api-doc) | Flexible | Preserve general free-text `query`. Field-specific bibliographic constraints stay explicit. |
| [`core`](https://api.core.ac.uk/docs/v3) | Flexible | Preserve `q`, including explicitly supplied field expressions, and the canonical `/search/works/` path. The docs show field lookups without a preference for question phrasing. |
| [`valyu`](https://docs.valyu.ai/search/prompting) | Terms first | Keep the [dataset route](https://docs.valyu.ai/api-reference/endpoint/search.md), existing source filters, native identities and strict abstract extraction separate from Web Valyu. |

For every future registration, link the endpoint documentation and add an adapter test covering each input combination and any mode that changes selection. A provider whose documentation gives no preference uses the flexible rule. Keep the evidence in the design and tests. No runtime dependency on documentation services.

### 3.4 Scheduling, isolation and ownership

**Decision.** Resolve and validate the entire request without effects. Make one immutable call description per eligible provider and array position. A call points to its existing prepared provider or client. Credentials remain inside that provider’s pool. Scheduling an additional call must not create another pool, duplicate capacity or share mutable parameters.

- Validate selectors, option shapes, supported operations, protected fields, all eligible transports and static limits before work. Known invalid request overrides reject the request before network activity, process launch or cache mutation. Missing compatible search input skips that binding. An explicit miss must never widen selection. Preserve the baseline boundary for execution-time provider errors such as a provider-specific query failure or an exhausted budget.
- Run all prepared calls concurrently subject to their existing limits. Use the existing per-provider timeout and retry policies. Wait for all outcomes. Caller cancellation still propagates and drains owned work. Merely disconnecting a CLI is distinct from cancelling the daemon task.
- A successful empty batch counts as a completion. One completion permits a result even if other calls fail. No candidate, no completion and an invalid request are different outcomes. A finalization or write error must not masquerade as a successful empty search.

**Rationale and cost.** This retains the recall policy recorded in [#55](https://github.com/Dingxingdi/agent-search-gateway/issues/55). Latency can be governed by the slowest eligible provider. Returning at the first useful result would discard unique sources. The gateway does not promise a numerical recall improvement on every query.

### 3.5 Results and shared state

**Decision.** Collect before aggregation. Use the existing configured order within each family. For Web rows use Web providers, then LLMs, then Agents. Within a provider retain request array order, branch order and source order. Pass all successful academic batches together to the existing paper aggregator, preserving its priority and identity rules. Write surviving Web rows, then paper rows, in their respective orders.

1. Preserve each adapter’s validation boundary. For Web API hits keep recognized redirect handling, snippet-to-title fallback, URL normalization, usable text checks and the existing strict failure of structurally invalid batches. Keep the existing Web parser for LLM and Agent text. Neither model output nor a URL pattern creates a paper.
2. Submit every accepted Web hit to `URLStore` before deduplicating output. Keep the first valid abstract and the first usable body pair under the existing per-URL lock. Later hits can supply a missing body. Keep raw and cleaned bodies from the same candidate. Do not overwrite terminal states or perform Fetch stages at search time.
3. Use `PaperAggregator` and `finalize_paper_hits` once for the academic union. Keep normalized identifiers, conflict rules, source-native fields, deterministic merge, enrichment and landing admission. A PDF link remains metadata. The paper's abstract or title may fill an empty store abstract.
4. Apply a set of emitted paper landing URLs to the ordered Web output only. For identical normalized URLs suppress the Web row and retain the full paper record. Do not delete URL state, replace the paper abstract with a Web snippet, collapse two papers just because they share a URL, or compare Web contents with identifiers, titles or PDF links.
5. Write one result file through the existing writer. Retain existing successful admissions if the file write fails. Keep failed or cancelled work from publishing a partial file.

**Rationale and cost.** Output identity and body availability serve different purposes. A Web result for a paper can contribute the only reusable body even when the final row is a paper. Distinct landing URLs can still represent a single paper. Expanding cross-type matching beyond normalized URL equality is out of scope.

### 3.6 Preservation of shipped behavior

Read the following as migration checks against the pinned baseline. Links point to the decisions or fixes. The last column names existing test files relative to `tests/`. Move their behavioral assertions to the new entry points when names change. Preserve the current implementation where a later fix superseded an earlier mechanism.

| Issues and pull requests | Behavior to preserve | Existing coverage |
|---|---|---|
| [#55](https://github.com/Dingxingdi/agent-search-gateway/issues/55) | Wait for every scheduled source, including a late unique hit. Omit only ineligible sources. Preserve success on a completed empty list. Retain partial results and cancellation cleanup. | `orchestrators/test_keyword_search_pipeline.py`, `orchestrators/test_paper_search_pipeline.py`, `orchestrators/test_llm_search.py` |
| [#43](https://github.com/Dingxingdi/agent-search-gateway/issues/43) [#44](https://github.com/Dingxingdi/agent-search-gateway/issues/44) [#46](https://github.com/Dingxingdi/agent-search-gateway/issues/46) [#49](https://github.com/Dingxingdi/agent-search-gateway/issues/49) [#56](https://github.com/Dingxingdi/agent-search-gateway/issues/56) [#59](https://github.com/Dingxingdi/agent-search-gateway/pull/59) | Keep the canonical CORE works path, status before decoding, tolerant item parsing where supported, Semantic Scholar envelope diagnostics and Tavily extraction identity checks. A failed sibling cannot erase completed work. Search now defers judging to Fetch. | `providers/academic/test_core.py`, `providers/academic/test_semantic_scholar.py`, `providers/web/test_search_result_tolerance.py`, `providers/web/test_tavily.py` |
| [#74](https://github.com/Dingxingdi/agent-search-gateway/issues/74) [#95](https://github.com/Dingxingdi/agent-search-gateway/pull/95) [#134](https://github.com/Dingxingdi/agent-search-gateway/pull/134) | Preserve recognized Google goto unwrapping and rejection before identity handling. Retain ZenRows and Decodo parsing, URL and private diagnostic rules. | `unit/test_search_result_urls.py`, `orchestrators/test_keyword_search_pipeline.py`, `providers/web/test_zenrows_decodo_redaction.py` |
| [#108](https://github.com/Dingxingdi/agent-search-gateway/pull/108) [#117](https://github.com/Dingxingdi/agent-search-gateway/pull/117) [#132](https://github.com/Dingxingdi/agent-search-gateway/pull/132) [#141](https://github.com/Dingxingdi/agent-search-gateway/pull/141) | Preserve Firecrawl discovery costs, arXiv field compilation, LangSearch snippets, Apify response contracts, DeepSeek limits, body suppression and returned-content handling. Do not add a fetch or extraction to fill search metadata. | `acceptance/test_search_cost_arxiv_proxy_cli.py`, `providers/web/test_langsearch.py`, `acceptance/test_apify.py`, `acceptance/test_deepseek.py` |
| [#48](https://github.com/Dingxingdi/agent-search-gateway/issues/48) [#99](https://github.com/Dingxingdi/agent-search-gateway/pull/99) [#101](https://github.com/Dingxingdi/agent-search-gateway/pull/101) [#106](https://github.com/Dingxingdi/agent-search-gateway/pull/106) [#107](https://github.com/Dingxingdi/agent-search-gateway/pull/107) | Preserve Zhihu and Baidu branch concurrency, empty success, partial success and sibling cleanup. Refresh Zhihu timestamps on attempts. Preserve Yuanbao page parsing, You.com REST and keyless MCP protocol checks and valid Retry-After handling. | `providers/web/test_zhihu.py`, `providers/web/test_baiduqianfan.py`, `providers/web/test_youcom.py`, `providers/test_http_executor.py` |
| [#73](https://github.com/Dingxingdi/agent-search-gateway/issues/73) [#77](https://github.com/Dingxingdi/agent-search-gateway/issues/77) [#79](https://github.com/Dingxingdi/agent-search-gateway/pull/79) [#93](https://github.com/Dingxingdi/agent-search-gateway/pull/93) [#144](https://github.com/Dingxingdi/agent-search-gateway/pull/144) | Keep TinyFish endpoint separation, Bright Data status/header precedence, transport subtypes, and one lazy decoded value or failure per physical response. | `providers/web/test_tinyfish.py`, `providers/web/test_brightdata.py`, `providers/test_provider_response_decoding.py`, `observability/test_provider_diagnostics.py` |
| [#51](https://github.com/Dingxingdi/agent-search-gateway/issues/51) [#4](https://github.com/Dingxingdi/agent-search-gateway/pull/4) [#120](https://github.com/Dingxingdi/agent-search-gateway/pull/120) [#144](https://github.com/Dingxingdi/agent-search-gateway/pull/144) | Preserve typed identifiers, strong-ID conflict checks, conservative weak merges and source priority. Enrich after aggregation. Retain normalized DOI cache, shared pending lookup, independent cancellations and record retention on OA failure. Keep both Valyu registrations separate. | `academic/test_paper_aggregator_identity.py`, `academic/test_paper_aggregator_merge.py`, `academic/test_cached_oa_resolver.py`, `academic/test_oa_enrichment_concurrency.py` |
| [#27](https://github.com/Dingxingdi/agent-search-gateway/issues/27) [#47](https://github.com/Dingxingdi/agent-search-gateway/issues/47) [#102](https://github.com/Dingxingdi/agent-search-gateway/issues/102) [#104](https://github.com/Dingxingdi/agent-search-gateway/pull/104) [#112](https://github.com/Dingxingdi/agent-search-gateway/pull/112) | Credentials still own physical-attempt windows, capacity and fallback. Release Web capacity before judging. Preserve resource cleanup on partial startup and cancellation. Keep rate namespaces separate. | `runtime/test_credential_pool.py`, `runtime/test_pooled_providers.py`, `runtime/test_runtime_resources.py`, `scheduler/test_fetch_outcomes.py` |
| [#10](https://github.com/Dingxingdi/agent-search-gateway/issues/10) [#45](https://github.com/Dingxingdi/agent-search-gateway/issues/45) [#112](https://github.com/Dingxingdi/agent-search-gateway/pull/112) [#123](https://github.com/Dingxingdi/agent-search-gateway/pull/123) [#128](https://github.com/Dingxingdi/agent-search-gateway/pull/128) | Direct Fetch still works without Search. Preserve body state, per-URL serialization and matching request coalescing. Semantic rejection can advance Web fallback. A terminal Judge dependency failure stops that path after applicable LLM failover. | `orchestrators/test_keyword_search_state.py`, `orchestrators/test_url_fetch_admission.py`, `orchestrators/test_url_fetch_singleflight.py`, `acceptance/test_llm_provider_failover.py` |
| [#8](https://github.com/Dingxingdi/agent-search-gateway/issues/8) [#50](https://github.com/Dingxingdi/agent-search-gateway/issues/50) [#54](https://github.com/Dingxingdi/agent-search-gateway/issues/54) [#90](https://github.com/Dingxingdi/agent-search-gateway/pull/90) [#95](https://github.com/Dingxingdi/agent-search-gateway/pull/95) [#104](https://github.com/Dingxingdi/agent-search-gateway/pull/104) [#126](https://github.com/Dingxingdi/agent-search-gateway/pull/126) | Keep native LLM protocols, serialized input budgets, protected prompt framing, safe diagnostics, Agent process lifetime, proxy controls, cancellation and output limits. Preserve the Web behavior when retiring the dedicated paper branch. | `unit/test_input_limits.py`, `providers/llm/test_options.py`, `providers/agent/test_antigravity_lifecycle.py`, `orchestrators/test_agent_search_deadline.py` |
| [#9](https://github.com/Dingxingdi/agent-search-gateway/issues/9) [#40](https://github.com/Dingxingdi/agent-search-gateway/issues/40) [#108](https://github.com/Dingxingdi/agent-search-gateway/pull/108) [#115](https://github.com/Dingxingdi/agent-search-gateway/pull/115) [#138](https://github.com/Dingxingdi/agent-search-gateway/pull/138) | Retain CLI path-only success, no implicit business deadline, request IDs, socket and result-file checks, MCP STDIO and Streamable HTTP behavior. Keep offline configuration checks separate from daemon status. | `cli/test_cli.py`, `mcp/test_result_files.py`, `mcp/test_streamable_http.py`, `doctor/test_independence.py`, `status/test_status.py` |
| [#131](https://github.com/Dingxingdi/agent-search-gateway/issues/131) [#88](https://github.com/Dingxingdi/agent-search-gateway/pull/88) [#120](https://github.com/Dingxingdi/agent-search-gateway/pull/120) [#146](https://github.com/Dingxingdi/agent-search-gateway/pull/146) | Keep exact targeting, no expansion on mismatch, option precedence, isolated copies, protected fields and preflight before cost. Migrate old model selection as described below. Preserve `asg` and distinct Web and academic Valyu credentials. | `orchestrators/test_provider_options.py`, `orchestrators/test_llm_invocation_selection.py`, `runtime/test_provider_options.py`, `observability/test_provider_option_privacy.py` |

The observed baseline is 7,153 passing cases in the selected offline suites on `6fae8bd`. It establishes existing behavior only. A suite count cannot establish equivalence. For each affected test, retain the assertion, replace its entry point, or identify the specific retired contract it exercised. Use stable fixtures to compare surviving URLs, paper metadata, cached candidates, quotas and call counts. A regression in an unrelated behavior belongs outside this refactor.

### 3.7 Extension boundary

**Decision.** Keep the Web and academic registries as the source of capabilities, native policies, factories and input bindings. Keep protocol-specific LLM and Agent clients. Use a common selection routine over enabled registrations and configured model aliases. It knows the four families and the two output contracts only.

A new ordinary Web provider adds its adapter, registration, example, documentation and tests. It can reuse the flexible selector and existing pooling and URL handling. A provider with separate query and goal fields or special mode semantics supplies its own preparation function and local tests. No edits to other adapters, CLI argument parsing, MCP schemas, the socket codec, the shared scheduling loop or the deduplication algorithm should be needed for either case. Validate this by registering a synthetic provider in a test and exercising both frontends. No dynamic plugin loader or generic provider language is required.

## 4. Component catalog

Paths below are relative to `src/agent_search_gateway/`. Names for new interfaces describe the proposed contracts. Keep the existing modules for their current responsibilities.

| Component | Purpose and responsibilities | Interface and dependencies | State and data flow |
|---|---|---|---|
| `cli.py`, `mcp/server.py`, `mcp/adapter.py` | Parse flags or strict tool arguments and project responses | `search` and `fetch`, shared validation, socket client, result reader | Request-local. No provider configuration or scheduling |
| `models.py`, `protocol.py`, `daemon.py` | Carry typed requests, validate frames and bind request IDs | `SearchRequest`, existing Fetch request, existing response envelope | Daemon owns correlations and dispatch |
| `config.py` and `runtime.py` | Resolve one default per search alias, construct pools and bind search targets | Existing registries, operation policies, resource owner | Runtime owns enabled providers, clients and immutable defaults |
| Web and academic registrations | Describe supported operations, input selection and local constraints | Pure binding from search inputs and effective options to native arguments or ineligibility | Per-call data. No client acquisition or I/O during selection |
| `provider_options.py` and `providers/pooled.py` | Reuse checked merging, member validation, isolation and credential fallback | `OperationPolicy`, `PreparedOptions`, existing pool interfaces | Per-call snapshots. Share only the established runtime pools |
| `orchestrators/search.py` | Resolve targets in order, prepare and dispatch calls, reduce outcomes | One search method, registry bindings and existing result paths | Request-local plan and outcomes. No provider-specific decisions |
| `llm/stages.py`, LLM clients and Agent harness | Execute the existing Web prompt, budgets and result parser | Request-local invocation, configured protocol or executable, existing quotas | One normal Web invocation per array entry. Fetch stages retain their own pools |
| `orchestrators/paper.py` and `academic/` | Collect typed paper hits, merge and enrich once | `PaperSearchHit`, `PaperAggregator`, existing OA resolver | Shared resolver cache. Paper lists belong to one request |
| `url_store.py` and `orchestrators/fetch.py` | Preserve admission, body state, lock ownership and Fetch execution | Existing URL, candidate and Fetch interfaces | Daemon-owned memory. No second cache |
| `request_ids.py` and `result_writer.py` | Produce one correctly named file with typed records | Existing path checks, serializers and correlation | One file per successful search, including empty success |

## 5. Data flow

### 5.1 Configuration, doctor and startup

```text
parse TOML with existing strict configuration rules
if removed search keys or incomplete defaults are present
    report a safe migration path and stop before dispatch
resolve enabled provider registrations and one search default per alias
validate protocol, native defaults and permitted credential combinations
if doctor
    retain existing independent checks and exit status
if start
    construct existing clients, pools, OA resolver and URL store under resource owner
    bind searchable providers and the two output paths
    on assembly failure close all owned resources and propagate the original failure
    serve Unix socket until shutdown and preserve in-flight cleanup
```

`status` retains its independent socket check. Startup, shutdown, version and management commands do not perform a Search to discover capabilities.

### 5.2 CLI and MCP

```text
CLI search or fetch
    parse flags, strict JSON where used and construct a typed request
    on syntax or input failure preserve the CLI error boundary and suppress values
MCP search or fetch over STDIO or Streamable HTTP
    validate exact tool schema and construct the same typed request
    reject unknown tools or invalid structure with INVALID_PARAMS
both
    send one bounded NDJSON frame using the existing socket client
    on transport or business failure use the existing safe frontend-specific failure
    for fetch success return the literal text
    for search success print the absolute path in CLI
    for MCP search validate the path, file identity and descriptor before reading
    if file validation fails return a safe MCP error
    otherwise return all JSONL text, including the empty string for an empty file
```

### 5.3 Daemon search

```text
decode search and validate again at the daemon boundary
reject invalid frames safely and retain frame recovery
reserve one request ID with the existing collision checks
resolve qualified and bare names against the enabled catalog
if selectors are unknown, disabled or overlap, reject before scheduling
for each provider in stable family and declaration order
    if named, use its explicit array
    else if the map is absent or include_others is true, use one empty override
    else continue
    for each array entry in order
        prepare an isolated model and option snapshot
        validate supported fields, static constraints and native options
        ask the provider binding to select and encode eligible search inputs
        if required input is absent, skip this entry
        validate final request options against eligible transports
        append a distinct prepared call with provider identity and array position
if validation fails, dispatch nothing
if there are no eligible calls, report no matching search and write no file

dispatch prepared calls with existing gates and failure isolation
    Web       -> provider search and hit staging
    Academic  -> provider paper search and typed hit checks
    LLM       -> Web prompt, configured protocol, Web parser
    Agent     -> Web prompt, configured harness, Web parser
on cancellation cancel and await owned tasks, release resources and rethrow
wait for every scheduled outcome, keeping each successful batch including empty
if all calls failed, return the aggregate failure without a file

process all successful Web batches in stable order
    admit metadata or entire body candidate before URL output deduplication
flatten successful academic batches in stable order
    aggregate once, enrich by DOI and admit landing URLs
    keep papers on recoverable OA failure
build the set of normalized published paper landing URLs
emit first-seen Web rows outside that set, then all aggregated papers
on finalization or writer failure retain committed state and return a safe failure
otherwise return the single result path
release the request ID on every exit
```

This is one concurrency boundary around the existing operations. A provider that already searches two endpoints still owns both. The coordinator does not create two logical invocations for it. Each invocation retains its attempt accounting and isolated failure handling.

### 5.4 Daemon fetch

```text
decode fetch with the existing URL, optional focus and options
validate the normalized target and all eligible provider overrides before cache reuse
on invalid options return the existing safe error without joining other work
delegate to the existing direct Fetch path and shared URL store
    reuse terminal results and coalesce equal requests under current rules
    preserve per-URL serialization, staged processing, fallback and cancellation
return final text, successful unavailable text or the existing safe error
```

The public rename preserves the current URL key, normalized focus, option precedence, active-call sharing and stage transitions. A cached body can satisfy Fetch without a new upstream request.

## 6. Interfaces and contracts

### 6.1 Public operations

The proposed CLI presents keyword elements as separate arguments to `--keywords` and the provider map as one JSON object. Shell quoting groups arguments. Literal double quotes within an argument retain their existing query meaning. Use an attached argument for a single expression beginning with a dash.

```sh
asg search --keywords GRPO DAPO --question 'Compare the published evidence on GRPO and DAPO'
asg search --keywords '"retrieval evaluation"' --providers '{"academic:arxiv":[{}]}'
asg search --question 'Find release notes for the latest CPython' --providers '{"llm:main":[{"model":"small"},{"model":"large"}]}' --include-others
asg fetch https://example.org/paper 'evaluation method'
```

MCP takes named arguments. The example targets exactly four logical invocations if the three aliases are enabled and all inputs are eligible.

```json
{
  "keywords": ["GRPO", "DAPO"],
  "question": "Compare the published evidence on GRPO and DAPO",
  "providers": {
    "web:tavily": [{"extra_body": {"max_results": 8}}],
    "academic:arxiv": [{}],
    "llm:main": [{"model": "small"}, {"model": "large"}]
  },
  "include_others": false
}
```

`fetch(url, focus?, options?)` preserves the Fetch option map and the CLI keeps `fetch URL [FOCUS] [--options JSON]`. Preserve the optional focus parser, including placement around the options argument. There is no arbitrary per-call override of the executable, credentials, proxy, transport, endpoint or rate limits.

### 6.2 Wire and domain boundaries

| Boundary | Contract |
|---|---|
| Search frame | `type="search"` plus the same named arguments as MCP. Preserve omission of optional data. No legacy operation names, scope, prompt, flat provider/model flags or separate Search options map |
| Fetch frame | `type="fetch"` with the existing `url`, `focus` including null, and optional `options`. Keep the current shutdown frame |
| Frame validation | Preserve the 1 MiB request and 8 MiB response limits, strict JSON, duplicate-key detection where raw keys are available, finite values, native depth and encoded query bounds |
| Model and Agent arguments | Treat supplied models as data. Use the protocol serializer or one validated argv value with the existing fixed command. No shell evaluation or user-supplied system messages |
| Internal plan | Stable family, alias, ordinal, bound input, isolated prepared options and optional invocation model. Keep credentials and transport state in existing pools. Do not serialize the plan to the client |
| Successful response | Existing `ok` and `text` envelope. Search names one `search-<request_id>.jsonl` file. Fetch returns text. Retain safe error code and message envelopes on failure |
| Result rows | Always emit the existing mixed writer’s `type` discriminator, even for a single family. `web` carries `url` and `abstract`. `paper` retains the entire existing paper payload, including identifiers, sources, dates, citation counts, PDF and OA metadata. No native options or provider exception text |

A single URL can be admitted several times and still appear only once across Web and Paper. If a slow provider supplies a usable body for a URL first seen as metadata and an academic source identifies that URL as its landing page, return the paper row and keep the body candidate for Fetch. If the paper has a different URL, return both rows. That example must hold for all completion orders.

### 6.3 Migration and deliberate differences

| v8 behavior | Proposed migration |
|---|---|
| `keyword-search`, `paper-search` and corresponding MCP tools | Use `search` with `keywords`. For a restricted search, name the relevant enabled provider aliases. Ordinary unfiltered requests may also reach other eligible families |
| `llm-search`, `agent-search` with `prompt` | Supply `question`. Use qualified provider names to limit calls. Both return Web records only |
| `scope=paper` and `scope=all` | Remove the model paper prompt, parser and dedicated branch. Include academic providers for structured papers. Do not infer a DOI from a model URL |
| `--provider` and Search `--options` | Use the provider map and each entry’s `extra_body`. To change one provider while including all other eligible sources, set `include_others=true` |
| Model-only filtering in PR #88 | The new `model` is an override. To reproduce an old known set of calls, list the matching aliases and models explicitly. **Review point.** The four-argument interface has no standalone selector for discovering all configured matches by model. Do not silently reinterpret a legacy flag as an override |
| `[[search_llm.providers]]` and `[[search_agent.providers]]` | Place one Search default under each corresponding alias. For repeated aliases, choose one default and send the desired explicit array for multiple calls. Reject old lists with migration guidance. Never pick a winner silently |
| `url-fetch` and `url_fetch` | Use `fetch`. Preserve URL, focus, options and text semantics |
| Untagged single-family search rows | Read the existing mixed-row `type` on every row. Keep the path and MCP text distinctions |

For example, a Search default on an existing LLM connection can use the following table. Host and credential settings stay with the provider.

```toml
[llm_providers.main.search]
model = "small"
extra_body = { temperature = 0.2 }
```

Update the example configuration, CLI help, MCP schemas, public interface, installation checks, documented examples, live test drivers and release notes together. Preserve unrelated Fetch invocation lists and their fallback strategies. Deploy matching clients and daemon and restart after migrating. Leave historical design records unchanged.

### 6.4 Review boundary

Architecture review covers the mapping tables, precedence, migration and preservation checks above. Detailed failure behavior and executable verification belong to the subsequent error-handling and testing specifications. Review the change to model-only filtering in section 6.3 alongside the explicitly retired scope and dedicated paper-generation paths.
