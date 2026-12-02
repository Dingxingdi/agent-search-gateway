# Runtime Fetch LLM Provider Pools Implementation Plan

**Goal:** 为 url-fetch 的 Judge、Safety、Content Clean、Focus Summary 实现复用现有凭证与限额的两级 LLM invocation pool，并完成显式配置迁移，同时保持 Search、Web Fetch 和 URL 状态语义。

**Architecture:** [docs/designs/architectures/20261130-llm-provider-failover.md](../architectures/20261130-llm-provider-failover.md)

**Error handling:** [docs/designs/error-handlings/20261130-llm-provider-failover.md](../error-handlings/20261130-llm-provider-failover.md)

**Testing:** [docs/designs/testings/20261130-llm-provider-failover.md](../testings/20261130-llm-provider-failover.md)

---

## 0. 执行上下文与已确认边界

- Issue：[Feature: Runtime LLM provider failover #7](https://github.com/Dingxingdi/agent-search-gateway/issues/7)，包括 [Judge 依赖失败与重复抓取的评论](https://github.com/Dingxingdi/agent-search-gateway/issues/7#issuecomment-5463229247)。
- 工作树：`/home/agent/agent-search-gateway/.worktrees/design-llm-provider-failover-20261130`。
- 分支：`design-llm-provider-failover-20261130`；设计提交：`ea6aa1e3c0ae5c231e6869c953e5183c14b03d30`；代码基线：v3.3.0（`5c3e29028c12324f81d953429b2ae641fd5a2e23`）。
- 本文件是实施计划，未声明功能已经实现或测试已经通过。所有后续命令均从此工作树运行，不创建另一个工作树、不切换共享主分支、不操作正在运行的用户 daemon。
- 遵循 writing-plans 及其要求的 test-driven-development。每个新增行为分别完成 RED → GREEN → REFACTOR；一个矩阵中的每一行也是一次独立循环。回归断言若已通过，记录为已有行为保护，不修改产品来人为制造 RED。收集错误、导入拼写错误和错误 fixture 不算行为验收。
- 使用 pytest、pytest-asyncio、现有 fakes、ManualClock、asyncio.Event 和 httpx.MockTransport。新增 mock/helper 前阅读 test-driven-development 的 `references/testing-anti-patterns.md`。不新增第三方依赖，不把测试桩自洽当作真实配额或重试的证明。
- 下列 pytest 命令显式关闭 live integration。用户已配置的真实密钥不用于默认验收；合成配置、隔离 socket、临时结果目录与 mock upstream 足以验证本次契约。真实 smoke 如另行执行，单独记录范围、成本与结果。
- Tasks 1–6 构建内部能力，保持旧入口正常；Tasks 7–8 是一次协调的配置和构造契约切换，相关 fixture 必须同步迁移。Task 7 的定向 GREEN 不代表整个应用已完成切换；Task 8 完成后检查全套。不增加临时的新旧双格式兼容。后续任务采用定向回归，最终统一执行现有 CI 门禁。
- 文件只在本工作树原地交付。编辑已有文件前重新读取 SHA-256 并使用并发保护；只提交本任务实际修改，保留其他 agent 的变更与现有交接文件。

### 必须保持的业务规则

1. 四阶段分别先扫描当前可用的阶段候选，再扫描未被遮蔽的公共候选；阶段候选暂不可用时可直接选择公共候选。只有所有剩余候选都不可用时才等待。
2. `round_robin` / `fill_first` 是同级候选选择策略。单次阶段只执行一个当前 invocation；独立请求可以并发。不存在 hedged HTTP、结果投票、第二轮外层 retry 或跨请求故障记忆。
3. 身份为大小写敏感的 `(provider, model)`，不包含 extra_body。同池重复是配置错误；阶段身份永久遮蔽公共同身份，即使阶段项受限、失败或超时。其他阶段仍可使用该公共项。
4. 一次候选尝试完整执行原 CredentialPool 策略：当前 credential 的 HTTP/protocol retry → 其他 credential → 当前 invocation 终端失败 → 其他 invocation。外层不重定义 HTTP 状态码或重试策略。
5. 本地 preflight 在候选执行异常捕获边界之外；阶段 validator 在 CredentialPool 成功并释放 lease 之后。合法 Judge/Safety `ok=false` 立即结束 LLM 选择，交给原业务编排处理。
6. 共享 alias 的不同模型、Search、各 Fetch 阶段使用同一物理客户端集合与 CredentialPool。未配置限额时不新增默认 cap、全局 cap 或整体 deadline。
7. Search 的并行、筛选、重复 invocation、部分成功、解析及 provenance 不变。它只改为显式 provider/model，不进入 Fetch scheduler，不改变公共 cursor。
8. 只进行 Fetch 当前阶段的模型切换，不重新抓取正文，不重新运行已完成阶段，不绕过 Safety，不改变状态机或缓存生命周期。Fresh Judge 全失败后下一次独立请求仍可能重新抓取，这是原有 NEED_FETCH 行为。
9. `global_default_llm` 和 Fetch 表内旧直接字段明确报迁移错误；不自动写回用户配置。正式包含此 breaking change 的发布走 v4.0.0 流程，本任务不提前修改版本号。
10. #75 熔断/冷却/跨请求故障记忆、#122 OA 多 resolver、供应商协议扩展、CLI/MCP 参数修改均不进入实施范围。

## 1. 文件结构和职责

以下行号只定位设计基线的入口，编辑时以当前文件内容为准。

| 文件 | 操作 | 职责与边界 |
|---|---|---|
| `src/agent_search_gateway/providers/contracts.py`（105–129） | Modify | 增加窄的 ReservableLLMClient；LLMClient 与 PreparedLLMClient 原接口保持可用。 |
| `src/agent_search_gateway/providers/pooled.py`（92–116） | Modify | 暴露 prepare/reserve/wait 与 reserved text/json；只转交现有 CredentialPool。 |
| `src/agent_search_gateway/config.py`（585–836） | Modify | 冻结的 pool 配置、独立 invocation 解析、迁移错误、策略/重复/覆盖/引用校验。 |
| `src/agent_search_gateway/scheduler/llm.py` | Create | Fetch 两级选择、共享 cursor、每调用 attempted/budget、执行/校验切换及实际归因日志。 |
| `src/agent_search_gateway/llm/stages.py`（30–128、153–305） | Modify | Fetch 生成原 prompt 并提供原 validator；Search/Agent 保留原路径；删除固定 judge_provider 假设。 |
| `src/agent_search_gateway/runtime.py`（369–377、565–575） | Modify | 一次构建 alias clients，组装一个 Fetch scheduler 并注入 LLMStages，保留资源关闭。 |
| `src/agent_search_gateway/scheduler/fetch.py`（216–258） | Modify | 仅将 Judge 日志依赖改为 `fetch_llm.judge`，保留异常及 Web 调度控制流。 |
| `config.example.toml`、`README.md`、`docs/public-interface.md`、`CHANGELOG.md` | Modify | 新 schema、两级池语义、完整迁移示例、主版本变更说明。 |
| `tests/scheduler/test_llm.py` | Create | 候选选择、身份、策略、执行/校验边界与代表错误。 |
| `tests/scheduler/test_llm_wait.py` | Create | 等待、真实预算、observer 竞争与原始索引。 |
| `tests/scheduler/test_llm_cancellation.py` | Create | reservation/observer/同步返回等取消边界。 |
| `tests/acceptance/test_llm_provider_failover.py` | Create | 真实 Runtime、daemon、CLI 和 MockTransport 的代表性组合验收。 |
| 既有 config、runtime、stage、orchestrator、Doctor、observability、docs 测试 | Modify | 对应任务列出精确路径；迁移构造/schema，保留非目标断言。 |
| `tests/support/fakes.py` | Modify only if reused | 补充必要的 reservable test client / 共用构造辅助；真实资源验收仍用生产 PooledLLMClient。 |
| `tests/support/controlled.py`、`tests/support/logging.py` | Reuse | ManualClock、ControlledProvider、结构化日志捕获，不另建时钟或日志框架。 |

生产实现不计划修改 `models.py`、`doctor.py`、`credential_pool.py`、`rate_limit.py`、`concurrency.py`、`retry.py`、`providers/http.py`、`providers/llm/openai_chat.py`、`llm/prompts.py`、业务 orchestrators、URLStore、CLI/MCP 或其他 vendor adapter。发现确实不可避免的额外修改时，应记录触发用例和理由，而不是静默扩大范围。

### 当前代码中可直接复用的能力

- `CredentialPool.try_reserve / wait_available / invoke`（`credential_pool.py:109/129/203`）已支持首个 reservation 与 SelectionBudget。
- `PooledWebProvider.fetch_reserved`（`providers/pooled.py:43–65`）示范 facade 如何转交 reservation；不把新 LLM scheduler 耦合到 Web scheduler。
- `SelectionBudget.waiting / charge_wait` 与 `initial_rate_budget / consume_initial_rate_budget`（`rate_limit.py:129–183`）负责既有预算和首发绑定，不能在新层复制。
- `scheduler/fetch.py:94–162` 是同时观察、取消并 join、精确 deadline 重检的参考，不直接调用 Web FetchScheduler 进行 LLM 调度。
- `doctor.py:249–289` 已用同一解析器并检查每个 resolved alias 的每个 credential；正确收集引用即可，无须新模型探测。
- `models.LLMInvocation` 已有 provider/model/extra_body；不新造第二种 invocation 对象。

## 2. 固定内部类型与调用边界

统一使用以下名称，避免后续任务对同一个字段使用不同名称。

| 名称 | 定义/用途 |
|---|---|
| `FetchLLMStage` | 在 config.py 定义的 Literal：judge、safety、content_clean、focus_summary。 |
| `ResolvedLLMInvocationPool` | config.py 中 frozen dataclass：`invocations: tuple[LLMInvocation, ...]`，`provider_strategy: Literal["round_robin", "fill_first"]`；缺省为空 tuple / round_robin。 |
| `ResolvedLLMConfig` | 保留 `providers`、`search_invocations`；新增 `public_pool`；`judge/safety/content_clean/focus_summary` 改为 ResolvedLLMInvocationPool。 |
| `ReservableLLMClient` | contracts.py 的 LLMClient 扩展协议；复用 PreparedInput、CredentialReservation[PreparedLLMClient]、SelectionBudget。 |
| `FetchLLMScheduler` | 接收同一 alias client map、public_pool、四阶段 pool map、request_timeout_seconds；日志/clock 依现有注入方式。 |
| `CandidateKey` | scheduler 内部的 `tuple[str, str]`，由 invocation.provider/model 原值形成。 |
| `run_stage` | 泛型 RawT → ResultT；参数含 stage、原 messages、typed execute、同步 validate、input_chars/focus_chars；返回原 StageDecision 或 str。 |
| `LLMStages(..., fetch_scheduler=...)` | Fetch 使用调度器；原 clients map 继续服务 Search。删除四个固定 invocation 构造参数，不保留双路径兼容。 |

Reservable 接口的准确参数关系：

~~~text
try_reserve()
    -> CredentialReservation[PreparedLLMClient] | None
wait_available(budget: SelectionBudget)
    -> None
prepare_request(invocation: LLMInvocation, messages: Sequence[ChatMessage])
    -> PreparedInput                         # 同步、本地，无发送

complete_text_reserved(invocation, messages, prepared, *, first, budget)
    -> str
complete_json_reserved(invocation, messages, prepared, *, first, budget)
    -> Mapping[str, object]

execute(client, invocation, messages, prepared, first, budget)
    -> Awaitable[RawT]
validate(raw: RawT)
    -> ResultT
~~~

`execute` 的具体 typed 函数调用对象上的 reserved 方法；不要把 Protocol 的未绑定方法体当作动态分派函数。保留 Python 3.11 可用的 TypeVar/Callable 写法。

核心错误与资源边界：

~~~text
selection 在同一短临界区成功预留并推进对应原始索引 cursor
selection 自身负责尚未交接的 lease；向调用者返回 first reservation
try:                                        # 交接后立即建立外层保护
    在锁外记录实际 invocation 开始
    prepared = client.prepare_request(invocation, original_messages)
    取消检查点                               # preflight/checkpoint 均在外层保护内
    try:                                    # 仅依赖执行进入这个 fallback catch
        raw = await execute(..., first, same_budget)
    except ExecutionFailure as failure:
        暂存此次依赖执行失败
    else:
        # CredentialPool 已结束，lease 已释放
        try:                                # 仅同步业务 validator 进入此 catch
            result = validate(raw)
        except ExecutionFailure as failure:
            暂存此次阶段输出失败
        else:
            保存合法 result 待清理完成后返回，包括 ok=false
finally:
    按 Task 5 的既有幂等/取消安全规则 await first.release()
    清理出错时保留正在传播或暂存的主失败/取消，并记录安全诊断；不切换候选

若暂存了候选失败：更新 last_execution_failure，取消检查后回到选择
否则：取消检查点，记录实际 invocation 完成并返回 result

preflight、ConfigFailure/InputFailure、意外异常、CancelledError 直接传播
候选耗尽：优先传播最后一次实际执行/校验失败，否则既有 selection timeout
~~~

不把日志、preflight 或整个 run_stage 包进统一的 `except ExecutionFailure: continue`。保留原异常/cause/diagnostics；在等待后不得用 observer 的完成顺序选择最终错误。实际 reserved operation 留在当前任务内：现有首发预算同时绑定 task 与 gate，不能为每个候选另起 HTTP task。

## 3. 实施任务

### Task 1: 为 PooledLLMClient 增加可预留调用边界

**Files:**

- Modify: `src/agent_search_gateway/providers/contracts.py:105–129`
- Modify: `src/agent_search_gateway/providers/pooled.py:92–116`
- Test: `tests/runtime/test_pooled_providers.py`
- Reference: `src/agent_search_gateway/credential_pool.py:109–269`、`src/agent_search_gateway/providers/pooled.py:43–65`

- [x] **Step 1: Write the failing test**

首先添加 `test_reserved_llm_call_consumes_first_reservation_and_same_budget`，按 text/JSON 参数化：使用真实 cap=1 的 CredentialPool、真实 PooledLLMClient 和可观察 prepared adapter，预留后执行一次，断言 operation 完成、不会第二次 acquire、首发使用同一个剩余 budget、lease 归零。以现有 `test_web_fetch_consumes_first_reservation_and_budget` 为参考，不通过增大 cap 掩盖死锁。

随后逐个加入：

| 用例 | 断言 |
|---|---|
| 取得 reservation 后 prepare 因保留键、alias mismatch 或 input budget 不足失败 | 零 HTTP、零 rate permit；调用方 finally 后可再次预留。 |
| 正常 text/JSON reserved operation | 原 adapter 的 prepared 方法收到同一次 prepared、原 invocation/messages；结果类型不变。 |
| 既有 complete_text/complete_json | 签名和 Search 行为不变；preflight 仍在 CredentialPool 执行之前。 |
| 底层 credential 最终失败 | 异常类型、code、reason、cause 和 diagnostics 不被 facade 重写。 |

- [x] **Step 2: Run test to verify it fails**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v tests/runtime/test_pooled_providers.py -k reserved_llm_call_consumes_first_reservation_and_same_budget
~~~

Expected：当前 facade 缺少该 reserved 行为，目标契约断言失败。新协议的导入/测试 fixture 应能被正确收集；只在缺失实现造成的失败上进入 GREEN。

- [x] **Step 3: Describe the minimal implementation**

~~~text
ReservableLLMClient 继承 LLMClient 协议，使用第 2 节固定签名
PooledLLMClient.try_reserve -> await self._pool.try_reserve(set())
PooledLLMClient.wait_available(budget) -> await self._pool.wait_available(set(), budget)
prepare_request 同步委托已有 _prepare_request callback
text reserved 方法：
    await self._pool.invoke(
        lambda member: member.complete_text_prepared(invocation, messages, prepared),
        first=已选 reservation,
        budget=原对象
    )
JSON reserved 方法使用同样的单 member 回调，调用 complete_json_prepared
保留原 Search complete_* 接口与原调用次序
~~~

不在 reserved 方法内部重新 prepare，不增加 retry、gate、异常包装或新的 client。外层 reservation 的释放保护属于取得它的调用者；CredentialPool 正常执行结束仍负责原 lease 释放。

- [x] **Step 4: Run test to verify it passes (and regression suite)**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v tests/runtime/test_pooled_providers.py tests/runtime/test_credential_pool.py
~~~

Expected：新增两种返回模式 PASS，原 Web/LLM/Academic/OA pooled provider 和 credential 资源回归 PASS；无挂起任务或新 warning。

- [x] **Step 5: Refactor (keep tests green)**

只提取 reserved text/JSON 之间确有重复的小委托逻辑；不重构 CredentialPool 或 adapter。再次运行本任务 Step 4。完整应用门禁见 Task 8 和第 6 节。

### Task 2: 实现两级候选选择、身份遮蔽与共享游标

**Files:**

- Create: `src/agent_search_gateway/scheduler/llm.py`
- Modify: `src/agent_search_gateway/config.py:595–602`（本步仅新增 pool 类型与 FetchLLMStage，不切换解析器）
- Create/Test: `tests/scheduler/test_llm.py`
- Modify/Test if reused: `tests/support/fakes.py`
- Reference: `tests/support/controlled.py`

- [x] **Step 1: Write the failing test**

首个用例 `test_stage_pool_precedes_ready_public_pool`：配置 S1、公共 G1，二者均可预留，执行真实新 scheduler，断言只选择 S1、返回其有效结果、公共 cursor 未推进。测试使用实际 invocation 对象和可观察 reservable clients；不 mock 被测 run_stage。

随后逐个覆盖：

| 场景 | 选择/状态断言 |
|---|---|
| 公共 RR 连续调用 | G1、G2、G1；四阶段共享一个进度。 |
| 公共/阶段 fill_first | 每次从原配置首项扫描；无隐藏并发 cap。 |
| 阶段 S1 blocked、S2 ready、G1 ready | S2；阶段全 blocked 而公共 ready 才选择 G1。 |
| Stage strategy 未设置，public 为 fill_first | 阶段仍为默认 RR；空阶段直接用公共自身策略。 |
| RR 某项受限、公共列表部分遮蔽 | 从原配置索引环扫并推进，恢复后仍有正确顺序；不对可用子数组重新编号。 |
| 相同身份跨层、不同 extra_body | 当前阶段只允许完整阶段项；阶段项受限时也不启用公共同身份，另一阶段仍可选公共项。失败后的遮蔽在 Task 3 验证，超时后的遮蔽在 Task 4 验证。 |
| 同 alias 不同 model | 两个不同候选共享一个 client；不按 alias 过度去重。 |
| 不同阶段并发选择 | 阶段 cursor 独立，公共 cursor 按成功预留顺序推进，不按 HTTP 完成顺序推进。 |
| 选中候选被 Event 阻塞 | 当前阶段不发送其他候选；独立调用仍可开始，证明选择锁不覆盖 HTTP。 |

- [x] **Step 2: Run test to verify it fails**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v tests/scheduler/test_llm.py -k stage_pool_precedes_ready_public_pool
~~~

Expected：缺少两级 selector 或错误选择 G1，目标行为失败；不接受测试伪造“已选择 S1”。

- [x] **Step 3: Describe the minimal implementation**

~~~text
保存原 public pool 的 invocations、strategy、cursor
保存四个独立 stage pool 的 invocations、strategy、cursor
本次调用计算 stage_keys；保留原 public 列表，仅扫描时跳过 shadowed keys
建立本调用 attempted / timed_out / key -> SelectionBudget

短 selection lock：
    按阶段策略扫描 eligible 的原始索引，尝试底层 try_reserve
    无可预留阶段项才扫描 public 的原始索引
    仅成功预留后推进该 pool cursor
    返回 invocation + tier + first reservation + 对应 budget
锁外 prepare / execute / validate / return
~~~

可以使用一个 scheduler 级短选择锁保护两级扫描及 cursor，避免锁顺序复杂化。锁不覆盖 availability wait、请求、retry 或 validator。第一次实现只覆盖 ready 路径；all-blocked 的等待在 Task 4 完成，不能在公共入口启用未完整的 scheduler。

- [x] **Step 4: Run test to verify it passes (and regression suite)**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v tests/scheduler/test_llm.py tests/runtime/test_pooled_providers.py
~~~

Expected：所有 ready-path 策略/身份/并发测试 PASS，原 facade 回归 PASS。

- [x] **Step 5: Refactor (keep tests green)**

候选身份、原索引扫描、成功预留时推进 cursor 各保留一处实现；不创建虚构 credential 或 flatten 后的第二个公共池。重复 Step 4。

### Task 3: 实现 invocation 失败切换与阶段校验边界

**Files:**

- Modify: `src/agent_search_gateway/scheduler/llm.py`
- Test: `tests/scheduler/test_llm.py`
- Test: `tests/runtime/test_pooled_providers.py`
- Reference: `src/agent_search_gateway/llm/stages.py:282–305`

- [x] **Step 1: Write the failing test**

首个用例 `test_candidate_failure_tries_next_identity_once`：S1 的完整 credential operation 失败，G1 返回合法结果。断言 S1 完整结束后才执行 G1；S1 只进入一次 invocation；结果没有附加中间错误。

每个下列场景单独 RED/GREEN：

| 输入/失败 | 期望 |
|---|---|
| A/cred1 retry 后成功 | 不执行 A/cred2 或 B。 |
| A/cred1 耗尽、A/cred2 成功 | 完成原 credential fallback，不执行 B。 |
| A 所有 credential 耗尽 | 才进入 B；HTTP 404 的不可重试次数保持原样。 |
| envelope / JSON decode / 非 object 等 ProtocolFailure | 由原 adapter 重试及 credential fallback，终端后切换 invocation。 |
| 合法 JSON object，ok 缺失/字符串/数字/null 或 reason 非字符串 | 用原 _parse_decision 校验；直接切换 invocation，不在 A 重试/换 credential。 |
| Judge/Safety 合法 ok=true 或 ok=false | 立即结束选择，包括 reason 缺省及 trim 语义。 |
| Clean/Focus 非空文本 / 可预期空白文本 | 保留原 trim；validator 的非法输出只触发 invocation 切换。 |
| A/m1 失败、A/m2 可用 | 允许 A/m2；同一个 key 不执行第二轮。 |
| 阶段项失败且公共存在同身份 | 公共同身份始终跳过，可执行其他未遮蔽身份；另一阶段仍能使用该公共项。 |
| 所有候选实际失败 | 保留最后一个实际异常及 cause；之后的独立 fill_first 请求可重新尝试 A。 |
| A 已失败、B preflight 失败 | 立即传播 B 本地错误，不以 A 上游失败替代，不调用 C。 |
| ConfigFailure/InputFailure、RuntimeError/TypeError、CancelledError | 直接传播；不归类为可用性故障。 |

- [x] **Step 2: Run test to verify it fails**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v tests/scheduler/test_llm.py -k candidate_failure_tries_next_identity_once
~~~

Expected：S1 失败直接结束、错误重复尝试 S1 或缺少后续 G1，明确暴露缺失的 invocation 级 fallback。

- [x] **Step 3: Describe the minimal implementation**

按第 2 节的两个窄 catch 实现。成功预留即将 key 标为 attempted；prepare 在 catch 外；execute 和同步 validate 各自只捕获预期 ExecutionFailure，分别记录 dependency / validation 原因。ProtocolFailure 仍保留其既有类型。成功结果无论布尔值都 return；失败在完成 release 后重新从阶段优先顺序选择剩余项。

`last_execution_failure` 只由实际 invocation 执行或 validator 的失败更新；不要用“最后一个任意 Exception”代替。候选失效集合、错误与预算仅属于本次调用，不写到 pool 健康状态。

- [x] **Step 4: Run test to verify it passes (and regression suite)**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v tests/scheduler/test_llm.py tests/runtime/test_pooled_providers.py tests/runtime/test_credential_pool.py
~~~

Expected：嵌套 retry 顺序、合法否定、preflight 直传、最后实际错误和无跨请求故障记忆全部 PASS。

- [x] **Step 5: Refactor (keep tests green)**

共享 text/JSON 的选择与错误循环，保持 RawT/ResultT 配对；不以 Any、宽异常捕获或异常 message 字符串掩盖类型/分类问题。再次运行 Step 4。

### Task 4: 加入并行可用性观察与独立等待预算

**Files:**

- Modify: `src/agent_search_gateway/scheduler/llm.py`
- Create/Test: `tests/scheduler/test_llm_wait.py`
- Reference/Test: `tests/scheduler/test_fetch_capacity.py`
- Reference: `src/agent_search_gateway/scheduler/fetch.py:94–162`、`src/agent_search_gateway/rate_limit.py:129–183`、`tests/support/controlled.py`

- [x] **Step 1: Write the failing test**

首个用例 `test_all_blocked_candidates_wait_then_rescan_stage_priority`：阶段/公共真实 gate 都 blocked，同时启动观察；释放后令公共 observer 先完成而阶段在重扫时也 ready。断言零投机 HTTP、observer 零 reservation/permit，最终仍选择阶段项，并已 join 所有 observer。

随后逐项覆盖：

- 两级均 blocked 的有界超时；只剩未尝试项被观察；一个等待超时退出而其他候选继续。阶段项超时后，公共同身份仍被永久遮蔽，不能重新作为公共候选参与。
- 受控虚假唤醒、竞争抢占、多次重新阻塞；每个 key 的原 budget 不重置，真实阻塞只计一次，不把并行 observer 的时长相加。
- observer 首次运行前的调度延迟计入该 observer；取消 losing observer 时收集它已经发生的超时，不丢掉 `past_deadline`。
- 精确 deadline 的 ready 重检可成功：沿用 SelectionBudget 的严格 `>` 过期判断；再阻塞则立即超时，不自行改成 `>=`。
- 高低优先级同时可用按扫描顺序选择；唤醒者本身不拥有发送权。
- reserve 后首个 rate permit 被其他任务抢占，首发继续使用原剩余 budget，不获得一份新 timeout。
- A 长时间网络/retry/backoff 后选择 B，不把 A 执行耗时扣进 B 的选择预算，不引入 stage 总 deadline。
- A 已实际失败、其他项等待耗尽：最终抛出 A 原异常；纯等待耗尽为 `LLM_STAGE_FAILED` / `rate_limit_wait_timeout`，不伪造 HTTP attempt。

- [x] **Step 2: Run test to verify it fails**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v tests/scheduler/test_llm_wait.py -k all_blocked_candidates_wait_then_rescan_stage_priority
~~~

Expected：all-blocked 未等待、错误根据 observer 完成顺序执行或遗留 observer；测试用 ManualClock/Event 触发，不能依赖真实长 sleep。

- [x] **Step 3: Describe the minimal implementation**

~~~text
无 ready reservation：
    对所有 eligible keys 创建 wait_available(original_budget) observer
    为每个 observer 计入从注册到实际开始等待的调度延迟
    等待任一完成
    finally 取消剩余 observer，用 join_cleanup 等待全部结束
    按稳定注册顺序收集最终结果、真实 timeout 和已越过 deadline 的 loser
    timeout keys 退出当前调用；已经 past_deadline 的 loser 也要记录真实超时
    仅忽略本协调器为了结束本轮观察而主动取消 loser 的 CancelledError
    父 stage task 的取消、非预期 observer 异常或其他来源的取消，在完整清理后传播
    从阶段池重新扫描，不发送 observer 提供的“获胜候选”
~~~

使用现有 budget API 完成计量，不复制内部 deadline 状态。只为 availability 建任务；选中后的 complete_reserved 仍在当前 task await。只记录等待失败，不覆盖已保存的实际 execution/validation failure。

- [x] **Step 4: Run test to verify it passes (and regression suite)**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v tests/scheduler/test_llm.py tests/scheduler/test_llm_wait.py tests/scheduler/test_fetch_capacity.py tests/runtime/test_credential_pool.py
~~~

Expected：虚假唤醒、精确 deadline、losing observer timeout、first-permit 竞争全部有界通过，原 Web/credential 等待语义不变。

- [x] **Step 5: Refactor (keep tests green)**

只提取 scheduler 自己的 observer 收集/清理小函数。避免为了复用几十行而引入 Web/LLM 通用调度框架或改动现有低层模块。重复 Step 4。

### Task 5: 保证取消、reservation 交接与 observer 清理完整

**Files:**

- Modify: `src/agent_search_gateway/scheduler/llm.py`
- Modify only if test exposes facade issue: `src/agent_search_gateway/providers/pooled.py`
- Create/Test: `tests/scheduler/test_llm_cancellation.py`
- Test: `tests/runtime/test_pooled_providers.py`
- Reference/Test: `tests/runtime/test_credential_pool.py`、`tests/scheduler/test_fetch_capacity.py`

- [x] **Step 1: Write the failing test**

首个用例 `test_pending_cancellation_after_validation_prevents_success_return`：validator 同步产生合法结果，同时对当前 stage task 发出取消；它本身不 await。断言收到 CancelledError，而不是成功结果或备用模型请求，资源可被下一次独立请求获取。

使用 Event/barrier 分别在下列边界取消，逐个完成 TDD：

| 取消位置 | 核心断言 |
|---|---|
| 等待 selection lock、reserve 交接、已取得 first 但未进入 pool | 已取得资源必释放，未取得的不伪造 release；锁可被后续请求使用。 |
| 全候选 availability wait，包括重复取消 | 全部 observer 已取消并 join，不遗留等待任务。 |
| preflight 前后、第一次 rate permit 等待 | 无新的物理发送，remaining budget 不重置，lease 归零。 |
| HTTP send、HTTP/protocol backoff、credential fallback | 保留原取消语义，停止额外 retry 和其他 invocation；已发送 permit 不返还。 |
| A 失败到 B dispatch 的边界 | 即使 fake adapter 不实际 yield，也不发送 B。 |
| validator 失败/成功到下一选择或返回 | 显式 cancellation checkpoint 生效。 |
| observer 清理或 first.release 正在 await 时再次取消 | join_cleanup 和幂等 release 完成，无负占用、死锁或孤儿任务，取消不被覆盖。 |
| logger/validator 意外异常 | 资源释放，原异常传播，不继续备用模型。 |
| cleanup 自身出错，同时已有主失败/取消 | 等待已启动清理结束；保留原主失败/取消和必要安全清理诊断，零后续候选 dispatch，不改 gate 内部。 |

- [x] **Step 2: Run test to verify it fails**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v tests/scheduler/test_llm_cancellation.py -k pending_cancellation_after_validation_prevents_success_return
~~~

Expected：缺少最终取消检查点时返回成功或发生后续 dispatch，行为断言失败。watchdog 只防测试挂起，不用于猜测时序。

- [x] **Step 3: Describe the minimal implementation**

~~~text
try_reserve 成功返回后，在任何后续 await/可失败操作前安排资源所有权
选择函数自身若在交接前取消，负责释放还未转交的 reservation
执行函数 finally 总是 await first.release
observer 清理集中在 finally，使用既有 join_cleanup
在无阻塞路径的 dispatch / fallback / validated-result-return 前设置取消检查点
CancelledError 不写入 last_execution_failure，不记录为普通 provider failure
~~~

直接 await 底层 operation，不新增 shield 包裹整个 HTTP 请求。清理异常不得覆盖正在传播的主异常/取消；已暂存、尚待 fallback 的 candidate failure 也算主因。无主因时按原清理异常边界传播；任何清理失败都不触发后续候选，并以现有安全诊断记录。不要使调用者取消后，后台仍继续付费请求。不要取消其他 URL、Search 或 agent 的任务。

- [x] **Step 4: Run test to verify it passes (and regression suite)**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v tests/scheduler/test_llm_cancellation.py tests/scheduler/test_llm_wait.py tests/runtime/test_pooled_providers.py tests/runtime/test_credential_pool.py
~~~

Expected：每个边界都传播取消，下一次真实 reserve 成功，无泄露 waiter/task、双重 release 或额外 dispatch。

- [x] **Step 5: Refactor (keep tests green)**

只统一本 scheduler 的取消安全清理，继续使用既有 release/join_cleanup 实现；不复制一套 shield/lease 设施。重跑 Step 4。

### Task 6: 用真实配额和请求准备验证层级复用

**Files:**

- Test: `tests/runtime/test_pooled_providers.py`
- Test: `tests/scheduler/test_llm_wait.py`
- Test: `tests/providers/llm/test_openai_chat.py`（保留并按 Task 8 迁移其中的阶段构造）
- Modify only to fix a demonstrated new-layer defect: `src/agent_search_gateway/scheduler/llm.py`、`src/agent_search_gateway/providers/pooled.py`

- [x] **Step 1: Write the failing test**

首个用例 `test_fetch_pool_skips_alias_occupied_by_search_using_real_gate`：同一个真实 PooledLLMClient 的 Search complete_text 占满 cap=1；Fetch 阶段候选引用其另一个 model，公共 B 空闲。断言 Fetch 选择 B，A 未获得额外额度；释放 Search 后新 Fetch 调用重新优先选择 A。

组合测试必须使用真实 CredentialPool、CapacityGate/RateGate、HttpJsonExecutor、OpenAIChatCompletionsClient 与 MockTransport，只模拟网络响应。继续覆盖：

- 反向竞争：Fetch 占用 A 时，Search 仍按原 A pool 等待/报错，不能被送到 B；Search 不消耗 Fetch cursor。
- A/m1、A/m2、各 stage/public 引用同一 pool；不同 alias/credential 独立计量；未设置 limits 时两个独立请求能同时进入 execute。
- 每一次实际 HTTP（包括 HTTP/protocol retries）扣原 rate permit；observer/preflight/未发送失败不扣；取消或失败不退回已发送额度。
- 同一 alias 多 credential 的完整尝试顺序保留；一个候选已进入 pool 后不因其他候选 ready 而被抢占。
- 不同候选的 model 长度、extra_body 占用及 UTF-8 输入预算不同：分别从同一原始 messages 调用 prepare，B 不能使用 A 的 prepared/truncated messages。保留 protected focus/instructions。
- 原 reserved body keys、safe diagnostics、input budget、debug preview 的既有回归不被修改。

- [x] **Step 2: Run test to verify it fails**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v tests/runtime/test_pooled_providers.py -k fetch_pool_skips_alias_occupied_by_search_using_real_gate
~~~

Expected：若新层复制 gate、再次 acquire 或在 blocked A 内等待，断言/有界 watchdog 能定位错误。若前序任务已实现该行为，本项记为真实组件回归 PASS，不伪造 RED；针对实际缺口补最小失败用例。

- [x] **Step 3: Describe the minimal implementation**

仅修正被真实资源用例证明的新层缺口：保持 alias map 实例共享、传原 first/budget、实际 operation 留在同一 task、每候选独立 prepare。不能放宽 cap/rate/timeout 或修改旧底层模块来让测试通过。

- [x] **Step 4: Run test to verify it passes (and regression suite)**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v tests/runtime/test_pooled_providers.py tests/runtime/test_credential_pool.py tests/providers/llm/test_openai_chat.py tests/scheduler/test_llm.py tests/scheduler/test_llm_wait.py tests/scheduler/test_llm_cancellation.py
~~~

Expected：物理请求顺序、限额、零额外发送、输入截断与清理均由实际观测验证。MockTransport 结果不表述为真实上游或 HTTPX 连接池性能验证。

- [x] **Step 5: Refactor (keep tests green)**

复用 `test_pooled_providers.py` 已有 `_physical_client` 等本地辅助，不创建第二套 HTTP 执行器。Step 4 保持绿色。

### Task 7: 切换显式配置 schema，并迁移所有当前配置 fixture

**Files:**

- Modify: `src/agent_search_gateway/config.py:646–836`
- Test: `tests/unit/test_config_llm.py`、`tests/unit/test_config_agent.py`
- Modify/Test: `tests/doctor/_support.py`、`tests/docs/test_documented_config.py`
- Modify: `config.example.toml:402–449`
- Modify/Test: 第 4.1 节逐文件列出的 runtime、MCP、acceptance、integration 配置 fixture
- Docs: `README.md:92,526–534`、`docs/public-interface.md:123–124`（先同步现行 schema 描述；完整迁移说明在 Task 11）

- [x] **Step 1: Write the failing test**

首个用例 `test_resolve_llm_config_accepts_public_pool_and_explicit_search`：最小合法 alias credentials、公共 A/B、显式 Search A/m-search，用合成环境解析。断言冻结 pool 保存原顺序、Search 独立、所有 alias 已被收集，不访问网络。

按以下矩阵逐项 TDD，而不是一次批量实现所有校验：

| 正向组 | 核心断言 |
|---|---|
| 公共单项/多项；四阶段独立且公共省略/空 | 每阶段有效候选非空；公共单项等价于原单模型调用。 |
| 阶段省略/空，公共有效；阶段覆盖公共同身份 | 空阶段使用公共；stage 完整 invocation 独立保存；不修改公共配置。 |
| 各池策略缺省/显式不同 | 各自默认 RR，不继承公共策略。 |
| 同 alias 不同 model、不同 alias 同 model | 合法；身份大小写敏感且使用原值。 |
| extra_body 缺省或各项独立 | 缺省 {}、独立深拷贝、不 merge、不修改输入。 |
| Search 省略/[]/重复项 | 均合法；重复保留原顺序、对象内容、不同 extra_body；不执行 Fetch 去重。 |
| 仅由公共/阶段池引用的 alias、多 credential | 都出现在 resolved.providers，沿用 credentials、环境变量、协议、代理及限额校验。 |

负向用例分别覆盖：

- presence 检查：global_default_llm 即使空表也拒绝；公共/四阶段旧直接 provider/model/extra_body（包括空值）及新旧混用也拒绝。
- providers 非数组、成员非表、provider/model 缺少/空白/非字符串、extra_body 显式非表（包括 Python 输入中的 None）、非法 strategy 类型/值。
- 同池 exact pair 重复，即使 extra_body 不同；一阶段或全部阶段无有效候选。
- Search 缺少 provider/model，不从 Fetch 或任何旧全局表补齐。
- 未知 alias、被引用 alias 的无效 protocol/endpoint/credentials/env/rate/capacity/credential_strategy；既有 default_max_concurrency 移除错误仍覆盖。
- 保持未引用 alias 的既有边界：旧 credential 字段仍被既有规则拒绝，其他未引用 provider 的无效值不被额外扩大校验。
- 配置错误带配置路径/成员索引和安全信息；不输出 key/extra_body 原值，不写回用户文件。

- [x] **Step 2: Run test to verify it fails**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v tests/unit/test_config_llm.py -k accepts_public_pool_and_explicit_search
~~~

Expected：旧 resolver 仍要求 global/单项继承或没有返回 pool，目标解析断言失败。未知 alias 等负向测试必须提供显式 model，避免被更早的 missing-model 错误遮住原验证目标。

- [x] **Step 3: Describe the minimal implementation**

~~~text
先拒绝旧 LLM 表/字段 presence
单项 parser：
    provider/model 分别使用现有非空字符串校验
    extra_body 缺省 {}；存在时必须为表并独立复制
Search parser：
    保留顺序/重复；不接收 global 参数；省略合法
Fetch pool parser：
    独立策略；有序 invocation tuple；同池 pair 去重检查
    四阶段各自与公共的有效集合非空
收集 Search + 公共 + 四阶段原全部成员的 alias union
调用原 _resolve_referenced_llm_providers
返回第 2 节固定的 ResolvedLLMConfig 结构
~~~

迁移第 4.1 节所有当前 fixture。旧 resolved model 按 stage 名称路由 MockTransport 的地方必须改为四个显式阶段池，不能统一成一个模型。只将旧配置拒绝用例和历史文档中的旧语法保留；删除运行路径的继承逻辑，不增加自动转换层。

配置示例和现行文档先同步到新形状，保证后续全套不会因遗漏样例失败；Task 11 再补完整的两种迁移策略和运行语义说明。

- [x] **Step 4: Run test to verify it passes (and regression suite)**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v tests/unit/test_config_llm.py tests/unit/test_config_agent.py tests/doctor/test_config.py tests/doctor/test_no_network.py tests/doctor/test_credential_limits.py tests/docs/test_documented_config.py
~~~

Expected：新 schema、迁移错误、Agent 独立配置和 Doctor 原解析回归 PASS。本步骤与 Task 8 是同一次契约切换；全应用构造验证必须等 Task 8 完成，不能将此局部结果声明为完整可运行版本。

- [x] **Step 5: Refactor (keep tests green)**

用一个单项 parser 服务 Search/Fetch，将 Fetch-only duplicate/coverage 校验显式留在 pool 层。移除多 scopes/逐字段继承，不保留死分支；重跑 Step 4，继续 Task 8。

### Task 8: 接入 LLMStages / Runtime，并完成实际 invocation 日志归因

**Files:**

- Modify: `src/agent_search_gateway/llm/stages.py:30–305`
- Modify: `src/agent_search_gateway/runtime.py:369–377,565–575`
- Modify: `src/agent_search_gateway/scheduler/fetch.py:216–258`（三处 dependency 值）
- Modify: `src/agent_search_gateway/scheduler/llm.py`（实际候选日志）
- Test: `tests/unit/test_llm_stages.py`、`tests/unit/test_llm_judge_stage.py`、`tests/unit/test_llm_paper_stage.py`、`tests/unit/test_agent_stages.py`
- Test: `tests/runtime/test_runtime_assembly.py`、`tests/runtime/test_runtime_resources.py`
- Test: `tests/observability/test_provider_event_logging.py`
- Modify/Test: 第 4.2 节全部直接构造 LLMStages 的测试及 support helper

- [x] **Step 1: Write the failing test**

首个用例 `test_runtime_wires_one_shared_llm_client_into_fetch_pools_and_search`：真实解析新配置，A 在 Search、公共同模型/不同模型和多个阶段重复引用，B 只由一个阶段引用。通过 client factory 计数与真实受控请求证明 A 每个 credential 只构建一次 physical client，Fetch/Search 使用同一 pool，B 正确构建。

再逐项加入：

- 四个 Fetch 方法的原 messages 与 validator：Judge/Safety 原 decision 规则，Clean/Focus 原 trim，空 focus 在选择任何候选前失败，Focus 传归一化 focus_chars。
- 请求级失败在同一阶段尝试后续候选；prompt 构造一次，候选准备各自执行。
- Search 的 web/paper 方法继续直接 complete_text，Agent 路径保持原样。
- 公共池只组装一次；阶段独立策略；无公共池的四阶段独立配置可完整构建。
- 成功、切换后成功、全部失败、纯等待超时、合法否定、preflight、取消的日志归因与次数。
- 两个不同 URL/Judge 并发，控制模型和完成顺序交错；每条实际调用日志绑定本次 provider/model/stage/pool_tier/request_id，不引用共享 last_provider。
- 合成 key、带认证 URL、extra_body、正文、prompt、上游错误哨兵不出现在新增事件或公开错误。保留 safe diagnostic allowlist、长度上限和原 DEBUG opt-in 行为。

- [x] **Step 2: Run test to verify it fails**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v tests/runtime/test_runtime_assembly.py -k wires_one_shared_llm_client_into_fetch_pools_and_search
~~~

Expected：旧 Runtime/LLMStages 仍将 pool 当单 invocation 或未注入 scheduler，构造/行为断言失败。阶段日志用例针对错误固定 provider、缺失 tier 或串请求的行为失败。

- [x] **Step 3: Describe the minimal implementation**

~~~text
Runtime._build_llm_clients 返回 Mapping 所需的 reservable 实现类型
仍对 resolved.providers 中每个 alias 调用一次 assembly.build_pool
构建 FetchLLMScheduler：
    clients = 刚构建的同一对象
    public_pool = config.llm.public_pool
    stage_pools = 四个对应 pool config
    timeout = config.retry.request_timeout_seconds
注入 LLMStages(clients, fetch_scheduler=scheduler, agent_runners=原 runners)

LLMStages Fetch 方法：
    原本地校验
    原 prompt builder -> original messages
    scheduler.run_stage(
        stage, messages,
        execute = 匹配 JSON 或 text 的 typed delegation,
        validate = self._parse_decision（JSON），
                   或 lambda text: self._require_non_empty(text, stage.replace("_", "-"))（文本）,
        原 input_chars/focus_chars
    )
Search 保留原 _client + _run_text_stage；Agent 保留原 runner
~~~

删除 Fetch 的固定 invocation 属性与 judge_provider；不要留下暂时兼容旧构造的运行分支。迁移第 4.2 节所有构造点。可以在 test support 提供统一的测试阶段工厂，用原 fakes/轻量 prepared test adapter 和真实调度器组装；不得改变生产 LLMClient 的 Search 最小接口，也不得用该 helper 替代真实 Runtime 资源验收。

Fetch 的日志由调度器在实际选中后记录；LLMStages 继续拥有业务 validator 和 Search 原日志。沿用安全 input/focus counts、elapsed、合法 decision 的 ok/reason_present 或文本 output_chars；检查结果类型仅用于安全日志，不基于 ok 的真假重选候选。

记录约定：

- `llm_stage_started/completed/cancelled` 对应实际 invocation，携带 stage/provider/model/pool_tier；纯等待尚未选中时不编造 provider/model/credential index。
- 中间失败使用明确的 candidate/invocation 事件（例如 `llm_invocation_failed`，含 execution/validation 分类）；切换成功不产生整体失败事件。
- 本地 preflight 或意外异常导致立即终止时，记录一次归属于已选 invocation 的安全终态失败；纯等待阶段取消只带 stage/request 信息，不能编造候选身份。
- 最终耗尽只记录一次阶段失败摘要，包含 stage、attempted_count、wait_timeout_count 和代表错误分类；实际错误按原 identity/cause 传播。
- `scheduler/fetch.py` 的三个 `dependency=self._stages.judge_provider` 改为 `dependency="fetch_llm.judge"`。保留 Web provider 自身归属、failed_stage=judge、原 `raise failure from exc` 和 diagnostics，不修改 Web 选择控制流。

- [x] **Step 4: Run test to verify it passes (and full suite)**

先验证构造与实际归因：

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v tests/unit/test_llm_stages.py tests/unit/test_llm_judge_stage.py tests/unit/test_llm_paper_stage.py tests/unit/test_agent_stages.py tests/runtime/test_runtime_assembly.py tests/runtime/test_runtime_resources.py tests/observability/test_provider_event_logging.py tests/scheduler/test_fetch_outcomes.py
~~~

完成第 4 节所有 schema/构造迁移后执行契约切换的全套：

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v
~~~

Expected：原所有离线测试与新增测试 PASS；只有已有 opt-in live 等环境门控允许 SKIP，不能新增 skip 掩盖迁移。MCP/CLI/Doctor/Agent/Search 原行为断言仍在。若失败，只修复新接口或遗漏 fixture；不改业务状态机来配合错误测试数据。

- [x] **Step 5: Refactor (keep tests green)**

移除无调用者的旧 Fetch-only logging wrapper，复用既有安全诊断函数。规范新泛型参数和 Runtime map 注解，不能以大范围 cast/Any 消除错配。重跑受影响定向测试；若此次重构改变构造或共享状态，重跑全套；否则最终统一全套见第 6 节。

### Task 9: 锁定 URL-Fetch 同正文切换与原状态/错误契约

**Files:**

- Test: `tests/orchestrators/test_url_fetch_flow.py`
- Test: `tests/orchestrators/test_url_fetch_singleflight.py`
- Test: `tests/orchestrators/test_url_fetch_admission.py`
- Test: `tests/scheduler/test_fetch_outcomes.py`、`tests/scheduler/test_fetch_capacity.py`
- Reference only: `src/agent_search_gateway/orchestrators/fetch.py:92–205`、`src/agent_search_gateway/url_store.py`
- Modify only for new-layer defects: `src/agent_search_gateway/scheduler/llm.py`、`src/agent_search_gateway/llm/stages.py`

- [x] **Step 1: Write the failing test**

新增 `test_fresh_judge_fails_over_on_same_body_without_refetch`：metadata-only URL 已 admission，Web A 只抓取一次，Judge S1 依赖失败、G1 通过；使用真实新 scheduler 和既有 store/orchestrator，断言两个 Judge 看到同一原始正文，继续原后续阶段，没有 Web B 调用。

逐条验证以下状态表；已在前序正确实现的行为作为回归，不人为制造 RED：

| 场景 | 最后状态与额外调用 |
|---|---|
| Keyword Search 带正文 | NEED_JUDGE；Search 不调用四个正文 LLM stage。 |
| 缓存 Judge 切换成功 | 不抓 Web，原正文不变，按原规则进 NEED_CLEAN/NEED_SAFETY。 |
| 缓存 Judge 全失败 | NEED_JUDGE 与候选正文保留；无 Web fetch；下一次只重判。 |
| Fresh Judge 全失败 | NEED_FETCH；不缓存新正文，不切 Web provider；下一独立请求仍可重抓。 |
| Judge 合法 false（包括之前 S1 失败） | 停止 LLM 选择；缓存拒绝清空原 pair，fresh 场景按原 Web fallback。 |
| Web A 语义拒绝，Web B 的 Judge 依赖失败 | 立即终止，不执行 Web C，不把之前拒绝聚合成 UNAVAILABLE。 |
| Clean 先失败后成功 / 全失败 | 只切 Clean 模型；全失败留 NEED_CLEAN，成功后 NEED_SAFETY；无重复 Web/Judge。 |
| Safety 切换成功 / 全失败 / 合法 false | 分别 READY / NEED_SAFETY / UNAVAILABLE；不因依赖失败返回 unavailable。 |
| Focus 切换成功 / 全失败 | READY 正文不变、无 summary cache；失败不能返回完整正文作为降级。 |
| READY 无 focus / UNAVAILABLE 重复调用 | 零新 LLM，原正文或 literal unavailable 输出。 |
| 同 URL singleflight、leader/follower 取消 | 原锁、原子提交、恢复起点不变；已完成阶段不回滚。 |
| 不同 URL 并发 | 共享 cursor/quota，但不串正文、attempted 或日志身份。 |

必须分别断言真实错误边界，避免把两种 Judge 路径统一：

- 缓存 Judge 的 ExecutionFailure 由原 orchestrator 包装为 `LLM_STAGE_FAILED`。
- 新抓正文 Judge 的 ExecutionFailure 在 `scheduler/fetch.py:228–243` 直接保留原 code/message、安全 diagnostics 和 cause，reason 使用既有 `exc.reason or "judge_execution_failed"`。同时覆盖原 reason 非空与缺省/空值的情况。它不会返回 Web execution_failure outcome，因此不经过 `orchestrators/fetch.py:143–148` 的 outcome 映射；例如 PROTOCOL_ERROR 不能被统一替换为 LLM_STAGE_FAILED 或 ALL_PROVIDERS_FAILED。
- 真正的 Web execution_failure outcome 才沿用 ALL_PROVIDERS_FAILED；纯 semantic failure 的 UNAVAILABLE 聚合照旧。
- 取消/程序错误在新 scheduler 中不触发 fallback；外层现有包装边界仍保留，例如 Clean 的原 Exception 包装不在本次改写。

- [x] **Step 2: Run test to verify it fails**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v tests/orchestrators/test_url_fetch_flow.py -k fresh_judge_fails_over_on_same_body_without_refetch
~~~

Expected：未接入新调度的路径会在 S1 终止；错误实现会多抓一次、写入错误状态或吞掉失败。若前序实现已满足，此用例直接记为回归 PASS，剩余缺口继续按最小失败用例修复。

- [x] **Step 3: Describe the minimal implementation**

复用现有 FetchOrchestrator、URLStore 和 Web FetchScheduler，新增组合断言；缺口修在新 selector、typed validator 调用或装配处。只有 Task 8 的固定依赖日志调整允许修改 Web scheduler；不得新增状态、缓存失败正文、放宽 Safety 或改变 admission。

- [x] **Step 4: Run test to verify it passes (and regression suite)**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v tests/orchestrators/test_url_fetch_flow.py tests/orchestrators/test_url_fetch_singleflight.py tests/orchestrators/test_url_fetch_admission.py tests/scheduler/test_fetch_outcomes.py tests/scheduler/test_fetch_capacity.py
~~~

Expected：既有拒绝/依赖故障区分、状态恢复、singleflight、无 provider、Cheap Check、invalid URL 与 admission 全部保留。

- [x] **Step 5: Refactor (keep tests green)**

仅抽取重复测试 setup；保留显式状态、正文和调用序列断言，不把所有失败压成同一个“抛异常”断言。重跑 Step 4。

### Task 10: 验证 Search 隔离、Doctor 全引用与 Runtime 生命周期

**Files:**

- Test: `tests/orchestrators/test_llm_search.py`、`tests/orchestrators/test_scoped_llm_search.py`
- Test: `tests/orchestrators/test_llm_provider_model_filtering.py`、`tests/orchestrators/test_llm_invocation_selection.py`
- Test: `tests/doctor/test_config.py`、`tests/doctor/test_no_network.py`、`tests/doctor/test_credential_limits.py`
- Test: `tests/runtime/test_runtime_assembly.py`、`tests/runtime/test_runtime_resources.py`
- Reference only: `src/agent_search_gateway/orchestrators/search.py`、`src/agent_search_gateway/doctor.py`

- [x] **Step 1: Write the failing test**

新增 `test_llm_search_does_not_advance_fetch_public_cursor`：公共 RR A/B，先执行一个 Fetch stage 选择 A，执行 Search（包括重复 invocation），再执行一个 Fetch stage，应选择 B。Search 的失败不会调用 Fetch-only C；通过实际调用序列断言，不直接修改/读取 cursor 私有字段作为唯一证据。

其余回归逐项落实：

- 无 limits 时用 barrier 证明 Search 各 invocation 仍并行；单分支失败允许其他成功，全部失败保留原契约。
- web/paper/all scopes、provider/model 交集过滤、selector 未命中、同 pair 不同 extra_body 的重复项保持。
- 原 Web/Paper parser、合法空结果、admission、去重、JSONL ordering、paper provenance、Agent/Keyword/Academic 与 OA best-effort 不被新 scheduler 影响。
- Doctor 对只在公共/阶段引用的 alias 及第二 credential 也校验；只调用同一 resolver，不新增模型、鉴权、余额或 fallback upstream probe。合法候选不能遮住另一被引用 alias 的配置错误。
- 构建失败和启动取消关闭所有已创建 physical client 一次；正常 shutdown/重复 close 没有半初始化 scheduler、悬挂 observer 或关闭两次。保留代理/TLS、HTTPX、Agent lifecycle 回归。
- Runtime 重建只重建内存 pool/cursor/gate，不读取/写入故障历史。

- [x] **Step 2: Run test to verify it fails**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v tests/orchestrators/test_llm_search.py -k does_not_advance_fetch_public_cursor
~~~

Expected：若 Search 被错误接入新池或消费其 cursor，会选错后续 Fetch 模型；正确前序实现可直接通过此隔离回归。Doctor/资源缺口必须通过实际配置或 factory 计数暴露。

- [x] **Step 3: Describe the minimal implementation**

Search 始终走 clients[invocation.provider].complete_text 和原并行 orchestration。Doctor 复用解析结果，不改生产检查逻辑。资源缺口只在 Runtime 装配/新层清理处修正，继续使用 _RuntimeResources；不添加后台探活任务或持久化健康文件。

- [x] **Step 4: Run test to verify it passes (and regression suite)**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v tests/orchestrators/test_llm_search.py tests/orchestrators/test_scoped_llm_search.py tests/orchestrators/test_llm_provider_model_filtering.py tests/orchestrators/test_llm_invocation_selection.py tests/doctor tests/runtime
~~~

Expected：Search 重复/筛选/并行/部分成功及原生命周期均 PASS，Doctor 零新增 LLM HTTP。

- [x] **Step 5: Refactor (keep tests green)**

复用现有 Search selection 与 Doctor support，不把两种调度统一成一个引擎。重跑 Step 4 中受影响套件；若无生产变动，不额外重复无关全套。

### Task 11: 完成两种配置迁移示例与公开文档

**Files:**

- Modify: `config.example.toml`
- Modify: `README.md`
- Modify: `docs/public-interface.md`
- Modify: `CHANGELOG.md`
- Test: `tests/docs/test_documented_config.py`
- Reference: `RELEASING.md`、`docs/designs/architectures/20261130-llm-provider-failover.md:147–154`

- [x] **Step 1: Write the failing test**

添加 `test_documented_fetch_pool_migrations_resolve_with_synthetic_credentials`：读取最终文档的完整 TOML 示例（优先复用现有文档测试；没有提取 helper 时只补本测试需要的最小 TOML 块提取），以合成环境调用真实 resolver，验证两种迁移结果：

1. 原公共 resolved invocation 放入公共池，阶段差异展开为完整阶段池；公共池现在是实际低优先级候选。
2. 四个旧 resolved invocation 分别写成四个独立阶段池且公共池省略，严格保留旧每阶段固定 provider/model/extra_body，不额外引入公共 fallback。

同时检查正常示例含显式 Search provider/model、可省略 extra_body、独立策略与合法 alias references。检查公共例子仍可通过既有 Doctor 合成测试，而不是只做字符串存在性断言。

- [x] **Step 2: Run test to verify it fails**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v tests/docs/test_documented_config.py -k documented_fetch_pool_migrations_resolve_with_synthetic_credentials
~~~

Expected：缺少完整迁移示例、仍隐式继承 model 或阶段配置无法独立解析时失败。

- [x] **Step 3: Describe the minimal implementation**

文档按以下顺序说明：

- llm_providers/credentials 不变；invocation 的 provider 是 alias，model 必需，extra_body 可省略为空，不做字段合并。
- 公共与阶段数组、两级可用性优先、RR/Fill First、公共共享 cursor、精确身份及跨层遮蔽。
- 同一次阶段不并行发多个模型，独立请求可并发；原 credential fallback/retry 先完整执行。
- 合法 ok=false 不换模型；preflight 不 fallback；耗尽/取消保留现有状态和错误边界。
- 上述两份可解析的完整迁移示例，含所引用 alias 的有效定义及合成环境说明；“迁移前”片段明确标识为旧格式，不能被当作可启动的新示例。
- Search 显式配置与原 fan-out 保持，空 Search 合法；不依赖 Fetch 默认值。
- 错误信息指向 README 的实际迁移标题；不打印敏感值，不自动改写用户 config。
- CHANGELOG 的未发布主版本变更记录配置破坏性变化与迁移链接；正式发布为 v4.0.0，当前不修改 pyproject.toml、__init__.py 或 uv.lock 的版本。

保留历史 release/design 文档。README 中 Agent 关于“不继承”的说明应移除过时全局配置依赖，但不能误改 Agent model 的既有可选语义。

- [x] **Step 4: Run test to verify it passes (and documentation regression suite)**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v tests/docs tests/unit/test_config_llm.py tests/unit/test_config_agent.py tests/doctor/test_config.py
uv run --group docs --extra mcp python scripts/build_docs.py
~~~

Expected：完整示例通过真实解析，文档测试 PASS，文档构建成功。生成的 site 产物按仓库原策略处理，不将无关生成文件加入提交。

- [x] **Step 5: Refactor (keep tests green)**

只在一个规范迁移段完整解释 schema，其他文档引用它；必要的接口契约在 public-interface 保持自足。通过 LocalHost search 检查当前 src/tests/docs 中的旧语法引用，逐项分类为拒绝测试、迁移前示例、历史记录或遗漏，不要求把所有文字引用清零。重复 Step 4 中受影响验证。

### Task 12: 用真实 Runtime / daemon 验收完整调用链

**Files:**

- Create/Test: `tests/acceptance/test_llm_provider_failover.py`
- Reuse/Modify only for shared schema: `tests/acceptance/test_search_cost_arxiv_proxy_cli.py`
- Reuse: `tests/acceptance/test_gateway_workflows.py`
- Test: `tests/acceptance/test_credential_pool_fetch_state.py`
- Regression: `tests/mcp/test_shared_daemon.py`、`tests/mcp/wheel_smoke.py`、`tests/cli/`、`tests/daemon/`

- [x] **Step 1: Write the failing test**

首先写 `test_fresh_fetch_completes_after_nested_llm_provider_failover`，使用生产 acceptance harness：

~~~text
_gateway(paths, MockTransport, *,
    web=(), web_options=None, academic=None, overrides=None,
    fetch_order=None, environ=None) -> AsyncIterator[Runtime]

_filtering_cli(paths, argv: list[str]) -> tuple[int, str, str]
_successful_path(outcome) -> Path
_completion(request, reply: str | None = None) -> httpx.Response
~~~

`_gateway` 位于 test_search_cost_arxiv_proxy_cli.py；其余 CLI/path helpers 位于 test_gateway_workflows.py；_completion 与 _metadata 等 upstream helpers 也在前者。该 harness 使用真实 resolve_config、Runtime.build、HTTP client factory、ForegroundDaemon 和 socket，退出时检查 socket 清理及每个 client 关闭一次。

注意两项既有 helper 限制：

- `raw.update(overrides)` 是浅合并；覆盖 llm_providers/fetch_llm 时提供完整预期表，不能误丢其他阶段。
- _completion 默认只认识 judge/content_clean/safety/focus_summary 模型名；新 failover 模型名必须显式传 reply，避免 helper KeyError 冒充上游失败。

首个场景按实际物理请求验证：

~~~text
metadata-only Search admission -> NEED_FETCH，零 LLM
Web A 一次返回 raw body
Judge L1/cred1 的原 retry 耗尽 -> L1/cred2 终端失败
公共 L2 给出合法接受
原 Clean/Safety 完成 -> READY
重复完整正文请求 -> 无新增 Web 或已完成阶段调用
~~~

记录合成 host/alias、model、credential marker、messages、extra_body 与 attempts，验证同一原正文和精确执行顺序；不给测试报告输出真实凭证。

再完成 Testing Spec §8 的其余代表性组合：

| 组合 | 必须观察的证据 |
|---|---|
| readiness / quota sharing | Event 阻塞真实 Search 或 Fetch 的 cap=1 credential；阶段受限时选公共，资源释放后下一请求又优先阶段。 |
| output validation / refusal | JSON object schema 错误直接换 invocation，不重试 A credential；备用 Judge/Safety 合法否定立即终止 LLM 选择。 |
| all fail / recovery | cached/fresh Judge 分别 NEED_JUDGE/NEED_FETCH；Clean/Safety/Focus 保留原未完成状态及恢复点；不重复已完成阶段。 |
| Search isolation | 多显式 invocation 的并行、重复、筛选和部分成功保留；不调用 Fetch-only pool、不消耗公共 cursor。 |
| cancellation / logs | 取消实际阶段任务后无后续请求、lease/observer 清理完整；交错 Judge 日志不串请求；后续独立任务可用。 |
| configuration migration | 旧格式 startup/Doctor 拒绝，新公共单项和四阶段独立配置都能组装运行；所有 alias/credential 检查仍在。 |

取消使用现有真实任务/daemon stop harness，不假设 CLI/MCP 客户端断开会新增全链路取消语义。不能 monkeypatch 掉被验收的 scheduler、stage、pool 或 URLStore。

- [x] **Step 2: Run test to verify it fails**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v tests/acceptance/test_llm_provider_failover.py -k fresh_fetch_completes_after_nested_llm_provider_failover
~~~

Expected：任何尚未连接的 schema/runtime/stage 路径会在真实出站/状态断言失败。若所有前置实现正确，直接记录端到端 PASS；只为暴露的缺口写最小 RED，不用禁用真实层来“修复”测试。

- [x] **Step 3: Describe the minimal implementation**

复用已验证的组件与上述 harness，补齐必要合成 upstream 响应；缺口回到对应最小生产边界修复。保留 CLI stdout 只返回一个绝对结果路径、stderr、JSONL/literal response 和错误 envelope 的既有断言。不要为每种 scheduler 单元组合复制三套 CLI/MCP transport 测试，核心组合走一套真实 daemon，接口兼容走现有 transport 套件。

- [x] **Step 4: Run test to verify it passes (and acceptance regression suite)**

~~~bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v tests/acceptance/test_llm_provider_failover.py tests/acceptance/test_credential_pool_fetch_state.py tests/acceptance/test_gateway_workflows.py tests/mcp tests/cli tests/daemon
~~~

Expected：七组代表性组合和原生命周期/两个 MCP transport 回归 PASS，默认不发送真实上游请求。

- [x] **Step 5: Refactor (keep tests green)**

只提取多个场景实际共用的 synthetic response/config helpers。保留明确物理请求/状态序列，不能缩减成“最终返回非空”。完成第 6 节最终门禁后再报告实现完成。

## 4. 迁移检查清单

### 4.1 旧配置 fixture 的精确落点

这些是当前工作树的已发现落点；执行时再次定向检索，新增的引用也按相同原则迁移。以下清单属于 Task 7，不能只修改主配置测试然后等待全套随机暴露。

| 文件 | 必须保留的测试含义 |
|---|---|
| `tests/unit/test_config_llm.py` | _config/_environment；原 credential 顺序、限额、代理、输入预算、未引用 alias 边界；旧继承断言改为独立 pool/明确迁移错误。 |
| `tests/unit/test_config_agent.py` | 共用 _config；Agent 不消除 Fetch 有效覆盖要求；Agent model 原可选性不变。 |
| `tests/doctor/_support.py` | 基础 TOML 改公共单项；保留每 credential 的合成配置。 |
| `tests/runtime/test_runtime_assembly.py` | 基础配置与 alias rename 测试的新公共项一起改，保留 namespace 隔离。 |
| `tests/runtime/test_new_web_runtime_assembly.py` | 旧 global/空 stage 改合法公共单项。 |
| `tests/runtime/test_runtime_resources.py` | 最小 LLM 配置迁移，不删 close/cancel 断言。 |
| `tests/mcp/test_shared_daemon.py` | 使用四阶段显式池，保留由 stage model 名路由的响应。 |
| `tests/mcp/wheel_smoke.py` | 离线单项公共池，保留 base/MCP 两种安装验证。 |
| `tests/acceptance/test_agent_search_workflows.py` | inline TOML 及阶段差异展开；Search/Agent 契约保留。 |
| `tests/acceptance/test_gateway_workflows.py` | 原 stage model 字典推导式改为四个完整 invocation；不能让所有阶段使用 default model。 |
| `tests/acceptance/test_search_cost_arxiv_proxy_cli.py` | _gateway 基础配置改为四个显式阶段池；保留 shallow overrides 契约。 |
| `tests/acceptance/test_nimble_context_valyu.py` | overrides 的每阶段项同时写 provider/model，不依赖基础 helper 补齐。 |
| `tests/integration/test_live_langsearch.py` | 仅迁移未使用的 Fetch 配置；保持 live opt-in，不执行真实请求。 |
| `tests/docs/test_documented_config.py` | 使用新数组检查示例/Doctor；旧拒绝案例明确区分，不删除配置安全断言。 |
| `config.example.toml`、`README.md`、`docs/public-interface.md` | 当前入口和示例同步；历史/迁移前旧语法保留并标明。 |

共用 fixture 的间接消费者也必须进入回归：

- `tests/runtime/test_academic_runtime_assembly.py`
- `tests/runtime/test_agent_runtime_assembly.py`
- `tests/runtime/test_optional_credentials.py`
- `tests/runtime/test_provider_proxy.py`
- `tests/runtime/test_request_filtering.py`
- `tests/providers/academic/test_arxiv.py`
- `tests/doctor/`
- `tests/acceptance/test_debug_and_doctor.py`
- `tests/acceptance/test_credential_pool_fetch_state.py`

### 4.2 LLMStages 直接构造点

以下属于 Task 8。按需要使用共用测试构造 helper，但生产构造函数只保留新的 fetch_scheduler 依赖。只改构造参数与必要 fake adapter，不删原行为断言。

~~~text
tests/unit/test_llm_stages.py
tests/unit/test_llm_judge_stage.py
tests/unit/test_llm_paper_stage.py
tests/unit/test_agent_stages.py
tests/runtime/test_pooled_providers.py
tests/providers/llm/test_openai_chat.py
tests/observability/test_provider_event_logging.py
tests/scheduler/test_fetch_capacity.py
tests/scheduler/test_fetch_outcomes.py
tests/orchestrators/test_url_fetch_flow.py
tests/orchestrators/test_url_fetch_singleflight.py
tests/orchestrators/test_url_fetch_admission.py
tests/orchestrators/test_keyword_search_pipeline.py
tests/orchestrators/test_keyword_provider_filtering.py
tests/orchestrators/test_llm_search.py
tests/orchestrators/test_scoped_llm_search.py
tests/orchestrators/test_llm_provider_model_filtering.py
tests/orchestrators/test_llm_invocation_selection.py
tests/support/acceptance.py
tests/support/agent_search.py
tests/acceptance/test_gateway_workflows.py
tests/acceptance/test_debug_and_doctor.py
~~~

Search-only fake 的最小接口仍应可用于测试；不得为了新 Fetch 调度而要求所有生产 LLMClient 都具备 reservation。特别是 `tests/support/acceptance.py` 的 fake Runtime 只证明接口，不代替 Task 12 的真实 Runtime 链路。

## 5. 依赖顺序与 spec 覆盖

### 5.1 执行顺序

| 阶段 | Tasks | 完成条件 |
|---|---|---|
| 内部能力 | 1 → 2 → 3 → 4 → 5 → 6 | reservable facade、selector、错误边界、等待、取消和真实配额验证；旧应用入口尚未切换。 |
| 协调切换 | 7 → 8 | 新配置、Runtime、LLMStages、全部旧 fixture/构造同步迁移；第一次全应用绿色。 |
| 非目标回归 | 9 → 10 | URL 状态/错误/缓存、Search、Doctor、生命周期证明保持。 |
| 文档与组合验收 | 11 → 12 | 可解析迁移示例和真实 daemon 的代表性组合通过。 |
| 最终门禁 | 第 6 节 | 所有实际执行的门禁记录，检查范围，提交实施结果。 |

核心任务共享 scheduler/config/stages，不派多个实现者同时修改这些文件。只读审查可以独立进行；若分派实施子任务，必须交付已完成的前置类型、实际测试结果和剩余边界，不靠旧 session 猜测接口。

### 5.2 覆盖矩阵

| 设计要求 | 落地任务 | 主要验收位置 |
|---|---|---|
| Architecture §1/§3/§6：显式 invocation、移除继承、兼容迁移 | 7、8、11 | config_llm/config_agent、Doctor、documented_config、迁移示例 |
| Architecture §3：同池重复、跨层永久遮蔽、原公共列表 | 2、7 | test_llm、test_config_llm |
| Architecture §3：RR/Fill First、阶段优先、共享公共/独立阶段 cursor | 2、4、8 | test_llm、test_llm_wait、runtime_assembly |
| Architecture §3 与 Error Handling §3：原 credential operation 后再切换 | 1、3、6 | pooled_providers、credential_pool、真实 HTTP 顺序 |
| Error Handling §3.1/§3.3：preflight、typed validator、合法否定 | 1、3、8、12 | test_llm、llm_stages/judge_stage、真实 acceptance |
| Error Handling §3.4：最后实际错误、等待不覆盖、原公开映射 | 3、4、9 | test_llm_wait、fetch_outcomes、url_fetch_flow |
| Error Handling §4 与 Testing §5：等待预算、精确 deadline、observer 竞争 | 4、5、6 | test_llm_wait/cancellation、真实 rate/capacity |
| Testing §5：取消交接、重复取消、无 yield 的返回边界 | 5、8、9、12 | test_llm_cancellation、runtime_resources、singleflight、acceptance |
| Architecture §4/§5.1 与 Testing §3.3：一次构建与全引用 Doctor | 7、8、10 | config_llm、runtime_assembly/resources、doctor |
| Testing §4.2/§5.2：请求独立准备、共享资源、真实 permit | 1、3、6、12 | pooled_providers、openai_chat、真实 daemon |
| Error Handling §5 与 Testing §6.1：同正文、状态、缓存与恢复 | 9、12 | url_fetch_flow/singleflight、credential_pool_fetch_state |
| Architecture §5.3 与 Testing §6.2：Search 并行/重复/筛选/部分成功 | 7、8、10、12 | llm_search/scoped/filtering/invocation_selection |
| Testing §6.2：Web/OA/Agent/Keyword/Academic 与 CLI/MCP 不改 | 8、9、10、12、最终门禁 | 既有对应套件、真实 daemon、base/MCP wheel smoke |
| Error Handling §6 与 Testing §7：实际身份、错误诊断、脱敏 | 8、9、12 | provider_event_logging、stage 日志、交错 Judge acceptance |
| Testing §8：七组端到端代表性验收 | 12 | test_llm_provider_failover + 原 transport 套件 |
| Testing §9：文档、fixture、格式/类型/构建/CI | 7、8、11、最终门禁 | 第 4 节清单、docs、全量 pytest、现有 CI |
| Out of scope：#75/#122、无全局限额、无新增缓存/协议/工具参数 | 2、5、6、9、10、最终范围核对 | 新请求可重试、无限制并发、原 URLStore 与 Search/OA 回归 |

## 6. 最终实施门禁与交付记录

这一节由后续实施者执行。本次写计划不运行这些测试、不调用真实 provider，也不将预期结果记成实际通过。

### 6.1 测试、格式和类型

先在该工作树准备依赖，按定向任务逐个验证；最终运行：

~~~bash
uv sync --locked --group dev --extra mcp
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v
uv run --extra mcp ruff format --check src tests scripts
uv run --extra mcp ruff check .
uv run --extra mcp mypy src tests scripts
~~~

Expected：离线 pytest PASS，原 gated SKIP 原因可解释；formatter/linter/mypy 零错误。不得修改 CI、放宽 public assertions、增加 skips 或泄漏真实密钥来使门禁变绿。若最终全套后只补充不影响执行的验收记录，无须重复整套测试。

### 6.2 文档与构建

~~~bash
uv sync --locked --group docs --extra mcp
uv run --group docs --extra mcp python scripts/build_docs.py
uv build
~~~

Expected：文档入口、API 页面和本次 wheel/sdist 正常生成，模板版本占位符已替换。复用 `.github/workflows/ci.yml` 的 docs artifact 验证；不提交无关生成物。

Wheel smoke 使用任务专属目录，避免覆盖用户当前安装的 CLI/MCP。下面命令作为同一临时验证 shell 顺序运行，wheel 取当前 pyproject 版本的唯一构建产物：

~~~bash
asg_validation_dir="$(mktemp -d "$PWD/.llm-pools-validation-XXXXXX")"
asg_wheel="$(uv run --extra mcp python -c 'from pathlib import Path; import tomllib; v = tomllib.loads(Path("pyproject.toml").read_text())["project"]["version"]; wheels = list(Path("dist").glob("agent_search_gateway-" + v + "-*.whl")); assert len(wheels) == 1; print(wheels[0].resolve())')"
UV_TOOL_DIR="$asg_validation_dir/base-tools" UV_TOOL_BIN_DIR="$asg_validation_dir/base-bin" uv tool install "$asg_wheel"
"$asg_validation_dir/base-bin/agent-search-gateway" --help
"$asg_validation_dir/base-bin/agent-search-gateway" start --help
"$asg_validation_dir/base-tools/agent-search-gateway/bin/python" tests/mcp/wheel_smoke.py --mode base --bin-dir "$asg_validation_dir/base-bin"
asg_mcp_requirement="$(uv run --extra mcp python -c 'from pathlib import Path; import sys; print("agent-search-gateway[mcp] @ " + Path(sys.argv[1]).as_uri())' "$asg_wheel")"
UV_TOOL_DIR="$asg_validation_dir/mcp-tools" UV_TOOL_BIN_DIR="$asg_validation_dir/mcp-bin" uv tool install "$asg_mcp_requirement"
"$asg_validation_dir/mcp-tools/agent-search-gateway/bin/python" tests/mcp/wheel_smoke.py --mode mcp --bin-dir "$asg_validation_dir/mcp-bin"
~~~

Expected：canonical CLI/asg 与 base/MCP 安装契约通过，退出不遗留本任务 daemon/socket。只清理本次创建且已确认归属的临时目录；不操作其他工具安装或进程。若未运行 package smoke，应明确标为未运行，不能以源码 pytest 替代其结果。

### 6.3 保留现有远端检查

当前 CI 的 authoritative commands 是 `.github/workflows/ci.yml`：

- Quality：格式、ruff、mypy，以及 `uv audit --locked --preview-features audit-command`。
- Tests：Linux Python 3.11/3.12/3.13/3.14，macOS Python 3.12。
- Docs / package：文档产物、base 和 MCP wheel smoke。
- Secret scan 与最终 verify 聚合门禁。

这些检查保持不变。网络 audit 或未在本机运行的 OS/Python 矩阵按实际 CI 状态报告，不假称本地已验证；本计划不要求为编写文档触发 CI 或发布 PR。

### 6.4 完成前的范围检查与记录

- [x] 通过 LocalHost search 定向核查当前运行路径中的 global_default_llm、旧 Fetch 直接字段、固定 judge_provider 与旧 LLMStages 构造；对保留的迁移前示例/拒绝测试逐项分类。
- [x] 确认生产变更仅为第 1 节所列 7 个文件（1 个新增、6 个修改）；若额外变动有必要，附最小失败用例和理由。
- [x] 确认没有修改凭证/rate/retry/vendor 核心语义、Search fan-out、URLStore、公开错误码或 CLI/MCP schema；#75/#122 仍未实现。
- [x] 使用 show_changes 核对本任务改动；只 stage 本任务文件，执行 `git diff --cached --check`，保留其他 agent 的修改。
- [x] 实施验收记录列出每条实际命令、PASS/FAIL/SKIP、Python/依赖环境、未验证路径和阻塞；把 MockTransport 验收与真实 upstream smoke 分开。
- [x] 只提交已完成且验证过的本任务实现；未请求时不发布 PR、不推送、不处理 release 版本号。

## 7. 计划自身的验收

以下只用于本次规划交付，与上面的未来实现测试分开：

- [x] 三份已批准 spec 的要求都已在第 5.2 节映射到明确任务。
- [x] pool、stage、reservation、PreparedInput、RawT/ResultT、public_pool 与 reserved 方法名称在各任务一致。
- [x] 现有文件路径与引用已核对；计划新增文件明确标注；Task 7/8 的 fixture 清单完整。
- [x] 精确 deadline、task/gate 预算绑定、preflight 直传、最后实际失败、合法否定、fresh/cached Judge 差异均有具体断言。
- [x] 文档任务、当前 schema 迁移与完整 CI 命令齐备；未把未来测试写成已执行结果。
- [x] 本次变更只有此计划文件；已核对将单独提交的文档范围，实施未开始。

规划验收记录：完成 spec 覆盖与类型/接口审阅，并修正外层 reservation 清理范围、observer 取消归属、测试依赖顺序、底层委托签名、文本 validator 参数绑定及 fresh Judge 缺省 reason。结构检查验证 12 个任务、60 个 TDD 步骤、3 个 spec 链接、72 个文件路径引用（含 5 个明确计划新增文件）及 28 个 Bash 命令块的语法；命令块未执行。后续功能测试、真实 upstream smoke 和 CI 结果仍由实施阶段记录。

## 8. 实施记录（已完成）

2026-12-02 开始按 subagent-driven-development 严格串行执行。以下为实际实施结果，与第 7 节的规划验收分开；12 项实施任务及第 6 节本地门禁均已完成，本节随本地实现提交保存。

| Task | 状态 | 实际验收 |
|---|---|---|
| 1：可预留 LLM 调用边界 | 已完成 | pooled/credential 定向回归 87 passed；Ruff、格式、mypy src 通过。 |
| 2：两级选择、遮蔽、游标 | 已完成 | 调度与 pooled 回归 57 passed，其中新增调度测试 13 项；静态检查通过。 |
| 3：执行/校验失败切换 | 已完成 | 定向回归 144 passed；离线全套 6810 passed、28 skipped（65.58 秒）；静态检查通过。 |
| 4：可用性等待与独立预算 | 已完成 | 重构前后定向回归均为 114 passed，其中新增等待测试 19 项；两文件 Ruff、格式、mypy 通过。 |
| 5：取消与资源清理 | 已完成 | 四文件定向回归 155 passed（含 25 个取消用例），另 33 个 scheduler 用例通过；Ruff、格式、mypy 通过。修复 caller 提前提交及 observer 清理时原异常被取消遮蔽的问题。 |
| 6：真实配额与请求准备组合 | 已完成 | 六文件离线回归 233 passed；Ruff、格式、严格 mypy 通过。Search/Fetch 双向资源竞争、10 组重试/计数及独立 UTF-8/Focus 请求准备均通过；无需生产修改。 |
| 7：显式配置与 fixture 迁移 | 已完成 | 六文件定向门禁 602 passed，完整文档测试 59 passed；15 个 Python 文件 Ruff、格式、mypy 通过。全 src 仅四处旧 Runtime 参数类型错误留待 Task 8 协调切换。 |
| 8：Runtime/阶段与日志接线 | 已完成 | 八文件 103 passed，调度三文件 77 passed，相关取消/状态回归 72 passed；全套 7015 passed、28 skipped（61.08 秒）；31 文件 Ruff/格式、125 文件 mypy 通过。47 处原构造已迁移；修复四个日志/取消交付边界。 |
| 9：URL 状态与错误回归 | 已完成 | 五文件离线回归 91 passed（0.35 秒）；三改动测试文件 Ruff/格式/mypy 通过；生产无变更。同正文切换、cached/fresh 错误映射、状态恢复、singleflight 及跨 URL 配额/游标共享均通过。 |
| 10：Search/Doctor/生命周期 | 已完成 | 计划门禁 599 passed，追加调度/日志/业务门禁 878 passed；八改动文件 Ruff/格式/mypy 通过。新增 27 个参数实例证明 Search 隔离、Doctor 全引用、关闭一次及重建新 gate/cursor。另经 RED/GREEN 补齐终态失败日志回调取消时的 cancelled 事件。 |
| 11：完整迁移文档 | 已完成 | 两份真实解析迁移示例经 RED/GREEN 通过；文档/配置/Doctor 门禁 625 passed，文档构建 exit 0，测试文件 Ruff/格式/mypy 通过；版本与依赖未修改，旧语法已分类。 |
| 12：真实 Runtime/daemon 验收 | 已完成 | 新增 17 个离线端到端用例，七组真实 Runtime/daemon/socket/CLI 组合及原 transport 回归 482 passed（26.72 秒）；新测试 Ruff/格式/严格 mypy 通过；生产无变更。 |
| 最终门禁 | 已完成 | 最终全套 7079 passed、28 skipped；全目录 Ruff/格式/mypy、文档与 wheel/sdist 构建、隔离 base/MCP wheel smoke 全部通过；最终只读范围审查 No findings。 |

Tasks 1–4、Task 7 配置契约和 Task 8 Runtime/阶段接线已分别由独立只读 review-agent 复核。Task 8 审查发现的两个失败路径取消边界已通过 RED/GREEN 修复，复核后没有未解决问题；只读复核没有重复运行全套测试。上述验收使用合成凭证及 MockTransport，未调用真实 upstream。生产入口已完成新配置与共享调度器切换。所有实现、测试与文档保留在本工作树并收录到本地提交；没有推送、PR 或发布操作。Task 10 又补齐终态失败日志回调取消时的 cancelled 事件，已完成 RED/GREEN 和复核。最终范围审查 No findings。已有行为的组合回归按计划允许首次即 PASS，没有为产生 RED 而破坏已实现行为。

### 8.1 最终环境与完整日志

- 工作树：`/home/agent/agent-search-gateway/.worktrees/design-llm-provider-failover-20261130`；分支：`design-llm-provider-failover-20261130`。
- 本地全量门禁：Linux x86_64（WSL2，glibc 2.39），Python 3.12.3，uv 0.12.1；pytest 9.1.1、pytest-asyncio 1.4.0、Ruff 0.16.4、mypy 1.20.2、httpx 0.28.1、MCP SDK 2.3.0、pydantic 2.14.4、uvicorn 0.54.0。
- 隔离 wheel 环境由 `uv tool install` 创建，实际 Python 3.14.6；base 不安装 MCP SDK，MCP 环境使用 SDK 2.3.0。安装依赖按 wheel 声明解析，与工作树的 locked 测试环境分开。
- 最终日志目录：`.pytest_cache/llm-failover-final-givvme3w/`。包含 `environment.json`、`results.json`、`build-results.json`、`wheel-results.json` 及各命令完整日志；所有文件均在本工作树原地保留。

### 8.2 实际最终命令与结果

下表命令均已执行并返回 0。测试输出写入本地日志后读取摘要，避免工具显示上限中止长输出。wheel 命令中的 `$asg_validation_dir` 对应本次独立目录 `.llm-pools-validation-w_v62io1`，`$asg_wheel` 对应当前版本唯一 wheel 的绝对路径；完整 argv 保存在 `wheel-results.json`。

| 实际命令 | 结果 |
|---|---|
| `uv sync --locked --group dev --extra mcp` | PASS |
| `WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v` | PASS：7079 passed、28 skipped，pytest 59.40 秒 |
| `uv run --extra mcp ruff format --check src tests scripts` | PASS：290 files already formatted |
| `uv run --extra mcp ruff check .` | PASS：All checks passed |
| `uv run --extra mcp mypy src tests scripts` | PASS：286 source files，零错误 |
| `uv sync --locked --group docs --extra mcp` | PASS |
| `uv run --group docs --extra mcp python scripts/build_docs.py` | PASS |
| `uv build` | PASS：wheel 与 sdist 均生成，新 scheduler 模块已包含在 wheel |
| `UV_TOOL_DIR="$asg_validation_dir/base-tools" UV_TOOL_BIN_DIR="$asg_validation_dir/base-bin" uv tool install "$asg_wheel"` | PASS |
| `"$asg_validation_dir/base-bin/agent-search-gateway" --help` 与 `start --help` | 两条均 PASS |
| `"$asg_validation_dir/base-tools/agent-search-gateway/bin/python" tests/mcp/wheel_smoke.py --mode base --bin-dir "$asg_validation_dir/base-bin"` | PASS：Linux x86_64，Python 3.14.6，MCP SDK absent |
| `UV_TOOL_DIR="$asg_validation_dir/mcp-tools" UV_TOOL_BIN_DIR="$asg_validation_dir/mcp-bin" uv tool install "agent-search-gateway[mcp] @ file://$asg_wheel"` | PASS |
| `"$asg_validation_dir/mcp-bin/agent-search-gateway" --help` 与 `start --help` | 两条均 PASS |
| `"$asg_validation_dir/mcp-tools/agent-search-gateway/bin/python" tests/mcp/wheel_smoke.py --mode mcp --bin-dir "$asg_validation_dir/mcp-bin"` | PASS：Linux x86_64，Python 3.14.6，MCP SDK 2.3.0 |

另以 Python 断言核验 `site/index.html`、`site/api/agent_search_gateway.html` 均存在，首页不再含 `{{PROJECT_VERSION}}`，wheel 包含 `agent_search_gateway/scheduler/llm.py`。base/MCP smoke 的隔离解释器实际运行 canonical CLI/asg、Runtime/daemon/socket 查询及 MCP stdio 检查；验收完成后仅清理本次独立安装目录。构建产物原地保留：

- `dist/agent_search_gateway-3.3.0-py3-none-any.whl`
- `dist/agent_search_gateway-3.3.0.tar.gz`
- `site/index.html`
- `site/api/agent_search_gateway.html`

Task 12 的完整定向记录位于 `.pytest_cache/task12-acceptance-_8kclqv0/pytest-v.log`（482 passed）；最终全套也已包含新增 17 个端到端用例。

### 8.3 跳过、失败修复与未执行范围

28 个 SKIP 全部来自原有 `tests/integration/test_live_*.py`，由 `WEB_SEARCH_RUN_INTEGRATION=0` 关闭真实上游 opt-in 探测；本任务没有新增 skip 或放宽公开断言。真实 provider/upstream smoke 未执行。实际 Runtime、daemon、Unix socket、CLI 和 MCP 链路的验收使用合成凭证及 MockTransport。

Task 8 首次直接显示全量 verbose 输出曾因工具输出上限以 143 退出，随后改为本地日志捕获。首次捕获全套暴露的三个旧取消时序假设和一个旧私有字段引用已修正；对应定向回归及后续完整全套均通过。最终功能、格式、类型、文档及安装验收均通过，无遗留阻塞。

远端 CI 尚未触发；Linux Python 3.11/3.13/3.14 全套、macOS Python 3.12 全套、网络 `uv audit --locked --preview-features audit-command`、远端 Secret scan/TruffleHog 与最终 verify 聚合状态没有在本次本地交付中验证。Python 3.14.6 的 wheel smoke 不代表该版本完整 pytest 矩阵已运行。既有 CI 配置保持不变。

### 8.4 最终范围确认

最终 show_changes 状态与独立只读审查确认生产代码恰为第 1 节允许的七个文件；Web Fetch scheduler 仅有三处日志依赖身份改为 `fetch_llm.judge`。其余改动属于本计划测试/fixture、四个当前文档或配置入口及本实施记录，没有修改凭证/rate/retry/vendor 核心、Search fan-out、URLStore、公开错误码、CLI/MCP schema、`pyproject.toml`、`uv.lock` 或 CI。

定向检索确认：`global_default_llm` 与旧 Fetch 直接字段仅保留于拒绝逻辑、拒绝测试、明确迁移前示例和历史设计；`judge_provider` 剩余为测试 helper 参数；当前 `LLMStages` 构造均传入新 scheduler。README 两份完整迁移配置已由真实 resolver 验证；包版本保持 3.3.0，Unreleased 明确下次发布为 v4.0.0。#75/#122 未纳入本次实现。最终只暂存本任务清单；提交前 `git diff --cached --check` 首次发现本记录末尾多余空行，清理后再次检查通过。
