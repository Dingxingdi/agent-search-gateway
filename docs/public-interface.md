# Public interface and compatibility policy

`agent-search-gateway` is in alpha. During 0.x development, a [minor version](#versioning) can change a documented interface. Check the release notes before upgrading.

## Supported user-facing interfaces

This policy covers the current checkout, including [unreleased changes](../CHANGELOG.md#unreleased) since v0.29.0. Use the policy and template matching `asg --version` for a published package. [Migrate the configuration and Status consumers](../README.md#provider-configuration-migration) before switching to the new instance format.

Named provider instances first appeared in v0.28.0. The [original v0.28.0 policy](https://github.com/Dingxingdi/agent-search-gateway/blob/19d01878b82f01f9b7b0af30f4222c50a4719970/docs/public-interface.md) covers Native endpoint arrays and provider-level LLM protocols. These links use the [historical mapping](designs/architectures/20261227-release-history-migration.md#11-版本对照和清理边界) and open the original source policies under their old numbers. See the [v0.27.0 policy](https://github.com/Dingxingdi/agent-search-gateway/blob/c2816c43c52850c43a48d93569d34ab3aa38071c/docs/public-interface.md), [v0.26.0 policy](https://github.com/Dingxingdi/agent-search-gateway/blob/d71f1c2e8f1e04312fce4a738e4a85db07aaeac5/docs/public-interface.md), [v0.25.0 policy](https://github.com/Dingxingdi/agent-search-gateway/blob/0382b698d5811ade61bd57ef7bd5fe571abb638c/docs/public-interface.md), [v0.24.0 policy](https://github.com/Dingxingdi/agent-search-gateway/blob/485c8664699a3ed80475c63848c950d56a3c4c7a/docs/public-interface.md), or [v0.22.0 policy](https://github.com/Dingxingdi/agent-search-gateway/blob/877ccce425d7f61ee2383a4d27b8e2d221415680/docs/public-interface.md).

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

Both executables provide `search [--keywords TERM ...] [--question TEXT] [--providers JSON] [--include-others]` and `fetch URL [FOCUS] [--options JSON]`. The management commands remain `start` (optionally `--debug`), `stop`, `doctor [--verbose]` and `status`. Fetch accepts focus before or after the options argument. The CLI prints only the absolute result path for successful Search and the final text for successful Fetch.

| Search field | Meaning |
|---|---|
| `keywords` | A nonempty list of nonblank strings. Trim each and join with one space to form one expression. alphaXiv discovery also receives the trimmed list in order. Preserve inner whitespace, case, operator text and literal quotes. Use `--keywords=-literal` for a leading dash. |
| `question` | A nonblank string. The gateway now preserves leading and trailing whitespace in the original question. Before migration it trimmed this field. Supply keywords, a question or both. |
| `providers` | Map exact provider names to nonempty arrays of entries. Omit this field to run every eligible enabled Search instance once. An explicit empty map is invalid. |
| `include_others` | Defaults to false with an explicit map. Set true to include eligible instances of unlisted providers only. |

Use **provider + instance** for selection. A Native `endpoint` names an upstream operation. Its `interface` determines the Gateway workflow. The adapter defines the URL. MCP-only operations use the upstream tool name. Operations supporting both REST and MCP retain the REST key and the credential selects the transport. The public MCP tools remain `search`, `fetch` and `status`.

Run `asg status` to find the exact, case-sensitive provider and instance names. Provider names cannot contain a colon. Each entry accepts only optional `instance` and `extra_body` fields. Use an enabled `web` or `academic` instance. Unknown or disabled targets, Fetch-only instances, internal roles and invalid overrides fail the entire request before scheduling. Validation covers even calls that lack inputs.

The gateway follows provider declaration order and then request array order. JSON key order has no effect. An entry without `instance` expands to all enabled search instances of its provider, Web before Academic and in instance array order within each interface. Each gets an independent copy of its defaults. With both template Valyu searches enabled, `{"valyu":[{},{"instance":"web"}]}` requests Web, Academic and Web, with three potential charges. A single explicit `web` entry excludes Academic even with `include_others`. Incompatible inputs skip the affected calls. arXiv requires keywords, LLMs and Agents require the question, and Parallel can use a distinct question as its objective unless already supplied. There is no translation or rewriting.

Enabled Linkup `search` requires `extra_body.depth` (for example `"standard"`). Enabled alphaXiv `discover_papers` requires `extra_body.difficulty`. Each enabled LLM instance needs a nonblank `model` and accepts protocol-specific `extra_body`. Antigravity accepts an optional configured model and no native options. Search and Fetch reject `interface`, `model`, `protocol` and `endpoint` as request or selector fields. Add a separate instance and restart to offer another model.

**Breaking migration in v0.22.0.** The previous family-specific CLI and MCP operations, old Fetch names, `query`, `prompt`, `scope`, flat Search `provider` and `model`, Search `options` and the `search_llm` and `search_agent` tables are rejected. See [all replacements and deployment steps](../README.md#unified-search-migration).

Search waits for every scheduled invocation. One successful batch, even an empty one, suffices. Search publishes one `search-<request_id>.jsonl` file. An empty success is a zero-byte file. Every row has a `type`. Native and generated Web calls produce `web` rows containing only `type`, `url` and `abstract`. A generated record does not establish that retrieval occurred. Native and generated academic results supply `paper` rows, aggregated together after discovery and emitted last. Suppress a Web row only for a duplicate normalized Web URL or an exact normalized paper landing URL match. Keep admitted body candidates for Fetch, including those from suppressed rows. See [exact row examples](../README.md#fetch-and-results).

Gateway errors include `empty_query` for missing search inputs, `bad_request` for invalid supplied fields or selections, `no_search_providers` for no runnable calls and `all_providers_failed` for complete execution failure. No file is published for those failures. Fetch can report `invalid_url`, `no_url_fetch_providers`, `all_providers_failed` or `llm_stage_failed`. CLI usage errors and MCP schema errors may be rejected earlier.

### Unified provider migration example

Use this complete configuration with the [migration steps](../README.md#provider-configuration-migration). Set `KEY_A`, `KEY_B` and `KEY_C` in the daemon environment and replace `example-model` everywhere with an available model. The example assumes `KEY_A` and `KEY_B` contain the same value and `KEY_C` contains a different one. This gives two HTTP quotas. Antigravity requires an installed, authenticated `agy` and uses a separate process limit.

```toml
[providers.deepseek]
credential_strategy = "round_robin"
[[providers.deepseek.instances]]
interface = "web"
endpoint = "search"
name = "web"
enabled = true

[[providers.deepseek.instances]]
name = "fetch"
interface = "fetch"
endpoint = "fetch"
enabled = true

[[providers.deepseek.credentials]]
api_url = "https://api.deepseek.com"
api_key_env = "KEY_A"
max_concurrency = 1
rate_limits = [{ requests = 10, period_seconds = 60 }]
min_interval_seconds = 0.5

[providers.deepseek_llm]
type = "llm"

[[providers.deepseek_llm.credentials]]
api_url = "https://api.deepseek.com"
api_key_env = "KEY_B"
max_concurrency = 1
rate_limits = [{ requests = 10, period_seconds = 60 }]
min_interval_seconds = 0.5

[[providers.deepseek_llm.instances]]
name = "web"
protocol = "openai"
endpoint = "chat_completions"
interface = "web"
enabled = true
model = "example-model"

[[providers.deepseek_llm.instances]]
name = "academic"
protocol = "openai"
endpoint = "chat_completions"
interface = "academic"
enabled = true
model = "example-model"

[[providers.deepseek_llm.instances]]
name = "fetch"
protocol = "openai"
endpoint = "chat_completions"
interface = "fetch"
enabled = true
model = "example-model"

[[providers.deepseek_llm.instances]]
name = "processing"
protocol = "openai"
endpoint = "chat_completions"
interface = "processing"
enabled = true
model = "example-model"

[providers.valyu]
credential_strategy = "fill_first"

[[providers.valyu.credentials]]
api_url = "https://api.valyu.ai"
api_key_env = "KEY_C"

[[providers.valyu.instances]]
endpoint = "search"
name = "web"
interface = "web"
enabled = true
extra_body.max_num_results = 5

[[providers.valyu.instances]]
endpoint = "search"
name = "academic"
interface = "academic"
enabled = true
extra_body.max_num_results = 10

[[providers.valyu.instances]]
name = "contents"
interface = "fetch"
endpoint = "contents"
enabled = true
extra_body.extract_effort = "normal"

[providers.antigravity]
credential_strategy = "round_robin"

[[providers.antigravity.credentials]]
command = "agy"
timeout_seconds = 300
pass_env = []
max_concurrency = 1

[[providers.antigravity.instances]]
name = "web"
interface = "web"
enabled = true

[[providers.antigravity.instances]]
name = "academic"
interface = "academic"
enabled = true

[[providers.antigravity.instances]]
name = "fetch"
interface = "fetch"
enabled = true

[fetch]
order = [
  { provider = "valyu" }, { provider = "deepseek" },
  { provider = "deepseek_llm" }, { provider = "antigravity" },
]

[fetch_llm]
provider_strategy = "round_robin"

[[fetch_llm.providers]]
provider = "deepseek_llm"
instance = "processing"
```

The built-in DeepSeek and custom LLM share one quota across their HTTP attempts, including the model used by `fetch_llm`. Changing a key requires restarting the daemon. Valyu uses one credential list for all three enabled instances with separate request defaults. The Fetch list orders body providers. The `fetch_llm` entry supplies an explicit call for each post-processing stage.

Pass the following object to MCP `search`. On the CLI, pass the value of `providers` to `--providers` and add `--include-others`. Supply the same keywords and question.

```json
{
  "keywords": ["retrieval", "evaluation"],
  "question": "最近有哪些检索评测方法？",
  "providers": {
    "valyu":[{"instance":"academic"}],
    "deepseek_llm": [{}]
  },
  "include_others": true
}
```

With both inputs the six planned calls are DeepSeek Web, DeepSeek LLM Web and Academic, Valyu Academic, then Antigravity Web and Academic. Explicitly selecting Valyu Academic excludes Valyu Web. Omitting `instance` can incur additional charges. Count retries, credential fallback and optional OA lookups separately.

### Named instance example

These MCP inputs use the [five-provider example](../README.md#named-instance-example), independently of the installation template. Search uses the original question for Tavily, OpenAI and Antigravity, and joins the keywords for Valyu.

```json
{
  "keywords": ["retrieval", "evaluation"],
  "question": "有哪些公开的检索评测方法？",
  "providers": {
    "tavily": [{"instance": "deep", "extra_body": {"max_results": 5}}],
    "valyu": [{"instance": "papers"}]
  },
  "include_others": true
}
```

Fetch applies a shared format to both Tavily extractors, then overrides it for `advanced`. A cached answer can avoid all three sources.

```json
{
  "url": "https://example.org/article",
  "options": {
    "tavily": {
      "extra_body": {"format": "markdown"},
      "instances": {
        "advanced": {"extra_body": {"format": "text"}}
      }
    }
  }
}
```

Call `status` with `{}`. This snapshot shows nine public instances. The tenth, `processor`, stays private.

```json
{
  "running": true,
  "providers": {
    "tavily": {
      "type": "native",
      "instances": {
        "fast": {"endpoint": "search", "interface": "web"},
        "deep": {"endpoint": "search", "interface": "web"},
        "basic": {"endpoint": "extract", "interface": "fetch"},
        "advanced": {"endpoint": "extract", "interface": "fetch"}
      }
    },
    "valyu": {
      "type": "native",
      "instances": {
        "general": {"endpoint": "search", "interface": "web"},
        "papers": {"endpoint": "search", "interface": "academic"}
      }
    },
    "jina": {
      "type": "native",
      "instances": {"reader": {"endpoint": "reader", "interface": "fetch"}}
    },
    "openai_main": {
      "type": "llm",
      "instances": {
        "papers": {
          "interface": "academic",
          "protocol": "openai",
          "endpoint": "chat_completions",
          "model": "local_model"
        }
      }
    },
    "antigravity": {
      "type": "agent",
      "instances": {"general": {"interface": "web"}}
    }
  }
}
```

### MCP server

The optional `agent-search-gateway-mcp` executable uses STDIO by default (`--transport stdio`). Its stdout carries only protocol messages, and diagnostics go to stderr. With `--transport streamable-http`, connect to `http://127.0.0.1:8765/mcp` by default. Only HTTP accepts `--host` and `--port` (1–65535). Both transports expose the same three tools. Help and tool discovery work offline. Search and Fetch require a separately started daemon. After upgrading from a two-tool server, restart the MCP server and refresh the client's tool list once. Later daemon restarts need no rediscovery. Call `status` again in the same session for the new provider list. There is no polling or automatic preflight.

| Tool and arguments | Operation |
|---|---|
| `search(keywords?, question?, providers?, include_others?)` | Return typed `web` and `paper` results for the supplied inputs. |
| `fetch(url, focus?, options?)` | Fetch an HTTP(S) URL directly, with an optional focus. |
| `status()` | Return JSON text with `running` and a `providers` map. Each provider has a `type` and an `instances` object keyed by exact name. |

For `status`, omit arguments or pass `{}`. A successful observation returns one `TextContent` with `isError=false`. Each enabled [public instance](#named-instance-example) shows its `interface`. Native instances add `endpoint`, LLM instances add `protocol`, `endpoint` and `model`, and Agent instances add `model` only when configured. Callers cannot select a Fetch provider. Use non-sensitive names and model identifiers.

A running daemon with no public interfaces returns `{"running":true,"providers":{}}`. A missing socket is a successful offline observation, `{"running":false,"providers":{}}`. Other connection failures and unavailable inventories return a safe tool error with `isError=true`. Confirmed shutdown reports `daemon_shutting_down`. See [complete tool inputs](../README.md#mcp-request-examples).

Arguments are strictly typed named JSON fields. The question marks denote optional fields. Omit absent Search arguments. Explicit nulls are invalid, including inside invocation wrappers. Fetch requires a nonblank URL. A null or blank focus counts as absent and other focus text is trimmed. Fetch `options` is an optional object keyed by exact provider aliases. Null options are invalid. Omitting options preserves configured defaults.

This Search example requests four calls if the named sources are enabled. The two model entries share one LLM connection.

```json
{
  "keywords": ["GRPO", "DAPO"],
  "question": "Compare the published evidence on GRPO and DAPO",
  "providers": {
    "tavily":[{"instance":"search", "extra_body": {"max_results": 8}}],
    "arxiv":[{"instance":"query"}],
    "main": [{"instance": "small"}, {"instance": "large"}]
  },
  "include_others": false
}
```

A successful call returns one `TextContent` with `isError` false. Each search returns the complete JSONL text, preserving row order, whitespace, and final newlines. An empty search returns the empty string. Fetch returns the daemon's literal text, including the successful unavailable message `URL unavailable: it may have failed content validation or been flagged as unsafe.` Fetch text is never interpreted as a filename.

Unknown tools and schema violations (including extra fields and wrong types) produce a JSON-RPC `INVALID_PARAMS` error. Business failures return one `TextContent` with `isError` true, safe guidance, and the existing gateway error code when applicable. For client configuration, lifecycle and the HTTP trust boundary, see [MCP client setup](../README.md#mcp-client-setup).

### Provider options

**Breaking request change in v0.23.0.** Optional Web, academic and OA fields absent from configuration and the call are omitted upstream. Review [how to restore v0.22.0 requests](../README.md#migrating-provider-request-options) and [supplier defaults and costs](provider-rate-limits.md#native-request-options-and-costs). Upgrades preserve explicit values and never rewrite the installed file.

**Breaking TOML change in v0.21.0.** Use the documentation and sample for your installed version. Migrate the [11 removed settings](../README.md#provider-options-migration) in Parallel, Firecrawl, open-webSearch and arXiv by hand, including disabled providers. Use matching versions of the CLI, daemon, MCP server and sample. Run `asg doctor` after editing and restart the daemon and MCP server.

Use an entry’s `extra_body` for native Search fields. Fetch accepts a single CLI `--options` JSON object or MCP `options` object. See the [runnable examples](../README.md#provider-options).

| Command | Configuration location | Request target |
|---|---|---|
| `search` | `extra_body` on a native endpoint row or LLM instance | One entry per selection, with optional expansion |
| `fetch` | `extra_body` on a native endpoint row or LLM instance | `options.<provider>.extra_body` then `options.<provider>.instances.<name>.extra_body` |
| OA lookup | `extra_body` on `[[providers.unpaywall.instances]]` (`endpoint = "doi"`) | Configuration only, on an eligible normalized DOI cache miss |
| Fetch LLM stages | `extra_body` on the referenced `processing` instance | Configuration only |

Provider-wide Fetch overrides apply to all enabled Fetch instances of that provider. Named overrides apply last. Every layer is validated before cache lookup. Neither changes selection or priority. An Agent entry accepts no `extra_body`. Requests cannot change a model, executable, flags, credentials, endpoints, proxy, transport or rate settings.

Start each Web or academic Search entry and each eligible Fetch provider with an independent copy of the configured operation, then apply its request fields. OA uses configuration only. Merge objects recursively, replace whole arrays and scalars (including valid `false` and `0`), preserve omitted fields and treat a supported nested JSON `null` literally. There is no deletion syntax. Authentication, routing, gateway controls, original inputs, required projections and output controls remain protected. Conflicts, including attempts to replace a protected field's enclosing object with a scalar, fail locally. Options cannot expand environment variables or read files.

Baidu Qianfan has separate `web_search` and `agentic_search` endpoints. Zhihu has `zhihu_search` and `global_search`. Put options directly on the matching row. Each selected instance can incur a separate charge. You.com uses one logical object for REST JSON and free MCP tool arguments, including on credential fallback. Fields must work with every eligible transport. Unsupported operations, unselected aliases and invalid options fail before dispatch. An upstream rejection can still leave successful results from other providers or lead to Fetch fallback.

Use nonblank string keys, finite JSON values and objects for each native field map. Reject repeated `--providers` or `--options`, duplicate keys in raw JSON and TOML, and TOML dates or times. MCP cannot recover duplicate keys already collapsed by the SDK. Count up to 32 nested objects and arrays starting at each native root (level 1). The encoded daemon request including options is limited to 1 MiB before the newline. HTTPX query transports accept supported non-null scalars. They check a limit of 65,536 characters in the constructed URL or 65,536 bytes of separately encoded query parameters, including static endpoint bindings where applicable. A static binding cannot be overridden. The serialized LLM body has its own byte budget after merging.

Keep secrets in the credential system. Option values reach the provider and can appear in shell history or process lists. The gateway suppresses body previews for private overrides. Results remain visible and independently enabled HTTPX INFO logs can expose query URLs.

### HTTP provider configuration

Declare each provider once. Give each operation or set of defaults its own `[[providers.<name>.instances]]` row. Every row needs a nonblank `name` and `interface`, even when disabled. Names are case-sensitive and unique within a provider across all interfaces and endpoints. Only TOML booleans are valid for `enabled`. Omitted `enabled` means `true`. Before restarting, set `enabled = false` on previously disabled instances, including old Agent rows already carrying a name and interface. See [provider configuration migration and rollback](../README.md#provider-configuration-migration).

Native rows require a registered `endpoint` with a supported interface (`web`, `academic`, `fetch` or internal `resolve`). They reject `protocol` and `model`. LLM rows require both `protocol` and `endpoint` for `web`, `academic`, `fetch` or internal `processing`. Agent rows support only `web`, `academic` and `fetch`. They accept an optional model and reject `protocol`, `endpoint` and `extra_body`. The array determines declaration order. Old endpoint arrays, provider-level `protocol` and `api_endpoint` are rejected.

**Breaking configuration change:** every enabled or referenced HTTP Web, academic, OA and LLM provider requires a nonempty ordered `credentials` array, declared with `[[providers.<name>.credentials]]`. Put existing endpoint fields, environment-variable authentication references and optional limits in each member. Endpoint names remain `api_url` or the provider's existing dedicated fields; TinyFish retains both `search_api_url` and `fetch_api_url`. Provider tables retain `use_proxy` and shared options. Each instance carries its own defaults. Configure Search defaults separately from Fetch invocations. Write provider fields before its first credentials table and use full paths for subsequent business subtables.

Old provider-level endpoint/authentication/limit fields and `default_max_concurrency`, including mixed old/new configurations, are rejected with migration errors. Move them manually into each member. To retain previous concurrency, explicitly set its former value on each applicable member; omission now means no capacity gate. Upgrades do not convert user configuration.

`credential_strategy` is `round_robin` by default, or `fill_first`. Round Robin advances stable array positions when selecting; Fill First selects the first currently available member on every call, so an unrestricted first member can handle every call. Existing HTTP and LLM protocol retries finish within the selected credential. Only terminal provider execution failure tries another untried member, for one pass through the pool. Empty results, OA no-match and accepted partial success complete successfully. A 429 with a valid `Retry-After` delays future sends across the corresponding quota.

An LLM or Antigravity can also supply Fetch content when its `fetch` instance is enabled. These calls are separate from `fetch_llm` post-processing. The gateway checks generated Markdown and runs Judge and Safety. It cannot verify that a model visited the requested URL. An explicit unavailable response permits fallback. A malformed response counts as an execution failure.

Each `fetch.order` object names a `provider` and optionally an enabled Fetch `instance`. A provider alone expands in declaration order and may reserve a position for a known disabled Fetch provider. Unknown, duplicate, overlapping and search-only references fail. Unlisted enabled instances follow in declaration order. URL checks precede reservation. A ready lower-priority candidate can run ahead of a limited one. Member retries and credential fallback finish before moving on. Rejection allows another source. Judge dependency failure stops processing.

For example, two independently configured Jina endpoints can omit all limits:

```toml
[providers.jina]
credential_strategy = "round_robin"

[[providers.jina.instances]]
name = "reader"
interface = "fetch"
endpoint = "reader"
enabled = true

[[providers.jina.credentials]]
api_url = "https://r.jina.ai"

[[providers.jina.credentials]]
api_url = "https://r.jina.ai"
```

Both anonymous entries share a quota, even when static limits are omitted. Recommended settings in the rate reference must be configured explicitly.

Even authentication-free endpoints require credential members. arXiv, anonymous Jina and open-webSearch need no invented key; official You.com free MCP forbids key configuration, while its REST endpoint requires it. Academic and OA key/email references belong to the member. Bright Data members may override the provider's common zone options.

arXiv, Semantic Scholar, OpenAlex, dblp, Crossref, CORE and Unpaywall can omit `api_url`. An explicit override requires an absolute HTTPS URL without userinfo.

Web, academic, OA resolver and LLM provider tables accept `use_proxy` as a strict boolean, defaulting to `true`. The default preserves HTTPX environment proxies and `NO_PROXY`. Setting it to `false` connects that provider directly while preserving TLS certificate and hostname verification and CA environment settings: `SSL_CERT_FILE` takes precedence over `SSL_CERT_DIR`. This field applies only to HTTP providers and does not affect external Agent subprocess networking or its `pass_env` rules. Edit the existing configuration and restart the daemon normally to apply changes; upgrades do not rewrite user configuration.

Firecrawl Search reserves `sources` for Web results and excludes `scrapeOptions`. Optional `extra_body` fields include `limit` (integer 1–100) and `highlights` (boolean). Scraping requires explicit Fetch. In `extra_body`, `formats` accepts a nonempty unique list of `markdown`/`rawHtml` and `parsers` accepts a unique list of `pdf`/`image`, including `[]`. Omission currently enables PDF parsing and image OCR upstream. An empty parser list disables both. Base64-only PDFs can trigger paid Fetch fallback. See [PDF billing and size thresholds](../README.md#firecrawl-search-and-explicit-fetch).

Parallel Search can add `objective` while the gateway supplies `search_queries`. Extract always requests full content. Search `mode` and each operation’s `advanced_settings.fetch_policy` are optional. Leaving mode to Parallel can cost more than explicitly selecting `turbo`. For open-webSearch, `extra_body.engines` and `limit` are independent. Select engines alone to let the daemon choose the shared budget.

arXiv keeps its compiler setting `query_fields` (nonempty ordered unique list of `ti`/`abs`, default `["ti", "abs"]`) on the provider. Set native fields under `extra_body`. The gateway omits unspecified fields, including `max_results` (integer 1–100), `sortBy` (`relevance`/`submittedDate`/`lastUpdatedDate`) and `sortOrder` (`ascending`/`descending`). Ordinary terms are AND-connected, fields within each term are OR-connected, and quoted phrases stay grouped. There is one logical query with existing retries, without LLM rewriting or a second retrieval pass. Literal inputs that cannot preserve their meaning in upstream syntax fail the arXiv provider with `PROTOCOL_ERROR` before HTTP; successful sibling providers remain usable. Long natural-language AND queries may reduce recall.

For [manual migration](../README.md#provider-configuration-migration), keep instance names and update the affected endpoint keys, request options and credential URLs. The changes apply to disabled rows too. Nimble uses `https://api.nimbleway.com` with `POST /v2/search` and `POST /v2/extract`.

Nimble (`nimble`), Context.dev (`context_dev`) and Valyu (`valyu`) each support independently enabled Web Search and Fetch. Web Search retains metadata only. To retrieve a body, call `fetch` explicitly. Select an enabled Search provider with `--providers`; configure Fetch enablement and `fetch.order` to select or prioritize Fetch providers. Leaving Nimble `search_depth` to the service can cost more than explicitly selecting `lite`.

Context.dev Search accepts queries of 1–500 characters. Keep `name = "web_search"` and set `endpoint = "search"` for `POST /v1/search`. Use `extra_body.limit` to request 1–100 results. Omitting it leaves the service default of 10. The `web_scrape` instance continues to use `POST /v1/web/scrape`. The adapter rejects queries outside this range before sending an HTTP request. When using `--providers '{"context_dev":[{"instance":"web_search"}]}'`, shorten an overlong query or select another enabled Search provider.

Academic Valyu uses a `[[providers.valyu.instances]]` (`endpoint = "search"`) row with `interface = "academic"`. Paper search records can have sparse metadata. The actual Valyu result ID is retained internally as `source_id`, without a new public identifier; `sources` lists provider names. Whole-paper ID granularity and cross-query stability are not required. Missing DOI/arXiv identifiers and insufficient bibliographic evidence may leave duplicate papers. Only an explicitly supplied abstract populates `abstract`. The gateway discards descriptions and content excerpts. Valyu shares one credential pool across Web, Academic and Fetch. Standard Valyu Search can retrieve and charge for upstream content discarded by the gateway. Optional settings `response_length` and `max_num_results` do not enforce a shared billing cap. [Background on Valyu billing](https://github.com/Dingxingdi/agent-search-gateway/issues/119) Larger academic pages can increase the number of uncached DOIs sent to an enabled OA resolver.

### Migrating dblp to v1

When `api_url` is omitted, dblp sends publication searches to `https://api.dblp.org/v1/search/publ/api`. Explicit old and custom endpoints remain unchanged, with no host fallback. Result links still use `https://dblp.org/rec/…`. See the [official migration note](https://blog.dblp.org/2026/12/16/introducing-our-new-dedicated-home-for-automated-api-access-to-dblp/) and [both TOML examples](../README.md#migrating-dblp-to-v1).

Upgrading leaves installed TOML intact. Edit the existing `[[providers.dblp.credentials]]` URL and replace both `min_interval_seconds` and `rate_limits`. Check custom endpoints before copying either policy. The 2026-12-23 checks observed the following windows.

- For identified access, set `extra_body.app` in `[[providers.dblp.instances]]` (`endpoint = "search_publ"`) to the [template identifier](../config.example.toml) for your release. Use 0.5 s between starts and both 20/10 s and 120/60 s. No daily window was advertised.
- For anonymous access, remove the identifier. Use 1 s between starts and all three windows of 10/10 s, 60/60 s and 600/86400 s.

After editing, restart the daemon. To disable dblp, set `enabled = false` and restart. The adapter supplies no implicit `app`. Each HTTP attempt counts against the credential's rolling limits, even with an overridden `app`. A restart clears local history. Other clients can still consume the upstream quota. Valid empty XML hits succeed, HTML challenges fail protocol validation, and HTTP 429 follows shared retry and cooldown rules.

### ZenRows and Decodo

Both providers start disabled. Enable each desired instance independently with `enabled = true`. ZenRows uses two `[[providers.zenrows.instances]]` (`endpoint = "fetch"`) rows with `name` and `interface` set to `web` or `fetch`. Decodo uses `search` and `scrape`. Supply the corresponding environment variables and restart the daemon.

| Provider | Member `api_url` | Example `api_key_env` | Adapter paths |
|---|---|---|---|
| `zenrows` | `https://api.zenrows.com` | `ZENROWS_API_KEY` | `/v1/` for Search Extract and Markdown Fetch |
| `decodo` | `https://data.decodo.com` | `DECODO_API_KEY` | `/v1/search` and `/v1/scrape` |

Set each credential’s `api_url` to an origin without an API suffix. The adapters append their paths. Environment names are examples resolved through `api_key_env`, not hardcoded adapter lookups. Append another `[[providers.zenrows.credentials]]` or `[[providers.decodo.credentials]]` table to add a member, giving it its own endpoint, environment reference and optional gates. The existing provider-level `credential_strategy` and `use_proxy` controls retain their usual meaning.

ZenRows uses `GET /v1/` for both interfaces. Keep `apikey`, `url`, `extract` and `response_type` out of every credential URL query. The adapter supplies the key and the Google search URL with `extract=auto` for Web, or the target URL with `response_type=markdown` for Fetch. Neither output mode selects adaptive access. To opt in, set `mode=auto` per operation. It conflicts with any manual `js_render` or `premium_proxy` setting, even `false` or a flag in a credential endpoint query.

Search returns URL/title/snippet metadata only. An explicit `fetch` requests native Markdown and follows the existing Fetch pipeline. Use `--providers '{"zenrows":[{"instance":"web"}]}'` or `--providers '{"decodo":[{"instance":"search"}]}'` to select an enabled Search provider. Fetch has no `--providers` selector: set `enabled = true` on the Fetch row only for the intended provider to isolate it, or use `fetch.order` to prioritize multiple enabled providers. Native upstream contracts are documented by [ZenRows Search Extract](https://www.zenrows.com/scrape/google-search), [ZenRows Markdown](https://docs.zenrows.com/fetch/features/markdown.md), [Decodo Search](https://help.decodo.com/docs/web-data-api-search-parameters) and [Decodo Markdown](https://help.decodo.com/docs/web-data-api-markdown-response).

Existing Decodo users must manually move from the legacy origin and Basic token to `https://data.decodo.com` and a new Web Data API key for Bearer authentication. The old token is not interchangeable; the gateway supplies no automatic migration or legacy fallback. See the [migration guide](https://help.decodo.com/docs/web-data-api-migration-guide).

The template shares 10 requests/s per Decodo key across both operations and limits ZenRows to five concurrent operations per key. Check [rates reviewed on 2026-12-23](provider-rate-limits.md#native-request-options-and-costs) and [time budgets](provider-rate-limits.md#zenrows-and-decodo-costs-and-time-budgets) against your account. These gates cannot cap combined credits or throughput across keys or processes.

#### Decodo Search and Fetch options (2026-12-23)

For each `done` response, Search selects `search_results` if present, even when empty. Only its absence selects legacy `organic`. The selected value must be an array. Updated rows use the first occurrence of each exact, trimmed, nonblank string in the `outline` list, in order and joined with one space. Case, punctuation and internal whitespace survive. When no usable strings remain, Search uses `description`. Legacy rows always use `description`.

For example, with `description` set to `First.` and `outline` set to `[" First. ", "", "First.", null, "Second."]`, the updated snippet is `First. Second.` and the legacy snippet is `First.`. Longer snippets can increase downstream token use. They remain search metadata and never populate the Fetch cache.

The template leaves both options commented out. Set them on the matching `[[providers.decodo.instances]]` rows, `search` for `limit` and `scrape` for `main_content`.

- [Updated Search](https://help.decodo.com/docs/web-data-api-search-introduction) accepts `extra_body.limit` from 1–20 (upstream default 10). [Search parameters](https://help.decodo.com/docs/web-data-api-search-parameters) give `geo` precedence over `gl` and ignore `page`, `locale`, `uule`, `url` and `input_encoding`. Gateway field protections still apply. The gateway does not simulate pagination.
- `extra_body.main_content` defaults off for [real-time universal Fetch](https://help.decodo.com/docs/web-data-api-scrape-parameters). Enabling it can remove headers, footers, navigation, sidebars and useful links. The gateway still controls the URL and Markdown flag.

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

`[providers.deepseek]` supports independent `enabled` flags on `search` and `fetch`, both false in the example. Each member of `credentials` has its own `api_url` and `api_key_env`. With both flags off, the daemon resolves no DeepSeek key. Upgrade first, then [choose a route](../README.md#deepseek-search-and-fetch), enable the operations you need, supply the configured environment variable and restart the daemon. Existing configurations stay unchanged.

- **Native (default).** Use `https://api.deepseek.com` and `DEEPSEEK_API_KEY` or another configured environment name. The adapter appends `/v1/tools/search` or `/v1/tools/fetch` to the base, preserving custom path prefixes and handling the boundary slash. See the official [Search](https://api-docs.deepseek.com/api/search/) and [Fetch](https://api-docs.deepseek.com/api/fetch/) contracts reviewed 2026-12-13.
- **Vercel trial.** Replace both values on the same member with `https://ai-gateway.vercel.sh` and `AI_GATEWAY_API_KEY`. Use the HTTPS root on this exact host, optionally with port 443 and a trailing slash. HTTP, userinfo, any other port, paths such as `/v1`, queries and fragments cause `CONFIG_ERROR` before dispatch. Other valid hosts keep native URL handling. NVIDIA logs inputs and outputs on fallback. Review [trial restrictions and billing](provider-rate-limits.md#vercel-ai-gateway-trial) before opting in.

Each POST uses its selected member's Bearer key. The existing `credential_strategy` and `use_proxy` controls apply. A separately configured native member can receive a request after a Vercel member fails.

```bash
agent-search-gateway search --keywords "retrieval evaluation" --providers '{"deepseek":[{"instance":"search"}]}'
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

[All three endpoints](../README.md#alphaxiv-paper-search-and-fetch) start disabled. All instances use one ordered credentials array with the full `api_url` of `https://api.alphaxiv.org/mcp/v1` and a Bearer key resolved through `api_key_env` (sample name `ALPHAXIV_API_KEY`). Supply the key to the daemon and restart after edits.

**Search.** Enable `[[providers.alphaxiv.instances]]` (`endpoint = "discover_papers"`) and `[[providers.alphaxiv.instances]]` (`endpoint = "lookup_paper"`) independently. Select each by its configured instance name. If both are enabled and selected, each gets its own reservation.

| Search input per entry | First attempt |
|---|---|
| Keywords | `lookup_paper` receives only the joined `query`. |
| Question | Skip alphaXiv. If no other entry can run, return `no_search_providers`. |
| Both | `discover_papers` receives the ordered trimmed keywords, original question and discovery options. `lookup_paper` receives the joined query. |

Configure `extra_body.difficulty` as a finite number from 1 through 10. Booleans are invalid. A per-entry override cannot supply a missing configuration value. Use the same native field names directly in the entry’s `extra_body`. Optional `prioritize` accepts `default`, `recency`, `historical` or `popular`. Supply inclusive `published_after` and `published_before` as quoted `YYYY-MM-DD` calendar dates. Equal bounds select one day. Reversed bounds after merging fail before dispatch. These settings apply only to discovery. The gateway controls the tool name, RPC envelope, authentication and inputs.

Declare discovery before lookup to preserve that source order when expanding both, regardless of completion order. A successful branch, including an empty result, survives a sibling failure without replay. Paper aggregation handles duplicate identifiers. Preview text alone cannot supply a full abstract.

**Fetch.** Set `enabled = true` under `[[providers.alphaxiv.instances]]` (`endpoint = "get_paper_content"`). On a cache miss, eligible normalized HTTP(S) links use `arxiv.org/abs/{id}`, `arxiv.org/pdf/{id}` or `alphaxiv.org/abs/{id}`. The corresponding `www` hosts, modern arXiv IDs with a version and the optional `.pdf` suffix on PDF paths are accepted. Userinfo, unexpected ports, extra query data and lookalike hosts disqualify the URL for alphaXiv. Other providers can still try it.

A selected read sends the paper URL, preserving any version, and `fullText=true` to `get_paper_content`. Fetch accepts no tuning fields. It uses extracted text without downloading a PDF or requesting a generated report. A missing paper permits fallback. The landing page and PDF have distinct URL cache entries.

### Epochal Live Search and Fetch

[Epochal Live](../README.md#epochal-live-search-and-fetch) uses `[providers.epochal]`. Enable `search` and `fetch` independently. Both start false. Each member uses the origin `https://api.epochal.com` and an `api_key_env` such as `EPOCHAL_API_KEY`. Both operations share one local pool and POST JSON with `x-api-key`. Restart with a key or set the variable explicitly to `keyless` for limited service. Missing credentials fail activation.

- The `epochal` Web interface posts to `/v1/search` with the question if present, otherwise the joined keywords. The query must contain 1–1,000 characters. The adapter never truncates it. Optional integer fields are `num_results` (1–20) and `max_snippet_characters` (1–10,000). The gateway protects `query` and `include_text`. Ranked URL, title and snippet data supply Web metadata only.
- A selected Fetch posts one normalized `url` to `/v1/fetch`. The optional integer `max_characters` (1–1,000,000) can truncate Markdown. Only `status=success` with a nonblank body yields a candidate. A page error inside HTTP 200 permits fallback.

Both providers use the standard Judge and Safety checks for readable text. CLI `--options` and MCP `options` leave `fetch.order` and cache reuse unchanged. See [quota, pricing and page retention](provider-rate-limits.md#alphaxiv-and-epochal-usage).

### Provider rate policies, credentials and input limits

One daemon shares HTTP quotas by the resolved API key value, regardless of provider, environment name, member, proxy or endpoint. Anonymous members share by service. For `open_websearch`, the normalized instance URL determines the group. Every member of a group must specify the same limits. Windows compare by value, independent of order. Omitting a configured limit on one member is a configuration error.

Each HTTP credential accepts independently optional `rate_limits`, `min_interval_seconds` and `max_concurrency`. Windows contain a positive integer `requests` count and positive `period_seconds`; minimum intervals space physical attempts. Every physical HTTP attempt counts, including parallel endpoint calls and retries. Capacity counts a logical operation including internal retries. Omitted limits impose no static cap. A valid HTTP 429 `Retry-After` extends the shared cooldown even after a final attempt. HTTPX has unlimited active connections; its 20 idle keepalive connections are not an active-work limit. Each Antigravity credential limits process starts across all its interfaces. Its limits are independent of HTTP credentials and of other entries, even for the same executable. See the [provider rate reference](provider-rate-limits.md) for 40 native providers, 65 endpoints and 68 endpoint/interface combinations and explicit example policies; these examples are not runtime defaults or live verification.

`[retry].request_timeout_seconds` bounds credential selection waiting across rate and capacity checks. Rechecks consume the same budget. The scheduler and first send share the selected candidate's remaining wait budget. Existing per-attempt HTTP timeouts and Retry-After handling remain in effect; no new whole-operation deadline is added.

**Breaking configuration change.** Enabled OpenAlex requires `api_key_env` naming a nonempty credential in the daemon environment (for example, `OPENALEX_API_KEY`). Supply the variable and restart, or disable OpenAlex. The gateway uses Bearer authentication with no anonymous fallback. `contact_email_env` is optional and cannot replace the key. This policy is stricter than the upstream basic anonymous mode.

Under `[input_limits]`, the defaults are `llm_request_body_bytes = 131072` for the complete serialized LLM JSON request and `agent_prompt_bytes = 98304` for the single serialized Agent prompt argument. Both count UTF-8 bytes independently of model tokenization. Oversized variable text retains roughly 80% of its kept bytes from the head and 20% from the tail. The gateway preserves instructions, template framing and protected user focus. If protected content and framing cannot fit, `input_budget_unfit` ends preparation before a call. A known OS single-argument limit or embedded NUL can also reject a fitted Agent prompt during preflight. The OS still enforces aggregate argv/environment limits at spawn and an `E2BIG` rejection maps to `argument_limit`.

### LLM endpoint configuration

For each custom LLM, set `type = "llm"` under `[providers.<name>]`. Set both `protocol` and `endpoint` on each instance. All credentials must support all enabled pairs and models in the pool. Each credential's `api_key_env` names the daemon environment variable containing its key. The gateway appends the fixed path to the credential's `api_url`. Use a base URL without the endpoint suffix.

[Different protocols can share one pool](../README.md#mixed-protocols-in-one-pool). All instances share the provider’s credential order and selection strategy. Each member’s limits apply across those instances. There is no per-instance credential filter or model discovery. Split incompatible connections across LLM providers and update the affected references. Credentials using the same key still share quota.

| `protocol` / `endpoint` | Example base URL | Fixed path | Request headers |
|---|---|---|---|
| `openai` / `chat_completions` | `https://api.openai.com` | `/v1/chat/completions` | Bearer authorization |
| `openai` / `responses` | `https://api.openai.com` | `/v1/responses` | Bearer authorization |
| `anthropic` / `messages` | `https://api.anthropic.com` | `/v1/messages` | `x-api-key`, `anthropic-version: 2023-06-01` |
| `gemini` / `interactions` | `https://generativelanguage.googleapis.com` | `/v1beta/interactions` | `x-goog-api-key`, `Api-Revision: 2026-05-20` |

For Responses, Messages and Interactions, each Search, public Fetch or stage-specific Fetch invocation may supply native generation options and provider-hosted search tools in its own `extra_body`. The gateway adds no tools automatically. Messages requires an explicit positive integer `max_tokens` on every invocation. See the three commented [configuration examples](../config.example.toml).

These endpoints accept synchronous, single-turn calls and return terminal text to Search and Fetch. The gateway supplies the model and input fields, including the system instructions. Streaming, background jobs, cross-call state and client tool loops are unsupported. Responses and Interactions always send `store = false`.

### Fetch LLM pools and Search invocations

**v0.13.0 introduces a breaking configuration change.** Fetch
uses ordered `fetch_llm.providers` and `fetch_llm.<stage>.providers` arrays, for
`judge`, `safety`, `content_clean` and `focus_summary`. Each entry refers to a custom LLM in `providers` and shares its ordered credential pool.
Each pool entry contains only `provider` and `instance`. It must point to an enabled LLM `processing` instance. Bind its model and optional `extra_body` there. All settings and credential references are validated at startup.

Each Fetch stage must have a nonempty effective candidate set from its own pool
and the public pool; either individual pool may be omitted or empty. A ready
stage candidate takes priority over a ready unshadowed public candidate. A ready
public candidate can run while all stage candidates are temporarily limited.
Only when all remaining candidates are temporarily unavailable does selection
wait for availability. Every pool independently supports `provider_strategy`
`round_robin` (default, rotating starting position) or `fill_first` (scan from the
first entry each time), skipping unavailable candidates. The public cursor is
shared across all four stages; stage cursors and strategies are independent.

Identity is the exact case-sensitive `(provider, instance)` pair. Duplicate identities within one pool are invalid. A stage key shadows the same public key throughout that call, including after failure or timeout. Different instances with the same model remain distinct, potentially billable candidates sharing the provider's credential pool.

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

Select Antigravity with `"antigravity":[{"instance":"web"}]` inside
the `providers` map. Put `credential_strategy` on `[providers.antigravity]`.
The default is `round_robin`, with `fill_first` also supported. Every enabled
instance shares this provider's pool. At least one explicit
`[[providers.antigravity.credentials]]` table is required when active.
Move `command`, `timeout_seconds`, `pass_env`, `max_concurrency`,
`rate_limits` and `min_interval_seconds` into the first credential and remove
them from the root. Each member defaults to `agy`, 300 seconds, no extra
environment variables and no concurrency or rate limit.

Set each member's `command` to a single executable name on PATH, an absolute path or a path relative to the startup directory. Shell syntax, inline assignments and embedded flags are invalid. Keep the model on the instance. Requests cannot choose an account, command, environment or model. With `round_robin`, a reservation advances the shared cursor. With `fill_first`, selection starts at the first available member each time. Both skip busy and rate-limited entries. The operator must isolate accounts and profiles. Repeating a login can exceed its quota. See the [two-launcher example](../README.md#agent-configuration-and-selection).

Proxy variables, like other extra environment variables, must exist in the daemon's
environment and be explicitly named in `pass_env`; the gateway does not assign their
values or load shell startup files. Configure the uppercase and/or lowercase
`HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, and `NO_PROXY` names required by the Harness
in this allowlist. If the launcher stores proxy addresses under different names,
map them to the standard names only in the daemon launch environment; keep addresses
and credentials out of TOML. Restart the daemon after changing its environment or
configuration.

The selected instance supplies its model. Without one, the Harness uses its saved default.
Agent calls can produce Web results, papers or Fetch content according to the enabled interface. An Agent-only Search configuration still
requires valid configuration for all four Fetch LLM stages.
Each process is noninteractive. Execution failures may switch to another member after cleanup. Input errors, cancellation, failed cleanup and content rejection after a successful process do not trigger another launch. Agent calls ignore HTTP retry counts and backoff.
Each member runs at most once per instance call. Waiting for available credentials
shares one `retry.request_timeout_seconds` budget across members per instance call. Only waiting consumes that budget. The
configured single-process deadline and output limits apply. `timeout_seconds` defaults
to 300 and accepts representable finite positive numbers without a Gateway-imposed
upper bound. Each agy invocation still receives that timeout and has Python protection
at the configured timeout plus 5 seconds, starting after quota acquisition. Quota
waiting, repeated calls, and paper OA enrichment can make total workflow time
longer than one process budget; there is no fixed Gateway deadline for the whole
Agent workflow.

Both business CLI commands (`search` and `fetch`) wait for the daemon response without a default
deadline. Version 0.8.0 removed the 600-second default for non-Agent CLI requests.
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

By default, `asg doctor` prints failures and a count, or just `[ok] all checks passed`. Run `asg doctor --verbose` to include successful checks, instance names, interfaces, endpoints where applicable, `credential_strategy`, per-member limits and inactive settings. Both modes check the file on disk. Neither changes the running daemon. Use CLI or MCP `status` to see which public instances are live.

`doctor` collects independent errors. `start` stops at the first error in the same configuration and local preflight checks. Run both from the same directory with the same environment.

- Enable at least one `web`, `academic` or `fetch` instance. A `resolve` or `processing` instance alone cannot serve requests. Even a Search-only setup needs an enabled LLM `processing` instance available to each of `judge`, `safety`, `content_clean` and `focus_summary` through its own pool or the shared `fetch_llm` pool.
- Disabled rows still need valid field names, types, unique instance names, compatible interfaces, endpoints and protocols, and valid declared options and limits. A fully disabled provider needs no local secrets or installed executable. For active providers, both commands check every credential, required environment variables, model settings and quota consistency.
- For each active Agent credential, both commands check for a regular executable file without launching it. For enabled HTTP paths they check local TLS initialization and, where applicable, environment proxy settings. A custom CA is optional. `SSL_CERT_FILE` takes precedence over `SSL_CERT_DIR`, then the default trust store applies. These checks cannot verify logins, model access, API permissions, balances, remote certificates or proxy connectivity.

`doctor` also checks the socket parent, results and log directories for writability or creatability using temporary files and directories with cleanup. These checks run even if TOML parsing fails.

It makes no network requests when `open_websearch` is absent or both Search and Fetch are disabled. With valid configuration, successful local preflight and either capability enabled, it sends one credential-free `GET /health` per configured open-webSearch member. The probe bypasses environment proxies and refuses redirects. Its timeout is two seconds and its response limit is 64 KiB. A failed probe gives exit code 1. Success confirms open-webSearch daemon liveness only. It cannot establish engine or browser readiness. `start` skips this probe. Neither command performs a paid Search or Fetch.

`doctor` does not inspect the Gateway socket. A stale or invalid Gateway socket entry alone does not fail doctor when its parent directory is valid. During startup, a short-lived per-socket lock (`.daemon.sock.lock` beside the socket) coordinates the socket checks and bind. Startup can still fail on a socket conflict or during runtime initialization. Conversely, invalid configuration still fails doctor even with a live Gateway listener. An unhealthy open-webSearch dependency can fail `doctor` while `status` succeeds.

Normal doctor reports go to stdout. Any `[fail]` check gives exit code 1. A report with only `[ok]` and `[info]` checks gives exit code 0. An unexpected internal exception produces `[fail] doctor internal error` on stderr and exit code 1.

### Gateway status

`asg status` and `agent-search-gateway status` take no arguments. Each checks the normal runtime path, `~/.cache/agent-search-gateway-cli/daemon.sock`, once. On connection it sends one `{"type":"status"}` control frame followed by a newline and reads the reply on that connection. It sends no business frame and makes no upstream calls. The separate daemon startup probe writes no bytes.

Status does not read configuration or credentials, initialize providers or contact open-webSearch. It creates no directories, repairs nothing and never starts or stops a process. The list reflects the configuration loaded at startup. Editing, deleting or breaking the TOML file leaves it unchanged until the daemon restarts. Cooldowns, busy providers and incompatible search inputs do not remove enabled instances.

The two-second limit for connection establishment is followed by a separate shared two-second budget for writing, draining and reading. Neither limit is an end-to-end deadline. There is no retry. An accepting listener gives a point-in-time liveness signal. Another process can accept the connection. Even a valid list cannot establish Gateway identity, provider health, business readiness, remaining quota, model availability or future availability.

| State | Meaning | First stdout line | Exit code |
|---|---|---|---:|
| `LIVE` | The Unix socket accepts a connection | `[ok] daemon running` | 0 |
| `MISSING` | The socket path is absent or disappears before connection | `[info] daemon not running` | 1 |
| `REFUSED` | The socket refuses the connection | `[fail] daemon socket is stale or refusing connections: <path>` | 1 |
| `NOT_SOCKET` | The path is a regular file, directory, symlink or other non-socket entry | `[fail] daemon socket path is not a Unix socket: <path>` | 1 |
| `TIMEOUT` | Connection establishment times out | `[fail] daemon socket did not respond in time: <path>` | 1 |
| `OS_ERROR` | Inspection or connection raises another OS error | `[fail] unable to inspect daemon socket: <reason>` | 1 |

This example shows a running daemon with three public providers.

```text
[ok] daemon running
Enabled public instances:
  provider="dblp" type=native instance="search_publ" interface=academic endpoint="search_publ"
  provider="decodo" type=native instance="search" interface=web endpoint="search"
  provider="decodo" type=native instance="scrape" interface=fetch endpoint="scrape"
  provider="lookup" type=llm instance="research" interface=web protocol="openai" endpoint="responses" model="gpt-4o-mini"
Read-only snapshot. Restart after configuration changes. This list does not indicate health or remaining quota.
```

Status lists enabled public instances in declaration order. Copy the exact, case-sensitive provider and instance names. For Search, select a `web` or `academic` instance. Omitting `instance` selects all enabled search instances of that provider and may trigger multiple paid calls. Use `fetch` names only for Fetch options. Fetch priority comes from configuration.

Type, interface, protocol, endpoint and configured model are display fields only. The CLI JSON-escapes names, protocol, endpoint and model. The endpoint is the operation name, such as `responses`. Internal processing and OA resolution, credentials, URLs and options stay private. Choose non-sensitive aliases and model names because callers in the same trust domain can see them. A model name does not guarantee current access.

- A valid empty list adds `Enabled public instances: (none)` after the running line.
- A missing socket produces only `[info] daemon not running`.
- An incompatible peer, invalid reply, exchange timeout or confirmed shutdown after connection adds `[info] provider list unavailable` after the running line and suggests checking versions and Agent settings. The CLI still exits 0. The enabled instances are unknown.

Upgrade the CLI, MCP server and daemon together. Older LLM rows lack the required protocol and endpoint. Older clients can also reject the new fields. One invalid row makes the entire list unavailable. Before restarting, check every older Agent instance. An omitted `enabled` now means true. Set `enabled = false` to keep an instance off. Restart the daemon and any upgraded MCP servers, then run `asg status` or call `status` again.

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
part of public result rows. Agent pool events use namespace `agent` and the selected credential index when known.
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

During 0.x development, features and breaking changes increment the minor version. Reset the patch number to zero for each new minor version. Backward-compatible fixes increment the patch version. Call out every breaking change in the release notes and include migration steps.

The [historical mapping](designs/architectures/20261227-release-history-migration.md#11-版本对照和清理边界) preserves the behavior of each original release. A future stable 1.0.0 requires a separate decision.

Security fixes may remove unsafe behavior without a full deprecation cycle.

See [CHANGELOG.md](../CHANGELOG.md) for changes and [RELEASING.md](../RELEASING.md) for the release process.
