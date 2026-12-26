# Unified Provider Instance Configuration Implementation Plan

**Goal:** 接续本地历史迁移演练，统一三类实例声明、同池多协议和 CLI/MCP Status，与迁移工具一起在一个 PR 中准备 `0.29.0` 候选。

**Architecture:** [docs/designs/architectures/20261227-unified-instance-config.md](../architectures/20261227-unified-instance-config.md)

**Error handling:** [docs/designs/error-handlings/20261227-unified-instance-config.md](../error-handlings/20261227-unified-instance-config.md)

**Testing:** [docs/designs/testings/20261227-unified-instance-config.md](../testings/20261227-unified-instance-config.md)

---

## 两份计划中的第二份

在 `design-release-migration-instances-20261227` 直接接续[历史迁移计划](20261227-release-history-migration.md)的本地交接。复核 31 行冻结清单、6 个原件、25 个独立目标、两个安装固定项和试恢复记录。在同一分支继续开发，两份计划只提交一个 PR。不要合并历史提交，不推标签，不操作发布绑定、保护或 PyPI，无需 Owner 登录。

| 阶段 | 固定依据 | 验收边界 |
|---|---|---|
| 开发与联合 PR | 原 `v12.0.0` 提交 `19d01878b82f01f9b7b0af30f4222c50a4719970`、隔离演练的 `0.28.0` 对象 | 保存独立旧行为期望，运行新配置回归，主线候选直接设为 `0.29.0` |
| 合并后[手册 D](../../maintainers/20261227-release-and-instance-rollout.md) | 真实 `v0.18.0`、`v0.19.0` 和 `v0.28.0` | 在核准合并提交跑完整联网安装，另用真实历史版本复测旧行为。不得用演练替代 |
| 手册 F–G | 历史清理结论和控制提交 | 先确认默认安装 `0.28.0` 与保护恢复，再正式发布 `0.29.0` 并核验新的默认安装 |

以下路径相对工作树根，行号锚定 `301851fb711075135227ae8649a5afb38a743431`，后续按符号复核。A、E、T 分别指页首三份规格。所有复选框均为待执行事项。先设置 `export WEB_SEARCH_RUN_INTEGRATION=0 ASG_RUN_INSTALLATION_SMOKE=0` 并运行 `uv sync --locked --all-groups --extra mcp`、`uv run --locked --extra mcp pytest -q`，记录原有失败及跳过。后续命令沿用此环境，联网验收只对单次命令打开相应开关。

每个任务从一条命名测试开始。多行参数或附加故障按列出的顺序逐例重复五步，每次只让一个行为变红。先确认业务断言失败，导入、收集、拼写、缺环境都不算红灯。新增模块先用可观察的现有入口或明确的输出断言。已有行为直接保留为回归，若已通过就不修改生产代码来制造失败。只在绿灯后整理并按任务精确暂存，保留无关改动。

### Task 0: 留存改动前的行为样本

**Files:**

- Read: `config.example.toml:1-886`、`config.youcom-free.fragment.toml:1-16`
- Read: `tests/support/instance_config.py:29-114`、`tests/support/template_config.py:87-128`、`tests/support/endpoint_cases.py:18-90`
- Read: `tests/acceptance/test_llm_provider_failover.py:172-645`、`tests/support/instance_gateway.py:36-51`
- Read: `docs/designs/testings/20261227-unified-instance-config.md` §§1–2
- Read: `scripts/release_migration/targets.json`、`tests/support/installation_smoke.py` 和历史计划的本地交接记录

- [ ] 核对工作树和第一份计划交接的本地提交，检查未提交内容及清单摘要。确保项目仍为 `12.0.0`，本地演练的 `v0.28.0` 只以原 `v12.0.0` 提交为父。两个目标安装提交已写入测试，真实发布仍待执行。
- [ ] 分别在原提交的隔离检出与演练恢复的 `0.28.0` 目录执行下列旧版观察，比较当前工作树未改动实例前的结果。每次使用对应版本的依赖、模板、合成环境和模拟传输。DBLP 等纯版本标识单列差异，实例键、启用集合、引用与调度不得漂移。后续只在旧版重用此脚本，新版投影改用 `i.protocol`、`i.endpoint`。

```bash
uv run --locked --extra mcp python - <<'PY'
from collections import Counter
from pathlib import Path
from agent_search_gateway.config.loader import load_toml
from agent_search_gateway.config.resolve import resolve_config
from agent_search_gateway.providers.native.registry import builtin_definitions
from tests.support.endpoint_cases import BINDING_KEYS
from tests.support.template_config import stub_environment
data = load_toml(Path("config.example.toml"))
catalog = builtin_definitions()
cfg = resolve_config(data, catalog, stub_environment(data))
rows = [(p, i) for p in cfg.providers for i in p.instances]
print(len(catalog), sum(len(p.endpoints) for p in catalog.values()), len(BINDING_KEYS))
print(Counter((i.interface, i.enabled) for p, i in rows))
for p, i in rows:
    print(p.name, i.order, i.key.instance, i.interface, i.enabled,
          p.protocol, i.endpoint or p.api_endpoint, i.model, i.defaults)
print(cfg.fetch_order, cfg.fetch_llm)
PY
uv run --locked --extra mcp pytest -q tests/unit/test_instance_order.py tests/acceptance/test_unified_search.py tests/acceptance/test_instance_fetch.py tests/acceptance/test_llm_provider_failover.py tests/status
```

- [ ] 记录任务 9 的合成样例、独立期望、调用序列及原提交 ID。按相同输入比较 Search 展开、Fetch 候选和 processing 消耗。只保存模板白名单字段。保留可重放的旧版观察和环境记录供手册 D 使用，禁止在新解析器运行后重生成期望。

| 当前模板用途 | 启用 | 停用 | Status 项数 |
|---|---:|---:|---:|
| web | 17 | 15 | 17 |
| academic | 6 | 3 | 6 |
| fetch | 11 | 13 | 11 |
| resolve | 0 | 1 | 0 |
| processing | 1 | 0 | 0 |
| 合计 | 35 | 32 | 34 |

模板中 64 个 Native 实例加上 openai_main 的 web、processing 和 Antigravity 的 web。独立注册表期望为 40 个 Native 提供商、65 个端点、68 个绑定，另外四个绑定属于文档附录中的 scrapingdog、scrapegraphai。核对基线变化时逐项解释，不靠总数判定。You.com 免费片段单独比较，不能改变主模板的默认集合。

## 实施结构与顺序

先建纯声明校验和按实例绑定的资源，再让全部现有入口一次切换语法。任务 1–6 的新校验直接由小样例驱动，生产加载入口仍消费原格式。任务 7–8 先移除运行时对提供商协议的依赖。任务 9–10 对齐样例并在一次变更中切换 TOML、解析器、使用方和关联测试。切换时删除旧展开逻辑，禁止运行时双读、自动迁移、开关兼容或给非法输入补字段。之后以正常加载入口做端到端验证。对已经成立的约束只加回归证据。

| 文件 | 最终责任与接口 |
|---|---|
| `src/agent_search_gateway/config/declarations.py`、`src/agent_search_gateway/config/migration.py`、`src/agent_search_gateway/config/validation.py` | `parse_declarations(data, catalog) -> tuple[ProviderDeclaration, ...]`。先校验旧形状，再按数组下标形成显式行，最后检查启用所需默认参数。唯一身份 `InstanceKey(provider, name)` 的字段仍为 `.provider`、`.instance` |
| `src/agent_search_gateway/config/connections.py`、`src/agent_search_gateway/config/references.py`、`src/agent_search_gateway/config/resolve.py` | 保持 `resolve_config(data, catalog, environ) -> ResolvedConfig`，保留一份凭据序列、共享额度、有效引用和有序 Fetch 目录 |
| `src/agent_search_gateway/contracts/execution.py`、`src/agent_search_gateway/providers/llm/pooled.py` | 定义 `LLMPair = tuple[str, str]` 和 `LLMAdapters = Mapping[LLMPair, PreparedLLMClient]`。`PooledLLMClient` 固定一个组合，多个组合共享同一个 `CredentialPool[LLMAdapters]` |
| `src/agent_search_gateway/runtime/resources.py`、`src/agent_search_gateway/runtime/bindings.py`、`src/agent_search_gateway/runtime/assembly.py` | `ResolvedInstance.protocol` 和 `.endpoint` 表达组合。每凭据复用一个 HTTP 执行器。`ProviderResources.target` 的 LLM 分支持有组合到客户端的只读映射。`BoundInstance(resolved, target)` 无第二份协议状态 |
| `src/agent_search_gateway/search/plan.py`、`src/agent_search_gateway/fetch/options.py`、`src/agent_search_gateway/fetch/generated.py`、`src/agent_search_gateway/fetch/processing.py`、`src/agent_search_gateway/llm/stages.py` | 复用现有 `LLMInvocation`、`PreparedInput`、请求选项与候选调度。实例绑定决定适配器，模型和覆盖仅属于本次调用 |
| `src/agent_search_gateway/contracts/inventory.py`、`src/agent_search_gateway/runtime/inventory.py`、`src/agent_search_gateway/cli/output.py`、`src/agent_search_gateway/mcp/adapter.py` | 只导出已绑定的公开行，严格解码完整清单。结果为空、不可用与离线各自保留原有表示 |
| `tests/support/instance_config.py`、`tests/support/template_config.py`、`tests/support/live_config.py`、`tests/support/endpoint_cases.py` | 分开小型新旧样例、独立模板预期、实测模板选取和注册表能力预期。避免从被测实现生成预期 |
| `tests/integration/test_installation_smoke.py`、`tests/support/installation_smoke.py`、`tests/docs/test_installation_contract.py` | 继承历史任务 16 的标签固定项。候选安装按 `test_candidate_` 独立运行，正式标签套件在手册 D 完整执行 |
| `pyproject.toml`、`src/agent_search_gateway/__init__.py`、`uv.lock`、`config.example.toml`、`README.md` | 任务 28 一次同步主线候选版本，保持历史对象与发布控制不变 |

### 实例字段和不变量

| 位置 | 允许的字段与用途 |
|---|---|
| 共用 | `[[providers.<provider>.instances]]`。每行必填非空字符串 `name`、`interface`。`enabled` 只接受布尔，省略为 true。区分大小写，按声明顺序，跨端点、跨用途、跨开关同一提供商内名称唯一 |
| Native | 必填 `endpoint`。仅用本提供商支持的 web、academic、fetch 或 resolve 绑定，按绑定决定 `extra_body`。拒绝通用 model、protocol |
| LLM | 提供商保留 `type = "llm"`。每行必填 protocol 和 endpoint。用于 web、academic、fetch、processing，启用必填 model。参数按组合检查。禁用也检查显式值 |
| Agent | 仅 web、academic、fetch。model 可省略，沿用程序默认值，拒绝 protocol、endpoint、extra_body。命令、环境、超时和进程限制在提供商级 |
| 资源 | 代理、策略与共享连接选项留在提供商。地址、认证环境变量引用和额度留在各凭据。全部可用成员均可能服务每个启用实例。无凭据子集、能力探测、模型发现、新协议或请求级新选择器 |


### Task 1: 统一数组行、显式身份和开关

**Files:**

- Modify: `src/agent_search_gateway/config/declarations.py:43-105`
- Modify: `src/agent_search_gateway/config/declarations.py:169-205`
- Modify: `src/agent_search_gateway/config/validation.py:13-46`
- Read: `src/agent_search_gateway/contracts/instances.py:19-31`
- Docs: `docs/designs/architectures/20261227-unified-instance-config.md` §3.1
- Test: `tests/unit/test_unified_provider_config.py`

- [ ] **Step 1: Write the failing test**

在 `test_explicit_disabled_row_reserves_its_name` 中，直接喂两行 Linkup TOML，第一行禁用，第二行换用途但重名。断言 `config_error` 同时指向 `providers.linkup.instances[0]` 和 `[1]`。再逐例换成大小写差异、跨提供商同名。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_unified_provider_config.py::test_explicit_disabled_row_reserves_its_name
```

预期失败于旧路径无法按统一数组定位两条声明。

- [ ] **Step 3: Describe the minimal implementation**

```text
在 declarations 建立供三类共用的行读取函数，从 parse_instance_tables(data, catalog) 逐步接入，任务 6 完成整体验证，先要求 instances 为表数组、每项为表，生成零基 path 和 order
显式取 name 和 interface，拒绝缺失、空白和非字符串，调用 _instance_key，保留字符串原值
新行只在 enabled 缺键时给 True，拒绝数字和字符串。每提供商一份 sources，禁用行也参与重名检查
按行顺序输出，不用端点分组排序
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_unified_provider_config.py::test_explicit_disabled_row_reserves_its_name && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。再测单表、非表元素、数字或字符串开关。三类实例在启用与停用情况下均定位到完整字段。

- [ ] **Step 5: Refactor (keep tests green)**

复用索引和安全路径函数。旧入口的开关语义保留至任务 10，新行不补名称或用途。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 2: 从显式 Native 行解析能力与参数

**Files:**

- Modify: `src/agent_search_gateway/config/declarations.py:106-124`
- Modify: `src/agent_search_gateway/config/declarations.py:206-251`
- Modify: `src/agent_search_gateway/config/migration.py:123-147`
- Read: `src/agent_search_gateway/providers/native/registry.py:49-101`
- Read: `src/agent_search_gateway/contracts/instances.py:44-125`
- Test: `tests/providers/test_registry.py`
- Test: `tests/unit/test_unified_provider_config.py`

- [ ] **Step 1: Write the failing test**

在 `test_linkup_instances_keep_interleaved_declaration_order` 中，输入 Linkup 的 standard/search/web、page/fetch/fetch、deep/search/web，两个 Search 配不同 depth。核对名称、用途、order、绑定和独立默认值。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_unified_provider_config.py::test_linkup_instances_keep_interleaved_declaration_order
```

预期失败于旧端点数组不能保留 search、fetch、search 的交错顺序。

- [ ] **Step 3: Describe the minimal implementation**

```text
显式取 endpoint，用注入的 catalog[provider].endpoints[endpoint].bindings[interface] 查唯一绑定
只接受该绑定支持的 interface、extra_body，无策略时显式参数也拒绝
调用 _native_defaults 校验已填字段。保留 binding、policy 和 defaults 深拷贝，必需默认值留给激活检查
构造 ResolvedInstance，Native 无协议。注册表 default_interface 不用于补全配置
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_unified_provider_config.py::test_linkup_instances_keep_interleaved_declaration_order && uv run --locked --extra mcp pytest -q tests/providers/test_registry.py tests/providers/academic/test_registry_defaults.py && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。覆盖禁用缺 endpoint、未知端点、错误接口、通用 model/protocol、受保护字段、Valyu search 两种用途和仅 Fetch 无 depth。

- [ ] **Step 5: Refactor (keep tests green)**

复用已有工厂与参数策略，保留可选认证和输入绑定。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 3: 将 LLM 协议、端点和默认策略绑定在行上

**Files:**

- Modify: `src/agent_search_gateway/config/declarations.py:55-93`
- Modify: `src/agent_search_gateway/config/declarations.py:159-166`
- Modify: `src/agent_search_gateway/config/declarations.py:254-334`
- Read: `src/agent_search_gateway/providers/llm/options.py:10-113`
- Test: `tests/providers/llm/test_options.py`
- Test: `tests/unit/test_config_llm.py`

- [ ] **Step 1: Write the failing test**

在 `test_one_llm_provider_accepts_distinct_instance_pairs` 中，给同一自定义 LLM 声明 responses/web、chat_completions/processing、messages/academic、interactions/fetch。核对四行各自的组合、模型和参数策略。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_config_llm.py::test_one_llm_provider_accepts_distinct_instance_pairs
```

预期失败于旧实现先在提供商上寻找协议和 api_endpoint。

- [ ] **Step 3: Describe the minimal implementation**

```text
在 ResolvedInstance 增加可空 protocol，复用 endpoint。对 LLM 行要求两个非空字段且 pair 属于 LLM_PROTOCOL_PAIRS
只对 LLM 开放 processing；显式 model 总要合法，无模型的禁用行没有 invocation
逐行调用 _llm_defaults、search_llm_option_error(..., require_defaults=False) 和 llm_policy(*pair)
同模型与相同用途允许不同名称和参数。保持 invocation 与 defaults 独立，不向请求契约增加字段
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_config_llm.py::test_one_llm_provider_accepts_distinct_instance_pairs && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。分别测试跨协议错配、空模型、禁用缺模型、保留键、非法 store/stream、Messages 的布尔或零 max_tokens。

- [ ] **Step 5: Refactor (keep tests green)**

复用现有四组合定义。将成对读取与错误定位放在声明层。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 4: 保留 Agent 进程边界和省略模型的语义

**Files:**

- Modify: `src/agent_search_gateway/config/declarations.py:127-156`
- Modify: `src/agent_search_gateway/config/declarations.py:266-334`
- Read: `src/agent_search_gateway/providers/agent/options.py`
- Read: `src/agent_search_gateway/providers/agent/runner.py`
- Test: `tests/providers/agent/test_antigravity_cli.py`
- Test: `tests/unit/test_config_agent.py`

- [ ] **Step 1: Write the failing test**

在 `test_named_agent_without_enabled_becomes_active` 中，提交已有名称、用途且省略开关和模型的 Antigravity 行。断言启用且 AgentInvocation.model 为 None。显式 false 的另一行没有调用。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_config_agent.py::test_named_agent_without_enabled_becomes_active
```

预期失败于相同结构在旧版省略开关时停用。

- [ ] **Step 3: Describe the minimal implementation**

```text
沿用内置 antigravity 和 _agent_provider，命令为安全可执行名或路径，限制和 pass_env 仍在提供商
逐行只允许 name、interface、enabled、model，用 _agent_model 验证显式模型
仅支持三种公开用途，拒绝协议、端点、extra_body。未指定模型时沿用程序默认值
仅按新规则解释结构上无法区分的旧行，不回写配置
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_config_agent.py::test_named_agent_without_enabled_becomes_active && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。非法命令、模型、类型、错位字段均失败。解析期间零进程启动。

- [ ] **Step 5: Refactor (keep tests green)**

分开共用字段与 Agent 专用校验。为重启警示保留该原始输入。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 5: 拒绝旧语法、新旧混写与错层字段

**Files:**

- Modify: `src/agent_search_gateway/config/migration.py:8-35`
- Modify: `src/agent_search_gateway/config/migration.py:57-147`
- Modify: `src/agent_search_gateway/config/validation.py:13-80`
- Modify: `src/agent_search_gateway/config/declarations.py:169-191`
- Test: `tests/unit/test_config_llm.py`
- Test: `tests/unit/test_config_agent.py`
- Test: `tests/unit/test_unified_provider_config.py`

- [ ] **Step 1: Write the failing test**

在 `test_legacy_native_array_wins_over_incomplete_new_row` 中，原样传入 `[[providers.linkup.search]]` 和缺名称的新行。要求先报旧数组路径并提示 `[[providers.linkup.instances]]`、`endpoint = "search"`、名称和用途。未知字段中的敏感标记不能出现。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_unified_provider_config.py::test_legacy_native_array_wins_over_incomplete_new_row
```

预期失败于旧结构的诊断仍指向端点数组或次序不符。

- [ ] **Step 3: Describe the minimal implementation**

```text
识别所有提供商类型后先扫描已知旧表和字段，再做行级完整性检查。内置名字不可冒充自定义 llm
只把注册端点对应的旧数组识别成旧声明；区分旧 fetch 单表、真实 fetch 数组和不认识的字段
提供商级 protocol、api_endpoint 及行内 api_endpoint 无条件拒绝，提示将 protocol 和 endpoint 明写到相关行
仍拒绝旧根、旧模型表、迁走的选项和连接错位。api_url、认证和额度指向 credentials，代理和策略指向提供商
仅显示安全的已知路径、零基下标和静态替换示例，未知键值、凭据及整表不进入异常链或日志
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_unified_provider_config.py::test_legacy_native_array_wins_over_incomplete_new_row && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。覆盖完整新字段混写、未知端点、已删除子表、非数组、错置 api_url 和私有键。

- [ ] **Step 5: Refactor (keep tests green)**

让新路径的迁移建议统一指向新结构。保留已有安全值转义。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 6: 分离结构、激活条件与精确引用

**Files:**

- Modify: `src/agent_search_gateway/config/declarations.py:337-363`
- Read: `src/agent_search_gateway/config/connections.py:223-284`
- Read: `src/agent_search_gateway/config/connections.py:305-400`
- Read: `src/agent_search_gateway/config/references.py:30-153`
- Read: `src/agent_search_gateway/config/resolve.py:24-48`
- Test: `tests/unit/test_instance_order.py`
- Test: `tests/unit/test_quota_identity.py`
- Test: `tests/unit/test_processing_references.py`

- [ ] **Step 1: Write the failing test**

在 `test_processing_reference_can_only_reach_enabled_llm_row` 中，两个提供商各有同名 processing 实例，仅一个启用。用新声明调用 `resolve_processing_pools`，断言禁用项的精确引用报错，启用项的四阶段引用保持身份。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_processing_references.py::test_processing_reference_can_only_reach_enabled_llm_row
```

预期失败于原声明不能产生新组合的 processing 索引。

- [ ] **Step 3: Describe the minimal implementation**

```text
组合纯函数 parse_instance_tables(data, catalog)，先完成旧格式检查及全部声明，再对启用行检查模型和 _require_defaults
Linkup Search 需要 depth，Fetch 无此要求。Messages 需要正整数 max_tokens。请求覆盖不能补救启动错误
沿用 bind_connections，逐成员验证 URL、认证、传输、查询键、匿名能力、选项和额度。禁用也验证显式设置
用相同声明运行 resolve_fetch_order 和 resolve_processing_pools，精确引用只接受启用且用途正确的项
允许合法的空提供商占位，拒绝重叠或重复，未列 Fetch 按声明次序追加。resolve 全局至多一个，每个阶段都有阶段池或公共池
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_processing_references.py::test_processing_reference_can_only_reach_enabled_llm_row && uv run --locked --extra mcp pytest -q tests/unit/test_unified_provider_config.py tests/unit/test_processing_references.py tests/unit/test_instance_order.py && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。把缺模型与后续重名并置，应先看到重名。再测禁用缺必需值、错误引用、重复 OA、空池、四个独立阶段和额度冲突。

- [ ] **Step 5: Refactor (keep tests green)**

保留纯解析和池引用算法。切换后用完整 `resolve_config` 重放上述输入。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 7: 为每个凭据创建按组合寻址的适配器集合

**Files:**

- Modify: `src/agent_search_gateway/contracts/execution.py:139-217`
- Modify: `src/agent_search_gateway/providers/llm/pooled.py:12-88`
- Modify: `src/agent_search_gateway/runtime/resources.py:174-258`
- Modify: `src/agent_search_gateway/runtime/resources.py:302-344`
- Modify: `src/agent_search_gateway/runtime/bindings.py:117-123`
- Modify: `src/agent_search_gateway/llm/stages.py:35-58`
- Modify: `src/agent_search_gateway/fetch/processing.py:380-401`
- Modify: `src/agent_search_gateway/config/declarations.py:266-334`
- Modify: `tests/support/template_config.py:84-128`
- Modify: `tests/support/llm_stages.py`
- Modify: `tests/support/native_llm.py`
- Test: `tests/runtime/test_pooled_providers.py`
- Test: `tests/scheduler/test_llm.py`
- Test: `tests/scheduler/test_llm_cancellation.py`
- Test: `tests/scheduler/test_llm_wait.py`
- Test: `tests/runtime/test_runtime_resources.py`

- [ ] **Step 1: Write the failing test**

在 `test_two_credentials_allocate_one_executor_each_for_all_active_pairs` 中，将任务 6 的新声明经过 `bind_connections` 交给 `HTTPPoolBuilder`。放入两份合成凭据、四个组合、重复模型和一个仅禁用组合的变体。计数真实 HTTP 客户端创建、关闭与实际发往模拟传输的路径。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/runtime/test_runtime_resources.py::test_two_credentials_allocate_one_executor_each_for_all_active_pairs
```

预期失败于`build_llm` 仍从提供商选一个工厂并将 first.prepare_request 用于全部请求。

- [ ] **Step 3: Describe the minimal implementation**

```text
声明 LLMPair、LLMAdapters 两个类型别名。以首次声明为序去重启用组合，按原 factories 表为每个成员、每种组合建一个 PreparedLLMClient
用 build_pool 一次构建 CredentialPool[LLMAdapters]。每成员只创建一套客户端、HttpExecutor、容量和速率状态
工厂接收此成员的 api_url、认证、执行器、retry 与请求体预算，返回只读映射；缺组合或工厂时初始化失败
取 build_pool 返回的 first 映射，按 pair 建 PooledLLMClient(pool, pair, first) 共享视图。prepare_request 用 first[pair] 的纯序列化器
complete_text、complete_json 及两个 reserved 分支一律在 pool.invoke 内从实际 member[pair] 发送和解码。保留初始预约、预算及 search_prepared 深拷贝
将 ReservableLLMClient、StageExecutor、阶段执行及释放和样例中的 CredentialReservation 泛型同步改为 LLMAdapters。FetchReservation 外部抽象不变
旧解析分支在切换前将已验证的单一组合填到每个旧 LLM 行，_bind_instance 用行查共享视图。同步调整旧断言、旧模板的端点预期及直接构造的测试对象
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/runtime/test_runtime_resources.py::test_two_credentials_allocate_one_executor_each_for_all_active_pairs && uv run --locked --extra mcp pytest -q tests/runtime/test_pooled_providers.py tests/scheduler && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。两凭据四组合只分配两个 HTTP 连接资源、八个轻量适配器，重复组合不复制资源。显式取消或第二成员创建失败时首个与已创建资源各关闭一次。

- [ ] **Step 5: Refactor (keep tests green)**

`MappingProxyType` 封存映射，复用 `RuntimeResources.close_on_error`，不要为测试暴露新属性。运行 `uv run --locked --extra mcp mypy src tests scripts` 检查预约泛型。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 8: 移除提供商级协议和绑定副本

**Files:**

- Modify: `src/agent_search_gateway/config/declarations.py:55-96`
- Modify: `src/agent_search_gateway/config/connections.py:343-379`
- Modify: `src/agent_search_gateway/runtime/bindings.py:35-62`
- Modify: `src/agent_search_gateway/runtime/bindings.py:76-154`
- Modify: `src/agent_search_gateway/search/plan.py:79-95`
- Modify: `src/agent_search_gateway/fetch/options.py:18-48`
- Modify: `src/agent_search_gateway/fetch/generated.py:26-59`
- Modify: `tests/support/search_view.py`
- Modify: `tests/providers/llm/test_options.py`
- Modify: `tests/runtime/test_generated_fetch.py`
- Modify: `tests/orchestrators/test_url_fetch_flow.py`
- Modify: `tests/docs/test_documented_config.py:495-534`
- Modify: `tests/support/template_config.py:84-128`
- Test: `tests/runtime/test_runtime_assembly.py`

- [ ] **Step 1: Write the failing test**

在 `test_bound_instance_owns_the_only_protocol_pair` 中，在同一提供商用两个端点分别绑定 Search 和 Fetch，刻意让一个组合查不到适配器。断言初始化失败并关闭资源。合法样本使用各行自己的策略和模型。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/runtime/test_runtime_assembly.py::test_bound_instance_owns_the_only_protocol_pair
```

预期失败于BoundInstance 仍接受相互矛盾的 provider.protocol 和 api_endpoint。

- [ ] **Step 3: Describe the minimal implementation**

```text
从 ProviderDeclaration 和派生 ResolvedProvider 删除 protocol、api_endpoint，_bind_provider 不再转交；旧输入暂时只在旧行解析时读取
BoundInstance 只保留 resolved、target，LLM 行确认非空 protocol 和 endpoint 后查 shared.target[pair]，不退回首项
Search 与 Fetch 预检复用 resolved.policy，保证该行默认值和每次 override 重新合并。LLMFetchProvider 使用行组合，内部参数 api_endpoint 同步改 endpoint
bind_processing 用目录中的精确 key、invocation 和同一组合客户端，保留阶段优先和隐私标志
同步修改所有 BoundInstance、LLMFetchProvider 构造、旧模板投影测试和直接读取 provider.protocol 的断言
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/runtime/test_runtime_assembly.py::test_bound_instance_owns_the_only_protocol_pair && uv run --locked --extra mcp pytest -q tests/runtime tests/providers/llm tests/orchestrators/test_url_fetch_flow.py && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。Native 仍用 `(endpoint, interface)`，Agent 仍复用 runner。任一错误不发布目录，不发探测请求，不交叉复用传输。

- [ ] **Step 5: Refactor (keep tests green)**

去掉重复组合的可写状态和无用参数，保持协议适配器内部私有常量。全文核对旧字段只剩待删除解析分支、诊断、负例与迁移文字。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 9: 冻结旧行为并逐行核对新样例

**Files:**

- Create: `tests/fixtures/instance_config/legacy.toml`
- Create: `tests/fixtures/instance_config/unified.toml`
- Create: `tests/fixtures/instance_config/expected.json`
- Read: `tests/support/instance_config.py:29-114`
- Read: `tests/support/instance_gateway.py:36-51`
- Read: `tests/support/template_config.py:87-128`
- Docs: `docs/designs/testings/20261227-unified-instance-config.md` §1
- Test: `tests/unit/test_instance_order.py`

- [ ] **Step 1: Write the failing test**

在 `test_unified_rows_preserve_baseline_keys_options_and_expansion` 中，用任务 0 留下的合成样例和预期。先呈现一个漏写 `enabled = false` 的旧停用行，要求新样例的启用键、用途、参数、顺序、精确引用和实际调用全部等于基线。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_instance_order.py::test_unified_rows_preserve_baseline_keys_options_and_expansion
```

预期失败于省略开关会改变实际调用集合或旧默认名称没有显式保留。

- [ ] **Step 3: Describe the minimal implementation**

```text
取原 EXAMPLE_TOML 的 Tavily fast、deep、basic、advanced，Valyu general、papers，Jina reader，LLM papers、processor，Agent general
补充一个旧停用行以及 fetch.order 的精确/组引用，保留旧文件原貌。用原代码和记录型传输在变更前冻结 expected.json
新样例沿原 table.items() 的端点出现顺序、每组原数组顺序展开；原有效名称和用途逐一明写。LLM 每行复制对应组合，停用行标 false
通过纯声明和连接、引用函数构造候选输入；比较独立期望。任务 10 后使用正常加载入口执行同一对照，加上运行时调用轨迹
单列刻意改变的默认开关与 Status 增量，禁止测试助手自动把旧输入转换成新格式
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_instance_order.py::test_unified_rows_preserve_baseline_keys_options_and_expansion && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。Tavily 搜索顺序 fast、deep，Fetch 顺序 basic、reader、advanced。processor 不成为 Search。旧文件保留为加载负例。

- [ ] **Step 5: Refactor (keep tests green)**

保留最小有代表性的数据和手写预期。`expected.json` 只能来自已知基线，省略真实地址、凭据和用户数据。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 10: 一次切换公开加载入口、模板、夹具和同步校验

**Files:**

- Modify: `src/agent_search_gateway/config/declarations.py:159-363`
- Modify: `src/agent_search_gateway/config/migration.py:8-147`
- Modify: `src/agent_search_gateway/config/connections.py:343-400`
- Read: `src/agent_search_gateway/config/resolve.py:24-48`
- Modify: `config.example.toml:1-886`
- Modify: `config.youcom-free.fragment.toml:1-16`
- Modify: `tests/support/instance_config.py:11-271`
- Modify: `tests/support/native_config.py:11-37`
- Modify: `tests/support/template_config.py:84-265`
- Modify: `tests/support/live_config.py:46-62`
- Modify: `tests/docs/test_installation_template.py:76-303`
- Modify: `tests/docs/test_documented_config.py:156-2912`
- Docs: `README.md:71-175`
- Docs: `docs/public-interface.md:5-633`
- Docs: `docs/youcom-free-mcp.md:6-54`
- Docs: `docs/provider-rate-limits.md:58-233`
- Test: `tests/unit/test_unified_provider_config.py`

- [ ] **Step 1: Write the failing test**

在 `test_public_loader_accepts_only_explicit_instance_arrays` 中，从 `legacy.toml` 和 `unified.toml` 直接进入 `load_toml → resolve_config`，旧文件要求可执行的迁移错误，新文件要求产生任务 9 的期望。读前后比较字节。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_unified_provider_config.py::test_public_loader_accepts_only_explicit_instance_arrays
```

预期失败于公共入口仍接受旧端点表，或拒绝新声明。

- [ ] **Step 3: Describe the minimal implementation**

```text
先完成下方切换清单，保留单一入口 parse_declarations。将 parse_instance_tables 的步骤并入并删除临时旧解析、默认推断及旧表展开
使用同一轮改动更新所有活跃示例、安装脚本、测试正例和模板助手，迁移建议与旧格式负例保留原文
运行逐组回归直至各消费者通过。只迁移配置输入，不能把 Search/Fetch 请求 JSON、上游响应或无效输入当作配置改写
在全套恢复前不拆开提交，不让旧模板与新解析器组合发布
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_unified_provider_config.py::test_public_loader_accepts_only_explicit_instance_arrays && uv run --locked --extra mcp pytest -q tests/unit tests/doctor tests/docs tests/runtime tests/acceptance tests/mcp && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。公共路径能使用新样例，旧样例明确拒绝。正确更新原测试中故意改变的默认值断言，其余行为不变。

- [ ] **Step 5: Refactor (keep tests green)**

删除重复的行读取逻辑和过渡测试调用，引用统一指向 `parse_declarations`。保留独立预期和语法负例。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

#### 任务 10 的切换清单

各小项属于同一次对外格式变更。先运行对应的旧测试得到具名失败，再逐项修复并重跑对应目录，最后执行任务 10 的全套命令。下列语法消费者不应靠兼容层过渡。

| 小项 | 修改与回归命令 | 必须看到的结果 |
|---|---|---|
| 10a 公共解析 | `uv run --locked --extra mcp pytest -q tests/unit/test_unified_provider_config.py tests/unit/test_config_agent.py tests/unit/test_config_llm.py tests/unit/test_processing_references.py` | 旧默认碰撞用例改成显式重名和独立缺字段断言。名称与用途不从模型、端点、位置推导。禁用也验证显式提供的值 |
| 10b 共用输入 | `uv run --locked --extra mcp pytest -q tests/unit tests/providers tests/runtime tests/scheduler` | 迁移 `PROCESSOR_TOML`、`EXAMPLE_TOML`、`native`、`runtime_config`、`resolve_with_postprocessor` 及动态组装的字典。协议进入实际行；合成 processing 命名和池引用一致。保留仅用于传输层的假客户端 |
| 10c 模板 | `uv run --locked --extra mcp pytest -q tests/docs/test_documented_config.py tests/unit/test_live_config.py` | 逐一转换 64 个 Native 行、2 个 LLM 行、1 个 Agent 行与独立 You.com 片段。保留原开关、名称、默认选项、顺序、注释示例、代理、配额和重试。LLM 模板两行都保留 chat_completions。注释中的 judge、Responses、Messages、Interactions 也须能单独启用 |
| 10d 指南与安装 | `uv run --locked --extra mcp pytest -q tests/docs tests/mcp/test_entrypoint.py` | 更新 README 下载器、公开契约、配置片段、附录的正例和版本匹配测试。安装器保留旧根拒绝、私有文件保留和原子安装。`selected_template` 按新数组精确选行，见任务 23 |
| 10e 端到端输入 | `uv run --locked --extra mcp pytest -q tests/acceptance tests/daemon tests/doctor tests/orchestrators tests/cli tests/mcp tests/observability tests/status` | 所有测试使用真实新 TOML 或明确的旧格式负例。保留不依赖配置语法的请求契约、日志、输出与响应夹具 |

以 `providers.linkup` 为例，保留已有连接和凭据，以下是用于测试的实例部分。示例中的 deep 是额外停用样例，主模板无需增加这行。

```toml
[[providers.linkup.instances]]
name = "search"
interface = "web"
endpoint = "search"
extra_body.depth = "standard"

[[providers.linkup.instances]]
name = "fetch"
interface = "fetch"
endpoint = "fetch"

[[providers.linkup.instances]]
name = "deep"
interface = "web"
endpoint = "search"
extra_body.depth = "deep"
enabled = false
```

#### 受影响测试的定位索引

以下为基点扫描到的候选引用，每处列出首个定位行。任务 7–10、后续 Status 及联网任务按具体用途核查。在实施基线上用相同关键词复查动态构造。只改读取旧声明、构造旧资源或断言旧公开字段的位置。请求中的 `instances`、协议模块导入和刻意的旧输入保持各自语义。路径均相对工作树根。

- **acceptance**　`tests/acceptance/test_agent_search_workflows.py:62`、`tests/acceptance/test_credential_pool_fetch_state.py:557`、`tests/acceptance/test_debug_and_doctor.py:309`、`tests/acceptance/test_deepseek_vercel.py:144`、`tests/acceptance/test_gateway_workflows.py:297`、`tests/acceptance/test_llm_provider_failover.py:120`、`tests/acceptance/test_nimble_context_valyu.py:81`、`tests/acceptance/test_provider_options.py:528`、`tests/acceptance/test_search_cost_arxiv_proxy_cli.py:127`。
- **daemon**　`tests/daemon/test_daemon_debug.py:224`、`tests/daemon/test_daemon_dispatch.py:299`。
- **docs**　`tests/docs/test_documented_config.py:340`、`tests/docs/test_installation_template.py:97`。
- **doctor**　`tests/doctor/_support.py:13`、`tests/doctor/test_config.py:27`、`tests/doctor/test_deepseek_no_network.py:36`、`tests/doctor/test_diagnostics.py:34`、`tests/doctor/test_no_network.py:38`、`tests/doctor/test_open_websearch_health.py:36`。
- **integration**　`tests/integration/test_live_apify.py:258`、`tests/integration/test_live_dblp.py:236`、`tests/integration/test_live_deepseek_vercel.py:362`、`tests/integration/test_live_new_web_providers.py:171`、`tests/integration/test_live_rate_limits_and_inputs.py:246`。
- **mcp**　`tests/mcp/test_server.py:116`、`tests/mcp/test_shared_daemon.py:110`、`tests/mcp/test_streamable_http.py:83`、`tests/mcp/wheel_smoke.py:27`。
- **observability**　`tests/observability/test_provider_option_privacy.py:95`。
- **orchestrators**　`tests/orchestrators/test_keyword_provider_filtering.py:50`、`tests/orchestrators/test_llm_invocation_selection.py:34`、`tests/orchestrators/test_llm_provider_model_filtering.py:90`、`tests/orchestrators/test_llm_search.py:57`、`tests/orchestrators/test_paper_search_pipeline.py:279`、`tests/orchestrators/test_provider_options.py:67`、`tests/orchestrators/test_scoped_llm_search.py:100`、`tests/orchestrators/test_search_plan.py:52`、`tests/orchestrators/test_unified_search.py:96`、`tests/orchestrators/test_url_fetch_admission.py:106`、`tests/orchestrators/test_url_fetch_flow.py:946`、`tests/orchestrators/test_url_fetch_singleflight.py:170`。
- **providers**　`tests/providers/academic/test_arxiv.py:341`、`tests/providers/academic/test_unpaywall.py:33`、`tests/providers/agent/test_antigravity_cli.py:127`、`tests/providers/llm/test_options.py:63`、`tests/providers/test_bounded_http_executor.py:623`、`tests/providers/test_provider_options.py:212`、`tests/providers/test_registry.py:228`、`tests/providers/test_search_inputs.py:449`、`tests/providers/web/test_firecrawl.py:190`、`tests/providers/web/test_parallel.py:149`、`tests/providers/web/test_tinyfish.py:218`、`tests/providers/web/test_youcom.py:1019`。
- **runtime**　`tests/runtime/test_academic_runtime_assembly.py:282`、`tests/runtime/test_agent_runtime_assembly.py:59`、`tests/runtime/test_generated_fetch.py:81`、`tests/runtime/test_new_web_runtime_assembly.py:114`、`tests/runtime/test_pooled_providers.py:251`、`tests/runtime/test_provider_defaults.py:37`、`tests/runtime/test_provider_options.py:52`、`tests/runtime/test_provider_proxy.py:48`、`tests/runtime/test_request_filtering.py:30`、`tests/runtime/test_runtime_assembly.py:225`、`tests/runtime/test_runtime_resources.py:195`、`tests/runtime/test_unified_provider_pools.py:44`。
- **scheduler**　`tests/scheduler/test_fetch_capacity.py:83`、`tests/scheduler/test_fetch_outcomes.py:847`、`tests/scheduler/test_llm.py:64`、`tests/scheduler/test_llm_cancellation.py:79`、`tests/scheduler/test_llm_wait.py:66`。
- **status**　`tests/status/test_reader.py:22`、`tests/status/test_status.py:46`。
- **support**　`tests/support/acceptance.py:67`、`tests/support/fetch_view.py:19`、`tests/support/instance_config.py:12`、`tests/support/llm_stages.py:67`、`tests/support/native_config.py:24`、`tests/support/native_llm.py:59`、`tests/support/native_search.py:52`、`tests/support/search_view.py:75`、`tests/support/template_config.py:133`、`tests/support/unified_quotas.py:54`、`tests/support/unified_search.py:165`。
- **unit**　`tests/unit/test_agent_stages.py:44`、`tests/unit/test_config_academic_providers.py:81`、`tests/unit/test_config_agent.py:435`、`tests/unit/test_config_llm.py:30`、`tests/unit/test_config_provider_options.py:77`、`tests/unit/test_config_web_providers.py:67`、`tests/unit/test_deepseek_live_evidence.py:264`、`tests/unit/test_input_limits.py:547`、`tests/unit/test_instance_order.py:128`、`tests/unit/test_live_config.py:34`、`tests/unit/test_live_langsearch_validation.py:229`、`tests/unit/test_processing_references.py:27`、`tests/unit/test_provider_options.py:151`、`tests/unit/test_quota_identity.py:33`、`tests/unit/test_unified_provider_config.py:29`。


### Task 11: 核对模板启用集合与 doctor 诊断

**Files:**

- Modify: `tests/support/template_config.py:87-265`
- Modify: `tests/docs/test_documented_config.py:180-235`
- Modify: `tests/docs/test_documented_config.py:495-566`
- Read: `src/agent_search_gateway/doctor/checks.py:63-128`
- Read: `src/agent_search_gateway/daemon/server.py:129-168`
- Test: `tests/doctor/test_no_network.py`
- Test: `tests/acceptance/test_debug_and_doctor.py`
- Test: `tests/doctor/test_config.py`

- [ ] **Step 1: Write the failing test**

在 `test_doctor_matches_explicit_rows_without_rewriting_config` 中，复制模板到临时 HOME，使用合成环境。记录 SHA-256，再把禁用的非公开实例写成不合法行，分别运行配置解析、doctor 和启动。核对同一字段路径、零探测、零半成品目录和原字节。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/doctor/test_config.py::test_doctor_matches_explicit_rows_without_rewriting_config
```

预期失败于旧 doctor 断言使用端点下标，或遗漏了不公开的处理行和禁用行的结构错误。

- [ ] **Step 3: Describe the minimal implementation**

```text
更新 assert_fresh_template 逐行比对 key、order、接口、启用、组合、模型和默认选项，附 fetch_order 和四阶段处理池
比较主模板与替换完整 youcom 表的独立场景，检查 dblp app 与包版本一致、匿名配置可用、unpaywall 显式关闭
doctor 继续使用 resolve_config 与 diagnostic_text，沿用已启用 open_websearch 的既有检查，禁止新增兼容性探测
模拟初始化中途失败或取消，检查 close_on_error 和启动清理回收新分配资源，守护进程不暴露不完整目录
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/doctor/test_config.py::test_doctor_matches_explicit_rows_without_rewriting_config && uv run --locked --extra mcp pytest -q tests/docs/test_documented_config.py tests/doctor tests/daemon tests/runtime/test_runtime_resources.py && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。失败时错误码为 `config_error` 或对应 doctor 失败诊断。有效配置符合 35/32 和 34 项公开清单，缺能力的诊断不泄露来源。

- [ ] **Step 5: Refactor (keep tests green)**

模板预期用独立列表，不从解析结果反推。把运行期回收留给现有资源所有者。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 12: 覆盖完整 Native 能力及同端点实例隔离

**Files:**

- Read: `src/agent_search_gateway/providers/native/registry.py:49-102`
- Read: `src/agent_search_gateway/runtime/resources.py:261-299`
- Read: `src/agent_search_gateway/runtime/bindings.py:124-153`
- Read: `tests/support/endpoint_cases.py:18-90`
- Test: `tests/providers/test_search_input_matrix.py`
- Test: `tests/providers/web/test_linkup.py`
- Test: `tests/providers/academic/test_registry_defaults.py`
- Test: `tests/acceptance/test_unified_search.py`
- Test: `tests/providers/test_registry.py`

- [ ] **Step 1: Write the failing test**

在 `test_explicit_native_matrix_matches_independent_binding_cases` 中，用独立 `BINDING_KEYS` 逐项从正常加载入口建立实例。删去一个注入注册项，要求指出缺失的三元组。正例让既有真实适配器对本地模拟传输执行。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/providers/test_registry.py::test_explicit_native_matrix_matches_independent_binding_cases
```

预期失败于若只迭代被测注册表，移除绑定不会产生缺项报告。

- [ ] **Step 3: Describe the minimal implementation**

```text
独立集合与 builtin_definitions 展开的 provider、endpoint、interface 双向比较，报告遗漏与新增
逐组合复用既有响应夹具和发送观察，校验默认选项、输入绑定或 URL 适用性、真实目标和结果类型
用 Linkup standard、deep 和 fetch 检查单选、默认展开、显式禁用与 Fetch 顺序。验证实际 depth 及调用次数
分别使用 Valyu search、Bright Data request、ZenRows scrape 覆盖同 endpoint 不同用途。拒绝非法用途、保留字段及不适配 URL
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/providers/test_registry.py::test_explicit_native_matrix_matches_independent_binding_cases && uv run --locked --extra mcp pytest -q tests/providers tests/runtime/test_provider_defaults.py tests/acceptance/test_unified_search.py && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。68 个绑定均有独立期望及执行证据，模板中没有的四项通过附录和适配器样例覆盖。不得通过缩小集合修复失败。

- [ ] **Step 5: Refactor (keep tests green)**

沿用现有注册和结果类型，不新增运行时能力列表。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 13: 证明同一池中四种路径的序列化和解码

**Files:**

- Create: `tests/support/mixed_llm.py`
- Read: `src/agent_search_gateway/providers/llm/openai_chat.py:45-63`
- Read: `src/agent_search_gateway/providers/llm/openai_responses.py:11-17`
- Read: `src/agent_search_gateway/providers/llm/anthropic_messages.py:11-18`
- Read: `src/agent_search_gateway/providers/llm/gemini_interactions.py:12-18`
- Read: `src/agent_search_gateway/providers/llm/pooled.py:12-88`
- Test: `tests/providers/llm/test_options.py`
- Test: `tests/runtime/test_generated_fetch.py`
- Test: `tests/acceptance/test_llm_provider_failover.py`

- [ ] **Step 1: Write the failing test**

在 `test_one_alias_routes_four_pairs_with_one_rotation` 中，沿用 `CountingAsyncClient` 和 `httpx.MockTransport`，一个别名、两份合成凭据、四个不同组合。记录实际 path、头类型、请求键、模型、成员序号和输出，依次调用后倒置声明顺序。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/acceptance/test_llm_provider_failover.py::test_one_alias_routes_four_pairs_with_one_rotation
```

预期失败于原有混合协议用例可由多个提供商分别成功，未验证同一池内换组合。

- [ ] **Step 3: Describe the minimal implementation**

```text
在 mixed_llm 中提供显式 TOML 和完整模拟响应。每个接口沿用该协议测试中的有效响应体
无竞争时四个连续调用观察 A、B、A、B。改变首个声明和调用次序，检查每次按实例生成和解析
另用同步事件并发交错调用不同组合；同一组合改模型或只改 extra_body，验证请求私有、输出和默认值互不串用
对每种组合分别用于 Search、生成式 Fetch 和 processing，匹配下表。直接观察实际发出的请求，禁止增加探测
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/acceptance/test_llm_provider_failover.py::test_one_alias_routes_four_pairs_with_one_rotation && uv run --locked --extra mcp pytest -q tests/providers/llm tests/acceptance/test_llm_provider_failover.py && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。所有路径、结构和文本提取按下表成立，错误响应由所选解析器分类。并发场景只断言可控事件之间的先后关系。

- [ ] **Step 5: Refactor (keep tests green)**

共享合成响应构造和路径记录，保留独立于实现的断言，不模拟被测调度器。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 14: 按最终请求字节截断并保护不可截断部分

**Files:**

- Read: `src/agent_search_gateway/providers/llm/common.py:271-309`
- Read: `src/agent_search_gateway/input_limits.py:99-206`
- Read: `src/agent_search_gateway/llm/stages.py:65-149`
- Read: `src/agent_search_gateway/fetch/generated.py:75-94`
- Read: `src/agent_search_gateway/fetch/processing.py:235-288`
- Modify: `tests/support/mixed_llm.py`
- Test: `tests/unit/test_llm_stages.py`
- Test: `tests/unit/test_input_limits.py`

- [ ] **Step 1: Write the failing test**

在 `test_mixed_endpoint_budget_matches_wire_bytes` 中，对同一问题加入中文、emoji、引号与转义。用各协议完整参考请求的 UTF-8 字节数设置恰好可容、少一字节及受保护部分超限三种预算，分别走三条路径。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_input_limits.py::test_mixed_endpoint_budget_matches_wire_bytes
```

预期失败于按错误端点或只按字符计数时，实际 body 与预算及必保提示词断言不符。

- [ ] **Step 3: Describe the minimal implementation**

```text
沿用 ProtocolLLMClient.prepare_request 调用 _body 并用 httpx 编码，由 fit_messages_to_budget 拟合可截断部分
核实实际发送字节、截断标记、必要指令、模型和实例选项。切换成员保持同一组合和同一已拟合输入
同一 processing 阶段换候选时从原始 messages 重新准备，不能在前一个已截断正文上继续裁剪
保护部分本身超限沿用 input_budget_unfit，断言零次物理发送且预约归还。私有输入不进入预览
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_input_limits.py::test_mixed_endpoint_budget_matches_wire_bytes && uv run --locked --extra mcp pytest -q tests/unit/test_input_limits.py tests/runtime/test_generated_fetch.py tests/acceptance/test_llm_provider_failover.py && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。每种组合都覆盖刚好、超限、固定部分无法容纳三类边界，包括有无请求级覆盖。

- [ ] **Step 5: Refactor (keep tests green)**

不另造协议无关的字符估算器。将获取实际请求字节的逻辑收进测试传输。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

#### 任务 13–14 的独立传输期望

| 组合 | 实际路径和认证头种类 | 发送与解析 |
|---|---|---|
| openai / chat_completions | `/v1/chat/completions`，Authorization Bearer | messages、model；核对 choices 消息文本，拒绝覆盖 model、messages |
| openai / responses | `/v1/responses`，Authorization Bearer | input、instructions、model，检查存储和后台限制，提取 output 文本 |
| anthropic / messages | `/v1/messages`，x-api-key 和 anthropic-version | system、messages、正整数 max_tokens，提取 content 文本块 |
| gemini / interactions | `/v1beta/interactions`，x-goog-api-key 和 Api-Revision | input、system_instruction、存储及续接限制，按现有适配器提取内容 |

头仅断言类型和合成成员身份。记录中不保存认证值。实际 JSON 形状以各适配器的现有完整成功/失败样本为准。

### Task 15: 跨组合轮询、重试和共享冷却

**Files:**

- Read: `src/agent_search_gateway/credentials/pool.py:120-207`
- Read: `src/agent_search_gateway/credentials/pool.py:216-299`
- Read: `src/agent_search_gateway/credentials/quota.py`
- Read: `src/agent_search_gateway/credentials/rate_limit.py`
- Read: `src/agent_search_gateway/providers/http.py`
- Read: `src/agent_search_gateway/runtime/resources.py:148-218`
- Test: `tests/runtime/test_quota_manager.py`
- Test: `tests/runtime/test_rate_gate.py`
- Test: `tests/acceptance/test_llm_provider_failover.py`
- Test: `tests/runtime/test_unified_provider_pools.py`

- [ ] **Step 1: Write the failing test**

在 `test_mixed_instances_share_round_robin_and_cooldown` 中，以可控时钟令第一个成员 429，再让另一个端点同一池发起调用，另设相同额度身份的第二提供商与独立额度对照。观察各次实际发送和等待。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/runtime/test_unified_provider_pools.py::test_mixed_instances_share_round_robin_and_cooldown
```

预期失败于按组合建立独立池会重置轮询或绕过共享冷却。

- [ ] **Step 3: Describe the minimal implementation**

```text
复用 QuotaIndex、HTTPPoolBuilder._quota、CredentialPool.invoke 和 HttpExecutor，记录可用时 round_robin 连续位置和 fill_first 的首选
同额度共享物理发送速率、429 冷却及逻辑并发；不同额度可独立前进。每次重试计入物理发送
成员用完当前尝试预算后按原错误分类切换，保留用途、协议、端点、模型和本次覆盖；不探测兼容性
配置或参数错误在发送前拒绝，不能通过换模型或重试放行。检验一次明确拒绝、超时与响应解析失败
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/runtime/test_unified_provider_pools.py::test_mixed_instances_share_round_robin_and_cooldown && uv run --locked --extra mcp pytest -q tests/runtime/test_credential_pool.py tests/runtime/test_quota_manager.py tests/runtime/test_rate_gate.py tests/unit/test_retry.py && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。按现有策略断言实际发送顺序、限额等待和尝试数。无竞争时使用确定序列，不把并发调度顺序当契约。

- [ ] **Step 5: Refactor (keep tests green)**

用现有受控时钟和事件替代睡眠。保留每服务的旧额度身份规则。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 16: 取消和异常不损坏其他实例

**Files:**

- Read: `src/agent_search_gateway/runtime/resources.py:89-125`
- Read: `src/agent_search_gateway/runtime/assembly.py:34-73`
- Read: `src/agent_search_gateway/credentials/pool.py:216-299`
- Read: `src/agent_search_gateway/fetch/processing.py:380-501`
- Test: `tests/scheduler/test_llm_wait.py`
- Test: `tests/scheduler/test_fetch_capacity.py`
- Test: `tests/runtime/test_runtime_resources.py`
- Test: `tests/daemon/test_daemon_shutdown.py`
- Test: `tests/scheduler/test_llm_cancellation.py`

- [ ] **Step 1: Write the failing test**

在 `test_cancelled_pair_releases_lease_and_keeps_sibling_alive` 中，用屏障分别暂停额度等待、成员切换前、响应流打开后和清理中。取消当前任务，再调用同提供商另一组合并完整关闭 Runtime。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/scheduler/test_llm_cancellation.py::test_cancelled_pair_releases_lease_and_keeps_sibling_alive
```

预期失败于若取消触发新尝试、泄漏预约或关闭共享客户端，后续实例的发送和计数就不符合预期。

- [ ] **Step 3: Describe the minimal implementation**

```text
观察 CancelledError 向外传播，保留已发送额度与冷却，切换成员前停止；未发出的尝试不消费物理次数
保留 require_reservation 的池与调用身份检查，归还并发名额、流和预约，等待独立清理与观察任务结束
只关闭当前调用拥有的对象，其他实例继续工作。启动中断由资源所有者关闭已分配客户端并保留首个异常
对同池跨实例错误交接、外池票据、预处理失败和释放期间再次取消分别断言
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/scheduler/test_llm_cancellation.py::test_cancelled_pair_releases_lease_and_keeps_sibling_alive && uv run --locked --extra mcp pytest -q tests/scheduler tests/daemon tests/runtime/test_runtime_resources.py && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。正常退出和启动失败均无泄漏。原始异常优先，清理失败只留安全诊断。

- [ ] **Step 5: Refactor (keep tests green)**

保留 `join_cleanup` 和资源所有权边界，删除测试中的时间竞争。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 17: Search 全批选取和预检

**Files:**

- Read: `src/agent_search_gateway/contracts/requests.py:12-131`
- Read: `src/agent_search_gateway/search/selection.py:42-68`
- Read: `src/agent_search_gateway/search/plan.py:70-159`
- Read: `src/agent_search_gateway/search/execution.py:262-315`
- Test: `tests/orchestrators/test_search_plan.py`
- Test: `tests/acceptance/test_unified_search.py`
- Test: `tests/unit/test_search_request_selectors.py`
- Test: `tests/orchestrators/test_provider_options.py`

- [ ] **Step 1: Write the failing test**

在 `test_mixed_search_rejects_every_call_when_last_pair_forbids_override` 中，一个 LLM 提供商先列 Chat，再列 Responses。省略实例，对整组覆盖 Responses 保留的 `instructions`，放入另一个合法目标。断言 `bad_request` 且 HTTP 和进程调用都是零。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/orchestrators/test_provider_options.py::test_mixed_search_rejects_every_call_when_last_pair_forbids_override
```

预期失败于若以首个组合校验或提前派发，非法项不会阻止整批。

- [ ] **Step 3: Describe the minimal implementation**

```text
resolve_selection 先检查全部名称，再按声明顺序展开。include_others 仅补未列提供商，不追加已点名提供商的兄弟
prepare_plan 对全部选择逐行验证默认值、保留字段和覆盖，再绑定 keyword 或 question，最后才允许执行
覆盖仅限本次调用。检查显式单选、提供商展开、省略范围、重复条目、未知、禁用、fetch 与 processing 名称
区分 empty_query、no_search_providers、all_providers_failed。部分成功保留有效结果、原有批次顺序与安全失败信息
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/orchestrators/test_provider_options.py::test_mixed_search_rejects_every_call_when_last_pair_forbids_override && uv run --locked --extra mcp pytest -q tests/orchestrators/test_search_plan.py tests/acceptance/test_unified_search.py tests/unit/test_search_request_selectors.py && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。验证 Linkup 单选一次，两项开启时省略实例两次，关闭其一后仅一次。拒绝 model、interface、endpoint 和 protocol 选择字段。

- [ ] **Step 5: Refactor (keep tests green)**

保留已有效的两阶段准备流程和既有成本提示，不给 MCP 或 CLI 新增筛选器。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 18: Fetch 在缓存前逐实例校验并按顺序回退

**Files:**

- Read: `src/agent_search_gateway/contracts/requests.py:136-211`
- Read: `src/agent_search_gateway/fetch/options.py:18-76`
- Read: `src/agent_search_gateway/fetch/workflow.py:57-185`
- Read: `src/agent_search_gateway/fetch/generated.py:43-94`
- Read: `src/agent_search_gateway/fetch/sources.py:82-267`
- Test: `tests/unit/test_fetch_overrides.py`
- Test: `tests/orchestrators/test_url_fetch_singleflight.py`
- Test: `tests/scheduler/test_fetch_outcomes.py`
- Test: `tests/acceptance/test_instance_fetch.py`

- [ ] **Step 1: Write the failing test**

在 `test_invalid_mixed_fetch_override_precedes_cached_result` 中，先给 URL 准备 READY，再向同一提供商下两个 Fetch 组合提交仅对一行合法的覆盖。断言 `bad_request` 且只读缓存、加入 singleflight 和网络次数全零。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/acceptance/test_instance_fetch.py::test_invalid_mixed_fetch_override_precedes_cached_result
```

预期失败于若只校验首个候选或命中缓存后再检查，会返回内容或提前接触状态。

- [ ] **Step 3: Describe the minimal implementation**

```text
FetchPreflight 校验所有 provider 和 instance 名称，含空覆盖；Agent 不接受参数。逐目标分别验证各层
按 defaults → 提供商 extra_body → instances.<name>.extra_body 合并。实例层不能掩盖前一层非法值
在 _run、URL 锁与存储前完成预检，选项不改 fetch.order。按占位、精确引用、未列声明、URL 适用性和容量选择
生成式 Fetch 用已绑定客户端、当前模型和有效参数预约后准备。切换到下一候选按其组合重新准备
无适配返回 no_url_fetch_providers；明确拒绝、执行失败和临时超时遵循原状态机，超时不能把 URL 永久标成 UNAVAILABLE
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/acceptance/test_instance_fetch.py::test_invalid_mixed_fetch_override_precedes_cached_result && uv run --locked --extra mcp pytest -q tests/unit/test_fetch_overrides.py tests/scheduler/test_fetch_outcomes.py tests/orchestrators/test_url_fetch_flow.py && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。覆盖冷缓存、热缓存、并发合并、未知空项、显式拒绝后的后继候选和跨端点抢占。下一请求无上次的覆盖。

- [ ] **Step 5: Refactor (keep tests green)**

复用 `prepare_options` 和 Fetch 状态机，保留 URL 身份和聚合键。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 19: 内部 processing 按新候选重新拟合输入

**Files:**

- Read: `src/agent_search_gateway/runtime/bindings.py:76-114`
- Read: `src/agent_search_gateway/fetch/processing.py:146-340`
- Read: `src/agent_search_gateway/fetch/workflow.py:119-222`
- Read: `src/agent_search_gateway/llm/stages.py:150-194`
- Read: `src/agent_search_gateway/storage/url_store.py:13-38`
- Test: `tests/scheduler/test_llm.py`
- Test: `tests/acceptance/test_credential_pool_fetch_state.py`
- Test: `tests/acceptance/test_llm_provider_failover.py`

- [ ] **Step 1: Write the failing test**

在 `test_same_provider_stage_fallback_prepares_original_for_new_pair` 中，同一提供商下给阶段池 Messages、公共池 Responses，令第一候选在发送后失败。用不同封装开销及多字节正文，比较第二次请求与原文按第二组合独立拟合的字节。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/acceptance/test_llm_provider_failover.py::test_same_provider_stage_fallback_prepares_original_for_new_pair
```

预期失败于跨候选复用上一个请求会丢失正文或带入错误协议字段。

- [ ] **Step 3: Describe the minimal implementation**

```text
按原阶段池优先、公共池补位、InstanceKey 去重和各池策略选择，等待或失败保持既有预算
每次候选先取得预约，再 new_invocation，从原始消息调用该 candidate.client.prepare_request。切换凭据只更换成员
逐个验证 judge、content_clean、safety、focus_summary 的回退与失败边界，本地准备错误不隐式试发
必需阶段耗尽报告 llm_stage_failed，保留 NEED_JUDGE、NEED_CLEAN、NEED_SAFETY 或已就绪正文等相应状态
确认直接 Fetch 还回单槽后才开始同额度处理，重试从上次成功位置继续，不重复取文
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/acceptance/test_llm_provider_failover.py::test_same_provider_stage_fallback_prepares_original_for_new_pair && uv run --locked --extra mcp pytest -q tests/scheduler tests/acceptance/test_llm_provider_failover.py tests/acceptance/test_credential_pool_fetch_state.py && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。覆盖无效判断、有效拒绝、已接受正文、超时、阶段取消和跨池重复引用。processing 始终不出现在公开状态。

- [ ] **Step 5: Refactor (keep tests green)**

沿用现有四阶段与等待观察任务，不另设调度器。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 20: Agent 仅启动被选中的实例

**Files:**

- Read: `src/agent_search_gateway/providers/agent/runner.py`
- Read: `src/agent_search_gateway/providers/agent/antigravity_cli.py`
- Read: `src/agent_search_gateway/llm/stages.py:136-149`
- Read: `src/agent_search_gateway/fetch/generated.py:97-138`
- Read: `tests/support/agent_cli.py`
- Test: `tests/providers/agent/test_antigravity_lifecycle.py`
- Test: `tests/daemon/test_agent_shutdown.py`
- Test: `tests/acceptance/test_agent_search_workflows.py`

- [ ] **Step 1: Write the failing test**

在 `test_named_agent_only_spawns_selected_process` 中，用可控测试进程分别配置显式模型、默认模型和禁用实例。按 Status 中的准确名称发起 Search 与 Fetch，观察进程参数、启动次数和输出。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/acceptance/test_agent_search_workflows.py::test_named_agent_only_spawns_selected_process
```

预期失败于旧的隐式命名测试无法证明默认模型和未选行的执行边界。

- [ ] **Step 3: Describe the minimal implementation**

```text
显式模型只作为安全参数交给已绑定 runner，未配置时省略该参数。保留命令、环境和进程配额
按 agent_prompt_bytes 验证必要内容与 UTF-8 边界，超限沿用原诊断
未选中、禁用、非法参数不拉起进程。验证非零退出、超时和取消能回收子进程、流与容量
检查取消后同一提供商的其他选中行仍可工作，失败信息不含 argv、用户输入或环境值
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/acceptance/test_agent_search_workflows.py::test_named_agent_only_spawns_selected_process && uv run --locked --extra mcp pytest -q tests/providers/agent tests/orchestrators/test_agent_search.py tests/daemon/test_agent_shutdown.py && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。只使用测试进程且无真实 Agent 调用。保留现有 web、academic、fetch 结果解析。

- [ ] **Step 5: Refactor (keep tests green)**

复用测试进程生命周期工具，避免新建启动实现。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 21: 严格投影和解码 Status

**Files:**

- Modify: `src/agent_search_gateway/contracts/inventory.py:13-98`
- Modify: `src/agent_search_gateway/runtime/inventory.py:10-27`
- Modify: `src/agent_search_gateway/contracts/execution.py:139-169`
- Modify: `src/agent_search_gateway/providers/llm/options.py:10-48`
- Read: `src/agent_search_gateway/daemon/server.py:328-349`
- Read: `src/agent_search_gateway/daemon/status.py:30-59`
- Test: `tests/status/test_reader.py`
- Test: `tests/status/test_socket.py`
- Test: `tests/unit/test_protocol_codec.py`
- Test: `tests/daemon/test_daemon_dispatch.py`
- Test: `tests/status/test_status.py`

- [ ] **Step 1: Write the failing test**

在 `test_inventory_roundtrip_requires_the_exact_llm_fields` 中，从真实已绑定目录编码含 Native、混合 LLM、Agent 和仅内部提供商的状态。比较解码后名称、顺序和精确字段。移除一个 protocol，断言整份清单不可用。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/status/test_status.py::test_inventory_roundtrip_requires_the_exact_llm_fields
```

预期失败于当前 LLM 只编码 interface、model 并拒绝 protocol、endpoint。

- [ ] **Step 3: Describe the minimal implementation**

```text
PublicInstance 增加可选 protocol，使用关键字构造；public_inventory 从 enabled 的公开行读取，不序列化整个配置对象
只允许 web、academic、fetch。Native 恰为 interface、endpoint。LLM 恰为 interface、protocol、endpoint、model。Agent 只有 interface 和已配置时的 model
保持 name 为 instances 的键，外层 type 和 running 不变。过滤 processing、resolve、禁用及无公开行的提供商
encode_inventory 组字典前防止同名覆盖；parse_inventory 用 strict_json_loads 拒绝重复键、错类型、空白、额外字段和非法组合
若校验四种 LLM 对应关系，将仅含合法组合的共享常量下沉 contracts，options 引用同一集合，避免 contracts 反向依赖 providers
一处无效返回 None，合法空目录为 ()。保留原有协议错误边界，不得丢弃坏行后返回部分结果
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/status/test_status.py::test_inventory_roundtrip_requires_the_exact_llm_fields && uv run --locked --extra mcp pytest -q tests/status tests/daemon tests/cli tests/mcp && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。分别注入旧 LLM 行、重复 provider 与 instance 原始 JSON 键、缺 endpoint、错协议、私有字段、内部接口、无模型的 Agent。同步替换受影响的现有 CLI/MCP 状态期望。

- [ ] **Step 5: Refactor (keep tests green)**

将白名单保持单一来源，避免附加第二套序列化器。保留一条旧版严格解码器拒绝新字段的兼容性用例。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 22: 让 CLI 和两种 MCP 传输读取同一运行目录

**Files:**

- Modify: `src/agent_search_gateway/cli/output.py:18-42`
- Modify: `src/agent_search_gateway/cli/parser.py:95-205`
- Modify: `src/agent_search_gateway/mcp/adapter.py:102-115`
- Modify: `src/agent_search_gateway/mcp/server.py:145-220`
- Read: `src/agent_search_gateway/cli/commands.py:43-57`
- Read: `src/agent_search_gateway/daemon/status.py:54-59`
- Test: `tests/cli/test_cli.py`
- Test: `tests/mcp/test_adapter.py`
- Test: `tests/mcp/test_server.py`
- Test: `tests/mcp/test_stdio.py`
- Test: `tests/mcp/test_streamable_http.py`
- Test: `tests/observability/test_provider_option_privacy.py`
- Docs: `docs/public-interface.md:638-687`
- Test: `tests/mcp/test_shared_daemon.py`

- [ ] **Step 1: Write the failing test**

在 `test_status_names_roundtrip_across_cli_stdio_and_http` 中，启动临时 HOME 的真实 daemon，CLI、stdio 和 Streamable HTTP 依次调用 Status，再用返回的名称单选一次 Search。改磁盘配置但暂不重启，确认三者均读旧运行目录，重启后同步。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/mcp/test_shared_daemon.py::test_status_names_roundtrip_across_cli_stdio_and_http
```

预期失败于CLI 未显示 protocol 或 MCP 工具描述仍遗漏新字段的用途。

- [ ] **Step 3: Describe the minimal implementation**

```text
live_status 输出 JSON 转义的字段值，新增 protocol。Status 帮助和工具说明写明只有正确用途的实例名用于选择，省略可能产生多次计费
MCP 沿用严格清单与 JSON 文本；离线保留 running=false 的既有结果，在线清单异常保留工具错误和 CLI 的 provider list unavailable，提示版本对齐和重启
冷启动、升级不匹配、超时、畸形、停机中分别断言。禁止从本地配置推断清单、重放业务请求或探测上游
对 Search 与 Fetch 发送顶层或选择器级 model、interface、protocol、endpoint，验证 CLI 输入、MCP 参数、工具执行和网关 bad_request 的原区别
分别给地址、认证、私有选项、命令参数、环境和响应加唯一标记，扫描公开输出、doctor、错误与日志。重启前提示检查旧 Agent 开关
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/mcp/test_shared_daemon.py::test_status_names_roundtrip_across_cli_stdio_and_http && uv run --locked --extra mcp pytest -q tests/cli tests/status tests/mcp tests/observability && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。三种客户端的可见字段、顺序、选择与计数一致，Fetch 优先级不受 Status 影响，输入与输出契约保持原状。

- [ ] **Step 5: Refactor (keep tests green)**

沿用 `read_status` 的单连接读取和公共编解码，避免重复取配置。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 23: 让真实测试助手只启用精确模板行

**Files:**

- Modify: `tests/support/live_config.py:30-69`
- Modify: `tests/support/live_config.py:91-178`
- Modify: `tests/support/native_config.py:11-37`
- Modify: `tests/integration/_live_nimble_context_valyu.py`
- Test: `tests/unit/test_live_smoke_validation.py`
- Test: `tests/integration/test_live_rate_limits_and_inputs.py`
- Test: `tests/integration/test_live_tavily_and_openai.py`
- Docs: `tests/integration/README.md:51-89`
- Test: `tests/unit/test_live_config.py`

- [ ] **Step 1: Write the failing test**

在 `test_selects_exact_explicit_row_without_implicit_endpoint_fallback` 中，模板中同一端点放两个异名实例，其中一个停用，精确选择停用项做测试。删除名称、复制名称、按端点而非实际名称查询，均要求在读取凭据前失败。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_live_config.py::test_selects_exact_explicit_row_without_implicit_endpoint_fallback
```

预期失败于旧助手根据 Native 端点数组分组或接受隐式名。

- [ ] **Step 3: Describe the minimal implementation**

```text
selected_template(key: InstanceKey) 维持返回 (provider, row)，从 provider_template 深拷贝后只遍历 provider["instances"]
先用正式声明检查完整表，精确匹配显式 name，必须唯一；仅在副本将该行开启并移除兄弟，保留连接与凭据顺序
build_live_config 继续按原规则选成员、配置代理、重试、限额、请求体预算、匿名设置和显式环境覆盖
收集阶段允许读公共模板和环境变量名，不能取密钥。缺必需环境时跳过并记录零次发送。保持 Chat 自定义三项整体校验
删除按端点数组查找、自动推导和对模板的就地修改。常规适配器探针可继续使用合成 postprocessor
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_live_config.py::test_selects_exact_explicit_row_without_implicit_endpoint_fallback && uv run --locked --extra mcp pytest -q tests/unit/test_live_config.py tests/integration && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。重复选择互不影响，原文件摘要不变。真实测试继续使用模板，预期发送路径仍独立核验。

- [ ] **Step 5: Refactor (keep tests green)**

任务 10 已迁移的基础选择在此按边界补测。复用 key_env、chat_settings、direct_adapters，避免维护平行产品清单。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 24: 写清人工迁移、安装器与回滚步骤

**Files:**

- Docs: `README.md:36-175`
- Docs: `README.md:368-539`
- Docs: `README.md:923-1049`
- Docs: `README.md:1269-1526`
- Docs: `README.md:1595-1713`
- Docs: `docs/public-interface.md:5-136`
- Docs: `docs/public-interface.md:302-559`
- Docs: `docs/public-interface.md:648-687`
- Docs: `docs/provider-rate-limits.md:58-233`
- Docs: `docs/youcom-free-mcp.md:6-54`
- Docs: `docs/site/index.html:156-200`
- Docs: `RELEASING.md:5-28`
- Test: `tests/docs/test_installation_template.py`
- Test: `tests/docs/test_installation_contract.py`
- Test: `tests/docs/test_documented_config.py`

- [ ] **Step 1: Write the failing test**

在 `test_migration_warns_before_restart_and_preserves_processing_keys` 中，以任务 0 冻结的旧样例和新例子对照。抽取两种处理池方案、混合协议和 You.com 片段，解析并运行 doctor。断言在重启建议前明确提醒遗漏开关的旧 Agent 行。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/docs/test_documented_config.py::test_migration_warns_before_restart_and_preserves_processing_keys
```

预期失败于旧文档仍允许省略身份、默认停用或把协议绑定在整个提供商。

- [ ] **Step 3: Describe the minimal implementation**

```text
用户文档沿用英文。先备份旧包及配套配置，按旧解析器的实际端点及行序记录名称、用途、开关、模型、引用和参数
逐行填写 name、interface、endpoint，将旧 LLM protocol/api_endpoint 下移为 protocol/endpoint。保留凭据和引用。原来关闭的一律显式 false
警示结构相同的 Agent 行无法自动判旧，重启前先比对启用与停用清单，含内部 resolve、processing。用隔离副本 doctor，再统一升级守护进程、CLI 和 MCP
示例包括 Linkup 同端点不同参数、同提供商两端点、两种处理池和选项层叠。说明全部成员必须兼容、必要时分拆 LLM、省略实例选择器时的多次计费风险
README 内嵌脚本 check_instances 和 check_pool 用显式行、严格布尔及缺省 true，校验必需组合、唯一名和处理引用；保留旧根拒绝、精确版本、并发写入保护
更新 DBLP 字段路径和匿名分支、可选示例、Status 白名单、命令说明和回退到匹配旧包及配置的操作
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/docs/test_documented_config.py::test_migration_warns_before_restart_and_preserves_processing_keys && uv run --locked --extra mcp pytest -q tests/docs tests/unit/test_live_config.py && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。逐片段解析正例，直接喂旧 TOML 测负例。新下载器拒绝上一版端点数组和旧协议；旧文件存在时跳过下载且字节不变。

- [ ] **Step 5: Refactor (keep tests green)**

把完整迁移说明集中在 README，公开契约与站点链接该节，保留历史迁移锚点。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 25: 补足安装矩阵并独立验证旧模板拒绝原因

**Files:**

- Modify: `tests/integration/test_installation_smoke.py:40-125`
- Modify: `tests/support/installation_smoke.py:30-169`
- Modify: `tests/mcp/wheel_smoke.py`
- Test: `tests/docs/test_installation_template.py`
- Docs: `tests/integration/README.md:90-106`
- Test: `tests/docs/test_installation_contract.py`

- [ ] **Step 1: Write the failing test**

在 `test_sdist_matrix_covers_base_and_mcp_with_migrated_tags` 中，检查安装测试收集到的 sdist 两种变体，另用合成下载验证旧格式能到达准确的拒绝分支，网络失败不能满足断言。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/docs/test_installation_contract.py::test_sdist_matrix_covers_base_and_mcp_with_migrated_tags
```

预期失败于目前 wheel 和 checkout 有两种模式而 sdist 只覆盖 MCP。

- [ ] **Step 3: Describe the minimal implementation**

```text
按 wheel 的 base/mcp 参数化 test_candidate_sdist；在新临时目录验证安装记录、脚本身份和扩展有无。checkout 也验证两模式
wheel_smoke 的本地配置改用显式行，保留基础入口和 MCP 握手、工具发现
继承历史任务 16 冻结的 0.18.0、0.19.0 目标提交。模拟下载须校验精确 URL、项目、版本及模板字节，只有指定格式异常才算旧格式负例
用任务 0 固定的 0.28.0 旧端点数组与提供商级协议测试迁移诊断。禁止在导入、收集和 test_candidate_ 用例中获取尚未公开的标签
保留 test_official_ 对真实标签、升级卸载、手动配置和结果文件的验证。手册 D 无筛选运行全部用例，不为缺少线上对象添加自动跳过
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/docs/test_installation_contract.py::test_sdist_matrix_covers_base_and_mcp_with_migrated_tags && uv run --locked --extra mcp pytest -q tests/docs/test_installation_template.py tests/integration/test_installation_smoke.py && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。收集不联网。验证候选与正式标签用例分组无遗漏。两个历史固定项保持不变。

- [ ] **Step 5: Refactor (keep tests green)**

沿用 `isolated_installation` 的网络允许列表及全新工具目录，去除重复轮子和源码包安装逻辑。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 26: 准备同一真实网关的混合协议验收

**Files:**

- Create: `tests/integration/test_live_mixed_instance_protocols.py`
- Modify: `tests/support/live_config.py:39-62`
- Test: `tests/acceptance/test_llm_provider_failover.py`
- Docs: `tests/integration/README.md:51-89`
- Test: `tests/unit/test_live_config.py`

- [ ] **Step 1: Write the failing test**

在 `test_mixed_probe_preserves_one_provider_and_shared_credentials` 中，模拟操作方提供已确认兼容的网关配置副本，两个 OpenAI 端点和另一个协议共享同一提供商。给出两个独立提供商作为反例。断言只有前者能用于此次实测，未指定时零请求跳过。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_live_config.py::test_mixed_probe_preserves_one_provider_and_shared_credentials
```

预期失败于现有单行助手会移除兄弟实例，无法保留原凭据池验证跨协议。

- [ ] **Step 3: Describe the minimal implementation**

```text
追加专用实测装配，普通 selected_template 继续只返回一行。以模板的配置和已明确确认兼容的局部覆盖构成唯一自定义 LLM 提供商
从显式实例名选择同协议不同端点、跨协议两组，保留同一成员序列、策略、代理和预算；不得猜测某个公开端点支持额外协议
仅在测试体且 WEB_SEARCH_RUN_INTEGRATION=1 时取得已授权的测试配置。无兼容入口就按组标记未验证，分别记录缺少的能力
先通过本地传输证明回调只记录成员序号、路径类别、结构、次数及结果，再把同一套断言用于真实响应
在正常装配中按实例调用，观察对应路径和成功解析，互不替代。未发生实际调用不能算通过
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_live_config.py::test_mixed_probe_preserves_one_provider_and_shared_credentials && uv run --locked --extra mcp pytest -q tests/unit/test_live_config.py tests/integration/test_live_mixed_instance_protocols.py && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。只使用合成服务的离线验证通过，实测另计。缺少任一组合要明确列出缺口，不能回退到其他网关。

- [ ] **Step 5: Refactor (keep tests green)**

测试专用设置路径在集成指南中定义，保持现有生产配置字段不变。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 27: 验证真实 Search、Fetch、processing 与缓存链路

**Files:**

- Create: `tests/integration/test_live_instance_workflow.py`
- Read: `tests/support/instance_gateway.py:36-51`
- Read: `tests/support/live_config.py:129-178`
- Read: `src/agent_search_gateway/runtime/assembly.py:34-73`
- Test: `tests/acceptance/test_instance_fetch.py`
- Docs: `tests/integration/README.md:51-89`
- Test: `tests/unit/test_live_smoke_validation.py`

- [ ] **Step 1: Write the failing test**

在 `test_workflow_probe_rejects_synthetic_processing_evidence` 中，给同一套判定输入两段脱敏轨迹，一段只有 Fetch 适配器及合成处理，另一段含独立的真实阶段发送和再次 Fetch 的命中。要求第一段不得满足真实 processing。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_live_smoke_validation.py::test_workflow_probe_rejects_synthetic_processing_evidence
```

预期失败于只检查返回正文会把本地替身或已有缓存当成真实取文与处理。

- [ ] **Step 3: Describe the minimal implementation**

```text
从模板副本取明确启用的 Search、Fetch 和真实 processing 行，保留池引用，使用 resolve_config 正常装配；本场景不走 resolve_with_postprocessor
在隔离目录先查 Status，按公开精确实例名称 Search，选择返回的公开且适合取文的 URL
记录实际取文和至少一次真实处理请求，按输入与缓存状态标注每阶段。若已复用搜索正文，另用本次搜索返回的冷候选验证取文
相同 URL 与 focus 再 Fetch，比较正文、缓存状态及取文发送计数不增加。区分缓存复用、URL 不适用、业务拒绝和依赖错误
仅打印类别、计数、耗时和结果。无合适结果或处理请求未发生要列缺口
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/unit/test_live_smoke_validation.py::test_workflow_probe_rejects_synthetic_processing_evidence && uv run --locked --extra mcp pytest -q tests/unit/test_live_smoke_validation.py tests/acceptance/test_instance_fetch.py tests/integration/test_live_instance_workflow.py && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。离线使用真实网关代码与模拟传输测试判定边界。实际链路证据独立于常规模板适配器探针。

- [ ] **Step 5: Refactor (keep tests green)**

复用隔离 HOME、公开输入和记录钩子，限制发往明确选择的上游。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 28: 在联合 PR 中直接准备 0.29.0 候选

**Files:**

- Modify: `pyproject.toml:5-9`
- Modify: `src/agent_search_gateway/__init__.py:3`
- Modify: `uv.lock:12-13`
- Modify: `config.example.toml:685-690`
- Modify: `tests/unit/test_package_metadata.py:7-8`
- Modify: `tests/docs/test_installation_contract.py:16-75`、`tests/docs/test_installation_template.py:68-86`
- Read: `scripts/build_docs.py:15-54`、`.github/workflows/pages.yml:3-8`、`scripts/release_migration/targets.json`
- Read: `docs/maintainers/20261227-release-and-instance-rollout.md` D–G
- Docs: `README.md:8-37`
- Docs: `README.md:1595-1635`
- Docs: `CHANGELOG.md:9-18`
- Docs: `docs/public-interface.md:5-7`
- Docs: `docs/site/index.html:156-173`
- Docs: `RELEASING.md:5-30`
- Test: `tests/docs/test_documented_config.py`

- [ ] **Step 1: Write the failing test**

在 `test_unified_release_matches_dblp_and_migration_notice` 中，基于冻结清单和独立目标值 `0.29.0`，先断言主线项目与模块版本，随后逐项验证锁文件、DBLP、安装示例、模板和站点。另断言历史 `v0.28.0` 仍指向旧语义对象，合并前检查不查询尚未公开的标签。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/docs/test_documented_config.py::test_unified_release_matches_dblp_and_migration_notice
```

预期失败于仍为 `12.0.0` 的主线项目版本。后续逐例对应锁条目、DBLP 标识或文档未同步。

- [ ] **Step 3: Describe the minimal implementation**

```text
同一工作分支将项目、模块与锁中本项目版本从 12.0.0 直接同步为 0.29.0，不创建 0.28.0 主线变更
显式查找 dblp 下 endpoint=search_publ、interface=academic 的目标行，extra_body.app 与 README 都写 agent-search-gateway_0.29.0
更新包版本、安装来源、候选文件名、模板脚本、站点和断言。历史迁移表、两个安装提交、发布工作流和旧配置保持冻结
README 与 Pages 区分当前源码和已验证发行。根据实际安装版本选择模板，标签示例注明发布条件，保留 0.28.0 的旧指南指引
变更记录保留 Unreleased，单列 0.29.0 的变更说明、默认启用风险、Status 升级和回滚方法。线上日期以 Release 为准
核对 RELEASING.md 的 DBLP 路径和破坏性改动策略，注明合并不会发版。无提前打标签、推送或发布动作
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/docs/test_documented_config.py::test_unified_release_matches_dblp_and_migration_notice && uv run --locked --extra mcp pytest -q tests/unit/test_package_metadata.py tests/docs && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。版本文件、构建产物和所有面向用户的示例一致，依赖、历史身份、演练记录未被意外修改。该任务可在 `0.28.0` 尚未上线时完成。

- [ ] **Step 5: Refactor (keep tests green)**

让标识断言跟随实际项目版本，保留预发行后缀与独立期望校验。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

## 一个 PR 的联合验收与交接

### 1. 代码、类型、安装包及文档

- [ ] 先对照当时的 `.github/workflows/ci.yml` 和 `RELEASING.md`。使用干净的本次构建目录，禁止清除其他会话的产物。按下列顺序执行。

```bash
export WEB_SEARCH_RUN_INTEGRATION=0 ASG_RUN_INSTALLATION_SMOKE=0
uv lock --check
uv sync --locked --all-groups --extra mcp
uv audit --locked --preview-features audit-command
uv run --extra mcp ruff format --check src tests scripts
uv run --extra mcp ruff check .
uv run --extra mcp mypy src tests scripts
uv run --extra mcp pytest -v
uv run --group docs --extra mcp python scripts/build_docs.py
test -f site/index.html && test -f site/api/agent_search_gateway.html
uv build
```

逐条执行，任一非零就记录并停在该关。预期锁文件一致、审计通过、格式和类型无误、离线测试无失败，站点版本已替换，独立空输出目录得到一个 wheel 和一个 sdist。对照 `.github/workflows/ci.yml:14-198` 核对 Linux Python 3.11–3.14、macOS 3.12、文档、基础及 MCP wheel、敏感 URL 与 secret-scan，受保护 `main` 的 `verify` 以真实 CI 结果为准。

- [ ] 在隔离 HOME 使用一份已迁移的部署副本，指向实际的配置路径。先检查原配置和副本的摘要，再运行 `uv run --locked --extra mcp asg doctor`。仅在测试目录以 `uv run --locked --extra mcp asg start` 启动单独守护进程，从另一终端同一隔离 HOME 执行 `uv run --locked --extra mcp asg status`，对照启用清单、两个 MCP 入口、使用实例的业务请求和内部引用。只停止该测试进程。前后实测原件和副本字节不变。
- [ ] 对照任务 0 的独立期望和本地演练对象，单列字段、默认开关与版本标识差异。确认历史 31 行仍保持旧配置。常规 CI 沿用 `verify`，包括 `quality`、`tests`、`docs`、`package`、`secret-scan`。不访问私有演练目录、待建标签或发布凭据。合并后再核验真实版本。

### 2. 合并前的候选包安装

- [ ] 在本次干净检出的 `dist/` 只保留刚构建的 wheel 和 sdist。先核对收集结果，再运行候选安装。安装依赖可以联网，验证不依赖官方历史标签。

```bash
ASG_RUN_INSTALLATION_SMOKE=0 WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest --collect-only -q tests/integration/test_installation_smoke.py
ASG_RUN_INSTALLATION_SMOKE=1 WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -v -rs tests/integration/test_installation_smoke.py -k test_candidate_
```

- [ ] 确认候选 wheel、sdist、checkout 的 base 与 MCP 模式、命令、工具发现、模板创建和卸载保留通过。逐项列出未选的 `test_official_` 用例，不能记为通过。对应真实标签安装、升级、卸载及旧模板下载由手册 D 全量补验。

### 3. 真实上游

- [ ] 先禁止联网收集一次。检查收集过程中没有读取认证值、启动进程或发送请求，记录实际 node ID、目标实例、可用能力和缺口。混合协议与业务链路沿用同一开关，下面第二条命令包含两项新套件，不要为了汇总重复调用。

```bash
WEB_SEARCH_RUN_INTEGRATION=0 ASG_RUN_INSTALLATION_SMOKE=0 uv run --locked --extra mcp pytest --collect-only -q tests/integration --ignore=tests/integration/test_installation_smoke.py
WEB_SEARCH_RUN_INTEGRATION=1 ASG_RUN_INSTALLATION_SMOKE=0 uv run --locked --extra mcp pytest -v -rA tests/integration --ignore=tests/integration/test_installation_smoke.py
```

- [ ] 只用公开无敏感输入和运行期环境值。按模板保留 `use_proxy`、额度、重试与输入限制，记录每项主动覆盖及实际尝试次数。需要网络代理时按 LocalHost 会话约定只为当次进程恢复，不改变共享代理或展示凭据。不因为历史工作跳过某个提供商，不预设用例数量。
- [ ] 分别记录同一池的 Chat 与 Responses、跨协议组合、真实 processing、一次真实 Fetch 和再次 Fetch 无重复取文的证据。缺少兼容端点、凭据、安装条件或适合的真实结果时逐项标为跳过或未验证。单独两个提供商只算各自能力，模拟后处理只算适配器覆盖。
- [ ] 有失败时按网络或代理、认证、配额、上游能力、实现缺陷、原因未明分组。重试前明确原因及请求成本，仅对失败的精确 node ID 重试，保留前后结果。不要记录令牌、代理值、完整 URL、请求或响应。

### 4. 验收报告

| 分类 | 每项需要的证据 |
|---|---|
| 版本与配置 | 基线提交、目标提交、模板前后启用与停用差异、内部引用、旧格式诊断、重启前警示和私有副本完整性 |
| 运行时 | Native 三元组覆盖差集、四组合的路径与解析、凭据顺序、并发与冷却、取消释放、预算边界和实际尝试数 |
| 用户接口 | CLI 与 MCP 两传输的 Status 字段和顺序、错误分类、精确选择与调用数、无敏感内容、热缓存行为 |
| 回归与安装 | 命令、环境、通过、失败、跳过、未执行、原因及影响。分离离线、联网安装、真实上游和仍缺能力的验证 |
| 发行准备 | 固定源提交和离线演练依据、`0.29.0` 候选、回滚配对、手册 D–G 的待验证清单。禁止以构建结果宣称已发布 |

### 5. 提交唯一的 PR

- [ ] 对照历史计划的交接清单和全部功能提交，核实工作树里只有审核所需的代码、文档、固定清单和测试。隔离历史分支、bundle、原始包、管理记录和凭据均不进入 PR。
- [ ] 两份计划的开发和联合验收完成后，从同一分支向 `main` 提交一个 PR，分别说明迁移工具、历史对象验证和实例配置变更。附本地结果、真实上游缺口、变更范围和合并后待验清单。按正常审查处理评论与 `verify`，不跳过或降低受保护检查。
- [ ] 代码交付到此为止。合并后由发布执行者按[操作手册 A–G](../../maintainers/20261227-release-and-instance-rollout.md)确认实际合并 SHA 与 `main` 上的 `verify`。先完成 31 个历史版本的线上验收、清理与 `0.28.0` 默认安装，再发布并独立核验 `0.29.0`。不需要另提发布准备 PR。

## 覆盖复核

| 规格 | 对应任务 |
|---|---|
| A 交接与 §§1–3.1、E §2、T §§1–2 | 0–6、9–11、24、28 |
| A §§3.2、4–5、E §4、T §§3–4 | 7–8、12–16、19–20 |
| A §3.3、E §§1、3、5、T §§4–5 | 17–22 |
| A §§3.3、6–7、E §§5–6、T §§4–7 | 9–11、23–28、联合验收及手册 D–G |

最终只存在一份 `InstanceKey.provider / .instance` 身份和行上的 `protocol / endpoint`。只有 LLM 使用 `LLMPair`，预约沿 `CredentialReservation[LLMAdapters]` 传递。`PreparedLLMClient` 仍负责单个协议。`api_endpoint` 仅可出现在旧输入、迁移诊断、历史说明和现有适配器私有实现中。所有运行时验收均留待实施。
