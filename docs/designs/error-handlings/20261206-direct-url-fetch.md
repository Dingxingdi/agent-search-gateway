# Error Handling: Direct URL Fetch (Issue #10)

- 日期：2026-12-06
- 基线：v4.1.0（`61a52ab`）
- 工作树 / 分支：`design-direct-url-fetch-20261206`
- Issue：[#10](https://github.com/Dingxingdi/agent-search-gateway/issues/10)
- 对应架构：`../architectures/20261206-direct-url-fetch.md`

## 1. Error Model & Ownership

统一 Fetch 入口仅改变合法未知 URL 的初始化行为。继续使用原 ErrorCode、InputFailure、ExecutionFailure、ProtocolFailure、daemon error boundary、CLI/MCP 结果表示、Provider/Credential/LLM retry/fallback 与六阶段 URL 状态机。不得因为 abstract 为空或 URL 尚未 Search 而引入不同的失败分类、附加检查、额外 Search 或另一套 Pipeline。

| 边界 | 处理责任 | 本次变化 |
|---|---|---|
| CLI / MCP / socket 参数校验 | 原各入口与 URL normalization | 不变 |
| URL Record 初始化 | FetchOrchestrator 与 URLStore | 合法未知 URL 在 per-URL lock 内创建 NEED_FETCH，不抛 URL_NOT_ADMITTED |
| Search admission / metadata completion | 原 Search 流程与 Store.admit | 非空输入校验不变；缺失摘要可以补全 |
| Fetch Provider 执行、retry、credential/provider fallback | 原 HTTP/Provider/CredentialPool/FetchScheduler | 不变 |
| 正文判断和生成阶段 | 原 LLMStages、Fetch LLM invocation scheduler、FetchOrchestrator | 不变 |
| URL 状态提交 | URLStore | 允许空 abstract；保持正文/状态不变量 |
| CLI/MCP 响应与诊断 | 原 daemon/protocol/CLI/MCP | 保留旧错误码与映射；新 Fetch 不产生准入拒绝 |

不按 URL 是否已被 Search、Provider 错误英文消息、HTTP 状态码或正文片段新增错误分类。配置/start/doctor、daemon 生命周期、Search 部分成功/全部失败/空结果及结果文件写入失败契约均保持现有行为。

## 2. Request Validation & Initialization

| 情况 | 处理 | URL Store 副作用 |
|---|---|---|
| CLI 参数缺失/非法、MCP schema 不合规、socket request 字段/类型非法 | 按原入口的参数/协议错误处理 | 不创建、不变更记录，不发送业务 Provider 请求 |
| URL 为空、非 HTTP(S)、缺失 hostname 或现有 normalize_url 判定无效 | 保留 INVALID_URL（`invalid_url`）及既有响应边界 | 无记录创建/更新，不调用 Fetch Provider 或 LLM |
| URL 通过现有 normalize_url，但 Store 不存在该 key | Singleflight leader 在 per-URL lock 内 get-or-create，进入正常 Fetch | 原子创建五字段记录，abstract/raw_content/content 均为空，NEED_FETCH |
| 已存在记录（不论 abstract 是否为空） | 直接进入原状态机 | 不覆盖现有记录，不按来源重新初始化 |
| focus 为空或仅空白、合法 focus | 保持现有 strip/default 和 normalized key | 不新增状态字段；Focus Summary 不缓存 |
| daemon 无法连接或正在 shutdown | 保留原 transport/shutdown 错误 | 未到达业务逻辑的请求不创建记录 |

不新增 HTTP(S) 解析规则、URL 长度限制、预探测、HEAD、DNS 查询或 Search。URL 格式通过不证明目标存在、内容正确或安全。

`ErrorCode.URL_NOT_ADMITTED` 及 MCP 的旧错误码映射继续保留，以兼容现有协议错误解析和较早 daemon 的响应；新 daemon 的合法未知 URL 不再走此分支，旧 Fetch 日志中的该拒绝原因也不再由新入口产生。不要把任何其他执行或业务错误改写为 URL_NOT_ADMITTED。

## 3. Provider Execution & Semantic Failures

直接 Fetch 和 Search 已发现的 URL 使用完全相同的 Scheduler、Provider 顺序与可用性策略、CredentialPool、HTTP retry、限速/并发 gate 与 Fetch LLM provider pool。禁止为直接 Fetch 加重试轮次、跳过候选校验、自动 Search、并行 hedging 或重新执行已经完成的正文阶段。

### 3.1 Fresh candidate path (NEED_FETCH)

| 事件 | 现有处理 | 最终状态/响应 |
|---|---|---|
| 无启用 Fetch Provider | 不调用 Provider/LLM；抛 NO_URL_FETCH_PROVIDERS | 保留 NEED_FETCH；执行错误 |
| Provider transport/HTTP/解析/限额等待等执行失败 | 原 credential retry/fallback；Scheduler 按既有结果尝试其他未尝试 Web Provider | 候选仍未接受，保留 NEED_FETCH |
| 候选未通过 Cheap Check 或合法 Judge ok=false | 当前候选语义拒绝，不提交其正文；继续现有 Web Provider fallback | 若后续接受则进入原正文处理；否则按 Scheduler 汇总结果 |
| 所有候选路径仅执行失败且正常耗尽 | Scheduler execution_failure；FetchOrchestrator 抛 ALL_PROVIDERS_FAILED | NEED_FETCH；下一独立请求仍可重试 |
| 正常耗尽，无接受候选且至少存在一次 Scheduler semantic_failure（可混有执行失败） | Scheduler semantic_failure；mark_unavailable | UNAVAILABLE；成功响应 UNAVAILABLE_MESSAGE |
| Fresh candidate Judge 的依赖执行/阶段输出校验最终失败 | 既有 Fetch LLM pool 耗尽/阶段异常传播；Scheduler 不把异常当作合法语义拒绝，也不继续该轮 Web fallback | 保留 NEED_FETCH；现有 typed error（通常 LLM_STAGE_FAILED）；下一独立请求可能重新抓取 |
| 接受候选且只有 raw_content | 原子提交已通过 Cheap Check/Judge 的候选 | NEED_CLEAN |
| 接受候选且具有 content | 原子提交同一候选的 raw_content/content | NEED_SAFETY |

“网页不存在”并非单独的状态或错误码。目标 URL 404、DNS 失败、Provider error envelope、空响应、错误页或无意义正文分别按原 Adapter/Scheduler/LLM 边界处理。尤其不能把所有 404/空响应都强制解释为 semantic_failure：Adapter 拒绝空正文等可属于执行失败；只有既有 Scheduler 产出的语义失败才适用对应终态规则。合法格式的幻觉 URL 可能消耗调用额度，也可能返回一个可被接受的真实页面；当前 Judge 并非 URL 真实性或事实核验机制。

正常耗尽与异常提前传播必须区分；不能仅因某个较早候选被语义拒绝，就把随后发生的终止性 Judge 执行异常转成 UNAVAILABLE。

### 3.2 Existing candidate path (NEED_JUDGE)

Search 自然提供的候选仍按原规则读取 content 或 raw_content 进行 Cheap Check 和 Judge。合法拒绝清除整对候选并返回 NEED_FETCH，继续实际抓取；不是立即将 URL 标为 UNAVAILABLE。Judge 执行失败则抛 LLM_STAGE_FAILED，保留 NEED_JUDGE 及原候选，以便后续请求重试 Judge。合法接受按原 NEED_CLEAN/NEED_SAFETY 规则推进。不得因候选来自 Search 就跳过验证，也不得因 abstract 为空重新判断已接受的正文。

## 4. LLM Stages & Recoverable States

保留 issue #7/#8 后的 LLM 阶段契约和 invocation fallback；合法 ok=false 是业务结果，不允许通过换模型重判以规避拒绝。阶段执行/输出校验失败沿原 fallback 及异常边界传播；没有新增 prompt、模型配置、摘要生成或 stage retry。

| 阶段 / 事件 | 处理 | 保留/更新状态 |
|---|---|---|
| Content Clean 成功，符合非空文本契约 | 原 Store.set_clean_content | NEED_SAFETY |
| Content Clean 失败或最终输出非法/空白 | 原 LLM_STAGE_FAILED，不提交无效 content | NEED_CLEAN；保留已接受 raw_content |
| Safety 合法 ok=true | 原 Store.mark_ready | READY |
| Safety 合法 ok=false | 原 Store.mark_unavailable | UNAVAILABLE；成功返回 UNAVAILABLE_MESSAGE，不返回正文 |
| Safety 执行或输出校验最终失败 | 原 LLM_STAGE_FAILED，不视为安全通过或语义拒绝 | NEED_SAFETY；下一独立请求只重试尚未完成的阶段 |
| Focus Summary 成功 | 返回现有请求级摘要，不缓存 focus 或 summary | READY |
| Focus Summary 执行/输出失败 | 原 LLM_STAGE_FAILED，不退回返回完整正文 | READY；下一请求按 focus 重试，正文/Safety 不重跑 |
| 已 READY，且无 focus | 直接复用既有正文 | READY |
| 已 UNAVAILABLE，任意 focus | 返回原 UNAVAILABLE_MESSAGE；不调 Provider/LLM，不运行 Focus | UNAVAILABLE |

现有 UNAVAILABLE 可以保留内存中已经接受或清洗的正文，但 Fetch 必须先判断终态，绝不能因 raw_content/content 非空而返回不安全正文或将其送入 Focus Summary。不要新增对 UNAVAILABLE 正文的清除、重置或 TTL；这属于现有机制的延续。本次允许更多 URL 首次直接进入状态机，不改变其中任一转换或拒绝决策。

## 5. Search Admission & State Interaction

保留 Web Search 非空 abstract 过滤、`URLStore.admit` 对 blank abstract 的 ValueError、`admit_candidate` 约束、ResultWriter 的非空 Web abstract 检查和 Paper landing 的 title fallback。Store 的空字符串是“尚无 Search 元数据”，不是有效的 Search 摘要。

- Search 输入为空白摘要时，仍按原 Search 过滤/校验规则处理；直接调用 admit/admit_candidate 的非法输入仍拒绝，包括已有记录时。不得因为记录已存在或已 READY/UNAVAILABLE 而绕过摘要校验，不覆盖当前摘要或正文状态。
- Fetch 先创建的记录（任何合法 URLStatus）缺少摘要时，后续有效 Search 仅补充首个非空摘要。Metadata-only admission 对当前 snapshot 同步 replace abstract，不重置正文、状态或错误终态。
- Search 自然返回正文时仍只允许在原规则的 NEED_FETCH 缓存整对非空候选并进入 NEED_JUDGE；不覆盖已经存在的完整候选、NEED_CLEAN/NEED_SAFETY、READY 或 UNAVAILABLE。终态分支仍可补摘要而不运行正文阶段。
- Fetch 先遭遇纯执行失败保留 NEED_FETCH，后续 Search 自然候选可以按原规则进入 NEED_JUDGE；后续 Fetch 可复用该候选。Fetch 先进入 UNAVAILABLE，则 Search 可输出该 URL 的有效摘要，但不得使其恢复可用。
- Paper PDF 元数据仍不由 Paper Search 自动 admission。直接请求该 URL 时统一进入正常 Fetch；不保证任一 Provider 支持 PDF 正文。测试 Search 是否真的 admission 某 URL 时，应在直接 Fetch 前检查 Store，而不是把 Fetch 拒绝作为 Search 质量/元数据边界的代理断言。
- 不在 Search 结果中凭空输出仅被 Fetch 初始化的 URL。只有实际 Search 发现且满足原结果筛选规则的 URL 才会参与当前结果输出。

## 6. Concurrency, Cancellation & Recovery

复用原 normalized URL + normalized focus Singleflight key，Store per-URL serialization 和 cancellation/cleanup 机制。

1. URL normalization 必须早于 Singleflight 和 Store 初始化。Singleflight leader 获取原 URL lock 后重新读取或初始化记录。等待锁时不得先插入记录；若已有 Search 记录则必须复用。
2. 同 URL 同 focus 的重叠请求共享结果/异常；不同 focus 的请求依然通过同一 URL lock 串行推进正文状态。不同 URL 的并发和既有限速/容量 gate 不变。
3. 自然候选 admission 继续在原锁规则下重新读取记录。Metadata-only admission 仍同步无 await；其摘要更新可发生在 Fetch 等待 Provider/LLM 的期间。Fetch stage mutation 必须从 Store 当前 snapshot 更新正文/状态，禁止用过期的 snapshot 整体覆盖后到的摘要。
4. 取消、shutdown、客户端断连沿用现有语义；不增加自动重放、后台 retry、强制转为 UNAVAILABLE 或回滚整个记录。若取消发生在初始化前，Fetch 不创建记录；初始化后按最后成功提交的状态保留，未完成的阶段不应被标为完成。其他并发 Search 的合法更新仍保留。
5. daemon 重启清除全部内存状态。之后合法直接 Fetch 按初始 NEED_FETCH 重新处理，不需 Search 恢复准入，不增加持久化、TTL 或强制刷新。取消/断连导致客户端无法确定执行结果时，沿用现有不自动重试的说明；重试可能额外消耗额度。

不为来源或错误新增锁、全局并发上限、缓存分区、状态标记、跨请求失败计数或 provider cooldown。

## 7. External Errors & Observability

| 公开结果 | 新版本行为 |
|---|---|
| `invalid_url` | 保持原非法 URL 错误 |
| `url_not_admitted` | 保留 enum 和旧 daemon 的 MCP 映射；不再由新统一 Fetch 入口产生 |
| `no_url_fetch_providers` | 原执行错误 |
| `all_providers_failed` | 原 Provider 执行失败汇总 |
| `llm_stage_failed` | 原阶段执行/输出失败 |
| `bad_request` / `protocol_error` / `config_error` / `daemon_shutting_down` | 保持原边界 |
| `UNAVAILABLE_MESSAGE` | 保持成功文本响应：`URL unavailable: it may have failed content validation or been flagged as unsafe.` |

CLI 继续采用成功 stdout / 失败 stderr 及既有退出码；MCP 成功使用原 literal TextContent、isError=false，业务错误继续 isError=true，schema 错误沿原 JSON-RPC INVALID_PARAMS；socket 响应字段不变。UNAVAILABLE_MESSAGE 不属于 execution failure，也不能作为所有不存在/无法访问 URL 的唯一结果。

继续使用现有安全诊断、redaction、URL 表示及日志事件。Store 创建记录/补充摘要沿用 commit 事件（同状态更新也可能产生事件），移除新 Fetch 路径中已不可达的 `url_not_admitted` 日志。不得额外记录原始 URL 凭据、敏感 query、正文、完整摘要、LLM prompt、API key 或上游错误 payload；不新增日志 schema。

## 8. Security Boundary & Non-Goals

遵循已确认的最小改造范围：本次保留现有 URL normalization、可信调用方/部署模型、MCP HTTP transport security 和各 Provider 的网络策略；不新增 IP/DNS/redirect 限制或宣称完成 SSRF 防护。直接入口扩大目标范围，URL 格式合法不能证明该地址可安全访问。正文 Safety 在请求及部分 LLM 阶段之后执行，不能防止前置网络访问、Provider side effects 或所有恶意正文/提示注入。

README 与公共接口文档必须明确：仅供可信调用方使用，任意通过现有格式校验的目标可能被传给配置的 Provider，实际访问权限取决于 Provider 和部署；不要向不可信用户开放该能力。直接请求可能消耗 Fetch/LLM 额度、增加内存记录或触发既有 UNAVAILABLE 终态缓存。完整网络访问限制及其他防滥用策略留待独立设计。

不借本次需求调整既有 Provider 重试、错误分类、Safety prompt、缓存恢复策略、配置、Search 输出格式或公共错误结构。
