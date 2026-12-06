# Direct URL Fetch Implementation Plan

**Goal:** 让现有 CLI、MCP 和 daemon socket 可以直接抓取合法 HTTP(S) URL，并在随后 Search 发现同一 URL 时补入首个有效摘要，共用同一份正文和处理状态。

**Architecture:** [docs/designs/architectures/20261206-direct-url-fetch.md](../architectures/20261206-direct-url-fetch.md)

**Error handling:** [docs/designs/error-handlings/20261206-direct-url-fetch.md](../error-handlings/20261206-direct-url-fetch.md)

**Testing:** [docs/designs/testings/20261206-direct-url-fetch.md](../testings/20261206-direct-url-fetch.md)

---

在 `design-direct-url-fetch-20261206` 工作树实施，以 v4.1.0（`61a52ab`）和设计提交 `7319cc8` 为基线。采用已确认的统一入口。首次 Fetch 不需要 Search、摘要或 opt-in。协议兼容，旧客户端依赖的“未收录即拒绝”行为有意改变。

## 实施边界与命令

| 文件 | 责任 |
|---|---|
| `src/agent_search_gateway/url_store.py` | 直接初始化、允许空摘要、首个有效 Search 摘要补全。 |
| `src/agent_search_gateway/orchestrators/fetch.py` | 锁内取得记录并交回原六状态循环。 |
| `src/agent_search_gateway/mcp/server.py` | 在工具发现结果中说明直接 Fetch。 |
| `README.md`、`docs/public-interface.md`、`docs/site/index.html`、`CHANGELOG.md`、`pyproject.toml` | 同步使用说明、发布说明及包描述。 |

代码定位以设计提交为准。[Issue #10](https://github.com/Dingxingdi/agent-search-gateway/issues/10) 原提案提及 opt-in，实施依据为已批准的架构设计 §1、§3。测试文件、夹具及已有回归按任务列出；只在缺少相应证据处新增用例。CLI、协议、Search/Paper 写入方、结果 writer、调度和阶段执行器均可复用现有实现。既有错误码与映射分别位于 `src/agent_search_gateway/errors.py`、`src/agent_search_gateway/mcp/adapter.py`。

实施前在工作树运行：

```bash
uv sync --locked --group dev --extra mcp
export WEB_SEARCH_RUN_INTEGRATION=0
uv run --extra mcp pytest -q
```

记录基线。下文的“全量离线命令”指上面最后一行且保持同一环境设置。每个新增业务行为先写一个可观察的失败断言，运行对应 node ID 或 `-k`，看到预期差异再实现；未改行为以既有绿色回归为证。Task 3 改变公共契约，相关旧断言与新入口在同一任务迁移。只在测试的上游边界使用合成响应，核心流程使用实际对象，所有测试和冒烟仅操作本任务自己的 daemon。计划内的命令和预期均供实施阶段使用。

### Task 1: 让 URLStore 在 Fetch 首次访问时创建五字段记录

**修改** `src/agent_search_gateway/url_store.py`（`URLStore`、`_validate`）；**测试** `tests/unit/test_url_store.py`。使用已有 `URLRecord` 默认值、`_commit` 和 `serialization`。

- [ ] **1. 写失败用例** `test_get_or_create_initializes_direct_record_once`。从空 Store 开始，归一化 URL，持有该 URL 的锁，调用两次新的同步接口。断言首次返回与 `URLRecord(url)` 相等，五字段依序为 url、两个空正文字段、空摘要和 `NEED_FETCH`，第二次返回同一对象。沿用已有 frozen/字段形状与状态值单测。
- [ ] **2. 验证 RED**，运行 `uv run --extra mcp pytest -q tests/unit/test_url_store.py::test_get_or_create_initializes_direct_record_once`。基线没有 `get_or_create`；添加方法后若沿用原校验，首次提交仍会报 non-empty abstract。失败必须指向这个契约。
- [ ] **3. 最小实现**，仅增加 `get_or_create(self, url: NormalizedURL) -> URLRecord`。按 key 读取，命中直接返回当前对象，未命中返回 `self._commit(URLRecord(url=url))`。已有锁由 Fetch 调用方持有；不在同步 Store 方法内再取锁。将 `_validate` 的摘要检查放宽至接受规范空串，保留对仅含空白的非空字符串的拒绝，以及原有所有 body/status 校验。stage 方法继续使用 `_require_stage`。
- [ ] **4. 验证 GREEN**，重跑单项，再执行 `uv run --extra mcp pytest -q tests/unit/test_url_store.py`。增加已有非空摘要/空摘要 × 六状态的命中断言；应返回原快照，不清空字段，不产生重复提交。空摘要的 `NEED_JUDGE` 不能由当前公开 Search 写入：仅此组合复用现有私有 `_commit` 测试惯例构造合法快照，不为测试开放新 API。
- [ ] **5. 复核**，保留 `test_stage_operations_require_admission` 的无记录 KeyError、非法正文组合的拒绝和 commit 日志边界。重跑本文件与下文全量离线命令。

### Task 2: Search 在现有记录上补入首个有效摘要

**修改** `src/agent_search_gateway/url_store.py`（`admit`）；**测试** `tests/unit/test_url_store.py`（`_store_at`、metadata/candidate/terminal 用例）。

- [ ] **1. 写失败用例** `test_admit_backfills_only_abstract_on_direct_record`。先直接建记录，经公开 stage 方法推进至 READY，保存快照。随后 `admit(url, " A ")` 应等于 `replace(before, abstract="A")`；再写 B 应返回同一对象。原快照仍为空摘要。
- [ ] **2. 验证 RED**，运行 `uv run --extra mcp pytest -q tests/unit/test_url_store.py::test_admit_backfills_only_abstract_on_direct_record`。当前 `admit` 命中就返回，实际摘要仍为空串。
- [ ] **3. 最小实现**，先 `strip` 并拒绝空输入，再读取当前记录。缺失时沿用原 Search 创建分支；已有非空摘要时返回已有对象；已有空摘要时 `_commit(replace(existing, abstract=normalized_abstract))`。保持该方法同步。自然候选入口的终态快路和锁内分支已经调用 `admit`，正文修改继续使用它返回的最新快照。
- [ ] **4. 验证 GREEN**，重跑单项和 `uv run --extra mcp pytest -q tests/unit/test_url_store.py`。以六状态参数化补全/首写保留，核对 raw/content/status。对空记录、空摘要及已有摘要的记录（含终态），分别把空串、空白传给 `admit` 和 `admit_candidate`，断言 ValueError 且无写入。保持终态在锁已被持有时仍能完成 metadata 更新的回归。
- [ ] **5. 复核候选对**，复用现有参数表覆盖 raw-only、content-present、全空白。仅 NEED_FETCH 且有自然正文时将本次整对写入 NEED_JUDGE；其余状态只可补摘要。检查旧候选清除/整对替换和对象不可变测试，再跑 Store 文件与全量离线命令。

### Task 3: 在原 per-URL 锁内接通直接 Fetch，并迁移旧拒绝断言

**修改** `src/agent_search_gateway/orchestrators/fetch.py:63-90`（`_serialized_url_fetch` 及失去用途的 import）；**测试** `tests/orchestrators/test_url_fetch_admission.py`、`tests/orchestrators/test_url_fetch_flow.py` 和下表列出的既有用例。迁移与接入放在同一变更中，使全量套件可以一起转绿。

- [ ] **1. 写失败用例** `test_first_direct_fetch_returns_validated_body`。用 flow 文件的 `_build`、`FakeURLFetchProvider`、合成 LLM responses，使用空 Store、无 Search provider。将满足 cheap check 的两种候选（仅 raw、已有 content）分别送进真实 scheduler。断言 Provider 收到归一化 URL；Judge 取 content 或 raw；仅 raw 跑 Clean；Safety 读取最终正文；返回正确文本，Store 为 READY、abstract 为空。使用另一种等价拼写再 Fetch，断言上述计数不变。补首请求含 focus 的用例，断言 Safety 后才 Focus、仅正文入库。
- [ ] **2. 验证 RED**，运行 `uv run --extra mcp pytest -q tests/orchestrators/test_url_fetch_flow.py -k first_direct_fetch`。预期失败为 `URL_NOT_ADMITTED`，所有上游计数为零。在改动 Fetch 前，按下表迁移旧 gate 断言，对新增的直接成功/正常业务错误逐项观察同一基线差异。
- [ ] **3. 最小实现**，在现有 `async with self._store.serialization(normalized_url)` 内，把 `get`、缺失时的 log/raise 整段换成 `snapshot = self._store.get_or_create(normalized_url)`，交给原 `_prepare_content(snapshot)`。移除 `InputFailure` 的未用 import；保留其他状态日志。保持归一化、focus strip、Singleflight key 和锁的先后次序。使用已有 stages、scheduler、错误编码及 wire response。
- [ ] **4. 验证 GREEN**，运行 `uv run --extra mcp pytest -q tests/orchestrators/test_url_fetch_admission.py tests/orchestrators/test_url_fetch_flow.py tests/acceptance tests/mcp`，然后全量离线测试。重点确认合法未知 URL 在无 Fetch provider 时留下空正文和 NEED_FETCH，错误为 `NO_URL_FETCH_PROVIDERS`；传到 `normalize_url` 的非法 URL 应在建记录前抛出 `INVALID_URL`。用空串、空白、非 HTTP(S)、缺 host、非法 port 检查原入口的校验及零上游调用。
- [ ] **5. 复核**，按下面清单逐项回看原用例证明的属性，再运行相同命令。搜索 `url_not_admitted|URL_NOT_ADMITTED|not admitted by search`，保留 错误码枚举及模拟旧 daemon 的安全映射。不要从 tests 或历史文档机械删除这些字样。

| 旧断言所在文件 | 替换为可区分新旧行为的证据 |
|---|---|
| `tests/orchestrators/test_url_fetch_admission.py` | 当前 `_build` 使用空 FetchScheduler。未知合法 URL 断言 NO_URL_FETCH_PROVIDERS 与已创建记录；有 provider 的成功属于 flow 测试。锁内读取、非法输入和已收录的正常路径继续覆盖。 |
| `tests/acceptance/test_gateway_workflows.py` | `test_real_socket_workflows_match_public_contract_without_network` 在 direct Fetch 前检查 PDF 未自动收录，受控提取后验证正文和调用；重启前后使用独立 Runtime 及计数。Google goto 用例在 Fetch 前断言 wrapper 与被过滤的地址均未被收录，保持 target 的去重、缓存和抓取身份。移除用额外 Fetch wrapper 来判断 Search 是否写入的旧探针，保留只向归一化 target 发送请求的计数。`test_new_provider_cannot_fetch_unadmitted_url` 改为对现成 `_NEW_WEB_TARGET` 首次直接请求，沿用已有主 provider 失败、备选成功的 fixture；保留单独的 Search-first 回归。 |
| `tests/acceptance/test_agent_search_workflows.py` | `test_agent_cli_socket_to_fake_cli_and_followup_fetch` 在显式 Fetch 前验证 landing 已收录、PDF 只是输出 metadata；以 mock 提取可读 PDF 正文后验证阶段调用。 |
| `tests/acceptance/test_nimble_context_valyu.py` | `test_selected_keyword_search_then_explicit_fetch` 保留 Search-first 的 NEED_FETCH 断言。在首次 Search 前用 Store 检查缺失，另以空 Store 验证相反顺序及复用。 |
| `tests/acceptance/test_credential_pool_fetch_state.py` | `test_unavailable_text_and_error_envelope_keep_page_content_private` 的执行错误用真实非法 URL 或控制的 provider 失败构造；保留正文 sentinel 不进入错误 envelope、两次请求安全不可用文本及计数。 |
| `tests/mcp/test_stdio.py`、`tests/mcp/test_shared_daemon.py` | 改写“需 Search、重启后拒绝、PDF 拒绝”的预期。真实 runtime 做完整 Fetch；保留既有 schema、transport error、原样文本与错误脱敏。Task 6 规定客户端和重启断言。 |

### Task 4: 用流程测试锁定失败恢复、合并请求及取消语义

**测试** `tests/orchestrators/test_url_fetch_flow.py`、`tests/orchestrators/test_url_fetch_singleflight.py`、`tests/orchestrators/test_url_fetch_admission.py`、`tests/acceptance/test_credential_pool_fetch_state.py`。对照 `tests/scheduler/test_fetch_outcomes.py` 和 `tests/runtime/test_singleflight.py` 中已有独立回归。

- [ ] **1. 扩展现有用例**，对适合的 flow/失败测试参数化 direct 与 Search-first。两者使用相同阶段结果，逐项校验下表的代码、状态、正文快照和下一请求的调用次数。保留直接请求以前共有路径的覆盖。
- [ ] **2. 检查失败原因**。运行 `uv run --extra mcp pytest -q tests/orchestrators/test_url_fetch_flow.py`。Task 3 已记录入口在基线上的 RED，本任务比较两种来源在同一异常下的状态与重试边界；若新参数失败，应先定位第一个不同的快照或调用。
- [ ] **3. 构造可复现的并发顺序**。复用 singleflight 测试的 `_ControlledFetch.entered/release`、`_event_signal`、`_SingleflightClient`。同 normalized URL 和去空白后的同 focus：先等 leader 进入，再等 follower 加入，一次初始化/正文准备/Focus，共享结果或异常；之后独立请求能重试。不同 focus：第二个请求等待同一 URL 锁，正文一次、每个 focus 独立；不同 URL：两个 provider 都进入后再释放，记录互相独立。需要计创建次数时统计现有 `url_state_committed` 的首次提交。用 Event 控制顺序，timeout 只防止挂起。
- [ ] **4. 验证取消与恢复**。先持有 `store.serialization(url)`，等 leader 已启动、尚无记录时取消 leader，确认无写入、释放后能重试；再在 provider/judge/clean/safety/focus 的受控等待点取消，检查最后快照及独立重试。另在同 key 有 follower 时仅取消 follower，确认原 leader 正常完成。复用 stop/lease 和 socket 断连回归，确认 shutdown 释放占用、无自动重放。运行 `uv run --extra mcp pytest -q tests/orchestrators/test_url_fetch_singleflight.py tests/orchestrators/test_url_fetch_admission.py tests/runtime/test_singleflight.py tests/scheduler/test_fetch_outcomes.py tests/acceptance/test_credential_pool_fetch_state.py` 和 flow 文件。
- [ ] **5. 复核并运行全量离线命令**。每个失败记录都有可观察的下一请求；仅在确定新增入口使测试失败时回到 Store/Fetch 入口修复。保留对相同输入的 LLM pool fallback、credential/provider selection、lease 和重试的既有断言。

| 驱动条件 | 本次及后续请求的断言 |
|---|---|
| 无 provider；或受控 404/传输/协议错误且可用 provider 均耗尽 | 前者 NO_URL_FETCH_PROVIDERS，后者 ALL_PROVIDERS_FAILED，均保留 NEED_FETCH；下一独立请求可重试。控制 adapter 返回值决定分类。 |
| fresh 候选 cheap-check/Judge 合法拒绝 | 尝试下一个 Web provider；只提交其接受的同一对 raw/content。正常耗尽且至少一次语义拒绝（可混有执行失败）才成为 UNAVAILABLE。 |
| fresh Judge 执行/校验最终失败，包括较早候选被语义拒绝的情况 | 按现有 typed exception 传播，保留 NEED_FETCH，停止本轮 Web fallback；不可笼统断言所有 fresh Judge 异常都是 LLM_STAGE_FAILED。cached Judge 执行失败则保留原候选和 NEED_JUDGE；合法拒绝清除整对并继续抓取。 |
| Clean 抛错/输出空白；Safety 抛错/结果无效 | LLM_STAGE_FAILED，分别留在 NEED_CLEAN/NEED_SAFETY，独立请求从该阶段继续，上一步通过的阶段计数不增加。 |
| Safety 合法拒绝；缓存 UNAVAILABLE | 既有 UNAVAILABLE_MESSAGE 是成功文本；有无 focus 都不返回 sentinel 正文、不运行 Focus、重复请求无重复上游调用。合法拒绝不触发换模型重判。 |
| READY 上 Focus 失败或成功 | 失败传播 LLM_STAGE_FAILED，不泄露完整正文；成功返回请求级摘要。二者均保留 READY 内容，只重跑所请求的 Focus。 |

### Task 5: 通过 Search 和 JSONL 验证元数据补全及候选竞争

**测试** `tests/orchestrators/test_keyword_search_state.py`、`tests/orchestrators/test_llm_search.py`、`tests/orchestrators/test_agent_search.py`、`tests/orchestrators/test_paper_search_pipeline.py`；复用 `tests/support/agent_search.py`。沿现有 `SearchOrchestrator._record_from_store` 和 `finalize_paper_hits` 验证结果。正文状态和摘要同时由 Store 断言，Web/Paper 的公开字段读取本次 Search 写出的 JSONL。

- [ ] **1. 写双向顺序用例**，从 `test_keyword_search_preserves_terminal_snapshot` 扩展。Fetch 先 READY 或因语义/Safety 拒绝成为 UNAVAILABLE，随后 Keyword 分别给纯 metadata 和不同正文。Search 结果应含此次补入的 A；比较 raw/content/status，重复 Fetch 仍返回原正文或 unavailable，只有 Search provider 计数增加。加入未出现在当前 hits 的 direct URL，确认 JSONL 只包含本轮有效发现。
- [ ] **2. 验证基线与断言**。运行 `uv run --extra mcp pytest -q tests/orchestrators/test_keyword_search_state.py`。Task 2 的 RED 已定位到 Store 的空摘要命中分支；在这里必须以各类 Search 的实际结果文件和同一 Store 的快照同时证明补全。已稳定的 Search-first、空结果、排序去重和 writer 非空校验继续作对照。
- [ ] **3. 补足跨来源和中间状态**。用现有假上游和同一 Store：轮换 Keyword、LLM web、Agent web 的首次发现者产生 A，另一个来源给 B，核对两个输出和 Store 都为 A；从直接 READY 正文不能推导出缺失的 Search 摘要，仍过滤无效 hit。Paper 覆盖非空 abstract 及空 abstract 用 title 入库；后者的 Paper JSONL 保留原始空摘要。检查 landing 的正文状态、PDF metadata 及显式 PDF Fetch 前的 Store 缺失。对 NEED_FETCH（纯执行失败）、NEED_CLEAN、NEED_SAFETY 加入 Search，确认仅补摘要。若 NEED_FETCH 遇到自然候选则进入 NEED_JUDGE，下一次 Fetch 先验证整对，有效时复用，无效才实际抓取。
- [ ] **4. 验证交错提交**。在 `test_keyword_search_state.py` 使用 `_build_keyword`、`_build_fetch`、`_FlowClient` 及已有 Event。暂停正在等候 provider/Judge/Clean/Safety 的 Fetch，先完成 metadata-only Search，再释放 Fetch；后续 stage commit 始终保留 A。对 Search 带自然候选分别安排先获取锁、等待 Fetch READY、等待 Fetch 执行失败、等待 Fetch UNAVAILABLE；验证等待者在持锁后重读，一次只接受一整对正文，终态保持。保留不同 URL 可独立完成及 Search 不触发 Fetch stages 的回归。
- [ ] **5. 复核**，运行 `uv run --extra mcp pytest -q tests/orchestrators/test_keyword_search_state.py tests/orchestrators/test_llm_search.py tests/orchestrators/test_agent_search.py tests/orchestrators/test_paper_search_pipeline.py tests/unit/test_result_writer.py` 与全量离线命令。预期同一 URL 只出现一次，Web 保持原始字段集合/非空摘要，Paper/mixed 保持其各自 schema；对受控 PDF 提取输入保留 Fetch 调用和 Safety 通过的证据。只在测试 harness 连接已有 Store。

### Task 6: 校准 MCP 描述并完成 CLI、双传输与重启验收

**修改** `src/agent_search_gateway/mcp/server.py:44-56` 的 `_TOOLS["url_fetch"]` 描述。**测试** `tests/mcp/test_stdio.py`、`tests/mcp/test_shared_daemon.py`、`tests/acceptance/test_gateway_workflows.py`；必要时在 `tests/support/acceptance.py` 把构造时已有的 Store 暴露在测试 fixture 上。沿用 `tests/mcp/test_adapter.py` 的旧 daemon 错误映射及 `tests/unit/test_errors.py` 的枚举回归。

- [ ] **1. 写失败用例**，在 `test_transport_recovery_and_handshake` 使用的 `list_tools` 校验里断言 `url_fetch` 描述明确支持直接传 HTTP(S) URL、可选 focus。保留 schema 对必填 url、focus 默认 null 和额外属性的精确断言；另用工具调用结果检查 literal TextContent。选取原用例和一条空 Store 的端到端场景先运行。
- [ ] **2. 验证 RED**，运行 `uv run --extra mcp pytest -q tests/mcp/test_stdio.py -k transport_recovery_and_handshake`。基线的工具描述仍要求 “previously admitted by search”；Task 3 打开业务入口并不会改变这个 discovery 结果。
- [ ] **3. 最小实现**，只替换该工具的描述，例如 “Fetch an HTTP(S) URL directly and return its final text, optionally summarized for a focus.” 保留 `_FetchArgs`、工具名、adapter 映射和 socket encoder/decoder。保留格式错误、额外字段、focus 类型、未知工具、daemon down、malformed response 和 payload 脱敏用例。
- [ ] **4. 验证所有入口及重启**，以同一真实 daemon、`web_daemon` 的 `Runtime.build` 与 mock upstream 记录调用。CLI 首次直接 Fetch → STDIO/HTTP 再取，与 MCP 首次 → CLI 再取各用独立目标；对 READY 和安全拒绝分别比对确切文字、stdout/exit code、MCP `isError` 及调用数。保留不可用与执行错误的区别。在 wheel 冒烟已有的 `tests/mcp/wheel_smoke.py::_check_keyword_search` 旁复用真实进程、临时路径和 mock HTTP；为 Fetch 准备独立的受控正文及 LLM 回复，保留原 keyword 测试。通过实际安装的 `asg url-fetch URL [FOCUS]` 及 `agent-search-gateway url-fetch URL [FOCUS]` 对同一测试 daemon 调用；原 NDJSON `{"type":"url_fetch","url":"https://example.com/article","focus":null}` 应返回原响应结构。对正文外形像路径的结果沿用 literal-text 用例。CLI/MCP Fetch → Search → Fetch 时，Search 给出非空摘要，第二次 Fetch 不重复准备正文。
- [ ] **5. 复核重启证据**，在 `tests/mcp/test_shared_daemon.py` 保持客户端存活，停旧 daemon、确认 socket 清理及断线行为，以同一路径创建全新 runtime。重启后不发 Search，确认首次 Fetch 在新 runtime 有一次新的抓取和必要 LLM 调用，之后再取走缓存；比较两个 runtime 的计数或使用两批不同正文。HTTP 并发会话“其中一次调用失败”的用例改用非法 URL，保留另一个会话的屏障与事件计数。运行 `uv run --extra mcp pytest -q tests/mcp tests/cli tests/acceptance` 和全量离线命令，期望全部离线场景通过。

### Task 7: 更新公开契约，运行发布前验证

**文档** `README.md`、`docs/public-interface.md`、`docs/site/index.html`、`CHANGELOG.md`；**发布元数据** `pyproject.toml` 的 `project.description`；**验收依据** `.github/workflows/ci.yml`、`tests/mcp/wheel_smoke.py`。

- [ ] **1. 定位旧文案**。运行下列检查，人工区分“必须先 Search”与仍然正确的“Search 会写入 metadata”或历史发布说明。逐处核查 Fetch 示例、daemon 重启、Paper PDF、工具描述和错误列表。

  ```bash
  rg -ni 'admi(t|ssion)|prior search|previously|url.not.admitted|restart|pdf' README.md docs/public-interface.md docs/site/index.html CHANGELOG.md pyproject.toml src/agent_search_gateway/mcp/server.py
  ```

- [ ] **2. 编写公开说明**。保留 Search → Fetch 示例，补一个单独可用的 `asg url-fetch https://www.iana.org/help/example-domains` 示例，解释服务器重启后重新抓取以及 focus 可选。说明合法未知 URL 会交给配置的 provider、可能消耗 Fetch/LLM 额度并增加内存记录，正常耗尽与执行失败可产生不同结果，UNAVAILABLE 无 TTL。Paper Search 只自动收录 landing URL，指定 PDF 可以尝试提取；能否成功取决于 provider 和正文验证。仅面向可信调用方，目标访问权限取决于部署与 provider；正文 Safety 发生在抓取后，不提供网络层 SSRF 防护。在 changelog 的待发布部分记录旧拒绝行为变化；同步网站源和包描述，保留历史版本记录。
- [ ] **3. 运行 CI 对应的本地验证**。以下命令在该工作树执行。预期项目格式、lint、类型检查与离线测试通过，生成网站、sdist 与 wheel。核对跳过项均由现有集成环境开关控制。

  ```bash
  uv sync --locked --group dev --extra mcp
  WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v
  uv run --extra mcp ruff format --check src tests scripts
  uv run --extra mcp ruff check .
  uv run --extra mcp mypy src tests scripts
  uv sync --locked --group docs --extra mcp
  uv run --group docs --extra mcp python scripts/build_docs.py
  uv build
  ```

  按 `.github/workflows/ci.yml` 的两段 wheel smoke 在新建的临时工具环境安装本次 wheel，分别运行 `tests/mcp/wheel_smoke.py --mode base` 和 `--mode mcp`，传入该环境的 `--bin-dir`。同时核对两个 console scripts 的 alias。CI 矩阵、audit、secret scan 沿用原工作流，记录本地与 CI 各自执行的检查。

- [ ] **4. 做一次独立的真实冒烟**。用 `RuntimePaths.from_home(临时目录)` 安排专用 config、socket 和日志，启动本次工作树的 `ForegroundDaemon`；沿用测试中的 `send_request(paths.socket_file, URLFetchRequest(url, None))` 通过真实 socket 调用，不注入 mock 客户端。仅将已配置的一个 Fetch provider 和可用的 Fetch LLM invocation 写入临时配置，凭证仍通过原环境变量引用。使用上面的 IANA 公共页面，从空 Store 直接 Fetch。核对首次成功返回可辨识正文；若成功，第二次普通 Fetch 返回相同正文，且此次 provider/Judge/Clean/Safety 的新增调用数为零。只记录结果、必要阶段和计数，不输出凭据。Search 若需要另行验证补全，可使用受限的 `--provider`；Fetch 一律用隔离配置选 provider。结束时关闭自己的 daemon。真实网络、认证或额度阻塞时记录实际错误与未验证部分；离线 mock 验收单列。
- [ ] **5. 交付核对**。检查最终 diff：业务行为集中在 Store 与 Fetch 入口；对外描述、测试及文件范围与上述任务对应。报告定向/全量测试、质量门、离线验收和真实冒烟各自结果，说明任何额外修改的触发用例。生成的 site 和 dist 留作本地验证，不纳入提交。
