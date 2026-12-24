# 提供商实例与源码组织

2026-12-24 · 架构草案 · 基线 v11.2.0（c2816c4）

## 1. 范围与前提

这次要让一个提供商的不同端点、同一端点的多套参数，以及同一模型的不同用途都能单独选择。用一个验收例子约束架构。Tavily 同时启用 basic 和 advanced 两个搜索实例，调用方只指定 advanced 并将结果数改成 5 时，网关只创建一个逻辑搜索。basic 保留原有默认值。两者仍共享提供商的凭据轮换、重试策略和额度。

### 覆盖范围

- 统一 Native、LLM 和 Agent 的实例标识、配置解析、运行时装配、CLI、MCP 和守护进程协议。保留 `src/agent_search_gateway/` 包边界，每家 Native 独立建包。
- 所有现有 Native 能力按端点注册。拆开知乎、百度千帆和 alphaXiv 的组合调用。保留已有输入选择、受保护参数、响应映射、传输与 URL 适用规则。
- Search 调度实例，Fetch 按实例排优先级，后处理池引用 LLM 实例。Status 从已加载的实例生成公开清单。同步示例、安装检查、文档、工具描述及一次性迁移说明。
- 处理 [#148](https://github.com/Dingxingdi/agent-search-gateway/issues/148) 中的多默认值、部分覆盖和调用次数问题。新增实例可能增加费用，选择器必须让调用方能只执行一次。

### 边界与后续工作

本次只登记已接入的调用能力。Tavily 仍只接入 `search` 和 `extract`。保持一个已启用的 OA 解析实例上限，[#122](https://github.com/Dingxingdi/agent-search-gateway/issues/122) 的跨解析器回退留待第二个解析服务出现。URL 缓存键、刷新策略、论文合并策略、模型自动发现、后台轮询、插件加载和自动改写用户配置均不在范围内。`processing` 是内部职能，复用现有模型调用。

### 前提与保留项

沿用 Python 3.11+、setuptools、可选 MCP 依赖、单守护进程、Unix 套接字和启动时加载配置的方式。保留发行名、`agent_search_gateway.__version__`、`asg`、`agent-search-gateway` 和 `agent-search-gateway-mcp`。重启后使用新配置。接口与配置变更需要主版本迁移，本文不指定发布版本号。

## 2. 架构概览

守护进程在启动时把端点定义和用户配置解析为有序、只读的实例目录。每个实例只有一个功能接口，持有独立默认参数，通过提供商访问共享连接和调度资源。Search、Fetch、Processing、Resolve 和 Status 从同一个目录派生不同视图。一次请求在创建任务前完成实例选择、选项合并和输入绑定。之后由各自的调度器执行，结果仍沿用已有的网页、论文和正文处理流程。

| 概念 | 决定什么 | 例子 |
|---|---|---|
| Provider | 连接、身份、共享资源与接入方式 | `tavily`、`openai_main` |
| Endpoint | Native 已实现的调用能力，允许多个接口 | `valyu.search` 支持 web 和 academic |
| Instance | 选用哪一套配置 | 同属 tavily 的 fast 与 deep |
| Interface | 搜索、取文、解析或后处理的功能语义 | `academic` 使用论文结果管线 |
| Input binding | 某次调用需要哪些原始输入 | 站内搜索优先关键词，全网搜索优先问题 |
| Invocation | 一次请求中展开的一个逻辑任务 | 两次显式选中 deep 产生两次调用 |

以下关系图展示实例目录的消费者。每条箭头代表配置或运行时引用的流向，实际请求通过守护进程进入对应操作。

```mermaid
flowchart TD
  A["端点与协议定义"] --> C["配置解析"]
  B["TOML 与环境"] --> C
  C --> D["运行时装配"]
  D --> E["实例目录"]
  D --> F["共享资源"]
  E --> G["Search 计划"]
  E --> H["Fetch 顺序"]
  E --> I["Status 快照"]
  E --> J["内部实例"]
  G --> K["受配额约束的执行"]
  H --> K
  J --> K
  F --> K
```

同一个逻辑调用可有多次传输尝试。不同实例可以使用同一个凭据和同一个模型。业务上的结果来源仍是提供商，调度身份是 `(provider, instance)`，额度身份沿用凭据与服务规则。

## 3. 设计决策

### 3.1 源码组织与依赖

保留包根 `src/agent_search_gateway/`。以下路径均相对于该目录。一级目录按职责划分，端点实现按提供商聚合。根目录保留包版本与少量依赖最底层的公共定义。模块按使用者归属，避免再形成一个汇集各领域对象的 `models.py`。

| 目标路径 | 现有来源与新的边界 |
|---|---|
| `cli/`、`mcp/` | 将 `cli.py` 拆为参数、命令和输出，`cli/__init__.py` 导出 main。保留 MCP 入口、适配器、工具定义和可选依赖边界。 |
| `daemon/` | 原 daemon、protocol、socket_probe 和状态探测。负责套接字、分派、关闭和请求生命周期。 |
| `contracts/` | 从 models、providers/contracts、search_request、provider_options 提取实例键、请求与结果对象、严格解码、共用选项合并和执行协议。领域内部对象留在所属目录。 |
| `config/` | 拆分 TOML 读取、提供商与实例声明、连接参数、引用解析和迁移诊断。保留原有 retry 和 input_limits 入口。 |
| `runtime/` | 原 runtime 的装配、资源清理、实例目录与公开清单。提供商名称到资源集合的映射只在这里组装。 |
| `providers/native/` | 合并 providers/web 与 providers/academic 的注册入口。显式登记内置提供商，保留通用 HTTP 响应、候选过滤、输入绑定和池化执行支持。 |
| `providers/native/<provider>/` | 每家一个目录。`__init__.py` 导出定义，每个端点一个实现文件。两处以上使用的认证、载荷、解析或传输放到该提供商内部的共享模块。 |
| `providers/llm/`、`providers/agent/` | 各协议客户端、协议参数限制、外部进程及模型参数校验。保留四种模型协议和 Antigravity 的执行边界。 |
| `search/` | 原 orchestrators/search_plan、search、两类生成结果解析器、搜索结果 URL 处理。负责展开、预检、并发和按计划归并。 |
| `academic/` | 原 academic 与 orchestrators/paper。统一规范化论文、合并和补充 OA 信息。上游专属代码归各 Native 包。 |
| `fetch/` | 原 orchestrators/fetch、scheduler/fetch、scheduler/llm、fetch_content_parser。分离正文候选调度和后处理调度。 |
| `llm/` | 保留 prompts 与 stages，共用生成任务的提示词和执行逻辑。这里与 `providers/llm/` 的分工是任务语义与上游协议。 |
| `credentials/` | 原 credential_pool、quota、rate_limit 与重试策略。计费单位和限额作用域保持不变。 |
| `storage/`、`observability/` | URL 状态、序列化锁、结果发布与路径管理各归存储模块。请求上下文、诊断、脱敏及正文预览归可观测性模块。 |
| `doctor/` | 配置、连接成员、依赖和本地目录检查。复用配置校验器，按提供商和凭据去重。 |

**依赖方向。** CLI 与 MCP 共同使用协议和请求契约。daemon 调用 runtime 装配，runtime 把执行能力注入业务模块。业务模块只依赖契约和所需的领域服务。提供商实现不导入 CLI、MCP、daemon 或具体调度器，也不直接写 URLStore。配置层使用注入的端点定义检查选项，不能创建网络客户端。`contracts/` 不导入配置实现和提供商目录。共用的网络传输、并发、输入限制和错误类型保持在无反向依赖的底层模块。

**取舍。** 独立提供商包会增加小文件数量，但 Valyu 的两种搜索、alphaXiv 的 MCP 传输和单个工具规则都能在一个目录中找到。按 web、academic 放置端点会再次拆散同一上游。去掉 Python 包目录需要改变包发现和导入边界，还会引入内部 mcp 与第三方 mcp 的命名风险。保留现有包名并迁移内部导入，模块和同名包不能同时存在。安装、类型检查、文档生成和现有路径断言都随目录调整。

**扩展示例。** Tavily 包中有 `search.py`、`extract.py` 和 `__init__.py`。知乎包有 `zhihu_search.py`、`global_search.py` 和共用请求模块。alphaXiv 的 `discover_papers.py`、`lookup_paper.py`、`get_paper_content.py` 共用该包内的 MCP 与 URL 工具。新增已支持功能类型的端点时，实现和登记局限在提供商包内，补齐示例、端点清单、请求和结果测试。无需在 Search、Fetch、Status 新增按提供商名称分支。

### 3.2 提供商注册与端点清单

提供商定义管理连接模式和共享资源工厂。Native 端点定义以提供商名与端点名注册，记录默认接口，以及从接口到输入绑定、参数策略、URL 适用规则、执行函数与返回类型的映射。默认接口必须在支持集合内。LLM 和 Agent 的能力由其类型决定。LLM 的 `protocol` 和 `api_endpoint` 是提供商通信设置，保持与 Native 的端点名分离。

下表是 v11.2.0 的 40 家 Native 在新配置下的**建议标识**。列为接口，单元格为数组表的最后一段。每行同名端点复用一个实现模块。按上游操作名或 MCP 工具名取稳定的 snake_case 名称，通用代理 URL 使用逻辑操作名。名称不拼接 URL，不允许用户在 TOML 中发明新的远程调用。命名的代价是首次迁移需要对照表，收益是传输地址变化不要求重命名实例。

| 提供商 | web | academic | fetch | resolve |
|---|---|---|---|---|
| `alphaxiv` | — | `discover_papers`、`lookup_paper` | `get_paper_content` | — |
| `anysearch` | `search` | — | — | — |
| `apify` | `web_search` | — | `web_fetch` | — |
| `arxiv` | — | `query` | — | — |
| `baiduqianfan` | `web_search`、`agentic_search` | — | — | — |
| `brave` | `web_search` | — | — | — |
| `brightdata` | `request` | — | `request` | — |
| `context_dev` | `web_search` | — | `web_scrape` | — |
| `core` | — | `search_works` | — | — |
| `crossref` | — | `works` | — | — |
| `dblp` | — | `search_publ` | — | — |
| `decodo` | `search` | — | `scrape` | — |
| `deepseek` | `search` | — | `fetch` | — |
| `doubao` | `web_search` | — | `fetch` | — |
| `epochal` | `search` | — | `fetch` | — |
| `exa` | `search` | — | `contents` | — |
| `firecrawl` | `search` | — | `scrape` | — |
| `jina` | — | — | `reader` | — |
| `keenable` | `search` | — | `fetch` | — |
| `langsearch` | `web_search` | — | — | — |
| `linkup` | `search` | — | `fetch` | — |
| `nimble` | `search` | — | `extract` | — |
| `open_websearch` | `search` | — | `fetch_web` | — |
| `openalex` | — | `works` | — | — |
| `parallel` | `search` | — | `extract` | — |
| `scrape_do` | `google_search` | — | `scrape` | — |
| `scrapegraphai` | `search` | — | `scrape` | — |
| `scraperapi` | `google_search` | — | `scrape` | — |
| `scrapingant` | — | — | `markdown` | — |
| `scrapingdog` | `google` | — | `scrape` | — |
| `semantic_scholar` | — | `paper_search` | — | — |
| `serpapi` | `search` | — | — | — |
| `tavily` | `search` | — | `extract` | — |
| `tinyfish` | `search` | — | `fetch` | — |
| `unpaywall` | — | — | — | `doi` |
| `valyu` | `search` | `search` | `contents` | — |
| `youcom` | `search` | — | `contents` | — |
| `yuanbao` | `search_pro` | — | — | — |
| `zenrows` | `scrape` | — | `scrape` | — |
| `zhihu` | `zhihu_search`、`global_search` | — | — | — |

- 单功能端点默认采用唯一支持的接口。多功能端点的建议默认值为 `valyu.search → web`、`brightdata.request → web`、`zenrows.scrape → fetch`。保留 Valyu Web 与 Academic 原有的 search_type、数据源限制和各自解析器。Bright Data 保留分区设置，ZenRows 保留不同的目标构造和解析方式。迁移模板对多功能端点明确写出接口与实例名。
- 知乎、百度千帆和 alphaXiv 原来在一次搜索内启动两个分支。每个分支都改为独立调用，各有参数、输入、取消和结果。移除原有的双发逻辑，避免重复计费。原来合并分支时在一个逻辑任务内调度，拆开后每个实例独立取得并发名额，低并发下耗时可能增加。HTTP 尝试仍逐次计入同一配额。
- 同一个服务的不同传输继续通过凭据选择。You.com REST 与免费 MCP、DeepSeek 直连与 Vercel 的处理保持在各自包内。保留 TinyFish 与 Apify 的双地址、无凭据服务的共享规则、alphaXiv 的 URL 适用限制和固定 `fullText=true`。重试、备用传输和内部辅助 HTTP 请求均不额外注册为可选实例。
- 维护一份显式内置注册清单。每家提供商只导出具名定义，避免自动扫描模块产生顺序和导入副作用。实现时将上表与原 Web、Academic、OA 注册和测试矩阵逐项比对。按本表归并为 65 个提供商内的具名端点、68 种端点与功能组合。用户实际启用的实例数另计。

### 3.3 实例配置与运行时状态

**身份与默认值。** 配置中声明的每个实例都解析成一个 `InstanceKey(provider, instance)`。名称精确、区分大小写、非空，同一提供商内跨所有端点和功能唯一，显式名和默认名共同校验，含未启用项。键由两个字段组成，避免分隔符转义。保留提供商已有的命名与保留名约束。`enabled` 仍要求布尔值，省略按 false 处理。

| 类型 | TOML 数组表 | 省略 interface | 省略 name | 可选功能与模型 |
|---|---|---|---|---|
| Native | `[[providers.<provider>.<endpoint>]]` | 端点注册的默认值 | 端点名 | 见上表，不能配置通用 model |
| LLM | `[[providers.<provider>.instances]]` | web | 最终接口名 | web、academic、fetch、processing。启用项要求显式模型 |
| Agent | `[[providers.<provider>.instances]]` | web | 最终接口名 | web、academic、fetch。可省略模型，采用外部程序默认值，禁止 extra_body |

**装配。** 先解析本地声明、已提供字段、默认值及重名，再检查接口能力和引用。启用时校验必填默认参数、所有可用凭据和协议约束。按提供商创建一次共享资源，按实例绑定所需能力、独立选项和模型。冻结解析结果及派生索引，传输客户端和轮询游标的可变状态由相应资源持有。各请求只修改自己的选项副本。禁用项不能通过请求激活。仅承担内部 processing 或 resolve 的提供商仍需正确装配。

**取舍。** 按实例分配轻量执行对象，但保留重用客户端、凭据池和进程容量的能力。按接口或模型建立唯一字典会覆盖同一功能的多套配置。为每个实例新建凭据池会使轮询和限速失真。CLI 与 MCP 从运行中守护进程获取同一公开清单，避免各自读取配置引入版本偏差。

### 3.4 Search 选择与输入绑定

客户端仍传 `keywords`、`question`、`providers` 和 `include_others`。提供商映射的每个值是非空条目数组。条目只接受可选的 `instance` 与适用的 `extra_body`。省略 providers 时按默认范围搜索，指定提供商后只展开该名称下的条目。显式 instance 只能指向已启用的 web 或 academic 实例。缺省 instance 会展开该提供商全部启用的搜索实例。`include_others=true` 只补未列名的提供商，不补已点名提供商的其他实例。

按提供商声明顺序、请求条目顺序展开。对单个未指定实例的条目，延续 web 先于 academic 的现有顺序。相同接口内按解析后的端点表出现顺序和每个数组的行顺序排列，LLM 与 Agent 直接采用对应数组的行顺序。JSON 键顺序不改变计划。显式重复的条目独立运行，可附带不同选项，按条目序号区分。Search 不使用后处理池的去重规则。这个选择保留重复调用能力，但重复条目会产生额外费用。

先检查全部选择和参数，再派发。每个目标从自己的默认参数独立合并，保留已有的协议边界、参数保护与目标地址限制。对象递归合并，数组和标量整项替换。任何目标不接受某次覆盖时整批失败，包括之后可能因输入不足而跳过的目标。只有输入不满足时才跳过该调用。使用无 I/O 的绑定函数，保留原始问题、修剪后的关键词列表和单空格拼接文本，不引入自动改写。

| 目标 | 绑定策略 |
|---|---|
| Tavily 及沿用默认绑定的 Web、Crossref、CORE | 优先问题，缺失时使用关键词。百度千帆两端点分别沿用此规则。 |
| Valyu 两种 search、Semantic Scholar、OpenAlex、dblp | 优先关键词，缺失时使用问题。 |
| 知乎 | zhihu_search 优先关键词，global_search 优先问题。只有一种输入时均可回退。 |
| arXiv、Parallel | 必须有关键词。保留 arXiv 表达式和 Parallel 的 objective 优先级、差异与长度约束。 |
| Linkup | 启用 search 要求配置 depth。按合并后的深度决定是否仅接受关键词，保留 flash、fast、standard、deep 差异。 |
| TinyFish、DeepSeek | 优先关键词，可将不同的问题作为 purpose 或 ori_question，保留原有字段优先级与可选上下文长度回退。 |
| alphaXiv | lookup_paper 只需要关键词。discover_papers 需要原始关键词列表和问题，只有该端点要求 difficulty。 |
| LLM、Agent | 必须有 question。接口决定提示词、结果解析与归并路径。使用实例绑定的模型。 |

空结果也算一个完成的批次。收齐后按计划顺序归并，网页保留 URL 规范化、去重和正文候选，论文按原提供商来源聚合，优先级表按提供商首次出现去重。相同提供商的两次调用不构成两个独立学术来源。只对符合条件的 DOI 执行现有 OA 补充与缓存。保留论文落地链接与网页去重、论文后置和原结果格式。

### 3.5 Fetch、后处理与缓存

**取文顺序。** `fetch.order` 是对象数组。提供商加实例名精确定位一个 Fetch 实例，只有 provider 时按配置展开该提供商的全部 Fetch 实例。依次展开后，将未列出的可用实例按声明顺序追加。省略整个 order 时完全使用此顺序。保留对已知但未开启 Fetch 的提供商级占位支持。显式的实例引用应指向已启用的 Fetch 实例。建议对重复展开同一个键报配置错误，避免分组和精确写法重叠后重复计费。

调度器保留 URL 适用性检查、候选就绪检查、等待预算、跳过不可用成员和首次接受即停止的行为。优先级代表就绪候选的尝试顺序。前面的候选处于冷却时，后面的就绪候选可先执行。每个候选独立持有选择预算。网络调用结束释放提取端额度占用后再做 judge，防止共用凭据时互等。正文未通过质量判断才按原策略继续尝试其他候选。judge 本身的依赖失败终止本次处理。

**Fetch 参数。** `options.<provider>.extra_body` 作用于该提供商的全部启用 Fetch 实例。`options.<provider>.instances.<name>.extra_body` 只作用于具名实例。二者均可省略。使用实例默认值、提供商级覆盖、实例级覆盖依次合并，每层独立检查保留字段。每个被覆盖的目标都必须支持相应参数。Agent 不接受这些选项。参数既不选取候选，也不改变优先级。任何错误都在缓存读取或发出请求之前报告。选择结构化对象便于校验，代价是旧版 options 需要增加一层 extra_body。

**状态与存储。** 继续按规范化 URL 维护 URLStore 与串行锁。重复请求合并键保持为规范化 URL 和规范化 focus。不同参数可能复用缓存，或共享同一在途请求的结果。实例级覆盖只在实际调用上游时生效。保持既有正文状态转换、不可用状态和聚焦摘要的行为，避免把缓存策略变更与实例迁移耦合。

**后处理。** `fetch_llm.providers` 和各阶段的 providers 仅保存 `{provider, instance}` 引用，要求指向已启用的 LLM processing 实例。阶段为 judge、safety、content_clean、focus_summary。每一阶段必须有专属或通用候选。阶段就绪候选优先，通用池是真实后备。保留 round_robin 和 fill_first 的独立游标。同一池内重复键报错，跨阶段允许复用。一次阶段调用内，同一键在阶段池和通用池相遇时只算一个候选。不同实例可引用同一模型，允许在不同参数之间回退，代价是相同模型可能产生不止一次费用。处理提示词由阶段决定，禁止直接调用普通网页搜索实例做后处理。

### 3.6 凭据、并发与关闭

HTTP 实例共同引用提供商的凭据池。相同 API Key 的实际值继续跨提供商共享 QuotaIndex，匿名服务继续按现有规则归组。凭据轮换策略与后处理候选策略各自生效，先完成一个实例内部的成员选择、重试和凭据回退，再决定是否换候选。保留 429 冷却、Retry-After、每次 HTTP 发送的速率计数和逻辑操作的并发上限。Agent 共享进程启动窗口与进程容量。增加实例不复制额度或进程预算。

Search 对每个独立计划项并发调度，收集按计划序。Fetch 的正文来源逐一尝试。Processing 的一个阶段只接受一个有效结果。三种行为复用标识和资源，分别保留调度器，以免一个通用循环混淆并行、回退与部分成功。取消、超时及装配失败均由取得资源的组件回收任务和预留，runtime 统一关闭客户端。单个实例不能关闭共享池。

### 3.7 状态、隐私与前端

从运行中实例目录按提供商和实例声明顺序导出白名单字段。只包含已启用的 web、academic、fetch，移除公开集合为空的提供商。每个提供商显示 type 与 instances，每个实例显示 interface。Native 增加逻辑端点名，LLM 和 Agent 增加已配置的模型名称，Agent 使用外部默认模型时省略 model。凭据、API 地址、命令参数、私有选项、内部后处理和解析实例不出现在清单中。模型名可见是明确的公开行为变化，在迁移文档说明，避免将敏感信息放入公开名称。

守护进程负责构造清单，CLI 输出人类可读文本，MCP 返回 JSON 文本。两端共享严格解码及错误语义。Status 不读磁盘配置、不发现模型、不触发上游调用，不代表健康或剩余额度。避免动态工具模式，以确保长连接客户端可在 daemon 重启后重新读取清单。

调试事件区分 provider、instance、interface、端点、阶段与条目序号。选项隐私判定使用与调度相同的选择逻辑，含启用的内部依赖。解析前失败时保守脱敏。保持敏感请求、响应预览和异常上下文的现有保护，不将请求内容、凭据或完整设置写入新增诊断字段。实例标识不进入公开搜索结果行。

### 3.8 一次性迁移

全部配置与请求边界同次切换。旧结构会给出定位到字段的指引，用户自行迁移，网关不会修改用户文件。兼容层难以推断一行旧参数应绑定哪套实例，静默接受旧选择器可能额外计费。

| 旧配置或调用 | 新写法与保留语义 |
|---|---|
| Native 的 web、academic、fetch、resolve 子表 | 按第 3.2 节逐项改为端点数组表。旧版 fetch 单表与名为 fetch 的新数组表按结构区分。移除无能力的禁用占位。 |
| 知乎、千帆的组合参数 | 各自拆成两个端点实例，移除选项中的旧分支包装。按原合并顺序配置 zhihu_search 后 global_search、web_search 后 agentic_search。 |
| alphaXiv academic | 先配置 discover_papers，再配置 lookup_paper，以保留两者均运行时的历史源顺序。difficulty、prioritize 只移到发现实例。取正文单列 get_paper_content。 |
| Valyu、Bright Data、ZenRows | 共用端点的各用途分别声明实例，显式命名和设置 interface，凭据仍写一份。 |
| LLM、Agent 功能表或请求指定 model | 将每套需独立选择的模型和默认值写入 instances。旧接口名可用作实例名。想增加可调用配置需编辑 TOML 并重启。 |
| fetch.order 字符串与扁平 options | 顺序项改用对象。请求参数放在 provider 下的 extra_body 或 instances 映射。 |
| fetch_llm 中的模型和参数 | 迁移为 processing 实例及具名引用。配置不同则创建不同实例。 |
| 旧 Search 条目、旧 Status 消费者 | 用实例名代替请求级 interface 和 model。旧选择器直接报错。消费者读取 providers 下的 type 和 instances。 |

同步 `config.example.toml`、`config.youcom-free.fragment.toml`、README、公开契约、限速与费用说明、变更记录、CLI 帮助、MCP 工具描述、doctor 诊断、安装样例、构建脚本及引用旧模块的测试。示例维持旧版各项的启用意图，演示其他付费实例时默认禁用。配置变更前停止旧 daemon，迁移后用 doctor 检查，再 start 和 status。保留默认安装与可选 MCP 安装的区分。

## 4. 组件清单

| 组件 | 目的 | 主要职责 | 输入与输出 | 依赖 | 持有状态 | 数据流角色 |
|---|---|---|---|---|---|---|
| CLI / MCP | 对外操作 | 参数解析与展示 | 命令或工具参数 → 请求，响应 → 文本或结果 | contracts、socket client | 本次请求 | 入口、出口 |
| daemon | 管理服务 | 进程、套接字、请求编号、分派 | Request → Response | runtime、contracts | 连接、关闭标志 | 协调 |
| 提供商定义 | 描述能力 | 声明端点、默认接口、选项策略、执行工厂 | 名称 → ProviderDefinition | 各适配器和契约 | 只读注册表 | 元数据来源 |
| 配置解析器 | 建立有效配置 | 结构、命名、能力、引用、限额校验 | TOML、环境、定义 → ResolvedConfig | contracts、策略 | 无长期状态 | 校验与转换 |
| runtime | 装配执行资源 | 创建池与客户端，绑定实例，派生公开视图，异常清理 | ResolvedConfig → Runtime | 凭据、工厂、调度器 | 目录、共享客户端、可关闭对象 | 资源所有者 |
| 端点与协议适配器 | 对接上游 | 输入绑定、参数保护、请求和结果转换 | 绑定输入 → Web、Paper、正文、OA 或生成文本 | 协议客户端、HTTP 或进程 | 只读策略与共享资源引用 | 执行与转换 |
| Search 计划器 | 保持调用数可预测 | 展开、校验、复制默认参数、判定跳过 | SearchRequest + 目录 → SearchPlan | 实例契约与绑定器 | 请求内计划 | 调度前校验 |
| Search 执行器 | 收集批次 | 并发、取消和归并 | SearchPlan → 结果文件 | 适配器、学术聚合、存储 | 运行中任务 | 协调 |
| 论文聚合与 OA | 补全论文 | 去重、DOI 解析和最优链接选择 | PaperHit 列表 → PaperRecord 列表 | 唯一可选 resolver | DOI 缓存 | 归并 |
| Fetch 执行器 | 获取正文 | 选项校验、请求合并、正文状态机 | FetchRequest → 文本 | 存储、两类调度器 | 在途请求 | 协调 |
| Fetch 来源调度器 | 依次尝试可用候选 | URL 适用性、等待与释放、验收 | URL + 实例选项 → FetchOutcome | Fetch 实例、judge | 候选与等待预算 | 调度 |
| 处理阶段调度器 | 选择生成模型 | 阶段池、通用池、去重和回退 | 阶段与消息 → 阶段结果 | processing 实例、LLM 协议 | 池游标、阶段内尝试集合 | 调度 |
| 凭据与额度 | 共享上游预算 | 预留、窗口、冷却、重试和归还 | 调用 → 可用凭据或等待 | 现有限速器与时钟 | 池游标及配额 | 资源调度 |
| 存储与发布 | 保持结果契约 | 规范化、URL 状态、文件写入 | URL 和批次 → URLRecord、文件路径 | 文件系统、序列化锁 | URLStore、结果文件 | 结果存储 |
| Status / doctor | 提供可用性信息 | 分别展示运行中清单、检查磁盘配置 | 公开目录或配置 → 状态与诊断 | daemon 或配置校验 | 只读快照或临时探测 | 观察 |

## 5. 入口与数据流

以下伪代码标明组件边界和异常去向。函数名表达职责，实际实现优先复用项目原有函数。

### 5.1 CLI 启动与配置加载

```text
CLI.start(debug):
    paths = resolve_runtime_paths()
    daemon.prepare_directories_and_socket(paths)
    if existing_listener_or_unsafe_socket: return startup_error
    try:
        declarations = config.read_toml()
        catalog = providers.builtin_definitions()
        resolved = config.resolve(declarations, environment, catalog)
        if obsolete_shape or invalid_binding or bad_reference: raise ConfigFailure
        resources = runtime.build_shared_resources(resolved)
        instances = runtime.bind(resolved.instances, resources, catalog)
        views = runtime.index(instances, resolved.fetch_order, resolved.fetch_llm)
        snapshot = runtime.public_inventory(instances)
        daemon.bind_socket_and_serve(views, snapshot)
    catch config_error, build_error or socket_error:
        release_partial_resources_and_own_socket()
        return safe_startup_error
    on signal or cancellation: await daemon.shutdown()
```

资源从第一次取得起就注册清理动作。所有引用和默认参数在可服务前完成校验。启动时不发起计费搜索或模型探测。

### 5.2 CLI doctor

```text
CLI.doctor():
    try:
        config = resolve_same_catalog_and_config_as_start()
        report_configuration_and_each_required_credential(config)
    catch invalid_configuration:
        record_safe_paths_and_migration_hints()
    always: probe_and_cleanup_local_directories()
    if config_valid and open_websearch_has_enabled_capability:
        for member in its_credentials:
            try: check_existing_health_endpoint_once(member)
            catch timeout or nonhealthy: mark_member_failed()
    return failure_if_any_check_failed()
```

### 5.3 CLI 与 MCP Search

```text
CLI.search(argv) or MCP.search(arguments):
    parse_typed_request_or_return_input_error()
    response = exchange_with_daemon_or_return_transport_error()
    if failure: return frontend_safe_error(response)
    if CLI: print_absolute_path(response)
    else: read_and_validate_result_file_or_return_tool_error(response)

daemon.search(request):
    if closing: return DAEMON_SHUTTING_DOWN
    if neither keywords nor question: return EMPTY_QUERY
    try:
        selections = search.expand_and_validate(request, views.search)
        for item in selections:
            options = item.instance.validate_and_merge_independent_defaults(item.entry)
            bound = item.instance.bind_search(inputs, options)
            if missing_required_input(bound): plan.skip(item)
            else: plan.add(item.key, item.ordinal, bound)
    catch unknown_target, forbidden_field or invalid_options: return BAD_REQUEST
    if plan.calls is empty: return NO_SEARCH_PROVIDERS
    try:
        concurrently for call in plan.calls:
            try:
                output = await call.run_with_shared_resources()
                batches[call.position] = parse_by_interface(output)
            catch execution_failure, exhausted_timeout or invalid_response:
                record_failure_without_discarding_other_batches(call)
        if no_successful_batches_including_empty: return ALL_PROVIDERS_FAILED
        urls = storage.admit_web_candidates_in_plan_order(batches)
        papers = academic.aggregate_in_plan_order(batches)
        if views.resolver:
            for eligible_unique_doi in papers:
                try: apply_cached_or_resolved_links()
                catch timeout, no_match or dependency_failure: keep_original_paper()
        return storage.publish_mixed_results_or_report_write_failure(urls, papers)
    on cancellation or unexpected_defect:
        cancel_and_join_outstanding_tasks()
        release_reservations_and_propagate()
```

### 5.4 CLI 与 MCP Fetch

```text
CLI.fetch(argv) or MCP.fetch(arguments):
    parse_url_focus_and_structured_options_or_return_input_error()
    response = exchange_with_daemon_or_return_transport_error()
    return final_text_or_frontend_safe_error(response)

daemon.fetch(request):
    if closing: return DAEMON_SHUTTING_DOWN
    try:
        url, focus = normalize(request)
        prepared = fetch.validate_and_merge_all_overrides(views.fetch, url, request.options)
    catch invalid_url_or_options: return corresponding_input_error
    flight = singleflight.join_or_lead_atomically(url, focus)
    if flight.is_follower: return await flight.same_request_result()
    with flight.leader_scope(), storage.serialization(url):
        while true:
            state = storage.get_or_create(url)
            if state is UNAVAILABLE: return existing_unavailable_message
            if state is NEED_JUDGE:
                if cheap_check_fails or judge_rejects: storage.reject_cached_candidate()
                else: storage.accept_cached_candidate()
            if state is NEED_FETCH:
                remaining = compatible_fetch_instances_in_order(url)
                if empty(remaining): return NO_URL_FETCH_PROVIDERS
                while remaining:
                    candidate = reserve_first_ready_or_wait_with_budget(remaining)
                    if wait_timed_out: record_execution_failure_and_remove_candidate()
                    else:
                        remove_candidate_from_remaining(candidate)
                        try: body = fetch_once_with_credential_fallback(candidate, prepared[candidate.key])
                        catch transport_failure: record_failure_and_continue()
                        finally: release_source_reservation()
                        if semantic_rejection_or_cheap_check_fails: mark_rejected_and_continue()
                        if processing.judge(body) accepts: store_candidate_and_break()
                        else: mark_rejected_and_continue()
                if exhausted_with_any_rejection: storage.mark_unavailable()
                if exhausted_with_only_execution_failures: return ALL_PROVIDERS_FAILED
            if state is NEED_CLEAN: storage.set_clean_content(processing.content_clean(raw))
            if state is NEED_SAFETY:
                if processing.safety(content) rejects: storage.mark_unavailable()
                else: storage.mark_ready()
            if state is READY:
                if focus: return processing.focus_summary(content, focus)
                return content
        on terminal ExecutionFailure from judge of a newly fetched body:
            propagate_existing_safe_error_without_another_fetch()
        on other processing dependency failure: return LLM_STAGE_FAILED
        on cancellation: release_reservations_and_locks_then_propagate()
```

### 5.5 后处理与独立回退

```text
processing.run(stage, text):
    candidates = resolve_enabled_processing_refs(stage_pool, shared_pool)
    excluded = empty_set()
    while untried_candidate_exists(candidates, excluded):
        key = prefer_ready_stage_then_ready_shared_excluding_stage_keys(excluded)
        if none_ready: await wait_or_exclude_expired_keys(excluded)
        else:
            reserve_and_update_only_selected_pool_cursor()
            excluded.add(key)
            try:
                prepared = prepare_stage_request(key, text)
                return execute_and_parse_stage(key, prepared)
            catch local_preflight_error: raise stage_failure
            catch execution_or_result_validation_failure: continue
            finally: release_reservation_and_join_observers()
    raise stage_failure
```

该入口仅由内部阶段调用。继续区分模型执行失败、无效阶段结果及有效的否定判定。一个明确的否定结果不能通过换模型改写成肯定。

### 5.6 CLI 与 MCP Status

```text
status():
    reject_unexpected_arguments()
    observed = probe_and_request_status_from_daemon()
    if missing_socket: return existing_offline_CLI_or_MCP_result()
    if socket_unreachable: return existing_safe_transport_error()
    if listener_connected_but_shutdown_or_inventory_invalid_or_timeout:
        if CLI: display_running_with_inventory_unavailable()
        else: return safe_tool_error()
    if running: validate_public_instances_then_render_CLI_text_or_MCP_JSON()
```

### 5.7 CLI 停止与 MCP 服务生命周期

```text
CLI.stop():
    if absent: return success
    request_shutdown_through_socket()
    daemon.stop_admitting_new_work_and_drain_existing_requests()
    daemon.close_owned_resources_and_unlink_only_owned_socket()
    if exchange_fails: return existing_transport_error
    return shutdown_acknowledgement

MCP.serve():
    if missing_optional_dependency_or_invalid_transport: return startup_error
    expose_static_search_fetch_status_schemas()
    for tool_call: validate_arguments_and_use_the_corresponding_flow_above()
    on cancelled_session_or_transport_failure: clean_up_owned_client_resources()
```

沿用现有 socket 等待和进程超时策略。客户端断连不承诺已派发的守护进程任务必然停止。

## 6. 接口与契约

### 6.1 配置示例

下例展示一组关联声明，沿用部署原有的凭据数组、代理、限额和环境变量引用，省略了这些连接设置。`local_model` 只是示意名称。演示配置启用了多个会产生请求的实例，不作为安装模板的默认启用清单。

```toml
[[providers.tavily.search]]
name = "fast"
enabled = true
extra_body.search_depth = "basic"

[[providers.tavily.search]]
name = "deep"
enabled = true
extra_body.search_depth = "advanced"

[[providers.tavily.extract]]
name = "basic"
enabled = true
extra_body.extract_depth = "basic"

[[providers.tavily.extract]]
name = "advanced"
enabled = true
extra_body.extract_depth = "advanced"

[[providers.valyu.search]]
name = "general"
interface = "web"
enabled = true

[[providers.valyu.search]]
name = "papers"
interface = "academic"
enabled = true

[[providers.jina.reader]]
enabled = true

[providers.openai_main]
type = "llm"
protocol = "openai"
api_endpoint = "chat_completions"

[[providers.openai_main.instances]]
name = "papers"
interface = "academic"
model = "local_model"
enabled = true

[[providers.openai_main.instances]]
name = "processor"
interface = "processing"
model = "local_model"
enabled = true

[providers.antigravity]
command = "agy"
max_concurrency = 1

[[providers.antigravity.instances]]
name = "general"
enabled = true

[fetch]
order = [
  { provider = "tavily", instance = "basic" },
  { provider = "jina" },
  { provider = "tavily", instance = "advanced" },
]

[fetch_llm]
provider_strategy = "round_robin"

[[fetch_llm.providers]]
provider = "openai_main"
instance = "processor"
```

### 6.2 公开调用

MCP Search 的完整参数示例如下。CLI 用 `--providers` 接收同一 providers 对象，其他顶层字段使用对应选项。每个请求只接受既定键。保留严格 JSON、重复键检查、非空输入和尺寸限制。

```json
{
  "keywords": ["retrieval", "evaluation"],
  "question": "有哪些公开的检索评测方法？",
  "providers": {
    "tavily": [{"instance": "deep", "extra_body": {"max_results": 5}}],
    "valyu": [{"instance": "papers"}]
  },
  "include_others": true
}
```

按上面的配置会计划四个逻辑调用，顺序为 Tavily deep、Valyu papers、openai_main papers、Antigravity general。Tavily 取问题，Valyu 取关键词，后两个取问题。fast 和 Valyu general 被各自提供商的显式选择排除。processor 与三个 Fetch 实例不参与 Search。省略 include_others 时只剩前两个。重试和 OA 补充可能让传输次数不同于逻辑调用数。

MCP Fetch 参数示例如下。CLI 通过 `--options` 接收同一 options 对象。

```json
{
  "url": "https://example.org/article",
  "options": {
    "tavily": {
      "extra_body": {"format": "markdown"},
      "instances": {
        "advanced": {"extra_body": {"format": "text"}}
      }
    }
  }
}
```

缓存未命中且所有候选就绪时，先试 Tavily basic，按需再试 Jina reader、Tavily advanced。后者才收到 text。CLI 返回正文或聚焦摘要。Search 的公开结果继续使用 web 与 paper 行，CLI 输出结果文件绝对路径，MCP 读取并返回结果。

MCP Status 对应的 JSON 内容如下。命令行以可读文本展示相同公开信息。仅返回已启用的公开实例。

```json
{
  "running": true,
  "providers": {
    "tavily": {
      "type": "native",
      "instances": {
        "fast": {"endpoint": "search", "interface": "web"},
        "deep": {"endpoint": "search", "interface": "web"},
        "basic": {"endpoint": "extract", "interface": "fetch"},
        "advanced": {"endpoint": "extract", "interface": "fetch"}
      }
    },
    "valyu": {
      "type": "native",
      "instances": {
        "general": {"endpoint": "search", "interface": "web"},
        "papers": {"endpoint": "search", "interface": "academic"}
      }
    },
    "jina": {
      "type": "native",
      "instances": {"reader": {"endpoint": "reader", "interface": "fetch"}}
    },
    "openai_main": {
      "type": "llm",
      "instances": {"papers": {"interface": "academic", "model": "local_model"}}
    },
    "antigravity": {
      "type": "agent",
      "instances": {"general": {"interface": "web"}}
    }
  }
}
```

离线返回 `{"running":false,"providers":{}}`。运行中没有公开实例时 running 为 true，providers 为空。沿用运行状态与清单可用性分离的处理方式。

### 6.3 内部契约与迁移检查点

| 内部对象 | 最少需要保留的信息 | 从旧实现迁移时检查 |
|---|---|---|
| InstanceKey | provider、instance | 替换按名称或按 provider、interface 访问单一目标的索引。 |
| ResolvedInstance | key、kind、可选的 native endpoint、interface、顺序、配置模型、不可共享修改的默认参数与执行策略 | 配置解析、客户端装配、公开目录和调用计划均引用同一解析结果。 |
| SearchCall | key、条目序号、计划位置、原始输入的绑定结果、独立选项、已绑定执行器 | 替换 SearchKey 的身份用法。接口仍作为执行属性传给提示词与解析器。 |
| FetchCandidate | key、URL 谓词、独立的生效选项与选择预算 | 原先按 provider.name 索引的参数、日志和尝试状态应逐项检查。 |
| ProcessingCandidate | key、已绑定模型调用、池内序号 | 将 provider 与 model 组成的去重键替换为 InstanceKey，模型仍用于实际请求。 |
| ProviderResources | 凭据池、客户端或进程运行器、额度引用 | 新实例不创建额外凭据、限速窗口或进程配额。 |
| PublicInventory | 经过白名单投影的独立快照 | 校验 daemon 编码、CLI 解码与 MCP 输出，避免直接序列化内部对象。 |

内部类型名和文件名允许在实现时细化。稳定边界为第 6.1、6.2 节的公开配置和请求形状、选择与计费语义、安装入口和结果格式。
