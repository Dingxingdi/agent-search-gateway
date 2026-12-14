# Response Decoding, OA Enrichment, and Distribution Implementation Plan

**Goal:** Implement the approved response-decoding optimization, shared OA resolution cache and concurrency, tested package distribution, and Bright Data origin migration while preserving existing native provider and public gateway contracts.

**Architecture:** [docs/designs/architectures/20261214-performance-distribution.md](../architectures/20261214-performance-distribution.md)

**Error handling:** [docs/designs/error-handlings/20261214-performance-distribution.md](../error-handlings/20261214-performance-distribution.md)

**Testing:** [docs/designs/testings/20261214-performance-distribution.md](../testings/20261214-performance-distribution.md)

---

## Execution context

- Planning date: 2026-12-14.
- Worktree: /home/agent/agent-search-gateway/.worktrees/design-performance-distribution-20261213.
- Branch: design-performance-distribution-20261213. Continue here; do not create another task worktree, switch main, rebase the approved baseline, or alter another agent's files.
- Planning HEAD: 7c01f9f01d921a3022417302f7a003f56fd70083, containing the three approved specs.
- Application baseline: 0474d8907898eac3ae765a790ee1cac22478927e, v7.1.0, including DeepSeek PR #141.
- Issues: [#96](https://github.com/Dingxingdi/agent-search-gateway/issues/96), [#51](https://github.com/Dingxingdi/agent-search-gateway/issues/51), [#41](https://github.com/Dingxingdi/agent-search-gateway/issues/41). Their current text was read during planning. The approved spec deliberately replaces #51's TTL acceptance criterion with daemon-lifetime LRU eviction/restart.
- The global /home/agent/.codex/AGENTS.md was loaded through LocalHost. Project-root and worktree-root AGENTS.md do not exist; the worktree search found no deeper AGENTS.md. A fresh execution session loads applicable instructions before other operations.
- Paths below are worktree-relative unless explicitly absolute. Use the worktree's explicit LocalHost workspace_id, read/search/tree for inspection, and SHA-256 guarded edits for existing files. Re-read and coordinate on a concurrent change.
- Keep generated files, temporary benchmark snapshots, and acceptance evidence on LocalHost. Do not transfer a copy elsewhere. Leave .ai-bridge, installed user configuration, shared daemons, and unrelated processes alone.
- If network commands need the configured proxy, restore CODEXPRO_TOOL_*_PROXY for that command only, without printing values or changing global configuration.
- This document authorizes no production publication, tag creation, account changes, or external issue/PR messages. Those remain later authorized release/review operations. Implementation acceptance records external prerequisites accurately.

### Planning workflow

The writing-plans checklist is: read all three designs; confirm actual file structure and responsibilities; decompose implementation; write the plan; self-review requirement coverage and type consistency. The first four steps precede the final self-review record below. All implementation checkboxes intentionally remain unchecked.

The planning review used the existing code, tests, issue text, writing-plans, test-driven-development and its testing anti-pattern reference. Documentation-lookup was loaded for official API/installation checks; Context7 was unavailable in this session, so primary PyPA, PyPI and uv documentation was read directly. No application tests, benchmark, vendor smoke, package install, or publishing workflow was run during planning.

## Fixed scope and observed code constraints

1. HTTP parsing is a per-physical-attempt optimization. Standard JSON uses the existing HTTPX JSON semantics; XML uses ET.fromstring(response.text). Provider result mapping, HTTP/protocol/member retries, safe diagnostics, and public outputs keep their baseline behavior.
2. One CachedOAResolver wraps the existing PooledOAResolver once in Runtime. It stores at most 10,000 completed positive/definitive-negative outcomes, with no TTL, disk, timer, new resolver or configuration key.
3. OA eligibility is conservative: skip only when PDF, OA boolean, OA status and license are all complete under the current merge rules. False is a complete OA boolean. PDF alone is insufficient.
4. Schedule distinct eligible canonical DOIs concurrently; share equal DOI work through existing SingleflightGroup. Existing configured credential capacity/rate controls apply. There is no new OA semaphore and no implied HTTP connection bound.
5. Add PyPI publishing to the existing release pipeline, using the same verified wheel/sdist and provenance. Preserve GitHub Release and manual retries; reject incompatible same-version artifact bytes.
6. Change only Bright Data's example origin to https://ub.api.brightdata.com. Keep configured/custom origins, request paths, zones, authentication and stage-specific behavior.
7. No new runtime dependency, public command, schema, provider feature, automatic config migration, release version bump, or historical publication backfill.

| Current boundary | Consequence for implementation |
|---|---|
| HttpExecutor._request_response runs inspector, diagnostics, then status decisions; request_json parses after return | Carry a fresh context through that boundary. Moving unconditional decoding before status handling changes failures and is prohibited. |
| best_effort_diagnostics swallows ordinary callback errors | A missed callback migration can silently lose diagnostics while business results pass. Verify fields and actual decoder counts for every registered wire path. |
| request_json custom decoder uses deferred diagnostics | Keep Decodo Fetch and You.com MCP decoding at the existing accepted-success point. Their callbacks need metadata/safe closure state, not a default JSON parser. |
| request_text builds default text classifications before provider overlays | request_xml must preserve those defaults and overlays; a new XML method is not permission to change error categories. |
| arXiv/DBLP _parse_response combines syntax and envelope checks | Move only syntax ownership into the executor. Keep native envelope validation and exact adapter ProtocolFailure/cause after HTTP acceptance. |
| RecordingJsonExecutor/RecordingHttpExecutor bypass callbacks | Use them for request/projection tests only; real HttpExecutor + MockTransport is required for shared decoding and diagnostic assertions. |
| Runtime already injects one OAResolver into both orchestrators | Wrap once in _build_oa_resolver; no production orchestrator rewrite is needed. |
| SingleflightGroup cancels its shared future when its leader cancels | OA needs a local role/cancellation-state adapter; asyncio.shield alone does not protect a live follower search. Preserve Fetch semantics. |
| RuntimePaths.default uses Path.home(), not XDG variables | Isolated subprocess tests must use the existing private-home helper pattern; XDG-only isolation is insufficient. Do not repurpose the parent HOME/CODEX_HOME variables. |
| keyword-search supports --provider; url-fetch does not | Target Fetch through a private configuration containing only the chosen Fetch provider, never invent a Fetch selector. |
| Bright Data Search has an upstream-header inspector; Fetch does not | Preserve test_brightdata_fetch_does_not_inherit_search_header_inspection. |
| release.yml currently checks out inputs.tag_name without a refs/tags prefix | Verify an explicit tag ref, commit identity and existing SemVer-to-PEP-440 mapping before building. |
| Repository action allowlist omits pypa/gh-action-pypi-publish | Document the exact maintainer prerequisite; do not claim account/repository settings are already configured. |

## Confirmed file map

### Core production and release files

| Action | Exact path | Responsibility |
|---|---|---|
| Create | src/agent_search_gateway/providers/response.py | Internal read-only metadata view and lazy VALUE/ERROR/UNDECODED slot. |
| Modify | src/agent_search_gateway/providers/http.py | Select standard codec per request method, create fresh contexts, return their state across accepted response boundary, preserve retry/diagnostic/custom-codec ownership, add request_xml. |
| Modify | src/agent_search_gateway/providers/web/common.py | Requester callback typing and shared JSON diagnostics consume payload. |
| Modify | src/agent_search_gateway/providers/academic/common.py | Academic XML requester capability and shared JSON candidate diagnostics. |
| Modify | src/agent_search_gateway/providers/llm/common.py; src/agent_search_gateway/providers/llm/openai_chat.py | HTTP-envelope callback migration; model-output parsing is unchanged. |
| Modify/audit | Provider source paths in the inventory below | Migrate actual callbacks; preserve native request, validation, output and failure rules. |
| Create | src/agent_search_gateway/academic/cached_resolver.py | Completed LRU, canonical keys, single-flight and OA-local follower cancellation adaptation. |
| Modify | src/agent_search_gateway/academic/enrichment.py | Eligibility, stable unique DOI groups, concurrent owned lookups, fill-only ordered projection. |
| Modify | src/agent_search_gateway/runtime.py | Wrap PooledOAResolver exactly once. |
| Modify | config.example.toml | Bright Data example origin only. |
| Modify | scripts/verify_release_version.py | Exact tag/ref/HEAD verification alongside existing version mapping. |
| Create | scripts/verify_pypi_distributions.py | Standard-library artifact manifest, read-only index compatibility, missing-file staging and final verification. No repository imports or upload implementation. |
| Modify | .github/workflows/release.yml | Exact-ref event guards, checked artifact outputs and isolated pypi job. |
| Modify | README.md; RELEASING.md; docs/site/index.html; docs/maintainers/repository-settings.md | Install/source/version/config/lifecycle guidance, publisher prerequisites, immutable retry and partial-state recovery. |

### Focused test and measurement additions

Create tests/support/response_decoding.py, tests/providers/test_response_context.py, tests/providers/test_response_decoding.py, tests/providers/test_provider_response_decoding.py, scripts/benchmark_response_decoding.py, tests/scripts/test_benchmark_response_decoding.py, tests/academic/test_cached_oa_resolver.py, tests/academic/test_oa_enrichment_concurrency.py, tests/scripts/test_verify_pypi_distributions.py, tests/docs/test_installation_template.py, tests/integration/test_live_brightdata.py, tests/unit/test_brightdata_live_evidence.py, tests/integration/test_installation_smoke.py and tests/support/installation_smoke.py.

Extend the existing tests named in each task. Reuse tests/support/http.py, web_diagnostics.py, academic_diagnostics.py, native_llm.py, logging.py and controlled.py; do not build a second testing framework. Keep measurements/evidence temporary until safe aggregate results are appended to this plan's execution record. No raw vendor payload is a retained artifact.

### Complete HTTP provider inventory

Each Web row maps to the exact source src/agent_search_gateway/providers/web/<module>.py and existing test tests/providers/web/test_<module>.py. These are path expansions, not proposed new providers. Registration authority is providers/defaults.py plus providers/registry.py. There is no providers/web/registry.py.

J = standard HTTP JSON; T = plain text; C = existing custom decoder; dash = unregistered capability. A shared-helper-only row may need no source edit, but still needs real-executor count coverage.

| Module | Search | Fetch | Migration/coverage detail |
|---|---|---|---|
| anysearch | J | — | Direct Search diagnostics. |
| apify | J | J | Search diagnostics; Fetch shared helper. |
| baiduqianfan | J × 2 native branches | — | web_search and agentic_search each get their own attempt/context; inspector 200/429, diagnostics 429 only, preserve ValueError/RecursionError catches. |
| brave | J | — | Direct Search diagnostics. |
| brightdata | J | T | Search header inspector and empty-body distinction; no Fetch inspector. |
| context_dev | J | J | Fetch status-only diagnostics on non-success. |
| decodo | J | C | Search standard JSON; Fetch raw custom text/JSON/depth/integer behavior retained. |
| deepseek | J | J | Native endpoints, safe code/type allowlist and no previews. |
| doubao | J | J | Body-reading inspector; preserve per-stage retryable native code sets. |
| exa | J | J | Shared Search helper and native Fetch diagnostics. |
| firecrawl | J | J | Native callbacks for both stages. |
| jina | — | T | Plain-text regression; no standard decode. |
| keenable | J | J | Body inspector and shared Fetch helper. |
| langsearch | J | — | Native envelope/code diagnostics. |
| linkup | J | J | Native callbacks for both stages. |
| nimble | J | J | Non-success status-only branch stays zero-decode. |
| open_websearch | J | J | Body inspector; partial/all-engine failure behavior unchanged. |
| parallel | J | J | Search plus shared Fetch diagnostics. |
| scrape_do | J | T | Shared organic Search helper; text Fetch. |
| scrapegraphai | J | J | Registered despite being absent from example config; include both. |
| scraperapi | J | T | Shared organic Search helper; text Fetch. |
| scrapingant | — | J | Native Fetch diagnostics. |
| scrapingdog | J | T | Registered despite being absent from example config. |
| serpapi | J | — | Shared organic Search helper. |
| tavily | J | J | Shared Search and native Fetch diagnostics. |
| tinyfish | J | J | Search and shared Fetch diagnostics. |
| valyu | J | J | Native Search; Fetch non-success status-only. |
| youcom | J/C | J/C | REST body inspector plus separate MCP JSON/SSE custom routes; count each route. |
| yuanbao | J | — | Outer HTTP JSON shared; Pages item JSON strings remain independently parsed. |
| zenrows | J | T | Search standard JSON, Fetch text. |
| zhihu | J × 2 native branches | — | zhihu_search and global_search each counted; preserve ordering/partial failure. |

Academic/OA sources and tests:

| Source (under src/agent_search_gateway/providers/academic/) | Existing test (under tests/providers/academic/) | Representation |
|---|---|---|
| core.py | test_core.py | J via common candidate helper |
| crossref.py | test_crossref.py | J via common candidate helper |
| openalex.py | test_openalex.py | J via common candidate helper |
| semantic_scholar.py | test_semantic_scholar.py | J |
| valyu.py | test_valyu.py | J; fixture tests/fixtures/providers/valyu/paper_search.json |
| unpaywall.py | test_unpaywall.py | J success; 404/non-2xx metadata-only |
| arxiv.py | test_arxiv.py | XML Atom |
| dblp.py | test_dblp.py | XML result/hits |

LLM coverage uses tests/providers/llm/test_openai_chat.py, test_openai_responses.py, test_anthropic_messages.py and test_gemini_interactions.py with tests/support/native_llm.py. The latter three implementations inherit NativeLLMClient; do not manufacture no-op source edits. Preserve src/agent_search_gateway/providers/web/_youcom_mcp.py, _json_projection.py, providers/agent/antigravity_cli.py, body_preview.py and nested model-output parsing as documented exceptions.

## Execution order and verification conventions

Tasks 1–4 form the HTTP workstream; 5–8 form OA; 9 is Bright Data; 10–13 form distribution/docs; 14–15 integrate acceptance. Workstreams may be researched independently, but shared file edits are coordinated. The global HTTP callback switch in Task 3 is one coherent change: do not commit an executor that passes contexts to unmigrated callbacks.

For every new behavior in a task, perform one red → green → refactor cycle before the next behavior. Run the exact focused node when introduced, then the listed affected suite. An existing contract that already passes is regression coverage; record it as such instead of manufacturing a failure. A collection ImportError, syntax error, incorrect fixture or unavailable network is not the expected red assertion.

The preparatory and final evidence tasks use existing tests/real commands; they do not demand artificial new tests for paperwork. Full suite means the affected component suite at each task, and all repository gates at Task 15. Do not repeatedly run unrelated full suites after every mechanical edit.

All offline test commands run from the named worktree with integration disabled. Before Task 1, prepare that worktree's environment with uv sync --locked --all-groups --extra mcp; a missing environment/dependency is not a TDD failure. New script/module names and interfaces below are fixed planning choices, not claims the files already exist.

## Task 1: Freeze baseline contracts and prepare comparable measurements

**Files:**

- Create: tests/support/response_decoding.py.
- Create: tests/providers/test_response_decoding.py; tests/providers/test_provider_response_decoding.py.
- Create: scripts/benchmark_response_decoding.py; tests/scripts/test_benchmark_response_decoding.py.
- Read/reuse: tests/support/web_diagnostics.py; tests/support/academic_diagnostics.py; tests/support/native_llm.py; tests/providers/test_http_executor.py; tests/providers/test_bounded_http_executor.py.
- Docs: testing spec §§2.1, 2.3, 2.5 and the provider inventory above.

- [x] **Step 1: Write the failing test and establish the oracle**

Introduce test_standard_json_diagnostics_and_result_share_one_decode using a real HttpExecutor, native shared diagnostics and MockTransport. Construct fixture bytes before installing a spy that wraps and delegates to the real httpx.Response.json. Assert output/diagnostic fields independently and count one actual wire decode. Add the equivalent current arXiv/DBLP adapter fixture case counting ET.fromstring.

Capture baseline successes, malformed-body failures, status/inspector precedence, retry requests/delays and safe event fields using existing tests. Preserve baseline expected values; ignore elapsed time and generated IDs only. Keep ordinary passing regression assertions distinct from the new expected-one-decode assertion, which must fail on the baseline.

Design the small benchmark's fixed workloads: Tavily Search small/large; body-bearing DeepSeek Fetch; one body-inspector Search; arXiv small/large XML; malformed accepted JSON and 429→success. Both DeepSeek operations still receive correctness coverage. The harness accepts --source-tree, --measure counts|timing|memory, --batches, --iterations and --output. It selects the requested source tree before importing any gateway module, uses actual adapters/executor, synthetic fixtures, and zero artificial retry sleeps.

- [x] **Step 2: Observe the real baseline failure**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/providers/test_response_decoding.py -k share_one_decode
~~~

Expected: correct native result and safe diagnostics, but assertion reports the observed duplicate actual decoder calls. Do not hardcode an invented baseline number into the report. Record failing JSON and XML examples before migrating production code.

- [x] **Step 3: Implement only test/measurement infrastructure**

The decoder spy delegates to the real decoder; it identifies each physical attempt and filters only the body under test. Separate fixture generation, nested JSON, custom codecs and DEBUG security projection from the count. Recording*Executor is not used to prove decoding.

The harness builds independent expected native outputs and a deterministic safe transcript; assert them before accepting timing results. Use a test that rejects an intentionally wrong expected outcome or invalid workload/measurement mode to validate the harness. Do not add timing thresholds or production instrumentation.

Prepare an immutable baseline snapshot with git archive, not a new worktree or branch switch. Retain the task-owned directory until the after measurements:

~~~bash
asg_perf_root="$(mktemp -d "$PWD/.performance-distribution-XXXXXX")"
git archive --format=tar --output="$asg_perf_root/base.tar" 0474d8907898eac3ae765a790ee1cac22478927e
mkdir "$asg_perf_root/base"
tar -xf "$asg_perf_root/base.tar" -C "$asg_perf_root/base"
uv run --extra mcp python scripts/benchmark_response_decoding.py --source-tree "$asg_perf_root/base" --measure counts --output "$asg_perf_root/before-counts.json"
uv run --extra mcp python scripts/benchmark_response_decoding.py --source-tree "$asg_perf_root/base" --measure timing --batches 5 --iterations 200 --output "$asg_perf_root/before-timing.json"
uv run --extra mcp python scripts/benchmark_response_decoding.py --source-tree "$asg_perf_root/base" --measure memory --batches 5 --iterations 200 --output "$asg_perf_root/before-memory.json"
~~~

Record the absolute evidence directory and interpreter/dependency versions for Task 15. The script being measured is the same harness for both trees; its production imports must resolve to the selected tree.

- [x] **Step 4: Verify the oracle and harness**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/scripts/test_benchmark_response_decoding.py
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/providers/test_http_executor.py tests/providers/test_bounded_http_executor.py tests/observability/test_provider_diagnostics.py tests/observability/test_provider_event_logging.py
~~~

Expected: baseline regression/harness checks pass. The new optimization assertions remain documented red until Task 3; do not commit a misleading passing expectation of duplicate parsing or claim this checkpoint is implementation completion.

- [x] **Step 5: Refactor test support without changing the oracle**

Keep instrumentation small and shared, fixture bytes deterministic and transcripts safe. Verify the source-tree selector is effective. Carry the red optimization tests into Tasks 2–3; the first HTTP implementation commit is made only after they and the full affected suite pass.

## Task 2: Introduce an attempt-local response context

**Files:**

- Create: src/agent_search_gateway/providers/response.py.
- Create: tests/providers/test_response_context.py.
- Read: src/agent_search_gateway/providers/http.py; src/agent_search_gateway/providers/web/brightdata.py.
- Docs: architecture §§3, 6; error-handling §§2.1–2.4; H03–H06, H11–H12, H25.

- [x] **Step 1: Write the failing test**

Test the internal view directly with a real HTTPX response and a real-decoder delegate: two payload demands return the identical dict/root and execute one decode; JSON null and all falsey values remain VALUE, not UNDECODED; two accesses to a failing decode raise the original ordinary exception object once decoded. A CancelledError or other BaseException is not stored.

The initial missing internal class is an explicit assertion inside the test before importing it, not an unhandled collection import error. Once the class exists, every subsequent cycle targets observable slot behavior. Test two contexts around the same raw response to prove their slots are independent, and check repr does not include body, headers, payload or exception text.

- [x] **Step 2: Run to verify the intended red assertion**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/providers/test_response_context.py
~~~

Expected: missing context contract, duplicate delegate calls, or missing value/error reuse, as appropriate for the current cycle; no syntax/fixture errors.

- [x] **Step 3: Implement the minimal internal view**

Use Python 3.11-compatible Generic/TypeVar syntax, not class ResponseContext[T] syntax requiring newer Python. Fix these names/types for subsequent tasks:

~~~text
ResponseContext[T_co] (T_co covariant):
    read-only status_code: int
    read-only is_success: bool
    read-only headers: ResponseHeaders
    read-only body_empty: bool          # available buffered bytes == zero, not whitespace
    read-only payload: T_co             # selected lazy decoder; VALUE or original ERROR

ResponseHeaders:
    read-only Mapping[str, str] view with get_list(key, split_commas=False)
    delegate HTTPX case and repeated-header semantics; do not flatten to dict
~~~

The executor supplies metadata/body-availability and decoder closures; the view exposes no raw response, text/content property, .json(), dynamic __getattr__, or mutation API. Keep the slot private with a distinct sentinel for UNDECODED. Catch Exception only to remember an ordinary decoder failure; store successful None explicitly. Avoid a dataclass repr that prints closures/values.

A metadata-only context for a custom codec has no standard decoder. Accidental payload demand there raises a fixed internal error; it must never trigger default JSON, read an unavailable stream, or run a custom decoder before HTTP acceptance. body_empty is evaluated only when a current eligible callback requests it; it must not read/consume a stream.

No HTTP callback is switched in this task. No new XML use is introduced until Task 3, keeping this focused unit independently testable.

- [x] **Step 4: Verify the new context and existing boundary**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/providers/test_response_context.py tests/providers/test_http_executor.py tests/providers/test_bounded_http_executor.py
uv run --extra mcp mypy src/agent_search_gateway/providers/response.py
~~~

Expected: context behavior and old production paths pass. Task 1 optimization integration tests remain red until the atomic switch.

- [x] **Step 5: Refactor while green**

Keep response.py limited to metadata and decode lifetime. Retry, logging, HTTP status decisions and provider classification stay in their existing owners. Rerun the context suite after any cleanup; do not add provider caches, a generic codec registry or a raw-response compatibility shim.

## Task 3: Switch the HTTP boundary and every built-in callback together

**Files:**

- Modify: src/agent_search_gateway/providers/http.py; src/agent_search_gateway/providers/web/common.py; src/agent_search_gateway/providers/academic/common.py; src/agent_search_gateway/providers/llm/common.py; src/agent_search_gateway/providers/llm/openai_chat.py.
- Modify: all actual callback-defining Web/Academic files listed in the inventory; audit shared-helper-only and inherited paths without unnecessary edits.
- Modify: tests/support/http.py; tests/support/web_diagnostics.py; tests/support/academic_diagnostics.py; tests/support/native_llm.py.
- Modify: tests/providers/test_http_executor.py; tests/providers/test_bounded_http_executor.py; existing provider tests whose callbacks or XML fakes use the old contract.
- Test: tests/providers/test_response_decoding.py; tests/providers/test_provider_response_decoding.py; all tests/providers/ and the existing provider observability suites.
- Docs: architecture HTTP/provider sections; error-handling §2; testing H01–H25, complete provider inventory and D01–D09.

- [x] **Step 1: Write the failing integration tests**

Extend Task 1's real-executor tests to cover inspector → diagnostics → normal consumer identity, each falsey JSON value, and one complete native fixture per inventory wire path. Expectations come from existing native fixtures/tests, not from calling the production mapper to generate expected output.

Exercise both Baidu Qianfan branches and both Zhihu branches as distinct physical responses. Include every registered JSON Fetch path, Academic JSON/OA, both XML providers and all four LLM HTTP envelopes. Record payload identity where a callback and normal path both consume it. Non-success Nimble/Context.dev/Valyu and Unpaywall 404 must keep their existing zero-decode branches.

Before each family is changed, add the specific native regression assertions: method/endpoint/body, ordered output, candidate tolerance, safe event fields, exception/cause and physical/protocol/member attempt counts. Read any native parser called by diagnostics and confirm it does not mutate the shared object.

- [x] **Step 2: Run and observe duplicate decoding**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/providers/test_response_decoding.py tests/providers/test_provider_response_decoding.py
~~~

Expected on the baseline: optimization assertions fail with duplicate actual wire parsing; pre-existing native assertions pass. Status-only and plain-text zero-decode assertions may already pass and remain regression evidence.

- [x] **Step 3: Perform the coherent interface migration**

Lock these internal contracts:

~~~text
ResponseDecoder = Callable[[httpx.Response], object]              # unchanged custom hook
ResponseInspector = Callable[[ResponseContext[object]], ProviderResponseFailure | None]
ResponseDiagnosticExtractor = Callable[[ResponseContext[object]], Mapping[str, object]]

request_json(...) -> object
request_text(...) -> str
request_xml(...) -> ET.Element
~~~

Keep the aliases importable from providers/http.py so existing internal imports have one owner. The private response boundary selects one of json/xml/text/custom modes from the request method, never from Content-Type.

All inspector/diagnostic parameters, including XML and metadata-only custom callbacks, use ResponseContext[object]. At XML-only consumers, narrow the selected payload to ET.Element with typing.cast after accessing context.payload; the executor-selected codec supplies that invariant. Apply the corresponding internal str narrowing if request_text returns the slot value. Do not narrow a callback parameter to ResponseContext[ET.Element], create a second callback alias, add Any, parse again, or add a new native validation/error branch for this typing conversion.

~~~text
for each physical response in HttpExecutor.operation:
    preserve send, bounded reads, cleanup, preview and transport metadata
    create a fresh ResponseContext[object] for this attempt
        json decoder: existing response.json
        xml decoder: ET.fromstring(response.text)
        text value: response.text, no JSON/XML parser
        custom mode: metadata-only context, no standard decoder
    execute existing inspector with context at the existing eligible point
    in the existing finally:
        unless defer_diagnostic and response.is_success and inspector_failure is None:
            compute the old text defaults internally for text/XML modes
            call best-effort provider diagnostics with context
            keep the exact default/selected/inspector/transport overlay precedence
    preserve inspector outcome, HTTP retry/status and final acceptance decisions
    return both raw response and its context in an executor-private result
        plus the same attempt number, start time and safe diagnostic fields

accepted request_json:
    standard path reads context.payload inside the original exception boundary
    custom path calls response_decoder(raw_response) once at the old point
        then runs deferred diagnostics(context) and old failure-field merge
accepted request_xml:
    return the selected ET.Element from context.payload
    let ET.ParseError escape to the existing adapter mapping boundary
accepted request_text:
    return selected text with the old whitespace/empty classification
~~~

Preserve that exact deferral eligibility and event ownership, including returned inspector failures and unexpected inspector exceptions. Accepted custom diagnostics must not run both before and after the decoder.

An executor-private tuple/result may retain raw response alongside context for custom decoding and text defaults; no provider callback receives that raw response. Do not store state in response.extensions, monkey-patch HTTPX, or memoize by response identity. Keep the log context dictionary distinct from the new response_context variable.

Standard JSON keeps the original ValueError → ProtocolFailure conversion, message/cause and diagnostics assignment. Other ordinary errors such as RecursionError are not newly mapped. Preserve the inspector finally path and callback eligibility for bounded/unread responses. No decoder is invoked for incomplete/size-rejected/unsupported-encoding bodies.

Migrate helpers and consumers in this coordinated sequence, keeping the change uncommitted until complete:

1. Change common callback aliases/helpers and LLM HTTP-envelope diagnostics. Preserve independent _decode_json_object model-content parsing.
2. Change all Web callback signatures and replace only ordinary wire-body response.json() with context.payload. Keep the existing exception catches and status gates. Replace Bright Data's raw empty-bytes check with body_empty and preserve ResponseHeaders.get_list semantics.
3. Change Academic JSON callbacks. Unpaywall 404/non-2xx classification must not demand payload.
4. Add AcademicHttpExecutor.request_xml with the same applicable keyword parameters as its previous request_text path. Switch arXiv/DBLP requests, extract native root validation as _validate_response_root, and preserve exact parser/envelope errors. Diagnostics catch the shared ET.ParseError/root and classify it without parsing again. The adapter catches ET.ParseError after accepted request_xml and raises the original provider-specific ProtocolFailure from that exact cause.
5. Keep custom ResponseDecoder signatures raw. Decodo Fetch diagnostics uses only is_success; You.com MCP diagnostics reads its existing safe closure dictionary. Preserve Decodo integer/depth/projection rules and MCP JSON/SSE, id checks, strict constants, deadline, size and cleanup behavior.
6. Add request_xml to the existing recording fakes, recording response_mode="xml" and returning an Element or raising ET.ParseError from supplied XML. Update the arXiv/DBLP recording-mode assertions. These fakes still do not establish real-executor counts.
7. Update direct callback tests, especially test_yuanbao.py, and diagnostic monkeypatch annotations in Decodo, ZenRows, LangSearch, Nimble, Context.dev, Web/Academic Valyu and Zhihu. Do not change independent HTTPX response event hooks in live tests.

Do not alter Search's request for content, provider validation, retries, result admission, nested string JSON, Antigravity stdout parsing, or the DEBUG redaction scanner.

- [x] **Step 4: Verify the complete boundary and affected suites**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/providers/test_response_context.py tests/providers/test_response_decoding.py tests/providers/test_provider_response_decoding.py
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/providers tests/observability/test_provider_diagnostics.py tests/observability/test_provider_event_logging.py
uv run --extra mcp mypy src tests scripts
~~~

Expected: one actual decode per demanded standard representation and physical attempt; original native outputs/errors/diagnostics; zero default JSON decoding in custom/text paths; no callback typing failures. This is the first complete green checkpoint for Tasks 1–3.

- [x] **Step 5: Refactor and commit the coherent HTTP change**

Remove now-unused raw-response imports and duplicate syntax parsing. Keep provider business validation separate from standard syntax decoding. Re-run affected tests after cleanup. Commit all coupled HTTP context/executor/helper/provider/fake changes together once green; never leave a provider subset behind a new global contract.

## Task 4: Complete HTTP fault, privacy and capability regression coverage

**Files:**

- Modify: tests/providers/test_response_decoding.py; tests/providers/test_provider_response_decoding.py.
- Modify: tests/providers/test_http_executor.py; tests/providers/test_bounded_http_executor.py.
- Modify: tests/providers/web/test_deepseek.py; tests/providers/web/test_decodo.py; tests/providers/web/test_youcom.py; tests/providers/web/test_brightdata.py.
- Modify as required by a missing assertion: tests/providers/academic/test_arxiv.py; tests/providers/academic/test_dblp.py; tests/providers/academic/test_unpaywall.py; tests/observability/test_provider_diagnostics.py; tests/observability/test_provider_event_logging.py.
- Read/reuse: tests/acceptance/test_deepseek.py; tests/unit/test_deepseek_live_evidence.py; tests/doctor/test_deepseek_no_network.py.
- Docs: H03–H25, D01–D09; error-handling §2.

- [x] **Step 1: Add focused failure and privacy assertions**

Work through the H matrix without turning tests into one large scenario. Cover:

- VALUE(None), false/zero/empty values; same failing ValueError object reused; ordinary non-ValueError decode failure keeps its original mapping.
- 408/429/5xx recovery and exhaustion, distinct malformed/valid/null bodies, repeated raw Response instance, simultaneous calls on one executor, and transport failure after a received response.
- Inspector returned retryable/nonretryable failure, unexpected inspector exception, optional diagnostics failing before/after payload access, and status/inspector precedence over malformed JSON/XML.
- DEBUG-off WARNING retry fields, DEBUG-on redaction/preview restrictions, authoritative transport metadata overlays, and unchanged http_failed/provider_response_diagnostic ownership.
- No decode on pre-response cancellation/rate/transport failure, bounded unread error bodies, byte/deadline/encoding rejection; no later attempt after cancellation.
- arXiv/DBLP empty valid results, wrong roots, DBLP missing hits, ET.ParseError cause/message and original text-default overlays. No XML syntax failure becomes an HTTP retry.
- Decodo custom decoder exactly once after acceptance and standard JSON zero; You.com MCP accepted/rejected/custom failure/deferred diagnostics, JSON and SSE routes, no preview.
- DeepSeek both native endpoints: query-only Search, url-only Fetch, no need_content/count injection, local input limits/userinfo, summary/snippet/raw_content mapping, metadata/Markdown UTF-8 rejection, 200 errors, non-2xx safe scalar code/type and all native retry/status cases.

A narrow inventory assertion may compare the registered capability set to the exercised case set and inspect only migrated ordinary callback code for raw wire parsing. Document custom/nested/observer exceptions; do not globally ban json.loads or rewrite integration observers.

- [x] **Step 2: Run each added assertion before a fix**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/providers/test_response_decoding.py tests/providers/test_provider_response_decoding.py
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/providers/web/test_deepseek.py tests/providers/web/test_decodo.py tests/providers/web/test_youcom.py tests/providers/academic/test_arxiv.py tests/providers/academic/test_dblp.py
~~~

Expected: already-preserved invariants pass; any uncovered migration defect must fail at its independent count/output/exception/log assertion before a production correction. Do not change baseline expectations to accept the new behavior.

- [x] **Step 3: Correct only demonstrated migration defects**

Use the smallest change in the owning executor/helper/adapter. Preserve existing native catch sets (notably Baidu Qianfan ValueError/RecursionError), callback status gates, default classifications and cleanup. Add no new logging field, exception family, retry budget or content transformation just to simplify a test.

- [x] **Step 4: Verify all HTTP and DeepSeek regressions**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/providers tests/observability
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/acceptance/test_deepseek.py tests/unit/test_deepseek_live_evidence.py tests/doctor/test_deepseek_no_network.py
uv run --extra mcp mypy src tests scripts
~~~

Expected: complete provider/capability inventory covered; no secret/URL/prompt/body/exception leak; all existing acceptance contracts pass. Retain the measured baseline for Task 15.

- [x] **Step 5: Refactor tests and record HTTP coverage**

Consolidate genuinely shared count/fixture setup without hiding native expectations. Record each inventory path's test and actual counts in the eventual acceptance table. A correctly preserved baseline invariant needs no additional production change.

## Task 5: Cache successful OA outcomes in a bounded LRU

**Files:**

- Create: src/agent_search_gateway/academic/cached_resolver.py.
- Create: tests/academic/test_cached_oa_resolver.py.
- Read: src/agent_search_gateway/providers/contracts.py; src/agent_search_gateway/models.py; src/agent_search_gateway/academic/normalization.py; src/agent_search_gateway/providers/pooled.py; src/agent_search_gateway/providers/academic/unpaywall.py.
- Docs: architecture OA state decisions; error-handling §3.1; O05–O15.

- [x] **Step 1: Write the failing cache behavior tests**

Construct the wrapper around a recording resolver and then a real pooled Unpaywall/HttpExecutor/MockTransport path. Test canonical DOI variants; successful immutable OAResolution including is_open_access=False; definitive 404→None; ordinary raised failures followed by a new successful call; and direct invalid DOI preserving the underlying ProtocolFailure.

Use capacity=2: insert A/B, hit A, insert C, then query B. Prove eviction by underlying calls and repeat for negative entries. Check the default 10,000 boundary through eviction/hit behavior, separate instances, and lack of time-driven expiry. Do not rely only on a private dict length.

- [x] **Step 2: Run to verify missing reuse or wrong admission**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/academic/test_cached_oa_resolver.py
~~~

Expected: the intended absence of cached reuse/bounded admission fails; after the class exists, new cases fail on actual call count/value/eviction behavior.

- [x] **Step 3: Implement completed-result storage**

Fix the constructor and protocol:

~~~text
CachedOAResolver(resolver: OAResolver, *, capacity: int = 10_000)
name = resolver.name
async resolve(doi: str) -> OAResolution | None

canonical = normalize_doi(doi)
if canonical is None:
    return await underlying.resolve(original doi), without caching or coalescing
if canonical is in OrderedDict:
    move to MRU; return stored value, including None
value = await underlying.resolve(canonical)
only after a normal return:
    store exact immutable OAResolution or None; move to MRU
    evict oldest completed entries until within capacity
return value
~~~

Validate a positive internal capacity; no public config or clock. Do not store exceptions, PaperRecord, credentials, HTTP responses or per-call swallowed-failure None. Keep the wrapper outside the pool, though Runtime wiring waits for Task 8. No cleanup timer, persistence, or public cache-control method.

- [x] **Step 4: Verify cache behavior and native no-match**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/academic/test_cached_oa_resolver.py tests/providers/academic/test_unpaywall.py
~~~

Expected: repeated positive/negative resolutions avoid additional underlying calls; failures retry on later calls; invalid DOI error and 404 semantics remain native; bound and recency hold.

- [x] **Step 5: Refactor the value/miss distinction**

Keep explicit membership for negative hits, and make all cache writes go through one small normal-return path. Re-run the focused suite. State in the implementation record that refresh is eviction/new Runtime, not TTL.

## Task 6: Coalesce OA lookups without cross-caller cancellation

**Files:**

- Modify: src/agent_search_gateway/academic/cached_resolver.py; tests/academic/test_cached_oa_resolver.py.
- Read/reuse: src/agent_search_gateway/concurrency.py; tests/support/controlled.py.
- Regression: tests/runtime/test_singleflight.py; tests/orchestrators/test_url_fetch_singleflight.py.
- Docs: error-handling §3.2; C02–C05, C08–C12, C17.

- [x] **Step 1: Write deterministic coalescing and cancellation tests**

Use Events/barriers and bounded waits. Concurrent normalized-equal misses share one underlying resolve for success, definitive None and ordinary failure. Stage a race where an outer cache miss precedes a previous leader's cache commit but leadership is acquired afterwards; the new leader must recheck the completed LRU.

Cancel one follower while a leader and another follower remain. Separately cancel the leader while a still-live follower has another DOI pending. Test simultaneous own-follower and shared-future cancellation, later retry after cleanup, and cancellation after a valid completed write.

The wrapper-level leader-cancel test must assert a private ordinary failed-lookup exception for the still-live follower, not a successful None. Tests release gates and join their tasks in finally.

- [x] **Step 2: Observe duplicate calls or leaked cancellation**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/academic/test_cached_oa_resolver.py -k 'singleflight or follower or leader or cancellation'
~~~

Expected: without coalescing there are duplicate underlying calls; a naive shield-only implementation incorrectly cancels a live follower or returns a cacheable None.

- [x] **Step 3: Reuse the existing primitive and adapt only OA**

~~~text
cache miss:
    role = unknown for this resolve invocation
    SingleflightGroup[str, OAResolution | None].do(
        canonical,
        leader factory that rechecks LRU, awaits underlying, commits valid value,
        on_leader records leader,
        on_follower records follower,
    )

if do raises CancelledError:
    task = asyncio.current_task()
    if this invocation was follower AND task is not None AND task.cancelling() == 0:
        raise private _SharedOALookupCancelled(RuntimeError) with fixed safe text
            from None
    otherwise:
        re-raise CancelledError
~~~

Bind task = asyncio.current_task(). Convert shared-future cancellation only when this invocation is a follower, task is not None, and task.cancelling() == 0; otherwise re-raise CancelledError. This preserves strict Optional typing and keeps unknown/own cancellation exceptional. Preserve the existing role callbacks and group cleanup. Do not immediately rejoin, spin on a cancelled future, start a detached leader/retry, return None for this failure, or change generic SingleflightGroup behavior.

Commit the successful LRU value before the group resolves followers. Ordinary failures and cancelled attempts never enter the completed cache.

- [x] **Step 4: Verify OA and unchanged Fetch semantics**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/academic/test_cached_oa_resolver.py tests/runtime/test_singleflight.py tests/orchestrators/test_url_fetch_singleflight.py
~~~

Expected: one equal-key leader, safe follower cancellation isolation, later retries after failed/cancelled work, no cache pollution. Existing generic leader cancellation still cancels its generic followers as its current test requires.

- [x] **Step 5: Refactor without enlarging concurrency ownership**

Keep _SharedOALookupCancelled private to cached_resolver.py; do not add public errors or a daemon service. Re-run deterministic interleavings after cleanup. The resolver owns completed entries and the primitive, never detached network tasks.

## Task 7: Resolve eligible DOI groups concurrently with owned cleanup

**Files:**

- Modify: src/agent_search_gateway/academic/enrichment.py; tests/academic/test_oa_enrichment.py.
- Create: tests/academic/test_oa_enrichment_concurrency.py.
- Read/reuse: src/agent_search_gateway/concurrency.py::join_cleanup; src/agent_search_gateway/credential_pool.py cleanup pattern.
- Regression: tests/academic/test_paper_aggregator_identity.py; tests/academic/test_paper_aggregator_merge.py.
- Docs: O01–O04, O09–O10, O16–O17; C01, C06–C13.

- [x] **Step 1: Write eligibility, ordering and ownership tests**

Test complete four-field records with OA True and False; each missing field individually; PDF-only and OA-only records; no resolver/no DOI; canonical-equivalent duplicates with mixed complete/incomplete records. Assert exact immutable record equality and unchanged landing URL, identifiers, sources and ordering.

Hold three distinct DOI lookups at Events and require all to enter before any is released. Complete them in reverse order, with one ordinary failure; output still follows input order and retains the failed DOI's original record. Repeated failed DOI within one call invokes once, but a subsequent call retries.

Using the real wrapper, cancel a leader enrichment while an unrelated follower enrichment also resolves another DOI. The follower retains the cancelled shared DOI's original record and finishes its other DOI. Cover own cancellation, resolver-origin CancelledError, repeated cancellation and unexpected orchestration exit with all owned children settled.

- [x] **Step 2: Observe serial/over-eager/cleanup failures**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/academic/test_oa_enrichment.py tests/academic/test_oa_enrichment_concurrency.py
~~~

Expected before modification: complete records still query, distinct DOI barrier cannot all enter, or cancellation ownership assertions fail. Use bounded liveness waits; never leave blocked tasks when a red assertion fires.

- [x] **Step 3: Implement stable groups and explicit child ownership**

~~~text
if resolver is None: return a copy of records
compute canonical DOI and eligibility once per record
eligible means DOI exists and fill-only resolution could change a field:
    pdf_url is None OR is_open_access is None OR not oa_status OR not license
collect unique eligible canonical DOIs in first-occurrence order

for each unique key:
    create an owned task running one resolver lookup
    retain existing safe logical provider_started/completed/failed logs
    ordinary exception -> failed outcome for this enrichment only
    CancelledError -> propagate

gather independent lookup outcomes
in finally on every exit:
    cancel unfinished owned children
    create a coroutine returning None that awaits all children with return_exceptions
    await join_cleanup(create_task(that cleanup coroutine))
map original records in original order:
    only eligible records with a valid resolution use unchanged _apply_resolution
    complete/no-match/failed records are retained
~~~

Do not pass gather's Future directly to create_task. Preserve the original initiating cancellation after joining, including resolver-origin CancelledError. No sibling cancellation on an ordinary per-DOI failure. No network await under a cache-wide lock and no new fixed semaphore.

Keep _apply_resolution's existing truthiness/null precedence. Do not trim OA status/license, overwrite existing fields, infer OA from sources/DOI prefixes, or change admission/output. Aggregation already validates canonical DOI; direct invalid wrapper input keeps its underlying failure.

Update the existing rate-wait test's scheduling assumption: test_oa_rate_wait_timeout_retains_paper_and_logs_safe_reason must wait for a controlled Event before advancing ManualClock, not assume one asyncio.sleep(0) reaches the gate.

- [x] **Step 4: Verify enrichment and immutable paper behavior**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/academic/test_oa_enrichment.py tests/academic/test_oa_enrichment_concurrency.py tests/academic/test_cached_oa_resolver.py tests/academic/test_paper_aggregator_identity.py tests/academic/test_paper_aggregator_merge.py
~~~

Expected: no-op records skip, all distinct misses overlap, equal keys coalesce, failures stay local, original order and field precedence hold, and all owned children settle before cancellation leaves enrichment.

- [x] **Step 5: Refactor small local helpers**

Separate eligibility, one logged lookup and child settlement only where they clarify ownership. Keep failure-to-no-enrichment conversion in enrichment, never in the cross-request cache. Do not add HTTP attempt events for cache hits/followers.

## Task 8: Share the resolver across Runtime workflows

**Files:**

- Modify: src/agent_search_gateway/runtime.py.
- Modify: tests/runtime/conftest.py; tests/runtime/test_academic_runtime_assembly.py; tests/runtime/test_runtime_assembly.py.
- Modify: tests/orchestrators/test_paper_search_pipeline.py; tests/orchestrators/test_scoped_llm_search.py; tests/orchestrators/test_agent_search.py; tests/daemon/test_daemon_shutdown.py.
- Read/reuse: src/agent_search_gateway/orchestrators/paper.py::finalize_paper_hits; tests/support/agent_search.py.
- Regression: tests/runtime/test_provider_proxy.py; tests/runtime/test_credential_pool.py; tests/runtime/test_rate_gate.py; tests/orchestrators/test_agent_search_deadline.py.
- Docs: O14–O17; C13–C17; testing §3.3.

- [x] **Step 1: Write shared-lifetime and pool-boundary tests**

Assert Runtime.oa_resolver, PaperSearchOrchestrator.resolver and SearchOrchestrator._paper_resolver are the same wrapper; disabled remains None. Run direct Paper Search followed by generated LLM/Agent paper results through actual finalize_paper_hits, including scope=all. Repeat positive/negative DOIs and complete records; verify exact ordered paper JSONL/admission with one logical resolution across workflows.

Use real pool/Unpaywall/MockTransport to prove a hit bypasses credential selection, rate permits and HTTP; misses retain existing fallback/retry counts. Exercise capacity=1 and capacity=None, rate exhaustion/timeout under ManualClock, new Runtime refresh and shutdown while multiple enrichment children are active.

- [x] **Step 2: Verify failure at the shared resolver boundary**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/runtime/test_academic_runtime_assembly.py tests/orchestrators/test_paper_search_pipeline.py tests/orchestrators/test_scoped_llm_search.py tests/orchestrators/test_agent_search.py tests/daemon/test_daemon_shutdown.py
~~~

Expected before wiring: the configured resolver is still the unwrapped pool and repeated workflows make extra OA calls.

- [x] **Step 3: Wrap once and preserve existing assembly**

Change only Runtime._build_oa_resolver's enabled return to CachedOAResolver(PooledOAResolver(pool)). Keep existing injection and clients/shutdown flow.

Adjust tests/runtime/conftest.py::only_member to unwrap CachedOAResolver before its existing pool-member assertion; do not expose a fake _pool on the production wrapper. Change test_academic_and_oa_credential_endpoints_and_contacts to use two distinct DOIs for credential rotation/contact checks, then add a repeated DOI hit assertion. This preserves the original endpoint test's purpose.

Allow the local make_orchestrator helper in test_scoped_llm_search.py to accept an optional resolver. tests/support/agent_search.py::agent_orchestrator already accepts resolver. Keep other fakes local; do not wrap all global FakeOAResolver fixtures.

For shutdown, use the existing daemon test flow and assert enrichment children/leases/inflight have settled before Runtime.aclose. Change daemon production code only if a concrete demonstrated defect requires it; the expected implementation needs no new daemon lifecycle.

- [x] **Step 4: Verify both paper-producing paths and resource controls**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/runtime tests/orchestrators/test_paper_search_pipeline.py tests/orchestrators/test_scoped_llm_search.py tests/orchestrators/test_agent_search.py tests/orchestrators/test_agent_search_deadline.py tests/orchestrators/test_url_fetch_singleflight.py tests/daemon/test_daemon_shutdown.py tests/observability/test_provider_event_logging.py
~~~

Expected: one daemon-lifetime cache, unchanged pool controls and Fetch single-flight, deterministic paper outputs, and no resources surviving shutdown. A daily quota is not represented as a concurrency cap.

- [x] **Step 5: Refactor and record OA request reduction**

Record deterministic before/after logical and physical request counts for repeated positives, negatives, complete records and failures. Note capacity/rate assumptions and the approved no-TTL policy. Commit the OA work once its shared integration checkpoint is green.

## Task 9: Migrate the Bright Data sample origin and test native contracts

**Files:**

- Modify: config.example.toml; README.md; tests/docs/test_documented_config.py; tests/providers/web/test_brightdata.py.
- Create: tests/integration/test_live_brightdata.py; tests/unit/test_brightdata_live_evidence.py.
- Read/reuse: src/agent_search_gateway/providers/web/brightdata.py; tests/integration/test_live_deepseek.py; tests/integration/test_live_zenrows_decodo.py::_private_daemon.
- Docs: architecture Bright Data decision; error-handling §5; B01–B07, L03–L04.

- [x] **Step 1: Write the failing sample-origin and native-wire tests**

Change the exact example-config expectation in test_example_config_and_readme_document_all_new_provider_contracts to https://ub.api.brightdata.com. Parameterize existing Search/Fetch native tests over new origin, old origin, custom test origin and trailing slash. Assert the configured host exactly.

Preserve independent enable flags, credential references, rate settings, POST /request, Bearer auth, SERP zone + Google q/brd_json=1 + format=raw, and Fetch zone + target + format=raw/data_format=markdown. Search remains JSON and Fetch remains text. Retain repeated/case-varied/malformed header tests and test_brightdata_fetch_does_not_inherit_search_header_inspection.

Add offline validator cases for the new opt-in live probe: absent HTTP, wrong origin/stage, status failure, malformed envelope, zero usable Search results, empty Fetch content, cached-only Fetch, wrong final digest and downstream rejection cannot become a reported live success. Use synthetic evidence without real secrets/zones/bodies.

- [x] **Step 2: Run the origin and evidence tests**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/providers/web/test_brightdata.py tests/docs/test_documented_config.py tests/unit/test_brightdata_live_evidence.py
~~~

Expected: example origin assertion fails before the TOML edit; evidence validators reject missing/incompatible proof. Existing configured-host behavior may already pass and is preserved.

- [x] **Step 3: Apply the narrow migration and prepare isolated live tests**

Change only the existing example credential api_url. Document that existing installations edit only that selected credential's api_url and restart their foreground daemon; preserve key, zones, limits and custom origins. Do not rewrite historical designs or installed user files.

No hardcoded host or protocol change belongs in BrightDataAdapter. Its callback changes already belong to #96.

Add test_live_brightdata_search and test_live_brightdata_fetch, opt-in under WEB_SEARCH_RUN_INTEGRATION=1, reusing the private-daemon/isolated Runtime pattern. Build temporary in-memory/config settings from the existing credential references and required zones, with the new origin explicitly selected for both operations. Enable only the target Search/Fetch stage, start with fresh URLStore state, and clean up only resources created by the test.

Use independent HTTP observers to validate actual public endpoint, POST/native request shape, status and usable native result. Fetch validation must distinguish upstream adapter success from final gateway success; record explicitly if Judge/Safety is controlled by the fixture, as in the existing DeepSeek live tests. Retain only safe status/count/length/digest evidence. The test has no --provider flag for url-fetch.

- [x] **Step 4: Verify offline migration contracts**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/providers/web/test_brightdata.py tests/docs/test_documented_config.py tests/unit/test_brightdata_live_evidence.py tests/integration/test_live_brightdata.py
~~~

Expected: deterministic tests pass and live tests skip by default. Native Search header policy and text Fetch behavior remain separate. Actual new-origin connectivity is verified in Task 14, not inferred from MockTransport.

- [x] **Step 5: Refactor and keep origin evidence separate**

Reuse safe private-daemon helpers without adding a general smoke framework. Commit the config/docs migration separately from the generic HTTP refactor. If real new-origin protocol differs, record the safe observed difference and revisit only that narrow contract; do not silently add fallback or weaken validation.

## Task 10: Verify exact release tags and dispatch identity

**Files:**

- Modify: scripts/verify_release_version.py; tests/scripts/test_verify_release_version.py.
- Modify: .github/workflows/release.yml; tests/docs/test_open_source_contract.py.
- Read: pyproject.toml; src/agent_search_gateway/__init__.py; RELEASING.md.
- Docs: architecture release decisions; R01–R04, R09; error-handling §4.1.

- [x] **Step 1: Write exact-ref and event-contract tests**

Keep existing version tests unchanged: vX.Y.Z → X.Y.Z; vX.Y.Z-rc.N → X.Y.ZrcN; vX.Y.Z-pre.N → X.Y.ZaN. Continue rejecting malformed tags, leading zeros, unsupported prerelease kinds and build metadata.

Use temporary Git repositories for lightweight and annotated tags, a branch sharing the tag's name but pointing elsewhere, missing tag and wrong HEAD. Assert the peeled refs/tags/<tag> commit matches HEAD and is the returned identity.

Extend workflow contract tests for valid tag push and manual dispatch from refs/heads/main. Unauthorized dispatch refs must fail before checkout/build/privileged publication. Preserve release-tag concurrency and persist-credentials:false; reject interpolating untrusted tag text into executable run code.

- [x] **Step 2: Observe the missing identity/guard assertions**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/scripts/test_verify_release_version.py tests/docs/test_open_source_contract.py
~~~

Expected: new exact-tag/HEAD and workflow guard assertions fail; existing stable/rc/pre mapping passes.

- [x] **Step 3: Bind event, tag and package identity**

Add verify_tag_commit(tag: str, *, root: Path = ROOT) -> str. Validate tag syntax first with expected_package_version, then invoke Git with subprocess argument arrays and no shell:

~~~text
git -C root rev-parse --verify --end-of-options refs/tags/<tag>^{commit}
git -C root rev-parse --verify HEAD^{commit}
require equal commit ids; return the peeled tag commit
~~~

Keep the static AST/TOML package-version reads and existing positional tag CLI. The normal script invocation in a release checkout performs both identity and version checks.

In release.yml, add a fixed pre-checkout event/tag validation step using environment data for event name, ref and selected TAG_NAME. Produce a validated tag-ref step output, then pass that exact refs/tags/<tag> to checkout with fetch-depth:0 and persist-credentials:false. Never interpret a same-named branch as the release tag.

After checkout, independently compare the explicit peeled tag ref and HEAD in a small fixed workflow step before executing checked-out project commands. This preserves the guard even if a manually selected older tag contains the older version-verification script; do not assume a historical tag already has newly added script functions. Contract-test this fixed workflow logic against the same temporary Git cases.

Keep the existing tag-pattern trigger, supported manual route, prerelease handling, and release-${{ inputs.tag_name || github.ref_name }} concurrency. No new public release command, tag movement or version automation.

- [x] **Step 4: Verify temporary refs and unchanged version contracts**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/scripts/test_verify_release_version.py tests/docs/test_open_source_contract.py
~~~

Expected: exact tag/HEAD checks pass in valid test repositories and fail on wrong/missing/ambiguous refs; supported package mapping remains unchanged. Do not run the tag/HEAD CLI against this untagged implementation HEAD and label the expected mismatch a regression.

- [x] **Step 5: Refactor input handling and retain compatibility**

Keep reusable version parsing pure. All user/event input is validated data passed through env/argv, not shell fragments. Update the old assertion locking the ambiguous checkout expression to the approved exact-ref contract, while retaining the rest of the existing release gates.

## Task 11: Verify immutable PyPI distribution identity and partial states

**Files:**

- Create: scripts/verify_pypi_distributions.py; tests/scripts/test_verify_pypi_distributions.py.
- Read/reuse: scripts/verify_release_version.py; tests/scripts/test_verify_release_version.py.
- Docs: error-handling §4.2; P01–P14; primary references below.

- [x] **Step 1: Write pure artifact and index-decision tests**

Use temporary synthetic wheel/sdist archives with independent known SHA-256 values and an injected index client. Cover one exact expected wheel plus one exact sdist, internal name/version metadata, missing/extra/malformed/symlink artifacts and changed bytes after initial verification.

For version-specific index data, test definitive absent version, valid empty file set, one matching file, both matching files, mismatching digest, unexpected/duplicate filename, missing/invalid SHA, wrong name/version, malformed JSON/schema, HTML error page, redirects, 401/403/429/5xx, timeout, TLS/network failure and untrusted path/shell characters.

Test missing-file staging retains exact bytes, a recheck detects a remote-state race, final verification requires the complete expected set, and post-upload index failure never claims a complete release. Simulate partial upload failure as a failed current run followed by a fresh compatibility decision; no real upload is invoked.

- [x] **Step 2: Run each missing decision before implementing it**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/scripts/test_verify_pypi_distributions.py
~~~

Expected: focused manifest/compatibility/staging/completion assertion failures, not network access or fixture errors.

- [x] **Step 3: Implement a standalone standard-library verifier**

Use these consistent boundaries:

~~~text
inspect_distributions(directory: Path, *, expected_version: str) -> dict[str, str]
    validate exactly agent_search_gateway-<version>-py3-none-any.whl
    and agent_search_gateway-<version>.tar.gz for the current pure-Python package
    validate static archive metadata without extracting/executing/importing the project
    reject extra files, symlinks, malformed names/metadata and version mismatch
    return basename -> lowercase SHA-256

parse_index_response(status, final_url, content_type, body,
                     expected_name, expected_version) -> dict[str, str] | None
    fixed HTTPS PyPI version endpoint; no arbitrary endpoint from metadata
    validate info.name / info.version and top-level urls
    validate each filename and digests.sha256; reject duplicates/unexpected files
    only a definitive expected-endpoint not-found response maps to None

missing_distributions(expected, existing) -> tuple[str, ...]
    reject every existing mismatch or unexpected file
    return only missing expected basenames in deterministic order

stage_missing(source, destination, *, expected, missing) -> None
    verify full source identity again
    create a fresh task-owned upload directory
    copy only validated missing basenames and verify copied hashes
~~~

Only a fixed-origin, nonredirected JSON 404 with the documented/observed not-found contract qualifies as absence; HTML/proxy/ambiguous 404 does not. Planning's read-only probe of https://pypi.org/pypi/agent-search-gateway/7.1.0/json returned 404, application/json, {"message":"Not Found"} on 2026-12-14. That establishes neither project ownership nor future availability.

Use bounded requests with normal TLS verification and sanitized fixed failure reasons. Never fetch or execute a URL supplied by index metadata. No HTTP failure other than definitive absence permits publication.

The module uses no __file__, local package import or runtime gateway dependency, so the exact same source can run as fixed workflow code. Its small supported-tag/version mapping is checked against expected_package_version on stable/rc/pre and invalid cases.

Define CLI modes preflight, stage and verify. preflight accepts the validated release tag and directory, emits expected version and filename/digest manifest as safe machine-readable output; stage accepts that expected identity, rechecks PyPI and prepares only missing files; verify rehashes local files and requires remote completeness. There is no upload subcommand. JSON identity and paths are treated as data, with strict allowed package/version/basename validation.

- [x] **Step 4: Verify decisions without production network access**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/scripts/test_verify_pypi_distributions.py tests/scripts/test_verify_release_version.py
uv run --extra mcp mypy scripts/verify_pypi_distributions.py tests/scripts/test_verify_pypi_distributions.py
~~~

Expected: P01–P14 decision cases pass; all mismatch/unverifiable paths fail closed; staging contains only genuinely missing compatible artifacts; tests make no real PyPI requests or uploads.

- [x] **Step 5: Refactor pure decisions away from side effects**

Keep response parsing, set/digest comparison and path validation independently testable. Read archives as data only. Keep safe evidence limited to version, expected filenames/digests and fixed outcome/error status.

## Task 12: Wire isolated Trusted Publishing to the existing release pipeline

**Files:**

- Modify: .github/workflows/release.yml; tests/docs/test_open_source_contract.py; tests/scripts/test_verify_pypi_distributions.py.
- Modify: RELEASING.md; docs/maintainers/repository-settings.md.
- Read: .github/workflows/ci.yml; scripts/verify_pypi_distributions.py.
- Docs: R03–R10, P07–P14; architecture release flow and error-handling §4.

- [x] **Step 1: Write privilege, artifact and partial-retry contract tests**

Assert per-job boundaries rather than searching the whole YAML for a permission string:

- top-level permissions remain empty;
- build is read-only and runs existing locked sync/audit/format/lint/type/test/docs/build before upload;
- both destination jobs depend on build and provenance;
- one distributions artifact contains the exact wheel/sdist, no independent publisher rebuild;
- provenance retains only its existing scopes;
- GitHub Release owns contents:write; PyPI owns necessary id-token:write and environment pypi;
- PyPI has no checkout, project import/install/build, downloaded verifier code, long-lived token/password, or skip-existing:true;
- recheck/stage precedes upload, upload uses only the missing-file directory, and final complete verification runs even if there was nothing to upload;
- upload failure and final verification failure fail the run, preserving visible partial state;
- existing GitHub create/update and prerelease behavior remain behind compatibility and local-identity verification.

Add a test that extracts the fixed workflow verifier block, dedents it and compares it exactly with scripts/verify_pypi_distributions.py. This is a deliberate mechanically checked duplicate necessitated by the no-project-code privileged boundary, not a second implementation.

- [x] **Step 2: Observe absent publisher and gate failures**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/docs/test_open_source_contract.py tests/scripts/test_verify_pypi_distributions.py
~~~

Expected before workflow edits: job-local permission, fixed-verifier, compatibility ordering and partial-upload assertions fail.

- [x] **Step 3: Connect verified data to fixed publishing logic**

Statically embed the standalone verifier source in a reviewed multiline workflow env block named PYPI_VERIFIER_SOURCE. Do not load it from artifacts, selected-tag checkout, network responses or build-generated outputs in the privileged job. A quoted python3 -c "$PYPI_VERIFIER_SOURCE" invocation executes this fixed workflow code. All tag/manifest/index inputs remain validated argv/env data.

~~~text
build:
    existing exact-tag/version and quality gates
    uv build -> one wheel + one sdist
    fixed verifier preflight against version-specific PyPI state
    output version, tag_commit and validated filename/SHA manifest
    upload the same distributions artifact

provenance:
    download the same artifact and retain existing attestations

publish (GitHub):
    download same artifact
    fixed verifier rehash/check compatibility before compatible asset create/update
    retain existing --verify-tag, prerelease and compatible --clobber flow

pypi-publish (ubuntu-latest, environment pypi, only id-token:write):
    download same artifact
    fixed verifier stage rehashes against build manifest, rechecks current index
    upload only if missing_files is nonempty
    official pinned publisher packages-dir: pypi-upload/
    fixed verifier verify requires complete exact remote files
~~~

Keep the expected manifest in validated build outputs or a separate data boundary, never an extra file inside dist/* that could be attested/uploaded as a distribution. Validate it again in each consumer. If a manual rebuild differs from already published bytes, stop; neither a matching version string nor --clobber makes it compatible.

The official candidate pin resolved and action.yml inspected during planning is:

~~~yaml
uses: pypa/gh-action-pypi-publish@7245906fb61fa33a13554f9d5fb856fe61758086 # v1.14.3
with:
  packages-dir: pypi-upload/
  skip-existing: false
  verify-metadata: true
  verbose: false
  print-hash: true
~~~

Before committing the workflow, review the remaining publisher implementation at that exact commit (including its generated Docker action path and OIDC/upload scripts); do not equate resolving a SHA with a complete action audit. Keep official default Trusted Publishing/attestations; supply no user/password/token. Keep pinned existing actions.

Document the activation prerequisites without changing accounts/settings:

| Setting | Required value or rule |
|---|---|
| PyPI project | agent-search-gateway; availability/ownership confirmed by maintainer |
| Trusted Publisher owner | Dingxingdi |
| Repository | agent-search-gateway |
| Workflow | release.yml |
| Environment | pypi |
| GitHub deployment rules | Allowed release tags and protected main for authorized manual retry |
| Actions allowlist | Include the reviewed full-SHA official pypa/gh-action-pypi-publish invocation |
| Release governance | Protect tags and workflow changes; configure prerequisites before allowing the first intended publishing run |

If the project does not yet exist, document Pending Publisher; no API-token fallback. The implementation commits workflow support but does not trigger it or change the environment. Missing OIDC/setup must remain a visible operational failure/blocker, not a claimed successful release.

Describe both partial destination states, rerun of failed jobs with retained original artifacts, and the current one-day artifact retention. Do not assume same-version rebuilds are reproducible. If original compatible bytes are unavailable, a new version is required; do not delete remote files or move tags.

- [x] **Step 4: Verify contracts and fixed-code parity**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/docs/test_open_source_contract.py tests/scripts/test_verify_pypi_distributions.py tests/scripts/test_verify_release_version.py
~~~

Expected: exact code parity, event/ref/permission/job dependencies, compatible partial upload, final verification and failure paths pass. Review the workflow's job graph and run an already available workflow linter if present. No production job is run as a test.

- [x] **Step 5: Refactor documentation and preserve release behavior**

Keep the normal CI verify job name/dependencies, Pages behavior and locked build flow unchanged. Ensure docs distinguish compatible GitHub update from immutable PyPI bytes and do not promise atomic two-destination rollback. Commit release automation only after focused contract tests pass.

## Task 13: Document tested installation and safe version-matched configuration

**Files:**

- Modify: README.md; docs/site/index.html; RELEASING.md; docs/maintainers/repository-settings.md.
- Modify: tests/docs/test_installation_contract.py; tests/docs/test_documented_config.py.
- Create: tests/docs/test_installation_template.py.
- Read/reuse: scripts/verify_release_version.py; src/agent_search_gateway/paths.py; tests/mcp/wheel_smoke.py.
- Docs: I01–I08; error-handling §4.3; primary uv references below.

- [x] **Step 1: Write documentation and executable-template contract tests**

Retain existing checkout installs, CLI aliases, MCP independence, doctor/start/status and locked developer/CI assertions. Add commands for PyPI unpinned/pinned/base/MCP, tagged official Git base/MCP, GitHub distribution and checkout installs, source-aware version changes, upgrade and uninstall.

Test the exact documented template procedure with fake download bytes and temporary destinations. Cases: stable/rc/pre mapping, unsupported installed dev/post/local version, existing config (including dangling symlink), download failure/truncation/invalid TOML, write failure, and a competing creator between initial existence check and final installation. Assert existing bytes stay unchanged and failed/interrupted acquisition leaves no partial config.

Execute the documented code block from the documentation in the test harness with dependencies/input isolated; do not test only an independently retyped implementation. Preserve the user's final path until a complete valid template can be installed without replacement.

- [x] **Step 2: Observe missing guidance and unsafe-template cases**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/docs/test_installation_contract.py tests/docs/test_installation_template.py tests/docs/test_documented_config.py
~~~

Expected: missing new installation/source/version/template guarantees fail. Existing instructions still pass unless explicitly superseded by the approved design.

- [x] **Step 3: Write commands and a no-overwrite template procedure**

Document PyPI commands as available only for a verified published release. The planning-time 7.1.0 endpoint was absent, so do not claim v7.1.0 is installable from PyPI. Use an explicitly selected published package version for pinned examples; current Git/local commands remain independently usable.

~~~text
PyPI latest stable (after first verified publication):
    uv tool install agent-search-gateway
    uv tool install 'agent-search-gateway[mcp]'

PyPI exact published version:
    uv tool install 'agent-search-gateway==<published PEP 440 version>'
    uv tool install 'agent-search-gateway[mcp]==<published PEP 440 version>'

Known official tagged Git example:
    uv tool install 'agent-search-gateway @ git+https://github.com/Dingxingdi/agent-search-gateway.git@v7.1.0'
    uv tool install 'agent-search-gateway[mcp] @ git+https://github.com/Dingxingdi/agent-search-gateway.git@v7.1.0'

Existing checkout:
    uv tool install .
    uv tool install '.[mcp]'

Upgrade current requirement:
    uv tool upgrade agent-search-gateway
Select a new pin/source/extra:
    uv tool install '<complete new requirement>'
Remove an old exact pin and select current stable:
    uv tool install --upgrade 'agent-search-gateway[mcp]'
Uninstall:
    uv tool uninstall agent-search-gateway
~~~

Angle-bracket published-version examples are documentation inputs, not literal acceptance commands; Task 14 supplies real available versions. Explain that uv upgrade respects the installed version constraint. Git-tag installs change version by selecting a new complete tagged requirement. A source checkout install does not follow repository edits automatically. Keep end-user tool dependency resolution distinct from uv sync --locked development/CI.

Document existing GitHub Release wheel/sdist installation and the three actual executable names: agent-search-gateway, asg and optional-functionality agent-search-gateway-mcp. The base wheel still contains the MCP executable; without the extra it retains existing dependency/help behavior.

The configuration procedure:

~~~text
read installed CLI version using the existing version output contract
map stable X.Y.Z -> vX.Y.Z
map X.Y.ZrcN -> vX.Y.Z-rc.N
map X.Y.ZaN -> vX.Y.Z-pre.N
reject unsupported/dev/post/local versions rather than guessing main
validate selected tag's package version agrees with installed version
construct only the official exact-tag config.example.toml URL
if destination exists (including symlink): preserve it
otherwise:
    create this operation's temporary file in the destination directory
    download completely with normal HTTPS/error handling
    parse TOML and verify the expected configuration shape
    flush and close the temporary file
    install via same-directory os.link(temp, destination)
        FileExistsError preserves the other creator's destination
    finally unlink only this operation's temporary file
~~~

Do not use os.replace over the destination, write partial download bytes directly to config.toml, silently use main, package the template, or add an init command. On an unsupported filesystem/link failure, leave config absent and report acquisition failure. Preserve existing config and results across upgrade/uninstall.

Keep doctor (configuration), foreground start, and status (running daemon) semantics. Stop the foreground daemon before an upgrade/uninstall and restart when appropriate; restart clears daemon-local state including OA cache. Include the Bright Data manual api_url migration in the same maintained instructions.

Adjust tests/docs/test_installation_contract.py::_section only as needed to correctly read nested Installation subsections: it currently truncates at the first ### even for a ## section. Do not weaken lifecycle assertions to work around new headings. Keep README/site instructions consistent; a generic main reference link must not be presented as the installed-version template.

- [x] **Step 4: Verify executable docs and build**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/docs/test_installation_contract.py tests/docs/test_installation_template.py tests/docs/test_documented_config.py tests/docs/test_open_source_contract.py
uv run --group docs --extra mcp python scripts/build_docs.py
~~~

Expected: all documented paths and mappings are consistent; the actual template snippet is non-overwriting and failure-safe; docs build succeeds. A mock download is not proof a future production PyPI version exists.

- [x] **Step 5: Refactor repeated instructions**

Keep one clear installation/source matrix and one exact-version template procedure. Cross-link maintainer prerequisites/recovery instead of duplicating divergent commands. Preserve locked developer instructions and no-TTL OA disclosure; commit maintained docs and their meaningful contract tests together.

## Task 14: Validate isolated installation and targeted live providers

**Files:**

- Create: tests/support/installation_smoke.py; tests/integration/test_installation_smoke.py.
- Reuse: tests/mcp/wheel_smoke.py; tests/integration/test_live_deepseek.py; tests/integration/test_live_brightdata.py.
- Reuse optionally: tests/integration/test_live_rate_limits_and_inputs.py::test_live_academic.
- Update after execution only: this plan's implementation acceptance record.
- Docs: I01–I08; L01–L06; testing §§4.3, 6.

- [x] **Step 1: Define isolated operational acceptance assertions**

The installation helper owns a TemporaryDirectory, isolated UV_TOOL_DIR/UV_TOOL_BIN_DIR/UV_CACHE_DIR, task-specific variable names, subprocess environment and cleanup. Use the existing wheel_smoke/private-home pattern so Path.home()-based configuration/cache/socket paths cannot reach the user's daemon. Do not change parent HOME, CODEX_HOME, shell profiles, existing uv tools or installed config.

Add an opt-in ASG_RUN_INSTALLATION_SMOKE=1 test module, skipped in ordinary offline CI. Base and MCP cases install the uniquely built wheel from a validated absolute file URI, assert package version and both CLI aliases, and run existing wheel_smoke.py using that installed environment's Python. Verify canonical command, asg, start/doctor/status help and existing MCP behavior. Base installation must not acquire the MCP SDK merely because the MCP entry point exists.

Add tagged Git/source/wheel route cases and version-change/upgrade/uninstall cases using known available compatible versions. For actual Git smoke, verify official v7.1.0 still resolves to its expected commit first; expected installed version is 7.1.0, not an imagined future version. Use known official v7.0.0/v7.1.0 tagged sources or a private local index built from those sources to demonstrate constraint preservation/change without relying on unpublished PyPI versions. Do not treat this as production PyPI acceptance.

Template cases exercise the actual docs snippet in isolated destinations with an exact existing tag and compare it with that tag's source; existing config survives upgrade and uninstall.

- [x] **Step 2: Check the acceptance harness before real operations**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/docs/test_installation_template.py tests/unit/test_brightdata_live_evidence.py tests/unit/test_deepseek_live_evidence.py tests/integration/test_installation_smoke.py tests/integration/test_live_brightdata.py
~~~

Expected: deterministic validators pass and opt-in operations skip. Any new helper defect gets a focused failing assertion before correction. Do not create a failing real upload or consume vendor quota to manufacture a TDD red phase.

- [x] **Step 3: Run only the intended installations and live operations**

Build the completed implementation and use the isolated helper for the same base/MCP wheel commands exercised by CI:

~~~bash
uv build
ASG_RUN_INSTALLATION_SMOKE=1 uv run --extra mcp pytest -q -s tests/integration/test_installation_smoke.py
~~~

Inside each isolated case, install through uv tool install --force with exactly one validated wheel requirement, then invoke:

~~~text
<isolated UV_TOOL_DIR>/agent-search-gateway/bin/python
    tests/mcp/wheel_smoke.py --mode base --bin-dir <isolated UV_TOOL_BIN_DIR>

<separate isolated UV_TOOL_DIR>/agent-search-gateway/bin/python
    tests/mcp/wheel_smoke.py --mode mcp --bin-dir <separate isolated UV_TOOL_BIN_DIR>
~~~

These are helper-resolved absolute paths, not shell wildcards or the user's installed executable. Check the sdist metadata/build route as data and in the isolated source installation case.

Run the two existing DeepSeek and two new Bright Data cases separately so each stage has independent evidence:

~~~bash
WEB_SEARCH_RUN_INTEGRATION=1 uv run --extra mcp pytest -q -s tests/integration/test_live_deepseek.py::test_live_deepseek_search
WEB_SEARCH_RUN_INTEGRATION=1 uv run --extra mcp pytest -q -s tests/integration/test_live_deepseek.py::test_live_deepseek_fetch
WEB_SEARCH_RUN_INTEGRATION=1 uv run --extra mcp pytest -q -s tests/integration/test_live_brightdata.py::test_live_brightdata_search
WEB_SEARCH_RUN_INTEGRATION=1 uv run --extra mcp pytest -q -s tests/integration/test_live_brightdata.py::test_live_brightdata_fetch
~~~

Use the environment credentials already provided by the operator and existing rate/proxy settings. Limit all configurations to the chosen provider/stage; never invoke every configured provider by default. Do not change actual user config or restart an existing daemon.

Optional, only when its existing contact configuration is suitable, the known small Unpaywall probe is:

~~~bash
WEB_SEARCH_RUN_INTEGRATION=1 uv run --extra mcp pytest -q -s 'tests/integration/test_live_rate_limits_and_inputs.py::test_live_academic[unpaywall]'
~~~

A repeat-cache live probe is optional; deterministic tests already prove repeated physical request suppression. Do not perform bulk live OA queries or paid load tests.

- [x] **Step 4: Verify each operational result independently**

For each provider/stage, record actual endpoint, HTTP attempt count/status, safe outcome, result/candidate count or body length/digest, native adapter acceptance, final gateway outcome and fixture-controlled downstream stages. Record cleanup. Never retain credentials, zones, raw fetched content, prompts, private URLs or unsanitized exception strings.

Expected for Bright Data: both operations reach https://ub.api.brightdata.com/request using their original protocol and produce a usable native result. No request to the old origin and no local URL cache substitution is acceptable evidence.

If credentials, balance, zone, network, throttling or an observed vendor contract block a case, preserve the actual failing/blocked status and the verified layer. Report the operational gap for maintainer disposition; do not label a mocked/partial result a live pass. If the current task is cancelled, clean up owned resources and preserve the report.

Production PyPI/OIDC publication remains a separate external gate. After a later authorized first release, verify exact files/hashes from PyPI, install the exact published base/MCP versions in new isolated environments and verify their corresponding config tag. This plan does not create that release or enable account settings.

- [x] **Step 5: Refactor only demonstrated harness problems and record evidence**

Use existing private-daemon cleanup and safe evidence validators. Re-run only the affected operational case if a harness fix changes its proof. Preserve all known blockers and clearly separate local-wheel/Git mechanics from production PyPI installability.

## Task 15: Record before/after measurements and run release-quality gates

**Files:**

- Reuse: scripts/benchmark_response_decoding.py; all implemented test modules.
- Read: .github/workflows/ci.yml; .github/workflows/release.yml; RELEASING.md.
- Update: implementation checkboxes and acceptance record in docs/designs/plans/20261214-performance-distribution.md.
- Docs: testing §§2.5, 3.3, 7 and blocking criteria.

- [x] **Step 1: Check remaining acceptance gaps**

Review every coverage row below against actual tests/evidence. Resolve missing behavior tests before calling implementation complete. Do not add a new test merely to assert a comment or the existence of an evidence file.

Confirm the final application tree matches the same source/fixture/diagnostic contract used for Task 1 measurements. Record the baseline and candidate commit ids, Python/HTTPX versions and fixture sizes. Verify all artifacts are synthetic/safe.

- [x] **Step 2: Compare genuine baseline and completed measurements**

Using Task 1's recorded task-owned evidence directory and the same environment/harness, repeat baseline if the harness or environment changed, then run the completed tree:

~~~bash
uv run --extra mcp python scripts/benchmark_response_decoding.py --source-tree . --measure counts --output "$asg_perf_root/after-counts.json"
uv run --extra mcp python scripts/benchmark_response_decoding.py --source-tree . --measure timing --batches 5 --iterations 200 --output "$asg_perf_root/after-timing.json"
uv run --extra mcp python scripts/benchmark_response_decoding.py --source-tree . --measure memory --batches 5 --iterations 200 --output "$asg_perf_root/after-memory.json"
~~~

Expected hard gate: each demanded standard body is decoded once per attempt, including failed decoding; previously undemanded paths remain zero; native output/error/retry/log transcripts match. Timings are observations, not an assumed percentage improvement. Report median and variability; measure allocations separately from timing, and disclose any higher peak from retaining shared payload/context overhead. DEBUG-off is the primary measurement; any DEBUG-on comparison must preserve identical preview behavior.

Record OA deterministic call-count reduction, eligible skip counts, equal-key coalescing and distinct-key overlap alongside configured rate/capacity assumptions. State explicitly there is no TTL.

- [x] **Step 3: Correct concrete defects, then run the required gates**

Do not weaken tests, alter dependency policy or add unrelated refactors to obtain a green result. Use focused red/green fixes for any remaining defect, then run:

~~~bash
uv sync --locked --all-groups --extra mcp
uv audit --locked --preview-features audit-command
uv run --extra mcp ruff format --check src tests scripts
uv run --extra mcp ruff check .
uv run --extra mcp mypy src tests scripts
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v
uv run --group docs --extra mcp python scripts/build_docs.py
uv build
~~~

Verify site/index.html and site/api/agent_search_gateway.html exist and no unresolved PROJECT_VERSION placeholder remains, using the existing docs artifact check. Reuse completed base/MCP wheel smoke from Task 14; rerun if subsequent changes affected packaging/entry points.

After final implementation commits, run the existing sensitive-URL revision check:

~~~bash
uv run --extra mcp python scripts/check_sensitive_urls.py --base 0474d8907898eac3ae765a790ee1cac22478927e --head HEAD
~~~

Retain normal CI secret-scan and verify aggregation. At the eventual authorized PR, verify the existing Linux Python 3.11/3.12/3.13/3.14 and macOS Python 3.12 matrix and quality/docs/package/secret-scan jobs. Do not claim local platforms or remote CI results that were not run.

- [x] **Step 4: Verify scope, artifacts and real results**

Use LocalHost show_changes for status/diff review. Confirm only intended source/tests/docs/workflow/measurement tools are tracked, and no dist/site/temp snapshot/cache/credentials or raw smoke results entered commits. Keep the original specs intact unless an independently approved design change occurs.

The implementation record must contain actual commands and pass/fail/skip counts, not only this plan's expected outputs. Include:

| Area | Required result |
|---|---|
| #96 | Every inventory path's test, actual decoder counts, unchanged native/diagnostic contracts, baseline vs after timing/allocation, custom-codec exceptions and DeepSeek coverage. |
| #51 | Positive/negative admission, later retry after failures, bound/recency, eligibility, shared Runtime, distinct/equal DOI concurrency, cancellation/shutdown and unchanged paper output. Explicit approved TTL replacement. |
| #41 | Tag/version/privilege and immutable-partial-state tests; identical fixed verifier; isolated base/MCP/source/Git/template/upgrade/uninstall proof; actual PyPI availability and pending external publication/setup gates. |
| Bright Data | Config/docs assertion, custom-origin compatibility, unchanged native request/header behavior, separate real Search and Fetch outcomes at new origin. |
| Repository | Exact final commits, local gates, platform limitations and later verified PR CI status. |

- [x] **Step 5: Final refactor, review and implementation handoff**

Apply only necessary cleanup and rerun evidence invalidated by it. Logically separate HTTP, OA, Bright Data and distribution/docs commits, while keeping the atomic HTTP switch coherent. One worktree and one eventual PR cover the approved combined scope.

The eventual PR description should explain that #51's original TTL criterion was replaced by the approved bounded daemon-lifetime LRU and describe freshness until eviction/restart. Do not post that reconciliation to the issue or create a PR during this planning-only task.

Stop implementation after local acceptance and truthful reporting of remaining external gates. Do not tag, publish, alter account protection or claim PyPI completion without the later authorization and evidence.

## Coverage and type-consistency review map

| Spec requirement / scenario group | Plan owner |
|---|---|
| #96 one standard decode, falsey values, lazy demand, reused failures, fresh attempts/concurrent calls (H01–H12) | Tasks 1–4; response context and real-decoder instrumentation. |
| Inspector/status precedence, best-effort diagnostic merge, DEBUG off, rate/transport/cancellation (H13–H19) | Tasks 3–4; baseline transcripts and existing HTTP/rate tests. |
| Bounded/unread bodies, text and custom codecs, XML mapping, private context (H20–H25) | Tasks 2–4; custom routes stay post-status; XML adapter errors stay adapter-owned. |
| Every registered capability, shared/inherited callbacks, Baidu/Zhihu branches, independent parsing exclusions | Inventory and Tasks 1, 3–4. |
| DeepSeek native fields, errors, status, privacy and gateway behavior (D01–D09) | Tasks 3–4; actual Search/Fetch in Task 14. |
| Genuine before/after measurements, no flaky speed threshold | Tasks 1 and 15. |
| Eligibility, field precedence, canonical keys, success/no-match admission, failures, LRU and no TTL (O01–O17) | Tasks 5, 7–8. |
| Distinct concurrency, equal-key coalescing, leader cache recheck, cancellation origins, joined children (C01–C12) | Tasks 6–7. |
| Shutdown, existing capacity/rate controls, no invented bound, unchanged generic Fetch (C13–C17) | Tasks 6–8. |
| Shared direct/LLM/Agent paper finalization and ordered admission/output | Task 8. |
| Supported tag/PEP440 mapping, event/ref/HEAD gates and normal release behavior (R01–R06, R09) | Tasks 10–12. |
| Scoped permissions, no privileged project execution, configured OIDC/environment failure (R07–R08, R10) | Task 12 and explicit external activation prerequisite. |
| Immutable files, partial state, races, failure injection, no skip-existing, safe data (P01–P14) | Tasks 11–12. |
| Installation/source/extra/version/config no-overwrite/lifecycle/docs contracts (I01–I08) | Tasks 13–14. |
| Bright Data new example, configured hosts, native Search/Fetch and manual migration (B01–B07) | Task 9; HTTP regressions in Task 4. |
| DeepSeek/Bright Data separate live gates (L01–L04) | Task 14. |
| Limited optional OA probe (L05) | Task 14; deterministic cache evidence remains mandatory. |
| First production PyPI release (L06) | Explicit pending external gate; no publication in planning or unapproved implementation. |
| Full repository checks, safe evidence, blocking criteria | Task 15. |

### Locked interface names

- ResponseContext[T_co].payload is the selected value or original ordinary decoder failure; JSON callbacks accept ResponseContext[object]. Python 3.11 uses Generic/TypeVar.
- ResponseHeaders preserves read-only Mapping plus HTTPX get_list semantics. body_empty means zero buffered bytes, not whitespace or missing stream.
- ResponseDecoder continues accepting httpx.Response; ResponseInspector and ResponseDiagnosticExtractor accept only ResponseContext[object].
- HttpExecutor.request_json returns object; request_text returns str; request_xml returns ET.Element. XML callbacks also accept ResponseContext[object]; request_xml and XML root consumers narrow the known XML payload internally to ET.Element (and text to str). All callback types/fakes migrate together.
- _validate_response_root in arXiv/DBLP validates an already parsed ET.Element. ET.ParseError mapping remains at the adapter's original post-status boundary.
- CachedOAResolver.resolve follows the existing OAResolver signature and returns only OAResolution or definitive None. _SharedOALookupCancelled is a private ordinary exception, never a cacheable result.
- enrich_paper_records keeps its existing input/output types and _apply_resolution semantics. Owned cleanup passes a Task[None] to join_cleanup.
- verify_tag_commit returns a peeled commit string after equality; expected_package_version retains tuple[str, bool].
- inspect_distributions/parse_index_response/missing_distributions/stage_missing share filename-to-SHA dictionaries; all expected identities are strictly validated before use.
- The fixed workflow PYPI_VERIFIER_SOURCE equals the standalone verifier source and never imports downloaded project code.

## Sources and implementation-time rechecks

The approved specs and baseline source are normative for gateway behavior. Primary references for the distribution steps (planning checks and future setup references are distinguished below):

- [PyPA publisher usage and inputs](https://github.com/pypa/gh-action-pypi-publish): job-local OIDC, separate artifact preparation, custom packages-dir and production duplicate behavior.
- [Publisher v1.14.3 source](https://github.com/pypa/gh-action-pypi-publish/tree/7245906fb61fa33a13554f9d5fb856fe61758086): annotated release tag was resolved to this commit; action.yml inputs were inspected, and the full implementation review remains Task 12.
- [PyPI version-specific JSON API](https://docs.pypi.org/api/json/): read the release's top-level urls, filename and digests.sha256.
- [PyPI Trusted Publisher setup](https://docs.pypi.org/trusted-publishers/adding-a-publisher/) and [Pending Publisher](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/): reference documents for the maintainer's separately authorized setup.
- [uv tools guide](https://docs.astral.sh/uv/guides/tools/): tool installation/source/extras and version-constraint-preserving upgrades.
- [Bright Data SERP reference](https://docs.brightdata.com/api-reference/rest-api/serp/serp-api) and [Web Unlocker reference](https://docs.brightdata.com/api-reference/rest-api/unlocker/unlock-website): approved spec references; actual new-origin compatibility is established by Task 14, not assumed from docs.

Recheck official action/source contracts at implementation time if the pin changes. Never substitute a floating branch for the reviewed full SHA. Recheck live package/tag availability when running installation/publication acceptance.

## Planning self-review

Completed on 2026-12-14. This records planning verification only; implementation remains unexecuted.

- Read the three approved specs, the linked issues, and the current executor, provider, OA, Runtime, release, documentation and test contracts before decomposing the work.
- Structural validation passed: 15 ordered tasks, 75 unchecked implementation steps, 3 valid local spec links, 92 explicit file references resolved to existing or proposed files, 17 explicitly proposed files, and 34 Bash blocks accepted by `bash -n`. Fences are balanced and there is no trailing whitespace.
- The coverage matrix maps all 113 test-design scenarios: H01–H25, D01–D09, O01–O17, C01–C17, R01–R10, P01–P14, I01–I08, B01–B07 and L01–L06. This is a mapping check, not evidence that those tests have run.
- Three independent static reviews covered provider/HTTP/Bright Data, OA/concurrency/Runtime, and release/install/acceptance. The resulting corrections explicitly return from invalid-DOI passthrough, guard the optional current task when classifying cancellation, narrow XML/text payloads inside consumers while retaining the common callback signature, and preserve the exact custom-decoder diagnostic deferral condition.
- No unresolved spec-coverage or interface-type inconsistency remains from those reviews. The plan explicitly preserves the external gates for production PyPI setup/publication, execution-time remote tag checks, complete publisher implementation review, real provider probes, measurements and isolated installation.

The validation above checks the plan as a document. No production implementation, application tests or release actions were performed during planning.

## Implementation acceptance record

Status: implementation complete. Tasks 1–15 passed local acceptance; production PyPI/OIDC, published-package installation and the remote CI matrix remain external gates. Application baseline is 0474d8907898eac3ae765a790ee1cac22478927e; starting plan HEAD is 66002a6fca559538ed8bec5d2c7a452974553882. No production release, external message or account change has been performed.

### Task 1 — baseline and measurement infrastructure

Completed on 2026-12-14. The five planned support/test/benchmark files are implemented and self-reviewed. The intended one-decode assertions fail on the baseline for Tavily, arXiv, DBLP, DeepSeek Search and DeepSeek Fetch: each actually decodes twice while native output and safe diagnostic assertions pass. These five optimization assertions remain intentionally red until Task 3; they are not a claimed green implementation checkpoint.

Executed from this worktree:

- `uv sync --locked --all-groups --extra mcp`: passed; Python 3.12.3, HTTPX 0.28.1.
- `WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/providers/test_response_decoding.py -k share_one_decode` and the matching `test_provider_response_decoding.py -k share_one_decode --tb=line`: five intended red count assertions in total.
- `WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/scripts/test_benchmark_response_decoding.py`: 7 passed.
- `WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/providers/test_http_executor.py tests/providers/test_bounded_http_executor.py tests/observability/test_provider_diagnostics.py tests/observability/test_provider_event_logging.py`: 489 passed.
- Targeted `ruff check`, `ruff format --check --diff` and strict `mypy` on all five new files: passed.

The immutable base archive and three safe aggregate measurement files are in `/home/agent/agent-search-gateway/.worktrees/design-performance-distribution-20261213/.performance-distribution-hLWve2`. The same benchmark ran with `--source-tree <evidence>/base --measure counts|timing|memory`; timing and memory each used `--batches 5 --iterations 200`, after 10 warmups per workload. It checks independently expected native results, requests, retry delays and safe DEBUG/WARNING event transcripts before measuring. Timing/memory runs have no decode spy and DEBUG is disabled. No real provider requests were made.

| Workload | Response bytes | Decodes per attempt | Median microseconds/op | Population SD microseconds | Median traced peak bytes/batch | Peak SD bytes |
|---|---:|---|---:|---:|---:|---:|
| tavily_small | 165 | 2 | 176.06 | 4.38 | 236387 | 1667 |
| tavily_large | 7703 | 2 | 381.20 | 4.54 | 243080 | 504 |
| arxiv_small | 205 | 2 | 298.96 | 6.68 | 282712 | 2702 |
| arxiv_large | 7849 | 2 | 1226.06 | 70.36 | 476891 | 1831 |
| deepseek_fetch | 79887 | 2 | 423.10 | 4.52 | 390150 | 630 |
| keenable_inspector | 66 | 3 | 179.25 | 2.98 | 235137 | 516 |
| malformed_json | 11 | 2 | 185.00 | 2.34 | 245055 | 368 |
| retry_429 | 14, 165 | 1, 2 | 376.13 | 2.79 | 294162 | 350 |

These offline measurements include response construction, executor and adapter work; they do not establish network speedup. Wire counts exclude fixture construction, nested JSON, custom codecs and the independent preview security scanner. No application production code is changed by Task 1.

### Task 2 — attempt-local response context

Completed and self-reviewed. Added `providers/response.py` and `test_response_context.py` only; no callback migration yet. Real JSON/XML delegates verify one decode and object identity, all falsey JSON values including null, original ordinary exception identity, BaseException/cancellation non-caching, independent contexts for the same raw response, case/repeated-header behavior, zero metadata decodes, unread-stream zero consumption, custom-mode guard, read-only interface and safe repr.

- `WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/providers/test_response_context.py tests/providers/test_http_executor.py tests/providers/test_bounded_http_executor.py`: 257 passed (20 context, 237 existing).
- `uv run --extra mcp mypy src/agent_search_gateway/providers/response.py tests/providers/test_response_context.py`: passed, 2 files.
- Targeted Ruff check and format --check for those files: passed.
- Intended RED assertions were observed before the corresponding minimal implementation; Task 1's five integration count assertions remain for Task 3.

The context constructor is keyword-only: status_code, is_success, HTTPX headers, buffered_body_size callback returning int or None, and optional decoder. None size means unavailable, not empty; decoder=None exposes metadata only.

### Task 3 — coherent executor and provider migration

Completed and self-reviewed. Fresh per-attempt contexts now span the private response boundary. Standard JSON/XML is shared by inspectors, diagnostics and the accepted consumer. Text keeps its previous semantics; Decodo and You.com MCP retain raw custom decoding only after HTTP acceptance. Native XML envelope/error mapping, exact custom diagnostic deferral, transport-field precedence, retries, callback eligibility and privacy are preserved. A parent review of the executor and arXiv/DBLP diff found no concrete contract deviation.

The initial 84-case RED matrix had 70 count-only failures: 46 with [2], 16 with [3], and 8 with [2,2], against one decode per demanded attempt. Fourteen status/custom guard cases already passed. Native requests, values and diagnostics stayed independently asserted. The complete migrated inventory covers 29 Web Search capabilities, 17 JSON Fetch capabilities, six text Fetch capabilities, custom Decodo Fetch, four additional You.com MCP JSON/SSE operation cases, five Academic JSON providers, both XML providers, Unpaywall and four LLM envelopes. Shared helpers extend the existing native candidate/error tests without replacing their expected values.

- `WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/providers/test_response_context.py tests/providers/test_response_decoding.py tests/providers/test_provider_response_decoding.py`: 97 passed.
- `WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/providers tests/observability/test_provider_diagnostics.py tests/observability/test_provider_event_logging.py`: 3728 passed.
- `WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/scripts/test_benchmark_response_decoding.py`: 7 passed; unchanged baseline native/request/event oracle accepts the migrated tree.
- `uv run --extra mcp mypy src tests scripts`: passed, 320 files.
- Targeted Ruff lint and format --check: passed on the 60 Task 3 files.

No ordinary callback retains raw wire parsing and the audited native parsers do not mutate shared payload/root objects. Task 4 owns additional dedicated failure/privacy/inventory drift assertions. The Task 1 baseline measurements remain unchanged for final comparison.

### Task 4 — HTTP fault, privacy and inventory regression

Completed and self-reviewed on 2026-12-14; changes are limited to nine test/support files. The coherent Tasks 1–3 application change is committed as `00c91618ed86afcfdab351fcc834cb0210db930b` (`perf: reuse decoded HTTP response payloads`).

Added actual decode counts for fresh attempts and concurrent calls, original JSON/XML exception identities and cause chains, inspector/status precedence, callback failure order, rate/transport/cancellation exits, rebuilt bounded responses, unread/rejected/oversize/invalid-encoding bodies, six text Fetch paths and both custom codecs. DeepSeek recovery/exhaustion and a safe 429 followed by malformed 503 verify exact retry delay, final-attempt metadata and DEBUG/WARNING privacy. Capability-to-case and scoped callback static audits cover the migrated inventory; independent nested/custom/preview parsing remains excluded.

Final commands and results:

- `WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/providers/test_response_decoding.py tests/providers/test_provider_response_decoding.py`: 100 passed.
- `WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/providers/web/test_deepseek.py tests/providers/web/test_decodo.py tests/providers/web/test_youcom.py tests/providers/academic/test_arxiv.py tests/providers/academic/test_dblp.py`: 932 passed.
- `WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/providers/test_http_executor.py tests/providers/test_bounded_http_executor.py`: 244 passed.
- `WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/providers tests/observability`: 4009 passed.
- `WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/acceptance/test_deepseek.py tests/unit/test_deepseek_live_evidence.py tests/doctor/test_deepseek_no_network.py`: 261 passed.
- `WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/scripts/test_benchmark_response_decoding.py`: 7 passed.
- `uv run --extra mcp mypy src tests scripts`: passed, 320 files.
- Targeted `ruff check --output-format concise` and `ruff format --check` on the nine changed files: passed.

These preservation regressions passed against the completed migration; no production defect was found or production change required. Interpreter-dependent recursion behavior is tested using a real HTTPX delegate followed by a deterministic injected RecursionError. No live provider request or final whole-repository acceptance is claimed by this checkpoint.

### Task 5 — bounded completed OA results

Completed and self-reviewed. Added `academic/cached_resolver.py` and `test_cached_oa_resolver.py`. The wrapper uses canonical DOI keys, explicit negative-hit membership, exact immutable result reuse and MRU promotion on hit/write; invalid DOI inputs pass through unchanged and exceptions never enter the cache. Default capacity is 10,000 and nonpositive capacity is rejected. Refresh occurs through eviction or a new Runtime/resolver instance; there is no TTL, timer or public cache setting.

The normalized pass-through RED implementation failed 15 intended reuse, bound/recency and capacity assertions; invalid-input passthrough and native Unpaywall ProtocolFailure already passed. Tests use observable underlying calls, including real pooled Unpaywall/HTTPX responses, positive/negative eviction, the default boundary, independent instances and later successful retry after failure.

- `WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/academic/test_cached_oa_resolver.py tests/providers/academic/test_unpaywall.py`: 31 passed.
- `WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q`: 9689 passed, 36 skipped at this checkpoint.
- `uv run --extra mcp ruff check src/agent_search_gateway/academic/cached_resolver.py tests/academic/test_cached_oa_resolver.py`: passed.
- Matching `ruff format --check` and `mypy` for the two files: passed.

Task 4's test checkpoint is committed as `73a533198a78922c9a8c7875da05fa84ddefbdad`. OA changes remain together for the Task 8 integration commit. Singleflight, concurrent enrichment and Runtime wiring are subsequent tasks, not claimed by this step.

### Task 6 — OA singleflight and cancellation origins

Completed and self-reviewed; only the two Task 5 files were extended. The existing generic SingleflightGroup is reused unchanged. A new leader rechecks completed storage, commits a normal result before followers resume, and keeps ordinary/ cancelled failures out of the LRU. Only a follower with a present current task and zero pending own cancellations translates shared cancellation into the private fixed-message ordinary exception; own, leader and unknown-role cancellation retain CancelledError.

RED checks independently demonstrated duplicate physical requests for normalized-equal positives/404/failure, a missing leader cache recheck, leaked shared cancellation, and incorrect conversion of own/simultaneous cancellation. Event-controlled tests cover retries after cleanup and valid writes surviving later cancellation.

- `WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/academic/test_cached_oa_resolver.py tests/runtime/test_singleflight.py tests/orchestrators/test_url_fetch_singleflight.py`: 39 passed.
- `PYTHONASYNCIODEBUG=1 WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/academic/test_cached_oa_resolver.py -k 'singleflight or follower or leader or cancellation'`: five consecutive runs, each 8 passed and 17 deselected.
- Targeted Ruff check, Ruff format --check and mypy for the two files: passed.

The root also reviewed the production wrapper. No generic concurrency, Fetch, logging, enrichment or Runtime code changed in this task. All test-owned blocked tasks are released and joined; no detached lookup or retry service was introduced.

### Task 7 — concurrent eligible DOI enrichment with owned cleanup

Completed and self-reviewed. Updated enrichment and its existing tests and added `test_oa_enrichment_concurrency.py`. Eligible canonical keys are deduplicated in first-occurrence order, then resolved in owned concurrent tasks. Complete True/False OA records skip; each missing field and mixed complete/incomplete duplicate preserve fill-only semantics. Ordinary failures remain local, output order and unchanged records remain intact, and `_apply_resolution` is unchanged.

RED checks demonstrated both complete-record overqueries, two lookups for canonical-equivalent inputs, failure to reach a three-key concurrency barrier, and missing sibling cleanup on resolver-origin cancellation/unexpected orchestration exit. The completed implementation shields the batch, joins all owned children, consumes the original batch outcome and preserves the initiating cancellation, including repeated-cancellation cleanup. The existing ManualClock timeout test now synchronizes on a controlled sleep event.

- `WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/academic/test_oa_enrichment.py tests/academic/test_oa_enrichment_concurrency.py tests/academic/test_cached_oa_resolver.py tests/academic/test_paper_aggregator_identity.py tests/academic/test_paper_aggregator_merge.py`: 57 passed.
- `PYTHONASYNCIODEBUG=1 WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q -W error tests/academic/test_oa_enrichment_concurrency.py`: five consecutive runs, each 6 passed.
- Ruff check, Ruff format --check and mypy on the three changed files: passed.

No Runtime wiring, generic concurrency change or new semaphore was introduced. The real wrapper cross-enrichment cancellation test preserves the live follower's original shared-DOI record while its other DOI completes; all owned tasks settle before cancellation escapes.

### Task 8 — shared Runtime, pool boundaries and shutdown

Completed and self-reviewed. Runtime now wraps the existing PooledOAResolver once; both paper-producing orchestrators share it, disabled OA stays None, and the only production change is the import and enabled return. Tests unwrap the real cache for pool assertions, retain endpoint/contact rotation using distinct DOIs, and verify repeated hits. Direct paper, mixed LLM and Agent results retain exact ordered JSONL and admission while sharing positive/404 results and skipping complete records.

The first integration RED had 1 failed/41 passed (duplicate 404); the complete pre-wiring RED had 6 failed/43 passed, including six actual cross-workflow calls where two were expected. Final verification:

- `WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/runtime tests/orchestrators/test_paper_search_pipeline.py tests/orchestrators/test_scoped_llm_search.py tests/orchestrators/test_agent_search.py tests/orchestrators/test_agent_search_deadline.py tests/orchestrators/test_url_fetch_singleflight.py tests/daemon/test_daemon_shutdown.py tests/observability/test_provider_event_logging.py`: 502 passed.
- `PYTHONASYNCIODEBUG=1 WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q -W error tests/runtime/test_academic_runtime_assembly.py tests/daemon/test_daemon_shutdown.py --tb=short`: three runs, each 14 passed.
- Targeted Ruff check, Ruff format --check --diff and mypy on all eight Task 8 files: passed.

A genuine deterministic comparison used the worktree's `.venv/bin/python -B` with `PYTHONPATH` set to each source tree's src, asserting the imported runtime path, against the immutable 0474d89 archive and current application. The identical probe uses real Runtime/PooledOAResolver/Unpaywall with MockTransport, one credential, no configured capacity/rate limit, two maximum HTTP attempts and 503 Retry-After=0. It runs three mixed batches followed by three simultaneous calls for one new DOI. Logical counts are underlying PooledOAResolver.resolve invocations; HTTP counts are MockTransport requests.

| Scenario | Baseline logical / HTTP | Candidate logical / HTTP |
|---|---:|---:|
| Positive | 3 / 3 | 1 / 1 |
| Definitive 404 | 3 / 3 | 1 / 1 |
| Four OA fields complete | 3 / 3 | 0 / 0 |
| Persistent 503 | 3 / 6 | 3 / 6 |
| Concurrent equal DOI | 3 / 3 | 1 / 1 |
| Total | 15 / 18 | 6 / 9 |

Mixed-batch HTTP overlap rises from 1 to 3; equal-key overlap falls from 3 to 1. Separate real-pool tests preserve configured capacity=1, allow four distinct keys when only a daily rate quota is configured with no capacity limit, and prove completed hits consume no new selection/rate/HTTP work. A new Runtime refreshes results. The approved replacement for issue #51's original TTL criterion is explicit: no TTL; entries remain until LRU eviction or Runtime reconstruction.

The daemon shutdown test snapshots at Runtime.aclose entry and asserts outside the callback that two active lookup children have settled, leases and inflight entries are zero, and the client has not closed early; final client/socket cleanup also passes. No daemon lifecycle changes were required.

The coherent OA change is committed as `179fe54997322d573551d9f66d5d01142d9e7202` (`perf: cache and parallelize OA enrichment`). Reproducible safe evidence is retained under `.performance-distribution-hLWve2/`: `oa_request_counts.py`, `oa-before-counts.json` and `oa-after-counts.json`. The saved probe was rerun against both trees and each output byte-compared successfully to its saved JSON; all three files are ignored and the baseline snapshot is unchanged. From the candidate root, run `WEB_SEARCH_RUN_INTEGRATION=0 PYTHONPATH="$PWD/src:$PWD" .venv/bin/python -B .performance-distribution-hLWve2/oa_request_counts.py`; from `.performance-distribution-hLWve2/base`, use the same environment with `../../.venv/bin/python -B ../oa_request_counts.py`.

### Task 9 — Bright Data example migration and isolated live-proof preparation

Completed and self-reviewed. The example credential's api_url is now `https://ub.api.brightdata.com`; README explains changing only the selected credential origin and restarting its foreground daemon while retaining key, zones, limits and custom origins. No production adapter or installed user configuration changed. Native tests cover new/old/custom-port/trailing-slash origins, unchanged POST/header/body contracts and separate Search JSON/header versus Fetch text behavior; at the new origin Search performs one standard decode and Fetch zero.

Added opt-in private Runtime/daemon Search and Fetch probes and deterministic evidence validators. Actual HTTP request shape, upstream response, real adapter result, final CLI result and stored digest are separate checks. Fetch explicitly records controlled Judge/Safety. Missing HTTP, wrong stage/origin/status, unusable native data, cache-only results, inconsistent digests and downstream rejection cannot produce a live-success claim; MockTransport proof is explicitly distinguished.

- RED: 216 passed, 2 intended failures (old example origin and missing HTTP proof).
- `WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/providers/web/test_brightdata.py tests/docs/test_documented_config.py tests/unit/test_brightdata_live_evidence.py tests/integration/test_live_brightdata.py`: 249 passed, 2 skipped.
- Ruff check, Ruff format --check --diff and mypy on the four changed Python files: passed.

The dedicated edit tool rejected pre-existing secret-looking placeholder text in the two public documentation/configuration files with INVALID_ARGUMENT, not an access/approval denial. A narrow LocalHost replacement used the read SHA-256 and unique occurrence guards, changed only the public origin or inserted migration paragraph, and printed only hashes. The final diff confirms the one-line TOML change and documentation addition.

A separate read-only preflight confirmed nonblank DeepSeek/Bright Data environment references and configured nonplaceholder Bright Data zones; single-stage copied configurations resolve with the new origin. No credential, zone or installed-origin value was printed and no network request was made. Actual separate new-origin Search and Fetch outcomes remain Task 14.

### Task 10 — exact release refs and independent workflow guards

Completed and self-reviewed. `verify_tag_commit` validates supported syntax before Git subprocess argument arrays, resolves the explicit peeled tag, compares HEAD and returns the verified commit. The positional CLI retains static AST/TOML package-version checks. Fixed workflow code validates the push/manual event and source ref before checkout, checks out the complete tag ref, then independently checks tag/HEAD before running checked-out project code, including historical tags with older verification scripts.

The first RED demonstrated that an ambiguous same-named branch could otherwise pass: 1 failed, 20 passed. Workflow RED cases independently exposed absent event, exact-ref and post-checkout checks. Temporary Git cases cover lightweight/annotated tags, missing tag, wrong HEAD and same-named branch; supported stable/rc/pre mapping remains unchanged.

- `WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/scripts/test_verify_release_version.py tests/docs/test_open_source_contract.py`: 46 passed.
- `actionlint .github/workflows/release.yml`: passed, no report.
- Ruff format --check --diff, Ruff check and mypy for the three changed Python files: passed.

Existing action pins, scoped permissions, release concurrency and release behavior remain unchanged at this step. The manual source guard enforces refs/heads/main; actual branch protection remains an external repository prerequisite. No tag or workflow run was created. The Bright Data checkpoint is committed as `f190e69761c848e1ad539c68df6ff14e677b531d`.

A real local `uv build --out-dir .performance-distribution-hLWve2/distribution-preflight` also succeeded for verifier preflight. uv 0.12.1 creates a regular .gitignore alongside the expected wheel/sdist. The wheel metadata is `agent_search_gateway-7.1.0.dist-info/METADATA`; the sdist's authoritative metadata is `agent_search_gateway-7.1.0/PKG-INFO`, with another legitimate nested egg-info/PKG-INFO. Both authoritative files declare agent-search-gateway 7.1.0. Tasks 11–12 will target exact metadata paths and handle the builder marker before strict distribution-directory verification.

### Task 11 — standalone immutable PyPI distribution verification

Completed, self-reviewed and corrected after root review. Added the stdlib-only verifier and its deterministic tests. It validates the exact pure-Python wheel/sdist names, regular-file/directory safety, unique authoritative archive metadata, static name/version and SHA-256. Invalid expected manifests, traversal and parent symlinks fail closed. Only the fixed normal-TLS HTTPS endpoint and exact nonredirected JSON 404 Not Found contract represent absence; malformed/truncated/ambiguous/error responses remain failures. JSON size/schema/duplicates/constants, filenames and lowercase digests are validated.

Pure decisions cover compatible empty/partial/complete sets, incompatible remote bytes, changing index state, fresh-directory staging of missing files only, full-source identity rechecks, changed copy bytes, partial-upload retries and final complete verification. No metadata-provided URL is fetched. The CLI emits one safe JSON object with version, manifest, missing_files and explicit has_missing boolean; it has no upload operation.

The initial SHA-only implementation failed 34 invalid-artifact scenarios. Self-review added eight RED-to-GREEN cases for invalid manifests, path/symlink handling and truncated 404. Root review then found a metadata/hash substitution window; two deterministic wheel/sdist replacement regressions reproduced it. Archive metadata and SHA now use the same in-memory byte snapshot, and later staging rejects a replacement. Snapshot memory is proportional to the compressed archive size and affects only the release verifier.

- `WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/scripts/test_verify_pypi_distributions.py tests/scripts/test_verify_release_version.py`: 166 passed (147 new verifier cases, 19 version cases).
- `uv run --extra mcp mypy scripts/verify_pypi_distributions.py tests/scripts/test_verify_pypi_distributions.py`: passed.
- Ruff check --output-format concise and Ruff format --check on the two files: passed.

Fixed-source execution uses `python3 -I -c "$PYPI_VERIFIER_SOURCE"`. All modes take --tag and --directory. preflight optionally takes both --expected-version and --manifest to preserve original build identity while allowing compatible absent/partial PyPI state; stage and verify require both, and stage additionally requires --destination. Only final verify requires remote completeness. Strict inspection rejects the uv-generated .gitignore, which Task 12 handles separately before verification. All tests were offline; workflow upload/failure propagation remains Task 12.

### Task 12 — isolated Trusted Publishing and immutable partial retries

Completed and self-reviewed. The release workflow contains the exact standalone verifier as fixed trusted multiline code, with an exact source/newline parity test. The read-only build retains locked quality gates, creates fresh dist, removes only the regular non-symlink uv marker, establishes version/tag commit/original filename-SHA identity and uploads the same two distributions. Provenance is preserved. GitHub publication rechecks the original identity and current compatible PyPI state before its existing create/update path.

The separate pypi-publish job depends on build and provenance, uses environment pypi and only id-token:write, downloads the same artifact and runs fixed isolated stdlib verification. It has no checkout/project build/install/import or downloaded verifier. It rechecks/stages missing files, invokes the full-SHA official publisher only when has_missing is explicitly true, and then requires complete remote identity whether upload ran or was unnecessary. Upload and verification failures remain job failures, with no skip-existing workaround.

RED: 7 failed/172 passed for the initial workflow requirements, plus the separately failing documentation requirement before its edit. Final commands:

- `WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/docs/test_open_source_contract.py tests/scripts/test_verify_pypi_distributions.py tests/scripts/test_verify_release_version.py`: 199 passed.
- `actionlint .github/workflows/release.yml`: passed.
- Ruff check, Ruff format --check and mypy on both changed test files and the standalone verifier: passed.

RELEASING.md and repository-settings.md now document the exact Trusted Publisher tuple, precreated/protected pypi environment, protected main/tag/workflow governance, reviewed-action allowlist, Pending Publisher and first-release verification prerequisites. They cover either partial destination state, original compatible artifacts and the one-day retention window, fail-closed manual rebuilds, and new-version recovery if original compatible bytes are unavailable. A missing referenced GitHub environment may be automatically created without protection, so its absence is not represented as an enforcement guarantee.

The delegated exact-commit source review covered action.yml, generated Docker action, Dockerfile, image build/smoke workflows, OIDC exchange, Twine upload, attestations, hash/package-name utilities and runtime requirements (including Twine upload source) at `7245906fb61fa33a13554f9d5fb856fe61758086` (v1.14.3). The action's image is commit-tagged GHCR rather than digest-pinned; this was a source review, not a production container/OIDC run. LocalHost lacks jq; workflow JSON extraction was checked by static contracts/actionlint, not locally executed jq. CI verify, Pages and the standalone verifier remain unchanged by Task 12. No production publication or account/protection change was performed.

### Task 13 — installation matrix and executable no-overwrite configuration

Completed and self-reviewed; root reviewed the actual README snippet. README and the maintained site cover conditional verified PyPI availability, exact/base/MCP requirements, official tagged Git, local checkout and downloaded wheel/sdist routes, source-aware version changes, constraint-preserving upgrades and uninstall. CLI aliases, optional MCP dependency behavior, locked developer/CI setup and doctor/start/status order are retained. Existing configuration/results survive changes, and daemon restart/eviction freshness with no OA TTL is explicit. Maintainer docs link to the shared instructions and preserve Task 12 prerequisites.

One actual README Python 3.11+ code block is extracted and executed by `tests/docs/test_installation_template.py::_template_script()`. It preserves an existing path including a dangling symlink before CLI/network work, validates the exact CLI stable/rc/alpha version and official refs/tags mapping, verifies tagged project name/version, checks complete downloads and TOML/provider/retry structure, closes a same-directory owned temporary file, and installs with os.link without replacing another creator's path. Finally cleanup removes only its own temporary file. Unsupported versions, invalid/incomplete downloads, write/link failures and interruption leave no partial config. The official v7.1.0 template is distinguished from the unreleased candidate with the same version; Bright Data manual origin migration remains documented.

- Initial `WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/docs/test_installation_contract.py tests/docs/test_installation_template.py tests/docs/test_documented_config.py`: 35 intended failures, 88 passed.
- Additional malformed-project-metadata and invalid-retry-shape tests produced two focused RED failures before correction.
- `WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/docs/test_installation_contract.py tests/docs/test_installation_template.py tests/docs/test_documented_config.py tests/docs/test_open_source_contract.py`: 157 passed.
- Ruff format --check, Ruff check and mypy on the three changed Python test files: passed.
- `uv run --group docs --extra mcp python scripts/build_docs.py`: passed; site/index.html and site/api/agent_search_gateway.html verified present.

The coherent Tasks 10–12 release change is committed as `f2216e9ac86a414ee698907a691fb756a987da46`. Task 13 validates executable documentation offline; actual isolated installs, official tag/template byte comparisons and real provider requests remain Task 14. No PyPI availability or first publication is inferred from these tests.

### Task 14 — isolated installation and separate actual provider operations

Completed and self-reviewed, with the first Bright Data Search failure preserved separately from its successful bounded diagnostic recheck. Added isolated installation support and opt-in tests; extended only safe Bright Data evidence classification after the observed failure. All operations used owned temporary HOME/tool/bin/cache/runtime state and absolute isolated executables. Existing installations, configuration and daemons were not changed.

- Final offline harness command `WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q tests/docs/test_installation_template.py tests/unit/test_brightdata_live_evidence.py tests/unit/test_deepseek_live_evidence.py tests/integration/test_installation_smoke.py tests/integration/test_live_brightdata.py`: 274 passed, 7 skipped (initial checkpoint before added diagnostics: 269/7).
- `uv build --quiet`: passed.
- `ASG_RUN_INSTALLATION_SMOKE=1 uv run --extra mcp pytest -q -s tests/integration/test_installation_smoke.py --tb=short`: 5 passed, 85.02 seconds.
- Targeted Ruff check, Ruff format --check and mypy on both installation files and the two amended Bright Data evidence files: passed.
- Safe header-classification regression: five intended missing-field RED failures, then `tests/unit/test_brightdata_live_evidence.py tests/integration/test_live_brightdata.py` offline: 37 passed, 2 skipped.

Linux x86_64 / Python 3.12.3 / uv 0.12.1 actual tool installs passed candidate base and MCP wheel smoke, entry-point/alias and start/doctor/status help checks; base had no MCP SDK and the extra installed MCP 2.3.0. MCP sdist, checkout . and reinstall .[mcp] also passed. Official v7.0.0/v7.1.0 remote tag identities and installed PEP610 direct_url commits were verified as `000e144c5dbc42eb74841758aede99bec900de72` and `0474d8907898eac3ae765a790ee1cac22478927e`. Upgrade retained the 7.0.0 Git constraint; a complete new requirement selected 7.1.0[mcp]. Config/result sentinels remained byte-identical, and uninstall removed all three commands and the owned tool directory.

The actual README snippet fetched the official v7.1.0 template and matched the verified tag archive: 18809 bytes, SHA-256 `0a857ff841f3146c02e0d8273c1e02cd3cf20acc0f032173cdef52aa5cfb2df0`. Candidate artifacts at this checkpoint were wheel SHA-256 `858e99219571b09604be6f21102f22e5abd9c9d11416ca8d31740f652d894dde` and sdist SHA-256 `18abff79e442035502ae6d253556f8a81e2bfd1c88740b8b8a0de5856a8d948b`; these identify this local build, not an official published 7.1.0 package.

Each node below ran separately with `WEB_SEARCH_RUN_INTEGRATION=1 uv run --extra mcp pytest -q -s <node> --tb=no`, fresh private state and exactly one real POST/response per execution. All responses were HTTP 200; every execution verified owned cleanup and temporary-directory removal. Fetch cases had no prior URL cache and explicitly controlled Judge/Safety.

| Node / operation | Actual public endpoint | Actual native and gateway outcome |
|---|---|---|
| test_live_deepseek.py::test_live_deepseek_search | https://api.deepseek.com/v1/tools/search | Passed: 10 received/admitted/accepted |
| test_live_deepseek.py::test_live_deepseek_fetch | https://api.deepseek.com/v1/tools/fetch | Passed: one ready result, 1300 UTF-8 bytes, SHA-256 6e56168407ed6f4398226647bfa85a2803180f5be52c928ffc1f4424e8437b31 |
| test_live_brightdata.py::test_live_brightdata_search — first run | https://ub.api.brightdata.com/request | Failed: native/gateway header_failure, zero accepted; original raw response was cleaned and its specific error cannot be reconstructed |
| Same Bright Data Search — one diagnostic recheck | https://ub.api.brightdata.com/request | Passed with the unchanged query/member/protocol: 9 received/adapter/gateway accepted; native success and gateway verified |
| test_live_brightdata.py::test_live_brightdata_fetch | https://ub.api.brightdata.com/request | Passed: one adapter/gateway candidate, 172 UTF-8 bytes, SHA-256 da93e777fe29814727ecf2baad106f40cc9a16b134b4fbb2ee8f76dfb4146773 |

These are five actual vendor executions: four passing and the retained initial Search failure. Bright Data Search used the new endpoint twice, once failed and once successful; the cause of the first response remains unknown. The unchanged successful recheck proves native compatibility, not uninterrupted availability. No old-origin fallback, rule relaxation, other-provider fan-out or further live retry occurred. Safe evidence now records only inner-status/malformed/duplicate categories, allowlisted short codes and an error-message-presence boolean; no raw headers/messages/bodies/zones/keys are retained.

Read-only public PyPI project and exact 7.1.0 JSON endpoints still returned 404 during this step. Production OIDC setup, publication and installation from verified production PyPI remain the explicit external gate. The Task 13 documentation checkpoint is `915e9edd0b6f1896a6bf153dc5b8413be4d7c274`.

The independent final read-only review found no further HTTP/OA blocking issue, and identified two acceptance gaps for Task 15: preserve existing GitHub distribution bytes in GitHub-only/partial-PyPI recovery, and reject a no-length template response truncated inside the final numeric setting while remaining valid TOML. Final implementation acceptance awaits these fixes and the required repository gates.

### Task 15 — completed local acceptance and measurements

Completed on 2026-12-14 in the existing design-performance-distribution-20261213 worktree. All 113 design scenarios were checked against the implemented tests and evidence. The inventory includes standard JSON/XML, text and custom protocols, DeepSeek, diagnostic and native error behavior, cache admission/eviction, concurrency/cancellation, immutable distribution recovery, and installation lifecycle. Production release behavior and post-publication installation remain the explicitly deferred external gates; they are not counted as executed local or network tests.

**Final acceptance fixes.** The final review identified two concrete gaps, fixed with regression tests before final acceptance:

- `b26c5b1b73341c94e44cd86712f77e196b5e715f` adds public GitHub release asset identity checks at build preflight, GitHub publication preflight and PyPI staging. The fixed verifier first positively identifies the public repository and then compares existing published wheel/sdist SHA-256 values with the same local byte snapshots used for metadata validation. A different existing sdist is rejected before an upload directory is created; matching partial recovery remains possible. API paths are constructed from validated repository/tag/release identifiers; metadata URLs are not followed. GitHub and PyPI jobs retain their independent permissions and compatible recovery behavior. This check covers public published assets, not private or draft assets, and does not provide an atomic transaction across the two destinations.
- `cd7fc460651d7845835ecb49fb4bfd744ede51b9` makes the actual README configuration downloader require an exact Content-Length or a completed chunked response. A truncated final numeric TOML value that remains syntactically valid is now rejected, with owned temporary files cleaned and existing configuration preserved.

The combined focused suite passed 376 tests; actionlint and the affected Ruff/mypy checks passed. The official-tag upgrade/template/uninstall case was rerun after the README fix: 1 passed in 32.41 seconds. Its first attempt without the temporary configured proxy stopped at git ls-remote with exit 128 before downloading the template; the proxy-enabled rerun passed. The independent final reviewer confirmed both original findings closed without widening the scope.

The first final full-suite run found one outdated credential-pool acceptance expectation: 1 failed, 10028 passed, 43 skipped in 80.47 seconds. The failure was reproduced in isolation (1 failed, 0.34 seconds). `64d6897b86d265fd891277e4d2315cd63fc25142` changes only that test to DOI A, A, B: Crossref still sends through members 1, 2, 1; the second A reuses the OA result without consuming a credential, and B uses OA member 2. The complete web/academic/OA/LLM send order, authorization checks, selected LLM alias and outputs remain asserted, with added DOI/request-path checks. The module passed 15 tests in 0.82 seconds; the changed file passed format, Ruff and mypy checks. A separate read-only review confirmed that this preserves the original credential scheduling proof and explicitly exercises cache behavior.

**Comparable HTTP measurements.** Baseline: `0474d8907898eac3ae765a790ee1cac22478927e`. Measured completed application candidate: `cd7fc460651d7845835ecb49fb4bfd744ede51b9`; the later `64d6897` commit changes only the acceptance test, so application and harness behavior are unchanged. Python 3.12.3 and HTTPX 0.28.1 were unchanged. The benchmark harness remained unchanged since its initial implementation commit, and the original baseline count probe was rerun to `before-recheck-counts.json`: its entire JSON matched `before-counts.json`. The original timing and memory evidence was retained.

All eight fixtures retained exactly the same byte sizes, expected native outputs, request/retry behavior and safe diagnostic transcripts. DEBUG was off (WARNING logging). Timing and tracemalloc measurements ran separately with 10 warmup operations and 5 batches of 200 iterations. Each table value is the median of the batches followed by their population standard deviation; peak bytes describe an entire batch, not a single operation.

| Workload | Fixture bytes | Decodes per attempt, before → after | Time before, µs/op | Time after, µs/op | Peak before, B/batch | Peak after, B/batch |
|---|---:|---|---:|---:|---:|---:|
| tavily_small | 165 | 2 → 1 | 176.06 ± 4.38 | 185.76 ± 4.44 | 236387 ± 1667 | 211708 ± 1801 |
| arxiv_small | 205 | 2 → 1 | 298.96 ± 6.68 | 320.23 ± 7.25 | 282712 ± 2702 | 253134 ± 5166 |
| tavily_large | 7703 | 2 → 1 | 381.20 ± 4.54 | 375.95 ± 4.89 | 243080 ± 504 | 227426 ± 273 |
| arxiv_large | 7849 | 2 → 1 | 1226.06 ± 70.36 | 1209.51 ± 17.39 | 476891 ± 1831 | 457517 ± 1348 |
| deepseek_fetch | 79887 | 2 → 1 | 423.10 ± 4.52 | 321.02 ± 4.45 | 390150 ± 630 | 377190 ± 134 |
| keenable_inspector | 66 | 3 → 1 | 179.25 ± 2.98 | 196.42 ± 7.83 | 235137 ± 516 | 209474 ± 656 |
| malformed_json | 11 | 2 → 1 | 185.00 ± 2.34 | 211.17 ± 6.01 | 245055 ± 368 | 303907 ± 591 |
| retry_429 | 14 + 165 | 1,2 → 1,1 | 376.13 ± 2.79 | 437.19 ± 11.11 | 294162 ± 350 | 268509 ± 436 |

The hard decode-count gate passed: every demanded standard body, including failed decoding, is decoded once per physical attempt; the retry fixture is 1,1 rather than 1,2. Inventory tests continue to cover zero decoding on undemanded/text/custom-codec paths and the unchanged provider-specific exception/diagnostic contracts. Nested JSON/model-content/custom codecs and bounded diagnostic previews remain separate operations as designed.

Timing is an observation rather than a universal speedup claim. Three medians decreased and five increased. The large DeepSeek Fetch fixture decreased by 24.1%; the increased medians ranged from 5.5% to 16.2%. Seven peak-memory medians decreased; malformed JSON increased from 245055 to 303907 bytes (+58852 bytes, 24.0%). No unmeasured end-to-end or network latency benefit is inferred from these synthetic results.

The actual commands were:

~~~bash
uv run --extra mcp python scripts/benchmark_response_decoding.py --source-tree . --measure counts --output .performance-distribution-hLWve2/after-counts.json
uv run --extra mcp python scripts/benchmark_response_decoding.py --source-tree . --measure timing --batches 5 --iterations 200 --output .performance-distribution-hLWve2/after-timing.json
uv run --extra mcp python scripts/benchmark_response_decoding.py --source-tree . --measure memory --batches 5 --iterations 200 --output .performance-distribution-hLWve2/after-memory.json
~~~

All returned exit 0. The before/after JSON files contain the complete batch values.

**OA request evidence.** Task 8's actual baseline/candidate probe was retained and checked. It uses the actual Runtime, pooled resolver and Unpaywall adapter with deterministic MockTransport responses, one configured credential, no rate limit, no capacity limit and HTTP max_attempts=2 (503 Retry-After=0). Three repeated mixed batches and three concurrent equal-DOI calls give:

| Case | Baseline logical resolver calls / HTTP sends | Completed logical resolver calls / HTTP sends |
|---|---:|---:|
| Positive resolution | 3 / 3 | 1 / 1 |
| Negative 404 resolution | 3 / 3 | 1 / 1 |
| Four OA fields already complete | 3 / 3 | 0 / 0 |
| Persistent retryable 503 | 3 / 6 | 3 / 6 |
| Three concurrent calls for one new DOI | 3 / 3 | 1 / 1 |
| Total | 15 / 18 | 6 / 9 |

Distinct-key HTTP overlap rose from 1 to 3; equal-key overlap fell from 3 to 1. Complete-field eligibility avoided all three resolver calls. Failure results remain uncached and are retried on later calls. The cache is the approved bounded 10000-entry daemon-lifetime LRU, with no TTL; cached positive and negative results remain until eviction or Runtime restart. Existing per-credential capacity/rate and shutdown behavior are covered separately by the runtime tests.

**Final repository gates.** The implementation tree through `64d6897b86d265fd891277e4d2315cd63fc25142` passed the following. The only change after the original all-repository format/lint/type run was the acceptance test above, which separately passed all three checks.

| Command / check | Observed result |
|---|---|
| `uv sync --locked --all-groups --extra mcp` | Exit 0; resolved 50 packages and checked 47. |
| `uv audit --locked --preview-features audit-command` | Exit 0; 49 packages, no known vulnerabilities or adverse project statuses. |
| `uv run --extra mcp ruff format --check src tests scripts` | Exit 0; 334 files already formatted. |
| `uv run --extra mcp ruff check .` | Exit 0. |
| `uv run --extra mcp mypy src tests scripts` | Exit 0; no issues in 330 source files. |
| `WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v` | Exit 0; 10029 passed, 43 skipped in 78.24 seconds. |
| `uv run --group docs --extra mcp python scripts/build_docs.py` | Exit 0; required `site/index.html` and `site/api/agent_search_gateway.html` exist, and the existing homepage placeholder check found no unresolved PROJECT_VERSION token. |
| `uv build` | Exit 0; generated `dist/agent_search_gateway-7.1.0-py3-none-any.whl` and `dist/agent_search_gateway-7.1.0.tar.gz`. |
| `actionlint .github/workflows/release.yml` | Exit 0. |
| `uv run --extra mcp python scripts/check_sensitive_urls.py --base 0474d8907898eac3ae765a790ee1cac22478927e --head HEAD` | At implementation HEAD `64d6897`, 12 commit snapshots scanned; no non-example credential-bearing HTTP URLs found. |

Local checks ran on Linux x86_64 with Python 3.12.3. The final acceptance-record commit is followed by another sensitive-URL scan and a clean-worktree check at handoff; its exact HEAD and observed result are reported to the user. Remote Linux Python 3.11/3.12/3.13/3.14 and macOS Python 3.12 CI jobs have not been run by this local task.

Task 14's five actual isolated installation cases remain valid: base and MCP wheel, MCP sdist, checkout reinstall, and official Git-tag upgrade/template/uninstall. Packaging policy, version and entry points did not change after those cases. The actual README template flow was additionally rerun as recorded above. The final locally built files remain version 7.1.0 candidate bytes; they are not represented as the existing official v7.1.0 release files.

**Live evidence and deferred production gates.** Reuse Task 14's five separately recorded real vendor executions: DeepSeek Search, DeepSeek Fetch, Bright Data Search's initial failure, its one diagnostic recheck, and Bright Data Fetch. DeepSeek and both successful Bright Data endpoints passed native checks. The first Bright Data Search returned HTTP 200 but failed the native header contract; its cause remains unknown. The same request/protocol/new origin succeeded on the one recheck without relaxed rules. This initial failure remains visible in the evidence. Controlled downstream Judge/Safety fixtures are not represented as real LLM executions.

The read-only PyPI project/version checks returned 404. Trusted Publisher/environment setup, production OIDC exchange/publication, exact published PyPI base/MCP installations and the remote CI platform matrix still require later authorized execution and evidence. No tag, PR, remote message, production publication or account/protection change was performed. Public GitHub release compatibility checks do not claim private/draft visibility or cross-destination atomicity.

**Scope and delivery.** The work stayed in the authorized worktree. Original architecture/error-handling/testing specs are unchanged; no dependency-policy or version bump was introduced. The HTTP switch is coherent, with OA, Bright Data, release and documentation changes in separate logical commits. The implementation commits are:

| Commit | Scope |
|---|---|
| `00c91618ed86afcfdab351fcc834cb0210db930b` | Shared per-attempt HTTP decoding and benchmark harness. |
| `73a533198a78922c9a8c7875da05fa84ddefbdad` | Decode faults, native protocols and observability regression tests. |
| `179fe54997322d573551d9f66d5d01142d9e7202` | Bounded OA caching, coalescing and concurrent enrichment. |
| `f190e69761c848e1ad539c68df6ff14e677b531d` | Bright Data origin migration and compatibility evidence. |
| `f2216e9ac86a414ee698907a691fb756a987da46` | Immutable distribution checks and trusted PyPI publishing workflow. |
| `915e9edd0b6f1896a6bf153dc5b8413be4d7c274` | Installation and version-matched configuration documentation/tests. |
| `8a28e648df39df4912fba91142bf930de85f1f6b` | Isolated installations and native provider smoke evidence. |
| `b26c5b1b73341c94e44cd86712f77e196b5e715f` | Preserve public GitHub distribution identities during partial recovery. |
| `cd7fc460651d7845835ecb49fb4bfd744ede51b9` | Reject incomplete configuration transfers. |
| `64d6897b86d265fd891277e4d2315cd63fc25142` | Verify OA cache hits preserve credential rotation. |

Generated site, dist, virtual environment and the task-owned performance evidence directory are ignored; no credentials, cache snapshots or raw live responses entered these commits. Safe before/after JSON, baseline snapshot and `task14-operational-summary.json` remain under `.performance-distribution-hLWve2/` in this worktree. This plan contains the committed acceptance record. Local implementation is complete; the authorized local task ends after the final commit, scan and clean-worktree verification.













