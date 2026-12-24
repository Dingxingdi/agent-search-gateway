# Provider Instances and Package Layout Implementation Plan

**Goal:** 让 Native、LLM 和 Agent 按具名实例选择与调度，共享原有连接、凭据和额度，并让用户能从 Status 发现实例、精确控制一次调用及其参数。

**Architecture:** [docs/designs/architectures/20261224-provider-instances.md](../architectures/20261224-provider-instances.md)

**Error handling:** [docs/designs/error-handlings/20261224-provider-instances.md](../error-handlings/20261224-provider-instances.md)

**Testing:** [docs/designs/testings/20261224-provider-instances.md](../testings/20261224-provider-instances.md)

---

## 先用一次请求定义完成条件

继续使用工作树 `design-provider-instances-20261224`。以下路径相对仓库根，旧行号以设计提交 `33754b766f10bf59c27cba08c13071d3fc1d3b5e` 为准，代码为 v11.2.0（`c2816c4`）。移动后按下表的新路径和同名符号定位。架构、错误处理、测试设计下文分别记作 A、E、T。

用 A §6.1 的隔离配置启动一个测试 daemon。执行以下命令，核对 [#148](https://github.com/Dingxingdi/agent-search-gateway/issues/148) 最关心的成本边界。命令只在测试 HOME、测试套接字和记录型传输下回放。

```bash
asg status
asg search --question 'Which studies evaluate retrieval?' \
  --providers '{"tavily":[{"instance":"deep","extra_body":{"max_results":5}}]}'
asg fetch https://example.org/article \
  --options '{"tavily":{"extra_body":{"format":"markdown"},"instances":{"advanced":{"extra_body":{"format":"text"}}}}}'
```

| 操作 | 独立观察值 |
|---|---|
| Status | 5 家，10 个已启用实例中公开 9 个，隐藏 processor。零次上游请求。 |
| 单选 deep | 只运行一项。无重试时只向 Tavily 的 `/search` 发送一次 POST，正文含原问题、advanced 与数值 5。随后单选 fast、deep 均没有遗留 5。 |
| A §6.2 的双输入 Search | 关闭补选为 deep、valyu/papers 两项。开启后依次追加 openai_main/papers、antigravity/general。完全省略 providers 时为 fast、deep、valyu/general、valyu/papers、openai_main/papers、antigravity/general。斜线仅用于说明。 |
| 冷缓存 Fetch | 候选全就绪，前两项明确拒绝，第三项接受。依次观察 tavily/basic 的 markdown、jina/reader 无 Tavily 参数、tavily/advanced 的 text。处理阶段单独计数。 |
| 第二个客户端 | 同一 daemon 上用 MCP 复现。对比 CLI 路径中的完整 JSONL 与 MCP 文本、同等初态下的正文、公开字段与顺序。 |

保留包根、发行名、Python 3.11+、三条入口、可选 MCP、现有结果格式、URL 缓存与论文合并策略。只登记已接入的能力。一个 daemon 最多启用一个 OA 解析实例。不添加额外 Tavily 产品、跨解析器回退、动态枚举、插件发现、轮询、缓存刷新或配置改写。本次是主版本迁移，不预选版本，不改用户文件、版本号、依赖、锁文件、历史设计或发布标签。

## 文件分工与依赖

`src/agent_search_gateway/` 为下表源码的固定前缀。每个新包都有自己的 `__init__.py`，只做必要导出。移动模块时同时修正源码、测试、脚本中的导入、类型检查分支、字符串补丁目标和路径断言，保留原测试目录以便对照。文件和同名包在同一改动中完成替换。

| 现有定位 | 新文件与职责 |
|---|---|
| `models.py`、`providers/contracts.py`、`search_request.py`、`provider_options.py` | `contracts/instances.py` 定义标识与能力，`contracts/requests.py` 定义请求与严格解析，`contracts/results.py` 放跨边界结果和响应，`contracts/execution.py` 放执行协议与生成调用，`contracts/options.py` 统一 JSON、保护字段与合并，`contracts/inventory.py` 定义公开形状及编解码。 |
| `config.py`、`provider_config.py` | `config/loader.py` 读取、retry 与 input_limits，`config/declarations.py` 解析声明和默认值，`config/connections.py` 绑定凭据与额度，`config/references.py` 展开引用，`config/migration.py` 定位旧结构，`config/resolve.py` 组合解析。 |
| `providers/catalog.py`、`providers/defaults.py`、`providers/registry.py`、`providers/academic/defaults.py`、`providers/academic/registry.py` | `providers/native/registry.py` 显式组合内置定义。`providers/native/web_common.py`、`providers/native/paper_common.py` 各承接原来的 common.py。`providers/search_inputs.py` 的纯输入值与绑定函数移到 `contracts/inputs.py`。 |
| `providers/pooled.py`、`providers/generated_fetch.py` | `providers/native/pooled.py` 按端点取得成员适配器，`providers/llm/pooled.py` 复用生成客户端。`fetch/generated.py` 组合提示词、模型和进程取文，`fetch/parser.py` 承接 `fetch_content_parser.py`。保留 `providers/http.py`、`providers/response.py`、`providers/llm/`、`providers/agent/`。 |
| `credential_pool.py`、`quota.py`、`rate_limit.py`、`retry.py` | `credentials/pool.py`、`credentials/quota.py`、`credentials/rate_limit.py`、`credentials/retry.py`。额度值类型与策略跟随使用者下沉。根部保留 `__init__.py`、`errors.py`、`input_limits.py`、`concurrency.py`、`url_normalization.py` 等底层定义。 |
| `runtime.py` | `runtime/resources.py` 拥有资源，`runtime/bindings.py` 生成有序只读目录，`runtime/inventory.py` 投影公开清单，`runtime/privacy.py` 确定私有范围，`runtime/assembly.py` 负责装配与关闭。 |
| `orchestrators/search_plan.py`、`orchestrators/search.py`、`llm_search_parser.py`、`paper_search_parser.py`、`search_result_urls.py` | `search/selection.py`、`search/plan.py`、`search/execution.py`、`search/web_parser.py`、`search/paper_parser.py`、`search/urls.py`。将 `orchestrators/paper.py` 的聚合与 OA 流程移入 `academic/pipeline.py`，保留 `academic/aggregator.py`、`academic/enrichment.py` 和 `academic/cached_resolver.py`。 |
| `orchestrators/fetch.py`、`scheduler/fetch.py`、`scheduler/llm.py` | `fetch/workflow.py` 管状态与合并，`fetch/options.py` 管预检，`fetch/sources.py` 选择正文，`fetch/processing.py` 管四个阶段的处理池。保留 `llm/prompts.py`、`llm/stages.py`，用执行协议注入调度能力。 |
| `url_store.py`、`result_writer.py`、`paths.py` | `storage/url_store.py` 维护 URLRecord、URLStatus 与锁，`storage/result_writer.py` 独占发布，`storage/paths.py` 解析运行路径。 |
| `observability.py`、`body_preview.py`、`providers/diagnostics.py`、`request_ids.py` | `observability/context.py`、`observability/logging.py`、`observability/redaction.py`、`observability/body_preview.py`、`observability/diagnostics.py`、`observability/request_ids.py`。保留上下文复位、限长与脱敏。 |
| `daemon.py`、`protocol.py`、`socket_probe.py`、`status.py` | `daemon/server.py` 负责启动、分派和退出，`daemon/protocol.py` 管帧与客户端，`daemon/socket_probe.py`、`daemon/status.py` 管单连接探测。展示移至 `cli/output.py`。 |
| `cli.py`、`doctor.py` | `cli/parser.py`、`cli/commands.py`、`cli/output.py`，`cli/__init__.py` 导出 main。`doctor/checks.py` 共用配置校验并组织检查，`doctor/health.py` 只检查已有健康端点，`doctor/filesystem.py` 负责本地探测。保留 `mcp/__main__.py`、`mcp/adapter.py`、`mcp/server.py`。 |

配置接受注入的定义和环境。只有 runtime 组装资源并将绑定结果交给业务模块。contracts 不反向导入 config 或 providers，提供商不引用入口、具体调度器或 URLStore。保留真正的共享基础设施，避免目录迁移留下转发模块或循环导入。

### Native 文件逐项对照

左列旧文件相对 `src/agent_search_gateway/providers/`，新目录相对 `src/agent_search_gateway/providers/native/`，每行新建目录内的 `__init__.py` 导出 `DEFINITION`，端点文件均在该目录。测试相对 `tests/providers/`。同一模块有两个接口时按各自策略绑定。仅当两处实现共用认证、传输或解析时才在本包建立 `common.py`。每组按表中顺序逐家执行，组号对应任务号。

| 组 | 旧文件 | 新目录 | 新文件与接口 | 保留并迁移的测试 |
|---|---|---|---|---|
| 3 | `web/tavily.py` | `tavily/` | `search.py` web，`extract.py` fetch | `web/test_tavily.py` |
| 4 | `web/zhihu.py` | `zhihu/` | `zhihu_search.py` web，`global_search.py` web | `web/test_zhihu.py` |
| 5 | `web/baiduqianfan.py` | `baiduqianfan/` | `web_search.py` web，`agentic_search.py` web | `web/test_baiduqianfan.py` |
| 6 | `web/alphaxiv.py`、`academic/alphaxiv.py` | `alphaxiv/` | `discover_papers.py` academic，`lookup_paper.py` academic，`get_paper_content.py` fetch | `web/test_alphaxiv.py`、`academic/test_alphaxiv.py` |
| 7 | `web/valyu.py`、`academic/valyu.py` | `valyu/` | `search.py` web/academic，`contents.py` fetch | `web/test_valyu.py`、`academic/test_valyu.py` |
| 7 | `web/brightdata.py` | `brightdata/` | `request.py` web/fetch | `web/test_brightdata.py` |
| 7 | `web/zenrows.py` | `zenrows/` | `scrape.py` web/fetch | `web/test_zenrows.py` |
| 8 | `web/linkup.py` | `linkup/` | `search.py` web，`fetch.py` fetch | `web/test_linkup.py` |
| 8 | `web/parallel.py` | `parallel/` | `search.py` web，`extract.py` fetch | `web/test_parallel.py` |
| 8 | `web/tinyfish.py` | `tinyfish/` | `search.py` web，`fetch.py` fetch | `web/test_tinyfish.py` |
| 9 | `web/youcom.py` | `youcom/` | `search.py` web，`contents.py` fetch | `web/test_youcom.py` |
| 9 | `web/deepseek.py` | `deepseek/` | `search.py` web，`fetch.py` fetch | `web/test_deepseek.py` |
| 9 | `web/apify.py` | `apify/` | `web_search.py` web，`web_fetch.py` fetch | `web/test_apify.py` |
| 10 | `academic/arxiv.py` | `arxiv/` | `query.py` academic | `academic/test_arxiv.py` |
| 10 | `academic/semantic_scholar.py` | `semantic_scholar/` | `paper_search.py` academic | `academic/test_semantic_scholar.py` |
| 10 | `academic/openalex.py` | `openalex/` | `works.py` academic | `academic/test_openalex.py` |
| 10 | `academic/dblp.py` | `dblp/` | `search_publ.py` academic | `academic/test_dblp.py` |
| 10 | `academic/crossref.py` | `crossref/` | `works.py` academic | `academic/test_crossref.py` |
| 10 | `academic/core.py` | `core/` | `search_works.py` academic | `academic/test_core.py` |
| 10 | `academic/unpaywall.py` | `unpaywall/` | `doi.py` resolve | `academic/test_unpaywall.py` |
| 11 | `web/firecrawl.py` | `firecrawl/` | `search.py` web，`scrape.py` fetch | `web/test_firecrawl.py` |
| 11 | `web/exa.py` | `exa/` | `search.py` web，`contents.py` fetch | `web/test_exa.py` |
| 11 | `web/anysearch.py` | `anysearch/` | `search.py` web | `web/test_anysearch.py` |
| 11 | `web/brave.py` | `brave/` | `web_search.py` web | `web/test_brave.py` |
| 11 | `web/epochal.py` | `epochal/` | `search.py` web，`fetch.py` fetch | `web/test_epochal.py` |
| 11 | `web/decodo.py` | `decodo/` | `search.py` web，`scrape.py` fetch | `web/test_decodo.py` |
| 12 | `web/scrape_do.py` | `scrape_do/` | `google_search.py` web，`scrape.py` fetch | `web/test_scrape_do.py` |
| 12 | `web/scraperapi.py` | `scraperapi/` | `google_search.py` web，`scrape.py` fetch | `web/test_scraperapi.py` |
| 12 | `web/scrapingant.py` | `scrapingant/` | `markdown.py` fetch | `web/test_scrapingant.py` |
| 12 | `web/scrapingdog.py` | `scrapingdog/` | `google.py` web，`scrape.py` fetch | `web/test_scrapingdog.py` |
| 12 | `web/scrapegraphai.py` | `scrapegraphai/` | `search.py` web，`scrape.py` fetch | `web/test_scrapegraphai.py` |
| 12 | `web/serpapi.py` | `serpapi/` | `search.py` web | `web/test_serpapi.py` |
| 12 | `web/jina.py` | `jina/` | `reader.py` fetch | `web/test_jina.py` |
| 13 | `web/context_dev.py` | `context_dev/` | `web_search.py` web，`web_scrape.py` fetch | `web/test_context_dev.py` |
| 13 | `web/doubao.py` | `doubao/` | `web_search.py` web，`fetch.py` fetch | `web/test_doubao.py` |
| 13 | `web/keenable.py` | `keenable/` | `search.py` web，`fetch.py` fetch | `web/test_keenable.py` |
| 13 | `web/langsearch.py` | `langsearch/` | `web_search.py` web | `web/test_langsearch.py` |
| 13 | `web/nimble.py` | `nimble/` | `search.py` web，`extract.py` fetch | `web/test_nimble.py` |
| 13 | `web/open_websearch.py` | `open_websearch/` | `search.py` web，`fetch_web.py` fetch | `web/test_open_websearch.py` |
| 13 | `web/yuanbao.py` | `yuanbao/` | `search_pro.py` web | `web/test_yuanbao.py` |

每家用独立样例核对操作名、默认接口、全部接口、绑定器、选项保护、凭据要求、URL 谓词和返回类别。测试程序不可通过遍历生产定义生成期望。将 `providers/web/_json_projection.py` 移至 `providers/native/json_projection.py`，其余专属辅助模块随对应组移动。原 `providers/web/__init__.py`、`providers/academic/__init__.py`、`orchestrators/__init__.py`、`scheduler/__init__.py` 在最后一个调用方迁走时删除。

### 内部类型与交接点

| 边界 | 本计划采用的签名与不变量 |
|---|---|
| 配置与注册 | `builtin_definitions() → Mapping[str, ProviderDefinition]`。Native 的 `endpoints[name] → EndpointDefinition(default_interface, bindings)`，`bindings[interface]` 记录工厂、策略、纯绑定、URL 适用性、结果类型。连接和传输分类属提供商。LLM 与 Agent 走各自类型规则。 |
| 实例 | `InstanceKey(provider: str, instance: str)` 不可变且可哈希。`ResolvedProvider.instances` 按声明顺序存放 `ResolvedInstance(key, kind, endpoint, interface, order, enabled, model, defaults, policy, binding)`。endpoint、model、policy 按类型可空。binding 保留已验证的执行策略和工厂引用，不保存客户端。默认参数只经独立副本进入一次调用。 |
| 解析 | `resolve_config(data, catalog, environ) → ResolvedConfig`。有序 providers、`fetch_order: tuple[InstanceKey, ...]`、fetch_llm 的 public_pool 与四个阶段池（每池 keys 与 provider_strategy）、retry、input_limits。public_pool 仅表示内部通用池。 |
| 运行时 | `Runtime.build(config, paths, *, http_client_factory=httpx.AsyncClient)` 由已解析的定义装配，不再单独覆盖三套注册表。每个活跃提供商一份 ProviderResources。目录按键索引启用的 BoundInstance，持有 resolved 与匹配的执行能力。公开快照 `PublicInventory` 与内部对象无共享可变引用。 |
| Search | `SearchEntry(instance=None, extra_body=None)`。缺省值只表示字段省略。保留 `SearchRequest(keywords, question, providers, include_others)`。`resolve_selection(request, search_view) → tuple[Selected, ...]`，`prepare_plan(request, search_view) → SearchPlan(calls, skipped)`。各 SearchCall 变体共有 key、interface、ordinal、position，并携带绑定输入、独立调用参数及执行目标。ordinal 是提供商内请求条目下标，position 是全局展开位置，均从零开始。 |
| Fetch | `URLFetchRequest(url, focus, options)`。options 的值是 FetchOverrides（可选 extra_body 和具名 instances 映射）。`prepare_fetch_options(options, *, url) → Mapping[InstanceKey, PreparedOptions]`，无参数能力的候选可无对应项。`FetchCandidate(key, provider, options, budget)` 由调度器按请求创建。 |
| 后处理 | `ProcessingCandidate(key, invocation, client, index)` 关联已绑定的 LLMInvocation 和池内位置，跨池排除只看 key。模型只参与协议载荷与允许的诊断。 |

## 执行顺序与测试约定

1. 先固定基线，再按任务 1–14 迁移叶子模块和端点，15–23 建立解析、请求与共享资源，24–34 分别验证 Search、Fetch 和处理阶段，最后接通状态、诊断、入口和安装。切换之前只通过测试直接调用已完成的新边界。
2. 内部拆分与公开迁移分开提交。迁移文件时同步迁它的直接调用者。尚未切换的入口沿用原实现，可在同名包的 `__init__.py` 暂时导出原符号。先提取能复用的纯逻辑和单次执行函数，让原调用者继续用它们。不要复制两套适配器、并行发送、新增旧格式转换器或自动判别协议。最终在同一变更切换配置、协议、CLI、MCP、示例和所有剩余调用者，随即移除旧入口。中间提交不发布。
3. 每个任务从所列单一测试开始。额外场景和每个表格变体各自重复五步。已有行为先做绿色特征测试，新增断言应在已有入口观察到错误值、错误次数或缺失的契约。要验证新模块时先在现有包上检查导出或检查目标路径，在测试体内延后导入并实际调用。收集异常、拼写错误、意外网络、夹具错误、跳过、放宽断言都不能作红灯或绿灯。只在绿灯后整理代码。
4. 用 `tests/support/controlled.py` 的手动时钟及事件屏障，`tests/support/http.py` 的记录器、本地 HTTP/MCP 传输和 `tests/support/agent_cli.py` 的临时进程。让未声明的外发在测试结束时必然暴露。使用临时短路径 HOME、配置、套接字、结果目录和合成凭据。按请求分别记选中项、跳过、执行、HTTP、进程启动、阶段、缓存读写、结果发布。并行请求核对计划位置及归并顺序，避免断言物理发送的竞态顺序。
5. 路径表中的旧行号用于定位，目标模块在每个任务中标明。每次改动前复核工作树、文件和现有测试。对已迁走符号在表中目标文件继续工作。每轮绿灯后只提交已验证的一组相关改动。保留其他人的工作。

从该工作树根目录在同一个 Bash 会话执行。新会话先重新定义下列函数。`asg_test` 强制关闭两类联网开关，`asg_verify` 先跑指定节点，再跑完整默认套件。额外的联网验收单独列在文末。

```bash
git branch --show-current
git merge-base --is-ancestor 33754b766f10bf59c27cba08c13071d3fc1d3b5e HEAD
export UV_PROJECT_ENVIRONMENT=.venv
export WEB_SEARCH_RUN_INTEGRATION=0 ASG_RUN_INSTALLATION_SMOKE=0
uv sync --locked --group dev --extra mcp

asg_test() {
  WEB_SEARCH_RUN_INTEGRATION=0 ASG_RUN_INSTALLATION_SMOKE=0 \
    uv run --locked --extra mcp python -m pytest -q -rs "$@"
}
asg_verify() {
  asg_test "$@" && asg_test
}
asg_verify tests/providers/test_registry.py tests/providers/test_search_input_matrix.py \
  tests/orchestrators/test_search_plan.py tests/runtime/test_unified_provider_pools.py \
  tests/scheduler tests/acceptance/test_unified_search.py tests/mcp/test_shared_daemon.py
```

预期分支匹配、祖先检查退出 0，定向与全量测试通过。记录基线已有失败并独立定位。固定原 30 Web、8 Academic、114 个输入格、26 个 Fetch、1 个 resolve 的手写期望及原始响应样本。同步固定例外重试、论文来源、URL 快照和模板的连接、顺序、默认载荷。后续矩阵按端点拆行，保留异常样本。忽略线上开关导致的既有跳过时须单列原因。

### 跨任务的切换顺序

| 在此任务开始前 | 先做的验证和可用边界 |
|---|---|
| 3–14 | 在 `tests/support/endpoint_cases.py` 中逐家加入手写期望。旧组合入口可在切换前继续调用已提取的单端点函数，新定义始终只绑定单次执行。先测传输，需运行目录的选择、故障与计费断言放到 24–27、47 重跑。 |
| 15–23 | 新解析器先从 `config/resolve.py` 直接验证。任务 15–18 分别调用纯声明、连接与引用函数，任务 19 走完整配置。先在 `tests/support/instance_config.py` 定义最小合成配置，旧测试共用的 helper 随其调用者成组迁移。 |
| 24–36 | 用已验证的绑定结果直接调用计划器和调度器。已有受控 provider 或 stage 可替代外部依赖。真实编排、磁盘和套接字分别在 37、46–47 复测，不需要提前接通生产入口。 |
| 37–41 | 先测试新装配、命令解析函数、工具 schema 及客户端。旧外部入口继续使用基线语法，直到最后一次接线。 |
| 42–47 | 这是一次公开切换。先在基线入口运行 46、47 的首个红灯，再逐项实现 42–45 的模板、示例和测试工具。依赖同一模板的下载器、文档断言、实测 helper 和夹具同批更新。若一处替换使另一处必须同步，先执行相应任务的红灯，再一并完成这些最小改动。所有关联任务第 4、5 步都须在同一切换结果上通过，不能为中间版本添加宽松解析、跳过或预期失败。 |
| 48 | 先确认所有更新进入候选提交，再从干净源码生成分发包。基准脚本中会阻断前面测试的直接导入随端点一起迁移，本任务作最终核查。 |

输入选择中的 K 指逐项去掉首尾空白后用单空格连接的关键词，Q 指原问题。基线 `search_request.py:64-84` 和 `docs/public-interface.md:23-45` 会去掉问题首尾空白。任务 20 按 A §3.4 的“原始问题”保留 Q 首尾字符，纯空白仍拒绝，任务 44 在迁移说明中列出这处差异。不要翻译、重写或自动补全输入。

## 第一阶段　实例契约和 40 家 Native

### Task 1: 把实例键与执行数据移入 contracts

**Files:**

- Move / retire: `src/agent_search_gateway/models.py:16-189`、`src/agent_search_gateway/providers/contracts.py:15-220`、`src/agent_search_gateway/providers/search_inputs.py:11-53`、`src/agent_search_gateway/provider_options.py:11-447`
- Create: `src/agent_search_gateway/contracts/__init__.py`、`src/agent_search_gateway/contracts/instances.py`、`src/agent_search_gateway/contracts/execution.py`、`src/agent_search_gateway/contracts/results.py`、`src/agent_search_gateway/contracts/options.py`、`src/agent_search_gateway/contracts/inputs.py`
- Test: `tests/unit/test_provider_options.py`、`tests/unit/test_search_request_selectors.py`
- Test: `tests/unit/test_instance_contracts.py`（新建）

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_same_provider_keeps_two_exact_instance_keys`。构造同一家下 `deep.v1:CN`、`Deep.v1:CN` 和另一家同名实例，写入映射，按两个完整字段取回。重复相同键只命中原项，三者各自可哈希且不可变。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/unit/test_instance_contracts.py::test_same_provider_keeps_two_exact_instance_keys
```

预期失败，基线只有按接口标识的 SearchKey，不能从契约构造这三个独立实例键。

- [ ] **Step 3: 实现最小改动**

```text
定义 frozen、slots 的 InstanceKey(provider, instance)，保留两个字符串
将公共能力、命中对象、LLMInvocation、AgentInvocation 和租约协议按分工表移出聚合模块
将 SearchInputs、BoundSearch 与纯绑定器移入 inputs，保持 terms、question、keywords 三种信息
将 strict_json_loads、OperationPolicy、PreparedOptions 与合并函数下沉，避免依赖来源实现
保留旧请求类型到任务 20，剩余状态按任务 2、29 迁移，暂不改变外部解码
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/unit/test_instance_contracts.py tests/unit/test_provider_options.py tests/unit/test_search_request_selectors.py
```

预期两轮通过。点号、冒号和大小写原样往返。补测不可变键、同键哈希和嵌套值隔离，保留结果序列化契约。

- [ ] **Step 5: 绿灯后重构**

统一在契约层引用同一类型，清除重复别名。检查类型注解和 TYPE_CHECKING 的反向依赖。再次执行第 4 步原命令，预期全部通过。

### Task 2: 移动共享资源、存储和可观测性代码并守住导入方向

**Files:**

- Create: `src/agent_search_gateway/credentials/__init__.py`、`src/agent_search_gateway/credentials/pool.py`、`src/agent_search_gateway/credentials/quota.py`、`src/agent_search_gateway/credentials/rate_limit.py`、`src/agent_search_gateway/credentials/retry.py`、`src/agent_search_gateway/storage/__init__.py`、`src/agent_search_gateway/storage/url_store.py`、`src/agent_search_gateway/storage/result_writer.py`、`src/agent_search_gateway/storage/paths.py`、`src/agent_search_gateway/observability/__init__.py`、`src/agent_search_gateway/observability/context.py`、`src/agent_search_gateway/observability/logging.py`、`src/agent_search_gateway/observability/redaction.py`、`src/agent_search_gateway/observability/diagnostics.py`、`src/agent_search_gateway/observability/body_preview.py`、`src/agent_search_gateway/observability/request_ids.py`
- Move / retire: `src/agent_search_gateway/credential_pool.py:22-277`、`src/agent_search_gateway/quota.py:6-62`、`src/agent_search_gateway/rate_limit.py:19-189`、`src/agent_search_gateway/retry.py`、`src/agent_search_gateway/observability.py:27-820`、`src/agent_search_gateway/body_preview.py`、`src/agent_search_gateway/providers/diagnostics.py`、`src/agent_search_gateway/request_ids.py`、`src/agent_search_gateway/url_store.py`、`src/agent_search_gateway/result_writer.py`、`src/agent_search_gateway/paths.py`
- Modify: `src/agent_search_gateway/concurrency.py`、`src/agent_search_gateway/providers/http.py:17-41`、`src/agent_search_gateway/config.py:8-28`、`src/agent_search_gateway/provider_config.py:49-78`
- Test: `tests/unit/test_package_metadata.py`、`tests/unit/test_paths.py`、`tests/scripts/test_benchmark_response_decoding.py`
- Test: `tests/unit/test_package_layout.py`（新建）

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_storage_and_credentials_import_without_provider_bootstrap`。从仓库根检查分工表中的底层包，使用独立解释器导入 URLStore、CredentialPool、RateGate 和日志模块，检查模块来源与副作用。用 AST 解析绝对及相对导入，包含类型分支。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/unit/test_package_layout.py::test_storage_and_credentials_import_without_provider_bootstrap
```

预期失败，底层仍散在包根，旧 rate_limit 对配置类型的依赖会牵出注册和运行时。

- [ ] **Step 3: 实现最小改动**

```text
按文件分工表一次移动一个依赖闭包，先下沉 RetryPolicy、ResolvedRatePolicy 和窗口类型
把 URLStatus 和 URLRecord 归入 storage/url_store.py，FetchOutcome 留给 fetch
将日志上下文、格式化、脱敏、预览及凭据身份拆开，保留现有导出及触发顺序
替换所有直接引用和 monkeypatch 目标，验证导入不创建 HTTP 客户端、进程和目录
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/unit/test_package_layout.py tests/runtime/test_rate_gate.py tests/unit/test_url_store.py tests/unit/test_result_writer.py tests/observability
```

预期两轮通过。保留 direct SSL、并发、限流、路径和 DEBUG 行为。验证同名 .py 与包目录互斥，基础包可在未装 MCP SDK 时导入。

- [ ] **Step 5: 绿灯后重构**

消除只做别名的反向导入。档案路径和真实 HTTP 执行器继续由原契约约束。再次执行第 4 步原命令，预期全部通过。

### Task 3: 建立显式定义表，用 Tavily 走通 Search 与 Extract

**Files:**

- Move: `src/agent_search_gateway/providers/web/common.py`、`src/agent_search_gateway/providers/academic/common.py`
- Read: `src/agent_search_gateway/providers/registry.py:19-71`、`src/agent_search_gateway/providers/catalog.py:26-75`、`src/agent_search_gateway/providers/academic/registry.py:17-106`、`src/agent_search_gateway/providers/defaults.py:42-56`
- Create: `src/agent_search_gateway/providers/native/__init__.py`、`src/agent_search_gateway/providers/native/registry.py`、`src/agent_search_gateway/providers/native/web_common.py`、`src/agent_search_gateway/providers/native/paper_common.py`、`src/agent_search_gateway/providers/native/tavily/common.py`、`tests/support/endpoint_cases.py`
- Modify: `src/agent_search_gateway/contracts/instances.py`、`src/agent_search_gateway/providers/web/tavily.py:68-203`
- Move / create / test: 逐行执行上文 Native 文件对照表第 3 组的旧适配器、目标包及测试文件。
- Test: `tests/providers/test_registry.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_tavily_exposes_only_search_and_extract`。从独立期望表取 Tavily，检查显式定义只含 `search → web` 和 `extract → fetch`。通过工厂和本地传输分别执行一次，断言路径、载荷及结果类别。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/providers/test_registry.py::test_tavily_exposes_only_search_and_extract
```

预期失败，当前注册只给出能力布尔值和一个工厂，无法按两个端点独立解析和调用。

- [ ] **Step 3: 实现最小改动**

```text
实现 ProviderDefinition、EndpointDefinition 和按 interface 的绑定，保留认证、连接键和传输约束
由 builtin_definitions 显式逐条装入有序只读表，插入前拒绝重名及不在支持集内的默认接口
tavily.search 绑定 prefer_question，POST /search 保护 query 和 queries，返回 KeywordSearchHit
tavily.extract POST /extract 固定单元素 urls，匹配规范化目标后返回原正文
两者复用认证和注入的执行器，__init__.py 显式导出 DEFINITION
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/providers/test_registry.py tests/providers/web/test_tavily.py tests/providers/academic/test_registry_defaults.py
```

预期两轮通过。补测未知 research、重复提供商与端点、空能力、错误默认、冲突注册、修改源映射、无效容器和部分坏记录。以测试注入的陌生名称检查注册可扩展性。

- [ ] **Step 5: 绿灯后重构**

把 HTTP 校验、候选过滤与论文映射从两处 common 分离。保持注册阶段纯本地，禁止运行时扫描包。再次执行第 4 步原命令，预期全部通过。

### Task 4: 将知乎站内与全网查询分成两个独立 GET

**Files:**

- Modify: `src/agent_search_gateway/providers/web/zhihu.py:47-271`、`src/agent_search_gateway/providers/native/registry.py`、`src/agent_search_gateway/contracts/options.py`、`tests/support/endpoint_cases.py`
- Create: `src/agent_search_gateway/providers/native/zhihu/common.py`
- Read: `tests/fixtures/providers/zhihu/zhihu_search.json`、`tests/fixtures/providers/zhihu/global_search.json`
- Move / create / test: 逐行执行上文 Native 文件对照表第 4 组的旧适配器、目标包及测试文件。
- Test: `tests/providers/web/test_zhihu.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_site_endpoint_sends_only_the_keyword_query`。给不同的 K、Q，只执行 `zhihu_search`，覆盖 `Count=5`。核对一次 GET、精确路径、`Query=K` 和结果，无全网请求。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/providers/web/test_zhihu.py::test_site_endpoint_sends_only_the_keyword_query
```

预期失败，旧 search 同时创建两项任务，且依赖分支包装和 branch_queries。

- [ ] **Step 3: 实现最小改动**

```text
站内绑定 prefer_terms，全网绑定 prefer_question，各用本端点根对象和 Query 保护
共用认证、逐次时间戳及 Code/Data.Items 解码，构造 /api/v1/content/ 加固定端点名
独立校验编码长度和静态查询键，移除新路径中的双发、跨分支参数及合并
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/providers/web/test_zhihu.py tests/providers/test_provider_options.py
```

预期两轮通过。先用端点工厂验证单发，任务 27 和 47 在调度与验收层分别验证只开站内、只开全网、两者均开、均开但点名，输入充分且无重试时为 1、1、2、1。单输入可回退，保留每端点坏行过滤，旧包装失败。

- [ ] **Step 5: 绿灯后重构**

最后一个调用者迁走时删除 `PreparedOptions.branch_queries` 和组合入口。共享的请求函数只接受固定操作名。再次执行第 4 步原命令，预期全部通过。

### Task 5: 拆分千帆两种请求体和响应容器

**Files:**

- Modify: `src/agent_search_gateway/providers/web/baiduqianfan.py:39-323`、`src/agent_search_gateway/providers/native/registry.py`、`tests/support/endpoint_cases.py`
- Create: `src/agent_search_gateway/providers/native/baiduqianfan/common.py`
- Read: `tests/fixtures/providers/baiduqianfan/web_success.json`、`tests/fixtures/providers/baiduqianfan/agentic_card_only.json`
- Move / create / test: 逐行执行上文 Native 文件对照表第 5 组的旧适配器、目标包及测试文件。
- Test: `tests/providers/web/test_baiduqianfan.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_agentic_endpoint_never_posts_web_messages`。同时提供 K 与 Q，单选 `agentic_search` 并设置 count，返回仅卡片样例。断言一次 POST，query 为 Q，不带 messages，结果是合法空批次。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/providers/web/test_baiduqianfan.py::test_agentic_endpoint_never_posts_web_messages
```

预期失败，原入口会同时请求 web_search，且根对象不能独立接收 count。

- [ ] **Step 3: 实现最小改动**

```text
各自采用 prefer_question，沿用 /v2/ai_search/ 下的两个固定路径
web_search 固定 user messages 和 search_source=baidu_search_v2，解析 references
agentic_search 固定 query，分别解析网页、图像、视频，保持卡片与空容器规则
共用认证、业务错误和限流诊断，保护查询、stream、search_source 和响应格式
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/providers/web/test_baiduqianfan.py tests/providers/test_provider_options.py
```

预期两轮通过。同样覆盖 1、1、2、1 和旧包装拒绝。多媒体、null 卡片、业务失败、单端点超时与另一个成功空批次分别有断言。

- [ ] **Step 5: 绿灯后重构**

复用诊断与计数工具，保留每个适配器自己的顶层容器验证。再次执行第 4 步原命令，预期全部通过。

### Task 6: 将 alphaXiv 的发现、查找和取文分别绑定

**Files:**

- Move / retire: `src/agent_search_gateway/providers/_alphaxiv_mcp.py`、`src/agent_search_gateway/providers/_alphaxiv_url.py`
- Modify: `src/agent_search_gateway/providers/academic/alphaxiv.py:85-328`、`src/agent_search_gateway/providers/web/alphaxiv.py:17-64`、`src/agent_search_gateway/providers/native/registry.py`、`tests/support/alphaxiv.py`、`tests/support/endpoint_cases.py`
- Create: `src/agent_search_gateway/providers/native/alphaxiv/transport.py`、`src/agent_search_gateway/providers/native/alphaxiv/urls.py`、`src/agent_search_gateway/providers/native/alphaxiv/common.py`
- Move / create / test: 逐行执行上文 Native 文件对照表第 6 组的旧适配器、目标包及测试文件。
- Test: `tests/providers/academic/test_alphaxiv.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_lookup_with_both_inputs_calls_only_lookup_paper`。用带引号、多空格的关键词和不同问题，只给 lookup 配置，记录实际 MCP 工具名和 arguments。只见 `lookup_paper` 和拼接后的 query，不要求 difficulty。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/providers/academic/test_alphaxiv.py::test_lookup_with_both_inputs_calls_only_lookup_paper
```

预期失败，旧实现检查发现参数，两种输入齐备时会调用两个工具。

- [ ] **Step 3: 实现最小改动**

```text
lookup_paper 仅消费关键词，拒绝发现参数。discover_papers 缺关键词或问题即跳过
只在发现端点检查 difficulty 为 1 至 10 的非布尔数、prioritize 枚举及日期区间，保护 MCP 控制字段，发送关键词列表及 Q
保留各自的无命中约定，共用解析和论文映射，取消时只清理已启动的调用
get_paper_content 沿用 paper_id URL 谓词，固定 fullText=true，拒绝改写目标和工具
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/providers/academic/test_alphaxiv.py tests/providers/web/test_alphaxiv.py tests/providers/test_alphaxiv_mcp.py
```

预期两轮通过。两搜索端点按发现、查找排列并验证 1、1、2、1，握手另计。缺问题只查找，只有问题均跳过。普通网页零取文，论文 URL 一次取文，保留空正文和找不到论文的失败。

- [ ] **Step 5: 绿灯后重构**

去掉 `_combined` 的新路径依赖，传输与 URL 识别只保留一份。再次执行第 4 步原命令，预期全部通过。

### Task 7: 同一端点按接口使用不同载荷与解析器

**Files:**

- Modify: `src/agent_search_gateway/providers/native/registry.py`、`tests/support/endpoint_cases.py`
- Read: `src/agent_search_gateway/providers/web/valyu.py:59-183`、`src/agent_search_gateway/providers/academic/valyu.py:53-106`、`src/agent_search_gateway/providers/web/brightdata.py:96-152`、`src/agent_search_gateway/providers/web/zenrows.py:99-142`
- Test: `tests/acceptance/test_nimble_context_valyu.py`、`tests/providers/web/test_zenrows_decodo_redaction.py`
- Move / create / test: 逐行执行上文 Native 文件对照表第 7 组的旧适配器、目标包及测试文件。
- Test: `tests/providers/test_registry.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_valyu_search_uses_two_bindings_in_one_endpoint`。在同一 Valyu search 定义取默认和 academic 绑定，用 K、Q 请求并返回相应样本。比较两个载荷、响应类型以及拒绝覆盖的数据源字段。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/providers/test_registry.py::test_valyu_search_uses_two_bindings_in_one_endpoint
```

预期失败，Web 与 Academic 由两套注册提供，缺少同一端点的默认选择及完整绑定。

- [ ] **Step 3: 实现最小改动**

```text
valyu.search 默认 web，两个绑定都优先 K，固定 search_type=web 或 proprietary 加 included_sources=["academic"]
contents 独立取文。Bright Data request 默认 web，分别使用 search_zone、fetch_zone 及相应目标
ZenRows scrape 默认 fetch，按接口构建搜索 URL 或正文目标，保留 mode、代理控制、编码预算及预览限制
按绑定选择解析器，异常响应不能切换另一功能重解释
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/providers/test_registry.py tests/providers/web/test_valyu.py tests/providers/academic/test_valyu.py tests/providers/web/test_brightdata.py tests/providers/web/test_zenrows.py
```

预期两轮通过。分别测试三家省略及显式 interface、同端点两不同名实例、禁改目标和错误容器。每个端点只有一个实现文件。

- [ ] **Step 5: 绿灯后重构**

提取同一提供商的共用认证和请求构造，核心业务不写名称分支。再次执行第 4 步原命令，预期全部通过。

### Task 8: 按生效选项绑定 Linkup、Parallel 和 TinyFish

**Files:**

- Modify: `src/agent_search_gateway/providers/native/registry.py`、`tests/support/endpoint_cases.py`
- Read: `src/agent_search_gateway/providers/web/linkup.py:49-74`、`src/agent_search_gateway/providers/web/parallel.py:95-136`、`src/agent_search_gateway/providers/web/tinyfish.py:51-137`
- Test: `tests/providers/test_search_inputs.py`
- Move / create / test: 逐行执行上文 Native 文件对照表第 8 组的旧适配器、目标包及测试文件。
- Test: `tests/providers/web/test_linkup.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_endpoint_binds_question_after_depth_override`。在同一 Linkup search 定义上使用 fast 默认，输入只有 Q。本次覆盖为 deep 时可生成查询，移除覆盖再次绑定应跳过。比较入参快照。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/providers/web/test_linkup.py::test_endpoint_binds_question_after_depth_override
```

预期失败，旧入口只按提供商选取绑定器，无法从新端点注册取得该策略。

- [ ] **Step 3: 实现最小改动**

```text
flash、fast 要求 K，standard、deep 优先 Q，depth 从本次合并结果读取
Parallel 必须有 K，保留 search_queries 与可用的 distinct_goal，显式 objective 优先
TinyFish 用 K 或 Q，显式 purpose 或静态同名参数优先，保留长度限制与双地址
新绑定器只返回 BoundSearch 或缺输入标记，取文沿用相应独立策略
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/providers/web/test_linkup.py tests/providers/web/test_parallel.py tests/providers/web/test_tinyfish.py tests/providers/test_search_inputs.py
```

预期两轮通过。逐测相同文本、受保护字段、可选上下文过长和显式字段超限。适用时只允许省略自动添加的上下文。验证双地址缺失时的配置失败。

- [ ] **Step 5: 绿灯后重构**

把纯输入选择与发送分开，沿用 `prefer_terms`、`prefer_question`、`require_terms`。再次执行第 4 步原命令，预期全部通过。

### Task 9: 把凭据选择的传输留在提供商包内

**Files:**

- Modify: `src/agent_search_gateway/providers/native/registry.py`、`tests/support/endpoint_cases.py`
- Move / retire: `src/agent_search_gateway/providers/web/_deepseek_vercel.py`、`src/agent_search_gateway/providers/web/_youcom_mcp.py`
- Create: `src/agent_search_gateway/providers/native/deepseek/vercel.py`、`src/agent_search_gateway/providers/native/youcom/mcp.py`
- Test: `tests/providers/web/test_deepseek_vercel.py`、`tests/acceptance/test_deepseek_vercel.py`
- Move / create / test: 逐行执行上文 Native 文件对照表第 9 组的旧适配器、目标包及测试文件。
- Test: `tests/providers/web/test_youcom.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_one_search_endpoint_supports_rest_and_free_mcp`。为同一搜索定义准备 REST 和匿名 MCP 成员。通过各自的受控传输取回同一类命中，检查真实请求体、工具名和传输数量。切换成员后端点和实例身份不变。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/providers/web/test_youcom.py::test_one_search_endpoint_supports_rest_and_free_mcp
```

预期失败，注册尚未提供一个带成员传输策略的具名端点。

- [ ] **Step 3: 实现最小改动**

```text
保留 You.com 按地址和是否有 Key 分类、MCP 控制名保护、SSE 与结构化结果
DeepSeek 复用直连或 Vercel 的判别与内部回退，优先 K，按既有条件添加 ori_question
Apify 的 web_search 和 web_fetch 组装各自地址和限制，凭据仍在同一提供商
保留成员内辅助请求、诊断、限额及超时，禁止为备用传输注册可选实例
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/providers/web/test_youcom.py tests/providers/web/test_deepseek.py tests/providers/web/test_deepseek_vercel.py tests/providers/web/test_apify.py
```

预期两轮通过。REST、免费 MCP、直连、Vercel、Apify 双地址和不兼容控制名均有独立路径。只要一个可用成员拒绝覆盖，就不能开始发送。

- [ ] **Step 5: 绿灯后重构**

共享仅在本包内的传输助手。检查 CLI 基础安装不会因出站 MCP 客户端引入可选 SDK。再次执行第 4 步原命令，预期全部通过。

### Task 10: 按端点迁移其余论文来源和唯一 OA 解析器

**Files:**

- Modify: `src/agent_search_gateway/providers/native/registry.py`、`tests/support/endpoint_cases.py`
- Read: `src/agent_search_gateway/providers/academic/defaults.py:24-119`、`src/agent_search_gateway/providers/academic/common.py`
- Modify: `tests/providers/academic/test_registry_defaults.py`
- Move / create / test: 逐行执行上文 Native 文件对照表第 10 组的旧适配器、目标包及测试文件。
- Test: `tests/providers/academic/test_registry_defaults.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_arxiv_query_requires_terms_and_preserves_query_fields`。从 arxiv.query 定义绑定仅问题与含引号的关键词。前者跳过，后者保留 ti/abs 表达式。用现有 XML 样本断言编号和地址。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/providers/academic/test_registry_defaults.py::test_arxiv_query_requires_terms_and_preserves_query_fields
```

预期失败，独立注册中尚无保留 query_fields 的 query 端点。

- [ ] **Step 3: 实现最小改动**

```text
迁移 arXiv 的关键词表达式生成和不可表示时的局部失败
Semantic Scholar、OpenAlex、dblp 优先 K，保留各自字段、可选身份和 dblp v1 XML
Crossref 与 CORE 优先 Q，保留 contact、分页和命中筛选
Unpaywall doi 只绑定 resolve，沿用必需联系信息、默认参数验证、无匹配和异常的区别
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/providers/academic tests/academic
```

预期两轮通过。逐项保留 Semantic Scholar 的可选认证、OpenAlex 的必需认证和可选联系信息、Crossref 的可选联系信息、CORE 的必需认证与 dblp 的匿名规则。每个定义检查认证和 contact 必需性、HTTPS 约束、命中、空响应、坏行、畸形顶层、无 OA 和超时。保持原来源名、DOI、日期和外链。

- [ ] **Step 5: 绿灯后重构**

将共用学术字段校验收回 paper_common，纯论文规范化保留在 academic。再次执行第 4 步原命令，预期全部通过。

### Task 11: 迁移通用搜索与正文端点并保留异常样本

**Files:**

- Modify: `src/agent_search_gateway/providers/native/registry.py`、`tests/support/endpoint_cases.py`
- Move / retire: `src/agent_search_gateway/providers/web/_firecrawl_pdf.py`、`src/agent_search_gateway/providers/web/_json_projection.py`
- Create: `src/agent_search_gateway/providers/native/firecrawl/pdf.py`、`src/agent_search_gateway/providers/native/json_projection.py`
- Test: `tests/providers/web/test_search_result_tolerance.py`、`tests/providers/test_provider_response_decoding.py`
- Move / create / test: 逐行执行上文 Native 文件对照表第 11 组的旧适配器、目标包及测试文件。
- Test: `tests/providers/web/test_firecrawl.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_scrape_binding_preserves_pdf_and_target_rules`。向 Firecrawl 的 scrape 绑定提供 PDF 样本与独立 parsers 覆盖。检查只发一次取文、目标与正文解析，下一次 search 不继承取文参数。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/providers/web/test_firecrawl.py::test_scrape_binding_preserves_pdf_and_target_rules
```

预期失败，旧工厂以整家提供商为入口，缺少独立 scrape 绑定。

- [ ] **Step 3: 实现最小改动**

```text
逐行移动本组端点，保留 Firecrawl PDF、Exa contents 及 Epochal 内容解析
保留 AnySearch 与 Brave 仅搜索，按原请求方法、字段和鉴权装配
Decodo search 继续支持两种结果容器和多段摘要，scrape 独立处理正文
为每一项登记原 policy、工厂、候选计数和坏记录边界
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/providers/web/test_firecrawl.py tests/providers/web/test_exa.py tests/providers/web/test_epochal.py tests/providers/web/test_decodo.py tests/providers/web/test_anysearch.py tests/providers/web/test_brave.py
```

预期两轮通过。每家重放成功、空、部分坏行、失败样例和相应选项测试。搜索不隐式触发取文。返回正文候选的端点保留原字段。

- [ ] **Step 5: 绿灯后重构**

只将跨包共享的 JSON 逻辑移动到 json_projection，保持其他专用解析局部化。再次执行第 4 步原命令，预期全部通过。

### Task 12: 保留代理目标保护和单功能服务的边界

**Files:**

- Modify: `src/agent_search_gateway/providers/native/registry.py`、`tests/support/endpoint_cases.py`
- Read: `src/agent_search_gateway/providers/web/common.py:24-59`、`src/agent_search_gateway/providers/http.py:43-92`、`tests/support/provider_option_cases.py:194-265`
- Test: `tests/providers/test_provider_options.py`
- Move / create / test: 逐行执行上文 Native 文件对照表第 12 组的旧适配器、目标包及测试文件。
- Test: `tests/providers/web/test_scrape_do.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_google_search_rejects_overridden_destination`。取 `scrape_do.google_search` 绑定，向其注入改写目标的参数。受控 HTTP 记录必须为空，合法查询仍按原格式编码。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/providers/web/test_scrape_do.py::test_google_search_rejects_overridden_destination
```

预期失败，对应的逻辑端点及其保护策略尚未登记。

- [ ] **Step 3: 实现最小改动**

```text
分别保留 Scrape.do、ScraperAPI、Scrapingdog、ScrapeGraphAI 的目标构造和正文解析
将代理控制字段、目标域和静态查询键保护随原策略移动
SerpApi 只登记 search，ScrapingAnt 只登记 markdown，Jina 只登记 reader 并沿用匿名策略
保留特定方法、结果过滤、认证位置、query 编码上限和日志屏蔽
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/providers/web/test_scrape_do.py tests/providers/web/test_scraperapi.py tests/providers/web/test_scrapingdog.py tests/providers/web/test_scrapegraphai.py tests/providers/web/test_serpapi.py tests/providers/web/test_scrapingant.py tests/providers/web/test_jina.py
```

预期两轮通过。逐项检查仅单功能服务没有伪造的另一能力。原来只出现在费用附录的两家仍有独立模块、注册与测试。

- [ ] **Step 5: 绿灯后重构**

合并重复的无副作用 URL 构造检查，保留特定提供商的编码细节。再次执行第 4 步原命令，预期全部通过。

### Task 13: 完成其余内置端点及匿名实例地址规则

**Files:**

- Modify: `src/agent_search_gateway/providers/native/registry.py`、`tests/support/endpoint_cases.py`
- Read: `src/agent_search_gateway/providers/defaults.py:227-389`、`src/agent_search_gateway/provider_config.py:823-846`
- Test: `tests/doctor/test_open_websearch_health.py`、`tests/providers/test_registry.py`
- Move / create / test: 逐行执行上文 Native 文件对照表第 13 组的旧适配器、目标包及测试文件。
- Test: `tests/providers/web/test_open_websearch.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_fetch_web_binding_does_not_inherit_engine_options`。为 open_websearch 的 search 设 engines，执行 fetch_web，断言只向给定本地服务取文，载荷不含引擎选项，未引入认证要求。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/providers/web/test_open_websearch.py::test_fetch_web_binding_does_not_inherit_engine_options
```

预期失败，原注册无法提供 fetch_web 的独立策略与默认值。

- [ ] **Step 3: 实现最小改动**

```text
分别迁移 open_websearch 的搜索、取文和服务地址元数据，保留引擎部分失败规则
按表迁移 Context.dev、豆包、Keenable、Nimble，区分 search 与取文的载荷和响应字段
LangSearch、元宝仅提供原搜索能力，保留元宝 Query 大小写和业务错误分类
登记每家的必填与可选地址、参数保护和解析规则
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/providers/web/test_open_websearch.py tests/providers/web/test_context_dev.py tests/providers/web/test_doubao.py tests/providers/web/test_keenable.py tests/providers/web/test_langsearch.py tests/providers/web/test_nimble.py tests/providers/web/test_yuanbao.py
```

预期两轮通过。以各家的样本检查请求格式、合法空容器、缺字段及部分成功。启动不调用健康端点。

- [ ] **Step 5: 绿灯后重构**

检查注册清单每家只引用一次，移除多余的跨提供商导入。再次执行第 4 步原命令，预期全部通过。

### Task 14: 用 68 个完整身份和 123 个输入格封住登记遗漏

**Files:**

- Test: `tests/providers/test_search_inputs.py`、`tests/runtime/test_provider_options.py`
- Modify: `tests/support/provider_option_cases.py:24-102`、`tests/support/provider_option_cases.py:266-1933`、`tests/support/search_input_cases.py:25-228`、`tests/support/provider_option_examples.py:29-185`、`tests/support/endpoint_cases.py`、`tests/providers/test_registry.py:364-471`、`tests/providers/test_provider_options.py`、`src/agent_search_gateway/providers/native/registry.py`
- Read: `src/agent_search_gateway/providers/academic/defaults.py`、`src/agent_search_gateway/providers/defaults.py`
- Test: `tests/providers/test_search_input_matrix.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_three_inputs_cover_each_native_search_binding_once`。将 `CaseKey` 改为 `(provider, endpoint, interface)`，手写 A §3.2 的完整集合。先检查原矩阵与独立表的差集，再加一个缺失的输入格。多功能端点逐接口比较。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/providers/test_search_input_matrix.py::test_three_inputs_cover_each_native_search_binding_once
```

预期失败，旧断言把 38 个搜索注册映射为 114 格，三家组合行无法分别核对两个端点。

- [ ] **Step 3: 实现最小改动**

```text
先保留原请求样本，分离知乎两组 Count、千帆 edition 与 count、alphaXiv lookup 与 discovery
改写 _case_key 和消费者，插入前检查重复，比较手写集合、操作样本和显式注册三方相等
对每个 web/academic 身份分别传 K、Q、K+Q，断言绑定、方法、地址、参数、响应类型与业务发送数
记录跳过为零次，单独计握手、辅助传输、重试及深度变体，按端点修正不一致之处
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/providers/test_search_input_matrix.py tests/providers/test_registry.py tests/providers/test_provider_options.py tests/providers/test_search_inputs.py
```

预期两轮通过。40 家、65 个不同端点、32 web、9 academic、26 fetch、1 resolve。41×3 恰好 123 个基础格。额外覆盖同文、连续空格、引号、非 ASCII、保留字符、编码临界与超限。不能用总数替代集合相等。

- [ ] **Step 5: 绿灯后重构**

去除旧双载荷期望类型，手写样例与生产注册相互独立。再次执行第 4 步原命令，预期全部通过。

## 第二阶段　声明、引用、请求与资源

### Task 15: 解析 Native 数组表并在禁用项中检查重名

**Files:**

- Move / retire: `src/agent_search_gateway/config.py:42-138`、`src/agent_search_gateway/provider_config.py:117-167`、`src/agent_search_gateway/provider_config.py:500-664`
- Create: `src/agent_search_gateway/config/__init__.py`、`src/agent_search_gateway/config/loader.py`、`src/agent_search_gateway/config/declarations.py`、`src/agent_search_gateway/config/migration.py`、`tests/support/instance_config.py`
- Test: `tests/unit/test_config_web_providers.py`、`tests/unit/test_config_academic_providers.py`、`tests/unit/test_config_provider_options.py`
- Test: `tests/unit/test_unified_provider_config.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_disabled_explicit_name_collides_with_implicit_endpoint_name`。用 tomllib 解析两个 Tavily 表。search 省略 name，禁用的 extract 显式取名 search。断言 `config_error` 同时定位 `providers.tavily.search[0]` 和 `providers.tavily.extract[0]`，配置字节保持不变。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/unit/test_unified_provider_config.py::test_disabled_explicit_name_collides_with_implicit_endpoint_name
```

预期失败，基线把整个端点数组视为未知键，不能报告两个来源下标。

- [ ] **Step 3: 实现最小改动**

```text
先检查旧根表、旧功能表、点号 enabled、组合分支包装与字段误嵌，再按原提供商顺序判定 kind、保留名和表的实际形状，连接字段与能力字段分开
遍历 tomllib 返回的端点键顺序及各自数组行。只接受已登记端点和该行允许的键
name 缺省取端点，interface 缺省取注册默认，enabled 只接受 bool 且缺省 false
为每行建精确 InstanceKey 和到原始路径的索引，在过滤前检查重名、类型、策略与已给字段
启用后才检查必填默认，保留声明顺序、独立默认值副本和定义中的绑定引用
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/unit/test_unified_provider_config.py tests/unit/test_config_web_providers.py tests/unit/test_config_academic_providers.py tests/unit/test_config_provider_options.py
```

预期两轮通过。覆盖两行均省略、跨端点/接口/禁用重名、大小写不同、标点名、其他提供商同名、空白、未知端点、受保护值、凭据误嵌及 Native model。Linkup 必需 depth，只有 discovery 必需 difficulty。未启用合法空缺可保留。

- [ ] **Step 5: 绿灯后重构**

把安全路径、已知旧字段的修复建议放入 migration。`[providers.doubao.fetch]` 给迁移指引，`[[providers.doubao.fetch]]` 成功。再次执行第 4 步原命令，预期全部通过。

### Task 16: 从 LLM 与 Agent 实例取得固定模型

**Files:**

- Modify: `src/agent_search_gateway/config/declarations.py`、`src/agent_search_gateway/providers/llm/options.py:31-114`、`src/agent_search_gateway/providers/agent/options.py:9-43`、`src/agent_search_gateway/provider_config.py:368-415`、`src/agent_search_gateway/provider_config.py:542-593`
- Test: `tests/unit/test_config_agent.py`、`tests/providers/llm/test_options.py`、`tests/unit/test_unified_provider_config.py:214-433`
- Test: `tests/unit/test_config_llm.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_same_model_has_separate_search_and_processing_defaults`。同一别名的 instances 分别声明 web 和 processing，模型相同、参数不同。检查缺省名称依最终接口生成，改变一个请求副本不影响另一个实例。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/unit/test_config_llm.py::test_same_model_has_separate_search_and_processing_defaults
```

预期失败，旧声明只识别功能表，没有实例数组和 processing 身份。

- [ ] **Step 3: 实现最小改动**

```text
保留内置名称、类型与自定义 LLM 名约束，协议和 api_endpoint 留在提供商
按数组顺序解析，省略 interface 取 web，省略 name 取最终接口，共用任务 15 的唯一性检查
LLM 的 web、academic、fetch、processing 启用时要求非空模型和协议必需默认
Agent 仅支持三个公开接口。安全校验已给模型、command、pass_env、超时、容量，禁止 extra_body
将协议约束用于配置和调用，各阶段的模型来自绑定结果
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/unit/test_config_llm.py tests/unit/test_config_agent.py tests/providers/llm/test_options.py tests/unit/test_unified_provider_config.py
```

预期两轮通过。分别测 OpenAI Chat Completions、Responses、Anthropic Messages、Gemini Interactions 的保留字段、布尔控制与 Anthropic 正整数 max_tokens。Agent 省略模型允许，危险 argv、processing 和空 extra_body 仍拒绝。重复默认 web 报两处。

- [ ] **Step 5: 绿灯后重构**

配置层只调用无 I/O 校验。任务 26 清除请求级模型覆盖路径时同步调整调用者与隐私标志，保持既有保密效果。再次执行第 4 步原命令，预期全部通过。

### Task 17: 每个凭据都要接受每个生效实例的选项

**Files:**

- Move / retire: `src/agent_search_gateway/provider_config.py:168-367`、`src/agent_search_gateway/provider_config.py:479-499`、`src/agent_search_gateway/provider_config.py:690-934`
- Create: `src/agent_search_gateway/config/connections.py`
- Modify: `src/agent_search_gateway/credentials/quota.py`、`src/agent_search_gateway/contracts/options.py`
- Test: `tests/unit/test_quota_identity.py`、`tests/unit/test_config_provider_options.py`、`tests/runtime/test_provider_proxy.py`
- Test: `tests/unit/test_unified_provider_config.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_second_member_query_key_invalidates_only_the_named_declaration`。两成员的静态 URL 只有第二个含已编码的保留查询键。两个同端点实例中第二个与该键冲突。断言整体配置失败，安全消息指向实例与成员下标，无客户端分配。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/unit/test_unified_provider_config.py::test_second_member_query_key_invalidates_only_the_named_declaration
```

预期失败，旧 `_bind_interfaces` 以接口索引，不能定位第二套配置及其冲突成员。

- [ ] **Step 3: 实现最小改动**

```text
逐提供商解析一次 credentials、use_proxy、credential_strategy、窗口与并发限制
按启用绑定核对成员认证、contact、双地址、Bright Data 分区、URL 及工厂允许的关键字
对每个实例逐成员检查静态查询键、传输约束、OA 默认及生效字段组合，合并保护键集合
以实际 Key 或原匿名身份匹配 QuotaIndex，同身份限额必须一致，finally 清除临时索引
禁用提供商仍检查显式字段，延后解析必需环境值，不建资源
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/unit/test_unified_provider_config.py tests/unit/test_quota_identity.py tests/unit/test_config_provider_options.py tests/runtime/test_provider_proxy.py
```

预期两轮通过。补测缺一个成员、无效代理、空环境值、匿名/可选身份、You.com 混合成员、ZenRows 模式冲突、Unpaywall 联系字段、地址覆盖、同 Key 限额冲突。open_websearch 按规范化服务基址，其他匿名按现有服务规则。

- [ ] **Step 5: 绿灯后重构**

保持传输信息按成员关联，避免多端点重复追加导致下标错位。错误中只留可信位置与字段，不含地址、Key 或指纹。再次执行第 4 步原命令，预期全部通过。

### Task 18: 展开 fetch.order 并诊断分组重叠

**Files:**

- Move / retire: `src/agent_search_gateway/provider_config.py:665-689`
- Create: `src/agent_search_gateway/config/references.py`
- Modify: `src/agent_search_gateway/config/migration.py`、`tests/support/instance_config.py`
- Test: `tests/unit/test_unified_provider_config.py:164-214`
- Test: `tests/unit/test_instance_order.py`（新建）

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_explicit_then_group_reports_both_overlapping_positions`。配置 basic、advanced 和 reader。先列 advanced，再写 Tavily 整组。检查错误同时定位 `fetch.order[0]` 与 `[1]`，不会静默挪动或删除已列项。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/unit/test_instance_order.py::test_explicit_then_group_reports_both_overlapping_positions
```

预期失败，旧顺序只接受字符串，无法识别组与实例的交集。

- [ ] **Step 3: 实现最小改动**

```text
准备支持 fetch 的已知提供商集合，以及按声明顺序的启用 Fetch 键列表
依次解码只含 provider 和可选 instance 的对象。组展开全量，精确引用必须命中启用的取文键
组名和展开后的键各记录首次下标，重复空组也拒绝，组内展开不以剩余列表为准
按原序追加未出现的启用键，返回 tuple[InstanceKey, ...]
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/unit/test_instance_order.py tests/unit/test_unified_provider_config.py
```

预期两轮通过。省略 order 得 basic、advanced、reader。先 advanced 再 jina 组得 advanced、reader、basic。精确项可交错。已知可取文但禁用的组占零位。拒绝未知、不支持、禁用精确项、跨功能、重复、旧字符串及额外字段。

- [ ] **Step 5: 绿灯后重构**

与处理池共用二元引用的语法校验，单独保留组展开和占位规则。再次执行第 4 步原命令，预期全部通过。

### Task 19: 解析处理池引用并完成一次性配置校验

**Files:**

- Move / retire: `src/agent_search_gateway/provider_config.py:91-116`、`src/agent_search_gateway/provider_config.py:416-478`、`src/agent_search_gateway/provider_config.py:935-986`
- Create: `src/agent_search_gateway/config/resolve.py`
- Modify: `src/agent_search_gateway/config/references.py`、`src/agent_search_gateway/config/loader.py`、`src/agent_search_gateway/config/migration.py`、`tests/support/instance_config.py`、`tests/support/native_config.py:15-45`
- Test: `tests/unit/test_config_llm.py`、`tests/unit/test_unified_provider_config.py`
- Test: `tests/unit/test_processing_references.py`（新建）

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_two_processing_instances_of_one_model_are_distinct_references`。构造只有 processing 的 LLM，将同模型的 A、B 放入通用池，judge 再引用 A。校验池内两个键按序保留，且该提供商活跃、没有公开能力。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/unit/test_processing_references.py::test_two_processing_instances_of_one_model_are_distinct_references
```

预期失败，旧池读取每项 model 并按 `(provider, model)` 判重，不能引用实例。

- [ ] **Step 3: 实现最小改动**

```text
resolve_config 顺序完成 TOML 旧形状诊断、声明与能力检查、引用、连接及共享额度校验
统计启用 resolve 行数，超过一项即失败，包括同一提供商下的两项
fetch_llm 和四阶段只允许策略与 providers，每项必须恰含 provider、instance，目标为启用 LLM processing
每池按键拒绝重复，跨池允许，provider_strategy 分别默认为 round_robin，也接受 fill_first
逐阶段要求本池或通用池非空，保留 retry 与 input_limits，返回独立只读解析结果
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/unit/test_processing_references.py tests/unit/test_config_llm.py tests/unit/test_unified_provider_config.py tests/unit/test_instance_order.py
```

预期两轮通过。四阶段各测通用、专属、两者皆有、均无。拒绝旧模型/选项、未知策略、阶段拼错、禁用、错误功能和 Agent 引用。只有解析或处理能力亦可用。每类旧表与修正表成对验证，失败不改文件。

- [ ] **Step 5: 绿灯后重构**

统一供测试使用的最小 processing 声明和引用，保留原始 TOML 负例，不用测试转换函数遮蔽旧结构。再次执行第 4 步原命令，预期全部通过。

### Task 20: 严格解码 Search 条目并拒绝旧选择器

**Files:**

- Move / retire: `src/agent_search_gateway/models.py:134-182`、`src/agent_search_gateway/search_request.py:14-84`
- Create: `src/agent_search_gateway/contracts/requests.py`
- Modify: `src/agent_search_gateway/contracts/options.py`、`tests/unit/test_search_request_selectors.py:16-62`
- Test: `tests/unit/test_provider_options.py:473-578`
- Test: `tests/unit/test_search_request.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_instance_selector_round_trips_without_interface_or_model`。解析含 `deep.v1:CN`、空条目、显式 false 和带原生 null 的独立覆盖。检查 SearchEntry 只有 instance 与 extra_body，精确名称往返。再单测旧字段。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/unit/test_search_request.py::test_instance_selector_round_trips_without_interface_or_model
```

预期失败，原解析器拒绝 instance，仍接收 model 与 interface。

- [ ] **Step 3: 实现最小改动**

```text
保留 SearchRequest 四个顶层字段、严格 UTF-8 及非空文本检查，非原始 JSON 的入口同样检查容器类型
keywords 逐项去首尾空白并保留内部边界，question 校验非空后按 A §3.4 保留原文
providers 若出现必须为非空对象，值为非空条目数组，{} 条目有效
拒绝旧 interface、model、新增的 endpoint、请求 extra_body.model 和未知字段，提示通过 status 选择 instance
显式 null、空白、非布尔 include_others、错误容器返回 bad_request，缺两种输入返回 empty_query
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/unit/test_search_request.py tests/unit/test_search_request_selectors.py tests/unit/test_provider_options.py
```

预期两轮通过。用两端有空白的原问题单独固定 A §3.4 的含义，同步更新原本去掉问题首尾空白的 `tests/unit/test_search_request.py:10-54` 和公开说明。重复条目互不共享可变值。非法包装不能扩大选择。未知实例留给运行中目录判定。

- [ ] **Step 5: 绿灯后重构**

删除原选择器的序列化分支时同步迁移测试，禁止从字符串拆出 provider 或 model。再次执行第 4 步原命令，预期全部通过。

### Task 21: 严格解码 Fetch 的两层覆盖并复用保护规则

**Files:**

- Modify: `src/agent_search_gateway/contracts/requests.py`、`src/agent_search_gateway/contracts/options.py`、`src/agent_search_gateway/providers/llm/options.py:69-114`
- Read: `src/agent_search_gateway/provider_options.py:116-224`、`src/agent_search_gateway/provider_options.py:365-447`
- Test: `tests/unit/test_provider_options.py:58-292`、`tests/unit/test_protocol_codec.py:64-80`
- Test: `tests/unit/test_fetch_overrides.py`（新建）

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_depth_limit_starts_at_each_extra_body_root`。给 provider 和具名实例各一个达到深度上限的 extra_body，用同样的字典作两个输入。检查均可解析且没有容器共享，超出一层独立失败。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/unit/test_fetch_overrides.py::test_depth_limit_starts_at_each_extra_body_root
```

预期失败，原 `validate_options_map` 把包装也计入原生深度，并放行扁平业务字段。

- [ ] **Step 3: 实现最小改动**

```text
provider 层只允许 extra_body 和 instances，instances 为精确名称到只含可选 extra_body 的对象映射
每个原生根独立 validate_native，延续深度 32，保留允许的内层 null，拒绝包装 null，focus 继续可空
保留空对象所指目标供预检。对每层独立检查认证、目标、协议、模型及静态查询字段
复制默认值后递归合并对象，数组与标量整体替换，按最终策略验证类型、组合与传输
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/unit/test_fetch_overrides.py tests/unit/test_provider_options.py tests/providers/llm/test_options.py
```

预期两轮通过。旧扁平格式、错层级、非对象条目、空白键、无效 Unicode、重复 JSON 键和非有限数均失败。后层不得掩盖前层禁用字段。补测空覆盖和遗漏字段的区别、列表替换、合法 null 及 API 自定义字段。

- [ ] **Step 5: 绿灯后重构**

合并逻辑供 Search 与 Fetch 复用，保留 LLM 各协议约束，不把原生值套上网关包装字段规则。再次执行第 4 步原命令，预期全部通过。

### Task 22: 让 Native 多实例共用同一个成员池

**Files:**

- Move / retire: `src/agent_search_gateway/runtime.py:80-323`、`src/agent_search_gateway/runtime.py:356-471`、`src/agent_search_gateway/providers/pooled.py:42-251`、`src/agent_search_gateway/providers/contracts.py:134-157`
- Create: `src/agent_search_gateway/runtime/__init__.py`、`src/agent_search_gateway/runtime/resources.py`、`src/agent_search_gateway/runtime/bindings.py`、`src/agent_search_gateway/providers/native/pooled.py`
- Test: `tests/runtime/test_pooled_providers.py`、`tests/runtime/test_academic_runtime_assembly.py`、`tests/runtime/test_runtime_resources.py`
- Test: `tests/runtime/test_unified_provider_pools.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_tavily_search_and_extract_instances_rotate_one_pool`。两成员的 Tavily，两个搜索和两个取文实例。依次调用 fast、deep、basic、advanced，以记录型客户端核对成员 0、1、0、1，各自参数正确，创建客户端恰好两个。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/runtime/test_unified_provider_pools.py::test_tavily_search_and_extract_instances_rotate_one_pool
```

预期失败，原 `_HTTPViews` 和 `_NativeFactories` 的单接口槽位覆盖同功能的第二个实例。

- [ ] **Step 3: 实现最小改动**

```text
每次装配都建立新的资源所有者和 QuotaRef 到门控对象的映射，首次分配起登记关闭动作
每个活跃 HTTP 提供商按成员构造 client、HttpExecutor 和一份 CredentialPool
每个 Native 成员按 (endpoint, interface) 索引适配器，按注册工厂只传允许的设置
BoundInstance 以 InstanceKey 指向执行能力、独立策略和默认值，池在每次调用内部选择成员
唯一 resolve 经 PooledOAResolver 包入一份 CachedOAResolver，冻结目录和派生视图
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/runtime/test_unified_provider_pools.py tests/runtime/test_pooled_providers.py tests/runtime/test_runtime_resources.py tests/runtime/test_provider_proxy.py
```

预期两轮通过。覆盖 Valyu 三种功能、alphaXiv、仅有解析的提供商、独立实例默认、fill_first 与轮转。装配两次不共享游标、缓存或关闭状态。取消及工厂中途抛错后每个已分配客户端恰关闭一次，保留原始异常。

- [ ] **Step 5: 绿灯后重构**

池持有资源，实例不负责关闭池。清除重复工厂和按单一接口取适配器的假设。再次执行第 4 步原命令，预期全部通过。

### Task 23: 复用 LLM 客户端和 Agent 进程容量

**Files:**

- Test: `tests/providers/llm/test_openai_chat.py`、`tests/providers/llm/test_openai_responses.py`、`tests/providers/llm/test_anthropic_messages.py`、`tests/providers/llm/test_gemini_interactions.py`
- Move / retire: `src/agent_search_gateway/providers/pooled.py:252-329`、`src/agent_search_gateway/runtime.py:323-355`、`src/agent_search_gateway/runtime.py:500-547`、`src/agent_search_gateway/runtime.py:725-745`
- Create: `src/agent_search_gateway/providers/llm/pooled.py`
- Modify: `src/agent_search_gateway/runtime/resources.py`、`src/agent_search_gateway/runtime/bindings.py`、`src/agent_search_gateway/providers/agent/runner.py:46-135`、`src/agent_search_gateway/providers/agent/antigravity_cli.py:201-334`
- Test: `tests/runtime/test_agent_runtime_assembly.py`、`tests/providers/agent/test_antigravity_lifecycle.py`、`tests/runtime/test_quota_manager.py`
- Test: `tests/runtime/test_agent_runtime_assembly.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_two_instances_share_a_single_antigravity_start_slot`。同一 Antigravity 提供商建两个实例，容量为 1，用屏障阻塞第一个进程。第二个等待，取消第一个并确认进程组回收后第二个才启动。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/runtime/test_agent_runtime_assembly.py::test_two_instances_share_a_single_antigravity_start_slot
```

预期失败，旧配置无法同时装配同接口的两个命名执行目标。

- [ ] **Step 3: 实现最小改动**

```text
共享同一提供商 runner、速率门与容量，模型取 resolved.model，缺省时不附加模型 argv
LLM 每个成员复用协议客户端，为每个实例绑定独立的 LLMInvocation 和协议设置
同一提供商的搜索、正文与 processing 指向同一逻辑客户端，内部实例在目录中保留
保留 HTTP 体和 Agent 提示字节上限、准备失败、超时、进程组退出及 stderr 保护
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/runtime/test_agent_runtime_assembly.py tests/providers/agent tests/runtime/test_quota_manager.py tests/runtime/test_runtime_assembly.py tests/providers/llm
```

预期两轮通过。两个同模型不同实例能独立调用。测试第一个启动失败、超时、非零退出、取消以及下一次启动，实际启动才计入窗口。四协议和仅 processing 的装配不触发模型探测。

- [ ] **Step 5: 绿灯后重构**

抽取绑定生成调用的纯步骤，保持 Agent 和 HTTP 错误分类独立。再次执行第 4 步原命令，预期全部通过。

## 第三阶段　Search 的选择、执行与归并

### Task 24: 按声明顺序展开 Search，保留显式重复项

**Files:**

- Modify: `tests/orchestrators/test_llm_provider_model_filtering.py`、`tests/orchestrators/test_agent_provider_model_filtering.py`、`tests/orchestrators/test_paper_provider_filtering.py`
- Move / retire: `src/agent_search_gateway/orchestrators/search_plan.py:19-66`、`src/agent_search_gateway/orchestrators/search_plan.py:161-216`
- Create: `src/agent_search_gateway/search/__init__.py`、`src/agent_search_gateway/search/selection.py`
- Modify: `src/agent_search_gateway/runtime/bindings.py`、`tests/support/unified_search.py:521-653`
- Test: `tests/runtime/test_request_filtering.py`、`tests/unit/test_search_request_selectors.py`
- Test: `tests/orchestrators/test_search_plan.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_explicit_instance_claims_provider_even_when_input_is_missing`。按配置先声明同一家 Linkup 的 fast 与 deep 两个搜索实例，另一家支持问题。仅给 Q，显式点名前者并允许补选。检查选中前者和另一家，缺输入后也不补兄弟项。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/orchestrators/test_search_plan.py::test_explicit_instance_claims_provider_even_when_input_is_missing
```

预期失败，原 SearchKey 只有接口，同接口的多行会互相覆盖，无法精确认领。

- [ ] **Step 3: 实现最小改动**

```text
只从启用 web、academic 建有序 search_view，保持提供商声明顺序
先验证所有显式名称和搜索身份，包括无可用搜索的整家提供商，失败返回 bad_request
以配置顺序访问提供商，列名者只使用请求条目，未列名者按默认或 include_others 决定是否补一个空条目
每条显式 instance 精确取一个，无名条目稳定展开 web 在先、academic 在后，同功能保留端点和行序
输出 Selected(key, ordinal, position, entry)，重复不去重，保留显式空对象
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/orchestrators/test_search_plan.py tests/runtime/test_request_filtering.py tests/unit/test_search_request_selectors.py
```

预期两轮通过。倒置 JSON 键、先声明 academic、交错显式实例、LLM/Agent 同模型、同名跨家、未知/禁用/非搜索及全空视图均覆盖。A §6.2 比较 2、4、6 项完整身份序列。

- [ ] **Step 5: 绿灯后重构**

把选择计算留成无 I/O 函数，同时供隐私判定使用，不在此按输入删项。再次执行第 4 步原命令，预期全部通过。

### Task 25: 在任何调度前预检全部目标并绑定输入

**Files:**

- Move / retire: `src/agent_search_gateway/orchestrators/search_plan.py:67-160`、`src/agent_search_gateway/orchestrators/search_plan.py:217-264`
- Create: `src/agent_search_gateway/search/plan.py`
- Modify: `src/agent_search_gateway/providers/native/pooled.py`、`src/agent_search_gateway/contracts/inputs.py`、`src/agent_search_gateway/contracts/options.py`
- Test: `tests/orchestrators/test_provider_options.py`、`tests/orchestrators/test_keyword_provider_filtering.py`、`tests/acceptance/test_provider_options.py`
- Test: `tests/orchestrators/test_search_plan.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_invalid_ineligible_final_instance_prevents_every_dispatch`。第一项选择 Tavily，最后一项选择 alphaXiv 发现实例，仅传 K 并企图用 extra_body 改写 question。通过记录型传输、进程及临时结果目录检查 `bad_request`，HTTP、LLM、进程、OA、文件全为零。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/orchestrators/test_search_plan.py::test_invalid_ineligible_final_instance_prevents_every_dispatch
```

预期失败，旧路径没有按实例完整准备计划，不能按新身份验证最后一行和独立选项。

- [ ] **Step 3: 实现最小改动**

```text
创建 SearchInputs(单空格连接的 K, Q, 逐项修剪的关键词元组)
resolve_selection 完成后，按 position 先为每项复制默认值并检查覆盖和所有成员的协议限制
再调用各绑定器，缺输入只写 skipped。需真实目标的查询在绑定后按每个成员验证编码长度
只在原有规则允许时回退自动生成的辅助上下文，显式选项不丢弃
全部完成才返回 SearchPlan。OptionError 离开异常处理块后转安全 bad_request，require_calls 在全跳过时抛 no_search_providers
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/orchestrators/test_search_plan.py tests/orchestrators/test_provider_options.py tests/providers/test_search_input_matrix.py tests/acceptance/test_provider_options.py
```

预期两轮通过。alphaXiv 仅 K 且给整家加 difficulty 时整批拒绝。仅给 discover_papers 加该字段并另选 lookup_paper 时只查找，单选 discovery 则全跳过。补测 Linkup 覆盖前后 1、2、1，重复条目的嵌套覆盖互不污染。确认 URL 查询 65,536 字节临界及静态键碰撞。

- [ ] **Step 5: 绿灯后重构**

复用实际端点的输入策略。arXiv 无法忠实编译的表达式及原有本地执行预算失败仍在该调用隔离。再次执行第 4 步原命令，预期全部通过。

### Task 26: 按实例路由两种生成式搜索

**Files:**

- Test: `tests/acceptance/test_agent_search_workflows.py`、`tests/acceptance/test_llm_provider_failover.py`、`tests/unit/test_llm_search_parser.py`、`tests/unit/test_paper_search_parser.py`、`tests/unit/test_agent_stages.py`
- Move / retire: `src/agent_search_gateway/llm_search_parser.py`、`src/agent_search_gateway/paper_search_parser.py`
- Create: `src/agent_search_gateway/search/web_parser.py`、`src/agent_search_gateway/search/paper_parser.py`、`src/agent_search_gateway/search/execution.py`
- Modify: `src/agent_search_gateway/search/plan.py`、`src/agent_search_gateway/llm/stages.py:64-167`、`src/agent_search_gateway/providers/llm/options.py:69-114`、`src/agent_search_gateway/providers/agent/options.py:30-43`
- Test: `tests/orchestrators/test_agent_provider_model_filtering.py`、`tests/orchestrators/test_llm_provider_model_filtering.py`、`tests/orchestrators/test_scoped_llm_search.py`、`tests/orchestrators/test_llm_invocation_selection.py`
- Test: `tests/orchestrators/test_llm_search.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_same_model_instances_use_their_own_prompt_and_parser`。在同一模型下配置 web 和 academic 两个实例，故意将名称与接口含义交叉。只选其一，检查出站提示词、配置模型、body 和返回记录类型，再切换到另一个。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/orchestrators/test_llm_search.py::test_same_model_instances_use_their_own_prompt_and_parser
```

预期失败，旧文本管线根据 `call.key.interface` 分派，不能从新实例键确定功能。

- [ ] **Step 3: 实现最小改动**

```text
生成项先验证协议和覆盖，Agent 拒绝任何 extra_body，无 Q 才跳过
按绑定的 interface 选提示词和解析器，以固定 invocation 调用原客户端或 runner
完成生成后在成员重试之外解析 Markdown。空文本、错类型、错标题只令本项失败
保留现有生成来源命名、诊断隔离与执行超时，不用替代模型补发
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/orchestrators/test_llm_search.py tests/orchestrators/test_agent_search.py tests/orchestrators/test_agent_search_deadline.py tests/orchestrators/test_llm_provider_model_filtering.py tests/orchestrators/test_agent_provider_model_filtering.py
```

预期两轮通过。四种模型协议及 Antigravity 都测同接口同模型的两个名称、不同功能、缺 Q、未配置 Agent 模型、错误格式。生成已完成但网关解析失败只发送一次。旧临时模型选择改成拒绝用例。

- [ ] **Step 5: 绿灯后重构**

删除按请求 model 进行的过滤、注入和旧测试辅助方法。保留公开配置模型和协议校验。再次执行第 4 步原命令，预期全部通过。

### Task 27: 并行执行独立调用并按计划归并批次

**Files:**

- Move / retire: `src/agent_search_gateway/orchestrators/search.py:50-553`、`src/agent_search_gateway/search_result_urls.py`
- Modify: `src/agent_search_gateway/search/execution.py`、`src/agent_search_gateway/search/plan.py`
- Create: `src/agent_search_gateway/search/urls.py`
- Test: `tests/orchestrators/test_keyword_search_pipeline.py`、`tests/orchestrators/test_keyword_search_state.py`、`tests/acceptance/test_search_cost_arxiv_proxy_cli.py`
- Test: `tests/orchestrators/test_unified_search.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_a_late_empty_success_survives_a_sibling_failure`。同一实例显式两次，利用屏障让后项先失败，前项返回合法空列表。断言一个终态对应一个 position，成功路径是零字节文件。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/orchestrators/test_unified_search.py::test_a_late_empty_success_survives_a_sibling_failure
```

预期失败，旧批次没有实例与全局位置，不能分别跟踪同一实例的两次调用。

- [ ] **Step 3: 实现最小改动**

```text
prepare_plan 成功后只为 calls 创建任务，以 position 与 ordinal 区分每项
Native 用绑定器给出的 query 和独立选项，生成项走任务 26。先完整暂存候选，单项 ExecutionFailure 留在原位置
按计划序收回 WebBatch、PaperBatch，空批次成功。无成功才抛 all_providers_failed
对取消或调度器缺陷停止派发，取消并等待未结束任务，再次取消也不能替换原始异常
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/orchestrators/test_unified_search.py tests/orchestrators/test_keyword_search_pipeline.py tests/orchestrators/test_keyword_search_state.py tests/acceptance/test_unified_search.py
```

预期两轮通过。逐家验证三个拆分组合的 1、1、2、1 业务发送和故障隔离。补测同实例两套参数反序完成、Valyu 论文坏响应但网页成功、全部失败不发布、适配器坏记录及取消。调度阶段不补发未选择的项。

- [ ] **Step 5: 绿灯后重构**

移除以名称覆盖批次的中间映射。保留原有有界预览与一次终态诊断。再次执行第 4 步原命令，预期全部通过。

### Task 28: 同源论文只占一个优先级，保留 OA 与发布边界

**Files:**

- Move / retire: `src/agent_search_gateway/orchestrators/paper.py:20-92`
- Create: `src/agent_search_gateway/academic/pipeline.py`
- Modify: `src/agent_search_gateway/academic/aggregator.py:93-122`、`src/agent_search_gateway/search/execution.py`、`src/agent_search_gateway/storage/result_writer.py`
- Read: `src/agent_search_gateway/academic/cached_resolver.py`、`src/agent_search_gateway/academic/enrichment.py`、`src/agent_search_gateway/mcp/adapter.py:69-103`
- Test: `tests/orchestrators/test_paper_search_pipeline.py`、`tests/academic/test_cached_oa_resolver.py`、`tests/unit/test_result_writer.py`、`tests/mcp/test_result_files.py`
- Test: `tests/academic/test_paper_aggregator_merge.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_repeated_source_keeps_its_first_rank`。用 A、B、A 的优先级和同 DOI 的冲突标题触发现有聚合器，要求与 A、B 完全相同。再让两个 A 实例通过实际计划返回两个片段。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/academic/test_paper_aggregator_merge.py::test_repeated_source_keeps_its_first_rank
```

预期失败，当前 `_priority` 字典推导保留 A 的最后一个下标，B 可能取得错误优先级。

- [ ] **Step 3: 实现最小改动**

```text
以规范化来源首次出现去重，保持原来源与生成来源排序，不把 instance 写入 sources
按计划接纳网页 URL 与可用正文，合并论文，针对合格的唯一 DOI 复用同一个解析缓存
只缓存正常匹配或无匹配，超时和错误保留论文。抑制论文落地页的同 URL 网页行，论文置后
先完整序列化，再独占创建 search-<request_id>.jsonl，验证文件身份后才清理本次未完成文件
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/academic tests/orchestrators/test_paper_search_pipeline.py tests/unit/test_result_writer.py tests/mcp/test_result_files.py
```

预期两轮通过。两个并发等待者只解析一次，取消一个不影响另一个，异常下次可重试，无 resolver 零调用。重复网页可补正文。注入序列化、创建、写入、关闭和取绝对路径失败，旧文件或替换物不删，绝不返回成功路径。MCP 对越界、替换、非普通文件及无效 UTF-8 安全失败，无重发。

- [ ] **Step 5: 绿灯后重构**

沿用 `PaperAggregator`、`CachedOAResolver` 与 `ResultWriter` 的既有分工，验证 web 与 paper 行字段逐字不变。再次执行第 4 步原命令，预期全部通过。

## 第四阶段　Fetch、后处理和共享额度

### Task 29: 取文覆盖按实例预检，不能借缓存绕过

**Files:**

- Move / retire: `src/agent_search_gateway/providers/generated_fetch.py:17-133`、`src/agent_search_gateway/fetch_content_parser.py`
- Create: `src/agent_search_gateway/fetch/__init__.py`、`src/agent_search_gateway/fetch/options.py`、`src/agent_search_gateway/fetch/generated.py`、`src/agent_search_gateway/fetch/parser.py`、`src/agent_search_gateway/fetch/workflow.py`
- Modify: `src/agent_search_gateway/contracts/requests.py`、`src/agent_search_gateway/providers/native/pooled.py`
- Read: `src/agent_search_gateway/orchestrators/fetch.py:37-97`、`src/agent_search_gateway/scheduler/fetch.py:46-65`
- Test: `tests/runtime/test_generated_fetch.py`、`tests/orchestrators/test_provider_options.py`
- Test: `tests/orchestrators/test_url_fetch_admission.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_invalid_tail_override_cannot_join_an_existing_fetch`。先用真实预检器与受控来源，任务 30 接通完整调度器后重复此例。让第一个请求阻塞在已开始的取文中。对相同 URL 和 focus 发送队尾实例含受保护字段的请求，检查立即 `bad_request`、零新增存储访问、无加入等待，首请求不受影响。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/orchestrators/test_url_fetch_admission.py::test_invalid_tail_override_cannot_join_an_existing_fetch
```

预期失败，旧 `prepare_selected_options` 按 provider.name 建表，无法预检具名队尾实例。

- [ ] **Step 3: 实现最小改动**

```text
先规范化 URL 与 focus，非法 URL 返回 invalid_url
对 options 的每个 provider 和具名实例在启用 Fetch 视图确认存在，空对象也要检查，Agent 拒绝选项
遍历全部启用取文实例，默认值 → 提供商 extra_body → 该实例 extra_body，逐层保护，逐成员校验
返回按 InstanceKey 保存的 PreparedOptions，选项不决定 URL 适用性、候选顺序或缓存行为
所有预检完成后才允许 singleflight、锁、缓存和实际调用
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/orchestrators/test_url_fetch_admission.py tests/orchestrators/test_provider_options.py tests/runtime/test_generated_fetch.py tests/unit/test_fetch_content_parser.py
```

预期两轮通过。分别在未见 URL、READY 和有在途工作的 URL 下验证。未知、禁用、非取文、空对象指向错误目标、旧扁平值、超深、协议/传输不兼容、企图遮蔽禁用字段均拒绝。只覆盖队尾不令它提前执行。

- [ ] **Step 5: 绿灯后重构**

URL 适用性留到确需取文时过滤，参数合并沿用任务 21。再次执行第 4 步原命令，预期全部通过。

### Task 30: 按就绪情况和独立预算逐一尝试正文来源

**Files:**

- Move / retire: `src/agent_search_gateway/scheduler/fetch.py:23-186`
- Create: `src/agent_search_gateway/fetch/sources.py`
- Modify: `src/agent_search_gateway/fetch/workflow.py`、`src/agent_search_gateway/runtime/bindings.py`
- Test: `tests/scheduler/test_fetch_outcomes.py`、`tests/runtime/test_pooled_providers.py`、`tests/acceptance/test_apify.py`
- Test: `tests/scheduler/test_fetch_capacity.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_two_extract_instances_keep_separate_options_and_wait_budgets`。排 basic、reader、advanced。所有候选就绪，基础检查前两次明确拒绝，第三次通过。检查真实载荷的 format 依次是 markdown、无该字段、text。再单测首项冷却。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/scheduler/test_fetch_capacity.py::test_two_extract_instances_keep_separate_options_and_wait_budgets
```

预期失败，旧实现使用 `prepared.get(provider.name)`，同名取文实例可能互相覆盖。

- [ ] **Step 3: 实现最小改动**

```text
按 fetch_order 取 BoundInstance，过滤不适用 URL，每个 FetchCandidate 持有自己的 SelectionBudget
无适用者抛 no_url_fetch_providers。依序试预约就绪者，全部未就绪才等待，唤醒扣掉各自已经花费的预算
取出候选一次，向其成员池传相同预算和预约。内部重试与成员切换结束后才决定换候选
在调用 judge 前完成正文租约释放。首个接受立即停止，回收其他观察者及计时器
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/scheduler/test_fetch_capacity.py tests/scheduler/test_fetch_outcomes.py tests/runtime/test_pooled_providers.py tests/acceptance/test_apify.py
```

预期两轮通过。普通 URL 跳过 alphaXiv，支持的论文取文固定 fullText。直接取文无需 Search。队首就绪成功时队尾零调用。每个候选只扣除自己实际经历的等待，超时不重置其他候选的预算。取文与 Judge 同 Key、并发 1 时无互等。

- [ ] **Step 5: 绿灯后重构**

保留原有预约移交与幂等释放，核对 `CredentialPool.invoke` 的消费时机，避免未移交票据悬挂。再次执行第 4 步原命令，预期全部通过。

### Task 31: 每个处理阶段按实例键回退一次

**Files:**

- Move / retire: `src/agent_search_gateway/scheduler/llm.py:38-450`
- Create: `src/agent_search_gateway/fetch/processing.py`
- Modify: `src/agent_search_gateway/llm/stages.py:34-125`、`src/agent_search_gateway/contracts/execution.py`、`src/agent_search_gateway/runtime/bindings.py`、`tests/support/llm_stages.py`
- Test: `tests/scheduler/test_llm_wait.py`、`tests/scheduler/test_llm_cancellation.py`、`tests/unit/test_llm_judge_stage.py`、`tests/unit/test_llm_stages.py`
- Test: `tests/scheduler/test_llm.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_stage_and_shared_pool_skip_only_the_same_instance`。令阶段池为 A，通用池为 A、B。A、B 使用同提供商、同模型和不同参数。让 A 耗尽成员后失败、B 成功。断言尝试严格是 A、B，正文相同。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/scheduler/test_llm.py::test_stage_and_shared_pool_skip_only_the_same_instance
```

预期失败，旧 `_key` 返回 provider 和 model，使 B 也被排除。

- [ ] **Step 3: 实现最小改动**

```text
将引用绑定到 ProcessingCandidate。按 InstanceKey 建 tried、timed_out 和 budgets，预先收集 stage_keys
在选择锁内优先扫描就绪的本阶段池，再扫排除 stage_keys 的通用池。只有成功预约才推进对应池游标
fill_first 从首项开始，round_robin 继承该池游标，通用池在阶段间共享。等待在锁外，唤醒重新选择
本地 prepare_request 失败终止。执行或阶段结果校验发生 ExecutionFailure 才换实例，合法 ok=false 立即返回
无候选后优先保留最近实际失败，否则报告 rate_limit_wait_timeout，finally 归还预约并等待观察者
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/scheduler/test_llm.py tests/scheduler/test_llm_wait.py tests/scheduler/test_llm_cancellation.py tests/unit/test_llm_stages.py tests/unit/test_llm_judge_stage.py
```

预期两轮通过。四个阶段 × 两种策略均测。用不同额度的成员或独立提供商隔离就绪条件，A 冷却、B 就绪时直接用 B，下一轮恢复阶段优先。同值 Key 的冷却对两者都有效。补测跨池重复、同键等待、验证失败、执行后仅剩等待超时、无执行全超时，以及取消时只释放一次。Judge 切模型不重新取文。

- [ ] **Step 5: 绿灯后重构**

替换所有 `key[0]`、`key[1]` 及依赖元组排序的路径，诊断从候选取得 model。处理调度器通过协议注入 LLMStages。再次执行第 4 步原命令，预期全部通过。

### Task 32: 保留新正文与缓存候选的 Judge 错误差异

**Files:**

- Move / retire: `src/agent_search_gateway/scheduler/fetch.py:187-386`、`src/agent_search_gateway/orchestrators/fetch.py:98-216`
- Modify: `src/agent_search_gateway/fetch/sources.py`、`src/agent_search_gateway/fetch/workflow.py`、`src/agent_search_gateway/fetch/parser.py`、`src/agent_search_gateway/storage/url_store.py`
- Test: `tests/orchestrators/test_url_fetch_flow.py`、`tests/acceptance/test_apify.py`、`tests/unit/test_fetch_content_parser.py`
- Test: `tests/scheduler/test_fetch_outcomes.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_second_instance_judge_protocol_error_stops_after_prior_rejection`。同一提供商的 A 明确拒绝，B 交付正文后 Judge 的后备全部耗尽，最后为带安全原因和诊断的 `ExecutionFailure(protocol_error)`。C 尚未发出。检查原码、原因、诊断、C 零次、NEED_FETCH。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/scheduler/test_fetch_outcomes.py::test_second_instance_judge_protocol_error_stops_after_prior_rejection
```

预期失败，基线缺少独立实例身份，无法验证这一条同提供商的恢复路径。旧版分开提供商的错误保留用例要继续通过。

- [ ] **Step 3: 实现最小改动**

```text
区分无效响应或执行失败、明确拒绝、有效正文、Judge 依赖失败和取消
只有严格独立的 ## Unavailable 算生成端拒绝，空正文、错误首行、空 ## Content、附加说明均算执行失败
cheap_check 否或有效 Judge 否才继续。正常耗尽有拒绝则 UNAVAILABLE，否则 all_providers_failed 保留 NEED_FETCH
新取正文 Judge 的最终 ExecutionFailure 保留 code、安全 message、受限 diagnostics 及 reason，缺 reason 用 judge_execution_failed
其他非取消异常清除私有上下文并映射 llm_stage_failed。缓存候选 Judge 依赖失败统一 llm_stage_failed，保留 NEED_JUDGE
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/scheduler/test_fetch_outcomes.py tests/orchestrators/test_url_fetch_flow.py tests/acceptance/test_apify.py tests/unit/test_fetch_content_parser.py
```

预期两轮通过。按 T §5.2 的每一行检查返回、调用顺序、URL 快照和下一独立请求。交换拒绝与超时次序、后续成功、Judge 普通异常、缓存拒绝转取文、已有拒绝后取消均覆盖。拒绝耗尽正常返回 `UNAVAILABLE_MESSAGE`。

- [ ] **Step 5: 绿灯后重构**

把 `FetchOutcome` 保留在 `src/agent_search_gateway/fetch/sources.py`。在正文来源与判断服务的异常边界分别处理，不能把 Judge 故障累计为候选拒绝。再次执行第 4 步原命令，预期全部通过。

### Task 33: 保持 URL 状态、串行锁和同请求合并身份

**Files:**

- Modify: `src/agent_search_gateway/fetch/workflow.py`、`src/agent_search_gateway/storage/url_store.py`
- Read: `src/agent_search_gateway/orchestrators/fetch.py:18-244`、`src/agent_search_gateway/concurrency.py:164-272`
- Test: `tests/orchestrators/test_url_fetch_flow.py`、`tests/runtime/test_singleflight.py`、`tests/unit/test_url_store.py`
- Test: `tests/orchestrators/test_url_fetch_singleflight.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_different_valid_instance_options_share_the_first_fetch`。同一 URL 的两种等价拼写和去空白后相同的 focus，提供不同合法实例覆盖。等待第一个已实际发出再启动第二个。断言只发首请求的参数、两者结果相同。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/orchestrators/test_url_fetch_singleflight.py::test_different_valid_instance_options_share_the_first_fetch
```

预期失败，原工作流不能接收这两组已按实例准备的参数。旧版 URL 合并行为应保持绿色。

- [ ] **Step 3: 实现最小改动**

```text
仅将 (规范化 URL, 规范化 focus) 送入 SingleflightGroup，leader 持有按 URL 的 serialization 锁
在锁内读取 URLRecord。只在 NEED_FETCH 且需要新正文时取候选，缓存候选先判定
每完成一阶段才提交转换，按原规则走 NEED_CLEAN、NEED_SAFETY、READY 或 UNAVAILABLE
清洗、安全依赖或聚焦失败只抛 llm_stage_failed，保留相应状态，不返回未校验内容或全文代替摘要
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/orchestrators/test_url_fetch_singleflight.py tests/orchestrators/test_url_fetch_flow.py tests/runtime/test_singleflight.py tests/unit/test_url_store.py
```

预期两轮通过。不同 focus 对同 URL 串行，不同 URL 可并行，等待者取消不取消共享工作。执行者取消后从上次提交点恢复。清洗失败保留 NEED_CLEAN，安全失败保留 NEED_SAFETY，明确否决置 UNAVAILABLE。聚焦失败保留 READY 并可单独重试。参数变动不刷新。

- [ ] **Step 5: 绿灯后重构**

保持原有 URL 规范化、锁清理和 singleflight 实现，移除冗余的按实例缓存分支。再次执行第 4 步原命令，预期全部通过。

### Task 34: 跨实例核对限额、重试、取消与清理

**Files:**

- Modify: `src/agent_search_gateway/observability/context.py`、`src/agent_search_gateway/observability/logging.py`
- Modify: `src/agent_search_gateway/runtime/resources.py`、`src/agent_search_gateway/providers/native/pooled.py`、`src/agent_search_gateway/credentials/pool.py`、`src/agent_search_gateway/credentials/rate_limit.py`
- Read: `src/agent_search_gateway/providers/http.py:93-127`、`src/agent_search_gateway/providers/http.py:430-509`、`src/agent_search_gateway/providers/http.py:877-885`、`src/agent_search_gateway/concurrency.py:16-162`
- Test: `tests/runtime/test_quota_manager.py`、`tests/runtime/test_credential_pool.py`、`tests/runtime/test_rate_gate.py`、`tests/providers/test_http_executor.py`、`tests/scheduler/test_llm_cancellation.py`、`tests/daemon/test_agent_shutdown.py`
- Test: `tests/runtime/test_unified_provider_pools.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_shared_key_cooldown_follows_the_actual_instance_across_providers`。两个同家实例、另一家同值 Key、独立 Key 各自发送。手动时钟下在第一个收到 429 响应头后阻塞其正文，检查同值 Key 立即冷却，独立 Key 可用，等待日志归于实际实例。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/runtime/test_unified_provider_pools.py::test_shared_key_cooldown_follows_the_actual_instance_across_providers
```

预期失败，旧探测只能区分接口，同接口多实例的调用身份及等待过程无法核对。

- [ ] **Step 3: 实现最小改动**

```text
每次真实发送重取许可，逻辑操作占并发名额，探测不计费，选择与首发共用剩余预算
429 合法 Retry-After 自响应头起只延长冷却，较短、缺失、损坏、过期或非 429 均不缩短
普通 400 不无条件重试。408、429、5xx 和可重试传输错误按原策略，先重试、再切成员、最后按各调度器切候选
将实例身份沿任务上下文传给等待、重试和发送。取消不退已发送额度，未发送不计，清理完成后继续抛取消
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/runtime/test_unified_provider_pools.py tests/runtime/test_quota_manager.py tests/runtime/test_credential_pool.py tests/runtime/test_rate_gate.py tests/providers/test_http_executor.py tests/scheduler/test_llm_cancellation.py
```

预期两轮通过。先分开核对逻辑操作、成员尝试、物理发送及切候选次数。覆盖同值 Key 跨家、匿名分组、独立游标、上限 1 唤醒竞争。逐点取消等待、已预约、发送、读流、判断、写入和关闭，检查重复取消后流、锁、租约、计时器、观察者和进程归零，下一请求可用。

- [ ] **Step 5: 绿灯后重构**

复用既有门控与 `join_cleanup`。若额度行为已通过，只补实例上下文并保留原有计费实现。再次执行第 4 步原命令，预期全部通过。

## 第五阶段　清单、诊断和公开迁移

### Task 35: 只投影公开实例并完整校验 Status

**Files:**

- Move / retire: `src/agent_search_gateway/status.py:35-65`、`src/agent_search_gateway/models.py:19-21`
- Create: `src/agent_search_gateway/runtime/inventory.py`、`src/agent_search_gateway/contracts/inventory.py`
- Read: `src/agent_search_gateway/runtime.py:579-585`、`src/agent_search_gateway/runtime.py:668-700`
- Test: `tests/status/test_reader.py`、`tests/status/test_socket.py`、`tests/support/acceptance.py:63-180`
- Test: `tests/status/test_status.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_inventory_exposes_public_instances_in_declaration_order`。从 A §6.1 的配置解析目录并投影，逐字段与手写的 A §6.2 JSON 比较。让 academic 在 web 前声明以区别公开顺序与 Search 展开顺序。检查深层修改无法污染原始快照。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/status/test_status.py::test_inventory_exposes_public_instances_in_declaration_order
```

预期失败，旧 ProviderInventory 只有接口数组，不含实例、逻辑端点或配置模型。

- [ ] **Step 3: 实现最小改动**

```text
按提供商与行的声明顺序遍历，保留启用的 web、academic、fetch，跳过空提供商
每家只写 type、instances。每项写 interface，native 必加 endpoint，llm 必加 model，agent 仅有模型时加 model
生成无内部引用的 PublicInventory。统一编码 running=true 的成功清单和严格解码
逐层验证精确键、名称与类型，拒绝重复键、空 instances、旧数组、内部项、缺字段和额外字段
任何一项失败即舍弃整张清单，成功的空 providers 与不可用状态分开表示
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/status/test_status.py tests/status/test_reader.py tests/status/test_socket.py
```

预期两轮通过。正常清单为 5 家 9 项。额外测试仅内部依赖、显式 Agent 模型、陌生测试提供商、含控制字符名称、空白、异常模型及错误的 running=false 服务响应。无凭据、地址、命令、参数、processing 或 resolve。

- [ ] **Step 5: 绿灯后重构**

让 daemon、CLI、MCP 共享清单编解码。仅在输出层作格式转义，无模型发现和探测。再次执行第 4 步原命令，预期全部通过。

### Task 36: 把实例身份和私有选项保护传到所有诊断

**Files:**

- Move / retire: `src/agent_search_gateway/runtime.py:473-499`、`src/agent_search_gateway/daemon.py:88-108`
- Create: `src/agent_search_gateway/runtime/privacy.py`
- Modify: `src/agent_search_gateway/observability/context.py`、`src/agent_search_gateway/observability/logging.py`、`src/agent_search_gateway/observability/diagnostics.py`、`src/agent_search_gateway/search/selection.py`、`src/agent_search_gateway/search/execution.py`、`src/agent_search_gateway/fetch/sources.py`、`src/agent_search_gateway/fetch/processing.py`
- Test: `tests/observability/test_provider_event_logging.py`、`tests/observability/test_agent_event_logging.py`、`tests/daemon/test_daemon_debug.py`
- Test: `tests/observability/test_provider_option_privacy.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_selection_privacy_distinguishes_public_and_private_siblings`。同一接口有两个实例，只有一个带私有默认。轮流精确选、全选、补选、选中缺输入和未知项。把不同的标记放入请求、成员认证、内部 OA 与处理参数、响应和异常，捕获所有事件与前端结果。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/observability/test_provider_option_privacy.py::test_selection_privacy_distinguishes_public_and_private_siblings
```

预期失败，原 OptionPrivacy 和 `_private_workflow` 用接口检查选择，无法区分同接口的不同实例。

- [ ] **Step 3: 实现最小改动**

```text
从运行目录记录可能含私有默认的键，复用 resolve_selection 计算作用域，绑定前覆盖 include_others 与显式参数
计入可触达的 OA 和处理阶段，选择未知或解析失败保守保护，保留生成式调用原有保护
在调用及子任务作用域设置 request_id、provider、instance、interface、endpoint 或 stage、ordinal 与 position，退出复位
只允许可信字段、受限原因和脱敏诊断。丢弃原始验证异常上下文，清洗服务端错误、命令 stderr 和带认证地址
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/observability tests/daemon/test_daemon_debug.py
```

预期两轮通过。同名重复调用可按序号区分，过程包括跳过、超时、取消、坏响应和依赖故障。断言 CLI、MCP、daemon、DEBUG 均无标记、未知名称、可复用指纹、完整参数、原始模型输出或异常链。保留原有合法预览和大小限制。

- [ ] **Step 5: 绿灯后重构**

使身份在任务切换、重试及 观察者 清理后恢复，不允许上游字段覆盖网关身份。再次执行第 4 步原命令，预期全部通过。

### Task 37: 从一份目录装配完整运行时并回收部分资源

**Files:**

- Move / retire: `src/agent_search_gateway/runtime.py:549-758`
- Create: `src/agent_search_gateway/runtime/assembly.py`、`tests/support/instance_gateway.py`
- Modify: `src/agent_search_gateway/runtime/__init__.py`、`src/agent_search_gateway/runtime/resources.py`、`src/agent_search_gateway/runtime/bindings.py`、`src/agent_search_gateway/runtime/privacy.py`、`tests/support/instance_config.py`
- Test: `tests/runtime/test_runtime_resources.py`、`tests/runtime/test_unified_provider_pools.py`、`tests/runtime/test_optional_credentials.py`
- Test: `tests/runtime/test_runtime_assembly.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_runtime_binds_ten_instances_without_any_upstream_probe`。将 A §6.1 写入临时 TOML，补齐合成凭据、测试地址与原配置要求。通过真实 `resolve_config` 与 `Runtime.build` 观察十项启用目录、6 搜索、3 取文、1 处理，公开九项。启动阶段任何传输均令测试失败。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/runtime/test_runtime_assembly.py::test_runtime_binds_ten_instances_without_any_upstream_probe
```

预期失败，旧装配需要多个 registry，按 provider.name 生成单一接口视图，不能完成十项绑定。

- [ ] **Step 3: 实现最小改动**

```text
先完成解析与引用校验，再按活动提供商构建 ProviderResources，依声明序创建 BoundInstance
从唯一目录派生 search_view、取文有序键、processing 池和可选 resolver
在 Runtime.build 中创建 URLStore、ResultWriter、阶段服务和两个编排器，注入只读视图和共享执行能力
导出 public_providers 与 option_privacy。整个分配区间在 close_on_error 内，aclose 可重复调用
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/runtime/test_runtime_assembly.py tests/runtime/test_runtime_resources.py tests/runtime/test_unified_provider_pools.py tests/runtime/test_optional_credentials.py
```

预期两轮通过。逐次让客户端创建、适配器绑定或后续编排构造失败，已获取者仅关闭一次，重复关闭无额外动作，下一次装配状态独立。无重试或上游探测。陌生提供商注入后可搜索、判断 URL 适用性并展示。

- [ ] **Step 5: 绿灯后重构**

删除 `_HTTPViews`、分离的调用列表和第二份注册覆盖入口的依赖，测试替身也从新目录构造。再次执行第 4 步原命令，预期全部通过。

### Task 38: 让 doctor 与启动使用同一套本地校验

**Files:**

- Move / retire: `src/agent_search_gateway/doctor.py:28-330`
- Create: `src/agent_search_gateway/doctor/__init__.py`、`src/agent_search_gateway/doctor/checks.py`、`src/agent_search_gateway/doctor/health.py`、`src/agent_search_gateway/doctor/filesystem.py`
- Modify: `src/agent_search_gateway/config/resolve.py`、`tests/doctor/_support.py`
- Test: `tests/doctor/test_config.py`、`tests/doctor/test_filesystem.py`、`tests/doctor/test_independence.py`、`tests/doctor/test_no_network.py`、`tests/doctor/test_credential_limits.py`
- Test: `tests/doctor/test_open_websearch_health.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_multiple_instances_probe_each_member_once`。同一 open_websearch 配置两条搜索及一条取文、两个凭据成员。记录对原健康路径的请求，断言每个成员一次。再让最后一个实例重名，检查诊断与启动解析一致，目录探测依然完成。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/doctor/test_open_websearch_health.py::test_multiple_instances_probe_each_member_once
```

预期失败，旧 doctor 按 interfaces 打印信息且不接收新的实例声明。

- [ ] **Step 3: 实现最小改动**

```text
通过 builtin_definitions 与 resolve_config 校验磁盘配置，展示可信实例路径及成员下标
按提供商和凭据遍历一次，保留环境变量名去重、限额摘要及独立本地目录读写探测和清理
仅当整体有效且 open_websearch 有启用能力时按成员检查既有健康端点
超时或非健康响应做安全失败，任一失败返回非零，不接管或影响运行中的 daemon
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/doctor tests/acceptance/test_debug_and_doctor.py
```

预期两轮通过。无效输入无网络、原文件不变，位置与 start 一致。纯内部提供商和缺凭据情况可诊断。其他服务与外部进程不探测，检测临时文件完整清理。

- [ ] **Step 5: 绿灯后重构**

复用配置层迁移消息和渲染器，分离目录与健康探测。再次执行第 4 步原命令，预期全部通过。

### Task 39: 统一套接字契约并保持帧边界和 Status 探测

**Files:**

- Move / retire: `src/agent_search_gateway/protocol.py:25-264`、`src/agent_search_gateway/socket_probe.py`、`src/agent_search_gateway/status.py:65-90`
- Create: `src/agent_search_gateway/daemon/__init__.py`、`src/agent_search_gateway/daemon/protocol.py`、`src/agent_search_gateway/daemon/socket_probe.py`、`src/agent_search_gateway/daemon/status.py`
- Modify: `src/agent_search_gateway/contracts/requests.py`、`src/agent_search_gateway/contracts/inventory.py`
- Test: `tests/unit/test_socket_client.py`、`tests/unit/test_socket_probe.py`、`tests/status/test_reader.py`、`tests/status/test_socket.py`、`tests/daemon/test_daemon_dispatch.py`
- Test: `tests/unit/test_protocol_codec.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_instance_frames_recover_after_removed_selectors_and_oversize`。直接向 NDJSONDecoder 连续写入含旧 interface 的 Search、超长 UTF-8 帧及一条合法带 instance 的请求。包含多字节拆包与一次多帧，断言两个 bad_request 后保留最后一条。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/unit/test_protocol_codec.py::test_instance_frames_recover_after_removed_selectors_and_oversize
```

预期失败，旧解码接受接口选择器并拒绝 instance，编码同样保留了旧字段。

- [ ] **Step 3: 实现最小改动**

```text
沿用 type=search/fetch/status/shutdown 及成功和失败信封。委托契约解析并显式编码新嵌套字段
省略未提供值，保留 false 与合法的空对象。Fetch 帧保留 url 与可空 focus，status/shutdown 只接受 type
以换行前 UTF-8 字节计数，1 MiB 请求超限丢到换行，8 MiB 响应超限按协议失败
在同一受检连接请求 Status，保留探测、交换与关闭超时及 shutting_down 标记，严格校验全量快照
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/unit/test_protocol_codec.py tests/unit/test_socket_client.py tests/unit/test_socket_probe.py tests/status
```

预期两轮通过。分别验证限制两侧及等号、重复键、null、非法 UTF-8、非法 JSON、未知命令、旧 model、错误响应码和伪造内部项。超限 Status 不拆分。断连及畸形响应不能自动重放 Search/Fetch。

- [ ] **Step 5: 绿灯后重构**

统一客户端与 daemon 的编码入口，继续区别不可达、已连接但无清单、已连接且空清单。再次执行第 4 步原命令，预期全部通过。

### Task 40: 让 CLI 用户从 status 示例直接选中一个实例

**Files:**

- Move / retire: `src/agent_search_gateway/cli.py:39-375`、`src/agent_search_gateway/status.py:91-135`
- Create: `src/agent_search_gateway/cli/__init__.py`、`src/agent_search_gateway/cli/parser.py`、`src/agent_search_gateway/cli/commands.py`、`src/agent_search_gateway/cli/output.py`
- Modify: `src/agent_search_gateway/daemon/status.py`
- Test: `tests/status/test_status.py`、`tests/acceptance/test_gateway_workflows.py`、`tests/unit/test_package_metadata.py`
- Test: `tests/cli/test_cli.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_help_example_selects_exactly_one_advertised_instance`。只读 `status`、`search --help` 和 `fetch --help`。提取 deep 的命令和 advanced 的覆盖，交给真实参数解析器并比对编码对象。输出名称加入换行、终端控制字符、引号和非 ASCII。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/cli/test_cli.py::test_help_example_selects_exactly_one_advertised_instance
```

预期失败，旧帮助教用户按 interface、model 选择，旧 `--options` 是扁平对象。

- [ ] **Step 3: 实现最小改动**

```text
保留两个别名、启动/停止、doctor、status、search、fetch 及参数位置
用严格 JSON 解析 --providers 与 --options，共用请求契约。错误用法退出 2 且不连套接字，命令解析后的失败写 stderr 退出 1
status 按行安全展示 type、名称、interface、逻辑 endpoint 或模型，解释只读、重启生效和非健康含义
说明精确名称、缺省展开、重复收费、include_others、缺输入、参数生效层次和缓存复用
Search 成功只写绝对路径，Fetch 只写最终正文或摘要，不泄露半成品
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/cli/test_cli.py tests/status tests/unit/test_package_metadata.py
```

预期两轮通过。逐格覆盖 E §7.2。缺套接字、无法连接均退出 1 且信息有别。已连接时有效、确实为空、清单无效或超时均退出 0，无效或超时只提示清单不可用，不能展示局部行。stop 已停止仍成功。错误选择引导查 status。

- [ ] **Step 5: 绿灯后重构**

把输出转义放入 output，窄终端换行后例子仍能解析。保持 `agent_search_gateway.cli:main`。再次执行第 4 步原命令，预期全部通过。

### Task 41: 让 MCP 静态模式、提示语与错误映射同步

**Files:**

- Modify: `src/agent_search_gateway/mcp/server.py:26-226`、`src/agent_search_gateway/mcp/adapter.py:36-170`、`src/agent_search_gateway/mcp/__main__.py`、`tests/mcp/_support.py`、`tests/mcp/conftest.py`
- Test: `tests/mcp/test_adapter.py`、`tests/mcp/test_entrypoint.py`、`tests/mcp/test_result_files.py`、`tests/mcp/test_stdio.py`、`tests/mcp/test_streamable_http.py`
- Test: `tests/mcp/test_server.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_tool_examples_accept_instance_and_reject_retired_fields`。经真实 tools/list 获取三个工具。回放 Search 和 Fetch 示例及旧字段变体，验证静态 schema、调用分派和错误种类。用未知测试实例名确认模式没有内嵌运行中枚举。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/mcp/test_server.py::test_tool_examples_accept_instance_and_reject_retired_fields
```

预期失败，当前 `_SearchEntry` 仍接受 model、interface，Fetch 描述还要求省略 extra_body。

- [ ] **Step 3: 实现最小改动**

```text
Search TypedDict 只接受 instance 与 extra_body，严格嵌套 Fetch provider 和实例对象，额外键禁止
工具说明与 CLI 同步，展示精确点名、覆盖、缺省与费用，说明结果格式、空文件、生成资料可信度及缓存
未知工具、结构错误和已删除包装返回 INVALID_PARAMS，缺搜索输入或非法 URL 等业务失败映射固定安全文本和 isError=true
Status 只接受空参，缺套接字合成离线对象，连接失败或无效清单返回工具错误，明确关闭保留 daemon_shutting_down
搜索成功走原 _read_result，验证绝对路径、结果目录、文件名、普通文件、打开前后身份与 UTF-8
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/mcp/test_server.py tests/mcp/test_adapter.py tests/mcp/test_result_files.py tests/mcp/test_stdio.py tests/mcp/test_streamable_http.py
```

预期两轮通过。测试 stdio、Streamable HTTP、取消和传输失败。业务错误保留可公开的错误码，验证异常不得携带原始参数。Status 显示配置模型，默认 Agent 省略 model。离线和空运行清单区分 running。无重放或自动刷新。

- [ ] **Step 5: 绿灯后重构**

只在适配器边界依赖可选 SDK。统一示例含义和安全错误映射，保持三工具模式静态。再次执行第 4 步原命令，预期全部通过。

### Task 42: 迁移两份配置样例并核对默认调用范围

**Files:**

- Modify: `config.example.toml:1-735`、`config.youcom-free.fragment.toml`、`tests/support/template_config.py:18-232`、`tests/support/provider_option_examples.py:29-235`、`tests/support/provider_default_cases.py`、`tests/docs/test_documented_config.py:53-581`
- Docs: `docs/youcom-free-mcp.md:6-50`、`RELEASING.md:5-13`
- Test: `tests/docs/test_documented_config.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_example_preserves_enabled_operations_after_branch_split`。以基线 `_WEB`、`_ACADEMIC` 和独立手写端点表固定连接与启用意图。解析新模板、合成环境和替换后的 You.com 免费片段，比较有序键、默认值及实际请求。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/docs/test_documented_config.py::test_example_preserves_enabled_operations_after_branch_split
```

预期失败，原模板含 web.enabled、旧功能表和 fetch_llm 的 model，缺少端点数组与具名处理引用。

- [ ] **Step 3: 实现最小改动**

```text
保持 38 家 Native、openai_main、antigravity 的声明顺序。移除无对应能力的禁用占位
每家保留 provider 级设置、credential 数组、代理、限额、身份及地址。先写提供商字段再开子表
各端点按 A §3.2 写数组，Valyu、Bright Data、ZenRows 的多功能行显式 name 与 interface
知乎按站内、全网启用，千帆按 web_search、agentic_search，alphaXiv 按 discover_papers、lookup_paper、get_paper_content，沿用原开关
仅保留原有原生默认 Linkup standard、发现 difficulty=5、dblp.search_publ 的版本化 app
openai_main 的 web 和 processing 分别以实例配置原模型与参数，通用池改为引用。Agent 保留默认模型
逐个更新注释中的可选项、三套可取消注释的模型协议、阶段例子和替换片段
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/docs/test_documented_config.py tests/runtime/test_provider_defaults.py
```

预期两轮通过。默认 Native 为 15 web、6 academic、11 fetch、0 resolve，另有两个生成式 web 和一个 processing。公开 34 项，启用共 35 项。注册中另两家仍只在费用附录。用新模板实测注释取消后只有对应实例载荷改变，额外付费演示保持禁用。匿名 dblp 对照和免费 MCP 不读取多余 Key。

- [ ] **Step 5: 绿灯后重构**

区分模板和 A §6.1 验收配置。保持原声明中的空默认及禁用意图。`RELEASING.md` 的 app 路径指向 `providers.dblp.search_publ[0].extra_body.app`，保留完整版本后缀。再次执行第 4 步原命令，预期全部通过。

### Task 43: 使安装下载器只接受匹配版本的实例模板

**Files:**

- Modify: `README.md:35-152`、`tests/docs/test_installation_template.py`、`tests/support/template_config.py`、`tests/integration/test_installation_smoke.py:73-159`
- Test: `tests/docs/test_installation_contract.py:16-158`、`tests/docs/test_open_source_contract.py`
- Test: `tests/docs/test_installation_template.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_installer_rejects_version_matched_pre_instance_template`。运行 README 的原样 Python 安装段，模拟同版本号但仍为旧接口表的下载。另用任务 42 的候选 TOML 做正例。检查旧表被拒绝且无残留，新文件逐字一致。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/docs/test_installation_template.py::test_installer_rejects_version_matched_pre_instance_template
```

预期失败，原脚本要求 `providers.tavily.web` 与后处理 model，恰好会接受旧表并拒绝新表。

- [ ] **Step 3: 实现最小改动**

```text
保留先查 lexists、官方包名和完整版本、预发布标签映射、响应完整性及旧顶层检查
验证候选模板中启用的 Tavily search 行，openai_main 的 web 及 processing 行和各自模型
核对 credentials 和 retry，处理引用只有 provider、instance 并指向实际启用的 processing 行
只在成功校验后经同目录临时文件和独占链接安装，失败清理本次临时文件，永不改写现有配置
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/docs/test_installation_template.py tests/docs/test_installation_contract.py tests/docs/test_open_source_contract.py
```

预期两轮通过。覆盖缺模型、指向 web 的处理项、伪造版本、旧 v7.1.0、旧同版本模板、截断下载、竞争创建、现有文件及悬空符号链接。开发检出与发布标签同号时保留候选替身验证，不将新版模板说成已发布。

- [ ] **Step 5: 绿灯后重构**

保留独立可复制的安装段，测试从 README 提取脚本，不能由生产解析器替代实际下载检查。再次执行第 4 步原命令，预期全部通过。

### Task 44: 发布一次性迁移说明、端点费用表和可运行例子

**Files:**

- Docs: `README.md:153-1680`、`docs/public-interface.md:23-663`、`docs/provider-rate-limits.md:5-222`、`docs/youcom-free-mcp.md:6-130`、`docs/site/index.html:168-181`、`CHANGELOG.md`、`RELEASING.md`
- Modify: `tests/docs/test_installation_contract.py:72-492`、`tests/docs/test_documented_config.py:582-2598`、`tests/support/provider_option_cases.py:24-102`
- Read: `scripts/build_docs.py:24-64`
- Test: `tests/docs/test_documented_config.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_migration_examples_select_the_documented_instances`。提取 README、公开契约、静态站点和费用附录的 TOML、JSON 与 shell 示例。以合成环境解析并回放 A §6.2，比较真实选择、载荷与结果。要求每个旧示例都标明迁移前身份。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/docs/test_documented_config.py::test_migration_examples_select_the_documented_instances
```

预期失败，旧帮助和页面仍以 interface/model 选取，费用表把组合分支写成一次调用。

- [ ] **Step 3: 实现最小改动**

```text
按 A §3.8 制作旧字段到新结构对照，覆盖 Native 功能表、三家拆分、多接口、LLM/Agent、order、options、处理池及 Status
先 stop，保留本地配置副本，手工迁移并安装匹配包，doctor 后 start，在另一终端 status，失败时按同一版本恢复包与配置
补全端点和费用对照、模型公开风险、缺省展开与重复费用、逐成员重试、OA、处理阶段、缓存与并发合并语义
保留原有两种后处理迁移、匿名服务、特殊传输、v9 默认值复现、输入限制和现有带日期来源
在 Unreleased 记录破坏性变更，保持静态首页与发布指引同步
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/docs tests/cli/test_cli.py tests/mcp/test_server.py
```

预期两轮通过。手写表核对 65 个端点与 68 种功能。`scrapingdog` 和 `scrapegraphai` 的可选 TOML 均能解析。新旧正反例覆盖所有形状。旧语法仅在明确迁移说明、历史记录和拒绝样本出现。用户知道 Status 无健康、余额或即时模型可用性保证。

- [ ] **Step 5: 绿灯后重构**

复用锚点和参数示例，不凭迁移更改上游价格、核对日期或费用单位。再次执行第 4 步原命令，预期全部通过。

### Task 45: 让联网测试从模板精确启用选定实例

**Files:**

- Modify: `tests/support/live_config.py:32-182`、`tests/support/native_config.py`、`tests/integration/_live_nimble_context_valyu.py`、`tests/unit/test_live_config.py:22-157`
- Docs: `tests/integration/README.md:51-100`
- Test: `tests/unit/test_live_smoke_validation.py`、`tests/unit/test_alphaxiv_epochal_live_evidence.py`、`tests/unit/test_live_baiduqianfan_validation.py`、`tests/unit/test_dblp_live_evidence.py`、`tests/unit/test_deepseek_live_evidence.py`
- Test: `tests/unit/test_live_config.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_probe_selects_only_one_named_endpoint_from_a_fresh_template`。给模板副本加同端点的第二行，选择其中一个。记录解析读取的环境名、活动实例和最终请求。再次选择另一行，检查第一次的覆盖没有留在模板。收集阶段不得读取密钥。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/unit/test_live_config.py::test_probe_selects_only_one_named_endpoint_from_a_fresh_template
```

预期失败，原 `build_live_config` 按 interface 开关并依赖 `_NativeFactories`，不能隔离单个实例。

- [ ] **Step 3: 实现最小改动**

```text
build_live_config 接收 key: InstanceKey 和 env，按精确键选择 provider_template 的深副本，按任务 15、16 规则处理缺省名，名称无匹配或多义即失败
剔除未选能力，沿用选定成员地址、代理、限制、请求预算与协议。必需 processing 使用隔离替身
用新绑定工厂替换 direct_adapters 的旧注册分支，保留独立目标、请求体、计数及结果断言
更新 chat_settings 模板模型位置，保留显式三项设置和原回退规则。组合探测改为逐端点选择并单独核算
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/unit/test_live_config.py tests/unit/test_live_smoke_validation.py tests/unit/test_alphaxiv_epochal_live_evidence.py tests/unit/test_live_baiduqianfan_validation.py tests/integration
```

预期两轮通过。按下方清单迁移全部实测调用者，默认收集成功且零外发。缺凭据、地址无效、模板未选中及超预算均不发送。只测试一个端点时不启动兄弟实例，真实结果和跳过分开记录。

- [ ] **Step 5: 绿灯后重构**

示例只负责提供设置，实际请求的预期保持手写。测试集合不加载用户配置为默认值。再次执行第 4 步原命令，预期全部通过。

#### 任务 45 的调用者清单

直接调用共享工厂或读取模板的地方同步修改。其余文件只回归，不能为了名称统一增加真实请求。

- Native 探测在 `tests/integration/test_live_alphaxiv_epochal.py`、`tests/integration/test_live_apify.py`、`tests/integration/test_live_baiduqianfan.py`、`tests/integration/test_live_brightdata.py`、`tests/integration/test_live_context_dev.py`、`tests/integration/test_live_dblp.py`、`tests/integration/test_live_deepseek_vercel.py`、`tests/integration/test_live_deepseek.py`、`tests/integration/test_live_langsearch.py`、`tests/integration/test_live_new_web_providers.py`、`tests/integration/test_live_nimble.py`、`tests/integration/test_live_parallel.py`、`tests/integration/test_live_valyu.py`、`tests/integration/test_live_zenrows_decodo.py`。
- 共用工厂与生成探测在 `tests/integration/_live_nimble_context_valyu.py`、`tests/integration/test_live_rate_limits_and_inputs.py`、`tests/integration/test_live_tavily_and_openai.py`。
- 离线请求与证据校验在 `tests/unit/test_alphaxiv_epochal_live_evidence.py`、`tests/unit/test_brightdata_live_evidence.py`、`tests/unit/test_dblp_live_evidence.py`、`tests/unit/test_deepseek_live_evidence.py`、`tests/unit/test_live_baiduqianfan_validation.py`、`tests/unit/test_live_config.py`、`tests/unit/test_live_langsearch_validation.py`、`tests/unit/test_live_nimble_context_valyu_validation.py`、`tests/unit/test_live_preview_budget_validation.py`、`tests/unit/test_live_smoke_validation.py`、`tests/unit/test_zenrows_decodo_live_evidence.py`。

### Task 46: 一次切换 daemon、CLI、MCP 和剩余调用者

**Files:**

- Support: `tests/support/fakes.py`、`tests/support/native_llm.py`、`tests/support/agent_search.py`、`tests/support/web_diagnostics.py`、`tests/support/academic_diagnostics.py`、`tests/support/logging.py`、`tests/support/response_decoding.py`
- Retire: `src/agent_search_gateway/models.py`、`src/agent_search_gateway/provider_options.py`、`src/agent_search_gateway/search_request.py`、`src/agent_search_gateway/provider_config.py`、`src/agent_search_gateway/providers/contracts.py`、`src/agent_search_gateway/providers/registry.py`、`src/agent_search_gateway/providers/defaults.py`、`src/agent_search_gateway/providers/catalog.py`、`src/agent_search_gateway/providers/academic/registry.py`、`src/agent_search_gateway/providers/academic/defaults.py`、`src/agent_search_gateway/orchestrators/__init__.py`、`src/agent_search_gateway/scheduler/__init__.py`
- Move / retire: `src/agent_search_gateway/daemon.py:46-540`
- Create: `src/agent_search_gateway/daemon/server.py`
- Modify: `src/agent_search_gateway/daemon/__init__.py`、`src/agent_search_gateway/cli/commands.py`、`src/agent_search_gateway/mcp/adapter.py`、`src/agent_search_gateway/runtime/assembly.py`、`src/agent_search_gateway/config/__init__.py`、`tests/support/acceptance.py`、`tests/support/unified_search.py`、`tests/support/instance_gateway.py`、`tests/support/unified_quotas.py`、`tests/runtime/conftest.py`
- Test: `tests/daemon/test_daemon_dispatch.py`、`tests/daemon/test_daemon_shutdown.py`、`tests/daemon/test_daemon_request_ids.py`、`tests/acceptance/test_debug_and_doctor.py`、`tests/acceptance/test_credential_pool_fetch_state.py`
- Test: `tests/daemon/test_daemon_dispatch.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_production_start_serves_instance_config_and_rejects_legacy_wire`。使用真实临时配置、独立 socket 及受控上游走 `ForegroundDaemon.start` 的正常装配路径。先改错最后一项，断言启动失败且无监听。修复后直发旧请求，再发一个合法请求。只有后者产生一次调用。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/daemon/test_daemon_dispatch.py::test_production_start_serves_instance_config_and_rejects_legacy_wire
```

预期失败，旧启动路径仍构造三套注册、旧清单或接口请求，不能完成新配置下的同连接交互。

- [ ] **Step 3: 实现最小改动**

```text
统一接通 builtin_definitions → resolve_config → Runtime.build → 监听，注册现有敏感值后才打印运行诊断
分派前检查关闭状态，使用新契约、隐私判定、请求编号及完整清单，未预期缺陷映射安全 protocol_error
关闭停止接收新工作，拒绝新请求为 daemon_shutting_down，排空已接收工作，按所有权关闭客户端和套接字
同时接通两个前端、doctor、示例和迁完的测试。移除原注册器、按接口构造的运行视图、旧编码和临时导出
逐个核对旧构造器、索引、类型、注入点、patch 字符串及配置夹具，旧语法只保留迁移和负例
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/daemon tests/doctor tests/cli tests/mcp tests/acceptance
```

预期两轮通过。不接管在用、不安全或已替换的 socket。启动分配失败、绑定失败、信号、重复关闭、关闭期间新请求和客户端断连均有断言。无错误重放，不承诺断开即取消已派发工作。旧 TOML 只给可信字段指引，daemon 直发旧选择器整批拒绝。

- [ ] **Step 5: 绿灯后重构**

把阶段内临时导出清零，检查包与模块没有重名，默认完整套件必须恢复全绿后才提交公开切换。再次执行第 4 步原命令，预期全部通过。

### Task 47: 用同一真实测试 daemon 复核成本、结果和重启发现

**Files:**

- Modify: `tests/support/instance_gateway.py`、`tests/support/instance_config.py`、`tests/support/unified_search.py:223-477`、`tests/acceptance/test_unified_search.py`、`tests/mcp/test_shared_daemon.py`、`tests/mcp/test_stdio.py`、`tests/mcp/test_streamable_http.py`
- Read: `src/agent_search_gateway/cli/parser.py`、`src/agent_search_gateway/mcp/server.py`、`src/agent_search_gateway/daemon/server.py`、`src/agent_search_gateway/runtime/assembly.py`
- Test: `tests/acceptance/test_unified_search.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_deep_override_costs_one_call_across_clients`。依照文首实例探测，先用两个 CLI 命令名和 MCP 分别完成单选 deep。每轮清理本次记录，断言精确的一次计划和一次发送，实际 body 匹配，不从结果行倒推。随后追加无覆盖与并发请求。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/acceptance/test_unified_search.py::test_deep_override_costs_one_call_across_clients
```

预期失败，旧验收场景及测试运行时只记录接口，不能区分误发 fast、参数污染或重复收费。本例先于任务 46 的接线运行红灯，待接线完成后复测，已通过的其他路径只做回归。

- [ ] **Step 3: 实现最小改动**

```text
在测试支持层按请求记录 ordinal、position、绑定值、跳过、真实发送、进程、处理阶段、OA、缓存和发布
复用 A §6.1 的独立声明和 T §1 的手写预期，按 1、2、4、6 项回放，比较整份 JSONL、正文、Status
对同一问题顺序执行 fast、deep，再并发运行不同覆盖。对冷 Fetch 用不同 URL 或等价的新初始状态
保持同一 MCP 会话，磁盘 A 改 B，重启前返回 A，停止期间离线，重启后显式查询立即返回 B，tools/list 不变
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/acceptance/test_unified_search.py tests/mcp/test_shared_daemon.py tests/mcp/test_stdio.py tests/mcp/test_streamable_http.py tests/acceptance/test_provider_options.py
```

预期两轮通过。两种 MCP 传输、两个 CLI 名和直连帧结果一致。新增一次无效尾项，观察总调用零。模拟 READY 复用时合法覆盖不触发额外费用。遇到偏差只回到对应实现任务修复，不调整手写预期。

- [ ] **Step 5: 绿灯后重构**

把行为用例分成单选、补选、顺序、并发、缓存与会话重启的独立测试，保留可复核的脱敏计数。再次执行第 4 步原命令，预期全部通过。

### Task 48: 验证目录、文档构建与两种 wheel 安装

**Files:**

- Modify: `tests/mcp/wheel_smoke.py:54-356`、`scripts/benchmark_response_decoding.py`、`tests/scripts/test_benchmark_response_decoding.py`、`tests/unit/test_package_layout.py`、`tests/unit/test_package_metadata.py`、`tests/support/installation_smoke.py`、`tests/integration/test_installation_smoke.py:35-159`
- Read: `pyproject.toml`、`scripts/build_docs.py:24-64`、`scripts/verify_pypi_distributions.py`、`.github/workflows/ci.yml`、`CONTRIBUTING.md`
- Test: `tests/unit/test_package_layout.py`

- [ ] **Step 1: 写一个失败测试**

在目标文件新增或改写 `test_every_builtin_endpoint_is_packaged_without_legacy_imports`。从独立期望表定位 40 个目录、65 个端点文件。检查模块与包互斥、AST 依赖和可加载性。检查 wheel_smoke 实际执行的配置和选择器，禁止旧接口路径或接口参数残留。

- [ ] **Step 2: 运行并核对失败原因**

```bash
asg_test tests/unit/test_package_layout.py::test_every_builtin_endpoint_is_packaged_without_legacy_imports
```

预期失败，旧 wheel 脚本仍导入 providers.defaults、按 interface 选择 LangSearch。同时复核基准脚本是否还从 web/academic 导入适配器。

- [ ] **Step 3: 实现最小改动**

```text
按文件对照表迁移最后的静态与字符串导入，更新基准脚本中 arXiv、DeepSeek、Keenable、Tavily 的构造
wheel_smoke 用真实实例配置、分阶段 processing 引用和受控 HTTP，检查精确选择、帮助与新 Status 结果
在 wheel 和 sdist 成员中逐个验证包初始化及所有模块，保留发行信息、版本接口和 console scripts
运行现有 pdoc 构建并检查首页和包参考，保持可选 SDK 在 mcp 入口内延迟加载
```

- [ ] **Step 4: 运行定向与全量测试**

```bash
asg_verify tests/unit/test_package_layout.py tests/unit/test_package_metadata.py tests/scripts tests/docs/test_installation_contract.py tests/mcp/test_entrypoint.py
```

预期两轮通过。旧模块引用和反向依赖清零。基础安装无 SDK，MCP 命令帮助可用，启动给安装提示。额外依赖安装能列工具、完成调用并退出。独立安装里两个 CLI 的帮助、版本、正文及清单相同。

- [ ] **Step 5: 绿灯后重构**

保留已满足新目录的 setuptools 发现与 pdoc 参数，只改确有依赖的脚本和检查。随后执行下方打包验收。再次执行第 4 步原命令，预期全部通过。

## 联合验收与交付

以下均为实现后的检查。分别记录已验证的代码提交、Python 版本、命令、退出状态、通过/失败/跳过数、故障原因和未运行项。本计划中的数字均为验收期望。

### 1. 单独复核调用和矩阵

- [ ] 从干净的隔离测试状态执行主场景和完整矩阵，保存按实例区分的测试断言与脱敏计数。每个用例只使用自己的测试 daemon。

```bash
asg_test tests/acceptance/test_unified_search.py::test_deep_override_costs_one_call_across_clients \
  tests/mcp/test_shared_daemon.py -v
asg_test tests/providers/test_registry.py tests/providers/test_search_input_matrix.py -v
asg_test tests/orchestrators/test_search_plan.py tests/orchestrators/test_url_fetch_flow.py \
  tests/scheduler tests/runtime/test_unified_provider_pools.py tests/observability/test_provider_option_privacy.py
```

预期均退出 0。T §1 的一次 POST、补选 2→4 项、默认 6 项与取文三次顺序可以独立复查。T §4.1 基础矩阵恰好 123 格，变体另计。把最后一项替换成非法覆盖时，无正文缓存读写、HTTP、Agent、OA 或发布副作用。

- [ ] 只给评阅者 CLI 帮助或 MCP 工具说明，请其在隔离测试环境内解释并回放以下行为。说明缺失就补例子和回归测试。

| 只看这些信息 | 能独立完成的操作 |
|---|---|
| `status` 与 Search 参数 | 区分 provider、instance 与展示字段，找到 deep，只运行一次。解释省略、重复、补选、输入不足与可能额外付费的重试。 |
| Fetch 参数 | 为 advanced 单独设置参数，解释为何前项成功、已有缓存或共享在途工作会令该覆盖没有实际发送。 |
| 两端的结果与错误 | 找到 JSONL 或 MCP 文本，区分合法空结果、无适用输入、依赖失败和明确不可用。能在迁移重启后重新查询清单。 |

### 2. 静态检查、文档和离线套件

- [ ] 在当前工作树按 `CONTRIBUTING.md` 与 `.github/workflows/ci.yml` 执行。确认 `site/` 是可重新生成的本次构建目录，构建脚本会重建该目录。如有其他人的产物，在下节隔离的候选源码目录运行构建。

```bash
uv sync --locked --all-groups --extra mcp
uv run --locked --extra mcp ruff format --check src tests scripts
uv run --locked --extra mcp ruff check .
uv run --locked --extra mcp mypy src tests scripts
WEB_SEARCH_RUN_INTEGRATION=0 ASG_RUN_INSTALLATION_SMOKE=0 uv run --locked --extra mcp pytest -q -rs
uv run --locked --group docs --extra mcp python scripts/build_docs.py
test -f site/index.html
test -f site/api/agent_search_gateway.html
! grep -F '{{PROJECT_VERSION}}' site/index.html
git diff --check 33754b7..HEAD
uv run --locked --extra mcp python scripts/check_sensitive_urls.py --base 33754b7 --head HEAD
uv audit --locked --preview-features audit-command
```

预期格式、lint、严格类型、默认测试、文档、差异和敏感地址检查成功。敏感地址脚本只检查给定的已提交区间。依赖审计可能访问外部数据源，单列结果。保留 CI 的变更提交密钥扫描与 `verify` 汇总，不以单机结果声称矩阵通过。

- [ ] 对照 CI 在 Ubuntu 的 Python 3.11、3.12、3.13、3.14 和 macOS 的 Python 3.12 分别核对以下作业。由每个作业设置其 `PYTHON_VERSION`，使用独立环境。

```bash
uv sync --locked --group dev --extra mcp --python "$PYTHON_VERSION"
WEB_SEARCH_RUN_INTEGRATION=0 ASG_RUN_INSTALLATION_SMOKE=0 uv run --locked --extra mcp pytest -v
```

### 3. 包内容与外部目录安装

- [ ] 在实现与测试提交完整后，使用本机临时目录隔离构建。确认候选 HEAD 与验收对象相符，不能遗漏未提交文件。归档只用于构建当前检出，不创建第二个 Git 工作树。若工作树本身已是干净构建目录，可直接从 `uv build` 开始。以下脚本的归档检查比较所有包源码路径，端点清单与源码的独立核对由任务 48 负责。

```bash
candidate_dir="$(mktemp -d)"
git archive --format=tar HEAD | tar -xf - -C "$candidate_dir"
(
  set -e
  cd "$candidate_dir"
  export UV_PROJECT_ENVIRONMENT=.venv
  uv build
  python3 - <<'PY'
from pathlib import Path, PurePosixPath
import tarfile
import zipfile

wheel, = Path("dist").glob("*.whl")
source, = Path("dist").glob("*.tar.gz")
expected = {p.relative_to("src").as_posix()
            for p in Path("src/agent_search_gateway").rglob("*.py")}
assert expected
with zipfile.ZipFile(wheel) as package:
    assert not (missing := expected - set(package.namelist())), sorted(missing)
with tarfile.open(source) as archive:
    names = {str(PurePosixPath(*PurePosixPath(item).parts[1:]))
             for item in archive.getnames()}
    assert not (missing := {"src/" + name for name in expected} - names), sorted(missing)
print("All source modules present in both distributions")
PY
  ASG_RUN_INSTALLATION_SMOKE=1 WEB_SEARCH_RUN_INTEGRATION=0 \
    uv run --locked --extra mcp pytest -q -rs \
    tests/integration/test_installation_smoke.py::test_candidate_wheel \
    tests/integration/test_installation_smoke.py::test_candidate_sdist \
    tests/integration/test_installation_smoke.py::test_candidate_template_install
)
```

预期只生成本次 wheel 和 sdist，模块无遗漏。安装测试可能下载构建或运行依赖。按 `tests/support/installation_smoke.py` 在独立 HOME、工具目录与 bin 路径运行，wheel 两模式、sdist、候选模板共四例通过。两种 wheel 各自用已安装解释器在源码目录外执行 `tests/mcp/wheel_smoke.py --mode base` 或 `--mode mcp`，由测试传递对应的 `--bin-dir`。核对三条命令、SDK 隔离、工具调用、退出与原配置保留。需要完整联网安装检查时，在相同构建目录单独运行下项，包含历史标签下载，网络错误不能视作拒绝旧版成功。

```bash
(
  cd "$candidate_dir" && ASG_RUN_INSTALLATION_SMOKE=1 WEB_SEARCH_RUN_INTEGRATION=0 \
    uv run --locked --extra mcp pytest -q -rs tests/integration/test_installation_smoke.py
)
```

### 4. 可选的真实服务证据

- [ ] 默认只收集，确认探测名称与准备阶段均不触发请求。

```bash
asg_test --collect-only tests/integration/test_live_tavily_and_openai.py::test_live_tavily_search_response_shape
```

- [ ] 仅当显式选定 Tavily 实测时才运行下面的单节点示例。预先确认选定实例、真实发送预算、超时和重试策略。限制尝试次数时在测试的 `build_live_config` 参数中使用 `attempts=1`，并断言没有额外实例或成员。测试节点数不等于收费次数。其他提供商按同样方法逐个选择。

```bash
WEB_SEARCH_RUN_INTEGRATION=1 ASG_RUN_INSTALLATION_SMOKE=0 \
  uv run --locked --extra mcp pytest -q -rP -rs \
  tests/integration/test_live_tavily_and_openai.py::test_live_tavily_search_response_shape
```

预期只执行选中的实例和必要依赖，记录脱敏的请求数、返回类别及是否满足预期。缺少凭据、跳过、地区限制、网络故障和上游不可用均须如实列出。不得把响应形状检查替代 T §1 的精确调用断言。

## 设计覆盖索引

| 设计章节 | 任务 | 关键证据 |
|---|---|---|
| A §§1–2、3.1、4、6.3，T §§2、8 | 1–3、22–23、37、46、48 | 包边界、依赖方向、可加载性、共享资源和发行入口 |
| A §3.2，E §4.1，T §§3.1、4.1 | 3–14、25–27 | 40 家逐文件清单、65/68 项集合、123 格输入及三组 1/1/2/1 |
| A §§3.3、5.1、6.1，E §2，T §3.2 | 15–19、22–23、37–38、42 | 声明下标、禁用校验、引用冲突、凭据与装配失败清理 |
| A §§3.4、5.3，E §§1、3.1–3.2、4，T §§1、4 | 20、24–28、47 | 整批零派发、重复项、并行隔离、论文来源、OA 缓存与独占发布 |
| A §§3.5、5.4–5.5，E §§3.3、5、8，T §5 | 18–19、21、29–33 | 三层覆盖、候选顺序、处理池、两类 Judge 故障与六种 URL 状态 |
| A §§3.6、5.7，E §6，T §6 | 17、22–23、27、30–34、37、46 | 额度、429、重试层次、取消传播、进程组与套接字归属 |
| A §§3.7、5.2、5.6、6.2，E §§7–8，T §7 | 34–41、46–47 | 诊断隔离、doctor、帧边界、错误映射、重启和两种 MCP 传输 |
| A §3.8，T §8 | 42–48、联合验收 | 旧写法拒绝、模板、费用、公开说明、安装、矩阵与 opt-in 证据 |
