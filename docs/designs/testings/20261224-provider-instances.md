# 提供商实例与源码组织的测试设计

2026-12-24 · 待评审 · [架构设计](../architectures/20261224-provider-instances.md) · [错误处理](../error-handlings/20261224-provider-instances.md) · 基线 v11.2.0（c2816c4）

## 1. 从一次调用验收实例选择

[问题 #148](https://github.com/Dingxingdi/agent-search-gateway/issues/148) 的核心验收用例是同一端点有两套默认参数时，调用方能只选其中一套并覆盖一个字段。下面的断言用于后续实现和回归，当前文档不代表新功能已通过测试。

使用架构第 6.1 节的 TOML，补齐隔离的测试凭据和本地传输。配置包含 5 家提供商、10 个启用实例，其中 6 个搜索、3 个取文、1 个后处理。除专门验证重试、OA 或回退的情形外，每个调用一次成功，不做额外补查。以不同实例的可区分结果验证实际调用，避免从返回行数倒推费用。

| 操作 | 预期观察 |
|---|---|
| 启动后用 CLI 和 MCP 查询 Status | 两端均显示 5 家、9 个公开实例，顺序和字段符合架构第 6.2 节。内部 processor 不可见。没有上游请求。 |
| 仅传问题和 `{"tavily":[{"instance":"deep","extra_body":{"max_results":5}}]}` 作为 providers | 恰好一个逻辑调用和一次 HTTP 发送。载荷含原问题、`search_depth=advanced` 和 `max_results=5`。没有 fast 或其他提供商调用。 |
| 随后以同一问题仅选 fast，再单独选 deep，均无覆盖 | 两次各发送一次。深度依次是 basic、advanced，均不继承上一次的结果数覆盖。并发执行带不同覆盖的两个请求也应成立。 |
| 原样执行架构第 6.2 节的 Search | 计划依次为 tavily 的 deep、valyu 的 papers、openai_main 的 papers、antigravity 的 general。tavily 取问题，valyu 取关键词，两个生成实例各取问题。去掉 `include_others` 只保留前两项。 |
| 保留两种输入并省略 providers | 共六项，依次为 tavily 的 fast、deep，valyu 的 general、papers，openai_main 的 papers 和 antigravity 的 general。 |
| 原样执行第 6.2 节的 Fetch。全部就绪，前两次取文明确拒绝，第三次接受 | 正文来源依次为 tavily 的 basic、jina 的 reader、tavily 的 advanced。第一项收到 markdown，第二项没有 Tavily 参数，第三项收到 text。后处理次数单独统计。 |

让同一套输入通过 CLI 和 MCP 访问同一个测试 daemon。每轮涉及缓存的比较使用独立 URL 或等价的初始状态。比较 Search 的已解析文件行、Fetch 的正文和 Status 的公开字段，分别检查 CLI 的绝对路径与 MCP 的返回内容。

## 2. 测试依据与迁移方法

- 在变更前固定现有请求载荷、响应样本、发布顺序、URL 状态和额度行为。先新增能暴露同名覆盖、额外调用、错误路由的失败用例，随后迁移实现。保留故障样本，不能靠放宽断言适配新目录。
- 分开记录展开项、跳过理由、逻辑调用、HTTP 尝试、Agent 启动、处理阶段、缓存读写和发布文件。并发路径记录计划位置及条目序号，实际发送先后只在调度器保证顺序时断言。
- 使用临时 HOME、配置、套接字与结果目录。复用 `tests/support/controlled.py` 的手动时钟和受控提供商，通过事件指定完成顺序。HTTP、MCP 上游和外部程序用本地替身，未声明的外部请求直接令测试失败。默认套件不要求真实凭据。
- 以下测试路径均指重构前的定位点。迁移后保留覆盖范围，允许按职责拆分测试。预期值从独立样例手写，不从被测的注册、计划、合并或序列化函数回算。

## 3. 注册、配置和装配

### 3.1 端点清单

将架构第 3.2 节逐项转为独立期望集合。比较提供商名、端点名、默认接口、全部支持接口、输入要求与参数策略，同时检查重复、遗漏和多余注册。单看总数无法发现两个端点被互换。

| 基线 | 迁移后的断言 |
|---|---|
| 40 家 Native，现有接入范围不变 | 40 个提供商包、65 个不同的提供商与端点组合、68 个提供商与端点及接口组合。Tavily 仅有 search 和 extract，配置 research 失败。 |
| 30 个 Web 搜索注册、8 个学术搜索注册 | 知乎和百度千帆各拆成两个 Web 端点，alphaXiv 拆成两个学术端点。得到 32 个 Web 和 9 个学术搜索目标。另有 26 个 Fetch 和 1 个 resolve。 |
| 一个端点可承担两种功能 | 省略 interface 时，valyu.search 和 brightdata.request 默认 web，zenrows.scrape 默认 fetch。显式配置另一功能，用两个独立名称验证请求体、结果类型、解析器和公开清单各自正确。 |
| 一个服务有多种凭据或传输 | 分别验证 You.com REST 与免费 MCP、DeepSeek 直连与 Vercel、TinyFish 和 Apify 的不同地址。切换成员不增加实例或改变逻辑端点。 |

在 `tests/providers/test_registry.py` 和 `tests/providers/test_search_input_matrix.py` 中按完整身份检查集合相等。对每种功能沿用成功、合法空结果或无匹配、部分坏记录、畸形响应、鉴权与协议失败等适用样本。用仅测试时注入的陌生名称验证通用计划、取文适用性和 Status，生产注册表保持不变。

### 3.2 声明、引用与迁移

| 用例 | 断言 |
|---|---|
| 省略 name、interface、enabled | Native 的名称取端点，LLM 与 Agent 名称取最终接口。后两者省略接口默认 web。未启用项不进入运行视图。 |
| 同一端点两行均省略名称、跨端点或跨功能重名、默认名与显式名冲突、禁用项重名 | `config_error` 指向两处路径和数组下标。空白名称失败。大小写不同或提供商不同可区分。含标点的合法实例名作为一个完整字段往返。 |
| 为 LLM 和 Agent 各建两个同模型实例，分别测试同功能和不同功能 | 点名其中一个时只调用该实例，省略实例时按适用范围展开。启用的 LLM 必须配置模型。Agent 未配置模型时不附加模型参数，指定时只传已配置的安全值。禁止给 Agent 配置 extra_body。 |
| 已知端点配错功能、非法 enabled、受保护的默认值、凭据放进实例表 | 禁用状态也拒绝结构错误。启用时验证必填项和每个可用凭据。Linkup 缺 depth 失败，alphaXiv 只有 discover_papers 要求 difficulty。 |
| 引用未知、禁用或功能不符的实例，或启用两个 resolve | start 和 doctor 指出相同配置位置。仅承担内部工作的提供商仍能装配，公开清单中没有该项。 |
| 旧 web、academic、resolve、LLM 或 Agent 功能表，旧组合包装、字符串 order、后处理模型条目 | 每类有独立拒绝样本及修复后的成功样本。旧 `[providers.doubao.fetch]` 失败，新 `[[providers.doubao.fetch]]` 合法。失败后原配置字节不变。 |

用 `config.example.toml` 和 `config.youcom-free.fragment.toml` 做迁移回归，分别比较旧能力与新实例的启用意图、默认载荷及连接设置。组合调用按原顺序对应两个独立实例。演示额外付费选项的实例默认关闭。对照 `tests/runtime/test_unified_provider_pools.py` 检查同一提供商复用资源，跨次装配不共享游标、缓存或关闭状态。

## 4. Search 的输入、费用与输出

### 4.1 按目标校验最终载荷

迁移 `tests/support/search_input_cases.py` 和 `tests/support/provider_option_cases.py`。将原来期望一次组合调用产生两份载荷的行拆成每个端点一行。每个 Native 搜索目标分别测仅关键词、仅问题、两者都有。基础矩阵从 38 × 3 = 114 组变为 41 × 3 = 123 组，额外的深度、传输和长度变体另计。每格断言绑定、方法、地址、参数和发送次数。表中 K 代表修剪后的关键词按原边界单空格连接，Q 代表原问题，跳过意味着零发送。

| 目标 | 仅关键词 | 仅问题 | 两者都有 |
|---|---|---|---|
| Tavily、Crossref、CORE、千帆两个端点、知乎 global_search 等优先问题的目标 | K | Q | Q |
| 知乎 zhihu_search、Valyu 两种搜索、Semantic Scholar、OpenAlex、dblp | K | Q | K |
| Linkup 的 flash、fast | K | 跳过 | K |
| Linkup 的 standard、deep | K | Q | Q |
| arXiv | 关键词表达式 | 跳过 | 关键词表达式 |
| Parallel | 关键词查询 | 跳过 | 关键词查询及适用的 objective |
| TinyFish、DeepSeek | K | Q | K 及适用的 purpose 或 ori_question |
| alphaXiv lookup_paper | K | 跳过 | K |
| alphaXiv discover_papers | 跳过 | 跳过 | 原关键词列表、Q、difficulty |
| LLM、Agent 的 web 与 academic，另计 | 跳过 | Q | Q |

- 让 K 与 Q 内容明显不同，再测相同文本、内嵌连续空格、引号、非 ASCII、保留字符、边界长度与编码后超限。比较 URL 编码、字段类型和协议消息。保留辅助上下文的既有省略规则，调用方显式选项不能静默丢失。
- 为同一 Linkup 端点配置 fast 和 deep 两个实例。仅给问题时只有 deep 执行。请求内将 fast 实例的 depth 覆盖为 deep 后，两个实例均执行。下一请求恢复原行为。
- 知乎、千帆和 alphaXiv 分别验证只启用第一个端点、只启用第二个端点、均启用、均启用但只选其中一个。输入充足、无重试时依次产生 1、1、2、1 个上游业务操作。MCP 连接握手另计。一个端点超时不能触发另一个未选端点。
- 覆盖四种模型协议和 Antigravity。以相同模型、不同名称和功能验证提示词、参数、结果解析和合并路径。模型调用成功后若网关解析搜索结果失败，只记该项失败，不借凭据回退重复生成。

### 4.2 选择、合并和整批预检

沿用 `tests/orchestrators/test_search_plan.py` 和 `tests/unit/test_search_request_selectors.py`。把旧的请求级模型和接口筛选成功用例改为实例选择，旧写法保留为拒绝用例。

| 输入与操作 | 预期 |
|---|---|
| 同时缺少关键词和问题，或显式传空白值、空列表、null | 两者都缺少返回 `empty_query`，已提供但非法的字段返回 `bad_request`。没有调用或结果文件。 |
| 空 providers、空条目数组、未知字段、禁用或非搜索目标、跨提供商引用 | 整批拒绝。合法的 `[{}]` 展开该提供商所有启用的搜索实例。 |
| 显式 instance 与 `include_others=true`，所选目标恰好缺输入 | 不补入同一提供商的其他实例。仍可执行未列名提供商的适用实例。全部合法但都跳过时返回 `no_search_providers`。 |
| 倒置 JSON 提供商键，先声明 academic 再声明 web，交错排列显式实例 | 按配置中提供商顺序、请求条目顺序展开。只有未指定实例的单条展开先 web 后 academic，同功能内保留 TOML 端点和数组顺序。 |
| 同一个实例重复两次，分别覆盖不同参数，再让后一次先完成 | 两次调用各有条目序号、参数和结果。对象递归合并，数组与标量整项替换。结果按计划归并。 |
| 旧 interface、model、请求级 endpoint、`extra_body.model`，或最后一项覆盖认证、查询或目标地址 | 在适用的契约边界拒绝。直接发送给 daemon 也拒绝。没有 HTTP、LLM、进程、OA 或发布动作。 |
| 仅关键词，alphaXiv 未指定实例并统一覆盖 difficulty | lookup_paper 不接受该字段，整批拒绝。改成两条，只有 discover_papers 覆盖合法 difficulty 时，该项跳过，lookup_paper 执行一次。仅选 discover_papers 则全部跳过。 |

另测最后一个无效选项属于输入不足的实例，确保它仍能阻止已有合法目标派发。对可读原始 JSON 的边界加入重复键、非有限数、无效 Unicode、包装层类型及深度限制。对所有生效传输检查合并后的字段组合。

### 4.3 批次、论文与发布

1. 用屏障反转完成顺序，比较整份混合结果、URL 候选和诊断。成功空批次加失败批次仍发布零字节文件。全部执行失败返回 `all_providers_failed` 且没有文件。未预期的内部异常应取消并等待其余任务。
2. 让同一提供商的两个实例与另一个来源返回相同 DOI 及不同字段。按提供商首次出现顺序合并，不放大同一来源。保留网页 URL 规范化、去重、论文落地页抑制、论文后置和正文候选。公开行不增加实例字段。
3. 对同一合格 DOI 并发调用一次解析。成功与正常无匹配分别命中缓存，超时或异常保留论文且下次能重试。取消一个等待者不破坏另一个请求。没有解析实例时零次查询。
4. 注入序列化、创建、写入、关闭和发布失败。无成功路径，仅清理本次创建且身份匹配的不完整文件。MCP 读取越界路径、替换过的文件或无效 UTF-8 时返回工具错误，搜索调用计数保持不变。

## 5. Fetch、后处理和缓存

### 5.1 顺序与覆盖

- 对第 1 节的配置，省略 order 得到 tavily 的 basic、advanced，再到 jina 的 reader。先精确指定 advanced 再指定 jina 时，未列出的 basic 最后追加。仅写 tavily 时按声明顺序展开。重复组、组与精确引用展开后重叠、未知或不支持 Fetch 的提供商均拒绝。支持取文但全禁用的提供商组可占位，精确引用其禁用项失败。
- 同一 URL 上验证就绪优先、全部冷却才等待、每个候选独立超时、首次接受即停止。普通网页跳过 alphaXiv，不占用额度。符合规则的论文 URL 使用 get_paper_content，保持 `fullText=true`。直接 Fetch 无需 Search。需要正文又没有适用候选时才返回 `no_url_fetch_providers`。
- 同时指定实例默认值、`options.tavily.extra_body` 和 `options.tavily.instances.advanced.extra_body`，检查三层优先级。只覆盖队尾实例时，队首成功应令队尾零调用。加入一层非法字段后，即使后层覆盖同名字段，仍在查询缓存和加入在途请求前失败。
- 先验证非法 URL，再对未见 URL、READY 和已有在途工作的 URL 传非法选项。覆盖旧扁平格式、未知或非取文实例、空对象指向不存在的目标、Agent 参数、超过深度和传输不兼容。断言错误码、零新增存储访问和零新增调用。
- 两个合法请求具有相同的规范化 URL 与 focus，但选项不同。用屏障确保第一个已开始执行，第二个复用其结果。不同 focus 串行处理同一 URL，不同 URL 可并行。取消等待者不取消共享任务，取消执行者后可从已提交状态恢复。

### 5.2 候选耗尽和可恢复状态

以 `tests/scheduler/test_fetch_outcomes.py`、`tests/orchestrators/test_url_fetch_flow.py` 和 `tests/acceptance/test_apify.py` 为依据。每例同时检查本次返回、调用序列、URL 快照和下一独立请求的起点。表中阶段故障均指已用尽允许的后备。

| 场景 | 本次结果与状态 | 下次请求 |
|---|---|---|
| 所有候选超时、协议错误或返回格式错误 | `all_providers_failed`，NEED_FETCH | 重新取文 |
| 先明确拒绝再超时，或顺序相反，候选耗尽 | 正常返回不可用提示，UNAVAILABLE | 无需重新取文 |
| A 拒绝，B 提交新正文，Judge 最终抛出带 `protocol_error` 的 ExecutionFailure，C 尚未尝试 | 保留原错误码、原因和安全诊断，C 零调用，NEED_FETCH | 重新取文 |
| 新正文的 Judge 抛出普通非取消异常 | `llm_stage_failed`，无私有异常信息，NEED_FETCH | 重新取文 |
| 搜索缓存的正文触发相同的 Judge 协议故障 | `llm_stage_failed`，保留原候选，NEED_JUDGE | 只重试判断，正常拒绝后才改取新正文 |
| 已接受正文，清洗失败 | `llm_stage_failed`，NEED_CLEAN | 从清洗开始 |
| 安全检查执行失败或明确否决 | 失败为 `llm_stage_failed` 且停在 NEED_SAFETY，否决为 UNAVAILABLE，两者均不泄露正文 | 前者只重试检查，后者直接返回不可用提示 |
| 聚焦摘要失败 | `llm_stage_failed`，保持 READY，不返回全文充当摘要 | 可重试摘要，普通读取仍可返回全文 |

对生成式取文单独比较独立的 `## Unavailable`、带额外解释的同名标题、空 `## Content` 和有效正文。第一种是明确拒绝，中间两种为执行失败，只有符合要求的正文才进入后续判断。补测基础检查或 Judge 明确拒绝后，下一候选成功并提交完整正文。

### 5.3 后处理池

对 judge、safety、content_clean、focus_summary 逐一检查通用池、阶段池、两池同时存在和没有可用引用。池内重复、缺失字段、普通搜索实例、禁用实例和错误策略均在配置阶段拒绝。每阶段至少有一个合法候选。

令阶段池为 A，通用池为 A、B。A 和 B 是相同提供商、相同模型、不同参数的两个 processing 实例。对 `round_robin` 和 `fill_first` 分别验证以下行为。

1. A 失败，B 成功时按 A、B 尝试，A 不会因跨池重复再执行。凭据回退在单个实例内完成。首个有效的否定判定直接生效。
2. A 冷却而 B 就绪时可以先选 B。下一次选择重新检查阶段优先级。仅获得预约的池推进游标，阶段之间按现有规则共享通用池。
3. 阶段输出无效时允许换实例，本地请求准备失败时立即终止。实际执行失败后只剩其他候选等待超时，保留最近一次实际失败。Judge 换处理实例时沿用同一份正文，不重新取文。

## 6. 共享额度、取消与资源清理

使用手动时钟、受控响应头和可阻塞的发送器。沿用 `tests/runtime/test_quota_manager.py`、`tests/runtime/test_unified_provider_pools.py` 与 `tests/scheduler/test_llm_cancellation.py` 的并发断言。

| 安排 | 可观察的结果 |
|---|---|
| 同一提供商的多实例以及另一提供商配置同值 Key，另设一把独立 Key | 同值共享额度和冷却，独立 Key 仍可发送。客户端、凭据游标和重试策略保持各自作用域。相同身份限额冲突时启动失败。按服务分别保留匿名额度规则。 |
| 将共享并发上限设为 1，阻塞首个发送，再尝试第二个实例 | 就绪探测不计发送。释放前无并发越限，唤醒后重新核算剩余预算。取文与 Judge 使用同一额度时，Judge 在正文租约释放后取得名额，无互等。 |
| 首次 429 带合法 Retry-After，后续发来较短、较长、损坏或过期的值 | 从收到响应头起共享冷却，只延长截止时间。非 429 不改冷却。分别验证等待耗尽与允许重试。每次实际发送计一次，已发送后取消不退还。 |
| 同一实例重试、切换凭据，再切换候选 | 三层次数分开断言。普通 400 不无条件重试，408、429、5xx 按原策略处理。只有候选规则允许时才换实例。 |
| 两个 Agent 实例同时启动，首个超时或被取消 | 共用提供商启动窗口和进程容量。回收子进程和进程组，释放后下一个请求可启动。 |
| 在等待、取得预约后、发送中、读流、判断、写入和关闭时逐点取消 | 取消继续传播。任务、定时器、观察者、租约、流和 URL 锁均回收，不重复释放。状态停在最后一次提交，下一独立请求可执行。 |
| 运行时装配中途失败、重复关闭或关闭期间收到请求 | 每个已创建的共享客户端只关闭一次，不接管外部套接字。拒绝新任务并回收已有工作，保留 `daemon_shutting_down` 语义。 |

## 7. 入口、守护进程与隐私

### 7.1 从发现到调用

只给使用者 CLI 帮助或 MCP 的静态工具描述。使用者应能通过 status 找到两个 Tavily 搜索实例，判断哪个名称可以传给 search，只调用 deep，给一个取文实例单独设置参数，并解释省略 instance、重复条目以及缓存复用对调用次数的影响。用 `tests/acceptance/test_unified_search.py`、`tests/mcp/test_shared_daemon.py` 和 `tests/mcp/wheel_smoke.py` 回放公开示例，替换旧帮助中要求按 interface 或 model 选择的断言。

- CLI 用 `--providers` 和 `--options` 传递与 MCP 相同的对象。错误命令行用法退出 2，已解析后的请求或业务失败退出 1。MCP 未知工具和结构错误为 `INVALID_PARAMS`，业务错误为 `isError=true`。对 daemon 直发旧字段同样拒绝。保留 1 MiB 请求、8 MiB 响应限制，测试边界两侧及超长请求帧后的下一条合法请求。
- 测试 stdio 和 Streamable HTTP。在同一 MCP 会话中变更磁盘配置，重启测试 daemon 前后分别查询。只有重启后清单改变，工具模式不依赖实例名。Status 不做健康检查、不发现模型、不读取配置、不触发计费。
- doctor 对无效配置仍检查本地目录，不触发网络。有效配置下为 open_websearch 的每个凭据成员模拟一次健康检查，同一成员的多个实例不放大次数。检查遇到超时或非健康响应时输出安全诊断，且不影响已运行服务。

### 7.2 Status 与脱敏

| 状态 | CLI | MCP |
|---|---|---|
| 套接字不存在 | 未运行，退出 1 | 成功，running 为 false，providers 为空 |
| 套接字不可检查、连接被拒绝或超时 | 无法确定，退出 1 | 工具错误 |
| 已连接，公开清单有效或确实为空 | 运行中，退出 0 | 成功，running 为 true，返回对应清单 |
| 已连接，响应超时、旧格式、含内部项或其他非法字段 | 运行中但清单不可用，退出 0 | 工具错误，不展示局部清单 |

构造重复键、空实例映射、错误类型、缺少 Native 端点或 LLM 模型、额外字段和不可信显示字符。合法的 Agent 默认模型省略 model。验证所有公开名称和模型名按输出格式转义，隐藏 processing、resolve 和仅有内部实例的提供商。

将不同的测试标记置于凭据、私有默认值、请求覆盖、内部依赖、带认证地址、上游响应、Agent 标准错误和异常上下文。在预检、跳过、执行失败、取消与解析失败时分别捕获 CLI、MCP、daemon 响应与 DEBUG 日志。按 `tests/observability/test_provider_option_privacy.py` 的保护规则检查所有不应出现的标记，特别覆盖 include_others、未知实例和解析前失败。合法诊断应可通过请求 ID、提供商、实例、端点或阶段和条目序号区分重复调用。

## 8. 包结构、交付与验收

- 保留 `src/agent_search_gateway/`。核对每家 Native 的独立包与端点模块，同一端点的不同接口共用该端点模块。检查旧模块与同名新包冲突、失效导入及反向依赖。contracts 不导入配置实现或适配器，提供商不导入入口或具体调度器。导入配置模块不创建客户端。
- 对照 `tests/docs/test_documented_config.py`、`tests/docs/test_installation_template.py` 和 `tests/unit/test_package_metadata.py` 检查模板、README、公开契约、费用说明、迁移指引、安装脚本和包版本导出。用模拟凭据对可执行样例做解析和请求回放。旧语法只出现在迁移说明、历史文档和拒绝用例中。
- 从干净的构建目录生成 wheel 和 sdist，检查新包和端点模块均被收录。按 CI 使用两个隔离的安装目录分别运行 `tests/mcp/wheel_smoke.py` 的 base 和 mcp 模式。在源码目录外验证 `asg` 与 `agent-search-gateway` 的帮助、版本和执行结果。基础安装不引入 MCP SDK，`agent-search-gateway-mcp --help` 可用，实际启动提示安装方式。含 MCP 依赖的安装应能完成工具调用与退出。
- 迁移 `tests/support/live_config.py` 时从仓库示例精确启用被测实例及其必需依赖。只有显式选择真实服务验证时才设置 `WEB_SEARCH_RUN_INTEGRATION=1`，预先限定调用范围。安装集成检查独立使用 `ASG_RUN_INSTALLATION_SMOKE=1`。跳过、缺少凭据或上游不可用均不能记为真实验证通过。

实施后按 `CONTRIBUTING.md` 和 `.github/workflows/ci.yml` 执行以下检查。先跑受影响的配置、计划、提供商和调度测试，再跑完整套件。

```bash
uv run --locked --extra mcp ruff format --check src tests scripts
uv run --locked --extra mcp ruff check .
uv run --locked --extra mcp mypy src tests scripts
WEB_SEARCH_RUN_INTEGRATION=0 ASG_RUN_INSTALLATION_SMOKE=0 uv run --locked --extra mcp pytest -q
uv run --locked --group docs --extra mcp python scripts/build_docs.py
uv build
```

验收记录分别列出用例结果、未运行项、外部依赖与失败原因。CI 保留 Linux 上 Python 3.11 至 3.14、macOS 上 Python 3.12 的测试矩阵，以及依赖审计、文档产物检查、安装冒烟和敏感信息扫描。第 1 节的实际调用记录和第 4 节完整输入矩阵应能独立复核。
