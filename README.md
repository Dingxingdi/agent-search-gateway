# agent-search-gateway

[![CI](https://github.com/Dingxingdi/agent-search-gateway/actions/workflows/ci.yml/badge.svg)](https://github.com/Dingxingdi/agent-search-gateway/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

`agent-search-gateway` runs a local foreground daemon. Use `search` to combine Web retrieval, academic discovery and model-generated results. Use `fetch` to read a discovered or known HTTP(S) URL.

**Current source ([v0.30.0](CHANGELOG.md#0300)).** This release changes the ZenRows and Context.dev endpoints, the Nimble origin and the Antigravity credential layout. An omitted `enabled` turns an instance on. [Migrate your configuration and Status clients together](#provider-configuration-migration) before restarting. A merge updates this guide and Pages ahead of publication.

**Version history.** The [31 historical versions](docs/designs/architectures/20261227-release-history-migration.md#11-版本对照和清理边界) end at `12.0.0 → 0.28.0`. That change only renumbers the original named-instance release. Check [GitHub Releases](https://github.com/Dingxingdi/agent-search-gateway/releases) and [PyPI](https://pypi.org/project/agent-search-gateway/#history) before using a tag, filename or pin. A version in this guide may still be awaiting publication. Already on a higher number? [Switch explicitly](#upgrade-or-uninstall).

**Breaking change in v0.28.0.** Use the [original migration guide for named instances](https://github.com/Dingxingdi/agent-search-gateway/blob/19d01878b82f01f9b7b0af30f4222c50a4719970/README.md#provider-configuration-migration) for that version’s endpoint arrays and Search selectors. Instances using the same API key share limits within the daemon. Omitting `instance` can trigger additional paid Search calls.

**Breaking change in v0.23.0.** Omitted provider settings can change results and costs. [Review your request options](#migrating-provider-request-options) before upgrading the CLI, daemon and MCP server together. See the [archived guide for v0.22.0](https://github.com/Dingxingdi/agent-search-gateway/blob/877ccce425d7f61ee2383a4d27b8e2d221415680/README.md).

The gateway keeps URL records and body state in daemon memory. Restarting the daemon clears that state. The daemon communicates over a local Unix-domain socket, so this version targets Unix-like environments. Persistent URL state, remote daemon access, and automatic repairs are unsupported. `doctor` checks pre-start configuration and dependency readiness; `status` checks the Gateway Unix socket independently and lists the public instances enabled in the running daemon.

## Installation

Use Python 3.11 or newer on a Unix-like system with [uv](https://docs.astral.sh/uv/). Choose **one** command for your source and feature set. The official Git tag works independently of PyPI. Use PyPI as the recommended source **only after verified publication** of the release you want. Provider options require v0.21.0 or later. Before upgrading, review the [11 settings that moved](#provider-options-migration).

### Choose a source

Use the checkout row to try the current source. Use the `v0.30.0` tag and file examples **only after verified publication**. For another release, substitute its verified tag and filenames. Run `asg --version` after installing and use the guide and template for that version. An unpinned install can still select an older release.

| Source | CLI | CLI with MCP |
|---|---|---|
| Official Git tag | `uv tool install 'agent-search-gateway @ git+https://github.com/Dingxingdi/agent-search-gateway.git@v0.30.0'` | `uv tool install 'agent-search-gateway[mcp] @ git+https://github.com/Dingxingdi/agent-search-gateway.git@v0.30.0'` |
| Existing checkout, from its root | `uv tool install .` | `uv tool install '.[mcp]'` |
| GitHub Release wheel | `uv tool install ./agent_search_gateway-0.30.0-py3-none-any.whl` | `uv tool install "agent-search-gateway[mcp] @ file://$PWD/agent_search_gateway-0.30.0-py3-none-any.whl"` |
| GitHub Release source distribution | `uv tool install ./agent_search_gateway-0.30.0.tar.gz` | `uv tool install "agent-search-gateway[mcp] @ file://$PWD/agent_search_gateway-0.30.0.tar.gz"` |
| PyPI latest stable, once published | `uv tool install agent-search-gateway` | `uv tool install 'agent-search-gateway[mcp]'` |
| PyPI exact published version | `uv tool install 'agent-search-gateway==<published PEP 440 version>'` | `uv tool install 'agent-search-gateway[mcp]==<published PEP 440 version>'` |

For [GitHub Releases](https://github.com/Dingxingdi/agent-search-gateway/releases), download the wheel or sdist for your tag, verify the asset and substitute its actual filename. For a PyPI pin, replace the entire angle-bracket placeholder with the verified package version, without a leading `v`. Each tool environment resolves dependencies independently of the repository's `uv.lock`. Development and CI use [locked environments](#development-and-verification).

The package also installs `asg`. It provides the same subcommands, including `asg status`. Both CLI names call `agent_search_gateway.cli:main` and share the daemon lifecycle, configuration and runtime paths, output, errors and exit codes. Help uses the canonical name `agent-search-gateway`, and `asg --version` prints `agent-search-gateway <version>`.

The base install includes `agent-search-gateway-mcp`. You can run `agent-search-gateway-mcp --help` without the MCP SDK. Starting the server requires the `[mcp]` extra and reports a missing dependency if it is absent. There is no `asg-mcp` command.

### Version-matched configuration

**Existing installation?** Follow the [manual migration and rollback steps](#provider-configuration-migration) before replacing your package or restarting the daemon. In the new format an omitted `enabled` turns an instance on. Set `enabled = false` on every previously inactive row, especially old Agent rows that already have a name and interface.

Named provider instances first appeared in v0.28.0. That version still uses Native endpoint arrays and provider-level LLM protocols. Use its [original migration guide](https://github.com/Dingxingdi/agent-search-gateway/blob/19d01878b82f01f9b7b0af30f4222c50a4719970/README.md#provider-configuration-migration). For interface tables, see the [v0.27.0 guide](https://github.com/Dingxingdi/agent-search-gateway/blob/c2816c43c52850c43a48d93569d34ab3aa38071c/README.md). For the earlier layout, see the [v0.24.0 guide](https://github.com/Dingxingdi/agent-search-gateway/blob/485c8664699a3ed80475c63848c950d56a3c4c7a/README.md). These archived guides use the original numbering.

For an installed release, check `asg --version` and get `README.md` and `config.example.toml` from that exact tag. For a development checkout, use the [template](config.example.toml) at the same commit and skip the downloader. The downloader below checks this revision's release layout, including the new Agent credentials and Native endpoints. It rejects the v0.28.0 template and earlier per-instance templates with Agent settings at the provider root, even when the version matches. If your installed version uses the earlier v0.29.0 layout, follow the guide from its exact tag.

Upgrading to v0.23.0 changes which [provider request options](#migrating-provider-request-options) the gateway sends. For older files, also check the [v0.21.0 provider options migration](#provider-options-migration).

With the installed CLI on your PATH, run this once using Python 3.11 or newer. It skips the CLI check and download if `~/.config/agent-search-gateway-cli/config.toml` already exists, including a dangling symlink. For a new file it checks the official tag's package name and version, downloads the template and verifies that its DBLP identifier matches the installed version. It also checks the required sample rows, the single default Agent credential, the ZenRows and Context.dev operations, the Nimble origin and the processing references. It does not run the Agent or inspect local dependencies. It publishes the complete file only if the path is still free. Use `doctor` for full validation after editing.

| Installed package version | Official Git tag |
|---|---|
| `X.Y.Z` | `vX.Y.Z` |
| `X.Y.ZrcN` | `vX.Y.Z-rc.N` |
| `X.Y.ZaN` | `vX.Y.Z-pre.N` |

```bash
python3 - <<'PY'
import os
import re
import subprocess
import tempfile
import tomllib
from pathlib import Path
from urllib.request import urlopen


def fetch(url):
    with urlopen(url, timeout=30) as response:
        data = response.read()
        length = response.headers.get("Content-Length")
        # read() must finish the chunked stream or match an explicit byte count.
        complete = response.chunked if length is None else length == str(len(data))
        if response.status != 200 or not complete:
            raise ValueError(f"Incomplete download: {url}")
        return data


def rows(table, key):
    items = table.get(key) if isinstance(table, dict) else None
    if not isinstance(items, list) or not items or not all(isinstance(i, dict) for i in items):
        raise ValueError(f"Expected a nonempty array of tables for {key}")
    return items


def nonblank(value):
    return isinstance(value, str) and bool(value.strip())


def check_instances(providers):
    public = ("web", "academic", "fetch")
    pairs = (
        ("openai", "chat_completions"), ("openai", "responses"),
        ("anthropic", "messages"), ("gemini", "interactions"),
    )
    for alias, provider in providers.items():
        if not isinstance(provider, dict):
            raise ValueError("Invalid provider")
        if any(k in provider for k in ("web", "academic", "fetch", "resolve", "processing")):
            raise ValueError("Obsolete provider interface")
        if {"protocol", "api_endpoint", "model", "extra_body"}.intersection(provider):
            raise ValueError("Obsolete provider settings")
        if alias == "antigravity" and provider.keys() - {
            "credential_strategy", "credentials", "instances",
        }:
            raise ValueError("Move Agent launch settings and limits to credentials")
        arrays = {"instances", "credentials", "query_fields", "rate_limits"}
        if any(isinstance(v, list) and k not in arrays for k, v in provider.items()):
            raise ValueError("Obsolete endpoint array")
        if "type" in provider and (alias in ("tavily", "antigravity") or provider["type"] != "llm"):
            raise ValueError("Invalid provider type")
        names = set()
        for row in rows(provider, "instances"):
            name, role = row.get("name"), row.get("interface")
            if not nonblank(name) or name in names or not nonblank(role):
                raise ValueError(f"Missing interface or invalid instance name for {alias}")
            names.add(name)
            active = row.get("enabled", True)
            if type(active) is not bool or "api_endpoint" in row:
                raise ValueError("Invalid instance settings")
            if alias == "antigravity":
                if role not in public or {"protocol", "endpoint", "extra_body"}.intersection(row):
                    raise ValueError("Invalid Agent instance")
            elif not nonblank(row.get("endpoint")):
                raise ValueError("Missing instance endpoint")
            elif provider.get("type") == "llm":
                pair = (row.get("protocol"), row["endpoint"])
                if role not in (*public, "processing") or pair not in pairs:
                    raise ValueError("Invalid LLM combination")
                if (active or "model" in row) and not nonblank(row.get("model")):
                    raise ValueError("Incomplete LLM instance")
            elif role not in (*public, "resolve") or {"protocol", "model"}.intersection(row):
                raise ValueError("Invalid Native instance")
            elif alias == "tavily" and (row["endpoint"], role) not in (
                ("search", "web"), ("extract", "fetch"),
            ):
                raise ValueError("Invalid Tavily endpoint or interface")
    for name in ("tavily", "openai_main"):
        for member in rows(providers.get(name), "credentials"):
            if not nonblank(member.get("api_url")) or not nonblank(member.get("api_key_env")):
                raise ValueError(f"Incomplete credentials for {name}")

    if not any(
        row.get("enabled", True) and row["interface"] == "web"
        and row["name"] == row["endpoint"] == "search"
        for row in providers["tavily"]["instances"]
    ):
        raise ValueError("Missing enabled Tavily search instance")

    main = providers["openai_main"]
    if main.get("type") != "llm":
        raise ValueError("Expected openai_main to define LLM instances")
    enabled = {}
    for row in main["instances"]:
        if (row["protocol"], row["endpoint"]) != ("openai", "chat_completions"):
            raise ValueError("Unexpected openai_main protocol or endpoint")
        if row.get("enabled", True):
            enabled[row["name"]] = row["interface"]
    if "web" not in enabled.values() or "processing" not in enabled.values():
        raise ValueError("Missing enabled openai_main web or processing instance")
    return enabled


def check_release_samples(providers):
    # These are checks on the download only. Users can edit the installed file.
    members = rows(providers.get("antigravity"), "credentials")
    expected_agent = {
        "command": "agy", "timeout_seconds": 300, "pass_env": [], "max_concurrency": 1,
    }
    if members != [expected_agent] or type(members[0]["max_concurrency"]) is not int:
        raise ValueError("Expected the single default Agent credential")
    for alias, expected in (
        ("zenrows", [("web", "web", "fetch"), ("fetch", "fetch", "fetch")]),
        ("context_dev", [("web_search", "web", "search"), ("web_scrape", "fetch", "web_scrape")]),
    ):
        instances = rows(providers.get(alias), "instances")
        if [(r["name"], r["interface"], r["endpoint"]) for r in instances] != expected:
            raise ValueError(f"Unexpected {alias} instances")
    search = providers["context_dev"]["instances"][0]
    options = search.get("extra_body", {})
    if not isinstance(options, dict) or "numResults" in options:
        raise ValueError("Expected Context.dev search options using limit")
    for member in rows(providers.get("nimble"), "credentials"):
        if member.get("api_url") != "https://api.nimbleway.com":
            raise ValueError("Unexpected Nimble origin in the release template")


def check_pool(pool, enabled):
    if not isinstance(pool, dict) or {"model", "provider", "extra_body"}.intersection(pool):
        raise ValueError("Obsolete or missing processing pool")
    seen = set()
    for entry in rows(pool, "providers"):
        name = entry.get("instance")
        if (
            entry.keys() != {"provider", "instance"} or entry["provider"] != "openai_main"
            or not nonblank(name) or enabled.get(name) != "processing" or name in seen
        ):
            raise ValueError("Expected a unique reference to an enabled processing instance")
        seen.add(name)


def template():
    cli = "agent-search-gateway"
    output = subprocess.check_output([cli, "--version"], text=True)
    n = r"(?:0|[1-9][0-9]*)"
    match = re.fullmatch(rf"{cli} ({n}\.{n}\.{n})(?:(rc|a)({n}))?\n?", output)
    if not match:
        raise ValueError("Expected an official stable, rc or alpha release")
    base, kind, number = match.groups()
    version = output.removeprefix(cli + " ").removesuffix("\n")
    suffix = {"rc": f"-rc.{number}", "a": f"-pre.{number}", None: ""}[kind]
    tag = f"v{base}{suffix}"
    root = f"https://raw.githubusercontent.com/Dingxingdi/agent-search-gateway/refs/tags/{tag}"
    project = tomllib.loads(fetch(f"{root}/pyproject.toml").decode()).get("project", {})
    if not isinstance(project, dict) or (project.get("name"), project.get("version")) != (cli, version):
        raise ValueError(f"{tag} does not declare {cli} {version}")

    data = fetch(f"{root}/config.example.toml")
    config = tomllib.loads(data.decode())
    obsolete = {
        "web_providers", "academic_providers", "oa_resolvers", "llm_providers",
        "agent_providers", "search_llm", "search_agent", "global_default_llm",
    }
    if obsolete.intersection(config):
        raise ValueError("Obsolete provider settings")
    providers = config.get("providers")
    if not isinstance(providers, dict):
        raise ValueError("Missing providers")
    enabled = check_instances(providers)
    check_release_samples(providers)
    dblp = [
        row for row in rows(providers.get("dblp"), "instances")
        if row["endpoint"] == "search_publ" and row["interface"] == "academic"
    ]
    if len(dblp) != 1 or dblp[0].get("extra_body") != {"app": f"{cli}_{version}"}:
        raise ValueError("Expected a matching DBLP release identifier")
    pool = config.get("fetch_llm")
    check_pool(pool, enabled)
    for stage in ("judge", "safety", "content_clean", "focus_summary"):
        if stage in pool:
            check_pool(pool[stage], enabled)
    retry = config.get("retry")
    keys = ("base_delay_seconds", "max_delay_seconds", "request_timeout_seconds")
    attempts = retry.get("max_attempts") if isinstance(retry, dict) else None
    if type(attempts) is not int or attempts < 1:
        raise ValueError("Invalid retry attempts")
    if not all(type(retry.get(k)) in (int, float) and 0 < retry[k] < float("inf") for k in keys):
        raise ValueError("Incomplete retry settings")
    return data


dest = Path.home() / ".config/agent-search-gateway-cli/config.toml"
if os.path.lexists(dest):
    print("Keeping", dest)
else:
    data = template()
    dest.parent.mkdir(parents=True, exist_ok=True)
    temp = tempfile.NamedTemporaryFile(dir=dest.parent, delete=False)
    try:
        with temp:
            if temp.write(data) != len(data):
                raise OSError("Incomplete template write")
            temp.flush()
        try:
            os.link(temp.name, dest)
            print("Created", dest)
        except FileExistsError:
            print("Keeping", dest)
    finally:
        Path(temp.name).unlink(missing_ok=True)
PY
```

If the version is unsupported (including dev, post or local builds), a download fails or the filesystem lacks hard links, stop and check the error. Use a matching official release checkout to inspect the template. Never substitute `main`. A development checkout can share a version number with a release and contain different settings. The downloader uses the installed version’s tag and rejects older interface tables, including the v0.27.0 template.

Adjust the enabled providers in your file. Only providers that require credentials use `api_key_env` in the default template. Providers with optional authentication may also set it. Export the environment variables named by each credential entry. The configuration stores environment-variable names only. Credential values remain in the daemon process environment.

For **Bright Data**, check existing files and older tagged templates. In each affected credential, manually change only the `api_url` value `https://api.brightdata.com` to `https://ub.api.brightdata.com`. Leave custom origins, zones, limits and key references unchanged.

### Check and start the Gateway

After configuration, run doctor before starting the Gateway:

```bash
agent-search-gateway doctor
```

Start the Gateway in its own foreground terminal and leave that process running:

```bash
agent-search-gateway start
```

Check the Gateway socket from another terminal:

```bash
agent-search-gateway status
```

For detailed Gateway daemon tracing, use `agent-search-gateway start --debug` in the foreground terminal instead:

```bash
agent-search-gateway start --debug
```

### Upgrade or uninstall

For an upgrade, [back up and validate a copy](#provider-configuration-migration) before switching. Stop the foreground daemon with `agent-search-gateway stop` from another terminal and wait for the foreground process to exit. Stop any separate MCP server before changing its installation.

An old installation such as `12.0.0` sorts higher than every `0.x` release. An ordinary upgrade can leave it installed. Save your package, configuration and results together. After verifying the target on PyPI, replace the placeholder with its exact version and run `uv tool install --force 'agent-search-gateway==<published PEP 440 version>'` or `uv tool install --force 'agent-search-gateway[mcp]==<published PEP 440 version>'`. Check `agent-search-gateway --version` and follow that release’s migration guide before restarting. Keep the old configuration for rollback.

| Goal | Command |
|---|---|
| Upgrade within the installed source and version constraint | `uv tool upgrade agent-search-gateway` |
| Select a different pin, source or extra | `uv tool install '<complete new requirement>'` |
| Remove an exact PyPI pin and select the latest verified stable release | `uv tool install --upgrade agent-search-gateway` or `uv tool install --upgrade 'agent-search-gateway[mcp]'` |
| Uninstall the tool | `uv tool uninstall agent-search-gateway` |

An exact pin stays pinned on upgrade. Replace the placeholder with the full requirement from [Choose a source](#choose-a-source), including any extra. For Git, select a new tag explicitly. For a downloaded distribution, select the new file. A checkout install is non-editable and does not follow later source edits. Run `uv tool install --reinstall .` or `uv tool install --reinstall '.[mcp]'` from the checkout to refresh it.

Upgrade and uninstall preserve your configuration and saved results. Apply any manual [configuration changes](#version-matched-configuration), then run `doctor`, restart the foreground Gateway with `start` and check `status` in another terminal after an upgrade. Restart MCP separately if needed. Restarting clears daemon-local state, including the open access (OA) cache. The OA cache has no TTL. Successful DOI lookups and no-match results can become stale until eviction or restart.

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

This example shows a running daemon with two public providers.

```text
[ok] daemon running
Enabled public instances:
  provider="dblp" type=native instance="search_publ" interface=academic endpoint="search_publ"
  provider="decodo" type=native instance="search" interface=web endpoint="search"
  provider="decodo" type=native instance="scrape" interface=fetch endpoint="scrape"
Read-only snapshot. Restart after configuration changes. This list does not indicate health or remaining quota.
```

Status lists enabled `web`, `academic` and `fetch` instances in declaration order. Copy the exact provider and instance names for Search. Each provider has a type and each instance has an interface. Native rows add `endpoint`. LLM rows add `protocol`, `endpoint` and `model`. Agent rows add only a configured model, if present. These fields describe the binding. Only names are selectors. Fetch priority comes from configuration. Internal processing and OA resolution, disabled instances, credentials, URLs and options stay private. Choose non-sensitive aliases and model names because callers in the same trust domain can see them. A model name does not guarantee current access.

- A valid empty list adds `Enabled public instances: (none)` after the running line.
- A missing socket produces only `[info] daemon not running`.
- An older peer, invalid reply, exchange timeout or confirmed shutdown after connection adds `[info] provider list unavailable` after the running line. The CLI still exits 0 and advises checking versions and Agent switches. The enabled instances are unknown. MCP reports a tool error. A single incompatible LLM row invalidates the whole list in either upgrade direction. Follow the [migration steps](#provider-configuration-migration) to align the CLI, daemon and MCP server.

For a valid invocation, only `LIVE` exits 0. Every other classified state exits 1. The informational `[info]` prefix for `MISSING` still exits 1. All classified outcomes write to stdout and leave stderr empty. Unexpected internal exceptions produce only `[fail] status internal error` followed by a newline to stderr and exit code 1, without a normal status line or traceback. Cancellation and interruption propagate. Ordinary argparse usage errors for invalid syntax retain exit code 2.

Update scripts that match the entire output to handle multiple lines. For liveness, use exit codes instead of parsing human-readable wording. A timeout or inspection error does not prove that the Gateway has stopped, and refusal does not prove that a socket entry can safely be removed. `stop` with an absent Gateway still exits 0.

Diagnostic normalization folds whitespace and truncates the OS reason to 300 characters and the message body to 1000 characters; an empty reason uses `OS error`. It does not perform general secret-pattern redaction.

### Diagnostic migration

`doctor` no longer emits a Gateway socket status line. Run `agent-search-gateway status` separately wherever a script or operator previously relied on that line. This is an intentional compatibility-sensitive change to the documented doctor output: doctor reports configuration and dependency readiness, while status supplies the independent Gateway liveness exit code.

### MCP client setup

Use a command from the **CLI with MCP** column in the [installation table](#choose-a-source).

Run `agent-search-gateway start` in its own foreground process. Run the MCP server on the same host under the same trusted OS account so both use the default runtime paths. The daemon owns provider configuration and credentials. Its lifecycle is independent of MCP. Help and tool discovery work offline. Both transports expose `search`, `fetch` and `status`. Only Search and Fetch require a running daemon. With no socket, `status` succeeds with JSON text `{"running":false,"providers":{}}`. Starting or closing the MCP server never starts, stops, or restarts the daemon.

After upgrading from a two-tool server, restart the MCP server and refresh the client's tool list once. Later daemon restarts need no rediscovery. Call `status` again in the same session for the new provider list. There is no polling or automatic preflight.

| Client transport | Setup |
|---|---|
| STDIO (default) | Set the client’s command to `agent-search-gateway-mcp` and its arguments to `[]`. The client launches the process. To select STDIO explicitly, use `["--transport", "stdio"]`. |
| Streamable HTTP | Start `agent-search-gateway-mcp --transport streamable-http` in a separate process. Configure the client with the default URL `http://127.0.0.1:8765/mcp`. |

Remote clients receive the complete result text and need no access to local result paths. The gateway preserves the search JSONL (including an empty success) and returns Fetch text literally, even if it resembles a filename. The gateway does not truncate results, though a client's rendering or event-size limits may apply. See the [tool signatures and error contract](docs/public-interface.md#mcp-server).

Use the CLI and MCP only with callers in a single trust domain. They share cached bodies and paid provider quotas, and can submit any valid HTTP(S) URL directly. Which targets a provider can reach depends on the deployment and provider. Safety evaluates retrieved content after the request and provides no network-layer SSRF protection. Restarting clears the cache, so fetching the same URL again can incur fresh charges. Client cancellation, disconnection or exit can leave daemon work running. If execution outcome is unknown, do not retry automatically: another call can incur duplicate charges.

**Remote HTTP access.** Keep the backend on loopback and restrict access to a trusted reverse proxy or secure tunnel on the same host. That boundary must provide authentication, TLS and external access restrictions. Validate the external Host and any Origin **before** forwarding an approved backend Host and, if translation is necessary, its corresponding backend Origin. Never discard or rewrite an unvalidated Origin. The backend accepts only the loopback Hosts `127.0.0.1`, `localhost`, and `[::1]`, either with an explicit port or without one, with the matching `http://` Origins. DNS rebinding protection stays enabled even on a non-loopback bind, which emits a warning on stderr. Binding another address does not enable external hostnames, native authentication or tenant isolation.

### MCP request examples

Pass each JSON object as the named tool's arguments. Keep secrets out of inputs.

Call `status` for the current provider and instance names. This check is optional.

```json
{}
```

For broad discovery, call `search` with terms and a complete question about the same topic. Each compatible enabled Search instance can incur charges. Read the returned JSONL text directly. Snippets may be incomplete and generated results may be unverified.

```json
{"keywords":["graph neural networks","molecular properties"],"question":"How do graph neural networks predict molecular properties?"}
```

If dblp's `search_publ` instance is enabled, request up to five records from that instance alone.

```json
{"keywords":["graph neural networks"],"providers":{"dblp":[{"instance":"search_publ","extra_body":{"h":5}}]}}
```

If `decodo` has `fetch` enabled, call `fetch` directly with the following arguments to request main content if the gateway tries Decodo. A cache hit or another provider's success can avoid the call. Options cannot force Decodo or bypass safety checks.

```json
{"url":"https://example.org/","options":{"decodo":{"extra_body":{"main_content":true}}}}
```

## Configuration and runtime paths

`config.example.toml` contains a selection of supported providers. ZenRows, Decodo, DeepSeek, alphaXiv and Epochal are included as disabled, opt-in templates. Only ScrapingDog and ScrapeGraphAI remain supported but omitted from this template. Its request timeout is 180.0 seconds; the runtime fallback when that setting is omitted remains 30.0 seconds. Changes to the template do not rewrite an existing user configuration. The daemon loads configuration at startup; edit your existing file and restart it normally for changes to take effect.

The daemon reads:

```text
~/.config/agent-search-gateway-cli/config.toml
```

Runtime files are stored under:

```text
~/.cache/agent-search-gateway-cli/daemon.sock
~/.cache/agent-search-gateway-cli/results/
~/.cache/agent-search-gateway-cli/logs/debug.log
```

The results directory is created by the daemon as needed. The debug log is created only by `agent-search-gateway start --debug`; ordinary `start` does not create or append it.

Select a configured operation by **provider + instance**. The `interface` tells the Gateway how to use the result. A Native `endpoint` identifies the upstream operation within that provider. The adapter supplies the request path. For an MCP-only operation the endpoint identifies the upstream tool. For a shared REST/MCP operation such as You.com `search`, the selected credential determines the transport. The Gateway's own MCP tools remain `search`, `fetch` and `status`.

### Provider configuration migration

**Back up the working installation first.** Save the exact old package (including the MCP extra if used) together with a private copy of `~/.config/agent-search-gateway-cli/config.toml`. Record `asg --version` and the source or commit. Use the [guide for your installed version](#version-matched-configuration) to inventory each provider in the order the old parser actually resolved its endpoints and rows. Record the effective name, interface, enabled state, protocol, endpoint, model and options. Keep the Fetch order and all public and stage processing references and strategies. Keep credentials in their existing order and record only environment-variable names, never their values.

**Check every switch before restarting.** In v0.28.0 an omitted `enabled` meant `false`. In v0.29.0 it means `true`. An old Agent row with a name and interface can already look valid. The loader and `doctor` cannot identify it as old. Set `enabled = false` on every formerly inactive row, including Agent instances, to avoid unintended calls. Compare both enabled and disabled lists by interface, including internal `resolve` and `processing` instances that Status never shows.

**Edit a private copy.** Create a temporary home in your shell and edit only the copy in it. Neither the daemon nor `doctor` rewrites your file. Even empty legacy roots and mixed layouts are rejected.

```bash
review_home=$(mktemp -d) &&
  mkdir -p "$review_home/.config/agent-search-gateway-cli" &&
  cp "$HOME/.config/agent-search-gateway-cli/config.toml" "$review_home/.config/agent-search-gateway-cli/config.toml"
```

Write each instance’s previous effective `name` and `interface` explicitly. Preserve provider order and flatten the old endpoint groups in their original processing order so both Search expansion and Fetch priority stay stable. Names must be nonblank and unique across the provider, including disabled rows. References match case exactly. Keep zones, regions, contact references and limits. Enable at most one OA resolver.

Apply these changes even to disabled rows and backup credentials. Keep existing instance names, `fetch.order` and processing references when changing endpoints. There are no aliases for removed keys or automatic host fallback. Avoid global search and replace. Brave still uses `web_search`, Decodo still uses `scrape` and Exa Search still accepts `numResults`. Exa Fetch keeps `contents` and uses `POST /contents` with `urls` and `text = true`. Its `highlights` option does not select another endpoint.

| Before migration | Change to make |
|---|---|
| Native endpoint arrays such as `[[providers.tavily.search]]`, interface tables or older `web_providers`, `academic_providers` and `oa_resolvers` | Use one `[[providers.<name>.instances]]` row per operation. Write `endpoint = "search"` for Tavily Search. Find each supported `interface` in the [endpoint and cost reference](docs/provider-rate-limits.md#native-request-options-and-costs). Move `extra_body` to that row and remove unsupported placeholders. |
| Zhihu and Baidu Qianfan combined settings | Move each branch's options out of its wrapper. To preserve order, declare `zhihu_search` before `global_search` and `web_search` before `agentic_search`. Enable only the calls you want to pay for. |
| alphaXiv Academic | Declare `discover_papers` before `lookup_paper`. Move `difficulty` and `prioritize` only to discovery. Use `get_paper_content` for Fetch. |
| ZenRows | Change `endpoint = "scrape"` to `endpoint = "fetch"` in both `[[providers.zenrows.instances]]` rows. Keep the `web` and `fetch` names and interfaces. Remove [reserved query parameters](#zenrows-and-decodo) from credential URLs. |
| Context.dev Search | Change `endpoint = "web_search"` to `endpoint = "search"`. Keep `name = "web_search"`. Change `extra_body.numResults` to `extra_body.limit` in instance defaults and CLI/MCP request overrides. Use an integer from 1 to 100 or omit it for 10. Leave `web_scrape` unchanged. |
| Nimble | In each `[[providers.nimble.credentials]]` using the official `sdk.nimbleway.com` host, set the base to `https://api.nimbleway.com`. Keep custom gateways, path prefixes and the `search` and `extract` keys. |
| Antigravity | Move `command`, `timeout_seconds`, `pass_env`, `max_concurrency`, `min_interval_seconds` and `rate_limits` unchanged into the first `[[providers.antigravity.credentials]]`. Delete the old root fields. Keep `credential_strategy` on the provider and `model` on each instance. See [single and multiple credentials](#agent-search). |
| Valyu and Bright Data | Give each purpose a distinct `name` and `interface` on the shared endpoint (`search` and `request` respectively). Keep one credential array per provider. |
| LLM or Agent interface tables, `llm_providers`, `agent_providers` or per-call models | Use `[[providers.<name>.instances]]` for each model and option set. Keep `type = "llm"` on custom LLM providers. Move `protocol` to each LLM row, rename `api_endpoint` to `endpoint` there and remove both provider-level fields. |
| `web_providers.fetch_order` or string entries in `fetch.order` | Use objects with `provider` and optional `instance`. A provider alone expands to all its Fetch instances. |
| Flat Fetch options | Move fields into `options.<provider>.extra_body` or `options.<provider>.instances.<name>.extra_body`. |
| `fetch_llm` pool models and parameters | Move them to enabled `processing` instances. Reference each by provider and instance. See [both migrations](#fetch-llm-configuration-migration). |
| Search `interface` or `model` entries and family prefixes | Select by `instance` under the exact provider name. The gateway now preserves the original question, including leading and trailing whitespace. Keywords are still trimmed individually. |
| Status consumers | Read each provider's `type` and `instances`. Expect `protocol` and `endpoint` alongside each public LLM row's `interface` and `model`. Keep aliases and models safe to disclose. See the [public contract](docs/public-interface.md#named-instance-example). |

**Validate before switching.** Use a separate installation of the target version with its CLI on PATH. Check `asg --version` and supply the environment variables referenced by the copy. In the same shell, run the following check after editing. It can probe enabled open-webSearch health endpoints. It cannot detect unintended activation, confirm model access or verify the live home’s permissions.

```bash
HOME="$review_home" asg doctor
```

Resolve failures on the copy and repeat the inventory comparison. Check the [named example](#named-instance-example) for a previously implicit Agent switch and the [processing examples](#fetch-llm-configuration-migration) for older pool layouts. If your v0.28.0 pools already use `provider` and `instance`, keep those pairs intact. Confirm each still names an enabled processing row.

**Switch versions together.** Stop the old daemon with its own `asg stop`, wait for it to exit and stop the MCP server. Upgrade the daemon, CLI and MCP server together, then put the reviewed file at the normal path. In the normal home, verify `asg --version` and run `asg doctor`. Once it passes, run `asg start` in the foreground. Run `asg status` in a second terminal, restart MCP, refresh the tool list and call MCP `status`. Compare both public lists before sending paid requests. A running daemon with an unavailable list can indicate mismatched versions.

**Roll back as a unit.** Stop the new daemon and MCP server. Reinstall the saved package with the same extras, restore its original configuration and switch the CLI and MCP launch commands back to that installation. Verify the old version, run its doctor, start the daemon and check both Status results again. Keep the failed copy separate for diagnosis.

### Named instance example

This separate example enables ten instances, including paid calls. It assumes your existing credential arrays and connection settings for Tavily, Valyu, Jina and OpenAI. Replace `local_model` with an available model and configure the Antigravity CLI. Use these declarations in place of the corresponding template rows. The template has different names and enablement.

```toml
[[providers.tavily.instances]]
interface = "web"
endpoint = "search"
name = "fast"
enabled = true
extra_body.search_depth = "basic"

[[providers.tavily.instances]]
interface = "web"
endpoint = "search"
name = "deep"
enabled = true
extra_body.search_depth = "advanced"

[[providers.tavily.instances]]
interface = "fetch"
endpoint = "extract"
name = "basic"
enabled = true
extra_body.extract_depth = "basic"

[[providers.tavily.instances]]
interface = "fetch"
endpoint = "extract"
name = "advanced"
enabled = true
extra_body.extract_depth = "advanced"

[[providers.valyu.instances]]
endpoint = "search"
name = "general"
interface = "web"
enabled = true

[[providers.valyu.instances]]
endpoint = "search"
name = "papers"
interface = "academic"
enabled = true

[[providers.jina.instances]]
name = "reader"
interface = "fetch"
endpoint = "reader"
enabled = true

[providers.openai_main]
type = "llm"

[[providers.openai_main.instances]]
protocol = "openai"
endpoint = "chat_completions"
name = "papers"
interface = "academic"
model = "local_model"
enabled = true

[[providers.openai_main.instances]]
protocol = "openai"
endpoint = "chat_completions"
name = "processor"
interface = "processing"
model = "local_model"
enabled = true

[providers.antigravity]
credential_strategy = "round_robin"

[[providers.antigravity.credentials]]
command = "agy"
max_concurrency = 1

[[providers.antigravity.instances]]
interface = "web"
name = "general"
enabled = true

# Previously missing enabled, which kept this Agent off.
[[providers.antigravity.instances]]
name = "standby"
interface = "web"
enabled = false

[fetch]
order = [
  { provider = "tavily", instance = "basic" },
  { provider = "jina" },
  { provider = "tavily", instance = "advanced" },
]

[fetch_llm]
provider_strategy = "round_robin"

[[fetch_llm.providers]]
provider = "openai_main"
instance = "processor"
```

```bash
asg status
asg search --keywords retrieval evaluation --question '有哪些公开的检索评测方法？' --providers '{"tavily":[{"instance":"deep","extra_body":{"max_results":5}}],"valyu":[{"instance":"papers"}]}' --include-others
asg fetch https://example.org/article --options '{"tavily":{"extra_body":{"format":"markdown"},"instances":{"advanced":{"extra_body":{"format":"text"}}}}}'
```

Compare the [MCP inputs and Status result](docs/public-interface.md#named-instance-example). Search schedules Tavily `deep`, Valyu `papers`, OpenAI `papers` and Antigravity `general` in that order. Without `--include-others` only the first two run. Without `--providers` all six search instances can run, including `fast` and Valyu `general`. On a cold URL with all candidates ready, Fetch tries Tavily `basic` (Markdown), Jina `reader` and Tavily `advanced` (text) until one succeeds. Each attempt and each processing stage can incur a charge.

### HTTP provider proxies and TLS

Every Web, academic, OA resolver and LLM provider table accepts a strict boolean `use_proxy`, defaulting to `true`. With `true`, HTTPX uses the daemon's environment proxy settings (`HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`) and honors `NO_PROXY`. With `false`, that provider connects directly, while TLS certificate and hostname verification remain enabled. Both modes preserve the CA source: `SSL_CERT_FILE` takes precedence over `SSL_CERT_DIR`; without either, HTTPX uses its normal default CA bundle. See the [HTTPX environment](https://www.python-httpx.org/environment_variables/) and [TLS documentation](https://www.python-httpx.org/advanced/ssl/).

For example, the template sets `[providers.zhihu] use_proxy = false` and leaves Firecrawl, arXiv, the LLM provider and the OA resolver at `true`. Other HTTP providers accept the same field. This setting does not change external Agent subprocess networking; use the Agent's documented `pass_env` configuration for its environment.

### LLM protocols

Set `type = "llm"` on each custom provider and choose a `protocol` and `endpoint` pair for each instance. All credentials in its shared pool must support every enabled combination and model. In each credential entry, set `api_url` to the base URL and `api_key_env` to the name of an environment variable available to the daemon. The gateway appends the endpoint path.

| `protocol` | `endpoint` | Example `api_url` | Appended path | Authentication header |
|---|---|---|---|---|
| `openai` | `chat_completions` | `https://api.openai.com` | `/v1/chat/completions` | `Authorization` (Bearer) |
| `openai` | `responses` | `https://api.openai.com` | `/v1/responses` | `Authorization` (Bearer) |
| `anthropic` | `messages` | `https://api.anthropic.com` | `/v1/messages` | `x-api-key` |
| `gemini` | `interactions` | `https://generativelanguage.googleapis.com` | `/v1beta/interactions` | `x-goog-api-key` |

The active LLM example uses Chat Completions. To enable another endpoint, uncomment its alias, credential and Search invocation in [config.example.toml](config.example.toml). Select a model available to your account. For post-processing, declare a processing instance and reference it in the shared Fetch pool or a stage pool. To generate a body, enable a separate `fetch` instance. Each invocation supplies its own native options in `extra_body`. For Anthropic Messages, set a positive integer `max_tokens` on every invocation, for example `extra_body = { max_tokens = 8192 }`.

The commented examples show optional provider-hosted search tools. Keep the `tools` field to request one when the model supports it, or omit it for plain generation. Responses, Messages and Interactions use synchronous, single-turn calls and require a completed text result. Streaming, background polling, conversation continuation and client-executed tools are unsupported. Responses and Interactions always send `store = false`.

#### Mixed protocols in one pool

This complete example uses two Linkup endpoints. `standard` and `deep` share Search but have different depths. Only `standard` is active for Search until you change the switch. The `page` instance reads URLs. The LLM provider `relay` uses OpenAI Responses for Web Search and Anthropic Messages for internal processing. Replace the example relay URL and model IDs with ones your relay supports. Supply both named environment variables.

```toml
[providers.linkup]
credentials = [{api_url = "https://api.linkup.so", api_key_env = "LINKUP_API_KEY"}]

[[providers.linkup.instances]]
name = "standard"
interface = "web"
endpoint = "search"
extra_body.depth = "standard"

[[providers.linkup.instances]]
name = "deep"
interface = "web"
endpoint = "search"
extra_body.depth = "deep"
enabled = false

[[providers.linkup.instances]]
name = "page"
interface = "fetch"
endpoint = "fetch"

[providers.relay]
type = "llm"
credentials = [{api_url = "https://relay.example.org", api_key_env = "RELAY_KEY"}]

[[providers.relay.instances]]
name = "research"
interface = "web"
protocol = "openai"
endpoint = "responses"
model = "research-model"

[[providers.relay.instances]]
name = "review"
interface = "processing"
protocol = "anthropic"
endpoint = "messages"
model = "review-model"
extra_body.max_tokens = 8192

[fetch_llm]
providers = [{provider = "relay", instance = "review"}]
```

Any eligible member can serve either instance. Verify that every member supports both paths, authentication headers, models and options. The gateway does no capability discovery or routing by credential. If support differs, split the LLM provider into separate aliases with compatible credentials and update the processing references. Limits still apply across aliases that use the same key.

To run Linkup once, use `asg search --keywords retrieval --providers '{"linkup":[{"instance":"standard"}]}'`. After enabling `deep`, omitting `instance` can trigger two paid searches. For Fetch, the [named example](#named-instance-example) shows how an instance override wins over a provider override and configured defaults without changing priority.

### Credential pools, provider limits and input sizes

Each enabled or referenced Web, academic, OA and LLM provider uses a `credentials` array, even when authentication is not required. Keep `use_proxy` and provider-specific shared request options at the logical provider level. Configure `protocol`, `endpoint` and options on each LLM instance. Supply its model when enabled. List processing instance references in `[[fetch_llm.providers]]` or `[[fetch_llm.<stage>.providers]]`. TinyFish's two endpoint URLs belong to each credential. Bright Data's `search_zone` and `fetch_zone` may be shared provider defaults and overridden per credential. Put endpoint URLs, authentication environment references, and limits in each credential entry. For example, edit the existing Tavily configuration to use two members:

```toml
[providers.tavily]
credential_strategy = "round_robin" # or "fill_first"

[[providers.tavily.instances]]
name = "search"
interface = "web"
endpoint = "search"
enabled = true

[[providers.tavily.instances]]
name = "extract"
interface = "fetch"
endpoint = "extract"
enabled = true

[[providers.tavily.credentials]]
api_url = "https://api.tavily.com"
api_key_env = "TAVILY_API_KEY"
rate_limits = [{ requests = 100, period_seconds = 60 }]

[[providers.tavily.credentials]]
api_url = "https://api.tavily.com"
api_key_env = "TAVILY_API_KEY_SECOND"
# Leave limits unset for a different key with no static restrictions.
```

Members may use different compatible endpoint URLs. `round_robin` (the default) rotates among available members; `fill_first` prefers the first available member in array order. A logical operation runs the selected member's existing retry policy before switching to another unattempted member on terminal execution failure. Each member is tried at most once per logical operation, not once per physical HTTP attempt. A successful empty or partial response does not trigger fallback. HTTP 429 can delay later requests. The gateway does not track upstream balances.

**Breaking configuration migration:** replace old top-level provider endpoint/authentication/limit fields with a `[[providers.NAME.credentials]]` entry. Remove every `default_max_concurrency` setting; old layouts are rejected. If you want to retain the old inherited caps, explicitly copy their values into each applicable member. Omission now means unlimited, not an inherited default. No user configuration is rewritten automatically.

**Bright Data migration.** If a `[[providers.brightdata.credentials]]` entry uses `https://api.brightdata.com`, change only that entry's `api_url` to `https://ub.api.brightdata.com` and restart the foreground daemon. Keep the API key reference, Search and Fetch zones, enable flags, and rate and concurrency limits unchanged. Leave custom origins in place. The gateway uses each configured origin without automatically rewriting it or falling back to the old host.

In `[fetch]`, optionally set `order = [{ provider = "jina" }, { provider = "firecrawl" }, { provider = "tavily" }]`. Append unlisted enabled Fetch instances in declaration order. An explicit instance must be enabled. Duplicate or overlapping references fail. Priority applies among ready, URL-compatible candidates. This list leaves Search unchanged.

For each HTTP credential, optionally set `rate_limits` to an array of `{ requests = N, period_seconds = T }` windows. All configured windows and any `min_interval_seconds` between starts must permit each physical attempt, including retries and parallel endpoint calls. `max_concurrency` counts concurrent logical operations, holding capacity through retries. Each omitted limit is unrestricted. HTTPX has no active connection cap (20 idle keepalive connections per client). Upstream account and organization limits can still be shared between keys.

Within one daemon, **equal API key values share limits** across providers, environment variables, endpoints, interfaces and model calls. Anonymous members share by service name, except `open_websearch` instances, which share by normalized base URL. Members sharing a quota must agree on all three settings. Window order does not matter. An omitted limit conflicts with an explicit limit. HTTP 429 with a valid `Retry-After` extends the shared cooldown even on a final attempt or without static limits.

Each Fetch instance gets its own `[retry].request_timeout_seconds` selection budget. Initial member selection and the first rate permit share that budget. Subsequent attempts keep their normal rate-wait timeout. Execution, HTTP backoff and Judge run outside the selection budget. Fetch uses the first ready instance in priority order or waits if none is ready. A body rejected by Judge advances to the next instance. A Judge dependency failure stops processing.

The [provider rate reference](docs/provider-rate-limits.md) gives account and endpoint conditions, sources and optional configurations for all 40 unique Web, academic and OA service names. Some limits are unpublished. The count describes source coverage and does not certify live success. Edit your existing credential entries to adopt the settings that fit your account.

Under `[input_limits]`, `llm_request_body_bytes` defaults to **131072** for the complete serialized LLM JSON body, and `agent_prompt_bytes` defaults to **98304** for the single serialized Agent prompt argument. Both measure UTF-8 bytes. Token counts depend on the model. For oversized input the gateway keeps approximately 80% of the retained variable text from its head and 20% from its tail, with an omission marker. It preserves the system instructions, template and protected user focus. If the protected content and required framing cannot fit, preparation fails with `input_budget_unfit` before any send or spawn.

### Web provider capabilities

The 40 native providers expose 65 endpoints and 68 endpoint/interface combinations. Valyu supports Web and Academic Search plus Fetch. alphaXiv supports Academic Search and Fetch.

| Provider | Search | Fetch |
|---|---:|---:|
| Tavily | yes | yes |
| Firecrawl | yes | yes |
| Exa | yes | yes |
| Linkup | yes | yes |
| Brave | yes | no |
| AnySearch | yes | no |
| TinyFish | yes | yes |
| Parallel | yes | yes |
| Bright Data | yes | yes |
| Scrape.do | yes | yes |
| ZenRows | yes | yes |
| Decodo | yes | yes |
| ScrapingDog | yes | yes |
| ScrapeGraphAI | yes | yes |
| ScraperAPI | yes | yes |
| ScrapingAnt | no | yes |
| SerpApi | yes | no |
| Jina Reader | no | yes |
| Doubao | yes | yes |
| You.com | yes | yes |
| Keenable | yes | yes |
| open-webSearch | yes | yes |
| Nimble | yes | yes |
| Context.dev | yes | yes |
| Valyu | yes | yes |
| Apify | yes | yes |
| Yuanbao | yes | no |
| Zhihu | yes | no |
| Baidu Qianfan | yes | no |
| LangSearch | yes | no |
| DeepSeek | yes | yes |
| alphaXiv | no | yes |
| Epochal | yes | yes |

Parallel accepts Search `mode` values `turbo`, `fast`, `basic` or `advanced` in `extra_body`. Omitting `mode` leaves Parallel to choose `advanced`, which can cost more than the v0.22.0 sample’s `turbo`. The service chooses the result count unless you set `advanced_settings.max_results`. Results beyond ten can add charges. Search and Extract accept separate `advanced_settings.fetch_policy` objects in the `extra_body` of each `search` and `extract` row. Their optional fields are integer `max_age_seconds` (at least 600), numeric `timeout_seconds` and boolean `disable_cache_fallback`. The gateway omits each policy unless supplied. Extract always requests full content internally. Set `api_key_env` in each credential. See [provider options](#provider-options) for a nested override.

Jina Reader is a credential-free, fetch-only provider, so its configuration must omit `api_key_env`. Each actual Jina Reader request sends `X-No-Cache: true` to refresh Reader-side content. This does not bypass content already prepared by the gateway: a URL with a ready body still short-circuits before provider dispatch, and the gateway exposes no force-refresh option. Use `fetch.order` to give Jina priority when free-first behavior is desired.

All enabled instances of one provider use its ordered credential pool and cursor. LLM models and post-processing stages also use that pool.

#### ZenRows and Decodo

Both providers support independent Search and Fetch. ZenRows uses two `[[providers.zenrows.instances]]` (`endpoint = "fetch"`) rows with `name` and `interface` set to `web` or `fetch`. Decodo uses `search` and `scrape`. Both start disabled. Set `enabled = true` on the desired rows, supply the chosen environment variable and restart the daemon.

| Provider | Credential `api_url` | Example `api_key_env` | Example member limit |
|---|---|---|---|
| `zenrows` | `https://api.zenrows.com` | `ZENROWS_API_KEY` | `max_concurrency = 5` |
| `decodo` | `https://data.decodo.com` | `DECODO_API_KEY` | `rate_limits = [{ requests = 10, period_seconds = 1 }]` |

Use the origin without an API suffix; the adapter appends its endpoint paths. These environment names are examples resolved through `api_key_env`. Append another member to the provider's `credentials` array for additional keys, each with its own origin and optional limits. The existing provider-level `credential_strategy` and `use_proxy` settings apply.

Search returns URL/title/snippet metadata only. Use `asg search --keywords example --providers '{"zenrows":[{"instance":"web"}]}'` or `--providers '{"decodo":[{"instance":"search"}]}'` to select the Search provider. Fetch uses the enabled Fetch providers and `fetch.order`; enable Fetch only for the intended provider to isolate it. Both request native Markdown and use the existing Fetch pipeline. Google goto links may remain opaque under the shared URL handling policy.

Existing Decodo users must manually replace the legacy origin and Basic token with `https://data.decodo.com` and a Web Data API key for Bearer authentication, then restart the daemon. There is no automatic migration or legacy fallback. See the [migration guide](https://help.decodo.com/docs/web-data-api-migration-guide).

Decodo chooses the Search format per response. With `description` set to `First.` and `outline` set to `[" First. ", "", "First.", null, "Second."]`, a `search_results` row yields `First. Second.`. If the response has only legacy `organic` rows, the same row yields `First.`. Longer snippets can increase downstream input tokens without an extra request.

The template leaves both Decodo options commented out. To opt in, uncomment the desired setting on its `[[providers.decodo.instances]]` row (`search` for `limit`, `scrape` for `main_content`) and restart.

- `extra_body.limit = 20` requests up to 20 results on [updated Search](https://help.decodo.com/docs/web-data-api-search-introduction). The [range is 1–20](https://help.decodo.com/docs/web-data-api-search-parameters) and the upstream default is 10. `geo` takes precedence over `gl`. Updated Search ignores `page`, `locale`, `uule`, `url` and `input_encoding`. The gateway keeps protected fields locked and does not simulate pagination.
- `extra_body.main_content = true` asks [real-time universal Fetch](https://help.decodo.com/docs/web-data-api-scrape-parameters) to omit surrounding material. This is off by default. Filtering can remove navigation and useful links.

On 2026-12-23 the tested account returned eight `organic` rows and one 156-character Markdown Fetch, both HTTP 200. Only offline fixtures covered updated Search. The template shares 10 requests/s per key across both operations. Check [rates reviewed on 2026-12-23](docs/provider-rate-limits.md#native-request-options-and-costs) against your account.

ZenRows uses `GET /v1/` for both interfaces. Keep `apikey`, `url`, `extract` and `response_type` out of every credential URL query. The adapter supplies the key and the Google search URL with `extract=auto` for Web, or the target URL with `response_type=markdown` for Fetch. Neither output choice enables adaptive access. Set `mode=auto` separately to allow escalation, which can increase credit use. Do not combine it with `js_render` or `premium_proxy`, including endpoint query flags. Decodo uses the service’s proxy and rendering settings unless overridden. See [costs, time budgets and provider limits](docs/provider-rate-limits.md#zenrows-and-decodo-costs-and-time-budgets) and the [public interface](docs/public-interface.md#zenrows-and-decodo).

#### Enabling Nimble, Context.dev and Valyu

The examples start disabled. Set `enabled = true` on the desired instances. Nimble names them `search` and `extract`, Context.dev uses `web_search` and `web_scrape`, and Valyu exposes the `search` and `contents` endpoints. Valyu has two `search` rows named `web` and `academic`. Set the matching environment variables and restart the daemon.

Web Search returns metadata. To retrieve a page body, call `fetch` explicitly. The daemon tries enabled Fetch providers according to `fetch.order`, followed by unlisted enabled providers in declaration order. To use a single Fetch provider, enable Fetch only for that provider. The `--providers` selector applies to Search.

Nimble uses `https://api.nimbleway.com` for `POST /v2/search` and `POST /v2/extract`. Nimble Search leaves `search_depth` to the service unless you supply it. Its current `standard` depth costs more per successful paid search than v0.22.0’s `lite`, even though the gateway returns metadata only.

Valyu's standard Search may retrieve and charge for upstream content even when the gateway discards it. Explicit `response_length` and `max_num_results` settings bound individual requests. Web, Academic and Fetch share one local credential pool. The gateway limits attempts per key. The upstream account can still incur charges across keys.

Context.dev Search accepts queries of 1–500 characters. Keep `name = "web_search"` and set `endpoint = "search"` for `POST /v1/search`. Use `extra_body.limit` to request 1–100 results. Omitting it leaves the service default of 10. The `web_scrape` instance continues to use `POST /v1/web/scrape`. The adapter rejects queries outside this range before sending an HTTP request. When using `--providers '{"context_dev":[{"instance":"web_search"}]}'`, shorten an overlong query or select another enabled Search provider.

#### Enabling Apify Web Search and Web Fetch

In `[providers.apify]`, set `enabled = true` on the desired `web_search` or `web_fetch` instances. The example disables both. Set `APIFY_API_TOKEN` in the daemon's environment, then run `agent-search-gateway stop` and `agent-search-gateway start` to reload the configuration.

```bash
agent-search-gateway search --keywords "example" --providers '{"apify":[{"instance":"web_search"}]}'
agent-search-gateway fetch https://example.org/
```

Search discovers URLs, titles and snippets. To retrieve a body, call `fetch` on a discovered URL or directly on a known URL. The daemon chooses among enabled Fetch providers using `fetch.order`. Enable Fetch only for Apify to require it. An accepted Markdown candidate follows the gateway's usual content judgment and safety checks.

Each Apify credential specifies two complete synchronous endpoints. Search posts `{"query":"example"}` to `search_api_url`. Fetch posts `{"url":"https://example.org/","formats":["markdown"]}` to `fetch_api_url`. Both receive the member's Bearer token, so use trusted HTTPS endpoints for remote services. Plain HTTP exposes the credential to anyone who can observe the connection. Use it only when you independently protect the entire route, including any proxy.

Apify can charge for converting a target error page or for running an Actor again after its response is lost. The shared `[retry]` setting `max_attempts = 1` limits each credential to one HTTP attempt and applies gateway-wide. Additional Apify credentials can still start another Actor run through fallback. Check your account allowances before setting a member rate or concurrency limit. [Actor sources and rate reference](docs/provider-rate-limits.md)

#### DeepSeek Search and Fetch

The [example](config.example.toml) uses native DeepSeek with both operations disabled. Each `[[providers.deepseek.credentials]]` member selects a route with two settings.

| Route | `api_url` | `api_key_env` |
|---|---|---|
| Native (default) | `https://api.deepseek.com` | `DEEPSEEK_API_KEY` |
| Vercel AI Gateway (trial) | `https://ai-gateway.vercel.sh` | `AI_GATEWAY_API_KEY` |

> **Use Vercel only for trials with public, non-sensitive data.** Vercel and its model providers may receive prompts, queries, URLs and tool output. NVIDIA logs inputs and outputs on fallback. Keep production and business-critical workloads off this route. Tools and model tokens can incur [separate charges](docs/provider-rate-limits.md#vercel-ai-gateway-trial).

1. Upgrade the gateway before switching. To try Vercel, replace both settings in the existing member. Keep only one pair of values. A Vercel-only member needs no native DeepSeek key.
2. In `[providers.deepseek]`, set `enabled = true` on the desired `search` and `fetch` rows. Keep [Fetch post-processing](#fetch-llm-configuration-migration) configured separately.
3. Set the chosen environment variable and run `agent-search-gateway doctor`. Fix any errors before restarting. If the daemon is running, run `agent-search-gateway stop` in another terminal and wait for the foreground process to exit. Then run `agent-search-gateway start`. To switch back, restore both native values, supply the native key and repeat this step.

```bash
agent-search-gateway search --keywords example --providers '{"deepseek":[{"instance":"search"}]}'
agent-search-gateway fetch https://example.org/
```

Search accepts 1–128 characters after trimming. The `summary` or fallback snippet supplies metadata. Search never starts Fetch. Fetch follows `fetch.order` across enabled providers. Enable Fetch only for DeepSeek to isolate it. DeepSeek accepts normalized URLs of at most 8192 characters without userinfo. Markdown candidates still pass through Judge and Safety.

Native members append `/v1/tools/search` or `/v1/tools/fetch` to the base URL, preserving path prefixes. Use the exact HTTPS origin above for Vercel. Both routes retain `credential_strategy`, `use_proxy` and the [shared per-key limits](docs/provider-rate-limits.md#deepseek-rate-limits-and-billing).

For [Vercel diagnostics](docs/public-interface.md#diagnosing-vercel-requests), use `agent-search-gateway start --debug` in step 3. If the daemon is running, stop it and wait for it to exit before starting it with `--debug`. A `vercel_model_failed` warning can accompany a successful fallback. Check `vercel_tool_failed` for unusable tool results.

#### alphaXiv paper search and Fetch

Enable the desired instances in [config.example.toml](config.example.toml) or copy its table and credentials into your configuration. All three instances start disabled. Each credential uses the **full MCP endpoint** `https://api.alphaxiv.org/mcp/v1` and an `api_key_env` such as `ALPHAXIV_API_KEY`. Supply the key to the daemon, run `asg doctor` and restart the daemon. All three instances share one credential pool and can spend the same [account allowance](docs/provider-rate-limits.md#alphaxiv-and-epochal-usage).

| Operation | Table | What to set |
|---|---|---|
| Paper discovery | `[[providers.alphaxiv.instances]]` (`endpoint = "discover_papers"`) | Set `enabled = true` and keep `extra_body.difficulty = 5`. A configured value from 1 to 10 is required, even with a request override. |
| Paper lookup | `[[providers.alphaxiv.instances]]` (`endpoint = "lookup_paper"`) | Set `enabled = true` for keyword lookup. |
| Paper Fetch | `[[providers.alphaxiv.instances]]` (`endpoint = "get_paper_content"`) | Set `enabled = true`. Fetch needs no discovery settings. |

```bash
asg search --keywords DDPM --providers '{"alphaxiv":[{"instance":"lookup_paper"}]}'
asg search --keywords RAG 'open-domain QA' --question 'Which RAG methods improve open-domain QA?' --providers '{"alphaxiv":[{"instance":"discover_papers","extra_body":{"difficulty":5}},{"instance":"lookup_paper"}]}'
asg fetch https://arxiv.org/abs/1706.03762
```

The first command looks up one named target. The second looks up `RAG open-domain QA` and concurrently runs discovery with two intact terms and the question. A question alone skips alphaXiv. Discovery uses assistant quota. Try difficulty 3 for a narrow question, 5 for general discovery or 8 for broader work. Higher effort can take longer. Only discovery uses these options. See [priorities and publication dates](docs/public-interface.md#alphaxiv-paper-search-and-fetch).

The last command works without a prior Search. On a cache miss, alphaXiv can read extracted full text from arXiv abstract and PDF links and alphaXiv abstract links. Use a direct paper URL with no query string. Discovery links can include query parameters. Search retains these links, but alphaXiv Fetch skips them. To prefer it over Epochal, edit the existing `[fetch]` table.

```toml
[fetch]
order = [{provider = "alphaxiv"}, {provider = "epochal"}]
```

The scheduler picks the first eligible provider with available capacity. Unlisted enabled providers follow in declaration order. A ready body avoids a new call. To isolate a Fetch, enable Fetch only for the intended provider.

#### Epochal Live Search and Fetch

Epochal currently [accepts requests only from the United States](https://docs.epochal.com/docs/resources/errors#outside-the-united-states). A daemon connecting from elsewhere gets HTTP 403 even with a valid key.

In `[providers.epochal]`, set `enabled = true` on the desired `search` and `fetch` rows. Both start disabled. Use the **origin** `https://api.epochal.com` as the credential’s `api_url`. The adapter appends `/v1/search` or `/v1/fetch`. Supply the variable named by `api_key_env` (the sample uses `EPOCHAL_API_KEY`) to the daemon and restart it. Explicitly set its value to `keyless` only if you want the limited shared service. A missing value fails activation.

```bash
asg search --question 'Which datasets cover battery recycling?' --providers '{"epochal":[{"instance":"search","extra_body":{"num_results":10}}]}'
asg fetch https://example.org/ --options '{"epochal":{"extra_body":{"max_characters":100000}}}'
```

Search uses the question when supplied, otherwise the joined keywords. It returns metadata only. More than 10 results can cost more. Shorten snippets with `max_snippet_characters` to save context. Fetch requests Markdown. A character cap may truncate the page. `--options` applies only if the scheduler selects Epochal and cannot force a refresh. Epochal may store and reuse page copies. Check [pricing, keyless caps and retention](docs/provider-rate-limits.md#alphaxiv-and-epochal-usage) before sending sensitive URLs.

#### Using a third-party Actor with an existing adapter

Check each operation against the adapter's HTTP method, final URL (including appended paths and query parameters), authentication, request body, response fields and error handling. An Apify-compatible Search response contains a `results` array with a `url` and optional `title` and `snippet` per hit. Fetch must return the original `url`, an integer 2xx `fetch.httpStatusCode` and nonblank top-level `markdown`. A top-level non-null `error` or a failed target status rejects the response even if the Actor returns HTTP 200.

If the contract matches, edit the corresponding credential member and set `api_key_env` to the daemon environment variable for the replacement service. For example, Nimble uses one `api_url` and appends `/v2/search` or `/v2/extract`. Apify takes separate `search_api_url` and `fetch_api_url` values and posts to each as configured. An Actor that returns a run ID and requires polling or a dataset read needs a dedicated adapter and tests, as does any service with a different wire contract.

#### Firecrawl search and explicit fetch

Firecrawl Web search requests Web metadata (URLs, titles and descriptions/highlights), without `scrapeOptions`. Search does not fetch or cache page bodies, including unexpected bodies returned upstream. An explicit `fetch` calls Scrape with the configured formats and parsers when Firecrawl handles the request. Search and Fetch remain separately billable upstream operations.

The gateway keeps Search web-only and reserves `sources` and `scrapeOptions`. Set `limit` and `highlights` on the `[[providers.firecrawl.instances]]` row with `endpoint = "search"`. Set `formats` and `parsers` on the row with `endpoint = "scrape"`. The gateway omits each field unless configured on that instance or supplied per call.

| Optional field | Accepted values |
|---|---|
| `extra_body.limit` | Integer from 1 through 100, excluding booleans |
| `extra_body.highlights` | Boolean |
| `extra_body.formats` | Nonempty list of unique `"markdown"` and/or `"rawHtml"` strings |
| `extra_body.parsers` | List of unique `"pdf"` and/or `"image"` strings, possibly empty |

**Check PDF costs before upgrading.** Omission currently enables both PDF text extraction and image OCR upstream. Use `["pdf"]` or `["image"]` for one parser, or `[]` to disable both as in v0.22.0. Images may fail without OCR. Firecrawl charges one credit per PDF page with parsing enabled. With parsing off it charges one per file up to 10 MB and one per page above that size. A base64-only PDF cannot supply usable text and can trigger another billable Fetch attempt. Check the [dated supplier terms](docs/provider-rate-limits.md#native-request-options-and-costs) against your plan.

#### Doubao, You.com, Keenable, and open-webSearch

These four examples are disabled by default. Set `enabled = true` in each
corresponding instance row in [the template](config.example.toml) to enable
each capability independently. The REST configurations below use an API root;
their adapters add the Search or Fetch path. You.com's free MCP alternative
uses the complete endpoint shown below, without appending a REST path. Existing
timeout and retry settings in `[retry]` and credential `max_concurrency` continue
to apply.

| Provider name | API root | Credential or service prerequisite |
|---|---|---|
| `doubao` | `https://open.feedcoopapi.com/search_api` | `api_key_env = "DOUBAO_API_KEY"`; Fetch requires a pay-as-you-go Key with Fetch permission. |
| `youcom` | `https://ydc-index.io` | `api_key_env = "YDC_API_KEY"`; the official Contents endpoint is a separate API call with separate billing and the appropriate Contents scope. |
| `keenable` | `https://api.keenable.ai` | `api_key_env = "KEENABLE_API_KEY"`; only the keyed API is used. Omitting `live` does not guarantee the upstream avoids real-time charges. |
| `open_websearch` | `http://127.0.0.1:3210` | Omit `api_key_env`; run your own open-webSearch HTTP daemon before enabling it. |

For You.com, choose either the existing keyed REST configuration or free MCP.
Replace the entire existing `[providers.youcom]` table and its credentials array with this free
alternative; do not append a duplicate table:

```toml
[providers.youcom]

[[providers.youcom.credentials]]
api_url = "https://api.you.com/mcp/free"
# No static limits configured. Anonymous members share the service's 429 cooldown.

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

Omit `api_key_env` from the free MCP member. An existing `YDC_API_KEY` environment variable may
remain; it is not automatically used without `api_key_env`. Explicit credentials
on the free endpoint are rejected before HTTP. REST still uses its configured root
and key; Fetch calls the separate `/v1/contents` API with its existing billing and
permission requirements. The free endpoint uses the same `youcom` provider and
independent capability switches.

As of 2026-11-21, [You.com's MCP documentation](https://you.com/docs/agents/mcp-server)
publishes 100 free queries per day; this external quota may change. Local
`rate_limits` are not a remaining-balance meter or a daily quota ledger shared
across processes. The existing REST 10 QPS example is not an official MCP limit.
Free MCP failures follow existing Search fan-out and Fetch fallback through other
configured providers, without switching to paid You.com REST unless you explicitly configure a REST member in the same pool. Mixed REST/MCP members follow the configured selection strategy; round_robin can select REST even before any MCP failure.
See the [free MCP guide](docs/youcom-free-mcp.md) and
[replacement fragment](config.youcom-free.fragment.toml) for configuration and checks.
No new provider name, mode, SDK, or MCP service deployment is required.

The `open_websearch` daemon determines which engines are available. To select
two engines, edit the existing Search instance and set `enabled = true` when ready.

```toml
[providers.open_websearch]
[[providers.open_websearch.instances]]
name = "search"
interface = "web"
endpoint = "search"
enabled = false
extra_body.engines = ["bing", "duckduckgo"]

[[providers.open_websearch.instances]]
name = "fetch_web"
interface = "fetch"
endpoint = "fetch_web"
enabled = false

[[providers.open_websearch.credentials]]
api_url = "http://127.0.0.1:3210"
```

The gateway makes one daemon Search request. The list above sends only `engines`
alongside the query. An omitted `limit` leaves the shared budget to the daemon
(currently 10 results). Set `limit` independently with or without an engine list.
A shared budget cannot guarantee hits from each engine. Omit both fields to use
the daemon's default engine and budget.

The daemon's `ALLOWED_SEARCH_ENGINES` must allow the selected names. Filtering can
remove requested engines; if all are filtered, the daemon may fall back to its
default. `DEFAULT_SEARCH_ENGINE` selects one default engine, not a list. Actual
availability depends on daemon version, network access, and its allowlist.
Duplicate entries consume the shared budget; the example has no duplicates.
`linuxdo` is currently unavailable and is omitted from the example. The gateway
does not enumerate, discover, or schedule child engines, or manage daemon lifecycle.

A valid daemon response can contain `partialFailures`; diagnostics retain only a
safe marker and count. A provider-level PASS does not prove every engine succeeded.
The response's `data.engines` is the parsed/filtered request list, not a success
list. Matching that list with no partial failures still does not prove that every
engine succeeded; `results[*].engine` confirms only the engines with observed hits.

Use `asg search --keywords query --providers '{"open_websearch":[{"instance":"search"}]}'` for that Search instance.
To isolate `fetch`, use a temporary configuration with only that Fetch provider enabled
or the opt-in adapter checks below.

#### Baidu Qianfan

Enable either Baidu Qianfan endpoint independently. To use both, add this block or edit the existing rows.

```toml
[providers.baiduqianfan]
[[providers.baiduqianfan.instances]]
name = "web_search"
interface = "web"
endpoint = "web_search"
enabled = true

[[providers.baiduqianfan.instances]]
name = "agentic_search"
interface = "web"
endpoint = "agentic_search"
enabled = true

[[providers.baiduqianfan.credentials]]
api_url = "https://qianfan.baidubce.com"
api_key_env = "BAIDUQIANFAN_API_KEY"
rate_limits = [{ requests = 3, period_seconds = 1 }]
```

Export `BAIDUQIANFAN_API_KEY` in the daemon environment and restart the daemon.
Selecting both instances schedules two logical calls, one per API.
Retries add physical attempts, and both APIs share the configured 3/1s local
window. Other clients can consume the same upstream allowance, so the local
limit cannot guarantee free billing quotas or prevent charges.

Web Search supplies summaries only. Agentic Search can naturally return web-page `raw_content`; Search retains that candidate without cheap_check, Judge, Clean, or Safety. The first explicit Fetch judges it, cleans raw-only content if needed, and checks safety. Media results retain an HTTP(S) link, title, and snippet; the gateway does not
download or transcribe media.

#### LangSearch

LangSearch sends neither `count` nor `contents` unless supplied. The service currently defaults to 10 results. Larger result sets can consume more tokens.
Results contain URLs, titles and snippets. Use the gateway's explicit Fetch command
to retrieve a page body through an enabled Fetch provider.

The example disables LangSearch by default. Copy its `[providers.langsearch]`
and credential blocks into your configuration if needed, set `enabled = true` on `[[providers.langsearch.instances]]` (`endpoint = "web_search"`),
export `LANGSEARCH_API_KEY` in the daemon environment, then restart the daemon.
LangSearch supports the existing `credential_strategy` and `use_proxy` settings.

The example limits each credential member to five requests per second. Check your
account's actual rate before enabling multiple members. API keys and MCP clients
on the same account share its quota. Local request windows count requests and
cannot enforce upstream tokens per minute (TPM) or tokens per day (TPD).
If a 429 reflects exhausted daily quota, short retries can continue to fail until
the quota resets.

#### Enabling Zhihu and Yuanbao

Existing user configurations are not automatically updated when the package or template changes. To enable the new search providers, add the following blocks to `~/.config/agent-search-gateway-cli/config.toml` if they are absent, or edit their existing blocks:

```toml
[providers.yuanbao]
[[providers.yuanbao.instances]]
name = "search_pro"
interface = "web"
endpoint = "search_pro"
enabled = true

[[providers.yuanbao.credentials]]
api_url = "https://api.wsa.cloud.tencent.com"
api_key_env = "YUANBAO_API_KEY"

[providers.zhihu]
use_proxy = false
[[providers.zhihu.instances]]
name = "zhihu_search"
interface = "web"
endpoint = "zhihu_search"
enabled = true

[[providers.zhihu.instances]]
name = "global_search"
interface = "web"
endpoint = "global_search"
enabled = true

[[providers.zhihu.credentials]]
api_url = "https://developer.zhihu.com"
api_key_env = "ZHIHU_ACCESS_SECRET"
```

`api_key_env` names the environment variable holding each credential in the daemon environment. `YUANBAO_API_KEY` and `ZHIHU_ACCESS_SECRET` are example names selected by this configuration; the adapters do not hardcode them. Export the named variables and restart the daemon after updating the configuration.

Zhihu's `zhihu_search` and `global_search` instances call `/api/v1/content/zhihu_search` and `/api/v1/content/global_search` independently. Omitting `instance` can schedule both concurrently and consume both quotas. Retries add requests. A successful sibling, even an empty batch, survives an ordinary failure.

Yuanbao sends a direct `POST /SearchPro` request authenticated with a Tencent service API key; it does not use a Tencent SDK or request signing. Its `content` and `passage` fields supply search summaries, not fetched page bodies. URLs admitted from these results remain eligible for a later `fetch` through an enabled Fetch provider. Keep both `api_url` values as base URLs; the adapters append the API paths.

After enabling the providers, select either one for an individual request:

```bash
agent-search-gateway search --keywords "query" --providers '{"zhihu":[{"instance":"zhihu_search"}]}'
agent-search-gateway search --keywords "query" --providers '{"yuanbao":[{"instance":"search_pro"}]}'
```

#### TinyFish endpoint migration

TinyFish uses separate public Search and Fetch services. In an existing `~/.config/agent-search-gateway-cli/config.toml`, replace the legacy `https://api.tinyfish.ai/search` and `https://api.tinyfish.ai/fetch` values with the following endpoints:

```toml
[providers.tinyfish]

[[providers.tinyfish.credentials]]
search_api_url = "https://api.search.tinyfish.ai"
fetch_api_url = "https://api.fetch.tinyfish.ai"
```

Edit these two keys in each existing TinyFish credential entry; keep its authentication reference and provider enable flags unchanged. Upgrading the package or changing `config.example.toml` does not update an existing user configuration. Restart the daemon after updating its configuration. Deliberately configured custom endpoints remain supported and are not automatically rewritten.

#### Known provider limitations

Bright Data SERP Search has also occasionally returned HTTP 200 responses followed by JSON parsing failures. The cause remains unconfirmed. If this occurs, retry the search or choose another provider. This release documents the observation without fixing it or adding JSON-parse retries. This is a separate known limitation from the response-header checks described under DEBUG tracing.

ScraperAPI (`scraperapi`) and Scrape.do (`scrape_do`) can return Google `google.com/goto` wrapper URLs in organic search results; [issue #74](https://github.com/Dingxingdi/agent-search-gateway/issues/74) documents the observed limitation. At the shared Web provider entry point, the gateway unwraps absolute HTTP(S) URLs whose hostname is exactly `google.com` or `www.google.com`, path is exactly `/goto`, and query contains exactly one `url` parameter with a valid HTTP(S) destination. It decodes that query value once, before normal URL normalization, deduplication, and admission of any naturally supplied body candidate, so later `fetch` uses the destination identity.

A recognized wrapper with a missing, duplicate, empty, malformed, or unsafe destination is discarded individually. Unknown URL shapes, including unsupported opaque formats outside this rule, pass through unchanged to the existing URL rules. The gateway does not follow network redirects, recursively unwrap destinations, or decode opaque tokens. This shared rule covers matching links from every Web provider; it does not rewrite LLM, Agent, or academic URLs, migrate previously admitted URLs, or establish that a particular provider has returned this shape in a live test.

If unsupported wrapper formats affect your results, set `enabled = false` on `[[providers.scraperapi.instances]]` (`endpoint = "google_search"`) and `[[providers.scrape_do.instances]]` (`endpoint = "google_search"`). Their independent `scrape` instances may remain enabled.

## Provider options

Set defaults per operation in TOML. For Search, supply native fields in each invocation’s `extra_body`. For Fetch, supply an alias map in CLI `--options` or MCP `options`. Keep the API’s field names and nesting. Before upgrading, [review omitted settings and restore selected v0.22.0 values](#migrating-provider-request-options).

### Setting defaults

Edit the matching rows in [config.example.toml](config.example.toml) or your own configuration. Keep the parent provider definitions and credentials. Preserve custom enable flags and replace the processing pool reference in place. Never append duplicate rows.

```toml
[[providers.parallel.instances]]
name = "search"
interface = "web"
endpoint = "search"
enabled = true
extra_body.mode = "turbo"
extra_body.advanced_settings.fetch_policy = { max_age_seconds = 3600, timeout_seconds = 15 }

[[providers.semantic_scholar.instances]]
name = "paper_search"
interface = "academic"
endpoint = "paper_search"
enabled = true
extra_body.limit = 20

[[providers.unpaywall.instances]]
name = "doi"
interface = "resolve"
endpoint = "doi"
enabled = false

[[providers.openai_main.instances]]
name = "web"
protocol = "openai"
endpoint = "chat_completions"
interface = "web"
enabled = true
model = "gpt-4o-mini"
extra_body = { temperature = 0.3 }

[[providers.openai_main.instances]]
name = "processing"
protocol = "openai"
endpoint = "chat_completions"
interface = "processing"
enabled = true
model = "gpt-4o-mini"
extra_body = { temperature = 0 }

[[fetch_llm.providers]]
provider = "openai_main"
instance = "processing"
```

Each row has independent `extra_body` defaults. Keep these fields out of credential entries. Valyu and alphaXiv use one credential pool each. alphaXiv accepts no Fetch tuning.

OA resolution and Fetch LLM stages are **configuration only**. Unpaywall uses the `doi` instance's `extra_body` on a normalized DOI cache miss. Its contact email comes from a credential. Bind processing defaults to a [processing instance](#fetch-llm-configuration-migration). Agent instances accept no native options.

### Overriding one request

Pass one JSON object to `--providers` for Search or `--options` for Fetch. These commands assume the named services are enabled. The second can call **all eligible sources**, including academic providers.

```bash
asg search --keywords retrieval --providers '{"parallel":[{"instance":"search","extra_body":{"objective":"Find benchmark reports","advanced_settings":{"fetch_policy":{"timeout_seconds":8}}}}]}'
asg search --keywords retrieval --providers '{"parallel":[{"instance":"search","extra_body":{"mode":"fast"}}],"tavily":[{"instance":"search","extra_body":{"max_results":5}}]}' --include-others
asg search --keywords retrieval --providers '{"semantic_scholar":[{"instance":"paper_search","extra_body":{"year":"2024-2025","limit":5}}]}'
asg search --question retrieval --providers '{"openai_main":[{"instance":"web","extra_body":{"temperature":0.2}}]}'
asg fetch https://example.org/ --options '{"firecrawl":{"extra_body":{"parsers":["pdf"]}}}'
```

The first command sends Parallel the original query in `search_queries` and adds an `objective`. It changes only `timeout_seconds` within the policy, from 15 to 8. The sibling `max_age_seconds` stays 3600 and `mode` stays `turbo`. Semantic Scholar gets its own year filter and a limit of 5. The next unmodified call uses 20. Without that TOML setting the gateway sends no limit, so the service chooses the page size.

For MCP, call `search` with these arguments for the first example.

```json
{
  "keywords": ["retrieval"],
  "providers": {
    "parallel":[{"instance":"search", "extra_body": {
      "objective": "Find benchmark reports",
      "advanced_settings": {"fetch_policy": {"timeout_seconds": 8}}
    }}]
  }
}
```

The last command calls `fetch` with a provider map.

```json
{
  "url": "https://example.org/",
  "options": {"firecrawl": {"extra_body": {"parsers": ["pdf"]}}}
}
```

### Choosing targets and merging fields

- Each Search entry selects an optional `instance`. Only native and LLM instances accept `extra_body`. Each call starts from independent defaults.
- Fetch applies `options.<provider>.extra_body` to all its enabled Fetch instances, then `options.<provider>.instances.<name>.extra_body` to that instance alone. Each layer must be valid for every target before cache lookup. Neither layer changes priority.
- For Baidu Qianfan and Zhihu, put options directly on the matching endpoint row or in a named entry. Each selected endpoint has its own request and cost.
- A You.com pool can mix REST and free MCP. Choose fields compatible with **every** eligible member. The same fields go into the REST body or MCP tool arguments on fallback. The RPC envelope and credentials stay under gateway control.

**Precedence.** Start with the configured operation. Apply each Search entry or Fetch alias independently. The gateway omits optional fields absent from both layers. Objects merge recursively. Arrays replace whole arrays. Scalars, including `false`, `0` and empty strings, replace earlier values when valid. Omission preserves earlier fields. An empty object leaves an existing object unchanged. JSON `null` is a literal where supported. There is no deletion operator or cross-provider translation.

Core inputs stay separate. Options cannot set the query, target URLs, DOI, model, prompt, credentials, endpoint, headers, proxy, scheduling or required response shape. A protected field also reserves its descendants. Replacing its enclosing object with a scalar, list or null fails. For example, Parallel Fetch accepts `advanced_settings.fetch_policy` alongside the gateway's fixed `advanced_settings.full_content`.

### When an override takes effect

**Fetch accepts a map only.** It has no provider selector or refresh guarantee. A map is checked against all enabled Fetch candidates before cache lookup. Only an attempted provider uses its own fields. Retries within it keep those fields. A fallback provider uses its own options and may return different content.

The cache key remains the normalized URL. A stored candidate, a ready body or an `unavailable` record can avoid any provider call. Concurrent Fetch requests with the same normalized URL and normalized focus share work. Focus is trimmed and a blank focus counts as absent. Only the leader's options reach providers, even if another caller supplied different valid values. Different focuses can reuse the same body.

Local validation checks every target before dispatch. The upstream API can still reject an unfamiliar or unsupported field. Other successful providers can yield partial search results, and Fetch can fall back. Check upstream support and billing. Options can change cost and do not guarantee fresh content.

### Input limits and privacy

Use nonblank string keys and finite JSON values. TOML dates and times are invalid here. Supply `--providers` or Fetch `--options` at most once. The gateway rejects duplicate keys where it parses raw JSON or TOML. MCP can only check the object its SDK supplies.

Each native object allows 32 levels of objects and arrays, counting its root as level 1 and excluding any alias map. The encoded daemon request, including options, must fit in 1 MiB before the newline. For HTTPX query parameters use supported non-null scalars. The limit is 65,536 characters for a constructed URL or 65,536 bytes for separately encoded parameters. Static endpoint query bindings are preserved and cannot be overridden. LLM body limits apply separately after merging.

**Keep secrets out of requests.** Providers receive accepted fields. CLI arguments, including option values, can appear in shell history and process lists. Use the credential settings for authentication. The gateway suppresses body previews for private overrides. Results remain visible and separately enabled HTTPX INFO logging can expose query URLs.

### Provider options migration

**Breaking change in v0.21.0.** Move the following 11 settings by hand in `~/.config/agent-search-gateway-cli/config.toml`. Match the endpoint column against `endpoint` in `[[providers.<name>.instances]]` and set the listed field on that row. Keep your values and the exact casing. Remove each old key or subtable, even on disabled providers. The gateway rejects old locations, including files containing both spellings. Upgrades never rewrite the file.

| Provider table | Removed path | Endpoint | Instance field | If omitted in v0.21.0 and v0.22.0 |
|---|---|---|---|---|
| `providers.parallel` | `mode` | `search` | `extra_body.mode` | Send no mode |
| `providers.parallel` | `search_fetch_policy` | `search` | `extra_body.advanced_settings.fetch_policy` | Send no Search policy |
| `providers.parallel` | `extract_fetch_policy` | `extract` | `extra_body.advanced_settings.fetch_policy` | Send no Extract policy and keep full content |
| `providers.firecrawl` | `search_limit` | `search` | `extra_body.limit` | `10` |
| `providers.firecrawl` | `search_highlights` | `search` | `extra_body.highlights` | `true` |
| `providers.firecrawl` | `scrape_formats` | `scrape` | `extra_body.formats` | `["markdown"]` |
| `providers.firecrawl` | `scrape_parsers` | `scrape` | `extra_body.parsers` | `[]` |
| `providers.open_websearch` | `engines` | `search` | `extra_body.engines` | Send no engines or implicit limit |
| `providers.arxiv` | `max_results` | `query` | `extra_body.max_results` | `10` |
| `providers.arxiv` | `sort_by` | `query` | `extra_body.sortBy` | `"relevance"` |
| `providers.arxiv` | `sort_order` | `query` | `extra_body.sortOrder` | `"descending"` |

For example, put `extra_body.mode` on the `[[providers.parallel.instances]]` row with `endpoint = "search"`. Keep arXiv `query_fields` and common Bright Data zones on the provider. The last column records historical behavior.

## Migrating provider request options

**Breaking change in v0.23.0.** The gateway now sends an optional Web, academic or open-access (OA) field only if you supply it. Review omitted settings before upgrading. A provider may return a different number of results, change how it retrieves content or charge more.

| Starting point | What to do |
|---|---|
| Existing file with omitted fields | Pin any v0.22.0 values you depend on. For example, a plain Brave search for `graph` now sends only `q=graph`. |
| Existing file with explicit values | Keep the values you want, including any copied from the v0.22.0 sample. An existing engine list alone no longer adds a limit. Upgrades never rewrite your file. |
| Fresh [template](config.example.toml) | Most optional examples are comments. The [dblp identifier](#migrating-dblp-to-v1) is active. Enable only the services and options you need. Enabled Linkup Search requires `extra_body.depth` and enabled alphaXiv `discover_papers` requires `extra_body.difficulty` at startup. |

Start with the configured fields for the operation. Each Web or academic Search entry and each eligible Fetch provider can override its own copy. A field absent from both is omitted upstream. OA uses configuration only. See [merging and protected fields](#choosing-targets-and-merging-fields) and [Fetch reuse](#when-an-override-takes-effect).

### Restore selected v0.22.0 values

Edit `~/.config/agent-search-gateway-cli/config.toml` manually. **Copy only the settings you want.** Merge only `extra_body` into the matching instance rows, leaving their switches in place. The standalone fragments below are disabled. Adding duplicate rows can cause a name collision or increase costs.

```toml
[[providers.anysearch.instances]]
name = "search"
interface = "web"
endpoint = "search"
enabled = false
extra_body.max_results = 10

[[providers.baiduqianfan.instances]]
name = "web_search"
interface = "web"
endpoint = "web_search"
enabled = false
extra_body.edition = "standard"
extra_body.resource_type_filter = [
  { type = "web", top_k = 20 },
  { type = "image", top_k = 10 },
  { type = "video", top_k = 10 },
]

[[providers.baiduqianfan.instances]]
name = "agentic_search"
interface = "web"
endpoint = "agentic_search"
enabled = false
extra_body.count = 10

[[providers.brave.instances]]
name = "web_search"
interface = "web"
endpoint = "web_search"
enabled = false
extra_body.count = 10

[[providers.context_dev.instances]]
name = "web_search"
interface = "web"
endpoint = "search"
enabled = false
extra_body.limit = 10

[[providers.context_dev.instances]]
name = "web_scrape"
interface = "fetch"
endpoint = "web_scrape"
enabled = false
extra_body.sharedParams.mainContentOnly = true

[[providers.firecrawl.instances]]
name = "search"
interface = "web"
endpoint = "search"
enabled = false
extra_body.limit = 10
extra_body.highlights = true

[[providers.firecrawl.instances]]
name = "scrape"
interface = "fetch"
endpoint = "scrape"
enabled = false
extra_body.formats = ["markdown"]
extra_body.parsers = []

[[providers.keenable.instances]]
name = "search"
interface = "web"
endpoint = "search"
enabled = false
extra_body.max_results = 10

[[providers.langsearch.instances]]
name = "web_search"
interface = "web"
endpoint = "web_search"
enabled = false
extra_body.count = 10

[[providers.linkup.instances]]
name = "fetch"
interface = "fetch"
endpoint = "fetch"
enabled = false
extra_body.extractImages = false

[[providers.nimble.instances]]
name = "search"
interface = "web"
endpoint = "search"
enabled = false
extra_body.max_results = 10
extra_body.search_depth = "lite"

[[providers.open_websearch.instances]]
name = "search"
interface = "web"
endpoint = "search"
enabled = false
extra_body.limit = 50
extra_body.engines = [
  "bing", "duckduckgo", "brave", "startpage", "baidu", "sogou",
  "exa", "keenable", "csdn", "juejin", "hackernews",
]

[[providers.valyu.instances]]
endpoint = "search"
enabled = false
name = "web"
interface = "web"
extra_body.max_num_results = 10
extra_body.response_length = 1000

[[providers.valyu.instances]]
endpoint = "search"
enabled = false
name = "academic"
interface = "academic"
extra_body.max_num_results = 10
extra_body.response_length = 1000

[[providers.youcom.instances]]
name = "search"
interface = "web"
endpoint = "search"
enabled = false
extra_body.count = 10

[[providers.zenrows.instances]]
endpoint = "fetch"
enabled = false
name = "web"
interface = "web"
extra_body.mode = "auto"

[[providers.zenrows.instances]]
endpoint = "fetch"
enabled = false
name = "fetch"
interface = "fetch"
extra_body.mode = "auto"

[[providers.arxiv.instances]]
name = "query"
interface = "academic"
endpoint = "query"
enabled = false
extra_body.max_results = 10
extra_body.sortBy = "relevance"
extra_body.sortOrder = "descending"

[[providers.core.instances]]
name = "search_works"
interface = "academic"
endpoint = "search_works"
enabled = false
extra_body.limit = 10
extra_body.offset = 0

[[providers.crossref.instances]]
name = "works"
interface = "academic"
endpoint = "works"
enabled = false
extra_body.rows = 10
extra_body.sort = "relevance"
extra_body.order = "desc"

[[providers.dblp.instances]]
name = "search_publ"
interface = "academic"
endpoint = "search_publ"
enabled = false
extra_body.h = 10

[[providers.openalex.instances]]
name = "works"
interface = "academic"
endpoint = "works"
enabled = false
extra_body.per_page = 10

[[providers.semantic_scholar.instances]]
name = "paper_search"
interface = "academic"
endpoint = "paper_search"
enabled = false
extra_body.limit = 10

[[providers.valyu.instances]]
name = "contents"
interface = "fetch"
endpoint = "contents"
enabled = false
extra_body.extract_effort = "normal"
extra_body.response_length = "short"

[[providers.parallel.instances]]
name = "search"
interface = "web"
endpoint = "search"
enabled = false
extra_body.mode = "turbo"
extra_body.advanced_settings.fetch_policy = { max_age_seconds = 3600, timeout_seconds = 15, disable_cache_fallback = false }

[[providers.parallel.instances]]
name = "extract"
interface = "fetch"
endpoint = "extract"
enabled = false
extra_body.advanced_settings.fetch_policy = { max_age_seconds = 600, timeout_seconds = 30, disable_cache_fallback = true }
```

With [engines only](#doubao-youcom-keenable-and-open-websearch), the daemon chooses the result budget. To restore the previous shared budget, set `extra_body.limit = 50` on the `[[providers.open_websearch.instances]]` row with `endpoint = "search"`. This command requests seven results across those engines for one entry. The next plain call uses the configured 50 again.

```bash
asg search --keywords retrieval --providers '{"open_websearch":[{"instance":"search","extra_body":{"limit":7}}]}'
```

To keep ZenRows adaptive access on every credential, including backups, choose one approach for the whole pool.

- **Instance settings.** Remove `mode` from every credential URL. In each `[[providers.zenrows.instances]]` (`endpoint = "fetch"`) row, set `extra_body.mode = "auto"` only for operations requiring adaptive access.
- **Credential URLs.** Set `mode=auto` on every credential URL. This applies to both operations. Omit `mode` from the provider settings and from request overrides.

A mixed pool can leave a backup without adaptive access. If even one URL supplies `mode`, a shared setting or request override for that key conflicts with it. When using adaptive access, remove `js_render` and `premium_proxy` for that operation from the credential URLs, settings and requests, even when false.

**Rolling back to v0.22.0.** Save a copy of your configuration before editing it. The v0.22.0 daemon adds `mode=auto` itself and rejects explicit ZenRows mode settings in `extra_body`. Restore the saved file or remove the new mode settings, including any you added to credential URLs. Remove matching request overrides, run `asg doctor` with v0.22.0, then restart the matching daemon and clients.

### Check costs and restart

Review the [dated supplier defaults and costs](docs/provider-rate-limits.md#native-request-options-and-costs), especially Parallel mode, Nimble depth, Firecrawl PDF parsing and academic page sizes. Local request limits cannot cap spending. Retries, credential changes and Fetch fallback can each add charges, even when the gateway discards a result.

Use matching versions of the CLI, daemon and MCP server. Review your pins, run `asg doctor`, fix any errors and restart the daemon, MCP server and clients. A request override cannot repair invalid configuration. For earlier upgrades, also check the [v0.21.0 key moves](#provider-options-migration) and [v0.22.0 unified search changes](#unified-search-migration).

## Commands

See [search examples](#unified-search-examples), [provider options](#provider-options) and [Fetch and results](#fetch-and-results) for business commands.

Print the installed CLI package version without configuration or a running daemon:

```bash
agent-search-gateway --version
agent-search-gateway -v
```

Run the daemon in the foreground:

```bash
agent-search-gateway start
```

Stop the daemon:

```bash
agent-search-gateway stop
```

Check configuration and dependency readiness before starting the Gateway:

```bash
agent-search-gateway doctor
```

Check Gateway liveness and [list enabled instances](#gateway-status).

```bash
agent-search-gateway status
```

### Unified search examples

Review the enabled providers before running these examples. The first search can call **every compatible source**, including paid Web and academic services, LLMs and local Agents. The fourth also keeps other eligible sources. The fifth assumes a configured `main` alias and two available models. Replace the example names with your own.

```bash
asg search --keywords GRPO DAPO --question 'Compare the published evidence on GRPO and DAPO'
asg search --keywords '"retrieval evaluation"' --providers '{"arxiv":[{"instance":"query"}]}'
asg search --keywords=-literal --providers '{"brave":[{"instance":"web_search"}]}'
asg search --keywords graph sampling --providers '{"parallel":[{"instance":"search","extra_body":{"objective":"Find benchmark reports"}}]}' --include-others
asg search --question 'Which sources compare graph sampling methods?' --providers '{"main":[{"instance":"small"},{"instance":"large"}]}'
asg fetch https://example.org/paper --options '{"tavily":{"extra_body":{"extract_depth":"basic"}}}' 'evaluation method'
```

The first search builds one expression, `GRPO DAPO`. Supply one argument for an existing expression such as `'site:example.org "graph sampling"'`. Shell quotes group words, while the inner quotes above survive as literal characters. Each adapter chooses the input it can use. arXiv requires keywords. LLMs and Agents need a question. Their Web interfaces return Web records and their Academic interfaces produce structured papers. A model result can be generated without consulting any source.

The second and third searches each target one service. The fourth calls Parallel once with an objective and keeps the other compatible defaults. The fifth makes two calls under the same alias, in the indicated result order. The final command requests a focused summary. Its options affect Tavily only if Fetch tries that provider.

### Selecting sources

Each line restricts one search. Enable the named instance first. For the last command add a second OpenAI Web instance named `alternate` with the required model and restart.

```bash
agent-search-gateway search --keywords query --providers '{"tavily":[{"instance":"search"}]}'
agent-search-gateway search --keywords query --providers '{"nimble":[{"instance":"search"}]}'
agent-search-gateway search --keywords query --providers '{"context_dev":[{"instance":"web_search"}]}'
agent-search-gateway search --keywords query --providers '{"valyu":[{"instance":"web"}]}'
agent-search-gateway search --keywords query --providers '{"arxiv":[{"instance":"query"}]}'
agent-search-gateway search --keywords query --providers '{"valyu":[{"instance":"academic"}]}'
agent-search-gateway search --question prompt --providers '{"openai_main":[{"instance":"web"}]}'
agent-search-gateway search --question prompt --providers '{"openai_main":[{"instance":"alternate"}]}'
```

Names are case-sensitive. Use `instance` for an enabled Web or Academic instance. **Omitting `instance` can increase paid calls.** With both template Valyu searches enabled, `{"valyu":[{},{"instance":"web"}]}` requests Web, Academic and Web in that order. Repeated entries run independently. Unknown or disabled instances and unsupported overrides fail the entire request before any call, even if some targets lack required inputs.

Omitting `providers` runs all eligible instances. With `--include-others`, a request for Valyu Web also runs other eligible providers but leaves Valyu Academic out, even if Valyu Web cannot use the input. Selection does not bypass startup validation, retries or normal OA enrichment. See the [public contract](docs/public-interface.md#search-and-fetch) for input rules and errors.

### Unified search migration

Remove family prefixes and combine each provider's entries into one array. Use `asg status` to check the exact instance names. Configure another instance for each additional model. CLI, daemon and MCP server must agree on the new protocol.

**Breaking change in v0.22.0.** The old commands, tools, request fields and Search lists are rejected. There is no compatibility mode.

| Previous interface | Replacement |
|---|---|
| `keyword-search`, `keyword_search` | Supply the old query as one keyword and select a Web instance. |
| `paper-search`, `paper_search` | Supply `keywords` and select an Academic instance. |
| `llm-search`, `llm_search`, `agent-search`, `agent_search` | Move the prompt to `question` and select the configured instance. |
| `--scope`, `scope` | Remove the field. For generated papers select an Academic instance. |
| `--provider`, Search `--options` and corresponding MCP fields | Use `--providers` or MCP `providers`. Put each native object under that entry’s `extra_body`. Add `--include-others` or `include_others: true` to retain other eligible sources across **all** families. For the old family-only set, list each desired alias explicitly. |
| `--model`, top-level or entry `model` | Bind each model in TOML. Select the instance by its name. |
| `url-fetch`, `url_fetch` | Use `fetch` with the same URL, optional focus, provider options map and text response. |
| Per-family JSONL filenames and untagged rows | Read `search-<request_id>.jsonl` and inspect every row’s `type`, even for a single provider. MCP returns the file contents. |

1. Stop the old daemon and [migrate provider definitions](#provider-configuration-migration) on a private copy.
2. Move each `[[search_llm.providers]]` or `[[search_agent.providers]]` entry into the corresponding provider's `instances` array. Remove the old lists and choose unique instance names.
3. Every enabled LLM instance needs a model. Agent instances may omit it. The following fragment assumes existing connections named `main` and `antigravity` and a separate processing pool. Edit matching rows in place.

```toml
[[providers.linkup.instances]]
name = "search"
interface = "web"
endpoint = "search"
enabled = true
extra_body.depth = "standard"

[[providers.main.instances]]
interface = "web"
protocol = "openai"
endpoint = "chat_completions"
name = "small"
enabled = true
model = "small"
extra_body = { temperature = 0.2 }

[[providers.main.instances]]
interface = "web"
protocol = "openai"
endpoint = "chat_completions"
name = "large"
enabled = true
model = "large"

[[providers.antigravity.instances]]
name = "web"
interface = "web"
enabled = true
# The configured harness supplies its own model when omitted.
```

4. Review the [provider options migration](#provider-options-migration) and [Fetch migration](#fetch-llm-configuration-migration). Run `asg doctor`, then `asg start` in the foreground. Check `asg status` in another terminal and restart MCP. Update scripts and rediscover tools before sending requests.

### Fetch LLM configuration migration

If upgrading from a release before v0.13.0, migrate any `global_default_llm` or direct Fetch invocation settings using the examples below.

If you already use processing instances, preserve each case-sensitive `(provider, instance)` reference, its pool and strategy. Copy the provider's former `protocol` and `api_endpoint` onto each related LLM row as `protocol` and `endpoint`, including disabled rows. Remove the old provider-level fields.

For earlier configurations, first [move your custom LLM definitions](#provider-configuration-migration) and retain their ordered credentials. Create an enabled `processing` instance for each distinct **resolved** protocol, endpoint, model and complete set of options. Copy the full values after any historical inheritance. Each pool entry now contains only `provider` and `instance`. Fields are never inherited from another instance.

Fetch has an ordered public array, `[[fetch_llm.providers]]`, and four independent ordered stage arrays: `[[fetch_llm.judge.providers]]`, `[[fetch_llm.safety.providers]]`, `[[fetch_llm.content_clean.providers]]` and `[[fetch_llm.focus_summary.providers]]`. Selection first considers currently ready stage candidates, then ready unshadowed public candidates. If stage candidates are temporarily limited while a public candidate is ready, the public candidate runs immediately; the scheduler waits only when all remaining candidates are temporarily unavailable. Either pool may be omitted or empty, but each of the four stages must have at least one effective candidate.

Each pool has its own `provider_strategy`: `round_robin` (default) rotates the starting position across selections, while `fill_first` scans from the first entry each time. Both skip currently unavailable candidates. A stage's strategy does not inherit the public strategy. All four stages share the public pool's cursor; each stage has its own cursor. Identity is the exact case-sensitive `(provider, instance)` pair, ignoring `extra_body`. Repeating an identity within one pool is a configuration error. A stage entry shadows the same public identity for the entire stage call, even after the stage entry fails, is blocked, or times out; separate instances using the same model can both run and incur charges.

Only one invocation is active at a time within a stage call. Its existing HTTP/protocol retries and complete credential fallback run before a different invocation is tried. A terminal dependency execution failure or expected stage-output validation failure can select another candidate with the same original input; independent stage calls can run concurrently. An alias's physical credential pool and rate/capacity gates remain shared across models, stages and Search. This adds no global concurrency cap, overall deadline or health history. Shared HTTP cooldowns still apply.

A valid Judge/Safety `ok=false` is final for that LLM stage and does not ask another model to reconsider it. Local input/configuration/preflight errors, unexpected exceptions and cancellation propagate directly without model fallback. Exhaustion and cancellation preserve the existing URL-state and public-error boundaries: completed stages are not rerun, uncommitted content is not substituted, Safety is not bypassed, and a failed Focus Summary does not return the full body as a fallback.

The two alternatives below start from these **old resolved invocations**, after the old configuration's inheritance has already been applied. This table records the migration input, not a configuration to start:

| Old resolved invocation | Provider alias | Model | Complete extra body |
|---|---|---|---|
| Global default | `openai_main` | `gpt-4o-mini` | `{ temperature = 0 }` |
| Judge | `openai_review` | `gpt-4o` | `{ temperature = 0.1 }` |
| Safety | `openai_main` | `gpt-4o-mini` | `{ temperature = 0 }` |
| Content Clean | `openai_main` | `gpt-4o` | `{ temperature = 0.2 }` |
| Focus Summary | `openai_main` | `gpt-4o-mini` | `{ temperature = 0 }` |

Each following block is a complete minimal new configuration with every referenced alias and credential defined. The names `MIGRATION_MAIN_API_KEY` and `MIGRATION_REVIEW_API_KEY` refer to environment variables, never literal credentials. For offline resolver/Doctor validation, supply a synthetic environment mapping such as `{"MIGRATION_MAIN_API_KEY": "synthetic-main", "MIGRATION_REVIEW_API_KEY": "synthetic-review"}`; the documentation tests do so without sending upstream requests. For actual use, set these variables to your own credentials and choose models supported by those accounts. Doctor validates the configuration and credentials locally; it does not probe model access or guarantee fallback availability.

#### Migration A: Keep a public fallback

Move the old resolved global invocation to the public pool and expand the Judge and Content Clean differences into full stage entries. Safety and Focus Summary use the public pool directly. Judge and Content Clean now also have a real lower-priority public fallback, which changes their previous fixed-invocation behavior. Public `fill_first` and Judge's omitted/default `round_robin` demonstrate independent strategies; Content Clean explicitly chooses its own `fill_first`.

```toml
[providers.openai_main]
type = "llm"

[[providers.openai_main.credentials]]
api_url = "https://api.openai.com"
api_key_env = "MIGRATION_MAIN_API_KEY"

[providers.openai_review]
type = "llm"

[[providers.openai_review.credentials]]
api_url = "https://api.openai.com"
api_key_env = "MIGRATION_REVIEW_API_KEY"

[[providers.openai_main.instances]]
name = "web"
protocol = "openai"
endpoint = "chat_completions"
interface = "web"
enabled = true
model = "gpt-4o-mini"

[[providers.openai_main.instances]]
protocol = "openai"
endpoint = "chat_completions"
name = "shared"
interface = "processing"
enabled = true
model = "gpt-4o-mini"
extra_body = { temperature = 0 }

[[providers.openai_main.instances]]
protocol = "openai"
endpoint = "chat_completions"
name = "clean"
interface = "processing"
enabled = true
model = "gpt-4o"
extra_body = { temperature = 0.2 }

[[providers.openai_review.instances]]
protocol = "openai"
endpoint = "chat_completions"
name = "review"
interface = "processing"
enabled = true
model = "gpt-4o"
extra_body = { temperature = 0.1 }

[fetch_llm]
provider_strategy = "fill_first"
providers = [{provider = "openai_main", instance = "shared"}]

[fetch_llm.judge]
providers = [{provider = "openai_review", instance = "review"}]

[fetch_llm.content_clean]
provider_strategy = "fill_first"
providers = [{provider = "openai_main", instance = "clean"}]
```

#### Migration B: Preserve fixed stage invocations

Omit the public pool entirely and copy each of the four old resolved invocations into its own stage pool. This preserves each stage's provider, model and complete extra body without introducing a public fallback. Each pool independently defaults to `round_robin`; with one candidate its strategy does not change the fixed invocation.

```toml
[providers.openai_main]
type = "llm"

[[providers.openai_main.credentials]]
api_url = "https://api.openai.com"
api_key_env = "MIGRATION_MAIN_API_KEY"

[providers.openai_review]
type = "llm"

[[providers.openai_review.credentials]]
api_url = "https://api.openai.com"
api_key_env = "MIGRATION_REVIEW_API_KEY"

[[providers.openai_main.instances]]
name = "web"
protocol = "openai"
endpoint = "chat_completions"
interface = "web"
enabled = true
model = "gpt-4o-mini"

[[providers.openai_main.instances]]
protocol = "openai"
endpoint = "chat_completions"
name = "shared"
interface = "processing"
enabled = true
model = "gpt-4o-mini"
extra_body = { temperature = 0 }

[[providers.openai_main.instances]]
protocol = "openai"
endpoint = "chat_completions"
name = "clean"
interface = "processing"
enabled = true
model = "gpt-4o"
extra_body = { temperature = 0.2 }

[[providers.openai_review.instances]]
protocol = "openai"
endpoint = "chat_completions"
name = "review"
interface = "processing"
enabled = true
model = "gpt-4o"
extra_body = { temperature = 0.1 }

[fetch_llm.judge]
providers = [{provider = "openai_review", instance = "review"}]

[fetch_llm.safety]
providers = [{provider = "openai_main", instance = "shared"}]

[fetch_llm.content_clean]
providers = [{provider = "openai_main", instance = "clean"}]

[fetch_llm.focus_summary]
providers = [{provider = "openai_main", instance = "shared"}]
```

For old Search lists, also follow the [unified search migration](#unified-search-migration).

Remove the `global_default_llm` table itself, including an empty table. Its presence is rejected, as are direct `provider`, `model` or `extra_body` fields on `fetch_llm` or any of its four stage tables, including mixed old/new configurations and empty values (or `None` in programmatically supplied configuration). Startup and Doctor diagnostics identify the removed fields. They do not print credentials or complete extra-body values and never rewrite your configuration automatically. All referenced aliases and their credentials must pass the existing resolver validation; this does not broaden validation of unreferenced aliases. Agent invocation `model` remains optional and still uses the Harness default when omitted.

## Agent search

Agent search uses the installed and authenticated Antigravity CLI (`agy`).
Use this single-credential block in place of the template’s Antigravity section. Keep the required `fetch_llm` configuration.

```toml
[providers.antigravity]
credential_strategy = "round_robin"

[[providers.antigravity.credentials]]
command = "agy"
max_concurrency = 1
timeout_seconds = 300
pass_env = []

[[providers.antigravity.instances]]
name = "web"
interface = "web"
enabled = true
# Omit model to use the Harness default.
# model = "MODEL"
```

```bash
agent-search-gateway search --question "Find sources about agent evaluation" --providers '{"antigravity":[{"instance":"web"}]}'
```

Each selected instance uses a fresh Agent process for each credential it tries. Web and Academic results go into the same typed file as other Search results. Agent and LLM search settings are independent.

### Agent configuration and selection

The provider name is fixed at `antigravity`. Keep `credential_strategy` on the provider. The default `round_robin` rotates among available credentials. Use `fill_first` to prefer the first available credential in declaration order. Web, Academic and Fetch instances share one pool.

If any instance is enabled, declare at least one `[[providers.antigravity.credentials]]` table. An empty table uses the defaults below. To migrate, move `command`, `timeout_seconds`, `pass_env`, `max_concurrency`, `rate_limits` and `min_interval_seconds` from the provider into the first credential, preserving their values. Remove the old fields even for disabled instances. Each credential has independent limits, even if two entries point to the same command or account. Repeating an account can exceed its actual quota.

To use two accounts, replace the entire single-member block above with this example. Install two trusted launchers named `agy-primary` and `agy-backup` on the daemon's PATH. Each must forward the CLI arguments and use its own authenticated profile. You are responsible for isolating the accounts and their credential stores. Separate commands and private working directories alone do not isolate logins.

```toml
[providers.antigravity]
credential_strategy = "fill_first"

[[providers.antigravity.credentials]]
command = "agy-primary"
max_concurrency = 1

[[providers.antigravity.credentials]]
command = "agy-backup"
max_concurrency = 1

[[providers.antigravity.instances]]
name = "web"
interface = "web"
enabled = true
```

Both examples use the same `antigravity` / `web` selector. The second configuration permits two concurrent calls, one per credential. A busy or rate-limited primary can send work to the backup even if no call has failed. Configure only a single executable name or path in `command`. Put fixed startup arguments in a trusted launcher. Shell syntax, inline assignments, embedded flags and command substitution are rejected. Never put login secrets in the launcher arguments or TOML.

| Setting | Type and default | Constraint |
|---|---|---|
| `command` | String, `"agy"` | One executable name or path; relative paths are anchored to the daemon's startup cwd, bare names use PATH; no shell command, embedded flags, or expansion |
| `max_concurrency` | Optional positive integer, no default limit | Shared by all instances using this credential |
| `rate_limits` | Optional array of rolling windows, no default limit | Counts CLI spawns across interfaces, not internal Agent HTTP requests |
| `min_interval_seconds` | Optional positive number, no default limit | Minimum time between CLI spawns |
| `timeout_seconds` | Number, `300` | Representable finite positive number; no Gateway-imposed upper bound |
| `pass_env` | Array of strings, `[]` | Additional environment-variable names, never values |
| `instances` | Array of tables | Supply a unique `name` and an `interface`. Choose `web`, `academic` or `fetch`. Omitted `enabled` means true. To keep an instance off, set `enabled = false`. |
| `model` on an instance | Optional string | A nonblank model slug, otherwise omit for the Harness default |

Each of the four `fetch_llm` stages (judge, safety, content_clean, focus_summary)
requires at least one invocation in its stage pool or the shared public pool.
Omit the Web instance to disable Agent Web Search.
An Agent-only search setup still needs valid Fetch LLM configuration.

Install, authenticate, and choose a saved default model in Antigravity before use.
The gateway does not install it, log in, or discover models. An Agent invocation
with an omitted model uses the Harness default. Run `asg doctor` from the same directory and environment as `asg start`. Both check that each active entry points to an executable file. Neither runs the command or checks authentication or model access.

To pin a model, obtain its exact slug from `agy models`. Add another `[[providers.antigravity.instances]]` row with `name = "pinned"`, `interface = "web"`, `enabled = true` and `model` set to that slug. Restart the daemon, confirm the instance in `asg status` and select it by name.

```bash
agent-search-gateway search --question "Find sources about agent evaluation" --providers '{"antigravity":[{"instance":"pinned"}]}'
```

The model is fixed by the instance. A request cannot change the executable,
flags, environment or authentication. An unknown alias fails before any Agent starts.
Duplicate entries run independently and share the configured limits.

### Agent results and execution limits

Each Agent process uses a private temporary working directory and starts a new
conversation. Multiple calls can queue behind the same quota. A successful empty
response counts toward partial success. If every invocation fails, Search writes
no file. Use the Academic interface for paper metadata.

| Budget | Limit |
|---|---|
| Harness print timeout | Configured `timeout_seconds`, explicitly passed to agy on every call |
| Python process deadline | Print timeout plus 5 seconds, starting after quota acquisition |
| Process termination | SIGTERM to the process group, then SIGKILL after up to 2 seconds |
| Whole Agent workflow | No fixed Gateway deadline; quota queues, repeated calls, and paper OA enrichment add to total time |
| Business CLI response wait | No fixed default deadline for search or fetch. Interruption or disconnection ends the client wait |
| Captured output | stdout 4 MiB; stderr 256 KiB; overflow fails without accepting truncated output |

The default single-process timeout remains 300 seconds. A configured Agent deadline
still ends an overlong call and triggers process cleanup. Quota waiting happens
before that process deadline begins. Additional calls and any subsequent OA
enrichment are separate work, so total workflow duration can exceed a single
process budget. Provider HTTP timeouts and retry policies also remain in effect.

Version 0.8.0 removed the 600-second CLI response deadline for non-Agent requests.
All business CLI commands now wait for the daemon without a default deadline.
If your automation needs a time limit, set one in the caller or job runner.
An unresponsive but connected daemon can leave a client waiting until interrupted
or disconnected. Ctrl-C ends the CLI wait; it does not cancel work already running
in the daemon, which may continue and write result files. Explicit numeric socket
timeouts supplied by internal callers remain honored.

The gateway accepts representable finite positive timeout values without a fixed
maximum, but the external agy duration parser may reject extreme values; the gateway
does not guarantee that agy supports every such duration.

These asynchronous deadlines cannot interrupt synchronous OS process creation if
the operating system stalls before Python receives the process handle. Process-group
cleanup also cannot guarantee termination of descendants that escape the group.

The gateway tries each credential at most once per instance call. After a process
failure it can switch to another available credential. Waiting for capacity and
rate limits shares one `retry.request_timeout_seconds` budget per instance call.
Only waiting consumes it. Execution and cleanup take additional time. Input
rejection, cancellation or failed process cleanup stops the call. An accepted
CLI response goes to the normal parser and content checks. A later rejection
does not cause an account switch. HTTP retry counts and backoff do not apply. Success requires exit code zero and one valid JSON terminal object with
`status = "SUCCESS"` and a nonempty response, followed by normal Markdown parsing.
A soft denial, successful status, or well-formed result does not prove that the
Agent used tools or accessed the cited sources.

The gateway requests JSON output and uses stdin from `DEVNULL`. It does not add
automatic approval flags or manage Harness tools, MCP servers, or permissions.
The serialized prompt is passed as the `-p` argument and may be visible to local
process inspection. The configured byte cap applies first. If the fitted prompt exceeds a known Linux single-argument limit or contains a NUL byte, preflight fails with `input_budget_unfit`. OS limits also apply to individual arguments and the combined
arguments/environment; an `E2BIG` rejection is reported with the safe diagnostic
`argument_limit`, not `spawn_failure`. The protocol's 1 MiB request-frame ceiling
does not guarantee that an external Harness can accept an equally large prompt.
A private temporary cwd and a reduced environment are not a sandbox: Harness
settings, auth caches, home files, and permitted tools remain under the Harness's
control.

The child environment keeps `PATH`, `HOME`, standard XDG config/cache/data/state/runtime
paths, temporary-directory variables, and locale variables, plus explicitly named
`pass_env` entries that exist in the daemon environment. It does not copy arbitrary
gateway credentials. Use `pass_env` only for variables your Harness needs; configuration
contains names, not secret values. DEBUG events can record configured models,
timing, counts and failure classifications. Keep model names safe to disclose. Debug previews can include the prompt and captured stdout.
See [DEBUG tracing](#debug-tracing) for the content and redaction rules.

## Academic paper search

Direct paper discovery queries enabled academic providers concurrently and merges records by DOI, arXiv id, provider-native id, then a conservative bibliographic fallback. Enabled searches follow TOML order. The built-in academic registrations are arXiv, Semantic Scholar, OpenAlex, dblp, Crossref, CORE, Valyu and [alphaXiv](#alphaxiv-paper-search-and-fetch). Unpaywall is not a discovery provider; it runs after deduplication and only for DOI-bearing papers.

**Academic Valyu** supports paper discovery through `asg search --keywords query --providers '{"valyu":[{"instance":"academic"}]}'`. Bibliographic fields may be sparse. When Valyu supplies a native ID, the adapter retains it internally as `source_id`. The public paper record gains no Valyu-specific identifier. An opaque ID alone establishes neither that the hit represents a whole paper nor that its ID remains stable across searches. Only an explicit upstream abstract populates `abstract`. The gateway discards descriptions and content excerpts.

### Migrating dblp to v1

With no explicit `api_url`, publication searches use `https://api.dblp.org/v1/search/publ/api`. Paper links still point to `https://dblp.org/rec/…`. Upgrades leave your TOML untouched. The gateway uses an explicit old or custom endpoint unchanged, including after errors. Review the identifier and quotas before copying settings to a custom service.

1. Edit the existing `[providers.dblp]` and `[[providers.dblp.credentials]]` tables in place. Set the credential's `api_url` to the v1 URL above. See [dblp's migration guidance](https://blog.dblp.org/2026/12/16/introducing-our-new-dedicated-home-for-automated-api-access-to-dblp/).
2. Choose **one** policy. For identified requests, use the [academic example below](#academic-configuration). Set `extra_body.app` in `[[providers.dblp.instances]]` (`endpoint = "search_publ"`) before the credential table, then replace both `min_interval_seconds` and `rate_limits`. The [release steps](RELEASING.md) keep the template identifier aligned with the package version. Update copied identifiers manually. The adapter never adds one on its own.
3. For **anonymous** access instead, remove `extra_body.app` and use the complete replacement below. After either change, restart the daemon. To disable dblp, set `enabled = false` in the `[[providers.dblp.instances]]` (`endpoint = "search_publ"`) row and restart.

```toml
[providers.dblp]
[[providers.dblp.instances]]
name = "search_publ"
interface = "academic"
endpoint = "search_publ"
enabled = true

[[providers.dblp.credentials]]
api_url = "https://api.dblp.org/v1/search/publ/api"
min_interval_seconds = 1
rate_limits = [
  { requests = 10, period_seconds = 10 },
  { requests = 60, period_seconds = 60 },
  { requests = 600, period_seconds = 86400 },
]
```

The credential's minimum interval and rolling windows count every actual attempt, including retries. A per-request `app` override leaves local limits unchanged. Restarting clears local history. Other clients can share the upstream allowance.

On 2026-12-23, three v1 GETs with `h=2` spaced at least three seconds apart returned HTTP 200 XML with two, two and zero hits. Two anonymous responses and one identified response advertised the [windows used here](docs/provider-rate-limits.md#provider-reference). This sample establishes neither long-term availability nor live HTTP 429 behavior. Valid empty hits mean success. HTML challenges are protocol failures. HTTP 429 uses shared retry and cooldown handling.

### Academic configuration

Larger result pages can add OA requests. Without explicit sizes, the services currently choose 100 results for Semantic Scholar, 25 for OpenAlex, 30 for dblp and 20 for Crossref. Enabled Unpaywall may make a separate call for each uncached, eligible DOI. See [page sizes and costs](docs/provider-rate-limits.md#native-request-options-and-costs).

Set `enabled = true` on the desired academic endpoints. Enable at most one internal DOI resolver. The following example pins three historical arXiv values. The seven providers below can omit `api_url`. Explicit overrides require an absolute HTTPS URL without userinfo.

```toml
[providers.arxiv]
use_proxy = true
query_fields = ["ti", "abs"]
[[providers.arxiv.instances]]
name = "query"
interface = "academic"
endpoint = "query"
enabled = true
extra_body.max_results = 10
extra_body.sortBy = "relevance"
extra_body.sortOrder = "descending"

[[providers.arxiv.credentials]]
max_concurrency = 1
min_interval_seconds = 3
api_url = "https://export.arxiv.org/api/query"

[providers.semantic_scholar]
[[providers.semantic_scholar.instances]]
name = "paper_search"
interface = "academic"
endpoint = "paper_search"
enabled = true

[[providers.semantic_scholar.credentials]]
api_url = "https://api.semanticscholar.org/graph/v1"

[providers.openalex]
[[providers.openalex.instances]]
name = "works"
interface = "academic"
endpoint = "works"
enabled = true

[[providers.openalex.credentials]]
api_key_env = "OPENALEX_API_KEY"
api_url = "https://api.openalex.org"

[providers.dblp]
[[providers.dblp.instances]]
name = "search_publ"
interface = "academic"
endpoint = "search_publ"
enabled = true
extra_body.app = "agent-search-gateway_0.30.0"
# extra_body.h = 10

[[providers.dblp.credentials]]
api_url = "https://api.dblp.org/v1/search/publ/api"
min_interval_seconds = 0.5
rate_limits = [
  { requests = 20, period_seconds = 10 },
  { requests = 120, period_seconds = 60 },
]

[providers.crossref]
[[providers.crossref.instances]]
name = "works"
interface = "academic"
endpoint = "works"
enabled = true

[[providers.crossref.credentials]]
api_url = "https://api.crossref.org"

[providers.core]
[[providers.core.instances]]
name = "search_works"
interface = "academic"
endpoint = "search_works"
enabled = true

[[providers.core.credentials]]
api_url = "https://api.core.ac.uk/v3"
api_key_env = "CORE_API_KEY"

[providers.unpaywall]
[[providers.unpaywall.instances]]
name = "doi"
interface = "resolve"
endpoint = "doi"
enabled = false

[[providers.unpaywall.credentials]]
api_url = "https://api.unpaywall.org/v2"
contact_email_env = "UNPAYWALL_CONTACT_EMAIL"
```

The gateway uses `query_fields` to compile arXiv's protected `search_query`. Change the field list in the provider table. Set the count and ordering in `extra_body` on the `[[providers.arxiv.instances]]` row with `endpoint = "query"` or override them for one paper search.

arXiv compiles ordinary words as AND-connected terms, with OR across the selected fields for each term. For example, `graph transformers` becomes `(ti:graph OR abs:graph) AND (ti:transformers OR abs:transformers)`. A quoted phrase such as `"graph neural networks"` stays one phrase in each selected field. These follow the [official arXiv query syntax](https://info.arxiv.org/help/api/user-manual.html).

| arXiv option | When omitted | Accepted values |
|---|---|---|
| `query_fields` | `["ti", "abs"]` | Nonempty, ordered list of unique `"ti"` and/or `"abs"` strings |
| `extra_body.max_results` | Omitted upstream | Integer from 1 through 100; booleans are rejected |
| `extra_body.sortBy` | Omitted upstream | `"relevance"`, `"submittedDate"` or `"lastUpdatedDate"` |
| `extra_body.sortOrder` | Omitted upstream | `"ascending"` or `"descending"` |

A long natural-language query can lose recall because every term must match. Use a shorter query or an intentional quoted phrase as appropriate. The gateway performs one logical query, with existing HTTP retries; it adds no LLM rewriting or second retrieval pass and does not guarantee improved relevance. Literal input that the upstream grammar cannot represent without changing its meaning (for example, a double quote inside a word) fails only the arXiv provider with `PROTOCOL_ERROR` before sending; other selected providers can still return results.

arXiv and dblp require no API keys. The dblp example identifies the application and sets local limits on its credential. Semantic Scholar may set `api_key_env`; omitting it selects unauthenticated mode for that member. There is no implicit authentication fallback after a configured credential is rejected; any fallback member must be explicitly configured. CORE requires `api_key_env`, and the named environment variable must exist. OpenAlex and Crossref may set `contact_email_env`. Unpaywall is disabled by default; enabling it requires `contact_email_env`, and the named environment variable must exist. Configuration values reference environment-variable names rather than embedding API keys or contact values in TOML.

**OpenAlex migration.** Enabled OpenAlex now requires an API key. In your existing credential entry add the environment-variable name shown above, then supply that variable from your credential store to the daemon and restart it. Alternatively, set `enabled = false` to skip OpenAlex. An optional contact email cannot satisfy the key requirement. The gateway sends the key as a Bearer credential and never falls back to anonymous access. This is a gateway requirement even though OpenAlex still permits some basic anonymous queries.

## Fetch and results

A successful CLI search prints only the absolute path to `search-<request_id>.jsonl`. MCP returns the JSONL text. Even single-family searches tag **every row**. For example, the following two rows show a Web record followed by a paper.

```jsonl
{"type":"web","url":"https://example.org/article","abstract":"A comparison of graph sampling methods."}
{"type":"paper","title":"Graph sampling","authors":["A. Lee"],"abstract":"We compare three methods.","identifiers":{"doi":"","arxiv_id":"","semantic_scholar_id":"","openalex_id":"","dblp_key":"","core_id":""},"published_date":null,"updated_date":null,"url":"https://example.org/paper","pdf_url":null,"venue":"","topics":[],"citation_counts":{},"is_open_access":null,"oa_status":"","license":"","sources":["dblp"]}
```

Search waits for all scheduled calls. It keeps Web rows in selection order and merges the academic batches once. A matching normalized paper landing URL suppresses the Web row only. The first valid Web abstract and a usable body candidate, even from a later duplicate, remain available to Fetch. Titles, identifiers and PDF URLs do not trigger this suppression.

Paper landing URLs are admitted to the shared URL store using the academic abstract, or the title when no abstract exists, so a later `fetch` may retrieve them. Paper Search returns PDF URLs as metadata and adds only landing URLs to the store. You can pass a `pdf_url` directly to `fetch`. Extraction depends on the configured provider and body validation. Unpaywall enrichment never replaces a stronger direct PDF and resolver failures do not discard an already discovered paper.

A successful batch can be empty. If all accepted batches are empty the file is empty. Invalid input, no eligible calls and complete execution failure produce no file. See [errors](docs/public-interface.md#search-and-fetch).

After a search, pass a result URL and an optional focus to Fetch.

```bash
agent-search-gateway fetch "https://example.com/article" "pricing details"
```

You can also fetch a known URL directly, even immediately after starting the daemon.

```bash
asg fetch https://www.iana.org/help/example-domains
```

Fetch prints the final text. If a provider is needed and no enabled Fetch provider supports the URL, the error is `no_url_fetch_providers`.

The first Fetch of an unknown valid HTTP(S) URL creates an in-memory record and tries eligible Fetch providers in priority order. Each new URL uses memory and may consume both provider and LLM quota. Search can populate metadata or a body candidate ahead of time. If Fetch rejects a candidate supplied by Search, it discards the candidate and tries the Fetch providers. Once Fetch accepts a body, it cleans raw text when needed and checks the final content for safety.

When you explicitly enable `.fetch` on a custom LLM or Antigravity, generating a candidate can add a model call or Agent process before Judge, Safety and an optional focused summary. The gateway cannot verify that a model visited the page. A generated body still needs approval. A standalone `## Unavailable` allows fallback, while malformed output counts as an execution failure.

If all Fetch providers fail to execute or return an empty raw body, Fetch reports `all_providers_failed`. Execution errors are retryable from the last completed stage.

If Judge raises an execution error, Fetch stops immediately and returns the error. The URL remains retryable even if content checks rejected an earlier provider candidate.

When Fetch finishes trying its providers without accepting a body, it returns the unavailable message if content checks rejected at least one Fetch provider candidate. Safety rejection also returns this message. The resulting UNAVAILABLE record has no TTL. A plain Fetch of a READY URL reuses the full body and its Safety result. An optional focus requests a summary for that call. Restarting clears both READY and UNAVAILABLE records, and a subsequent direct Fetch starts fresh.

Business command stdout is final-output-only: successful search commands print only the absolute result path, and successful fetch commands print only their final text. DEBUG events are emitted by the daemon process to its stderr and debug log, not into a requesting business CLI's stdout.

## HTTP retry waits

For retryable HTTP statuses, a valid `Retry-After` header takes precedence over the local backoff. The gateway accepts a nonnegative integer number of seconds or an HTTP-date; zero is honored, and a past date means no wait. The server-directed wait can exceed `[retry].max_delay_seconds`, which caps only the locally calculated exponential backoff. A missing or invalid header falls back to that local backoff.

`max_attempts` remains the total attempt budget, including the first request; honoring `Retry-After` does not add attempts or guarantee that every HTTP 429 will recover. The existing retry configuration needs no additional keys.

## DEBUG tracing

`agent-search-gateway start --debug` enables DEBUG logging only for the `agent_search_gateway` logger namespace. It does not turn on low-level `httpx` or `httpcore` DEBUG logging.

The daemon writes the same project events to stderr and to:

```text
~/.cache/agent-search-gateway-cli/logs/debug.log
```

The current log rotates at 5 MiB and retains 3 backups (`debug.log.1`, `.2`, and `.3`). The file is append-oriented across daemon restarts and contains explicit `session_started` / `session_stopped` boundaries when orderly lifecycle events are available.

DEBUG diagnostics cover Web search and Fetch providers, JSON/XML academic providers and OA resolvers, HTTP execution, LLM calls, and Agent processes. Success events retain useful metadata and counts; failures add allowlisted upstream code, status, type, and short messages where the provider's response format supports safe extraction. HTTP status remains separate from an upstream status inside a response, including errors carried by HTTP 200. Response byte counts describe the content actually read, rather than trusting Content-Length.

| Event layer | Meaning |
|---|---|
| HTTP attempts and responses | `http_attempt_started`, `http_attempt_completed`, and `provider_response_diagnostic` describe individual attempts and received responses; a transport failure without a response does not invent response metadata |
| HTTP retry and failure | `http_retrying` records another scheduled attempt; `http_failed` marks terminal HTTP failure |
| LLM protocol and stages | `llm_protocol_attempt_started`, `provider_retrying`, and `llm_protocol_completed` describe protocol work; `llm_stage_*` events describe judge, safety, cleaning, and summary stages |
| Credential and URL state | `credential_selected`, `credential_fallback`, `credential_exhausted`, `credential_waiting`, `credential_cancelled`, gate events, and `url_state_committed` correlate scheduling and committed transitions |
| Provider terminal outcome | The owning Search, Fetch or OA pipeline emits one `provider_completed` or `provider_failed` per invocation, separately from retries |
| Workflow outcome | The daemon's `workflow_completed` or `workflow_failed` describes the whole command; one provider failure need not fail successful sibling work |

Candidate summaries keep adapter parsing (`phase=adapter`) separate from Web admission preparation (`phase=staging`). Each phase reports received, accepted, rejected, grouped rejection reasons, and rewritten counts where relevant. Early termination distinguishes processed from unprocessed candidates rather than calling untouched candidates rejected. Unpaywall HTTP 404 is a completed OA lookup with no match, not a provider failure. Agent diagnostics include safe process classifications, exit status, and stdout/stderr byte counts after cleanup.

Search events identify the provider, instance, interface and zero-based entry ordinal. Events retain request ID, provider, stage, public model metadata, timing, scheduler/quota decisions, and safe URL components. HTTP member operations and gates include namespace, logical provider and zero-based `credential_index` when a member is known; Agent pool events use the same zero-based index for the selected process credential. Target URL path/query/fragment values are filtered before logging: paths may remain, while query and fragment are omitted. URI userinfo is stripped from logged URLs; HTTP transport endpoint fields follow the same rule. Upstream error text is redacted before sanitizing and truncating: code/status/type fields are capped at 128 characters and messages at 512. Message length and truncation metadata can explain omitted detail.

Ordinary mode emits no body previews. In DEBUG mode each actual HTTP send (including each retry) and each Agent spawn attempt produces one `upstream_body_preview` with request and response sides. The response side shows the HTTP body or captured Agent stdout. A missing response has a null preview. A preparation failure or rate wait that prevents the call produces no preview event.

For each side, both the redacted preview text and its final JSON-escaped field value fit within 8192 UTF-8 bytes, including any omission marker. The complete event contains both fields and metadata. `request_input_truncated` means the outbound input was shortened to fit its configured cap. `request_preview_truncated` and `response_preview_truncated` describe incomplete log views. The event excludes headers, stderr content, environment values, full argument lists, authentication values and the discarded input middle. `time` is UTC wall-clock time with milliseconds and a trailing `Z`. `elapsed_ms` measures duration.

Treat DEBUG logs as sensitive local artifacts. A preview can contain private text even after redaction. Review it before sharing. The CLI keeps its final-output-only stdout and existing result and error schemas.

Transport retry (`http_retrying`) and terminal failure (`http_failed`) events include a `transport_type` field such as `ReadTimeout`, `ConnectTimeout`, or `ConnectError`. Only the concrete exception class name is recorded, not its message. HTTP status and JSON decode failures do not carry this field.

Bright Data SERP Search can report a provider failure through response headers even when the HTTP status is 200. The gateway checks those headers before decoding JSON and retries validated `captcha`, `timeout`, `expect_element`, and `expect_body` errors within the configured total attempt budget, using bounded jitter.

For these failures, DEBUG `http_retrying` and `http_failed` events include safe outer/inner statuses, error classifications, the actual retry wait, and whether another retry was scheduled or the budget was exhausted. Unknown errors and authentication failures are terminal. Normal search command output continues to use the documented result-path and aggregate-error contracts.

Expected provider/retry/semantic failures are logged as concise events without tracebacks. Unexpected daemon workflow failures include a traceback only in DEBUG mode. Logging sink failures after successful startup do not change business workflow results.

## Public interface and compatibility

The CLI commands, MCP command and tools, documented configuration, stdout contracts, result-file schemas, and runtime paths are the supported interfaces. Python module imports and the local socket wire protocol remain internal implementation details. See [the public interface and compatibility policy](docs/public-interface.md) before building automation against the project.

A static documentation site and generated internal Python reference are built in CI and published from the default branch at the [project documentation address](https://dingxingdi.github.io/agent-search-gateway/).

## Development and verification

Development and CI remain lockfile-driven. `uv sync --locked` is intentionally separate from the end-user `uv tool install .` flow because lint, type-check, documentation, and test dependencies belong to the repository development environment.

Run the locked development checks from the source checkout:

```bash
uv sync --locked --all-groups --extra mcp
uv run --extra mcp ruff format --check src tests scripts
uv run --extra mcp ruff check .
uv run --extra mcp mypy src tests scripts
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v
uv audit --locked --preview-features audit-command
uv run --group docs --extra mcp python scripts/build_docs.py
uv build
```

The default test suite uses fakes, local Unix sockets, and mock transports and does not require provider credentials.

## Opt-in live integration checks

Live connectivity tests are disabled by default. To opt in, set:

```text
WEB_SEARCH_RUN_INTEGRATION=1
TAVILY_API_KEY=...
OPENROUTER_API_KEY=...
PARALLEL_API_KEY=...
```

The OpenAI-compatible Chat Completions check uses the key variable, model and base URL selected together in `test_live_openai_chat_response_shape`. The example above uses OpenRouter. If the key is missing or blank, the test skips before sending a request. Use `pytest -rs` to see the missing variable name. When switching providers, confirm all three settings and keep the key value in the environment.

Parallel Search and Extract use `PARALLEL_API_KEY` when their opt-in live checks are enabled. These checks cover connectivity and basic response shape. Normal CI leaves them disabled.

The original REST adapter checks for Doubao, You.com, and Keenable use `DOUBAO_API_KEY`,
`YDC_API_KEY`, and `KEENABLE_API_KEY`, respectively. The open-webSearch check
requires an explicit `OPEN_WEBSEARCH_API_URL` pointing to your already-running HTTP
daemon; this variable selects only the test endpoint and is not a production
configuration option. Search sends `["bing", "duckduckgo"]` without a `limit`.
Ensure both engines are allowed.

Run one original provider at a time, replacing `doubao` with `keenable` or
`open_websearch` as appropriate. For only keyed You.com REST, use the selector
`-k "youcom and not youcom_mcp"` instead:

```bash
env WEB_SEARCH_RUN_INTEGRATION=1 uv run pytest tests/integration/test_live_new_web_providers.py -k doubao -v -rs -rP
```

Each provider has one Search and one Fetch case. Fetch reads the fixed public
`https://www.python.org/about/` page directly through the adapter; no gateway
service is started. Requests share a bounded three-attempt retry policy with a
30-second request timeout. Missing credentials or the explicit daemon address
produce SKIP; configured connection, permission, quota, or schema failures produce
FAIL. Ordinary CI leaves these eight original cases skipped.

Captured output contains safe JSON metrics for provider/stage, actual HTTP
attempts, last observed HTTP status, fixed failure category/known code, hit count
or content length, elapsed time, and response-contract outcome. `-rP` displays
metrics for successful cases; failed cases retain their safe captured output.
open-webSearch also reports whether the effective request list matched, the
partial-failure count, and only requested engine names with observed hits. A
filtered/defaulted list fails multi-engine coverage. A matching list with no
partial failures still does not prove both engines succeeded; engines without
observed hits remain unverified. The tests do not print raw requests, responses,
queries, URL parameters, page text, or credentials.

Run the Baidu Qianfan check with `BAIDUQIANFAN_API_KEY` set:

```bash
env WEB_SEARCH_RUN_INTEGRATION=1 uv run pytest tests/integration/test_live_baiduqianfan.py -v -rs -rP
```

This command calls only Baidu Qianfan. Selecting both instances schedules two HTTP
requests, one to Web Search and one to Agentic Search. Retries consume additional
requests. The two APIs may share a free allowance, and calls may incur charges.
Both branches must successfully parse their results. A verified empty result is
valid for either branch.

To check LangSearch with `LANGSEARCH_API_KEY` set, run this single file:

```bash
env WEB_SEARCH_RUN_INTEGRATION=1 uv run --extra mcp pytest tests/integration/test_live_langsearch.py -v -rs -rP
```

Avoid running the entire `tests/integration` directory with this opt-in enabled,
because other live checks can call additional providers. The test starts a private
daemon with temporary socket and result paths, runs `search` with
`--providers '{"langsearch":[{"instance":"web_search"}]}'`, and closes its clients and socket on exit. It requests
10 results without page bodies. A pass requires a successful LangSearch HTTP
request and at least one admitted HTTP(S) URL whose title or snippet supplies
the abstract. Each returned URL must still need Fetch and have empty body fields.
A valid empty response permits one alternate query. Two empty responses leave
positive retrieval unverified and fail the check. A missing key skips it.
The 90-second search budget includes retries and any upstream retry delay.

For the keyless You.com free MCP check, select its dedicated case:

```bash
env WEB_SEARCH_RUN_INTEGRATION=1 uv run pytest tests/integration/test_live_new_web_providers.py -k youcom_mcp -v -rs -rP
```

This case does not require or use `YDC_API_KEY`. It sends at most one Search
request and, after usable hits, one Extract request for the first hit, with a
30-second timeout per request and no retries. A Search failure reports Extract
as SKIP. Stage output reports safe PASS/FAIL/SKIP categories, request counts,
elapsed time, and hit/content counts. Default offline runs skip this case unless
`WEB_SEARCH_RUN_INTEGRATION=1` is set. Use `-k youcom_mcp`; `-k youcom` would
also select the original keyed REST checks. See the
[free MCP guide](docs/youcom-free-mcp.md) for details.

To check alphaXiv and Epochal separately, set only the matching variable (`ALPHAXIV_API_KEY` or `EPOCHAL_API_KEY`) and run the corresponding command. These opt-in probes spend real quota. alphaXiv checks lookup, discovery and a direct paper read. Epochal checks Live Search and Fetch. Once opted in, a missing credential fails the selected check.

```bash
env WEB_SEARCH_RUN_INTEGRATION=1 uv run pytest tests/integration/test_live_alphaxiv_epochal.py -k "test_live_alphaxiv_search or test_live_alphaxiv_fetch" -v -rs -rP
env WEB_SEARCH_RUN_INTEGRATION=1 uv run pytest tests/integration/test_live_alphaxiv_epochal.py -k "test_live_epochal_search or test_live_epochal_fetch" -v -rs -rP
```

## Contributing and support

Contributions are welcome. Read [CONTRIBUTING.md](CONTRIBUTING.md) for the development workflow and pull-request expectations, and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) for community standards. Support is community-provided on a best-effort basis with no guaranteed response time; see [SUPPORT.md](SUPPORT.md).

## Security

Do not report vulnerabilities in public issues or pull requests. Follow [SECURITY.md](SECURITY.md) and use the repository's private vulnerability-reporting flow. Configuration should contain environment-variable names rather than credential values, and debug logs must be reviewed as sensitive local artifacts before sharing.

Security tooling for this project is provided by [Snyk](https://snyk.io/).

## Releases

During [0.x development](docs/public-interface.md#versioning), features and breaking changes increment the minor version. Fixes increment the patch version. The project records user-visible changes in [CHANGELOG.md](CHANGELOG.md). GitHub Release `v0.1.0` was the initial public release. CI builds and attests tagged releases and publishes the same distributions to GitHub Releases and PyPI. Maintainers should follow [RELEASING.md](RELEASING.md).

## License

This project is available under the [MIT License](LICENSE).
