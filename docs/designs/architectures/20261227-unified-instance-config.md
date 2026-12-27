# 统一 Native、LLM 和 Agent 实例配置

设计日期 2026-12-27。目标版本 `0.29.0`。

## 接手范围

按[历史迁移计划](../plans/20261227-release-history-migration.md)完成工具、工作流和隔离演练后，在同一工作树接续[实例配置计划](../plans/20261227-unified-instance-config.md)。两份计划合成一个 PR。开发期间以原 `v12.0.0` 的完整提交和旧模板为基线，保留独立的行为样本。主线直接准备 `0.29.0`，不等待线上 `0.28.0`，也不把实例代码写入历史对象。

合并后按[发布操作手册](../../maintainers/20261227-release-and-instance-rollout.md)执行。先在真实 `0.28.0` 上复核旧行为，完成历史发布、限定清理和默认安装验证。再从经核准的合并提交正式发布 `0.29.0`。实例开发不需要 Owner 登录、调整保护或操作发行目录。

## 1. 范围与假设

统一三类提供商的实例声明。保留内置提供商识别、自定义 LLM 的 `type = "llm"`、接口能力、连接设置、凭据顺序、配额和重试语义。保持 CLI 和 MCP 的 Search 与 Fetch 请求结构，扩展两者的 Status。

不增加协议、凭据子集选择、模型发现或上游兼容性探测。一个提供商的全部可用凭据都可能分配给任一启用实例。运营者需确保其兼容，必要时拆分成不同的 LLM 提供商。

## 2. 架构概览

从 `[[providers.<provider>.instances]]` 按声明顺序解析，以 `InstanceKey(provider, name)` 作为统一身份。提供商负责共用连接或进程资源。实例指定用途、调用方式、模型和参数。请求按实例名筛选，执行时复用已有调度器。状态清单从已绑定的运行时导出。

## 3. 设计决策

### 3.1 声明与迁移

| 字段 | Native | LLM | Agent |
|---|---|---|---|
| `name` | 必填 | 必填 | 必填 |
| `interface` | 必填，匹配端点支持的用途 | 必填，web、academic、fetch、processing | 必填，web、academic、fetch |
| `endpoint` | 必填，匹配注册表 | 必填，与协议组合校验 | 禁止 |
| `protocol` | 禁止 | 必填 | 禁止 |
| `model` | 禁止通用模型字段 | 启用时必填 | 省略时使用程序默认值 |
| `extra_body` | 按端点能力 | 按协议和端点 | 禁止 |
| `enabled` | 默认 true | 默认 true | 默认 true |

- 禁用项也要填写名称和接口。名称非空、区分大小写，同一提供商内跨端点和用途唯一。模型、端点、用途完全相同的多套参数可以共存。显式名称增加配置行数，但更换模型无需改变调用者的引用。
- 先检查结构、已给字段、类型、适用接口、协议组合及重名，再检查启用项的必需参数、凭据和引用。禁用实例不进执行目录，也不能被请求激活。
- 移除 Native 的旧端点数组、LLM 提供商级 `protocol` 和旧字段 `api_endpoint`，拒绝可识别的旧格式和错位字段，给出路径和替换示例。禁止自动推导名称、接口或写回用户配置。
- 迁移时按原解析顺序展开各数组，显式填入原来生效的名称和接口以保持引用及优先级。特别检查省略 `enabled` 的旧声明。原来停用的项应明确写 `enabled = false`。某些已写名称和接口的旧 Agent 声明与新格式相同，单凭结构无法识别。迁移说明需在重启前提醒检查，避免新增调用。

### 3.2 连接和执行

代理、凭据策略和共享连接选项保留在提供商。`api_url`、认证环境变量引用、限额仍属于各凭据。Agent 的命令、环境和进程限制保留在提供商。

Native 按提供商、端点与接口查注册表。LLM 在实例上绑定 `(protocol, endpoint)`，支持现有四种组合。每个凭据按需持有这些组合的适配器。所有实例共用一个提供商凭据池和轮询位置，保留故障转移、限速、并发与冷却逻辑。避免独立建池导致轮询或限额失真，代价是每个凭据可能持有多个轻量适配器。

Search、生成式 Fetch 和内部 processing 都按所选实例的组合校验参数、准备请求、按真实请求体截断、发送及解析。不能再用提供商的单一客户端决定所有实例的序列化方式。切换凭据不改变实例的协议、端点和模型。

### 3.3 公开行为

Search 保留可选的 `instance` 选择器，省略时展开匹配的启用项，不新增模型、协议或端点筛选。多个启用的搜索实例可能产生多次计费。Fetch 保留 `fetch.order`、提供商与实例选项的层叠顺序。各目标分别校验覆盖参数。`fetch_llm` 仍只引用已启用的 processing 实例。

Status 展示已启用的 web、academic、fetch 实例名和接口。Native 加入端点，LLM 加入协议、端点和模型，Agent 只在配置模型时展示模型。内部 processing、resolve、禁用项、私有选项、地址和凭据不公开。更新严格的清单解码器，随守护进程一起更新 CLI 和 MCP，以免旧解码器拒绝新增字段。

## 4. 组件与职责

| 组件 | 接口与输入 | 责任、状态和输出 |
|---|---|---|
| `config/declarations.py`、`config/migration.py` | 实例数组及提供商类型 | 解析字段、检查迁移错误，输出有序实例声明 |
| `config/connections.py`、`config/references.py` | 声明、连接及引用 | 校验可用凭据与池引用，输出连接配置和索引 |
| `runtime/resources.py`、`providers/llm/pooled.py` | 启用组合与各凭据 | 管理共享池、适配器集合和资源生命周期 |
| `runtime/bindings.py`、`providers/llm/options.py` | 实例和共享资源 | 绑定执行入口、参数策略及模型，不复制轮询状态 |
| `search/`、`fetch/`、`llm/` | 调用选项和绑定后的实例 | 处理请求私有参数及结果，沿用现有调度 |
| `runtime/inventory.py`、`contracts/inventory.py`、CLI 和 MCP | 运行目录及消息 | 编解码并展示白名单内的公开字段 |

## 5. 数据流

```text
启动与配置检查
    解析声明，检查身份、接口、选项、凭据与引用
    失败时报告字段路径；若资源已部分创建则释放
    每个提供商仅创建一套共享资源，再绑定各启用实例并生成公开目录

Search
    按选择器展开匹配实例；无效选择在上游调用前报错
    逐实例合并参数、绑定输入并准备请求，按既有并发策略执行
    超时或拒绝时保留现有的逐实例失败报告

Fetch 与内部处理
    按优先级展开候选，选项非法时在缓存和网络访问前报错
    取得预约后按所选实例执行；超时或拒绝时遵循已有回退规则
    需要 processing 时根据池引用取得对应实例，完成或取消后释放预约

Status
    过滤为公开用途，按类型选择字段，守护进程编码
    CLI 和 MCP 解码，非法字段组合沿用协议错误处理
```

## 6. 接口示例

以下片段展示同一 Native 端点的两个实例以及同一 LLM 提供商的两种端点。省略了已有连接设置、凭据和处理池引用。

```toml
[[providers.linkup.instances]]
name = "standard"
interface = "web"
endpoint = "search"
extra_body.depth = "standard"

[[providers.linkup.instances]]
name = "deep"
interface = "web"
endpoint = "search"
extra_body.depth = "deep"
enabled = false

[providers.openai_main]
type = "llm"

[[providers.openai_main.instances]]
name = "web"
interface = "web"
protocol = "openai"
endpoint = "responses"
model = "gpt-4.1"

[[providers.openai_main.instances]]
name = "processing"
interface = "processing"
protocol = "openai"
endpoint = "chat_completions"
model = "gpt-4o-mini"
```

同步更新示例配置及片段、README、公开接口约定和测试。真实上游测试继续复用配置模板，避免在测试里额外维护一份端点清单。

## 7. 源码版本与安装指南

- 在同一 PR 一次性同步项目、模块、本项目锁条目、DBLP 标识与模板到 `0.29.0`。从 Git 检出运行时使用同一提交的模板。按已安装版本取得发行指南和模板，写清 `0.28.0` 的旧配置与 `0.29.0` 的新配置边界。
- `main` 上的 README、站点和变更记录在发布前也必须准确。把源码示例与已发布包的安装说明区分开，引用已核实的发布列表或按实际版本选择资料。避免提前承诺新标签可下载，或要求发布后再改代码。
- 保留旧包与原配置的配对备份，说明先检查默认启用变化，再同时升级守护进程、CLI 和 MCP。历史包与候选包分别执行适合各自版本的验证。
