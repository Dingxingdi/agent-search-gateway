# dblp v1, Decodo Search snippets and provider discovery Implementation Plan

**Goal:** 迁移 dblp 默认查询端点和示例配额，保留 Decodo 新版搜索的多段摘要，并让 CLI 与 MCP 用户凭静态说明和按需查询准确选择运行中已启用的接口。

**Architecture:** [docs/designs/architectures/20261223-dblp-decodo-status.md](../architectures/20261223-dblp-decodo-status.md)

**Error handling:** [docs/designs/error-handlings/20261223-dblp-decodo-status.md](../error-handlings/20261223-dblp-decodo-status.md)

**Testing:** [docs/designs/testings/20261223-dblp-decodo-status.md](../testings/20261223-dblp-decodo-status.md)

---

## 工作树与交付边界

继续使用 `design-dblp-decodo-status-20261223`。路径和行号以设计提交 `1d3b42f639441b1530b9bfe59192bf4f0f985424` 为准，代码基线为 `d71f1c2`（v11.1.0）。后续按符号定位。[#156](https://github.com/Dingxingdi/agent-search-gateway/issues/156) 的 dblp 验收要分别证明请求发往 v1、结果仍指向论文记录、空命中与请求失败能区分。

验收提供商发现时，让已列出工具的 MCP 客户端保持连接。修改磁盘配置后，它查询到的仍是运行中守护进程 A 的接口。停止 A 时读到离线结果，启动 B 后下次显式调用立即读到 B。两个 CLI 命令看到相同的接口。这些查询不产生提供商请求，也无需等待刷新周期。

不改用户 TOML、历史设计、版本、依赖、锁文件或发布标签。保留现有 Search / Fetch 参数、选择顺序、额度身份、重试、缓存、安全检查、结果文件和 MCP 传输。不探测账户、模型或健康状况，不添加定时器、通知、动态枚举或强制前置调用。`status` 无参数，CLI 不加 `--providers` 或 `--json`。线上证据单独选择，开发和回归默认离线。

## 文件分工与顺序

| 任务 | 修改位置 | 负责的行为 |
|---|---|---|
| 1–2 | `src/agent_search_gateway/providers/academic/dblp.py`、`config.example.toml`、`RELEASING.md`、`tests/support/template_config.py`、`tests/support/provider_option_examples.py` | 适配器默认值、两套示例配置、版本和真实请求断言 |
| 3–4 | `src/agent_search_gateway/providers/web/decodo.py`、`config.example.toml`、`tests/support/provider_option_examples.py` | 逐响应选数组，逐行合并摘要，验证可选参数 |
| 5 | `src/agent_search_gateway/models.py`、`src/agent_search_gateway/runtime.py`、`src/agent_search_gateway/daemon.py`、`tests/support/acceptance.py` | 公开接口类型、只读快照和运行时契约 |
| 6–7 | `src/agent_search_gateway/models.py`、`src/agent_search_gateway/protocol.py`、`src/agent_search_gateway/daemon.py` | 新请求、生命周期检查和有界响应 |
| 8–10 | `src/agent_search_gateway/status.py`、`src/agent_search_gateway/socket_probe.py`、`src/agent_search_gateway/protocol.py` | 两层校验、单连接查询、CLI 展示 |
| 11–13 | `src/agent_search_gateway/mcp/adapter.py`、`src/agent_search_gateway/mcp/server.py`、`src/agent_search_gateway/cli.py`、`src/agent_search_gateway/mcp/__main__.py` | MCP 三工具分派、逐字段说明、CLI 帮助和示例 |
| 14 | `tests/integration/test_live_zenrows_decodo.py`、`tests/unit/test_zenrows_decodo_live_evidence.py` | 独立核对新版与旧版响应，限制证据输出 |
| 15–16 | `tests/support/live_config.py`、新建 `tests/integration/test_live_dblp.py` 和 `tests/unit/test_dblp_live_evidence.py` | 匿名模板副本、限次请求、上游响应和聚合证据 |
| 17–18 | `README.md`、`docs/public-interface.md`、`docs/provider-rate-limits.md`、`tests/integration/README.md`、`CHANGELOG.md`、`tests/mcp/wheel_smoke.py` | 迁移、工具契约、文档示例、安装包与跨会话验收 |

各任务下列出具体测试。除上述两个探测文件，另新建 `tests/status/test_reader.py` 隔离流和计时测试。按表顺序实施，避免同时改写模板、协议或同一份测试。下列现有调用关系是实现和回归的依据。

- `src/agent_search_gateway/provider_config.py:935-985` 保留声明顺序，后处理引用也会置 `active=True`。清单只取 `ResolvedProvider.interfaces` 的公开键。`src/agent_search_gateway/orchestrators/search_plan.py:41-63,217-263` 才负责按输入、条目和接口筛选。
- `src/agent_search_gateway/providers/pooled.py:65-90,142-230` 绑定选项。`src/agent_search_gateway/credential_pool.py:211-276` 在 `ExecutionFailure` 后按现有预算换未试成员。`src/agent_search_gateway/providers/http.py:93-125,430-509,877-885` 与 `src/agent_search_gateway/rate_limit.py:49-111` 负责每次真实尝试、退避和冷却。
- `src/agent_search_gateway/orchestrators/search.py:158-249,465-529` 先按计划收集，再接纳网页和聚合论文。`src/agent_search_gateway/orchestrators/fetch.py:37-163` 在复用 URL 前校验选项。`src/agent_search_gateway/scheduler/fetch.py` 决定候选与后续提供商。以上共享逻辑作为回归边界。
- 帮助和工具文案以架构第 6.3、6.4 节的英文原文为准。允许终端换行，保留示例的引号、大小写和参数结构。文案可静态引用示例别名，但不能将它们说成当前可用的列表。

## 测试约定

从工作树根目录开始。先确认分支、基线和当前改动。检查工作树差异，保留并发修改。以下 Bash 函数仅用于本会话。每一轮先加一个能区分新旧行为的断言，确认失败原因后只实现该行为。矩阵中其余变化各自重复这个循环。既有行为的保护用例可以直接通过，不为制造失败改坏已有代码。收集错误、导入失败或测试夹具错误不算红灯。新类型尚不存在时从已存在的入口断言可观察结果，直接测试新接口时，让断言同时覆盖正常结果和拒绝分支。

```bash
git branch --show-current
git merge-base --is-ancestor 1d3b42f639441b1530b9bfe59192bf4f0f985424 HEAD
export UV_PROJECT_ENVIRONMENT=.venv
export WEB_SEARCH_RUN_INTEGRATION=0 ASG_RUN_INSTALLATION_SMOKE=0
uv sync --locked --group dev --extra mcp

gateway_test() {
  WEB_SEARCH_RUN_INTEGRATION=0 ASG_RUN_INSTALLATION_SMOKE=0 \
    uv run --locked --extra mcp python -m pytest -q "$@"
}
gateway_verify() {
  gateway_test "$@" && gateway_test
}
gateway_test tests/providers/academic/test_dblp.py tests/providers/web/test_decodo.py \
  tests/status tests/unit/test_protocol_codec.py tests/cli/test_cli.py \
  tests/mcp/test_server.py tests/unit/test_zenrows_decodo_live_evidence.py
```

预期分支同上，祖先检查退出 0，现有离线用例通过。测试设计记录的 945 项是旧基线数据，不固定新数量。`gateway_verify` 先跑指定文件，成功后再跑完整离线套件。每次绿灯均要求命令退出 0，检查跳过原因，不能靠跳过新测试过关。第 5 步复用本任务第 4 步的完整命令。使用私有短路径、合成环境、真实解析器和运行时，在传输或时钟边界替换外部依赖。禁止访问日常 daemon，禁止为测试给产品增加开关。

### Task 1: 让省略端点的 dblp GET 走 v1

**Files:**

- Modify: `src/agent_search_gateway/providers/academic/dblp.py:31`
- Test: `tests/providers/academic/test_dblp.py:19-145`、`tests/runtime/test_academic_runtime_assembly.py:207-278`
- Read: `tests/fixtures/providers/academic/dblp/search.xml`、`src/agent_search_gateway/providers/academic/defaults.py:54-62`、`src/agent_search_gateway/academic/aggregator.py:93-111`

- [ ] **Step 1: 写一个失败测试**

把 `test_dblp_maps_publication_xml_and_uses_stable_key` 的 URL 预期改为 `https://api.dblp.org/v1/search/publ/api`。用现有 XML 调一次 `DblpProvider(executor).search("structured search")`，仍只见一次 GET，参数只有 `q` 和 `format=xml`。

- [ ] **Step 2: 核对失败原因**

```bash
gateway_test tests/providers/academic/test_dblp.py::test_dblp_maps_publication_xml_and_uses_stable_key
```

应仅因实际请求仍发向 `https://dblp.org/search/publ/api` 失败，命中链接断言继续通过。

- [ ] **Step 3: 做最小改动**

```text
_DEFAULT_API_URL ← "https://api.dblp.org/v1/search/publ/api"
DblpProvider.__init__ 继续保存调用方传入的 api_url
_search_params 继续用 compose_parameters 合并 q、format 和显式选项
```

追加独立保护用例。用真实注册表、无密钥的单成员和 `httpx.MockTransport` 走 `Runtime.build`。分别省略地址、提供原官网地址、提供带路径前缀的自定义地址。校验编码后的关键词、仅问题输入、两者都有时优先词组、显式 `h` 和不自动添加 `app`。原地址或自定义地址返回 403 也不得换主机。保留 `q/format/jsonp` 保护。补齐联合验收 1 的 HTTP 和 XML 用例，检查诊断分类与发送次数。

- [ ] **Step 4: 运行相关测试和完整离线套件**

```bash
gateway_verify tests/providers/academic/test_dblp.py \
  tests/runtime/test_academic_runtime_assembly.py tests/runtime/test_provider_defaults.py \
  tests/providers/test_provider_options.py
```

通过。复用混排标题、双作者、首个有效 `ee` 的 DOI、日期和 venue。删除有效行的 `info@key` 后能从记录 URL 恢复标识。用无效可选元数据、缺标题、缺链接和缺身份分别检查容错。经 `PaperAggregator(("dblp",)).aggregate(hits)` 验证 `identifiers.dblp_key` 和 `https://dblp.org/rec/…`。混合两行的接收、接纳、拒绝计数应为 2、1、1。全拒绝与直接空 `hits` 的接收数不同。

- [ ] **Step 5: 保持测试通过并整理**

复用现有 XML 和计数助手。保留专测显式自定义路径的 `tests/support/provider_option_cases.py:1591-1616`。重跑第 4 步，两轮测试均应通过。

### Task 2: 绑定示例中的应用标识和两套速率策略

**Files:**

- Modify: `config.example.toml:551-560`、`tests/support/template_config.py:73-107,128-132`、`tests/support/provider_option_examples.py:169-229`
- Test: `tests/docs/test_documented_config.py:91-93,175-223,692-756,1227-1253`、`tests/runtime/test_rate_gate.py:159-259`、`tests/runtime/test_academic_runtime_assembly.py`
- Docs: `RELEASING.md:7`
- Read: `src/agent_search_gateway/__init__.py:3`、`tests/support/search_input_cases.py:203-221`、`tests/support/unified_quotas.py:85-105`

- [ ] **Step 1: 写一个失败测试**

新增 `test_dblp_template_identifies_this_package`。解析真实模板，以 `agent_search_gateway.__version__` 拼出期望值，比较 `providers.dblp.academic.extra_body` 与只含 `app` 的字典。独立检查地址、一个凭据成员及开关。不要让缺字段变成 `KeyError`。

- [ ] **Step 2: 核对失败原因**

```bash
gateway_test tests/docs/test_documented_config.py::test_dblp_template_identifies_this_package
```

旧模板没有 `app`。下一轮分别用过期标识、错放到凭据、无关额外默认值和模拟预发布版本验证模板守卫。

- [ ] **Step 3: 做最小改动**

按架构 3.1 的 TOML 块整体替换原表，保留注释的 `h = 10`。更新 `assert_fresh_template` 的 `_ACADEMIC` 地址以及 `native` 精确全集。Linkup 的 `depth`、alphaXiv 的 `difficulty` 之外仅允许下列新增项。发布准备第 1 步同时更新模板的完整 Python 版本，包含 `rcN` 或 `aN`，本次值为 `agent-search-gateway_11.1.0`。

```text
("academic", "dblp") → {"app": "agent-search-gateway_" + __version__}
有标识   academic.enabled=true，app 在 [[providers.dblp.credentials]] 之前
         该成员 api_url 为 v1，最短间隔 0.5 秒，滚动窗口 [(20,10),(120,60)]
匿名     从独立副本删掉 app，用注释块同时替换间隔和整个窗口数组
         最短间隔 1 秒，滚动窗口 [(10,10),(60,60),(600,86400)]
```

- 更新 `expected_windows` 和 `intervals`。用 `tomllib` 分别解析原模板和按注释切换后的副本，经 `resolve_config` 检查 `credentials[0].rate_policy`。过期副本应能启动，只有仓库模板守卫报错。用临时副本模拟版本后缀，禁止修改真实版本文件。
- `check_example_request` 用 `case.path` 注册假路由。仅在模板的 dblp 分支上将该分支的 `path` 替换为独立预期 `/v1/search/publ/api`，另断言精确源 `https://api.dblp.org`。`test_uncommented_option_reaches_only_its_operation` 对 dblp 的 `h` 示例向 `check_example_request` 传入含版本化 `app` 的完整预期，校验 GET 键序 `q, format, app, h`。`test_provider_default_migration_reproduces_v9_requests` 以旧 `extra_body` 整体替换模板，继续只期望原来的 `h`。不要从捕获请求反算预期。
- 将两套解析后的策略交给 `RateGate` 和手动时钟。从 0 开始，分别在间隔前、恰好 0.5/1 秒、10 秒和 60 秒检查许可。匿名第 600 次在 599 秒，第 601 次最早在 86400 秒。带标识在 600 次后无日窗。通过同一运行时两次调用，第二次覆盖 `app` 或 `h`，确认实际发送仍受同一凭据计时。

- [ ] **Step 4: 运行相关测试和完整离线套件**

```bash
gateway_verify tests/docs/test_documented_config.py tests/docs/test_installation_template.py \
  tests/runtime/test_rate_gate.py tests/runtime/test_academic_runtime_assembly.py \
  tests/runtime/test_provider_defaults.py
```

两套配置均解析成功，模板外没有运行时版本校验，调用间隔由凭据决定。虚拟时钟无需真实等待一天。

- [ ] **Step 5: 保持测试通过并整理**

删除旧的两秒假设。沿用版本来源、原安装器和已有 v9 样例，不给适配器加入发行逻辑。重跑第 4 步，两轮测试均应通过。

### Task 3: 保留 Decodo 所选数组并合并新版 outline

**Files:**

- Modify: `src/agent_search_gateway/providers/web/decodo.py:37-60,170-196,223-234`
- Test: `tests/providers/web/test_decodo.py:40-168,259-384`、`tests/acceptance/test_zenrows_decodo.py:45-65,415-444`、`tests/providers/web/test_zenrows_decodo_redaction.py:85-125`
- Read: `src/agent_search_gateway/providers/web/common.py:166-169,259-297`、`tests/providers/web/test_search_result_tolerance.py:1380-1436`

- [ ] **Step 1: 写一个失败测试**

新增 `test_updated_outline_keeps_distinct_snippets_in_order`。让同一个适配器先收到 `status="done"`、`search_results` 中一行含 `title="T"`、合法链接、`description="A"` 及 `outline=[" A ",null,"A","B","","a"]`。断言 `KeywordSearchHit.snippet == "A B a"`，原载荷未改变。

- [ ] **Step 2: 核对失败原因**

```bash
gateway_test tests/providers/web/test_decodo.py::test_updated_outline_keeps_distinct_snippets_in_order
```

当前只取到 `A`，少了第二条和不同大小写的分段。

- [ ] **Step 3: 做最小改动**

```text
_search_results(payload: object, provider: str) -> tuple[str, list[object]]
  先执行原有 object、string、status == "done" 检查
  key ← "search_results" if 键存在 else "organic"
  return key, require_list(root.get(key), provider, "search", key)

_updated_snippet(row: Mapping[str, object]) -> object
  仅在 outline 为 list 时顺序遍历
  逐项保留可编码为 UTF-8 的 str，strip 两端，忽略空值和完全相同的重复项
  有保留项 → 以一个空格连接
  否则 → 原样返回 row.get("description")

DecodoAdapter.search
  在 parser_diagnostics 中解包 key, rows
  非字典原样交下游，对象只投影 link、title、snippet
  新数组用 _updated_snippet，organic 永远用原 description
  交给 keyword_hits_from_results(..., url_key="link")
```

- 同一实例交替跑新版、旧版、新版。新版有值或空数组都优先，存在但为 null、标量或对象则失败。只有键缺失才接受旧版数组。`_search_response_diagnostics` 调用同一判别函数，保留 `failed` 与缺失、非字符串、未知状态、非对象、无效 JSON 的分类差异。诊断回调故障不能影响解析。
- 独立覆盖 `["A  B",{},7,["X"],"C"] → "A  B C"`、标点、畸形 description 配有效大纲、孤立代理码后跟 `"Good"`。该例用 ASCII 转义 JSON 字节构造，避免测试客户端提前编码失败。缺少、非数组、空或全部无效的大纲均回退。原描述 `" Fallback "` 在候选中原样保存，公开摘要为 `"Fallback"`。描述为 null 或缺省时候选为空、下游取标题，错误类型仍拒绝此行。
- 经真实 Search 流程检查非对象、坏标题、空链接、无可用摘要、损坏的已知跳转、带元数据的普通非法 URL。前几项跳行，最后一项使提供商暂存失败。检查分阶段计数、顺序、首个可用 URL 去重、`NEED_FETCH` 与两个空正文字段。

- [ ] **Step 4: 运行相关测试和完整离线套件**

```bash
gateway_verify tests/providers/web/test_decodo.py \
  tests/providers/web/test_search_result_tolerance.py \
  tests/providers/web/test_zenrows_decodo_redaction.py tests/acceptance/test_zenrows_decodo.py
```

新版新片段进入公开 `abstract`，旧版忽略大纲。没有额外网络请求。带标记的内容只出现在应返回的结果，Search 的 `preview_bodies=False`、私有选项抑制及密钥脱敏仍生效。

- [ ] **Step 5: 保持测试通过并整理**

把去重集合限制在一行内。保持候选验证器、Fetch 解码、HTTP 和 URLStore 原状。重跑第 4 步，两轮测试均应通过。

### Task 4: 验证两个 Decodo 可选参数和原有 Fetch 行为

**Files:**

- Modify: `config.example.toml:210-225`、`tests/support/provider_option_examples.py:45-49`
- Test: `tests/docs/test_documented_config.py:175-223,1656-1674`、`tests/acceptance/test_zenrows_decodo.py:315-414,736-808,858-1040`
- Read: `src/agent_search_gateway/providers/web/decodo.py:63-151,198-214`、`tests/support/provider_option_cases.py:519-540`

- [ ] **Step 1: 写一个失败测试**

先向 `EXAMPLES` 加入 `(("web","decodo","search"),"limit",20)`，运行核对注释全集的测试。再单独为 `(("web","decodo","fetch"),"main_content",True)` 重复。

- [ ] **Step 2: 核对失败原因**

```bash
gateway_test tests/docs/test_documented_config.py::test_commented_native_options_match_review
```

期望集合中有新字段，模板中找不到对应的接口注释。

- [ ] **Step 3: 做最小改动**

在 `[providers.decodo]` 内、凭据表前按架构 3.2 放入两条英文说明及注释，保留两项 `enabled = false`、单个 Bearer 凭据与每秒 10 次共享起点。

```toml
# web.extra_body.limit = 20
# fetch.extra_body.main_content = true
```

用现有去注释测试每次只开一个参数。直接检查 POST 的完整 JSON 和 Authorization。默认 `/v1/search` 只有 `query`，默认 `/v1/scrape` 只有规范化 `url` 和布尔 `markdown=true`。分别加整数 20 和布尔 true 后另一操作不受影响。保留受保护字段拒绝。即使缓存已有正文也要先验证 URL、授权和选项。拒绝后不得删参数重发、翻页或探测版本。

回放纯 Markdown、普通 JSON 页面、语法错误、非语法解码错误和有界深层检查。已识别封装必须单行、非空 `task_id`、整型且非布尔的完成态 2xx（排除 202/204）、非空字符串正文。深层已标记、缺字段和多行均不能泄漏成正文。外层 200 内层 429 不能触发 HTTP 重试或共享冷却。

- [ ] **Step 4: 运行相关测试和完整离线套件**

```bash
gateway_verify tests/docs/test_documented_config.py tests/providers/web/test_decodo.py \
  tests/providers/test_provider_options.py tests/acceptance/test_zenrows_decodo.py \
  tests/scheduler/test_fetch_outcomes.py tests/orchestrators/test_url_fetch_flow.py
```

仅显式启用的参数到达对应操作。候选失败继续已有调度，无适用源为 `no_url_fetch_providers`，纯执行耗尽为 `all_providers_failed` 且不永久标记不可用。有语义拒绝并耗尽或安全拒绝时返回原不可用文本，必需模型阶段失败保留 `llm_stage_failed`。

- [ ] **Step 5: 保持测试通过并整理**

复用既有 Fetch 和共享限额用例。只给缺失的边界增加输入，不扩展生产配置语法。重跑第 4 步，两轮测试均应通过。

### Task 5: 从成功装配的运行时取得有序公开接口

**Files:**

- Modify: `src/agent_search_gateway/models.py:9-16`、`src/agent_search_gateway/runtime.py:543-584,657-669`、`src/agent_search_gateway/daemon.py:53-66`
- Modify: `tests/daemon/test_daemon_dispatch.py:123-132`、`tests/daemon/test_daemon_debug.py:47`、`tests/daemon/test_daemon_shutdown.py:53`、`tests/daemon/test_daemon_request_ids.py:39`、`tests/support/acceptance.py:63-65,207-210,261-266`
- Test: `tests/runtime/test_runtime_assembly.py:1921-1986`、`tests/runtime/test_runtime_resources.py`
- Read: `src/agent_search_gateway/provider_config.py:129-141,935-985`、`src/agent_search_gateway/providers/catalog.py:18,67-74`

- [ ] **Step 1: 写一个失败测试**

在 `test_runtime_assembles_architecture_example_in_declaration_order` 中对装配完成的 `runtime.public_providers` 加精确元组断言。先用 `getattr(runtime, "public_providers", None)` 得到可比较结果。已有配置的 Fetch 排序不同于声明顺序，正好可检测错误排序。

- [ ] **Step 2: 核对失败原因**

```bash
gateway_test tests/runtime/test_runtime_assembly.py::test_runtime_assembles_architecture_example_in_declaration_order
```

现有运行时没有这个属性。期望顺序为 deepseek、deepseek_llm、valyu、antigravity，首个接口组为 web 和 fetch，后三个均为 web、academic 和 fetch。

- [ ] **Step 3: 做最小改动**

```text
models.py
  PublicInterface: TypeAlias = Literal["web", "academic", "fetch"]
  PUBLIC_INTERFACES: tuple[PublicInterface, ...] = ("web", "academic", "fetch")
  ProviderInventory: TypeAlias = tuple[tuple[str, tuple[PublicInterface, ...]], ...]

Runtime.build 的现有 resources.close_on_error 块内，构造 cls 前
  按 config.providers 顺序取每个 provider
  labels ← 依 PUBLIC_INTERFACES 顺序收集在 provider.interfaces 中的键
  labels 非空才收录 (provider.name, labels)
  将整个元组传入 Runtime.__init__，以只读属性 public_providers 暴露
RuntimeLike.public_providers -> ProviderInventory
```

补齐所有带 `option_privacy` 的 daemon 替身。纯调度替身可用类型明确的空元组，验收替身按实际假提供商填写。`FilteringAcceptanceRuntime` 中后处理别名 `fetch_only` 没有公开接口，公开的 `fetch` 应保留。成功后测试直接访问属性。

另用真实解析配置排列乱序接口、两个凭据、大小写敏感的自定义 LLM、兼有后处理与公开搜索的模型、仅 Fetch 且 URL 受限的源、禁用项、仅后处理模型和 Unpaywall。验证去除内部接口、一名一行、空元组、元组不可修改。装配或绑定失败时检查资源关闭且无可服务的快照。

- [ ] **Step 4: 运行相关测试和完整离线套件**

```bash
gateway_verify tests/runtime/test_runtime_assembly.py tests/runtime/test_runtime_resources.py \
  tests/daemon tests/acceptance/test_gateway_workflows.py
```

声明顺序和接口顺序分别稳定。注册表、活跃标志、凭据数、Fetch 排序、调用者输入均不参与过滤。没有新增配置对象或清单日志。

- [ ] **Step 5: 保持测试通过并整理**

只保留名称与字符串元组，调试表示不输出清单。删除过渡性的 `getattr`。重跑第 4 步，两轮测试均应通过。

### Task 6: 增加严格的 status 请求帧

**Files:**

- Modify: `src/agent_search_gateway/models.py:150-155`、`src/agent_search_gateway/protocol.py:11-27,56-81,137-160`
- Test: `tests/unit/test_protocol_codec.py:80-124,139-192,311-368`

- [ ] **Step 1: 写一个失败测试**

新增 `test_status_round_trips_one_exact_control_frame`。向 `NDJSONDecoder.feed` 分两次送入 `b'{"type":"status"}\n'`，第一段无产出，第二段解出一个非错误请求。经 `encode_request` 回写的字节必须完全相同。

- [ ] **Step 2: 核对失败原因**

```bash
gateway_test tests/unit/test_protocol_codec.py::test_status_round_trips_one_exact_control_frame
```

当前解出 `bad_request / Unknown request type`。先观察这个结果，再在测试中导入新类。

- [ ] **Step 3: 做最小改动**

```text
models.StatusRequest 为空的 frozen、slots dataclass，加入 Request 联合
decode_request_frame 识别 status 时要求 set(payload) == {"type"}
  多字段 → 保持现有 schema 错误的 bad_request
  正确 → StatusRequest()
_request_payload 遇 StatusRequest 仅返回 {"type":"status"}
```

补测冻结语义、额外字段（包括 null）、重复键、错误类型、非法 UTF-8、转义的孤立代理码和坏帧后紧接好帧。用 JSON 的合法空白填充到换行前 1 MiB，超一字节只产生一次错误，后续帧仍能解码。复用原 Search、Fetch、shutdown 的字节和拒绝测试。

- [ ] **Step 4: 运行相关测试和完整离线套件**

```bash
gateway_verify tests/unit/test_protocol_codec.py tests/unit/test_socket_client.py
```

控制帧精确往返，旧请求及 1 MiB / 8 MiB 两个界限不变，`parse_response_frame` 仍严格验证成功和错误外层。

- [ ] **Step 5: 保持测试通过并整理**

复用 shutdown 的精确字段检查，保持两种控制请求类型独立。重跑第 4 步，两轮测试均应通过。

### Task 7: 在生命周期锁内读取快照，在锁外返回结果

**Files:**

- Modify: `src/agent_search_gateway/daemon.py:284-320,335-349`、`src/agent_search_gateway/protocol.py:163-181`
- Test: `tests/daemon/test_daemon_dispatch.py:123-171,392-470`、`tests/daemon/test_daemon_shutdown.py`、`tests/daemon/test_daemon_request_ids.py`、`tests/daemon/test_daemon_debug.py`

- [ ] **Step 1: 写一个失败测试**

新增 `test_status_returns_public_interfaces_without_a_request_id`。用 `_FakeRuntime` 提供 `(("valyu", ("web", "academic")),)`，让申请 ID 的工厂一旦调用就失败。通过私有 socket 发送 `StatusRequest()`，先验 `SuccessResponse`，再独立解码 `text` 并精确比较。

- [ ] **Step 2: 核对失败原因**

```bash
gateway_test tests/daemon/test_daemon_dispatch.py::test_status_returns_public_interfaces_without_a_request_id
```

解码已经通过，但 `_dispatch` 的非业务请求保护分支仍返回 `bad_request`。

- [ ] **Step 3: 做最小改动**

```text
ForegroundDaemon._dispatch 在业务类型检查和 reserve 之前处理 StatusRequest
  async with self._state_lock
    若 self._shutting_down → ErrorResponse(ErrorCode.DAEMON_SHUTTING_DOWN, "Daemon is shutting down")
    只取得 self._require_runtime().public_providers 的不可变引用
  离开锁，把 {"running":true,"providers":dict(快照)} 编为紧凑 JSON 字符串
  return SuccessResponse(text)

_handle_connection 对 StatusRequest 的回复使用 protocol.encode_status_response(response)
  先以现有 encode_response 生成最终字节
  换行前长度大于 _MAX_RESPONSE_FRAME_BYTES → 编码一个固定的 PROTOCOL_ERROR 错误帧
  否则原样发送，写入和 drain 都在锁外
其余请求保持原 encode_response 路径
```

在其他工作流阻塞时读取状态。在同一已接受连接上令停机先取得锁，再发 status，要求标准停机错误。另用可控 writer 卡住 `drain`，断言停机仍能取得锁。旧客户端只连接即 EOF 不创建工作流。测试含大量反斜杠的合法别名，分别让双层编码后的帧恰好 8 MiB 和多出一字节。无法装入的响应不能截断、拆包或输出部分名称。

- [ ] **Step 4: 运行相关测试和完整离线套件**

```bash
gateway_verify tests/daemon tests/unit/test_protocol_codec.py \
  tests/observability/test_provider_option_privacy.py
```

空清单发送 `{"running":true,"providers":{}}` 的内层 JSON。比较前后的 ID 序列、活动任务、结果目录、URL 记录、凭据选择、许可、调用记录及停机状态，均无新增业务动作。错误输出和日志不含快照或私有标记。

- [ ] **Step 5: 保持测试通过并整理**

使用 `_MAX_RESPONSE_FRAME_BYTES` 的唯一定义。保留 `_dispatch_business`、现有启动清理和 shutdown 排空顺序。重跑第 4 步，两轮测试均应通过。

### Task 8: 严格解析整份清单，保留与连接状态的区别

**Files:**

- Modify: `src/agent_search_gateway/status.py:1-11`
- Create: `tests/status/test_reader.py`
- Test: `tests/status/test_reader.py`、`tests/unit/test_protocol_codec.py:103-123`
- Read: `src/agent_search_gateway/provider_options.py:72-125`、`src/agent_search_gateway/protocol.py:182-206`

- [ ] **Step 1: 写一个失败测试**

在新测试文件中写 `test_status_rejects_one_bad_row_after_a_valid_row`。用 `encode_response(SuccessResponse(text))` 生成字节，去掉结尾换行后交给 `parse_response_frame`，内层为 `{"running":true,"providers":{"Good":["web"],"Bad":["resolve"]}}`。先用 `getattr(status, "parse_inventory", None)` 断言模块提供可调用的解析器，避免测试收集失败。在同一测试中断言只保留 Good 的对照得到 `(("Good", ("web",)),)`，再断言包含 Bad 的整份回复得到 `None`。

- [ ] **Step 2: 核对失败原因**

```bash
gateway_test tests/status/test_reader.py::test_status_rejects_one_bad_row_after_a_valid_row
```

当前模块没有清单解析器。先让合法清单通过，再看未校验标签时的失败。`resolve` 符合 JSON 语法，但含有它的清单必须整体拒绝。

- [ ] **Step 3: 做最小改动**

```text
StatusObservation（frozen, slots）
  probe: SocketProbeResult
  providers: ProviderInventory | None
  shutting_down: bool = False

parse_inventory(text: str) -> ProviderInventory | None
  用 strict_json_loads 解析，遇 OptionError 即返回 None
  仅允许键集 {running, providers}，running is True，providers 为 dict
  按对象顺序迭代。name.strip() 必须非空，原名不含 :，保存未裁剪的原名
  labels 必须为非空 list，每项先验 str 再验证属于 PUBLIC_INTERFACES 且不重复
  任一失败 → None。全部成功 → 不可变元组，空对象 → ()
```

每个失效条件单独参数化。覆盖内外层重复键（含等价转义）、额外键、`ok=1`、非字符串 text、假值或数字 running、空白名、冒号、无效 Unicode、空列表、重复标签、未知标签、嵌套对象、错误容器。内层允许前后空格、非 ASCII、换行等合法别名并精确保留。`strict_json_loads` 已校验 Unicode、重复键和非有限数。不要把无效结果转成空字典。

- [ ] **Step 4: 运行相关测试和完整离线套件**

```bash
gateway_verify tests/status/test_reader.py tests/unit/test_protocol_codec.py
```

错误外层由协议处理，错误内层整份丢弃，`()` 是有效空清单。不得把原字符串、解析器异常或陌生字段存入观察对象或日志。

- [ ] **Step 5: 保持测试通过并整理**

移除临时的模块属性检查，直接调用并核对两个返回值。将有效标签收窄到 `PublicInterface` 后组元组。客户端不增加字母表、大小写转换或排序限制。重跑第 4 步，两轮测试均应通过。

### Task 9: 在一次受检连接上完成查询并限定等待时间

**Files:**

- Modify: `src/agent_search_gateway/socket_probe.py:31-69`、`src/agent_search_gateway/protocol.py:209-238`、`src/agent_search_gateway/status.py:1-17`
- Test: `tests/status/test_reader.py`、`tests/unit/test_socket_probe.py:10-132`、`tests/unit/test_socket_client.py:42-249`、`tests/daemon/test_daemon_dispatch.py:392-470`

- [ ] **Step 1: 写一个失败测试**

新增 `test_read_status_exchanges_one_frame_on_the_checked_connection`。私有 Unix 监听器逐连接计数，用 `readline()` 记录帧，收到后立即发有效清单，接着读到 EOF。先通过现有 `run_status` 记录显式查询行为。抽出 `read_status(path)` 后让此用例直接检验读取结果，CLI 集成由任务 10 覆盖。断言只收到一次 `b'{"type":"status"}\n'` 且观察为 LIVE 和精确清单。

- [ ] **Step 2: 核对失败原因**

```bash
gateway_test tests/status/test_reader.py::test_read_status_exchanges_one_frame_on_the_checked_connection
```

基线连接成功却只记到空字节。原有启动探测的零字节测试始终要通过。

- [ ] **Step 3: 做最小改动**

```text
async socket_probe.connect_checked(path: Path, *, timeout_seconds: float, connector: SocketConnector)
  -> tuple[SocketProbeResult, tuple[asyncio.StreamReader, asyncio.StreamWriter] | None]
  提取原 lstat、类型、设备/inode、一次限时 connector(path=path) 和原异常分类
  成功返回 LIVE 和未关闭的流，失败返回原分类和 None
probe_unix_socket(...) 继续调用上述函数，成功只关闭，保持原签名和启动语义

async protocol.open_daemon_stream(*, path: Path) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]
  await asyncio.open_unix_connection(path=path, limit=_MAX_RESPONSE_FRAME_BYTES)
async protocol.exchange_request(reader, writer, request: Request, *, response_timeout_seconds: float | None) -> Response
  提取 send_request 的 encode_request、write、drain、限长 readline、换行验证和 parse_response_frame
send_request 保留原参数、DaemonUnavailable 映射、关闭责任和仅作用于读取的 timeout

async status.read_status(socket_file: Path) -> StatusObservation
  probe, streams ← await connect_checked(..., timeout_seconds=SOCKET_PROBE_TIMEOUT_SECONDS,
                                          connector=open_daemon_stream)
  没有流 → StatusObservation(probe, None)
  try
    单个 asyncio.timeout(2.0) 内执行 await exchange_request(..., StatusRequest(), response_timeout_seconds=None)
    SuccessResponse → StatusObservation(probe, parse_inventory(response.text))
    ErrorResponse   → StatusObservation(probe, None, response.error is ErrorCode.DAEMON_SHUTTING_DOWN)
  限时到期、OSError 或 ProtocolFailure → StatusObservation(probe, None)
  finally
    调用 writer.close()，对 wait_closed() 单独给短而有限的清理时间
    仅隔离清理本身的普通异常，外部取消和中断向上传播
```

首次连接上限仍为 2 秒。写入、排空、等待整行共用之后的 2 秒，分片不重置。把异常处理限制在对应阶段。用事件、脚本流和可替换的局部时间常量控制时序。验证连接消失、拒绝、超时、权限、非 socket 和符号链接。验证大于默认流缓冲但合法、恰好 8 MiB、超限、无换行、早 EOF、非法字节、慢分片、断管、重置、旧版 `bad_request`、真实停机、关闭报错或卡住、排空/读取/关闭时取消。已完成结果不能被清理错误覆盖，超时后不能再无限等待。

- [ ] **Step 4: 运行相关测试和完整离线套件**

```bash
gateway_verify tests/status/test_reader.py tests/unit/test_socket_probe.py \
  tests/unit/test_socket_client.py tests/daemon/test_daemon_dispatch.py
```

每次至多一次连接。连接成功后的错误仍为 LIVE，只有有效停机错误置 `shutting_down=True`。旧业务请求默认无限等待，显式读取超时原样生效。所有持有的 writer 都关闭，启动探测只读且零写入。

- [ ] **Step 5: 保持测试通过并整理**

同一份流编解码供两条路径使用，禁止先 probe 再 send_request。不要在通用探测函数中捕获交换阶段异常或修复路径。重跑第 4 步，两轮测试均应通过。

### Task 10: 保持 CLI 退出码并安全显示全部已启用接口

**Files:**

- Modify: `src/agent_search_gateway/status.py:11-43`
- Test: `tests/status/test_status.py:11-144`、`tests/status/test_socket.py:48-91`、`tests/cli/test_cli.py:842-1029`、`tests/acceptance/test_debug_and_doctor.py:455-575,615-736,753-875`
- Read: `src/agent_search_gateway/cli.py:49-64,237-242`

- [ ] **Step 1: 写一个失败测试**

把原监听器用例改为 `test_status_live_prints_all_public_rows`。用 `readline()` 回答含 `tavily` 和 `dblp` 的有效响应。先验 stdout、退出码和 stderr，再验一条精确控制帧。若对端直接 EOF 就记录空字节并退出，不能让测试等到超时。

- [ ] **Step 2: 核对失败原因**

```bash
gateway_test tests/status/test_socket.py::test_status_live_prints_all_public_rows
```

旧 `run_status` 仅返回首行，没有清单。

- [ ] **Step 3: 做最小改动**

将 `async def run_status(socket_file, *, stdout, status_reader=read_status) -> int` 的注入点改为返回 `StatusObservation` 的异步函数。更新所有传 `socket_probe=` 的测试，包括 CLI 未知状态用例。`run_command` 的 `status_runner` 接口不变。先生成全部行，成功后统一写出。

```text
非 LIVE → 保留原分类、路径、reason 300 字符和消息 1000 字符限制，stdout 一行，退出 1
LIVE    → 首行 [ok] daemon running，退出 0
  providers is None → [info] provider list unavailable
  providers == ()   → Enabled providers: (none)
  非空              → Enabled providers:
                       每行两个空格 + 显示名 + 两个空格 + 按 ", " 连接的标签
显示名 → ASCII 简单名完整匹配 [A-Za-z0-9_.-]+ 时原样输出
         其他用 json.dumps(name, ensure_ascii=True)，绝不改变存储键
```

对错误设计 1.1 每行参数化检查完整输出、末尾换行、stderr 和退出码。别名测试包含普通大小写、周围空格、双引号、换行、ESC、双向控制字符和 Unicode。引号内名称应能 JSON 解码回原值，不能截断或伪造行。旧版拒绝、停机和坏响应均只加不可用行。缺路径仍为 `[info] daemon not running\n`。

将 `test_debug_and_doctor.py` 三个等 EOF 的假监听器改成读完整帧后及时回复或明确关闭，联动修正三处 `received == [b""]` 和单行预期。保留 doctor 不接触 Gateway、路径身份不变、环境不可读、无配置和 open-webSearch 故障隔离。两种 CLI 名称的额外参数均应在连接前给脱敏 usage、stderr 和退出 2。

- [ ] **Step 4: 运行相关测试和完整离线套件**

```bash
gateway_verify tests/status tests/cli/test_cli.py tests/acceptance/test_debug_and_doctor.py \
  tests/unit/test_socket_probe.py
```

分类结果只用 stdout。内部异常只有 stderr 的 `[fail] status internal error` 和退出 1，取消透传。非 socket、失效的监听路径和符号链接均保持原状。

- [ ] **Step 5: 保持测试通过并整理**

复用原非 LIVE 格式化与现有 `normalize_log_reason`。避免把清单交给通用截断器。重跑第 4 步，两轮测试均应通过。

### Task 11: 注册零参数 MCP status 并区分离线、空清单和未知状态

**Files:**

- Modify: `src/agent_search_gateway/mcp/adapter.py:40-56,101-149`、`src/agent_search_gateway/mcp/server.py:51-68,77-125`
- Test: `tests/mcp/test_server.py:29-81,103-156`、`tests/mcp/test_adapter.py`、`tests/mcp/test_stdio.py:85-141`、`tests/mcp/test_streamable_http.py:23-55`、`tests/mcp/test_shared_daemon.py:1180-1193,1323-1358`
- Test: `tests/docs/test_installation_contract.py:141-155,203-228`、`tests/mcp/wheel_smoke.py:235-252`
- Read: `tests/mcp/_support.py:31-59,97-128`、`tests/mcp/conftest.py:16-38`

- [ ] **Step 1: 写一个失败测试**

新增 `test_mcp_status_reports_missing_socket_without_starting_daemon`。用 `gateway_client`、不存在的私有 socket 和对业务调用立即失败的客户端调用 `status`，参数为 `{}`。预期单个成功 TextContent，解析为 `{"running":false,"providers":{}}`，目录仍为空。

- [ ] **Step 2: 核对失败原因**

```bash
gateway_test tests/mcp/test_server.py::test_mcp_status_reports_missing_socket_without_starting_daemon
```

目前得到 Unknown gateway tool。注册新工具的同一轮要调整旧工具集合及仅区分两种类型的循环。

- [ ] **Step 3: 做最小改动**

```text
_TOOLS["status"] ← ({"type":"object","properties":{},"additionalProperties":false}, 架构 6.3 status 原文)
call_tool 显式分别处理 search、fetch、status 和未知工具
  status 仅接受省略 arguments 或空对象。多余参数或错误形状走 INVALID_PARAMS
  对 SDK 已规范化的空对象直接校验。不要用 arguments or {} 吞掉假值

async GatewayAdapter.status(self) -> str
  observation ← await read_status(self._paths.socket_file)
  MISSING → 本地序列化 running=false, providers={}
  其他非 LIVE → AdapterFailure(None, "Unable to determine gateway status. Check the local daemon.")
  shutting_down → _gateway_failure(ErrorCode.DAEMON_SHUTTING_DOWN)
  providers is None → AdapterFailure(None, "Provider list unavailable. Check that the daemon is running a compatible version.")
  否则序列化 running=true, providers=dict(observation.providers)
```

不要复用会打开 Search 文件的 `_execute`。合法查询始终一个文本块，无结构化结果及 `outputSchema`。对错误设计 1.1 全表检查 `isError` 和精确文案，停机文本为 `daemon_shutting_down: The daemon is shutting down.`。旧 `bad_request` 不能归咎调用者。显式传空和省略分别用真实 SDK 请求覆盖，原始错误形状用传输层用例，不能回显私有参数。故障后同一会话还能 Fetch。未知工具、取消和固定通用错误边界保留。异常分支只返回 `Unexpected gateway tool failure.`，不回显异常内容。

将 `test_server.py`、`test_stdio.py`、`test_streamable_http.py` 的名称集合更新为恰好三个工具。先单独断言 status schema，再断言另外两种。同时更新 `tests/docs/test_installation_contract.py:218` 和 `tests/mcp/wheel_smoke.py:245`。离线安装测试会直接执行 `_check_mcp`。保留 `Overriding one request` 下两个原业务示例，文档签名表随任务 18 同步。扩展无效调用的已知名称集合。用本地 socket 计数或在状态读取边界设失败哨兵，单靠 `RecordingClient.calls` 捕获不到新控制连接。

- [ ] **Step 4: 运行相关测试和完整离线套件**

```bash
gateway_verify tests/mcp/test_adapter.py tests/mcp/test_server.py tests/mcp/test_stdio.py \
  tests/mcp/test_streamable_http.py tests/mcp/test_shared_daemon.py
```

无监听器是正常离线观察。已连接但不可用返回工具错误，无伪造空表。真实空清单为运行中，别名 JSON 往返完整。无效调用不触及 socket 或 Fetch。业务工具在离线时仍给原错误。

- [ ] **Step 5: 保持测试通过并整理**

只复用现有 `_text_result`、`AdapterFailure` 和共享读取逻辑，原始 peer 消息不进入日志、异常链或输出。重跑第 4 步，两轮测试均应通过。

### Task 12: 让两种 CLI 名称和 MCP 启动器提供可执行的离线帮助

**Files:**

- Modify: `src/agent_search_gateway/cli.py:49-64,80-132`、`src/agent_search_gateway/mcp/__main__.py:42-60`
- Test: `tests/cli/test_cli.py:71-111,327-389,462-483`、`tests/mcp/test_entrypoint.py:52-153,364-436`、`tests/mcp/wheel_smoke.py:54-82,297-306`
- Read: `docs/designs/architectures/20261223-dblp-decodo-status.md:348-439`

- [ ] **Step 1: 写一个失败测试**

新增 `test_search_help_explains_absolute_jsonl_path`。用 `build_parser().parse_args(["search","--help"])` 捕获退出 0 的输出，归一化换行后断言 `Print the absolute JSONL result file path.`。

- [ ] **Step 2: 核对失败原因**

```bash
gateway_test tests/cli/test_cli.py::test_search_help_explains_absolute_jsonl_path
```

现有帮助没有说明打印的是绝对 JSONL 文件路径。

- [ ] **Step 3: 做最小改动**

```text
按架构 6.4 给根解析器填写 description 和 epilog
每个子命令使用同一条英文摘要作 help 和 description
search、fetch 的参数逐项填写 help，保留 nargs、metavar、_JSONOnce 和现有默认值
带示例的 epilog 用 RawDescriptionHelpFormatter 保持每条命令可单行复制
start --debug、stop、doctor、status 补对应附注
MCP 启动器补 transport、host、port 的 help，在延迟导入 SDK 之前完成解析
```

- 逐段对照架构原文。Search 解释至少一种输入、同一意图的关键词和完整问题、默认覆盖和可能的费用、来源限制、精确名称、条目数组、接口省略、多次调用、模型与 `extra_body` 的位置、`--include-others`、空文件与未核实生成结果。Fetch 解释可直接读取、可选焦点、不可用提示、对象映射和缓存。两者都保留历史记录与进程参数泄密警告。
- 管理命令说明空操作 stop、debug 隐私、doctor 独立检查与可能的 open-webSearch 健康请求、status 零参数和能力边界。启动器明确 `stdio` 默认、`streamable-http`、HTTP 专用 host 与 port、默认 `127.0.0.1:8765` 和 1–65535。保持现有主机校验、非回环警告及缺 SDK 提示。
- 分别运行 `asg` 和 `agent-search-gateway` 的顶层帮助、版本、六个子命令帮助。保留规范程序名、关闭缩写、非法选项脱敏、`--options` 两侧均可放 focus。先从实际帮助提取两条 Search 和三条 Fetch 示例，`shlex.split` 后去掉可执行文件名，用真实解析器和 `_request_from_args` 断言对应请求。另测 `--keywords=-literal`。无效 TOML、无凭据和无 socket 均可展示完整帮助。

- [ ] **Step 4: 运行相关测试和完整离线套件**

```bash
gateway_verify tests/cli/test_cli.py tests/mcp/test_entrypoint.py \
  tests/docs/test_installation_contract.py
```

两种命令输出一致。示例中的引号、JSON、整数 5 与布尔 true 正确，帮助不访问配置、socket 或上游，版本和 usage 行为不变。

- [ ] **Step 5: 保持测试通过并整理**

只复用相同的短句和警告。基础 CLI 不导入 MCP SDK，不加载设计文件。重跑第 4 步，两轮测试均应通过。

### Task 13: 把工具说明放到实际 JSON Schema 的每个输入字段

**Files:**

- Modify: `src/agent_search_gateway/mcp/server.py:25-68`
- Test: `tests/mcp/test_server.py:29-81,103-156`、`tests/mcp/test_stdio.py:85-144`、`tests/mcp/test_streamable_http.py:23-55`、`tests/acceptance/test_unified_search.py:55-224`、`tests/mcp/test_shared_daemon.py:340-541,687-806`
- Read: `docs/designs/architectures/20261223-dblp-decodo-status.md:296-346`、`docs/designs/testings/20261223-dblp-decodo-status.md:7-31`

- [ ] **Step 1: 写一个失败测试**

新增 `test_search_entry_schema_describes_interface_selection`。通过实际 `client.list_tools()` 获取 Search 的 `providers.additionalProperties.items.$ref`，解到 `$defs` 的 entry，逐字比较 `properties.interface.description` 与架构 6.3。

- [ ] **Step 2: 核对失败原因**

```bash
gateway_test tests/mcp/test_server.py::test_search_entry_schema_describes_interface_selection
```

该属性当前只有枚举等结构信息，缺少描述。

- [ ] **Step 3: 做最小改动**

```text
_SearchArgs       keywords / question / providers / include_others
_SearchEntry      interface / model / extra_body
_FetchArgs        url / focus / options
每个 TypedDict 字段用 Annotated 加 Field(description=对应英文原文)
已有 min_length 保留在原层，BaseModel 字段保留默认值和 default_factory
_TOOLS 的三条 description 分别使用架构 6.3 的三段引用文本
```

逐项核对三段说明和十个属性说明。保留属性中的短 JSON 示例，完整请求只放文档和验收。修改 `test_stdio.py` 对旧词 `optionally` 的依赖。让配置读取、daemon socket 连接和上游请求一旦发生就让发现测试失败。对无环境变量、损坏 TOML 和 daemon 离线分别运行。用 `frontend` 夹具确认 STDIO 与 Streamable HTTP 的 schema、说明及无输出 schema 一致。改变别名后定义逐项不变，不增加提供商枚举。保留 Search 的可省略、非空集合、非 nullable、严格布尔和 `interface` 二值枚举。禁止通过新增 required 或 anyOf 拦截空 Search，它应到达 `empty_query`。Fetch 仍仅要求 url，focus 可空，options 省略可用、null 无效。

以 `tests/acceptance/test_unified_search.py` 的 `InterfaceTraffic` 记真实调用集合。先按设计示例对同一个需求提供两类输入，再分开提供。arXiv 需关键词，LLM 和 Agent 需问题。只选 Valyu academic 时恰好一个调用，省略接口时含 web。`include_others=true` 仅补未列名的提供商，多个条目可多次调用。检查覆盖合并、对原生设置 model、给 Agent 传 extra_body、大小写错误、禁用接口、Fetch 选择器、错误嵌套及全不兼容的错误优先级。

- [ ] **Step 4: 运行相关测试和完整离线套件**

```bash
gateway_verify tests/mcp tests/acceptance/test_unified_search.py \
  tests/orchestrators/test_search_plan.py tests/providers/test_search_input_matrix.py
```

两种传输的静态说明相同，含成本和返回格式提示。错误请求没有上游流量。保留 MCP 对 Search 结果路径的验证与安全读取失败处理。省略参数、显式 false、错误类型、缺输入的结果与原契约一致。业务请求没有隐式 status。

- [ ] **Step 5: 保持测试通过并整理**

保留工具专属含义。断言从实际目录读取，避免引用生产端同一个字符串常量自证。重跑第 4 步，两轮测试均应通过。

### Task 14: 独立核对 Decodo 摘要与正文，限制验收输出

**Files:**

- Modify: `tests/integration/test_live_zenrows_decodo.py:48-60,177-224,246-329,414-461,591-622,765-798`
- Test: `tests/unit/test_zenrows_decodo_live_evidence.py:245-280,485-501,654-663,787-866,903-1030,1215-1265,1667-1715`
- Read: `tests/integration/test_live_langsearch.py`、`tests/support/live_config.py:101-149`

- [ ] **Step 1: 写一个失败测试**

新增 `test_decodo_observer_rejects_description_only_output`。让 `_Probe` 看到新版行 `description="One"`、`outline=["One","Two"]`，给 `_verified_output` 一份 URL 正确且只含 `One` 的已接纳文件。用已有临时结果和 URLStore 辅助函数令其他校验均满足。

- [ ] **Step 2: 核对失败原因**

```bash
gateway_test tests/unit/test_zenrows_decodo_live_evidence.py::test_decodo_observer_rejects_description_only_output
```

旧观察器会把缺第二段的文件判成 verified，预期应为 `admission_mismatch`。对照文件包含 `One Two` 时应成功。

- [ ] **Step 3: 做最小改动**

```text
_Probe._search 依自己读到的 status 和键存在性选数组，记录 attempt.variant
  仅在 Decodo 且 variant == "search_results" 时独立筛掉空白、非字符串、不可编码项
  以保序去重后的片段拼接，确无片段时才检查原 description 类型
  沿用旧版 description、ZenRows snippet 和各自链接规则
  校验行 → 解跳转 → 摘要或标题 → 规范 URL → 第一份可用值占位
_verified_output 比较完整有序 (URL 摘要值, URL 与 abstract 的组合摘要值)
  Fetch 检查冷缓存、原正文、READY 记录和 CLI 精确换行
```

不要导入生产的摘要函数。用手写期望对照旧版误采大纲、描述坏而大纲有效、标题回退、同 URL 重复、错误跳转、普通坏 URL、错误顺序、空数组和版本交替。保留内存中的 `search_pairs`、`markdown_digest` 和原生正文比较。

`report()` 当前包含 `endpoint`，并对 `_Attempt` 直接 `asdict`，会打印 `body_digest`。为 Decodo 在报告边界显式挑选安全字段，包含日期、阶段、实际尝试数、HTTP 状态、规范化媒体类型、结果分类、数组或封装类型、计数、可用的有限重试秒数和清理结果。未知媒体类型归入固定类别。成功、缺密钥、拒绝、超时、取消共用安全输出。调整 Decodo 的返回字典和 stdout 断言，在原 501、663 和 936 行改查 `body_digest` 键不存在，保留 898 行的 ZenRows 对照。内存比较仍要能抓住正文不符。保留 ZenRows 的独立路径及其控制用例。

用假传输确认 `_Probe.request` 在发送前拒绝错源、错路径、重复键、错方法、非布尔 markdown、额外字段、第二次尝试。缺密钥为零次发送。只放行 `https://data.decodo.com` 上所选操作的精确最小请求。Search 仅 `query`，Fetch 仅 `url` 和 `markdown=true`。

- [ ] **Step 4: 运行相关测试和完整离线套件**

```bash
gateway_verify tests/unit/test_zenrows_decodo_live_evidence.py tests/unit/test_live_config.py \
  tests/acceptance/test_zenrows_decodo.py
```

正确的两个格式均通过，改错任何一个片段或正文都失败。Decodo 的新输出不含 endpoint、URL、原始头、凭据、查询、正文、错误原文或比较摘要值。保留既有取消、关闭及超时测试。

- [ ] **Step 5: 保持测试通过并整理**

沿用现有 `_run_case`、私有 daemon 和超时预算，禁止增加付费重试。重跑第 4 步，两轮测试均应通过。

### Task 15: 在解析之前生成独立的 dblp 匿名配置

**Files:**

- Modify: `tests/support/live_config.py:101-149`
- Create: `tests/integration/test_live_dblp.py`
- Test: `tests/unit/test_live_config.py:20-68`
- Read: `tests/support/native_config.py`、`config.example.toml:551-560`、`tests/docs/test_documented_config.py:175-223`

- [ ] **Step 1: 写一个失败测试**

新增 `test_anonymous_dblp_probe_removes_only_the_template_app`。依次构建带标识、匿名、带标识三个配置。先按现有 API 向 `build_live_config` 传入 `extra_body={"h": 2}` 和匿名成员的两项频率设置。直接断言中间一次的 `interfaces["academic"].extra_body == {"h": 2}`。

- [ ] **Step 2: 核对失败原因**

```bash
gateway_test tests/unit/test_live_config.py::test_anonymous_dblp_probe_removes_only_the_template_app
```

完成任务 2 后，第二次配置仍有模板的 `app`。传入空字典也不会删除它，现有构造器只做合并。

- [ ] **Step 3: 做最小改动**

只在测试支持层为 `build_live_config` 增加关键字参数 `omit_extra_body_keys: tuple[str, ...] = ()`，默认不变。先从 `provider_template(name)` 的深拷贝删选中接口的指定键，再合并该次参数，最后由现有解析器生成成员策略。不要放宽产品的选项覆盖规则。

```text
test_live_dblp._resolved(*, identified: bool) -> ResolvedConfig
  共用 name="dblp", interface="academic", env={}, attempts=1, timeout=15, extra_body={"h": 2}
  identified   使用模板 app、间隔和两个窗口
  anonymous    omit_extra_body_keys=("app",)
               credential 同时提供 min_interval_seconds=1 与三个窗口的完整 rate_limits
  build_live_config → 一个 native 成员，只有 academic，另有不发请求的合成后处理器
```

把失败用例改为调用 `_resolved`。复用任务 2 中从模板匿名注释解析出的设置，必要时将该小段读取逻辑放在 `tests/support/live_config.py`。测试用独立的数值断言全部窗口、间隔、v1 URL、`h`、标识和尝试次数。比较前后模板，含缓存的原始内容和再次构建的带标识请求都不变。

- [ ] **Step 4: 运行相关测试和完整离线套件**

```bash
gateway_verify tests/unit/test_live_config.py tests/docs/test_documented_config.py \
  tests/runtime/test_rate_gate.py
```

两次带标识的解析结果一致，仅匿名副本删除 `app` 并切换两项策略。其他提供商的既有探测配置保持原样。

- [ ] **Step 5: 保持测试通过并整理**

把匿名设置的提取限制在 dblp 表内，缺项就让离线测试明确失败。导入探测模块时不得加载实际密钥或连接网络。重跑第 4 步，两轮测试均应通过。

### Task 16: 用一次串行执行区分 dblp 零命中、记录被丢弃和上游故障

**Files:**

- Modify: `tests/integration/test_live_dblp.py`
- Create: `tests/unit/test_dblp_live_evidence.py`
- Test: `tests/unit/test_dblp_live_evidence.py`、`tests/integration/test_live_dblp.py`
- Read: `tests/support/live_config.py:152-178`、`src/agent_search_gateway/providers/academic/dblp.py:91-170`、`src/agent_search_gateway/academic/aggregator.py:93-109`、`src/agent_search_gateway/providers/http.py:108-125`

- [ ] **Step 1: 写一个失败测试**

新增 `test_rejected_dblp_hits_are_not_an_upstream_zero`。在假传输中交替返回 `<result><hits/></result>` 和 `<result><hits><hit><info/></hit></hits></result>`。用任务 15 的配置、真实适配器和聚合器，比较返回列表与观察到的上游记录。断言只有前者满足未命中验收，后者应记录收到 1 条、拒绝 1 条、接纳 0 条。

- [ ] **Step 2: 核对失败原因**

```bash
gateway_test tests/unit/test_dblp_live_evidence.py::test_rejected_dblp_hits_are_not_an_upstream_zero
```

两次映射结果都是空列表，单看返回长度会把第二个样本也记作零命中。保留原始 XML 结构的独立计数才能区分。

- [ ] **Step 3: 做最小改动**

把判定放在测试文件的观察器里。在 `httpx.MockTransport` 上先验证下列顺序，再为唯一的 `test_live_dblp` 加与 Decodo 相同的显式运行开关。只给联网函数加跳过标记。

```text
一个协程按顺序安排   带标识正例 → 匿名正例 → 匿名合成未命中
  前次发送后至少 3 秒再发送，单调时钟，最多 3 次，每例独立客户端和 1 次尝试
  direct_adapters(config, client) → (adapters, options)，确认 adapters.academic 存在
  await adapters.academic.search(query, effective_options=options)
    发出前验证 HTTPS / api.dblp.org / 默认端口 / GET /v1/search/publ/api
    检查 multi_items 无重复，q 等于本次输入，format=xml，h=2
    仅带标识时附加与当前版本完全匹配的 app，禁止其他字段、重定向与再次发送
    在内存中检查已收到的响应，限制大小和检查前缀，超限不得当作空 XML
  按 HTTP → XML 结构 → hit 数 → 映射数 → 聚合数分类
  records = PaperAggregator(("dblp",)).aggregate(hits)
  正例要求可用的标题、source_id 和聚合后的 identifiers.dblp_key、dblp.org/rec/ 链接
  未命中要求合法 result 的直接 hits 中确实没有 hit
  遇到 429 或有明确验证特征的页面立即结束序列，尚未执行项记为无证据
```

- 用受控时钟断言调用顺序和最小间隔，首例或第二例受限时不再发下一例。让错源、错路径、错方法、错误 `app`、额外参数和重复请求在进入底层传输前失败。独立限制请求和整组等待时间，所有路径关闭客户端，取消继续向上传播。禁止 OA 查询、真实模型、个人配置、共享 daemon 和并发参数化。
- 429 即使有 HTML 也按限流，403 为 HTTP 拒绝。200 下区分普通 HTML、正向验证标记、XML 解析失败、无直接 `hits`、真实空容器、全部拒绝、部分接纳。解析错误本身不能证明挑战。正例消失或合成查询出现真实记录，单列数据变化，不固定排名、标题或命中条数。
- 从策略头只提取识别出的正整数窗口，忽略剩余额度。用 `_parse_retry_after(value, now=...)` 取安全秒值。沿用任务 14 的安全字段限制，加配置类型和各层计数。用私有标记测试失败报告、日志和 pytest 摘要。禁止输出 XML 或原生异常。

- [ ] **Step 4: 运行相关测试和完整离线套件**

```bash
gateway_verify tests/unit/test_dblp_live_evidence.py tests/unit/test_live_config.py \
  tests/providers/academic/test_dblp.py tests/integration/test_live_dblp.py
```

假传输覆盖完整序列和中止分支，真实节点在离线模式下只收集并跳过。零命中、数据变化、全部被拒和网络故障可单独辨认。

- [ ] **Step 5: 保持测试通过并整理**

保留一个串行网络入口，复用现有工厂、解析器和聚合器。计时与传输替身只存在于测试边界。重跑第 4 步，两轮测试均应通过。

### Task 17: 让迁移指南、费率表和发布说明与可执行示例一致

**Files:**

- Docs: `README.md:392-407,846,1297-1308,1341-1346,1381`、`docs/provider-rate-limits.md:28,53,88-89,144,156-161`、`docs/public-interface.md:248-277`、`tests/integration/README.md:10-27`、`CHANGELOG.md:9`
- Test: `tests/docs/test_documented_config.py:523-643,2090-2120`
- Read: `config.example.toml`、`RELEASING.md:7`、`docs/designs/architectures/20261223-dblp-decodo-status.md:20-98`

- [ ] **Step 1: 写一个失败测试**

将 `test_documented_rate_reference_covers_registered_non_providers` 的 dblp 和 Decodo 核对日期设为 `2026-12-23`，只调整这两行。随后分别在操作表中断言 v1 路径、`app`、`limit`、`main_content`、适用版本和出处。在两份面向用户的文档中分节检查如何手动迁移和停用。

- [ ] **Step 2: 核对失败原因**

```bash
gateway_test tests/docs/test_documented_config.py::test_documented_rate_reference_covers_registered_non_providers
```

旧的两行仍是 11 月 19 日和 12 月 10 日，操作表还写着旧路径及 1–2 秒的建议，缺少新选项的语义。

- [ ] **Step 3: 做最小改动**

按架构 1、3.1 和 3.2 的已核对资料更新英文文档，在原有表格就地修改。保持 40 个唯一名称、65 个操作、原列数与 `Suggest`、`Require`、`Skip` 决策前缀。区分上游政策、示例配置、本次观测和用户账户实际限制。

- dblp 指明无显式 URL 的默认行为。把 README 的旧警告和学术 TOML 片段改为对现有表的编辑步骤，切换 v1、选择任务 2 的完整策略、重启。保留 `academic.enabled = false` 及重启的退路。说明旧地址或自定义地址会原样使用，复制前核对标识及配额，不自动改写已安装的 TOML。订正“可选项全是注释”的说法。链接[官方迁移说明](https://blog.dblp.org/2026/12/16/introducing-our-new-dedicated-home-for-automated-api-access-to-dblp/)和发布步骤。
- 明确最短请求间隔和滚动窗口属于凭据，每次实际尝试都计入。请求级 `app` 覆盖不会改变本地限速，重启丢失本地历史，其他客户端可能共享上游限额。记录 12 月 23 日三个间隔至少 3 秒的 `h=2` GET 收到 HTTP 200 XML、两组各两条和一组零条。这个样本没有验证长期可用性或真实 429。保留 HTML、限流和有效空结果的处置区别。
- Decodo 写明 Web Data API Bearer 密钥、旧 Basic 用户手动迁移、两接口独立启用、示例共用每键 10/s。按响应选格式，给出 `First. Second.` 与旧版 `First.` 的例子。摘要变长会增加下游输入量。12 月 23 日该账户只观察到 8 条 `organic` 和一次 156 字符的 Fetch。保留 12 月 10 日的历史观察和现有 Markdown 规则。
- 引用[新版 Search](https://help.decodo.com/docs/web-data-api-search-introduction)、[参数](https://help.decodo.com/docs/web-data-api-search-parameters)和[Fetch 参数](https://help.decodo.com/docs/web-data-api-scrape-parameters)。新版 `limit` 为 1–20、上游默认 10，`geo` 优先于 `gl`，忽略 `page`、`locale`、`uule`、`url`、`input_encoding`。保留受保护字段，不模拟翻页。实时通用抓取的 `main_content` 默认关闭，打开后可能丢失导航及有用链接。两个示例都不改变默认请求。
- 按 2026-12-23 核对的[计费表](https://help.decodo.com/docs/web-data-api-billing)，新版 Search 各计划每千次 1 美元、每秒 10 次，旧版每千次 0.40–0.75 美元。免费和 19 美元计划的标准/高级 Fetch 不启用 JS 为 0.50/1.00，启用为 0.75/1.50。链接可计费结果和更大套餐规则，勿承诺单个账户吞吐或失败免费。
- 在集成指南写入下文的精确节点、请求上限、停止条件和证据限制。仅向 `CHANGELOG.md` 的待发布段落追加迁移和行为变化。历史条目保持原文。

- [ ] **Step 4: 运行相关测试和完整离线套件**

```bash
gateway_verify tests/docs/test_documented_config.py tests/docs/test_installation_template.py \
  tests/unit/test_live_config.py
```

表格完整且引用可核对。两种 dblp 配置能从文档重现，Decodo 默认值、计费单位和观测范围一致。安装仍保留既有配置。

- [ ] **Step 5: 保持测试通过并整理**

将价格集中在费率文档，指南注明适用日期并链接相应小节。复查 README 中重复的学术配置和迁移段落，避免对其他提供商作全局替换。重跑第 4 步，两轮测试均应通过。

### Task 18: 用真实安装入口与持续会话验收公开的三工具契约

**Files:**

- Docs: `README.md:12,204-242`、`docs/public-interface.md:23-44,144-172,530-555`、`CHANGELOG.md:9`
- Modify: `tests/mcp/wheel_smoke.py:54-82,160-228,235-272`
- Test: `tests/docs/test_installation_contract.py:141-155,179-228,370-433`、`tests/mcp/test_shared_daemon.py:1073-1192,1323-1356`、`tests/acceptance/test_unified_search.py:55-224,490-506`、`tests/acceptance/test_zenrows_decodo.py`
- Read: `tests/mcp/conftest.py:16-38`、`tests/mcp/_support.py`、`tests/support/unified_search.py`、`tests/support/unified_quotas.py:85-105`

- [ ] **Step 1: 写一个失败测试**

在 `test_public_mcp_tool_signatures_and_result_contract` 的精确签名集合加入 `status()`，保留现有两个签名及错误断言。从发布文档的 MCP 小节读取表格。

- [ ] **Step 2: 核对失败原因**

```bash
gateway_test tests/docs/test_installation_contract.py::test_public_mcp_tool_signatures_and_result_contract
```

旧文档只有两行，未记录 status 的 JSON 文本和成功离线语义。另将旧的 connection-only 文档测试改名，先验证其旧措辞无法描述控制帧。

- [ ] **Step 3: 做最小改动**

按架构 6.2–6.5 修改两处 `### Gateway status` 和 MCP 章节。保留六行分类表、CLI 首行、退出码、输出流、doctor 与 stop 的原边界。另列有效清单、`(none)`、缺路径、已连接但清单不可得及停机。说明一次检查、一个控制帧、连接两秒和另一个共用两秒预算，启动探测仍零写入。提醒整行匹配脚本适配多行输出。说明新 MCP 服务升级时重启并刷新一次工具列表，之后换 daemon 无需重新发现。

将架构 6.3 的完整 JSON 输入放入独立示例小节，保留 `Overriding one request` 下的两个 JSON 和统一迁移示例的现有提取边界。把实际文档示例解析后在测试里执行，含有条件启用的 dblp 和 Decodo 示例。展示 `fetch` 表示能力、不能指定 Fetch 提供商，并说明别名对同一信任域内的调用者可见，须用不敏感的名字。帮助和发现无需 daemon，Search、Fetch 仍要求运行中。保留绑定、信任、缓存和费用警告。

```text
test_status_follows_daemon_restart_in_one_session(mcp_home, frontend)
  用私有短路径启动 A。frontend("auto") 打开一次，tools/list 一次
  同一客户端调用 status 和两个 CLI 别名，逐项比较 A 的名字与接口
  写入 B，再试无效或不可读 TOML 及前端缺环境变量。每次仍见 A
  安排冷却、输入不兼容、忙碌工作流。接口不减少，状态读取不等待业务队列
  停止 A，等待路径消失。MCP 正常返回 false 和空映射，两个 CLI 输出离线并退出 1
  用有效 B 在原路径启动。原会话下一次显式查询立即看到 B，两个 CLI 与之相符
  对 STDIO 和 Streamable HTTP 各跑一遍。退出上下文后回收任务和路径
```

比对前后连接、帧、队列、ID、结果目录、缓存、配额和上游调用增量，区分启动、业务夹具和显式查询。空闲期均为零，无轮询、通知和额外列工具。用实际会话拦截控制帧及请求计数。测试缺路径的 CLI 时单独捕获 stdout 和返回码，已有要求失败信息去 stderr 的帮助函数不适用。

在 `wheel_smoke.py` 扩展 `_check_cli_parity`、`_check_daemon_commands`、`_check_mcp`。基础安装的两个命令都能离线显示帮助和 status。MCP 安装在无配置时列三个工具并成功查询离线。运行测试 daemon 时两个 CLI 和 MCP 都应按序给出 `langsearch → web`、`tavily → web, fetch`，排除仅做后处理的 `chat`。保留既有真实 Search、Fetch 和无 daemon 的业务错误校验。

- [ ] **Step 4: 运行相关测试和完整离线套件**

```bash
gateway_verify tests/docs/test_installation_contract.py tests/mcp/test_shared_daemon.py \
  tests/acceptance/test_unified_search.py tests/acceptance/test_zenrows_decodo.py \
  tests/acceptance/test_debug_and_doctor.py
```

两种传输均通过 A、离线、B 三阶段，文档示例的实际调用与文字一致。最后按下文在独立环境运行生成的 wheel，验证包内行为。

- [ ] **Step 5: 保持测试通过并整理**

只提取重复的会话观察与安全断言，不改变服务端生命周期。核对活动文档和待发布说明，保留原版历史契约。重跑第 4 步，两轮测试均应通过。

## 实现后的联合验收

### 1. 共享失败路径与隐私

- [ ] 先对照下表定位已有用例。缺项按任务 1、3、4 的方式补独立回归测试。用假传输、可控时钟和计数器观察调用，保持现有重试层次。

| 测试边界 | 必须出现的证据 |
|---|---|
| 配置、输入与调度 | 无效 TOML、缺少启用凭据、非法限速及受保护字段按原路径失败，不为修复配置发请求。未知别名、禁用接口、非法覆盖在派发前失败。无兼容输入为 `no_search_providers`，空输入为 `empty_query`。 |
| dblp HTTP 与 XML | 200 下空体、坏 XML、HTML、根错误或缺直接 `hits` 均为 `ProtocolFailure`。403 HTML 属终止性 HTTP 错误。429 HTML 优先限流。合法空容器只请求一次。 |
| HttpExecutor 与 RateGate | 传输错误、超时、408、429、5xx 按预算重试。重定向、400/401/402/403/404 终止该成员。每次发送占一个许可。对比 3 秒后成功、无效头回退 0.25 秒后再次 429 的基线。 |
| Retry-After | 校验非负整秒、未来和过去 HTTP 日期、缺失、非法、非有限及超过通常退避上限的合法值。过去日期为 0，合法值替代原退避，终次 429 也登记可用的冷却时间。只改 remaining 不得产生新定时。 |
| 凭据和聚合 | `ExecutionFailure` 包括 `ProtocolFailure` 只按预算换未试成员，有效空批即结束该次调用。一个失败加一个空批为成功。两批逆序完成仍按计划输出。全失败为 `all_providers_failed` 且无结果文件。取消和意外异常均清理后传播。 |
| 诊断及保密 | 正常、坏响应、拒绝和诊断回调抛错各测一次。给密钥、选项、URL、别名以外的内部名、正文、错误原文注入不同标记。检查私有选项和 Decodo Search 预览抑制、状态输出、日志和验收报告。诊断失败不改变结果或次数。 |

```bash
gateway_test tests/unit/test_config_academic_providers.py tests/unit/test_config_provider_options.py \
  tests/providers/academic/test_dblp.py tests/providers/web/test_decodo.py \
  tests/providers/test_http_executor.py tests/providers/test_bounded_http_executor.py \
  tests/runtime/test_rate_gate.py tests/runtime/test_credential_pool.py \
  tests/runtime/test_pooled_providers.py tests/unit/test_retry.py \
  tests/orchestrators/test_unified_search.py tests/orchestrators/test_url_fetch_flow.py \
  tests/acceptance/test_unified_search.py tests/acceptance/test_credential_pool_fetch_state.py \
  tests/observability/test_provider_option_privacy.py tests/observability/test_provider_diagnostics.py \
  tests/observability/test_body_preview.py tests/observability/test_redaction.py \
  tests/mcp/test_result_files.py
```

预期全部通过。错误设计末尾的 11 个旧探测结果仅是对照，不能替代这些验收记录。

### 2. 只凭帮助或工具目录完成任务

- [ ] 两轮独立评阅。第一轮只提供实际渲染的 CLI 帮助，第二轮只提供 SDK 返回的工具目录和嵌套属性说明。更换自定义别名，保留示例所需的原生名称，允许按需查询 `status`。只给评阅者左列场景，隐藏右列、TOML、源码和指南。
- [ ] 评阅者先写出调用、预计的范围、付费可能性和下一步要读的结果。用任务 13、18 的私有 daemon 和有调用记录的假提供商重放等价输入。记录误读的字段、预期与实际差异，修订相关说明后重放。不把付费模型或特定自然语言答案列为 CI 条件。

| 交给评阅者的场景 | 独立核对的请求和结果 |
|---|---|
| 对一个研究问题广泛找来源 | 关键词拼成一个表达式，同时提供完整问题，省略选择器。所有输入兼容的启用接口都可能调用并计费。 |
| 只用某双接口名称的学术检索 | 名称大小写精确，对应一个条目组成的数组，仅 `academic` 一次。对照组省略接口，增加 `web`。 |
| 保持该限制并加入其余来源 | `--include-others` 或 `include_others=true` 只补未点名者。多条目会增加调用。 |
| dblp 取五项，另给模型检索换模型 | `h=5` 属于该 entry 的 `extra_body`，`model` 直接放 LLM 或 Agent 条目。检查原生与 LLM 选项合并、原生拒绝 model、Agent 拒绝 extra_body。 |
| 直接阅读已知页面，再询问其中一个主题 | 无需先检索。省略、空白或支持的 null focus 得到接纳正文。有效焦点生成摘要，缓存正文不变。可能得到原不可用提示，MCP 仍为成功文本。 |
| 仅在轮到 Decodo 时请求主要内容 | 选项为 `{"decodo":{"main_content":true}}`。分别演示其他提供商先成功、命中缓存、实际调到 Decodo，验证无法指定提供商或绕过检查。 |
| 读取混合结果和一次成功的空结果 | CLI 打印绝对路径，从文件读 `web` 和 `paper` 行，零命中为零字节。MCP 直接读取 JSONL 文本或空字符串。能说明摘要可能不完整、生成答案可能未经核实。 |
| 同一客户端在 daemon 重启后重新选源 | 按需再调用无参 status，识别 `fetch` 仅表示能力。清单不承诺健康、剩余额度、模型可用性或某个 URL 的可取性。 |

### 3. 完整回归、打包和安装

- [ ] 在该工作树运行测试设计第 7 节的命令。确认 `dist/` 仅用于本次候选构建，不能混用或清除他人产物。检查文档首页和 API 页面，保留各命令退出状态。

```bash
uv sync --locked --group dev --extra mcp
uv run --locked --extra mcp ruff format --check src tests scripts
uv run --locked --extra mcp ruff check .
uv run --locked --extra mcp mypy src tests scripts
WEB_SEARCH_RUN_INTEGRATION=0 ASG_RUN_INSTALLATION_SMOKE=0 uv run --locked --extra mcp pytest -q
uv run --locked --group docs --extra mcp python scripts/build_docs.py
test -f site/index.html
test -f site/api/agent_search_gateway.html
! grep -F '{{PROJECT_VERSION}}' site/index.html
uv build
```

- [ ] 按 `.github/workflows/ci.yml:45-82` 核对 Ubuntu Python 3.11、3.12、3.13、3.14 与 macOS 3.12。每个作业由 CI 设置 `PYTHON_VERSION` 并使用独立环境。未运行的组合标为未验证。

```bash
uv sync --locked --group dev --extra mcp --python "$PYTHON_VERSION"
WEB_SEARCH_RUN_INTEGRATION=0 ASG_RUN_INSTALLATION_SMOKE=0 uv run --locked --extra mcp pytest -v
```

- [ ] 用真实 wheel 和模板安装测试重现 `.github/workflows/ci.yml:111-151` 的两种隔离安装。此步可能下载依赖，仍禁止调用真实提供商。使用测试内的独立 HOME、工具目录和可执行文件路径。

```bash
ASG_RUN_INSTALLATION_SMOKE=1 WEB_SEARCH_RUN_INTEGRATION=0 \
  uv run --locked --extra mcp pytest -q \
  tests/integration/test_installation_smoke.py::test_candidate_wheel \
  tests/integration/test_installation_smoke.py::test_candidate_template_install
```

预期格式、静态检查、类型、全量测试和文档构建成功，生成一份 sdist 和一份 wheel。两种 wheel 模式和模板安装共三例通过。基础包不依赖可选 SDK，MCP 包离线展示三个工具，安装模板匹配完整包版本，卸载保留用户配置。

### 4. 单独选择的线上证据

- [ ] 先收集下列节点，预期恰好三个且零上游流量。仅在任务 14–16 的离线拒发和隐私测试通过后，按需选择下方的联网命令。`gateway_test` 会强制关闭联网，不用于这一节的实测。

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q --collect-only \
  tests/integration/test_live_dblp.py \
  'tests/integration/test_live_zenrows_decodo.py::test_live_search[decodo]' \
  'tests/integration/test_live_zenrows_decodo.py::test_live_fetch[decodo]'
```

- [ ] 需要实测时只运行所选命令，每组一次。选择 Decodo 会消耗账户额度。用 `-rP -rs` 查看本轮脱敏结果和跳过原因，避免为获取输出再运行。不要运行整个联网目录。

```bash
WEB_SEARCH_RUN_INTEGRATION=1 uv run --locked --extra mcp pytest -q -rP -rs \
  tests/integration/test_live_dblp.py
WEB_SEARCH_RUN_INTEGRATION=1 uv run --locked --extra mcp pytest -q -rP -rs \
  'tests/integration/test_live_zenrows_decodo.py::test_live_search[decodo]' \
  'tests/integration/test_live_zenrows_decodo.py::test_live_fetch[decodo]'
```

- [ ] dblp 最多三个 GET，每次间隔至少 3 秒，遇到挑战或限流停止，禁止主动制造 429。Decodo 至多一次 Search 和一次冷缓存 Fetch，无额外付费重试。分别记录日期、操作、请求次数、HTTP 状态、规范化媒体类型、安全分类、实际形状、可解析的数值窗口或重试时间、相关计数和清理结果。若仅有 `organic`，明确写出新版 Search 仅经离线样例覆盖。跳过、缺凭据和不可用都不能记作线上通过。
- [ ] 分开报告离线及矩阵结果、文案评阅、打包安装和线上覆盖。列出本次未执行或未通过的项目。核对变更范围，保留原设计、现有用户配置和版本号。

## 设计与任务对应

| 设计范围 | 落实位置 |
|---|---|
| 架构 1–3.2、5.3–5.4 和错误处理 2–5 | 任务 1–4、14–17，联合验收 1、4 |
| 架构 3.3–3.5、4、5.1–5.2、6.1–6.2 和错误处理 1 | 任务 5–11、18，联合验收 2–3 |
| 架构 3.6、6.3–6.5 和测试 1–2 | 任务 10–13、18，联合验收 2–3 |
| 测试 3–5 | 任务 1–4、14–17，联合验收 1 |
| 测试 6–7 | 任务 11、14–18，联合验收 3–4 |
