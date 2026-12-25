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
The shared helper in `tests/support/live_config.py` enables just the selected
instance by provider and name, then resolves one credential through the production
configuration loader. An instance disabled in the example can still be tested.
Missing or ambiguous names stop the probe before dispatch. The required processing
instance uses a test credential and a reserved test host. Probes that run Fetch
control the processing stages locally. The tests keep expected destinations,
request structure, sample queries and result checks independent of the template.

- Set the environment variables named in the selected credential. Only the
  environment holds the actual values. Bright Data also needs a configured
  member with real search and fetch zones in the local unified configuration.
- Count upstream requests per endpoint. The alphaXiv search check selects
  `lookup_paper` and `discover_papers` separately. The Baidu check selects
  `web_search` and `agentic_search` separately. Each allows one attempt per
  endpoint. A successful sibling cannot verify a failed endpoint.
- The ZenRows search check requests adaptive access to Google, which can use
  extra credits. The Fetch check keeps the example settings.
- The You.com free MCP check uses its dedicated keyless endpoint. The local
  open-webSearch service needs an explicit endpoint.
- The Agent check needs an authenticated installation of the configured CLI.

## Chat Completions

The connectivity check defaults to OpenRouter. The large-input check also
supports the OpenAI settings from the example when the OpenRouter variable is
absent. Set all three options below together to select a service for both checks.

| Environment variable | Meaning |
|---|---|
| `ASG_LIVE_LLM_KEY_ENV` | Name of the variable holding the credential |
| `ASG_LIVE_LLM_MODEL` | Model identifier |
| `ASG_LIVE_LLM_BASE_URL` | OpenAI-compatible service base URL |

A missing credential or incomplete override skips the call. Use `pytest -rs`
to see which setting needs attention. Never paste credentials into test code.

## Installation checks

Start with a clean `dist/` directory and build only the current candidate.

```bash
uv build
ASG_RUN_INSTALLATION_SMOKE=1 uv run --extra mcp pytest tests/integration/test_installation_smoke.py -v
```

The suite installs actual distributions and official Git tags under temporary
homes. It verifies that upgrading and uninstalling preserve user files and that
the README downloader rejects the old v7.1.0 configuration without leaving a
partial file. The positive candidate check runs the installed CLI and the README
script with the checkout's metadata and configuration template standing in for
the two unpublished release files. Add a separate live download check pinned to
a compatible official tag once that release exists.
