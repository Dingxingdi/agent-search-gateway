# HTTP Executor Naming Refactor Implementation Plan

**Goal:** Rename the existing concrete HTTP executor from `HttpJsonExecutor` to `HttpExecutor`, migrate its executable references atomically, and verify that all existing transport and public-interface behavior is preserved.

**Architecture:** `docs/designs/architectures/20261211-http-executor.md`

**Error handling:** `docs/designs/error-handlings/20261211-http-executor.md`

**Testing:** `docs/designs/testings/20261211-http-executor.md`

---

## Context and execution boundary

- Issue: [#28 — Refactor: Rename and generalize HttpJsonExecutor](https://github.com/Dingxingdi/agent-search-gateway/issues/28).
- Worktree: `/home/agent/agent-search-gateway/.worktrees/design-http-executor-20261211`.
- Branch: `design-http-executor-20261211`. Do not create another worktree, switch another checkout, or merge unrelated work into this change.
- Specification commit inspected during planning: `ad20e1d515d19de5fd9356f6b5f60f5defddb5b1`; production baseline: `634c16c` (v5.1.0). Capture the actual implementation HEAD before editing; the plan commit itself will advance HEAD without changing production code.
- The global `/home/agent/.codex/AGENTS.md` applies. No project-root or nested `AGENTS.md` was found in the inspected worktree. Recheck instructions if the worktree changes.
- Work through Tasks 1–5 sequentially. Keep the declaration, callers, annotations and test patch targets in one implementation commit; do not commit an intermediate state containing mixed names.
- Use the worktree's own environment. All artifacts and verification records stay on this host. Do not export them to another workspace or overwrite shared configuration, caches, tool installations, or daemons.
- Read each file immediately before editing and use its SHA-256 as `expected_sha256` with LocalHost edit/write. If another session changes it, reload and reconcile; do not overwrite it from the planning snapshot.

### Existing request path

`Runtime.build()` uses `_HTTPAssembly.build_pool()` to create a credential-specific HTTP client, rate gate, executor and adapter. The same assembly supplies Web, Academic, OA and LLM clients. `ProtocolLLMClient` also names the concrete executor in its constructor annotation.

In `providers/http.py`, `request_json()` and `request_text()` already call `_request_response()`. The latter owns the existing rate permits, physical requests, retries, status handling, timing and diagnostics. JSON decoding, optional custom decoding and text extraction remain at their current seams. The task changes the concrete name, not this execution path.

### Scope constraints

1. Keep `providers/http.py` in place and directly declare `class HttpExecutor`. Do not retain an old-name alias, wrapper, import fallback or deprecation layer.
2. Preserve constructor and method signatures, defaults, return types, callbacks and method bodies, except the explicitly documented formatter normalization below.
3. Preserve `JsonRequester`, `TextRequester`, `HttpRequester`, `AcademicHttpExecutor` and the `RecordingJsonExecutor`, `RecordingTextExecutor` and `RecordingHttpExecutor` test doubles.
4. Add no generic `request()` method, response-mode abstraction, dependency, provider capability, configuration field or user-facing migration step.
5. Preserve all tests and fixtures. Existing tests already cover the relevant behavior; add no persistent test whose only purpose is remembering the obsolete internal symbol.
6. Leave historical designs/plans and the three approved specifications unchanged. Current documentation inspected during planning has no old-symbol references.
7. A pure rename does not justify changing retry policy, error classification, logging, resource ownership, scheduling or provider behavior.

### TDD approach for this refactor

The only new contract is the concrete Python name. Task 1 defines a one-off assertion that fails normally on the baseline and passes after the rename. It does not fail during pytest collection, add a permanent obsolete-name test, or duplicate transport scenarios.

Task 2 uses the existing formatter check as its failing acceptance condition. Tasks 3–5 are verification tasks: reuse existing tests and smoke scripts, without manufacturing new failing tests for unchanged behavior. Production changes remain the minimal name migration plus the measured formatting exception.

## Confirmed file structure

All paths below are relative to the worktree. The lists are exact for the inspected baseline and must be recalculated if the implementation base changes.

### Production: three files, 12 matching lines

| File | Responsibility and edit |
|---|---|
| `src/agent_search_gateway/providers/http.py` | Change the concrete class declaration at baseline line 135. All request, retry, decoding and cleanup logic stays intact. |
| `src/agent_search_gateway/runtime.py` | Migrate the import, `_HTTPAssembly.build_pool()` callback/constructor, Web/LLM/Academic helper annotations and Academic/OA casts. Nine baseline matching lines. |
| `src/agent_search_gateway/providers/llm/common.py` | Migrate the import and `ProtocolLLMClient.__init__()` executor annotation. |

No production file is created, deleted or moved.

### Tests and support: 59 files

Only references to the concrete class change: imports, constructions, annotations, type checks and string-based patch targets. All assertions, fixtures, callback bodies and behavioral fakes retain their meaning.

```text
tests/academic/test_oa_enrichment.py
tests/acceptance/test_credential_pool_fetch_state.py
tests/acceptance/test_debug_and_doctor.py
tests/acceptance/test_gateway_workflows.py
tests/integration/test_live_baiduqianfan.py
tests/integration/test_live_new_web_providers.py
tests/integration/test_live_parallel.py
tests/integration/test_live_rate_limits_and_inputs.py
tests/integration/test_live_tavily_and_openai.py
tests/mcp/test_shared_daemon.py
tests/observability/test_provider_diagnostics.py
tests/observability/test_provider_event_logging.py
tests/orchestrators/test_llm_search.py
tests/orchestrators/test_paper_search_pipeline.py
tests/providers/academic/test_arxiv.py
tests/providers/academic/test_openalex.py
tests/providers/academic/test_semantic_scholar.py
tests/providers/academic/test_unpaywall.py
tests/providers/llm/test_openai_chat.py
tests/providers/test_bounded_http_executor.py
tests/providers/test_http_executor.py
tests/providers/web/test_anysearch.py
tests/providers/web/test_apify.py
tests/providers/web/test_baiduqianfan.py
tests/providers/web/test_brave.py
tests/providers/web/test_brightdata.py
tests/providers/web/test_context_dev.py
tests/providers/web/test_decodo.py
tests/providers/web/test_doubao.py
tests/providers/web/test_exa.py
tests/providers/web/test_firecrawl.py
tests/providers/web/test_keenable.py
tests/providers/web/test_langsearch.py
tests/providers/web/test_linkup.py
tests/providers/web/test_nimble.py
tests/providers/web/test_open_websearch.py
tests/providers/web/test_parallel.py
tests/providers/web/test_scrapegraphai.py
tests/providers/web/test_scraperapi.py
tests/providers/web/test_search_result_tolerance.py
tests/providers/web/test_tavily.py
tests/providers/web/test_tinyfish.py
tests/providers/web/test_valyu.py
tests/providers/web/test_youcom.py
tests/providers/web/test_yuanbao.py
tests/providers/web/test_zhihu.py
tests/runtime/test_academic_runtime_assembly.py
tests/runtime/test_credential_pool.py
tests/runtime/test_new_web_runtime_assembly.py
tests/runtime/test_pooled_providers.py
tests/runtime/test_provider_proxy.py
tests/runtime/test_rate_gate.py
tests/runtime/test_runtime_assembly.py
tests/scheduler/test_fetch_capacity.py
tests/scheduler/test_llm_cancellation.py
tests/scheduler/test_llm_wait.py
tests/support/academic_diagnostics.py
tests/support/native_llm.py
tests/support/web_diagnostics.py
```

The two string-based monkeypatch sites needing explicit verification are:

- `tests/acceptance/test_credential_pool_fetch_state.py::test_independent_member_windows_count_physical_retries`.
- `tests/mcp/test_shared_daemon.py::test_shared_limits_gate_cli_stdio_and_http`.

They patch the runtime's concrete class binding. Updating import statements alone is insufficient.

### Read-only contracts and verification inputs

- `src/agent_search_gateway/providers/web/common.py`.
- `src/agent_search_gateway/providers/academic/common.py`.
- `tests/support/http.py`.
- `tests/conftest.py` and `tests/mcp/conftest.py`.
- `docs/public-interface.md`, especially “Internal interfaces”.
- `pyproject.toml`, `uv.lock`, `.github/workflows/ci.yml`.
- `scripts/build_docs.py` and `tests/mcp/wheel_smoke.py`.
- `tests/integration/test_live_tavily_and_openai.py`.

No change to these files is expected unless they already appear in the exact affected-file inventory.

## Measured formatter exception

Testing specification section 2.5 requires any formatting beyond the name replacement to be reported and justified explicitly. This exception is necessary on the inspected baseline:

- Locked Ruff version: `0.16.4`.
- All 62 affected files are formatted correctly before the rename.
- Formatting the hypothetical name replacement in memory requires changes in 15 files.
- The only production formatting change is in `runtime.py`: its Academic `cast(...)` now fits on one line.
- In-memory comparison confirmed identical Python ASTs before and after formatting for all 15 files. No source files were written during this check.

The exact formatter list is:

```text
src/agent_search_gateway/runtime.py
tests/acceptance/test_debug_and_doctor.py
tests/acceptance/test_gateway_workflows.py
tests/integration/test_live_new_web_providers.py
tests/providers/academic/test_openalex.py
tests/providers/llm/test_openai_chat.py
tests/providers/test_http_executor.py
tests/providers/web/test_firecrawl.py
tests/providers/web/test_keenable.py
tests/providers/web/test_langsearch.py
tests/providers/web/test_nimble.py
tests/providers/web/test_parallel.py
tests/providers/web/test_tinyfish.py
tests/providers/web/test_youcom.py
tests/providers/web/test_yuanbao.py
```

Keep two separate acceptance stages:

1. **Before formatting:** every tracked source/test/support/script file must equal its implementation-base bytes with only `HttpJsonExecutor` replaced by `HttpExecutor`. Reversing the substitution restores the original bytes at this stage.
2. **After formatting:** every affected file must equal the locked Ruff formatter's output for that exact substitution, and its AST must equal the unformatted substitution's AST. Unaffected files must still match their base bytes exactly.

Do not describe the final formatted output as literally reversible by name substitution alone. Do not use this exception to permit other formatting, comment rewrites, assertion changes or semantic changes. If the base or locked formatter changes, recompute and explicitly record the new list before applying it.

## Preparation: establish the isolated baseline

This is setup for the implementation, not permission to start it while drafting this plan.

1. Open the stated worktree through LocalHost and inspect `show_changes`. Record its branch and HEAD. Resolve any concurrent task overlap before editing.
2. Verify that `.venv` belongs to this worktree. Use one locked environment containing both dev and docs dependencies; later commands use `--no-sync` to prevent group selection from removing dependencies.

```bash
UV_PROJECT_ENVIRONMENT="$PWD/.venv" uv sync --locked --group dev --group docs --extra mcp
```

For every subsequent `uv run`, keep `UV_PROJECT_ENVIRONMENT` pointing at this same absolute path. If separate LocalHost calls do not preserve environment assignments, repeat that command-local assignment. Do not reuse another agent's environment.

3. Record the implementation base and reference inventory in an ignored, task-local JSON file. This is a one-off verification record, not a new repository script or test. The command intentionally refuses to overwrite a previous record; if one exists, inspect its ownership/base and resume the same task or select a new task-specific record name.

```bash
uv run --no-sync --extra mcp python - <<'PY'
import hashlib
import json
from pathlib import Path
import re
import subprocess

def git(*args):
    return subprocess.check_output(["git", *args])

record = Path(".venv/http-executor-baseline.json")
assert not record.exists(), "An existing task baseline must not be overwritten"
base = git("rev-parse", "HEAD").decode().strip()
controls = {}
for name in ("pyproject.toml", "uv.lock", "ruff.toml", ".ruff.toml"):
    control = Path(name)
    if not control.exists():
        controls[name] = None
        continue
    before = git("show", f"{base}:{name}")
    assert control.read_bytes() == before, f"Changed or untracked formatter input: {name}"
    controls[name] = hashlib.sha256(before).hexdigest()
tracked = [
    name for name in git("ls-files", "-z", "--", "src", "tests", "scripts").decode().split("\0")
    if name
]
untracked = git("ls-files", "--others", "--exclude-standard", "--", "src", "tests", "scripts")
assert not untracked.strip(), "Resolve untracked source/test/script ownership first"
affected = []
formatting = []
for name in tracked:
    before = git("show", f"{base}:{name}")
    assert Path(name).read_bytes() == before, f"Concurrent or pre-existing change: {name}"
    assert not re.search(rb"\bHttpExecutor\b", before), f"New-name collision: {name}"
    if not re.search(rb"\bHttpJsonExecutor\b", before):
        continue
    assert name.endswith(".py"), f"Review non-Python executable reference: {name}"
    affected.append(name)
    renamed = before.replace(b"HttpJsonExecutor", b"HttpExecutor")
    formatted = subprocess.check_output(
        [".venv/bin/ruff", "format", "--stdin-filename", name, "-"], input=renamed
    )
    if formatted != renamed:
        formatting.append(name)
assert affected, "No old-symbol references found; reassess the implementation base"
state = {
    "base": base,
    "controls": controls,
    "tracked": tracked,
    "affected": affected,
    "formatting": formatting,
    "ruff": subprocess.check_output([".venv/bin/ruff", "--version"], text=True).strip(),
}
with record.open("x") as output:
    json.dump(state, output, indent=2)
print(json.dumps({
    "base": base,
    "production_files": [p for p in affected if p.startswith("src/")],
    "test_support_files": len([p for p in affected if p.startswith("tests/")]),
    "script_files": [p for p in affected if p.startswith("scripts/")],
    "formatting_files": formatting,
    "ruff": state["ruff"],
}, indent=2))
PY
```

Expected for the inspected baseline: three production files, 59 test/support files, zero script files and the 15 formatter paths above. Counts describe this baseline; they must not hide actual additional references after a legitimate base change.

4. Run the targeted existing suite once before editing to establish the baseline:

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --no-sync --extra mcp pytest -q \
  tests/providers/test_http_executor.py \
  tests/providers/test_bounded_http_executor.py \
  tests/runtime \
  tests/acceptance/test_credential_pool_fetch_state.py::test_independent_member_windows_count_physical_retries \
  tests/mcp/test_shared_daemon.py::test_shared_limits_gate_cli_stdio_and_http
```

Expected: existing deterministic cases pass. Record actual pass/fail/skip counts. If the baseline fails, preserve the evidence and classify it before attributing later failures to the rename. Do not silently repair unrelated code.

---

### Task 1: Migrate the concrete executor and all executable references atomically

**Files:**

- Modify: the three production files and the 59 exact test/support paths in the confirmed inventory.
- Test: `tests/providers/test_http_executor.py`, `tests/providers/test_bounded_http_executor.py`, `tests/runtime/` and the two explicit monkeypatch nodeids above.
- Docs: all three approved `20261211-http-executor.md` specifications.
- Create: no tracked source or test file.

- [ ] **Step 1: Write the failing test**

Use this transient new-name contract check. Import the existing module first so the intended RED is an assertion about the missing class, rather than an import/collection error.

```bash
uv run --no-sync --extra mcp python - <<'PY'
from pathlib import Path
import agent_search_gateway.providers.http as transport

assert Path(transport.__file__).resolve() == (
    Path.cwd() / "src/agent_search_gateway/providers/http.py"
).resolve(), "Verification must import this worktree"
executor = getattr(transport, "HttpExecutor", None)
assert isinstance(executor, type), "Expected concrete class HttpExecutor"
assert executor.__module__ == transport.__name__
assert executor.__name__ == executor.__qualname__ == "HttpExecutor"
assert not hasattr(transport, "HttpJsonExecutor"), "Do not retain an old-name alias"
print("PASS: concrete HttpExecutor exported from the existing module")
PY
```

Scenario: the existing HTTP module should export the directly renamed concrete class. Setup: the locked worktree environment, without network or mocks. Action: inspect that module's class binding. Expected baseline failure: `AssertionError: Expected concrete class HttpExecutor`.

- [ ] **Step 2: Run the test to verify RED**

Run the preceding command before editing. Record its expected assertion failure. An environment/import error or a path assertion failure is not the desired RED and must be resolved first. If it already passes, inspect the task state rather than blindly repeating the migration.

- [ ] **Step 3: Implement the minimal name migration**

```text
for each actual affected file from the recorded implementation base:
    read current content and SHA-256
    confirm it still belongs to the same task baseline
    replace only the exact concrete-class name HttpJsonExecutor with HttpExecutor
    apply with the read SHA-256

providers/http.py:
    directly rename the existing class declaration

runtime.py:
    migrate import, construction, Callable annotations and casts

providers/llm/common.py:
    migrate import and constructor annotation

test/support files:
    migrate imported names, constructions, type annotations and isinstance checks
    migrate runtime monkeypatch strings in acceptance and MCP tests

preserve all method bodies, requester protocols, fakes and assertions
do not run a formatter yet
do not commit an intermediate subset of these edits
```

Use exact-symbol edits within the inventoried files. Do not replace text across the entire repository: historical design documents intentionally retain the old name. Do not change adapters merely because they depend on a requester protocol.

- [ ] **Step 4: Run GREEN and the existing targeted regressions**

Run the new-name contract command again; expect PASS. Run the structural verifier in **Appendix A** with `HTTP_EXECUTOR_PHASE=rename`; expect all tracked files to satisfy exact name substitution, with 62 affected files on this baseline. Run the preparation's targeted pytest command again; expect unchanged behavioral outcomes and working monkeypatch targets.

Also check for residual executable references:

```bash
rg -n -w 'HttpJsonExecutor' src tests scripts
```

Expected: no matches and exit status 1. For `rg`, status 1 means no matches; status 2 or higher is an error. Historical documents are intentionally outside this scan.

- [ ] **Step 5: Refactor review while keeping behavior green**

Inspect the complete source/test diff. At this point every change must be a name substitution. In particular, preserve `request_json()`, `request_text()`, `_request_response()`, `_read_bounded_response()`, `_wait_for_rate()`, `aclose()` and all callback/diagnostic behavior. Do not extract helpers or rename the narrow protocols/fakes. Proceed to the measured formatter adjustment without committing.

### Task 2: Apply only the required formatter normalization

**Files:**

- Modify: the 15 exact formatter paths listed above.
- Test: the existing Ruff formatting gate and Appendix A's whole-file/AST checks.
- Docs: testing specification section 2.5 and this plan's measured formatter exception.
- Create: no tracked file.

- [ ] **Step 1: Define the failing acceptance check**

Reuse the repository's existing formatting contract; do not add a new pytest test for formatting.

```bash
uv run --no-sync --extra mcp ruff format --check src tests scripts
```

Scenario: shorter class names allow existing wrapped statements to fit on one line. Setup: Task 1's verified pure replacement. Expected failure: Ruff reports the 15 measured files as requiring formatting.

- [ ] **Step 2: Verify the expected failure**

Run the check and compare its reported paths with the frozen `formatting` list. The planning probe used Ruff 0.16.4 and observed exactly 15 paths, including only `runtime.py` in production. If additional paths appear, identify base, tool-version or concurrent-edit differences before changing them.

- [ ] **Step 3: Apply minimal formatting**

Use the frozen 15-path allowlist, but do not let Ruff write directly to shared files. Generate each formatted candidate from freshly read content and apply it through LocalHost's optimistic-concurrency check:

```text
for path in baseline.formatting:
    current_content, current_sha256 = LocalHost.read(path, explicit_workspace_id)
    require current_content == recorded_base_content(path).replace(old_name, new_name)

    candidate = run [
        ".venv/bin/ruff", "format", "--stdin-filename", path, "-"
    ] with stdin=current_content and stdout captured in memory

    require AST(candidate) == AST(current_content), excluding source locations
    LocalHost.write(
        path=path,
        content=candidate,
        expected_sha256=current_sha256,
        workspace_id=explicit_workspace_id
    )

    if the SHA check fails:
        reload the file and reconcile the concurrent change before retrying
```

Use the actual file bytes, without display line-number prefixes, as formatter input. The `--stdin-filename` argument preserves the file's configured formatting context; passing `-` emits a candidate without rewriting that file. Do not use repository-wide write-mode formatting or `ruff check --fix`. The SHA checked by LocalHost must come from the same fresh read used to generate the candidate.

- [ ] **Step 4: Verify GREEN**

Run Appendix A with `HTTP_EXECUTOR_PHASE=formatted` and rerun `ruff format --check src tests scripts`. Expected: final bytes equal the exact locked formatter output, formatted ASTs equal the pure-renamed ASTs, unaffected files remain byte-identical, and formatting passes.

- [ ] **Step 5: Review the exception**

Review the formatter delta separately from the rename. Record the exact 15-file exception and Ruff version. The only production delta beyond the name itself is the necessary `runtime.py` line compaction. Retain the strict gates; do not generalize the exception to arbitrary whitespace or comment changes. Task 3 now provides the full post-format regression run.

### Task 3: Verify the complete regression suite and static contracts

**Files:**

- Test: `tests/`.
- Read: `pyproject.toml`, `uv.lock`, `.github/workflows/ci.yml`.
- Modify/Create: none expected; a discovered missed reference is corrected within Task 1's scope.

- [ ] **Step 1: Confirm the existing coverage matrix**

These are existing tests, not instructions to add duplicate cases. `H` below means `tests/providers/test_http_executor.py`; `B` means `tests/providers/test_bounded_http_executor.py`.

| Invariant | Existing coverage to preserve |
|---|---|
| JSON response, status retries and safe logs | `H::test_http_executor_retries_retryable_status_and_hides_sensitive_payloads` |
| Text is returned directly; empty success remains accepted | `H::test_request_text_returns_body_without_json_decode_or_payload_logging`; `H::test_http_executor_request_text_allows_empty_success_body` |
| Decode failure is not retried | `H::test_http_executor_classifies_invalid_json_as_protocol_failure_without_retry` |
| Text status/transport classification | `H::test_http_executor_request_text_retries_retryable_statuses`; `H::test_http_executor_request_text_maps_non_retryable_status_without_retry`; `H::test_http_executor_request_text_retries_transport_failure` |
| Redirect rejection, Retry-After and cancellation | `H::test_http_executor_classifies_redirect_as_status_failure_before_json_decode`; `H::test_retry_after_delta_seconds_overrides_backoff`; `H::test_retry_after_cancellation_propagates_without_later_request` |
| Each physical attempt reserves a permit; denied attempts do not send | `H::test_every_http_retry_reserves_a_rate_permit`; `H::test_rate_wait_timeout_is_terminal_without_an_http_attempt` |
| Custom decoder input and diagnostic ordering | `B::test_response_decoder_receives_response_headers_and_content`; `B::test_custom_decoder_emits_one_post_decode_diagnostic` |
| Bounded reads, whole-attempt deadline and cleanup | `B::test_bounded_response_enforces_actual_byte_limit`; `B::test_bounded_response_deadline_covers_whole_attempt`; `B::test_bounded_response_preserves_read_failure_or_cancellation_during_close` |
| Bounded hooks validation | `B::test_bounded_request_rejects_response_hooks_before_dispatch` |
| Redaction and preview/event behavior | `H::test_http_executor_request_text_redacts_userinfo_query_and_fragment` and `tests/observability/` |
| Web/Academic/OA/LLM assembly, gates, clients and lifecycle | `tests/runtime/`, including `test_provider_proxy.py::test_families_mixed_modes_bind_each_client_to_its_provider` |
| Provider mapping, credential fallback and scheduling | `tests/providers/`, `tests/runtime/`, `tests/scheduler/` and `tests/orchestrators/` |
| Search/fetch/paper/LLM, daemon and MCP behavior | `tests/acceptance/`, `tests/academic/`, `tests/cli/`, `tests/daemon/` and `tests/mcp/` |

Parameterised test names without `[...]` select all existing cases. The full suite also covers the remaining error-handling specification invariants; do not narrow the acceptance run to the examples in this table.

- [ ] **Step 2: Run the complete deterministic suite**

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --no-sync --extra mcp pytest -q
```

Expected: all deterministic tests pass; existing opt-in network tests may skip. Record the actual pass/fail/skip summary. A targeted run does not replace this command because migrated imports and monkeypatches span the repository.

- [ ] **Step 3: Classify any failure without expanding scope**

For a failure, first check the renamed import, concrete type annotation, construction or patch-target binding. Correct a missed migration only. Compare an apparently unrelated failure with the recorded base using isolated verification; do not reset this worktree or modify another agent's checkout. Preserve failing evidence and report external/pre-existing blockers. Do not weaken assertions, modify fixtures or change transport behavior to force a green run.

If code changes again, rerun the structural verifier and affected tests, then obtain a passing full-suite result for the final content.

- [ ] **Step 4: Run the quality gates**

```bash
set -e
uv run --no-sync --extra mcp ruff format --check src tests scripts
uv run --no-sync --extra mcp ruff check .
uv run --no-sync --extra mcp mypy src tests scripts
git diff --check
```

Expected: each command exits 0, with no formatting, lint, type or whitespace errors. A remaining formatter issue must satisfy Task 2's narrowly justified process, not an unrestricted formatter sweep.

- [ ] **Step 5: Record evidence and retain CI scope**

Record commands, environment/Python version and actual counts. Keep CI's supported Python/platform matrix, dependency audit and secret-scan jobs unchanged. A local run does not claim to have executed the remote matrix. Once local regression and quality gates are green, continue to packaging rather than repeating optional tests.

### Task 4: Verify generated documentation and isolated wheel installations

**Files:**

- Read/execute: `scripts/build_docs.py`, `tests/mcp/wheel_smoke.py`.
- Read: `.github/workflows/ci.yml`, `pyproject.toml` and current maintained documentation.
- Generated only: worktree `site/` and `dist/`, both ignored.
- Modify/Create tracked files: none expected.

- [ ] **Step 1: Verify documentation references and build ownership**

Recheck current documentation for an actual old-symbol reference; do not rewrite historical `docs/designs/` files. Baseline inspection found no applicable current-doc edit.

Confirm `site/` belongs to this task's generated output before running the builder: `scripts/build_docs.py` removes and recreates that directory. It does not write generated output under `docs/site/`. If another session owns existing generated content, coordinate before replacing it.

- [ ] **Step 2: Build and check documentation**

```bash
set -e
uv run --no-sync --extra mcp python scripts/build_docs.py
uv run --no-sync --extra mcp python - <<'PY'
from pathlib import Path

assert Path("site/index.html").is_file()
assert Path("site/api/agent_search_gateway.html").is_file()
assert "{{PROJECT_VERSION}}" not in Path("site/index.html").read_text()
http_api = Path("site/api/agent_search_gateway/providers/http.html")
assert http_api.is_file(), "Expected generated HTTP module reference"
assert 'id="HttpExecutor"' in http_api.read_text(), "Renamed concrete class missing from API docs"
print("PASS: site outputs and concrete HttpExecutor API anchor")
PY
```

Expected: builder exits 0, expected files exist, version substitution succeeds, and the generated HTTP module documents the new class. If the locked pdoc template uses a different anchor representation, inspect the generated class declaration and correct this one-off assertion; do not change production code or a documentation generator to satisfy a guessed HTML shape.

- [ ] **Step 3: Build the distribution**

```bash
uv build
```

Expected: wheel and source distribution build successfully. Select the newly built wheel for this implementation. Do not silently choose an old wheel if `dist/` contains multiple versions.

- [ ] **Step 4: Run the existing base and MCP wheel smoke checks in isolated directories**

Run this as one shell invocation so its task-local variables persist. It requires exactly one wheel; if that condition is not met, specify the just-built artifact explicitly instead of deleting unrelated artifacts.

```bash
set -e
set -- "$PWD"/dist/*.whl
test "$#" -eq 1
test -f "$1"
wheel_path="$1"
wheel_smoke_dir="$(mktemp -d "$PWD/dist/issue28-smoke.XXXXXX")"

(
  export UV_TOOL_DIR="$wheel_smoke_dir/base-tools"
  export UV_TOOL_BIN_DIR="$wheel_smoke_dir/base-bin"
  uv tool install "$wheel_path"
  "$UV_TOOL_BIN_DIR/agent-search-gateway" --help
  "$UV_TOOL_BIN_DIR/agent-search-gateway" start --help
  "$UV_TOOL_DIR/agent-search-gateway/bin/python" \
    tests/mcp/wheel_smoke.py --mode base --bin-dir "$UV_TOOL_BIN_DIR"
)

mcp_wheel_requirement="$(
  uv run --no-sync --extra mcp python -c \
    'from pathlib import Path; import sys; print("agent-search-gateway[mcp] @ " + Path(sys.argv[1]).resolve().as_uri())' \
    "$wheel_path"
)"

(
  export UV_TOOL_DIR="$wheel_smoke_dir/mcp-tools"
  export UV_TOOL_BIN_DIR="$wheel_smoke_dir/mcp-bin"
  uv tool install "$mcp_wheel_requirement"
  "$UV_TOOL_DIR/agent-search-gateway/bin/python" \
    tests/mcp/wheel_smoke.py --mode mcp --bin-dir "$UV_TOOL_BIN_DIR"
)
```

Expected: CLI help, the base-install smoke and the MCP-install smoke all exit 0. Invoke the Python installed with each wheel, not `uv run python tests/mcp/wheel_smoke.py` from the source environment. The existing script re-executes with `-I`, verifies installed-package origin, and uses a temporary HOME, mocked HTTP and a task-owned daemon.

These tool directories are fresh and isolated, so no forced reinstall or shared tool-directory mutation is necessary. Apply command-local proxy restoration only if package downloads require it; do not print proxy values.

- [ ] **Step 5: Review generated artifacts and package outcomes**

Inspect tracked changes and confirm generated artifacts have not been staged. Report documentation, build and the two installed-wheel smoke outcomes separately. If local documentation/package verification is externally blocked, disclose the blocker and require the unchanged corresponding CI jobs to supply that evidence before claiming implementation acceptance; do not label unexecuted checks as passing.

### Task 5: Run bounded real-network smoke, review the final change and commit

**Files:**

- Test: `tests/integration/test_live_tavily_and_openai.py::test_live_tavily_search_response_shape`.
- Execute without modification: `src/agent_search_gateway/providers/http.py` through a one-off text smoke.
- Review: all implementation changes, the frozen inventory and acceptance results.
- Create/modify tracked tests or shared configuration: none.

- [ ] **Step 1: Confirm bounded, isolated smoke inputs**

Use the configured provider environment variables without displaying their values. Do not start or reuse a shared daemon. Representative JSON and text coverage is sufficient for this naming change; do not run every provider or rate-limit probes.

The following proxy assignment affects only each command. The JSON smoke uses the existing Tavily node; the text smoke directly constructs the renamed executor, with one attempt, a finite HTTP timeout and an overall deadline. `request_text()` does not accept `max_response_bytes` or `preview_bodies`; do not add those JSON-only arguments.

- [ ] **Step 2: Execute one JSON provider smoke**

```bash
https_proxy="${CODEXPRO_TOOL_HTTPS_PROXY:-${CODEXPRO_TOOL_ALL_PROXY:-}}" \
timeout 120s env WEB_SEARCH_RUN_INTEGRATION=1 \
uv run --no-sync --extra mcp pytest -q -rs --tb=short \
  tests/integration/test_live_tavily_and_openai.py::test_live_tavily_search_response_shape
```

Expected: one executed test passes. The existing test skips when `TAVILY_API_KEY` is unavailable; a skip is not successful network verification. It uses `RetryPolicy(3, 0.25, 2.0, 30.0)` and checks response shape, which also permits an empty result list. The outer timeout bounds the total run, including an unexpectedly long Retry-After.

If Tavily is unavailable, select one configured JSON provider's existing opt-in response-shape test after inspecting its guard, request budget and nodeid. Record the chosen alternative and actual outcome. Do not change provider or transport behavior to recover an upstream outage or quota failure.

- [ ] **Step 3: Execute one text response smoke**

```bash
https_proxy="${CODEXPRO_TOOL_HTTPS_PROXY:-${CODEXPRO_TOOL_ALL_PROXY:-}}" \
WEB_SEARCH_RUN_INTEGRATION=1 uv run --no-sync --extra mcp python - <<'PY'
import asyncio
import logging
import os
from pathlib import Path

import httpx
import agent_search_gateway.providers.http as transport
from agent_search_gateway.models import RetryPolicy

assert os.environ.get("WEB_SEARCH_RUN_INTEGRATION") == "1"
assert Path(transport.__file__).resolve() == (
    Path.cwd() / "src/agent_search_gateway/providers/http.py"
).resolve()

logger = logging.getLogger("issue28.text-smoke")
logger.handlers[:] = [logging.NullHandler()]
logger.propagate = False
logger.setLevel(logging.CRITICAL)

async def main():
    async with asyncio.timeout(25), httpx.AsyncClient() as client:
        executor = transport.HttpExecutor(
            client, RetryPolicy(1, 0, 0, 10),
            provider_name="public-text-smoke", logger=logger,
        )
        result = await executor.request_text(
            "GET", "https://docs.python.org/3/library/asyncio.html", stage="fetch"
        )
        assert isinstance(result, str) and result.strip()
    print("text smoke: PASS; maximum attempts=1")

try:
    asyncio.run(main())
except Exception as exc:
    print(f"text smoke: FAIL; category={type(exc).__name__}")
    raise SystemExit(1)
PY
```

Expected: a successful nonempty string, no raw response/body/credential output, and normal client cleanup. This verifies real text transport; it does not claim to exercise the complete Fetch pipeline. Existing deterministic acceptance tests cover that pipeline.

If the public URL cannot be reached, report the safe failure category and use another known public text/HTML endpoint with the same bounds if practical. Do not suppress failures or represent an unexecuted alternative as success.

- [ ] **Step 4: Complete the final review and evidence record**

Run Appendix A in `formatted` mode once for the final content, the new-name contract check, the old-symbol scan and `git diff --check`. Inspect all changed paths and both staged/unstaged changes using LocalHost `show_changes`.

Acceptance record:

| Evidence | Required result |
|---|---|
| New-name contract | Concrete `HttpExecutor` from the same module; old binding absent |
| Executable reference scan | Zero remaining `HttpJsonExecutor` references in source/tests/scripts |
| Pre-format structural result | Exact name substitution at the recorded implementation base |
| Final structural result | Exact expected Ruff output; AST equivalence; unaffected files byte-identical |
| Targeted and full regressions | Actual pass/fail/skip counts, with live skips separate |
| Format/lint/mypy/whitespace | All required checks exit 0 |
| Documentation and package | Built API reference, distributions and base/MCP wheel outcomes |
| Real-network JSON/text | Executed/pass/fail/skip, selected provider/URL and safe blocker classification |
| Changed files | Three production and 59 test/support files on this baseline; 15-file formatting exception |
| Scope | No alias, new API/dependency/protocol/config change, historical-doc rewrite or unrelated code change |

A remote matrix, audit or secret-scan result can be reported only when actually available. External blockers remain explicitly open verification items; report them without claiming full acceptance.

- [ ] **Step 5: Commit the coherent implementation and stop**

After applicable local gates pass, stage only the verified affected paths from the baseline record, not `git add .`. Inspect the staged diff before committing. A safe staging command for the recorded set is:

```bash
uv run --no-sync --extra mcp python - <<'PY'
import json
from pathlib import Path
import subprocess

state = json.loads(Path(".venv/http-executor-baseline.json").read_text())
subprocess.run(["git", "add", "--", *state["affected"]], check=True)
PY
```

After staged review:

```bash
git commit -m "refactor: rename shared HTTP executor"
```

If separately authorised current-doc edits were necessary after a changed base, review and stage those exact paths explicitly. Do not stage `site/`, `dist/`, `.venv/`, generated verification records or another agent's work.

Report the commit, worktree path, changed-file counts, verification evidence and any unresolved external blocker. Do not push, open a PR, close Issue #28 or begin additional cleanup as part of this implementation plan.

---

## Appendix A: exact transformation verifier

Run this same command after Task 1 with `HTTP_EXECUTOR_PHASE=rename`. After Task 2 and at final review, change only the first value to `HTTP_EXECUTOR_PHASE=formatted`. It reads the actual base recorded during preparation, so it does not accidentally compare against `HEAD` after an intermediate commit.

This is a one-off acceptance command. Do not add it as a permanent repository test. It verifies all tracked files in `src/`, `tests/` and `scripts/`, including unchanged fixtures; it permits no new/deleted files there. It also verifies the frozen `pyproject.toml`, `uv.lock` and any root Ruff configuration, including continued absence of optional Ruff configuration files, so the expected formatter output cannot drift with configuration changes.

```bash
HTTP_EXECUTOR_PHASE=rename uv run --no-sync --extra mcp python - <<'PY'
import ast
import hashlib
import json
import os
from pathlib import Path
import subprocess

def git(*args):
    return subprocess.check_output(["git", *args])

state = json.loads(Path(".venv/http-executor-baseline.json").read_text())
phase = os.environ["HTTP_EXECUTOR_PHASE"]
assert phase in {"rename", "formatted"}
for name, expected_digest in state["controls"].items():
    control = Path(name)
    actual_digest = hashlib.sha256(control.read_bytes()).hexdigest() if control.exists() else None
    assert actual_digest == expected_digest, f"Formatter configuration or lockfile changed: {name}"
tracked = [
    name for name in git("ls-files", "-z", "--", "src", "tests", "scripts").decode().split("\0")
    if name
]
assert set(tracked) == set(state["tracked"]), "Unexpected added/deleted tracked code or fixture"
untracked = git("ls-files", "--others", "--exclude-standard", "--", "src", "tests", "scripts")
assert not untracked.strip(), "Unexpected untracked code, tests, scripts or fixtures"
ruff = subprocess.check_output([".venv/bin/ruff", "--version"], text=True).strip()
assert ruff == state["ruff"], "Locked formatter changed since the baseline was recorded"
affected = set(state["affected"])
formatting = set()
for name in state["tracked"]:
    before = git("show", f"{state['base']}:{name}")
    renamed = before.replace(b"HttpJsonExecutor", b"HttpExecutor")
    expected = renamed
    if phase == "formatted" and name in affected:
        expected = subprocess.check_output(
            [".venv/bin/ruff", "format", "--stdin-filename", name, "-"], input=renamed
        )
        assert ast.dump(ast.parse(expected), include_attributes=False) == ast.dump(
            ast.parse(renamed), include_attributes=False
        ), f"Formatter changed renamed AST: {name}"
        if expected != renamed:
            formatting.add(name)
    actual = Path(name).read_bytes()
    assert actual == expected, f"Unexpected change outside the specified transformation: {name}"
    assert b"HttpJsonExecutor" not in actual, f"Residual old executable reference: {name}"
if phase == "formatted":
    assert formatting == set(state["formatting"]), "Formatter exception list changed"
changed_code = {
    name for name in git(
        "diff", "--name-only", state["base"], "--", "src", "tests", "scripts"
    ).decode().splitlines()
}
assert changed_code == affected, "Changed source/test/script set differs from frozen inventory"
print(
    f"PASS: phase={phase}; affected={len(affected)}; "
    f"tracked_files_checked={len(tracked)}; formatting_files={len(formatting)}"
)
PY
```

Expected baseline outcomes:

- `rename`: 62 affected files pass exact substitution; formatting has not yet been applied.
- `formatted`: the same 62 affected files pass the locked formatted-substitution check; 15 files require formatting and all their ASTs match the pure rename.
- Other tracked code and fixtures remain byte-identical to the recorded base.
- Any discrepancy is a real stop condition for that verification step; inspect it instead of changing the comparison to accept arbitrary differences.

## Specification coverage and planning self-review

| Specification requirement | Plan coverage |
|---|---|
| Direct concrete rename, same module, no alias/new API | Task 1 and new-name contract |
| Atomic imports, constructions, annotations, casts, type checks and patch strings | Exact 3 + 59 file inventory, Task 1 and Appendix A |
| Runtime composition and resource ownership preserved | Production transformation checks, runtime regressions in Tasks 1 and 3 |
| Narrow protocols, recording fakes, provider contracts and fixtures unchanged | Scope constraints and all-tracked-file comparison |
| Error/status/retry/timeout/rate/cancel/decoder/bounded-read behavior preserved | Existing coverage matrix and full regression in Task 3 |
| Safe logging, diagnostics, redaction and previews preserved | Transport and observability suites in Task 3; no method rewrites |
| Historical documents retained; current docs updated only for actual references | Scope constraints and Task 4 |
| Exact substitution plus explicitly justified formatting | Two-stage verification and measured 15-file exception |
| Complete deterministic testing, format/lint/types | Tasks 1–3 |
| Documentation/build/installed CLI and MCP smoke | Task 4 |
| Representative JSON/text real-network evidence with isolation and bounded cost | Task 5 |
| Real pass/fail/skip counts and honest blocker reporting | Tasks 3–5 acceptance record |

Type/name consistency checked during planning: all new concrete references use `HttpExecutor` in `agent_search_gateway.providers.http`; `HttpRequester` and `AcademicHttpExecutor` remain distinct unchanged protocols; `RetryPolicy` arguments remain `max_attempts`, `base_delay_seconds`, `max_delay_seconds` and `request_timeout_seconds`; the text smoke uses only actual `request_text()` parameters.

### Verification performed while authoring this plan

- Read the live issue and all three approved specifications.
- Inspected the HTTP executor, runtime assembly, LLM constructor boundary, requester protocols, affected-reference inventory, test selection and CI/build/smoke inputs.
- Confirmed three production files, 59 test/support files, no executable new-name collision, and no current-doc reference requiring an edit.
- Prepared only this worktree's ignored locked dev/MCP environment using `uv sync --offline --locked --group dev --extra mcp`.
- Ran an in-memory formatter comparison over all 62 affected files and AST comparisons for the 15 required formatting deltas; source files were not written.
- Implementation regression tests, documentation/package builds and real-network smoke have **not** been executed during plan authoring. Their commands and required evidence are specified above.
