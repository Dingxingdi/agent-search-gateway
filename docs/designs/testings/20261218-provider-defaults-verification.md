# Explicit provider request options verification

This record accompanies the [implementation plan](../plans/20261218-provider-defaults.md) and [test design](20261218-provider-defaults.md). The local worktree started clean on `design-provider-defaults-20261218` at `4189619ff6f88d7c70be178e095eab024a6ac8f4`. The design revision `4dd2e29005e494c0675e854a1504fc55a7c7f72b` was an ancestor. The implementation was tested in place on top of that revision.

## Environment and method

Linux, Python 3.12.3, uv 0.12.1, HTTPX 0.28.1, MCP 2.3.0, pytest 9.1.1, Ruff 0.16.4 and mypy 2.1.0. The initial `uv sync --locked --group dev --extra mcp` used the task worktree. The plan’s 22-file baseline passed **1,832** tests in 10.97 seconds before any production edit. This run is separate from the earlier planning run.

Each provider change started with a failing request or validation assertion. The first full run exceeded a transport timeout and was repeated. After the first task, intermediate full runs grouped all test modules across six isolated pytest processes to fit the tool window. The final full run used the plan’s single pytest process. Tests used synthetic credentials, intercepted HTTP and local sockets with `WEB_SEARCH_RUN_INTEGRATION=0`. They did not call live provider accounts or change installed configurations.

## Findings and checkpoints

Pass counts are the last complete offline run at each checkpoint. Each run also had 43 opt-in skips.

| Task | Observed before the change | What the passing checks establish | Passed |
|---|---|---|---:|
| 1 | Brave added `count=10`. | Plain, pinned and overridden URLs differ only where intended. A larger fallback fits at 65,536 encoded bytes and fails one byte over. | 11,551 |
| 2 | AnySearch, Keenable and LangSearch supplied result counts. | The plain requests omit them. Updating the benchmark fixture resolved three stale Keenable assertions. | 11,557 |
| 3 | Linkup Fetch sent `extractImages=false`. | Explicit false survives. Search still requires configured depth, including during Doctor and startup checks. | 11,559 |
| 4 | REST and free MCP added a count. Four fallback cases failed. | Both member orders preserve the arguments and separate authentication on JSON and event-stream responses. | 11,581 |
| 5 | A language-only Context.dev request gained another property. Nimble added depth and count. | No missing parent is invented. Concurrent siblings, false values and response projections survive. | 11,590 |
| 6 | One Valyu field triggered its sibling. | Web Search, academic Search and Web Fetch use distinct requests and preserve selector semantics. | 11,605 |
| 7 | Firecrawl supplied missing Search fields. | All combinations of limit and highlights work. Invalid values fail locally and Search still omits page bodies. | 11,611 |
| 8 | Firecrawl rejected extracted text with omitted parsers. A raw Base64 PDF could reach the URL store with parsing enabled. | Per-call parser decisions agree with diagnostics and fallback. Explicit empty lists disable parsing. | 11,639 |
| 9 | Seven of eight arXiv combinations added extra pairs. | All subsets preserve the independent compiled query and size limits. The benchmark now expects the minimal query. | 11,654 |
| 10 | Scholar, OpenAlex and DBLP added counts. | A 13-record result yielded 12 normalized DOIs. Tests cover resolver contacts, shared lookups, timeouts, retry and retained PDF metadata. | 11,666 |
| 11 | Partial Crossref requests gained `order=desc`. CORE added pagination. | Four frontends preserve requested query pairs and an explicit zero offset. The ordinary inventory reached 31 paths in 20 operations. | 11,673 |
| 12 | Baidu added edition, a resource array and Agentic count. | Both branches run and complete in either order. The explicit resource array replaces the previous list in full. | 11,677 |
| 13 | Selecting engines added `limit=50`. | Engines alone, count alone and both remain distinct through retries, follow-ups and Fetch. | 11,679 |
| 14 | ZenRows forced adaptive mode and rejected an explicit request for it. | Adaptive access is opt-in on both routes. Output selectors, encoding and native conflicts stay protected. | 11,718 |
| 15 | A fallback endpoint with a manual flag allowed incompatible adaptive mode. | Per-member classification rejects real conflicts before dispatch and cache reuse. Separate compatible destinations remain valid. | 11,759 |
| 16 | The internal policy dataclass still carried values. | Only configured and requested native fields supply options. Required settings, privacy and LLM behavior remain independent. | 11,762 |
| 17 | The quota table lacked per-operation decisions. | All 61 operations have dated sources and dispositions across 39 registrations and 38 names. | 11,763 |
| 8 follow-up | Byte-order marks and PDF data URIs bypassed the initial signature check. | Nine failing cases now pass. A bounded check covers both candidate fields without decoding a second time or treating arbitrary Base64 as a PDF. | 11,774 |
| 18 | Four optional provider blocks were active and disabled Unpaywall lacked the visible contact reference. | Fresh and installed copies keep only the required Linkup depth active. Historical Parallel, engine, Firecrawl and arXiv pins reproduce old requests. | 11,778 |
| 19 | The documented opt-in examples were absent. | 43 separate edits and five negative cases check TOML placement, resolution, scope, exact requests and conflicts. | 11,827 |
| 20 | The upgrade section and three announcement or link checks were missing. | The README recipes reproduce all 24 operations and the old explicit settings. The site, public contract and changelog link to the instructions. | 11,829 |

A whole-project type check also caught overly narrow dictionary types after the You.com count was removed. Adding the two expected-data annotations preserved the same values and assertions. The endpoint tests caught configuration-only entries without an explicit ZenRows URL. These retain their existing validation path.

## Final acceptance

The tested implementation covers 90 changed or added files before this record. On the revision above, the SHA-256 of the newline-separated Git blob IDs from `git hash-object` in sorted relative path order is `3d773540d4298c494ac90a5e34b6ccb757dca14d653cedd5971a9f0d5097d08c`. To reproduce this fingerprint, exclude this verification note and ignored build products. No branch switch, release or version change was made.

Use `WEB_SEARCH_RUN_INTEGRATION=0` for each pytest command. The [baseline file list and final commands](../plans/20261218-provider-defaults.md#baseline-and-test-procedure) give the exact paths.

| Check | Result |
|---|---|
| Same 22 files as the initial run | 2,037 passed |
| `uv run --locked --extra mcp pytest -q tests/runtime/test_provider_defaults.py tests/providers/test_provider_options.py tests/providers/academic/test_unpaywall.py` | 854 passed |
| CLI, MCP, daemon, Doctor, Status, academic, scheduler, orchestrators, observability and docs directories | 2,055 passed |
| `uv run --locked --extra mcp ruff format --check src tests scripts` | 362 files formatted |
| `uv run --locked --extra mcp ruff check .` | Passed |
| `uv run --locked --extra mcp mypy src tests scripts` | 358 files checked |
| Repository sensitive-URL predicates applied to all 90 implementation files | No findings |
| `WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -v` | 11,872 collected, **11,829 passed, 43 skipped** in 107.83 seconds |
| `uv run --locked --group docs --extra mcp python scripts/build_docs.py` | Rendered 9.0.0 landing page, generated API reference and migration link targets checked |
| `uv build` | Source archive and wheel built. All production Python sources match the worktree in both distributions. |
| [Isolated installation and wheel smoke procedure](../plans/20261218-provider-defaults.md#final-acceptance) | Both `--help` checks and `tests/mcp/wheel_smoke.py` passed in each mode on Linux x86_64, Python 3.14.6, first without MCP and then with MCP 2.3.0 |

The skip report lists five networked installation cases and 38 live-provider cases. The focused runs overlap with the full run. The local matrix does not cover full Ubuntu runs across 3.11–3.14, macOS 3.12 or the remote audit and release jobs. CI and release workflows remain unchanged.

An additional check initially assumed the source archive embedded the example TOML. The existing installation contract downloads that file separately by release tag. The installation tests exercised this path with the repository example and simulated downloads, including interrupted installation and competing writers. The version remains 9.0.0 for these local builds. An existing public v9 tag still identifies the earlier template.

## Coverage and exclusions

Collection confirmed 60 cases in **each** of the omitted, configured, override, synthetic and protected probes. The [runtime suite](../../../tests/runtime/test_provider_defaults.py) covers 37 individual paths and 24 complete former requests. The [test inventory](../../../tests/support/provider_default_cases.py) includes the 31 ordinary fields, Baidu’s three branch settings, the engine-triggered limit and both ZenRows URL settings. Unpaywall is verified separately. Baidu and Zhihu retain both requests and fixed result order. The You.com tests exercise both REST and free MCP, including authentication isolation. An explicit option remains private even when it reproduces a former value.

The [operation review](../../provider-rate-limits.md#native-request-options-and-costs) is dated 2026-12-18. It distinguishes 32 suggested operations, two with required inputs and 27 with reasons to omit a sample control. The template excludes a CORE maximum and other unverified example choices. Parallel v1 gives a result cap without published bounds. Current Context.dev pricing for the newer Search endpoint does not determine the debit for the legacy route. The [migration guide](../../../README.md#migrating-provider-request-options) includes historical settings even when the shorter sample leaves them out. Mock requests establish outbound behavior. Supplier defaults, result quality and actual charges can change.
