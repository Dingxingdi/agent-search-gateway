# Provider Endpoints, Agent Credentials and Doctor Implementation Plan

**Goal:** 统一 Native 端点的命名与请求契约，让 Antigravity 的多个入口共享凭据调度，并让 `doctor` 与 `start` 对同一配置和本机依赖作出一致判断。

**Architecture:** [docs/designs/architectures/20261229-provider-endpoints-doctor.md](../architectures/20261229-provider-endpoints-doctor.md)

**Error handling:** [docs/designs/error-handlings/20261229-provider-endpoints-doctor.md](../error-handlings/20261229-provider-endpoints-doctor.md)

**Testing:** [docs/designs/testings/20261229-provider-endpoints-doctor.md](../testings/20261229-provider-endpoints-doctor.md)

---

## 执行范围和顺序

沿用工作树 `design-provider-endpoints-doctor-20261229`。三份设计在 `b3041c5`，代码和行号以其父提交 `23cb5c0`（v0.29.0）为准。下文 A、E、T 分别指页首的架构、错误处理和测试稿。路径相对工作树，文件移动后按符号定位。所有复选框都是实施时的工作。

| 顺序 | 交付结果 | 依赖 |
|---|---|---|
| 1–6 | 一个校验流程，两种遇错方式，保留无效行的身份和原始下标 | 先固定旧模板及请求期望 |
| 7–12 | 两处改键、一处换主机、Context.dev 选项与响应迁移，验证所有绑定 | 使用 2–5 的迁移诊断和引用抑制 |
| 13–20 | 先拆开输入准备和单次进程执行，再接入共享池与新配置，验证切换和回收 | 先用单成员跑通旧入口，再一次切换对外语法 |
| 21–26 | 共用本地依赖准备，区分磁盘预检、实际装配和运行清单，补齐报告 | 依赖校验结果及 Agent 成员类型 |
| 27–32 | 模板、安装、使用说明、端到端与验收证据 | 在新配置和真实调用路径稳定后收口 |

仅手动迁移配置。不要改写用户文件、发布包、改版本、增加旧端点别名或增加请求级选账号、模型、命令的参数。适配器决定请求 URL。保留 `provider + instance`、CLI 与 MCP 业务协议、缓存和原有收费选项。每次切换契约都在同一变更中更新被它直接影响的正向样例和断言，历史记录与负例保持原意。

## 开始前的基线

- [ ] 在指定工作树核实分支和设计提交，记录环境与初始失败。先用锁定的开发依赖安装本树的可执行入口，确保子进程能在当前解释器旁找到 `asg`。用临时 HOME、工作目录、Unix 套接字、合成密钥、可控 PATH 和 MockTransport 隔离测试，只回收本测试拥有的文件和进程。

```bash
git branch --show-current
git log -3 --oneline
export WEB_SEARCH_RUN_INTEGRATION=0 ASG_RUN_INSTALLATION_SMOKE=0
uv sync --locked --all-groups --extra mcp
uv run --locked --extra mcp pytest -q tests/providers/test_registry.py tests/doctor tests/runtime/test_agent_runtime_assembly.py tests/runtime/test_credential_pool.py tests/daemon/test_agent_shutdown.py tests/providers/agent tests/acceptance/test_nimble_context_valyu.py tests/acceptance/test_zenrows_decodo.py tests/unit/test_config_agent.py tests/acceptance/test_agent_search_workflows.py tests/status
uv run --locked --extra mcp pytest -q
```

设计时定向基线为 1,036 项通过。全量离线应无失败，记录跳过原因。后续以契约和实际结果判断，不锁死测试个数。

- [ ] 对照 `config.example.toml`、`config.youcom-free.fragment.toml` 和 `tests/support/template_config.py` 留存独立期望。用下面的只读观察核对，凭据只核对引用、非秘密设置和相对顺序。将缺少的预期手写入测试数据，严禁从待测目录或新模板自动推导，CI 无须检出历史提交。

```bash
uv run --locked --extra mcp python - <<'PY'
from collections import Counter
from pathlib import Path
from agent_search_gateway.config import load_toml, resolve_config
from agent_search_gateway.providers.native.registry import builtin_definitions
from tests.support.template_config import stub_environment
data = load_toml(Path("config.example.toml"))
catalog = builtin_definitions()
cfg = resolve_config(data, catalog, stub_environment(data))
rows = [i for p in cfg.providers for i in p.instances]
print(len(catalog), sum(len(p.endpoints) for p in catalog.values()),
      sum(len(e.bindings) for p in catalog.values() for e in p.endpoints.values()))
print(len(rows), Counter((i.interface, i.enabled) for i in rows))
print([(i.key.provider, i.key.instance, i.endpoint, i.order) for i in rows])
print(cfg.fetch_order, cfg.fetch_llm)
PY
```

| 观察对象 | 基线与保持条件 |
|---|---|
| Native 全集 | 40 家、65 个提供商内唯一键、68 个绑定。Web 32、Academic 9、Fetch 26、Resolve 1 |
| 主模板 | 38 家 Native 的 64 个实例，加 openai_main 两个和 Antigravity 一个。总计 67，启用 35，禁用 32 |
| 按接口启用 / 禁用 | Web 17 / 15，Academic 6 / 3，Fetch 11 / 13，Resolve 0 / 1，Processing 1 / 0。公开清单 34 项 |
| 允许差异 | ZenRows 两行改为 fetch，Context.dev 一行改为 search、搜索参数改为 limit，Nimble 官方主机更新，Agent 六项转移及等价默认策略，模板顺序与配套文字调整 |
| 不变项 | 每家实例名及顺序、启用状态、代理、模型、凭据次序、配额、其他默认参数、Fetch 展开顺序及四个处理阶段。单独核对可选块 |

## 文件与接口约定

下列新增名称用于统一各任务的实现与测试。它们都是内部类型，配置检查和本地资源准备分两步执行。

| 文件 | 职责与边界 |
|---|---|
| `src/agent_search_gateway/config/diagnostics.py` | `ConfigIssue`、`Validation` 和局部校验状态。只保存安全原因、路径、规则与必要的关联位置，不依赖 CLI 或 runtime |
| `src/agent_search_gateway/config/resolve.py` | `resolve_config(data, catalog, environ) -> ResolvedConfig` 与 `collect_config(data, catalog, environ) -> ValidationResult` 共用一个遍历。后者包含 `issues`、`config: ResolvedConfig \| None`、`targets: DependencyTargets`、`notes`，无效局部不得交给装配 |
| `src/agent_search_gateway/config/connections.py` | `ResolvedProvider.kind` 决定同一个 `credentials` 序列的成员类型。保持 HTTP 的 `ResolvedCredential`，新增冻结的 `AgentCredential`。共用提供商级策略，不为 Agent 伪造密钥或配额身份 |
| `src/agent_search_gateway/runtime/preflight.py` | `prepare_local(targets, environ, cwd, validation)` 在启用路径上准备 `PreparedDependencies`。输入描述 `DependencyTargets` 属于配置层。局部检查只产出问题，有效启动才消费已准备的入口和 TLS 上下文 |
| `src/agent_search_gateway/runtime/resources.py`、`src/agent_search_gateway/providers/agent/runner.py` | 前者构造 `CredentialPool[AgentLaunch]`，后者定义成员载荷和 `AntigravityRunner`。命令按凭据取，模型按实例取，等待预算按一次实例调用取 |
| `src/agent_search_gateway/providers/agent/antigravity_cli.py` | `prepare_agent_input` 产出 `PreparedInput`，`run_antigravity` 负责一次启动、终态和清理。不可继续时由内部 `AgentCleanupError` 离开池 |
| `src/agent_search_gateway/doctor/checks.py`、`src/agent_search_gateway/doctor/report.py` | `run_doctor` 构建一次完整报告，`render_doctor(report, stream, *, verbose=False)` 只负责显示。启动与状态查询不使用渲染器 |

## 验收定位

| 要核实的问题 | 对应任务 | 判断依据 |
|---|---|---|
| 用户按提示手动迁移后，原来的选择器是否可用 | 7–10、26–29 | 旧键有精确诊断，实例和引用不变，新请求到达预期位置 |
| 哪些故障允许切换成员 | 13–20、29 | 启动计数、已试集合、票据归属、等待预算、回收结果与外层处理决定 |
| 两个本机命令为何可能有不同结果 | 1–6、21–26 | 共享首错一致。目录和健康请求由 doctor 补充，套接字和运行时装配由 start 负责 |
| 旧服务是否已应用新配置 | 26、29 | 修改磁盘前后和重启后的实际 CLI、MCP 清单 |
| 如何证明没有误改无关接口或泄漏私有信息 | 11–12、27、30–32 | 独立的绑定矩阵、备用传输、配置投影、哨兵值和上游请求观察记录 |

## 实施约定

每项先写所列的一个测试。扩展用例逐个重复五步，先观察预期的业务断言失败。导入失败、收集失败、缺少命令或测试自身错误都要先修正。新接口优先通过已有入口观察。已有行为直接作为回归保留，对测试工具的增强用故意损坏的输入验证其确实能识别差异。不要改坏生产代码制造红灯。每次绿灯后只整理本项，复跑并按明确路径提交。下文伪代码描述领域规则，沿用现有公开签名与错误码。

### Task 1: 让两个入口只读一次并区分文件错误（A §5.1–2，E §2.1）

**Files:**

- Modify: `src/agent_search_gateway/config/loader.py:53-61`、`src/agent_search_gateway/doctor/checks.py:64-88`
- Test: `tests/doctor/test_config.py`、`tests/doctor/test_filesystem.py`
- Read: `src/agent_search_gateway/daemon/server.py:245-267`

- [ ] **Step 1: 写一个失败测试**

在 `tests/doctor/test_config.py` 写 `test_missing_file_has_the_same_safe_reason_at_both_entries`。给 `RuntimePaths.from_home(tmp_path)` 留出空配置路径，运行 `run_doctor` 与 `ForegroundDaemon.start`。对比首个共享原因、`CONFIG_ERROR` 和三次目录探针。随后逐项换成拒绝读取、重复键、截断 TOML、非法 UTF-8 及深嵌套，文件含合成私密标记。用文件打开边界模拟权限失败。

- [ ] **Step 2: 核对失败原因**

```bash
uv run --locked --extra mcp pytest -q tests/doctor/test_config.py::test_missing_file_has_the_same_safe_reason_at_both_entries -v
```

预期测试失败。启动端只返回 `failed to load config`，doctor 另做 exists 判断，两者无法区分同一组错误。

- [ ] **Step 3: 实现最小改动**

```text
load_toml 对路径 open("rb") 一次，交给 tomllib.load
分别记录不存在、读取失败、解码或 TOML 解析失败
只取解析器可用的数值行列，离开异常处理块后再抛安全 ConfigFailure
doctor 捕获同一原因，跳过依赖 TOML 的工作，仍逐一检查三个目录
保留 start 的目录和套接字所有权先决检查
```

- [ ] **Step 4: 验证目标行为和回归**

```bash
uv run --locked --extra mcp pytest -q tests/doctor/test_config.py::test_missing_file_has_the_same_safe_reason_at_both_entries -v &&
uv run --locked --extra mcp pytest -q tests/doctor/test_config.py tests/doctor/test_filesystem.py tests/daemon/test_daemon_shutdown.py &&
uv run --locked --extra mcp pytest -q
```

文件失败原因一致，既无解析器原文、异常链泄漏，也无客户端、健康请求、进程或监听套接字。定向与全量离线测试均无失败。

- [ ] **Step 5: 绿灯后整理**

删除重复的存在性预查，保留命令层各自的前缀。复跑 `uv run --locked --extra mcp pytest -q`，预期仍无失败。

### Task 2: 统一首错与汇总，严格校验全局字段（A §3.4，E §2）

**Files:**

- Create: `src/agent_search_gateway/config/diagnostics.py`、`tests/doctor/test_validation_parity.py`
- Modify: `src/agent_search_gateway/config/resolve.py:15-38`、`src/agent_search_gateway/config/loader.py:18-51`、`src/agent_search_gateway/config/validation.py:52-116`
- Modify: `src/agent_search_gateway/config/migration.py:49-62`、`src/agent_search_gateway/doctor/checks.py:64-88`
- Test: `tests/doctor/test_validation_parity.py`、`tests/doctor/test_config.py`、`tests/unit/test_input_limits.py`
- Test: `tests/unit/test_retry.py`
- Read: `tests/support/instance_config.py:30-130`、`src/agent_search_gateway/errors.py`

- [ ] **Step 1: 写一个失败测试**

在 `tests/doctor/test_validation_parity.py` 写 `test_retry_typo_never_falls_back_to_defaults`。从 `tests/support/instance_config.py` 的 `EXAMPLE_TOML` 和 `EXAMPLE_ENV` 出发，加拼错的 `retry.request_timout_seconds` 和独立错误 `input_limits.agent_prompt_bytes = false`。比较两个命令得到的第一条原因，断言 doctor 还含后一条，反向验证省略字段时的默认值。再测未知根表、旧根、错误父类型、多个非法数字和不同插入顺序。

- [ ] **Step 2: 核对失败原因**

```bash
uv run --locked --extra mcp pytest -q tests/doctor/test_validation_parity.py::test_retry_typo_never_falls_back_to_defaults -v
```

预期测试失败。旧解析器忽略 retry 拼写错误，doctor 只有一条 input_limits 失败。

- [ ] **Step 3: 实现最小改动**

```text
ConfigIssue(path, rule, reason, related=None, hint=None) 只持有可安全展示的字段
按规则和原始位置去重，未知键用内部序号区分，展示所属表和允许键
Validation（本次校验的问题收集器）以 first 或 collect 模式接收同一个 issue
first 立即抛 ConfigFailure(CONFIG_ERROR, issue 安全文本)，collect 按序保留
共享遍历依次执行迁移、根及全局字段、声明、激活、引用、凭据
根仅允许 providers、input_limits、fetch、fetch_llm、retry
retry 只接受 max_attempts、base_delay_seconds、max_delay_seconds、request_timeout_seconds
省略时默认依次为 3、0.25、2.0、30.0，输入字节上限为 131072、98304
复用正整数与有限正数工具，拒绝 bool、零、负数、NaN、无穷及不可转换的大值
只在父表有效时检查兄弟字段，无效值不参与构造，不用默认值顶替
resolve_config(data,catalog,environ) 走 first，保持返回 ResolvedConfig
collect_config(data,catalog,environ) 返回 ValidationResult(issues, config, targets, notes)
配置错误时 config 为 None。后续任务按需加入 targets（本地依赖）与 notes（安全展示信息）
doctor 读一次后调用 collect_config，逐条转 DoctorCheck，意外异常交命令边界
```

- [ ] **Step 4: 验证目标行为和回归**

```bash
uv run --locked --extra mcp pytest -q tests/doctor/test_validation_parity.py::test_retry_typo_never_falls_back_to_defaults -v &&
uv run --locked --extra mcp pytest -q tests/doctor/test_validation_parity.py tests/doctor/test_config.py tests/unit/test_input_limits.py tests/unit/test_retry.py &&
uv run --locked --extra mcp pytest -q
```

首错稳定，两个独立字段各报一次，未知键和原值均不回显。原有多旧根提示保留有用的修正信息。定向与全量离线测试均无失败。

- [ ] **Step 5: 绿灯后整理**

步骤 3 同步更新 `test_doctor_resolves_config_once_and_passes_enabled_target`，核实一次读取和一次校验遍历。保留叶函数的首错调用形式，不循环删坏行重跑。复跑 `uv run --locked --extra mcp pytest -q`，预期仍无失败。

### Task 3: 逐行保留声明身份和独立错误（A §3.4，E §2.2）

**Files:**

- Modify: `src/agent_search_gateway/config/diagnostics.py`、`src/agent_search_gateway/config/declarations.py:177-412`、`src/agent_search_gateway/config/migration.py:64-196`
- Modify: `src/agent_search_gateway/config/validation.py:72-99`、`src/agent_search_gateway/config/resolve.py:23-38`
- Test: `tests/doctor/test_validation_parity.py`、`tests/unit/test_unified_provider_config.py`、`tests/unit/test_instance_order.py`
- Test: `tests/providers/test_registry.py`
- Read: `src/agent_search_gateway/contracts/options.py:129-174`、`src/agent_search_gateway/providers/llm/options.py`

- [ ] **Step 1: 写一个失败测试**

在 `tests/doctor/test_validation_parity.py` 写 `test_invalid_row_does_not_renumber_later_instances`。同一数组放入非表元素、命名明确但 endpoint 错的行，以及与第二行重名且 enabled 类型错的禁用候选。再加另一家协议组合非法的 LLM。检查 `[0]` 只报父节点，`[1]`、`[2]` 不移位，重名同时标明首次路径。分别覆盖空名字、保留名、错位策略、未知接口及过大或受保护的 `extra_body`。

- [ ] **Step 2: 核对失败原因**

```bash
uv run --locked --extra mcp pytest -q tests/doctor/test_validation_parity.py::test_invalid_row_does_not_renumber_later_instances -v
```

预期测试失败。现有生成器遇到第一条坏行即中断，后续错误、关联路径或索引缺失。

- [ ] **Step 3: 实现最小改动**

```text
按 TOML 声明顺序 enumerate，迁移扫描先于常规字段检查，已命中的位置标为已解释
记录路径、原始 order、可知的 InstanceKey(provider, name)、enabled、interface 及各自有效性
父节点非表则停止下钻，名称、开关、接口、层级和独立的类型仍各自校验
先登记有效名称再查重，禁用行也占名，重复身份标为无效，集合派生的键稳定排序，未知字段绝不把原始键拼到路径里
Native 查定义及绑定，错误区分 endpoint 与 interface 并列出允许项
LLM 校验 protocol/endpoint 和显式选项，Agent 仅接受公共接口及可选安全 model
声明时校验已提供的扩展值、大小和类型，激活时才检查必需模型和默认参数
有效行产生 ResolvedInstance，无效行只留在本轮事实索引，不能混入 ResolvedConfig
```

- [ ] **Step 4: 验证目标行为和回归**

```bash
uv run --locked --extra mcp pytest -q tests/doctor/test_validation_parity.py::test_invalid_row_does_not_renumber_later_instances -v &&
uv run --locked --extra mcp pytest -q tests/doctor/test_validation_parity.py tests/unit/test_unified_provider_config.py tests/unit/test_instance_order.py tests/providers/test_registry.py &&
uv run --locked --extra mcp pytest -q
```

两条声明的独立问题同时可见，不生成虚构名称。禁用行无需环境值，未指定 enabled 仍为 true。定向与全量离线测试均无失败。

- [ ] **Step 5: 绿灯后整理**

将 `parse_declarations` 的原首错入口和汇总遍历指向同一套行校验函数。区分未声明、已声明无效和已验证三种状态。复跑 `uv run --locked --extra mcp pytest -q`，预期仍无失败。

### Task 4: 隔离 Fetch 引用与处理池的连带错误（A §§3.4、5.4，E §2.2）

**Files:**

- Modify: `src/agent_search_gateway/config/references.py:13-154`、`src/agent_search_gateway/config/resolve.py:23-38`、`src/agent_search_gateway/config/diagnostics.py`
- Modify: `src/agent_search_gateway/config/migration.py:30-46`
- Test: `tests/doctor/test_validation_parity.py`、`tests/unit/test_processing_references.py`、`tests/unit/test_instance_order.py`
- Read: `src/agent_search_gateway/runtime/bindings.py:74-114`

- [ ] **Step 1: 写一个失败测试**

在 `tests/doctor/test_validation_parity.py` 写 `test_invalid_identity_suppresses_only_its_dependent_reference`。使 `tavily.basic` 端点错误，在 `fetch.order` 引用它并另写一个确定不存在的名字。共享池引用无效，同时 `fetch_llm.safety.provider_strategy` 拼错。检查后一引用及阶段字段仍失败，不产生 basic 不存在或四条缺池错误。另测重叠、禁用实例、错误表及引用键。

- [ ] **Step 2: 核对失败原因**

```bash
uv run --locked --extra mcp pytest -q tests/doctor/test_validation_parity.py::test_invalid_identity_suppresses_only_its_dependent_reference -v
```

预期测试失败。声明失败使整个引用阶段被跳过，或过滤行以后报出了衍生错误。

- [ ] **Step 3: 实现最小改动**

```text
复用声明事实索引，将引用解析为有效、已知无效或确定缺失
组按原 Fetch 能力展开，保留合法空组，精确引用须命中启用的 fetch
分别记录组重复、精确重复和展开重叠的两个原位置，末尾补未列的启用项
公共池和四个阶段独立校验 provider_strategy、providers、条目形状和重复
仅接收启用的 LLM processing，任一错误引用均使该池无效，不能靠另一池掩盖
依次检查 judge、safety、content_clean、focus_summary
仅当专属池和公共池都已知且都为空时，指出阶段和 fetch_llm.providers
共享池错误不扩散到四个阶段，有效时保留各池 keys、策略和优先级
```

- [ ] **Step 4: 验证目标行为和回归**

```bash
uv run --locked --extra mcp pytest -q tests/doctor/test_validation_parity.py::test_invalid_identity_suppresses_only_its_dependent_reference -v &&
uv run --locked --extra mcp pytest -q tests/doctor/test_validation_parity.py tests/unit/test_processing_references.py tests/unit/test_instance_order.py tests/scheduler/test_llm.py &&
uv run --locked --extra mcp pytest -q
```

根因、独立错误和声明顺序均正确。逐阶段移除最后候选时只提示实际缺失阶段，无 Fetch 来源也检查。定向与全量离线测试均无失败。

- [ ] **Step 5: 绿灯后整理**

抽取两种引用共用的精确身份解析，保留组引用与处理候选各自的限制。复跑 `uv run --locked --extra mcp pytest -q`，预期仍无失败。

### Task 5: 按原下标绑定所有 HTTP 成员（A §3.4，E §§2–3）

**Files:**

- Modify: `src/agent_search_gateway/config/connections.py:63-399`、`src/agent_search_gateway/config/validation.py:117-153`、`src/agent_search_gateway/config/resolve.py:23-38`
- Modify: `src/agent_search_gateway/config/diagnostics.py`
- Test: `tests/doctor/test_validation_parity.py`、`tests/doctor/test_credential_limits.py`、`tests/unit/test_quota_identity.py`
- Test: `tests/unit/test_config_provider_options.py`
- Read: `src/agent_search_gateway/credentials/quota.py`

- [ ] **Step 1: 写一个失败测试**

在 `tests/doctor/test_validation_parity.py` 写 `test_independent_member_failures_keep_their_declared_indices`。给启用的 Native 提供商加三条凭据，第一条非表，第二条缺必需环境变量且窗口请求数为 bool，第三条 URL 无效。另一家加无效联系邮箱引用。按索引核对完整失败集。再测空值、匿名、禁用、同密钥不同限额、同一服务不同别名和第二条成员与实例参数冲突。

- [ ] **Step 2: 核对失败原因**

```bash
uv run --locked --extra mcp pytest -q tests/doctor/test_validation_parity.py::test_independent_member_failures_keep_their_declared_indices -v
```

预期测试失败。首个坏成员截断后续字段，或过滤后丢掉第三条的 `credentials[2]` 路径。

- [ ] **Step 3: 实现最小改动**

```text
按声明顺序扫描提供商策略、代理、凭据列表及每个成员的已声明字段
先验证表、字段位置、URL、引用名、并发、间隔、每个 requests/period_seconds
缺省限流维度不设上限，禁用时只做结构、显式值和可确定的传输检查
启用时凭据非空，按注册表 authentication/contact 解析每个必需值，显式引用也须可用
对可验证的每对实例与成员执行工厂、默认参数、地址查询键和传输规则
QuotaIndex 在整次绑定中共享，沿用密钥、规范化 open_websearch 地址及匿名服务的身份
仅将有效策略和身份交给配额匹配，保留冲突双方路径，始终退出 QuotaIndex 上下文
在 config/resolve.py 定义 DependencyTargets，收集已确定启用的直连和环境代理方式，不导出半成品资源
```

- [ ] **Step 4: 验证目标行为和回归**

```bash
uv run --locked --extra mcp pytest -q tests/doctor/test_validation_parity.py::test_independent_member_failures_keep_their_declared_indices -v &&
uv run --locked --extra mcp pytest -q tests/doctor/test_validation_parity.py tests/unit/test_quota_identity.py tests/unit/test_config_provider_options.py tests/doctor/test_credential_limits.py tests/runtime/test_optional_credentials.py &&
uv run --locked --extra mcp pytest -q
```

每个独立故障按来源出现一次，错误与成员下标一致，禁用提供商无需实际密钥或邮箱。定向与全量离线测试均无失败。

- [ ] **Step 5: 绿灯后整理**

把成员结构检查和激活时的值绑定区分开。沿用 `SecretValue` 和 `can_display_env_name`，不在问题对象中保存原始值。复跑 `uv run --locked --extra mcp pytest -q`，预期仍无失败。

### Task 6: 完整配置至少启用一个公开实例（A §3.4，T §§2、4）

**Files:**

- Modify: `src/agent_search_gateway/config/resolve.py:23-38`、`src/agent_search_gateway/config/declarations.py:297-308`、`tests/doctor/_support.py`
- Modify: `tests/support/native_config.py`、`tests/support/live_config.py:66-124`、`tests/support/instance_config.py:11-27`
- Modify: `tests/providers/test_registry.py:1002-1053`
- Test: `tests/unit/test_processing_references.py`、`tests/unit/test_unified_provider_config.py`、`tests/unit/test_config_llm.py`
- Test: `tests/unit/test_config_agent.py`、`tests/unit/test_live_config.py`、`tests/doctor/test_config.py`
- Test: `tests/runtime/test_academic_runtime_assembly.py`、`tests/integration/test_live_mixed_instance_protocols.py`、`tests/runtime/test_unified_provider_pools.py`
- Test: `tests/unit/test_config_academic_providers.py`、`tests/unit/test_input_limits.py`
- Read: `src/agent_search_gateway/contracts/instances.py:19-30`、`tests/support/mixed_llm.py:61-81`

- [ ] **Step 1: 写一个失败测试**

在 `tests/unit/test_processing_references.py` 写 `test_internal_roles_alone_are_not_a_startable_gateway`。先用 `PROCESSOR_TOML + PUBLIC_POOL_TOML` 和合成环境调用 `resolve_config`，断言失败。再覆盖空提供商、仅 resolve、两种内部用途、全禁用、公开能力尚无法判断、仅 Web、仅 Academic、仅 Fetch 及双 OA。三个合法样本均配有效处理池。

- [ ] **Step 2: 核对失败原因**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_processing_references.py::test_internal_roles_alone_are_not_a_startable_gateway -v
```

预期测试失败。当前 `test_internal_only_configuration_preserves_settings_and_declaration_order` 明确允许纯内部配置。

- [ ] **Step 3: 实现最小改动**

```text
在共享的完整解析激活阶段用 PUBLIC_INTERFACES 判断，保留单独 parse_declarations 的局部用途
没有已启用公开行且事实可判定时报告条件，未知行可能改变结论时只保留其根因
启用 resolve 超过一个时指出冲突双方，处理池校验仍独立进行
把旧内部快照测试拆成拒绝纯内部、合法公开行下保序与不可变两条
只测声明或绑定的样例直接调用相应叶入口，完整启动样例显式增加一个合成公开行
doctor 基础配置沿用同一 LLM 凭据增加唯一名称的 web 行，不与测试追加的 web 重名，修正清单和调用计数
Unpaywall 矩阵及纯 processing 传输测试单独组装最小有效测试夹具
只为测试内部用途的完整启动样例显式声明一个不调用的同池公开实例，明确断言额外业务发送为零
混合协议实测助手保留两条被选 processing 的原顺序与凭据，仅在内存中补足能力
检查精确解构、请求观察器及 live_config 对处理器行数的假设，不触碰私有配置
```

- [ ] **Step 4: 验证目标行为和回归**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_processing_references.py::test_internal_roles_alone_are_not_a_startable_gateway -v &&
uv run --locked --extra mcp pytest -q tests/unit/test_processing_references.py tests/unit/test_unified_provider_config.py tests/unit/test_config_llm.py tests/unit/test_config_agent.py tests/unit/test_live_config.py tests/providers/test_registry.py tests/doctor tests/runtime &&
uv run --locked --extra mcp pytest -q
```

无公开能力无法启动，三种单用途均能启动。原 68 项矩阵仍包含独立的 Unpaywall 请求，处理专用探针未增加真实发送。定向与全量离线测试均无失败。

- [ ] **Step 5: 绿灯后整理**

移除旧用例对纯内部网关有效的暗含假设。避免全局夹具自动给故意不合法的配置补齐业务行。复跑 `uv run --locked --extra mcp pytest -q`，预期仍无失败。

### Task 7: 迁移 ZenRows 的双接口键（A §3.1，E §3.1）

**Files:**

- Rename: `src/agent_search_gateway/providers/native/zenrows/scrape.py`
- Create: `src/agent_search_gateway/providers/native/zenrows/fetch.py`、`tests/unit/test_endpoint_migrations.py`
- Modify: `src/agent_search_gateway/providers/native/zenrows/__init__.py:1-37`、`src/agent_search_gateway/config/migration.py:125-157`、`config.example.toml:284-309`
- Modify: `tests/support/endpoint_cases.py:31`、`tests/support/provider_option_cases.py:597-628`、`tests/support/provider_option_examples.py:43-44`
- Modify: `tests/support/search_input_cases.py:88`、`tests/runtime/test_runtime_assembly.py:66`、`tests/runtime/test_runtime_assembly.py:2242`
- Test: `tests/unit/test_endpoint_migrations.py`、`tests/providers/test_registry.py`、`tests/providers/test_provider_options.py`
- Test: `tests/providers/test_search_input_matrix.py`、`tests/providers/web/test_zenrows.py`、`tests/providers/web/test_zenrows_decodo_redaction.py`
- Test: `tests/providers/web/test_search_result_tolerance.py`、`tests/unit/test_config_provider_options.py`、`tests/unit/test_config_web_providers.py`
- Test: `tests/acceptance/test_zenrows_decodo.py`、`tests/acceptance/test_search_cost_arxiv_proxy_cli.py`、`tests/acceptance/test_provider_options.py`
- Test: `tests/docs/test_documented_config.py`
- Docs: `README.md:737-759`、`README.md:1384-1399`、`README.md:1477`
- Docs: `docs/public-interface.md:402-417`、`docs/provider-rate-limits.md:89-90`

- [ ] **Step 1: 写一个失败测试**

在 `tests/unit/test_endpoint_migrations.py` 写 `test_disabled_zenrows_scrape_points_to_fetch_without_alias`。在有效网关中给 ZenRows 第二条禁用实例填旧键，断言 `providers.zenrows.instances[1].endpoint` 及目标 `fetch`。改正后启用 Web 和 Fetch，各用真实适配器发送一次。保留 Decodo、Firecrawl 的 scrape 对照。

- [ ] **Step 2: 核对失败原因**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_endpoint_migrations.py::test_disabled_zenrows_scrape_points_to_fetch_without_alias -v
```

预期测试失败。旧键仍通过，新键尚未注册。先跑断言，再迁移模块和测试导入。

- [ ] **Step 3: 实现最小改动**

```text
迁移扫描精确匹配 zenrows 的 instances[i].endpoint = scrape，给出 fetch 并标记原行
移动模块及导入、测试补丁目标，保留 ZenRowsSearch 和 ZenRowsFetch，内部共用基类按新模块语义命名，移除旧模块
DEFINITION 只有 fetch，默认 fetch，bindings 为 web、fetch，保留原 transport_kind
模板、示例及正向 TOML 两行只改 endpoint，名称、开关、查询保护与计费选项不变
Web GET /v1/ 携带已编码 Google 搜索 URL 和 extract=auto
Fetch GET /v1/ 携带目标 URL 和 response_type=markdown，默认都不添加 mode
更新范围限定在 ZenRows。共享辅助函数为 Decodo 继续传 search 与 scrape
```

- [ ] **Step 4: 验证目标行为和回归**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_endpoint_migrations.py::test_disabled_zenrows_scrape_points_to_fetch_without_alias -v &&
uv run --locked --extra mcp pytest -q tests/unit/test_endpoint_migrations.py tests/providers/test_registry.py tests/providers/web/test_zenrows.py tests/unit/test_config_provider_options.py tests/acceptance/test_zenrows_decodo.py tests/acceptance/test_provider_options.py tests/docs tests/unit/test_package_layout.py &&
uv run --locked --extra mcp pytest -q
```

两种用途各一次且分别返回搜索命中和 Markdown。手动参数与 mode 冲突、固定查询冲突、日志 endpoint 以及隐私断言通过。定向与全量离线测试均无失败。

- [ ] **Step 5: 绿灯后整理**

检查旧导入、补丁字符串和 `_ZENROWS_CONFIG` 的两行。保留新键配不支持接口的负例以继续测试接口错误。复跑 `uv run --locked --extra mcp pytest -q`，预期仍无失败。

### Task 8: 切换 Context.dev Search 并保留选择器（A §§3.1、6）

**Files:**

- Rename: `src/agent_search_gateway/providers/native/context_dev/web_search.py`
- Create: `src/agent_search_gateway/providers/native/context_dev/search.py`
- Modify: `src/agent_search_gateway/providers/native/context_dev/__init__.py:11-29`、`src/agent_search_gateway/config/migration.py:125-157`、`config.example.toml:603-624`
- Modify: `tests/support/endpoint_cases.py:72`、`tests/support/template_config.py:89-124`、`tests/support/provider_option_cases.py:1270-1294`
- Modify: `tests/support/provider_option_examples.py:71`、`tests/support/provider_default_cases.py:54`、`tests/support/search_input_cases.py:130`
- Modify: `tests/fixtures/providers/context_dev/search.json`、`tests/integration/_live_nimble_context_valyu.py:67-222`
- Test: `tests/providers/web/test_context_dev.py`、`tests/unit/test_endpoint_migrations.py`、`tests/providers/test_registry.py`
- Test: `tests/providers/test_provider_response_decoding.py`、`tests/acceptance/test_nimble_context_valyu.py`、`tests/acceptance/test_search_cost_arxiv_proxy_cli.py`
- Test: `tests/runtime/test_new_web_runtime_assembly.py`、`tests/docs/test_documented_config.py`、`tests/unit/test_live_nimble_context_valyu_validation.py`
- Docs: `README.md:771`、`README.md:1291-1304`、`docs/public-interface.md:383-385`
- Docs: `docs/provider-rate-limits.md:44`、`docs/provider-rate-limits.md:109`
- Read: `src/agent_search_gateway/providers/native/context_dev/common.py`、`src/agent_search_gateway/providers/native/context_dev/web_scrape.py`、`src/agent_search_gateway/providers/native/web_common.py`

- [ ] **Step 1: 写一个失败测试**

在 `tests/providers/web/test_context_dev.py` 写 `test_search_posts_to_v1_search_with_the_original_selector`。从模板选 `InstanceKey("context_dev", "web_search")`，开启兄弟抓取行，合成 Bearer 密钥并用 MockTransport 记录一次明确搜索的请求及 `KeywordSearchHit`。先断言新路径，再断言 bound.resolved.endpoint 为 `search`。按目标 Search 接口的成功及业务错误样例固定脱敏夹具，核对结果数组、标题、URL 与摘要来源，避免只改旧样本的路径。测试夹具中写清样例出处和字段映射。

- [ ] **Step 2: 核对失败原因**

```bash
uv run --locked --extra mcp pytest -q tests/providers/web/test_context_dev.py::test_search_posts_to_v1_search_with_the_original_selector -v
```

预期测试失败。旧路径为 `/v1/web/search`，配置和模板助手还把实例名称等同于 endpoint。

- [ ] **Step 3: 实现最小改动**

```text
移动模块为 search.py，同步 DEFINITION、导入和测试中的 monkeypatch 目标，保留 prefer_question
旧 endpoint 的迁移提示只要求把值改成 search，保留 name = web_search
expected_template_instances 和文档 _v9_request_options 显式保留名称 web_search，独立的 web_scrape 保持不变
保持 1 至 500 字符的查询保护、Bearer 和 stage=search，向基址前缀追加 /v1/search
compose_parameters 只注入 query，未配置 limit 时不发该键
先核实新操作的公开成功和失败样例，固定实际字段投影，不预设旧 description 一定存在
按目标样本解码有效、空、部分损坏、业务失败和非法信封，向 keyword_hits_from_results 映射元数据
诊断与解析器使用同一成功和失败判据，摘要写入 snippet，不把正文塞入搜索缓存
调整 _SEARCH、_instances、_search_result、Probe.response，保持 _instance 返回 web_search
把当前示例及正向参数改为 limit，独立保留 Exa 等提供商的 numResults
认证失败、404、超时或解码失败只允许既有策略访问目标路径，绝不回退
```

- [ ] **Step 4: 验证目标行为和回归**

```bash
uv run --locked --extra mcp pytest -q tests/providers/web/test_context_dev.py::test_search_posts_to_v1_search_with_the_original_selector -v &&
uv run --locked --extra mcp pytest -q tests/providers/web/test_context_dev.py tests/providers/test_registry.py tests/providers/test_provider_response_decoding.py tests/runtime/test_provider_defaults.py tests/acceptance/test_nimble_context_valyu.py tests/unit/test_live_nimble_context_valyu_validation.py tests/docs tests/unit/test_package_layout.py &&
uv run --locked --extra mcp pytest -q
```

选中旧实例名时访问 `POST https://api.context.dev/v1/search`，兄弟抓取仍访问 `/v1/web/scrape`，旧搜索路径零次。自定义前缀只拼一次。定向与全量离线测试均无失败。

- [ ] **Step 5: 绿灯后整理**

让独立样例覆盖真实解析器和观察器。不要让探针调用被测解析函数来证明它自己正确。复跑 `uv run --locked --extra mcp pytest -q`，预期仍无失败。

### Task 9: 在默认值及请求覆盖中拒绝旧选项（E §3.1，T §2.2）

**Files:**

- Modify: `src/agent_search_gateway/providers/native/context_dev/search.py`、`src/agent_search_gateway/config/migration.py:125-196`、`src/agent_search_gateway/config/declarations.py:119-126`
- Test: `tests/unit/test_endpoint_migrations.py`、`tests/unit/test_config_provider_options.py`、`tests/providers/test_provider_options.py`
- Test: `tests/orchestrators/test_provider_options.py`、`tests/acceptance/test_provider_options.py`、`tests/providers/web/test_exa.py`
- Read: `src/agent_search_gateway/contracts/options.py:337-426`、`src/agent_search_gateway/search/plan.py:78-158`、`src/agent_search_gateway/providers/native/exa/contents.py`

- [ ] **Step 1: 写一个失败测试**

在 `tests/unit/test_endpoint_migrations.py` 写 `test_context_search_reports_both_removed_fields_on_one_disabled_row`。将禁用行的 `endpoint` 还原成 `web_search`，同时填 `extra_body.numResults` 和 `limit`。doctor 应列两处明确修正。逐个替换为只有旧参数、已改端点、合法覆盖和非法覆盖，检查每个层级的预检及发送次数。

- [ ] **Step 2: 核对失败原因**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_endpoint_migrations.py::test_context_search_reports_both_removed_fields_on_one_disabled_row -v
```

预期测试失败。通用扩展字段仍接受 numResults，或端点错误遮住了可独立修复的参数。

- [ ] **Step 3: 实现最小改动**

```text
当且仅当 provider=context_dev 且当前行是新旧搜索操作时，迁移扫描 extra_body.numResults
发出带 instances[i].extra_body.numResults 路径与 limit 建议的诊断，抑制同字段通用错误
给该搜索 binding 的 OperationPolicy.validate_layer 接入同一个选项判定
出现 numResults 即拒绝，limit 缺省允许，存在时要求 type(value) is int 且 1 <= value <= 100
将 limit 错误定位到实例的 extra_body.limit，覆盖层沿现有 OptionError 转 bad_request
配置和覆盖分别先验，再合并，拒绝 query、queries 及外部动作覆盖，其他合法扩展照旧
验证配置为 10 而请求为 1 或 100 的实际请求体，二者均省略时不发 limit，沿用上游默认 10
```

- [ ] **Step 4: 验证目标行为和回归**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_endpoint_migrations.py::test_context_search_reports_both_removed_fields_on_one_disabled_row -v &&
uv run --locked --extra mcp pytest -q tests/unit/test_endpoint_migrations.py tests/unit/test_config_provider_options.py tests/providers/test_provider_options.py tests/orchestrators/test_provider_options.py tests/acceptance/test_provider_options.py tests/providers/web/test_exa.py &&
uv run --locked --extra mcp pytest -q
```

0、101、负数、布尔、浮点、字符串及混写均失败，非法请求不会派发其他付费调用。Exa Search 仍接受 numResults，Contents 使用 x-api-key、urls 数组及 `text=true`，highlights 不能当端点或覆盖目标。定向与全量离线测试均无失败。

- [ ] **Step 5: 绿灯后整理**

复用现有分层校验，不把限制加入通用禁用字段表。对 Exa、Context.dev 抓取和无关嵌套路径各留一个范围对照。复跑 `uv run --locked --extra mcp pytest -q`，预期仍无失败。

### Task 10: 按解析后的主机迁移 Nimble（A §3.1，E §3.1）

**Files:**

- Modify: `src/agent_search_gateway/config/migration.py:78-108`、`src/agent_search_gateway/config/connections.py:97-111`、`config.example.toml:574-602`
- Modify: `tests/support/template_config.py:61`、`tests/integration/_live_nimble_context_valyu.py:51`、`tests/unit/test_live_nimble_context_valyu_validation.py:304-340`
- Test: `tests/unit/test_endpoint_migrations.py`、`tests/providers/web/test_nimble.py`、`tests/acceptance/test_nimble_context_valyu.py`
- Test: `tests/docs/test_documented_config.py`
- Read: `src/agent_search_gateway/providers/native/nimble/search.py`、`src/agent_search_gateway/providers/native/nimble/extract.py`

- [ ] **Step 1: 写一个失败测试**

在 `tests/unit/test_endpoint_migrations.py` 写 `test_nimble_legacy_host_is_matched_as_a_hostname`。把 `https://SDK.NIMBLEWAY.COM:443/p` 放在已禁用提供商的第二条凭据，断言只报 `providers.nimble.credentials[1].api_url` 并提示 `https://api.nimbleway.com`。分别测试相似域名、路径与查询串中的旧文字、其他提供商、无效端口及自定义网关。

- [ ] **Step 2: 核对失败原因**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_endpoint_migrations.py::test_nimble_legacy_host_is_matched_as_a_hostname -v
```

预期测试失败。旧域名仍被当成普通合法 URL，模板和实测观察器均保留旧主机。

- [ ] **Step 3: 实现最小改动**

```text
仅针对 Nimble 凭据中的 api_url，安全解析并按小写 hostname 精确比较 sdk.nimbleway.com
无法解析的值交回普通 URL 校验，提示不拼接原 URL、端口、路径和查询
修改模板、手写期望及探针 _BASE，键 search、extract 和开关不动
通过模板解析出的新基址分别发送 POST /v2/search 与 /v2/extract
对比原有 Bearer、参数和投影，捕获失败重试及切换目标
在观察器中把错操作和错主机分成两个独立的变异
```

- [ ] **Step 4: 验证目标行为和回归**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_endpoint_migrations.py::test_nimble_legacy_host_is_matched_as_a_hostname -v &&
uv run --locked --extra mcp pytest -q tests/unit/test_endpoint_migrations.py tests/providers/web/test_nimble.py tests/acceptance/test_nimble_context_valyu.py tests/unit/test_live_nimble_context_valyu_validation.py tests/docs/test_documented_config.py &&
uv run --locked --extra mcp pytest -q
```

官方请求只发往新主机，自定义前缀保留，旧主机访问次数为零。失败样例没有增加重发或切换策略。定向与全量离线测试均无失败。

- [ ] **Step 5: 绿灯后整理**

在迁移层收拢精确匹配，去掉探针中不再准确的固定地址。不要从 endpoint 反推 URL。复跑 `uv run --locked --extra mcp pytest -q`，预期仍无失败。

### Task 11: 逐项验证 65 个键和 68 个实际绑定（A 附录 A，T §2）

**Files:**

- Modify: `tests/providers/test_registry.py:868-1053`、`tests/support/endpoint_cases.py:11-90`、`tests/support/search_input_cases.py:225-255`
- Modify: `tests/support/provider_option_cases.py:146-169`
- Test: `tests/providers/test_registry.py`、`tests/providers/test_search_input_matrix.py`、`tests/providers/test_provider_options.py`
- Test: `tests/providers/web/test_brightdata.py`、`tests/providers/academic/test_valyu.py`、`tests/providers/web/test_exa.py`
- Read: `src/agent_search_gateway/providers/native/registry.py:49-103`、`src/agent_search_gateway/contracts/instances.py:44-125`、`src/agent_search_gateway/runtime/bindings.py:115-193`

- [ ] **Step 1: 写一个失败测试**

在 `tests/providers/test_registry.py` 写 `test_matrix_detects_wrong_default_with_identical_binding_keys`。复制 `builtin_definitions()` 中 ZenRows 的定义，用 `replace` 只把默认接口从 fetch 改为 web。用 `pytest.raises(AssertionError, match=...)` 检查 `_assert_binding_matrix` 能报出该提供商与期望默认值。再构造缺少、多出、重复和错误结果类型的单点变异。

- [ ] **Step 2: 核对失败原因**

```bash
uv run --locked --extra mcp pytest -q tests/providers/test_registry.py::test_matrix_detects_wrong_default_with_identical_binding_keys -v
```

预期测试失败。当前辅助断言只比较集合，默认接口变异没有被它检出。

- [ ] **Step 3: 实现最小改动**

```text
把现有分散的计数、双向差集、默认接口和绑定比较合在测试辅助断言中
独立核对 ENDPOINT_CASES、BINDING_KEYS、CASES 与搜索输入集合各自适用范围
逐项与架构附录 A 的默认请求交叉核对，保留各提供商的官方前缀、动态路径和工具名
从手写表转成目标键，只允许 zenrows.scrape 和 context_dev.web_search 两个旧键退出
按提供商产生 TOML，启用兄弟接口，load_toml → resolve_config → build_bindings
构建时记录零请求，逐次选择相应实例，走选项预检和真实适配器，每项成功恰发一次
按方法、基址、完整路径、重复查询、安全认证位置、正文类型与业务结果分别断言
JSON 用 unique_fields 拒绝重复键，并序列化比对数字和布尔类型
核对 Bright Data 两种 zone、Valyu 的学术筛选和投影、ZenRows 两种用途及唯一 OA 结果
```

- [ ] **Step 4: 验证目标行为和回归**

```bash
uv run --locked --extra mcp pytest -q tests/providers/test_registry.py::test_matrix_detects_wrong_default_with_identical_binding_keys -v &&
uv run --locked --extra mcp pytest -q tests/providers/test_registry.py tests/providers/test_search_input_matrix.py tests/providers/test_provider_options.py tests/providers/web/test_brightdata.py tests/providers/academic/test_valyu.py tests/providers/web/test_exa.py tests/unit/test_package_layout.py &&
uv run --locked --extra mcp pytest -q
```

反例分别指出失配项。40 家含两家附录提供商，默认值分别为 ZenRows fetch、Bright Data web、Valyu web，68 项全部可达。定向与全量离线测试均无失败。

- [ ] **Step 5: 绿灯后整理**

复用 `_native_toml`、`_invoke_native` 和 `assert_request`。计数、绑定、请求证据留在测试层，生产端仍用现有只读注册表。复跑 `uv run --locked --extra mcp pytest -q`，预期仍无失败。

### Task 12: 覆盖四条备用传输及四种 LLM 协议（A 附录 A，T §2.2）

**Files:**

- Modify: `tests/support/search_input_cases.py:257-311`、`tests/support/alphaxiv.py`、`tests/support/mixed_llm.py:18-100`
- Test: `tests/providers/test_registry.py`、`tests/providers/test_alphaxiv_mcp.py`、`tests/providers/web/test_youcom.py`
- Test: `tests/providers/web/test_deepseek_vercel.py`、`tests/runtime/test_unified_provider_pools.py`、`tests/acceptance/test_deepseek_vercel.py`
- Read: `src/agent_search_gateway/providers/native/youcom/mcp.py`、`src/agent_search_gateway/providers/native/deepseek/vercel.py`、`src/agent_search_gateway/runtime/resources.py:235-278`

- [ ] **Step 1: 写一个失败测试**

在 `tests/providers/test_registry.py` 写 `test_alternate_transport_keeps_the_same_instance_and_operation`。把同一 Search 实例分别绑定两条不同传输的成员，捕获连续两次选择。先在测试观察器中把第二次工具名替成另一操作，要求它定位工具名与实例不匹配。补齐 Fetch 和另一家混合提供商，独立核对请求与返回 ID。

- [ ] **Step 2: 核对失败原因**

```bash
uv run --locked --extra mcp pytest -q tests/providers/test_registry.py::test_alternate_transport_keeps_the_same_instance_and_operation -v
```

预期测试失败。当前 68 项默认传输矩阵不核对这四个分支的完整对应关系。若单项断言已能识别变异，直接复用它核对组合。

- [ ] **Step 3: 实现最小改动**

```text
手写 You.com search / contents → POST /mcp/free → you-search / you-extract
手写 DeepSeek search / fetch → POST /v4/ai/language-model → deepseek_search / deepseek_fetch
保持两个提供商各自的 REST 键，在同一实例验证凭据选择传输，非法传输参数提前拒绝
alphaXiv 校验 tools/call 的 discover_papers、lookup_paper、get_paper_content
只替换动态 ID，检查每个 JSON-RPC 响应与请求 ID 关联，错误 ID 不可当成功
重放 mixed_toml 四组协议，检查 /v1/chat/completions、/v1/responses、/v1/messages、/v1beta/interactions
检查路径前缀只追加一次，不允许错配组合，补齐各分支的返回类型和实际调用数
```

- [ ] **Step 4: 验证目标行为和回归**

```bash
uv run --locked --extra mcp pytest -q tests/providers/test_registry.py::test_alternate_transport_keeps_the_same_instance_and_operation -v &&
uv run --locked --extra mcp pytest -q tests/providers/test_registry.py tests/providers/test_alphaxiv_mcp.py tests/providers/web/test_youcom.py tests/providers/web/test_deepseek_vercel.py tests/providers/llm tests/runtime/test_unified_provider_pools.py tests/acceptance/test_deepseek_vercel.py &&
uv run --locked --extra mcp pytest -q
```

四条备用传输各有独立观测，未增加注册键、公开实例或 ASG 工具。LLM 四种协议参数和路径保持原样。定向与全量离线测试均无失败。

- [ ] **Step 5: 绿灯后整理**

将变异局限于测试记录，复用现有 RPC、SSE、Vercel 和 LLM 夹具，不为未变化的协议重写适配器。复跑 `uv run --locked --extra mcp pytest -q`，预期仍无失败。

### Task 13: 在选择成员前完成一次输入准备（A §5.5，E §5.1）

**Files:**

- Modify: `src/agent_search_gateway/providers/agent/antigravity_cli.py:274-380`、`src/agent_search_gateway/providers/agent/runner.py:99-135`、`src/agent_search_gateway/providers/agent/options.py:7-27`
- Test: `tests/runtime/test_agent_runtime_assembly.py`、`tests/providers/agent/test_antigravity_cli.py`、`tests/providers/agent/test_antigravity_lifecycle.py`
- Test: `tests/unit/test_input_limits.py`、`tests/observability/test_agent_argv_preview.py`、`tests/observability/test_agent_event_logging.py`
- Read: `src/agent_search_gateway/input_limits.py`、`src/agent_search_gateway/contracts/execution.py:18-53`、`src/agent_search_gateway/fetch/generated.py:105-147`

- [ ] **Step 1: 写一个失败测试**

在 `tests/runtime/test_agent_runtime_assembly.py` 写 `test_invalid_input_never_waits_for_an_agent_slot`。持有唯一容量，直接调 runner 传包含 NUL 的消息，在受控时钟未推进前检查输入错误、零等待和零启动。扩展到非法模型、消息格式、无法容纳的固定提示、系统单参数上限和多字节裁剪。Fetch 已持有本实例票据时同样测试。

- [ ] **Step 2: 核对失败原因**

```bash
uv run --locked --extra mcp pytest -q tests/runtime/test_agent_runtime_assembly.py::test_invalid_input_never_waits_for_an_agent_slot -v
```

预期测试失败。旧 `__call__` 先等待预留，再由 `run_antigravity` 检查模型和 prompt。

- [ ] **Step 3: 实现最小改动**

```text
提取 prepare_agent_input(model, messages, prompt_max_bytes) -> PreparedInput
校验模型和消息，复用 _prepare_prompt、fit_messages_to_budget 及现有预览和字节限制
原始消息中的 NUL 不因裁剪而放行，保持安全 input_budget_unfit 诊断
Search 在任何成员选择前准备，Fetch 先确认归属，再准备，失败释放自己的未用票据
单次执行函数消费 prepared.content 和同一模型，保留原 CLI 参数与私有预览保护
run_antigravity(model, input, ...) 的 input 接收 Sequence[ChatMessage] 或 PreparedInput
直接单进程调用传消息时先准备，runner 始终传 PreparedInput，二者共用同一执行路径
保留 AgentTextRunner(model, messages) 对上层的签名
```

- [ ] **Step 4: 验证目标行为和回归**

```bash
uv run --locked --extra mcp pytest -q tests/runtime/test_agent_runtime_assembly.py::test_invalid_input_never_waits_for_an_agent_slot -v &&
uv run --locked --extra mcp pytest -q tests/runtime/test_agent_runtime_assembly.py tests/providers/agent tests/unit/test_input_limits.py tests/observability/test_agent_argv_preview.py tests/observability/test_agent_event_logging.py &&
uv run --locked --extra mcp pytest -q
```

无效输入不等待、不取速率许可、不切换。正常输入只准备一次，裁剪、可选模型和调试脱敏符合原契约。定向与全量离线测试均无失败。

- [ ] **Step 5: 绿灯后整理**

将提示词准备与进程创建的异常边界分开，避免在后续池回调内重新编码。复跑 `uv run --locked --extra mcp pytest -q`，预期仍无失败。

### Task 14: 让进程回收不确定时终止本次调用（E §5.2）

**Files:**

- Modify: `src/agent_search_gateway/providers/agent/antigravity_cli.py:171-272`、`src/agent_search_gateway/providers/agent/antigravity_cli.py:449-558`、`src/agent_search_gateway/providers/agent/runner.py:109-135`
- Test: `tests/providers/agent/test_antigravity_lifecycle.py`、`tests/providers/agent/test_antigravity_cli.py`、`tests/observability/test_agent_event_logging.py`
- Read: `src/agent_search_gateway/credentials/pool.py:230-299`、`tests/support/agent_cli.py`

- [ ] **Step 1: 写一个失败测试**

在 `tests/providers/agent/test_antigravity_lifecycle.py` 写 `test_uncertain_cleanup_stops_fallback_after_terminal_failure`。用真实临时可执行程序返回非零退出。在真实回收完成后注入 `_cleanup_process` 返回失败状态，检查调用方能区分不可再派发和普通执行失败，仍保留 `nonzero_exit`。随后覆盖成功后清理失败、清理抛错、忽略 TERM、后代持管道及清理期间再次取消。

- [ ] **Step 2: 核对失败原因**

```bash
uv run --locked --extra mcp pytest -q tests/providers/agent/test_antigravity_lifecycle.py::test_uncertain_cleanup_stops_fallback_after_terminal_failure -v
```

预期测试失败。当前 finally 仅在 succeeded 时处理非空 cleanup_reason，失败路径会继续作为普通可切换故障上抛。

- [ ] **Step 3: 实现最小改动**

```text
继续 shield 创建句柄，等待子进程组终止、管道收尾、进程回收和 transport 关闭
汇合成功、执行失败、创建失败、取消及清理结果，不因 return 或 finally 丢失原始原因
取消优先，等待必要清理后传播原 CancelledError
无法确认回收则记录安全 agent_cleanup_failed，带上原安全失败或通用执行失败
用不继承 ExecutionFailure 的内部 AgentCleanupError 中止选组
在 runner 的最外层、离开凭据池之后复原安全 ExecutionFailure，不串联底层异常，直接调用单进程函数的测试区分内部中止与普通失败
仅可确认清理的普通执行故障进入后续切换
```

- [ ] **Step 4: 验证目标行为和回归**

```bash
uv run --locked --extra mcp pytest -q tests/providers/agent/test_antigravity_lifecycle.py::test_uncertain_cleanup_stops_fallback_after_terminal_failure -v &&
uv run --locked --extra mcp pytest -q tests/providers/agent/test_antigravity_lifecycle.py tests/providers/agent/test_antigravity_cli.py tests/observability/test_agent_event_logging.py tests/daemon/test_agent_shutdown.py &&
uv run --locked --extra mcp pytest -q
```

清理失败和取消各有可区分的结果，原始执行原因可追溯，没有泄漏的进程、描述符或临时目录。定向与全量离线测试均无失败。

- [ ] **Step 5: 绿灯后整理**

保留有界 TERM、KILL、排空与回收时限。注入失败只改变返回结果，测试仍实际清理自己启动的进程。复跑 `uv run --locked --extra mcp pytest -q`，预期仍无失败。

### Task 15: 让 AntigravityRunner 复用已有池（A §3.3，E §5）

**Files:**

- Modify: `src/agent_search_gateway/runtime/resources.py:129-146`、`src/agent_search_gateway/runtime/resources.py:321-344`、`src/agent_search_gateway/providers/agent/runner.py:1-135`
- Modify: `src/agent_search_gateway/providers/agent/antigravity_cli.py:345-379`、`src/agent_search_gateway/runtime/bindings.py:114-129`
- Test: `tests/runtime/test_agent_runtime_assembly.py`、`tests/runtime/test_credential_pool.py`、`tests/unit/test_agent_stages.py`
- Test: `tests/orchestrators/test_url_fetch_flow.py`、`tests/providers/agent/test_antigravity_cli.py`、`tests/observability/test_agent_event_logging.py`
- Read: `src/agent_search_gateway/credentials/pool.py:29-299`、`src/agent_search_gateway/credentials/rate_limit.py:77-162`、`src/agent_search_gateway/contracts/execution.py:69-90`

- [ ] **Step 1: 写一个失败测试**

在 `tests/runtime/test_agent_runtime_assembly.py` 写 `test_single_agent_launch_uses_the_provider_credential_pool`。先用当前单入口构造一个 Web 和一个 Fetch 实例。运行真实临时 CLI，检查同一个 runner、一次容量占用和带成员序号 0 的 `credential_selected` 事件。`max_attempts=3` 时一次失败仍只启动一次。保持原 TOML 到任务 16 整体切换。

- [ ] **Step 2: 核对失败原因**

```bash
uv run --locked --extra mcp pytest -q tests/runtime/test_agent_runtime_assembly.py::test_single_agent_launch_uses_the_provider_credential_pool -v
```

预期测试失败。旧 runner 直接管理 `_ProcessReservation`，没有经过 `CredentialPool` 的成员选择。

- [ ] **Step 3: 实现最小改动**

```text
build_agent 创建一个成员，成员载荷 AgentLaunch 保存本次命令、超时、pass_env 和 RateGate
CredentialMember(adapter=launch, capacity=成员容量, rate=launch.rate) 使用同一个门
构造 CredentialPool[AgentLaunch]，namespace=agent，错误码 ALL_PROVIDERS_FAILED
AntigravityRunner 接受 pool、request_timeout_seconds 和 prompt_max_bytes
try_reserve、wait_available、require_reservation 分别委托 pool 对应方法，初始 attempted 为空
__call__ 创建一次 SelectionBudget，run_reserved 复用原票据和预算
准备成功后 await pool.invoke(operation, first=first, budget=budget)
operation(launch) 对准备好的输入只调用一次 run_antigravity，quota 不再二次占用
显式绑定 launch.rate.permit(timeout_seconds=等待上限, budget=budget) 为启动回调
AgentCleanupError 在 invoke 外恢复为原执行失败，取消、内部不变量错误直接传播
删除 _ProcessReservation 和专用等待循环，绑定层保持共享 target
```

- [ ] **Step 4: 验证目标行为和回归**

```bash
uv run --locked --extra mcp pytest -q tests/runtime/test_agent_runtime_assembly.py::test_single_agent_launch_uses_the_provider_credential_pool -v &&
uv run --locked --extra mcp pytest -q tests/runtime/test_agent_runtime_assembly.py tests/runtime/test_credential_pool.py tests/unit/test_agent_stages.py tests/orchestrators/test_url_fetch_flow.py tests/providers/agent tests/observability/test_agent_event_logging.py &&
uv run --locked --extra mcp pytest -q
```

真实调用通过原有 Search 和 Fetch 入口，选择、占用和释放各一次。运行时构造阶段无 CLI 启动。定向与全量离线测试均无失败。

- [ ] **Step 5: 绿灯后整理**

迁移直接构造 runner 的测试，时钟和速率门注入到真实池与成员。去掉重复状态，保留单进程生命周期测试。复跑 `uv run --locked --extra mcp pytest -q`，预期仍无失败。

### Task 16: 一次切换 Agent 凭据数组、装配和现行样例（A §§3.2–3.3，E §3.2）

**Files:**

- Modify: `src/agent_search_gateway/config/__init__.py:1-12`、`src/agent_search_gateway/config/declarations.py:52-105`、`src/agent_search_gateway/config/declarations.py:144-165`
- Modify: `src/agent_search_gateway/config/declarations.py:191-198`、`src/agent_search_gateway/config/declarations.py:253-295`、`src/agent_search_gateway/config/connections.py:33-75`
- Modify: `src/agent_search_gateway/config/connections.py:343-399`、`src/agent_search_gateway/config/migration.py:89-114`、`src/agent_search_gateway/config/validation.py:9-51`
- Modify: `src/agent_search_gateway/providers/agent/options.py:7-18`、`src/agent_search_gateway/runtime/resources.py:129-223`、`src/agent_search_gateway/runtime/resources.py:321-344`
- Modify: `src/agent_search_gateway/doctor/checks.py:48-123`、`src/agent_search_gateway/daemon/server.py:245-260`、`config.example.toml:1055-1078`
- Modify: `tests/support/template_config.py:279-285`、`tests/support/instance_config.py:111-118`、`tests/fixtures/instance_config/unified.toml`
- Modify: `tests/support/unified_search.py`、`tests/support/live_config.py:197-244`、`tests/integration/test_live_rate_limits_and_inputs.py:310-350`
- Test: `tests/unit/test_config_agent.py`、`tests/unit/test_unified_provider_config.py`、`tests/unit/test_quota_identity.py`
- Test: `tests/unit/test_live_config.py`、`tests/unit/test_instance_order.py`、`tests/unit/test_processing_references.py`
- Test: `tests/doctor/test_config.py`、`tests/doctor/test_no_network.py`、`tests/docs/test_documented_config.py`
- Test: `tests/runtime/test_agent_runtime_assembly.py`、`tests/runtime/test_academic_runtime_assembly.py`、`tests/runtime/test_request_filtering.py`
- Test: `tests/runtime/test_runtime_assembly.py`、`tests/observability/test_provider_option_privacy.py`、`tests/daemon/test_agent_shutdown.py`
- Test: `tests/status/test_status.py`、`tests/acceptance/test_agent_search_workflows.py`、`tests/acceptance/test_debug_and_doctor.py`
- Test: `tests/acceptance/test_llm_provider_failover.py`、`tests/acceptance/test_unified_search.py`、`tests/unit/test_live_smoke_validation.py`
- Test: `tests/orchestrators/test_provider_options.py`、`tests/orchestrators/test_search_plan.py`、`tests/scheduler/test_fetch_capacity.py`
- Test: `tests/orchestrators/test_agent_provider_model_filtering.py`、`tests/providers/agent/test_antigravity_cli.py`、`tests/providers/test_registry.py`
- Test: `tests/orchestrators/test_url_fetch_flow.py`
- Docs: `README.md:528-543`、`README.md:1787-1835`、`docs/public-interface.md:144-165`
- Docs: `docs/public-interface.md:600-620`、`README.md:1842-1880`、`docs/public-interface.md:526-536`
- Docs: `docs/public-interface.md:748-756`
- Read: `tests/support/unified_quotas.py:38-49`

- [ ] **Step 1: 写一个失败测试**

在 `tests/unit/test_config_agent.py` 写 `test_agent_binds_ordered_credentials_with_independent_defaults`。用合法公共池和一个 Web 实例，给 antigravity 两条成员，首条空表，第二条指定入口、超时、额外变量及限额。断言声明顺序、默认值和不可变性。再逐项测试六个旧字段、混写、全禁用、空数组、危险命令、错层策略及数值边界。对旧根六项并存要求一次提示全部迁移。

- [ ] **Step 2: 核对失败原因**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_config_agent.py::test_agent_binds_ordered_credentials_with_independent_defaults -v
```

预期测试失败。旧声明拒绝 Agent 的 credentials 与 credential_strategy，且把启动选项放在 `provider.agent`。

- [ ] **Step 3: 实现最小改动**

```text
在 connections.py 定义冻结的 AgentCredential(command, timeout_seconds, pass_env, max_concurrency, rate_policy)
沿用 HTTP ResolvedCredential，ResolvedProvider.credentials 为两种同质 tuple 的联合
根据 provider.kind 分支并用成员类型守卫收窄，HTTP 专用访问点先确认 ResolvedCredential
从 ProviderDeclaration、config 导出及所有使用点移除旧 AgentProviderConfig 和 .agent，改从 config/__init__.py 导出 connections 的 AgentCredential
Agent 根仅接受 credential_strategy、credentials、instances，无 type、use_proxy 和 HTTP 字段
把 command、timeout_seconds、pass_env、max_concurrency、min_interval_seconds、rate_limits 旧位置合成一条提示
指向 [[providers.antigravity.credentials]]，不自动合并，抑制同因空数组错误
策略复用 _resolve_credential_strategy，凭据或实例内误放时提示移回根表
每行严格检查六个字段，默认 agy、300、空 tuple，未写并发或速率即该维不限
复用 is_safe_agent_command 和 _resolve_credential_limits，保留带空格的单个合法文件路径
pass_env 仅收合法环境变量名，额外值不存在时忽略。禁用仍验证显式字段
启用至少一组，按序将每组变成独立 AgentLaunch 和门，不按命令去重，不进 HTTP QuotaIndex
ProviderResources.build 每个启用 Agent 只建一个池。所有实例共享策略、游标及各组容量
daemon 注册日志时仅访问 HTTP 成员的 api_key 与 contact_email，doctor 按类型投影配额
模板显式 round_robin，一条 agy 成员、300 秒、空 pass_env、并发 1，原 web 行仍启用
同步更新可执行文档片段、正向夹具与旧 .agent 断言，迁移负例明确保留旧语法
同步改 unified_search 的动态 command 写入和实测大输入探针的 command、timeout_seconds、max_concurrency 读取
```

- [ ] **Step 4: 验证目标行为和回归**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_config_agent.py::test_agent_binds_ordered_credentials_with_independent_defaults -v &&
uv run --locked --extra mcp pytest -q tests/unit tests/runtime tests/providers/agent tests/acceptance tests/doctor tests/docs tests/status &&
uv run --locked --extra mcp pytest -q
```

无凭据且禁用合法，激活后缺任一必需成员即失败。已声明成员均有效时两种策略可用，Agent 无地址、密钥、协议或端点。HTTP 配额共享不变。定向与全量离线测试均无失败。

- [ ] **Step 5: 绿灯后整理**

将混合成员类型的检查集中到消费边界。核实 `tests/support/live_config.py` 中 Agent 只选启动设置，不解析 HTTP 密钥。用 `uv run --locked --extra mcp mypy src tests scripts` 排除未收窄访问，预期零错误。复跑 `uv run --locked --extra mcp pytest -q`，预期仍无失败。

按下列顺序逐例推进，避免一次修改所有测试后才定位失败。语法和消费方在同一提交切换。

| 新用例（均放在 `tests/unit/test_config_agent.py`） | 单项运行与预期 |
|---|---|
| `test_disabled_agent_member_still_validates_pass_env` | `uv run --locked --extra mcp pytest -q tests/unit/test_config_agent.py -k disabled_agent_member`。从错误路径缺失到准确定位第二条成员 |
| `test_agent_root_migration_lists_all_six_fields_once` | `uv run --locked --extra mcp pytest -q tests/unit/test_config_agent.py -k agent_root_migration`。从根字段被接受到给出唯一迁移建议 |
| `test_active_agent_requires_an_explicit_member` | `uv run --locked --extra mcp pytest -q tests/unit/test_config_agent.py -k active_agent_requires`。从隐式 agy 到凭据数组缺失错误 |
| `test_agent_strategy_is_provider_scoped` | `uv run --locked --extra mcp pytest -q tests/unit/test_config_agent.py -k agent_strategy_is`。从策略被拒绝到提供商级合法、成员和实例级提示移回 |

### Task 17: 锁定实例归属和一次性预留（A §§5.4–5.5，E §5.2）

**Files:**

- Modify: `src/agent_search_gateway/runtime/bindings.py:45-60`、`src/agent_search_gateway/fetch/generated.py:105-147`、`src/agent_search_gateway/providers/agent/runner.py`
- Modify: `src/agent_search_gateway/credentials/pool.py:38-72`、`src/agent_search_gateway/credentials/pool.py:216-247`
- Test: `tests/runtime/test_agent_runtime_assembly.py`、`tests/runtime/test_credential_pool.py`、`tests/scheduler/test_fetch_capacity.py`
- Test: `tests/runtime/test_generated_fetch.py`
- Read: `src/agent_search_gateway/fetch/sources.py:138-272`、`src/agent_search_gateway/providers/native/pooled.py`、`src/agent_search_gateway/observability/context.py`

- [ ] **Step 1: 写一个失败测试**

在 `tests/runtime/test_agent_runtime_assembly.py` 写 `test_fetch_ticket_cannot_cross_instances_of_the_same_agent`。同池两个 Fetch 实例，使用相同模型。直接通过第一个绑定预留 A，把票据传给第二个绑定，断言拒绝且第一个仍能消费。依次覆盖另一池、已关闭票据、重复消费、消息准备失败及一次正常执行后再选组。

- [ ] **Step 2: 核对失败原因**

```bash
uv run --locked --extra mcp pytest -q tests/runtime/test_agent_runtime_assembly.py::test_fetch_ticket_cannot_cross_instances_of_the_same_agent -v
```

预期测试失败。没有外层实例上下文时，旧 AgentFetchProvider 只知道 runner 和模型，共享 runner 无法区分同池实例。

- [ ] **Step 3: 实现最小改动**

```text
BoundInstance.fetch_provider 把 self.resolved.key 传给 AgentFetchProvider
在 try_reserve_fetch、wait_fetch_available 和 fetch_reserved 中建立相同的 instance_context(key, "fetch")
pool.require_reservation 先校验类型、池、成员归属、实例和仍为 reserved 的状态
归属失败不得消费或释放外来票据，内部错误不进入 ExecutionFailure 切换
仅在归属验证成功之后准备 Fetch 消息与 prompt，任何准备异常均释放本次未用票据
把 first 和 candidate.budget 原样交给 invoke，首个 index 立即进入 attempted
consume 和 release 保留原有租约状态机，调度器 finally 的幂等清理不得二次扣减
返回文本后再 parse_fetch_markdown，业务解析不在池内
```

- [ ] **Step 4: 验证目标行为和回归**

```bash
uv run --locked --extra mcp pytest -q tests/runtime/test_agent_runtime_assembly.py::test_fetch_ticket_cannot_cross_instances_of_the_same_agent -v &&
uv run --locked --extra mcp pytest -q tests/runtime/test_agent_runtime_assembly.py tests/runtime/test_credential_pool.py tests/scheduler/test_fetch_capacity.py tests/runtime/test_generated_fetch.py tests/orchestrators/test_url_fetch_flow.py &&
uv run --locked --extra mcp pytest -q
```

首次使用 A 时不再选择，不重复推进游标或占槽。再次调用选 B，错误票据的合法持有者不受影响，准备失败时容量归零。定向与全量离线测试均无失败。

- [ ] **Step 5: 绿灯后整理**

只补足现有 `CredentialReservation` 缺少的检查，避免另建 Agent 票据。确认 Native 和 LLM 原预留路径继续通过。复跑 `uv run --locked --extra mcp pytest -q`，预期仍无失败。

### Task 18: 验证跨接口轮询、优先填充和独立配额（A §3.3，T §5）

**Files:**

- Create: `tests/runtime/test_agent_credential_pool.py`
- Modify: `tests/support/agent_cli.py:1-70`
- Test: `tests/runtime/test_agent_credential_pool.py`、`tests/runtime/test_agent_runtime_assembly.py`、`tests/runtime/test_rate_gate.py`
- Test: `tests/runtime/test_quota_manager.py`
- Read: `src/agent_search_gateway/runtime/resources.py`、`src/agent_search_gateway/runtime/bindings.py`、`src/agent_search_gateway/credentials/pool.py:117-208`
- Read: `tests/support/controlled.py`

- [ ] **Step 1: 写一个失败测试**

在 `tests/runtime/test_agent_credential_pool.py` 写 `test_web_academic_and_fetch_share_one_round_robin_cursor`。用 `write_fake_cli` 写 A 和 B 两个独立入口，记录代号、模型、开始结束事件、测试 PID、预设变量是否存在。每个用例新建池，依次通过 Web、Academic、Fetch 调用。检查 A、B、A 和三处相同池对象。另以事件屏障保持 A 忙，验证 `fill_first`。

- [ ] **Step 2: 核对失败原因**

```bash
uv run --locked --extra mcp pytest -q tests/runtime/test_agent_credential_pool.py::test_web_academic_and_fetch_share_one_round_robin_cursor -v
```

旧单入口实现无法产生 A、B、A。若任务 16 已使顺序成立，继续用反例验证记录能识别每接口单独游标和并发越界。

- [ ] **Step 3: 实现最小改动**

```text
每次调用核对实例模型与本成员的 timeout_seconds、pass_env 标记，省略 model 时不追加 --model
round_robin 只在成功预留后推进，fill_first 空闲序列 A、A，A 满载选 B，释放后选 A
A 并发 1，B 并发 2，以屏障暂缓三个进程退出，第四个等待首个释放的槽位
只让 A 限速，B 立即可用。按启动尝试计数核对独立窗口，重复 command 也建立两个门
多个实例并发时按实例调用分别统计 attempted，完成后每组占用与等待者归零
若观测不符，修正 ProviderResources.build 的池创建位置或成员门引用，保留共享池算法
```

- [ ] **Step 4: 验证目标行为和回归**

```bash
uv run --locked --extra mcp pytest -q tests/runtime/test_agent_credential_pool.py::test_web_academic_and_fetch_share_one_round_robin_cursor -v &&
uv run --locked --extra mcp pytest -q tests/runtime/test_agent_credential_pool.py tests/runtime/test_agent_runtime_assembly.py tests/runtime/test_rate_gate.py tests/runtime/test_quota_manager.py tests/runtime/test_unified_provider_pools.py &&
uv run --locked --extra mcp pytest -q
```

峰值分别为 1 和 2，输入策略与记录一致，额外变量不串组，不存在的可选变量忽略，未宣称账号隔离。定向与全量离线测试均无失败。

- [ ] **Step 5: 绿灯后整理**

抽出只属于测试的有界事件记录器。每个用例单独的目录和池，避免靠真实睡眠推断并发。复跑 `uv run --locked --extra mcp pytest -q`，预期仍无失败。

### Task 19: 让等待预算贯穿预留、许可竞争和换组（E §5.2，T §5）

**Files:**

- Modify: `tests/runtime/test_agent_credential_pool.py`、`tests/runtime/test_agent_runtime_assembly.py:855-896`
- Test: `tests/runtime/test_agent_credential_pool.py`、`tests/runtime/test_credential_pool.py`、`tests/scheduler/test_fetch_capacity.py`
- Read: `src/agent_search_gateway/credentials/rate_limit.py:77-199`、`src/agent_search_gateway/credentials/pool.py:143-299`、`src/agent_search_gateway/providers/agent/runner.py`
- Read: `src/agent_search_gateway/providers/agent/antigravity_cli.py:449-518`、`src/agent_search_gateway/fetch/sources.py:138-208`

- [ ] **Step 1: 写一个失败测试**

在 `tests/runtime/test_agent_credential_pool.py` 写 `test_lost_launch_race_keeps_the_prior_execution_failure`。可控时钟下创建 5 秒预算，先扣 3 秒，再让 A 发生真实执行失败，B 在预留后被另一调用抢到速率许可。断言最多再等 2 秒，保留 A 的实际原因。对照只发生许可竞争、全满、已有许可和超时前刚释放的情况。

- [ ] **Step 2: 核对失败原因**

```bash
uv run --locked --extra mcp pytest -q tests/runtime/test_agent_credential_pool.py::test_lost_launch_race_keeps_the_prior_execution_failure -v
```

若每次切换创建新预算，将等待 5 秒或启动额外 CLI。若现有池已满足，保留这一多成员反例并检查超时原因优先级。

- [ ] **Step 3: 实现最小改动**

```text
每个 FetchCandidate 持有自己的 SelectionBudget，池和 launch 闭包显式引用传入对象
全忙先等首个可用者，取消并等待所有落选观察任务，不多扣同一段时间
仅 capacity、rate 等待扣预算，成员执行、清理和下一组 CLI 超时单独计时
真实启动前同一事件循环轮次取得一次 RateGate.permit 后立即 create_subprocess_exec
失去许可竞争且超时则零启动，已开始创建而失败仍消耗一次许可
执行时 --print-timeout 为该成员秒数，硬期限从启动时起再加 5 秒
池保留最后一次实际执行失败，若只有等待失败才报告 rate_limit_wait_timeout
```

- [ ] **Step 4: 验证目标行为和回归**

```bash
uv run --locked --extra mcp pytest -q tests/runtime/test_agent_credential_pool.py::test_lost_launch_race_keeps_the_prior_execution_failure -v &&
uv run --locked --extra mcp pytest -q tests/runtime/test_agent_credential_pool.py tests/runtime/test_credential_pool.py tests/runtime/test_agent_runtime_assembly.py tests/runtime/test_rate_gate.py tests/scheduler/test_fetch_capacity.py &&
uv run --locked --extra mcp pytest -q
```

预算归零且没有新计时器或残留等待任务。成功的慢 CLI 不因等待预算短被提前中断，Native 与 LLM 的速率行为不变。定向与全量离线测试均无失败。

- [ ] **Step 5: 绿灯后整理**

将时钟注入沿用到预留与许可两端，不在 `launch` 子任务内依赖隐式预算传递。复跑 `uv run --locked --extra mcp pytest -q`，预期仍无失败。

### Task 20: 逐组切换、取消和停机（A §5.5，E §§5.1–5.3）

**Files:**

- Modify: `tests/runtime/test_agent_credential_pool.py`、`tests/providers/agent/test_antigravity_lifecycle.py`、`tests/daemon/test_agent_shutdown.py`
- Test: `tests/runtime/test_agent_credential_pool.py`、`tests/acceptance/test_agent_search_workflows.py`、`tests/acceptance/test_llm_provider_failover.py`
- Test: `tests/runtime/test_pooled_providers.py`
- Read: `src/agent_search_gateway/providers/agent/runner.py`、`src/agent_search_gateway/providers/agent/antigravity_cli.py`、`src/agent_search_gateway/credentials/pool.py:233-299`
- Read: `src/agent_search_gateway/daemon/server.py:462-557`

- [ ] **Step 1: 写一个失败测试**

在 `tests/runtime/test_agent_credential_pool.py` 写 `test_cancel_between_members_finishes_cleanup_without_starting_b`。用两个临时入口和 `max_attempts = 3`。在 A 失败后、B 启动前的收尾屏障处取消，等待原任务抛 `CancelledError`。再分别在等槽位、拿票、等待许可、创建中和进程运行中取消。用同一观察器记录下面每个失败原因及下一独立请求。

- [ ] **Step 2: 核对失败原因**

```bash
uv run --locked --extra mcp pytest -q tests/runtime/test_agent_credential_pool.py::test_cancel_between_members_finishes_cleanup_without_starting_b -v
```

若取消被当作组内故障，会看到 B 或遗留进程。用无取消的 A 失败、B 成功作为正对照，检查不会出现 A、A、B。

- [ ] **Step 3: 实现最小改动**

```text
对 A 分别制造预检后文件消失、OS 拒绝创建、E2BIG、非零退出、失败状态、损坏 JSON、空文本、输出超限和执行超时
逐一核对 spawn_failure、argument_limit、nonzero_exit、terminal_status_failure、invalid_json、empty_response、output_limit、timeout
普通失败经回收释放容量后再选未试 B。上游文本即使含 429 也不解析为 HTTP 退避
单成员失败恰一次，两组均败恰 A、B。丢弃调用内 attempted 后新调用允许再次选择 A
A 回收无法确认时禁止 B，保留安全原因。取消优先于切换，等待所有自有清理任务
测试客户端停止等待与守护任务被取消的差别，检查关闭、排空及本次套接字归属
以相同的失败后成功序列回归 HTTP 可重试错误、429 共享冷却和跨凭据切换
```

- [ ] **Step 4: 验证目标行为和回归**

```bash
uv run --locked --extra mcp pytest -q tests/runtime/test_agent_credential_pool.py::test_cancel_between_members_finishes_cleanup_without_starting_b -v &&
uv run --locked --extra mcp pytest -q tests/runtime/test_agent_credential_pool.py tests/providers/agent/test_antigravity_lifecycle.py tests/daemon/test_agent_shutdown.py tests/acceptance/test_agent_search_workflows.py tests/acceptance/test_llm_provider_failover.py tests/runtime/test_pooled_providers.py &&
uv run --locked --extra mcp pytest -q
```

每组最多一次，失败后不永久剔除入口。等待、取消、清理失败及停机都无多余启动和遗留进程，HTTP 保留原重试。定向与全量离线测试均无失败。

- [ ] **Step 5: 绿灯后整理**

失败注入只包住操作系统或时间边界，检查真实进程组和管道。不要在池外加 `retry_async` 或按异常字符串派发。复跑 `uv run --locked --extra mcp pytest -q`，预期仍无失败。

### Task 21: 本机逐成员查找可执行入口（A §§3.4、5.1–2，T §4）

**Files:**

- Create: `src/agent_search_gateway/runtime/preflight.py`、`tests/doctor/test_local_dependencies.py`
- Modify: `src/agent_search_gateway/config/diagnostics.py`、`src/agent_search_gateway/config/resolve.py:23-38`、`src/agent_search_gateway/config/connections.py:343-399`
- Modify: `src/agent_search_gateway/doctor/checks.py:20-47`、`src/agent_search_gateway/daemon/server.py:245-267`、`src/agent_search_gateway/runtime/assembly.py:32-42`
- Modify: `src/agent_search_gateway/runtime/bindings.py:162-185`、`src/agent_search_gateway/runtime/resources.py:129-146`
- Test: `tests/doctor/test_local_dependencies.py`、`tests/doctor/test_config.py`、`tests/doctor/test_no_network.py`
- Test: `tests/runtime/test_agent_runtime_assembly.py`、`tests/daemon/test_agent_shutdown.py`、`tests/acceptance/test_debug_and_doctor.py`
- Read: `tests/support/agent_cli.py`、`src/agent_search_gateway/providers/agent/options.py`

- [ ] **Step 1: 写一个失败测试**

在 `tests/doctor/test_local_dependencies.py` 写 `test_second_missing_entry_blocks_start_without_running_the_first`。构造三条成员，A 指向会写标记的临时程序，B 缺失，C 是目录。设置受控 PATH 和启动目录，两种命令均禁止进程创建。检查 B 对应 `credentials[1].command` 为首错，doctor 另报 C，检查量与实例数无关。

- [ ] **Step 2: 核对失败原因**

```bash
uv run --locked --extra mcp pytest -q tests/doctor/test_local_dependencies.py::test_second_missing_entry_blocks_start_without_running_the_first -v
```

预期测试失败。旧预检只检查字符串，缺少可执行入口仍可能启动。正向启动测试须有有界等待和 finally 停机。

- [ ] **Step 3: 实现最小改动**

```text
扩展 config/resolve.py 的 DependencyTargets，补入按原位置记录的 Agent 入口
统一 prepare_local(targets, environ, cwd, validation) 异步入口，不导入 doctor 或启动业务运行时
start 由有效 config 投影 targets，doctor 从 ValidationResult.targets 取相同形状
裸命令按守护进程 PATH 查找，含斜杠的相对路径锚定启动 cwd，绝对路径按原值检查
核实普通文件且可执行，未设置 PATH 用进程缺省搜索路径，不把显式空值替成宿主 PATH
保留入口路径身份与符号链接名称，避免真实 CLI 的临时 cwd 改变查找结果
命令查找异常只报成员路径和安全类别，不执行命令、探测账号、读取模型或补写配置
成功产出 PreparedDependencies，其中 commands[(provider, index)] 保存已检查入口
start 把准备结果传给 Runtime.build → build_bindings → ProviderResources.build → AgentLaunch
doctor 仅消费问题和安全摘要。有其他独立错误时仍检查确定启用且路径可判定的成员
```

- [ ] **Step 4: 验证目标行为和回归**

```bash
uv run --locked --extra mcp pytest -q tests/doctor/test_local_dependencies.py::test_second_missing_entry_blocks_start_without_running_the_first -v &&
uv run --locked --extra mcp pytest -q tests/doctor/test_local_dependencies.py tests/doctor/test_config.py tests/doctor/test_no_network.py tests/runtime/test_agent_runtime_assembly.py tests/daemon/test_agent_shutdown.py &&
uv run --locked --extra mcp pytest -q
```

默认 agy、裸名、相对路径、绝对路径、带空格合法路径及符号链接按预期处理。缺失、目录、不可执行、检查失败均阻止启动。禁用项零查找，所有准备路径零启动。定向与全量离线测试均无失败。

- [ ] **Step 5: 绿灯后整理**

为默认启用 Agent 的成功夹具提供独立假入口。原来依赖启动后文件缺失的用例改成准备成功后再移除该测试文件。复跑 `uv run --locked --extra mcp pytest -q`，预期仍无失败。

### Task 22: 按使用方式准备 HTTP 依赖（A §3.4，E §4）

**Files:**

- Modify: `src/agent_search_gateway/runtime/preflight.py`、`src/agent_search_gateway/runtime/resources.py:39-87`、`src/agent_search_gateway/runtime/bindings.py:162-176`
- Modify: `src/agent_search_gateway/runtime/assembly.py:32-42`、`src/agent_search_gateway/doctor/checks.py:26-45`、`src/agent_search_gateway/daemon/server.py:245-267`
- Test: `tests/doctor/test_local_dependencies.py`、`tests/runtime/test_provider_proxy.py`、`tests/runtime/test_runtime_resources.py`
- Test: `tests/runtime/test_unified_provider_pools.py`、`tests/doctor/test_no_network.py`、`tests/doctor/test_deepseek_no_network.py`

- [ ] **Step 1: 写一个失败测试**

在 `tests/doctor/test_local_dependencies.py` 写 `test_mixed_http_modes_report_one_failure_per_active_mode`。两家直连、一家通过环境代理的 HTTP 提供商共用模拟配置。隔离大小写代理变量、NO_PROXY、SSL_CERT_FILE/DIR，分别放入错误 CA 和无法初始化的代理。真实运行 doctor 与启动入口，禁止 DNS、HTTP 发送及子进程。另测默认信任源、仅一种方式与禁用行。

- [ ] **Step 2: 核对失败原因**

```bash
uv run --locked --extra mcp pytest -q tests/doctor/test_local_dependencies.py::test_mixed_http_modes_report_one_failure_per_active_mode -v
```

预期测试失败。现有直连 TLS 只在 build_bindings 中准备，doctor 不能提前定位错误。环境代理初始化也未分组。

- [ ] **Step 3: 实现最小改动**

```text
按启用的 Native、LLM、processing 和 resolve 连接方式去重，Agent 不贡献 HTTP 路径
直连调用现有 _prepare_direct_ssl_context，保留 HTTPX 版本、目录列表和文件优先语义
把 direct_ssl_context 放入 PreparedDependencies，绑定直连客户端沿用 trust_env=False 和该 context
环境代理按实际 HTTPX 默认 trust_env 及 limits 初始化一次本地客户端，不发送请求，及时 aclose
共享准备中复用真实进程环境语义，配置密钥和命令用传入快照，禁止临时改写全局 os.environ
对子进程测试传相同隔离环境，进程内测试用 monkeypatch 同步 HTTPX 读取的变量
只捕获预期初始化异常并转为按连接方式去重的安全问题，不能回显异常链或改为不验证 TLS
已提供 prepared 时绑定阶段不再加载直连 CA，保留直接调用 build_bindings 的既有工厂契约
```

- [ ] **Step 4: 验证目标行为和回归**

```bash
uv run --locked --extra mcp pytest -q tests/doctor/test_local_dependencies.py::test_mixed_http_modes_report_one_failure_per_active_mode -v &&
uv run --locked --extra mcp pytest -q tests/doctor/test_local_dependencies.py tests/runtime/test_provider_proxy.py tests/runtime/test_runtime_resources.py tests/runtime/test_unified_provider_pools.py tests/doctor/test_no_network.py tests/doctor/test_deepseek_no_network.py &&
uv run --locked --extra mcp pytest -q
```

无显式 CA 时正常通过，文件优先于目录。只检查启用方式且每方式最多一条失败，临时客户端恰关闭一次，远程探测次数为零。定向与全量离线测试均无失败。

- [ ] **Step 5: 绿灯后整理**

让依赖准备和真实客户端构造共享 TLS 规则，保持 HTTPPoolBuilder 的实际连接数与配额归属。测试区分临时检查客户端和业务客户端。复跑 `uv run --locked --extra mcp pytest -q`，预期仍无失败。

### Task 23: 保证启动失败后没有半成品运行时（A §5.2，E §4.1）

**Files:**

- Modify: `src/agent_search_gateway/daemon/server.py:129-167`、`src/agent_search_gateway/daemon/server.py:245-278`、`src/agent_search_gateway/runtime/resources.py:90-127`
- Modify: `src/agent_search_gateway/runtime/assembly.py:32-73`、`src/agent_search_gateway/runtime/bindings.py:162-196`
- Test: `tests/runtime/test_runtime_resources.py`、`tests/daemon/test_daemon_shutdown.py`、`tests/daemon/test_daemon_debug.py`
- Test: `tests/doctor/test_local_dependencies.py`
- Read: `src/agent_search_gateway/daemon/socket_probe.py`、`src/agent_search_gateway/concurrency.py`

- [ ] **Step 1: 写一个失败测试**

在 `tests/runtime/test_runtime_resources.py` 写 `test_partial_startup_keeps_the_origin_failure_and_closes_clients_once`。驱动真实 `ForegroundDaemon.start`，让第二次业务分配失败，第一客户端关闭同时报错。检查最初失败的安全原因、每个已建客户端关闭次数、ready、_runtime 和套接字。分别在准备、绑定实例、绑定套接字和取消时注入故障。单独用占用中的套接字验证原有错误优先。

- [ ] **Step 2: 核对失败原因**

```bash
uv run --locked --extra mcp pytest -q tests/runtime/test_runtime_resources.py::test_partial_startup_keeps_the_origin_failure_and_closes_clients_once -v
```

预期测试失败。旧通用初始化异常带原始 cause，容易把代理或路径标记带进异常链。其他已通过的资源计数保留为回归。

- [ ] **Step 3: 实现最小改动**

```text
保留 start 先准备目录及 _prepare_socket_path 的顺序
一次 load_toml → resolve_config(first) → prepare_local(first) → Runtime.build(prepared=...)
任何共享问题在创建业务客户端前抛 ConfigFailure，保留与 doctor 相同的路径和提示
对每个物理客户端先 register 再构建 adapter，装配失败沿 RuntimeResources.close_on_error 回收
只在完整装配后绑定套接字，绑定失败沿 _close_runtime_after_startup_failure 清空引用
清理失败记录安全事件，不替换原错误。预料外异常在命令边界离开处理块后转安全失败
取消仍传播，成功后 ready 仅在套接字可用时置位，沿既有排空协议停机
```

- [ ] **Step 4: 验证目标行为和回归**

```bash
uv run --locked --extra mcp pytest -q tests/runtime/test_runtime_resources.py::test_partial_startup_keeps_the_origin_failure_and_closes_clients_once -v &&
uv run --locked --extra mcp pytest -q tests/runtime/test_runtime_resources.py tests/daemon/test_daemon_shutdown.py tests/daemon/test_daemon_debug.py tests/doctor/test_local_dependencies.py tests/runtime/test_runtime_assembly.py &&
uv run --locked --extra mcp pytest -q
```

失败时无已发布服务、无泄漏或误删其他套接字。成功后可发送 status 再正常停机。启动绝不发送 open-webSearch 健康请求。定向与全量离线测试均无失败。

- [ ] **Step 5: 绿灯后整理**

复用 `join_cleanup` 和幂等关闭。删除启动入口与绑定入口对同一份准备结果的重复处理。复跑 `uv run --locked --extra mcp pytest -q`，预期仍无失败。

### Task 24: 保留三个目录探针与唯一健康请求例外（A §5.1，E §4）

**Files:**

- Modify: `src/agent_search_gateway/doctor/checks.py:20-45`、`src/agent_search_gateway/doctor/filesystem.py:14-90`
- Test: `tests/doctor/test_open_websearch_health.py`、`tests/doctor/test_filesystem.py`、`tests/doctor/test_independence.py`
- Test: `tests/doctor/test_no_network.py`、`tests/doctor/test_diagnostics.py`
- Read: `src/agent_search_gateway/doctor/health.py`、`src/agent_search_gateway/storage/paths.py`

- [ ] **Step 1: 写一个失败测试**

在 `tests/doctor/test_open_websearch_health.py` 写 `test_invalid_shared_preflight_skips_health_but_checks_each_directory`。两个启用的 open_websearch 实例共用两条凭据，另有一个启用的 Agent 缺少入口。记录目录和请求次数。先断言未通过共享校验时不发健康请求，再修好入口令第一成员健康失败、第二成员成功。独立注入包含敏感文本的目录 OSError。

- [ ] **Step 2: 核对失败原因**

```bash
uv run --locked --extra mcp pytest -q tests/doctor/test_open_websearch_health.py::test_invalid_shared_preflight_skips_health_but_checks_each_directory -v
```

旧流程可在入口缺失时仍发 GET，且 `_safe_os_reason` 可能拼入未经处理的异常文字。若前者已由任务 21 修复，使用后一独立断言驱动修改。

- [ ] **Step 3: 实现最小改动**

```text
配置不可读时仅记录一个文件原因，仍逐一探测 socket_file.parent、results_dir、logs_dir
对不存在路径寻找最近已有父目录，保留排他创建、写入、回读、按同一文件身份清理
创建、写入、回读、被替换和清理失败各自报告，用允许的系统错误类别，不拼原异常
只有配置与共享准备有效时，按启用 open_websearch 的原凭据次序逐一调用现有健康函数
每条只 GET 一次，保留安全路径前缀，移除查询和片段，拒绝用户信息与不安全 URL
无认证、正文、重试、环境代理和重定向，2 秒总限时，解码后上限 65536 字节
只接受 HTTP 200 对象且 status=ok、data.daemon=running，其他记录索引与类别并继续
取消关闭流及客户端并传播。独立目录失败不遮住有效配置的健康结果
```

- [ ] **Step 4: 验证目标行为和回归**

```bash
uv run --locked --extra mcp pytest -q tests/doctor/test_open_websearch_health.py::test_invalid_shared_preflight_skips_health_but_checks_each_directory -v &&
uv run --locked --extra mcp pytest -q tests/doctor/test_open_websearch_health.py tests/doctor/test_filesystem.py tests/doctor/test_independence.py tests/doctor/test_no_network.py tests/doctor/test_diagnostics.py &&
uv run --locked --extra mcp pytest -q
```

语法坏、配置无效或共享依赖失败时三个目录照查、零 GET。合法配置两个成员共两次 GET。覆盖 64 KiB 与多一字节、压缩、重定向、总限时及替换文件不被删除。定向与全量离线测试均无失败。

- [ ] **Step 5: 绿灯后整理**

保持 `health.py` 的流式限额和响应钩子。将临时文件所有权断言保留在真实文件系统测试内。复跑 `uv run --locked --extra mcp pytest -q`，预期仍无失败。

### Task 25: 同一份报告支持默认摘要和 doctor --verbose（A §6，E §4.1）

**Files:**

- Modify: `src/agent_search_gateway/cli/parser.py:73-93`、`src/agent_search_gateway/cli/commands.py:133-143`、`src/agent_search_gateway/doctor/report.py:10-35`
- Modify: `src/agent_search_gateway/doctor/checks.py:48-129`
- Test: `tests/doctor/test_rendering.py`、`tests/doctor/test_config.py`、`tests/doctor/test_diagnostics.py`
- Test: `tests/doctor/test_credential_limits.py`、`tests/doctor/test_open_websearch_health.py`、`tests/cli/test_cli.py`
- Test: `tests/acceptance/test_debug_and_doctor.py`、`tests/acceptance/test_nimble_context_valyu.py`
- Read: `src/agent_search_gateway/doctor/__init__.py`、`tests/mcp/wheel_smoke.py:122-140`

- [ ] **Step 1: 写一个失败测试**

在 `tests/doctor/test_rendering.py` 写 `test_default_prints_only_failures_and_one_uncounted_summary`。创建含 ok、info、两条 fail 的 DoctorReport，分别写入两个 StringIO。普通输出恰两行失败和一行汇总，详细输出保留原序及同一汇总，成功时普通输出只有一行。再跑两个真实命令并对比读取、依赖、目录及健康调用数。

- [ ] **Step 2: 核对失败原因**

```bash
uv run --locked --extra mcp pytest -q tests/doctor/test_rendering.py::test_default_prints_only_failures_and_one_uncounted_summary -v
```

预期测试失败。原 render_doctor 输出所有条目且不汇总，CLI 尚无详细开关。

- [ ] **Step 3: 实现最小改动**

```text
仅给 doctor 子命令注册 --verbose，help 保留 open-webSearch 例外与独立 status 提示
run_doctor 不接收显示开关，只构建一次完整 DoctorReport(checks)
对有效投影输出提供商、实例名、enabled、interface、适用 endpoint、策略、成员序号与配额
合法禁用或未生效的声明显示 info，不误报缺密钥和命令，不暴露命令或任何变量值
render_doctor(report, stream, *, verbose=False) 按 verbose 或 status==FAIL 过滤
根据原 checks 中 FAIL 数输出一次汇总，例如成功 [ok] all checks passed，失败 [info] 2 checks failed
汇总不放回 checks。沿用 exit_code、diagnostic_text 与 normalize_log_reason
普通报告写 stdout，内部异常写 stderr 的固定安全信息并返回 1
```

- [ ] **Step 4: 验证目标行为和回归**

```bash
uv run --locked --extra mcp pytest -q tests/doctor/test_rendering.py::test_default_prints_only_failures_and_one_uncounted_summary -v &&
uv run --locked --extra mcp pytest -q tests/doctor tests/cli/test_cli.py tests/acceptance/test_debug_and_doctor.py tests/acceptance/test_nimble_context_valyu.py &&
uv run --locked --extra mcp pytest -q
```

默认与详细模式退出码及执行次数相同。有 fail 为 1，否则为 0，无 warn、重复汇总或新 MCP 工具。原先依赖详情的断言显式走 verbose。定向与全量离线测试均无失败。

- [ ] **Step 5: 绿灯后整理**

将英文提示措辞集中在渲染层，测试优先检查路径、替换值、失败计数、状态与流，避免依赖无关标点。复跑 `uv run --locked --extra mcp pytest -q`，预期仍无失败。

### Task 26: 同一份磁盘配置对照两个命令和运行清单（A §§5.1、5.2、5.6，T §4）

**Files:**

- Modify: `tests/doctor/test_validation_parity.py`、`tests/doctor/test_independence.py`、`tests/status/test_status.py`
- Modify: `tests/mcp/test_shared_daemon.py`
- Test: `tests/doctor/test_validation_parity.py`、`tests/status/test_reader.py`、`tests/status/test_socket.py`
- Test: `tests/acceptance/test_debug_and_doctor.py`
- Read: `src/agent_search_gateway/daemon/status.py`、`src/agent_search_gateway/runtime/inventory.py`、`src/agent_search_gateway/contracts/inventory.py`
- Read: `src/agent_search_gateway/cli/commands.py:133-170`、`src/agent_search_gateway/mcp/adapter.py`

- [ ] **Step 1: 写一个失败测试**

在 `tests/doctor/test_validation_parity.py` 写 `test_one_pass_reports_only_independent_causes_in_source_order`。同一临时文件放入 ZenRows 旧键和指向该行的 Fetch 引用、错拼 retry、第二条独立坏凭据、未知引用、坏公共池、另一启用 Agent 的坏命令。注入一个不可写目录。以相同环境和 cwd 比对 doctor、详细模式、真实 start。重复运行并逐次只修第一项。

- [ ] **Step 2: 核对失败原因**

```bash
uv run --locked --extra mcp pytest -q tests/doctor/test_validation_parity.py::test_one_pass_reports_only_independent_causes_in_source_order -v
```

旧实现只能报告首个配置问题。若单项均已实现，用错误引用错位或重复诊断的报告变异验证组合断言。

- [ ] **Step 3: 实现最小改动**

```text
断言共享原因顺序是迁移、全局、声明、激活、引用和处理池、凭据、本地依赖
已知无效 ZenRows 引用不派生缺失，公共池错误不产生四条缺池，目录故障独立
两份报告的失败集合与总数相同，启动首错匹配第一条共享问题，分别比较前后文件字节
修正全部问题后，启动隔离守护进程，等待 ready，分别通过 CLI 和 MCP 查清单
只改临时磁盘副本为无效或改变实例启用状态，doctor 反映磁盘，status 仍读原清单
用同一条受检连接验证存活与清单，停机后再启动才看到新启用集合
保留超时、无服务、关停、损坏及部分清单的原错误，不重读 TOML 或重放业务请求
```

- [ ] **Step 4: 验证目标行为和回归**

```bash
uv run --locked --extra mcp pytest -q tests/doctor/test_validation_parity.py::test_one_pass_reports_only_independent_causes_in_source_order -v &&
uv run --locked --extra mcp pytest -q tests/doctor/test_validation_parity.py tests/doctor/test_independence.py tests/status tests/mcp/test_shared_daemon.py tests/acceptance/test_debug_and_doctor.py &&
uv run --locked --extra mcp pytest -q
```

每个根因只报一次，未启动时无半成品。运行态只包含启用的公开实例，Agent 只显示可选模型、不含 endpoint 和 protocol，内置端点显示新键。定向与全量离线测试均无失败。

- [ ] **Step 5: 绿灯后整理**

合并重复的临时目录和套接字生命周期夹具，分别统计配置检查、探针、运行时和外部命令次数，关停后核对资源归属。复跑 `uv run --locked --extra mcp pytest -q`，预期仍无失败。

### Task 27: 重排主模板和可选片段，证明语义不漂移（A §3.2，T §3）

**Files:**

- Create: `tests/docs/test_provider_template_order.py`
- Modify: `config.example.toml:1-1086`、`config.youcom-free.fragment.toml:1-22`、`tests/support/template_config.py:38-323`
- Modify: `tests/docs/test_documented_config.py:590-635`、`tests/docs/test_documented_config.py:1758-1788`、`tests/docs/test_documented_config.py:2619-2676`
- Modify: `tests/docs/test_documented_config.py:2534`、`tests/docs/test_installation_template.py:300-375`
- Test: `tests/docs/test_provider_template_order.py`、`tests/docs/test_documented_config.py`、`tests/unit/test_live_config.py`
- Test: `tests/runtime/test_provider_defaults.py`
- Docs: `docs/provider-rate-limits.md:205-245`、`docs/youcom-free-mcp.md`

- [ ] **Step 1: 写一个失败测试**

在 `tests/docs/test_provider_template_order.py` 写 `test_provider_groups_and_member_tables_precede_consumers`。用原始文本建立表头及注释块顺序，再以 `tomllib` 解析独立对照。先断言每家公共设置在 credentials 前、所有 credentials 在 instances 前，之后才出现全局配置。将一段注释、标记或子表错移作反例。手写另一种合法顺序直接给解析器，仍应成功。

- [ ] **Step 2: 核对失败原因**

```bash
uv run --locked --extra mcp pytest -q tests/docs/test_provider_template_order.py::test_provider_groups_and_member_tables_precede_consumers -v
```

预期测试失败。主模板第 30 行就出现 fetch，多家实例先于凭据，可选 LLM 块夹在处理池后。

- [ ] **Step 3: 实现最小改动**

```text
固定 38 家 Native 的原相对顺序，逐家移动凭据及附属注释，再放完整实例块
保留 You.com REST 主块，免费 MCP 替换块与单独 fragment 同序，完整替换而非追加
放置 openai_main 和注释的 judge 实例，再依次放三个可选 LLM 的 BEGIN/END 完整区间
随后放 Antigravity，最后依次为 input_limits、fetch、fetch_llm 含各阶段及引用、retry
把 judge 的阶段引用移到处理池区域，注释说明两处需同时启用，校验去注释后真实归属
同步调整 “before credentials” 等位置说明，两家附录提供商继续只在 rate-limits 附录
用预先固定的 _WEB、_ACADEMIC、独立实例名和配额期望比较解析值和启用清单
分别解开 openai_responses、anthropic_messages、gemini_interactions、独立 judge 及 You.com 替换块
逐版核对代理、地址、环境引用、模型、默认值、配额、Fetch 顺序、共享与各阶段候选
```

- [ ] **Step 4: 验证目标行为和回归**

```bash
uv run --locked --extra mcp pytest -q tests/docs/test_provider_template_order.py::test_provider_groups_and_member_tables_precede_consumers -v &&
uv run --locked --extra mcp pytest -q tests/docs/test_provider_template_order.py tests/docs/test_documented_config.py tests/unit/test_live_config.py tests/runtime/test_provider_defaults.py tests/docs/test_installation_template.py &&
uv run --locked --extra mcp pytest -q
```

主模板 67 行实例、35 行启用及 34 项公开投影不变。可选块按各自预期增减，禁用行不会被意外启用，原样例的每个字段仍归属原对象。定向与全量离线测试均无失败。

- [ ] **Step 5: 绿灯后整理**

复用 `assert_fresh_template` 和 `assert_template_resolution`。更新 `_v9_request_options` 及示例提取逻辑中的例外名称，不把模板排版写成 TOML 解析要求。复跑 `uv run --locked --extra mcp pytest -q`，预期仍无失败。

### Task 28: 安装校验、迁移说明和当前示例同步（A §§3.1–3.2、6，T §3）

**Files:**

- Modify: `README.md:51-255`、`README.md:296-304`、`README.md:421-456`
- Modify: `README.md:737-771`、`README.md:1291-1398`、`README.md:1787-1835`
- Modify: `docs/public-interface.md:27`、`docs/public-interface.md:144-168`、`docs/public-interface.md:383-417`
- Modify: `docs/public-interface.md:600-685`、`docs/provider-rate-limits.md`、`docs/youcom-free-mcp.md`
- Modify: `CHANGELOG.md:9-11`、`tests/integration/README.md`、`README.md:1842-1880`
- Modify: `docs/public-interface.md:526-536`、`docs/public-interface.md:748-756`
- Test: `tests/docs/test_installation_template.py`、`tests/docs/test_installation_contract.py`、`tests/docs/test_documented_config.py`
- Test: `tests/docs/test_provider_template_order.py`、`tests/docs/test_open_source_contract.py`
- Read: `CONTRIBUTING.md`、`tests/support/installation_smoke.py`

- [ ] **Step 1: 写一个失败测试**

在 `tests/docs/test_installation_template.py` 写 `test_installer_rejects_agent_root_settings_before_creating_config`。通过当前 README 安装脚本的隔离测试，模拟版本匹配但把 Agent 启动字段放回根表的下载内容。断言拒绝并且目的文件不存在。另测已存在配置和悬空链接不下载、不覆盖，以及三家提供商旧写法的定向文档检查。

- [ ] **Step 2: 核对失败原因**

```bash
uv run --locked --extra mcp pytest -q tests/docs/test_installation_template.py::test_installer_rejects_agent_root_settings_before_creating_config -v
```

预期测试失败。原 `check_instances` 主要检查 Agent 的接口和实例形状，不能识别旧根字段与新成员混写。

- [ ] **Step 3: 实现最小改动**

```text
保留版本、包名、DBLP 标识、处理引用及排他安装保护，调整受改动模板结构影响的检查
只校验与本次版本相匹配的候选模板受影响的关键形状，不在安装脚本复制完整注册表或运行预检
现行说明统一用 provider + instance 选择，解释 endpoint、interface、MCP 工具和凭据传输
列出 ZenRows、Context.dev、Nimble 的精确手工修改，注明 Exa 和其他同名键保留
给出一个单成员和一个多入口示例，两种策略、逐组一次、等待与执行时间及账号隔离责任
说明启用条件、四个处理阶段、禁用校验、可选 CA、默认摘要和 --verbose、唯一健康例外
写明备份、在副本上手动修改、doctor、重启、CLI/MCP status、恢复匹配包和备份的顺序
按提供商和字段扫描现行帮助、模板、适配器、正向样例及探针，不误伤 Brave、其他 scrape 和实例名
CHANGELOG 的 Unreleased 说明配置和默认输出变化，不改已发布历史、价格或软件版本
```

- [ ] **Step 4: 验证目标行为和回归**

```bash
uv run --locked --extra mcp pytest -q tests/docs/test_installation_template.py::test_installer_rejects_agent_root_settings_before_creating_config -v &&
uv run --locked --extra mcp pytest -q tests/docs tests/unit/test_package_layout.py tests/unit/test_live_config.py &&
uv run --locked --extra mcp pytest -q
```

新安装片段可执行，旧配置升级前后字节一致，文档 TOML 与选择器通过真实解析。过时写法只留在明确迁移说明、错误检测、历史和负向场景。定向与全量离线测试均无失败。

- [ ] **Step 5: 绿灯后整理**

保留现有文档标题锚点、可执行代码块及相对链接。使用 `uv run --group docs --extra mcp python scripts/build_docs.py` 核对构建成功。复跑 `uv run --locked --extra mcp pytest -q`，预期仍无失败。

### Task 29: 经 CLI 与 MCP 验证业务结果和缓存（A §§5.3–5.6，E §5.3）

**Files:**

- Create: `tests/acceptance/test_endpoint_doctor_workflows.py`
- Test: `tests/acceptance/test_endpoint_doctor_workflows.py`、`tests/acceptance/test_agent_search_workflows.py`、`tests/acceptance/test_instance_fetch.py`
- Test: `tests/acceptance/test_credential_pool_fetch_state.py`、`tests/mcp/test_shared_daemon.py`、`tests/orchestrators/test_url_fetch_singleflight.py`
- Test: `tests/orchestrators/test_url_fetch_flow.py`
- Read: `tests/support/acceptance.py`、`tests/support/instance_gateway.py`、`tests/mcp/_support.py`
- Read: `src/agent_search_gateway/search/plan.py:128-158`、`src/agent_search_gateway/search/execution.py:262-369`、`src/agent_search_gateway/fetch/options.py`
- Read: `src/agent_search_gateway/fetch/workflow.py:57-222`、`src/agent_search_gateway/fetch/sources.py:88-137`、`src/agent_search_gateway/storage/url_store.py`

- [ ] **Step 1: 写一个失败测试**

在 `tests/acceptance/test_endpoint_doctor_workflows.py` 写 `test_agent_business_rejection_never_reopens_the_pool`。在隔离守护进程中用 A 返回终态成功但不可解析的 Markdown，B 设置为一旦执行就留下失败标记。先由 CLI 发出单实例 Search，再在独立的新池中用 MCP 重放。对 Fetch 增加已获得正文但 judge 拒绝的对照和另一可用来源。

- [ ] **Step 2: 核对失败原因**

```bash
uv run --locked --extra mcp pytest -q tests/acceptance/test_endpoint_doctor_workflows.py::test_agent_business_rejection_never_reopens_the_pool -v
```

若错误地把解析或判定放进池回调会启动 B。对照组中把 A 改成执行失败时必须观察 B，证明观察器可区分两层切换。

- [ ] **Step 3: 实现最小改动**

```text
通过 asg search --keywords graph --providers '{"context_dev":[{"instance":"web_search"}]}' 和同义 MCP 请求验证保留选择器
分别调用 Fetch 和 Status，Fetch 用配置的启用项、fetch.order 与明确 URL 隔离目标，不传 Search 选择器
不合法选择、命令或凭据覆盖提前拒绝，非法 Fetch 选项在查缓存和合并在途请求之前失败
Search 混合成功发布有效批次，区分合法空批次、空 CLI 响应、no_search_providers 与 all_providers_failed
全部执行失败时比较结果目录前后集合，成功时比较 CLI 路径内容与 MCP 受限读取
Fetch 测缓存命中、无支持来源、组耗尽转下一来源、拒绝与执行故障并存、纯执行失败和后处理失败
内容拒绝沿不可用状态，纯执行故障不污染永久状态，后续可恢复。无来源的缓存未命中报 no_url_fetch_providers
让仅搜索配置的已有正文经过 judge、content_clean、safety 及带 focus 的 focus_summary
保留同 URL 与 focus 的合并和按 URL 串行，验证 URL 状态和重试后的实际来源次数
```

- [ ] **Step 4: 验证目标行为和回归**

```bash
uv run --locked --extra mcp pytest -q tests/acceptance/test_endpoint_doctor_workflows.py::test_agent_business_rejection_never_reopens_the_pool -v &&
uv run --locked --extra mcp pytest -q tests/acceptance/test_endpoint_doctor_workflows.py tests/acceptance/test_agent_search_workflows.py tests/acceptance/test_instance_fetch.py tests/acceptance/test_credential_pool_fetch_state.py tests/mcp/test_shared_daemon.py tests/orchestrators/test_url_fetch_singleflight.py tests/orchestrators/test_url_fetch_flow.py &&
uv run --locked --extra mcp pytest -q
```

每次成功终态后不再开启该实例的凭据切换。CLI、MCP 输出格式、已有错误、禁用项过滤、缓存恢复与业务文件归属均正确。定向与全量离线测试均无失败。

- [ ] **Step 5: 绿灯后整理**

将工作流对照集中在真实入口。只在观测出差异时修改上述对应业务模块，不修改客户端协议。复跑 `uv run --locked --extra mcp pytest -q`，预期仍无失败。

### Task 30: 验证完整错误链、调试日志和前端隐私（E §6，T §6）

**Files:**

- Modify: `src/agent_search_gateway/daemon/server.py:245-267`、`src/agent_search_gateway/doctor/checks.py:64-129`、`src/agent_search_gateway/config/validation.py:52-85`
- Modify: `src/agent_search_gateway/providers/agent/antigravity_cli.py:391-478`
- Test: `tests/acceptance/test_endpoint_doctor_workflows.py`、`tests/daemon/test_daemon_debug.py`、`tests/doctor/test_diagnostics.py`
- Test: `tests/observability/test_agent_event_logging.py`、`tests/observability/test_agent_argv_preview.py`、`tests/observability/test_provider_option_privacy.py`
- Test: `tests/observability/test_redaction.py`
- Read: `src/agent_search_gateway/observability/context.py`、`src/agent_search_gateway/observability/diagnostics.py`、`src/agent_search_gateway/observability/body_preview.py`
- Read: `src/agent_search_gateway/runtime/privacy.py`

- [ ] **Step 1: 写一个失败测试**

在 `tests/acceptance/test_endpoint_doctor_workflows.py` 写 `test_mixed_debug_start_never_exposes_member_settings`。给 HTTP 密钥、联系邮箱、代理、查询串、命令参数、成员专属变量、CLI 回显、未知键和带控制字符的名称各放一个不同的合成标记。使第一组失败再切换，打开 DEBUG，采集报告、日志、stdout、stderr、异常 cause/context、CLI 和 MCP 响应。另测禁用声明的详细报告。

- [ ] **Step 2: 核对失败原因**

```bash
uv run --locked --extra mcp pytest -q tests/acceptance/test_endpoint_doctor_workflows.py::test_mixed_debug_start_never_exposes_member_settings -v
```

未经筛选的诊断会泄漏标记，或把 Agent 当 HTTP 凭据而启动失败。若未泄漏，向测试收集器单独插入一条合成泄漏，验证能定位具体渠道。

- [ ] **Step 3: 实现最小改动**

```text
以提供商种类和成员类型收窄 HTTP secret 注册，Agent pass_env 只加入当次 launch 的 SecretRedactor
只在展示边界转义控制字符，未知字段仅给父位置和白名单，合法环境名也不打印值
成员选择、切换、清理沿用 provider、instance、index、stage、耗时与允许原因
保留 private options、私有模型、argv 回显和有界正文预览保护，屏蔽原始流及带参 URL
在异常处理块之外构造面向调用方的安全失败，避免解析异常或 OS 错误进入可见链
检查第二成员没有继承第一成员附加变量，公开清单没有成员、命令或环境
```

- [ ] **Step 4: 验证目标行为和回归**

```bash
uv run --locked --extra mcp pytest -q tests/acceptance/test_endpoint_doctor_workflows.py::test_mixed_debug_start_never_exposes_member_settings -v &&
uv run --locked --extra mcp pytest -q tests/acceptance/test_endpoint_doctor_workflows.py tests/daemon/test_daemon_debug.py tests/doctor/test_diagnostics.py tests/observability tests/mcp/test_shared_daemon.py &&
uv run --locked --extra mcp pytest -q
```

各隐私标记在禁止渠道出现零次，原始控制字符不能伪造第二行。安全路径、索引、允许原因及既有调试字段仍可用，启动和关闭成功。定向与全量离线测试均无失败。

- [ ] **Step 5: 绿灯后整理**

沿用集中脱敏器，去掉重复或过宽的过滤。检查测试失败信息本身不输出观察到的秘密。复跑 `uv run --locked --extra mcp pytest -q`，预期仍无失败。

### Task 31: 离线证明六个上游探针能发现错误请求（T §§2.2、7）

**Files:**

- Modify: `tests/integration/_live_nimble_context_valyu.py:51-222`、`tests/integration/_live_nimble_context_valyu.py:382-469`、`tests/integration/test_live_zenrows_decodo.py:128-164`
- Modify: `tests/integration/test_live_zenrows_decodo.py:507-522`、`tests/support/live_config.py:47-59`、`tests/support/live_config.py:197-243`
- Test: `tests/unit/test_live_nimble_context_valyu_validation.py`、`tests/unit/test_zenrows_decodo_live_evidence.py`、`tests/unit/test_live_config.py`
- Read: `tests/integration/test_live_context_dev.py`、`tests/integration/test_live_nimble.py`、`tests/acceptance/test_nimble_context_valyu.py:32-77`

- [ ] **Step 1: 写一个失败测试**

在 `tests/unit/test_live_nimble_context_valyu_validation.py` 写 `test_observer_rejects_duplicate_search_fields_before_transport`。在 `test_exact_guard_stops_unapproved_requests_before_transport` 的请求构造边界注入两个同名 query，末项与合法值相同，检查底层 transport 零次调用。逐项变异旧路由、旧主机、错误操作、认证位置、请求类型、ZenRows 模式和响应 URL。只用合成数据。

- [ ] **Step 2: 核对失败原因**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_live_nimble_context_valyu_validation.py::test_observer_rejects_duplicate_search_fields_before_transport -v
```

预期测试失败。当前 Probe.request 用普通 json.loads，重复字段取最后一项，可能把损坏的请求当成正确请求。

- [ ] **Step 3: 实现最小改动**

```text
用 unique_fields 或等价严格解码，保留独立的地址、方法、认证、操作与 JSON 类型期望
Context.dev 选择 web_search 实例但断言 search 端点。新 Search 与原 web_scrape 单独判定
Nimble 先验证模板基址，再按 search 与 extract 核对原请求，旧主机不能作为重试目标
ZenRows 两项都 GET /v1/，只有 Search 探针额外启用 mode=auto，独立检查目标和输出选项
用业务结果、标题和 URL 或目标正文证明成功，覆盖空结果、错 URL、业务失败及损坏响应
记录命令数、HTTP 尝试、结果及关闭状态，固定样本的模拟运行不得访问网络
保留原预算，Context.dev 和 Nimble 的助手 attempts=2、timeout=15，ZenRows attempts=1
```

- [ ] **Step 4: 验证目标行为和回归**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_live_nimble_context_valyu_validation.py::test_observer_rejects_duplicate_search_fields_before_transport -v &&
uv run --locked --extra mcp pytest -q tests/unit/test_live_nimble_context_valyu_validation.py tests/unit/test_zenrows_decodo_live_evidence.py tests/unit/test_live_config.py tests/acceptance/test_nimble_context_valyu.py tests/acceptance/test_zenrows_decodo.py &&
uv run --locked --extra mcp pytest -q
```

每种错误在预期边界被拦截，两个旧地址在正向场景均无访问，六个业务节点均能收集。统计不含正文、密钥或完整带参 URL。定向与全量离线测试均无失败。

- [ ] **Step 5: 绿灯后整理**

保留观察器与生产请求构造之间的独立性。核对 `_SEARCH` 由验收样例导入、`_BASE` 由实测助手持有，两者都不能从待测客户端采集期望。复跑 `uv run --locked --extra mcp pytest -q`，预期仍无失败。

### Task 32: 限制实测 Agent 入口并验证命令选择（T §§5、7）

**Files:**

- Modify: `tests/integration/test_live_rate_limits_and_inputs.py:310-350`、`tests/support/live_config.py:47-59`、`tests/support/live_config.py:197-244`
- Test: `tests/unit/test_live_smoke_validation.py`、`tests/unit/test_live_config.py`、`tests/runtime/test_agent_credential_pool.py`
- Read: `tests/support/agent_cli.py`、`src/agent_search_gateway/providers/agent/runner.py`

- [ ] **Step 1: 写一个失败测试**

在 `tests/unit/test_live_smoke_validation.py` 写 `test_agent_probe_uses_only_the_selected_template_member`。在临时配置副本中声明 A、B 两条成员及默认 Web 实例，给两条命令不同的标记，只允许合成程序运行。经现有大输入探针验证选中入口、模型和超时，若首条不存在断言零次尝试。探针不借用真实登录状态。

- [ ] **Step 2: 核对失败原因**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_live_smoke_validation.py::test_agent_probe_uses_only_the_selected_template_member -v
```

任务 16 已迁移基本字段。用分别可用和失效的 A 核对实测边界，若自动改选 B 或遗漏首条的 pass_env，观察断言应失败。

- [ ] **Step 3: 实现最小改动**

```text
selected_template 仍按 InstanceKey("antigravity","web") 选实例，不从 endpoint 推导名字
探针只取该模板副本的一条目标 credential，读取其 command、timeout_seconds、pass_env 和限额，保留探针原有超时上限及受控代理变量传递
复用既有合成文章、输入准备和首尾标记，记录字节数和一次创建尝试，不记录提示词
命令不存在则明确跳过，不试其他入口，不自动启用整个提供商集合
验证多成员切换仍由离线池用例承担，保留集成测试 opt-in 条件
```

- [ ] **Step 4: 验证目标行为和回归**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_live_smoke_validation.py::test_agent_probe_uses_only_the_selected_template_member -v &&
uv run --locked --extra mcp pytest -q tests/unit/test_live_smoke_validation.py tests/unit/test_live_config.py tests/runtime/test_agent_credential_pool.py tests/providers/agent &&
uv run --locked --extra mcp pytest -q
```

合成 A 恰启动一次，B 零次，选中的模型、输入上限与环境不串组。缺失命令不会启动其他程序，未改写模板。定向与全量离线测试均无失败。

- [ ] **Step 5: 绿灯后整理**

确保测试辅助代码只在测试进程内限制入口，不向业务请求增加成员参数。复跑 `uv run --locked --extra mcp pytest -q`，预期仍无失败。

## 实施后的验收与交付（T §§7–8）

### 本地离线与构建

- [ ] 执行以下命令，分别记录执行环境、返回码、通过、失败和跳过数。确认文档首页及 API 页面生成，版本标记已替换。依赖审计需要公告源，依赖同步、构建和安装也可能需要包源。将这些外部依赖与离线业务测试分开报告。

```bash
export WEB_SEARCH_RUN_INTEGRATION=0 ASG_RUN_INSTALLATION_SMOKE=0
uv sync --locked --group dev --extra mcp
uv audit --locked --preview-features audit-command
uv run --extra mcp ruff format --check src tests scripts
uv run --extra mcp ruff check .
uv run --extra mcp mypy src tests scripts
uv run --extra mcp pytest -v
uv run --group docs --extra mcp python scripts/build_docs.py
test -f site/index.html
test -f site/api/agent_search_gateway.html
! grep -F '{{PROJECT_VERSION}}' site/index.html
```

- [ ] 用独立临时目录构建并安装同一个 wheel 的基础版和 MCP 版，避免碰到现有工具或旧 wheel。以下脚本在子 shell 内运行，预期各产生一个 wheel 和源码包，两个模式均通过入口测试。只清理本次创建的测试目录。

```bash
(
set -eu
work="$(mktemp -d)"
trap 'rm -rf -- "$work"' EXIT
uv build --out-dir "$work/dist"
set -- "$work"/dist/*.whl
test "$#" -eq 1
test -f "$1"
wheel="$1"
set -- "$work"/dist/*.tar.gz
test "$#" -eq 1
test -f "$1"
for mode in base mcp; do
  export UV_TOOL_DIR="$work/$mode/tools" UV_TOOL_BIN_DIR="$work/$mode/bin"
  requirement="$wheel"
  if test "$mode" = mcp; then
    requirement="$(python -c 'from pathlib import Path; import sys; print("agent-search-gateway[mcp] @ " + Path(sys.argv[1]).resolve().as_uri())' "$wheel")"
  fi
  uv tool install "$requirement"
  "$UV_TOOL_BIN_DIR/agent-search-gateway" --help
  "$UV_TOOL_BIN_DIR/agent-search-gateway" start --help
  "$UV_TOOL_BIN_DIR/asg" doctor --help
  "$UV_TOOL_DIR/agent-search-gateway/bin/python" tests/mcp/wheel_smoke.py --mode "$mode" --bin-dir "$UV_TOOL_BIN_DIR"
done
)
```

### 目标上游

- [ ] 首先关闭实测，执行任务 31、32 的观察器测试并核实六个节点。预期 `6 tests collected`，业务请求为零。

```bash
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -q --collect-only \
  tests/integration/test_live_context_dev.py \
  tests/integration/test_live_nimble.py \
  'tests/integration/test_live_zenrows_decodo.py::test_live_search[zenrows]' \
  'tests/integration/test_live_zenrows_decodo.py::test_live_fetch[zenrows]'
```

- [ ] 实施完成后，用测试稿指定的范围单独开启真实上游。只传公开输入，保留有界尝试和超时，不因某家失败扩大范围。ZenRows Search 探针显式启用 `mode=auto`，可能增加费用。`--capture=tee-sys` 用于查看这些探针的受限证据，只记录脱敏统计。

```bash
WEB_SEARCH_RUN_INTEGRATION=1 uv run --extra mcp pytest -q -rs --capture=tee-sys \
  tests/integration/test_live_context_dev.py \
  tests/integration/test_live_nimble.py \
  'tests/integration/test_live_zenrows_decodo.py::test_live_search[zenrows]' \
  'tests/integration/test_live_zenrows_decodo.py::test_live_fetch[zenrows]'
```

预期每家各一项 Search 和 Fetch 通过，实际 HTTP 尝试数单列，六个节点不保证只有六次请求。核对新地址调用数、旧地址零访问、目标 URL 与真实业务结果。合成后处理器只能证明目标上游链路。区分代理或网络、认证、额度、上游协议、实现缺陷和原因未明。收集、跳过、模拟或无法解释的空输出都不能记为实测成功。

- [ ] 若本地已有可用且已登录的 Antigravity 入口，可另用一次合成输入探针。预期所选 `antigravity.web` 入口仅启动一次且结果符合内容契约。没有条件时记录未验证。仅在两个真实独立入口之间实际发生切换时，才报告跨账号结果。重复填写同一个命令不提供这项证据。

```bash
WEB_SEARCH_RUN_INTEGRATION=1 uv run --extra mcp pytest -q -rs \
  tests/integration/test_live_rate_limits_and_inputs.py::test_live_agent_large_input
```

### 证据与完成条件

- [ ] 按 `.github/workflows/ci.yml` 分开记录 Linux Python 3.11、3.12、3.13、3.14 和 macOS Python 3.12，未在本机执行的组合留待实际 CI。质量、测试、文档、包和敏感信息扫描均应通过。核实已提交快照无敏感 URL，另记录 CI 的 TruffleHog 结果。

```bash
uv run --locked --extra mcp python scripts/check_sensitive_urls.py --base 23cb5c0 --head HEAD
```

- [ ] 将实施验收记录写入 `docs/designs/testings/20261229-provider-endpoints-doctor-verification.md`。逐项写明实际执行、未执行或阻塞，不得把预期复制为实测结果。仅提交本任务的改动，核对提交范围和最终工作树。

| 记录 | 必须能从证据复核的内容 |
|---|---|
| 端点与传输 | 按 provider、原键、目标键、interface 列 68 个绑定，注明默认接口、方法、主机、路径或工具、结果及新旧目的地次数。另列四条备用传输和四个 LLM 组合 |
| 配置与预检 | 主模板和各可选块的前后投影、例外差异、文件字节校验、修正前后选择器、两个命令的首错和完整汇总、重启前后状态 |
| 调度与业务 | 按策略、实例、成员记录预留、启动序列、峰值、许可、等待、切换原因及回收。标出缓存、候选和结果文件变化。分开预检、假 CLI 与真实 CLI |
| 回归与交付 | 提交、平台、命令、退出码、通过数、失败数、跳过数、未执行项。分开记录离线、构建安装、真实上游与远端 CI。失败注明影响和最小复现，不附原始敏感输出 |
