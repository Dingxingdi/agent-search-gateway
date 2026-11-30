# Architecture: Runtime Fetch LLM Provider Pools

- Issue: [#7](https://github.com/Dingxingdi/agent-search-gateway/issues/7)
- Baseline: v3.3.0 (`5c3e290`)
- Status: Approved design; implementation pending

## 1. Scope & Assumptions

### In Scope

- 为 `url-fetch` 的 Judge、Safety、Content Clean、Focus Summary 四个阶段引入两级 LLM invocation pool，支持按可用性选择和失败后切换。
- 将 Fetch LLM 调用配置改为公共 `fetch_llm.providers` 与各阶段 `fetch_llm.<stage>.providers` 数组。支持 `round_robin`（默认）和 `fill_first`。阶段池优先；阶段池暂不可用时可选公共池。
- 移除 `global_default_llm` 以及旧的 Fetch 单调用配置和字段继承；LLM Search 每项显式声明 provider/model，extra_body 省略为空表。作为下一次 v4.0.0 的 breaking configuration change，提供明确迁移提示，不自动修改用户文件。
- 复用每个 LLM alias 已有的 HTTP 客户端、CredentialPool、并发、速率、请求准备、协议及 HTTP 重试。新增调度只发生在四个 Fetch LLM 阶段。

### Todo / Out of Scope

- [#75](https://github.com/Dingxingdi/agent-search-gateway/issues/75)：跨请求故障记忆、熔断、冷却、自动恢复探测；本次不引入。
- [#122](https://github.com/Dingxingdi/agent-search-gateway/issues/122)：OA 多 Resolver 调度；本次不引入。
- 不改变 LLM/Agent/Keyword/Academic Search 的并行 fan-out、结果解析、部分成功、筛选、聚合、来源归属与输出；不引入 Search failover。
- 不改变 Web Fetch 优先级、URL admission、正文缓存、Cheap Check、URLStore 状态机、各阶段 prompt 或业务判断语义。不扩大正文缓存生命周期，不保存新抓取但 Judge 失败的正文以供跨请求恢复。
- 不添加新的 LLM 协议、供应商、依赖、全局并发/速率限制、整体请求 deadline 或 CLI/MCP 参数。

### Assumptions

- 一个 Fetch LLM 阶段只需要一个有效结果。候选项是同级可替代 invocation；多个请求可并发使用不同候选项，但单阶段不向多个 LLM 同时发送请求。
- `provider` 是现有配置 alias，不是协议名称；同一 alias 的模型、阶段与 Search 共享其 CredentialPool。
- 现有 FetchScheduler 已经区分 Judge 依赖失败与 Judge 语义拒绝；保留该边界。
- 主分支已有的 3.x 兼容政策要求对配置破坏性变更记录迁移、测试和 changelog；正式版本号随发布流程处理。

## 2. Architecture Summary

Runtime 从解析后的配置为每个已引用 LLM alias 构造一个既有 PooledLLMClient，并组装一个 Fetch LLM scheduler，持有一个共享的公共 invocation pool 和四个独立阶段 pool。LLMStages 仍负责 prompt 和输出校验；Fetch 阶段通过 scheduler 选择当前可用的 invocation，利用 PooledLLMClient 的预留接口进入原 CredentialPool，先完成其原有执行策略；候选项最终执行失败或阶段输出无效才尝试其他未尝试项。合法否定结果同样终止 LLM 调度。Search 继续用原 LLMClient 接口对选中的 invocation 并行调用。底层 client/gate 不复制；调度器不依赖 URLStore、Web scheduler 或供应商具体协议。

## 3. Design Decisions

### Configuration / Public Interface

#### Explicit invocation pools

- **Description:** 保留 `[llm_providers.<alias>]` 及 `credentials` / `credential_strategy` 等现有字段。删除 `global_default_llm`，删除 `fetch_llm` 与四个阶段表内原有直接 `provider/model/extra_body` 字段；改为下面的配置。每个数组项显式提供非空 provider/model，可选 extra_body（缺省为空表）；不继承其他 invocation 的字段。
- **Rationale:** 连接/凭证与 invocation 路由分离；统一 Search/Fetch invocation 的配置形状，同时不混淆两者调度语义。
- **Trade-offs:** 旧配置不兼容；曾依赖逐字段继承的用户必须将原先生效的完整 invocation 展开。
- **Rejected alternatives:** `fallbacks` 主备字段（用户选择同级池）；保留旧格式转换层（两种不同语义增加维护与歧义）；将公共与阶段数组仅按覆盖处理（失去公共池的可用性保障）。

示例（alias 与 model 为占位示例，需另有对应的有效 llm_providers 定义）：

```toml
[fetch_llm]
provider_strategy = "round_robin"

[[fetch_llm.providers]]
provider = "cpa"
model = "model-a"

[[fetch_llm.providers]]
provider = "openrouter"
model = "model-b"
extra_body = { temperature = 0.2 }

[fetch_llm.judge]
provider_strategy = "fill_first"

[[fetch_llm.judge.providers]]
provider = "gemini"
model = "model-c"

[[fetch_llm.judge.providers]]
provider = "cpa"
model = "model-d"

[[search_llm.providers]]
provider = "openrouter"
model = "search-model"
```

- 公共池及阶段池可以省略或为空；每个阶段的有效候选集合（该阶段池加公共池、去重后）必须非空。公共池可为空但四个阶段必须各自配置。
- 各池独立设置 provider_strategy，均默认为 round_robin；阶段策略不隐式继承公共池策略。没有阶段候选项时直接使用公共池及其自身策略。
- 启动/doctor 解析有效 Search 与 Fetch invocation 引用的全部 alias，沿用 provider、credential、环境变量及限额验证；未知引用和非法策略拒绝启动。配置不会主动向上游发出模型可用性探测。
- 检测旧 `global_default_llm` 表、Fetch 旧直接调用字段及新旧混用，并明确指出迁移路径。Search 缺失 provider/model 直接报告配置错误。仍遵守既有移除 default_max_concurrency 的约束。
- Search 的数组顺序与重复项语义不变；Fetch 池的去重规则不应用于 Search。CLI/MCP 工具签名、公共错误码、JSONL schema 不变。

#### Candidate identity and shadowing

- **Description:** Fetch candidate identity 为 exact case-sensitive (provider, model)，不包含 extra_body。一个池中重复身份是配置错误。若阶段池和公共池有相同身份，对该阶段以阶段项的完整配置为准；该公共项对该阶段永久遮蔽（包括阶段项暂不可用或已经失败时）。不修改公共池原列表，因此其他阶段仍能使用它。不同 model 即使共享 alias 也为不同候选项，每次阶段调用每个身份最多执行一次完整的 credential-pool invocation。
- **Rationale:** 防止同一模型因为两个层级或不同请求参数被重复尝试；允许同一 provider 提供多个不同模型。
- **Trade-offs:** 无法把仅 extra_body 不同的同模型项当作两个替代项；需要显式选择不同 model 或 alias。
- **Rejected alternatives:** 对 extra_body 哈希（请求参数不是路由身份）；只按 alias 去重（误跳过不同模型）。

### Runtime Model / Provider Integration

#### Separate invocation scheduling from credential execution

- **Description:** 新增 `scheduler/llm.py`，以小型内部协议操作 PooledLLMClient 的可预留接口。Scheduler 只协调候选项选择、尝试与失败传播。LLMStages 将相应的 prompt 和阶段输出验证操作交给 scheduler，验证仍由 LLMStages 定义。PooledLLMClient 扩展资源预留、等待及带 reservation/budget 的 text/json 调用；保留原 complete_text/complete_json 接口供 Search 原样使用。物理 HTTP/协议请求准备按实际候选项独立进行，使用相同的原始 messages，不复用上一候选的 serialized body 或截断结果。
- **Rationale:** 现有 PooledWebProvider / FetchScheduler 已提供类似预留模型，直接复用 CredentialPool 的能力，避免新增一套 gate 或将模型选择放入 OpenAI adapter。
- **Trade-offs:** 需要增加窄的内部接口和 Runtime 组装；不能只在原调用外加简单 for 循环，因为其内部等待会阻碍跳过暂不可用候选项。
- **Rejected alternatives:** 在 provider adapter 内实现跨 alias 路由（破坏边界）；直接依赖 Web FetchScheduler（Web 正文拒绝与 LLM 业务否定语义不同）；用 CredentialPool 再套一个具有虚构 credential 的池（重复配额/身份及不恰当的异常边界）。

### Concurrency / Scheduling

#### Priority among ready candidates

- **Description:** 每次阶段调用先扫描阶段池中未尝试且可预留凭证的候选项，再扫描未被遮蔽的公共池；池内根据 provider_strategy 定义扫描顺序。fill_first 每次从配置首项开始；round_robin 从该池共享 cursor 开始环形扫描，成功预留后将 cursor 移至所选项下一位置。未就绪的高优先级项不阻塞已就绪的低优先级项；没有任何候选项可预留才等待。等待唤醒后重新从高优先级池扫描，不按 observer 完成顺序直接发送。
- **Rationale:** 与 CredentialPool / Web Fetch 的可用性优先原则一致，保持可预测的优先级和公平性。
- **Trade-offs:** 阶段池持续可用时公共池可能不被调用，这是优先级预期；候选项是否可用取决于底层共享配额，并非保证严格轮流发出 HTTP。
- **Rejected alternatives:** 阶段池严格等待至超时（无谓阻塞）；hedged/racing LLM HTTP requests（重复费用，否定判断一致性问题）。

#### Shared state and availability budget

- **Description:** 公共 cursor 由四阶段共享，阶段 cursor 各自独立；池内扫描和 cursor 更新通过短临界区保证一致性，任何等待、请求、重试或校验不得持有该锁。每次阶段调用持有独立 attempted identities 和各候选项 SelectionBudget，遵循现有 FetchScheduler 的每候选等待预算（使用 retry.request_timeout_seconds）。同时观察所有剩余候选项的底层可用性，等待任一完成，取消并 join 其他 observer，计入实际等待时间；超时项退出本次调用，重新扫描剩余项。底层 reserve 和 first-send 等待共享对应预算；HTTP 执行、协议重试和之后的物理发送仍遵守已有语义，不新增整体 deadline。
- **Rationale:** 重用已有预算、取消和 reservation 生命周期，避免新的配额/调度抽象，避免单个阶段或模型复制 alias 配额。
- **Trade-offs:** 当全部候选最终失败，总耗时可以包含多个候选的既有重试和等待；同一 alias 不同 model 可能观察同一底层池，但 observation 不发 HTTP、不占额外 quota。
- **Rejected alternatives:** 全局并发阈值（违反已有无限制默认）；跨请求缓存失败（#75）；先永久选定 provider 再等待其任一 credential（不能按两级可用性挑选）。

#### One complete credential-pool operation per candidate

- **Description:** 选中候选项后将首个 reservation 及其剩余 SelectionBudget 传入原 CredentialPool.invoke；仍由原池进行 credential_strategy、执行失败后切换及 HTTP/Protocol Retry。外层在该操作和阶段校验完成后才决定结束或切换。所有路径释放首个 reservation；本地预检失败直接传播（预留可能已发生，但不得产生物理请求或 rate permit 消耗），不通过备用模型掩盖；取消及意外异常不作为候选项故障重试。输出校验失败属于当前候选项无法完成阶段，不回到底层重试或切换凭证。
- **Rationale:** 保持已有 retry/error classification 与配额边界；输入预检与依赖执行失败须有清晰边界，不能简单捕获所有 ExecutionFailure。
- **Trade-offs:** 在当前候选池已被选定后，其内部凭证等待仍可能延长当前尝试；这是保留既有凭证 fallback 语义的结果。
- **Rejected alternatives:** 每个 HTTP 失败立刻跨 alias（破坏既有 retry）；在 CredentialPool 内做阶段输出校验（会改变 credential retry 的既有边界）。

### State Management / Storage

#### Preserve URL and stage semantics

- **Description:** 调度器不读写 URLStore，不感知 URL 或 Web provider；同一阶段重用原始输入和 prompt。Judge/Safety 的合法 `ok=false` 为成功的业务结果，立即返回；原 Fetch 编排决定网页拒绝或不可用。执行失败耗尽候选项后传播既有 typed failure，由调用方沿用既有错误/URL 状态路径，不重新抓取、不重新运行此前已完成阶段、不绕过 Safety。
- **Rationale:** #7 解决 LLM 依赖可用性而非正文质量；#45 已解决 Web re-fetch 的错误归因。
- **Trade-offs:** 不修复所有候选都失败后跨请求重新抓取的成本；保持既有 URL 状态机。
- **Rejected alternatives:** 用第二个模型覆盖合法否定判断（语义与安全风险）；保存失败正文或添加状态（超出范围）；在多个模型间投票（改变业务契约）。

#### Runtime-local state only

- **Description:** pool membership/strategy 启动时确定；cursor 与既有 gate 状态仅存在 daemon 内存；attempted/budget 仅存在一次阶段调用。重启清空这些状态。不存在模型黑名单、余额追踪、冷却时间或持久化。
- **Rationale:** 与现有凭证设计一致，避免把 #75 纳入本次。
- **Trade-offs:** 连续独立请求可能重复尝试同一故障模型。
- **Rejected alternatives:** 隐式永久禁用、自动探测或持久化健康状态（需要独立恢复策略）。

### Observability / Security

#### Actual candidate attribution

- **Description:** 每个被选中候选的日志记录实际 provider、model、阶段、pool tier、失败/切换原因；保留已有每 credential 与 HTTP/protocol 的日志，最终耗尽记录一个阶段失败总结。LLMStages 已有 stage start/complete/fail/cancel 日志应对应实际 invocation。Web FetchScheduler 原 `judge_provider` 假定固定 provider，改为阶段依赖（如 fetch_llm.judge）及安全可用的本次失败信息，实际候选归因以关联 request_id 的 LLM 日志为准。不使用共享的 last_provider 可变状态。保留已有安全脱敏、长度限制；不在新增事件中输出 key、extra_body 值、原始页面内容或 prompt。
- **Rationale:** 多个并发 Judge 不应错配依赖标识；明确区分 Web fetch 与 LLM dependency failure。
- **Trade-offs:** Debug event metadata 会有少量变化；公开业务错误与输出契约不变。
- **Rejected alternatives:** 固定主 provider 日志（不再准确）；记录完整请求以解释路由（泄露凭证/正文风险）。

### Future Migration

#### Explicit breaking migration

- **Description:** 文档提供旧表迁移到新数组的完整示例：将先前有效的公共 invocation 写入 fetch_llm.providers；如旧阶段有不同 model/provider/extra_body，则把解析后的完整 stage invocation 写到对应数组。公共池现在对阶段池是低优先级候选，而非纯字段继承；如需严格复现各阶段固定调用且不允许公共池 fallback，将四阶段旧 resolved invocation 各自配置到独立池并省略公共池。Search 每项显式补全 model/extra_body（省略为空）。已有 llm_providers/credentials 不迁移。禁止自动写回用户配置。
- **Rationale:** 告知用户新语义以及如何保留旧执行行为。
- **Trade-offs:** 用户需手工调整 config；下一次包含该变更的正式发布应为 v4.0.0。
- **Rejected alternatives:** 混合新旧字段、隐式补全模型或无提示忽略旧表。

## 4. Component Catalog

| Component | Purpose | Key responsibilities | Internal interfaces | Dependencies | Owns state? | Data-flow role |
|---|---|---|---|---|---|---|
| config.py / resolved pool config | 解析候选项 | schema、策略、去重、迁移提示、引用校验 | resolve_llm_config, resolved pool/invocations | existing model/config types | immutable resolved config | validator |
| scheduler/llm.py | Fetch LLM 选路 | 两级可用性选择、cursor、attempted、等待、故障切换 | run_stage(stage, messages, validate) or equivalent | reservable LLM contract, SelectionBudget, logging | pool cursors; invocation-local state | coordinator |
| llm/stages.py | 阶段语义 | 生成原 prompt、校验 decision/text、实际 invocation 日志、原 Search/Agent methods | judge/safety/content_clean/focus_summary, search methods | scheduler, LLMClient, prompt builders | config/dependency refs only | transformer/validator |
| providers/contracts.py | 内部边界 | 定义可预留 LLM client 窄协议，不扩展 Search 所需接口 | reserve/wait/execute reserved | current contracts and types | no | interface |
| providers/pooled.py | LLM alias 凭证操作 | 准备本候选请求、转交 reservation/budget、调用原 CredentialPool | existing complete_text/json + reservable variants | CredentialPool, PreparedLLMClient | existing pool reference | adapter |
| runtime.py | 依赖装配 | 一次构造 alias clients，组装一公共及四阶段 pool 并注入 LLMStages | Runtime build/close | config, scheduler, existing HTTP assembly | runtime resources | assembly |
| credential_pool.py | 已有凭证调度 | 选择、等待、执行、释放、凭证 fallback | try_reserve/wait_available/invoke | gates, retry budget | shared per alias | coordinator (unchanged) |
| scheduler/fetch.py | 已有 Web 调度 | 保持 Web 执行失败、正文拒绝、Judge 依赖失败的区分；仅适配日志归因 | fetch_until_accepted | LLMStages, Web providers | existing | coordinator |
| orchestrators/fetch.py, URLStore | 已有业务流 | admission、状态提交、缓存、阶段依赖 | existing fetch/store interfaces | FetchScheduler, LLMStages | existing | unchanged |
| orchestrators/search.py | 已有搜索聚合 | 并行执行各 selected invocation，不进入新池 | existing search interfaces | LLMStages, providers | existing | unchanged |

## 5. Data Flow

### 5.1 start / doctor

```text
config resolver:
    reject legacy LLM configuration with migration guidance
    resolve search invocations (explicit provider/model, optional extra_body)
    resolve public + stage pool configurations independently
    validate duplicate identities within each pool, strategy, effective coverage
    resolve all referenced alias providers/credentials using current rules
    on invalid configuration: ConfigFailure; do not dispatch business requests

doctor:
    use same resolved configuration, run existing checks

Runtime.build:
    build exactly one PooledLLMClient + CredentialPool per referenced alias
    assemble public pool once and stage pools independently
    inject Fetch LLM scheduler and unchanged client map into LLMStages
    assemble existing Search/Fetch orchestrators
    on assembly failure: close resources by existing Runtime cleanup
```

### 5.2 url-fetch via CLI or MCP

```text
FetchOrchestrator (existing):
    enforce admission, acquire URL lock, read current record
    if cached ready: return current content or run Focus Summary if requested
    if cached candidate requires Judge: use LLMStages.judge on candidate
    if need_fetch:
        FetchScheduler selects/reserves Web provider as before
        obtain candidate using existing Web credential/retry path
        if cheap check rejects: continue Web fallback
        judge candidate through LLMStages.judge
        if valid decision.ok == false: continue Web fallback
        if LLM dependency fails: propagate; no further Web fetch
        if accepted: commit using existing state transitions
    run Content Clean / Safety only where previously required
    if valid Safety decision rejects: existing unavailable transition
    if LLM execution fails: existing error/state behavior
    if focus requested: run Focus Summary when previously required
    return result using existing contract

LLMStages (each required stage):
    construct original messages using unchanged prompt builder
    validate local stage inputs
    return scheduler.run_stage with stage-appropriate text/JSON
           operation and existing semantic validator

Fetch LLM scheduler:
    build per-call effective candidates:
        stage entries, followed by unshadowed public entries
    create independent selection budget for each identity
    while eligible unattempted candidates remain:
        atomically scan ready reservations in stage strategy order
        if no reservation: scan public pool using public strategy order
        if still none:
            observe availability of all remaining candidates concurrently
            remove timed-out candidates; cancel/join other observers
            recheck priority order
            continue
        mark selected identity attempted; advance its pool cursor on reservation
        try:
            prepare request for selected invocation using original messages
            if local preflight fails: propagate without fallback
            call existing CredentialPool.invoke(first=reservation, budget=budget)
            if terminal dependency ExecutionFailure: record; continue selection
            validate returned text/decision outside CredentialPool
            if expected stage-output validation fails: record; continue selection
            return valid output (including decision.ok=false)
        finally:
            release reservation
        if cancelled or unexpected error: propagate; do not dispatch alternatives
    propagate typed terminal execution failure; preserve existing boundary mapping
```

The pseudocode represents the resource and failure boundary, not an instruction to hold a pool lock during I/O or to duplicate prompt construction. A cancellation checkpoint is required before additional dispatch, consistent with CredentialPool.

### 5.3 LLM Search / Agent Search

```text
SearchOrchestrator:
    select configured invocations by existing provider/model filters
    execute all selected invocations concurrently as before
    LLMStages.llm_search_markdown / llm_paper_search_markdown:
        call existing LLMClient.complete_text(invocation, messages)
        -> same CredentialPool.invoke
        -> same adapter/HTTP/protocol retries
        -> same parse/aggregate/partial-success contracts
    Agent Search stays on existing Agent runner path
```

No fallback into Fetch pools for Search, including explicit selectors and all-failure cases. Keyword/Academic Search and OA remain unchanged.

## 6. Interfaces & Contracts

### Public configuration

- `fetch_llm.providers` / `fetch_llm.<stage>.providers`: ordered arrays of invocation tables; optional and possibly empty, with at least one effective invocation for every stage.
- `fetch_llm.provider_strategy` / `fetch_llm.<stage>.provider_strategy`: "round_robin" or "fill_first"; independently default round_robin.
- Each Fetch/LLM Search invocation: provider and model required, extra_body optional mapping. Existing reserved request keys model/messages cannot be overwritten.
- No new public fields in result schemas, socket or MCP tools, no new public ErrorCode.

### Internal contracts (illustrative signatures)

- ResolvedPool: immutable ordered tuple of LLMInvocation, provider_strategy. A candidate key is (provider, model), distinct from credential index or alias.
- ReservableLLMClient: existing LLMClient plus try_reserve(), wait_available(SelectionBudget), and reserved text/JSON operation with selected invocation, original messages, initial reservation and same budget. Preparation and dependency invocation boundaries must allow the caller to distinguish local validation from upstream failures without parsing exception message strings.
- Scheduler run_stage: resolves effective candidates for that stage, executes exactly one at a time, accepts typed output validator, returns existing StageDecision or text, or raises existing failure/cancellation. No dependencies on Web scheduler or store.
- Logging: actual candidate identity and safe diagnostics by request; no claim of an individual fixed judge dependency when multiple candidates may be involved.

### Expected changes

- New: `src/agent_search_gateway/scheduler/llm.py`.
- Modify: `config.py`, `runtime.py`, `llm/stages.py`, `providers/pooled.py`, `providers/contracts.py`, `scheduler/fetch.py` under `src/agent_search_gateway/`.
- Preserve: `credential_pool.py`, `rate_limit.py`, `concurrency.py`, `retry.py`, `providers/http.py`, `providers/llm/openai_chat.py`, `llm/prompts.py`, business orchestrators, store, CLI/MCP and other provider implementations. If implementation demonstrates an unavoidable additional edit, justify it rather than expanding scope silently.
- Update config.example.toml, README, docs/public-interface.md, CHANGELOG and affected config fixtures; add focused scheduler and end-to-end tests. Detailed error handling and testing specifications follow architecture approval.
