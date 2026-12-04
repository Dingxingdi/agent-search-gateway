# Error Handling: Runtime Fetch LLM Provider Pools

- 日期：2026-11-30
- 基线：v3.3.0（`5c3e290`）
- 工作树 / 分支：`design-llm-provider-failover-20261130`
- 对应 issue：[#7](https://github.com/Dingxingdi/agent-search-gateway/issues/7)
- 对应架构：`../architectures/20261130-llm-provider-failover.md`
- 状态：Error Handling 已获认可；遵循已认可的 Architecture，不包含生产代码修改。

## 1. Error Model & Ownership

保留现有 `errors.py`、HTTP retry、LLM protocol retry、CredentialPool、FetchOrchestrator 及公开 CLI/MCP 错误边界。新增 LLM scheduler 仅负责 Fetch 四阶段的 invocation 级选择、最终失败后的切换及阶段输出验证失败后的切换。不要在 scheduler 中新增 HTTP status code 列表、供应商专属错误识别或 retry policy。

| 类别 | 处理者 | 处理方式 |
|---|---|---|
| 无效启动配置或引用 | Config / Doctor / Runtime | 拒绝启动；不通过跳过成员降级为有效配置 |
| 本地输入/请求准备错误 | LLMStages / PooledLLMClient | 直接传播；不进入 LLM 候选项 fallback |
| 可重试上游执行错误 | 现有 HTTP executor / LLM adapter | 在同一 credential 内执行既有重试 |
| 终端 credential 执行错误 | 现有 CredentialPool | 根据既有策略尝试其他未尝试成员 |
| 终端 invocation 执行错误 | Fetch LLM scheduler | 尝试其他未尝试候选项 |
| 可预期的阶段输出校验失败 | LLMStages validator / Fetch LLM scheduler | 视为当前 invocation 失败；切换 LLM，不返回 credential pool 重试 |
| 合法阶段业务结果，包括 decision.ok=false | LLMStages / FetchOrchestrator | 接受结果并立即结束 LLM 调度；原业务编排决定后续操作 |
| 取消 / shutdown | 当前执行层及现有 daemon | 传播取消，回收资源，不启动新的候选项 |
| 非预期程序异常 | 原异常边界 | 直接传播，不伪装成候选项执行失败 |

错误边界必须按执行位置和既有类型区分，而非对 `ExecutionFailure` 的 message 做字符串匹配。该类型在现有代码中既用于部分本地请求准备错误，也用于上游执行错误；不能把整个阶段无差别包在 `except ExecutionFailure: fallback` 中。配置、preflight、实际依赖执行和阶段输出验证是不同边界。Search 现有调用与错误聚合路径不使用新增 scheduler。

## 2. Configuration / Startup / Doctor

### 2.1 启动配置错误

以下错误返回现有 `ConfigFailure(CONFIG_ERROR, ...)`，错误信息应标明相应的配置路径和成员索引（必要时标明候选项的安全身份），但不输出 credential 原值或完整 extra_body：

| 配置问题 | 处理 |
|---|---|
| 仍存在 `global_default_llm`，即使是空表 | 明确告知移除，并指向新配置及迁移说明 |
| 公共或阶段 Fetch 表仍使用直接 provider/model/extra_body | 拒绝旧格式及新旧混用，指出应迁至相应 providers 数组 |
| providers 不是合法表数组、成员不是表、必需 provider/model 缺失或非空字符串校验失败、extra_body 非表 | 配置错误，指出具体路径 |
| provider_strategy 不是 round_robin/fill_first，或类型不合法 | 配置错误，不静默使用默认策略 |
| 单池中重复的 exact (provider, model) | 配置错误，不考虑 extra_body 差异 |
| 某阶段在去重后无有效候选项 | 配置错误，指出缺少配置的阶段 |
| 引用未知 alias，或有效引用的 alias 的 protocol/endpoint/credentials/必需环境变量/限额不符合现有约束 | 沿用已有 LLM provider 配置错误；不静默跳过故障成员 |
| Search invocation 未显式提供 provider/model | 配置错误，不从 Fetch 或旧全局表补齐 |
| 已被移除的 default_max_concurrency 等旧配置 | 继续按既有迁移错误处理 |

公共池或阶段池缺省/为空本身不是错误，只要四个阶段各自仍有有效候选项。公共池与某阶段池重复身份不是错误：阶段项完整覆盖该公共项在该阶段的作用范围；不改变其他阶段对公共项的访问。Search 的重复调用与筛选语义保持原样，不应用 Fetch pool 的去重规则。extra_body 保留既有请求契约和保留键限制；本地请求准备错误不被当成 provider 可用性错误。

旧配置迁移由用户手工进行；既有逐字段继承必须先展开为完整 invocation。文档应说明公共池成为实际的低优先级候选集合，若要严格保留旧阶段各自固定的模型，应分别配置四个阶段而不设置公共池。不会修改用户配置文件或静默兼容旧格式。

### 2.2 启动与 Doctor

Runtime 在对外接受业务请求前完成校验和装配。每个实际引用的 alias 仍只构造一个 PooledLLMClient/CredentialPool；公共池和阶段池引用这些客户端，不复制物理 client、rate/capacity gate。装配或启动失败时沿用现有资源回收，关闭已构造资源一次，不留下半初始化 scheduler；不以另一个 alias 掩盖配置或启动失败。

Doctor 使用同一 resolved config，沿用对所有有效引用 LLM provider/credential 的现有诊断。不会为探测 model、鉴权状态、余额或 fallback 可用性发送新的 LLM 请求。Doctor 成功并不保证上游模型可用。取消及异常保留原生命周期边界。

## 3. Invocation Execution and Failure Boundaries

### 3.1 一次 Fetch LLM 阶段调用

1. LLMStages 按原逻辑校验本地阶段输入、构造原 messages；建立本次有效候选集合（阶段池优先，遮蔽重复公共项）及独立 attempted/budget 状态。
2. Scheduler 按两级池各自策略选取当前可用候选项，并从其共享 CredentialPool 获得首个 reservation。一个 identity 一次阶段调用最多进入一次完整 credential-pool invocation。
3. PooledLLMClient 针对实际 invocation 从原 messages 准备请求，独立执行现有输入预算及请求校验。此 preflight 在凭证执行异常捕获边界之外；失败直接传播。已持有 reservation 的话必须释放；未发出的请求不得消耗 rate permit。
4. 执行既有 CredentialPool.invoke，传入首个 reservation 及原剩余 SelectionBudget。当前 credential 的 HTTP / protocol retries、可重试判断、Retry-After、物理请求限额、其他 credential fallback 均遵循原实现。当前候选项最终抛出依赖执行 `ExecutionFailure` 时才进入 invocation fallback。
5. 在 CredentialPool.invoke 成功返回后执行 LLMStages 阶段输出验证。该验证不再占用底层 capacity lease，不触发 credential retry。合法结果立即返回；可预期的无效阶段输出触发 invocation fallback。预期校验错误使用既有 typed failure，不捕获任意 validator 缺陷来触发切换。
6. 候选执行/验证失败后记录安全诊断，完成 release 后重新从高优先级扫描剩余候选。取消或非预期异常直接向上传播，不进入此步骤。候选耗尽后按第 3.4 节处理。

可用性优先不意味着打断已经选中的 invocation。某个候选已进入 CredentialPool 后，即使同阶段另一候选变为可用，仍由既有池执行到正常结果或终端失败；不进行 hedging、投机 HTTP、抢占或并发重放。外层不新增任何 retry 轮次。

### 3.2 上游执行错误

以下 HTTP status 仅为描述当前执行路径的例子，不是新增的 LLM fallback 分类表。

| 上游事件 | 既有底层行为 | 新增 invocation 层行为 |
|---|---|---|
| HTTP 408/429/5xx、可重试 transport/timeout | 现有 HTTP retry/Retry-After，终端失败后由 CredentialPool 处理 | 仅在当前 pool 最终失败后切换 |
| HTTP 401/402/403/404 或其他现有不可重试 HTTP 错误 | 按既有分类终止该 credential 尝试，不额外强制重试同一错误 | 当前 pool 最终失败后切换 |
| HTTP 响应 envelope、空 completion content、JSON 解码/非 object 等既有 ProtocolFailure | 沿用 adapter 的 protocol retry 及 credential fallback | 当前 pool 最终失败后切换 |
| 当前 credential 或 alias pool 的限流/并发等待超时 | 现有 `rate_limit_wait_timeout` 等 typed execution failure | 若当前候选终止则切换 |
| 本地 invocation/provider mismatch、保留键冲突、input_budget_unfit、其他请求准备错误 | 现有 preflight 错误 | 不切换；保留原异常分类 |
| 请求或任务取消 | 现有 cancellation 传播 | 不切换 |
| 意外 TypeError/RuntimeError 等程序异常 | 现有错误边界 | 不切换，不重新归类为上游异常 |

不同 model 共享同一个 alias credential pool。一个 model 失败不等于整个 alias 永久不可用；其他 model 的 invocation 仍可参与本次调度，但共享同一底层速率及并发限制。没有跨请求黑名单、失败记忆、冷却或对 4xx 的新增永久禁用策略。

### 3.3 阶段输出校验

| 阶段 / 返回 | invocation 调度结果 | 业务结果 |
|---|---|---|
| Judge：合法 boolean ok=true | 成功，立即停止候选选择 | 现有接受正文路径 |
| Judge：合法 boolean ok=false | 成功，立即停止候选选择 | 现有拒绝正文路径，必要时切换 Web Fetch provider |
| Safety：合法 boolean ok=true | 成功，立即停止候选选择 | 现有 READY 转移 |
| Safety：合法 boolean ok=false | 成功，立即停止候选选择 | 现有 UNAVAILABLE 转移 |
| Judge/Safety：合法 JSON object，但缺少 boolean ok 或 reason 不是现有契约接受的字符串 | 当前 invocation 阶段输出失败，尝试下一项 | 不视为语义拒绝，不改变 URL 状态 |
| Content Clean / Focus Summary：符合原契约的非空文本 | 成功，立即停止候选选择 | 原业务逻辑 |
| Content Clean / Focus Summary：预期输出校验明确识别的非法/空白文本 | 当前 invocation 阶段输出失败，尝试下一项 | 不提交无效内容、不返回未请求的原文 |
| validator 内部非预期异常 | 直接传播 | 不兜底、不切换 |

严格保留 `LLMStages._parse_decision` 语义（ok 必须为 bool；reason 可省略，默认空字符串；如果提供则必须为字符串）及现有 text 非空/规范化要求。JSON object 层之后的 schema 校验不能回到 credential 层重试；HTTP/LLM adapter 本身已经判定为 protocol error 的输出继续使用原底层重试。不得通过更换模型重判一个合法否定结果，或降低 Safety 的要求。无新增投票、置信度阈值、提示词修复或自动重复阶段。

### 3.4 候选耗尽与错误代表

- 首个合法阶段结果立即结束本次调度，之前候选的失败只进入安全日志，不使成功结果附带错误或改变公开返回 schema。
- 全部候选未能产生有效结果时，保留现有 `ExecutionFailure` / `ProtocolFailure` 错误类型与 cause 链。沿用 CredentialPool 的代表性错误选择思路：若存在实际进入候选执行边界的失败（包括阶段输出校验失败），确定性地传播最后一个此类失败；若只发生可用性等待超时、没有实际候选执行失败，则传播现有 LLM selection timeout 分类（LLM_STAGE_FAILED，reason=rate_limit_wait_timeout）。不能用后来 observer 的完成顺序或取消覆盖实际执行错误。已选择候选在内部等待最终失败，也属于该候选的实际 invocation failure。
- 保留所有候选的安全诊断于 DEBUG 事件；不构造包含全部原始异常字符串的公开错误，不引入新公开错误码或新的序列化聚合异常。
- 本地 preflight 错误或意外异常属于立即终止路径；即使此前发生其他候选失败，也不以此前错误代替该终止原因。
- 保持现有对外错误映射：cached Judge、Content Clean、Safety、Focus Summary 仍通过原 FetchOrchestrator 边界处理 stage failure；fresh Web candidate 的 Judge 执行失败通过原 FetchScheduler 依赖异常路径，保留既有底层 error code / safe reason 与 diagnostic 字段（例如 HTTP status failure 可为 ALL_PROVIDERS_FAILED、协议错误可为 PROTOCOL_ERROR）。不将所有路径强行改成新错误码或统一映射为 LLM_STAGE_FAILED。纯 Web provider 耗尽的 FetchOutcome 规则保持原状。
- 无论之前是否有其他 Web provider 返回过被拒绝的正文，当前 Judge 依赖失败均终止当前 Fetch 流程；不得继续 Web fallback 或以此前语义拒绝掩盖依赖故障。

## 4. Availability / Budget / Cancellation

### 4.1 选择和等待

- 阶段池和公共池优先级只应用于当前可用的、尚未尝试且未超时的 invocation。阶段池暂时受限而公共池有可用项时直接选择公共池，不预先等待阶段池耗尽。
- 两级全部暂不可用时，参考现有 FetchScheduler，针对剩余候选的底层池等待可用性通知或 rate-ready 时间。observer 不预留 capacity、不消耗 rate permit、不发送 HTTP；唤醒后重新扫描优先级，不按 observer 完成顺序选候选。
- 每个有效候选拥有独立的 SelectionBudget，初始化为现有 retry.request_timeout_seconds。只有实际阻塞的选择/首个 permit 等待按既有规则计入该候选预算；重检、竞争、唤醒不能重置预算。并行观察同一等待时段不是将其他候选的等待相加；每个 observer 的实际等待及调度延迟按其自身预算计量。网络执行、retry backoff、其他候选的执行耗时不纳入新的全局 deadline。
- 等待超时的候选退出本次有效集合，记录其原因；若其他候选仍可用/可等待则继续。若多个 observer 同时完成，按既有有界等待清理模式收集真实超时，不能因取消 losing observer 而丢失已发生的超时。无剩余候选即终止，不 busy-loop 或重复给予新的预算。
- 候选的首个 reservation 传入原 CredentialPool.invoke；首个 HTTP permit 使用该候选剩余预算。可用性检查与实际 rate acquisition 之间发生竞争时，沿用现有 rate gate 和预算机制，不超发。内部后续发送及重试维持原 timeout 语义。
- 同一 alias 的不同模型、不同阶段和 Search 共享同一个 gate；不会因为 observer 数、两级 pool 或 invocation 数而增加可用额度。

### 4.2 Resource ownership and cleanup

- Pool cursor 更新与成功预留处于短临界区。等待 observer、网络调用、retry、阶段校验均在锁外执行；扫描未取得 reservation 时不推进 cursor。跨请求 cursor 与底层 credential cursor 均保留既有调度语义。
- 一旦 try_reserve 返回 reservation，获得者立即负责其生命周期；调用方在任何后续 await 或可失败操作之前建立 finally 清理保护。正常执行时转交 CredentialPool.invoke，外层仍通过现有幂等 release 做最终清理；本地请求准备失败、未能交接、日志/验证异常和取消均不泄露 lease。
- 仅持有当前选中候选的底层 reservation，不对备选项占位，不重复申请同一 capacity。每次真正发送仍按原 RateGate 计数；已经发送的请求不会因 fallback 或取消而返还速率额度。
- 观察者任务必须在继续选择/退出前取消并 join 未完成者，参考现有 join_cleanup 与 reservation.release 的取消安全做法；禁止 detached waiter、孤儿任务或共享锁滞留。
- 取消在等待、扫描、reservation 交接、preflight 前后、rate wait、HTTP send、retry sleep、credential fallback、阶段校验和 invocation fallback 的任一边界发生时均停止新增 dispatch；对无阻塞路径保留显式 cancellation checkpoint，避免 pending cancellation 下发送下一候选请求或返回未完成结果。
- 取消不记录为普通候选失败，不触发备用调用，不改变未提交 URL 状态。若清理遇到异常，遵守既有资源清理语义，保留主错误/取消及必要的安全诊断，不因此调度其他模型。沿用原 daemon shutdown 与 per-URL lock/singleflight 生命周期，不取消无关的其他请求。

## 5. URL State / Workflow Failure Semantics

与现有状态机保持一致，scheduler 不能访问 URLStore。以下状态指一次阶段调用完成或失败时最后已原子提交的 snapshot。

| 原状态 / 操作 | 合法成功或拒绝 | 全部 LLM 候选失败 / 取消 |
|---|---|---|
| NEED_JUDGE / 缓存候选 Judge | ok=true：原接受转移至 NEED_CLEAN 或 NEED_SAFETY；ok=false：原拒绝转移 NEED_FETCH | 保留 NEED_JUDGE 和原正文；不清除候选、不触发 Web Fetch |
| NEED_FETCH / 新抓正文 Judge | ok=true：按原方式提交 accepted candidate；ok=false：允许 Web scheduler 尝试其他抓取源 | 保留 NEED_FETCH；立即传播 Judge 依赖失败，不尝试下一 Web provider |
| NEED_CLEAN / Content Clean | 提交清洗后正文，进入 NEED_SAFETY | 保留 NEED_CLEAN，不覆盖 raw_content/content |
| NEED_SAFETY / Safety | ok=true：READY；ok=false：UNAVAILABLE | 保留 NEED_SAFETY，不标记 UNAVAILABLE |
| READY / Focus Summary | 返回合法摘要，保持 READY | 保留 READY；返回原摘要执行错误或取消，不返回完整正文作为隐式降级 |
| UNAVAILABLE / 重复 Fetch | 原 unavailable message，无 LLM 调用 | 不进入新调度 |

- 同一次阶段 fallback 重用原始输入 messages，不再进行 Web Fetch，也不重新运行已经成功的其他 LLM 阶段。
- 新抓取的正文目前仅在通过 Judge 后提交。因此当该 Judge 的所有候选都失败时，下一次独立 url-fetch 仍可能重新抓取。这是保留的现有行为，不为解决 #7 引入中间正文持久化、修改状态机或跨请求恢复机制。
- 缓存候选发生合法拒绝后清空正文、回到 NEED_FETCH 的规则不变；后续实际抓取发生纯执行失败时仍按现有 FetchOutcome 处理。
- Cheap Check、Web provider 选择、Web credential fallback、无 Fetch provider、纯 Web execution/semantic outcome 聚合均保持原行为。合法否定和依赖失败不得混淆。
- 已完成的 URLStore 原子提交不因后来阶段失败或取消而回滚。下一次请求从现有状态继续，不重复已完成的清洗/Safety 等步骤。Focus Summary 是请求级结果，不缓存。
- 所有 Search（含 LLM/Agent Search）继续原并行聚合、部分成功、过滤和 provenance 规则，不会进入 Fetch LLM scheduler；OA 维持原 best-effort 行为。禁止通过 Search 失败隐式调用 Fetch pool，反之亦然。

## 6. Observability / Public Errors

### 6.1 诊断归因

- 沿用现有 request_id、LLM stage、provider/model、credential namespace/index、HTTP attempt 和 safe diagnostic 机制。新增事件使用实际选中的 invocation 与 tier（stage/public），区分可用性等待、选中、终端 execution failure、阶段输出校验失败、切换、耗尽及取消；未真正选中时不得伪造 credential_index 或 model。
- 现有 llm_stage_started/completed/failed/cancelled 等实际执行日志应准确对应实际 invocation；合法 ok=false 属于 completed，不是 stage execution failure。中间候选失败应可定位，但整次阶段最终成功不产生误导性的整体失败。
- 记录单次阶段耗尽的安全摘要（例如 stage、attempted count、wait-timeout count、代表错误分类），不在每次物理 retry 上重复统计 invocation failover，不假设可用性观察等于 HTTP 调用。
- Fresh Judge dependency failure 保留 Web Fetch 的 failed_stage=judge 归因；不把该错误作为 Web provider 不可用或 Web credential failure。此前固定 judge_provider 字段必须适配多候选配置，可记录阶段依赖标识并关联实际 invocation 事件；禁止共享 last_provider 跨请求可变状态。
- 失败诊断使用已有 allowlist/redaction，保留原 HTTP status 与上游 code/type 安全区分。不得输出未经脱敏的异常堆栈/响应、认证原值、extra_body 值、正文、prompt 或附带认证的 URL；不扩大现有 opt-in DEBUG preview 的能力。日志格式、错误清理与 cancellation 使用原安全边界。

### 6.2 对外接口与生命周期

- CLI/MCP 请求格式、公开错误码集合、成功输出、JSONL schema、unavailable message 保持原契约。唯一有意破坏性变化为 LLM 配置 schema；启动/doctor 对旧字段报告明确迁移错误。
- 配置无效不可启动半可用 daemon；执行失败不可返回假成功或把依赖故障转成 unavailable message。已有 shutdown 与客户端断开行为不变；本设计不把 CLI/MCP 断开等同于新增的 daemon 全链路取消机制。
- 调度状态在 Runtime 生命周期内存在；重启清空 cursor/attempted/gate state 的行为沿用原机制。不写入错误历史、provider 健康记录或跨请求禁用状态，不解决 #75。

## 7. Review Boundaries

本设计保留既有错误分类、重试/credential fallback、公开错误映射以及 URL 状态路径；新增的失败处理只属于 Fetch LLM invocation 层。细化点包括：明确区分本地 preflight 与依赖执行（不能仅依据 ExecutionFailure 类型宽捕获）；阶段合法否定不切换；阶段 schema 校验错误跨 invocation 切换但不跨 credential 重试；候选耗尽优先保留最后一个实际 invocation 失败；等待预算与首个 reservation 交接、取消、限额及并发归因不变或按现有机制扩展。下一部分 Testing Spec 将验证以上边界，尤其是超时竞争、取消/资源回收、共享 quota、同一正文 fallback、四阶段状态恢复及配置迁移。
