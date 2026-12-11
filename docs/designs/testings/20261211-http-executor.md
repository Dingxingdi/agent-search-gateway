# Testing: HTTP Executor Naming Refactor (Issue #28)

## 1. Objective and scope

Verify [the architecture](../architectures/20261211-http-executor.md) and [error-handling invariants](../error-handlings/20261211-http-executor.md) for the direct rename from `HttpJsonExecutor` to `HttpExecutor`.

The goal is behavioral equivalence, not increased feature coverage. Reuse the existing suites and test doubles. Do not introduce a new test framework, duplicate existing scenarios, change fixtures or weaken assertions. The only expected test-source edits are references to the renamed symbol (including patch-target strings). Existing narrow requester protocols and recording fakes remain unchanged.

The implementation base is the task branch initially created from `634c16c`. Recalculate the reference inventory against the actual implementation base if it changes.

## 2. Structural acceptance (mandatory)

1. Inventory the old symbol in tracked executable source, tests and scripts before changing it. Check for a conflicting new symbol before the replacement. At the inspected baseline there are 3 production files (12 matching lines) and 59 test/support files; these are baseline observations, not fixed limits after unrelated upstream changes.
2. Rename the declaration in the existing module and migrate imports, annotations, casts, construction, type checks and string-based monkeypatch targets in the same change. Confirm the old symbol has no executable references or compatibility alias. Old names in historical design/planning documents and the new specs are intentional.
3. Verify that the existing module exports `HttpExecutor` as the concrete implementation, not an alias or wrapper around an old implementation. Confirm the old symbol is absent. The existing methods, signatures and constructor remain intact.
4. Compare each production and affected test/support file against its actual pre-change content after applying the expected name substitution. For this baseline, where the new name does not already occur, reversing the substitution must reproduce the original bytes. Check the entire source diff, not only the executor file. No additional production files, changes to protocols, fixtures, dependency files, runtime logic or unrelated code are permitted.
5. Run `git diff --check` and inspect all changed paths. The new design/planning documents and any applicable current documentation updates are intentionally excluded from the code-equivalence comparison. Do not rewrite historical specifications. If formatting changes would be required beyond the replacement, report and justify them explicitly rather than silently expanding the scope.

These checks establish the exact source-level transformation. They complement, rather than replace, execution of the existing regressions. No persistent test for an obsolete internal name is required.

## 3. Existing regression coverage

| Area | Existing coverage to reuse | Acceptance |
|---|---|---|
| Shared JSON and text transport | `tests/providers/test_http_executor.py` | Same success/empty text results, status and transport classifications, retries, Retry-After, timeout and cancellation |
| Custom decoder and bounded HTTP | `tests/providers/test_bounded_http_executor.py` | Existing size/deadline limits, response hooks, stream cleanup, decoder results, diagnostics and cancellation |
| Provider contracts and request mapping | `tests/providers/web/`, `tests/providers/academic/`, `tests/providers/llm/` | Existing requests and parsed results, inspector callbacks, structural test doubles, custom LLM protocols |
| Runtime construction and type checks | `tests/runtime/` | Existing executor construction across Web, Academic, OA and LLM credentials, gate/client injection, lifecycle, proxy handling and monkeypatch targets |
| Scheduling and credential fallback | `tests/runtime/`, `tests/scheduler/`, `tests/orchestrators/` | No change to per-attempt permits, retry budget, fallback order, cancellation or pool behavior |
| Security and observability | `tests/observability/`, transport tests above | Same safe event fields, redaction, previews, timing and diagnostics |
| End-to-end behavior | `tests/acceptance/`, `tests/academic/`, `tests/cli/`, `tests/daemon/`, `tests/mcp/` | Existing search/fetch/LLM/paper results, error contracts, daemon sharing and lifecycle |
| Documentation and packaging | Existing CI documentation build and package smoke jobs | Generated API docs resolve the renamed class; packaged CLI/MCP continue to start/import |

Existing transport tests already cover the key failure cases; for example, `test_http_executor_request_text_retries_retryable_statuses`, `test_http_executor_classifies_invalid_json_as_protocol_failure_without_retry`, `test_every_http_retry_reserves_a_rate_permit`, `test_retry_after_cancellation_propagates_without_later_request`, `test_response_decoder_receives_response_headers_and_content`, and `test_bounded_response_deadline_covers_whole_attempt`. Preserve these assertions and reuse them instead of adding copies.

## 4. Verification commands

Run from the task worktree using its own locked environment, not an installed copy of the package or a shared daemon.

### 4.1 Deterministic regression and quality checks

Use the repository's current CI commands and opt out of live tests for deterministic verification:

```bash
uv sync --locked --group dev --extra mcp
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/providers/test_http_executor.py tests/providers/test_bounded_http_executor.py tests/runtime
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q
uv run --extra mcp ruff format --check src tests scripts
uv run --extra mcp ruff check .
uv run --extra mcp mypy src tests scripts
git diff --check
```

The targeted run provides fast feedback; the full run is mandatory because many callers and test monkeypatch targets are migrated. A full run includes mocked integration/acceptance coverage; opt-in live tests may be skipped under the existing guard. Do not count skipped tests as passing executions. The repository CI additionally checks supported Python versions/platforms, dependency audit, documentation, packaging and secret scan; do not change that matrix for this refactor.

### 4.2 Documentation and package verification

```bash
uv sync --locked --group docs --extra mcp
uv run --group docs --extra mcp python scripts/build_docs.py
uv build
```

Check the expected documentation output and generated API reference. Run the existing wheel smoke checks using isolated temporary tool directories (see `.github/workflows/ci.yml`), or obtain the unchanged CI jobs' results when reviewing the PR. Do not install into or overwrite another agent's shared tool environment. Generated artifacts are not to be committed unless already required by repository policy.

### 4.3 Bounded real-network smoke

Use existing configured environment variables without printing them. Because this is a naming-only change, representative network coverage is sufficient; do not enable every provider or run rate-limit probes solely to test the rename.

- JSON: run the existing opt-in Tavily response-shape test (or another configured JSON provider if the service is unavailable). Example: `WEB_SEARCH_RUN_INTEGRATION=1 uv run --extra mcp pytest -q tests/integration/test_live_tavily_and_openai.py::test_live_tavily_search_response_shape`. Confirm the test executes and returns successfully.
- Text: use the renamed real executor via an existing text-capable adapter (e.g. Jina on a public documentation page) or a one-off worktree-local direct `request_text()` smoke against a public text/HTML URL with a finite timeout and bounded attempt budget. Verify a successful nonempty string; do not print raw content or credentials.
- If using the CLI for additional end-to-end smoke, use an isolated runtime/config and target a selected provider rather than dispatching all providers. Do not stop, restart or reuse an unrelated agent's daemon or overwrite shared configuration/cache. If isolation is not practical, use the direct adapter/executor smoke instead.

Report the selected provider/response mode, executed/pass/fail/skip counts and any safe failure classification. Upstream outages, quota, missing credentials and networking limitations are external blockers to live validation, not grounds to modify transport behavior or label an unexecuted probe as successful. Deterministic checks remain mandatory. A live blocker must be explicitly disclosed, with successful representative alternatives used where available.

## 5. Acceptance and reporting

- The production and test/support changes pass the exact-name-substitution check and old-symbol search; no compatibility alias, unrelated change or public interface change.
- Targeted and full deterministic regressions, formatting, lint and type checking pass, with existing opt-in skips reported separately.
- Existing documentation/package verification is successful locally or verified in CI; representative real-network outcomes are recorded separately from deterministic results.
- Record actual commands, counts, changed files and any blocker. Distinguish a pre-existing baseline failure from a rename regression by comparison to the same implementation base if necessary. Do not hide failures, weaken tests, or expand the refactor to fix unrelated defects.

No tests have been executed as part of drafting this specification. Execution and results belong to the implementation/verification stage.
