# Provider 端点、Agent 凭据与 doctor 验收记录

2026-12-29 · `design-provider-endpoints-doctor-20261229` · 实现快照 `ec5b1f2` · 版本 0.29.0

对应[架构](../architectures/20261229-provider-endpoints-doctor.md)、[错误处理](../error-handlings/20261229-provider-endpoints-doctor.md)、[测试设计](20261229-provider-endpoints-doctor.md)和[实施计划](../plans/20261229-provider-endpoints-doctor.md)。代码基线为 `23cb5c0`，设计与计划分别在 `b3041c5` 和 `0238220`。以下结果均在本地指定工作树验证。

## 验收结论

- 32 项任务及 4 次补充修正已提交。本机 Linux 四个 Python 版本各有 16,455 项通过、0 失败、57 跳过。两个安装模式、文档构建、质量检查和本地扫描通过。
- 68 条 Native 绑定逐条核对通过。对三家受影响服务分别执行真实 Search 与 Fetch，6 次命令发出 6 次 HTTP 请求，均通过。真实 Antigravity 单入口执行 1 次，通过。
- 升级需要手动修正受影响的 TOML，保留实例名。用 `asg doctor --verbose` 复核磁盘配置，重启后用 `asg status` 确认运行清单。没有改写用户配置、改变版本、发布或推送。
- macOS、远端 CI 及其 TruffleHog 作业、真实跨账号切换、其他上游和真实 LLM 后处理未执行。下文将各类证据分开列示。

## Native 请求核对

在 `tests/providers/test_registry.py::test_explicit_native_matrix_matches_independent_binding_cases` 外层记录 MockTransport 收到的方法、主机和无查询串的路径。基线与最终版本均为 40 个提供商用例通过，分别捕获 68 次请求。判定依据是测试里的手写端点、输入、参数和结果表。基线的模拟网关主机用于验证自定义路径，最终测试按手写官方基址验证。下表的原键来自旧绑定，出站目的地来自最终传输记录。未连接这 40 家真实服务。

40 家提供商内共计 65 个端点键。32 条 Web、9 条 Academic、26 条 Fetch、1 条 Resolve 均匹配。两处改键涉及三条绑定。保留 Bright Data 的两种 zone、Valyu 的学术筛选与投影，以及 Exa 的 `numResults` 和 `contents`。四条额外传输另计。构建期间 0 次请求，每行成功样本 1 次。结果列表示通过了对应类型及内容比对。次数列按目标目的地和已退出目的地排列，横线表示没有退出的地址。ZenRows 只改键，两个接口共用原 URL，默认均不加 `mode`。

| 提供商 | 原键 | 目标键 | 接口 | 默认接口 | 方法 | 主机与路径或工具 | 结果 | 目标 / 旧 |
|---|---|---|---|---|---|---|---|---|
| tavily | search | search | web | web | POST | `api.tavily.com/search` | KeywordSearchHit | 1 / — |
| tavily | extract | extract | fetch | fetch | POST | `api.tavily.com/extract` | URLFetchCandidate | 1 / — |
| zhihu | zhihu_search | zhihu_search | web | web | GET | `developer.zhihu.com/api/v1/content/zhihu_search` | KeywordSearchHit | 1 / — |
| zhihu | global_search | global_search | web | web | GET | `developer.zhihu.com/api/v1/content/global_search` | KeywordSearchHit | 1 / — |
| baiduqianfan | web_search | web_search | web | web | POST | `qianfan.baidubce.com/v2/ai_search/web_search` | KeywordSearchHit | 1 / — |
| baiduqianfan | agentic_search | agentic_search | web | web | POST | `qianfan.baidubce.com/v2/ai_search/agentic_search` | KeywordSearchHit | 1 / — |
| alphaxiv | discover_papers | discover_papers | academic | academic | POST | `api.alphaxiv.org/mcp/v1` → `discover_papers` | PaperSearchHit | 1 / — |
| alphaxiv | lookup_paper | lookup_paper | academic | academic | POST | `api.alphaxiv.org/mcp/v1` → `lookup_paper` | PaperSearchHit | 1 / — |
| alphaxiv | get_paper_content | get_paper_content | fetch | fetch | POST | `api.alphaxiv.org/mcp/v1` → `get_paper_content` | URLFetchCandidate | 1 / — |
| valyu | search | search | web | web | POST | `api.valyu.ai/v1/search` | KeywordSearchHit | 1 / — |
| valyu | search | search | academic | web | POST | `api.valyu.ai/v1/search` | PaperSearchHit | 1 / — |
| valyu | contents | contents | fetch | fetch | POST | `api.valyu.ai/v1/contents` | URLFetchCandidate | 1 / — |
| brightdata | request | request | web | web | POST | `ub.api.brightdata.com/request` | KeywordSearchHit | 1 / — |
| brightdata | request | request | fetch | web | POST | `ub.api.brightdata.com/request` | URLFetchCandidate | 1 / — |
| zenrows | scrape | fetch | web | fetch | GET | `api.zenrows.com/v1/` | KeywordSearchHit | 1 / — |
| zenrows | scrape | fetch | fetch | fetch | GET | `api.zenrows.com/v1/` | URLFetchCandidate | 1 / — |
| linkup | search | search | web | web | POST | `api.linkup.so/v1/search` | KeywordSearchHit | 1 / — |
| linkup | fetch | fetch | fetch | fetch | POST | `api.linkup.so/v1/fetch` | URLFetchCandidate | 1 / — |
| parallel | search | search | web | web | POST | `api.parallel.ai/v1/search` | KeywordSearchHit | 1 / — |
| parallel | extract | extract | fetch | fetch | POST | `api.parallel.ai/v1/extract` | URLFetchCandidate | 1 / — |
| tinyfish | search | search | web | web | GET | `api.search.tinyfish.ai/` | KeywordSearchHit | 1 / — |
| tinyfish | fetch | fetch | fetch | fetch | POST | `api.fetch.tinyfish.ai/` | URLFetchCandidate | 1 / — |
| youcom | search | search | web | web | POST | `ydc-index.io/v1/search` | KeywordSearchHit | 1 / — |
| youcom | contents | contents | fetch | fetch | POST | `ydc-index.io/v1/contents` | URLFetchCandidate | 1 / — |
| deepseek | search | search | web | web | POST | `api.deepseek.com/v1/tools/search` | KeywordSearchHit | 1 / — |
| deepseek | fetch | fetch | fetch | fetch | POST | `api.deepseek.com/v1/tools/fetch` | URLFetchCandidate | 1 / — |
| apify | web_search | web_search | web | web | POST | `web-search.apify.actor/` | KeywordSearchHit | 1 / — |
| apify | web_fetch | web_fetch | fetch | fetch | POST | `web-fetch.apify.actor/` | URLFetchCandidate | 1 / — |
| arxiv | query | query | academic | academic | GET | `export.arxiv.org/api/query` | PaperSearchHit | 1 / — |
| semantic_scholar | paper_search | paper_search | academic | academic | GET | `api.semanticscholar.org/graph/v1/paper/search` | PaperSearchHit | 1 / — |
| openalex | works | works | academic | academic | GET | `api.openalex.org/works` | PaperSearchHit | 1 / — |
| dblp | search_publ | search_publ | academic | academic | GET | `api.dblp.org/v1/search/publ/api` | PaperSearchHit | 1 / — |
| crossref | works | works | academic | academic | GET | `api.crossref.org/works` | PaperSearchHit | 1 / — |
| core | search_works | search_works | academic | academic | GET | `api.core.ac.uk/v3/search/works/` | PaperSearchHit | 1 / — |
| unpaywall | doi | doi | resolve | resolve | GET | `api.unpaywall.org/v2/10.1234%2Fgraph` | OAResolution | 1 / — |
| firecrawl | search | search | web | web | POST | `api.firecrawl.dev/v2/search` | KeywordSearchHit | 1 / — |
| firecrawl | scrape | scrape | fetch | fetch | POST | `api.firecrawl.dev/v2/scrape` | URLFetchCandidate | 1 / — |
| exa | search | search | web | web | POST | `api.exa.ai/search` | KeywordSearchHit | 1 / — |
| exa | contents | contents | fetch | fetch | POST | `api.exa.ai/contents` | URLFetchCandidate | 1 / — |
| anysearch | search | search | web | web | POST | `api.anysearch.com/v1/search` | KeywordSearchHit | 1 / — |
| brave | web_search | web_search | web | web | GET | `api.search.brave.com/res/v1/web/search` | KeywordSearchHit | 1 / — |
| epochal | search | search | web | web | POST | `api.epochal.com/v1/search` | KeywordSearchHit | 1 / — |
| epochal | fetch | fetch | fetch | fetch | POST | `api.epochal.com/v1/fetch` | URLFetchCandidate | 1 / — |
| decodo | search | search | web | web | POST | `data.decodo.com/v1/search` | KeywordSearchHit | 1 / — |
| decodo | scrape | scrape | fetch | fetch | POST | `data.decodo.com/v1/scrape` | URLFetchCandidate | 1 / — |
| scrape_do | google_search | google_search | web | web | GET | `api.scrape.do/plugin/google/search` | KeywordSearchHit | 1 / — |
| scrape_do | scrape | scrape | fetch | fetch | GET | `api.scrape.do/` | URLFetchCandidate | 1 / — |
| scraperapi | google_search | google_search | web | web | GET | `api.scraperapi.com/structured/google/search` | KeywordSearchHit | 1 / — |
| scraperapi | scrape | scrape | fetch | fetch | GET | `api.scraperapi.com/` | URLFetchCandidate | 1 / — |
| scrapingant | markdown | markdown | fetch | fetch | GET | `api.scrapingant.com/v2/markdown` | URLFetchCandidate | 1 / — |
| scrapingdog | google | google | web | web | GET | `api.scrapingdog.com/google` | KeywordSearchHit | 1 / — |
| scrapingdog | scrape | scrape | fetch | fetch | GET | `api.scrapingdog.com/scrape` | URLFetchCandidate | 1 / — |
| scrapegraphai | search | search | web | web | POST | `v2-api.scrapegraphai.com/api/search` | KeywordSearchHit | 1 / — |
| scrapegraphai | scrape | scrape | fetch | fetch | POST | `v2-api.scrapegraphai.com/api/scrape` | URLFetchCandidate | 1 / — |
| serpapi | search | search | web | web | GET | `serpapi.com/search` | KeywordSearchHit | 1 / — |
| jina | reader | reader | fetch | fetch | POST | `r.jina.ai/` | URLFetchCandidate | 1 / — |
| context_dev | web_search | search | web | web | POST | `api.context.dev/v1/search` | KeywordSearchHit | 1 / 0 |
| context_dev | web_scrape | web_scrape | fetch | fetch | POST | `api.context.dev/v1/web/scrape` | URLFetchCandidate | 1 / — |
| doubao | web_search | web_search | web | web | POST | `open.feedcoopapi.com/search_api/web_search` | KeywordSearchHit | 1 / — |
| doubao | fetch | fetch | fetch | fetch | POST | `open.feedcoopapi.com/search_api/fetch` | URLFetchCandidate | 1 / — |
| keenable | search | search | web | web | POST | `api.keenable.ai/v1/search` | KeywordSearchHit | 1 / — |
| keenable | fetch | fetch | fetch | fetch | GET | `api.keenable.ai/v1/fetch` | URLFetchCandidate | 1 / — |
| langsearch | web_search | web_search | web | web | POST | `api.langsearch.com/v1/web-search` | KeywordSearchHit | 1 / — |
| nimble | search | search | web | web | POST | `api.nimbleway.com/v2/search` | KeywordSearchHit | 1 / 0 |
| nimble | extract | extract | fetch | fetch | POST | `api.nimbleway.com/v2/extract` | URLFetchCandidate | 1 / 0 |
| open_websearch | search | search | web | web | POST | `127.0.0.1/search` | KeywordSearchHit | 1 / — |
| open_websearch | fetch_web | fetch_web | fetch | fetch | POST | `127.0.0.1/fetch-web` | URLFetchCandidate | 1 / — |
| yuanbao | search_pro | search_pro | web | web | POST | `api.wsa.cloud.tencent.com/SearchPro` | KeywordSearchHit | 1 / — |

### 备用传输和 LLM

每条备用传输用同一实例轮询两组凭据，REST 一次、备用传输一次，构建和拒绝非法覆盖各零次。`test_alternate_transport_keeps_the_same_instance_and_operation` 验证工具、输入与结果。You.com 和 alphaXiv 的 JSON、SSE 样例另测错配 ID 和旧响应重放。

| 实例操作 | 第二次请求 | 工具 | 通过的结果 |
|---|---|---|---|
| youcom.search | POST api.you.com/mcp/free | you-search | Web 命中 |
| youcom.contents | POST api.you.com/mcp/free | you-extract | Markdown 候选 |
| deepseek.search | POST ai-gateway.vercel.sh/v4/ai/language-model | deepseek_search | Web 命中 |
| deepseek.fetch | POST ai-gateway.vercel.sh/v4/ai/language-model | deepseek_fetch | 抓取候选 |

`tests/runtime/test_unified_provider_pools.py::test_mixed_llm_routes_send_one_request_per_protocol` 共发出 4 个模拟请求，均返回匹配的文本。另有 8 种错配在配置阶段被拒绝。没有新增端点或公开工具。

| 协议 | 端点 | 成员 | 实际路径 | 次数 |
|---|---|---|---|---:|
| openai | chat_completions | A | `/v1/chat/completions` | 1 |
| openai | responses | B | `/v1/responses` | 1 |
| anthropic | messages | A | `/v1/messages` | 1 |
| gemini | interactions | B | `/v1beta/interactions` | 1 |

## 模板与人工迁移

以 `0238220` 的历史示例和独立测试期望为对照，逐一解开可选块。主模板、替换片段和附录重排前后按 TOML 对象比较。对照历史基线时，仅归一化以下变更，再比较键、值和数组顺序。表头、注释、可选块标记与提供商顺序由 `tests/docs/test_provider_template_order.py` 另行验证。模板分组顺序不限制用户 TOML 的合法写法。

- ZenRows 两条实例从 `scrape` 改为 `fetch`。Context.dev 搜索从 `web_search` 改为 `search`，实例名依旧为 `web_search`。示例选项由 `numResults` 改成 `limit`，未设置时不发送。手工改正后原选择器 `{"context_dev":[{"instance":"web_search"}]}` 继续可用。Nimble 仅替换旧官方主机。
- 将 Antigravity 的启动字段和限额移至有序成员，策略显式为 `round_robin`。主模板一条成员，命令 `agy`，300 秒，空额外环境列表，并发 1。验证位置错误、混写、禁用和修正后的配置。未改写用户文件。
- 每行以下五列都与迁移前相同。数字为该变体的解析结果，最后一列是 judge 专属候选数。核对了代理、密钥和邮箱的引用名、限流、凭据顺序、实例名与顺序、默认选项和模型。四阶段仍使用 `openai_main.processing` 共享池，独立 judge 另有优先候选。

| 变体 | 实例 | 启用 | 公开 | Fetch 展开 | judge 专属 |
|---|---:|---:|---:|---:|---:|
| 主模板 | 67 | 35 | 34 | 11 | 0 |
| You.com 免费 MCP 替换块 | 67 | 37 | 36 | 12 | 0 |
| openai_responses | 68 | 36 | 35 | 11 | 0 |
| anthropic_messages | 68 | 36 | 35 | 11 | 0 |
| gemini_interactions | 68 | 36 | 35 | 11 | 0 |
| 独立 judge | 68 | 36 | 34 | 11 | 1 |

主模板保留 38 家 Native 的 64 项声明。按启用数和禁用数分别为 Web 17 / 15、Academic 6 / 3、Fetch 11 / 13、Resolve 0 / 1、Processing 1 / 0。安装测试会在创建目标文件前拒绝旧 Agent 根设置及过时的三家模板，已有文件字节和悬空链接保持原样。

## 配置、启动和状态

### 两个命令的共同判定

`tests/doctor/test_validation_parity.py` 使用同一份临时 TOML、环境和工作目录。普通与详细报告首次各有八项共享失败，另有一项目录失败。启动准备目录和套接字成功后，第一条共享错误为 `providers.zenrows.instances[0].endpoint must change from "scrape" to "fetch"`。依次只修复当前首错，八次启动均与当轮报告的第一条共享失败一致，退出码 1。首轮 doctor 的汇总为 `[info] 9 checks failed`。八处更正后仅剩独立的目录错误，修正目录后两种模式均为 `[ok] all checks passed`，退出码 0。

| 顺序 | 可独立修复的原因 | 验证内容 |
|---|---|---|
| 1 | ZenRows 旧端点 | 指向该行的 Fetch 引用不重复报缺失 |
| 2 | retry 未知字段 | 只列允许字段，未回显错误键或套用超时默认值 |
| 3 | Context.dev 的 enabled 类型 | 原始声明下标保持不变 |
| 4 | 启用的 processing 实例缺模型 | 禁用实例无需实际模型或密钥 |
| 5 | 另一项 Fetch 引用不存在 | 保留 `fetch.order[1]`，故意错移至下标 2 可触发断言 |
| 6 | 共享处理池引用无效 | 未额外产生四项缺池错误，真正空池另逐阶段验证 |
| 7 | 第二条 HTTP 凭据 | 原凭据顺序、缺失字段和配额冲突路径可定位 |
| 8 | 第二条 Agent 入口不可用 | 已存在的第一条入口没有执行 |

一次运行只读取和检查配置一次。20 次 doctor 调用共进行 60 次独立目录探针，覆盖套接字父目录、结果目录、日志目录。每轮比较检查前后的文件字节。文件不存在、读取被拒、无效 UTF-8、重复键、截断和深嵌套分别测试，解析器原文不进入异常链。默认成功只有一行汇总，失败按实际失败数输出明细及一行汇总。详细模式增加安全投影和未启用项，两种模式的检查次数与退出码一致。

### 本地依赖与资源

| 场景 | 实际断言 |
|---|---|
| TLS 与代理 | 根据首个启用提供商的声明次序交错检查 HTTP 方式和 Agent 命令。相同方式只检查一次。默认信任源可用，指定文件优先于目录。启动复用直连上下文。临时代理客户端关闭一次，网络发送为零 |
| 命令查找 | 按传入 PATH、启动目录、绝对路径、含空格路径和符号链接检查。目录、不可执行及缺失会阻止启动。禁用入口查找次数为零。仅在启动后移除 A 时运行期才会改选 B |
| 目录和健康 | 配置或本机依赖有错时，三个目录照查，GET 次数为零。合法配置下两个 open_websearch 实例共用两条凭据时，健康 GET 共两次，第一条失败不阻断第二条。验证 2 秒总时限、64 KiB 解码边界、取消、禁止认证、代理和重定向。start 的健康 GET 为零 |
| 失败与取消 | 预检失败未分配业务客户端。绑定中途失败时已分配的物理客户端各关闭一次。保留初始错误或取消，未发布半初始化运行时。占用及被替换的套接字保留。临时文件被替换时不删除替代文件 |
| 并发启动 | 在 bind 后、记录 inode 前启动第二个守护进程，复现了误判残留套接字的竞争。检查与绑定各自使用短期每套接字建议锁，竞争时不等待。测试包括被占用、链接、非空和被替换的锁。正常停机在关闭监听器前移除自有路径。该锁只能协调采用同一约定的 ASG 进程 |

`tests/mcp/test_shared_daemon.py` 和 `tests/status` 验证 CLI、MCP stdio 和 Streamable HTTP。每次查询只使用一条受检连接。初始公开实例 4 项，磁盘损坏或禁用 Context.dev 后仍为 4 项，重启后为 3 项。每种 MCP 传输下分别创建及关闭两个运行时，业务派发和 Agent 启动均为零。清单中没有命令、环境或凭据，Agent 省略协议与端点。

## Agent 调度与生命周期

以下使用可控时钟和本次测试创建的临时 CLI。A 和 B 表示成员顺序，不代表真实登录账号。复核入口为 `tests/runtime/test_agent_credential_pool.py`、`tests/runtime/test_agent_runtime_assembly.py`、`tests/providers/agent/test_antigravity_lifecycle.py` 及 `tests/daemon/test_agent_shutdown.py`。

| 条件 | 观测记录 |
|---|---|
| round_robin | Web、Academic、Fetch 依次预留并启动 A、B、A，三个接口共享游标。拆成独立池所得 A、A、A 被反例捕获 |
| fill_first | 空闲时 A、A，A 满时 B，A 释放后回到 A |
| 独立容量与门 | A 峰值 1，B 峰值 2，第四项在首个可用槽位继续。两条相同命令分别用 10 秒和 20 秒的 2 次窗口。仅预留未启动不扣许可，尝试创建后失败扣一次。结束时等待者和占用归零 |
| 实例归属 | Fetch 预留 A 后直接消费原票，下一次选 B。其他实例、其他池、错误成员、重复或已关闭的票据均被拒绝。外来票据仍能由原持有者消费，准备失败只释放自己的预留 |
| 输入和环境 | 消息、模型、原始 NUL 和字节限制在选择前验证。无效输入零等待、零启动。成功准备只做一次。各成员使用自己的超时及 pass_env，未设置的可选变量被忽略 |
| 等待与执行 | 可控时钟下 5 秒预算先耗 3 秒，失去 B 的许可竞争后仅余 2 秒。保留 A 的 nonzero_exit。纯等待失败为 rate_limit_wait_timeout。执行和回收不扣等待预算，CLI 超时另加 5 秒硬期限余量 |
| 组间切换 | max_attempts 设为 3 仍只启动 A、B 各一次。两组都失败后，下一个请求仍可选 A。九类情形覆盖入口消失、OS 拒绝、E2BIG、非零退出、终态失败、坏 JSON、空文本、输出超限、超时。HTTP 的重试与 429 冷却仍独立验证 |
| 停止切换 | 成功返回后发生 Markdown 或正文判定拒绝，B 启动零次。回收结果不确定时同样禁止 B。取消覆盖等待、预留、许可、创建、运行及切换前，原取消信号传播。验证进程组、管道、容量和守护进程排空。客户端停止等待单独覆盖 |

## CLI、MCP 和隐私

- `tests/acceptance/test_endpoint_doctor_workflows.py` 对同一输入分别使用安装后的 CLI 和 HTTP MCP。执行失败时 A、B 各一次，成功终态后的格式错误或 judge 拒绝只启动 A。Search 允许其他实例发布成功批次，区分合法空结果和失败。全部执行失败时比较结果目录，未创建文件。CLI 返回路径，MCP 受限读取其内容。
- 非法选项预检先于付费派发和缓存使用。验证跨客户端缓存命中、无可用来源、来源切换、暂时失败后恢复及安全阶段续跑。配合 `tests/acceptance/test_instance_fetch.py`、`tests/acceptance/test_credential_pool_fetch_state.py` 和 `tests/orchestrators/test_url_fetch_singleflight.py` 覆盖按 URL 和 focus 合并、同 URL 串行和后处理边界。
- DEBUG 混合启动用不同的合成标记区分密钥、邮箱、代理、带参地址、CLI 回显、成员专属变量和未知字段。验证前端、报告、日志与可见异常链中禁用标记为零，控制字符不另起伪造行。测试曾复现局部参数和可执行路径回显、限流原异常残留及未知成员字段提示不全。修正后，安全事件与第二成员正常预览仍可观察。
- 上游观察器离线故意替换旧主机、路由、授权位置、操作、重复 JSON 键、结果来源和响应类型。重复 query 从误发一次变为零次。Agent 合成探针缺少 A 时零启动，A 执行失败时一次尝试，B 始终零次。保留模型、成员环境和限额，未写回模板。

### 候选、缓存和输出文件

| 操作 | CLI 与 MCP 验证到的变化 |
|---|---|
| Context.dev 单选及混合搜索 | CLI 新建一个结果文件，MCP 文本与文件一致。合法空集保留空文本。无成功批次时结果目录文件集合不变 |
| Fetch 选项错误 | 首次无派发。已有 READY 条目时仍先拒绝非法选项，缓存对象不变 |
| 所有入口执行失败 | 先后尝试 A、B 和备用来源，正文为空，保留 NEED_FETCH。后续请求重试，备用来源恢复，经 judge 和 safety 变为 READY |
| 正文被拒且来源耗尽 | A 启动一次，B 零次，备用来源也没有可接受内容。记录为 UNAVAILABLE，另一客户端读取时复用结论 |
| 仅有搜索正文 | 缺少来源的未命中请求留在 NEED_FETCH。已有正文的候选从 NEED_JUDGE 到 NEED_SAFETY，安全检查失败时保留原文及清洗结果。续跑只重试 safety，再按请求做 focus_summary，READY 仍保存未聚焦正文 |

## 外部服务实测

### 三家 Native 服务

先在关闭实测的环境中用 `uv run --locked --extra mcp pytest -q` 运行 `tests/unit/` 下的 `test_live_nimble_context_valyu_validation.py`、`test_zenrows_decodo_live_evidence.py`、`test_live_config.py`、`test_live_smoke_validation.py`，608 通过、0 失败、0 跳过，退出码 0。随后对下列节点运行 `--collect-only`，收集 6 项，业务请求 0，退出码 0。再单独开启实测，6 通过、0 失败、0 跳过，退出码 0，用时 61.83 秒。

```bash
WEB_SEARCH_RUN_INTEGRATION=1 uv run --extra mcp pytest -q -rs --capture=tee-sys \
  tests/integration/test_live_context_dev.py \
  tests/integration/test_live_nimble.py \
  'tests/integration/test_live_zenrows_decodo.py::test_live_search[zenrows]' \
  'tests/integration/test_live_zenrows_decodo.py::test_live_fetch[zenrows]'
```

| 服务 | 操作 | 实际目的地 | 命令 | HTTP 尝试 | 旧地址 | HTTP 状态 | 业务结果 |
|---|---|---|---:|---:|---:|---:|---|
| Context.dev | Search | POST `api.context.dev/v1/search` | 1 | 1 | 0 | 200 | 收到 10 条，10 条含有效标题和 URL |
| Context.dev | Fetch | POST `api.context.dev/v1/web/scrape` | 1 | 1 | 0 | 200 | 匹配目标 URL 的 Markdown 1 份 |
| Nimble | Search | POST `api.nimbleway.com/v2/search` | 1 | 1 | 0 | 200 | 收到 10 条，10 条含有效标题和 URL |
| Nimble | Fetch | POST `api.nimbleway.com/v2/extract` | 1 | 1 | 0 | 200 | 匹配目标 URL 的 Markdown 1 份 |
| ZenRows | Search | GET `api.zenrows.com/v1/` | 1 | 1 | — | 200 | 收到 9 条，9 条可接受且含有效标题和 URL |
| ZenRows | Fetch | GET `api.zenrows.com/v1/` | 1 | 1 | — | 200 | 调用前无缓存，目标正文 156 字符，接受 1 份 |

Context.dev 旧搜索路径和 Nimble 旧主机访问均为零。ZenRows 沿用同一地址，以操作契约判断，只有实测 Search 显式启用可能额外收费的 `mode=auto`。六项均确认清理成功。使用公开测试输入与合成后处理器，未见重试、鉴权、额度或上游响应错误。

### 真实 Antigravity 入口

`WEB_SEARCH_RUN_INTEGRATION=1 uv run --extra mcp pytest -q -rs --capture=tee-sys --tb=no --show-capture=no tests/integration/test_live_rate_limits_and_inputs.py::test_live_agent_large_input` 退出码 0，1 通过、0 失败、0 跳过，用时 95.95 秒。

从模板的 `antigravity.web` 选择一个已安装入口，输入为合成文本。启动 1 次，原输入 102,590 字节，实际发送 98,304 字节。记录 1 条预览，字节数相符，截断、脱敏与返回内容断言通过。未尝试第二个真实账号，成员切换只由受控的临时 CLI 验证。

## 回归、构建和扫描

### 全量离线测试

本机为 Linux x86_64，WSL2 内核 6.6.87.2，uv 0.12.1。业务测试设置 `WEB_SEARCH_RUN_INTEGRATION=0` 和 `ASG_RUN_INSTALLATION_SMOKE=0`，使用隔离的临时目录和本地进程。依赖同步、审计、构建和安装的包源与公告源访问另计。

| 平台 | 实际 Python | 通过 | 失败 | 跳过 | 秒 | 退出码 |
|---|---|---:|---:|---:|---:|---:|
| Linux | 3.11.15 | 16,455 | 0 | 57 | 364.17 | 0 |
| Linux | 3.12.3 | 16,455 | 0 | 57 | 356.36 | 0 |
| Linux | 3.13.14 | 16,455 | 0 | 57 | 357.03 | 0 |
| Linux | 3.14.6 | 16,455 | 0 | 57 | 369.05 | 0 |
| macOS | 3.12 | 未执行 | — | — | — | — |

- 使用锁定依赖和 `uv run --extra mcp pytest -v`，加 `--tb=short` 并指向各自的临时 `--basetemp`。3.12 使用项目默认解释器。首次为其他版本同步后，uv 运行阶段仍选择了 3.12.3，相关重复运行未计入其他版本。重跑时使用各自的 `UV_PROJECT_ENVIRONMENT`，在 `uv sync --locked --group dev --extra mcp --offline` 和 `uv run --locked --extra mcp` 两处都加 `--python "$PYTHON_VERSION"`，运行前断言实际版本。
- 另以 `pytest -q -rs tests/integration` 确认跳过来源，112 通过、0 失败、57 跳过，退出码 0。48 项需开启外部服务实测，9 项需开启联网安装冒烟。单独执行的 7 项实测及下文的 wheel 安装验证不改变离线计数。
- 第 21 项分批回归期间，`tests/scripts/test_migration_protection.py` 的短时限检查曾超时。单独重跑该文件和后续全量均通过，未放宽时限。可用 `uv run --extra mcp pytest -q tests/scripts/test_migration_protection.py` 单独检查，未稳定复现。

### 质量和交付物

下表均在本机执行。非 pytest 命令按实际产物或工具计数报告。

| 命令或检查 | 退出码 | 结果 |
|---|---:|---|
| `uv sync --locked --group dev --extra mcp` | 0 | 锁定环境就绪 |
| `uv audit --locked --preview-features audit-command` | 0 | 49 个包，未报告已知漏洞或异常状态 |
| `uv run --extra mcp ruff format --check src tests scripts` | 0 | 558 个文件无需改动 |
| `uv run --extra mcp ruff check .` | 0 | 通过 |
| `uv run --extra mcp mypy src tests scripts` | 0 | 552 个文件，0 错误 |
| `uv run --group docs --extra mcp python scripts/build_docs.py` | 0 | 首页与 `site/api/agent_search_gateway.html` 均存在，首页显示 0.29.0，版本占位符残留 0 |
| `uv build --out-dir "$work/dist"` | 0 | 临时输出中只有一个 wheel 和一个源码包 |
| `uv tool install` 基础版及 `tests/mcp/wheel_smoke.py --mode base` | 0 | 独立安装、三个帮助入口和基础模式通过 |
| `uv tool install` 带 MCP 扩展及 `tests/mcp/wheel_smoke.py --mode mcp` | 0 | 独立安装、三个帮助入口和 MCP 模式通过 |
| `uv run --locked --extra mcp python scripts/check_sensitive_urls.py --base 23cb5c0 --head ec5b1f2` | 0 | 扫描 38 个提交快照，0 条违规 URL |
| 本地 TruffleHog 3.97.1 Git 扫描 | 0 | 1,268 个数据块，0 项命中，未联网验证凭据 |

按计划的隔离安装脚本为两种模式分别设置临时 `UV_TOOL_DIR` 和 `UV_TOOL_BIN_DIR`，共用 `agent_search_gateway-0.29.0-py3-none-any.whl`。各自运行 `agent-search-gateway --help`、`agent-search-gateway start --help`、`asg doctor --help` 和对应的 wheel 测试，均退出 0。源码包为 `agent_search_gateway-0.29.0.tar.gz`。安装测试结束后已回收该临时目录。

本地扫描从 `23cb5c0` 到实施快照，使用 `trufflehog git` 的 `--no-update --no-verification --exclude-detectors=URI --fail --fail-on-scan-errors`，URL 由项目脚本独立检查。没有触发 GitHub Actions，远端的质量、平台、文档、发行包、含在线验证的秘密扫描和汇总状态均未取得。

## 实施记录

在 `0238220` 用 `uv sync --locked --all-groups --extra mcp` 准备环境。计划指定的定向基线通过 1,036 项。全量基线使用该提交的隔离快照。下表记录每次自检后的通过数。定向列中加号分隔不同批次，可能有重合。全量列按互不重叠的测试分组运行 `python -m pytest -q`，各轮最终均为退出码 0、失败 0、跳过 57。带 b 的行表示复查后的补充修正。最终另按上表在四种解释器下整套运行。

| 任务 | 提交 | 内容 | 定向通过 | 全量通过 |
|---|---|---|---:|---:|
| 00 | `0238220` | 实施前基线 | 1036 | 15997 |
| 01 | `b844d6e` | 让两个入口只读一次并区分文件错误 | 139 | 16005 |
| 02 | `44b052f` | 统一首错与汇总，严格校验全局字段 | 259 | 16010 |
| 03 | `301c423` | 逐行保留声明身份和独立错误 | 549+576 | 16014 |
| 04 | `26d4195` | 隔离 Fetch 引用与处理池的连带错误 | 775 | 16021 |
| 05 | `c19ade0` | 按原下标绑定所有 HTTP 成员 | 174 | 16031 |
| 06 | `9796e90` | 完整配置至少启用一个公开实例 | 2202 | 16046 |
| 06b | `d9fe6d6` | 优先给出迁移提示并保留独立激活检查 | 1036 | 16053 |
| 07 | `e13eee6` | 迁移 ZenRows 的双接口键 | 763+19 | 16054 |
| 08 | `1951857` | 切换 Context.dev Search 并保留选择器 | 945 | 16063 |
| 09 | `4cc7f60` | 在默认值及请求覆盖中拒绝旧选项 | 1007 | 16119 |
| 10 | `90f17c1` | 按解析后的主机迁移 Nimble | 354 | 16142 |
| 11 | `0f004f7` | 逐项验证 65 个键和 68 个实际绑定 | 1410 | 16151 |
| 12 | `d810016` | 覆盖四条备用传输及四种 LLM 协议 | 1445+75 | 16176 |
| 13 | `433d887` | 在选择成员前完成一次输入准备 | 278+117 | 16190 |
| 14 | `330fb90` | 让进程回收不确定时终止本次调用 | 143 | 16193 |
| 14b | `33d08c2` | 检查无歧义的无效绑定选项，保护 ZenRows 保留参数 | 2049 | 16214 |
| 15 | `6dc894b` | 让 AntigravityRunner 复用已有池 | 363 | 16215 |
| 16 | `ec78711` | 一次切换 Agent 凭据数组、装配和现行样例 | 7332 | 16241 |
| 17 | `68d9dc9` | 锁定实例归属和一次性预留 | 274 | 16248 |
| 18 | `f3e60e1` | 验证跨接口轮询、优先填充和独立配额 | 134 | 16255 |
| 18b | `13341a3` | 拒绝命令中的 shell 语法，限制诊断计数格式化 | 7362 | 16269 |
| 19 | `05a79fe` | 让等待预算贯穿预留、许可竞争和换组 | 188 | 16276 |
| 20 | `26b3189` | 逐组切换、取消和停机 | 590 | 16299 |
| 21 | `4dee535` | 本机逐成员查找可执行入口 | 443 | 16310 |
| 22 | `e6ad45b` | 按使用方式准备 HTTP 依赖 | 158+233 | 16319 |
| 23 | `8e3f4b7` | 保证启动失败后没有半成品运行时 | 239 | 16333 |
| 24 | `2fdf013` | 保留三个目录探针与唯一健康请求例外 | 110 | 16342 |
| 25 | `fcb27f0` | 同一份报告支持默认摘要和 doctor --verbose | 566+4 | 16350 |
| 25b | `a74ae0d` | 按声明顺序预检，协调并发启动时的套接字归属 | 499 | 16361 |
| 26 | `2d6f317` | 同一份磁盘配置对照两个命令和运行清单 | 283 | 16368 |
| 27 | `562fd61` | 重排主模板和可选片段，证明语义不漂移 | 395 | 16380 |
| 28 | `55b0b70` | 安装校验、迁移说明和当前示例同步 | 459 | 16397 |
| 29 | `64f8f9b` | 经 CLI 与 MCP 验证业务结果和缓存 | 247 | 16406 |
| 30 | `5584e66` | 验证完整错误链、调试日志和前端隐私 | 607 | 16413 |
| 31 | `cebf945` | 离线证明六个上游探针能发现错误请求 | 624 | 16451 |
| 32 | `ec5b1f2` | 限制实测 Agent 入口并验证命令选择 | 277 | 16455 |
