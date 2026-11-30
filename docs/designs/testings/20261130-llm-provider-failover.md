# Testing: Runtime Fetch LLM Provider Pools

- 日期：2026-11-30
- 基线：v3.3.0（`5c3e290`）
- 工作树 / 分支：`design-llm-provider-failover-20261130`
- Issue：[#7](https://github.com/Dingxingdi/agent-search-gateway/issues/7)
- 关联设计：[Architecture](../architectures/20261130-llm-provider-failover.md) / [Error Handling](../error-handlings/20261130-llm-provider-failover.md)
- 状态：Testing Spec 已获认可；以下为实施后验收要求，并非已执行的测试结果。

## 1. Testing Goals

1. 验证 Fetch 四个 LLM 阶段的两级候选池、可用性优先、独立策略和共享游标符合 Architecture；单次阶段调用只执行一个当前 invocation，首个合法结果终止。
2. 证明 credential pool、HTTP/Protocol Retry、速率、并发、输入限制和资源生命周期仍使用既有机制，且 Search 与所有 Fetch 阶段共享同一 alias 的实际凭证资源。
3. 明确区分执行失败、输出校验失败、合法业务否定、本地 preflight、取消与意外程序错误；故障切换不改变既有业务错误和 URL 状态。
4. 验证 breaking configuration change：旧格式明确拒绝，新格式严格校验，四阶段候选覆盖完整，LLM Search 每个 invocation 显式声明 provider/model。
5. 证明新增调度只用于 Fetch 的四个 LLM 阶段；Search、Web Fetch、OA、Agent、URL admission、正文状态机和公开 CLI/MCP 行为除已确认的配置变更外保持原义。
6. 验证并发选择、等待预算、取消及日志归因，避免虚构配额、重复 lease、重复发送、悬挂 observer 或跨请求故障记忆。

## 2. Strategy & Test Placement

### 2.1 层次与预计文件

优先扩展既有测试、fixtures 和 acceptance harness，不为新 scheduler 重建一套 HTTP 或 URLStore 测试框架。下列新增测试文件名为建议；具体位置可随实现调整但不得省略验收覆盖。

| 层次 | 测试位置 | 核心责任 |
|---|---|---|
| Config | tests/unit/test_config_llm.py；test_config_agent.py、tests/docs/test_documented_config.py 中受影响部分 | 新 schema、重复身份、策略、有效覆盖、引用与迁移 |
| LLM scheduler | tests/scheduler/test_llm.py（新增） | 两级选择、RR/Fill First、失败边界、预算和资源回收 |
| Pooled LLM client / Runtime | tests/runtime/test_pooled_providers.py、test_runtime_assembly.py、test_runtime_resources.py | reservation 交接、共享 alias client/gate、preflight、生命周期 |
| Stage validation | tests/unit/test_llm_stages.py、test_llm_judge_stage.py | 四阶段 prompt/返回契约、语义否定、无效输出、Search 不进入新池 |
| Web scheduler / URL workflow | tests/scheduler/test_fetch_outcomes.py、test_fetch_capacity.py；tests/orchestrators/test_url_fetch_flow.py 等 | 同一正文切换、拒绝与依赖故障区分、既有状态与缓存 |
| Search regressions | tests/orchestrators/test_llm_search.py、test_scoped_llm_search.py、test_llm_provider_model_filtering.py、test_llm_invocation_selection.py 等现有测试 | 并行、filter、重复 invocation、聚合与 provenance |
| Diagnostics / Doctor | tests/observability/test_provider_event_logging.py、tests/doctor/ | 准确候选/阶段身份、脱敏、所有引用验证 |
| Acceptance | tests/acceptance/test_llm_provider_failover.py（新增）及现有 CLI/daemon/MCP harness | 真实 Runtime 与出站 MockTransport 的组合验证 |
| 全量回归 | 原 tests/、CI 的格式、lint、类型、文档和构建测试 | 发现配置迁移遗漏及非目标路径行为变化 |

### 2.2 测试数据与可重复性

- 使用 pytest、pytest-asyncio、httpx.MockTransport、现有 fakes 和 synthetic environ。测试不得依赖用户真实 config、API key 或正在运行的 daemon；使用隔离的路径、socket 与 URLStore。
- 用受控 monotonic/sleep、asyncio.Event/barrier 和可观察的 fake gate 验证等待与并发，不能通过真实长时间 sleep、偶然的 task 调度顺序或单纯统计完成顺序推断正确性。短时 watchdog 仅用于防止测试悬挂。
- 验证实际出站 HTTP 时记录 alias、model、凭证下标/合成认证标识、请求 messages、extra_body、尝试次数及受控开始时刻。严禁在报告中输出真实认证、用户环境或私有正文。
- 至少有一组真实 PooledLLMClient、CredentialPool、RateGate、HTTP executor、LLM adapter 和 scheduler 组合测试；仅 fake stage 返回预定结果不足以证明配额、请求准备、retry 和 lease 交接正确。
- 调度顺序单元测试允许可观测 fake clients，但并发与资源测试必须覆盖真实底层 gate；不得用 MockTransport 的吞吐推断 HTTPX 网络连接池性能。
- 保留既有 live integration gate；默认验收离线，不调用付费 API。不为通过测试反复执行真实模型请求。若实施阶段另做 live smoke，须有明确范围、独立配置和成本约束，并与离线结果分开报告。
- 旧测试只因已确认的配置 schema 或固定 Judge provider 日志/内部构造契约而迁移；不得删掉非目标功能断言、放宽业务输出或新增跳过来掩盖失败。

## 3. Configuration & Runtime

### 3.1 正向配置矩阵

使用最小合法 LLM alias 定义与合成环境变量，参数化以下配置：

| Case | 输入 | 断言 |
|---|---|---|
| 公共单项 | fetch_llm.providers = [A]，阶段均省略 | 四阶段有效候选均为 A，默认 RR；请求只需一次逻辑 LLM invocation |
| 公共多项 | A/B/C，显式 round_robin 或 fill_first | 保存声明顺序和策略 |
| 阶段独立池 | 公共 A/B，Judge C/D | Judge 可用集合为 C/D 后接未遮蔽的 A/B；其他阶段仍使用公共池 |
| 无公共池 | 公共省略或 []，四阶段分别非空 | 正常解析并组装 |
| 空阶段池 | 公共有效，某阶段省略或 [] | 直接使用公共池，不禁用该阶段 |
| 独立策略 | 公共 fill_first、阶段未设策略 | 阶段池默认 RR，不继承公共策略；公共仍 fill_first |
| 独立 invocation | 各项完整 provider/model，不同 extra_body 或省略 | 原值独立保存；省略为 {}；不继承、合并或修改其他项 |
| 跨池同身份 | 公共 A/model-a，Judge 同身份但不同 extra_body | 对 Judge 仅阶段项生效；其他阶段仍保留公共项及其参数 |
| 相同 alias 不同 model | 同池 A/m1、A/m2 | 均合法，连接/credential pool 仍共享 |
| 相同 model 不同 alias | A/m1、B/m1 | 均合法，身份各自独立 |
| Search | 显式 provider/model，extra_body 省略或指定；重复项 | 不受 Fetch 配置影响，维持原顺序、重复及筛选语义 |
| 无 Search invocation | Search 省略或 []，四 Fetch 阶段有效 | 允许启动，LLM Search 未配置行为保持原契约 |

### 3.2 负向配置与迁移

以下均验证 ConfigFailure(CONFIG_ERROR) 或现有明确迁移错误；检查错误路径、成员索引及安全消息，不检查无关的完整自然语言措辞。

- `global_default_llm` 仍存在（含空表）；公共/任一 Fetch stage 直接使用旧 provider/model/extra_body；旧新格式混用。拒绝旧 schema，不自动补齐、迁移或改写 config 文件。
- providers 非数组、成员非表；provider/model 缺失、空白、错误类型；extra_body 非表。Search 也不得从 Fetch 或旧全局表继承必需项。
- provider_strategy 非法字符串或类型；单池内同 exact (provider, model) 重复（包括不同 extra_body）；一个或多个阶段的有效集合为空。
- 未知 LLM alias、引用的 alias 缺少合法 credentials、必需环境变量缺失或空值、非法 protocol/endpoint/credential_strategy/rate/concurrency 等现有约束。
- 已移除的 default_max_concurrency 和 HTTP provider 旧字段继续被拒绝。保留原配置校验对未引用 provider 的边界，不新增模型目录或余额探测。
- 文档中的新 config.example.toml 与完整迁移示例使用合成环境验证；将旧 resolved invocation 分别写入四个独立 stage pool 且无公共池，应保持各阶段原 provider/model/extra_body。正常示例应解释公共池现在为实际低优先级候选，而非字段继承。
- 保留同一 Search provider/model 的合法重复项；不得将 Fetch 去重或 provider_strategy 引入 Search。

### 3.3 Runtime / Doctor / Resource wiring

- 一个 alias 在公共池、四个 stage pool 和 Search 中多次被引用时，factory 只按其 credential 数构造 adapter/executor/client/gates 一次；多个 model 不复制凭证池。仅被 Fetch 公共/阶段池引用的 alias 也必须进入 resolved providers 和既有 Doctor 诊断。
- 公共池对象/游标为四阶段共享，阶段池各自独立；Search 的 LLMClient 接口使用同一实例，但不经过 Fetch scheduler 或改变其 cursor。不同 alias 不共享 gate。
- 正常 shutdown、重复关闭、部分 Runtime 构造失败或取消时，已有 client 关闭一次、无半初始化 scheduler 继续接受请求；保留原 resource cleanup、proxy/TLS、request timeout、HTTPX 和 Agent lifecycle 回归。
- Doctor 使用相同解析器，所有实际引用 credential 逐个验证。故障凭证不能被其他可用候选掩盖；无新增上游 LLM 请求或额度探测。
- 未配置 credential rate/capacity limits 时不产生新全局、pool 或 model cap。通过受控多任务执行边界验证不存在额外 gate；pool lock 仅用于选择/游标更新，不覆盖网络执行。

## 4. Provider Pool Scheduling

### 4.1 策略、优先级与身份

以 S1/S2 为某阶段专属项，G1/G2 为公共项。可用性通过底层 reserve/wait 结果控制；每个 invocation 记录选中顺序和实际 dispatch 次数。

| Case | 期望 |
|---|---|
| 公共 RR 全可用 | 连续 stage 调用 G1,G2,G1,G2；游标不受完成先后影响 |
| 公共 fill_first 全可用 | 每次 G1；无限制 G1 可持续承担全部调用 |
| 阶段 RR / fill_first | 专属池内分别符合策略，公共池未被选择则不推进公共游标 |
| 阶段首项受限、次项 ready | 选择专属次项，不提前进入公共池 |
| 阶段全部 rate/capacity blocked、公共 ready | 直接执行可用公共项，不等待专属项；专属恢复后下一次选择仍优先 |
| 两级均 ready | 优先阶段项，即使公共项更早配置或更早释放 |
| RR 跳过受限项 | 以稳定配置索引环扫；恢复后正常参与，不对可用子数组错误取模 |
| 同一公共池跨 Judge/Clean/Safety/Focus | 受控顺序下四阶段共享 RR 进度；不各自从 G1 重置 |
| 不同阶段专属池 | Judge 与 Safety 的游标各自独立，公共 cursor 单独存在 |
| 并发请求 | 选择/游标更新原子；人为延迟先选任务完成，后选任务仍按选择顺序推进；不串用 attempted |
| 同身份跨层遮蔽 | 阶段项暂不可用、失败或等待超时时，公共同身份仍不参与该阶段；其他阶段仍能使用该公共项 |
| 公共项被部分遮蔽 | 公共 RR 从共享索引环扫跳过遮蔽项，选中后以原配置索引推进；不裁剪或改写公共列表 |
| 同 alias 不同 model | A/m1 终止失败后允许 A/m2；共享相同 credential pool/limits |
| 所有 eligible 项终止失败 | 每身份至多一次完整 credential-pool invocation；无第二轮 |
| 第一个合法结果 | 不调用其他候选，包含合法 ok=false |
| 新的独立请求 | 可再次选择刚失败的身份；无 cooldown/blacklist（fill_first 的确定性反例） |

证明单次阶段不并行发多个 LLM HTTP 请求：阻塞已选 invocation，即使其他候选在此期间 ready，也不 dispatch 其他候选；独立请求可以并发选择不同项或共享无限制 alias。观察并行 availability 不等同于 HTTP 并行。

### 4.2 Retry 与凭证 fallback 的嵌套顺序

| 注入 | 期望物理请求 / 逻辑结果 |
|---|---|
| A/cred1 现有可重试错误后成功 | 在 A/cred1 内成功；不换 credential 或候选 |
| A/cred1 现有 retry 耗尽，A/cred2 成功 | 先完成 cred1 所有既有 attempt，再 cred2；B 不被调用 |
| A 的全部 credential 最终失败，B 成功 | 先完成 A 的整轮既有 pool 操作，再 B；成功即止 |
| A/cred1 HTTP 404 等不可重试错误 | 保留原 HTTP terminal 分类及实际次数；如有其他 A credential 按原策略继续，终端才切换 B |
| 合成 Retry-After / 429 / 5xx / transport timeout | 原 retry 和真实 rate permits 不变，外层不另加 retry |
| A 返回非法 envelope、非法 JSON 等既有 ProtocolFailure | 保留原 LLM adapter 的 protocol retry 和 credential fallback；耗尽后才切换 |
| A 返回合法 JSON object 但 stage schema 错误 | A 的 credential operation 已成功，lease 已释放；不尝试 A 的其他 credential、不在 A 重试，直接进入其他 invocation |
| A 非空 text 及合法 decision | 不修改原 text/decision 规范化和 prompt；不额外选择模型 |

使用真实 MockTransport 捕获实际请求顺序、model、extra_body、认证标识及 attempt 数；明确区分物理 attempt 与 invocation selection。A/B 的请求从相同原 messages 分别按各自 invocation 准备；构造不同模型名长度和 extra_body 占用的输入截断测试，验证不会把 A 的 prepared/truncated body 直接复用给 B。保留原 UTF-8 body cap、protected focus/instructions、redaction 和 debug preview。

### 4.3 阶段校验与异常分类

以下对适用阶段参数化，并覆盖专属/公共切换：

- Judge/Safety 合法 boolean ok=true 和 ok=false：均成功；reason 缺省或字符串保持原 parse 规则。即使还有可用 LLM，也不能重判合法否定。
- JSON object 缺少 ok、ok 为字符串/数字/null、reason 为非字符串：stage-output failure，尝试下一 invocation；不当成 semantic rejection 或 credential failure。
- Content Clean/Focus Summary 合法非空文本立即完成；在 stage validator 可预期识别无效/空白输出时切换；adapter 已判定的空 completion 仍走其原 protocol retry。
- 本地输入错误（包括空 focus 的既有 stage 校验）、input_budget_unfit、保留键冲突、invocation/client mismatch 等 preflight ExecutionFailure：即使 B ready 也不 fallback、不发送请求、不扣 rate permit；已预留 lease 释放。不得通过匹配 message 字符串实现分类。若 A 已失败而 B preflight 失败，应传播 B 本地错误而不是 A 的上游失败。
- 注入非预期 RuntimeError/TypeError、InputFailure/ConfigFailure 或 CancelledError：不伪装为 provider failure，不启动下一候选。
- 全部候选失败且有实际执行/阶段校验失败：代表异常为最后一个此类失败，保留既有类型、error code、reason/cause 及安全 diagnostics；后来 availability timeout 不覆盖。只有等待超时时，使用既有 LLM_STAGE_FAILED + rate_limit_wait_timeout；observer 完成顺序不应决定代表错误。
- 之前候选失败但最终成功：返回原业务成功 schema；中间失败只留安全诊断，不向成功结果添加错误字段。

## 5. Wait Budget, Quotas & Cancellation

### 5.1 等待和竞争

| 场景 | 关键断言 |
|---|---|
| 两级全 blocked | 同时观察剩余候选；未 ready 前 0 HTTP，observer 无 reservation/permit；唤醒后重新扫描优先级 |
| 高低优先级同时可用 | 扫描时高优先级胜出，不由 observer 完成顺序决定 |
| 虚假唤醒 / 竞争抢占 | 反复扫描和实际阻塞消耗原候选预算，不重置；无 busy-loop 或无限等待 |
| 所有候选等待超时 | 一次有界终止，零伪造 HTTP attempt；等待超时不是语义拒绝 |
| observer 超时与其他 observer 唤醒竞争 | 超时项退出，不能因取消 losing observer 隐藏已跨过 deadline 的超时；其余仍可选择 |
| 某候选已经执行失败，其他暂 blocked | 不重新尝试已失败项；只等待未尝试项；超时保持代表性执行错误 |
| 多次实际等待/重检 | 每候选 SelectionBudget 以 retry.request_timeout_seconds 起始，各自计量阻塞；并行等待不把多个 observer 的时间相加 |
| reserve 之后另一 task 消耗 rate permit | 以底层原子 rate 裁决为准；首次 permit 共用剩余预算，无超发或第二份完整等待预算 |
| A 长时间 HTTP retry / 执行，后续选 B | 不引入整个 stage deadline，不将 A 的网络/backoff 时间扣作 B 的选择等待 |
| 候选内部还有其他 credential 暂受限 | 现有 CredentialPool 等待/fallback 完成前不抢占当前 invocation；原 budget 语义不变 |

### 5.2 共享资源与速率计数

- cap=1 的真实 credential gate：选中后转交首个 reservation，既有 invoke 不重复申请 capacity；若测试发生双 acquire 死锁，应失败而不是提高 cap。
- Alias A 的 m1/m2、公共/阶段候选、不同 Fetch 阶段和 LLM Search 同时争用同一 credential：实际 max_concurrency/rate windows/min_interval 不超限；已选操作持有 lease 直至既有 retry/fallback 结束，stage 输出校验在其外。
- Search 占满 A 的 rate 或 capacity、B ready 时 Fetch 可选 B；Fetch 占满 A 时 Search 仍使用既有 pool 等待/错误逻辑，不被路由到 B。Search 不改变新 scheduler 的 cursor。
- 不同 alias/credential 独立计量；同 alias 不因候选身份不同获得新额度。未配置 limits 的独立并发请求在前一请求结束前也能进入执行，不产生隐藏 gate。
- 预检查、observer、尚未发送的 preflight 失败均不扣 rate permit；每次实际发送（含 retries）计入原 credential rate，已发送请求不因失败或取消返还额度。
- 不重复构造客户端，不同时为未选中的候选预留容量。Web fetch credential 在调用 Judge 前按现有逻辑释放；LLM fallback 不持续占用 Web lease。

### 5.3 Cancellation & Cleanup

使用事件/barrier 注入取消，逐项验证停止后续 dispatch、释放首个 reservation 与底层 lease、取消并 join 所有 observer、传播 CancelledError、后续独立请求可取得同一资源：

- 等待 pool cursor lock、reserve/返回 reservation 的交接、全部候选 availability wait（含重复取消）。
- 选中 reservation 后、本地 preflight 前后、进入 credential pool 前、首次 rate permit 等待。
- 实际 HTTP send、HTTP/Protocol retry/backoff、既有 credential fallback。
- 候选失败返回后的外层 fallback 边界、阶段结果验证及成功结果返回边界（含未实际 yield 的 fake adapter/validator 所触发的 pending cancellation）。
- observer 清理与 reservation.release 正在 await 时再次取消。不可留下孤儿任务、阻塞锁、重复 release 导致负占用或未回收 lease；不得把取消记录为一般候选失败。
- 取消后无新增 retry/备用 LLM 请求。仅测试实际阶段任务取消，不假设 CLI/MCP 客户端断开自动触发新的 daemon 取消语义。保留现有 per-URL lock、singleflight、follower/leader cancel 及 shutdown 回归。

## 6. URL-Fetch & Non-target Regression

### 6.1 URL state / Same-body fallback

在现有 URLStore 和 FetchOrchestrator 测试或组合验收中使用实际可观察的 LLM scheduler。所有状态名称、正文字段、返回值与原公开契约一致。

| 场景 | 断言 |
|---|---|
| Keyword Search 自然附带正文 | Search 不调用 Judge/Clean/Safety/Focus；收录候选为 NEED_JUDGE |
| 缓存 Judge 首项失败、次项通过 | 同一原正文，零 Web fetch；按原转移继续 Clean/Safety |
| Fresh Web fetch 成功、Judge 首项失败、次项通过 | 只抓取一次；两个 LLM 对同一份原 messages 执行 Judge；继续既有 pipeline |
| Judge 合法否定（含在之前候选失败之后） | 不调用其他 LLM 重判；缓存候选清空转 NEED_FETCH 或 fresh Web scheduler 转下一抓取源，沿用原业务逻辑 |
| 缓存 Judge 全失败 | 保留 NEED_JUDGE 和正文；0 Web fetch；原 cached Judge error；后续请求只重新判断 |
| Fresh Judge 全失败 | 保留 NEED_FETCH；不写入新抓正文，不切换 Web provider；原 fresh Judge error（包括底层 error code 的现有映射） |
| Web A 正文被明确拒绝，Web B 的 Judge 依赖全失败 | 依赖失败终止，不继续 Web C，不将此前拒绝聚合成 UNAVAILABLE |
| Clean 首项失败、次项成功 | 只重试 Clean 阶段 invocation；不重复 Web Fetch/Judge；提交 content 并进入 NEED_SAFETY |
| Clean 全失败 | 保留 NEED_CLEAN 与原字段；下一请求从 Clean 继续 |
| Safety 首项失败、次项通过 | 不重复 Web Fetch/Judge/Clean；按原逻辑 READY |
| Safety 合法否定（含之前候选失败） | 不再选择其他 LLM，不返回正文或摘要；原 UNAVAILABLE 结果 |
| Safety 全失败 | 保留 NEED_SAFETY；不标记 UNAVAILABLE；下一请求只继续 Safety |
| Focus 首项失败、次项成功 | 仅生成请求级摘要，READY 正文保持不变；无 summary cache |
| Focus 全失败 | 保留 READY；返回原 stage error，不降级为完整正文 |
| READY 无 focus / UNAVAILABLE | 不触发新的 LLM 调用，保持原 literal response/正文 |
| 不同 URL 并发 Fetch | 共享底层 quota 与 pool cursor，不互相污染正文、attempted 或日志身份 |
| 同 URL 并发、取消及后续恢复 | 原 URL lock/singleflight 与原子状态提交保持；不覆盖已完成阶段 |

Fresh Judge 全失败后的下一次独立请求仍可能重新抓取，显式验证这是原有 NEED_FETCH 行为，而不是本次 fallback 需要重新抓取。不得把跨请求缓存修复列为本 issue 的成功条件。纯 Web provider 失败/语义拒绝、无 Fetch provider、Cheap Check、URL_NOT_ADMITTED 和 invalid URL 的既有测试全部保留。

### 6.2 Search and other unchanged paths

- LLM Search 的 Web/Paper/All scopes：配置多个 invocation，使用 barrier 证明并行 fan-out，过滤器匹配及 provider/model 交集保持原义；单个分支的全部 credential 失败时不路由到 Fetch pool，其他成功分支照常聚合，全部失败按原契约处理。
- 重复 Search invocation 仍按原配置执行，Web/Paper parser、合法空结果、admission、去重、JSONL ordering 和 paper provenance 均不变。显式 selector 未命中不使用公共 Fetch pool。
- Keyword/Academic/Agent Search 保留既有执行与过滤；所有 Search 不触发 Fetch 正文 LLM stage；OA Unpaywall 仍是单 resolver 及其现有 best-effort、no-match、credential fallback 行为。
- 现有 Web Fetch fetch_order、rate/capacity readiness、credential fallback、semantic outcome 聚合和 URL state 测试全部通过。新增 scheduler 不能改变 URL normalization、Web provider options、请求内容或各 vendor adapter。
- CLI `asg` alias、canonical CLI、Socket、MCP STDIO 与 Streamable HTTP 工具接口、错误 envelope、正文 literal response、成功 JSONL、缓存和生命周期保持原契约。

## 7. Observability & Safety

- 对成功、失败后成功、全失败、等待超时、合法拒绝和取消验证实际选中的 provider/model、stage、pool tier 与 request_id 的可关联性；credential namespace/index 仅来自既有实际身份。
- 使用并发且模型不同的两个 Judge 请求，控制失败/完成顺序交错，验证 Web Fetch 的 failed_stage=judge 依赖归因及 LLM 日志不会串到另一请求；不假设存在固定 judge_provider，不用共享 last_provider。
- 诊断中区分 availability observer、candidate selection、physical HTTP attempt、credential fallback、invocation fallback 及最终阶段耗尽。合法 ok=false 为完成事件；成功的阶段可含中间候选失败日志但不能记录误导性的最终失败。
- 合成 secret、带认证 URL、敏感 extra_body、正文/prompt 哨兵：检查新增事件和用户可见错误不泄露原值；保持既有 safe diagnostics、HTTP status/upstream code/type、长度限制与 debug preview 脱敏。不要改变既有 DEBUG opt-in 行为。
- 等待失败不伪造 HTTP attempts 或 credential index；取消不作为普通执行失败、不触发后续尝试。保留原错误码集合和 cached/fresh Judge 对外映射差异。

## 8. End-to-End Acceptance

通过现有本地 CLI/daemon acceptance harness 构造真实新配置、Runtime、client factory、凭证池、HTTP executor、LLM adapter、调度器、URLStore 及输出边界；仅上游依赖使用 MockTransport 或现有模拟接口。不得通过 monkeypatch 直接替换要验收的 scheduler 或 stage 路径。

最低代表性组合：

1. **Fresh fetch / nested fallback**：Search 收录 metadata-only URL；Web provider A 一次抓取成功；Judge 专属候选 L1 的多 credential 按原重试规则最终失败，公共 L2 合法通过；断言同一份正文、实际 HTTP/credential/model 顺序、无第二次 Web Fetch、原后续 pipeline 完成。
2. **Readiness priority / quota sharing**：Search 或独立 Fetch 使用同 alias 并占满实际 quota，Judge 专属候选暂不可用且公共候选 ready，选择公共；专属恢复后再次优先选它。用真实 gates 验证，不能仅伪造 ready flag。
3. **Stage validation / refusal**：合法 JSON object schema 错误使当前 invocation 失败并切换，不触发额外 credential retry；备用返回合法 Judge/Safety 否定时终止 LLM 选择，原业务拒绝路径生效。
4. **All fail / recovery**：缓存和新抓正文 Judge 全失败分别验证 NEED_JUDGE/NEED_FETCH；Clean、Safety、Focus 的失败状态及后续恢复保持原规则。不调用多余 Web 或已完成 LLM 阶段。
5. **Pool configuration / Search isolation**：迁移后的显式 Search invocation 与 Fetch 公共/阶段池同时存在，Search 并行及部分成功与筛选不变；公共池 cursor 不被 Search 消耗；无 Fetch 调用。
6. **Cancellation / logs**：实际阶段任务取消后无后续候选请求，原 URL 状态、lease/waiter 清理、并发日志归因正确；后续独立请求可用。保留现有 MCP/CLI 生命周期回归。
7. **Configuration migration**：旧配置启动/doctor 明确拒绝；新配置正常组装，LLM aliases、credentials、Search 和其他 provider 设置独立保留。至少覆盖公共池单项（原单模型等价路径）与四阶段独立配置（无需公共池）。

CLI/MCP 适配器不新增业务分支；优先用一套真实 daemon 验收核心路径，并通过现有两个 MCP transport/CLI 测试确认接口兼容，而不是为所有 scheduler 单元组合分别重复运行每种 transport。

## 9. Execution and Acceptance Gate

- 实施时先执行新增/受影响的定向 pytest，再运行完整测试集；以当前 CI 命令为基准：
  - `uv sync --locked --group dev --extra mcp`
  - `uv run --extra mcp pytest -v`
  - `uv run --extra mcp ruff format --check src tests scripts`
  - `uv run --extra mcp ruff check .`
  - `uv run --extra mcp mypy src tests scripts`
- 既有 CI Python 版本矩阵、文档构建、wheel/MCP smoke 和其他 required checks 继续通过，不修改 CI 来规避失败。
- 更新 config.example.toml、README、docs/public-interface.md、CHANGELOG 的 schema、迁移提示、策略及调度说明；正式 v4.0.0 版本发布按原流程处理。历史设计文档作为历史记录保留。
- 对仓库内旧 LLM 配置引用逐一检查；迁移当前示例、测试 fixtures/support（含 doctor、MCP、acceptance、integration、runtime、orchestrators），不删除原本有效的回归断言。
- 最终提交验收记录应列出实际执行命令、pass/fail/skip、测试环境、未验证路径及阻塞。未运行或仅由 mock 推断的能力不能标为真实上游验证通过。无新增 live 网络依赖，无新增第三方测试依赖。
- 对 #75 熔断/跨请求故障记忆及 #122 OA 多 Resolver 保持 out-of-scope；验证没有意外实现这些功能。

当前阶段只编写 spec，尚未实施或执行测试。测试文件清单为实施预期；若实际落地需要调整文件位置或合理补充回归，以覆盖以上行为、保持最小侵入为准。
