# 统一提供商配置与按 API Key 共享限速的测试设计

2026-12-21 · 待评审 · [架构设计](../architectures/20261221-unified-provider-quotas.md) · [错误处理](../error-handlings/20261221-unified-provider-quotas.md)

## 1. 验收依据

最重要的验收证据是模拟上游实际收到的请求序列。让两个不同名称的提供商从不同环境变量读取同一把 Key，交替执行搜索、抓取和后处理。证明它们共同消耗窗口和并发名额，遵守同一个冷却截止时间。随后只改其中一个环境变量的值，重建运行时，证明两路调用可以独立发送。

本节之后的场景是实施时需要满足的目标。第 8 节单独记录改造前已运行的测试。基线通过只能说明旧行为可复现。

| 验证层次 | 主要位置 | 需要观察的结果 |
|---|---|---|
| 配置与公开请求 | `tests/unit/`、`tests/doctor/`、`tests/cli/`、`tests/mcp/` | 解析结果、错误码、错误路径、调用计划，以及非法输入下的零发送 |
| 限速和生命周期 | `tests/runtime/`、`tests/providers/`、`tests/scheduler/` | 单调时间上的发送序列、成员选择、并发峰值、重试次数、等待与释放 |
| 结果和恢复 | `tests/orchestrators/`、`tests/academic/` | 每次调用的结果、聚合顺序、URL 状态转移和下一次请求从哪一步恢复 |
| 完整工作流 | `tests/acceptance/`、`tests/mcp/test_shared_daemon.py` | 经真实配置解析与 Runtime 装配的 CLI、MCP 和守护进程共享行为 |
| 隐私与迁移 | `tests/observability/`、`tests/docs/` | 输出脱敏、新配置可加载、示例与参数契约一致、旧写法有明确错误 |

复用 `tests/support/controlled.py` 中的 `ManualClock`、`ControlledProvider`，配合事件屏障控制并发顺序。HTTP 使用记录请求的模拟传输，Antigravity 使用现有假进程。使用独立临时目录、假凭证与可计数的后处理响应。控制 HTTP 日期时另行注入墙上时钟。用于防止测试挂起的超时只作保护，精确的窗口断言依赖手动时钟。

同一场景记录逻辑操作数、实际 HTTP 发送数、进程启动数和各自时间。记录只带固定测试标签、接口、阶段、成员下标和尝试序号。至少一组端到端场景从两份环境变量和真实配置开始，禁止由测试直接把同一个限速器塞进两个成员来证明自动共享。

## 2. 统一配置与装配

### 2.1 配置与迁移矩阵

| 场景 | 预期 |
|---|---|
| 内置 Valyu 同时启用 Web、Academic、Fetch | 同一份凭证顺序和游标。三个接口分别取得自己的默认参数，关闭其中一个不影响其余接口 |
| 自定义 LLM、内置 Antigravity | 仅接受自定义 `type = "llm"` 及四种受支持的协议组合。拒绝占用内置名称、带冒号的名称和不支持的自定义类型。Antigravity 通过固定名称调用，拒绝 HTTP 凭证 |
| 缺少接口表、未设置 `enabled`、显式关闭 | 该接口不参与调度。完全停用且未被引用的提供商不读取 Key。禁止为未实现的接口启用调用 |
| LLM 只被 `fetch_llm` 公共池或某个阶段引用 | 加载它的凭证，后处理可选中它。它不出现在搜索计划或正文候选中。启用 `.fetch` 也不会自动填补后处理池 |
| 必填项与传输差异 | 缺少 Linkup 的 `depth`、alphaXiv 的 `difficulty`、Unpaywall 的联系邮箱或已启用接口需要的端点时定位到字段。覆盖 Tinyfish 分离地址和 You.com 匿名、带 Key 两种传输 |
| `fetch.order` | 先尝试列出的可用候选，其余按声明顺序追加。列出已关闭的 Fetch 不会启用它。重复项、未知名称和无 Fetch 能力的名称拒绝加载 |
| 五种旧根表各自出现、与新表混用、TOML 重复键 | 启动和 doctor 一致失败，给出可安全展示的诊断。原文件字节不变，之前运行的实例不受影响 |
| 默认配置与迁移示例 | 使用临时环境解析 `config.example.toml`、`config.youcom-free.fragment.toml` 及架构 6.1 示例。检查接口目录、顺序、阶段引用和凭证，不只检查 TOML 语法 |

表驱动覆盖 `openai / chat_completions`、`openai / responses`、`anthropic / messages` 和 `gemini / interactions`。各协议至少有一个成功样例和一个针对受保护字段或必需字段的失败样例。确保只修改当前接口默认参数时，其他接口及后处理模型的请求体保持不变。

### 2.2 限速身份与策略

| 配置变化 | 期望的运行结果 |
|---|---|
| 内置 `deepseek` 和自定义 `deepseek_llm` 使用不同变量名、不同端点，实际值完全相同 | 共享发送窗口、间隔、并发和冷却。各自的传输、鉴权、代理、游标和重试次数保持独立 |
| 同一提供商两条成员使用相同实际值 | 按成员下标执行回退。切换下标无法绕过已耗尽的窗口与冷却 |
| 只改一个 Key 的大小写、换成另一个值，或相同端点使用不同 Key | 通过现有凭证校验后按实际值精确区分。一个成员满额或冷却时，另一个可以发送 |
| 公共服务的两个匿名成员、同一服务另有带 Key 成员 | 匿名成员按提供商共享。带 Key 的成员独立，其他公共服务也独立。改变联系邮箱不会拆分匿名范围 |
| `open_websearch` 的基址只在主机大小写、默认端口或末尾斜线上不同 | 识别为同一实例。有效路径前缀不同的两个实例独立。全程无 DNS、IP 或代理出口探测 |
| Antigravity 三个接口同时运行 | 同一个进程并发上限和启动窗口。HTTP 429 不阻塞进程，进程失败不修改 HTTP 冷却 |
| 同值的静态限制仅窗口顺序变化，或窗口分别省略和显式为空 | 策略等价，允许启动。对 `rate_limits`、`min_interval_seconds`、`max_concurrency` 分别制造数值冲突和单边缺失，均拒绝启动 |
| 冲突只出现在匿名成员、自托管同实例或仅后处理引用的成员中 | 与普通 HTTP 同值冲突处理一致。检查两条配置路径及具体冲突维度，不泄露凭证或服务地址 |

在 `Runtime.build` 中模拟构造到一半失败以及 socket 绑定失败。核对已登记的客户端各关闭一次，失败后可以重新装配。另建同配置的第二个 Runtime，窗口、冷却和游标均从初始状态开始，原 Runtime 的状态不变。

## 3. 共享限速、等待和并发

### 3.1 可复现的发送序列

以下时间均为测试时钟的秒数。每个用例重新装配状态，等待预算大于预期等待时间。A、B 的 Key 相同，C 的 Key 不同。用事件控制先后顺序，省略无关的静态限制。

| 条件 | 输入与控制点 | 必须观察到的行为 |
|---|---|---|
| 10 秒内最多 2 次 | A 在 0 秒发送并失败，在 1 秒重试。B 与 C 在 2 秒申请发送 | C 在 2 秒发送。B 在 10 秒前无发送，10 秒恰好可以发送。A 的一次逻辑操作消耗两次窗口额度 |
| 同时配置 2 次 / 5 秒和 3 次 / 10 秒，最小间隔 1 秒 | A、B 交替提交四个已准备的请求，按每个可发送时刻推进时钟 | 前四次发送时间依次为 0、1、5、10。提前唤醒或反复预览均不能改变序列 |
| 并发上限 1 | 令 A 持有租约并暂停在内部重试。B 申请，C 也申请 | A 未退出前 B 无法进入成员操作，C 可进入。A 成功、失败或取消后 B 均能继续，峰值不超过 1 |
| 一个逻辑操作含两个并行 HTTP 分支 | 逻辑并发为 1，窗口为每秒 1 次 | 同一租约内两个分支各申请发送许可，最早分别在 0、1 秒发送。下一逻辑操作等到分支收束 |
| 两个任务预览时都就绪，窗口仅剩一次 | 同步唤醒两个任务，使它们竞争 `permit` | 当前窗口恰好发送一次。另一任务重新检查并等待，不依赖哪个任务获胜 |
| 选择预算为 5 秒 | 先等待容量 3 秒，预约成功后让另一操作占用窗口，首次许可还需等 4 秒 | 总等待到 5 秒时超时，原因 `rate_limit_wait_timeout`。没有额外发送。另测首次成功后，重试拥有既有的独立等待边界 |

保留现有窗口边界、浮点时间、慢日志处理、过早唤醒和过晚唤醒测试。用受控的后续请求验证时间窗口确实释放，避免只检查内部计数。逻辑并发峰值与并行物理发送数分别断言。

### 3.2 429 与重试

1. 不配置任何静态限速，令 A 的最后一次尝试在 100 秒收到 `429` 和 `Retry-After: 20`。从收到响应头开始暂停正文读取。B 在 101 秒不能发送，C 可以。分别覆盖正常和有界读取、正文失败、检查器拒绝重试、收到头后取消。B 的最早发送时刻均为 120 秒。
2. 先放行同 Key 的三个在途请求，再按 100、105、110 秒返回等待 20、3、25 秒的 429。新请求最早在 135 秒发送。已经退避到 120 秒的原请求只需再等 15 秒。断言延迟取最晚截止时间，不能把三次等待相加或缩短已有冷却。
3. 对合法秒数、HTTP 日期、零、过去日期、缺失、非法和溢出值分别给出固定输入。改变墙上时钟后，已转换的单调截止时间保持不变。其他带 `Retry-After` 的状态只影响原请求，传输异常不新增冷却。
4. 对同一提供商配置另一把可用 Key。原请求的可重试 HTTP 尝试仍使用原成员，新请求可以选中另一成员。局部等待预算先耗尽时，随后发起的同 Key 请求仍受原截止时间约束。
5. 使用可计数的响应流检查关闭和读取次数。普通读取也要在收到头时公布冷却，保留原有响应大小上限、解码复用、诊断和重试分类。一次物理发送只能记账一次。

### 3.3 轮换、取消与清理

- 固定同一提供商两把不同 Key，顺序执行 Web、Academic、Fetch。`round_robin` 在成员都可用时依次选择 0、1、0。`fill_first` 优先 0，0 受限时选择 1。让同 Key 的其他提供商穿插执行，验证游标仍独立。
- 在预约交接、等待容量、发送前等待、已发请求、退避、分支汇合、模型回退和关闭服务时分别取消。每次检查没有新增调用、没有遗留等待任务，租约全部释放。用下一次操作确认发送前取消没有扣次数，已发送的不会退还。
- 验证跨池误用预约、重复消费和重复释放。即使两个池指向同一份限速状态，预约也只能由原池消费一次，清理可重复执行。模拟成员实际失败后其他成员又等待超时，保留原执行失败与等待诊断。

## 4. 搜索接口选择与结果

### 4.1 选择矩阵

以架构 6.1 为固定配置。内置 DeepSeek 仅支持 Web 搜索，自定义 DeepSeek LLM、Valyu 和 Antigravity 都启用 Web 与 Academic。提供关键词和问题，确保所有接口都能绑定。以下次数为逻辑调用数，不含 HTTP 重试或内部分支。

| `providers` | `include_others` | 预期调用 |
|---|---|---|
| 省略 | 省略 | 全部 7 次 |
| `{"valyu":[{}]}` | 省略 | Valyu Web 和 Academic 各一次 |
| `{"valyu":[{"interface":"web"}]}` | `false` | 仅 Valyu Web |
| `{"valyu":[{"interface":"web"}]}` | `true` | 共 6 次，Valyu Academic 为零 |
| `{"valyu":[{},{"interface":"web"}]}` | `false` | Web 两次、Academic 一次，条目序号分别保留 |
| `{"valyu":[{"interface":"academic"}],"deepseek_llm":[{}]}` | `true` | 与架构示例一致，共 6 次。Valyu Web 为零 |
| `{"deepseek_llm":[{}]}`，只提供关键词 | `false` | 两个接口都跳过，返回 `no_search_providers` |
| `{"deepseek_llm":[{"interface":"web"}]}`，只提供关键词 | `true` | 已点名的 LLM 不产生任何调用，也不补回 Academic。仅其他提供商按输入条件参加 |

在请求解析、计划和 CLI / MCP 端到端三个层次校验同一组参数。对只给问题的 arXiv、同时提供两类输入的原生适配器，以及 `interface` 省略且只有一个接口启用的情况单独断言。数组顺序、TOML 提供商顺序和单条目的 Web、Academic 顺序独立于 JSON 键顺序与任务完成顺序。

- 用旧式 `web:valyu`、`academic:valyu`、`llm:old`、`agent:old`，以及未知、关闭、仅 Fetch 的名称、`interface = "fetch"` 或 `"resolve"`、空对象映射、空数组、错误类型和显式空值做负例。单一默认条目 `[{}]` 是合法对照。
- 令最后一个条目非法，或让未限定接口的覆盖字段只对其中一个目标合法。预检返回 `bad_request`，全部上游计数、游标和结果文件保持不变。两类输入均省略时单独验证 `empty_query`。
- 用不同模型和嵌套参数重复调用同一接口。检查原生适配器、LLM 与 Antigravity 的覆盖边界，保留对象递归合并、数组整体替换、合法的 `false`、`0` 和嵌套 JSON `null`。受保护字段不可覆盖。下一调用和后处理阶段不继承前一次请求的改动。

### 4.2 生成式搜索和论文聚合

- 对两个文本后端分别验证 Web 使用 `## Result`，Academic 使用 `## Paper`。从 `6fae8bd` 恢复论文解析样例及其预期，覆盖完整 16 行块、多个块、可缺省值、错误字段顺序、日期、DOI、arXiv、URL 与开放获取字段。非法响应按旧解析器的拒绝或过滤边界验证。不得把失败的论文解析再当 Web 解析。
- 相同问题同时启用两接口时，分别检查提示词、模型和运行次数。一个接口超时、解析失败或 CLI 进程失败，另一接口成功时仍发布结果。合法空批次加失败批次产生零字节文件。只有失败批次时返回 `all_providers_failed`，不创建文件。
- 令生成论文、原生论文和 Web 结果命中同一落地页，故意倒置完成顺序。验证原生来源优先、强标识符冲突不误合、同 DOI 的并发 OA 查询合并、网页去重后正文仍能复用。Unpaywall 失败保留论文，下次仍能重试查询。仅普通无匹配和成功解析可缓存。
- 保留 alphaXiv 查找与发现分支、Epochal 原生接口和其他提供商已有的分支部分成功规则。移除旧选择语法的正例时保留各适配器输入、结果顺序和费用相关请求次数的断言。dblp 仅覆盖配置迁移，不对新地址可用性作结论。

## 5. Fetch 正文、后处理与恢复

### 5.1 共同的正文模板

对 LLM 和 Antigravity 运行相同的回答样例。检查上游只收到目标 URL 和正文任务，`focus` 只进入摘要阶段。拒绝未授权的模型、命令、认证或传输覆盖。对缓存命中也先校验 `options`。

| 输入或事件 | 后续提供商和阶段 | 可观察结果 |
|---|---|---|
| `## Content` 后有足够长度的 Markdown，包含二级标题、列表、代码和链接 | 基础检查、Judge、Safety 各执行一次，`content_clean` 为零，带 focus 才执行摘要 | `raw_content` 与 `content` 都保留去掉首行后的正文，内部标题不截断。Judge 和 Safety 通过后为 `READY` |
| 仅有 `## Unavailable`，可带末尾换行 | 此候选不执行 Judge，尝试下一提供商 | 后续成功可覆盖本次否决。单个候选的拒绝不会立即写不可用缓存 |
| 空文本、空正文、首行错误、不可用标记后附解释 | 记执行失败，转向下一提供商 | 不将模板错误解释为网页不可用，不把错误文本传给 Judge |
| 首个候选明确不可用，第二个超时，无其他候选 | 正常耗尽且有语义拒绝 | 返回 `UNAVAILABLE_MESSAGE`，写入 `UNAVAILABLE` |
| 首个候选格式错误，第二个超时，无其他候选 | 只有执行失败 | 返回 `all_providers_failed`，保留 `NEED_FETCH`。下次重新选择 |
| 首个候选被否决，第二个正文的 Judge 依赖失败 | 立即终止，不调用后续正文提供商 | 保留底层安全错误码与 `NEED_FETCH`，先前的语义拒绝不得掩盖依赖故障 |
| 没有适用 URL 的提供商 | 没有正文发送或后处理 | 未命中缓存时返回 `no_url_fetch_providers`。已有可用缓存时仍可返回正文 |

使用同一 URL 的全新状态逐例运行。另覆盖 `fetch.order` 中首选项正忙、后续项就绪、全部等待后某项先超时的场景。alphaXiv 仅对支持的论文 URL 参与候选选择，保持 `fullText = true`。Fetch 的选项映射只修改实际尝试的候选参数，不改变选择顺序或缓存身份。

### 5.2 后处理与同 Key 并发

使用 `max_concurrency = 1`，将生成正文和 `fetch_llm` 各阶段配置在同一把 Key 上。用记录传输验证一次带 focus 的成功路径。

1. 新 URL 接收生成正文。断言抓取使用调度器交付的预约，未在池内第二次申请名额。正文完成后立即释放。
2. Judge、Safety、Focus Summary 依次取得同一份容量，均可在受控时钟下完成。无分支、无重试、每步一次 HTTP 时，共四次物理发送，峰值一个逻辑操作。所有发送仍受同一窗口约束。
3. 再次无 focus 请求同一 URL，返回已通过 Safety 的正文。抓取、Judge、清理和 Safety 的调用数均不增长。
4. 独立用例中让 Judge 第一候选执行或输出校验失败，观察后续合格模型接手且不重新抓取。阶段池优先，公共池保留回退能力，同一 `(provider, model)` 不重复。若返回有效 `ok = false`，不通过切换模型改变决定。

### 5.3 缓存恢复矩阵

每行先注入指定失败，断言状态和保留字段，再用相同 URL 发起独立请求。通过各阶段的累计次数检查恢复位置。

| 首次中断点 | 首次留下的状态 | 后续请求 |
|---|---|---|
| 缓存候选的 Judge 执行失败 | `NEED_JUDGE`，保留候选 | 只从 Judge 重试。另测明确否决会清空候选并转入抓取 |
| 新抓正文的 Judge 执行失败 | `NEED_FETCH`，不保存未获准的新正文 | 允许再次抓取，保留原依赖错误映射 |
| 原生候选只有原始正文且清理失败 | `NEED_CLEAN`，原始正文仍在 | 继续清理，不重复抓取和 Judge |
| Safety 执行失败 | `NEED_SAFETY`，保留正文 | 重试安全检查，不提前返回正文。明确否决则转入 `UNAVAILABLE` |
| Focus Summary 失败 | `READY` | 相同 focus 可重试摘要，无 focus 可直接取正文 |
| 所有候选耗尽且有语义拒绝，或 Safety 明确否决 | `UNAVAILABLE` | 返回既有不可用提示，不再次调用上游 |

缓存候选 Judge、清理、Safety 和摘要阶段的执行失败按既有边界检查 `llm_stage_failed`。新抓正文的 Judge 依赖故障分别注入 `protocol_error` 与 `all_providers_failed`，防止被统一改写。相同 URL 与 focus 的并发调用合并，取消等待者不影响其余调用。不同 focus 仍按 URL 串行更新正文，测试不得靠改变选项来清除缓存。

## 6. 跨入口验收、诊断与资源回收

### 6.1 同一守护进程

在临时主目录启动一个测试守护进程，复用 `tests/mcp/test_shared_daemon.py` 的 CLI、stdio 和 HTTP 前端。通过临时配置把内置服务和自定义 LLM 指向两条模拟传输，认证变量取同一值。使用不同 URL，避免缓存或相同请求合并影响限速判断。

| 步骤 | 观察点 |
|---|---|
| CLI 发出原生 Web 请求，事件屏障暂挂响应 | 该操作持有最后一个并发名额。MCP stdio 发出同 Key 的 Academic 请求后，模拟上游仍只收到一次发送 |
| MCP HTTP 发出另一把 Key 的请求 | 能在 CLI 释放前完成，排除整个服务被串行化的可能 |
| CLI 请求以带有效等待时间的 429 结束，设置仅一次尝试 | CLI 释放并发名额，MCP stdio 仍需等到冷却结束。让 MCP HTTP 也尝试同 Key 的新 URL，两个等待者须遵守同一截止时间和并发上限 |
| 推进到截止时间并逐一完成等待者 | 验证各自的提供商、接口与请求参数，按各自的前端契约交付结果。并发唤醒的先后胜者不作假设 |
| 先正常结束，再对独立场景注入取消和关闭 | 停止接单后新请求返回 `daemon_shutting_down`。回收在途工作、客户端、响应流、等待者、子进程和本次拥有的 socket。再次启动不继承上一实例的冷却 |

隔离验证 CLI Search 返回绝对路径，MCP Search 返回相同文件的完整 JSONL，合法空文件返回空文本。路径越界、文件被替换或不可读时返回安全错误，不重放搜索。Fetch 始终按文本处理。对结果文件写入失败和客户端断开，检查没有覆盖既有文件或额外发送。

### 6.2 错误与隐私

对正常输出、调试输出、doctor、MCP 错误、异常表示及结果文件使用互不相同的合成标记，分别代表密钥、认证头、私有参数、异常原文和错误响应。检查这些值不会经错误或诊断泄露，临时索引与密钥指纹不会被公开。对同 Key 的两条调用分别断言当前提供商、接口或阶段、凭证下标和等待归因，不能把第二条调用记到率先创建限速器的提供商名下。

校验 MCP 非法结构的 `INVALID_PARAMS` 和业务错误的 `isError = true`。另查非法 URL、请求过大、模型缺少必填项、Agent 环境变量传递范围和进程超时。用可计数的发送器确认本地拒绝发生在相应外部调用之前。

## 7. 旧测试如何迁移

优先复用现有测试和夹具。只替换与已确认契约冲突的断言，保留原有结果质量、资源清理、输入校验与异常恢复覆盖。

| 现有测试 | 实施时的变化 |
|---|---|
| `tests/runtime/test_rate_gate.py` | 原先断言空策略下 `make_rate_gate` 返回 `None`。改为验证无静态限制时立即发送，收到有效 429 时仍会等待。保留不同范围互相独立的用例 |
| `tests/runtime/test_runtime_assembly.py` | 将内置和自定义同名共存的旧场景拆为名称冲突、不同名称同 Key、不同名称不同 Key 三组。保留客户端关闭与代理隔离断言 |
| `tests/orchestrators/test_search_plan.py`、`tests/unit/test_search_request_selectors.py` | 将保留冒号和带前缀选择器的正例改为拒绝用例。旧重叠选择器检查改为单名数组的显式条目、重复条目和省略接口展开 |
| `tests/acceptance/test_credential_pool_fetch_state.py`、`tests/mcp/test_shared_daemon.py` | 原本意图测试不同成员相互独立的夹具必须提供不同的合成 Key。另加实际值相同但变量名不同的反例，覆盖跨入口调用 |
| `tests/docs/test_documented_config.py` 及安装模板测试 | 迁移公开配置、CLI 和 MCP 示例。历史版本设计中的旧语法保留为历史记录，负例和迁移说明中的旧名称仍可出现 |

## 8. 基线与实施后的验证

### 已完成的改造前基线

2026-12-21 在本任务工作树的 `485c866`（`v10.1.0`）上使用 CPython 3.12.3 和 uv 0.12.1。以下命令覆盖 30 个现有测试文件，pytest 报告 `3626 passed in 47.09s`。使用工作树本地虚拟环境和缓存的依赖，关闭真实集成调用。

```bash
WEB_SEARCH_RUN_INTEGRATION=0 UV_PROJECT_ENVIRONMENT=.venv uv run --offline --locked --group dev --extra mcp python -m pytest -q --tb=no --disable-warnings \
  tests/unit/test_config_web_providers.py \
  tests/unit/test_config_academic_providers.py \
  tests/unit/test_config_llm.py \
  tests/unit/test_config_agent.py \
  tests/unit/test_search_request_selectors.py \
  tests/unit/test_llm_search_parser.py \
  tests/runtime/test_credential_pool.py \
  tests/runtime/test_pooled_providers.py \
  tests/runtime/test_rate_gate.py \
  tests/runtime/test_runtime_assembly.py \
  tests/runtime/test_runtime_resources.py \
  tests/runtime/test_optional_credentials.py \
  tests/providers/test_http_executor.py \
  tests/providers/test_bounded_http_executor.py \
  tests/providers/test_search_input_matrix.py \
  tests/orchestrators/test_search_plan.py \
  tests/orchestrators/test_unified_search.py \
  tests/orchestrators/test_url_fetch_flow.py \
  tests/orchestrators/test_url_fetch_singleflight.py \
  tests/scheduler/test_fetch_capacity.py \
  tests/scheduler/test_fetch_outcomes.py \
  tests/scheduler/test_llm_wait.py \
  tests/scheduler/test_llm_cancellation.py \
  tests/acceptance/test_credential_pool_fetch_state.py \
  tests/acceptance/test_llm_provider_failover.py \
  tests/acceptance/test_unified_search.py \
  tests/mcp/test_shared_daemon.py \
  tests/doctor/test_credential_limits.py \
  tests/observability/test_provider_option_privacy.py \
  tests/docs/test_documented_config.py
```

### 实施阶段的验收

先证明新用例能捕捉旧实现的差异，再在实现后重复聚焦测试并补入新增文件。保留旧基线与新结果各自的提交、测试数量和失败原因。按当前项目的检查范围运行以下命令，记录实际通过、失败或跳过的项目。

```bash
uv sync --locked --all-groups --extra mcp
uv run --locked --extra mcp ruff format --check src tests scripts
uv run --locked --extra mcp ruff check .
uv run --locked --extra mcp mypy src tests scripts
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q
uv run --locked --group docs --extra mcp python scripts/build_docs.py
```

CI 保留 Linux Python 3.11 至 3.14、macOS Python 3.12 的测试矩阵，以及基础安装和 MCP 扩展的打包冒烟检查。检查示例中的配置迁移与费用提示，特别是省略 `interface` 可能增加调用次数的说明。

### 按需进行的真实调用

真实调用沿用 `WEB_SEARCH_RUN_INTEGRATION=1` 的显式开关。选定单一目标与接口，使用临时配置、隔离的运行目录、有限的尝试次数和超时。记录实际命中的接口、次数、结果类型以及后处理是否完成。无可用凭证或环境不支持的项目单列。不得用正常空结果、缓存命中或其他提供商的成功来证明目标接口被调用。

额度耗尽、并发竞争和 429 由模拟上游稳定复现，不主动冲击真实服务以制造限速。模型回答只检查模板、解析与下游步骤，不据此判定模型是否实际访问页面。dblp 新地址的可用性另见 [#156](https://github.com/Dingxingdi/agent-search-gateway/issues/156)。
