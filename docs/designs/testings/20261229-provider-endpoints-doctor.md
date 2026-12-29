# 提供商端点、Agent 凭据与启动预检的测试和验收

2026-12-29 · [架构与端点核对表](../architectures/20261229-provider-endpoints-doctor.md) · [错误处理](../error-handlings/20261229-provider-endpoints-doctor.md) · [Issue #189](https://github.com/Dingxingdi/agent-search-gateway/issues/189)

## 1. 验收范围与基线

从 `23cb5c0` 的配置、注册表和实际请求建立独立期望。先让迁移、校验和调度的新用例在旧实现上暴露差异，再验证实现。已有用例中只修改受影响的断言和配置。不得根据待测注册表自动生成期望，也不得用新模板与它自身比较来证明旧行为保留。

| 层次 | 主要证据 | 所证明的行为 |
|---|---|---|
| 配置与契约 | 手写端点矩阵、独立的模板期望、带索引的错误路径 | 名称、层级、开关、引用、选项和校验结果 |
| 真实适配器与模拟传输 | `httpx.MockTransport` 捕获发送前的请求，配合本地响应样本 | 实际方法、主机、路径、参数、工具名、结果类型和请求次数 |
| 进程、调度与生命周期 | 临时可执行程序、可控时钟、同步事件、启动和退出记录 | 选择顺序、限流、预留、切换、取消和清理 |
| 守护进程及两种前端 | 隔离配置目录、Unix 套接字、CLI 与 MCP 请求、结果和日志 | 用户选择器、状态、业务输出、缓存和脱敏 |
| 指定真实上游 | 单独启用的 Search / Fetch 用例及受限请求观察 | 当前账号、网络与目标服务下的实际成功情况 |

离线用例使用临时目录、合成密钥、模拟服务及假的 `agy`。不依赖用户家目录、已有守护进程、真实账号、系统预装的 Agent 或付费网络。用临时 `PATH` 和工作目录决定命令是否可执行。只处理测试创建的进程和文件。

**设计阶段基线**。在隔离环境、关闭真实上游的条件下，下面的定向命令在改动业务代码前通过 1,036 项。该数字仅记录旧实现，后续验收按用例是否覆盖目标行为判断。当前只核对了第 7 节的 6 个真实上游测试节点，未发送这些业务请求。

```bash
PYTHONDONTWRITEBYTECODE=1 WEB_SEARCH_RUN_INTEGRATION=0 \
  uv run --offline --isolated --locked --group dev --extra mcp --no-editable \
  python -m pytest -p no:cacheprovider -q -rs --tb=short --show-capture=no \
  tests/providers/test_registry.py tests/doctor tests/runtime/test_agent_runtime_assembly.py \
  tests/runtime/test_credential_pool.py tests/daemon/test_agent_shutdown.py tests/providers/agent \
  tests/acceptance/test_nimble_context_valyu.py tests/acceptance/test_zenrows_decodo.py \
  tests/unit/test_config_agent.py tests/acceptance/test_agent_search_workflows.py tests/status
```

这一命令适用于本地依赖已经缓存的环境。测试会调用当前 Python 解释器同目录下的 `asg` 入口，运行前须安装当前工作树提供的 CLI。直接借用缺少该入口的解释器会导致子进程用例报 `FileNotFoundError`。开发时也可使用第 8 节的 CI 同步方式。

## 2. 端点、接口和实际请求

### 2.1 全量矩阵

沿用 `tests/support/endpoint_cases.py` 的 `ENDPOINT_CASES` 和 `BINDING_KEYS`、`tests/support/provider_option_cases.py` 的 `CASES`、`tests/support/search_input_cases.py` 的输入与请求断言。在 `tests/providers/test_registry.py` 双向比较期望与注册表。分别报告缺项、多项、重复项、错误默认接口和请求差异。保留故意删掉、增加或错配一行就能使比对失败的反例。

| 对象 | 期望 |
|---|---|
| Native 提供商 | 40 家，含未放入主模板的 `scrapingdog`、`scrapegraphai` |
| 提供商内唯一端点键 | 65 个。仅 `zenrows.scrape` 改为 `zenrows.fetch`、`context_dev.web_search` 改为 `context_dev.search` |
| 接口绑定 | 68 项，其中 `web` 32、`academic` 9、`fetch` 26、`resolve` 1 |
| 一键多接口 | `zenrows.fetch` 与 `brightdata.request` 分别支持 Web、Fetch。`valyu.search` 支持 Web、Academic。保留各自默认接口 |
| 备用传输 | 另测 You.com 的两个 MCP 工具和 DeepSeek 的两个 Vercel 工具。这四个分支不增加端点数或实例数 |

每项从 TOML 经真实解析、资源绑定、选项预检到实际适配器，使用模拟传输截获最终请求。启用同提供商的兄弟接口，验证一次明确选择只触发目标操作。对于单次成功的固定样本，验证发出一次请求且构建阶段零请求。分别断言方法、基址、完整路径、查询项、认证位置、正文类型和合成结果。JSON 保留类型差异并检查重复键。含动态 ID 的协议只归一化动态字段，仍验证请求与响应 ID 的关联。

### 2.2 重点回归

| 目标 | 成功样本 | 拒绝和边界样本 |
|---|---|---|
| ZenRows | 两条 `endpoint = "fetch"` 均 `GET /v1/`。Web 传编码后的搜索 URL 与 `extract=auto`，Fetch 传目标 URL 与 `response_type=markdown`。分别检查搜索结果和正文 | 旧键即使禁用仍报错。保护目标参数，保留自定义基址查询项冲突、模式互斥、脱敏与计费选项的现有用例。默认不自动附加 `mode=auto` |
| Context.dev | `name = "web_search"` 搭配 `endpoint = "search"`。命中 `POST https://api.context.dev/v1/search`，保留 Bearer 和 `query`。`web_scrape` 仍命中 `/v1/web/scrape` | 旧端点和旧搜索参数分别、同时出现时都应报错。模拟 404、鉴权失败、超时、结构错误，确保任何重试和切换都不会访问旧路由 |
| Context.dev 参数 | 分别验证省略 `limit`、1、10、100，默认值与请求覆盖的优先级。省略时保留上游默认语义 | 0、101、负数、布尔值、浮点数、字符串、`numResults` 以及新旧混写。实例默认值错误拦截启动，请求覆盖错误在派发前拒绝 |
| Nimble | 用模板解析出的官方基址核对 `POST /v2/search` 与 `POST /v2/extract`，只改变主机。比较原有参数和结果投影 | 拒绝确切旧官方主机，覆盖大小写及显式端口。自定义网关路径或查询中含相似文字仍合法。新地址失败后不访问旧主机 |
| Exa | `POST /contents`、`x-api-key`、`urls` 数组和 ASG 的正文选项 `text = true`。`/search` 保留 `numResults` | 禁止把 `highlights` 当端点，防止 Context.dev 的迁移规则影响 Exa。请求不得覆盖受保护的 URL 输入 |
| Bright Data、Valyu | 捕获各自同路径上的两种接口，比较 zone、输入、筛选及结果类型 | 不支持的接口组合在配置阶段失败，不能串用另一个接口的参数或解析器 |
| MCP 与混合传输 | alphaXiv 核对三个 `tools/call` 工具名。You.com 使用 `you-search` 和 `you-extract`，DeepSeek 使用 `deepseek_search` 和 `deepseek_fetch` | 使用同一实例分别选择两种传输，验证对外键稳定，错误传输参数仍被拒绝。不得把上游工具更名传播到 ASG 的 CLI 或 MCP |
| LLM | 分别验证 OpenAI Chat Completions、Responses、Anthropic Messages 和 Gemini Interactions 的协议与路径 | 保留不支持协议组合的负例，验证示例基址只追加一次版本前缀 |

配套更新 `tests/acceptance/test_nimble_context_valyu.py`、`tests/integration/_live_nimble_context_valyu.py`、模板助手、参数案例及响应样本。特别拆开 Context.dev 的实例名与端点期望。仅检查返回的 HTTP 状态不足以验收，使用有效结果、空结果、业务错误和损坏响应检查解析与错误分类。

## 3. 配置迁移和模板

使用两个独立视角。文本检查验证注释、表头和示例顺序，`tomllib` 解析后再验证实际归属与生效结果。将旧模板的独立期望保留在测试数据中，避免 CI 依赖历史提交或完整 Git 克隆。

1. Native、LLM、Agent 连续排列，组内顺序不变。每家先公共设置，再凭据，再实例。可选 LLM 注释块归入 LLM 组。其后严格为 `input_limits`、`fetch`、`fetch_llm` 及其子表、`retry`。检查没有被移动到其他表下的字段、注释或 BEGIN/END 标记。
2. 解析主模板、逐一启用注释示例、合并 You.com 可选片段并运行现有安装与文档样例。对每种配置核对提供商集合、名称、用途、开关、凭据顺序、环境变量引用、代理、配额、模型、默认选项、Fetch 展开顺序和四阶段处理池。只允许架构稿列出的差异。手写合法的其他表顺序仍能解析。
3. 以 `tests/support/template_config.py` 和 `tests/docs` 的独立期望验证单组 Antigravity 使用 `agy`、300 秒、空 `pass_env`、并发 1，原 Web 实例保持启用。模型省略和显式指定分别验证。已有安装配置在升级或预检前后字节一致。
4. 对旧端点、旧主机、旧参数、旧 Agent 根字段分别制作纯旧、混写、禁用和手动修正用例。断言提示中的原始路径与修改目标。不同提供商的同名合法字段不受影响。修改后原选择器、Fetch 引用、处理池和公开实例身份仍可使用。
5. 在现行适配器、示例、安装与使用文档、正向样本及真实验收辅助代码中检查旧地址和旧键。按提供商与用途限定范围，允许历史记录、迁移识别和负向测试保留必要的旧字符串。

## 4. `doctor` 与 `start` 的一致性

由同一份临时 TOML、环境映射、工作目录和假依赖分别驱动 `doctor`、`doctor --verbose` 与真实启动入口。对共享规则比较首个失败原因、路径、替换提示及通过条件。成功路径等到套接字可用再主动停机，失败路径检查未发布运行时且已回收本次资源。预检路径不得借用运行中的实例清单。

| 场景 | 关键断言 |
|---|---|
| 文件不存在、不可读、重复键、语法损坏或无效编码 | 返回安全文件错误，继续三个目录检查。没有依赖配置的请求、解析器原文或堆栈泄露 |
| 全局配置拼写错误 | 根表、`retry`、`input_limits` 等逐层加入未知字段。特别将 `request_timeout_seconds` 拼错，验证不会悄悄使用默认超时。省略字段时仍使用原默认值 |
| 声明、选项和配额 | 错位、错误类型、重名、未知操作、非法协议与接口组合、非法速率窗口均失败。合法上游扩展保留。禁用行仍检查结构，跳过密钥、模型可用性和可执行文件依赖 |
| 激活条件 | 仅 Web、仅 Academic、仅 Fetch 各自可启动，均配套合法 processing 池。仅 processing、仅 resolve 或无公开能力失败。保留唯一 OA 解析器规则 |
| Fetch 引用与处理池 | 覆盖组引用、准确实例、禁用成员、重叠、重复及未知目标。对四个阶段逐个移除最后候选，分别验证公共池、专属池和混合池。无 Fetch 来源时同样执行。用搜索缓存正文触发后处理，证明约束可达 |
| 多项错误 | 在同一配置放入旧端点、未知 retry 字段、独立坏凭据、错误引用和不可写目录。`doctor` 一轮列全独立问题，顺序稳定且保留原下标。`start` 首错退出。引用无效行不再报伪缺失，公共池无效不派生四条缺池错误 |
| HTTP 与本机环境 | 必需密钥缺失、空值、匿名成员、重复配额冲突。覆盖直连、代理及混合配置，检查默认信任源、CA 文件和目录优先级、错误源及无法初始化的代理配置。显式隔离宿主环境，禁止远程 TLS 探测 |
| Agent 入口 | 裸命令按受控 `PATH`、相对路径按启动目录、绝对路径按文件查找。第二条缺失、不可执行、目录、带参数的命令和无效环境变量名均定位到具体凭据。预检及启动准备中的假 CLI 启动计数为零 |
| 目录和健康检查 | 使用隔离父目录模拟读写和清理失败。只有有效配置中已启用的 `open_websearch` 按凭据各发一次无认证 GET。覆盖重定向、查询与片段、2 秒总时限、64 KiB 解码边界、状态码、业务信封和取消。启动路径不发健康请求 |
| 输出与状态 | 默认成功只显示汇总，失败逐条列出后汇总。详细模式补充实例、端点、接口、凭据策略和有效但未生效项。两种输出检查次数与退出码相同。无 `warn`。磁盘改动后重启前，`status` 仍显示运行中的清单 |

分别记录目录探针、网络传输、运行时构造和外部命令调用次数。通过伪造文件系统失败覆盖高权限环境下 `chmod` 无法可靠复现的权限错误。若启动在分配部分客户端后失败，验证每个已创建的客户端只关闭一次。目录探针不能删除已被替换的文件。

## 5. Agent 凭据池与进程生命周期

复用 `tests/support/agent_cli.py` 的临时可执行程序和 `tests/runtime/test_agent_runtime_assembly.py` 的调用入口。为 A、B 两个独立命令记录成员代号、实例模型、开始与完成事件以及测试进程身份。只记录必要的合成信息。调度测试用可控时钟和事件屏障，进程清理测试使用本地子进程及有界等待。每个顺序用例从新的提供商池开始。

| 用例 | 输入与期望 |
|---|---|
| 轮询共享 | A、B 均空闲，顺序调用 Web、Academic 和 Fetch，观察 A、B、A。验证三个实例引用同一池，模型从各自实例取值 |
| 优先填充 | `fill_first` 下连续空闲调用为 A、A。保持 A 唯一槽位被占用，下一次选 B，释放后再选 A |
| 逐组切换 | 将 `retry.max_attempts` 设为 3，A 失败 B 成功，记录恰为 A、B。两组失败仍只有 A、B。单组失败只启动一次。断言未进入同组退避 |
| 独立配额 | A 并发 1、B 并发 2，同时跨接口发起请求。峰值分别不超过 1 和 2，单个成员限流不阻塞另一可用成员。每次实际启动尝试仅消耗一次该成员的速率许可 |
| 全忙及许可竞争 | 先扫描其他可用成员。全部暂不可用时等待首个可用者。首轮已消耗的等待时间带入启动许可与切换。耗尽时不生成新预算。先前真实执行错误不被后续等待超时覆盖 |
| 预留归属 | Fetch 已选 A 时将原票据交给池，禁止再选一次、重复扣容量或重复推进游标。覆盖其他实例、其他池、重复消费以及消息准备失败。自身未用票据回收，外来票据保持原归属 |
| 启动后故障 | 启动校验通过后再令 A 入口失效，或模拟 OS 拒绝创建进程、退出码非零、失败状态、空响应、非法 JSON、输出超限和超时。确认清理完成后再启动 B。成功结果来自 B |
| 禁止切换 | 全局输入无法容纳或包含 NUL 时零启动。CLI 终态成功后 Markdown 无效、正文被拒绝时 A 只启动一次，B 不启动。外层工作流可继续其他实例 |
| 超时与资源回收 | 验证单组 CLI 超时参数、ASG 的 5 秒硬超时余量与等待预算相互独立。模拟忽略终止信号以及持有管道的子进程，确认回收后才能换组。使用注入的清理失败结果验证无法确认回收时禁止启动 B |
| 取消与停机 | 分别在等待、已预留、启动中、已启动和即将切换时取消。原取消信号传播，不再启动新组。无未收尾等待任务、泄漏的槽位或遗留测试子进程。另测客户端停止等待与守护进程任务取消的差异 |
| 后续调用与环境 | 上一次失败不会永久移除成员，下一次独立调用可再次选用。两个入口使用各自的超时及 `pass_env`，额外变量不串组。重复命令不被宣称为独立账号 |

以上启动次数按一次实例调用统计。同一请求显式选取多个实例时，分别核算调用上限。用同一套失败和成功顺序验证 Native 与 LLM 仍会在适用的错误上执行其原有重试策略，防止 Agent 的规则改变 HTTP 客户端。

## 6. 端到端结果与隐私

- 通过 CLI 和 MCP 分别执行带原实例名的 Search、Fetch 和 Status。核对新端点、接口、模型和启用清单。Agent 无 `endpoint` 或 `protocol`，所有公开清单都没有凭据、命令和环境变量。旧版选择器不必改名。
- Search 混合成功与失败时保留成功批次。区分合法空记录与 CLI 空文本。全部执行失败返回现有错误且不写新结果。Fetch 依次覆盖缓存命中、无可用来源、凭据耗尽后换来源、内容拒绝、纯执行失败和处理阶段失败。验证缓存状态与后续请求可恢复性。
- 注入易识别的假密钥、环境变量值、代理用户信息、URL 查询参数、命令参数、CLI 回显及含控制字符的配置名称。在普通和详细报告、标准输出、标准错误、日志、异常链、CLI 与 MCP 响应中检查禁用内容。包含敏感信息的未知字段不逐字输出。仅在适用位置保留安全的字段路径、成员序号和原因。
- 覆盖开启调试日志的混合提供商启动，防止为 Agent 成员访问 HTTP 专属密钥属性。关闭时核对套接字、临时目录、HTTP 客户端和进程归属。测试只清理自己创建的资源。

## 7. 实现后的真实上游验收

优先验证本次影响到的三家提供商，每家各一个 Search 和 Fetch 用例。以下节点在基线确认可收集。实施时同步修正目标主机、路径、正文与观察器，再显式开启。使用测试助手从模板选择目标凭据和原实例名，隔离临时配置、套接字及结果目录。

```bash
WEB_SEARCH_RUN_INTEGRATION=1 uv run --extra mcp pytest -q \
  tests/integration/test_live_context_dev.py \
  tests/integration/test_live_nimble.py \
  'tests/integration/test_live_zenrows_decodo.py::test_live_search[zenrows]' \
  'tests/integration/test_live_zenrows_decodo.py::test_live_fetch[zenrows]'
```

- 先用模拟传输验证观察器能发现旧主机、旧路径、错误凭据位置及错误操作。真实调用只使用公开测试输入，保持现有有限的尝试次数与超时，不因失败自动扩大提供商范围。
- 核实 Context.dev 新搜索和原抓取、Nimble 两个新主机请求、ZenRows 同一路径上的两种用途。核对搜索结果是否可解析、返回正文是否匹配输入 URL。记录实际命令数、HTTP 尝试数与结果。六个测试节点可能发出多于六次请求。
- ZenRows Search 现有探针显式启用 `mode=auto`，可能增加额度消耗。该覆盖仅适用于探针。配置模板及默认线上请求仍保持原值。现有真实测试助手使用合成后处理器，仅能证明目标上游链路。
- 在本地已有可用且已登录的 Antigravity 入口时，可再单独验证一次指定 Agent 实例的真实调用。只有准备了两个确实独立的入口时才能声称完成真实跨账号验证。无可用环境时记录缺口，不能通过复制同一个命令来制造通过记录。
- 把可观察到的网络或代理故障、鉴权、额度、上游协议差异、实现缺陷和原因未明分开记录。禁止把仅收集、跳过、模拟成功或无法解释的空结果算作真实业务通过。

## 8. 回归门槛与交付证据

实现完成后按仓库当前 CI 运行锁定依赖、格式、静态检查、类型检查、全量离线测试、文档与发行包构建。对应基线的主要命令如下。

```bash
uv sync --locked --group dev --extra mcp
uv audit --locked --preview-features audit-command
uv run --extra mcp ruff format --check src tests scripts
uv run --extra mcp ruff check .
uv run --extra mcp mypy src tests scripts
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v
uv run --group docs --extra mcp python scripts/build_docs.py
uv build
```

跟随 `.github/workflows/ci.yml` 验证 Linux Python 3.11 至 3.14、macOS Python 3.12、基础包与 MCP 扩展的隔离安装、命令入口及敏感 URL 检查。仅在实际执行的环境中报告通过，区分本地与 CI 证据。

验收报告至少包含以下结果。

1. 每个端点和接口的差异、四条备用传输的实际调用，说明 65 个键中只有两处改名。对新地址和旧地址的请求计数分别列示。
2. 模板顺序与语义差异、迁移前后的选择器和状态、`doctor` 与 `start` 首错及汇总差异、失败后文件内容不变的证据。
3. 两种策略的逐成员执行序列、启动次数、最大并发、许可消耗及清理结果。把预检、模拟 CLI 与真实 CLI 的证据分开。
4. 离线回归、安装、文档、真实上游各自的通过、失败、跳过和未执行项。对失败写明影响和复现条件，不能以其他层次的通过结果替代。
