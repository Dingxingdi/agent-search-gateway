# Testing: Direct URL Fetch (Issue #10)

- 日期：2026-12-06
- 基线：v4.1.0（`61a52ab`）
- 工作树 / 分支：`design-direct-url-fetch-20261206`
- Issue：[#10](https://github.com/Dingxingdi/agent-search-gateway/issues/10)
- 关联设计：[Architecture](../architectures/20261206-direct-url-fetch.md) / [Error Handling](../error-handlings/20261206-direct-url-fetch.md)
- 本文是实施阶段的验收规范，不是已经执行的测试报告。

## 1. Goals and Acceptance Boundary

1. 证明合法 HTTP(S) URL 无需任何 Search 或新参数即可通过 CLI、asg、MCP STDIO、MCP Streamable HTTP 和原 socket 请求进入同一 Fetch 流程。
2. 证明 URLRecord 仍为五字段 immutable snapshot；允许尚未获得 Search 元数据的空 abstract，但任何原有 Search admission 非空约束、Web JSONL 摘要质量、Paper 输出与 title fallback 均保持原义。
3. 证明 Search→Fetch、Fetch→Search、重复 Fetch、失败恢复、同一 URL 并发操作及 daemon 重启遵循设计；同一 URL 始终只有一个共享正文状态，不发生重复处理或摘要/正文覆盖。
4. 证明原 Provider/Credential/LLM fallback、六阶段状态机、Judge/Clean/Safety/Focus、错误分类、调度、取消及缓存行为不因创建来源改变。
5. 有意改变原未 Search URL 的拒绝行为；重启后也不必重新 Search。除此之外，保持原正常工作流和接口签名。旧错误码仍能被解析和安全呈现。
6. 记录现有网络安全边界而不宣称新增 SSRF 防护。测试不向真实私有地址、敏感目标或未经授权的站点发起网络访问。

## 2. Strategy and Test Placement

复用既有 pytest、pytest-asyncio、fakes、MockTransport、daemon/socket/MCP harness。新增覆盖优先放入相应现有测试文件；必要时可新增聚焦测试模块，不重建测试框架。先写能复现当前基线差异的 RED 测试，再实现最小业务修改并验证 GREEN；未涉及行为的旧回归测试不应被削弱。

| 层次 | 预计文件 | 责任 |
|---|---|---|
| Store unit | tests/unit/test_url_store.py | get_or_create、五字段形状、空 abstract、补全、严格 Search admission、状态和并发 |
| Fetch orchestration | tests/orchestrators/test_url_fetch_admission.py；test_url_fetch_flow.py | 统一入口、六状态、失败与恢复 |
| Singleflight | tests/orchestrators/test_url_fetch_singleflight.py | 直接 Fetch 同 key 合并、不同 focus/URL、取消及锁内初始化 |
| Search state | tests/orchestrators/test_keyword_search_state.py；相关 LLM/Agent/Paper tests | Fetch→Search、元数据/候选补全、非空规则和 JSONL |
| Existing acceptance | tests/acceptance/test_gateway_workflows.py；test_credential_pool_fetch_state.py；test_nimble_context_valyu.py；test_agent_search_workflows.py | 迁移旧准入拒绝断言、真实 runtime/socket 和 mock upstream 回归 |
| MCP | tests/mcp/test_shared_daemon.py；test_stdio.py；test_adapter.py 等 | STDIO/HTTP、CLI 共享缓存、重启、schema、旧错误映射 |
| Error / protocol / writer regressions | tests/unit/test_errors.py、现有 protocol/CLI/ResultWriter 测试 | 保持 enum、请求/响应结构、非空 Web abstract、错误边界 |
| CI / docs / packaging | 现有全量测试、格式/lint/typecheck、文档构建、wheel smoke | 验证公开契约和未涉及模块无回归 |

以上为影响清单，并非要求每个文件都有修改；如果现有测试已经覆盖且其预期不变，应原样保留。不得因为增加测试而改变未涉及的 Provider/LLM 配置或调度逻辑。

### 2.1 Isolation and reproducibility

- 默认自动化验收全程离线：`WEB_SEARCH_RUN_INTEGRATION=0`，合成数据、凭证与临时 runtime/config/socket 路径。不得读取或修改用户正在运行的 daemon、共享配置或缓存；启动的测试进程由测试自身清理。
- 至少一组以真实 Runtime、真实 Store、真实 Fetch Scheduler、现有 LLM stages 和本地 socket/CLI/MCP 为边界，使用 mock upstream 驱动完整直接 Fetch。只测试 get_or_create 或 stub orchestration 不能证明端到端流程。
- 断言确切 Provider/LLM 调用顺序和次数、阶段输入、返回正文/摘要、状态及 abstract，而不仅断言成功。Use synthetic payloads; no real credentials or sensitive bodies in logs.
- 使用 asyncio.Event/barrier 和现有受控测试 harness 证明并发与取消；不用 sleep 猜测任务顺序。短 watchdog 仅为防止测试悬挂。
- URL 例子使用保留示例域名或 mock transport；模拟 404、DNS/transport、Provider error 和恶意正文拒绝，无需真实恶意网站、内部地址或 SSRF 探测。
- 不新增常规 CI 的真实付费调用。若实施阶段执行 live smoke，使用明确有限范围的可信公开 URL 与现有凭证，单独报告，不将模拟测试表述为真实冒烟。保持既有 opt-in gate。

## 3. URLStore Unit Tests

### 3.1 Creation and metadata contracts

| Case | Expected |
|---|---|
| get_or_create for absent normalized key, under existing serialization | 创建一次；url 规范化键一致；abstract/raw_content/content 均为空串；NEED_FETCH；五字段 immutable shape 不变 |
| Repeated get_or_create | 返回当前记录，不覆盖任何值，不创建第二条记录 |
| get_or_create for each existing URLStatus with nonempty abstract | 所有字段、状态和摘要完全保留 |
| get_or_create for each valid URLStatus with empty abstract | 同样不改变记录 |
| admit on absent URL with nonempty trimmed abstract | 原 Search 创建语义不变 |
| admit on direct-created record with empty abstract | 仅写入 trimmed abstract；保留 raw_content/content/status；覆盖所有六状态 |
| admit with later nonempty abstract on existing nonempty record | 保留第一个非空值；不得覆盖或修改正文状态 |
| blank/whitespace abstract passed to admit/admit_candidate, new or existing record (including terminal) | 继续 ValueError；无状态/正文/摘要变更；不创建记录 |
| malformed body/status combination | 原 Store validation 和 stage transition rejection 保持 |
| stage mutation on absent URL without first get_or_create/admit | 保留原 require-record/stage guard，不能隐式创建 |

同时保留已有 `test_abstract_validation_and_normalized_url_contract`、`test_metadata_admission_preserves_every_existing_status`、candidate pair atomicity、非法 stage transition、不可变 snapshot 等回归。不要将 `admit(url, "")` 改为合法 Search 接口；空摘要只能由新的 Fetch 初始化路径形成。

### 3.2 Natural body admission

在 direct 初始化后，对 `admit_candidate` 参数化 raw-only、content-present 及无非空候选情况：

- NEED_FETCH：合法摘要补入；存在自然候选时按既有规则提交整对并进入 NEED_JUDGE，不存在时留在 NEED_FETCH。
- NEED_JUDGE：只补摘要，不用后来的候选覆盖已缓存整对。
- NEED_CLEAN、NEED_SAFETY、READY、UNAVAILABLE：只补摘要，原正文与状态不变；终态 fast path 不触发 Fetch/LLM。
- 在上述状态已有非空摘要时，原首写规则保持。
- Search 候选被 Judge 拒绝后仍按原方式清空整对，不因空 abstract 或元数据补全而改变拒绝/接受规则。

## 4. Unified Fetch Orchestration

### 4.1 Successful direct requests and reuse

每组从空 Store 开始，无任何 Search 操作或预先 admit：

| Scenario | Assertions |
|---|---|
| Valid new URL; Provider returns judged clean content | get-or-create → NEED_FETCH → NEED_SAFETY → READY；Judge/Safety 按原契约；不调用 Clean 或 Search；空 abstract；返回正文 |
| Valid new URL; Provider returns raw-only body | 原 Cheap Check/Judge → NEED_CLEAN → NEED_SAFETY → READY；Clean 恰当调用；空 abstract；返回 cleaned content |
| First request supplies focus | 先完成原正文准备与 Safety，再按原 focus 规则返回摘要；正文仍 READY，summary 不缓存 |
| Same normalized URL fetched again | 无 Provider、Judge、Clean 或 Safety 重复调用；不创建第二条记录；直接复用 READY 正文 |
| Same URL with subsequent different/nonblank focus | 只执行请求级 Focus Summary；不重抓；不同 focus 不共享 summary cache |
| URL spelling differs only by existing normalization equivalence | 同一 key，同一记录和缓存；不新增 URL normalization 策略 |
| Previously admitted URL with cached candidate or READY body | 与基线调用顺序、结果、摘要及状态完全一致 |
| Fetch with no enabled Search provider | 合法直接 Fetch 仍可成功，不自动 Search；原有效配置规则不变 |

对初次直接 Fetch 与预先 metadata admission 的匹配场景比较 Provider/LLM 调用次数、阶段输入、返回正文和状态序列；除初始化的 abstract 和新增/补全日志事件外保持一致。

### 4.2 Invalid requests

覆盖空串、空白、非 HTTP(S)、缺失 hostname、非法 port 和既有 normalize_url 判定的其他无效样例；分别验证 CLI/MCP/socket/orchestrator 各自的既有输入校验边界。合法 URL 但错误 focus 类型、额外请求字段等继续按原 schema 处理。断言无新 Store 记录，无 Provider/LLM/Search 调用，无不必要的状态副作用。

不要扩大或收紧现有 URL normalization；不要将网络地址是否安全视为由本次 URL 格式测试保证。

## 5. Failure, Safety and Recovery

每项覆盖直接创建的空 abstract 记录；在适合的现有 fixture 上参数化 direct / search-admitted，而不丢失原回归。错误码与状态均应符合 Error Handling spec。

| Case | Required assertions |
|---|---|
| No Fetch providers | NO_URL_FETCH_PROVIDERS；NEED_FETCH；空正文；无 LLM 调用 |
| Provider execution failures (404/transport/invalid payload etc.) | 保留原分类；credential/provider fallback 的次数与顺序不变；纯执行失败耗尽返回 ALL_PROVIDERS_FAILED；NEED_FETCH，可独立重试 |
| Provider candidate fails Cheap Check or Judge, next provider accepted | 不缓存被拒候选；只接受后续有效整对；原 fallback；最终 READY 或原后续状态 |
| Normal exhaustion with semantic rejection (including mixed execution failures) | UNAVAILABLE，既有成功 unavailable 文本；后续 full/focus 请求均不重复 Provider/LLM |
| Fresh Judge execution/validation failures exhausted | 原 typed stage failure；保留 NEED_FETCH；不当语义拒绝、不继续该轮 Web provider fallback；后续请求可重新 Fetch |
| Earlier semantic rejection followed by a terminating Judge execution failure | 仍传播执行异常并保留 NEED_FETCH，不误标 UNAVAILABLE |
| Cached Judge failure / rejection | 保留 NEED_JUDGE 后重试；合法拒绝清除候选并继续 NEED_FETCH；原行为不变 |
| Content Clean fails or returns invalid/blank output | LLM_STAGE_FAILED；NEED_CLEAN，保留已接受 raw；重试不重复抓取或 Judge |
| Safety execution/validation fails | LLM_STAGE_FAILED；NEED_SAFETY，下一请求重试 Safety，不重复已经完成阶段 |
| Safety legitimately rejects content | UNAVAILABLE；仅原不可用文本（含 focus 请求）；正文不返回、不进入 Focus；不切换模型来规避合法拒绝 |
| Focus Summary fails | LLM_STAGE_FAILED；保留 READY；不返回完整正文作为兜底；后续 Focus 可重试 |
| Successful LLM invocation fallback | 原阶段候选选择、重试、同正文输入及状态提交次数不变 |

404、空响应等用具体 mock adapter/outcome 验证原执行路径，禁止测试硬编码“所有不存在的网页一定 unavailable”。Safety 的测试用可控阶段返回和有辨识度的 synthetic body 检查未泄露，不把测试视为对任意真实恶意内容识别的保证。

不新增重试、TTL、force refresh、UNAVAILABLE 恢复或主动摘要生成测试契约；保留其原缺省语义。

## 6. Search / Fetch Interaction and Regression

### 6.1 Search after Fetch

- Fetch READY → Keyword Search 仅返回 metadata：输出新 Search 提供的非空 abstract，Store 的正文、Safety 完成状态和 Provider/LLM 调用计数保持；再次 Fetch 不重新处理。
- Fetch READY → Keyword Search 自然返回不同正文：不得覆盖已验证正文，摘要可补入；不主动运行 Fetch stages。
- Fetch 纯执行失败 → Search metadata-only：补摘要、NEED_FETCH 保留；后续 Fetch 按原流程重试。
- Fetch 纯执行失败 → Search 带自然候选：按既有候选规则进入 NEED_JUDGE；后续 Fetch 验证该候选，必要时再实际抓取。
- Fetch Clean/Safety 执行失败 → Search：补摘要但不重置中间状态；重试从尚未完成的阶段恢复。
- Fetch UNAVAILABLE（语义拒绝与 Safety 拒绝）→ Search：仍输出合法 Search 结果并补摘要，但不覆盖正文/状态、不复活；再次 Fetch 保持不可用。
- 首次有效 Search 写入摘要 A，后续 Search 给摘要 B：Store 和 Web 输出保持 A，包括跨 Keyword/LLM/Agent 来源；保留现有结果排序和去重。
- LLM Web、Agent Web、Paper landing 路径均覆盖已有 direct record 的摘要补全；Paper Store admission 的摘要/标题 fallback 保持，Paper JSONL 自身摘要不因此变成强制非空。
- 只被 Fetch 初始化且从未被当前 Search 发现的 URL 不出现在该 Search JSONL。若 Search 返回同 URL 但没有有效摘要，仍按原规则丢弃；不能从 READY 正文或空 abstract 构造 Search 结果。

### 6.2 Original Search→Fetch behavior

保留原 Keyword、LLM、Agent、Paper、mixed scope 测试。Search 的 provider/model 过滤、部分/全部失败、空结果、URL normalization/Google wrapper 规则、结果路径/JSONL schema、去重/聚合、顺序、provenance、OA enrichment 与 metadata-only admission 均不改变。Search 不主动运行 Fetch Judge/Clean/Safety/Focus，也不强制请求完整正文。

对 Paper Search，明确区分：
- Search 只自动 admission 有效论文 landing URL，不自动 admission PDF metadata URL（在 direct Fetch 之前检查 Store）。
- 直接请求 PDF URL 时，不再因未 Search 而拒绝；若受控 Fetch provider 返回有效 PDF 提取正文，则正常通过原 Pipeline；不保证所有 Provider 支持 PDF。

### 6.3 Migration of old rejection assertions

检查所有现有 URL_NOT_ADMITTED / url_not_admitted / "URL was not admitted by search" 引用。对于测试原本利用 Fetch 拒绝来证明某条 URL 未被 Search 发现、Google wrapper 未被 admission、Paper PDF 只是 metadata 或 Search 过滤正确的场景，改用 Store 状态（在 Fetch 前）及 Search 输出断言，保留未 admission/未缓存/无意外 Provider 请求的原覆盖；真实进程没有公开 Store 查询能力时复用可注入的 test runtime/harness 或在相应 orchestrator/Store 层保留等价验证，不新增生产查询接口。

对原本专门断言未知合法 URL 不调用 Provider 的用例，改为断言直接请求产生正常 Fetch，保留原非法 URL 无调用、已有缓存无重复调用的检查。对旧错误码 taxonomy、adapter synthetic error mapping 的用例仍保留：新流程不产生该错误并不要求删除 enum 或兼容映射。

## 7. Concurrency and Lifecycle

使用受控事件与阶段调用计数，避免依赖随机调度：

1. 同 normalized URL / 同 normalized focus 的并发首次直接 Fetch：只创建一条记录、执行一次正文准备与必要 Focus、共享结果/异常。
2. 同 URL / 不同 focus：正文只准备一次；后续 focus 独立处理。验证等待同一 per-URL lock 的请求不在锁外初始化或调用 Provider。
3. 不同 URL：允许按原 gate 并发，状态和摘要不串扰，不引入全局 cap。
4. Search metadata-only admission 在 Fetch 等待 Provider、Judge、Clean 或 Safety 时补摘要：使用 barrier 验证后续 stage commit 基于最新 Store 记录，不用旧 snapshot 覆盖 abstract。首个非空摘要获胜。
5. Search 自然候选与首次直接 Fetch 争夺同 URL 的 lock：分别覆盖 Search 先提交与 Fetch 先完成/执行失败/终态拒绝；保持已有原子整对写入、状态重新读取和无重复验证。
6. 取消/断连/shutdown：取消发生于 lock/初始化之前不产生本请求的新记录；初始化后保留最后已提交状态，下一次按原规则恢复。验证释放 lock、singleflight 清理、Provider lease、无新增自动 replay；已有其他 Search 合法更新不被回滚。
7. 同 key 并发失败、随后独立请求：原 Singleflight 异常共享与重试边界保持，不永久缓存执行异常；UNAVAILABLE 仍是业务终态。
8. daemon 重启：确认旧缓存和状态真正消失；同 URL 直接 Fetch 重新产生必要 Provider/LLM 调用，不需要 Search。MCP 客户端生命周期和连接/断连行为不改变。

## 8. Public Interface and End-to-End Acceptance

通过现有真实 daemon/socket 与 MockTransport（含可控 Provider/LLM）组合验证以下场景；各客户端使用原参数，不提供 direct 标志：

| Entry / scenario | Assertions |
|---|---|
| CLI `agent-search-gateway url-fetch URL [FOCUS]`，无 prior Search | stdout/exit code 与原成功契约一致；无 Search 依赖 |
| CLI alias `asg url-fetch URL [FOCUS]` | 同一 daemon 和相同结果/错误行为 |
| MCP STDIO `url_fetch(url, focus=null)` | 原 schema；直接成功、execution failure 和 unavailable text 区分；工具描述不再要求 prior Search |
| MCP Streamable HTTP | 同一 schema 与 daemon 业务结果；原 transport security 和错误映射保持 |
| Socket 原 NDJSON request | 不新增字段、不改变 decoder/encoder 或响应结构 |
| CLI 首次直接 Fetch → STDIO/HTTP Fetch；MCP 首次直接 Fetch → CLI | 共用一个 READY/UNAVAILABLE 状态；同 URL 无重复 Provider/Safety |
| CLI/MCP Fetch → Search → Fetch | Search 输出非空摘要；原缓存和状态保持 |
| daemon restart, surviving client | 重启前缓存清除；重启后直接 Fetch 可重新抓取 |
| Invalid URL, no provider, all failed, Safety rejection | 与既有各入口错误/成功表示相同，无正文泄露，无错误码新增 |
| Synthetic legacy URL_NOT_ADMITTED response | enum 及 adapter 的安全错误表示仍可用；不模拟为新 daemon 的正常拒绝 |
| Unknown tool, extra schema field, daemon down, malformed response | 原 schema/transport failure contract 保持 |

CLI stdout 不新增 URLRecord、abstract、日志或 result path；MCP Fetch 仍为 literal TextContent（不会把正文误识别为路径）；UNAVAILABLE_MESSAGE 仍为成功文本。Search JSONL schema、输出路径和 MCP Search 完整文本保持。

## 9. Verification and Documentation

### 9.1 Automated gates

实施完成后运行与仓库 CI 对齐的验证（工作树内隔离执行）：

~~~bash
uv sync --locked --group dev --extra mcp
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v
uv run --extra mcp ruff format --check src tests scripts
uv run --extra mcp ruff check .
uv run --extra mcp mypy src tests scripts
uv sync --locked --group docs --extra mcp
uv run --group docs --extra mcp python scripts/build_docs.py
uv build
~~~

先运行聚焦 Store/Fetch/Search/MCP/acceptance 测试，最后运行全量离线回归；保留既有集成测试 skip gate，不能以新增 skip/xfail 掩盖失败。CI 既有 Python/OS matrix、dependency audit、wheel smoke、secret scan 无需改动；依赖不应因本需求发生变化。本地若无法执行某项，明确记录实际完成、未执行、跳过或外部阻塞，不能宣称全量通过。

### 9.2 Targeted real smoke (separate from deterministic acceptance)

实施阶段在允许访问已配置 Provider/LLM、且能够隔离 daemon/runtime/config 时，做一次有限的真实直接 Fetch 冒烟：从空 Store 的独立 daemon 开始，使用一个预期可返回正常正文的可信公开 HTTP(S) URL，不先 Search；验证首次返回实际正文、重复请求复用 READY；如可安全执行，再以现有 Search 接口验证元数据补全。不得为了测试调用全部 Provider 或恶意、私网目标；Fetch 没有 --provider flag，若需限定范围，使用独立 smoke 配置仅启用合适的 Fetch provider，不修改共享用户配置。Search 可用既有 --provider 筛选。凭证继续使用环境变量，不输出其值。真实网络不可用、额度/认证/Provider 阻塞等应如实报告，不能通过反复付费调用强求成功。离线状态/错误覆盖不依赖真实网络响应。

### 9.3 Public docs and release-facing metadata

检查 README、docs/public-interface.md、docs/site/index.html、CHANGELOG、MCP tool description 中不再误导新用户必须先 Search，包括 daemon restart、Paper PDF metadata 和旧错误行为。保留历史 spec 的当时语义，不重写历史。另已定位 `pyproject.toml` 的 project.description 仍使用 "admitted-URL fetching"；实现时同步更新这一个发布描述字符串，不修改配置 schema、依赖、版本或锁文件内容（除非工具明确需要与项目元数据同步并证明有必要）。生成的 site/ 是构建输出，不手工维护。

明确直接 Fetch 扩大目标访问范围、可信调用方假设、可能额外消耗额度及内存记录、UNAVAILABLE 无 TTL、正文 Safety 不等于 SSRF 防护。验证公开文档仍与 MCP/schema、CLI help 和实际 runtime 行为一致。

## 10. Definition of Done

- 新增的直接 Fetch 测试证明合法 URL 未 Search 也能完整走原 Pipeline；无新 CLI/MCP/协议参数。
- URLRecord 五字段、六状态、共享缓存及 first-non-empty-wins 保持；Search 元数据质量和原正常 Search→Fetch 行为通过回归。
- 所有受影响旧准入断言得到有意义的迁移，无未解释的断言丢失；legacy ErrorCode 与映射保留。
- 失败恢复、语义失败与执行失败区分、Safety 拒绝、并发及重启均通过可重复的测试。
- 全量离线回归与可执行的 CI 对应质量门通过，真实冒烟结果与模拟测试分开报告；文档明确行为变化和安全边界。
- 无未确认的业务代码扩张、无新增 Provider/LLM 配置或依赖、无缓存/状态机重构；新增文件或额外业务修改必须有测试或文档证据证明必要。
