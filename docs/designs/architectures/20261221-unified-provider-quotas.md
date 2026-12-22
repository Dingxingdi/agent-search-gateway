## Architecture: 统一提供商配置与按 API Key 共享限速

基线为 `v10.1.0`（`485c866`）。这是待评审的目标设计。第 6 节给出迁移后的 TOML 和请求示例。

### 1. Scope & Assumptions

#### In Scope

- 保留 TOML。内置提供商和自定义 LLM 共用 `providers` 命名空间。一个提供商声明一次凭证，分别配置 Web、Academic、Fetch 和适用的内部 Resolve。
- 按实际 API Key 共享请求窗口、最小发送间隔、并发名额和 429 冷却。无 Key 的 HTTP 服务与本地 Antigravity 分别确定限速范围。
- CLI 和 MCP 共用 Search 选择规则。LLM 和 Antigravity 都能生成网页结果、论文结果和 Fetch 正文候选。沿用现有结果类型、论文聚合、URL 状态机及 Fetch 后处理。
- 同步迁移配置加载、启动检查、doctor、请求校验、运行时装配和公开示例。

#### Todo

- 跨进程协调、重启后恢复额度、按账户合并多把不同的 Key、按模型或接口细分限额暂不纳入本次变更。
- 网关不探测出口 IP，不推断供应商的实际计费账户，不为模型新增浏览器或校验其是否访问了网页。
- dblp 在本次只迁移配置路径。新地址、可用性和恢复支持的判断由 [#156](https://github.com/Dingxingdi/agent-search-gateway/issues/156) 单独跟进。

#### Assumptions

- 一个账户或组织通常使用一把 Key。两个生效的 HTTP 凭证，只要取到的 Key 完全相同，就消耗同一份配额。不同的 Key 分别计数。
- 一次启动对应一个前台守护进程和事件循环。CLI 和 MCP 连接到同一守护进程时共享状态。环境变量在启动或执行 doctor 时读取，轮换 Key 后重启生效。
- 用户自行选择模型和可用的上游工具。网关负责格式解析和现有内容检查，结果的真实性与完整性取决于上游。

### 2. Architecture Summary

`resolve_config` 先从内置注册表和 TOML 得到按名称排列的提供商，再解析生效凭证并为相同的限速对象分配同一个内部引用。`Runtime.build` 为每个提供商创建一个有序的凭证池，给每个成员绑定该提供商启用的适配器，并按内部引用复用并发名额和发送限速器。Search 按名称和接口生成并发调用计划，Fetch 按 URL 和可用性依次选择正文候选。两条路径最终通过已绑定的 HTTP 执行器或 Antigravity 进程执行，结果分别进入现有搜索聚合与正文处理流程。

### 3. Design Decisions

#### Runtime Model

##### 一个提供商共用一组凭证，各接口保留独立的请求配置

- **设计**　合并内置注册表中同名的接口描述。`valyu` 提供 Web、Academic、Fetch，`alphaxiv` 提供 Academic、Fetch，`epochal` 提供 Web、Fetch。内置名称始终保留。只有使用 `type = "llm"` 的自定义名称可以新增，必须声明受支持的协议和端点类型。`antigravity` 是固定内置名称。
- **理由**　同一提供商的所有接口都能使用同一份有序凭证列表、同一个 `credential_strategy` 和游标。请求模型、默认参数和启用开关可以独立调整。
- **代价**　每个成员都要满足所有已启用接口的连接和认证要求。曾经为两个接口分配不同账号的配置需要人工核对，合并后两个接口都能使用全部成员。
- **未采用的方案**　继续保留五个独立的配置根表会重复声明凭证。按接口再引用成员子集会增加选择、回退和未覆盖接口的组合，当前没有这个需求。

#### Interface / Protocol

##### 用调用条目中的 interface 限定 Search

- **设计**　`providers` 的键只能是提供商名。数组中的每个条目可指定 `interface = "web"` 或 `"academic"`。省略时逐一尝试该提供商已启用的搜索接口，按各自的输入规则绑定。`include_others` 只补充整个请求中没有点名的提供商。
- **理由**　同名的两种搜索实现可以各自调用，也可以一次选中。指定单一接口时，补充其他提供商不会重新启用该名称下的另一接口。
- **代价**　不指定接口时，未来新增并启用的搜索接口也会参与请求。每个条目可能产生多次付费调用。对次数敏感的调用者应显式选择接口。
- **未采用的方案**　`web:valyu` 等带前缀的选择器会把内部实现类别暴露为语法。强制指定接口会使一次选择全部接口需要重复写条目。该约定处理 [#151](https://github.com/Dingxingdi/agent-search-gateway/issues/151) 提到的选择歧义。

#### State Management

##### 选凭证按提供商，共享限速按实际值

- **设计**　解析配置时建立临时索引。每个生效凭证得到一个仅在本次装配中有效的 `QuotaRef`。相同引用只创建一份 `RateGate` 和并发容量。成员索引、适配器、代理、认证方式、重试次数、池游标和本次已尝试成员集合仍由各自的调用方持有。
- **理由**　内置 `deepseek` 和自定义 `deepseek_llm` 即使使用不同的环境变量名、URL 和模型，也可能向同一账户发请求。装配时比对一次，发送时只需使用执行器持有的引用。
- **代价**　独立服务恰好使用相同密钥文本时会互相限速。两处静态策略必须一致，出现冲突就拒绝启动并列出两条配置路径。轮换成不同的值后自然分开。
- **未采用的方案**　按变量名、提供商或客户端对象分组都会漏掉同值凭证。与 [#119](https://github.com/Dingxingdi/agent-search-gateway/issues/119) 中显式指定分组的思路相比，自动分组省去额外配置，也放弃了手动拆分同值 Key 的能力。

##### 无 Key 的服务按可稳定识别的范围共享

- **设计**　公共 HTTP 服务按内置提供商名共享。`open_websearch` 按配置的服务实例地址共享。Antigravity 的并发和启动速率按固定名称共享。同一范围内也执行静态策略一致性检查。
- **理由**　限速边界可以在启动时确定，支持匿名成员和带 Key 的成员并存。联系邮箱只用于满足上游的请求要求。
- **代价**　多个出口访问同一公共服务时可能限制得更严。多个网关经过同一出口时上游仍可能返回 429。
- **未采用的方案**　每条匿名凭证分别计数会重复放大额度。探测公网 IP 需要额外网络调用，也无法准确反映每次请求的代理路径。

#### Storage / Persistence

##### 限速状态随 Runtime 销毁

- **设计**　时间窗口、最后发送时间、冷却截止时间和已占用名额仅驻留内存。URL 内容仍由 `URLStore` 管理。Search 文件与缓存键不包含凭证身份。
- **理由**　同一守护进程已集中处理 CLI 和 MCP 流量，现有资源生命周期足以覆盖所有调用方。
- **代价**　重启会清空本地计数与冷却。上游仍可能按重启前的请求限速。
- **未采用的方案**　数据库或外部协调服务能跨进程同步，但会引入持久身份、锁和额外的运行依赖。

#### Provider Integration

##### LLM 与 Antigravity 按接口选择提示词和解析器

- **设计**　Web 复用现有 `## Result`。Academic 从 `07f81cb` 的父版本 `6fae8bd` 取回论文提示词、解析器和对应的字段校验，输出 `PaperSearchHit`。Fetch 增加 `## Content` 和 `## Unavailable` 两种回答，输出正文候选或明确的语义失败。具体模板见 6.4。
- **理由**　两个执行后端只需各自生成文本。论文、网页和正文仍由各自已有的下游组件处理。Fetch 候选提供商和 `fetch_llm` 的后处理角色可以独立启用。
- **代价**　格式不合规的生成内容会触发失败。模型可能生成看似合规但与来源不符的文字。`focus` 只在通过安全检查后用于摘要，以便缓存能供其他问题复用。
- **未采用的方案**　恢复独立的论文工具会复制选择与聚合流程。让生成的正文绕过 Judge 和 Safety 会改变现有内容接收条件。

#### Concurrency / Scheduling

##### 逻辑调用占并发名额，每次发送消耗窗口

- **设计**　`CredentialPool` 按提供商选择成员。一次占用覆盖该成员的一次适配器操作，包括内部重试和并行子请求。每次进入 `HttpExecutor` 的实际发送尝试前都需通过共享 `RateGate`。Antigravity 每次启动 `agy` 进入独立的启动限速器。
- **理由**　HTTP 重试和并行分支都可能消耗上游额度。并发上限保护逻辑调用的生命周期，可沿用现有预约和清理代码。
- **代价**　一项操作的多个并行 HTTP 分支可同时在途。退避期间仍保留该成员的逻辑名额。预选成功只能说明当时可用，发送前仍可能排队。
- **未采用的方案**　只在选凭证时扣一次会漏算重试。把同一并发名额再交给子请求或 Judge 获取，在 `max_concurrency = 1` 时会造成自我等待。

##### 收到有效的 429 冷却指示后按同一限速范围延后发送

- **设计**　每个 HTTP 限速范围都持有可更新的 `RateGate`，包括未配置静态限制的范围。HTTP 429 携带可解析的 `Retry-After` 时立即延长共享截止时间。新任务可选择其他就绪成员，原请求的 HTTP 重试仍绑定当前成员。
- **理由**　同一把 Key 的其他请求也需要遵守上游给出的等待时间。即使该次 429 已耗尽重试次数，后续任务仍能看见冷却。
- **代价**　上游若只对单个接口限流，其他接口也会等待。冷却超过本地等待预算时，本次选择可能失败，冷却本身不会被清空。
- **未采用的方案**　仅让收到 429 的协程休眠会放过并发调用。为缺失或无效的响应头臆定全局冷却时间会改变现有重试策略。

#### Security

##### 临时比对密钥，持久配置只引用环境变量

- **设计**　在配置解析的局部作用域内，使用已通过现有校验的 `SecretValue.reveal()` 值进行精确匹配，不额外转小写或裁剪。完成后只保留原有认证所需的秘密对象和不含密钥的内部引用。成功、失败路径都释放临时索引。索引、明文和可复用指纹不得进入诊断、序列化结果、异常或对象表示。
- **理由**　HTTP 执行器在发送之前已经知道应使用哪个限速器。无需解析请求头、请求体、URL 或提供商签名。
- **代价**　启动阶段有短暂的密钥值索引，必须限制作用域并避免异常上下文携带原始输入。
- **未采用的方案**　每次请求都从认证材料提取身份需要逐一理解不同协议，并会扩大读取密钥的代码范围。

#### Observability

##### 诊断信息跟随当前调用

- **设计**　用现有 `credential_context` 传播调用方名称、接口或处理阶段及从零开始的 `credential_index`。共享限速器只保存时间和计数。`OptionPrivacy` 依据实际选中的接口默认值和显式参数决定脱敏，新增的生成式 Fetch 也走相同规则。
- **理由**　同一 Key 对应多个提供商时，等待日志仍需准确指出本次由哪个接口触发。doctor 可以报告策略和冲突路径。
- **代价**　仅靠生产日志无法跨进程按密钥关联调用。排查时需要结合本地配置。
- **未采用的方案**　把首个创建限速器的成员记作所有事件的来源会误报。输出凭证摘要会增加不必要的关联信息。

#### Future Migration

##### 一次切换到统一 TOML 和无前缀选择器

- **设计**　只接受新表结构和按名称选择的请求。遇到任何旧根表或带冒号的名称均在执行前拒绝。第 6.5 节列出逐项迁移规则。
- **理由**　旧表中的同名条目可能有不同代理、端点、凭证集合或策略。只有配置维护者能判断哪些账户可授权给哪些接口。
- **代价**　部署需要同步更新守护进程、配置、CLI、MCP 客户端示例及自动化脚本。
- **未采用的方案**　静默拼接旧凭证可能扩大账号使用范围。长期双读会让策略冲突与选择优先级难以解释。

### 4. Component Catalog

表中 `QuotaRef`、`QuotaState` 和按成员组合的适配器是拟增加的内部结构。其余组件在已有职责上扩展。

| Component | Purpose | Key Responsibilities | Public Interfaces | Dependencies | Owns State? | Data-Flow Role |
|---|---|---|---|---|---|---|
| CLI / MCP `GatewayAdapter` | 接收请求 | 解析输入，维持各自返回形式 | `search`、`fetch` | 请求模型、socket 客户端 | 无配额状态 | 输入与输出 |
| `ForegroundDaemon` / doctor | 服务入口与检查 | 解析配置，分派请求，管理启停或生成检查报告 | `start`、`_dispatch`、`run_doctor` | 配置、Runtime、协议 | 守护进程持有 Runtime | 协调 |
| `config.py` 与内置注册表 | 统一配置 | 校验能力、参数、引用、策略一致性，生成有序描述 | `load_toml`、`resolve_config` | TOML、环境变量、协议校验器 | 解析期间的临时索引 | 校验与转换 |
| `Runtime` / `_HTTPAssembly` | 装配 | 复用限速状态，创建成员、接口视图与执行器，统一释放客户端 | `build`、`build_pool`、`aclose` | 已解析配置、`_RuntimeResources` | 客户端、池和限速对象 | 构造 |
| `CredentialPool` / `CredentialReservation` | 选择凭证 | 预选、等待、游标、单次消费、异常清理、成员回退 | `try_reserve`、`wait_available`、`invoke`、`consume` | 有序成员、共享容量和 `RateGate` | 每个提供商的游标，单次预约 | 调度 |
| `QuotaState` | 共享配额 | 并发租约、窗口、最小间隔和冷却 | 容量对象、`next_available_in_seconds`、`permit`、`defer_until` | 单调时钟、原有容量与限速实现 | 每个引用一份 | 发送控制 |
| `HttpExecutor` / Antigravity runner | 执行外部操作 | HTTP 逐次发送与响应头处理，或进程启动及回收 | HTTP 请求、文本生成 | 限速器、传输协议或 `agy` | 当前尝试和重试预算 | 外部 I/O |
| `SearchCatalog` / `prepare_plan` | 绑定搜索 | 选择接口，合并参数，校验并记录跳过项 | `SearchRequest → SearchPlan` | 接口视图与输入绑定器 | 只读目录、请求内计划 | 校验与转换 |
| `SearchOrchestrator` | 汇总搜索 | 并发执行、网页入库、论文聚合、OA 补全与结果文件写入 | `search` | 搜索适配器、解析器、`URLStore`、结果写入器 | 本次调用的结果批次 | 协调与输出 |
| 原生适配器和文本解析器 | 隔离上游格式 | 将协议响应转成网页、论文或正文候选 | `WebBatch`、`PaperBatch` 的输入，`URLFetchCandidate` | 各协议与提示词 | 无调度状态 | 转换 |
| `FetchScheduler` | 选择正文 | URL 适配检查、预约、候选回退、基础检查及 Judge | `fetch_until_accepted` | `ReservableFetchProvider`、`LLMStages` | 每次运行的候选和预算 | 调度 |
| `FetchOrchestrator` / `URLStore` | 处理正文 | 同请求合并、按 URL 串行处理、维护正文状态与摘要 | `url_fetch`、`URLRecord` | Fetch 调度器和后处理 | 进程内 URL 记录与锁 | 协调、存储与输出 |
| `LLMStages` / LLM 调度器 | Fetch 后处理 | 阶段池优先，公共池回退，执行完整模型调用 | `judge`、`content_clean`、`safety`、`focus_summary` | 复用已装配的 LLM 客户端 | 各阶段和公共池的选择状态 | 后处理 |

### 5. Data Flow

#### 5.1 启动与重新加载配置

```text
CLI start [--debug] → ForegroundDaemon.start
  准备结果目录与 socket，已有运行实例或路径不可用 → 按现有启动失败处理
  data = load_toml(config_file)
  config = resolve_config(data, registries, environ)
    检测旧根表，合并同名内置能力，检查自定义名称、类型、接口与参数
    解析 fetch.order、fetch_llm 公共池及各阶段引用，标出实际要加载的提供商
    对每个已激活的 HTTP 成员
      校验所有已启用接口所需的连接和认证字段，解析环境变量
      owner = 按 6.2 计算的临时匹配值
      首次出现 → 记录 (QuotaRef, 规范化策略, 首条配置路径)
      再次出现且策略冲突 → config_error，附两条路径与差异字段
      给成员绑定同一个 QuotaRef
    释放临时索引，返回不可变的配置描述
  TOML、参数、引用、凭证或策略无效 → 不接受业务请求，不调用上游业务接口
  Runtime.build(config)
    按 QuotaRef 建立 QuotaState
    _HTTPAssembly.build_pool 为每个提供商创建一次有序成员和接口视图
    装配 Antigravity runner、SearchCatalog、FetchScheduler、LLMStages 和 URLStore
    生成 OptionPrivacy 并将各视图交给两个 orchestrator
  构造、绑定 socket 失败或启动取消 → 关闭已登记资源，清理本次拥有的 socket
  成功 → 等待客户端连接
修改配置或轮换凭证 → stop 成功后再次 start，重新执行上述流程
```

#### 5.2 doctor

```text
CLI doctor → run_doctor → _configuration_checks
  使用与 start 相同的 load_toml 和 resolve_config，含同值 Key 策略校验
  配置失败 → 报告安全的配置路径与字段，保留可独立完成的其他检查
  配置成功 → 按提供商、接口和成员展示启用情况及限速策略
  对应的 open_websearch 实例需要检查时 → 沿用现有独立健康检查及超时
  汇总目录、配置和健康检查结果 → render_doctor，依结果返回退出码
  不新建业务池，不修改在线 Runtime 的游标、窗口、缓存或冷却
```

#### 5.3 CLI Search 与 Fetch

```text
CLI search [--keywords ...] [--question ...] [--providers JSON] [--include-others]
  → _request_from_args → parse_search_request → SearchRequest
CLI fetch URL [FOCUS] [--options JSON]
  → _request_from_args → 校验 URL、focus 与 options → URLFetchRequest
参数或 JSON 无效 → 本地失败
合法请求 → socket → ForegroundDaemon._dispatch → _dispatch_business → 5.5 或 5.6
连接失败或守护进程返回错误 → 安全错误信息与非零退出码
成功 → Search 打印单个 JSONL 文件绝对路径，Fetch 打印最终文本
客户端中止等待 → 保留既有守护进程工作流生命周期
```

#### 5.4 MCP Search 与 Fetch

```text
MCP search(keywords?, question?, providers?, include_others?) 或 fetch(url, focus?, options?)
  MCP server 先做参数结构校验，失败 → INVALID_PARAMS
  GatewayAdapter.search / fetch → 与 CLI 相同的请求模型 → _execute → 同一个 socket
  业务失败或连接异常 → 安全的工具错误
  Search 成功 → _read_result 校验结果目录并读取文件，原样返回 JSONL 文本
    路径越界或读取失败 → 工具错误
  Fetch 成功 → 原样返回正文、摘要或既有不可用文本
```

#### 5.5 守护进程处理 Search

```text
_dispatch_business → 分配 request_id，建立脱敏上下文 → SearchOrchestrator.search
  prepare_plan(request, catalog)
    检查非空输入，校验全部选择器和数组，记录所有显式提及的提供商名
    遍历 TOML 提供商顺序
      已点名 → 按请求数组顺序逐项处理
      未点名且（省略 providers 或 include_others 为真） → 使用一个空条目
      其他 → 跳过
      显式名称没有已启用的搜索接口或显式接口不可用 → bad_request
      对每个条目按 web、academic 顺序展开匹配的已启用接口
        合并并校验本接口的参数，绑定 keywords / question
        输入不匹配 → 记录 skipped
        其余 → 追加带有 (名称, 接口, 条目序号) 的类型化调用
    任一选择或覆盖非法 → bad_request，尚未调度任何调用
    没有可运行的调用 → no_search_providers
  _collect_calls 按计划发起并发任务
    原生 → WebCall 或 AcademicCall → 对应适配器 → 5.7
    LLM / Antigravity → 依接口构造提示词 → 5.7 → 对应解析器
    成功 → WebBatch 或 PaperBatch，允许合法的空批次
    调用超时、协议失败或解析失败 → 该调用失败，保留其他成功批次
    工作流取消 → 取消并回收所有剩余任务，向上传递取消
  全部调用失败 → all_providers_failed，不发布文件
  按计划顺序汇总成功批次，保留各调用内部的分支与来源顺序
  _admit_web_hits → 规范化、去重，保留重复 URL 可以贡献的正文
  finalize_paper_hits → 合并论文，按已有 DOI 条件调用启用的 Unpaywall → 5.7
    沿用现有 OA 补全及结果入库规则
  从网页输出中移除与最终论文落地页重合的 URL，保留已入库的正文
  write_mixed_results → 先 web 后 paper，返回路径，写入失败按现有错误退出
```

#### 5.6 守护进程处理 Fetch

```text
_dispatch_business → FetchOrchestrator.url_fetch(url, focus, options)
  规范化 URL 与 focus，预检各提供商选项 → 无效时在读缓存或发送前拒绝
  以 (url, focus) 合并并发同请求 → URLStore.serialization(url) → 读取 URLRecord
  循环检查状态
    NEED_JUDGE → 对已有候选执行 cheap_check 和 Judge
      接受 → accept_candidate，拒绝 → reject_candidate，继续 NEED_FETCH
    NEED_FETCH → FetchScheduler.fetch_until_accepted
      按 fetch.order 和声明顺序取支持该 URL 的提供商，无匹配 → no_url_fetch_providers
      从前至后尝试预约，先选就绪的提供商
        全部忙 → 等待最早可用者或某项预算到期，撤销其余等待任务，重选
        某项预算用尽 → 移除此项并记执行失败
      fetch_reserved 使用已有预约 → 5.7，退出成员操作时先释放名额
        原生适配器 → 标准候选
        LLM 或 Antigravity → 使用 URL 提示词 → 解析 6.4 的正文或不可用标记
      执行失败或非法响应 → 记录失败，继续其他提供商
      明确不可用、cheap_check 失败或 Judge 否决 → 记语义失败，继续其他提供商
      Judge 执行失败 → 结束本次工作流，保留可重试状态
      首个获准的候选 → accept_candidate，停止找其他提供商
      全部耗尽且出现过语义失败 → mark_unavailable
      只有执行失败 → all_providers_failed，不写不可用缓存
    NEED_CLEAN → 只有缺少 content 时才调用 content_clean，更新记录
    NEED_SAFETY → 调用 safety，通过则 mark_ready，否则 mark_unavailable
    READY → 无 focus 返回正文，有 focus 调用 focus_summary 返回摘要
    UNAVAILABLE → 返回现有不可用文本
  各后处理阶段 → LLMStages → 从阶段池及公共池选择就绪模型 → 5.7
    阶段执行异常按既有边界传播，不当作模型的否决
  任意路径退出 → 释放 URL 串行锁，回收预约和等待任务
```

Fetch 继续使用当前的请求合并键和 URL 缓存键。`options` 参与预检和新调用，不强制刷新已有结果。Fetch 上游收到目标 URL，只有 `focus_summary` 收到用户的 `focus`。

#### 5.7 共享执行路径

```text
原生 HTTP、LLM 生成、Unpaywall、Fetch 后处理 → 对应提供商的池
  使用传入的预约或创建本次选择预算，初始化已尝试成员集合
  按 credential_strategy 查找未尝试成员
    预览 gate 和容量，不消耗请求次数
    无就绪成员 → 等待容量释放或最早可发送时间，再检查
    超过选择预算 → rate_limit_wait_timeout
  原子取得成员的共享并发租约，reservation.consume 只执行一次
  进入当前调用的 credential_context，调用该成员对应的适配器
    每个 HTTP 分支、分页和重试分别执行
      准备请求并通过输入限制 → RateGate.permit → HttpExecutor 发送
      获取响应头 → 如为 429，立即按 6.2 处理共享冷却
      执行有界读取、响应检查与现有状态处理
      可重试错误且尚有次数 → 按原策略等待，同成员重新申请发送许可
      成功 → 返回适配器结果
      超时、终止性失败或重试耗尽 → 按既有边界返回 ExecutionFailure
  finally → 释放本次租约，完成取消清理
  仅成员操作的 ExecutionFailure 触发同池下一未尝试成员，全部耗尽 → 上报失败
  输入错误、取消和成员操作之后的业务否决不触发凭证轮换

Antigravity → 复用或获取运行名额 → 校验提示词字节预算 → 申请启动许可
  → 按原命令、登录方式和 pass_env 启动 agy → 成功返回文本
  等待超时、进程失败或取消 → 沿用进程超时、回收和异常处理，释放名额
  不进入 HTTP 重试、凭证轮换或 HTTP 429 冷却
```

#### 5.8 status 与 stop

```text
CLI status → run_status → 探测现有 socket → 输出当前状态或探测失败
CLI stop → socket → ForegroundDaemon._begin_shutdown
  依既有关闭流程停止接单并处理在途任务 → Runtime.aclose
  关闭已登记的客户端，释放限速状态和守护进程拥有的 socket → 返回停止结果
  信号或取消 → 走同一资源回收边界
  管理命令连接失败 → 沿用现有诊断，不创建替代 Runtime
```

### 6. Interfaces & Contracts

#### 6.1 TOML 配置契约

下例展示新结构。`KEY_A`、`KEY_B`、`KEY_C` 是环境变量名，限速值和模型名仅用于说明。假设 `KEY_A` 与 `KEY_B` 的值相同，`KEY_C` 的值不同。此时有两个 HTTP 限速范围。Antigravity 另有自己的进程名额。

```toml
[providers.deepseek]
credential_strategy = "round_robin"
web.enabled = true
fetch.enabled = true

[[providers.deepseek.credentials]]
api_url = "https://api.deepseek.com"
api_key_env = "KEY_A"
max_concurrency = 1
rate_limits = [{ requests = 10, period_seconds = 60 }]
min_interval_seconds = 0.5

[providers.deepseek_llm]
type = "llm"
protocol = "openai"
api_endpoint = "chat_completions"

[[providers.deepseek_llm.credentials]]
api_url = "https://api.deepseek.com"
api_key_env = "KEY_B"
max_concurrency = 1
rate_limits = [{ requests = 10, period_seconds = 60 }]
min_interval_seconds = 0.5

[providers.deepseek_llm.web]
enabled = true
model = "example-model"

[providers.deepseek_llm.academic]
enabled = true
model = "example-model"

[providers.deepseek_llm.fetch]
enabled = true
model = "example-model"

[providers.valyu]
credential_strategy = "fill_first"

[[providers.valyu.credentials]]
api_url = "https://api.valyu.ai"
api_key_env = "KEY_C"

[providers.valyu.web]
enabled = true
extra_body.max_num_results = 5

[providers.valyu.academic]
enabled = true
extra_body.max_num_results = 10

[providers.valyu.fetch]
enabled = true
extra_body.extract_effort = "normal"

[providers.antigravity]
command = "agy"
timeout_seconds = 300
pass_env = []
max_concurrency = 1
web.enabled = true
academic.enabled = true
fetch.enabled = true

[fetch]
order = ["valyu", "deepseek", "deepseek_llm", "antigravity"]

[fetch_llm]
provider_strategy = "round_robin"

[[fetch_llm.providers]]
provider = "deepseek_llm"
model = "example-model"
```

| 范围 | 接受的设置 | 约束 |
|---|---|---|
| `providers.<name>` | 内置名称，或自定义 LLM 的 `type`、`protocol`、`api_endpoint`，以及适用的 `use_proxy`、`credential_strategy` | 名称非空、区分大小写、禁止冒号。内置名称即使未配置或禁用也不能被自定义类型占用。无独立 `alias` 字段 |
| `providers.<name>.credentials` | 按序的连接信息、环境变量引用、成员专属字段和三个限速设置 | HTTP 激活后每项满足所有生效接口。保留 Tinyfish 等提供商的 `search_api_url`、`fetch_api_url` 差异，以及已有的区域、联系人和传输配置。请求中不能覆盖凭证 |
| `.web`、`.academic`、`.fetch` | `enabled`，按实现接受 `model`、`extra_body` | 缺表或未启用时关闭。启用不支持的能力报配置错误。显式提供的字段仍做类型与合法性检查。接口下不再嵌套 `search` 或声明凭证 |
| `providers.unpaywall.resolve` | `enabled`、支持的 `extra_body` | 只供论文聚合后的 DOI 补全使用。延续联系邮箱及 DOI 缓存规则，不新增外部工具 |
| `providers.antigravity` | `command`、`timeout_seconds`、`pass_env`、三项进程限速配置 | 不配置 HTTP 凭证。接口可省略 `model` 使用已登录 CLI 的默认模型。禁止任意 `extra_body` 或请求端命令参数 |
| `fetch.order` | 无重复的 Fetch 提供商名数组 | 优先列出的已启用提供商，其余已启用者按 TOML 声明顺序追加。未知名称或根本不具备 Fetch 的名称无效。排序不启用接口 |
| `fetch_llm` | 公共池、`judge`、`content_clean`、`safety`、`focus_summary` 各自的 `provider_strategy` 与完整调用列表 | 只引用自定义 LLM。各阶段仍须有可用配置。仅被后处理引用时也加载凭证，不自动启用任何搜索或抓取接口 |
| `retry`、`input_limits` | 保留现有格式 | 不因合并配置而变更超时、重试次数、LLM 请求体或 Agent 提示词字节预算 |

自定义 LLM 的 `protocol` 与 `api_endpoint` 组合限于 `openai / chat_completions`、`openai / responses`、`anthropic / messages`、`gemini / interactions`。每个启用的接口有独立且非空的模型和可选协议参数。保留协议必填项、受保护字段和模型请求大小校验。`fetch_llm` 调用不继承 `.fetch` 的模型或参数。

保留原生适配器已定义的必填项与 URL 约束，例如 `linkup.web.extra_body.depth`、`alphaxiv.academic.extra_body.difficulty`、alphaXiv 的 `supports_url` 和 Fetch 必需的 `fullText = true`。完全停用且未被引用的提供商不读取密钥，也不参与限速比对。

#### 6.2 配额与资源契约

| 场景 | 临时匹配依据 | 共享边界 |
|---|---|---|
| HTTP 带 Key | `(key, 已解析的实际值)` | 忽略环境变量名、提供商、接口、地址和凭证下标，同值共享 |
| 公共 HTTP 无 Key | `(public, 内置名称)` | 同提供商匿名成员共享。带 Key 的成员走上一行。arXiv、Crossref、Unpaywall 等沿用各自已有认证和联系要求 |
| 自托管 `open_websearch` | `(instance, 规范化服务基址)` | 协议和主机转小写，统一默认端口与末尾斜线，保留有效路径前缀。按实际服务基址区分实例，不做 DNS 或出口探测 |
| Antigravity | `(agent, antigravity)` | Web、Academic、Fetch 共用并发名额与启动限制 |

**静态策略**

`rate_limits` 是同时生效的滑动窗口，每项含正整数 `requests` 和正的有限 `period_seconds`。`min_interval_seconds` 是相邻两次发送起点的最小间隔，`max_concurrency` 是正整数逻辑并发上限。三项各自省略即不限制该维度。比较时按解析后的窗口数值排序，空数组与未设置窗口等价。任何非空限制与未配置该限制的成员冲突，不取并集、最小值或第一份配置。示例中若只把 `KEY_B` 的并发改为 2，且实际值仍相同，启动检查同时指出 `providers.deepseek.credentials[0]` 和 `providers.deepseek_llm.credentials[0]` 的 `max_concurrency`。

**许可与冷却**

采用单调时钟。发送前的最早时刻取所有窗口释放时刻、最近发送起点加最小间隔、当前冷却截止时刻三者的最大值。某一限制未生效时忽略该项。`next_available_in_seconds` 只预览。`permit` 在同一范围的锁内重新检查，完成同步发送准备后一次性记录本次发送。等待、网络 I/O 和进程执行期间都不持锁。未获许可就取消不扣次数，开始发送后的失败和重试均计数。

```text
收到响应头时，对普通响应和限制读取大小的响应走同一处理
  如果 status == 429
    delay = _parse_retry_after(header, now=wall_clock())
    如果 delay 有效
      gate.defer_until(monotonic() + delay)    # 只延长，不缩短
  继续原有响应检查、错误分类和是否重试的判断

gate.permit 每次唤醒时
  remaining = max(0, earliest_send_time - monotonic())
  已就绪 → 记录本次发送并放行
  超过等待预算 → 停止本次等待，保留共享截止时间
  否则 → 锁外等待，再次计算
```

沿用现有秒数与 HTTP 日期解析。无效或缺失的头走原退避。非 429 状态和传输错误不写共享冷却。收到 429 响应头就更新冷却，即使之后读取正文失败、响应检查器拒绝响应或本次已是最后一次尝试。普通响应路径应使响应头在读取完整正文前可见，并保留现有读取超时与关闭保证。重试策略若已等待同一段时间，限速器只等截止时间的剩余部分。正在执行的请求不会被撤销。

**等待与回退**

每次选择沿用 `SelectionBudget(retry.request_timeout_seconds)`。选成员的等待与首次发送的限速等待共享剩余预算，沿用初次预算移交机制。后续尝试按既有重试和限速等待边界处理。无静态限制的 HTTP 成员也必须能接收冷却，调整 `make_rate_gate` 的空值分支和 `permit` 的快速路径。`round_robin` 在成功预约时推进游标，`fill_first` 从头扫描可用成员。按成员下标记录单次尝试集合，重复引用同一把 Key 不能绕过额度或冷却。

**内部接口**

`CredentialIdentity` 用于定位调用。每个 `CredentialMember` 关联一个可按能力取用的适配器集合。`PooledWebProvider`、`PooledAcademicProvider` 等类型化视图复用同一个池及游标。`_RuntimeResources` 对实际创建的客户端各登记并关闭一次。限速共享不会把不同成员的认证或代理配置复用给其他成员。

`ReservableFetchProvider` 暴露预选、等待和消费预约的能力。将调度器依赖的 `CredentialReservation[WebAdapter]` 收窄为可释放的预约接口，具体预约由选中的提供商消费。LLM 走 `PooledLLMClient.complete_text_reserved`，Antigravity 消费进程预约。任何路径都只申请一次并发租约。生成正文后先释放名额再运行 Judge，因此示例中 `deepseek_llm.fetch` 与其自身的 Judge 在并发为 1 时仍可顺序完成。

#### 6.3 Search 与 Fetch 请求契约

`SearchKey(provider, interface)` 唯一定位一个可搜索接口。原生、LLM 或 Agent 由目录中的绑定决定。条目序号区分对同一接口的重复调用。CLI 的 `--providers` 传下面对象中 `providers` 的值，`--include-others` 对应 `include_others = true`。完整对象可以直接作为 MCP 的 Search 参数。

```json
{
  "keywords": ["retrieval", "evaluation"],
  "question": "最近有哪些检索评测方法？",
  "providers": {
    "valyu": [{"interface": "academic"}],
    "deepseek_llm": [{}]
  },
  "include_others": true
}
```

沿用 6.1 的配置，假设每个已启用接口均能使用输入。此例选中 Valyu Academic、DeepSeek LLM Web 与 Academic，另补内置 DeepSeek Web 和 Antigravity 的 Web 与 Academic，共 6 次逻辑调用。Valyu Web 不参与。执行与汇总按 5.5 的规则排序。

| 请求中与选择有关的部分 | 计划中的行为 |
|---|---|
| 省略 `providers` | 所有启用且能使用输入的搜索接口各调用一次 |
| `{"valyu":[{}]}` | 仅 Valyu，Web 和 Academic 各一次 |
| `{"valyu":[{"interface":"web"}]}` | 仅 Valyu Web |
| 上一行加 `include_others = true` | 保留 Valyu Web，补其他提供商的所有合格搜索接口，排除 Valyu Academic |
| `{"valyu":[{},{"interface":"web"}]}` | 保留请求中的重复调用，Web 两次，Academic 一次 |
| 只有关键词，点名了启用的 LLM 但没有 `question` | LLM 的搜索调用因输入不符而跳过。没有任何可执行调用时返回 `no_search_providers` |
| `{"web:valyu":[{}]}`、空映射、空数组、未知提供商、明确指定未启用的接口、`interface = "fetch"` | 预检返回 `bad_request`，不发出任何上游请求 |

- 调用条目只接受 `interface`、`model`、`extra_body` 中适用的字段。`model` 只用于 LLM 和 Antigravity。条目缺少 `interface` 时，其覆盖参数必须对展开的每个接口都合法。对单接口特有的设置应明确指定目标。保留各适配器已有的输入规则，例如 arXiv 需要关键词，LLM 与 Antigravity 需要 `question`。
- 以接口默认值的独立副本为起点，递归合并对象，整体替换数组与标量。保留合法的 `false`、`0` 和协议允许的嵌套 JSON `null`。TOML 省略值继续表示未配置。校验受保护字段、适用传输、请求大小和协议边界，禁止调用间相互修改默认值。
- Search 仍返回混合 JSONL。`web` 行保持 `type`、`url`、`abstract`，`paper` 行继续使用现有论文输出契约。生成的论文与原生论文进入同一轮聚合，保留原生来源优先级。
- Fetch 保持 `fetch(url, focus?, options?)`。`options` 的键为启用 Fetch 的提供商名，值为该接口支持的参数映射。它只覆盖实际尝试的候选，不选择提供商，不指定 `interface` 或后处理模型。原生参数按现有规则校验，LLM 只允许协议支持的 `extra_body` 内容，Antigravity 不接受此类参数。

#### 6.4 文本生成契约

**Web** 使用 `llm_search_messages` 与 `parse_search_markdown`。每个 `## Result` 块仍包含一项 `URL:` 和一项 `Abstract:`，沿用现有 URL 校验和网页结果格式。

**Academic** 复用原 `llm_paper_search_messages` 和 `parse_paper_markdown` 的字段顺序、缺失值表示及类型校验。以下为每个结果块的字段布局，实际值由模型填入。

```text
## Paper
Title:
Authors:
Abstract:
DOI:
arXiv:
Published:
Updated:
URL:
PDF:
Venue:
Topics:
Citations:
Open Access:
OA Status:
License:
```

解析后构造 `PaperSearchHit`。保留内部来源标识 `llm:<name>` 和 `agent:antigravity`，以便聚合器识别生成记录。来源标识仅用于结果溯源，不接受它们作为请求选择器。不恢复独立 Academic 工具或 `scope` 参数。

**Fetch** 对两个文本后端下达相同指令。给出目标 URL，要求返回正文 Markdown，保留标题、段落、列表、代码和链接。无法取得正文时只返回不可用标记。禁止在模板外追加说明。解析器只检查外层格式，不尝试验证浏览行为。

```markdown
## Content
网页正文的第一段。

## 正文自己的小标题

第二段内容。
```

```markdown
## Unavailable
```

| 回答 | 解析结果 | 后续行为 |
|---|---|---|
| 首行恰为 `## Content`，其后有非空正文 | 取其余全部 Markdown，保留正文内标题，构造 `URLFetchCandidate(raw_content=text, content=text)` | 经过 `cheap_check` 和 Judge。已有正文可跳过 `content_clean`，继续 Safety 与可选摘要 |
| 仅有 `## Unavailable`，允许末尾换行 | 明确的语义失败 | 尝试下一个提供商。耗尽候选前不写 URL 不可用状态 |
| 空响应、空正文、标题错误、不可用标记后夹带解释 | 协议或解析失败 | 按候选执行失败回退。仅有执行失败时不写不可用缓存 |

#### 6.5 迁移契约

TOML 文件格式保留，表结构和选择器有破坏性变更。启动和 doctor 对以下旧根表逐项给出迁移提示。新旧表混用也拒绝加载，不自动改写已安装的配置文件。

| 原配置或调用 | 新位置或写法 |
|---|---|
| `web_providers.<name>` 的 `enable_search`、`enable_fetch` | `providers.<name>.web.enabled`、`providers.<name>.fetch.enabled` |
| `academic_providers.<name>.enabled` | `providers.<name>.academic.enabled` |
| `oa_resolvers.unpaywall.enabled` | `providers.unpaywall.resolve.enabled` |
| 原生 `extra_body.search`、`extra_body.fetch`、`extra_body.resolve` | 对应接口下直接写 `extra_body`，原学术搜索迁入 `.academic` |
| 上述各表的 `credentials`、`use_proxy`、`credential_strategy` | 合并到 `providers.<name>`，逐项核对成员、端点、策略与授权范围 |
| `llm_providers.<name>` 和 `.search` | `providers.<name>` 加 `type = "llm"`，原搜索模型和参数迁入 `.web` 并显式启用。按需另外设置 `.academic` 与 `.fetch` |
| `agent_providers.antigravity_main` 和 `.search` | `providers.antigravity` 及 `.web`。保留命令、超时、环境变量与进程限速。多个旧别名需选定一套运行配置 |
| `web_providers.fetch_order` | `fetch.order` |
| `fetch_llm` 中引用重命名的 LLM | 修改公共池和各阶段的 `provider` 值，保留各条目的完整模型和参数 |
| `"academic:valyu": [{}]` | `"valyu": [{"interface":"academic"}]` |
| `"llm:old_name": [{}]` 或 `"agent:antigravity_main": [{}]` | 使用新名称并写明 `"interface":"web"` 可保持原有单接口调用次数 |

同名的内置 Web 与 Academic 条目先核对凭证，再合并为一个提供商。原自定义名称与内置名称冲突时，先重命名自定义 LLM，再更新 `fetch_llm` 和调用方。复查所有省略 `interface` 的请求，避免意外扩大调用次数。迁移后先执行 `doctor`，再重启守护进程。

实施时同步更新 `config.example.toml`、`config.youcom-free.fragment.toml`、README、`docs/public-interface.md`、`docs/provider-rate-limits.md`、CLI 帮助、MCP 参数说明、示例脚本与测试夹具。历史设计文件继续保留原版本语义。
