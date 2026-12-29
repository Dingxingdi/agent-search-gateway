# Live integration checks

The default test run is offline. Run the commands from the checkout. Live probes
use quota. Select individual cases instead of running the whole directory.

## dblp and Decodo

Collect exactly three cases without sending any provider requests.

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q --collect-only \
  tests/integration/test_live_dblp.py \
  'tests/integration/test_live_zenrows_decodo.py::test_live_search[decodo]' \
  'tests/integration/test_live_zenrows_decodo.py::test_live_fetch[decodo]'
```

First run the offline request and privacy checks in
`tests/unit/test_dblp_live_evidence.py` and
`tests/unit/test_zenrows_decodo_live_evidence.py`. If they pass and live evidence
is needed, run only the chosen command once. Use `-rPs` to see the captured
results and skip reasons without repeating requests.

**dblp** sends at most three v1 GETs with `h=2` and no OA enrichment. It checks
an identified and an anonymous positive query, then an anonymous unmatched
query. Calls are at least three seconds apart. A challenge, HTTP 429 or cleanup
failure stops the series. Never try to induce a 429.

```bash
WEB_SEARCH_RUN_INTEGRATION=1 uv run --locked --extra mcp pytest -q -rPs \
  tests/integration/test_live_dblp.py
```

**Decodo** requires a Bearer Web Data API key in `DECODO_API_KEY`. Allow at most
one Search and one cold-cache Fetch. Both can incur charges. Do not retry for
more evidence. Fetch mocks the downstream LLM stages.

```bash
WEB_SEARCH_RUN_INTEGRATION=1 uv run --locked --extra mcp pytest -q -rPs \
  'tests/integration/test_live_zenrows_decodo.py::test_live_search[decodo]' \
  'tests/integration/test_live_zenrows_decodo.py::test_live_fetch[decodo]'
```

Report the date, operation, attempts, HTTP status, normalized media type, safe
classification, observed shape, available numeric policy windows or retry delay,
result counts and cleanup outcome. Omit credentials, raw headers, requests,
responses, queries, URLs and page content. Distinguish valid empty XML hits
from HTML, malformed XML and throttling. If only `organic` is observed, report
updated `search_results` coverage as offline only. Skips, missing credentials
and unavailable services cannot count as live passes.

## Provider selection

Native probes start with the provider in the checkout's `config.example.toml`.
The shared helper in `tests/support/live_config.py` validates all instance rows
of the selected provider, including disabled siblings. Select by provider and
explicit instance `name`. An endpoint can serve several instances and supplies
no default name. Missing or duplicate names fail before credential lookup.
Only the selected row is enabled on a fresh copy, preserving the example and
credential order. Probes normally use the first credential and the production
configuration loader. Collection needs only public settings and variable names.

Native adapter probes use a test processing credential and a reserved test
host. They control Fetch processing locally and check destinations, request
structure and results independently of the template. Only the instance workflow
below checks a live Fetch pipeline. Reports omit full URLs.

- Set the environment variables named in the selected credential. Only the
  environment holds the actual values. Bright Data also needs a configured
  member with real search and fetch zones in the local unified configuration.
  The account can override quotas and proxy use. The service endpoint stays fixed.
- Count upstream requests per endpoint. The alphaXiv search check selects
  `lookup_paper` and `discover_papers` separately. The Baidu check selects
  `web_search` and `agentic_search` separately. Each allows one attempt per
  endpoint. A successful sibling cannot verify a failed endpoint.
- ZenRows uses the `fetch` endpoint for both `web` and `fetch` instances.
  Both call `GET /v1/`. The search check requests adaptive access to Google,
  which can use extra credits. The Fetch check keeps the example settings.
- Context.dev keeps the `web_search` instance on endpoint `search` with
  `POST /v1/search`. Use `limit` for a result count. The `web_scrape` instance
  uses `POST /v1/web/scrape`. Nimble checks use `https://api.nimbleway.com`
  with `POST /v2/search` and `POST /v2/extract`.
- The You.com free MCP check uses its dedicated keyless endpoint. The local
  open-webSearch service needs an explicit endpoint.
- The Agent check uses the first `[[providers.antigravity.credentials]]` entry
  and the `web` instance's model. Run `asg doctor --verbose` on the intended
  configuration to check executable availability. Authenticate separately
  before the live check. Doctor never launches the CLI.

## Search, Fetch and cache workflow

This opt-in check can incur charges for a Tavily Search, one Extract and
three LLM calls. Retries and credential failover can add charges. Set the
credential variables referenced by the example for `tavily` and
`openai_main/processing`. The probe uses the example's retry and input limits.

To use a different confirmed processor, set `ASG_LIVE_PROCESSING_CONFIG` to
a private TOML copy outside the checkout. Include only `providers` and
`fetch_llm`. Keep one LLM provider, its proxy and credential strategy, all
ordered credentials with their quotas, and one `processing` instance with
`enabled = true`. Preserve the provider and instance names, protocol, endpoint,
model, options and original pool references. Every pool must refer to that
instance. Use service bases without user information, queries or fragments.
Keep keys in environment variables and include only their `api_key_env`
references. An incomplete override never falls back to the example.

```bash
WEB_SEARCH_RUN_INTEGRATION=1 uv run --locked --extra mcp pytest -q -rPs \
  tests/integration/test_live_instance_workflow.py
```

In an isolated daemon the probe checks Status, selects `tavily/search` by
name and picks a public Python library page from the results. It skips hits
that already have a body. The first Fetch must send `tavily/extract` and
complete judge, content cleaning and safety. The same URL with no focus
must return identical cached content in the ready state without more sends.

Report only the JSON summary. It lists attempts by phase, stage, member number
and HTTP status, cache states, elapsed time and cleanup. For each 2xx response,
`has_error` flags a nonempty top-level `error` without recording the message.
Only the last attempt of a stage can verify it. Missing credentials,
no suitable cold result, business rejection, dependency errors and missing
stage evidence leave the workflow unverified. Only a verified `live` run
counts. Offline unit cases use simulated HTTP responses.

## Chat Completions

The connectivity check defaults to OpenRouter. The large-input check also
supports the OpenAI settings from the example when the OpenRouter variable is
absent. Set all three options below together to select a service for both checks.

| Environment variable | Meaning |
|---|---|
| `ASG_LIVE_LLM_KEY_ENV` | Name of the variable holding the credential |
| `ASG_LIVE_LLM_MODEL` | Model identifier |
| `ASG_LIVE_LLM_BASE_URL` | OpenAI-compatible service base URL |

Use a base URL without user information, query parameters or fragments.
A partial override skips both checks without falling back to another service.
Use `pytest -rs` to see missing prerequisites. A skipped probe has zero attempts
and provides no live evidence. Invalid settings, rejected requests and malformed
responses remain failures. Never paste credentials into test code.

## Mixed protocols on one gateway

Both cases require an operator-confirmed gateway. Prepare a private TOML fragment
outside the checkout using the LLM section in `config.example.toml`. Keep exactly
one custom LLM provider, its proxy setting, credential strategy and complete
ordered credential list with quotas. All members must use the same service base
without user information, queries or fragments. Keep keys in environment variables.
For each confirmed model and protocol, copy the processing row and give it a
unique name, its exact endpoint and any required options. Only enabled
`processing` rows qualify. Leave unconfirmed protocols out.

Set `ASG_LIVE_MIXED_CONFIG` to that file's path. Set each applicable variable
below to **two exact instance names separated by a comma**. Setting a pair
confirms that every member can serve both instances.

| Variable | Required pair |
|---|---|
| `ASG_LIVE_MIXED_OPENAI` | OpenAI Chat Completions and Responses |
| `ASG_LIVE_MIXED_CROSS` | Two distinct protocols, such as OpenAI and Anthropic |

The probe uses template retry and input limits with any local `[retry]` or
`[input_limits]` overrides. It invokes each selected instance in declaration
order on the same pool. Each case makes two short text calls. Retries and
credential failover may incur additional charges. A missing pair, unavailable
credential or independent providers leave that case unverified with zero
attempts. No default gateway or capability discovery is used.

```bash
WEB_SEARCH_RUN_INTEGRATION=1 uv run --locked --extra mcp pytest -q -rPs \
  tests/integration/test_live_mixed_instance_protocols.py
```

Record the member number, path category, HTTP status, envelope field, attempt
number and parse result for each send. Both instances must return parsed text.
A nonempty top-level `error` disqualifies the response even alongside valid
text. A missing or null `error` is allowed in both probes.
Report skips separately. Omit configuration values, headers, URLs and payloads.
This verifies protocol routing. It does not exercise a Fetch workflow.

## Installation checks

Start with a clean `dist/` directory and build only the current candidate.
Before publication, select the seven candidate tests. Each wheel, sdist and
checkout install runs in a fresh temporary home, once in base mode and once
with the MCP extra. The tests verify the installed source, version and script
paths, exercise the CLI and check the missing-SDK message or the MCP handshake
and tool list. A separate template test runs the README downloader with the
installed CLI and local responses from the checkout's metadata and template.
Dependency installation can require network access. The candidate tests never
query release tags.

```bash
uv build
ASG_RUN_INSTALLATION_SMOKE=1 WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -v -rs tests/integration/test_installation_smoke.py -k test_candidate_
```

The two unselected `test_official_` cases remain pending. Once the historical
tags are public, follow [rollout step D](../../docs/maintainers/20261227-release-and-instance-rollout.md)
in a clean checkout with both pinned commits available to `git archive`. Rebuild
the candidate and run the full suite without a filter.

```bash
ASG_RUN_INSTALLATION_SMOKE=1 WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -v -rs tests/integration/test_installation_smoke.py
```

The full suite checks the remote annotated tags and peeled commits for
`v0.18.0` and `v0.19.0`, the installed Git sources and the downloaded templates
against their archived bytes. Each legacy template must fail with
`Obsolete provider settings` and leave no partial file. Upgrade and uninstall
must preserve user configuration and results. Missing objects, network errors,
unexpected downloads and skipped checks block release.
