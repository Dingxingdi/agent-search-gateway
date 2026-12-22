# Live integration checks

The default test run is offline. Run the following commands from the checkout.
Live probes use provider quota. Select the cases you intend to exercise.

```bash
WEB_SEARCH_RUN_INTEGRATION=1 uv run --extra mcp pytest tests/integration -k 'test_live_ and not open_websearch' -rs
```

## Provider selection

Native probes start with the provider in the checkout's `config.example.toml`.
The shared helper in `tests/support/live_config.py` enables just the selected
interface and resolves a single credential through the production configuration
loader. An interface disabled in the example can still be tested. Each probe
sets its own request budget where needed. The tests keep expected destinations,
request structure, sample queries and result checks independent of the template.

- Set the environment variables named in the selected credential. Only the
  environment holds the actual values. Bright Data also needs a configured
  member with real search and fetch zones in the local unified configuration.
- The ZenRows search check requests adaptive access to Google, which can use
  extra credits. The Fetch check keeps the example settings.
- The You.com free MCP check uses its dedicated keyless endpoint. The local
  open-webSearch service needs an explicit endpoint and is excluded above.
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
