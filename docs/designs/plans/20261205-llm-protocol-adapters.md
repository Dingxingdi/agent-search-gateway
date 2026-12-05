# Native LLM Protocol Adapters Implementation Plan

**Goal:** 为现有 LLM 文本和 JSON 调用接入 OpenAI Responses、Anthropic Messages 和 Gemini Interactions，在 Search 和 Fetch 中复用现有凭证、配额、重试与故障转移。

**Architecture:** [docs/designs/architectures/20261205-llm-protocol-adapters.md](../architectures/20261205-llm-protocol-adapters.md)

**Error handling:** [docs/designs/error-handlings/20261205-llm-protocol-adapters.md](../error-handlings/20261205-llm-protocol-adapters.md)

**Testing:** [docs/designs/testings/20261205-llm-protocol-adapters.md](../testings/20261205-llm-protocol-adapters.md)

---

## 执行起点与文件职责

在 `design-llm-protocol-adapters-20261205` 工作树实施。三份设计位于提交 `d270733`，对应代码基线 v4.0.0（`909a797`）。下列行号用于定位该基线。文中的命令和预期结果供实施时使用。[Issue #8](https://github.com/Dingxingdi/agent-search-gateway/issues/8)

| 生产文件 | 修改和职责 |
|---|---|
| `src/agent_search_gateway/config.py` | 扩展协议组合校验，为配置解析与直接调用提供同一份原生参数规则。 |
| `src/agent_search_gateway/providers/contracts.py` | 在物理客户端协议中声明同步的请求准备方法。 |
| `src/agent_search_gateway/providers/llm/common.py`（新增） | 从 Chat 提取准备、字节裁剪、执行、协议重试、JSON 解码、日志与关闭流程。 |
| `src/agent_search_gateway/providers/llm/openai_chat.py` | 保留现有客户端入口、请求编码、预检时机、文本提取和诊断。 |
| `src/agent_search_gateway/providers/llm/openai_responses.py`（新增） | Responses 请求映射与最终 assistant 消息提取。 |
| `src/agent_search_gateway/providers/llm/anthropic_messages.py`（新增） | Messages 请求映射与结合调用参数的停止原因校验。 |
| `src/agent_search_gateway/providers/llm/gemini_interactions.py`（新增） | 固定修订版的 Interactions 请求映射与最终输出片段提取。 |
| `src/agent_search_gateway/runtime.py` | 按别名的协议组合选择适配器，逐凭证构造，并把结构化准备接口交给现有 alias pool。 |

配置解析后，每条 Search 或 Fetch invocation 仍只有 `provider/model/extra_body`。Runtime 为一个别名建立一个池，每个物理凭证各有一个适配器及 executor。准备请求时保留原始 `TruncatableMessage`，待字节拟合器给出一版候选消息后，再映射成选定协议的完整 JSON。Fetch 在下一个别名上从原始消息重新准备。同一别名换凭证时复用已准备的字节。阶段校验、Search Markdown 解析与结果聚合继续使用现有入口。

## 任务执行约定

每个任务按 RED → GREEN → REFACTOR 执行。矩阵中的每个新增行为分别做一次循环：先写一个独立用例，用给出的 node ID 或 `-k` 选择器运行，确认失败原因，再作最小修改。新协议的首个用例从既有 Runtime 入口出发，待 factory 与适配器接通后再补直接构造的用例。这样可以先观测真实旧行为，避免把导入或收集错误误记为 RED。移动已有 Chat 代码时先建立绿色基线。已经通过的回归断言直接保留，不人为制造失败。

每项 GREEN 及其重构之后，运行该项定向命令和 `uv run --extra mcp pytest -q`。使用隔离的临时配置、合成凭证和 `httpx.MockTransport`。涉及装配、配额和状态的测试使用真实 Runtime、池、时钟/事件和 URLStore，网络替身仅放在上游 HTTP 边界。从第一次测试起沿用 CI 设置 `export WEB_SEARCH_RUN_INTEGRATION=0`。

### Task 1: 扩展协议组合与六处 invocation 校验

**Files:** 修改 `src/agent_search_gateway/config.py:663-821`。扩展 `tests/unit/test_config_llm.py`、`tests/doctor/test_config.py`。复用 `tests/doctor/test_no_network.py`。

- [x] **Step 1 — RED。** 新增 `test_native_pair_resolves_for_referenced_alias`，以同一任意模型名、合成凭证和兼容代理的 base URL 参数化四个组合：`openai/chat_completions`、`openai/responses`、`anthropic/messages`、`gemini/interactions`。为 Messages 配置显式正数 `max_tokens`，断言解析出的 pair、调用选项与凭证身份。把现有 `_bad_endpoint`（约 774 行）的 `openai/responses` 移入正例，负例改用 `openai/messages`。保留 `_bad_protocol` 的 `anthropic/chat_completions`。复用 `_config`、`_environment` 和 `_STAGES`。
- [x] **Step 2 — 验证 RED。** `uv run --extra mcp pytest -q tests/unit/test_config_llm.py -k native_pair_resolves_for_referenced_alias`。现有 Chat 参数通过，合法原生组合被旧校验拒绝。
- [x] **Step 3 — GREEN。** 在 `_resolve_referenced_llm_providers` 的现有 Chat 专用判断（734–735 行）扩展组合校验。保留未引用别名的既有废弃字段检查和早退，以及 `_llm_invocations` 内的逐调用 deepcopy。在所有引用别名解析成功后，带配置路径与原始索引遍历 Search、公共 Fetch 及四个 stage 各自的 invocation，按其别名的 pair 调用纯校验函数。出现问题时在解析层转为 `ConfigFailure(CONFIG_ERROR)`。遍历原始池，可以检查到在某阶段被同身份候选遮蔽的公共项。Chat 的保留字段冲突仍在调用预检时报错。逐项补以下 RED/GREEN：

| 规则 | 输入及断言 |
|---|---|
| 参数归属 | 出现 Responses 的 `model,input,instructions`，Messages 的 `model,messages,system`，Interactions 的 `model,input,system_instruction` 即拒绝，包括空值和与原值相同的覆盖。 |
| 布尔标志 | 三个协议的 `stream` 如出现只能是字面量 `False`。Responses、Interactions 的 `store` 和 `background` 同理。拒绝 `0`、字符串、null 与 true。 |
| 会话与后台 | 按键是否存在拒绝 Responses 的 `conversation,previous_response_id,background_options`，以及 Interactions 的 `previous_interaction_id,agent`。 |
| Messages 输出预算 | `max_tokens` 须为显式正整数。缺失、null、零、负数、布尔、浮点和字符串均失败。其余合法原生参数及嵌套结构原样保留。 |
| 配置边界 | 检查协议/端点缺失、空或类型错误、未知别名、空模型、非映射选项、被引用凭证缺失。TOML 无法表示的 null 用程序构造配置。错误只包含安全路径、索引及字段名。 |
| 覆盖位置 | Search、公共 Fetch、judge、safety、content_clean、focus_summary 各放一个错误原生 invocation。包括被遮蔽的公共项。合法组合覆盖各位置，验证 Search 重复项、顺序、Fetch 身份/策略、凭证限额及代理选项沿用现有语义，未引用别名不强制解析凭证值。 |

- [x] **Step 4 — 验证 GREEN。** `uv run --extra mcp pytest -q tests/unit/test_config_llm.py tests/doctor/test_config.py tests/doctor/test_no_network.py`。用 Doctor 的现有临时配置测试合法混合配置与无效参数。检查本地诊断、敏感值不泄漏、LLM 请求数为零。
- [x] **Step 5 — 重构。** 用相同 helper 驱动后续原生适配器预检。`config.py` 无需依赖 HTTP 或具体适配器。重跑定向及全量测试。

### Task 2: 提取公共执行流程，保留 Chat 的逐字节行为

**Files:** 新增 `src/agent_search_gateway/providers/llm/common.py`。修改 `src/agent_search_gateway/providers/llm/openai_chat.py:23-356`、`src/agent_search_gateway/providers/contracts.py:122-129`、`src/agent_search_gateway/runtime.py:573-584`。在 `tests/runtime/test_runtime_assembly.py` 覆盖结构化准备，以 `tests/providers/llm/test_openai_chat.py` 为回归基线。只读参考 `src/agent_search_gateway/input_limits.py:109-205`、`src/agent_search_gateway/providers/diagnostics.py:113-172`。

- [x] **Step 1 — 建立基线。** `uv run --extra mcp pytest -q tests/providers/llm/test_openai_chat.py tests/observability/test_provider_event_logging.py`。记录当前 Chat 请求、保留字段冲突、错误文案、重试、并发 attempt 及预览断言全部通过。把已有 wire 及错误回归作为提取公共流程的保护。
- [x] **Step 2 — 验证准备接口的缺口。** 先在 `tests/runtime/test_runtime_assembly.py` 的测试辅助函数中将物理客户端参数标注为 `PreparedLLMClient`，直接调用 `prepare_request` 并断言 `PreparedInput.content` 等于独立计算的 Chat 请求字节。用现有真实物理适配器调用这段代码。运行 `uv run --extra mcp mypy tests/runtime/test_runtime_assembly.py`，预期 `PreparedLLMClient` 尚未声明该属性。给 `PreparedLLMClient` 添加与已有 `ReservableLLMClient.prepare_request` 相同的签名，继续使用当前 type-checking import 方式避免与 input_limits 循环导入。同时把 `_build_llm_clients` 内的 Chat 专用 cast 改为 `first.prepare_request`。Tasks 3–5 再逐个启用原生工厂。
- [x] **Step 3 — 提取公共实现。** 从 Chat 移动而非重写现有流程。构造参数保留 `name, api_url, secret, executor, retry_policy, request_body_bytes, sleep, logger` 的关键字形式和默认值。Chat 默认 logger 名仍可按既有模块配置。用小型 hook 表达 endpoint suffix、发送时的 headers、候选消息到 body、native payload 到 text、响应诊断。提取 hook 要能看到当前 `LLMInvocation`（Messages 的 `stop_reason=stop_sequence` 要读取本次 `extra_body.stop_sequences`），不要把“本次调用”“重试次数”存到共享客户端字段。

```text
prepare_request(invocation, original_messages) -> PreparedInput
  检查 alias、选项和 native 角色形状（在 fit 之前）
  encode(candidate) = httpx.Request("POST", endpoint, json=native_body(invocation, candidate)).content
  fit_messages_to_budget(original_messages, max_bytes=limit, encode=encode,
                         preview_projector=executor.input_preview_projector())
  InputBudgetUnfit -> input_rejected 安全尺寸日志，ExecutionFailure(LLM_STAGE_FAILED, reason="input_budget_unfit")

complete_text / complete_json -> prepare_request -> 对应 complete_*_prepared
每次协议尝试 -> executor.request_json(..., prepared_body=prepared, protocol_attempt=attempt,
                                       headers=当前凭证的 headers, response_diagnostics=适配器回调)
             -> 从原生 envelope 提取 text -> JSON 调用在同一次尝试内执行 json.loads 并要求 dict
retry_async 仅重试 ProtocolFailure。成功后按现有方式计 output_chars。aclose 委托给 executor
```

- [x] **Step 4 — 验证 GREEN。** 运行 `uv run --extra mcp pytest -q tests/providers/llm/test_openai_chat.py tests/runtime/test_pooled_providers.py tests/observability` 和 `uv run --extra mcp mypy src tests scripts`。已有 Chat `choices[0].message.content`、错误类型和文案、日志模块及诊断、`httpx` 序列化、输入字节、重试计数、关闭行为全部保持绿色。
- [x] **Step 5 — 重构。** 清理迁走的重复执行方法。四种客户端各自只依赖公共执行层。保留原始 Chat 类名与导入路径、`model/messages` 预检冲突和既有诊断函数被测试引用的入口。重跑定向及全量测试。

## 三个原生适配器共同的测试约定（Tasks 3–5）

逐个建立真实 `HttpJsonExecutor` 加 `httpx.MockTransport` 的物理客户端。独立手写预期 JSON 与原生响应 fixture，不用生产 mapper 或 extractor 计算期望值。每种协议均覆盖下表。重复的 transport/clock 设置优先用现有测试辅助代码。协议专用的响应 fixture 留在各自的测试文件。

| 场景 | 通过条件 |
|---|---|
| 正常输入 | 分别传仅 user、system + user、一个现有阶段 prompt。使用中文、引号、换行以及嵌套 extra_body，测试 base URL 末尾有/无斜杠。断言 POST、完整 path、JSON Content-Type、协议头、整份 body 相等。只有指定的鉴权头携带合成令牌。URL/query/body 和其他厂商鉴权头均无令牌。检验调用方原对象未修改。 |
| 直接预检 | 别名不匹配、不支持的角色顺序/非文本、Task 1 中该协议每条原生规则，均在调用 fit 及传输前得到固定安全的 `ExecutionFailure(LLM_STAGE_FAILED)`。例如额外的 assistant、多个 user 应失败。先预检形状很重要：现有 `_encoded` 会把 encoder 抛出的异常归为 `InputBudgetUnfit`。 |
| 字节预算 | 使用独立序列化结果测恰好够、富余一字节、必须裁剪、不可裁剪的模型/选项/保护内容过大，以及不可编码输入。检查 `PreparedInput.content/original_bytes/input_truncated/preview_body`。可裁剪时完整请求未超限，保护前后缀、focus、marker、选项与系统指令齐全。不可容纳时为 `input_budget_unfit`，零 HTTP，诊断仅含可安全获得的大小。 |
| 文本/JSON | 每种协议在 prepared 与普通接口下返回等价文本/对象。文本按 wire 顺序拼接，保留空白，用 strip 仅判断最终是否为空。普通生成文本中包含 JSON、Markdown 或 error 等字样也可成功。对 JSON 调用分别覆盖对象、坏 JSON、围栏、数组、标量、null、空白。仅合法对象成功。 |
| 消费的字段 | HTTP 200 非 JSON、顶层非对象、顶层非 null error、必需容器/选中内容结构损坏、text 非字符串、缺少状态或最终文本空白都走 `ProtocolFailure(PROTOCOL_ERROR)`。允许有类型但未使用的元数据。不强求 usage、ID，不将推理、引用或工具数据并入正文。 |
| 诊断 | 通过 `best_effort_diagnostics` 与当前允许字段生成 `provider_response/invalid_envelope/invalid_json/empty_output` 等分类。上游原生状态使用 `upstream_status`，HTTP 状态保持数值。可选诊断字段畸形不改变主结果。未知编程异常与实际取消保留原有传播路径。 |

### Task 3: OpenAI Responses 请求与最终消息

**Files:** 新增 `src/agent_search_gateway/providers/llm/openai_responses.py`、`tests/providers/llm/test_openai_responses.py`。在 `src/agent_search_gateway/runtime.py` 的 `_llm_adapter` 注册此组合。任务 4、5 各追加一项。

- [x] **Step 1 — RED。** 写 `test_responses_sends_stateless_input_and_returns_final_text`，通过已有 Runtime 装配入口与记录请求的 transport 运行一条 `openai/responses` invocation。给定 system `s`、user `u`、model `m` 及一个原生选项。预期 `POST /v1/responses`，Bearer 鉴权，body 等于 `{"model":"m","instructions":"s","input":"u","store":false,...}`。返回的 `output` 先放 reasoning 和 commentary，再放含两个 `output_text` 的最终 assistant 消息，断言拼接的原文。
- [x] **Step 2 — 验证 RED。** `uv run --extra mcp pytest -q tests/providers/llm/test_openai_responses.py -k sends_stateless_input`。确认旧 Runtime 对此合法组合装配失败，或观察到原 Chat 路径。测试应能收集并走到实际装配。
- [x] **Step 3 — GREEN。** 在 `_build_llm_clients` 将 `provider.name` 改为向工厂选择逻辑提供完整 `LLMProviderConfig`。每个别名按 `(protocol, api_endpoint)` 显式选一次具体类，保留 `_llm_adapter` 已有凭证检查与关键字构造，手工构造的未知组合抛 `ConfigFailure(CONFIG_ERROR)`。首步接入 Chat 和 `OpenAIResponsesClient`。共用单轮输入分解（一个 user，或一个 system 紧接一个 user），user-only 时省略 `instructions`。每次编码显式发 `store=false`，保留原生选项。提取时先确认顶层 error 缺失或为 null、status 为 completed、output 为数组，再扫描所有项以识别未决的 `function_call/custom_tool_call/computer_call/mcp_approval_request`。message 需满足所选 assistant/completed 约束。有 `phase=final_answer` 时仅取该组，否则取 phase 缺失/null 的兼容消息。忽略 commentary、推理及已完成的服务端搜索，拒绝选中输出的 refusal。按顺序拼接 `output_text.text`。分别写失败后转成功及耗尽用例，覆盖 incomplete/failed/in_progress/cancelled、错误角色/状态、commentary-only、有文本仍需客户端接手、仅顶层 SDK `output_text`。
- [x] **Step 4 — 验证 GREEN。** `uv run --extra mcp pytest -q tests/providers/llm/test_openai_responses.py tests/providers/llm/test_openai_chat.py`。上述用例和共用测试约定逐项通过。缺省工具/输出格式未出现在 wire body。
- [x] **Step 5 — 重构。** 只把单轮文本映射、固定安全错误或真正重复的执行机制放进 common。phase 选择留在 Responses。重跑定向及全量测试。

### Task 4: Anthropic Messages 请求与停止原因

**Files:** 新增 `src/agent_search_gateway/providers/llm/anthropic_messages.py`、`tests/providers/llm/test_anthropic_messages.py`。在 `src/agent_search_gateway/runtime.py` 的 `_llm_adapter` 增加 Messages 工厂项。

- [x] **Step 1 — RED。** 写 `test_messages_sends_version_and_returns_end_turn_text`，通过真实工厂提交 system + user 与显式 `max_tokens=64`。断言 `POST /v1/messages`、`x-api-key`、`anthropic-version: 2023-06-01`，完整 body 是 model、可选字符串 system、`messages=[{"role":"user","content":"u"}]` 与本 invocation 的原生参数。返回 assistant message，其中 text 块被 thinking、server-tool 元数据分隔。结果须是按原序相连的文本。
- [x] **Step 2 — 验证 RED。** `uv run --extra mcp pytest -q tests/providers/llm/test_anthropic_messages.py -k sends_version`。现有工厂尚不能完成 Messages 交换。
- [x] **Step 3 — GREEN。** 实现 `AnthropicMessagesClient` 并注册。调用 Task 1 的规则，在直接调用上同样拒绝不合格的 `max_tokens`。检查 assistant message 形状和 content 列表。通常接受 `stop_reason=end_turn`。仅本次调用显式配置自定义 stop sequence 且输出可用时接受 `stop_sequence`。用两个调用相同 alias/model、不同 `stop_sequences` 测试，无参数的调用不能借用另一次的设置。只拼接 text 块，跳过 thinking/redacted_thinking、已完成的服务端工具调用/结果。对缺失/未知 stop_reason、max_tokens、model_context_window_exceeded、refusal、tool_use、pause_turn 以及需要客户端继续的调用逐个测试，即使已有部分文本也失败。同步覆盖 user-only 省略 system、无默认 token 值与 type/error 原生错误 envelope。
- [x] **Step 4 — 验证 GREEN。** `uv run --extra mcp pytest -q tests/providers/llm/test_anthropic_messages.py tests/providers/llm/test_openai_chat.py`。核对 text、prepared JSON、请求字段、字节预算、原生失败后重试成功及重试耗尽。
- [x] **Step 5 — 重构。** 停止原因与本次调用参数的关联保留在本适配器。复跑定向及全量测试。

### Task 5: Gemini Interactions 请求与最终输出片段

**Files:** 新增 `src/agent_search_gateway/providers/llm/gemini_interactions.py`、`tests/providers/llm/test_gemini_interactions.py`。在 `src/agent_search_gateway/runtime.py` 的 `_llm_adapter` 增加 Interactions 工厂项。

- [x] **Step 1 — RED。** 写 `test_interactions_returns_last_contiguous_model_output`。通过真实工厂发送 model、可选 `system_instruction`、字符串 input、`store=false` 与本次选项。断言 `POST /v1beta/interactions`、`x-goog-api-key` 和 `Api-Revision: 2026-05-20`。给一个 `status=completed` 的 steps envelope：早期 model_output、服务端搜索及结果、连续两个最终 model_output。期望只得到最后两个输出中的 typed text，精确比较空白与顺序。
- [x] **Step 2 — 验证 RED。** `uv run --extra mcp pytest -q tests/providers/llm/test_gemini_interactions.py -k last_contiguous_model_output`。旧工厂或旧提取逻辑无法满足上述请求与输出断言。
- [x] **Step 3 — GREEN。** 实现 `GeminiInteractionsClient` 并注册。使用设计固定版本的官方 REST steps fixture。检查顶层 error 缺失或为 null、status 为 completed、steps 为数组。发现未决客户端 function/action 即失败。定位最后一个 model_output，向前取得相邻 model_output，按 wire 顺序处理。仅处理该段 text，选中 step 可无 status，若存在则要求 `done`。最终空段不能回找早期答案。逐项测试 thought/user_input/服务端工具过滤、step 状态错误、非 text 终段、requires_action/in_progress/failed/cancelled/incomplete、错误字段形状、legacy outputs/candidates。
- [x] **Step 4 — 验证 GREEN。** `uv run --extra mcp pytest -q tests/providers/llm/test_gemini_interactions.py tests/providers/llm/test_openai_chat.py`。检查 model 在 body、鉴权不进 URL、显式 stateless、无前序 interaction ID，并完成共用测试表和原生重试/耗尽用例。
- [x] **Step 5 — 重构。** steps 版本和最终分段策略仅保留在该适配器。复跑定向及全量测试。

### Task 6: 验证 Runtime 装配、共享凭证和资源所有权

**Files:** 核对并按用例完善 `src/agent_search_gateway/runtime.py:266-281`、`src/agent_search_gateway/runtime.py:573-584`。扩展 `tests/runtime/test_runtime_assembly.py`。复用 `tests/runtime/test_runtime_resources.py`、`tests/runtime/test_provider_proxy.py` 和 `tests/runtime/test_pooled_providers.py`。

- [x] **Step 1 — RED。** 借用 `test_runtime_wires_one_shared_llm_client_into_fetch_pools_and_search`（793 行）的注入方式，写 `test_runtime_dispatches_mixed_llm_pairs_per_credential`。四个别名用相同模型名，其中一个原生别名另有第二个模型、两个 base URL 和两把合成密钥，同时服务 Search 和 Fetch。捕获每个由 factory 建出的物理客户端、发送的 path/host/header/body 和关闭次数。用 `runtime.llm_clients[alias]` 调用普通 text/JSON。用该 facade 的 `try_reserve/prepare_request/complete_*_reserved` 路径覆盖调用到物理客户端的 prepared 变体。`tests/support/llm_stages.py` 的 `_PreparedTestClient` 会返回占位字节，因此此处直接使用真实客户端。保留 `test_provider_proxy.py` 中现有 Chat 专用 fixture 的断言。
- [x] **Step 2 — 验证观测点。** `uv run --extra mcp pytest -q tests/runtime/test_runtime_assembly.py -k 'dispatches_mixed_llm_pairs or wires_one_shared_llm_client'`。该场景可在 Task 3 接线前先跑 RED，原工厂会把每个 pair 发往 Chat。Tasks 3–5 之后已有能力直接记为集成回归。用 `dataclasses.replace` 改一个已解析别名为非法组合，在一个合法别名分配 HTTP 资源之后再触发错误，这是独立的失败/清理用例。
- [x] **Step 3 — GREEN。** 每个已解析别名选择一次 factory，逐 credential 接受 `api_url, api_key, executor, config.retry, config.input_limits.llm_request_body_bytes`。继续由 `_HTTPAssembly.build_pool("llm", provider, create)` 和 `PooledLLMClient(pool, first.prepare_request)` 管理生命周期及选择。断言每个物理凭证一个 HTTP client，一个 alias 一个 pool，多个调用共享实际容量/速率。关闭全部物理资源恰好一次。手工非法 pair 经 `ConfigFailure(CONFIG_ERROR)` 及已有 `Runtime.build` 异常清理路径退出，不能返回部分 Runtime。
- [x] **Step 4 — 验证 GREEN。** `uv run --extra mcp pytest -q tests/runtime/test_runtime_assembly.py tests/runtime/test_runtime_resources.py tests/runtime/test_provider_proxy.py tests/runtime/test_pooled_providers.py`。原有代理/TLS、超时、CredentialPool 轮转与资源关闭断言，以及真实路由与共享测试均通过。
- [x] **Step 5 — 重构。** 检查 startup 中四个支持组合与 Task 1 完全一致。删除针对 Chat 的 cast，维持运行期显式拒绝未知组合。复跑定向、mypy 及全量测试。

### Task 7: 验证真实发送层次、取消和敏感数据

**Files:** 扩展 `tests/providers/llm/test_openai_responses.py`、`tests/providers/llm/test_anthropic_messages.py`、`tests/providers/llm/test_gemini_interactions.py`。按已有入口扩展 `tests/runtime/test_pooled_providers.py`。生产修正在对应的适配器或 `src/agent_search_gateway/providers/llm/common.py`。复用 `tests/support/controlled.py`、`tests/support/logging.py`。

- [x] **Step 1 — 写行为断言。** 参照 Chat 的 `test_http_and_protocol_retries_reuse_the_same_prepared_llm_body`。每个原生协议各跑先坏后好与预算耗尽，并用一条组合序列检查嵌套预算。记录每次实际发送内容、凭证和 `(protocol_attempt,http_attempt)`。用注入 sleep/ManualClock 或 Event，避免真实长等待。
- [x] **Step 2 — 定向运行。** `uv run --extra mcp pytest -q tests/providers/llm tests/runtime/test_pooled_providers.py -k 'retry or retries or cancel or preflight or permit or diagnostic or secret or preview'`。当原生状态被错误接受、重试次数不符、取消被吞或敏感值出现时保存精确失败断言。已由公共实现满足的断言直接作为回归保护。
- [x] **Step 3 — 逐条收敛到既有边界。**

| 输入 / 触发点 | 要观察的事实 |
|---|---|
| HTTP 429（含 Retry-After）或 503，再成功。单独一次 401 | 前者由 executor 等待并重发相同凭证/字节，后者返回现有终端 HTTP 失败。HTTP 失败不会触发额外的协议重试。 |
| 429 → HTTP 200 但 envelope/JSON 无效 → 成功 | 两层预算允许时，实际发送为 `(1,1),(1,2),(2,1)`。字节稳定、每次发送使用既有 rate permit。协议预算耗尽后才允许 CredentialPool 换凭证。 |
| 预检、限速与取消 | 用实 gate 重现速率等待超时，未获 permit 前零发送。Fetch 已预留容量后的本地错误释放 lease，不消耗速率、不换候选。分别在 HTTP 与协议退避中取消，`CancelledError` 传播、无后续发送、容量可再次预留。已发送请求保留原速率计费。上游 envelope 的 cancelled 走协议失败路径。用未预料的异常验证不会误重试。 |
| 日志与公开错误 | 用 `structured_test_logger`、已注册的合成 SecretValue 及开启的 bounded preview，让 upstream 错误消息、结构化及畸形响应反射凭证（含 `x-api-key`、`x-goog-api-key`）。检查全部渲染日志、异常及公开错误均无 sentinel。检查 `llm_protocol_attempt_started`、`provider_retrying(retry_scope=protocol)`、`llm_protocol_completed` 和现有 HTTP 事件、attempt、alias/model/credential 归因及安全字段。预览依旧受长度与脱敏控制。额外覆盖带敏感 option 值的预检、可选诊断元数据解析失败、取消传播。 |

- [x] **Step 4 — 验证 GREEN。** `uv run --extra mcp pytest -q tests/providers/llm tests/observability tests/runtime/test_pooled_providers.py tests/runtime/test_rate_gate.py tests/scheduler/test_llm_cancellation.py`。若新头或 wire 形状确实暴露脱敏缺口，以复现该泄漏的测试驱动对现有 sanitizer 的最小修正，并在实施记录中列出额外生产文件、触发用例和修改原因。
- [x] **Step 5 — 重构。** 删除重复的协议重试或日志逻辑，维持 retry_async → HTTP executor 原有职责。复跑定向及全量测试。

### Task 8: 验收跨协议 Fetch、阶段决策和断点

**Files:** 扩展 `tests/acceptance/test_llm_provider_failover.py`。复用 `tests/acceptance/test_search_cost_arxiv_proxy_cli.py:52-145` 的 `_gateway`，以及 `tests/runtime/test_pooled_providers.py` 中原始消息重新裁剪用例。后两处的通用辅助代码优先原样使用。

- [x] **Step 1 — 写端到端用例。** 在 `test_mixed_protocol_fetch_runs_four_stages` 中用 `_keyword` 准入 URL，Web provider 返回需要清理的 raw HTML，然后调用 `url-fetch URL topic`。例如 Judge=Responses、Content Clean=Messages、Safety=Interactions、Focus Summary=Chat。用 `_filtering_cli` 与真实 daemon/socket 读取结果。逐次断言原生 path/凭证/model/body，最终返回焦点摘要，URLStore 为 READY 且保留 raw 与 clean。再调一次 **不带 focus** 的 `url-fetch URL`，返回缓存 clean，此次 HTTP 增量为零。为三种新协议分别供应独立的原生 envelope。现有 `_completion` 只生成 Chat 格式。注意 `_gateway` 采用浅层 overrides，替换 llm_providers 时同步设置引用它的 fetch_llm。
- [x] **Step 2 — 定向运行。** `uv run --extra mcp pytest -q tests/acceptance/test_llm_provider_failover.py -k 'mixed_protocol_fetch or nested_llm_provider_failover or invalid_decision or exhaustion_preserves'`。这批验收可随 Task 3 先写一个 RED。如果在接完全部适配器后已绿，核对命中的是四条实际 wire 路径。
- [x] **Step 3 — 逐条补充失败路径，保持真实调度器和 URLStore。**

| 验收用例 | 预期顺序与状态 |
|---|---|
| 两凭证的首选 Judge → 另一协议的公共候选 | 固定原生别名的 `credential_strategy=fill_first`、候选的 `provider_strategy=fill_first` 和 max_attempts=2。可脚本化为首凭证 503 → 200 坏 envelope → 200 坏 envelope，次凭证 401，公共候选 200 有效 decision。检查 Judge 在首凭证上发送三次、次凭证一次、公共候选一次。前四次使用同一 prepared body，次凭证改变鉴权/host，最后一次按新协议重编码。单个全局字节上限下用长原文和不同大小的合法 extra_body 造成不同可保留长度，以标记证明回退能恢复第一次被截掉的内容。Web Fetch 一次，后续阶段各按业务需要执行。 |
| 各协议可进可退 | 用三行环形配对（Responses → Messages、Messages → Interactions、Interactions → Responses）验证每种协议均可作失败首选和成功后备。复用真实 pool/scheduler，可以在 `tests/runtime/test_pooled_providers.py` 中完成。仅主路径需要全程 CLI。 |
| 决策校验边界 | 非法 JSON 由协议层重试。合法对象缺失/错型 `ok` 或 `reason` 非字符串，由 stage validator 触发下一 invocation，跳过本凭证协议重试及第二个凭证。合法 `ok=false` 在 Judge/Safety 都结束 LLM 选择，分别沿原 Web 候选/UNAVAILABLE 业务路径。原生 refusal、截断与依赖失败均不能伪造 `ok=false`。 |
| 断点/取消 | 至少一个混合协议的全候选耗尽或取消案例检查最后一次已提交 URL 快照及无多余发送。复用 Issue #7 全矩阵：fresh Judge 依赖失败停在 NEED_FETCH（本次不再抓下一个 Web provider），cached Judge 保留 NEED_JUDGE，Clean 保留 NEED_CLEAN，Safety 保留 NEED_SAFETY，Focus 保留 READY/clean。检查预留资源释放及下次独立调用的恢复位置。 |

- [x] **Step 4 — 验证 GREEN。** `uv run --extra mcp pytest -q tests/acceptance/test_llm_provider_failover.py tests/runtime/test_pooled_providers.py tests/scheduler tests/orchestrators/test_url_fetch_flow.py`。每个协议、阶段、凭证与状态断言均可从真实发送或状态快照验收。
- [x] **Step 5 — 重构。** 用最小的测试 fixture 复用注册别名与生成 literal 响应的工作。注意既有 `_invocation(..., **extra_body: str)` 若承载原生参数，需要在测试辅助代码允许整数、布尔、嵌套配置。复跑定向及全量测试。

### Task 9: 验收两种 Search、结果解析及与 Fetch 的共享容量

**Files:** 扩展 `tests/acceptance/test_llm_provider_failover.py`。复用 `tests/support/agent_search.py`、`tests/orchestrators/test_scoped_llm_search.py`、`tests/orchestrators/test_llm_provider_model_filtering.py` 和 `tests/academic/test_oa_enrichment.py` 的既有契约。

- [x] **Step 1 — 写 Search 用例。** 在 `test_mixed_protocol_search_respects_scope_and_filters` 参数化三种原生协议 × `web/paper` 两个 scope，每次与 Chat 别名并存。CLI 的实际入口是 `llm-search PROMPT --scope web` 或 `llm-search PROMPT --scope paper`。用 `web_markdown`、`paper_markdown` 生成符合解析器的文本，分别封装成真实 REST 响应。多篇论文提供不同 URL/DOI。读取真实 JSONL 结果并核对 Web 行或带 enrichment 的 paper 行、归因和既有排序。模拟 OA 上游以验证现有 enrichment 路径。
- [x] **Step 2 — 定向运行。** `uv run --extra mcp pytest -q tests/acceptance/test_llm_provider_failover.py -k 'mixed_protocol_search or parallel_search_preserves or search_holding_shared_quota'`。如前置 RED，在原工厂下会观测到错误端点或原生 envelope 被 Chat 拒绝。接线后应能从实际请求和结果文件证明是选定的协议被调用。
- [x] **Step 3 — 补独立行为。** 在上述用例上分别验证以下行为。

  1. Search 的重复 invocation、provider/model 过滤和并行完成顺序。用事件控制先完成后配置的调用，然后检查配置顺序/来源规则。被过滤的别名零发送。服务端搜索工具只在这次 invocation 显式配置时出现在请求中，Fetch 的 `extra_body` 不会继承。
  2. 混合成功/失败保留现有成功结果。全部失败维持现有 public 错误与结果文件约定。让原生 envelope 返回非空但无效的受限 Markdown，断言在 Search parser 处失败，单条 invocation 仅发送一次、无协议重试。再单独测试单个 Search 本地预检失败时其余调用照常完成。核对 CLI/MCP 结果、错误字段里没有原生 envelope、凭证或交互 ID。
  3. 改造现有 `test_search_holding_shared_quota_sends_judge_to_public_until_release` 的配置另跑一个原生 alias。Search 占住这个别名唯一可用的 credential，通过 `asyncio.Event` 确认已占用，Fetch Judge 立即使用另一协议的公共候选。释放后对另一个已准入 URL 调用 Fetch，重新命中首选。用调用顺序证明 Search 不推进 Fetch cursor。用独立未限额 alias 保留既有无全局并发上限的回归。
- [x] **Step 4 — 验证 GREEN。** `uv run --extra mcp pytest -q tests/acceptance/test_llm_provider_failover.py tests/orchestrators/test_scoped_llm_search.py tests/orchestrators/test_llm_provider_model_filtering.py tests/academic/test_oa_enrichment.py tests/mcp tests/cli`。协议、受限 Markdown、paper enrichment、部分成功、全失败以及并发共享均按现有契约工作。
- [x] **Step 5 — 重构。** 复用已有 Search/Fetch fixture 的可控事件和 JSONL 断言。保持 Web/Paper parser 及 Fetch 选择策略独立。重跑定向及全量测试。

### Task 10: 编写可验证的原生配置示例，完成项目验收

**Files:** 修改 `config.example.toml`、`README.md`、`docs/public-interface.md`、`CHANGELOG.md`。扩展 `tests/docs/test_documented_config.py`。核对 `CONTRIBUTING.md:24-42`、`.github/workflows/ci.yml`。

- [x] **Step 1 — RED。** 新增 `test_documented_native_llm_examples_resolve`，读取真正的注释片段，在测试中启用别名及其 invocation，用 `tomllib`、`_stub_environment` 和 `resolve_config` 验证。检查现有完整配置仍仅激活既有 Chat 示例。不要在测试里重新手写一份独立 TOML 替代文档片段。
- [x] **Step 2 — 验证 RED。** `uv run --extra mcp pytest -q tests/docs/test_documented_config.py -k 'documented_native_llm_examples_resolve or example_config_resolves_each_credential'`。新增用例应明确指出缺少对应示例，原有示例保持通过。
- [x] **Step 3 — GREEN。** 在 README 与 public-interface 说明四个精确组合、`api_url` 是不带 endpoint suffix 的 base URL、鉴权环境变量及按 invocation 配置原生选项。示例 base URL 分别为 `https://api.openai.com`、`https://api.anthropic.com`、`https://generativelanguage.googleapis.com`。给出显式 Anthropic `max_tokens`、可选的原生服务端搜索工具、两种强制 `store=false` 的协议与同步单轮限制。注释示例说明如何把别名放进 Search 或 Fetch。默认配置不新增必配环境变量。CHANGELOG 写入 `Unreleased`。保留 v4.0.0 迁移示例和旧设计文档。
- [x] **Step 4 — 验证 GREEN。** 先运行上面的文档测试，再从此工作树执行以下最终验收。未安装锁定环境时先执行 `uv sync --locked --all-groups --extra mcp`。

```bash
export WEB_SEARCH_RUN_INTEGRATION=0
uv run --extra mcp pytest -q tests/providers/llm tests/unit/test_config_llm.py tests/runtime/test_runtime_assembly.py tests/acceptance/test_llm_provider_failover.py tests/docs/test_documented_config.py tests/doctor
uv run --extra mcp ruff format --check src tests scripts
uv run --extra mcp ruff check .
uv run --extra mcp mypy src tests scripts
uv run --extra mcp pytest -v
uv run --group docs --extra mcp python scripts/build_docs.py
test -f site/index.html
test -f site/api/agent_search_gateway.html
git diff --check
```

- [x] **Step 5 — 最终复核。** 预期所有命令返回 0，定向用例和整套默认测试通过，格式/静态检查通过，站点产物存在。记录本机实际执行的命令、Python 版本、退出状态和跳过的 opt-in live 测试。CI 测试矩阵为 Ubuntu Python 3.11–3.14、macOS Python 3.12，分别报告已验证的环境。检查实现 diff 对应上表八个生产文件和实际需要的测试/文档。任何额外生产文件须对应具体正确性或脱敏回归。保持现有 API、依赖与 lockfile，不提交生成的站点产物。

## 实施验收

在 Ubuntu 24.04.4 LTS（WSL2，x86_64）上完成以上十项任务。Python 3.12.3 执行了 Step 4 的全部命令，每条命令的退出码均为 0。定向套件通过 1,002 项，Ruff 格式检查覆盖 298 个文件，mypy 检查 294 个文件。文档首页与 API 页面已生成。

| 本地 Python | 全量 pytest 结果 |
|---|---|
| 3.11.15 | 7,470 通过，28 跳过 |
| 3.12.3 | 7,470 通过，28 跳过 |
| 3.13.14 | 7,470 通过，28 跳过 |
| 3.14.6 | 7,470 通过，28 跳过 |

全部测试设置 `WEB_SEARCH_RUN_INTEGRATION=0`。另三个版本通过 `uv run --locked --offline --isolated --python <版本> --extra mcp pytest -q -rs` 执行，每次使用独立的 pytest 缓存。28 个跳过项均为需要显式启用的在线供应商测试。macOS 3.12 留待 CI 验证。

生产改动包括计划列出的八个文件，以及 `src/agent_search_gateway/body_preview.py`。Gemini 回归用例 `test_reflected_secret_absent_from_diagnostics_and_bounded_preview` 复现了上游 JSON 通过 `x-goog-api-key` 字段回显未注册的敏感值时，调试预览会显示该值。修复只在现有脱敏表中增加了规范化键名 `xgoogapikey`。

## 设计覆盖索引

| 设计要求 | 验收位置 |
|---|---|
| D2/D3/D9：别名配对、六处原生选项、旧配置、Doctor、本地示例 | Tasks 1、10 |
| D1/D4：公共执行、保留 Chat、结构化准备、同别名重用与原始消息重拟合 | Tasks 2–3、6–8 |
| D5/D6：同步无状态单轮、三种 REST 映射、终态选择、严格 JSON | Tasks 3–5 和共用测试表 |
| D7：HTTP/协议重试、凭证/候选切换、共享限额、资源清理与取消 | Tasks 6–9 |
| D8：错误分类、现有日志、安全预览与凭证保护 | Tasks 1、2、7、9 |
| Fetch 四阶段与恢复、两种 Search 与公开契约、完整项目检查 | Tasks 8–10 |
