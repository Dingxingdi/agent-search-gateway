# Unified Provider Configuration and Per-Key Quotas Implementation Plan

**Goal:** 让每个提供商的已启用接口共用有序凭证池，让实际 Key 相同的 HTTP 成员在同一守护进程内共享限速，并将 LLM 和 Antigravity 的网页、论文及正文接入现有 Search 与 Fetch 工作流。

**Architecture:** [docs/designs/architectures/20261221-unified-provider-quotas.md](../architectures/20261221-unified-provider-quotas.md)

**Error handling:** [docs/designs/error-handlings/20261221-unified-provider-quotas.md](../error-handlings/20261221-unified-provider-quotas.md)

**Testing:** [docs/designs/testings/20261221-unified-provider-quotas.md](../testings/20261221-unified-provider-quotas.md)

---

## 起点与验收目标

在已有工作树 `design-unified-provider-quotas-20261221` 执行。路径相对仓库根目录，行号对应设计提交 `3ecb4f243b08fd55ae9e8975ec54857c9c6688cd`，前序任务改动行号后按符号定位。父提交为 v10.1.0 的 `485c866`。本计划只安排实现与验收，不更新版本、推送、发布或改写用户已安装的配置。

最小验收场景使用架构 §6.1 的 TOML。两个变量给内置 DeepSeek 和自定义 LLM 提供完全相同的值，另给 Valyu 独立的值。模拟上游记录每次到达的时间、接口、成员下标和尝试号。CLI 在 100 秒收到最后一次 429 后，MCP 调用另一提供商要等到 120 秒，Valyu 可以立即发送。只改第二个变量的值并重建 Runtime，再验证两路互不等待。把网络响应、进程启动和逻辑调用分开计数。

| 要守住的边界 | 实现位置与任务 | 直接证据 |
|---|---|---|
| 一次逻辑操作占一份容量，每次物理发送独立计数 | 1–4、11–12、22 | 退避和分支期间的峰值，窗口内的实发序列，取消后的下一次请求 |
| 一次声明对应一个提供商，多个声明可共享限速 | 5–11、21–22 | 同名原生能力合并，同值跨名称共享，异值与重启隔离 |
| 生成式 Fetch 只提交获准正文 | 13–16、23–24 | 单次预约，四次发送，缓存状态和各阶段累计次数 |
| 一条 Search 条目可展开两次 | 17–20、25 | 按声明、条目、接口顺序的调用身份，网页与论文分开聚合 |
| 一次切换配置和请求契约 | 18、21、25–28 | CLI、socket、MCP、doctor、安装模板和文档使用同一批样例 |
| 取消、隐私及发布失败 | 2–4、12、16、20、24、26–27 | 已关闭资源、未重放请求、无敏感标记、只清理新建残缺文件 |

保留 TOML、两项业务工具、现有错误码、输入预算、URL 与 DOI 缓存、原生适配器的输入偏好和分支语义。额度只在一个 Runtime 的事件循环内生效。跨进程协调、持久化、账户推断、按模型细分、出口 IP 探测、模型浏览能力验证和 dblp 新地址验证（[#156](https://github.com/Dingxingdi/agent-search-gateway/issues/156)）均在范围外。

## 文件分工与实施顺序

| 文件 | 职责 |
|---|---|
| `src/agent_search_gateway/config.py`、新建 `src/agent_search_gateway/provider_config.py` | 前者保留文件入口、重试和输入限制，后者负责按名称声明、引用和激活。配置类型和共享验证函数由 `provider_config.py` 提供，`config.py` 导入后对外提供既有通用符号。`quota.py` 只接收基本值和已解析策略元组，不反向导入配置入口 |
| 新建 `src/agent_search_gateway/providers/catalog.py` | 汇合三个注册表的能力描述。保留各自的工厂、输入绑定器、认证要求和参数策略 |
| 新建 `src/agent_search_gateway/quota.py` | 只放不含秘密的 `QuotaRef` 和配置解析期间的匹配、冲突检查。可变的 `QuotaState` 由 `runtime.py` 在每次装配时创建 |
| `src/agent_search_gateway/rate_limit.py`、`concurrency.py`、`credential_pool.py`、`providers/http.py` | 分别管理许可、容量、成员选择及发送尝试。门上不保存首个成员身份 |
| `src/agent_search_gateway/providers/pooled.py`、`providers/contracts.py` | 同一原生池的类型化视图、LLM 客户端与仅提供释放方法的 Fetch 预约协议 |
| 新建 `src/agent_search_gateway/providers/agent/runner.py`、`providers/generated_fetch.py`、`fetch_content_parser.py` | 进程预约、两个生成式正文提供商、严格的外层格式解析 |
| `src/agent_search_gateway/orchestrators/search_plan.py`、`orchestrators/search.py`、恢复 `paper_search_parser.py` | 预检与调度分离，按接口绑定提示词与解析器，复用混合输出 |
| `src/agent_search_gateway/scheduler/fetch.py`、`scheduler/llm.py`、`orchestrators/fetch.py` | 正文候选、阶段模型、URL 状态分别管理。保留实际失败、执行超时和语义拒绝的区别 |
| `src/agent_search_gateway/daemon.py`、`doctor.py`、`cli.py`、`protocol.py`、`mcp/server.py` | 共用配置和请求契约，保留各入口的错误和成功输出 |

按编号实施。先在内部组件上验证新逻辑，再切换调用者。任务 5–10 在新声明解析路径上工作，11–16 直接测试由它产生的成员、视图和调度器。18 切换请求语法，21 将新配置路径接到唯一的 `resolve_config` 入口并移除旧解析路径。两个切换都在本工作树完成后一起交付。每次切换同时迁移受影响的正例、帮助和可执行示例，具体清单见文末。不要给产品或夹具加新旧双读、自动合并账户、兼容前缀或临时开关。新语法只有接入完整行为后才能对外使用。

### 统一类型约定

- `ProviderSet` 保存按声明顺序排列的不可变 `providers`、排序后的 `fetch_order` 和 `fetch_llm` 阶段池。最终 `ResolvedConfig` 直接提供同名字段及 `retry`、`input_limits`。每个提供商保留 `name`、类型、接口描述、代理与凭证策略，HTTP 成员使用 `ResolvedCredential.quota_ref`。每次解析创建的引用不含 Key 的任何派生值。
- `QuotaState(rate: RateGate, capacity: CapacityGate | None)` 只承载运行状态。原生成员的 `NativeAdapters` 含适用的 `web`、`academic`、`resolve`。Web 和 Fetch 可使用同一个 Web 适配器。自定义 LLM 的各角色共用一个 `CredentialPool[PreparedLLMClient]`。不把原生适配器、LLM 客户端或池游标放进共享配额。
- `SearchEntry.interface` 仅允许 `"web"`、`"academic"` 或内部表示省略的 `None`。`SearchKey(provider, interface)` 只定位目录项，后端由目录映射确定。`Selected(key, ordinal, entry)` 沿用从零开始的原数组下标，计数和诊断用 `(key, ordinal)`。
- `FetchReservation` 仅要求 `async release() -> None`。具体提供商验证并消费自己创建的预约。`parse_fetch_markdown(text) -> URLFetchCandidate` 对单独的不可用标记抛出内部 `FetchUnavailable`，格式错误抛出 `ParserFailure`。前者只在正文候选边界捕获。

## 执行与证据

先在工作树根目录检查分支、待提交变更和环境。以下 Bash 函数只在当前 shell 生效。换终端后重新定义，或展开函数体执行。

```bash
git branch --show-current
git merge-base --is-ancestor 3ecb4f243b08fd55ae9e8975ec54857c9c6688cd HEAD
git status --short
export UV_PROJECT_ENVIRONMENT=.venv
uv sync --locked --all-groups --extra mcp
asg_test() {
  WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --group dev --extra mcp python -m pytest "$@"
}
asg_verify() {
  asg_test -q "$@" && asg_test -q
}
```

预期在指定分支，祖先检查和依赖同步退出码为 0。确认已有变更归属，只提交当前任务文件。测试设计 §8 给出了 30 个文件的完整基线命令。2026-12-21 在 `3ecb4f2` 上使用工作树已有的 CPython 3.12.3 与同一组文件复跑，关闭集成调用、字节码和 pytest 缓存写入，结果为 `3626 passed in 44.22s`。这是改造前的观测。实施时保留新旧两次的提交、命令、通过、失败、跳过及原因。

每项任务从列出的首个测试开始。每次只新增一个行为，按五步跑完再对余下场景重复。第 2 步应在行为断言处失败。处理新模块时可在测试内检查对应入口是否可调用，随后必须从真实输出验证行为。先修正收集、导入、拼写和环境错误。已通过的保护性断言留作回归，不为制造失败去改坏实现。第 4、5 步的 `asg_verify` 先运行指定文件再运行整个离线套件，预期两者退出码均为 0，明确记录按开关跳过的真实调用。任何意外失败都要定位，不能用跳过、删除断言或缩小测试范围来换取通过。

测试复用 `tests/support/controlled.py:9-53` 的 `ManualClock`、`ControlledProvider`，用事件确认已经入队后才推进时间。墙钟与单调时间分别注入。只替换外部 I/O、时间与观测点，保留真实配置解析、预约、协议解码和状态机。模拟传输每次返回新的完整响应，在任务外核对记录。真实进程边界使用 `tests/support/agent_cli.py:8-59` 的假 CLI 和独立的短临时目录。记录固定合成标签，禁止记录密钥、认证原文、完整模型回答或私人配置。

## 一、许可、HTTP 尝试与等待归因

### Task 1: 让空策略的 HTTP 成员也能进入冷却

**Files:**

- Modify: `src/agent_search_gateway/rate_limit.py:25-126`
- Test: `tests/runtime/test_rate_gate.py`
- Regression: `tests/runtime/test_quota_manager.py`

- [ ] **Step 1: 写一个失败测试**

先写 `test_empty_policy_observes_a_deferred_deadline`。用 `ManualClock` 从 100 开始，调用 `make_rate_gate(ResolvedRatePolicy())`，立即发送一次，调用 `defer_until(120)`。在 105 传入 108，在 110 传入 135。多次预览并提前唤醒，直到 135 才允许第二次发送。

- [ ] **Step 2: 验证失败原因**

```bash
asg_test -v tests/runtime/test_rate_gate.py::test_empty_policy_observes_a_deferred_deadline
```

旧工厂返回 `None`，无法表达冷却。只改工厂时，空策略的快速路径仍会提前放行。

- [ ] **Step 3: 完成最小实现**

```text
make_rate_gate(policy, ...) -> RateGate
defer_until(deadline: float) -> None 在事件循环内同步取 max(已有截止, 有限的单调截止)
_delay_at(now) = max(0, 冷却剩余, 间隔剩余, 各个满窗口的最早释放时间 - now)
permit 在锁内清理过期项并重新计算。未就绪则在锁外按剩余预算等待
就绪时先执行 before_reserve 和同步日志，再取发送时钟，向每个窗口只追加一次
```

按相同五步逐例补齐。把旧的空策略返回值断言改成行为断言。保留容量可省略。2 次/5 秒、3 次/10 秒、最小间隔 1 秒应得到 `[0, 1, 5, 10]`。覆盖浮点边界、早醒、晚醒、慢日志、准备失败、许可前后取消，以及两次预览同时就绪但只剩一次额度的竞争。

- [ ] **Step 4: 运行聚焦测试与完整套件**

```bash
asg_verify tests/runtime/test_rate_gate.py \
  tests/runtime/test_quota_manager.py
```

预期新增断言、相邻回归与离线全套均通过。

- [ ] **Step 5: 保持行为重构**

让预览与许可共用同一延迟计算，预览不写历史。检查锁内没有等待网络、休眠或进程的代码。

```bash
asg_verify tests/runtime/test_rate_gate.py::test_empty_policy_observes_a_deferred_deadline
```

预期本例和离线全套仍通过。

### Task 2: 普通 HTTP 响应在读正文前公布 429

**Files:**

- Modify: `src/agent_search_gateway/providers/http.py:108-139,224-246,534-617,778-786,944-996,1099-1114`
- Modify: `src/agent_search_gateway/retry.py:17-51`
- Test: `tests/providers/test_http_executor.py`
- Regression: `tests/unit/test_retry.py`、`tests/providers/test_response_context.py`、`tests/providers/test_provider_response_decoding.py`

- [ ] **Step 1: 写一个失败测试**

先写 `test_last_429_blocks_peer_before_body_is_read`。两个真实执行器共用任务 1 的门。A 在 100 秒的唯一一次尝试收到含 `Retry-After: 20` 的 429。用自定义 `httpx.AsyncByteStream` 阻塞正文。101 秒启动 B，另开独立门发 C。先观察 C 完成，再解除阻塞并推动到 120。

- [ ] **Step 2: 验证失败原因**

```bash
asg_test -v tests/providers/test_http_executor.py::test_last_429_blocks_peer_before_body_is_read
```

普通 `send` 等完整响应才返回。A 尚未读完时 B 已到达模拟上游，或终次请求未发布冷却。

- [ ] **Step 3: 完成最小实现**

```text
在 operation 的每次尝试内清空响应字段和本次 retry_after_seconds
准备请求、动态头和日志仍受一次 permit 控制。send(..., stream=True, follow_redirects=False)
响应头返回后同步取得 monotonic 和墙钟，两个执行器和门在测试中使用同一单调时基。用 _parse_retry_after 只解析一次
仅当 status == 429 且 delay 和截止有效时，立即 gate.defer_until(received_at + delay)
普通路径 await response.aread()，保留 HTTPX 原有超时与解压行为，在异常或取消时关闭流
继续 ResponseContext、检查器、状态分类。_RetryableStatus 复用本次解析值，保留 retry_async 的退避策略
```

按相同五步逐例补齐。分别让正文失败、收到头后取消、检查器拒绝重试和最后一次尝试失败，B 最早都在 120 发送。计数读流、关闭和解码。测秒数、HTTP 日期、零、过去日期、缺失、无效、溢出、墙钟回拨、503 带头、400、408、连接失败。并发 429 于 100/105/110 返回 20/3/25，原请求退避至 120 后只再等 15 秒。保留同成员重试，不自动换 Key。

- [ ] **Step 4: 运行聚焦测试与完整套件**

```bash
asg_verify tests/providers/test_http_executor.py \
  tests/unit/test_retry.py \
  tests/providers/test_response_context.py \
  tests/providers/test_provider_response_decoding.py
```

预期新增断言、相邻回归与离线全套均通过。

- [ ] **Step 5: 保持行为重构**

以响应为单位提取同步的头处理函数供有界路径复用，确保单个响应只解析一次。普通读取保留客户端默认设置和请求级超时。若现有退避函数无需修改则保持原样。

```bash
asg_verify tests/providers/test_http_executor.py::test_last_429_blocks_peer_before_body_is_read
```

预期本例和离线全套仍通过。

### Task 3: 有界响应在关闭前公布冷却并守住字节限制

**Files:**

- Modify: `src/agent_search_gateway/providers/http.py:573-685,713-786,899-943`
- Test: `tests/providers/test_bounded_http_executor.py`
- Regression: `tests/providers/test_http_executor.py`、`tests/providers/test_response_decoding.py`、`tests/observability/test_response_preview_fields.py`

- [ ] **Step 1: 写一个失败测试**

先写 `test_bounded_429_defers_peer_before_stream_close`。使用同一手动时钟，把有界 429 的流暂停在 `aclose`。错误响应流若被读就记为失败。第二执行器请求同一范围，检查在关闭完成之前已经看到截止时间。

- [ ] **Step 2: 验证失败原因**

```bash
asg_test -v tests/providers/test_bounded_http_executor.py::test_bounded_429_defers_peer_before_stream_close
```

有界分支直接进入 `_read_bounded_response`，同 Key 的第二次发送能越过正在关闭的 429。

- [ ] **Step 3: 完成最小实现**

```text
两种 send 都在得到头的同一事件循环轮次调用任务 2 的函数
有界请求继续在许可后设置绝对 deadline，禁止响应钩子，Accept-Encoding 为 identity
非成功响应不拉取正文，成功响应按实际字节检查上限与编码
关闭复用剩余 deadline，原始读取错误或取消优先。每个响应只由一条路径负责回收
```

按相同五步逐例补齐。覆盖已缓存响应、超限、压缩、读超时、同步越过 deadline、关闭异常、无响应头的失败与取消。检查响应字段不会沿用前一轮，检查器优先级、诊断裁剪和 `ResponseContext` 的一次解码保持不变。

- [ ] **Step 4: 运行聚焦测试与完整套件**

```bash
asg_verify tests/providers/test_bounded_http_executor.py \
  tests/providers/test_http_executor.py \
  tests/providers/test_response_decoding.py \
  tests/observability/test_response_preview_fields.py
```

预期新增断言、相邻回归与离线全套均通过。

- [ ] **Step 5: 保持行为重构**

普通读取与有界读取仅共享发送前和收头逻辑，保留不同的读取与超时规则。

```bash
asg_verify tests/providers/test_bounded_http_executor.py::test_bounded_429_defers_peer_before_stream_close
```

预期本例和离线全套仍通过。

### Task 4: 让等待日志和预约所有权跟随当前调用

**Files:**

- Modify: `src/agent_search_gateway/observability.py:348-428`
- Modify: `src/agent_search_gateway/concurrency.py:29-174`
- Modify: `src/agent_search_gateway/rate_limit.py:25-52,117-126`
- Modify: `src/agent_search_gateway/credential_pool.py:22-134,134-199,208-274`
- Modify: `src/agent_search_gateway/runtime.py:174-226`
- Test: `tests/runtime/test_credential_pool.py`
- Regression: `tests/runtime/test_quota_manager.py`、`tests/runtime/test_rate_gate.py`、`tests/observability/test_provider_event_logging.py`

- [ ] **Step 1: 写一个失败测试**

先写 `test_shared_capacity_release_is_attributed_to_the_reserving_member`。让两个不同名称的池复用一份容量和限速门。固定第一池先占用，第二池用成员 1 等待后获准并释放。捕获等待、占用、发送、取消和回收日志，核对第二池名称和从零开始的下标。

- [ ] **Step 2: 验证失败原因**

```bash
asg_test -v tests/runtime/test_credential_pool.py::test_shared_capacity_release_is_attributed_to_the_reserving_member
```

共享门保存的是构造者的 `identity`、`provider` 或 `quota_kind`，第二次调用会被误记，释放时也可能丢失上下文。

- [ ] **Step 3: 完成最小实现**

```text
门只保存策略、时钟、同步原语和计数。由调用边界安装 credential_context(CredentialIdentity(...))
try_reserve 探测、wait_available 创建观察任务、invoke 执行和释放均用本次成员身份
让租约或预约携带足够的调用上下文，包含未消费就取消的清理。不要在共享门上切换可变身份
CredentialReservation.consume 只接受 reserved 状态，invoke 仍核对 first._pool is self
保持释放幂等，清理任务受保护且被等待，重置 ContextVar 时恢复外层上下文
```

按相同五步逐例补齐。同一 Key 的另一个池不得消费预约，重复消费失败，重复释放无副作用。覆盖取消发生在交接、占用、容量等待和清理时。保留独立 Agent 容量日志，检查不把同 Key 相关性或认证材料写入日志。

- [ ] **Step 4: 运行聚焦测试与完整套件**

```bash
asg_verify tests/runtime/test_credential_pool.py \
  tests/runtime/test_quota_manager.py \
  tests/runtime/test_rate_gate.py \
  tests/observability/test_provider_event_logging.py
```

预期新增断言、相邻回归与离线全套均通过。

- [ ] **Step 5: 保持行为重构**

移除运行时给共享门注入首个身份的参数，复用原有 `join_cleanup`。保留既有日志字段所需的调用方信息。

```bash
asg_verify tests/runtime/test_credential_pool.py::test_shared_capacity_release_is_attributed_to_the_reserving_member
```

预期本例和离线全套仍通过。

## 二、统一声明与配额身份

### Task 5: 按名称合并内置能力，保留接口各自的策略

**Files:**

- Create: `src/agent_search_gateway/providers/catalog.py`
- Modify: `src/agent_search_gateway/providers/registry.py:18-68`
- Modify: `src/agent_search_gateway/providers/academic/registry.py:17-103`
- Test: `tests/providers/test_registry.py`
- Regression: `tests/providers/academic/test_registry_defaults.py`、`tests/providers/test_search_input_matrix.py`

- [ ] **Step 1: 写一个失败测试**

先写 `test_catalog_keeps_both_valyu_search_registrations`。组合实际的 Web、Academic、OA 注册表，读取 `valyu` 的 Web、Academic 和 Fetch，检查两种 Search 各自绑定原工厂、输入规则和策略，且只有一个名称。

- [ ] **Step 2: 验证失败原因**

```bash
asg_test -v tests/providers/test_registry.py::test_catalog_keeps_both_valyu_search_registrations
```

单个现有注册表只能描述自己的适配器，按名称覆盖会丢失另一个 Search 或 Fetch。

- [ ] **Step 3: 完成最小实现**

```text
按注册表的 list_in_registration_order() 建立只读能力索引
Web 注册按 capabilities 暴露 web / fetch，Academic 注册只暴露 academic，OA 只暴露 resolve
同名合并能力，内部 operation 仍分别是 search、fetch、resolve，保留原注册对象
预留固定 antigravity 名称及三种文本接口。自定义名称必须非空、无冒号、区分大小写且 type == "llm"
```

按相同五步逐例补齐。检查 `alphaxiv` 只有 Academic 和 Fetch，`epochal` 只有 Web 和 Fetch，`unpaywall` 只有内部 Resolve。拒绝内置名被自定义 LLM 占用，即使该内置项没启用。保留注入测试注册表的能力，最终计划顺序由 TOML 决定。

- [ ] **Step 4: 运行聚焦测试与完整套件**

```bash
asg_verify tests/providers/test_registry.py \
  tests/providers/academic/test_registry_defaults.py \
  tests/providers/test_search_input_matrix.py
```

预期新增断言、相邻回归与离线全套均通过。

- [ ] **Step 5: 保持行为重构**

将合并保留在目录模块，已有注册表能提供所需信息时不改工厂和注册表。核对声明的原生能力总量不变。

```bash
asg_verify tests/providers/test_registry.py::test_catalog_keeps_both_valyu_search_registrations
```

预期本例和离线全套仍通过。

### Task 6: 解析有序的原生接口声明与 Fetch 顺序

**Files:**

- Create: `src/agent_search_gateway/provider_config.py`
- Modify: `src/agent_search_gateway/config.py:140-155,181-219,277-369,424-492,606-717`
- Create / Test: `tests/unit/test_unified_provider_config.py`
- Regression: `tests/unit/test_config_provider_options.py`、`tests/providers/test_provider_options.py`

- [ ] **Step 1: 写一个失败测试**

先写 `test_valyu_defaults_are_owned_by_each_enabled_interface`。用和架构 §6.1 相同的 Valyu 表解析声明，Web 的 `max_num_results` 为 5，Academic 为 10，Fetch 只设 `extract_effort`。关掉其中一项，检查其余两项的顺序与默认请求体。

- [ ] **Step 2: 验证失败原因**

```bash
asg_test -v tests/unit/test_unified_provider_config.py::test_valyu_defaults_are_owned_by_each_enabled_interface
```

旧 `extra_body.search` 结构无法保存这两套 Search 默认值，旧分组也无法表达统一声明顺序。

- [ ] **Step 3: 完成最小实现**

```text
在 provider_config.py 定义 resolve_providers(data, registry, environ, *, academic_registry, oa_resolver_registry) -> ProviderSet
先按顺序读取 providers.items()，记录名称、注册能力、接口开关和各自默认值
漏表或缺 enabled 时关闭，显式字段仍严格校验。拒绝 alias、旧 search 子表、接口内凭证及限速
对原生接口选取自己的 OperationPolicy，校验 extra_body。仅激活时要求必需默认值
验证 fetch.order 数组及每项的名称、唯一性与 Fetch 能力。先取列出且启用的，再按声明顺序补齐
保留已注册但关闭的排序项为无效力的偏好，不据排序启用接口
```

按相同五步逐例补齐。逐项覆盖缺表、缺开关、显式关闭、非布尔、未实现能力、模型不适用、错误嵌套、非法 disabled 参数、Linkup 的 `web.extra_body.depth` 和 alphaXiv 的 `academic.extra_body.difficulty`。验证重复、未知、纯搜索名称以及含 LLM、Agent 的次序。错误指向字段，不能回显参数原文。

- [ ] **Step 4: 运行聚焦测试与完整套件**

```bash
asg_verify tests/unit/test_unified_provider_config.py \
  tests/unit/test_config_provider_options.py \
  tests/providers/test_provider_options.py
```

预期新增断言、相邻回归与离线全套均通过。

- [ ] **Step 5: 保持行为重构**

提取共用的静态校验，保留原生参数所在接口的路径。迁出基础类型或辅助函数时让 `config.py` 单向依赖解析器，旧入口暂时只调用已有代码。

```bash
asg_verify tests/unit/test_unified_provider_config.py::test_valyu_defaults_are_owned_by_each_enabled_interface
```

预期本例和离线全套仍通过。

### Task 7: 区分生成接口和 Fetch 后处理引用

**Files:**

- Modify: `src/agent_search_gateway/provider_config.py`
- Modify: `src/agent_search_gateway/config.py:718-780,788-912,982-1053,1065-1142`
- Modify: `src/agent_search_gateway/providers/llm/options.py:10-106`
- Modify: `src/agent_search_gateway/providers/agent/options.py:9-30`
- Test: `tests/unit/test_unified_provider_config.py`
- Regression: `tests/unit/test_config_llm.py`、`tests/unit/test_config_agent.py`、`tests/providers/llm/test_options.py`

- [ ] **Step 1: 写一个失败测试**

先写 `test_stage_only_llm_loads_without_becoming_a_search_or_fetch_target`。提供一个只被 `fetch_llm.judge` 引用的 LLM，另一个为公共池服务。两者没有已启用的对外接口。解析阶段引用与激活集合，检查两个名称都需装配，Search 和正文候选为空。

- [ ] **Step 2: 验证失败原因**

```bash
asg_test -v tests/unit/test_unified_provider_config.py::test_stage_only_llm_loads_without_becoming_a_search_or_fetch_target
```

旧引用解析只从 `llm_providers` 查找模型，或把后处理引用错误地当成对外接口开关。

- [ ] **Step 3: 完成最小实现**

```text
自定义 LLM 验证 protocol / api_endpoint，每个启用接口独立构造 LLMInvocation
按原路径读公共池和 judge、content_clean、safety、focus_summary，保留各自策略与完整调用
每个阶段检查专用池或公共池有效。池内按 (provider, model) 检查重复，所有引用必须命中自定义 LLM
active = 至少一项启用 或 名称被任意后处理池引用。阶段调用不继承 .fetch 的模型或参数
固定 antigravity 解析命令、超时、pass_env、三项进程限制，按接口构造可省略模型的 AgentInvocation
```

按相同五步逐例补齐。为 OpenAI Chat Completions、Responses、Anthropic Messages、Gemini Interactions 各写正反例。验证非空模型、保留字段、原有 flags、Anthropic 正整数 `max_tokens`、非法协议组合、池内重复、失效引用、遗漏阶段，单独开启 `.fetch` 不能代替后处理。Agent 拒绝 `harness` 别名方案、HTTP 字段、命令参数注入、不安全模型和任意 `extra_body`。

- [ ] **Step 4: 运行聚焦测试与完整套件**

```bash
asg_verify tests/unit/test_unified_provider_config.py \
  tests/unit/test_config_llm.py \
  tests/unit/test_config_agent.py \
  tests/providers/llm/test_options.py
```

预期新增断言、相邻回归与离线全套均通过。

- [ ] **Step 5: 保持行为重构**

让 `LLM_PROTOCOL_PAIRS`、协议校验器、`is_safe_agent_model` 和 `_fetch_pool` 各有一个实现。保留阶段原有列表下标。

```bash
asg_verify tests/unit/test_unified_provider_config.py::test_stage_only_llm_loads_without_becoming_a_search_or_fetch_target
```

预期本例和离线全套仍通过。

### Task 8: 逐成员核对所有生效接口的连接与认证

**Files:**

- Modify: `src/agent_search_gateway/provider_config.py`
- Modify: `src/agent_search_gateway/config.py:59-136,220-276,331-368,482-605,676-716,912-979`
- Modify: `src/agent_search_gateway/providers/defaults.py:42-365`
- Modify: `src/agent_search_gateway/providers/academic/defaults.py:24-117`
- Test: `tests/unit/test_unified_provider_config.py`
- Regression: `tests/unit/test_config_web_providers.py`、`tests/unit/test_config_academic_providers.py`、`tests/unit/test_config_provider_options.py`、`tests/runtime/test_optional_credentials.py`

- [ ] **Step 1: 写一个失败测试**

先写 `test_invalid_second_credential_fails_before_any_client_is_created`。使用两条启用成员，仅从第二条删除必需端点。走声明和凭证解析，断言错误包含 `providers.<name>.credentials[1]` 及字段名，HTTP 工厂和进程调用均为零。完全停用后换成遇到读取就失败的环境映射。

- [ ] **Step 2: 验证失败原因**

```bash
asg_test -v tests/unit/test_unified_provider_config.py::test_invalid_second_credential_fails_before_any_client_is_created
```

旧校验分散在不同根表与构造函数，部分缺字段只能在运行时发现，路径也指向旧根表。

- [ ] **Step 3: 完成最小实现**

```text
对每项声明先做字段、数值及类型检查，完全停用且未引用则跳过环境读取和限速登记
HTTP 激活时要求非空 credentials 数组，逐成员合成允许的提供商设置与成员覆盖
按实际注册能力核对连接字段、认证必需性和 contact_email_env，调用现有 _resolve_environment_value
分接口校验适用选项，把每个工厂能接受的字段投影给该工厂。拒绝未授权覆盖、未知字段或不兼容传输
对所有有效端点绑定 query 键，按每种传输校验默认值，保留 OA 的 validate_defaults
冻结成员顺序、use_proxy、credential_strategy 以及已验证的值，供后续身份匹配
```

按相同五步逐例补齐。包括 Tinyfish 与 Apify 的 `search_api_url`、`fetch_api_url`，Bright Data 区域设置与逐成员覆盖，arXiv `query_fields`，alphaXiv/Epochal 的 HTTPS 检查，You.com 匿名 MCP 与带 Key REST，公共服务的可选认证，Unpaywall 联系邮箱，LLM 的 URL 与 Key。保留适配器现有必需字段与端点约束，避免把所有注册项的可选字段一律设为必填。覆盖禁用成员静态非法值及未读环境。

- [ ] **Step 4: 运行聚焦测试与完整套件**

```bash
asg_verify tests/unit/test_unified_provider_config.py \
  tests/unit/test_config_web_providers.py \
  tests/unit/test_config_academic_providers.py \
  tests/unit/test_config_provider_options.py \
  tests/runtime/test_optional_credentials.py
```

预期新增断言、相邻回归与离线全套均通过。

- [ ] **Step 5: 保持行为重构**

只抽取相同的字段和数值验证。厂商规则沿用注册回调，未知真实值、原始异常链和服务地址不得进入诊断。

```bash
asg_verify tests/unit/test_unified_provider_config.py::test_invalid_second_credential_fails_before_any_client_is_created
```

预期本例和离线全套仍通过。

### Task 9: 按已解析 Key 的精确值分配不透明引用

**Files:**

- Create: `src/agent_search_gateway/quota.py`
- Modify: `src/agent_search_gateway/config.py:59-136`
- Modify: `src/agent_search_gateway/provider_config.py`
- Create / Test: `tests/unit/test_quota_identity.py`
- Regression: `tests/unit/test_unified_provider_config.py`、`tests/observability/test_redaction.py`

- [ ] **Step 1: 写一个失败测试**

先写 `test_matching_secret_values_share_one_reference_across_names`。按顺序解析 `deepseek` 和 `deepseek_llm`，环境变量、代理、模型、端点均不同，实际值相同。断言 `quota_ref is` 同一对象。单改第二个值的字母大小写，重新解析后分别得到两个引用。

- [ ] **Step 2: 验证失败原因**

```bash
asg_test -v tests/unit/test_quota_identity.py::test_matching_secret_values_share_one_reference_across_names
```

旧 `ResolvedCredential` 没有跨名称的引用，按变量名或 URL 分组也会误判。

- [ ] **Step 3: 完成最小实现**

```text
QuotaRef 用对象身份比较，内部不持有 Key、路径、指纹或地址。ResolvedCredential 上的引用不参与输出
只在一次解析内建立临时字典，索引键为 ("key", api_key.reveal())，不裁剪、不转小写
策略为 (sorted((requests, period_seconds) ...), min_interval_seconds, max_concurrency)
首见时存 (ref, policy, path)，重见时比较所有维度，等价就返回同一 ref
冲突只传递首条路径、本条路径、差异字段，离开敏感局部作用域后再抛 config_error
完成或出错均在 finally 清空临时映射和原始匹配值。认证仍只用 SecretValue
```

按相同五步逐例补齐。覆盖同提供商重复下标、仅后处理引用、同端点异值、经现有凭证验证后的首尾字符差异、排序不同及 `[]` 与省略。三维依次制造值不同、单边缺失、多个同时冲突。拒绝 bool、零、负数、非整数次数或容量、非有限秒数和溢出。验证异常表示、上下文、配置 repr、序列化诊断里没有合成 Key、摘要、索引和地址。

- [ ] **Step 4: 运行聚焦测试与完整套件**

```bash
asg_verify tests/unit/test_quota_identity.py \
  tests/unit/test_unified_provider_config.py \
  tests/observability/test_redaction.py
```

预期新增断言、相邻回归与离线全套均通过。

- [ ] **Step 5: 保持行为重构**

窗口按数值比较，保留重复窗口及输入原顺序用于诊断。限制匹配值的生命周期，运行时只看引用。禁止模块级缓存。

```bash
asg_verify tests/unit/test_quota_identity.py::test_matching_secret_values_share_one_reference_across_names
```

预期本例和离线全套仍通过。

### Task 10: 区分公共匿名服务、自托管实例和本地进程

**Files:**

- Modify: `src/agent_search_gateway/quota.py`
- Modify: `src/agent_search_gateway/provider_config.py`
- Test: `tests/unit/test_quota_identity.py`
- Regression: `tests/runtime/test_optional_credentials.py`、`tests/doctor/test_no_network.py`

- [ ] **Step 1: 写一个失败测试**

先写 `test_instance_path_prefix_is_part_of_the_anonymous_quota`。为 `open_websearch` 配置 `HTTP://EXAMPLE.TEST:80/a/`、`http://example.test/a` 和 `http://example.test/b`。前两项应共享引用，第三项独立。将前两项的并发限制改成不同值后只报告两条路径和维度。

- [ ] **Step 2: 验证失败原因**

```bash
asg_test -v tests/unit/test_quota_identity.py::test_instance_path_prefix_is_part_of_the_anonymous_quota
```

仅按名称会把两个路径合并，直接比较原始地址则会把同一个实例拆开。

- [ ] **Step 3: 完成最小实现**

```text
有已解析 Key 时优先走任务 9。普通匿名服务使用 ("public", 内置名称)
自托管范围使用 ("instance", 规范化实际服务基址)，协议和主机小写，处理默认端口、末尾斜线
保留有效路径的大小写、前缀和非默认端口。无效端口转换成安全字段错误
固定 antigravity 使用单独的进程容量与启动门，和 HTTP 索引隔离
所有同范围的 HTTP 成员共用任务 9 的策略一致性判断
```

按相同五步逐例补齐。覆盖 HTTPS 443、非默认端口、IPv6、变更有效路径、同服务匿名成员与带 Key 成员、不同公共服务以及修改联系邮箱。对匿名成员也做三维冲突和单边遗漏。阻断 DNS、出口查询和外部 I/O，确保身份判定完全本地完成。

- [ ] **Step 4: 运行聚焦测试与完整套件**

```bash
asg_verify tests/unit/test_quota_identity.py \
  tests/runtime/test_optional_credentials.py \
  tests/doctor/test_no_network.py
```

预期新增断言、相邻回归与离线全套均通过。

- [ ] **Step 5: 保持行为重构**

仅在匹配时规范化，适配器仍使用已验证的原始地址。不要让实例地址出现在配额对象或日志中。

```bash
asg_verify tests/unit/test_quota_identity.py::test_instance_path_prefix_is_part_of_the_anonymous_quota
```

预期本例和离线全套仍通过。

## 三、成员装配与选择预算

### Task 11: 让同名原生接口共用游标，不同名称只共享配额

**Files:**

- Modify: `src/agent_search_gateway/runtime.py:131-226,248-319,514-603,634-643`
- Modify: `src/agent_search_gateway/providers/pooled.py:46-236`
- Modify: `src/agent_search_gateway/credential_pool.py:21-26,94-132`
- Modify: `src/agent_search_gateway/providers/contracts.py:60-126`
- Modify: `tests/support/fakes.py:154-175`
- Create / Test: `tests/runtime/test_unified_provider_pools.py`
- Regression: `tests/runtime/test_pooled_providers.py`、`tests/runtime/test_academic_runtime_assembly.py`、`tests/runtime/test_provider_proxy.py`、`tests/runtime/test_runtime_resources.py`

- [ ] **Step 1: 写一个失败测试**

先写 `test_valyu_rotates_web_academic_and_fetch_on_one_cursor`。从任务 8–10 解析的声明构造原生视图，使用两个不同 Key、两个可观测端点。按 Web、Academic、Fetch 顺序调用 Valyu，记录被实际调用的成员，要求 `0,1,0`，核对每次发送自己的请求参数。

- [ ] **Step 2: 验证失败原因**

```bash
asg_test -v tests/runtime/test_unified_provider_pools.py::test_valyu_rotates_web_academic_and_fetch_on_one_cursor
```

旧 `_build_web_providers` 和 `_build_academic_providers` 各建一个池，第二个接口会从 0 开始。

- [ ] **Step 3: 完成最小实现**

```text
每次装配在 _HTTPAssembly 内创建空的 dict[QuotaRef, QuotaState]。未命中才构造一份容量和非空 RateGate
_HTTPAssembly.build_pool 对同一提供商执行一次，未切换的旧调用点同时适配工厂签名。每个下标独立注册客户端，执行器引用本成员的共享门
对原生成员创建 NativeAdapters(web, academic, resolve)，只构造所需适配器，逐工厂投影 options
PooledWebProvider、PooledAcademicProvider、PooledOAResolver 从同一原生池选择对应成员能力，不让工厂构造两套并发门
保持查询预检 validate_members 对每个目标适配器执行。OA 包装仍使用 CachedOAResolver
LLM 池保留 PreparedLLMClient 类型和 first.prepare_request，各接口与后处理共享该客户端视图
```

按相同五步逐例补齐。补 `fill_first` 的 `0` 优先与满额转 `1`、alphaXiv 两接口、不同提供商同值时各自游标独立、同值不同端点的代理/认证/重试和直接连接 TLS。客户端创建后立即登记，工厂中途失败与取消各关闭一次。使用实际 `MockTransport` 验证，按需同步原有直接构造池的测试。

- [ ] **Step 4: 运行聚焦测试与完整套件**

```bash
asg_verify tests/runtime/test_unified_provider_pools.py \
  tests/runtime/test_pooled_providers.py \
  tests/runtime/test_academic_runtime_assembly.py \
  tests/runtime/test_provider_proxy.py \
  tests/runtime/test_runtime_resources.py
```

预期新增断言、相邻回归与离线全套均通过。

- [ ] **Step 5: 保持行为重构**

保留 `CredentialPool[A]` 的泛型和调度职责。用小型类型化访问函数从 `NativeAdapters` 取成员，避免将所有适配器降为 `Any`，不在池内分支判断厂商。

```bash
asg_verify tests/runtime/test_unified_provider_pools.py::test_valyu_rotates_web_academic_and_fetch_on_one_cursor
```

预期本例和离线全套仍通过。

### Task 12: 验证选择、首次发送和回退只使用各自应有的预算

**Files:**

- Modify: `src/agent_search_gateway/credential_pool.py:114-274`
- Modify: `src/agent_search_gateway/rate_limit.py:129-194`
- Modify: `src/agent_search_gateway/providers/http.py:944-996`
- Modify: `src/agent_search_gateway/providers/academic/alphaxiv.py:245-281`
- Test: `tests/runtime/test_unified_provider_pools.py`
- Regression: `tests/runtime/test_credential_pool.py`、`tests/runtime/test_rate_gate.py`、`tests/providers/test_bounded_http_executor.py`、`tests/providers/academic/test_alphaxiv.py`

- [ ] **Step 1: 写一个失败测试**

先写 `test_shared_quota_race_spends_only_the_remaining_selection_budget`。两个池由配置装配为同一范围，等待预算 5 秒。先让容量被占 3 秒，在预约和首次发送之间通过屏障让同范围另一项先用掉最后一个窗口名额，尚需等 4 秒。将并发上限定为 2，起初两个名额都被占用。第 3 秒两个名额都释放，另一调用抢先发送，避免无法发生的竞争。

- [ ] **Step 2: 验证失败原因**

```bash
asg_test -v tests/runtime/test_unified_provider_pools.py::test_shared_quota_race_spends_only_the_remaining_selection_budget
```

各建一份门或重置预算会导致第 3 秒误发或第 7 秒才结束。预期第 5 秒 `rate_limit_wait_timeout` 且没有新发送。

- [ ] **Step 3: 完成最小实现**

```text
选择时只预览。全部不可用则等待最早释放时间、容量条件或剩余预算，唤醒后重扫
在取得容量后才推进 round_robin，fill_first 从头开始。attempted 只记本池实际使用过的下标
invoke 将同一 SelectionBudget 绑定到首次匹配的任务和门。显式子任务交接沿用 transfer_initial_rate_budget
permit 在锁内重查，只消费一次初始预算。后续 HTTP 尝试和分支仍逐次申请且有独立等待边界
只有成员操作抛 ExecutionFailure 时才在同池回退。后续纯等待超时保留先前实际失败及等待诊断
```

按相同五步逐例补齐。在并发 1 下跨退避、重试、取消和并行分支观察逻辑峰值。每秒一发的两个子请求分别在 0 和 1 发送，下一逻辑操作等两者收束。覆盖重复 Key 下标不能绕过冷却、另一个 Key 可先发送、超时不移除冷却、输入或取消不回退、等待者与子任务全部回收。

- [ ] **Step 4: 运行聚焦测试与完整套件**

```bash
asg_verify tests/runtime/test_unified_provider_pools.py \
  tests/runtime/test_credential_pool.py \
  tests/runtime/test_rate_gate.py \
  tests/providers/test_bounded_http_executor.py \
  tests/providers/academic/test_alphaxiv.py
```

预期新增断言、相邻回归与离线全套均通过。

- [ ] **Step 5: 保持行为重构**

区分普通子任务继承的上下文与显式交接，保留原有 alphaXiv 分支选择。已有预算路径满足断言时仅保留回归。

```bash
asg_verify tests/runtime/test_unified_provider_pools.py::test_shared_quota_race_spends_only_the_remaining_selection_budget
```

预期本例和离线全套仍通过。

## 四、生成式 Fetch 和进程预约

### Task 13: 把 Fetch 预约的消费权交给选中的提供商

**Files:**

- Modify: `src/agent_search_gateway/providers/contracts.py:75-100`
- Modify: `src/agent_search_gateway/providers/pooled.py:137-205`
- Modify: `src/agent_search_gateway/scheduler/fetch.py:24-29,54-205`
- Test: `tests/scheduler/test_fetch_capacity.py`
- Regression: `tests/scheduler/test_fetch_outcomes.py`、`tests/runtime/test_pooled_providers.py`

- [ ] **Step 1: 写一个失败测试**

先写 `test_scheduler_releases_an_opaque_non_web_reservation`。用只有异步 `release()` 的非 Web 预约通过实际调度器，记录原提供商消费的对象。令操作在交接时取消，再用下一请求证明容量可用。增加真实的同 Key 跨池误用负例。 在测试中把这个实现赋给显式标注的 `ReservableFetchProvider`，让类型检查真实地触达协议。

- [ ] **Step 2: 验证失败原因**

```bash
asg_test -v tests/scheduler/test_fetch_capacity.py::test_scheduler_releases_an_opaque_non_web_reservation
uv run --locked --extra mcp mypy src tests scripts
```

现有协议和调度器硬编码 `CredentialReservation[WebAdapter]`。若运行路径本已能透传，先用 `mypy` 的具体协议不兼容和跨池拒绝断言定位差异。

- [ ] **Step 3: 完成最小实现**

```text
定义 FetchReservation(Protocol)，仅声明 async release() -> None
ReservableFetchProvider.try_reserve_fetch() -> FetchReservation | None
fetch_reserved(url, first: FetchReservation, budget: SelectionBudget, *, effective_options=...) 由实现检查具体归属
原生视图向 CredentialPool.invoke 传入同一 first 和 budget，不能重新选第一个成员
_select_available_provider 与 _attempt 仅传递预约，最外层 finally 仍幂等释放未交接的名额
```

按相同五步逐例补齐。保持 `wait_fetch_available(budget)` 和每候选独立预算。首选忙时直接尝试就绪者，全部忙时等待最早可用者，只有超时项退出。覆盖迟到唤醒、取消落败观察任务、准备失败、重复消费与异常清理。执行 `uv run --locked --extra mcp mypy src tests scripts`，不能靠缩窄子类参数或无条件强转过关。

- [ ] **Step 4: 运行聚焦测试与完整套件**

```bash
asg_verify tests/scheduler/test_fetch_capacity.py \
  tests/scheduler/test_fetch_outcomes.py \
  tests/runtime/test_pooled_providers.py
uv run --locked --extra mcp mypy src tests scripts
```

预期新增断言、相邻回归与离线全套均通过。

- [ ] **Step 5: 保持行为重构**

将具体类型和所有者检查留在提供商或池边界。测试替身遵守相同最小协议，调度器不得读取成员、游标或 Key。

```bash
asg_verify tests/scheduler/test_fetch_capacity.py::test_scheduler_releases_an_opaque_non_web_reservation
```

预期本例和离线全套仍通过。

### Task 14: 给两种文本后端定义同一份正文模板

**Files:**

- Create: `src/agent_search_gateway/fetch_content_parser.py`
- Modify: `src/agent_search_gateway/llm/prompts.py:46-70`
- Modify: `src/agent_search_gateway/scheduler/fetch.py:181-243`
- Create / Test: `tests/unit/test_fetch_content_parser.py`
- Regression: `tests/scheduler/test_fetch_outcomes.py`、`tests/unit/test_llm_search_parser.py`

- [ ] **Step 1: 写一个失败测试**

先写 `test_content_keeps_all_markdown_after_the_first_line`。给解析器喂入首行 `## Content`、段落、二级标题、列表、代码缩进、链接和尾随换行。断言 `raw_content == content ==` 去掉第一行及其换行后的完整原文。检查提示词只含正文任务和目标 URL。

- [ ] **Step 2: 验证失败原因**

```bash
asg_test -v tests/unit/test_fetch_content_parser.py::test_content_keeps_all_markdown_after_the_first_line
```

现有 Web 解析器只认识 `## Result`，无法交付保留内部标题的正文或区别不可用和格式错误。

- [ ] **Step 3: 完成最小实现**

```text
fetch_content_messages(url) 生成固定指令和目标 URL，不接收 focus，两个后端复用
parse_fetch_markdown(text) 先精确匹配独立的 ## Unavailable，允许末尾换行，命中抛 FetchUnavailable
否则只拆首行，要求精确的 ## Content 和非空白正文，失败抛不含原文的 ParserFailure
返回 URLFetchCandidate(raw_content=body, content=body)，只用 strip 检查是否空白
FetchScheduler._attempt 在普通异常前捕获 FetchUnavailable，直接产生 semantic_failure，不运行 Judge
```

按相同五步逐例补齐。分别验证空响应、错误标题、空正文、带前导空格、不可用标记附带说明，以及正文内出现同样的标题。用后续成功候选证明首个标记不直接写缓存。格式失败只走执行失败路径，不能把上游错误页面送给 Judge。

- [ ] **Step 4: 运行聚焦测试与完整套件**

```bash
asg_verify tests/unit/test_fetch_content_parser.py \
  tests/scheduler/test_fetch_outcomes.py \
  tests/unit/test_llm_search_parser.py
```

预期新增断言、相邻回归与离线全套均通过。

- [ ] **Step 5: 保持行为重构**

保持解析器纯函数。让 `FetchUnavailable` 独立于 `ExecutionFailure`，不新增公开错误码或检查真实浏览行为。

```bash
asg_verify tests/unit/test_fetch_content_parser.py::test_content_keeps_all_markdown_after_the_first_line
```

预期本例和离线全套仍通过。

### Task 15: 让 LLM 使用原预约生成正文，先释放再解析

**Files:**

- Create: `src/agent_search_gateway/providers/generated_fetch.py`
- Modify: `src/agent_search_gateway/providers/llm/options.py:55-106`
- Modify: `src/agent_search_gateway/providers/pooled.py:237-301`
- Modify: `src/agent_search_gateway/provider_options.py:178-214,347-381`
- Modify: `src/agent_search_gateway/scheduler/fetch.py:49-58,181-227`
- Modify: `src/agent_search_gateway/providers/contracts.py:158-185`
- Create / Test: `tests/runtime/test_generated_fetch.py`
- Regression: `tests/providers/llm/test_options.py`、`tests/runtime/test_pooled_providers.py`、`tests/scheduler/test_fetch_capacity.py`、`tests/orchestrators/test_provider_options.py`

- [ ] **Step 1: 写一个失败测试**

先写 `test_llm_fetch_does_not_reacquire_the_reserved_slot`。以 `max_concurrency = 1` 调度真实 `PooledLLMClient`，模型有两条成员。让第一条返回格式错误的非空文本，第二条可成功。要求首条仅发送一次，第二条未发送，交给下一正文提供商。合法对照中 Judge 可以立即取得同一名额。

- [ ] **Step 2: 验证失败原因**

```bash
asg_test -v tests/runtime/test_generated_fetch.py::test_llm_fetch_does_not_reacquire_the_reserved_slot
```

直接在 `fetch_reserved` 内调用 `complete_text` 会二次预约。若解析在成员操作内进行，错误模板又会触发第二条凭证。

- [ ] **Step 3: 完成最小实现**

```text
LLMFetchProvider 实现 ReservableFetchProvider 和 OptionPreparer，try_reserve_fetch / wait_fetch_available 委托同一个 LLM 客户端
prepare_options 对 options[name] 这个参数映射与 .fetch.extra_body 做独立合并，走协议、保护字段与隐私校验
把合并后的参数快照放入 PreparedOptions.values，保留 private，拒绝改写 model、interface 或网关控制字段。options[name] 直接给参数，沿用原生映射形状
按 URL 生成 messages，按固定 .fetch.model 创建本次 LLMInvocation，prepare_request 一次
由客户端提供的窄化步骤核对 first 的归属并取回 CredentialReservation[PreparedLLMClient]，再 await complete_text_reserved(invocation, messages, prepared, first=first, budget=budget)
成员退出释放后再 parse_fetch_markdown。交接前失败也释放原预约，输入准备错误不得触发换 Key
```

按相同五步逐例补齐。覆盖协议允许参数、`false`、`0`、嵌套 `null`、数组替换、拒绝 model、interface、认证、端点、命令和限速字段。参数错误在读取缓存或发送前拒绝。测试同一响应在网络层失败仍按池内规则回退，已生成的错误 Markdown 只触发提供商级回退。对齐四协议请求体字节预算和私有选项。

- [ ] **Step 4: 运行聚焦测试与完整套件**

```bash
asg_verify tests/runtime/test_generated_fetch.py \
  tests/providers/llm/test_options.py \
  tests/runtime/test_pooled_providers.py \
  tests/scheduler/test_fetch_capacity.py \
  tests/orchestrators/test_provider_options.py
```

预期新增断言、相邻回归与离线全套均通过。

- [ ] **Step 5: 保持行为重构**

复用 `prepare_llm_invocation`、`prepare_selected_options` 及已有协议客户端。保留直接 `fetch` 与 `fetch_reserved` 签名的一致性，不修改后处理模型。

```bash
asg_verify tests/runtime/test_generated_fetch.py::test_llm_fetch_does_not_reacquire_the_reserved_slot
```

预期本例和离线全套仍通过。

### Task 16: 让 Antigravity 三个接口共用一次启动许可与进程名额

**Files:**

- Create: `src/agent_search_gateway/providers/agent/runner.py`
- Modify: `src/agent_search_gateway/providers/generated_fetch.py`
- Modify: `src/agent_search_gateway/providers/agent/antigravity_cli.py:276-321,334-365,430-468`
- Modify: `src/agent_search_gateway/runtime.py:605-631`
- Modify: `src/agent_search_gateway/llm/stages.py:129-148`
- Test: `tests/runtime/test_agent_runtime_assembly.py`
- Regression: `tests/providers/agent/test_antigravity_cli.py`、`tests/providers/agent/test_antigravity_lifecycle.py`、`tests/daemon/test_agent_shutdown.py`、`tests/runtime/test_generated_fetch.py`

- [ ] **Step 1: 写一个失败测试**

先写 `test_antigravity_fetch_consumes_the_same_slot_as_both_search_interfaces`。通过假 `agy` 启动一个暂挂的 Web 调用，同时提交 Academic 与 Fetch。设置容量 1 和启动间隔，依次释放。记录每次 `exec` 的时刻、参数和活动进程数。并发 HTTP 429 不得推迟进程启动。

- [ ] **Step 2: 验证失败原因**

```bash
asg_test -v tests/runtime/test_agent_runtime_assembly.py::test_antigravity_fetch_consumes_the_same_slot_as_both_search_interfaces
```

原运行器只接受普通调用，`quota.lease()` 会在 Fetch 已预约时再获取同一名额，且只有 Web 有可用入口。

- [ ] **Step 3: 完成最小实现**

```text
每个 Runtime 构造一个 AntigravityRunner，共享固定名称的容量与启动 RateGate
普通调用与 Fetch 复用同一执行路径。Fetch 暴露就绪预览、预算等待及可核对所有者的单次进程预约
消费预约时将已获得的租约保持至进程清理完成，传给 run_antigravity 的 quota 为 None，跳过内部再次获取
沿用 _prepare_prompt、_curated_environment，向 launch 传入带剩余预算的 acquire_rate_permit
在 create_subprocess_exec 前只计一次启动。复用超时和进程组回收，退出后释放名额
AgentFetchProvider 使用 fetch_content_messages 和未裁剪的响应，释放后调用 parse_fetch_markdown
```

按相同五步逐例补齐。覆盖默认模型和逐接口模型、命令路径、登录失败、非零退出、空文本、传参字节上限、`pass_env` 白名单、启动等待超时及取消。拒绝所有 Agent Fetch 参数覆盖。用进程失败与 HTTP 冷却双向隔离对照。保留各自的 `timeout_seconds` 与已有硬超时余量。

- [ ] **Step 4: 运行聚焦测试与完整套件**

```bash
asg_verify tests/runtime/test_agent_runtime_assembly.py \
  tests/providers/agent/test_antigravity_cli.py \
  tests/providers/agent/test_antigravity_lifecycle.py \
  tests/daemon/test_agent_shutdown.py \
  tests/runtime/test_generated_fetch.py
```

预期新增断言、相邻回归与离线全套均通过。

- [ ] **Step 5: 保持行为重构**

不要为每个接口创建一个运行器。复用 `run_antigravity` 的启动和回收路径，避免令 `LLMStages._agent_markdown` 的 `strip()` 破坏正文。

```bash
asg_verify tests/runtime/test_agent_runtime_assembly.py::test_antigravity_fetch_consumes_the_same_slot_as_both_search_interfaces
```

预期本例和离线全套仍通过。

## 五、Search 接口、文本生成与聚合

### Task 17: 从已核对的父版本恢复论文块语法

**Files:**

- Create: `src/agent_search_gateway/paper_search_parser.py`
- Modify: `src/agent_search_gateway/llm/prompts.py:57-69`
- Create / Test: `tests/unit/test_paper_search_parser.py`
- Regression: `tests/unit/test_llm_stages.py`、`tests/unit/test_llm_search_parser.py`、`tests/academic/test_identifier_normalization.py`

- [ ] **Step 1: 写一个失败测试**

先写 `test_paper_block_preserves_generated_source_kind`。先用 `git rev-parse --short 07f81cb^` 核对 `6fae8bd`。从该版本 `tests/unit/test_paper_search_parser.py` 取一个完整 16 行论文块，分别令来源为 `llm`、`agent`。检查 `PaperSearchHit.source`、字段、标识符、日期及 URL。

- [ ] **Step 2: 验证失败原因**

```bash
asg_test -v tests/unit/test_paper_search_parser.py::test_paper_block_preserves_generated_source_kind
```

当前版本删除了论文专用文本解析器，Web 解析器会拒绝论文，不能保留生成来源。

- [ ] **Step 3: 完成最小实现**

```text
先查历史测试和需求，再逐个恢复行为。用 git show 只读查看下列三个历史对象
6fae8bd:tests/unit/test_paper_search_parser.py
6fae8bd:src/agent_search_gateway/paper_search_parser.py
6fae8bd:src/agent_search_gateway/llm/prompts.py 中的 llm_paper_search_messages(prompt)
恢复 parse_paper_markdown(markdown, *, provider, source_kind) -> list[PaperSearchHit]
按原语法构造 llm:<name> 或 agent:antigravity，适配现有导入，保留现有 Web 与后处理提示词
```

按相同五步逐例补齐。分次恢复多块、可省略值、次序、作者与主题、DOI、arXiv、日期、落地页和 PDF、引用次数、开放获取状态及许可的拒绝或过滤样例。错误中不得带模型原文。对照 `6fae8bd:tests/unit/test_llm_paper_stage.py` 检查模板字段次序。提示词测试放入 `tests/unit/test_llm_stages.py`。

- [ ] **Step 4: 运行聚焦测试与完整套件**

```bash
asg_verify tests/unit/test_paper_search_parser.py \
  tests/unit/test_llm_stages.py \
  tests/unit/test_llm_search_parser.py \
  tests/academic/test_identifier_normalization.py
```

预期新增断言、相邻回归与离线全套均通过。

- [ ] **Step 5: 保持行为重构**

仅取回需要的解析和模板行为，不整文件覆盖当前 `prompts.py`，不恢复旧命令、`scope` 或独立论文工具。

```bash
asg_verify tests/unit/test_paper_search_parser.py::test_paper_block_preserves_generated_source_kind
```

预期本例和离线全套仍通过。

### Task 18: 切换到按名称、条目、接口选择的公开请求

**Files:**

- Modify: `src/agent_search_gateway/models.py:128-139`
- Modify: `src/agent_search_gateway/search_request.py:9-80`
- Modify: `src/agent_search_gateway/protocol.py:34-83,126-158`
- Modify: `src/agent_search_gateway/cli.py:80-160`
- Modify: `src/agent_search_gateway/mcp/server.py:25-63,89-114`
- Modify: `src/agent_search_gateway/orchestrators/search_plan.py:17-98,132-234`
- Modify: `src/agent_search_gateway/orchestrators/search.py:118-147,228-238,299-304`
- Modify: `src/agent_search_gateway/runtime.py:322-348`
- Modify: `src/agent_search_gateway/daemon.py:82-99`
- Modify: `src/agent_search_gateway/observability.py:387-428`
- Docs: `README.md:12-1549`
- Docs: `docs/public-interface.md:5-493`
- Docs: `docs/site/index.html:159-185`
- Modify: `config.example.toml:11-18,609-614`
- Test: `tests/orchestrators/test_search_plan.py`
- Regression: `tests/unit/test_search_request_selectors.py`、`tests/unit/test_search_request.py`、`tests/unit/test_protocol_codec.py`、`tests/cli/test_cli.py`、`tests/mcp/test_adapter.py`、`tests/mcp/test_server.py`、`tests/docs/test_installation_contract.py`

- [ ] **Step 1: 写一个失败测试**

先写 `test_explicit_valyu_web_claims_the_entire_name`。构造 Valyu 双接口和另一提供商。请求 `{"valyu":[{"interface":"web"}]}` 并设 `include_others=true`。检查显式 Web 执行一次、Valyu Academic 为零，其他提供商仍执行。随后把该条目改成 `[{}, {"interface":"web"}]`，检查按条目展开。

- [ ] **Step 2: 验证失败原因**

```bash
asg_test -v tests/orchestrators/test_search_plan.py::test_explicit_valyu_web_claims_the_entire_name
```

旧解析器拒绝 `interface`。旧选择器按 family 和 alias 匹配，按接口补默认值且先遍历接口，会多发或打乱数组次序。

- [ ] **Step 3: 完成最小实现**

```text
在 SearchEntry 末尾增加可省略的 interface，保留既有位置参数。MCP _SearchEntry 用 Literal，socket _entry_payload 只序列化出现的字段
parse_search_request 拒绝任何冒号、空名、空映射、空数组、额外字段和显式 null，保留省略、[{}] 和 false 的区别
将 SearchKey 定为 (provider, interface)，build_catalog 按提供商顺序生成 keys，类型化映射区分原生、LLM 与 Agent
prepare_plan 按目录映射成员判断后端，先保留各自已有的执行路径。先检查所有显式名称和接口。claimed 为原请求完整名称集合，不能从可执行调用倒推
for name in 声明顺序 → for ordinal, entry in 该名称的条目 → for interface in (web, academic)
已点名只取原数组。未点名仅在省略 providers 或 include_others 为真时取一个空条目
精准限定或展开已启用接口，保留原 ordinal。更新日志及 OptionPrivacy 的全部键访问，移除前缀和重叠选择逻辑
```

按相同五步逐例补齐。每轮先写一个失败用例，依次跑请求解析、编解码、目录选择、CLI 和 MCP。迁移文末清单中的选择器正例和文档请求片段，更新 `tests/unit/test_search_request_selectors.py` 的字段清单，保留冻结性。将四类旧前缀、内含冒号、`fetch`、`resolve`、纯 Fetch、禁用目标、未知名称和错误类型改为拒绝用例。旧同名 LLM/Agent 夹具改用不同名称。客户端与服务端一起更新，非法新字段不能从 socket 帧静默丢失。现有只传单个生成调用的内部构造点显式绑定 Web。

- [ ] **Step 4: 运行聚焦测试与完整套件**

```bash
asg_verify tests/orchestrators/test_search_plan.py \
  tests/unit/test_search_request_selectors.py \
  tests/unit/test_search_request.py \
  tests/unit/test_protocol_codec.py \
  tests/cli/test_cli.py \
  tests/mcp/test_adapter.py \
  tests/mcp/test_server.py \
  tests/docs/test_installation_contract.py
```

预期新增断言、相邻回归与离线全套均通过。

- [ ] **Step 5: 保持行为重构**

清除 `.family`、`.alias` 和拼接前缀的权限判断。保留内部论文来源前缀。确认公开 schema、帮助、JSON 帧和测试中的字段名完全一致。

```bash
asg_verify tests/orchestrators/test_search_plan.py::test_explicit_valyu_web_claims_the_entire_name
```

预期本例和离线全套仍通过。

### Task 19: 把生成式 Search 按接口预检并分派到正确的文本解析器

**Files:**

- Modify: `src/agent_search_gateway/orchestrators/search_plan.py:100-131,153-234`
- Modify: `src/agent_search_gateway/orchestrators/search.py:265-380`
- Modify: `src/agent_search_gateway/llm/stages.py:118-183`
- Modify: `src/agent_search_gateway/providers/llm/options.py:55-106`
- Modify: `src/agent_search_gateway/providers/agent/options.py:18-30`
- Modify: `src/agent_search_gateway/providers/pooled.py:65-105`
- Modify: `src/agent_search_gateway/provider_options.py:347-435`
- Test: `tests/orchestrators/test_unified_search.py`
- Regression: `tests/orchestrators/test_agent_search.py`、`tests/orchestrators/test_llm_search.py`、`tests/orchestrators/test_provider_options.py`、`tests/providers/test_search_input_matrix.py`、`tests/unit/test_input_limits.py`

- [ ] **Step 1: 写一个失败测试**

先写 `test_generated_academic_uses_its_own_model_and_never_falls_back_to_web`。给同一个自定义 LLM 配置两种模型，分别绑定 Web 与 Academic。只传 `question`，记录两个请求体并倒序响应。先让 Academic 收到合法论文，再用一个合法 `## Result` 作为它的非法回答。检查 Web 成功不受影响，Academic 不会被降级或重发。

- [ ] **Step 2: 验证失败原因**

```bash
asg_test -v tests/orchestrators/test_unified_search.py::test_generated_academic_uses_its_own_model_and_never_falls_back_to_web
```

现有 `_run_text_web_pipeline` 对所有文本调用都使用 `llm_search_messages` 和 `parse_search_markdown`，无法产生生成式 `PaperBatch`。

- [ ] **Step 3: 完成最小实现**

```text
SearchCatalog.llms / agents 由 SearchKey 映射到该接口自己的 invocation，protocols 按相同键取值
prepare_plan 先复制并合并每个展开目标的字段，验证后再绑定输入。对象递归合并，数组和标量整体替换
原生按原有 binder 与所有成员校验，拒绝 model。LLM 按协议合并，Agent 只接受安全的顶层 model
仅输入不足进入 skipped。非法覆盖整批 bad_request，所有输入缺失 empty_query，全部跳过 no_search_providers
所有项预检完毕才 _collect_calls。LLMCall / AgentCall 依据 key.interface 选消息，沿用既有字节限制和传输
web → llm_search_messages → parse_search_markdown → WebBatch
academic → llm_paper_search_messages → parse_paper_markdown(..., provider=key.provider, source_kind=kind) → PaperBatch
成员操作返回后才解析。单次 ExecutionFailure 只生成对应的 CallFailure，取消按原路径传播
```

按相同五步逐例补齐。两种后端交叉覆盖模型与独立默认参数、前一条目不污染下一次调用、正文或后处理。测试 arXiv 只收问题、LLM/Agent 只有关键词、原生同时有两类输入，以及某一目标独有的非法覆盖，即使该目标缺输入也必须先拒绝。保持 `false`、`0`、可用嵌套 `null`、受保护字段、URL 长度和传输限制。最后一项非法时检查零发送、零进程、游标不变、没有结果文件。

- [ ] **Step 4: 运行聚焦测试与完整套件**

```bash
asg_verify tests/orchestrators/test_unified_search.py \
  tests/orchestrators/test_agent_search.py \
  tests/orchestrators/test_llm_search.py \
  tests/orchestrators/test_provider_options.py \
  tests/providers/test_search_input_matrix.py \
  tests/unit/test_input_limits.py
```

预期新增断言、相邻回归与离线全套均通过。

- [ ] **Step 5: 保持行为重构**

让原生、LLM、Agent 共用选择和顺序，协议参数检查仍归各自适配器。不要把业务格式错误送入 HTTP 或凭证重试。

```bash
asg_verify tests/orchestrators/test_unified_search.py::test_generated_academic_uses_its_own_model_and_never_falls_back_to_web
```

预期本例和离线全套仍通过。

### Task 20: 用真实生成批次验证论文聚合、正文保留和原子发布

**Files:**

- Modify: `src/agent_search_gateway/orchestrators/search.py:134-227,381-526`
- Modify: `src/agent_search_gateway/orchestrators/paper.py:20-91`
- Modify: `src/agent_search_gateway/academic/aggregator.py:93-123,264-275`
- Modify: `src/agent_search_gateway/academic/cached_resolver.py:16-71`
- Modify: `src/agent_search_gateway/result_writer.py:129-167`
- Modify: `src/agent_search_gateway/url_store.py:39-103`
- Test: `tests/orchestrators/test_paper_search_pipeline.py`
- Regression: `tests/orchestrators/test_keyword_search_state.py`、`tests/academic/test_paper_aggregator_identity.py`、`tests/academic/test_paper_aggregator_merge.py`、`tests/academic/test_cached_oa_resolver.py`、`tests/academic/test_oa_enrichment_concurrency.py`、`tests/unit/test_result_writer.py`

- [ ] **Step 1: 写一个失败测试**

先写 `test_generated_paper_cannot_displace_native_metadata_or_cached_web_body`。原生论文、生成论文和含正文网页共享落地页，论文 DOI 一致。让生成结果先到而原生最后到。只准发布一条合并论文，选用原生优先字段，并能从相同 URL 的缓存取得网页正文。另保留一条独立 Web 行来断言顺序。

- [ ] **Step 2: 验证失败原因**

```bash
asg_test -v tests/orchestrators/test_paper_search_pipeline.py::test_generated_paper_cannot_displace_native_metadata_or_cached_web_body
```

只考虑原生论文的批次或错误地把生成来源加入原生优先表，会丢失论文来源、错误覆盖原生字段或重复发布页面。

- [ ] **Step 3: 完成最小实现**

```text
先按计划顺序收集完成批次，网页整批暂存校验后 _admit_web_hits，重复 URL 仍可贡献正文
所有 PaperBatch 一起进入 finalize_paper_hits。PaperAggregator 的优先表只传已启用原生 Academic 名称
保留强标识冲突规则、原生优先与生成前缀。按 DOI 条件复用 CachedOAResolver，成功或正常无匹配才缓存
论文落地页仅从网页输出中去重。保留 URLStore 已接收正文和终态，PDF 只作元数据
write_mixed_results 按 web 后 paper 写入，失败只清理本次创建的未完成文件
```

按相同五步逐例补齐。单个超时、进程失败或非法批次不影响其他成功。合法空批次加失败批次发布零字节文件，仅失败返回 `all_providers_failed` 且无文件。并发同 DOI 合并，一位等待者取消不取消他人。OA 超时或限速保留论文，下次能重试。覆盖强 ID 冲突、源内顺序、网页重定向、写入、序列化、关闭和文件冲突，既有文件及已提交 URL/DOI 状态不回滚。

- [ ] **Step 4: 运行聚焦测试与完整套件**

```bash
asg_verify tests/orchestrators/test_paper_search_pipeline.py \
  tests/orchestrators/test_keyword_search_state.py \
  tests/academic/test_paper_aggregator_identity.py \
  tests/academic/test_paper_aggregator_merge.py \
  tests/academic/test_cached_oa_resolver.py \
  tests/academic/test_oa_enrichment_concurrency.py \
  tests/unit/test_result_writer.py
```

预期新增断言、相邻回归与离线全套均通过。

- [ ] **Step 5: 保持行为重构**

聚合、缓存与写入器已有的行为只需用新增来源做回归。不增加第二轮排名、第二个聚合器或 PDF 抓取。

```bash
asg_verify tests/orchestrators/test_paper_search_pipeline.py::test_generated_paper_cannot_displace_native_metadata_or_cached_web_body
```

预期本例和离线全套仍通过。

## 六、对外切换与完整工作流

### Task 21: 一次切换配置入口、运行时装配、doctor 和安装模板

**Files:**

- Modify: `src/agent_search_gateway/config.py:1178-1214,370-449,606-717,912-1053,1065-1142`
- Modify: `src/agent_search_gateway/provider_config.py`
- Modify: `src/agent_search_gateway/runtime.py:322-644`
- Modify: `src/agent_search_gateway/daemon.py:142-180,233-289`
- Modify: `src/agent_search_gateway/doctor.py:215-299`
- Modify: `config.example.toml:1-710`
- Modify: `config.youcom-free.fragment.toml:1-11`
- Docs: `README.md:72-105`
- Modify: `tests/support/template_config.py:17-190`
- Docs: `docs/public-interface.md:5-493`
- Docs: `docs/provider-rate-limits.md:1-209`
- Docs: `docs/youcom-free-mcp.md:6-126`
- Modify: `tests/support/unified_search.py:121-178`
- Test: `tests/doctor/test_config.py`
- Regression: `tests/doctor/test_credential_limits.py`、`tests/doctor/test_independence.py`、`tests/doctor/test_open_websearch_health.py`、`tests/runtime/test_runtime_assembly.py`、`tests/runtime/test_runtime_resources.py`、`tests/docs/test_documented_config.py`、`tests/docs/test_installation_template.py`

- [ ] **Step 1: 写一个失败测试**

先写 `test_doctor_and_start_reject_each_legacy_root_without_rewriting`。在合法的新配置旁先添加空 `[web_providers]`。用临时目录分别执行 `run_doctor` 和 `ForegroundDaemon.start`，检查均为安全的配置失败，指出旧表和迁移目标。比较前后文件字节，断言没有创建业务客户端、进程或改动另一个运行实例。

- [ ] **Step 2: 验证失败原因**

```bash
asg_test -v tests/doctor/test_config.py::test_doctor_and_start_reject_each_legacy_root_without_rewriting
```

旧入口仍接受旧根表或先报缺少后处理模型，无法给出正确迁移路径。架构 §6.1 的新配置也无法经旧入口装配。

- [ ] **Step 3: 完成最小实现**

```text
load_toml 保留重复键、语法、递归、读文件和解码错误的安全映射
resolve_config 先按键存在性拒绝五个旧根表及混用，调用 resolve_providers 后装入唯一 ResolvedConfig，保留 retry 和 input_limits
Runtime.build 按 providers 声明顺序装配活动成员，计算直连 SSL 需求，传给任务 11 的单次装配
将接口视图按声明顺序写进 SearchCatalog。fetch_order 依次绑定原生、LLM、Agent，复用同一批客户端与运行器
fetch_llm.public_pool 与四个阶段池供 FetchLLMScheduler，保留独立模型游标。只装配启用的内部 OA
daemon 用所有活动成员的 api_key 与 contact_email 初始化已有脱敏器，构造后再接单
doctor 共用相同解析，按名称、接口和下标展示策略。保留目录与 open_websearch 独立健康检查，不建业务池
同一变更迁移模板、安装校验代码及文末清单中的配置正例。删除旧根表解析和旧分组拼接路径
```

按相同五步逐例补齐。每次只添加一种旧根表，遍历 `web_providers`、`academic_providers`、`oa_resolvers`、`llm_providers`、`agent_providers`。另测同时出现多个、无效 UTF-8、重复键、禁用引用、同 Key 冲突、缺字段和健康检查超时。让架构 §6.1 原文、默认配置、替换 You.com 片段的完整配置分别通过实际加载和装配。验证 doctor 不耗在线额度，状态、停止和启动失败边界不变。

- [ ] **Step 4: 运行聚焦测试与完整套件**

```bash
asg_verify tests/doctor/test_config.py \
  tests/doctor/test_credential_limits.py \
  tests/doctor/test_independence.py \
  tests/doctor/test_open_websearch_health.py \
  tests/runtime/test_runtime_assembly.py \
  tests/runtime/test_runtime_resources.py \
  tests/docs/test_documented_config.py \
  tests/docs/test_installation_template.py
```

预期新增断言、相邻回归与离线全套均通过。

- [ ] **Step 5: 保持行为重构**

先将各调用者的测试输入移到统一格式，再删除未被引用的分类解析器和重复类型。保留注册表注入点、已有 `retry`、`input_limits`、`fetch_llm` 与独立健康检查。切换时一并更新现行文档的配置块，任务 28 复核迁移与费用解释。

```bash
asg_verify tests/doctor/test_config.py::test_doctor_and_start_reject_each_legacy_root_without_rewriting
```

预期本例和离线全套仍通过。

### Task 22: 从两份环境变量证明真实请求共享窗口与重试边界

**Files:**

- Create: `tests/support/unified_quotas.py`
- Modify: `src/agent_search_gateway/runtime.py:168-226,382-475`
- Modify: `src/agent_search_gateway/credential_pool.py:114-274`
- Modify: `src/agent_search_gateway/providers/http.py:534-617`
- Modify: `tests/acceptance/test_credential_pool_fetch_state.py:201-291,522-626`
- Modify: `tests/mcp/test_shared_daemon.py:851-876`
- Test: `tests/runtime/test_runtime_assembly.py`
- Regression: `tests/runtime/test_unified_provider_pools.py`、`tests/runtime/test_optional_credentials.py`、`tests/providers/academic/test_alphaxiv.py`、`tests/providers/web/test_epochal.py`、`tests/acceptance/test_credential_pool_fetch_state.py`

- [ ] **Step 1: 写一个失败测试**

先写 `test_separate_env_names_with_equal_keys_share_physical_sends`。从真实 TOML、合成环境和 `Runtime.build` 创建 A 内置 DeepSeek、B 自定义 LLM、C 独立 Key。A、B 均设置 2 次/10 秒，A 首次 0 秒失败、1 秒同成员重试，B、C 都在 2 秒提交。仅变更一个变量重建另一实例，复跑同一轨迹。

- [ ] **Step 2: 验证失败原因**

```bash
asg_test -v tests/runtime/test_runtime_assembly.py::test_separate_env_names_with_equal_keys_share_physical_sends
```

旧版按 namespace、提供商、成员创建限速器，B 会在 2 秒发出。新实现 C 在 2 秒发出，B 到 10 秒才可发送。改为异值后 B 也在 2 秒发出。

- [ ] **Step 3: 完成最小实现**

```text
复用 ManualClock、真实配置与 httpx.MockTransport，给真实工厂注入同源 monotonic 和 sleep
在传输到达时按合成标签记录时间与尝试，不手动将同一扇门塞入两个客户端
先断言逻辑调用计数，再比对 A=[0,1]、B=[10]、C=[2]，最后验证下一窗口仍能放行
交替运行搜索、正文与后处理。重复下标只改变选择位置，不能重置同值额度
每次 Runtime.build 使用独立状态字典。关闭后不保留可变配额或跨实例游标
```

按相同五步逐例补齐。将 `tests/runtime/test_runtime_assembly.py:365-411` 旧同名共存拆成保留名冲突、异名同值、异名异值三组。另测同名两下标同值、只改大小写、不同客户端和代理，换 Key 后原实例仍保持旧冷却。用真实 alphaXiv 双分支确认一份逻辑容量与两次实发，保留 Epochal 和其他原生分支的部分成功行为。

- [ ] **Step 4: 运行聚焦测试与完整套件**

```bash
asg_verify tests/runtime/test_runtime_assembly.py \
  tests/runtime/test_unified_provider_pools.py \
  tests/runtime/test_optional_credentials.py \
  tests/providers/academic/test_alphaxiv.py \
  tests/providers/web/test_epochal.py \
  tests/acceptance/test_credential_pool_fetch_state.py
```

预期新增断言、相邻回归与离线全套均通过。

- [ ] **Step 5: 保持行为重构**

在测试支持文件提取可重复的时钟装配、事件记录与短目录夹具。模拟传输按请求检查认证正确性，记录中不保留认证字段。先前任务已满足的断言只作回归。

```bash
asg_verify tests/runtime/test_runtime_assembly.py::test_separate_env_names_with_equal_keys_share_physical_sends
```

预期本例和离线全套仍通过。

### Task 23: 用四次发送验证生成正文、Judge、Safety 和摘要

**Files:**

- Modify: `src/agent_search_gateway/scheduler/llm.py:104-285,320-435`
- Modify: `src/agent_search_gateway/llm/stages.py:32-117`
- Modify: `src/agent_search_gateway/providers/generated_fetch.py`
- Modify: `src/agent_search_gateway/orchestrators/fetch.py:98-216`
- Test: `tests/acceptance/test_llm_provider_failover.py`
- Regression: `tests/scheduler/test_llm.py`、`tests/scheduler/test_llm_wait.py`、`tests/scheduler/test_llm_cancellation.py`、`tests/unit/test_llm_stages.py`、`tests/runtime/test_generated_fetch.py`

- [ ] **Step 1: 写一个失败测试**

先写 `test_generated_fetch_releases_single_slot_before_same_key_judge`。在同一把 Key 上将正文 LLM 与阶段模型的并发上限都设为 1。新 URL 带 focus，设置一次尝试，响应依次为合规 Markdown、肯定的 Judge、肯定的 Safety 和摘要。用事件逐步放行，检查所有请求形状。

- [ ] **Step 2: 验证失败原因**

```bash
asg_test -v tests/acceptance/test_llm_provider_failover.py::test_generated_fetch_releases_single_slot_before_same_key_judge
```

若正文持有租约进入 Judge，流程会停在第一次发送后。丢失 `content` 会多跑一次清理。错误共享模型参数会改写阶段请求体。

- [ ] **Step 3: 完成最小实现**

```text
为一次新 URL 调用记录 fetch → judge → safety → focus_summary，累计 HTTP 4，逻辑峰值 1
正文完成即释放，cheap_check 和 Judge 通过才 accept_candidate。content 已齐备，content_clean 计数为 0
Safety 接受才 mark_ready。正文请求和 Judge、Safety 都不接收 focus，只有 focus_summary 接收
同 URL 无 focus 再取正文，调用总数仍为 4。每次物理发送继续受同一窗口约束
阶段调度先选就绪的专用候选，再选公共池未被覆盖的 (provider, model)，保留独立预算
```

按相同五步逐例补齐。阶段调用失败或输出校验抛 `ExecutionFailure` 后只换模型，不重抓正文。`ok=false` 是有效判断，不能换模型寻求通过。准备失败终止阶段。测试全忙超时、已有实际失败优先于后续等待超时、同一模型键去重、不同模型共用 Key 不合并。另走 Agent 正文路径，总计一次进程加三个阶段 HTTP。

- [ ] **Step 4: 运行聚焦测试与完整套件**

```bash
asg_verify tests/acceptance/test_llm_provider_failover.py \
  tests/scheduler/test_llm.py \
  tests/scheduler/test_llm_wait.py \
  tests/scheduler/test_llm_cancellation.py \
  tests/unit/test_llm_stages.py \
  tests/runtime/test_generated_fetch.py
```

预期新增断言、相邻回归与离线全套均通过。

- [ ] **Step 5: 保持行为重构**

复用 `FetchLLMScheduler.run_stage` 的候选状态和阶段校验边界。只在断言证明有必要时改生产逻辑。

```bash
asg_verify tests/acceptance/test_llm_provider_failover.py::test_generated_fetch_releases_single_slot_before_same_key_judge
```

预期本例和离线全套仍通过。

### Task 24: 验证拒绝、执行失败和依赖失败分别留下哪种 URL 状态

**Files:**

- Modify: `src/agent_search_gateway/scheduler/fetch.py:54-109,181-307`
- Modify: `src/agent_search_gateway/orchestrators/fetch.py:37-216`
- Modify: `src/agent_search_gateway/url_store.py:51-152`
- Test: `tests/orchestrators/test_url_fetch_flow.py`
- Regression: `tests/scheduler/test_fetch_outcomes.py`、`tests/scheduler/test_fetch_capacity.py`、`tests/orchestrators/test_url_fetch_admission.py`、`tests/orchestrators/test_url_fetch_singleflight.py`、`tests/unit/test_url_store.py`、`tests/providers/web/test_alphaxiv.py`

- [ ] **Step 1: 写一个失败测试**

先写 `test_new_judge_failure_after_unavailable_leaves_need_fetch`。第一生成候选只回答 `## Unavailable`，第二个交付正文，Judge 抛 `protocol_error`，第三个候选已就绪。预期立即结束，第三个调用数为零，不保存未批准正文，URL 保持 `NEED_FETCH`。同一 URL 再发独立请求检查恢复点。

- [ ] **Step 2: 验证失败原因**

```bash
asg_test -v tests/orchestrators/test_url_fetch_flow.py::test_new_judge_failure_after_unavailable_leaves_need_fetch
```

若把依赖错误吞成候选失败，第一次拒绝会让 URL 错误进入 `UNAVAILABLE`，或触发第三次正文调用。

- [ ] **Step 3: 完成最小实现**

```text
区分候选执行失败、语义失败、接受和应直接传播的 Judge 依赖故障或取消
无可用候选且需抓取 → no_url_fetch_providers。正常耗尽且有拒绝 → UNAVAILABLE_MESSAGE + UNAVAILABLE
仅执行失败 → all_providers_failed + NEED_FETCH。接受新正文后才存储，不能用先前拒绝掩盖依赖失败
新正文 Judge 的执行故障保留底层安全 code、reason 和允许的诊断。缓存 Judge 与其他阶段沿用 llm_stage_failed
先规范化 URL / focus 并预检 options，再做 (url, focus) 合并和 URL 串行更新。options 不改变身份
```

按相同五步逐例补齐。按下方恢复矩阵逐行注入、读取存储字段并重试。两种文本后端都测不可用后成功、拒绝加超时、格式错误加超时、基础检查拒绝与 Judge 否决。再测无候选时可读已有缓存、非法 URL 返回 `invalid_url` 且不读缓存或外发、缓存命中但选项非法返回 `bad_request`、不同 focus 串行、同请求合并、等待者取消和锁释放。alphaXiv 仅参加合格 URL，保持 `fullText=true`。

- [ ] **Step 4: 运行聚焦测试与完整套件**

```bash
asg_verify tests/orchestrators/test_url_fetch_flow.py \
  tests/scheduler/test_fetch_outcomes.py \
  tests/scheduler/test_fetch_capacity.py \
  tests/orchestrators/test_url_fetch_admission.py \
  tests/orchestrators/test_url_fetch_singleflight.py \
  tests/unit/test_url_store.py \
  tests/providers/web/test_alphaxiv.py
```

预期新增断言、相邻回归与离线全套均通过。

- [ ] **Step 5: 保持行为重构**

状态推进集中在 `URLStore` 和 `FetchOrchestrator`。不要让具体生成提供商直接写入不可用缓存，不能用完整正文代替失败的摘要。

```bash
asg_verify tests/orchestrators/test_url_fetch_flow.py::test_new_judge_failure_after_unavailable_leaves_need_fetch
```

预期本例和离线全套仍通过。

## 七、跨入口与迁移验收

### Task 25: 从 CLI、socket 与两种 MCP 前端重放同一选择矩阵

**Files:**

- Modify: `tests/support/unified_quotas.py`
- Modify: `tests/support/unified_search.py:68-180,350-462,726-832`
- Modify: `src/agent_search_gateway/cli.py:80-161`
- Modify: `src/agent_search_gateway/protocol.py:56-83,126-158`
- Modify: `src/agent_search_gateway/mcp/adapter.py:66-149`
- Modify: `src/agent_search_gateway/mcp/server.py:25-63,89-114`
- Test: `tests/acceptance/test_unified_search.py`
- Regression: `tests/cli/test_cli.py`、`tests/daemon/test_daemon_dispatch.py`、`tests/mcp/test_shared_daemon.py`、`tests/mcp/test_result_files.py`、`tests/mcp/test_stdio.py`、`tests/mcp/test_streamable_http.py`

- [ ] **Step 1: 写一个失败测试**

先写 `test_interface_matrix_matches_cli_and_mcp_for_the_same_toml`。从架构 §6.1 的 TOML 解析，给每行场景独立的短目录与新实例。先发 §6.3 的完整 JSON，CLI 把 `providers` 的值交给 `--providers` 并使用 `--include-others`，MCP 传完整对象。断言六次逻辑调用且 Valyu Web 为零。

- [ ] **Step 2: 验证失败原因**

```bash
asg_test -v tests/acceptance/test_unified_search.py::test_interface_matrix_matches_cli_and_mcp_for_the_same_toml
```

旧 CLI 或 socket 会丢弃或拒绝 `interface`，MCP schema 也不接受。按接口补全会多出第七次。

- [ ] **Step 3: 完成最小实现**

```text
逐行对照下方矩阵，用 parse_search_request → prepare_plan 和真实入口分别校验 (provider, interface, ordinal)
固定 keywords 和 question，打乱 JSON 键序及完成次序，期望计划以 TOML 为准
独立核对发送、进程和响应种类。CLI 只打印一个绝对路径，MCP 读取自己的结果文件返回完整 JSONL
有效空文件映射为空文本。Fetch 返回正文、摘要或不可用文本。MCP 结构错误 INVALID_PARAMS，业务错误 isError=true
越界、被替换或不可读的结果文件只产生安全读取错误，严禁重新发起业务请求
```

按相同五步逐例补齐。运行所有正常与拒绝行。输入校验保留重复 JSON 键、深度、请求大小与 UTF-8 限制。`include_others` 不掩盖最后一项非法，不补回显式点名但因输入跳过的名称。检查 CLI 非零退出、守护进程业务错误、MCP 错误三者的对应关系。

- [ ] **Step 4: 运行聚焦测试与完整套件**

```bash
asg_verify tests/acceptance/test_unified_search.py \
  tests/cli/test_cli.py \
  tests/daemon/test_daemon_dispatch.py \
  tests/mcp/test_shared_daemon.py \
  tests/mcp/test_result_files.py \
  tests/mcp/test_stdio.py \
  tests/mcp/test_streamable_http.py
```

预期新增断言、相邻回归与离线全套均通过。

- [ ] **Step 5: 保持行为重构**

让入口共享独立的期望表，不能用被测计划生成期望次数。分别检查返回文件与读取文本，不把两个独立请求当成同一 request_id。

```bash
asg_verify tests/acceptance/test_unified_search.py::test_interface_matrix_matches_cli_and_mcp_for_the_same_toml
```

预期本例和离线全套仍通过。

### Task 26: 让脱敏范围跟随接口、阶段与当前凭证

**Files:**

- Modify: `src/agent_search_gateway/runtime.py:321-348`
- Modify: `src/agent_search_gateway/daemon.py:82-99,233-265,329-438`
- Modify: `src/agent_search_gateway/observability.py:347-436,538-611`
- Modify: `src/agent_search_gateway/providers/llm/common.py:116-164,272-311`
- Modify: `src/agent_search_gateway/providers/generated_fetch.py`
- Modify: `src/agent_search_gateway/scheduler/llm.py:104-230`
- Test: `tests/observability/test_provider_option_privacy.py`
- Regression: `tests/observability/test_redaction.py`、`tests/observability/test_provider_event_logging.py`、`tests/observability/test_agent_event_logging.py`、`tests/daemon/test_daemon_debug.py`、`tests/doctor/test_rendering.py`、`tests/mcp/test_shared_daemon.py`

- [ ] **Step 1: 写一个失败测试**

先写 `test_shared_key_logs_identify_the_waiting_interface_without_exposing_values`。两个提供商同 Key，第一条调用先建门，第二条通过 Academic 默认参数和 Fetch 覆盖触发限速或模板失败。给 Key、认证头、正文、模型参数、异常文本、进程 stderr 和畸形响应分别设置独立合成标记。检查实际日志的提供商、接口或阶段、条目、凭证下标与等待归因。

- [ ] **Step 2: 验证失败原因**

```bash
asg_test -v tests/observability/test_provider_option_privacy.py::test_shared_key_logs_identify_the_waiting_interface_without_exposing_values
```

旧 `OptionPrivacy` 假定文本只有 `llm/agent` Web，Fetch 只检查原生选项。共享门还可能把第二个请求记在第一个名下。

- [ ] **Step 3: 完成最小实现**

```text
OptionPrivacy.from_config 以 SearchKey(provider, interface) 索引私有默认值，覆盖原生、生成式、OA 与正文路径
_private_workflow 在预检前按显式名称与接口、隐式展开、include_others 和显式覆盖判定。预检失败也不暴露值
沿用 credential_context、search_invocation_context，阶段选择及其观察任务携带本阶段身份
将模型参数隐私传至 LLMInvocation、PreparedOptions、响应检查器与预览。日志仅保留有界安全字段
保留公开错误类型和码。未预期协调器异常经守护进程产生安全 protocol_error，不换模型、成员或返回空结果
```

按相同五步逐例补齐。同时检查正常与调试输出、`doctor`、`repr`、异常链、socket、MCP、JSONL。区分等待超时、HTTP 失败、内容拒绝、Judge 故障。确保接口限定的公开调用不被无关默认值错误归因，保留安全诊断、attempt、status、elapsed 和等待时长。失败模板不回显正文或认证，配置错误不输出临时索引和可复用指纹。

- [ ] **Step 4: 运行聚焦测试与完整套件**

```bash
asg_verify tests/observability/test_provider_option_privacy.py \
  tests/observability/test_redaction.py \
  tests/observability/test_provider_event_logging.py \
  tests/observability/test_agent_event_logging.py \
  tests/daemon/test_daemon_debug.py \
  tests/doctor/test_rendering.py \
  tests/mcp/test_shared_daemon.py
```

预期新增断言、相邻回归与离线全套均通过。

- [ ] **Step 5: 保持行为重构**

只保存隐私标记与调用身份，敏感数据不能成为日志字段、缓存键、文件名或异常文本。复用现有清洗机制并回归旧预览。

```bash
asg_verify tests/observability/test_provider_option_privacy.py::test_shared_key_logs_identify_the_waiting_interface_without_exposing_values
```

预期本例和离线全套仍通过。

### Task 27: 在同一守护进程验证跨入口冷却、取消和重启

**Files:**

- Modify: `tests/support/unified_quotas.py`
- Modify: `src/agent_search_gateway/daemon.py:142-180,291-328,444-526`
- Modify: `src/agent_search_gateway/runtime.py:131-166,507-511,645-658`
- Modify: `src/agent_search_gateway/protocol.py:207-236`
- Test: `tests/mcp/test_shared_daemon.py`
- Regression: `tests/daemon/test_daemon_shutdown.py`、`tests/daemon/test_agent_shutdown.py`、`tests/runtime/test_runtime_resources.py`、`tests/scheduler/test_llm_cancellation.py`、`tests/unit/test_socket_client.py`、`tests/status/test_status.py`

- [ ] **Step 1: 写一个失败测试**

先写 `test_cli_terminal_429_holds_stdio_and_http_until_the_shared_deadline`。扩展 `_SearchBarrier` 与 `_scheduled_gateway` 的模式。一个临时守护进程，CLI 发原生 Web 并持有最后一个名额，MCP stdio 发同值 Key 的 Academic，MCP HTTP 用不同 Key 请求独立目标。通过屏障确认第三路先完成。CLI 在 100 秒返回唯一一次 429 和 20 秒等待。

- [ ] **Step 2: 验证失败原因**

```bash
asg_test -v tests/mcp/test_shared_daemon.py::test_cli_terminal_429_holds_stdio_and_http_until_the_shared_deadline
```

旧版按不同提供商分配名额，stdio 可能在 CLI 完成前发出，或者在 CLI 释放容量后立刻越过 120 秒的冷却。

- [ ] **Step 3: 完成最小实现**

```text
从真实配置和两个不同变量装配 Runtime，给 CLI、stdio、HTTP 同一个守护进程 socket
CLI 释放后再让 HTTP 请求同 Key 的另一个新 URL，推进到 119 秒，确认没有新的同范围发送
到 120 秒只允许一个等待者进入，完成它再放行另一个，不假定赢家
取消等待者、拥有工作流的任务和客户端连接分别验证，禁止 socket 丢失响应后重放
stop 或信号触发 _begin_shutdown，拒绝新请求 daemon_shutting_down，沿用在途工作和回收次序
重建相同配置再次发送，门、游标、缓存为初始状态。旧的客户端各关闭一次
```

按相同五步逐例补齐。覆盖正常停止、信号、绑定失败、启动取消、客户端断开、预检/预约/退避/分支汇合/模型回退/关闭时取消。核对没有新发送、等待者、租约、未回收进程和响应流，不清理外部 socket。`status` 和 `stop` 在连接失败时不得创建替代 Runtime。用不同 URL 避免被缓存或合并掩盖。

- [ ] **Step 4: 运行聚焦测试与完整套件**

```bash
asg_verify tests/mcp/test_shared_daemon.py \
  tests/daemon/test_daemon_shutdown.py \
  tests/daemon/test_agent_shutdown.py \
  tests/runtime/test_runtime_resources.py \
  tests/scheduler/test_llm_cancellation.py \
  tests/unit/test_socket_client.py \
  tests/status/test_status.py
```

预期新增断言、相邻回归与离线全套均通过。

- [ ] **Step 5: 保持行为重构**

保留短路径、自动回收和防挂起超时。时序断言只依赖时钟及屏障。清理异常不能覆盖最初的失败或取消。

```bash
asg_verify tests/mcp/test_shared_daemon.py::test_cli_terminal_429_holds_stdio_and_http_until_the_shared_deadline
```

预期本例和离线全套仍通过。

### Task 28: 核验迁移说明、费用提示和安装后的实际示例

**Files:**

- Modify: `config.example.toml:1-710`
- Modify: `config.youcom-free.fragment.toml:1-11`
- Docs: `README.md:12-1549`
- Docs: `docs/public-interface.md:5-493`
- Docs: `docs/provider-rate-limits.md:1-209`
- Docs: `docs/youcom-free-mcp.md:6-126`
- Docs: `docs/site/index.html:159-185`
- Docs: `CHANGELOG.md:9-11`
- Modify: `tests/support/template_config.py:17-190`
- Modify: `tests/support/provider_option_examples.py:1-228`
- Modify: `tests/mcp/wheel_smoke.py:54-243`
- Modify: `src/agent_search_gateway/cli.py:80-130`
- Modify: `src/agent_search_gateway/mcp/server.py:25-63`
- Test: `tests/docs/test_documented_config.py`
- Regression: `tests/docs/test_installation_contract.py`、`tests/docs/test_installation_template.py`、`tests/docs/test_open_source_contract.py`、`tests/mcp/test_entrypoint.py`

- [ ] **Step 1: 写一个失败测试**

先写 `test_migration_examples_preserve_interface_counts_and_shared_quota_rules`。在独立临时环境里提取迁移示例、README 安装脚本和文档命令。先解析 §6.1 样例及默认模板，再按说明替换 You.com 整表并解析。核对接口目录、实际模型引用、顺序、凭证数和 §6.3 选择数。检查文档明确指出省略 `interface` 时可能额外付费。

- [ ] **Step 2: 验证失败原因**

```bash
asg_test -v tests/docs/test_documented_config.py::test_migration_examples_preserve_interface_counts_and_shared_quota_rules
```

旧文档仍称 Valyu 或 alphaXiv 使用独立池，存在带前缀示例、旧载入脚本和错误的按成员计数说明。仅解析 TOML 语法无法发现这些错误。

- [ ] **Step 3: 完成最小实现**

```text
按下方迁移清单检查部署步骤和所有可执行片段。README 与网站示例通过真实 CLI 解析并对照 MCP tools/list
核对模板注释和可取消注释的四协议样例。保持原有默认激活面，新生成能力必须显式开启
保留原生选项、必需字段、调用分支、费用来源与已有日期。解释物理尝试、逻辑并发、额外模型调用和 OA 成本
更新当前公开契约与 CHANGELOG 的 Unreleased，保留历史版本记录与历史设计
执行 docs 构建及隔离打包检查，按末尾验收表报告结果
```

按相同五步逐例补齐。保持安装时已有文件不覆盖、下载失败不落半个文件、版本匹配、基础包无 MCP 依赖和扩展安装的真实工具调用。扫描运行示例、帮助、`tests/integration`、wheel smoke 内嵌脚本，旧语法只保留在历史、迁移、来源和拒绝用例中。`scripts/build_docs.py` 作为构建入口，核对生成站点，不改写构建输出。

- [ ] **Step 4: 运行聚焦测试与完整套件**

```bash
asg_verify tests/docs/test_documented_config.py \
  tests/docs/test_installation_contract.py \
  tests/docs/test_installation_template.py \
  tests/docs/test_open_source_contract.py \
  tests/mcp/test_entrypoint.py
```

预期新增断言、相邻回归与离线全套均通过。

- [ ] **Step 5: 保持行为重构**

把模板与文档的测试数据收敛到独立预期，不复制实现的选择逻辑。执行末尾的格式、类型、全套、站点与打包命令，报告尚未验证的环境。

```bash
asg_verify tests/docs/test_documented_config.py::test_migration_examples_preserve_interface_counts_and_shared_quota_rules
```

预期本例和离线全套仍通过。

## 执行任务时使用的验收矩阵

### Search 选择与计数（任务 18、19、25）

沿用架构 §6.1 的声明次序。默认同时传有效关键词和问题。表内数字只计逻辑调用。单独记录重试、分页、分支、进程启动和 OA 查询。

| `providers` | `include_others` | 应观察到的结果 |
|---|---|---|
| 省略 | 省略或显式 false | 内置 DeepSeek Web 一次，其余三个名称各两次，共 7 次 |
| `{"valyu":[{}]}` | 省略 | Web、Academic 各一次 |
| `{"valyu":[{"interface":"web"}]}` | false | 仅 Web 一次 |
| 同上 | true | 共 6 次，Valyu Academic 为零 |
| `{"valyu":[{},{"interface":"web"}]}` | false | 依次为 Web 0、Academic 0、Web 1 |
| `{"valyu":[{"interface":"academic"}],"deepseek_llm":[{}]}` | true | DeepSeek Web → 自定义 LLM Web、Academic → Valyu Academic → Antigravity Web、Academic，共 6 次 |
| `{"deepseek_llm":[{}]}`，仅关键词 | false | 两个接口跳过，`no_search_providers`，无文件 |
| `{"deepseek_llm":[{"interface":"web"}]}`，仅关键词 | true | 已点名名称没有调用，其他名称按输入规则参与。不补回已点名的 Academic |
| 任意条目非法，或省略接口而覆盖只对一项合法 | 任意 | 整批 `bad_request`，游标不移动，零外发，无文件。入口结构错误另按本地协议验证 |

### Fetch 恢复（任务 23、24）

每行单独开启临时状态。首次请求后断言状态、原始正文和已清理正文，再对相同 URL 发起独立请求，以各阶段调用次数验证恢复点。

| 中断点 | 结果或保留状态 | 下一次允许的工作 |
|---|---|---|
| Search 缓存候选的 Judge 执行失败 | `llm_stage_failed`，`NEED_JUDGE` 和原候选 | 只重试 Judge。明确否决才清空并转向抓取 |
| 新抓正文的 Judge 执行失败 | 分别注入 `protocol_error`、`all_providers_failed`，保持 `NEED_FETCH`，未批准正文不入库 | 可以重新抓取 |
| 原生正文只有 raw，清理失败 | `llm_stage_failed`，`NEED_CLEAN`，保留 raw | 只重试清理及其后续阶段 |
| Safety 执行失败 | `llm_stage_failed`，`NEED_SAFETY`，正文保留且未放行 | 重试 Safety。有效否决进入 `UNAVAILABLE` |
| Focus Summary 失败 | `llm_stage_failed`，`READY` | 相同 focus 只重试摘要，无 focus 直接读正文 |
| 明确不可用后超时且耗尽，或 Safety 否决 | `UNAVAILABLE`，正常返回 `UNAVAILABLE_MESSAGE` | 后续不再请求上游 |
| 格式错误后超时且耗尽 | `all_providers_failed`，`NEED_FETCH` | 重新选择，不能负缓存 |
| 从一开始无适用候选 | 需要正文时 `no_url_fetch_providers` | 已有可用缓存仍能返回，未命中时允许稍后重试 |

### 一次迁移的文件核对表（任务 18、21、28）

| 旧内容 | 新内容与验证 |
|---|---|
| `web_providers`、`academic_providers`、`oa_resolvers` | 合并 `providers.<name>`。逐个显式配置 `.web.enabled`、`.academic.enabled`、`.fetch.enabled`、`.resolve.enabled`。原生默认参数直放相应接口的 `extra_body` |
| 重复的 Valyu、alphaXiv | 每个名称只出现一份凭证列表。逐项对照账户授权、端点、策略、代理、区域与联系信息。合并后所有启用接口都能用全部成员，不能自动拼接旧账户 |
| `llm_providers.<name>.search` | 迁入 `providers.<name>.web`，显式启用，父表增加 `type = "llm"` 并保留协议对。名称冲突先重命名，再更新所有阶段引用。另两种接口按需启用 |
| `agent_providers.antigravity_main.search` | 迁入固定的 `providers.antigravity.web`，保留命令、环境、超时及进程限制。多个旧别名只选一套运行配置 |
| `web_providers.fetch_order`、`fetch_llm` | 前者改为 `fetch.order`，后者保持完整各池调用。正文和后处理分别选择，不能从一个角色推导另一个 |
| 带前缀的公开选择器 | 例如 `"academic:valyu":[{}]` 改为 `"valyu":[{"interface":"academic"}]`。原 LLM、Agent 只想调用一次时显式指定 Web。强调省略接口可能增加付费调用 |
| 部署与恢复 | 在副本逐项迁移，用匹配版本执行 `asg doctor`，成功后 `asg stop` 再 `asg start`，另一个终端执行 `asg status`。说明轮换 Key 要重启，本地计数清空但上游仍可能限流 |

在 `tests/support/template_config.py:17-32` 将每个不同的 Key 环境名映射为不同合成值，保持邮箱语义。此前统一的 `"x"` 会让无关策略互相冲突。在 `tests/mcp/test_shared_daemon.py:851-876` 及 `tests/acceptance/test_credential_pool_fetch_state.py` 给需要独立的成员不同的假 Key。在 `tests/support/unified_search.py:121-178` 分开不同额度的原生与生成式账户。需要证明共享的测试显式配置不同变量同值，再只改其中一个值做对照。匿名成员不能靠换邮箱或任意添加 Key 绕开共享。

下列路径按当前源码引用列出，供两次切换逐项检查。先更新共享构造器，再处理使用它的用例。只替换公开输入、旧的内部类型引用和已被设计改变的断言。不要改掉论文来源、独立供应商响应、历史契约和否定测试中有意保留的旧写法。

#### tests/runtime

- `tests/runtime/conftest.py`
- `tests/runtime/test_academic_runtime_assembly.py`
- `tests/runtime/test_agent_runtime_assembly.py`
- `tests/runtime/test_credential_pool.py`
- `tests/runtime/test_new_web_runtime_assembly.py`
- `tests/runtime/test_optional_credentials.py`
- `tests/runtime/test_pooled_providers.py`
- `tests/runtime/test_provider_defaults.py`
- `tests/runtime/test_provider_options.py`
- `tests/runtime/test_provider_proxy.py`
- `tests/runtime/test_quota_manager.py`
- `tests/runtime/test_rate_gate.py`
- `tests/runtime/test_request_filtering.py`
- `tests/runtime/test_runtime_assembly.py`
- `tests/runtime/test_runtime_resources.py`

#### tests/support

- `tests/support/acceptance.py`
- `tests/support/agent_cli.py`
- `tests/support/agent_search.py`
- `tests/support/fakes.py`
- `tests/support/llm_stages.py`
- `tests/support/provider_default_cases.py`
- `tests/support/provider_option_cases.py`
- `tests/support/provider_option_examples.py`
- `tests/support/template_config.py`
- `tests/support/unified_search.py`

#### tests/acceptance

- `tests/acceptance/test_agent_search_workflows.py`
- `tests/acceptance/test_apify.py`
- `tests/acceptance/test_credential_pool_fetch_state.py`
- `tests/acceptance/test_debug_and_doctor.py`
- `tests/acceptance/test_deepseek.py`
- `tests/acceptance/test_gateway_workflows.py`
- `tests/acceptance/test_llm_provider_failover.py`
- `tests/acceptance/test_nimble_context_valyu.py`
- `tests/acceptance/test_provider_options.py`
- `tests/acceptance/test_search_cost_arxiv_proxy_cli.py`
- `tests/acceptance/test_unified_search.py`
- `tests/acceptance/test_zenrows_decodo.py`

#### tests/doctor

- `tests/doctor/_support.py`
- `tests/doctor/test_config.py`
- `tests/doctor/test_credential_limits.py`
- `tests/doctor/test_deepseek_no_network.py`
- `tests/doctor/test_independence.py`
- `tests/doctor/test_no_network.py`
- `tests/doctor/test_open_websearch_health.py`

#### tests/mcp

- `tests/mcp/_support.py`
- `tests/mcp/conftest.py`
- `tests/mcp/test_adapter.py`
- `tests/mcp/test_server.py`
- `tests/mcp/test_shared_daemon.py`
- `tests/mcp/test_stdio.py`
- `tests/mcp/wheel_smoke.py`

#### tests/orchestrators

- `tests/orchestrators/test_agent_provider_model_filtering.py`
- `tests/orchestrators/test_agent_search.py`
- `tests/orchestrators/test_agent_search_deadline.py`
- `tests/orchestrators/test_keyword_provider_filtering.py`
- `tests/orchestrators/test_keyword_search_pipeline.py`
- `tests/orchestrators/test_keyword_search_state.py`
- `tests/orchestrators/test_llm_invocation_selection.py`
- `tests/orchestrators/test_llm_provider_model_filtering.py`
- `tests/orchestrators/test_llm_search.py`
- `tests/orchestrators/test_paper_provider_filtering.py`
- `tests/orchestrators/test_paper_search_pipeline.py`
- `tests/orchestrators/test_provider_options.py`
- `tests/orchestrators/test_scoped_llm_search.py`
- `tests/orchestrators/test_search_plan.py`
- `tests/orchestrators/test_unified_search.py`
- `tests/orchestrators/test_url_fetch_admission.py`
- `tests/orchestrators/test_url_fetch_flow.py`
- `tests/orchestrators/test_url_fetch_singleflight.py`

#### tests/integration

- `tests/integration/_live_nimble_context_valyu.py`
- `tests/integration/test_installation_smoke.py`
- `tests/integration/test_live_alphaxiv_epochal.py`
- `tests/integration/test_live_apify.py`
- `tests/integration/test_live_brightdata.py`
- `tests/integration/test_live_deepseek.py`
- `tests/integration/test_live_langsearch.py`
- `tests/integration/test_live_zenrows_decodo.py`

#### tests/observability

- `tests/observability/test_provider_event_logging.py`
- `tests/observability/test_provider_option_privacy.py`

#### tests/cli

- `tests/cli/test_cli.py`

#### tests/daemon

- `tests/daemon/test_agent_shutdown.py`
- `tests/daemon/test_daemon_debug.py`
- `tests/daemon/test_daemon_dispatch.py`
- `tests/daemon/test_daemon_shutdown.py`

#### tests/docs

- `tests/docs/test_documented_config.py`
- `tests/docs/test_installation_contract.py`
- `tests/docs/test_installation_template.py`

#### tests/providers

- `tests/providers/academic/test_arxiv.py`
- `tests/providers/academic/test_unpaywall.py`
- `tests/providers/llm/test_anthropic_messages.py`
- `tests/providers/llm/test_gemini_interactions.py`
- `tests/providers/llm/test_openai_responses.py`
- `tests/providers/llm/test_options.py`
- `tests/providers/test_provider_options.py`
- `tests/providers/test_search_input_matrix.py`
- `tests/providers/web/test_firecrawl.py`
- `tests/providers/web/test_parallel.py`

#### tests/unit

- `tests/unit/test_alphaxiv_epochal_live_evidence.py`
- `tests/unit/test_brightdata_live_evidence.py`
- `tests/unit/test_config_academic_providers.py`
- `tests/unit/test_config_agent.py`
- `tests/unit/test_config_llm.py`
- `tests/unit/test_config_provider_options.py`
- `tests/unit/test_config_web_providers.py`
- `tests/unit/test_deepseek_live_evidence.py`
- `tests/unit/test_live_baiduqianfan_validation.py`
- `tests/unit/test_live_langsearch_validation.py`
- `tests/unit/test_live_nimble_context_valyu_validation.py`
- `tests/unit/test_live_smoke_validation.py`
- `tests/unit/test_llm_stages.py`
- `tests/unit/test_observability_logging.py`
- `tests/unit/test_protocol_codec.py`
- `tests/unit/test_provider_options.py`
- `tests/unit/test_search_request.py`
- `tests/unit/test_search_request_selectors.py`
- `tests/unit/test_socket_client.py`
- `tests/unit/test_zenrows_decodo_live_evidence.py`

#### tests/scheduler

- `tests/scheduler/test_fetch_capacity.py`
- `tests/scheduler/test_fetch_outcomes.py`
- `tests/scheduler/test_llm.py`
- `tests/scheduler/test_llm_cancellation.py`
- `tests/scheduler/test_llm_wait.py`

## 最终验收

在当前工作树执行。记录每条命令的退出码和错误摘要，不把预期值写成实测结果。

```bash
uv sync --locked --all-groups --extra mcp
uv run --locked --extra mcp ruff format --check src tests scripts
uv run --locked --extra mcp ruff check .
uv run --locked --extra mcp mypy src tests scripts
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q
uv run --locked --group docs --extra mcp python scripts/build_docs.py
git diff --check
```

预期依赖可锁定安装，格式、lint、类型和文档构建均通过，离线测试无失败，差异检查没有空白问题。再按测试设计 §8 重跑原 30 个文件和新增测试。比较实际的计数、跳过原因及删除或替代的断言。CI 保留 Linux Python 3.11–3.14 与 macOS Python 3.12。区分本机执行结果和待 CI 验证的组合。

### 隔离打包

按 `.github/workflows/ci.yml:128-151` 的基础安装和 MCP 扩展安装分别验证。使用新建临时目录，避免覆盖已安装工具。以下命令在 Bash 子 shell 中执行。

```bash
(
  set -eu
  work_dir="$(mktemp -d)"
  uv build --out-dir "$work_dir/dist"
  wheel_file="$(python -c 'from pathlib import Path
import sys
wheel, = Path(sys.argv[1]).glob("*.whl")
print(wheel.resolve().as_uri())' "$work_dir/dist")"
  for mode in base mcp
  do
    export UV_TOOL_DIR="$work_dir/$mode/tools"
    export UV_TOOL_BIN_DIR="$work_dir/$mode/bin"
    package=agent-search-gateway
    if [ "$mode" = mcp ]; then package='agent-search-gateway[mcp]'; fi
    uv tool install "$package @ $wheel_file"
    "$UV_TOOL_BIN_DIR/agent-search-gateway" --help
    "$UV_TOOL_BIN_DIR/agent-search-gateway" start --help
    "$UV_TOOL_DIR/agent-search-gateway/bin/python" tests/mcp/wheel_smoke.py --mode "$mode" --bin-dir "$UV_TOOL_BIN_DIR"
  done
)
```

两种模式均应退出 0。若构建依赖、平台或网络阻塞，记录具体步骤与原因，不能把源码目录内的调用当作打包成功。

### 按需进行的真实调用与完成条件

需要真实证据时才在隔离环境显式开启 `WEB_SEARCH_RUN_INTEGRATION=1`。先用 `asg_test --collect-only -q tests/integration/test_live_deepseek.py tests/integration/test_live_alphaxiv_epochal.py` 确认用例，再只选一个节点、一个接口，使用有限尝试与超时。例如针对 DeepSeek Web 可单独执行 `WEB_SEARCH_RUN_INTEGRATION=1 uv run --locked --extra mcp pytest -v -rs tests/integration/test_live_deepseek.py::test_live_deepseek_search`。Search 显式指定 `interface`，Fetch 用临时配置只开启目标正文接口，后处理调用另计。只记录实际目标、接口、尝试数、结果类型、阶段和限制。没有凭证、缓存命中、合法空结果或别的提供商成功均不能代替目标调用证据。429 与竞争只用模拟上游，不主动耗尽真实额度。生成式内容只验证格式和下游行为。

完成时把测试设计 §2–6 的证据分别对应到配置、配额、Search、Fetch 和跨入口结果。保留失败与未执行项，确认没有改动已安装配置、历史设计或发布设置。只提交任务范围内的变更。
