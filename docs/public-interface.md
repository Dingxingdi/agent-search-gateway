# Public interface and compatibility policy

`agent-search-gateway` retains its alpha development status. Starting with `1.0.0`, the project commits to compatibility for its documented user-facing interfaces.

## Supported user-facing interfaces

This policy covers the v11.2.0 interfaces below. For earlier versions, see the [v11.1.0 policy](https://github.com/Dingxingdi/agent-search-gateway/blob/v11.1.0/docs/public-interface.md), [v11.0.0 policy](https://github.com/Dingxingdi/agent-search-gateway/blob/v11.0.0/docs/public-interface.md), [v10.1.0 policy](https://github.com/Dingxingdi/agent-search-gateway/blob/v10.1.0/docs/public-interface.md), or [v9.0.0 policy](https://github.com/Dingxingdi/agent-search-gateway/blob/v9.0.0/docs/public-interface.md).

- the `agent-search-gateway` executable and the commands documented in the README and `--help` output;
- the optional `agent-search-gateway-mcp` command, documented tool arguments and MCP text/error contracts;
- the configuration path and documented TOML fields, including supported provider settings omitted from the selected examples in `config.example.toml`;
- the rule that credential-bearing configuration fields name environment variables instead of storing credential values;
- the successful business-command stdout contract described in the README;
- the typed JSONL schema for Search results,
- the documented local runtime paths for the socket, result files, and debug log.

The top-level `--version` and `-v` flags print `agent-search-gateway <version>` using the installed CLI package version and exit successfully without reading configuration or contacting a daemon. They are not subcommand-local flags.

The package installs `asg` as an alias for the same CLI main function. Help retains the canonical `agent-search-gateway` name, and `asg --version` prints `agent-search-gateway <version>`. Both commands share daemon lifecycle, runtime paths, output, errors and exit codes. The optional MCP command remains `agent-search-gateway-mcp` with no `asg-mcp` alias.

Changes to those interfaces require tests, documentation, and a changelog entry.

### Search and Fetch

Both executables provide `search [--keywords TERM ...] [--question TEXT] [--providers JSON] [--include-others]` and `fetch URL [FOCUS] [--options JSON]`. The management commands remain `start` (optionally `--debug`), `stop`, `doctor` and `status`. Fetch accepts focus before or after the options argument. The CLI prints only the absolute result path for successful Search and the final text for successful Fetch.

| Search field | Meaning |
|---|---|
| `keywords` | A nonempty list of nonblank strings. Trim each and join with one space to form one expression. alphaXiv discovery also receives the trimmed list in order. Preserve inner whitespace, case, operator text and literal quotes. Use `--keywords=-literal` for a leading dash. |
| `question` | Supply a nonblank question, keywords, or both. The current release trims the question. **Migration note** — The upcoming instance-based request format preserves leading and trailing whitespace in the question. |
| `providers` | A nonempty map of exact provider names to nonempty arrays of entries. Omit it to run each eligible, enabled search interface once. |
| `include_others` | Boolean. With explicit names the default is false. Set true to run eligible interfaces of providers whose names were omitted. |

Use `asg status` to find enabled public interfaces. Provider names match exactly, including case. Names containing a colon are invalid. Each entry supports `interface` (`"web"` or `"academic"`), `model` and `extra_body` where applicable. Omit `interface` to try every enabled search interface for that provider. Unknown names, disabled interfaces, Fetch-only providers, OA resolvers and invalid entries fail the entire request before scheduling. Overrides must be valid for all selected interfaces, even when the input would skip a call.

Selection follows provider declaration order, then array order, then Web before Academic. JSON key order does not change it. Each entry starts from a separate copy of each selected interface’s defaults. With both interfaces enabled, `{"valyu":[{},{"interface":"web"}]}` requests Web, Academic and Web, which can incur three charges. `{"valyu":[{"interface":"web"}]}` excludes Valyu Academic even with `include_others` true. Incompatible inputs skip the affected calls. A single supplied form works for flexible adapters. Given both, adapters choose according to their endpoint and mode. For example, arXiv requires terms, LLMs and Agents require a question, and Parallel can use terms plus a distinct question as its objective unless configured or explicitly supplied. The gateway does no translation or rewriting.

Enabled Linkup Search requires `providers.linkup.web.extra_body.depth` at startup, for example `"standard"`. Enabled academic alphaXiv requires `providers.alphaxiv.academic.extra_body.difficulty` at startup. Output type remains adapter-controlled. Enable each desired interface with `enabled = true`. Every enabled LLM interface needs a nonblank `model` and accepts protocol-specific `extra_body`. Antigravity accepts an optional model and no native options. An entry’s top-level `model` overrides the LLM or Agent model for that invocation. It can name a model absent from configuration. The provider may reject it. The gateway never discovers models or retries with a substitute.

**Breaking migration in v9.0.0.** The previous family-specific CLI and MCP operations, old Fetch names, `query`, `prompt`, `scope`, flat Search `provider` and `model`, Search `options` and the `search_llm` and `search_agent` tables are rejected. See [all replacements and deployment steps](../README.md#unified-search-migration).

Search waits for every scheduled invocation. One successful batch, even an empty one, suffices. Search publishes one `search-<request_id>.jsonl` file. An empty success is a zero-byte file. Every row has a `type`. Native and generated Web calls produce `web` rows containing only `type`, `url` and `abstract`. A generated record does not establish that retrieval occurred. Native and generated academic results supply `paper` rows, aggregated together after discovery and emitted last. Suppress a Web row only for a duplicate normalized Web URL or an exact normalized paper landing URL match. Keep admitted body candidates for Fetch, including those from suppressed rows. See [exact row examples](../README.md#fetch-and-results).

Gateway errors include `empty_query` for missing search inputs, `bad_request` for invalid supplied fields or selections, `no_search_providers` for no runnable calls and `all_providers_failed` for complete execution failure. No file is published for those failures. Fetch can report `invalid_url`, `no_url_fetch_providers`, `all_providers_failed` or `llm_stage_failed`. CLI usage errors and MCP schema errors may be rejected earlier.

### Unified provider migration example

Use this complete configuration with the [migration steps](../README.md#provider-configuration-migration). Set `KEY_A`, `KEY_B` and `KEY_C` in the daemon environment and replace `example-model` everywhere with an available model. The example assumes `KEY_A` and `KEY_B` contain the same value and `KEY_C` contains a different one. This gives two HTTP quotas. Antigravity requires an installed, authenticated `agy` and uses a separate process limit.

```toml
[providers.deepseek]
credential_strategy = "round_robin"
web.enabled = true
fetch.enabled = true

[[providers.deepseek.credentials]]
api_url = "https://api.deepseek.com"
api_key_env = "KEY_A"
max_concurrency = 1
rate_limits = [{ requests = 10, period_seconds = 60 }]
min_interval_seconds = 0.5

[providers.deepseek_llm]
type = "llm"
protocol = "openai"
api_endpoint = "chat_completions"

[[providers.deepseek_llm.credentials]]
api_url = "https://api.deepseek.com"
api_key_env = "KEY_B"
max_concurrency = 1
rate_limits = [{ requests = 10, period_seconds = 60 }]
min_interval_seconds = 0.5

[providers.deepseek_llm.web]
enabled = true
model = "example-model"

[providers.deepseek_llm.academic]
enabled = true
model = "example-model"

[providers.deepseek_llm.fetch]
enabled = true
model = "example-model"

[providers.valyu]
credential_strategy = "fill_first"

[[providers.valyu.credentials]]
api_url = "https://api.valyu.ai"
api_key_env = "KEY_C"

[providers.valyu.web]
enabled = true
extra_body.max_num_results = 5

[providers.valyu.academic]
enabled = true
extra_body.max_num_results = 10

[providers.valyu.fetch]
enabled = true
extra_body.extract_effort = "normal"

[providers.antigravity]
command = "agy"
timeout_seconds = 300
pass_env = []
max_concurrency = 1
web.enabled = true
academic.enabled = true
fetch.enabled = true

[fetch]
order = ["valyu", "deepseek", "deepseek_llm", "antigravity"]

[fetch_llm]
provider_strategy = "round_robin"

[[fetch_llm.providers]]
provider = "deepseek_llm"
model = "example-model"
```

The built-in DeepSeek and custom LLM share one quota across their HTTP attempts, including the model used by `fetch_llm`. Changing a key requires restarting the daemon. Valyu uses one credential list for all three enabled interfaces with separate request defaults. The Fetch list orders body providers. The `fetch_llm` entry supplies an explicit call for each post-processing stage.

Pass the following object to MCP `search`. On the CLI, pass the value of `providers` to `--providers` and add `--include-others`. Supply the same keywords and question.

```json
{
  "keywords": ["retrieval", "evaluation"],
  "question": "最近有哪些检索评测方法？",
  "providers": {
    "valyu": [{"interface": "academic"}],
    "deepseek_llm": [{}]
  },
  "include_others": true
}
```

With these inputs and configuration, Search plans six logical calls ordered as DeepSeek Web, DeepSeek LLM Web, DeepSeek LLM Academic, Valyu Academic, Antigravity Web and Antigravity Academic. The Valyu entry explicitly selects Academic, so `include_others` leaves Valyu Web out. Omitting `interface` can lead to additional charges when a provider has multiple eligible interfaces. Retries, internal HTTP branches and optional OA lookups can increase the number of upstream attempts.

### MCP server

The optional `agent-search-gateway-mcp` executable uses STDIO by default (`--transport stdio`). Its stdout carries only protocol messages, and diagnostics go to stderr. With `--transport streamable-http`, connect to `http://127.0.0.1:8765/mcp` by default. Only HTTP accepts `--host` and `--port` (1–65535). Both transports expose the same three tools. Help and tool discovery work offline. Search and Fetch require a separately started daemon. After upgrading from a two-tool server, restart the MCP server and refresh the client's tool list once. Later daemon restarts need no rediscovery. Call `status` again in the same session for the new provider list. There is no polling or automatic preflight.

| Tool and arguments | Operation |
|---|---|
| `search(keywords?, question?, providers?, include_others?)` | Return typed `web` and `paper` results for the supplied inputs. |
| `fetch(url, focus?, options?)` | Fetch an HTTP(S) URL directly, with an optional focus. |
| `status()` | Return JSON text with `running` and a `providers` map of exact public names to enabled interface arrays. |

For `status`, omit arguments or pass `{}`. A successful observation returns one `TextContent` with `isError=false`. The [CLI example](#gateway-status) corresponds to `{"running":true,"providers":{"dblp":["academic"],"decodo":["web","fetch"]}}`. The `fetch` label identifies capability only. Callers cannot select a Fetch provider. Use non-sensitive aliases because all callers in the trust domain can see them.

A running daemon with no public interfaces returns `{"running":true,"providers":{}}`. A missing socket is a successful offline observation, `{"running":false,"providers":{}}`. Other connection failures and unavailable inventories return a safe tool error with `isError=true`. Confirmed shutdown reports `daemon_shutting_down`. See [complete tool inputs](../README.md#mcp-request-examples).

Arguments are strictly typed named JSON fields. The question marks denote optional fields. Omit absent Search arguments. Explicit nulls are invalid, including inside invocation wrappers. Fetch requires a nonblank URL. A null or blank focus counts as absent and other focus text is trimmed. Fetch `options` is an optional object keyed by exact provider aliases. Null options are invalid. Omitting options preserves configured defaults.

This Search example requests four calls if the named sources are enabled. The two model entries share one LLM connection.

```json
{
  "keywords": ["GRPO", "DAPO"],
  "question": "Compare the published evidence on GRPO and DAPO",
  "providers": {
    "tavily": [{"interface": "web", "extra_body": {"max_results": 8}}],
    "arxiv": [{"interface": "academic"}],
    "main": [{"interface": "web", "model": "small"}, {"interface": "web", "model": "large"}]
  },
  "include_others": false
}
```

A successful call returns one `TextContent` with `isError` false. Each search returns the complete JSONL text, preserving row order, whitespace, and final newlines. An empty search returns the empty string. Fetch returns the daemon's literal text, including the successful unavailable message `URL unavailable: it may have failed content validation or been flagged as unsafe.` Fetch text is never interpreted as a filename.

Unknown tools and schema violations (including extra fields and wrong types) produce a JSON-RPC `INVALID_PARAMS` error. Business failures return one `TextContent` with `isError` true, safe guidance, and the existing gateway error code when applicable. For client configuration, lifecycle and the HTTP trust boundary, see [MCP client setup](../README.md#mcp-client-setup).

### Provider options

**Breaking request change in v10.0.0.** Optional Web, academic and OA fields absent from configuration and the call are omitted upstream. Review [how to restore v9 requests](../README.md#migrating-provider-request-options) and [supplier defaults and costs](provider-rate-limits.md#native-request-options-and-costs). Upgrades preserve explicit values and never rewrite the installed file.

**Breaking TOML change in v8.0.0.** Use the documentation and sample for your installed version. Migrate the [11 removed settings](../README.md#provider-options-migration) in Parallel, Firecrawl, open-webSearch and arXiv by hand, including disabled providers. Use matching versions of the CLI, daemon, MCP server and sample. Run `asg doctor` after editing and restart the daemon and MCP server.

Use an entry’s `extra_body` for native Search fields. Fetch accepts a single CLI `--options` JSON object or MCP `options` object. See the [runnable examples](../README.md#provider-options).

| Command | Configuration location | Request target |
|---|---|---|
| `search` | `providers.<name>.web.extra_body` | Enabled Web Search provider |
| `search` | `providers.<name>.academic.extra_body` | Enabled academic provider |
| `search` | `providers.<name>.web.extra_body` or `providers.<name>.academic.extra_body` | Individual LLM call |
| `fetch` | `providers.<name>.fetch.extra_body` | Enabled native or LLM Fetch provider, if attempted |
| OA lookup | `providers.<name>.resolve.extra_body` | Configuration only, on a normalized DOI cache miss |
| Fetch LLM stages | `extra_body` on each public or stage invocation | Configuration only |

The Search map selects targets. Fetch uses an alias map that leaves selection unchanged. An Agent entry accepts no `extra_body`. Never place `model` inside a native options object. Requests cannot change an executable, its flags, credentials, endpoints, proxy, transport or rate settings.

Start each Web or academic Search entry and each eligible Fetch provider with an independent copy of the configured operation, then apply its request fields. OA uses configuration only. Merge objects recursively, replace whole arrays and scalars (including valid `false` and `0`), preserve omitted fields and treat a supported nested JSON `null` literally. There is no deletion syntax. Authentication, routing, gateway controls, original inputs, required projections and output controls remain protected. Conflicts, including attempts to replace a protected field's enclosing object with a scalar, fail locally. Options cannot expand environment variables or read files.

Baidu Qianfan accepts `web_search` and `agentic_search` objects within Search. Zhihu accepts `zhihu_search` and `global_search`. You.com uses one logical object for REST JSON and free MCP tool arguments, including on credential fallback. Fields must work with every eligible transport. Unsupported operations, unselected aliases and invalid options fail before dispatch. An upstream rejection can still leave successful results from other providers or lead to Fetch fallback.

Use nonblank string keys, finite JSON values and objects for each native field map. Reject repeated `--providers` or `--options`, duplicate keys in raw JSON and TOML, and TOML dates or times. MCP cannot recover duplicate keys already collapsed by the SDK. Count up to 32 nested objects and arrays starting at each native root (level 1). The encoded daemon request including options is limited to 1 MiB before the newline. HTTPX query transports accept supported non-null scalars. They check a limit of 65,536 characters in the constructed URL or 65,536 bytes of separately encoded query parameters, including static endpoint bindings where applicable. A static binding cannot be overridden. The serialized LLM body has its own byte budget after merging.

Keep secrets in the credential system. Model overrides and option values go to the provider and can appear in shell history or process lists. Gateway body previews are suppressed for private overrides and a request model is hidden in model diagnostics, but ordinary results remain visible. Independently enabled HTTPX INFO logs can expose query URLs.

### HTTP provider configuration

Declare each provider once in `[providers.<name>]`. Set `web.enabled`, `academic.enabled`, `fetch.enabled` or Unpaywall’s `resolve.enabled` to true for each desired capability. Other interfaces stay off. The five old provider roots cannot coexist with this structure. See [provider configuration migration](../README.md#provider-configuration-migration).

**Breaking configuration change:** every enabled or referenced HTTP Web, academic, OA and LLM provider requires a nonempty ordered `credentials` array, declared with `[[providers.<name>.credentials]]`. Put existing endpoint fields, environment-variable authentication references and optional limits in each member. Endpoint names remain `api_url` or the provider's existing dedicated fields; TinyFish retains both `search_api_url` and `fetch_api_url`. Provider tables retain interface settings, `use_proxy`, business options and LLM protocol settings. Configure Search defaults separately from Fetch invocations. Write provider fields before its first credentials table and use full paths for subsequent business subtables.

Old provider-level endpoint/authentication/limit fields and `default_max_concurrency`, including mixed old/new configurations, are rejected with migration errors. Move them manually into each member. To retain previous concurrency, explicitly set its former value on each applicable member; omission now means no capacity gate. Upgrades do not convert user configuration.

`credential_strategy` is `round_robin` by default, or `fill_first`. Round Robin advances stable array positions when selecting; Fill First selects the first currently available member on every call, so an unrestricted first member can handle every call. Existing HTTP and LLM protocol retries finish within the selected credential. Only terminal provider execution failure tries another untried member, for one pass through the pool. Empty results, OA no-match and accepted partial success complete successfully. A 429 with a valid `Retry-After` delays future sends across the corresponding quota.

An LLM or Antigravity can also supply Fetch content when its `.fetch` interface is enabled. These calls are separate from `fetch_llm` post-processing. The gateway checks generated Markdown and runs Judge and Safety. It cannot verify that a model visited the requested URL. An explicit unavailable response permits fallback. A malformed response counts as an execution failure.

`fetch.order` orders logical Fetch providers. Enabled providers omitted from the list append in TOML declaration order; this is ordering, not filtering. A disabled registered Fetch provider may appear; unknown, duplicate and search-only names are errors. When a body is needed, the scheduler first excludes providers that do not support the URL, before spending any selection time or credential capacity. Scheduling chooses a currently ready pool without waiting for a higher-priority limited pool. Credential fallback completes before trying another provider. A rejected body moves to the next logical provider.

For example, two independently configured Jina endpoints can omit all limits:

```toml
[providers.jina]
fetch.enabled = true
credential_strategy = "round_robin"

[[providers.jina.credentials]]
api_url = "https://r.jina.ai"

[[providers.jina.credentials]]
api_url = "https://r.jina.ai"
```

Both anonymous entries share a quota, even when static limits are omitted. Recommended settings in the rate reference must be configured explicitly.

Even authentication-free endpoints require credential members. arXiv, anonymous Jina and open-webSearch need no invented key; official You.com free MCP forbids key configuration, while its REST endpoint requires it. Academic and OA key/email references belong to the member. Bright Data members may override the provider's common zone options.


Web, academic, OA resolver and LLM provider tables accept `use_proxy` as a strict boolean, defaulting to `true`. The default preserves HTTPX environment proxies and `NO_PROXY`. Setting it to `false` connects that provider directly while preserving TLS certificate and hostname verification and CA environment settings: `SSL_CERT_FILE` takes precedence over `SSL_CERT_DIR`. This field applies only to HTTP providers and does not affect external Agent subprocess networking or its `pass_env` rules. Edit the existing configuration and restart the daemon normally to apply changes; upgrades do not rewrite user configuration.

Firecrawl Search reserves `sources` for Web results and excludes `scrapeOptions`. Optional `web.extra_body` fields include `limit` (integer 1–100) and `highlights` (boolean). Scraping requires explicit Fetch. In `fetch.extra_body`, `formats` accepts a nonempty unique list of `markdown`/`rawHtml` and `parsers` accepts a unique list of `pdf`/`image`, including `[]`. Omission currently enables PDF parsing and image OCR upstream. An empty parser list disables both. Base64-only PDFs can trigger paid Fetch fallback. See [PDF billing and size thresholds](../README.md#firecrawl-search-and-explicit-fetch).

Parallel Search can add `objective` while the gateway supplies `search_queries`. Extract always requests full content. Search `mode` and each operation’s `advanced_settings.fetch_policy` are optional. Leaving mode to Parallel can cost more than explicitly selecting `turbo`. For open-webSearch, `web.extra_body.engines` and `limit` are independent. Select engines alone to let the daemon choose the shared budget.

arXiv keeps its compiler setting `query_fields` (nonempty ordered unique list of `ti`/`abs`, default `["ti", "abs"]`) on the provider. Set native fields under `academic.extra_body`. The gateway omits unspecified fields, including `max_results` (integer 1–100), `sortBy` (`relevance`/`submittedDate`/`lastUpdatedDate`) and `sortOrder` (`ascending`/`descending`). Ordinary terms are AND-connected, fields within each term are OR-connected, and quoted phrases stay grouped. There is one logical query with existing retries, without LLM rewriting or a second retrieval pass. Literal inputs that cannot preserve their meaning in upstream syntax fail the arXiv provider with `PROTOCOL_ERROR` before HTTP; successful sibling providers remain usable. Long natural-language AND queries may reduce recall.

Nimble (`nimble`), Context.dev (`context_dev`) and Valyu (`valyu`) each support independently enabled Web Search and Fetch. Web Search retains metadata only. To retrieve a body, call `fetch` explicitly. Select an enabled Search provider with `--providers`; configure Fetch enablement and `fetch.order` to select or prioritize Fetch providers. Leaving Nimble `search_depth` to the service can cost more than explicitly selecting `lite`.

Context.dev Search accepts queries of 1–500 characters. The adapter rejects queries outside this range before sending an HTTP request. When using `--providers '{"context_dev":[{"interface":"web"}]}'`, shorten an overlong query or select another enabled Search provider.

Academic Valyu uses `providers.valyu.academic`. Paper search records can have sparse metadata. The actual Valyu result ID is retained internally as `source_id`, without a new public identifier; `sources` lists provider names. Whole-paper ID granularity and cross-query stability are not required. Missing DOI/arXiv identifiers and insufficient bibliographic evidence may leave duplicate papers. Only an explicitly supplied abstract populates `abstract`. The gateway discards descriptions and content excerpts. Valyu shares one credential pool across Web, Academic and Fetch. Standard Valyu Search can retrieve and charge for upstream content discarded by the gateway. Optional settings `response_length` and `max_num_results` do not enforce a shared billing cap.](https://github.com/Dingxingdi/agent-search-gateway/issues/119) Larger academic pages can increase the number of uncached DOIs sent to an enabled OA resolver.

### Migrating dblp to v1

When `api_url` is omitted, dblp sends publication searches to `https://api.dblp.org/v1/search/publ/api`. Explicit old and custom endpoints remain unchanged, with no host fallback. Result links still use `https://dblp.org/rec/…`. See the [official migration note](https://blog.dblp.org/2026/12/16/introducing-our-new-dedicated-home-for-automated-api-access-to-dblp/) and [both TOML examples](../README.md#migrating-dblp-to-v1).

Upgrading leaves installed TOML intact. Edit the existing `[[providers.dblp.credentials]]` URL and replace both `min_interval_seconds` and `rate_limits`. Check custom endpoints before copying either policy. The 2026-12-23 checks observed the following windows.

- For identified access, set `academic.extra_body.app` in `[providers.dblp]` to the [template identifier](../config.example.toml) for your release. Use 0.5 s between starts and both 20/10 s and 120/60 s. No daily window was advertised.
- For anonymous access, remove the identifier. Use 1 s between starts and all three windows of 10/10 s, 60/60 s and 600/86400 s.

After editing, restart the daemon. To disable dblp, set `academic.enabled = false` and restart. The adapter supplies no implicit `app`. Each HTTP attempt counts against the credential's rolling limits, even with an overridden `app`. A restart clears local history. Other clients can still consume the upstream quota. Valid empty XML hits succeed, HTML challenges fail protocol validation, and HTTP 429 follows shared retry and cooldown rules.

### ZenRows and Decodo

Both `zenrows` and `decodo` support independent Search and Fetch stages. Their example tables set `web.enabled = false` and `fetch.enabled = false`; disabled entries do not require active secrets. Enable the desired stages, supply the selected environment variables to the daemon, and restart your daemon to apply changes.

| Provider | Member `api_url` | Example `api_key_env` | Adapter paths |
|---|---|---|---|
| `zenrows` | `https://api.zenrows.com` | `ZENROWS_API_KEY` | `/v1/` for Search Extract and Markdown Fetch |
| `decodo` | `https://data.decodo.com` | `DECODO_API_KEY` | `/v1/search` and `/v1/scrape` |

Set each credential’s `api_url` to an origin without an API suffix. The adapters append their paths. Environment names are examples resolved through `api_key_env`, not hardcoded adapter lookups. Append another `[[providers.zenrows.credentials]]` or `[[providers.decodo.credentials]]` table to add a member, giving it its own endpoint, environment reference and optional gates. The existing provider-level `credential_strategy` and `use_proxy` controls retain their usual meaning.

ZenRows Search uses `extract=auto` to parse results. Neither this setting nor Markdown Fetch selects adaptive access. To opt in, set `mode=auto` per operation. It conflicts with any manual `js_render` or `premium_proxy` setting, even `false` or a flag in a credential endpoint query.

Search returns URL/title/snippet metadata only. An explicit `fetch` requests native Markdown and follows the existing Fetch pipeline. Use `--providers '{"zenrows":[{"interface":"web"}]}'` or `--providers '{"decodo":[{"interface":"web"}]}'` to select an enabled Search provider. Fetch has no `--providers` selector: set `fetch.enabled` only for the intended provider to isolate it, or use `fetch.order` to prioritize multiple enabled providers. Native upstream contracts are documented by [ZenRows Search Extract](https://www.zenrows.com/scrape/google-search), [ZenRows Markdown](https://docs.zenrows.com/fetch/features/markdown.md), [Decodo Search](https://help.decodo.com/docs/web-data-api-search-parameters) and [Decodo Markdown](https://help.decodo.com/docs/web-data-api-markdown-response).

Existing Decodo users must manually move from the legacy origin and Basic token to `https://data.decodo.com` and a new Web Data API key for Bearer authentication. The old token is not interchangeable; the gateway supplies no automatic migration or legacy fallback. See the [migration guide](https://help.decodo.com/docs/web-data-api-migration-guide).

The template shares 10 requests/s per Decodo key across both operations and limits ZenRows to five concurrent operations per key. Check [rates reviewed on 2026-12-23](provider-rate-limits.md#native-request-options-and-costs) and [time budgets](provider-rate-limits.md#zenrows-and-decodo-costs-and-time-budgets) against your account. These gates cannot cap combined credits or throughput across keys or processes.

#### Decodo Search and Fetch options (2026-12-23)

For each `done` response, Search selects `search_results` if present, even when empty. Only its absence selects legacy `organic`. The selected value must be an array. Updated rows use the first occurrence of each exact, trimmed, nonblank string in the `outline` list, in order and joined with one space. Case, punctuation and internal whitespace survive. When no usable strings remain, Search uses `description`. Legacy rows always use `description`.

For example, with `description` set to `First.` and `outline` set to `[" First. ", "", "First.", null, "Second."]`, the updated snippet is `First. Second.` and the legacy snippet is `First.`. Longer snippets can increase downstream token use. They remain search metadata and never populate the Fetch cache.

The commented examples in `[providers.decodo]` leave both default requests unchanged.

- [Updated Search](https://help.decodo.com/docs/web-data-api-search-introduction) accepts `web.extra_body.limit` from 1–20 (upstream default 10). [Search parameters](https://help.decodo.com/docs/web-data-api-search-parameters) give `geo` precedence over `gl` and ignore `page`, `locale`, `uule`, `url` and `input_encoding`. Gateway field protections still apply. The gateway does not simulate pagination.
- `fetch.extra_body.main_content` defaults off for [real-time universal Fetch](https://help.decodo.com/docs/web-data-api-scrape-parameters). Enabling it can remove headers, footers, navigation, sidebars and useful links. The gateway still controls the URL and Markdown flag.

On 2026-12-23 the tested key returned only eight `organic` rows and one native Fetch result with 156 characters of Markdown. Both calls returned HTTP 200. Updated Search coverage was offline only.

#### Decodo Fetch response reconciliation (2026-12-10)

An isolated live Markdown Fetch on 2026-12-10 returned HTTP 200 with the current native Decodo `results` envelope. That first observation established the envelope's presence; it did not establish its exact result count, inner status, or accepted inner body. This dated reconciliation replaces the earlier direct-response-only assumption. Historical design documents retain their original assumptions.

The request remains `POST /v1/scrape` with the requested `url` and `markdown: true`. Fetch accepts direct nonblank text and extracts the native envelope's original `content` without changing its whitespace. A root `results` list containing any object with a `task_id` key identifies Decodo metadata, even when that marker's value is malformed. A `results` object with that key also identifies a malformed envelope. Once identified, the response must contain exactly one result object, a nonblank string `task_id`, an integer (not boolean) `status_code` in 200–299 excluding unfinished 202/204, and nonblank string `content`. Identified malformed, failed or unfinished responses fail through the existing provider/member fallback path. Only the inner content reaches body judgment, storage and output; headers, cookies and other response metadata are ignored. See the current [synchronous response envelope](https://help.decodo.com/docs/web-data-api-scrape-real-time-requests), [Markdown request parameters](https://help.decodo.com/docs/web-data-api-scrape-parameters), [response formats](https://help.decodo.com/docs/web-data-api-requesting-multiple-response-formats) and [status definitions](https://help.decodo.com/docs/web-data-api-status-codes).

Recognition is deliberately narrow so ordinary JSON page content remains usable. Only root-object candidates are inspected for native task metadata; other nonblank bodies remain direct text. For example, `{"results":[]}` and `{"results":[{"content":"article","status_code":200}]}` contain no task marker and retain the direct-text path. Extracted content is not parsed recursively, so JSON examples inside it remain unchanged. Reconciliation based on the body cannot distinguish every malformed supplier response from arbitrary page text. It preserves the existing direct-text behavior for an unmarked, nonblank outer 202 response; the live evidence gate separately checks outer completion, and the adapter validates the documented inner status whenever the identified envelope supplies it. Public candidate fields remain the same Markdown in both body fields, with no new endpoint, option, format flag, polling or legacy fallback.

If full JSON decoding reaches the parser's nesting limit, identified native envelopes and responses whose structure cannot be determined reliably fail through the existing fallback path. Valid unmarked deeply nested JSON page bodies remain unchanged. A shallow structural check may identify the task marker, but it never supplies accepted Markdown; a depth-limited native result is rejected even if its shallow status appears successful.

Unrelated integer tokens beyond Python's conversion limit do not hide task metadata or cause unmarked JSON pages to be rejected. The required field types remain strict: numeric values cannot satisfy the string `task_id` or `content` requirements. Semantic response diagnostics come from the same functional decoding attempt; diagnostic extraction remains best effort.

### Apify Actor endpoints

The example disables Apify Search and Fetch independently. Enable the required operations in `[providers.apify]`, set `APIFY_API_TOKEN` in the daemon environment and restart the daemon. Each member's `search_api_url` and `fetch_api_url` are complete synchronous endpoints. Both receive the member's Bearer token.

Search returns URL metadata. A direct or subsequent `fetch` uses enabled Fetch providers according to `fetch.order`. Apify Fetch verifies the original URL, the target's integer 2xx status and nonblank Markdown. The gateway then applies its normal content judgment and safety checks. A converted target error page may still incur an Actor event charge. Verify quotas for the account before setting local limits. [Provider rate reference](provider-rate-limits.md)

Other Actors can reuse an adapter when their method, URL construction, authentication, request and response fields, and error semantics match for each enabled operation. See the [third-party Actor compatibility guide](../README.md#using-a-third-party-actor-with-an-existing-adapter).

### DeepSeek Search and Fetch

`[providers.deepseek]` supports independent `web.enabled` and `fetch.enabled` flags, both false in the example. Each member of `credentials` has its own `api_url` and `api_key_env`. With both flags off, the daemon resolves no DeepSeek key. Upgrade first, then [choose a route](../README.md#deepseek-search-and-fetch), enable the operations you need, supply the configured environment variable and restart the daemon. Existing configurations stay unchanged.

- **Native (default).** Use `https://api.deepseek.com` and `DEEPSEEK_API_KEY` or another configured environment name. The adapter appends `/v1/tools/search` or `/v1/tools/fetch` to the base, preserving custom path prefixes and handling the boundary slash. See the official [Search](https://api-docs.deepseek.com/api/search/) and [Fetch](https://api-docs.deepseek.com/api/fetch/) contracts reviewed 2026-12-13.
- **Vercel trial.** Replace both values on the same member with `https://ai-gateway.vercel.sh` and `AI_GATEWAY_API_KEY`. Use the HTTPS root on this exact host, optionally with port 443 and a trailing slash. HTTP, userinfo, any other port, paths such as `/v1`, queries and fragments cause `CONFIG_ERROR` before dispatch. Other valid hosts keep native URL handling. NVIDIA logs inputs and outputs on fallback. Review [trial restrictions and billing](provider-rate-limits.md#vercel-ai-gateway-trial) before opting in.

Each POST uses its selected member's Bearer key. The existing `credential_strategy` and `use_proxy` controls apply. A separately configured native member can receive a request after a Vercel member fails.

```bash
agent-search-gateway search --keywords "retrieval evaluation" --providers '{"deepseek":[{"interface":"web"}]}'
agent-search-gateway fetch https://example.org/
```

`--providers` selects enabled Search. Fetch uses enabled providers and `fetch.order`. To isolate DeepSeek Fetch, enable Fetch only for DeepSeek.

#### Requests and results

Search prefers joined keywords and otherwise uses the question. The trimmed query must contain 1–128 characters. Operators and internal whitespace are preserved. With keywords, a distinct question up to 128 characters supplies `ori_question`. Longer secondary questions are omitted. The gateway reserves `query`, `ori_question` and `need_content` under [provider options](#provider-options). Without extra context or options, native Search sends only `query`. It accepts a `count` override and leaves `need_content=false` at its documented default.

Vercel Search pins `query` and `needContent=false`, maps `ori_question` to `oriQuestion` and accepts optional `count` (integer 1–50) and `localization` (IPv4 or IPv6 address without a zone ID). Both routes limit the normalized Fetch `url` to 8192 characters without userinfo. Vercel Fetch accepts no other fields. Unsupported fields or values fail the Vercel member before dispatch. Other eligible credentials remain available.

On Vercel, the adapter requires one server-executed call to the requested tool (`deepseek_search` or `deepseek_fetch`) and one successful result with the same tool name and nonblank call ID. The input must match the exact query or normalized URL sent. This verifies the tool input only. It cannot establish the final page identity or create a redirect alias. Only the paired result enters the native parser. CLI and MCP outputs retain their usual formats and exclude model text, reasoning and routing metadata.

An empty `results` array is a successful batch. Valid rows survive malformed siblings. Search prefers `summary` over `snippet` for metadata and never triggers Fetch. Fetch can reuse a cached Search body that passes judgment. If judgment rejects it, normal retrieval can proceed. Nonblank UTF-8 Markdown from Fetch still goes through Judge and Safety.

#### Diagnosing Vercel requests

Run `agent-search-gateway doctor` before restarting. If it reports incompatible settings for a DeepSeek credential, check the indicated index. For Vercel, use `https://ai-gateway.vercel.sh` without a `/v1` suffix and set the corresponding key variable.

If the daemon is running, run `agent-search-gateway stop` in another terminal and wait for the foreground process to exit. Then run `agent-search-gateway start --debug` to see warnings on stderr and in the rotating `~/.cache/agent-search-gateway-cli/logs/debug.log`. Ordinary startup neither creates nor appends to this file. Diagnostics suppress body previews and use fixed error messages.

- `vercel_model_failed` with `action=review_model_list` marks a reported model failure even if the backup succeeds. An observed `fallback` identifies the next attempt only. Check status and frequency before changing the list. An isolated failure cannot establish retirement.
- `vercel_tool_failed` means a decoded HTTP success lacked a usable tool result. That member fails without a local model replay. Both warnings can occur on one request.

Missing routing metadata can hide failures. A price change on a successful request can also pass silently. See [DeepSeek rate limits and billing](provider-rate-limits.md#deepseek-rate-limits-and-billing) for upstream quotas and costs.

In the DeepSeek example, one gateway process allows a total of 25 HTTP requests per second for the same API key, including retries. Within that process, all active credentials using the key must specify matching limits. Separate processes maintain independent counters. If other processes or services use the same key, divide the upstream request budget among them or coordinate requests through a shared rate limiter.

### Upgrading and rolling back alphaXiv and Epochal

Keep a copy of the previous configuration before adopting the new template. Upgrade the gateway first. For either provider, set each credential’s `api_url` to an absolute HTTPS endpoint without embedded credentials. This requirement applies to the provider endpoint, independent of the HTTP or HTTPS URL you want to fetch.

To roll back, restore the previous configuration and matching binaries together. Run `asg doctor` with the target version before restarting.

### alphaXiv paper search and Fetch

[Both registrations](../README.md#alphaxiv-paper-search-and-fetch) start disabled. Both interfaces use one ordered credentials array with the full `api_url` of `https://api.alphaxiv.org/mcp/v1` and a Bearer key resolved through `api_key_env` (sample name `ALPHAXIV_API_KEY`). Supply the key to the daemon and restart after edits.

**Search.** Set `academic.enabled = true` under `[providers.alphaxiv]`. Select `alphaxiv` with `"interface":"academic"` or omit the interface. alphaXiv supports Academic and Fetch only.

| Search input per entry | First attempt |
|---|---|
| Keywords | `lookup_paper` receives only the joined `query`. |
| Question | Skip alphaXiv. If no other entry can run, return `no_search_providers`. |
| Both | Concurrent lookup and `discover_papers` under one academic reservation. Discovery receives the original trimmed `keywords` array, the `question` and its own settings. |

Configure `academic.extra_body.difficulty` as a finite number from 1 through 10. Booleans are invalid. A per-entry override cannot supply a missing configuration value. Use the same native field names directly in the entry’s `extra_body`. Optional `prioritize` accepts `default`, `recency`, `historical` or `popular`. Supply inclusive `published_after` and `published_before` as quoted `YYYY-MM-DD` calendar dates. Equal bounds select one day. Reversed bounds after merging fail before dispatch. These settings apply only to discovery. The gateway controls the tool name, RPC envelope, authentication and inputs.

Discovery records precede lookup records regardless of completion order. A successful branch, including an empty result, survives a sibling failure without replay. Paper aggregation handles duplicate identifiers. Preview text alone cannot supply a full abstract.

**Fetch.** Set `fetch.enabled = true` under `[providers.alphaxiv]` and keep `web.enabled = false`. On a cache miss, eligible normalized HTTP(S) links use `arxiv.org/abs/{id}`, `arxiv.org/pdf/{id}` or `alphaxiv.org/abs/{id}`. The corresponding `www` hosts, modern arXiv IDs with a version and the optional `.pdf` suffix on PDF paths are accepted. Userinfo, unexpected ports, extra query data and lookalike hosts disqualify the URL for alphaXiv. Other providers can still try it.

A selected read sends the paper URL, preserving any version, and `fullText=true` to `get_paper_content`. Fetch accepts no tuning fields. It uses extracted text without downloading a PDF or requesting a generated report. A missing paper permits fallback. The landing page and PDF have distinct URL cache entries.

### Epochal Live Search and Fetch

[Epochal Live](../README.md#epochal-live-search-and-fetch) uses `[providers.epochal]`. Enable `web.enabled` and `fetch.enabled` independently. Both start false. Each member uses the origin `https://api.epochal.com` and an `api_key_env` such as `EPOCHAL_API_KEY`. Both operations share one local pool and POST JSON with `x-api-key`. Restart with a key or set the variable explicitly to `keyless` for limited service. Missing credentials fail activation.

- The `epochal` Web interface posts to `/v1/search` with the question if present, otherwise the joined keywords. The query must contain 1–1,000 characters. The adapter never truncates it. Optional integer fields are `num_results` (1–20) and `max_snippet_characters` (1–10,000). The gateway protects `query` and `include_text`. Ranked URL, title and snippet data supply Web metadata only.
- A selected Fetch posts one normalized `url` to `/v1/fetch`. The optional integer `max_characters` (1–1,000,000) can truncate Markdown. Only `status=success` with a nonblank body yields a candidate. A page error inside HTTP 200 permits fallback.

Both providers use the standard Judge and Safety checks for readable text. CLI `--options` and MCP `options` leave `fetch.order` and cache reuse unchanged. See [quota, pricing and page retention](provider-rate-limits.md#alphaxiv-and-epochal-usage).

### Provider rate policies, credentials and input limits

One daemon shares HTTP quotas by the resolved API key value, regardless of provider, environment name, member, proxy or endpoint. Anonymous members share by service. For `open_websearch`, the normalized instance URL determines the group. Every member of a group must specify the same limits. Windows compare by value, independent of order. Omitting a configured limit on one member is a configuration error.

Each HTTP credential accepts independently optional `rate_limits`, `min_interval_seconds` and `max_concurrency`. Windows contain a positive integer `requests` count and positive `period_seconds`; minimum intervals space physical attempts. Every physical HTTP attempt counts, including parallel branches and retries. Capacity counts a logical operation including internal retries. Omitted limits impose no static cap. A valid HTTP 429 `Retry-After` extends the shared cooldown even after a final attempt. HTTPX has unlimited active connections; its 20 idle keepalive connections are not an active-work limit. Antigravity limits cover all its interfaces and count process starts; Agent has no HTTP credentials or multi-account fallback. See the [provider rate reference](provider-rate-limits.md) for the 40 unique provider names across 42 registrations (33 Web, 8 Academic and 1 OA) and explicit example policies; these examples are not runtime defaults or live verification.

`[retry].request_timeout_seconds` bounds credential selection waiting across rate and capacity checks. Rechecks consume the same budget. The scheduler and first send share the selected candidate's remaining wait budget. Existing per-attempt HTTP timeouts and Retry-After handling remain in effect; no new whole-operation deadline is added.

**Breaking configuration change.** Enabled OpenAlex requires `api_key_env` naming a nonempty credential in the daemon environment (for example, `OPENALEX_API_KEY`). Supply the variable and restart, or disable OpenAlex. The gateway uses Bearer authentication with no anonymous fallback. `contact_email_env` is optional and cannot replace the key. This policy is stricter than the upstream basic anonymous mode.

Under `[input_limits]`, the defaults are `llm_request_body_bytes = 131072` for the complete serialized LLM JSON request and `agent_prompt_bytes = 98304` for the single serialized Agent prompt argument. Both count UTF-8 bytes independently of model tokenization. Oversized variable text retains roughly 80% of its kept bytes from the head and 20% from the tail. The gateway preserves instructions, template framing and protected user focus. If protected content and framing cannot fit, `input_budget_unfit` ends preparation before a call. A known OS single-argument limit or embedded NUL can also reject a fitted Agent prompt during preflight. The OS still enforces aggregate argv/environment limits at spawn and an `E2BIG` rejection maps to `argument_limit`.

### LLM endpoint configuration

For each custom LLM, set `type = "llm"` under `[providers.<name>]`. Set both `protocol` and `api_endpoint` on each alias. Each credential's `api_key_env` names the daemon environment variable containing its key. The gateway appends the fixed path to the credential's `api_url`. Use a base URL without the endpoint suffix.

| `protocol` / `api_endpoint` | Example base URL | Fixed path | Request headers |
|---|---|---|---|
| `openai` / `chat_completions` | `https://api.openai.com` | `/v1/chat/completions` | Bearer authorization |
| `openai` / `responses` | `https://api.openai.com` | `/v1/responses` | Bearer authorization |
| `anthropic` / `messages` | `https://api.anthropic.com` | `/v1/messages` | `x-api-key`, `anthropic-version: 2023-06-01` |
| `gemini` / `interactions` | `https://generativelanguage.googleapis.com` | `/v1beta/interactions` | `x-goog-api-key`, `Api-Revision: 2026-05-20` |

For Responses, Messages and Interactions, each Search, public Fetch or stage-specific Fetch invocation may supply native generation options and provider-hosted search tools in its own `extra_body`. The gateway adds no tools automatically. Messages requires an explicit positive integer `max_tokens` on every invocation. See the three commented [configuration examples](../config.example.toml).

These endpoints accept synchronous, single-turn calls and return terminal text to Search and Fetch. The gateway supplies the model and input fields, including the system instructions. Streaming, background jobs, cross-call state and client tool loops are unsupported. Responses and Interactions always send `store = false`.

### Fetch LLM pools and Search invocations

**v4.0.0 introduces a breaking configuration change.** Fetch
uses ordered `fetch_llm.providers` and `fetch_llm.<stage>.providers` arrays, for
`judge`, `safety`, `content_clean` and `focus_summary`. Each entry refers to a custom LLM in `providers` and shares its ordered credential pool.
Every Fetch invocation requires a `provider` alias and a nonempty
`model`. Optional `extra_body` defaults to `{}`. Fetch entries are complete
and never inherit or merge. Referenced aliases and credentials must pass existing
configuration validation, including environment references; the boundary for
unreferenced aliases is unchanged.

Each Fetch stage must have a nonempty effective candidate set from its own pool
and the public pool; either individual pool may be omitted or empty. A ready
stage candidate takes priority over a ready unshadowed public candidate. A ready
public candidate can run while all stage candidates are temporarily limited.
Only when all remaining candidates are temporarily unavailable does selection
wait for availability. Every pool independently supports `provider_strategy`
`round_robin` (default, rotating starting position) or `fill_first` (scan from the
first entry each time), skipping unavailable candidates. The public cursor is
shared across all four stages; stage cursors and strategies are independent.

Fetch identity is the exact case-sensitive `(provider, model)` pair; `extra_body`
does not distinguish identities. Duplicate identities within one pool are
configuration errors. A stage identity permanently shadows the same public
identity for that stage call, even if blocked, failed or timed out. Different
models under one alias remain distinct candidates sharing the same physical
credential pool and rate/capacity gates with other stages and Search.

A stage call has only one active invocation. Existing HTTP/protocol retries and
credential fallback complete before invocation fallback. Terminal dependency
execution failures and expected stage-output validation failures can advance to
another candidate using the same original input. Independent calls remain
concurrent. A valid Judge/Safety `ok=false` ends LLM selection as a business result.
Local input/configuration/preflight errors, unexpected exceptions and cancellation
propagate directly. Exhaustion and cancellation preserve existing URL states,
error codes and error boundaries, without rerunning completed stages, bypassing
Safety or returning full content after a failed Focus Summary. There is no new
global cap, overall deadline or persistent health history. Shared HTTP cooldowns still apply.

Search uses its own defaults and ignores Fetch selection strategies. Changing a
Search model or its native options has no effect on Fetch, even under the same alias.

The presence of `global_default_llm`, including an empty table or programmatic
`None`, is rejected. Direct `provider`, `model` and `extra_body` fields on public
or stage Fetch tables are also rejected by presence, including empty values and
mixed old/new configurations. Startup/Doctor diagnostics identify the
configuration path without exposing credentials or full extra-body values;
configuration files are never rewritten automatically. Follow the
[canonical migration guide](../README.md#fetch-llm-configuration-migration) for
two complete alternatives: add a real lower-priority public fallback, or
preserve all four old resolved stage invocations without any public pool.

### Agent search contract

Select Antigravity with `"antigravity":[{"interface":"web"}]` inside
the `providers` map. Under `[providers.antigravity]`, `command`,
`max_concurrency`, `timeout_seconds` and `pass_env` follow the documented types,
defaults and bounds in the README.
Proxy variables, like other extra environment variables, must exist in the daemon's
environment and be explicitly named in `pass_env`; the gateway does not assign their
values or load shell startup files. Configure the uppercase and/or lowercase
`HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, and `NO_PROXY` names required by the Harness
in this allowlist. If the launcher stores proxy addresses under different names,
map them to the standard names only in the daemon launch environment; keep addresses
and credentials out of TOML. Restart the daemon after changing its environment or
configuration.

An entry first uses its own `model`, then the interface default if omitted. Without
either, the gateway omits the Harness model argument to use its saved default.
Agent calls can produce Web results, papers or Fetch content according to the enabled interface. An Agent-only Search configuration still
requires valid configuration for all four Fetch LLM stages.
Agent execution is a fresh noninteractive process per invocation, without gateway retries. The
configured single-process deadline and output limits apply. `timeout_seconds` defaults
to 300 and accepts representable finite positive numbers without a Gateway-imposed
upper bound. Each agy invocation still receives that timeout and has Python protection
at the configured timeout plus 5 seconds, starting after quota acquisition. Quota
waiting, repeated calls, and paper OA enrichment can make total workflow time
longer than one process budget; there is no fixed Gateway deadline for the whole
Agent workflow.

Both business CLI commands (`search` and `fetch`) wait for the daemon response without a default
deadline. Version 2.0 removed the 600-second default for non-Agent CLI requests.
Automation that relied on that limit must set a deadline in its caller or job runner.
Interrupting or disconnecting the CLI ends the client wait. The daemon can continue
the request and write results.
`stop` also waits without a default response deadline: if the daemon accepts the
connection but does not acknowledge shutdown, it waits until the connection closes
or the operator interrupts it.
Internal callers' explicit numeric socket timeouts remain honored. Agent process
deadlines and Provider HTTP timeouts remain in effect. External agy duration parsing
may reject extreme values; accepting a configuration does not guarantee that agy
supports every representable duration. Process-group cleanup retains its
OS-blocked-spawn and escaped-descendant limitations.

The gateway does not promise tool execution or source access based solely on terminal
success. These additions do not turn Python imports or the socket protocol into a
stable SDK.

### Deferred URL body processing

Search performs no cheap check, Judge, Clean, Safety or Focus stage. Where supported, returned bodies are retained as candidates. By default Tavily Search omits `include_raw_content` and Exa Search omits `contents.text`. Exa summaries retain the first highlight, then summary/title fallback; Firecrawl uses description metadata.

URL records hold exactly URL, raw content, content, abstract and status. The six statuses are `need_fetch`, `need_judge`, `need_clean`, `need_safety`, `ready` and `unavailable`. Metadata-only Search admission starts at `need_fetch`; natural body candidates start at `need_judge`.

CLI and MCP `fetch` accept a valid HTTP(S) URL without prior Search. For example, `asg fetch https://www.iana.org/help/example-domains` works from an empty store. Each unknown URL adds an in-memory record at `need_fetch` with an empty abstract. If Search later finds the same normalized URL, its first valid abstract fills that field and preserves the Fetch state and body. Fetch may consume provider and LLM quota. Under the per-URL lock, Fetch rereads state, judges cached candidates, fetches a replacement if needed, cleans raw text when required and runs Safety on the final body.

Fetch validates the map against every enabled candidate before cache lookup. It has no provider selector or refresh guarantee. The cache stays keyed by normalized URL. A cached candidate, ready body or unavailable record can avoid all provider calls. Concurrent requests with the same normalized URL and normalized focus (trimmed, blank treated as absent) share one execution. Only the leader's options apply. Different focuses can reuse a body. Retries retain the same fields, and a different fallback provider uses its own settings.

Provider exhaustion without usable content or a Safety rejection can return a successful unavailable response. An `unavailable` record has no TTL. When a body is needed and no enabled provider supports the URL, Fetch returns `no_url_fetch_providers`. If every provider pipeline fails during execution, it returns `all_providers_failed`. Execution failures leave the last completed state available for retry. A plain Fetch reuses a `ready` body and its Safety result. The optional focus produces a request-specific summary. Restarting clears all URL state, and the same URL can be fetched directly again.

Use Fetch only with trusted callers. Target reachability depends on the deployment and configured provider. Content Safety runs after retrieval and provides no network-layer SSRF protection.

### Web result URL identity

At the shared Web provider entry point, before normal URL normalization and
admission, the gateway unwraps absolute HTTP(S) links with hostname exactly
`google.com` or `www.google.com`, path exactly `/goto`, and exactly one `url` query
parameter containing a valid HTTP(S) destination. That value is decoded once, and
the target becomes the identity used for deduplication, cached-body merging, and
subsequent `fetch`. Well-formed wrappers carrying opaque URL-safe `CAES...`
tokens remain unchanged, so their search results retain the wrapper URL identity.
Their underlying destination is not resolved or deduplicated with direct links.
Other recognized wrappers with an invalid destination are discarded as individual
candidates; unknown URL shapes outside this rule pass through existing URL rules.
There is no network redirect following, recursive decoding, or migration of old
admitted links. The rule applies to every Web provider, independently of its
adapter, and does not rewrite LLM, Agent, or academic URLs.

## Diagnostic interfaces

After configuration, run `agent-search-gateway doctor` before starting the Gateway. Run `agent-search-gateway start` in its own foreground terminal, then run `agent-search-gateway status` from another terminal while the Gateway runs. The `asg` alias uses the same entry point, including `asg status`, with the same exit and output contracts.

### Configuration doctor

`doctor` validates TOML, resolved configuration and required environment variables, then checks the socket parent, results and log directories for writability or creatability. It uses temporary filesystem probes with cleanup, so it is not strictly filesystem-read-only. Directory checks still run when configuration fails. Each enabled or referenced HTTP credential member is diagnosed separately by provider name, enabled interfaces and array index; a successful member cannot hide another member's configuration or health failure.

It makes no network requests when `open_websearch` is absent or both Search and Fetch are disabled. With valid configuration and either capability enabled, it sends one credential-free `GET /health` per configured open-webSearch member endpoint; one failed probe gives exit code 1. Invalid configuration skips these dependency requests. A healthy response confirms open-webSearch daemon liveness only. Search engine and browser readiness, cloud API key validity, permissions, quotas and service availability, and Agent executable availability and login remain unverified. These health checks do not perform paid Search or Fetch or measure balances. Some Web provider option values, including their types, are validated when the runtime is built.

`doctor` does not inspect the Gateway socket. A stale or invalid Gateway socket entry alone does not fail doctor when its parent directory is valid; startup may still reject that entry. Conversely, invalid configuration still fails doctor even with a live Gateway listener. An unhealthy open-webSearch dependency can fail `doctor` while `status` succeeds.

Normal doctor reports go to stdout. Any `[fail]` check gives exit code 1; a report with only `[ok]` and `[info]` checks gives exit code 0. An unexpected internal exception produces `[fail] doctor internal error` on stderr and exit code 1.

### Gateway status

`asg status` and `agent-search-gateway status` take no arguments. Each checks the normal runtime path, `~/.cache/agent-search-gateway-cli/daemon.sock`, once. On connection it sends one `{"type":"status"}` control frame followed by a newline and reads the reply on that connection. It sends no business frame and makes no upstream calls. The separate daemon startup probe writes no bytes.

Status does not read configuration or credentials, initialize providers or contact open-webSearch. It creates no directories, repairs nothing and never starts or stops a process. The list reflects the configuration loaded at startup. Editing, deleting or breaking the TOML file leaves it unchanged until the daemon restarts. Cooldowns, busy providers and incompatible search inputs do not remove enabled interfaces.

The two-second limit for connection establishment is followed by a separate shared two-second budget for writing, draining and reading. Neither limit is an end-to-end deadline. There is no retry. An accepting listener gives a point-in-time liveness signal. Another process can accept the connection. Even a valid list cannot establish Gateway identity, provider health, business readiness, remaining quota, model availability or future availability.

| State | Meaning | First stdout line | Exit code |
|---|---|---|---:|
| `LIVE` | The Unix socket accepts a connection | `[ok] daemon running` | 0 |
| `MISSING` | The socket path is absent or disappears before connection | `[info] daemon not running` | 1 |
| `REFUSED` | The socket refuses the connection | `[fail] daemon socket is stale or refusing connections: <path>` | 1 |
| `NOT_SOCKET` | The path is a regular file, directory, symlink or other non-socket entry | `[fail] daemon socket path is not a Unix socket: <path>` | 1 |
| `TIMEOUT` | Connection establishment times out | `[fail] daemon socket did not respond in time: <path>` | 1 |
| `OS_ERROR` | Inspection or connection raises another OS error | `[fail] unable to inspect daemon socket: <reason>` | 1 |

This example shows a running daemon with two public providers.

```text
[ok] daemon running
Enabled providers:
  dblp  academic
  decodo  web, fetch
```

Only enabled public names appear, once each, in declaration order. Internal-only stages, OA resolver interfaces, credentials, endpoints, models and private options stay out of the list. Labels appear in the order `web`, `academic`, `fetch`. The first two select Search interfaces. The `fetch` label means Fetch is enabled for that name. You cannot choose a Fetch provider. Names with characters outside `[A-Za-z0-9_.-]` appear as quoted JSON strings. Choose non-sensitive aliases because callers in the same trust domain can see them.

- A valid empty list adds `Enabled providers: (none)` after the running line.
- A missing socket produces only `[info] daemon not running`.
- An older peer, invalid reply, exchange timeout or confirmed shutdown after connection adds `[info] provider list unavailable` after the running line. The CLI still exits 0. The enabled interfaces are unknown.

For a valid invocation, only `LIVE` exits 0. Every other classified state exits 1. The informational `[info]` prefix for `MISSING` still exits 1. All classified outcomes write to stdout and leave stderr empty. Unexpected internal exceptions produce only `[fail] status internal error` followed by a newline to stderr and exit code 1, without a normal status line or traceback. Cancellation and interruption propagate. Ordinary argparse usage errors for invalid syntax retain exit code 2.

Update scripts that match the entire output to handle multiple lines. For liveness, use exit codes instead of parsing human-readable wording. A timeout or inspection error does not prove that the Gateway has stopped, and refusal does not prove that a socket entry can safely be removed. `stop` with an absent Gateway still exits 0.

Diagnostic normalization folds whitespace and truncates the OS reason to 300 characters and the message body to 1000 characters; an empty reason uses `OS error`. It does not perform general secret-pattern redaction.

### Diagnostic migration

`doctor` no longer emits a Gateway socket status line. Run `agent-search-gateway status` separately wherever a script or operator previously relied on that line. This is an intentional compatibility-sensitive change to the documented doctor output: doctor reports configuration and dependency readiness, while status supplies the independent Gateway liveness exit code.

`doctor` and `status` messages and DEBUG events are intended for operators, but their exact wording, event set, ordering, and metadata fields may evolve. Automation should prefer result files and documented command outcomes over parsing diagnostic text.

### DEBUG tracing

DEBUG diagnostics cover Web search/Fetch, academic/OA, HTTP, LLM, and Agent operations.
HTTP attempts, received responses, scheduled retries, and terminal HTTP failures are
distinct events. Actual HTTP status is separate from an upstream status carried inside
the response; byte counts describe content actually read. LLM protocol retries and
stage events are separate from the owning pipeline's provider terminal outcome.
Search, Fetch and OA owners record one terminal outcome per invocation.
The daemon records the whole workflow outcome. An individual provider failure
need not fail a partially successful workflow. Unpaywall 404 remains a completed
lookup with no match.

HTTP credential operations, capacity and rate gates use the logical provider name,
a namespace (web, academic, oa, or llm), and a zero-based `credential_index`.
Selection, fallback, exhaustion, waiting and cancellation events omit the index when
no member is known. These fields do not expose authentication values, and are not
part of public result rows. Agent alias gates have no HTTP credential index.
`url_state_committed` records only completed, atomic URL-state changes, never an
uncommitted transition or the page body.

Success diagnostics retain metadata and counts. Failure diagnostics add allowlisted
upstream code/status/type and short messages when safely extractable. Adapter and
Web staging candidate counts have separate phases, grouped rejection reasons,
and processed/unprocessed counts when processing stops early. Agent diagnostics
include classifications, exit status, and output byte counts after cleanup.

Upstream error metadata is redacted and sanitized. Code/status/type fields are limited to 128 characters and messages to 512. Logged URLs omit userinfo, query and fragment. Every formatted log record includes UTC wall-clock `time` with millisecond precision and a trailing `Z`. `elapsed_ms` describes elapsed duration.

Ordinary mode emits no body previews. With opt-in `start --debug`, each actual HTTP send and each attempted Agent spawn produces one `upstream_body_preview` event. It pairs the prepared request with the HTTP response body or captured Agent stdout. An absent response has a null preview. Preflight failures and rate waits that never reach send or spawn produce no preview. For each side, both the redacted preview text and its final JSON-escaped field value fit within 8192 UTF-8 bytes, including any omission marker. `request_input_truncated` records shortening of the outbound input. `request_preview_truncated` and `response_preview_truncated` record output clipping, incomplete capture, or omission caused by the preview inspection budget. A complete body that cannot be decoded or safely scrubbed instead has a null preview with its actual byte count; safety omission alone does not set a truncation flag. When the body is absent, the preview is null, the byte count is zero, and the flag is false. Events exclude header contents, raw stderr, environment values, full argv, credential values and discarded input middles.

For Apify Search and Fetch, the DEBUG preview event carries null request and response previews. This keeps fetched Markdown and arbitrary nested Actor data out of the log, including malformed responses. The gateway still records HTTP status, allowlisted error fields and Search candidate counts when available.

Preview preparation inspects at most 262144 UTF-8 bytes in each raw body or individual text being redacted, including original text used by input-truncation previews. When this work limit is exceeded, the affected preview is null and its `request_preview_truncated` or `response_preview_truncated` flag is true. The event retains the actual byte counts, and request processing continues with its normal result.

DEBUG output can contain private text and URL paths. Review it before sharing. The opt-in `debug.log` rotates at 5 MiB with 3 backups. Business-command stdout and public result and error schemas retain their documented contracts.

## Internal interfaces

The following implementation details may change without deprecation unless explicitly documented otherwise.

- imports from `agent_search_gateway` Python modules other than `__version__`;
- provider adapter classes and registries;
- orchestrator, scheduler, store, parser, and model internals;
- the local Unix-domain socket wire protocol;
- in-memory admission, body, and unavailable-state representation;
- test helpers and design-document code samples.

Consumers can automate the gateway through its CLI or the documented MCP tools.

## Versioning

Tagged releases follow Semantic Versioning for the supported public interfaces.

- Patch releases contain backward-compatible fixes.
- Minor releases add backward-compatible functionality.
- Breaking changes require a major release and must be called out in its release notes.

Security fixes may remove unsafe behavior without a full deprecation cycle.

See [CHANGELOG.md](../CHANGELOG.md) for changes and [RELEASING.md](../RELEASING.md) for the release process.
