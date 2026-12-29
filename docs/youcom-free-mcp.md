# You.com free MCP Search and Extract

Use the existing `youcom` Web provider with You.com's keyless public MCP endpoint.
Search and Fetch remain independent capabilities of the same provider.

## Replace the existing You.com table

Use the fragment from the same version as your daemon. When upgrading from
an older format, [migrate the whole file on a copy](../README.md#provider-configuration-migration)
first. In this format, omitting `enabled` activates a row. Review older Agent
rows and set `enabled = false` on every instance you want to keep off.

The [main example configuration](../config.example.toml) retains its original
disabled REST configuration. To use only free MCP, replace the entire
`[providers.youcom]` table, including all instances and every
`[[providers.youcom.credentials]]` entry, with the following configuration.

```toml
[providers.youcom]

[[providers.youcom.credentials]]
api_url = "https://api.you.com/mcp/free"

[[providers.youcom.instances]]
name = "search"
interface = "web"
endpoint = "search"
enabled = true

[[providers.youcom.instances]]
name = "contents"
interface = "fetch"
endpoint = "contents"
enabled = true
```

The same copyable table is available in
[config.youcom-free.fragment.toml](../config.youcom-free.fragment.toml). It is a
replacement fragment, not a complete gateway configuration. Do not append it
alongside an existing table with the same name. Set `enabled = false` on either instance if you only need Search or Fetch.

Delete the `api_key_env` line when switching to free MCP. An existing
`YDC_API_KEY` environment variable may remain: the gateway does not automatically
use it when `api_key_env` is omitted. Explicit API-key references configured on this
free endpoint are rejected during configuration resolution, before any HTTP
request.

Use the exact complete URL `https://api.you.com/mcp/free`. The adapter sends MCP
tool calls to that endpoint without appending REST Search or Fetch paths.
The `search` and `contents` instances share the same member. The credential URL
selects the transport. The instance endpoints stay `search` and `contents`.
Keep using the Gateway’s own `search` and `fetch` tools. When replacing a
customized table, preserve its instance names or update Search selectors,
Fetch order and option keys that refer to them. With the names above, select
Search with `asg search --keywords retrieval --providers '{"youcom":[{"instance":"search"}]}'`.

With this sample, `you-search` receives the query without a `count` and
`you-extract` receives only the target URL. Leave Fetch options empty for
the free tool. The gateway forwards supplied native fields as tool arguments,
so fields intended for REST can fail on MCP in a mixed pool. See the
[provider request migration](../README.md#migrating-provider-request-options).
The provider name remains `youcom`. No mode option, SDK installation, or MCP
service deployment is needed.

After editing, run `asg doctor` with the matching version. Once it succeeds,
run `asg stop`, then `asg start`. Check `asg status` from another terminal.
If you use the Gateway's MCP server, compare its `status` result too.
`asg doctor --verbose` shows the configuration on disk.
A restart clears local quota counters, cooldowns and cached content. The
upstream daily allowance still applies. You can `fetch` a known HTTP(S) URL
directly.

## Existing REST behavior and quota

REST uses the same credentials-array schema and requires a key reference on every member. It uses
`https://ydc-index.io` as an API root and references the daemon's `YDC_API_KEY`
through `api_key_env`. The adapter appends the REST paths; Fetch uses the
separate `/v1/contents` API with separate billing and the appropriate Contents
permission. Existing custom REST proxy roots remain supported.

As of 2026-11-21,
[You.com's MCP documentation](https://you.com/docs/agents/mcp-server) publishes
a free quota of 100 queries per day. This is an external provider quota and may
change. Local `rate_limits` control attempts within this runtime; they are not a
remaining-balance meter or a daily quota ledger shared across processes. The
10 QPS policy in the existing REST example is not an official free MCP limit.
Choose a local rate policy suitable for your usage rather than treating the
public daily allowance as a tracked gateway balance.

Free MCP uses the shared HTTP executor and existing retry policy. The fragment
omits static limits. All free members share one local quota and must agree on
all three limits. A valid `Retry-After` on HTTP 429 delays later attempts by
any of those members. Keep at least one credential entry even without a key.

A free-only You.com pool uses MCP for every You.com attempt. Other configured
providers still participate in Search fan-out and Fetch fallback. If you include
a paid REST member in the same pool, `round_robin` can select it before any MCP
failure. With either strategy, a terminal MCP execution failure can fall back to
an untried REST member and incur charges.

Redirects are never followed. With the locked HTTPX 0.28.1, an invalid `Location`
can fail before the original redirect status is exposed. That case follows the
configured transport-error retry policy and may be reported as a transport failure
instead of the redirect's HTTP status. The
[review discussion](https://github.com/Dingxingdi/agent-search-gateway/pull/106#discussion_r4657471106)
records the upstream interface limitation and its deferral.

## Injected HTTP clients

Free MCP enables the HTTP executor's `max_response_bytes` limit. When embedding the
runtime with a custom `http_client_factory`, keep each supplied client's response
hooks empty from the preflight check through completion of every bounded attempt.
This also applies to request hooks and other tasks sharing that client: they must
not install response hooks during the attempt. The preflight rejects response
hooks already configured at the start but cannot prevent later mutation. Stable
request-only hooks remain supported, including the guard used by the live check.

Incremental enforcement requires a streaming transport. If a custom transport or
hook has already buffered a successful response, the executor checks its size
before decoding and rejects an oversized body, but cannot undo that allocation.
The limit therefore does not provide an unconditional memory bound on code in an
injected client. The default runtime uses ordinary HTTPX clients and does not
reconfigure their hooks during requests.

## Opt-in keyless live check

Default tests remain offline. To opt in to only the free MCP check:

```bash
env WEB_SEARCH_RUN_INTEGRATION=1 uv run pytest tests/integration/test_live_new_web_providers.py -k youcom_mcp -v -rs -rP
```

This case does not require or use `YDC_API_KEY`. It sends at most one Search
request and, only after usable Search hits, one Extract request for the first
hit. Each request has a 30-second timeout and no retries. A Search failure reports
Extract as SKIP; connection, quota, protocol, tool, and content failures report
FAIL with a fixed safe category. Stage output includes PASS/FAIL/SKIP, request
counts, elapsed time, and hit or content counts without printing queries, URLs,
page text, or credentials. The case is skipped unless
`WEB_SEARCH_RUN_INTEGRATION=1` is explicitly set.

Use the precise `-k youcom_mcp` selector. The broader `-k youcom` also selects
the original keyed REST tests. To run only those REST checks, use:

```bash
env WEB_SEARCH_RUN_INTEGRATION=1 uv run pytest tests/integration/test_live_new_web_providers.py -k "youcom and not youcom_mcp" -v -rs -rP
```

The original REST checks still require `YDC_API_KEY`; their existing missing-key
SKIP and bounded retry behavior remain unchanged. Live checks test connectivity
and basic response contracts, not general provider availability. See
[CONTRIBUTING.md](../CONTRIBUTING.md) for the normal offline checks.
