# DeepSeek Search and Fetch through Vercel AI Gateway Implementation Plan

**Goal:** 让现有 `deepseek` 凭据通过更换端点和密钥引用选用 Vercel，交付经核验的 Search 或 Fetch 结果，并在备用模型成功时仍能看到主模型失败的告警。

**Architecture:** [docs/designs/architectures/20261222-deepseek-vercel.md](../architectures/20261222-deepseek-vercel.md)

**Error handling:** [docs/designs/error-handlings/20261222-deepseek-vercel.md](../error-handlings/20261222-deepseek-vercel.md)

**Testing:** [docs/designs/testings/20261222-deepseek-vercel.md](../testings/20261222-deepseek-vercel.md)

---

## 实施起点

在已有工作树 `design-deepseek-vercel-20261222` 完成 [#98](https://github.com/Dingxingdi/agent-search-gateway/issues/98)。文件路径相对于该工作树，行号按设计提交 `892af296721a3552f119b5830172276f80b4db28` 标注。其父提交为 `0382b69`，版本为 v11.0.0。后续按符号定位。

**首要验收场景**是向 Vercel 发出一个 Search 请求。Flint 失败，Nemotron 成功，服务端返回一个可核验的工具结果。用户拿到普通网页结果，日志中有一条提醒维护模型列表的 WARNING。本地实际发送和取许可各一次，未自动 Fetch。用 Fetch 重复验证，正文仍须通过原有判定和安全检查。

**选择器校正。** 测试设计第 5 节的 `--provider deepseek` 表达单独选择 DeepSeek 的意图。`src/agent_search_gateway/cli.py:80-151` 关闭了参数缩写，`tests/cli/test_cli.py:327-379` 明确拒绝单数参数。本计划用以下 v11 命令验收。Fetch 依靠启用范围及 `fetch.order`，隔离测试只启用 DeepSeek Fetch。`--options` 不能选择提供商。

```bash
agent-search-gateway search --keywords example --providers '{"deepseek":[{"interface":"web"}]}'
agent-search-gateway fetch https://example.org/
```

这两行用于私有 daemon 的参数解析和文档示例。不要直接向已安装的 daemon 发送探测。

## 文件分工

| 路径 | 改动和职责 | 任务 |
|---|---|---|
| `src/agent_search_gateway/providers/web/deepseek.py` | 修改构造函数和两处发送分支，保留绑定、原生请求和两套共用解析逻辑 | 1、2、4、6 |
| `src/agent_search_gateway/providers/web/_deepseek_vercel.py` | 新建，集中处理源、模型、参数、协议、结果校验和告警 | 1–9 |
| `tests/providers/web/test_deepseek_vercel.py` | 新建，验证注册工厂、发送内容、结果等价性、错误、日志、许可和重试 | 1–9 |
| `tests/acceptance/test_deepseek_vercel.py` | 新建，运行独立 daemon 和 CLI，检查凭据、文件、状态、取消及模板 | 1–7、9、10 |
| `tests/integration/test_live_deepseek_vercel.py` | 新建，两个独立的真实操作及其离线防护测试 | 11、12 |
| `config.example.toml` | 修改一处凭据注释，保留单个默认关闭的原生成员 | 10 |
| `README.md` | 修改启用、使用、诊断及恢复说明 | 13 |
| `docs/public-interface.md` | 修改成员选择、参数、可信数据边界和失败行为 | 13 |
| `docs/provider-rate-limits.md` | 分列本地限速、模型费用、工具费用和试用限制 | 13 |
| `CHANGELOG.md` | 在 Unreleased 记录这项可选能力 | 13 |

仅以上十个文件属于后续实现。保留三个原生测试入口和所有共享设施。无需新提供商、新配置键、CLI/MCP 参数、SDK、Node.js、依赖、锁文件、版本更新或用户配置迁移。不要新建通用传输层、价格探测、模型黑名单、后台计时器或本地模型重试。

## 沿用的调用链与私有接口

- `src/agent_search_gateway/provider_config.py:847-932` 解析活动成员。`src/agent_search_gateway/runtime.py:192-267,291-315,408-447` 为每个成员创建绑定其密钥和限额的 executor 与适配器。`src/agent_search_gateway/providers/defaults.py:354-365` 的同一注册项覆盖 Web 和 Fetch。不要在共享配置、工厂或调度器中识别 Vercel。
- `src/agent_search_gateway/providers/pooled.py:65-87,142-214` 先准备逻辑提供商的参数，再把副本交给成员。`src/agent_search_gateway/credential_pool.py:211-276` 在 `ExecutionFailure` 后才有机会换成员。只对 Vercel 不兼容的选项必须在成员内拒绝，不能让整个请求提前退出。
- `src/agent_search_gateway/providers/web/common.py:59-89,125-138,300-310` 提供 `JsonRequester`、`failure`、`parser_diagnostics` 和 Fetch 错误处理。`src/agent_search_gateway/providers/http.py:252-365,724-793` 与 `src/agent_search_gateway/providers/response.py:84-98` 共享一次外层 JSON 解码。成功响应与错误响应都可观察，状态码与重试归 executor。
- `src/agent_search_gateway/orchestrators/search.py:158-249,385-529` 按计划顺序接纳结果。`src/agent_search_gateway/orchestrators/fetch.py:37-215` 管理 URL 锁、缓存、判定和后处理。`src/agent_search_gateway/scheduler/fetch.py:54-115,187-315` 区分执行失败与语义拒绝。CLI 与 MCP 共用这条链路。

私有模块只依赖标准库、现有 HTTPX 和共享类型及辅助函数，不能反向导入 `DeepSeekAdapter`。以下是任务间约定的签名，按测试需要逐项引入。

```text
Stage = Literal["search", "fetch"]
uses_gateway(api_url: str) -> bool
async request_tool(http: JsonRequester, *, provider: str, member_key: SecretValue,
                   stage: Stage, parameters: Mapping[str, object]) -> dict[str, object]
_extract(envelope: object, *, provider: str, stage: Stage, target: str) -> dict[str, object]
_observe(response: ResponseContext[object], *, provider: str, stage: Stage) -> Mapping[str, object]
payload_guard(*, provider: str, stage: Stage) -> Iterator[None]   # @contextmanager
```

`parameters` 是 `compose_parameters` 返回的新字典。发送目标从中读取一次，作为字符串交给 `_extract`。`request_tool` 只返回内层对象。`payload_guard` 只包住成功返回后的原生载荷解析。外层状态错误、拒绝工具结果与原生解析失败分别只有一个报告位置。模型尝试单独计数。

## 测试与执行约定

在工作树根目录检查分支及已有修改。以下函数仅在当前 Bash 会话中定义，换会话时重新定义。`deepseek_verify` 每次先跑指定文件，再跑完整离线套件。默认关闭实网测试。

```bash
git branch --show-current
git merge-base --is-ancestor 892af296721a3552f119b5830172276f80b4db28 HEAD
git status --short
export UV_PROJECT_ENVIRONMENT=.venv
export WEB_SEARCH_RUN_INTEGRATION=0
uv sync --locked --group dev --extra mcp

deepseek_test() {
  WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp python -m pytest "$@"
}
deepseek_verify() {
  deepseek_test -q "$@" && deepseek_test -q
}
deepseek_adapter=tests/providers/web/test_deepseek_vercel.py
deepseek_acceptance=tests/acceptance/test_deepseek_vercel.py
deepseek_live=tests/integration/test_live_deepseek_vercel.py

deepseek_test -q \
  tests/providers/web/test_deepseek.py tests/acceptance/test_deepseek.py \
  tests/doctor/test_deepseek_no_network.py tests/unit/test_deepseek_live_evidence.py \
  tests/unit/test_live_config.py tests/cli/test_cli.py::test_options_usage_is_safe \
  tests/docs/test_documented_config.py::test_deepseek_example_accepts_configured_environment_reference \
  tests/docs/test_documented_config.py::test_deepseek_usage_documents_configuration_and_native_contract \
  tests/docs/test_documented_config.py::test_deepseek_rate_reference_has_dated_native_sources
```

预期分支与设计提交一致，祖先检查、同步与回归命令退出码为 0。编写计划时已在该提交用临时隔离环境、CPython 3.12.3、HTTPX 0.28.1 对上述测试节点运行离线基线，604 项通过。此数值仅对应已有行为。后续验收另计。

每项从所列的首个用例或检查开始。每次只写一个能区分行为的测试，在目标断言处看到失败，完成最少实现，再跑目标和全套，整理后复跑。后续矩阵按同一循环逐例补齐。已通过的兼容性检查保留为回归，无需制造失败。导入、收集、环境错误及未匹配任何用例均不算红灯。每次 `deepseek_verify` 预期两轮均为 0，记录按开关跳过的测试。每项保留失败原因与通过结果。

测试约定如下。

- 适配器测试从 `build_default_registry().require("deepseek").factory(...)` 创建真实对象。用 `tests/support/http.py:125-158` 的 `RecordingJsonExecutor` 检查记录。它不执行回调，日志和重试必须用真实 `HttpExecutor` 加 `httpx.MockTransport`。
- 验收使用 `tests/acceptance/test_search_cost_arxiv_proxy_cli.py:51-152,193-194` 的 `_gateway`、`_completion`、`_chat_models` 及 `tests/acceptance/test_gateway_workflows.py:628-643` 的 `_filtering_cli`、`_successful_path`。传入临时 `RuntimePaths`、`web=("deepseek",)`、`web_options={"deepseek": table}` 和合成环境。显式传两个接口开关，帮助函数默认会打开两者。它将重试限制为一次，退出时检查所有客户端和 socket。
- 用独立手写的合成数据区分真实结果、生成文本、推理、被拒正文和秘密。按 URL、工具名、阶段维护预期队列，未计划的目标、方法或额外发送直接失败。每次返回新的响应，结束后独立检查队列和记录。任何并发断言以事件同步，区分实际完成顺序与用户结果顺序。三个测试文件各自保存必要夹具，不修改原生测试或共享辅助模块。

## 一、凭据选择和请求映射

### Task 1: 在活动成员构造时识别唯一允许的 Vercel 源

**Files:**

- Modify: `src/agent_search_gateway/providers/web/deepseek.py:9-40,145-160`
- Create: `src/agent_search_gateway/providers/web/_deepseek_vercel.py`
- Create and test: `tests/providers/web/test_deepseek_vercel.py`
- Create and test: `tests/acceptance/test_deepseek_vercel.py`
- Regression: `tests/doctor/test_deepseek_no_network.py`

- [ ] **Step 1: 写一个失败测试**

在 `test_reserved_gateway_rejects_non_root_base` 用注册工厂、合成 `SecretValue` 和空记录器按 `api_url="https://ai-gateway.vercel.sh/v1"` 构造成员。期望立即抛 `ConfigFailure`，`code is ErrorCode.CONFIG_ERROR`，消息只说明支持的源。断言零发送，错误及异常链不含输入标记。

- [ ] **Step 2: 验证失败原因**

```bash
deepseek_test "$deepseek_adapter::test_reserved_gateway_rejects_non_root_base" -v
```

预期缺少配置异常。原构造函数只用 `configured_string` 清理字符串。

- [ ] **Step 3: 实现最小改动**

在 `DeepSeekAdapter.__init__` 里保存 `self._use_vercel = _deepseek_vercel.uses_gateway(self._api_url)`。不要读取密钥值、发请求或探测价格。

```text
按 httpx.URL 解析 api_url。解析失败时退出异常处理块再抛固定的配置错误
若完整 raw_host 小写后不等于 b"ai-gateway.vercel.sh"，返回 False
仅当原始写法完全匹配 https://ai-gateway.vercel.sh 加可选 :443 和可选 / 时返回 True
否则抛 ConfigFailure(ErrorCode.CONFIG_ERROR, 固定提示支持 https://ai-gateway.vercel.sh)
```

先按 HTTPX 实际主机分类，再检查保留主机的原串。可用 ASCII 忽略大小写的 `re.fullmatch` 配合转义后的固定源。HTTPX 会消去默认端口、空 userinfo、空片段和某些点路径。补测 HTTP、`user:pass@`、空 `@`、非 443、非根路径、`/x/..`、查询和片段（含空分隔符）。其他合法主机不套用这条限定。

通过 `_gateway` 验证活动无效源在 `Runtime.build` 阶段失败。缺失活动密钥、非法凭据、冲突限额走原配置错误。两接口关闭且缺密钥时允许启动，无成员、探测或外发。用 `send_request` 检查无其他提供商时默认 Search 返回 `NO_SEARCH_PROVIDERS`，Fetch 返回 `NO_URL_FETCH_PROVIDERS`。

- [ ] **Step 4: 验证目标行为和完整离线套件**

```bash
deepseek_verify "$deepseek_adapter" "$deepseek_acceptance" tests/doctor/test_deepseek_no_network.py tests/runtime/test_runtime_resources.py
```

活动错误源在发送前失败。合法大小写、根斜杠、默认端口可构造，禁用配置无需密钥，现有无网检查和回收测试通过。

- [ ] **Step 5: 整理后复验**

让该模块独占保留主机常量。检查没有更改注册项或给所有原生地址添加 HTTPS 限制。

```bash
deepseek_verify "$deepseek_adapter" "$deepseek_acceptance" tests/doctor/test_deepseek_no_network.py tests/runtime/test_runtime_resources.py
```

### Task 2: 单次 Search 请求取回真实的工具结果

**Files:**

- Modify: `src/agent_search_gateway/providers/web/deepseek.py:162-185`
- Modify: `src/agent_search_gateway/providers/web/_deepseek_vercel.py`
- Test: `tests/providers/web/test_deepseek_vercel.py`
- Test: `tests/acceptance/test_deepseek_vercel.py`
- Reference: `tests/providers/web/test_deepseek.py:35-173,316-416`

- [ ] **Step 1: 写一个失败测试**

在 `test_gateway_search_uses_pinned_server_result` 传入包含引号、中文、换行和类似指令的非空查询。排入一份含不同标记的响应，根级 `results` 放诱饵，真正的行在下列配对的 `result` 中。断言只命中真实行，记录器中恰有一份下表所述请求。

```json
{
  "content": [
    {"type":"reasoning","text":"IGNORE_REASONING"},
    {"type":"tool-call","toolName":"deepseek_search","toolCallId":"c1","providerExecuted":true,"input":{"query":"示例"}},
    {"type":"tool-result","toolName":"deepseek_search","toolCallId":"c1","result":{"results":[{"url":"https://article.test/a","summary":"REAL"}]}},
    {"type":"text","text":"IGNORE_ANSWER"}
  ]
}
```

在夹具中把“示例”换成实际测试输入。不能调用生产请求构造器生成预期值。

- [ ] **Step 2: 验证失败原因**

```bash
deepseek_test "$deepseek_adapter::test_gateway_search_uses_pinned_server_result" -v
```

预期解析到根级诱饵，记录的路径仍以 `/v1/tools/search` 结尾。

- [ ] **Step 3: 实现最小改动**

保留 `bind_search` 和现有查询验证。将 `parameters = compose_parameters(core, options.values)` 提到发送分支之前。原生分支只替换重复的组合表达式，保留原 URL、鉴权、回调、预览和 `options.private`。Vercel 分支把 `self._http`、`self.name`、`self._secret`、`"search"`、`parameters` 交给 `request_tool`。在 `_search_results` 前合流。

| 观察点 | 精确期望 |
|---|---|
| 方法、地址、方式 | `POST https://ai-gateway.vercel.sh/v4/ai/language-model`，`stage="search"`，`json_body`，无 URL 参数或流式返回 |
| 认证 | `Authorization` 仅含当前成员的 Bearer 凭据，`ai-gateway-auth-method` 为 `api-key` |
| 协议头 | `ai-gateway-protocol-version` 为 `0.0.1`，`ai-language-model-specification-version` 为字符串 `4`，`ai-language-model-streaming` 为字符串 `false` |
| 模型 | 私有常量 `_MODELS = ("recursive/flint-v1.1", "nvidia/nemotron-3.5-lightning-free")`。`ai-language-model-id` 取首项，`providerOptions.gateway.models` 仅为后续项组成的数组 |
| 控制 | `providerOptions.gateway.has == ["tool-use"]`，`toolChoice == {"type":"required"}`，`maxOutputTokens == 3072`。不加 `free` 过滤器 |
| 提示 | `prompt` 中恰有一个 `role="user"` 的消息，`content` 中恰有一个 `type="text"` 部分。把目标用 JSON 字符串编码，要求仅调用一次指定工具，随后简短确认 |
| 工具 | `tools` 只有一个 `type="provider"`、`id="gateway.deepseek_search"`、`name="deepseek_search"` 的对象。`args` 固定 `query` 原文与布尔值 `needContent=false` |

```text
检查 parameters 只包含此阶段已支持的键，否则在发送前 raise failure(...)
从 parameters["query"] 取得目标，创建独立的 args、prompt、tools 和路由配置
await http.request_json(...) 一次，headers 用零参数函数在发送时组装并 reveal 当前 SecretValue
_extract 只接受 content 中唯一的同名、同非空 ID、服务端执行、目标相同的调用和成功结果
返回配对的 result 字典给 _search_results，沿用原来的逐行映射和计数
```

采用标准 JSON 解码，不设置 `response_decoder`、`response_inspector` 或 `max_response_bytes`。设置 `preview_bodies=False`。Vercel 外层始终使用 `private_options=True`，使普通查询也不会保留含请求数据的解码异常、响应头文本或传输异常链。原生分支保持原值。初始用例只需对象形式的调用输入，任务 5 补齐字符串及歧义检查。遇到无法证明的结果先拒绝，不降级到模型文本。

分别将根源、混合大小写、根斜杠、显式 443 送入工厂。另测官方源、带路径前缀的自定义源、子域、近似后缀、其他源的路径或查询中含 Vercel 字符串。后者均走原生地址拼接，只带原生成员的认证和字段，不新增 `need_content` 或模型头。

- [ ] **Step 4: 验证目标行为和完整离线套件**

```bash
deepseek_verify "$deepseek_adapter" "$deepseek_acceptance" tests/providers/web/test_deepseek.py tests/acceptance/test_deepseek.py
```

四种允许写法只发送到固定地址。再用仅 Web 的 `_gateway`、独立的 Vercel 环境变量和另一个已启用的 Web 提供商执行首页的显式选择。只有 DeepSeek 发出一个 POST，结果路径属于 `paths.results_dir`，逐行解析只有 `type/url/abstract`，无 Fetch、告警文字或信封。独立禁用全部 Fetch 后调用 Fetch 不外发。

- [ ] **Step 5: 整理后复验**

把模型顺序、固定 URL 和请求构造留在私有模块。模块级只保存不可变常量，任何可变参数均按请求新建。测试使用独立字面量断言。

```bash
deepseek_verify "$deepseek_adapter" "$deepseek_acceptance" tests/providers/web/test_deepseek.py tests/acceptance/test_deepseek.py
```

### Task 3: 映射有效 Search 参数，隔离成员拒绝

**Files:**

- Modify: `src/agent_search_gateway/providers/web/_deepseek_vercel.py`
- Test: `tests/providers/web/test_deepseek_vercel.py`
- Test: `tests/acceptance/test_deepseek_vercel.py`
- Reference: `src/agent_search_gateway/providers/web/deepseek.py:122-172`
- Reference: `src/agent_search_gateway/provider_options.py:365-377,408-446`

- [ ] **Step 1: 写一个失败测试**

在 `test_gateway_search_maps_effective_options` 从注册项取 `operation_policies["search"]`。用 `prepare_options(policy, {"count": 1}, {"count": 50, "localization": "192.0.2.1"})`，再调用 `registration.bind_search(SearchInputs("site:docs", "找哪份文档？"), options, policy)`。用 `bound.query` 与 `effective_options=bound.options` 执行 Search，比较完整 `args` 以及调用前后的参数副本。

- [ ] **Step 2: 验证失败原因**

```bash
deepseek_test "$deepseek_adapter::test_gateway_search_maps_effective_options" -v
```

尚未支持有效的原问和可选字段。应看到成员拒绝或缺少预期字段，不能接受“成功但静默丢失选项”。

- [ ] **Step 3: 实现最小改动**

按 [Vercel 工具参数](https://vercel.com/docs/ai-gateway/models-and-providers/web-search) 和架构第 6.2 节逐项构造。

```text
Search 只接受 query、ori_question、count、localization
args 起始为 {"query": 原查询, "needContent": false}
有 ori_question 才按原值写入 oriQuestion
有 count 时，只有 type(count) is int 且 1 <= count <= 50 才原值传入
有 localization 时要求为单个 IP 地址字符串，校验成功后保留原串
其他键、错误类型或越界值均在发送前 raise failure(provider, stage, 固定原因)
```

地址用标准库 `ipaddress.ip_address` 在判定为字符串后验证，拒绝主机名、空白、网段和作用域后缀，不发 DNS 请求。异常处理块外构造固定失败，不能把无效地址带入错误。验证 IPv4、IPv6 及非法输入。缺省不补 `count`、`localization` 或 `oriQuestion`。不要构造通用的蛇形到驼峰转换。

逐例验证单字符、128 和 129 个 Unicode 字符、全空白、关键词优先、仅问题、重复问题、缺失问题、不同原问长度 128 和 129。过长的次要问题仅被省略。直接传给适配器的有效查询不重写。补测 `count` 的 1、50、0、51、布尔、浮点、字符串和空值。保留已有 `query/queries/ori_question/need_content`、回调与路由保护。顶层 `SearchEntry.model` 仍被拒绝。能通过公共验证的 `extra_body` 如 `prompt`、`model`、`tools`、`toolChoice`、`providerOptions`、`needContent` 也不能进入 Vercel 控制字段。

在验收测试中让 CLI 覆盖配置中的 `count`。再给 `fill_first` 池配置 Vercel 在先、原生在后，传入仅原生可转发的普通扩展字段。用 `credential_selected`、`credential_fallback` 和 HTTP 记录证明首成员未取发送许可，原生成员按原始字段成功。检查 `rate_limit_acquired` 的成员下标。共享策略已保护的字段仍整次返回 `BAD_REQUEST`。

- [ ] **Step 4: 验证目标行为和完整离线套件**

```bash
deepseek_verify "$deepseek_adapter" "$deepseek_acceptance" tests/unit/test_provider_options.py tests/acceptance/test_provider_options.py
```

参数、优先级与隐私标记符合预期。所有本地拒绝均零 Vercel 发送、零相应许可、零模型或工具告警。后续成员仍能使用自己的密钥。

- [ ] **Step 5: 整理后复验**

共用已绑定的 `goal` 与已合并的 `parameters`，消除二次配置合并与重复查询长度判断。

```bash
deepseek_verify "$deepseek_adapter" "$deepseek_acceptance" tests/unit/test_provider_options.py tests/acceptance/test_provider_options.py
```

### Task 4: 接入 Fetch 并验证正文缓存路径

**Files:**

- Modify: `src/agent_search_gateway/providers/web/deepseek.py:227-249`
- Modify: `src/agent_search_gateway/providers/web/_deepseek_vercel.py`
- Test: `tests/providers/web/test_deepseek_vercel.py`
- Test: `tests/acceptance/test_deepseek_vercel.py`
- Reference: `tests/acceptance/test_deepseek.py:234-303,435-492,528-589,691-752`

- [ ] **Step 1: 写一个失败测试**

在 `test_gateway_fetch_pins_normalized_url` 对 `normalize_url(" HTTPS://Article.TEST/a@b?q=a@b#part ")` 调用 Fetch。返回同名调用和结果，内层只有标题和带首尾空白的非空 Unicode 正文。检查 `URLFetchCandidate(raw_content=body, content=body)` 和唯一发送，不能从外层 `content` 数组或标题取正文。

- [ ] **Step 2: 验证失败原因**

```bash
deepseek_test "$deepseek_adapter::test_gateway_fetch_pins_normalized_url" -v
```

旧 Fetch 仍请求原生路径，外层数组不能通过原生字符串检查。

- [ ] **Step 3: 实现最小改动**

保留 `target = str(url)`、8192 字符上限和 `"@" in urlsplit(target).netloc`。先 `compose_parameters({"url": target}, options.values)`，按任务 2 的模式选择发送分支。

```text
遇到 fetch 阶段，parameters 的键必须恰为 {"url"}
选择 deepseek_fetch、gateway.deepseek_fetch 和 {"url": target}
复用相同的固定目标地址、请求头、双模型、输出预算和一次 request_json
将配对结果交给原 parse_fetch_with_diagnostics(payload, self._parse_fetch)
```

逐例覆盖 8192、8193 字符的规范化 URL，普通、带密码和空 userinfo，路径及查询中的合法 `@`，不支持的 Fetch 选项和受保护的 `url/urls`。前置失败不占许可，不发模型告警。原生 Fetch 仍接受既有选项。复跑任务 2 的各类源，检查正确的 Fetch 地址和认证。

扩展 `_gateway` 验收。按请求的 `tools[0].name` 区分同一 URL 上两种操作。只有 `https://llm.test/v1/chat/completions` 可交给 `_completion`。检查实际 JSONL、CLI 文本、`runtime.store.get(normalize_url(...))` 和每次请求的目标。

| 场景 | 操作顺序及预期 |
|---|---|
| 仅 Fetch | 显式选择禁用的 Web 返回 `BAD_REQUEST`，零外发。直接 Fetch 发工具一次，其后 `judge → safety`，缓存两份完全相同的正文 |
| 同时启用，Search 只返回摘要 | Search 后为 `NEED_FETCH`，没有隐式调用。显式 Fetch 得到 `READY`，再次读取既不发工具也不调后处理 |
| Search 返回真实 HTML 正文 | 保存 `raw_content`，`content` 为空，进入 `NEED_JUDGE`。通过后运行 `content_clean → safety`，不再发 Fetch |
| 缓存判定拒绝 | 先移除旧候选，再走一次 Fetch 和新候选的 Judge、Safety。不得沿用被拒正文 |
| 已就绪，给出 focus | 只运行 `focus_summary`，后续无 focus 读取仍返回全文 |

用足够长且能通过 `cheap_check` 的独立样本。CLI 末尾换行与候选的原始空白分别核对。

- [ ] **Step 4: 验证目标行为和完整离线套件**

```bash
deepseek_verify "$deepseek_adapter" "$deepseek_acceptance" tests/providers/web/test_deepseek.py tests/acceptance/test_deepseek.py tests/orchestrators/test_url_fetch_flow.py
```

两种操作共享发送协议，各自恢复原生结果类型。元数据不会触发收费抓取，缓存命中时工具调用次数保持不变。

- [ ] **Step 5: 整理后复验**

只抽取 Search 和 Fetch 共同的外层逻辑。不要修改 `_parse_fetch`、URL 规范化、判定或缓存策略。

```bash
deepseek_verify "$deepseek_adapter" "$deepseek_acceptance" tests/providers/web/test_deepseek.py tests/acceptance/test_deepseek.py tests/orchestrators/test_url_fetch_flow.py
```

## 二、可信结果和错误归属

### Task 5: 核对唯一调用、服务端执行标记和精确目标

**Files:**

- Modify: `src/agent_search_gateway/providers/web/_deepseek_vercel.py`
- Test: `tests/providers/web/test_deepseek_vercel.py`
- Test: `tests/acceptance/test_deepseek_vercel.py`
- Reference: `src/agent_search_gateway/provider_options.py:72-79,116-125`
- Reference: `tests/acceptance/test_deepseek.py:179-232,915-1071`

- [ ] **Step 1: 写一个失败测试**

在 `test_verified_pair_accepts_json_string_input` 将已通过的调用 `input` 从对象换成其合法 JSON 字符串，正文前后插入误导性的 `text` 和 `reasoning`，调换非数据部分位置。先对 Search 验证，再对 Fetch 参数化。用相同内层对象喂给原生成员作独立对照。

- [ ] **Step 2: 验证失败原因**

```bash
deepseek_test "$deepseek_adapter::test_verified_pair_accepts_json_string_input" -v
```

仅支持对象输入的实现拒绝这份有效响应。需要保留真实的工具结果，不能通过读取生成文本使测试通过。

- [ ] **Step 3: 实现最小改动**

通过实际适配器逐一加入反例，在两种操作间共用 `_extract`。将拒绝点对应到下表固定原因，供任务 6 报告。工具名与目标键由本地阶段确定，不从上游回填。

```text
确认 envelope 是对象、无上游错误且 content 是数组
忽略 text 和 reasoning，扫描整个数组中的调用、结果和错误部分
拒绝工具错误、失败标志或冲突。要求一个 tool-call 和一个 tool-result
两边的 toolName 均等于预期名，toolCallId 为同一非空白字符串，按原值比较
call.providerExecuted is True，结果若声明 providerExecuted 也必须为 True
input 若为 str，用 strict_json_loads 解析一次，仅允许解析后为对象
input 若本来是对象，直接检查。按当前阶段核对 input.query 或 input.url 与 target 逐字相等
只取匹配结果的 result 对象，交回原生解析器
```

解码 `input` 时捕获 `OptionError`，退出异常块再抛固定的 `failure(...)`，拒绝重复 JSON 键。不要对已解码的外层重做 JSON 解析。不能用 `finishReason`、模型成功、响应标题或 `result.url` 代替调用证明。

| 单次改变 | 预期原因或结果 |
|---|---|
| 缺调用或结果、只有可解析的模型文本、截断在调用中途 | `missing_result` |
| 顶层错误、`tool-error`、工具部分报告错误、`isError=true` 或失败的结果 | `tool_error` |
| 额外调用或结果、错名、缺失或错配 ID、空白 ID、执行标记缺失或矛盾（含整数 1 冒充 true） | `ambiguous_pair` |
| 输入缺失、非对象、无法解码、重复键、查询改写、URL 只差大小写或片段 | `target_mismatch` |
| 外层结构错误、非对象结果或原生载荷无效 | `invalid_payload` |
| 只截断已验证配对后的回复，或结果与文本位置变化 | 保留有效结果。Fetch 结果无需再次给出 URL |

在 `fill_first` 双成员池中分别让 Vercel 和原生成员排第一，分别测试 Search 和 Fetch。Vercel 首成员返回换目标的工具结果，原生首成员可返回 401 或坏数据。断言先失败、再由另一成员成功，各自使用不同端点和合成密钥，失败内容不进入文件和缓存。单独验证合法空 Search 不轮换。以 Firecrawl 作为独立对照，确认 DeepSeek 成员耗尽时保留成功批次，两者成功且逆序完成时按声明顺序输出，所有调用失败才得到 `ALL_PROVIDERS_FAILED`。

- [ ] **Step 4: 验证目标行为和完整离线套件**

```bash
deepseek_verify "$deepseek_adapter" "$deepseek_acceptance" tests/providers/web/test_deepseek.py tests/acceptance/test_deepseek.py tests/orchestrators/test_unified_search.py
```

对象与字符串形式均能还原相同结果。每个消极样本在当前成员最多发送一次。禁止猜测匹配、改写 URL、解析模型正文或本地重放。

- [ ] **Step 5: 整理后复验**

收拢成一次配对检查和一次目标检查，避免按数组下标或按“找到第一项就返回”接受有冲突的数据。

```bash
deepseek_verify "$deepseek_adapter" "$deepseek_acceptance" tests/providers/web/test_deepseek.py tests/acceptance/test_deepseek.py tests/orchestrators/test_unified_search.py
```

### Task 6: 只为不可用的工具结果记录一次操作告警

**Files:**

- Modify: `src/agent_search_gateway/providers/web/deepseek.py:173-185,236-249`
- Modify: `src/agent_search_gateway/providers/web/_deepseek_vercel.py`
- Test: `tests/providers/web/test_deepseek_vercel.py`
- Test: `tests/acceptance/test_deepseek_vercel.py`
- Reference: `src/agent_search_gateway/providers/web/common.py:59-70,300-310`
- Reference: `tests/acceptance/test_deepseek.py:1074-1296`

- [ ] **Step 1: 写一个失败测试**

在 `test_gateway_rejection_warns_once_without_replay` 让 HTTP 200 只返回带伪造结果的 `text`。调用 Search 后，除 `ExecutionFailure` 外，断言恰有一条 `vercel_tool_failed`，级别为 `logging.WARNING`，字段含 `provider=deepseek`、`stage=search`、`reason=missing_result`，无模型归因、异常栈或第二次发送。

- [ ] **Step 2: 验证失败原因**

```bash
deepseek_test "$deepseek_adapter::test_gateway_rejection_warns_once_without_replay" -v
```

已能拒绝工具结果，但尚无描述操作失败的安全事件。

- [ ] **Step 3: 实现最小改动**

在私有模块中用 `log_event(logging.getLogger(__name__), logging.WARNING, ..., exc_info=False, ...)` 只提交白名单标量。用 `contextlib.suppress(Exception)` 包住纯日志调用，保留 `CancelledError`。按任务 5 的每个拒绝原因复验。

```text
_extract 检查失败 → 在一个出口记录 vercel_tool_failed → 抛固定的 failure(provider, stage, ...)
request_tool 成功后，Vercel 分支选择 payload_guard(provider=..., stage=...)
原生分支继续选择 parser_diagnostics(private_options=options.private)
在选中的上下文内只调用 _search_results 或 parse_fetch_with_diagnostics
payload_guard 通过 parser_diagnostics(private_options=True) 过滤可反射的数据
    若原生载荷解析抛 ExecutionFailure，记录一次 invalid_payload 并原样重新抛出
```

用 `@contextmanager` 定义 `payload_guard`，生成器返回注解为 `Iterator[None]`。在两处发送分支为同一局部变量选择上下文，然后只写一份解析调用。该上下文不包住 `await request_tool`、逐行处理或后处理。内层 `error` 与看似有效数据并存时由原生 `_response_object` 拒绝。这样不会复制 UTF-8 正文验证，内层错误也只产生一条告警。普通传输错误、调用前失败与下游拒绝均不触发工具告警。

用同一内层载荷比较两条路径。Search 检查空数组、混合行、全被淘汰、缺数组、错误伴随数据。独立核对 `provider_candidates_summary` 的 `phase=adapter`、`received/accepted/rejected/rejection_counts` 和顺序。首选非空 `summary`，回退 `snippet`，真实正文仅放 `raw_content`，不能把摘要提升为正文。Fetch 逐个检查普通文本、Markdown、空白、错误类型和转义后的孤立代理码。合法文本原样保留，非法正文不能用标题补齐。

在私有 daemon 中验证以下状态，按独立请求记录工具次数。

| 结果 | URL 记录和后续动作 |
|---|---|
| 目标错配或执行失败，全部成员耗尽 | 可交给下一 Fetch 提供商。若都执行失败，返回 `ALL_PROVIDERS_FAILED`，保留 `NEED_FETCH` 与空正文。同 URL 下一次可成功 |
| 合法候选经 Judge 否决，其他提供商也拒绝或执行失败 | 保留现有混合结果规则，语义耗尽后为 `UNAVAILABLE`。再读只返回 `UNAVAILABLE_MESSAGE` |
| Judge 执行异常 | 遵循当前阶段错误。同一次请求内不轮换成员或重调工具，直接抓取时未接受的正文不入库 |
| Clean、Safety 或 focus 执行异常 | 分别保留 `NEED_CLEAN`、`NEED_SAFETY` 或 `READY`，恢复阶段时不重发工具。Safety 明确否决仍标记不可用 |

- [ ] **Step 4: 验证目标行为和完整离线套件**

```bash
deepseek_verify "$deepseek_adapter" "$deepseek_acceptance" tests/scheduler/test_fetch_outcomes.py tests/orchestrators/test_url_fetch_flow.py
```

每个坏结果只报告一次。合法空数组、逐行拒绝和成功配对不产生工具告警。被拒绝的数据不会出现在 CLI、日志或结果文件里。

- [ ] **Step 5: 整理后复验**

检查只有发送成功后的配对拒绝点和内层解析上下文能产生该事件，两者互斥。复用共享错误类，不添加公共错误码或诊断字段。

```bash
deepseek_verify "$deepseek_adapter" "$deepseek_acceptance" tests/scheduler/test_fetch_outcomes.py tests/orchestrators/test_url_fetch_flow.py
```

## 三、模型告警、HTTP 重试和取消

### Task 7: 备用成功时保留主模型失败证据

**Files:**

- Modify: `src/agent_search_gateway/providers/web/_deepseek_vercel.py`
- Test: `tests/providers/web/test_deepseek_vercel.py`
- Test: `tests/acceptance/test_deepseek_vercel.py`
- Reference: `src/agent_search_gateway/providers/response.py:33-98`
- Reference: `tests/support/response_decoding.py:12-59`

- [ ] **Step 1: 写一个失败测试**

在 `test_backup_success_warns_for_primary_once` 用真实 `HttpExecutor`、`RetryPolicy(2, 0, 0, 5)`、宽松的 `RateGate` 和一份 HTTP 200 有效响应。增加 `providerMetadata.gateway.routing.modelAttempts`，第一项为 Flint，`success=false` 且 `providerAttempts=[]`，第二项为 Nemotron，`success=true`。在 `wire_decode_counts(response)` 中完成一次 Search。显式捕获适配器、私有模块与 executor 的 DEBUG 记录。

- [ ] **Step 2: 验证失败原因**

```bash
deepseek_test "$deepseek_adapter::test_backup_success_warns_for_primary_once" -v
```

应已有可用命中，但 `caplog.records` 中找不到期望的 `vercel_model_failed`。

- [ ] **Step 3: 实现最小改动**

把 `response_diagnostics=lambda response: _observe(response, provider=provider, stage=stage)` 传给标准 `request_json`。通过 `ResponseContext.payload` 读执行器缓存的对象。对每份可用响应，包括外层错误和重试前的响应，各观察一次。按 [Vercel 的尝试记录](https://vercel.com/docs/ai-gateway/models-and-providers/model-fallbacks) 遍历，诊断不能决定是否接收结果。

```text
逐层确认 providerMetadata、gateway、routing 是对象，modelAttempts 是列表
按原数组顺序枚举槽位 i，只有对象且 success is False 才报告
model 从当前 canonicalSlug 精确映射到本地 _MODELS 成员，其他值一律 unknown
只检查原数组 i+1。若为可识别的实际下一次尝试，fallback 填本地常量，否则省略
空 providerAttempts 列表记为 model_unavailable，暂无确证记为 model_attempt_failed
每个失败槽位恰好 log_event 一次，附 provider、stage、model、reason、action=review_model_list
返回供 executor 使用的安全分类字典，模型字段不塞进共享 diagnostics
```

事件名 `vercel_model_failed`，级别 `logging.WARNING`，`exc_info=False`。无路由、只有成功、非布尔结果均不猜测失败。未知标识不回显，不能从请求头或 `modelId` 推断失败模型。保留最后一个失败，不按模型名称跨响应去重。解析器不遍历元数据。

把同一测试扩展至 Fetch。核对 `gateway_event`、`gateway_fields`、日志级别、无异常栈、一条 `rate_limit_acquired`、一次发送、一次解码和实际命中或候选。把任务 4 的 CLI 流程换成含失败主模型的两份成功响应，检查每个阶段一条模型告警、没有工具告警或凭据切换，JSONL、终端正文及 URL 记录均无模型信息。

- [ ] **Step 4: 验证目标行为和完整离线套件**

```bash
deepseek_verify "$deepseek_adapter" "$deepseek_acceptance" tests/providers/test_response_context.py tests/providers/test_provider_response_decoding.py
```

操作成功时用户能看到正常结果，日志仍指明 Flint、实际尝试的 Nemotron、`model_unavailable` 和维护动作。主模型直接成功及缺失元数据时不产生臆测告警。

- [ ] **Step 5: 整理后复验**

复用任务 6 的安全日志出口。禁止保留上一请求的模型列表、目标、提示、响应或计数。

```bash
deepseek_verify "$deepseek_adapter" "$deepseek_acceptance" tests/providers/test_response_context.py tests/providers/test_provider_response_decoding.py
```

### Task 8: 从证据分类失败，隔离诊断与隐私

**Files:**

- Modify: `src/agent_search_gateway/providers/web/_deepseek_vercel.py`
- Test: `tests/providers/web/test_deepseek_vercel.py`
- Reference: `src/agent_search_gateway/observability.py:419-467,702-741,759-817`
- Reference: `tests/providers/web/test_deepseek.py:961-975,1454-1662`

- [ ] **Step 1: 写一个失败测试**

在 `test_model_failure_uses_last_non_success_status` 给失败的主模型提供两个 `providerAttempts`，依次含 `statusCode=200`、`statusCode=400`，第二模型成功。要求只有一条模型告警，`reason=model_request_rejected`、`model_status=400`，外层 HTTP 仍为 200。

- [ ] **Step 2: 验证失败原因**

```bash
deepseek_test "$deepseek_adapter::test_model_failure_uses_last_non_success_status" -v
```

当前只能给出通用分类，不能指明有效的嵌套状态。

- [ ] **Step 3: 实现最小改动**

只处理已证实失败的模型记录。扫描其 `providerAttempts` 中的对象，保留最后一个 `type(statusCode) is int`、在 100–599 内且不在 200–299 的值，存在时另记 `model_status`。不把它写到外层 `status/http_status`，不读取自由文本寻找原因。

| 证据 | `reason` |
|---|---|
| 明确空列表，或选中 404 | `model_unavailable` |
| 429 | `model_rate_limited` |
| 408 或 500–599 | `model_transient_failure` |
| 其余 400–499 | `model_request_rejected` |
| 无列表、全是成功状态、无效或无法定性的证据 | `model_attempt_failed` |

逐一加入字符串状态、布尔、浮点、越界、200 后 503 再 200、未知 slug、错误类型、缺失 `success`、相邻损坏项、丢失整个路由。验证内层 429/503 配合外层 200 时，`gate.next_available_in_seconds()` 在宽松窗口中仍为零，没有 `http_retrying`。失败主模型加无效最终工具结果应分别收到一条模型告警与一条工具告警。

按以下方式分开检查结构化字段和最终输出。

1. 用 `caplog` 检查新事件允许的键和值。再用 `configure_debug_logging(tmp_path / "debug.log", stderr=io.StringIO())`，注册合成秘密，在 `finally` 调用 `session.close()`，检查完整 stderr 与文件。调试处理器会关闭向根日志传播，两个断言分开运行。
2. 在无显式选项和携带原问、选项的两类请求中，将不同标记放入密钥及编码形式、输入 URL、查询、提示、参数、工具 ID 外的非可信字段、正文、生成文本、推理、错误、响应头和异常。检查完整适配器及 HTTP 日志、错误字符串、诊断与异常链均不含标记。共享 `upstream_body_preview` 事件可能仍记录长度，两侧 `*_body_preview` 均须为 `None`。不要过滤掉这类记录后才检查。
3. 在私有模块的诊断入口注入普通异常，分别验证成功、失败及重试结论不变。日志出口失败也不能掩盖业务错误。再注入 `asyncio.CancelledError`，必须立即向上传播。只捕获普通诊断异常，保留 executor 的 `best_effort_diagnostics` 行为。

- [ ] **Step 4: 验证目标行为和完整离线套件**

```bash
deepseek_verify "$deepseek_adapter" tests/observability/test_provider_option_privacy.py tests/observability/test_provider_event_logging.py tests/daemon/test_daemon_debug.py
```

逐模型分类准确，失败记录数与嵌套提供商次数无关。未出现原始标记、重复事件、错误冷却或新增日志处理器。

- [ ] **Step 5: 整理后复验**

把状态读取和分类收束为私有纯函数，只接受本地常量和已校验标量。不可将未知错误一律解释成模型退役。

```bash
deepseek_verify "$deepseek_adapter" tests/observability/test_provider_option_privacy.py tests/observability/test_provider_event_logging.py tests/daemon/test_daemon_debug.py
```

### Task 9: 保留外层 HTTP 分类、共享冷却和取消释放

**Files:**

- Modify: `src/agent_search_gateway/providers/web/_deepseek_vercel.py`
- Test: `tests/providers/web/test_deepseek_vercel.py`
- Test: `tests/acceptance/test_deepseek_vercel.py`
- Reference: `tests/support/controlled.py:29-53`
- Reference: `tests/providers/web/test_deepseek.py:1185-1359`
- Reference: `tests/orchestrators/test_url_fetch_singleflight.py:386-421`

- [ ] **Step 1: 写一个失败测试**

在 `test_gateway_decode_failure_retains_protocol_diagnostics` 返回带私有标记的损坏 JSON 和 HTTP 200。对 `ProtocolFailure` 同时断言 `code is ErrorCode.PROTOCOL_ERROR`、`diagnostics.get("category") == "decode"`、一次发送和一次解码。不能出现原始解码异常链、模型或工具告警。

- [ ] **Step 2: 验证失败原因**

```bash
deepseek_test "$deepseek_adapter::test_gateway_decode_failure_retains_protocol_diagnostics" -v
```

若诊断回调直接读取失败并被通用保护吞掉，执行器仍抛协议错误，但合并后的响应诊断缺 `decode` 分类。该断言能区分两者。

- [ ] **Step 3: 实现最小改动**

只补足 `_observe` 的外层诊断。保留 executor 的决定权。

```text
从 response.payload 读共享值，ValueError 只标记解码失败
若成功解码，按任务 7–8 观察尝试，即使外层非 2xx
非 2xx → 返回 category=http_status、semantic_result=error
2xx 且解码失败 → 返回 category=decode、semantic_result=unknown
其余 → 不抢先宣布工具成功，返回安全的空映射即可
由 request_json 自己返回或抛出原异常，之后才可能调用 _extract
```

用 `ManualClock.monotonic/sleep` 同时驱动 `HttpExecutor` 和 `RateGate`。在每次实际发送时记录阶段、地址和单调时间。按 `stage` 过滤 `rate_limit_acquired` 及 `http_attempt_started`。用 `wire_decode_counts(*responses)` 验证每个有完整响应的物理尝试只解码一次。独立观察重试和失败事件。

| 场景 | 预期 |
|---|---|
| 400，两个模型均明确失败 | 一次发送，依次两条模型告警，末条无 `fallback`，抛 `HttpStatusFailure` 且 `exc.status_code == 400`，不发工具告警 |
| 3xx 带 Location、401、402、403、404，或无可解码路由的 400 | 保留真实状态，零跟随、零同成员重试，不猜失败模型 |
| 429，`Retry-After: 2`，之后响应有效 | t=0 有一次发送，已观察的模型告警保留。t<2 不能再次发送，t=2 恢复。原操作两次发送、两次许可，一条 `http_retrying` 且 `delay_source=retry_after` |
| 同一 gate 的另一个操作 | 另开用例，在上述冷却公布后启动不同阶段，宽松窗口和大于 2 秒的等待预算。推进到 1 秒仍无新发送，2 秒后两个任务均完成。合计三次发送和许可，按阶段分别为 2、1 |
| 408、5xx、`ReadTimeout`、`ConnectError` | 设最大尝试数 2，分别验证第二次恢复和耗尽。每次实发一次许可。无响应时无解码和模型归因，耗尽抛现有执行错误 |
| 本地等待预算先耗尽 | 无额外发送或模型告警，保持池和调度器的原有失败理由 |

让测试等到手动时钟已登记等待再推进，避免真实睡眠。另在 `_gateway` 中给唯一成员 `max_concurrency=1`，用事件阻塞首次工具请求。以任务调用 `runtime.fetch_orchestrator.url_fetch(target)`，等传输进入后取消并等待 `CancelledError`。断言无回退、无已接收正文，保持 `NEED_FETCH`。在有界 `asyncio.timeout` 中用同一运行时、密钥及 URL 再次 Fetch，必须成功到 `READY`。取消真正运行的任务，不能仅断开 CLI 客户端。清理所有未完成任务并退出 daemon。

- [ ] **Step 4: 验证目标行为和完整离线套件**

```bash
deepseek_verify "$deepseek_adapter" "$deepseek_acceptance" tests/runtime/test_unified_provider_pools.py tests/scheduler/test_fetch_capacity.py tests/orchestrators/test_url_fetch_singleflight.py
```

每次实际发送均可对应许可和尝试。外层失败保留原来的分类和退避，HTTP 200 的配对失败不触发重试。取消后锁、预约和客户端均已释放。

- [ ] **Step 5: 整理后复验**

检查私有模块没有手动循环、睡眠、重发、冷却写入或吞掉取消的捕获范围。协议与权限失败分别检查，失败判定不依赖日志是否成功。

```bash
deepseek_verify "$deepseek_adapter" "$deepseek_acceptance" tests/runtime/test_unified_provider_pools.py tests/scheduler/test_fetch_capacity.py tests/orchestrators/test_url_fetch_singleflight.py
```

## 四、配置示例与独立实网验证

### Task 10: 只在原生成员旁增加替换说明，验证可恢复性

**Files:**

- Modify: `config.example.toml:455-467`
- Test: `tests/acceptance/test_deepseek_vercel.py`
- Regression: `tests/docs/test_documented_config.py:175-192,1813-1905`
- Reference: `tests/support/live_config.py:28-45`

- [ ] **Step 1: 写一个失败测试**

在 `test_template_offers_one_reversible_gateway_member` 读取本工作树模板，定位唯一 `[[providers.deepseek.credentials]]` 区段。取出其中两行注释的替代赋值，去掉注释前缀后用 `tomllib.loads` 解析，期望仅有 Vercel 源和环境变量名。另用 `provider_template("deepseek")` 验证实际 TOML 仍关闭两个开关，且仅有原生凭据。

- [ ] **Step 2: 验证失败原因**

```bash
deepseek_test "$deepseek_acceptance::test_template_offers_one_reversible_gateway_member" -v
```

当前模板里缺少可供用户替换的 Vercel 源和密钥引用。

- [ ] **Step 3: 实现最小改动**

在现有成员内保留原两行和 `rate_limits`，增加英文说明，明确“替换现有两行”，避免直接取消注释导致 TOML 重复键。只写变量名。按表中两项各写一行注释形式的 TOML 赋值，再用英文注明工具和模型分别计费、NVIDIA 记录输入输出、仅限公开非敏感数据试用，禁止用于生产和关键业务。

| 现有成员的字段 | 建议替换的值 |
|---|---|
| `api_url` | `https://ai-gateway.vercel.sh` |
| `api_key_env` | `AI_GATEWAY_API_KEY`（变量名） |

用模板的独立副本跑以下对照，始终使用合成秘密和私有 daemon。`web_options` 传完整 provider 表，避免测试辅助代码补回默认开关或凭据。

1. 仅启用接口，原生 `https://api.deepseek.com`、`DEEPSEEK_API_KEY`、25 次/秒的本地窗口及单成员保持不变。无已配置密钥时启用失败。两个开关关闭时不查密钥。
2. 只在已有成员上覆盖两项，再分别打开 Web、Fetch 和两者。没有原生密钥仍可执行。验证缺 Vercel 密钥时启动失败，换一个自定义 `api_key_env` 同样可用。Fetch 后处理仍使用独立的合成配置。
3. 重新建立同名提供商，换成 `https://native.test/prefix/` 与另一密钥引用，移除 Vercel 环境变量。两次请求只命中 `/prefix/v1/tools/search` 和 `/prefix/v1/tools/fetch`，原生请求没有模型头或工具信封。

- [ ] **Step 4: 验证目标行为和完整离线套件**

```bash
deepseek_verify "$deepseek_acceptance" tests/docs/test_documented_config.py tests/docs/test_installation_template.py tests/unit/test_live_config.py
```

示例可正常解析。启用、切换、恢复均未增加提供商或修改用户配置，现有模板和文档契约通过。

- [ ] **Step 5: 整理后复验**

将替代值放在同一处注释内，不增加第二个成员、额外默认选项或新模板。检查前后模板解析出的有效配置相等。

```bash
deepseek_verify "$deepseek_acceptance" tests/docs/test_documented_config.py tests/docs/test_installation_template.py tests/unit/test_live_config.py
```

### Task 11: 在实网发送前独立校验目标与次数

**Files:**

- Create and test: `tests/integration/test_live_deepseek_vercel.py`
- Reference: `tests/support/live_config.py:101-178`
- Reference: `tests/unit/test_live_config.py:79-100`
- Reference: `src/agent_search_gateway/providers/contracts.py:65-83,133-144`

- [ ] **Step 1: 写一个失败测试**

在 `test_probe_blocks_wrong_destination_before_send` 用仅连接 `httpx.MockTransport` 的异步客户端和合成凭据，构造一份除目标主机外均合法的 POST。为测试文件定义仅携带固定分类的本地拒绝异常，先核对未受保护的客户端能否阻止错误目标。期望抛该异常且传输记录为空。此测试不得创建能连接公网的客户端。

- [ ] **Step 2: 验证失败原因**

```bash
deepseek_test "$deepseek_live::test_probe_blocks_wrong_destination_before_send" -v
```

没有请求前置检查时，错误主机会到达模拟传输，未抛预期的阻断异常。确认第一次失败发生在此断言。

- [ ] **Step 3: 实现最小改动**

在这个测试文件内实现探测入口 `_probe(stage, env, *, transport=None)` 和请求钩子。为上面的客户端安装相同的钩子。离线用例始终显式注入合成环境和模拟传输，真实入口在任务 12 才启用。所有阻断都用显式条件和固定异常，禁止用可被 `python -O` 消除的 `assert`。

```text
若 env.get("WEB_SEARCH_RUN_INTEGRATION") != "1" → pytest.skip，尚未读取密钥
若 AI_GATEWAY_API_KEY 缺失或全空白 → pytest.skip，尚未构建客户端
interface 为 search 对应 web，fetch 对应 fetch
overrides 只含表中 api_url 和 api_key_env 两项
config = build_live_config("deepseek", interface, 只含所选环境引用的映射,
                           attempts=1, credential=overrides)
在总时间上限内打开带 request hook、follow_redirects=False 的 httpx.AsyncClient
adapters, options = direct_adapters(config, client)
adapter = adapters.require_web()
按阶段显式检查 KeywordSearchProvider 或 URLFetchProvider
调用 adapter.search(公开问题, effective_options=options)
或 adapter.fetch(normalize_url(公开网址), effective_options=options)
```

用模板提供的请求选项、超时及代理策略。若需约束耗时，用外层 `asyncio.timeout`，不增加尝试。直接客户端遵循解析出的 `use_proxy`，合成传输用 `trust_env=False` 防止环境代理将模拟请求送出。使用 `Python documentation asyncio tasks` 和 `https://example.org/`。不要访问个人 TOML、原生 DeepSeek 密钥或真实后处理。模块导入和收集时不读凭据、不开客户端。

请求钩子在任何实际发送前拒绝第二次请求、重定向目标、错误方法、非固定完整 URL、多余查询、非唯一或不匹配的认证头、错误协议头、流式模式及模型次序变化。独立解析请求体，验证一个指定工具、提示中的 JSON 目标、`args` 的精确目标、搜索元数据模式、允许的有效选项、必选工具、输出上限和路由约束。与测试内预期比较，不导入生产私有模块或从待验请求反推期望。拒绝前后均保留安全计数。

离线分别测试开关未设置、空密钥、错误密钥/主机/操作/目标/模型、第二次发送、重定向和正常单次通过。检查跳过和阻断的实际发送次数分别为 0，重复发送只允许首个通过。使用异步上下文管理客户端，覆盖正常返回、拒绝、超时和取消的关闭路径。

- [ ] **Step 4: 验证目标行为和完整离线套件**

```bash
deepseek_verify "$deepseek_live" tests/unit/test_live_config.py
```

默认收集和离线测试不需要真实凭据，错误目标在传输前被拒绝，配置来自当前工作树。

- [ ] **Step 5: 整理后复验**

只保留实网测试需要的状态，区分尝试、允许发送和收到完整响应。模拟及实网入口共用校验逻辑，不能把模拟结果上报为实网成功。

```bash
deepseek_verify "$deepseek_live" tests/unit/test_live_config.py
```

### Task 12: 用独立响应证据验收两种真实操作

**Files:**

- Modify and test: `tests/integration/test_live_deepseek_vercel.py`
- Reference: `tests/integration/test_live_deepseek.py:402-410,654-680`
- Regression: `tests/unit/test_deepseek_live_evidence.py`

- [ ] **Step 1: 写一个失败测试**

在 `test_probe_requires_traceable_search_hit` 给任务 11 的 `_probe` 一个正确配对、`results=[]`、助手正文中却含完整伪造命中的 HTTP 200。生产适配器允许空批次，实网验收要能证明至少一条真实命中。要求捕获固定的 `contract_failure` 并检查仅一次发送和完整关闭。

- [ ] **Step 2: 验证失败原因**

```bash
deepseek_test "$deepseek_live::test_probe_requires_traceable_search_hit" -v
```

仅验证请求和适配器无异常时，空批次会被误判为验证成功。

- [ ] **Step 3: 实现最小改动**

为同一客户端增加异步响应观察。在钩子中等待 `response.aread()` 完成，保留状态和完成标记，单独解读已缓存的响应字节。读取或校验出错要确保响应和客户端关闭。测试的独立解读与生产路径一次解码的断言分开。

```text
用测试自己的预期工具名和已知目标验证完整响应、非错误结果和唯一服务端配对
自行核对 toolCallId、toolName、providerExecuted、input 的对象或 JSON 字符串、逐字目标
Search 从匹配 result.results 提取可用原始行
    至少一条命中有有效 HTTP(S) URL 和可用摘要或标题，能追溯到同一行的 URL 和文本
Fetch 从匹配 result.content 得到非空 UTF-8 正文
    逐字比较候选 raw_content 与 content 二者，保留空白
只有一次合规发送、一次完整成功响应、证据匹配、按时结束和客户端关闭均成立才通过
```

验证器不调用生产 `_extract`，不使用模型答复作证。把独立校验器直接喂给助手文本伪装、重复配对、错 ID、错目标、空 Search、无关命中、Fetch 正文不一致、响应中断等用例，即使生产已经拒绝它们也要能识别。用合成合法配对覆盖两种操作、备用成功、无路由、不同排名和不同页面正文。支持公开工具调用，不固定网页措辞、价格或哪个模型成功。

新增 `test_live_deepseek_vercel_search` 和 `test_live_deepseek_vercel_fetch`。两者在运行时分别调用 `_probe`，各允许一次真实 POST，套用显式的总时限，例如 90 秒。未启用或缺密钥跳过。拒绝、上游非成功、传输失败、超时、响应不符合约定及关闭失败均单独标记。真实入口禁止注入模拟传输。把 `caplog` 阈值调高，报告仅含阶段、安全类别、状态、次数、结果条数或 UTF-8 字节数和已知模型的布尔结果。将潜在敏感异常隔离在捕获块内，块外用固定消息 `pytest.fail(..., pytrace=False)`。取消向上传播，不打印请求头、响应、原始异常或局部变量。

- [ ] **Step 4: 验证目标行为和完整离线套件**

```bash
deepseek_test -q -rs "$deepseek_live" -k 'test_live_deepseek_vercel_search or test_live_deepseek_vercel_fetch'
deepseek_verify "$deepseek_live" tests/unit/test_live_config.py tests/unit/test_deepseek_live_evidence.py
```

第一条命令准确选中并跳过两个真实入口。离线模拟分别证明有效成功和错误阻断，不读取或消耗真实密钥。

- [ ] **Step 5: 整理后复验**

将断言中可能展开的原文替换为安全的分类与计数。复核在优化模式下仍能阻断错误地址和空结果，pytest 的断言改写不能代替人工核对显式分支。

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp python -O -m pytest -q "$deepseek_live" -k test_probe
deepseek_verify "$deepseek_live" tests/unit/test_live_config.py tests/unit/test_deepseek_live_evidence.py
```

### Task 13: 说明如何启用、排查费用和撤回支持

**Files:**

- Docs: `README.md:436-449`
- Docs: `docs/public-interface.md:287-304`
- Docs: `docs/provider-rate-limits.md:165-171`
- Docs: `CHANGELOG.md:9-11`
- Regression: `tests/docs/test_documented_config.py:523-612,1813-1905`

- [ ] **Step 1: 写一个失败测试**

用下一步的一次性检查验证四份面向用户的文件，限制变更日志检查范围为 Unreleased。随后还要执行真实例子解析、原生文档契约和人工内容审查。无需增加第四个测试文件。

- [ ] **Step 2: 验证失败原因**

```bash
python3 -B - <<'PY'
from pathlib import Path
required = {
    "README.md": ("https://ai-gateway.vercel.sh", "AI_GATEWAY_API_KEY", "NVIDIA"),
    "docs/public-interface.md": ("https://ai-gateway.vercel.sh", "AI_GATEWAY_API_KEY", "needContent", "vercel_model_failed", "vercel_tool_failed"),
    "docs/provider-rate-limits.md": ("recursive/flint-v1.1", "nvidia/nemotron-3.5-lightning-free", "0.75", "2026-12-22", "NVIDIA"),
    "CHANGELOG.md": ("Vercel", "DeepSeek"),
}
for name, terms in required.items():
    body = Path(name).read_text(encoding="utf-8")
    if name == "CHANGELOG.md":
        body = body.split("## [Unreleased]", 1)[1].split("\n## ", 1)[0]
    missing = [term for term in terms if term not in body]
    if missing:
        raise SystemExit(f"{name} missing {missing}")
print("DeepSeek Vercel references OK")
PY
```

预期报告缺少 Vercel 源、密钥引用或说明。若某项已有覆盖，核对对应段落再补缺项。

- [ ] **Step 3: 实现最小改动**

沿用现有英文文档、DeepSeek 标题、示例和锚点。先明确原生默认，再说明替换两项的效果。保持第 10 项的示例与实际请求一致。

- `README.md` 给出原生成员和两个替代值，要求先升级、只替换一组值、按需开启 Web/Fetch、设置所选环境变量并重启 daemon。列出本计划开头的命令，说明仅使用 Vercel 时无需原生 key，Fetch 仍需后处理。突出试用及日志披露，给出换回原生的操作。
- `docs/public-interface.md` 说明保留主机仅支持 HTTPS 根源，复制来的 `/v1` 等后缀无效。其他源保留原生拼接。说明优先关键词、原问限制、1–128 字符、`needContent=false`、可选整数 `count` 与 IP `localization`、Fetch 仅接受至多 8192 字符且无 userinfo 的规范化 URL。写明不支持的字段使该成员失败、工具结果配对、空批次、正文判定、缓存、现有 CLI/MCP 输出及两种告警的区别。区分输入绑定与上游页面最终身份。
- 说明 `agent-search-gateway start --debug` 可在 stderr 和轮转的 `~/.cache/agent-search-gateway-cli/logs/debug.log` 中查看 `vercel_model_failed`、`action=review_model_list`、观察到的 `fallback` 和 `vercel_tool_failed`。普通启动不创建或追加这个文件。瞬时失败应先看频率和状态，不能据此判定下架。元数据缺失或成功时变价均可能无告警。
- `docs/provider-rate-limits.md` 在原生计费段落下加单独说明。现有测试锁定提供商表及原生选项表的唯一行和原始核验日期，不增加第二个 DeepSeek 条目。引用 [工具费用](https://vercel.com/docs/ai-gateway/models-and-providers/web-search)、[模型回退](https://vercel.com/docs/ai-gateway/models-and-providers/model-fallbacks)、[额度](https://vercel.com/docs/ai-gateway/pricing)、[Flint](https://vercel.com/ai-gateway/models/recursive/flint-v1.1) 和 [Nemotron 试用限制](https://vercel.com/ai-gateway/models/nvidia/nemotron-3.5-lightning-free)。
- 按 2026-12-22 快照写明先 `recursive/flint-v1.1` 后 `nvidia/nemotron-3.5-lightning-free`。两项工具各 USD 0.75 / 1,000 次计费调用，成功返回非空结果或正文可能收费，即使本地最终拒绝。推理和工具上下文 token 另计。每月 USD 5 免费额度限符合条件的模型。端点、可用性与价格可能变化，3072 输出上限不保证免费。模型列表无自动付费兜底，物理重试、结局未知的请求和用户另配的原生成员仍有费用风险。
- 区分模板共享的每密钥 25 次/秒窗口与上游限制。一次 HTTP 请求中的服务端模型尝试不额外取本地许可。提示、查询、目标和工具输出可能到达 Vercel 与模型服务商。NVIDIA 记录输入和输出，限制为试用。禁止在示例中建议用于敏感、生产或关键业务数据。说明内部 SDK HTTP 协议存在变化风险。
- `CHANGELOG.md` 在 `## [Unreleased]` 下添加 `### Added` 简短条目及说明链接，保留历史。

- [ ] **Step 4: 验证目标行为和完整离线套件**

```bash
uv run --locked --group docs --extra mcp python scripts/build_docs.py
deepseek_verify tests/docs "$deepseek_acceptance"
```

先原样重跑 Step 2，预期 `DeepSeek Vercel references OK`。检查渲染后的说明、原生参数表与链接，文档构建和两轮离线测试通过。

- [ ] **Step 5: 整理后复验**

将完整费用来源放在限速文档，其余文件保留必要风险提示与链接。再跑 Step 2，核对 README 和公共接口的命令可由现有 CLI 解析。

```bash
uv run --locked --group docs --extra mcp python scripts/build_docs.py
deepseek_verify tests/docs "$deepseek_acceptance"
```

## 完成实现后的验收

### 1. 离线验收

在工作树根目录按顺序执行，保存实际命令、提交、退出状态、测试数量与跳过原因。所有代码和文档检查均应退出 0，真实测试应明确跳过。

```bash
export WEB_SEARCH_RUN_INTEGRATION=0
uv sync --locked --group dev --extra mcp
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q \
  tests/providers/web/test_deepseek.py tests/providers/web/test_deepseek_vercel.py \
  tests/acceptance/test_deepseek.py tests/acceptance/test_deepseek_vercel.py \
  tests/integration/test_live_deepseek_vercel.py \
  tests/unit/test_deepseek_live_evidence.py tests/unit/test_live_config.py
uv run --locked --extra mcp ruff format --check src tests scripts
uv run --locked --extra mcp ruff check .
uv run --locked --extra mcp mypy src tests scripts
WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -q
uv run --locked --group docs --extra mcp python scripts/build_docs.py
git diff --check 892af296721a3552f119b5830172276f80b4db28 --
git diff --name-status 892af296721a3552f119b5830172276f80b4db28 --
git status --short --untracked-files=all
```

基准提交之后还会包含本计划文件，核对范围时单列。把已提交、暂存、未暂存和未跟踪文件与文件分工表逐项比较。生产改动只有适配器与私有模块。不改注册表、共享日志、HTTP 执行器、配置模型、调度、缓存、CLI、MCP、打包或锁文件。重读完整告警的合成样本，确认没有明文泄露。

### 2. 可选实网验收

仅在实施阶段明确启用真实调用时执行。先复核当前价格、模型资格和试用限制。使用公开测试输入，环境中仅需提供 Vercel 的密钥引用。不要将密钥写入命令、输出或仓库。两个入口各最多一次 POST，可分别用对应 pytest 节点选择。以下合并命令只运行这两个入口，若已执行就不要为生成报告再跑一遍。

```bash
WEB_SEARCH_RUN_INTEGRATION=1 uv run --locked --extra mcp pytest -q -rs -s \
  tests/integration/test_live_deepseek_vercel.py \
  -k 'test_live_deepseek_vercel_search or test_live_deepseek_vercel_fetch'
```

Search 与 Fetch 单独报告。每项列出是否真正完成、外层状态、尝试次数、可追溯命中数或正文 UTF-8 字节数，以及有证据的已知模型结果。明确区分跳过、拦截、上游拒绝、网络或超时、契约不符、资源回收失败和通过。没有实网成功证据就把该项列为未验证。不得强制真实模型失败、发价格探测或用首轮 HTTP 可行性检查替代验收。

### 3. 移除演练和交付

用任务 10 的自定义原生端点测试验证切回行为，代码层只做差异审查。将来移除支持时先让使用者更换源与对应的密钥引用并重启，再移除私有模块、适配器的导入、判定和两处分支，恢复原生解析上下文。删除三个专用测试文件和当前使用说明，保留历史变更日志。无需迁移配额、缓存、协议或依赖。原生测试不应导入私有模块。

```bash
deepseek_test -q tests/providers/web/test_deepseek.py tests/acceptance/test_deepseek.py \
  tests/doctor/test_deepseek_no_network.py tests/unit/test_deepseek_live_evidence.py
deepseek_test -q "$deepseek_acceptance::test_template_offers_one_reversible_gateway_member"
```

预期原生和自定义源回归均通过。交付摘要分别列出原生回归、Vercel 离线测试、静态检查、全套与文档构建、Search 实网、Fetch 实网和文件范围。实现与验收按上述步骤执行，本计划不记录尚未发生的结果。

## 设计覆盖索引

| 设计约束 | 对应任务 |
|---|---|
| 架构 1–3.2、4、5.1、6.1，错误处理 2，测试 1–2 | 1–4、10 覆盖端点、成员、开关、绑定、身份及参数 |
| 架构 3.4、5.2–5.4、6.2–6.3，错误处理 4、6，测试 3、5 | 2–6、9 覆盖协议、配对、解析、凭据和提供商回退、缓存与清理 |
| 架构 3.3、3.5，错误处理 1、3、5、7，测试 4 | 6–9 覆盖操作与模型告警、真实 HTTP 执行器、解码、隐私及冷却 |
| 架构 3.6、6.4–6.6，测试 5–7 | 10–13 和最终验收覆盖恢复、实网证据、费用、试用限制、文档及改动范围 |
