# Changelog

All notable changes to this project are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and releases follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html). During 0.x, use a minor release for features and breaking changes and a patch release for fixes.

The first public release is `v0.1.0`. The [historical mapping](docs/designs/architectures/20261227-release-history-migration.md#11-版本对照和清理边界) covers 31 versions through `12.0.0 → 0.28.0`. These entries keep their original dates. Links to the original commits show the configuration and commands used at the time. Check [GitHub Releases](https://github.com/Dingxingdi/agent-search-gateway/releases) for actual reissue dates and verify availability on [PyPI](https://pypi.org/project/agent-search-gateway/#history) before installing.

## [Unreleased]

## [0.30.0]

See [GitHub Releases](https://github.com/Dingxingdi/agent-search-gateway/releases/tag/v0.30.0) for the publication date.

### Changed

- **Breaking configuration change.** [Migrate a copy manually](README.md#provider-configuration-migration), including disabled rows. Use ZenRows `fetch` for both interfaces, Context.dev `search` with `limit` for Web and the Nimble origin `https://api.nimbleway.com`. Keep existing instance names and selectors. Move Antigravity launch settings and quotas into `[[providers.antigravity.credentials]]`. Multiple entries share a pool across instances.
- `doctor` and `start` now check active Agent executables and local HTTP settings. Default doctor output shows only failures and a summary. Use `asg doctor --verbose` for the full report.
- **Upgrade and rollback.** Keep `enabled = false` on inactive rows. Back up the package and configuration together. After restarting, check the CLI and MCP Status results against your enabled instances. To roll back, restore both backups and restart the matching services.

## [0.29.0]

See [GitHub Releases](https://github.com/Dingxingdi/agent-search-gateway/releases) for publication status and the release date.

### Changed

- **Breaking configuration change.** Native, LLM and Agent operations now share the `[[providers.<provider>.instances]]` format. Supply a name and interface for each row, an endpoint for Native and LLM rows, and a protocol for each LLM row. One LLM credential pool can serve several protocols when every member supports all enabled combinations.
- **Check inactive instances before restarting.** Omitting `enabled` now turns an instance on and can trigger paid calls. Set `enabled = false` on every previously inactive row, including older Agent rows that can still pass validation. Follow the [manual migration and rollback guide](README.md#provider-configuration-migration) and run `asg doctor` on a copy.
- **Upgrade the daemon, CLI and MCP server together.** Status now includes each public LLM instance’s protocol and endpoint. Mixed versions can make the inventory unavailable. Check `asg status` and MCP `status` after restarting. For rollback, restore the saved package and its original configuration together and restart the matching services.

## [0.28.0] - 2026-12-25

### Changed

- **Breaking change.** [Migrate provider configuration and clients together](https://github.com/Dingxingdi/agent-search-gateway/blob/19d01878b82f01f9b7b0af30f4222c50a4719970/README.md#provider-configuration-migration). Native endpoint arrays and named LLM and Agent instances replace interface tables. Search selects an `instance` instead of accepting `interface` or `model` overrides. Questions retain their original whitespace. Explicit entries can avoid additional paid calls.
- Fetch order, options and processing pools now refer to instances. Status exposes enabled public instances, including configured model names. Review aliases and models before granting access. The daemon does not rewrite existing configuration.

## [0.27.0] - 2026-12-24

### Added

- Both MCP transports now offer [`status()`](https://github.com/Dingxingdi/agent-search-gateway/blob/c2816c43c52850c43a48d93569d34ab3aa38071c/docs/public-interface.md#mcp-server) for the daemon's enabled public interfaces. Restart the upgraded MCP server and refresh the tool list once. Later daemon restarts need only a new status call.

### Changed

- [`asg status` and `agent-search-gateway status`](https://github.com/Dingxingdi/agent-search-gateway/blob/c2816c43c52850c43a48d93569d34ab3aa38071c/README.md#gateway-status) retain the first line and exit codes and now print the provider list or its availability after a successful connection. Update whole-output checks for multiple lines and use non-sensitive aliases visible to trusted callers.
- [dblp publication search](https://github.com/Dingxingdi/agent-search-gateway/blob/c2816c43c52850c43a48d93569d34ab3aa38071c/README.md#migrating-dblp-to-v1) defaults to the v1 API. Existing installations keep explicit endpoints. Edit the URL, choose the identified or anonymous limits and restart the daemon. Paper record links stay unchanged.
- [Decodo Search](https://github.com/Dingxingdi/agent-search-gateway/blob/c2816c43c52850c43a48d93569d34ab3aa38071c/README.md#zenrows-and-decodo) combines distinct outline snippets on updated responses. Legacy results still use the description. Longer snippets can increase downstream token use. The optional Search limit and main-content Fetch examples leave default requests unchanged.

## [0.26.0] - 2026-12-23

### Added

- Try [DeepSeek Search and Fetch through Vercel AI Gateway](https://github.com/Dingxingdi/agent-search-gateway/blob/d71f1c2e8f1e04312fce4a738e4a85db07aaeac5/README.md#deepseek-search-and-fetch) by changing a credential’s endpoint and key reference. Native DeepSeek remains the default.

## [0.25.0] - 2026-12-22

### Changed

- **Breaking change.** [Migrate existing provider tables and Search selectors](https://github.com/Dingxingdi/agent-search-gateway/blob/0382b698d5811ade61bd57ef7bd5fe571abb638c/README.md#provider-configuration-migration). One `providers` table now holds all interfaces for each name. Omitting `interface` can add paid Search calls. One daemon shares HTTP limits and 429 cooldowns by actual key value, including across provider names. Anonymous services share by name, and open-webSearch shares by instance URL.

### Added

- Opt in to Academic Search and generated Fetch for custom LLMs and Antigravity. Generated Fetch adds a body source before the existing post-processing stages.

## [0.24.0] - 2026-12-19

### Added

- Opt in to [alphaXiv paper search and full-text Fetch](https://github.com/Dingxingdi/agent-search-gateway/blob/485c8664699a3ed80475c63848c950d56a3c4c7a/README.md#alphaxiv-paper-search-and-fetch) or [Epochal Live Web Search and Fetch](https://github.com/Dingxingdi/agent-search-gateway/blob/485c8664699a3ed80475c63848c950d56a3c4c7a/README.md#epochal-live-search-and-fetch). Both are disabled in the example. Existing configurations need no changes.

## [0.23.0] - 2026-12-19

### Changed

- **Breaking change.** Omitted provider options now leave result sizes, access modes and parsing to suppliers. Costs can increase. [Review and pin the v0.22.0 request values you need](https://github.com/Dingxingdi/agent-search-gateway/blob/a630a16e9be01e4a7bf9555f03fec8d9165b825a/README.md#migrating-provider-request-options), run `asg doctor` and restart the matching daemon, MCP server and clients.

## [0.22.0] - 2026-12-17

### Changed

- **Breaking interface change (#149).** Upgrade the CLI, daemon and MCP server together. Use `search` in place of the four search commands and `fetch` in place of `url-fetch`. Unfiltered searches can reach more sources and increase costs. Use `--providers` to limit calls or `include_others` to retain eligible defaults. Read the `type` field on every row in `search-<request_id>.jsonl`. Replace `search_llm` and `search_agent` lists with one Search default per alias, preserve `fetch_llm` and configure Linkup depth. Follow the [unified search migration](https://github.com/Dingxingdi/agent-search-gateway/blob/877ccce425d7f61ee2383a4d27b8e2d221415680/README.md#unified-search-migration) before restarting matching clients and daemon.

## [0.21.0] - 2026-12-16

### Changed

- **Breaking configuration change (#131).** Move 11 Parallel, Firecrawl, open-webSearch and arXiv settings to operation-specific `extra_body` tables. Old locations fail even on disabled providers. Follow the [migration table](https://github.com/Dingxingdi/agent-search-gateway/blob/6fae8bd258fe3b0691f16e299c82c1c1f4b5c553/README.md#provider-options-migration), run `asg doctor` and restart with matching versions. For a new v0.21.0 installation, use the template from its verified release.

### Added

- Set native provider defaults in TOML and override them with CLI `--options` or MCP `options` for keyword, paper and LLM search and URL fetch. Overrides preserve provider selection and cache reuse. See [provider options](https://github.com/Dingxingdi/agent-search-gateway/blob/6fae8bd258fe3b0691f16e299c82c1c1f4b5c553/README.md#provider-options).

## [0.20.0] - 2026-12-15

### Added

- Add PyPI Trusted Publishing to tagged releases with verified wheel/sdist identities for compatible partial retries. Document PyPI, Git-tag and checkout installation, optional MCP support, upgrades, uninstall, and version-matched configuration templates (#41).

### Changed

- Share decoded JSON/XML response payloads between diagnostics and normal provider processing within each HTTP attempt, including DeepSeek, while preserving retry and failure behavior (#96).
- Reuse positive and negative DOI resolutions in a shared 10,000-entry daemon-lifetime LRU cache and enrich distinct incomplete DOIs concurrently. Cached results refresh on eviction or daemon restart; there is no TTL (#51).
- Update the Bright Data example API origin to `https://ub.api.brightdata.com`. Existing installations must update the configured credential's `api_url` and restart the daemon to migrate.

## [0.19.0] - 2026-12-14

### Added

- Add opt-in DeepSeek keyword search and Markdown URL fetch through its official standalone APIs, with independent Search/Fetch enable flags and existing credential pooling.

## [0.18.0] - 2026-12-13

### Added

- Add standalone `agent-search-gateway status` (also `asg status`) for one local, connect-only Gateway Unix-socket probe. For valid invocations, `LIVE` exits 0 and every other classified state exits 1, including informational `MISSING`. Classified results use stdout; unexpected internal errors use stderr (#40).

### Changed

- **Breaking change to `doctor`.** Remove its Gateway socket status line; use `status` separately for Gateway liveness. Preserve configuration/environment validation, directory writability/creatability probes and conditional per-member open-webSearch health checks. Stale or invalid Gateway socket entries no longer fail doctor when the parent directory is valid (#40).

## [0.17.1] - 2026-12-11

### Changed

- Rename the internal shared HTTP executor from `HttpJsonExecutor` to `HttpExecutor` to reflect its existing JSON and text support, preserving public interfaces and request behavior (#136).

## [0.17.0] - 2026-12-11

### Added

- ZenRows supports keyword search through native Fetch + Extract. ZenRows and Decodo now have opt-in Search and Fetch examples in `config.example.toml`.

### Changed

- ZenRows Fetch uses adaptive mode with native Markdown output.
- **Breaking Decodo provider migration.** Search and Fetch now use the Web Data API at `https://data.decodo.com` with Bearer authentication. Existing configurations must use the new origin and a Web Data API key; legacy endpoints and Basic tokens are no longer supported.

## [0.16.0] - 2026-12-08

### Added

- Apify’s official Web Search and Web Fetch Actors can be enabled independently for keyword search and Markdown URL fetch.

## [0.15.0] - 2026-12-06

### Changed

- **Breaking change to URL Fetch.** CLI `url-fetch` and MCP `url_fetch` now accept valid HTTP(S) URLs without prior Search, including after a daemon restart. A request that previously returned `url_not_admitted` can now contact configured providers and consume Fetch and LLM quota. Clients that require prior Search must check the URL against their search results before calling Fetch.

## [0.14.0] - 2026-12-05

### Added

- Search and all four Fetch stages can use OpenAI Responses, Anthropic Messages and Gemini Interactions alongside Chat Completions. Each invocation selects its model and native options, including optional provider-hosted search tools. Anthropic Messages requires an explicit positive `max_tokens`.

## [0.13.0] - 2026-12-04

### Changed

- **Breaking LLM configuration change.** Remove `global_default_llm` and direct Fetch invocation fields. Fetch now uses ordered public and per-stage `providers` arrays with independent `round_robin`/`fill_first` strategies, readiness-based stage priority and invocation failover after existing credential retries/fallback. Each LLM Fetch/Search invocation requires explicit provider/model; optional extra_body defaults to an empty table without inheritance or merging. Existing LLM provider/credential definitions and Search fan-out remain unchanged. Follow the [Fetch LLM configuration migration guide](https://github.com/Dingxingdi/agent-search-gateway/blob/909a797178cc12af4a4c6dd1fa1012db5e715984/README.md#fetch-llm-configuration-migration) to choose a real public fallback or preserve four fixed stage invocations without one. Old and mixed schemas are rejected; user configuration is never rewritten automatically.

## [0.12.0] - 2026-11-29

### Added

- Nimble, Context.dev and Valyu support opt-in keyword search and URL fetch. Academic Valyu can be enabled separately for paper search.
- The package installs `asg` as a short name for the `agent-search-gateway` CLI.

## [0.11.0] - 2026-11-28

### Added

- Added the opt-in LangSearch REST provider for keyword searches. It returns links, titles and snippets.

## [0.10.0] - 2026-11-27

### Added

- Added the optional `agent-search-gateway-mcp` command for STDIO and Streamable HTTP. Its five tools use the existing daemon and return full search JSONL or literal Fetch text to clients.

### Fixed

- Include the optional MCP dependencies in release verification and documentation builds.

## [0.9.0] - 2026-11-26

### Changed

- **Breaking configuration change.** HTTP Web, academic, OA and LLM providers now require ordered `[[namespace.provider.credentials]]` arrays. Move existing endpoint, environment-variable authentication and limit fields into each member. Old provider-level fields and `default_max_concurrency` are rejected, including mixed configurations. User files are never converted automatically; write previous concurrency values explicitly to preserve them.
- Limits are independently optional, with no global/provider default cap. Capacity counts logical operations including retries; rate policies count physical HTTP attempts. HTTPX has unlimited active connections. Agent limits remain optional CLI-invocation limits on each alias.
- Credential pools select with `round_robin` (default) or `fill_first`. Existing retries finish on one credential before terminal execution failure tries another untried member, for one pass without failure memory or cooldown. Empty results and partial success do not switch credentials.
- `web_providers.fetch_order` orders enabled Fetch providers, appending unlisted enabled providers in TOML order and preferring currently ready pools. Credential fallback precedes provider fallback.
- Search retains naturally returned body candidates without running body validation stages or requesting full text. Fetch advances explicit URL states, rejects cached candidates without mixing body pairs, and reuses READY content and its Safety result. Focus summaries remain request-local; admission, unavailable responses and the absence of refresh/TTL remain unchanged.
- Doctor validates and labels every configured HTTP credential separately, reports its configured or unlimited concurrency and rate limits, and runs only existing applicable health checks without paid Search/Fetch probes.

### Fixed

- Discard natural search body fields that cannot be encoded as UTF-8 while preserving usable metadata and any valid body field from the same result, so later Fetch can proceed.
- Return `LLM_STAGE_FAILED` consistently when an LLM credential's rate wait times out, including during physical HTTP retries.

## [0.8.0] - 2026-11-24

### Changed

- **Breaking CLI waiting behavior.** Remove the 600-second default response deadline from `keyword-search`, `paper-search`, `llm-search`, `url-fetch`, and `stop`; these commands now wait indefinitely while the daemon keeps the connection open. Automation that requires bounded waits must enforce a deadline in its caller or job runner. Explicit internal numeric timeouts, Agent process deadlines and Provider HTTP timeouts remain effective; interrupting the CLI does not cancel background work.
- Firecrawl Search now requests metadata only; explicit Fetch sends configurable formats and parsers, defaulting to Markdown with no parsers. PDF parsing choices can affect supplier charges.
- arXiv queries combine title/abstract fields with OR and terms with AND, preserve quoted phrases, and support bounded result and sorting options. Unrepresentable literal queries fail only that provider without rewriting the user's meaning.
- HTTP Web, academic, OA and LLM providers support per-provider `use_proxy`, defaulting to environment proxies; direct mode retains TLS verification and configured CA sources. The Zhihu example uses direct mode.

## [0.7.0] - 2026-11-24

### Added

- Add the opt-in `baiduqianfan` keyword search provider. It queries Baidu Qianfan Web Search and Agentic Search concurrently and returns results from a successful branch when the other fails.
- Check open-webSearch daemon liveness in `doctor` when Search or Fetch is enabled. One credential-free `GET /health` checks the service, and a failed probe gives exit code 1.

### Changed

- Clarify Zhihu rate limits. Zhihu has no published uniform fixed QPS, so the gateway leaves the request window and minimum interval unset by default.

## [0.6.0] - 2026-11-24

### Added

- Use [You.com's keyless free MCP Search and Extract endpoint](docs/youcom-free-mcp.md) through the existing `youcom` provider by replacing its configuration table and omitting `api_key_env`. The default keyed REST configuration remains available; free MCP failures follow existing provider fallback behavior without switching to paid You.com REST.

## [0.5.0] - 2026-11-20

### Added

- Configure provider-wide rolling request windows and minimum spacing for Web, academic and OA requests. Fetch can select another ready provider when local rate waiting would block. The [rate reference](docs/provider-rate-limits.md) documents account conditions and examples for all 31 services.
- Bound serialized LLM requests and Agent prompt arguments in UTF-8 bytes through `[input_limits]`. Oversized variable input retains its head and tail while protecting instructions and user focus.

### Changed

- **Breaking configuration change for enabled OpenAlex.** Add `api_key_env` to the existing table, set it to the name of a daemon environment variable such as `OPENALEX_API_KEY`, supply the credential, and restart. To skip OpenAlex, disable it. The gateway sends Bearer credentials with no anonymous fallback. Contact email remains optional.
- Log records include UTC timestamps with milliseconds. Opt-in DEBUG tracing adds one bounded, redacted request/response preview per HTTP send or Agent spawn attempt, including retries and failed calls. Previews can contain private text. Ordinary runs emit no body previews.
- The original 1.0.0 release introduced a compatibility commitment for documented public interfaces. See the [current 0.x policy](docs/public-interface.md#versioning) for subsequent changes. Internal Python modules and the local socket protocol remain implementation details.

### Security

- Bound DEBUG preview inspection and redact credential fields, private-key blocks, and sensitive URL components before rendering. Preserve byte counts when a safe preview cannot be produced.

## [0.4.0] - 2026-11-17

### Added

- Add independent Search and Fetch providers for Doubao, You.com, Keenable, and an existing open-webSearch HTTP daemon. Include disabled configuration examples, credential and permission guidance, optional open-webSearch engine selection with a shared 50-result budget, safe partial-failure diagnostics, and opt-in live checks.

## [0.3.0] - 2026-11-17

### Added

- Added search-only Zhihu (site and global search) and Tencent Yuanbao SearchPro providers through the existing Web provider configuration. Zhihu retains usable results if one branch fails and refreshes its authentication timestamp for each HTTP attempt; Yuanbao summaries remain search snippets, not fetched page bodies.

### Fixed

- Respect valid server `Retry-After` waits on retryable HTTP statuses in the shared request executor, including Semantic Scholar and arXiv requests. The configured attempt budget stays unchanged, and a server-directed wait may exceed the local backoff cap.

### Known limitations

- Bright Data can still occasionally return HTTP 200 followed by a JSON parsing failure; the cause remains unconfirmed and this change does not add retries for malformed successful responses.

## [0.2.2] - 2026-11-14

### Fixed

- Remove fixed Gateway limits on Agent timeout configuration, the whole Agent workflow, and the default Agent socket response wait. `timeout_seconds` still defaults to 300 and requires a representable finite positive number; each agy call retains its configured timeout, Python protection at timeout plus 5 seconds, cancellation, and process cleanup. Quota waits, separate scope calls, and OA enrichment may extend total time. The CLI timeout argument preserves the configured value without six-digit rounding or exponent notation. External agy duration limits still apply; non-Agent socket waits remain 600 seconds.
- Add bounded, redacted DEBUG diagnostics for successful and failed Web search/Fetch, academic/OA, HTTP, LLM, and Agent operations. Separate HTTP attempts/responses/retries, LLM protocol/stage work, per-invocation provider terminal outcomes, and whole workflows; retain safe upstream error details, actual status/byte metadata, and independent adapter/staging candidate counts without logging full content. Redact quoted credential fields and replace entire matched URLs in upstream messages, including literal, escaped, and percent-encoded forms, so unregistered credentials in their paths or hosts are not retained. Correct success diagnostics on failing HTTP statuses and retain safe metadata for malformed model JSON through protocol retries and final stage failures. Unpaywall 404 remains a completed lookup with no match; normal CLI output and result/error schemas are unchanged.
- Unwrap supported Google `/goto?url=...` links once at the shared keyword-result entry point before URL normalization, deduplication, admission, and cached-body merging, so later `url-fetch` uses the destination identity. Only HTTP(S) links on exact `google.com` or `www.google.com` hosts with exact `/goto` paths and one valid HTTP(S) destination are supported. Preserve well-formed opaque URL-safe `CAES...` wrappers under their existing identity instead of dropping results; their underlying destinations remain unresolved. Discard other recognized invalid wrappers individually and preserve unknown URL shapes without network redirects, recursive decoding, historical migration, or changes to LLM/Agent/paper URLs (#74).

## [0.2.1] - 2026-11-10

### Added

- Added top-level `--version` and `-v` flags to print the installed CLI package version without requiring configuration or a running daemon.

### Fixed

- Preserve ordinary Bright Data HTTP retries when transient outer and inner statuses are the only failure metadata, retaining the shared attempt budget and exact HTTP backoff.
- Increased the non-Agent CLI daemon-response wait from 300 to 600 seconds so the example's three 180-second HTTP attempts and backoff can finish before the client deadline.
- Recognize Bright Data SERP failures reported through response headers before JSON decoding, including HTTP 200 with an empty body. Recoverable errors share the existing HTTP attempt budget with bounded retry jitter and safe DEBUG diagnostics for retry decisions and terminal failures.

### Changed

- Simplified `config.example.toml` by omitting the ZenRows, Decodo, ScrapingDog, and ScrapeGraphAI examples while retaining their built-in support. The example request timeout is now 180.0 seconds; the runtime fallback remains 30.0 seconds and existing user configurations are unchanged.
- Documented observed dblp bot verification even at low API request frequency, with an optional configuration change to disable dblp.

## [0.2.0] - 2026-11-07

### Added

- Added Antigravity-backed `agent-search` with `--scope web|paper|all`, exact `--provider` / `--model` selection, independent `agent_providers` and `search_agent` configuration, and optional Harness-default models. Results use `agent-<request_id>.jsonl`, shared Web/Paper schemas, and `agent:<alias>` paper provenance. Fresh subprocess invocations have bounded output, per-alias concurrency, process-group cleanup, workflow deadlines, and safe diagnostics without whole-Agent retries. `fetch_llm` still must resolve; LLM and Agent search are independently optional.
- Added request-scoped `--provider` filtering to `keyword-search`, `paper-search`, and `llm-search`, plus independent `--model` filtering for `llm-search`. Filters select configured search backends before execution, preserve unfiltered defaults, and report distinct provider/model mismatch errors without falling back to other backends.

### Fixed

- Added concrete `transport_type` exception names to HTTP transport retry and terminal failure events without logging exception messages or changing retry behavior (#77).
- Corrected the TinyFish Search and Fetch endpoints in the example configuration. Existing installations must update their configuration and restart the daemon; see the README migration guidance (#73).

### Changed

- Documented the known Google `goto` wrapper URL limitation in ScraperAPI and Scrape.do search results, including how to disable their search independently of fetch. Provider behavior is unchanged; the gateway does not resolve these wrappers (#74).

### Security

- Raised the pytest floor to 9.0.3, upgraded the locked test stack, and added locked dependency auditing to CI and release verification to remediate CVE-2025-71176.

## [0.1.0] - 2026-09-02

### Added

- Open-source contribution, security, support, conduct, interface-stability, and release documentation.
- Hardened continuous integration with enforced Ruff formatting, least-privilege permissions, immutable action references, Linux/Python and macOS compatibility coverage, packaging checks, documentation builds, and layered secret scanning.
- A GitHub Pages documentation site with a generated pdoc reference and safe deployment gating until Pages is enabled.
- Automated dependency update configuration and a tag-driven, privilege-separated GitHub Release workflow with build provenance attestations.

### Security

- Audited the complete Git history, fully paginated issue and pull-request text, review comments, Actions logs, artifacts, releases, and Wiki state before the open-source readiness change.
