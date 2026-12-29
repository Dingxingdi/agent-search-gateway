# 提供商端点、Agent 凭据与启动预检

设计日期 2026-12-29。基线为 `0.29.0` 的提交 `23cb5c0`。关联 [Issue #189](https://github.com/Dingxingdi/agent-search-gateway/issues/189)。

## 1. 范围与假设

### 本次范围

- 核对 40 家 Native 提供商，统一端点命名的依据。迁移 ZenRows、Context.dev 和 Nimble。附录列出旧键、目标键、接口和实际请求。
- 整理 `config.example.toml`、可选片段及使用说明。保留既有的提供商标识、实例名、实例顺序、启用开关、凭据次序、配额和业务引用。
- 把 Antigravity 的启动参数及配额放入凭据数组，复用凭据调度。Web、Academic 和 Fetch 共享同一提供商的资源。
- 让 `doctor` 与 `start` 共用配置规则和本地依赖检查。区分磁盘预检与运行中进程的 `status` 查询。

### 暂留后续

不增加新提供商、自定义 Agent 类型、账号管理、登录检查、模型发现、凭据定向选择或在线计费探测。不调整与本次迁移无关的传输、产品版本和调用费用策略。用户自行迁移私有配置，ASG 不写回 TOML。

### 假设

每个启用实例都能使用本提供商的每条凭据。Agent 的不同命令可以是用户预先准备的独立启动入口。仅重复填写 `agy` 或仅列出环境变量名无法保证账号隔离。模板顺序只约束示例和配套文档，用户配置仍按 TOML 语义解析。

## 2. 架构概览

ASG 继续以 `InstanceKey(provider, name)` 选择实例。Native 由注册表中的 `endpoint` 找到上游操作，再由 `interface` 选择输入转换、结果类型及执行路径。LLM 按 `protocol` 和 `endpoint` 绑定适配器，Agent 按内置提供商名称绑定本地 CLI。配置解析先验证声明和引用，再将凭据及本地依赖绑定到同一份快照。只有 `start` 构建运行时。每个提供商为其启用实例共享一个有序凭据池，池内成员负责具体的传输和资源限制。

## 3. 设计决策

### 3.1 端点和外部协议

#### 以可核对的上游操作命名

1. 先看适配器实际发出的请求和提供商公开的调用示例。去掉版本段、服务公共前缀、动态参数和纯协议包装，按原顺序保留区分操作的路径段，统一用小写下划线。Brave 的 `/res/v1/web/search` 对应 `web_search`，CORE 的 `/v3/search/works/` 对应 `search_works`，DBLP 的 `/v1/search/publ/api` 对应 `search_publ`。
2. 路径只有根目录、版本或参数占位符时，优先用可识别的官方操作或产品名。无稳定操作名时保留有依据的现有键，并在附录记录映射。OpenAPI 的 `operationId` 供交叉核对，避免因 SDK 方法名变动触发配置迁移。
3. 仅通过上游 MCP 提供的能力采用 `tools/call` 的 `params.name`。同一操作同时支持 REST 和其他传输时，保留 REST 键，具体传输由凭据决定。ASG 对外暴露的 CLI 命令和 MCP 工具名保持不变。
4. 这些规则用于维护注册表。运行时只查显式的 `ProviderDefinition.endpoints` 和 `EndpointDefinition.bindings`。适配器持有实际请求路径，禁止从键反推 URL 或根据用户的自定义网关地址自动改名。

这样可以从 curl 直接找到常见配置键，也保留一个端点支持多种工作流的能力。代价是根路径和混合传输仍需维护明确的映射。若逐字照搬末段路径，Brave 与部分学术操作会丢失区分信息。若按 `interface` 生成键，则会把同一上游操作拆成多份。

#### 只迁移有变化的操作

| 对象 | 配置迁移 | 出站请求与行为 |
|---|---|---|
| ZenRows | 两个实例的 `endpoint = "scrape"` 改为 `"fetch"`，保留 `web`、`fetch` 两个名称和接口 | 两者均为 `GET /v1/`。Web 仍传 Google 搜索 URL 与 `extract=auto`，Fetch 仍传目标 URL 与 `response_type=markdown`。保留默认接口 `fetch` 和已有选项保护 |
| Context.dev 搜索 | `endpoint = "web_search"` 改为 `"search"`，保留 `name = "web_search"`。搜索选项 `numResults` 改为 `limit` | 使用 `POST https://api.context.dev/v1/search`，移除旧搜索路由。保留 Bearer 认证和 ASG 持有的 `query`。`limit` 可省略，契约默认 10，显式值为 1 至 100 的整数。按新响应转换成现有搜索结果 |
| Context.dev 抓取 | `web_scrape` 保持原键 | 保留 `POST /v1/web/scrape` |
| Nimble | 官方基址由 `sdk.nimbleway.com` 迁至 `https://api.nimbleway.com`，两个端点键不变 | 保留 `POST /v2/search` 与 `POST /v2/extract` 及原请求参数 |
| Exa | 保留 `search`、`contents` | `POST /contents` 使用 `x-api-key` 与 `urls` 数组。ASG 为取正文传 `text = true`。`highlights` 只是内容选项，Exa 搜索的 `numResults` 仍有效 |

在 `providers/native` 内对应更新 ZenRows 和 Context.dev 的端点模块、导入、注册与测试引用，统一到 `zenrows/fetch.py` 和 `context_dev/search.py`。请求阶段名、接口、查询保护、计费敏感参数和响应类型保持各自语义。新旧名称只在迁移诊断、历史记录及负向用例中对照。现行示例、帮助、安装片段和请求构造均使用目标值。

在 `config/migration.py` 按提供商和字段精确匹配移除项，禁用行同样检查。错误给出带索引的路径和替换值。Context.dev 的选项规则同时覆盖实例默认值和请求覆盖，仅在对应搜索操作上拒绝旧参数。Nimble 以解析后的旧官方主机名判断，保留用户自设网关及合法路径前缀。旧端点无别名，旧地址无回退，避免重发付费请求。代价是用户升级后需要一次手工迁移。

### 3.2 配置布局和身份

| 层级 | Native | LLM | Antigravity |
|---|---|---|---|
| `[providers.<name>]` | 内置名、调度策略、代理及公共选项 | 自定义名、`type = "llm"`、调度策略和代理 | 内置名、调度策略 |
| `[[providers.<name>.credentials]]` | 地址、认证引用及每组配额 | 地址、密钥环境变量及每组配额 | 可执行入口、进程超时、环境变量名及每组配额 |
| `[[providers.<name>.instances]]` | 名称、接口、端点、开关和适用的参数 | 名称、接口、协议、端点、模型、开关和参数 | 名称、接口、开关及可选模型 |

模板按 Native、LLM（含注释中的可选示例）、Agent 连续排列，各组保留原相对顺序。每个提供商内部先公共设置，再凭据，最后实例。之后严格依次放 `[input_limits]`、`[fetch]`、`[fetch_llm]` 及其所有阶段和引用、`[retry]`。把注释、BEGIN/END 标记和子表随所属示例整体移动。调整安装脚本或文档示例中依赖旧排列的提取逻辑。`scrapingdog` 和 `scrapegraphai` 的可选配置继续留在 `docs/provider-rate-limits.md`。

一个可直接替换提供商片段的单成员示例保留原模板行为。

```toml
[providers.antigravity]
credential_strategy = "round_robin"

[[providers.antigravity.credentials]]
command = "agy"
timeout_seconds = 300
pass_env = []
max_concurrency = 1

[[providers.antigravity.instances]]
name = "web"
interface = "web"
enabled = true
```

- 保留内置名称识别。自定义 LLM 使用 `type = "llm"`。例如 OpenAI Responses 的 `api_url = "https://api.openai.com"`，适配器追加 `/v1/responses`。Agent 无需 HTTP 地址、密钥、代理开关、协议或端点。
- 将 Agent 根表的 `command`、`timeout_seconds`、`pass_env`、`max_concurrency`、`min_interval_seconds` 和 `rate_limits` 原值移到第一条凭据。旧位置和混写都给出迁移提示。启用时至少显式声明一条凭据。每条默认命令为 `agy`，默认超时 300 秒，默认 `pass_env = []`。未设置并发或速率限制时保持该维度无上限。模板中的 1 是示例值。
- 每条凭据只接受一个命令名或文件路径。`pass_env` 只接受额外环境变量名，按现有白名单继承。它不负责给变量赋值。实例可独立选择模型，省略时沿用 CLI 默认值。任意调用方都不能通过请求改写命令、参数、环境或账号。
- 统一层级使配额归属清晰，代价是旧 Agent 根表需要迁移。专设 `runtime` 子表会引入第二套成员数组及调度入口，故复用 `credentials`。

### 3.3 运行时与资源

#### 同一个池，按传输选择执行方式

在 `config/connections.py` 将 Agent 的启动字段解析为独立的只读成员类型，沿用策略解析和限流解析。把现有单一 `AgentProviderConfig` 的职责拆到提供商身份与成员配置。按 `kind` 区分 HTTP 和 Agent 凭据，保留 HTTP 的认证、配额去重和 429 冷却规则。每个 Agent 成员单独持有进程容量和启动速率状态，不按命令字符串推断登录身份。

`runtime/resources.py` 为每个启用的 Agent 提供商创建一个 `CredentialPool`。`AntigravityRunner` 保留 Search 和 Fetch 调用边界，内部委托池完成选择、等待、预留及切换。移除旧的专用进程预留和重复的容量等待循环。池成员调用 `run_antigravity` 一次。不同实例复用同一游标和各成员配额，禁止为每个接口复制一个池。

| 行为 | Native / LLM | Agent |
|---|---|---|
| `credential_strategy` | 默认 `round_robin`，可选 `fill_first` | 同左 |
| 选择可用成员 | 跳过本次已试、当前满载或限流的成员 | 同左 |
| 同组重试 | 保留既有 HTTP 和协议策略 | 每次实例调用每组至多启动一次，忽略 `max_attempts` 和退避设置 |
| 调用失败 | 原成员完成既有策略后再切换 | 可切换的执行失败直接选下一组 |
| 超时 | 保持既有请求与等待规则 | `retry.request_timeout_seconds` 管理等待可用成员的预算。CLI 使用成员的 `timeout_seconds`，ASG 的硬超时额外留出 5 秒，进程清理另计 |

`round_robin` 在成功预留后推进游标，`fill_first` 每次从首条可用配置开始。共享的 `SelectionBudget` 仅扣等待时间。Fetch 先尝试跨实例预留可用来源，再把已选票据与剩余预算传到池，禁止二次选择或二次占用。启动子进程前在同一事件循环轮次取得速率许可。把预算显式传到启动回调，避免跨任务丢失。进程组和管道清理完毕后释放容量，再决定是否切换。

输入拒绝和任务取消均终止本次调用。输入准备放在成员切换外，避免将同一输入错误重复提交给所有成员。成功获得 CLI 响应后的业务解析和内容判定仍由既有工作流负责。多组实际指向同一账号可能叠加并发，运营者应按真实配额配置。为未知 CLI 错误增加同组退避会放大耗时和额度消耗，因此不增加错误码重试表。

### 3.4 共享校验与可观测性

#### 规则集中，调用方决定遇错方式

将 `config/resolve.py` 的解析步骤拆成可独立收集结果的校验单元，复用 `loader`、`declarations`、`references`、`connections` 和 `migration`。每个单元都保留原始路径及声明顺序。`resolve_config` 继续提供首错抛出 `ConfigFailure` 的接口。`doctor` 走同一套单元并收集互不依赖的错误。仅当全部必需单元成功时才产出可启动的 `ResolvedConfig`，避免把无效项当作被用户删掉的项。

| 阶段 | 共同规则 |
|---|---|
| 解析与迁移 | 先识别有明确替换的旧键。严格校验根表、`retry`、`input_limits`、提供商、凭据、实例、Fetch 顺序、处理池和阶段下的 ASG 字段。未知键不能静默触发默认值 |
| 声明 | 禁用项也校验显式字段的位置、类型、名称唯一性、端点和接口组合、协议组合、已声明的选项及配额。`extra_body` 保留上游扩展能力，沿用现有保护字段、类型、大小及传输规则 |
| 引用与能力 | 至少启用一个 `web`、`academic` 或 `fetch` 实例。允许只搜或只抓。`processing` 和 `resolve` 不计入。保留唯一 OA 解析器、Fetch 分组与具名引用、重复及重叠规则 |
| 后处理 | `judge`、`safety`、`content_clean`、`focus_summary` 各自必须能从专属池或共享池找到启用的 LLM `processing` 实例。即使没有 Fetch 来源，缓存中的搜索正文仍可能进入处理链 |
| 激活 | 检查每组生效凭据、必须的密钥和联系邮箱环境引用、必需的 LLM 模型及配额一致性。禁用提供商不依赖本机密钥或可执行文件 |
| 本地依赖 | 依据启用的 HTTP 路径检查直连 TLS 和环境代理配置。逐条检查启用 Agent 的可执行入口，无需运行 CLI |

汇总模式按依赖隔离。某实例无法解析时保留其无效身份以抑制后续的伪缺失引用，同时继续检查其他行和全局配置。语法错误致使整个 TOML 无法读取时仍运行独立目录检查。代价是需要维护校验依赖和原始索引，收益是同一处配置错误只需修一次，且两条命令对有效配置的判断一致。

#### 本地预检与运行状态分工

共用本地依赖准备逻辑，保持配置解析本身无网络和进程启动。直连 HTTP 复用 `_prepare_direct_ssl_context` 的语义。使用环境代理的 HTTP 路径按当前 HTTPX 规则检查本地环境能否初始化，及时关闭临时资源。`SSL_CERT_FILE` 优先于 `SSL_CERT_DIR`，未设置时沿用默认信任源。没有启用相应路径时跳过。无需用户预先配置 CA，不验证远程站点证书或代理连通性。

命令名按守护进程的 `PATH` 查找，含斜杠的相对路径以启动工作目录为基准。验证目标是可执行文件并保留启动入口身份。预检不探测登录、模型和配额。真实执行仍须应对检查后文件变化。

`doctor` 还检查套接字父目录、结果目录、日志目录的可写性。保留唯一的请求例外，在配置有效时对启用的 `open_websearch` 逐凭据执行无认证的 `GET /health`，不跟随重定向，不继承环境代理，沿用 2 秒超时和 64 KiB 响应上限。`start` 不新增健康请求。`status` 继续读取正在运行的守护进程及其公开实例清单，避免将磁盘改动误报为已经生效。

默认 `doctor` 仅显示失败项和汇总。`doctor --verbose` 展开检查项、实例名、适用的端点与接口、调度策略、配额及合法但未生效的配置。保持 `ok`、`info`、`fail` 和退出码 0 / 1。诊断沿用安全文本和脱敏规则，不输出令牌、变量值、命令行、请求正文或带密钥的地址。精简默认输出后，排查配置细节需要显式加 `--verbose`。

## 4. 组件职责

下表中的模块位于 `src/agent_search_gateway/`。新增的接口名称用于描述职责，公开调用约定见第 6 节。

| 组件 | 目的 | 关键职责 | 接口 | 依赖 | 状态归属 | 数据流角色 |
|---|---|---|---|---|---|---|
| `providers/native/registry.py` 与各提供商定义 | 解析上游操作 | 注册键、绑定、默认接口和选项规则 | `builtin_definitions()` | `contracts/instances.py` | 只读定义 | 声明来源 |
| `config/loader.py`、`migration.py`、`declarations.py` | 接收磁盘配置 | 读取、识别旧键、校验每行声明 | `load_toml`、`parse_declarations` | 注册表及校验工具 | 单次声明与路径 | 解析与校验 |
| `config/references.py`、`connections.py` | 连接声明和资源配置 | 绑定引用、激活条件、成员、配额 | `resolve_fetch_order`、`resolve_processing_pools`、`bind_connections` | 声明、环境快照、`QuotaIndex` | 单次绑定结果 | 转换与验证 |
| `config/resolve.py` | 统一校验规则 | 调度独立校验、处理依赖、构造有效快照 | `resolve_config`、汇总入口 | 上述配置模块 | 诊断和不可变配置 | 协调 |
| `runtime` 的本地依赖准备 | 统一启动前提 | 按生效路径准备 TLS、检查代理与命令 | 配置和环境到准备结果 | HTTPX、文件系统 | 本次检查或启动的资源 | 本地验证 |
| `doctor/checks.py`、`health.py`、`report.py` | 输出磁盘预检 | 目录和健康检查、输出过滤、退出码 | `run_doctor`、`render_doctor` | 校验结果、目录探针 | 单次报告 | 观察与输出 |
| `daemon/server.py`、`runtime/assembly.py`、`bindings.py`、`resources.py` | 运行启用实例 | 构建资源、绑定实例、释放资源 | `ForegroundDaemon.start`、`Runtime.build` | 有效配置、准备结果、适配器 | 守护进程及池 | 装配与生命周期 |
| `credentials/pool.py`、`rate_limit.py` | 分配凭据 | 选择、预留、等待、切换和释放 | `try_reserve`、`wait_available`、`invoke` | 成员、速率与容量门控 | 游标、配额、单次已试集合 | 调度 |
| `providers/agent/runner.py`、`antigravity_cli.py` | 执行 Agent | 共享池入口、单成员进程、输出解码与清理 | `__call__`、`run_reserved`、`run_antigravity` | 池、启动参数、提示词限制 | 短期进程与管道 | 传输适配 |
| `search/execution.py`、`fetch/workflow.py`、`fetch/sources.py` | 执行业务请求 | 选择实例、聚合搜索、候选判定与后处理 | `search`、`url_fetch` | 绑定视图、结果和 URL 存储 | 单次调用、已有缓存 | 业务编排 |
| `runtime/inventory.py`、`daemon/status.py` | 报告实际能力 | 投影已绑定的公开实例 | `public_inventory`、状态查询 | 运行时目录、套接字 | 只读清单 | 公开输出 |

凭据池不了解 TOML、工具协议或 Markdown。配置解析器不负责渲染 CLI 文本。`doctor` 不构建完整业务运行时。CLI 和 MCP 不能获取原始凭据对象。

## 5. 数据流

### 5.1 `asg doctor [--verbose]`

```text
CLI 解析详细输出开关
try 由 loader 读取配置
    由配置校验器汇总声明、引用、激活和独立字段问题
    本地依赖准备器检查已能确定生效且依赖完整的路径
catch 文件读取或 TOML 语法失败
    记录一条文件诊断，跳过依赖完整 TOML 的步骤
for 套接字父目录、结果目录、日志目录
    运行目录写入探针，失败时保留其独立诊断
if 配置解析有效且启用了 open_websearch
    for 每条凭据
        try health 按现有规则请求 GET /health
        catch 超时、连接失败或响应无效
            按凭据索引记录失败，继续下一条
report 根据详细开关渲染条目和汇总
return 有 fail 时为 1，否则为 0
```

### 5.2 `asg start`

```text
ForegroundDaemon 准备目录及套接字路径
if 套接字已被占用或无法安全判定归属
    使用现有启动错误退出
try
    data = loader.load_toml(配置路径)
    config = resolve_config(data, 注册表, 环境快照)  # 首错退出
    prepared = 本地依赖准备器检查并准备(config)
    Runtime.build 以 prepared 和 config 构建各提供商共享资源
    bindings 只绑定启用实例，并生成 Search、Fetch、processing 和公开视图
    绑定套接字并接收请求
catch 配置错误、资源初始化失败或绑定失败
    回收本次已创建的资源，返回安全错误，不发布半成品运行时
finally 停机时沿用守护进程的请求排空和资源回收
```

### 5.3 CLI 与 MCP Search

```text
CLI 或 GatewayAdapter 将 Search 请求发送到守护进程
if 守护进程不可用或正在关闭
    返回既有连接或关停错误
SearchExecutor 调用 prepare_plan 按提供商和实例名选择，并预检输入及选项
if 选择无效、没有兼容调用或选项被拒绝
    在任何上游调用前返回既有错误
for 计划中的调用并发执行
    try
        Native 通过 endpoint 与 interface 的绑定取得适配器，由凭据决定传输
        LLM 通过 protocol 与 endpoint 调用既有协议客户端
        Agent 以实例模型与消息调用第 5.5 节的共享入口
        交给对应的 Web 或 Academic 解析流程
    catch 可隔离的执行或解析失败
        保留本次调用失败，允许其他调用完成
if 全部失败
    返回既有失败且不写结果文件
else 聚合有效批次，按原规则处理 OA 和 URL 缓存，写结果文件
    CLI 返回结果路径，MCP 经受限读取返回内容
```

### 5.4 CLI 与 MCP Fetch

```text
CLI 或 GatewayAdapter 将 Fetch 请求发送到守护进程
FetchWorkflow 规范化 URL 和 focus，预检选项
if 请求不合法或守护进程不可用
    沿用已有错误，不启动提供商
按 URL 和 focus 合并在途请求，按 URL 串行处理记录
while URL 记录未就绪
    if 缓存候选需要判定
        judge 接受后沿用缓存，拒绝后转入来源选择
    if 需要抓取
        if 无启用且支持该 URL 的来源
            返回 NO_URL_FETCH_PROVIDERS，保留已有缓存命中路径
        FetchScheduler 按 fetch.order 扫描并预留当前可用来源
        if 所有候选都忙
            等待首个可用来源，在预算耗尽时记录相应失败
        if 选中 Agent
            将原票据和预算交给第 5.5 节，完成后解析 Markdown
        else 使用 Native 或 LLM 现有的预留执行入口
        if 执行失败或内容被拒绝
            尝试剩余来源，耗尽后区分执行失败和内容不可用
    按记录状态调用 content_clean 和 safety，阶段执行失败沿用已有错误
if 记录不可用
    返回现有不可用提示
if 存在 focus
    通过 focus_summary 返回摘要
else 返回正文
```

### 5.5 Search 和 Fetch 共用的 Agent 调用

```text
若收到 Fetch 预留，先校验池与实例归属
try 准备本次消息、模型及提示词预算
catch 不合法输入或无法容纳的提示词
    释放本次持有的未消费预留，终止本次调用
budget = 已有 Fetch 等待预算或新的 SelectionBudget
由 CredentialPool.invoke 在一次调用内维护 attempted
    首轮优先消费原预留，否则按策略预留未试过的可用成员
    if 无可用成员
        若仍有未尝试成员且预算允许则等待，否则返回耗尽或超时错误
    将所选索引加入 attempted
    try
        使用该成员的环境白名单，在实际启动前取得一次速率许可
        执行一次 CLI，按该成员的超时读取并解码终态
        成功则返回文本
    catch 可切换的执行错误或超时
        记录安全原因，清理后转向下一组，不在本组重试
    catch 任务取消
        传播取消，停止选择更多成员
    finally 回收进程组和管道，释放本次容量及未消费的票据
业务解析和内容评估在池外完成
```

### 5.6 CLI 与 MCP Status

```text
通过 daemon.status 在同一条受检连接上检查存活并请求清单
if 超时、未运行、响应无效或正在关闭
    由原有 CLI 或 MCP 状态格式返回
else 返回 public_inventory 已投影的启用业务实例
    Native 显示迁移后的端点，Agent 保留可选模型且省略 endpoint 与 protocol
    不读取磁盘配置，不展示凭据、可执行路径或环境
```

## 6. 接口与兼容约定

- **公开配置**。`provider + instance` 是选择身份。旧实例名即使与旧端点同名也应保留。例如 `{"context_dev":[{"instance":"web_search"}]}` 仍然选择原实例。仅修改其 `endpoint` 与受影响的上游选项。`fetch.order` 和处理池引用不随端点改名。
- **公开调用**。CLI 和 MCP 保持现有 Search、Fetch、Status 协议及结果格式。没有新增请求级别的模型、命令、凭据或代理参数。`doctor --verbose` 是本地输出选项。
- **内部配置**。提供商持有种类、身份、策略、按声明排序的凭据和实例。Agent 成员只持有启动设置和配额。校验问题包含安全路径、原因和可选替换建议。存在必需项错误时不能交付运行时配置。
- **内部执行**。可预留来源持有池及实例归属，票据只消费一次。`CredentialPool` 控制容量与成员切换，适配器消耗速率许可。Agent 的单次调用上界是凭据数。该界限针对一个实例的一次执行，选择多个实例会产生独立调用。
- **持久化**。沿用当前结果文件、进程内缓存、配置路径及生命周期。模板和说明更新后，经人工迁移、预检、重启才能改变运行中清单。无需缓存迁移、数据库迁移或在线账号操作。

## 附录 A　Native 端点核对表

下表描述目标配置和默认传输。每行代表一个提供商内的端点键。同一格中的两个接口分别有独立绑定。基线有 40 家、65 个键、68 个绑定，迁移后数量不变。表中路径已包含示例基址中的公共前缀。自定义代理前缀仍按适配器现有规则拼接。MCP 行表示经 HTTP POST 调用 `tools/call` 时使用的工具名。此表用于文档和请求契约核对，不在运行时维护第二份注册表。

| 提供商 | 原键 | 目标键 | 支持的 interface | 目标请求或工具名 |
|---|---|---|---|---|
| `tavily` | `search` | `search` | `web` | `POST /search` |
| `tavily` | `extract` | `extract` | `fetch` | `POST /extract` |
| `zhihu` | `zhihu_search` | `zhihu_search` | `web` | `GET /api/v1/content/zhihu_search` |
| `zhihu` | `global_search` | `global_search` | `web` | `GET /api/v1/content/global_search` |
| `baiduqianfan` | `web_search` | `web_search` | `web` | `POST /v2/ai_search/web_search` |
| `baiduqianfan` | `agentic_search` | `agentic_search` | `web` | `POST /v2/ai_search/agentic_search` |
| `alphaxiv` | `discover_papers` | `discover_papers` | `academic` | `MCP discover_papers` |
| `alphaxiv` | `lookup_paper` | `lookup_paper` | `academic` | `MCP lookup_paper` |
| `alphaxiv` | `get_paper_content` | `get_paper_content` | `fetch` | `MCP get_paper_content` |
| `valyu` | `search` | `search` | `web`、`academic` | `POST /v1/search` |
| `valyu` | `contents` | `contents` | `fetch` | `POST /v1/contents` |
| `brightdata` | `request` | `request` | `web`、`fetch` | `POST /request` |
| `zenrows` | `scrape` | `fetch` | `web`、`fetch` | `GET /v1/` |
| `linkup` | `search` | `search` | `web` | `POST /v1/search` |
| `linkup` | `fetch` | `fetch` | `fetch` | `POST /v1/fetch` |
| `parallel` | `search` | `search` | `web` | `POST /v1/search` |
| `parallel` | `extract` | `extract` | `fetch` | `POST /v1/extract` |
| `tinyfish` | `search` | `search` | `web` | `GET api.search.tinyfish.ai/` |
| `tinyfish` | `fetch` | `fetch` | `fetch` | `POST api.fetch.tinyfish.ai/` |
| `youcom` | `search` | `search` | `web` | `POST /v1/search` |
| `youcom` | `contents` | `contents` | `fetch` | `POST /v1/contents` |
| `deepseek` | `search` | `search` | `web` | `POST /v1/tools/search` |
| `deepseek` | `fetch` | `fetch` | `fetch` | `POST /v1/tools/fetch` |
| `apify` | `web_search` | `web_search` | `web` | `POST web-search.apify.actor/` |
| `apify` | `web_fetch` | `web_fetch` | `fetch` | `POST web-fetch.apify.actor/` |
| `arxiv` | `query` | `query` | `academic` | `GET /api/query` |
| `semantic_scholar` | `paper_search` | `paper_search` | `academic` | `GET /graph/v1/paper/search` |
| `openalex` | `works` | `works` | `academic` | `GET /works` |
| `dblp` | `search_publ` | `search_publ` | `academic` | `GET /v1/search/publ/api` |
| `crossref` | `works` | `works` | `academic` | `GET /works` |
| `core` | `search_works` | `search_works` | `academic` | `GET /v3/search/works/` |
| `unpaywall` | `doi` | `doi` | `resolve` | `GET /v2/{doi}` |
| `firecrawl` | `search` | `search` | `web` | `POST /v2/search` |
| `firecrawl` | `scrape` | `scrape` | `fetch` | `POST /v2/scrape` |
| `exa` | `search` | `search` | `web` | `POST /search` |
| `exa` | `contents` | `contents` | `fetch` | `POST /contents` |
| `anysearch` | `search` | `search` | `web` | `POST /v1/search` |
| `brave` | `web_search` | `web_search` | `web` | `GET /res/v1/web/search` |
| `epochal` | `search` | `search` | `web` | `POST /v1/search` |
| `epochal` | `fetch` | `fetch` | `fetch` | `POST /v1/fetch` |
| `decodo` | `search` | `search` | `web` | `POST /v1/search` |
| `decodo` | `scrape` | `scrape` | `fetch` | `POST /v1/scrape` |
| `scrape_do` | `google_search` | `google_search` | `web` | `GET /plugin/google/search` |
| `scrape_do` | `scrape` | `scrape` | `fetch` | `GET /` |
| `scraperapi` | `google_search` | `google_search` | `web` | `GET /structured/google/search` |
| `scraperapi` | `scrape` | `scrape` | `fetch` | `GET /` |
| `scrapingant` | `markdown` | `markdown` | `fetch` | `GET /v2/markdown` |
| `scrapingdog` | `google` | `google` | `web` | `GET /google` |
| `scrapingdog` | `scrape` | `scrape` | `fetch` | `GET /scrape` |
| `scrapegraphai` | `search` | `search` | `web` | `POST /api/search` |
| `scrapegraphai` | `scrape` | `scrape` | `fetch` | `POST /api/scrape` |
| `serpapi` | `search` | `search` | `web` | `GET /search` |
| `jina` | `reader` | `reader` | `fetch` | `POST r.jina.ai/` |
| `context_dev` | `web_search` | `search` | `web` | `POST /v1/search` |
| `context_dev` | `web_scrape` | `web_scrape` | `fetch` | `POST /v1/web/scrape` |
| `doubao` | `web_search` | `web_search` | `web` | `POST /search_api/web_search` |
| `doubao` | `fetch` | `fetch` | `fetch` | `POST /search_api/fetch` |
| `keenable` | `search` | `search` | `web` | `POST /v1/search` |
| `keenable` | `fetch` | `fetch` | `fetch` | `GET /v1/fetch` |
| `langsearch` | `web_search` | `web_search` | `web` | `POST /v1/web-search` |
| `nimble` | `search` | `search` | `web` | `POST /v2/search` |
| `nimble` | `extract` | `extract` | `fetch` | `POST /v2/extract` |
| `open_websearch` | `search` | `search` | `web` | `POST /search` |
| `open_websearch` | `fetch_web` | `fetch_web` | `fetch` | `POST /fetch-web` |
| `yuanbao` | `search_pro` | `search_pro` | `web` | `POST /SearchPro` |

多接口映射有三个。Valyu 按 Web 和 Academic 选择搜索输入与结果投影。Bright Data 按 Web 和 Fetch 选择对应的 zone、目标 URL 和响应处理。ZenRows 在同一请求路径上按用途构造参数。根地址上的 Jina Reader、Scrape.do 和 ScraperAPI 沿用产品或操作名。Unpaywall 的 `doi` 代表路径中的标识符类型。

### 同一实例的其他传输

| 提供商与目标键 | 实际传输 | 选择依据 |
|---|---|---|
| `youcom.search` | `POST /mcp/free`，工具 `you-search` | You.com MCP 凭据 |
| `youcom.contents` | `POST /mcp/free`，工具 `you-extract` | You.com MCP 凭据 |
| `deepseek.search` | `POST /v4/ai/language-model`，工具 `deepseek_search` | Vercel Gateway 凭据 |
| `deepseek.fetch` | `POST /v4/ai/language-model`，工具 `deepseek_fetch` | Vercel Gateway 凭据 |

### LLM 协议对照

| protocol | endpoint | 适配器追加的路径 |
|---|---|---|
| `openai` | `chat_completions` | `/v1/chat/completions` |
| `openai` | `responses` | `/v1/responses` |
| `anthropic` | `messages` | `/v1/messages` |
| `gemini` | `interactions` | `/v1beta/interactions` |

LLM 的四个组合都保留原有键和请求形态。Agent 使用本地进程，没有可配置的 HTTP 端点。
