## Architecture: Direct URL Fetch (Issue #10)

### 1. Scope & Assumptions

#### In Scope

- 将现有 `url-fetch` / `url_fetch` 统一为可直接接收合法 HTTP(S) URL 的 Fetch 入口，不再要求此前 Search 已经创建 URL Record。
- 保留现有 CLI（包括 `asg`）、MCP STDIO / Streamable HTTP 和 daemon socket 请求及响应结构；不增加 `--direct`、新工具、协议字段或配置开关。
- Fetch 首次遇到 URL 时初始化同一共享 URL Store 中的五字段记录，允许 `abstract = ""`；Search 继续要求非空的 Store admission abstract，Web Search JSONL 仍要求非空摘要，Paper Search 的 landing admission 继续使用摘要或标题。
- 保持首个非空 abstract 优先、正文候选成对提交、六状态转换、现有 Provider/Credential/LLM fallback、Safety、Focus、Singleflight 和 per-URL serialization。
- 更新受影响的错误行为测试、Search/Fetch 交互测试、CLI/MCP 验收与公开文档，明确原来未准入错误的行为变化。

#### Todo

- 独立评估目标 URL 网络访问策略（SSRF、私网/回环地址、DNS、重定向及各 Provider 的实际网络边界）；本 issue 不增加这类限制，也不声称已有完整 SSRF 防护。
- 缓存淘汰、TTL、强制刷新、持久化、失败终态恢复策略、全局额度/并发控制及 Fetch 主动生成摘要均不在本次范围内。

#### Assumptions

- 基线为 v4.1.0 / `61a52ab`。Daemon 持有唯一的内存 URL Store；CLI/MCP 继续位于已配置的可信调用方与 Provider 部署模型中。
- 用户主动选择 Fetch 目标不代表 URL 真实存在、抓取成功或网页安全。格式有效只是进入现有 Pipeline 的前提；正文是否可返回仍由原状态机及检查决定。
- Issue #10 原文要求显式 opt-in；经需求讨论，采用无需 opt-in 的统一入口，这是有意的公开行为变化。旧 Search → Fetch 的正常路径继续兼容。
- 不自动执行 Search，不为 Fetch 伪造、截取或生成 abstract；不新增网络请求、LLM stage 或 Provider 依赖（首次直接 Fetch 本身仍会消耗正常抓取额度）。

---

### 2. Architecture Summary

继续使用薄 CLI / MCP adapter → Unix-domain socket → daemon → FetchOrchestrator → URL Store / Fetch Scheduler / LLM Stages 的既有架构。Fetch 在现有 normalized URL + focus Singleflight 和 per-URL lock 内使用 Store 的 get-or-create 边界；未见 URL 初始化为 NEED_FETCH，随后与所有已有 URL 一样进入原状态机。Search 仍通过原 `admit` / `admit_candidate` 接口写入元数据及自然候选；若 Fetch 已初始化无摘要记录，则补入首个非空摘要，不覆盖任何正文或处理状态。Provider、LLM、协议、运行时构造和缓存生命周期不感知 URL 的创建来源。

---

### 3. Design Decisions

#### Runtime Model

##### Unified Fetch Entry Point

- Description: 任意通过现有 normalize_url 的目标都进入同一 Fetch 流程。存在记录则复用，不存在则在 Store 的 per-URL serialization 内初始化 NEED_FETCH。
- Rational: Agent 选择已知 URL 不需要 Search 摘要辅助筛选；Search 与 Fetch 的职责独立，保持现有组件边界。
- Trade-offs: 原来未知 URL 会在 Provider 调用前拒绝，现在可能产生正常 Fetch 与 LLM 费用；无法保证目标存在或可访问。
- Rejected Alternatives:
  - 新增 direct flag / 新工具：引入 CLI、MCP、协议和分支语义的额外变更，且与已确认的统一入口不符。
  - 自动 Search 或为目标生成摘要：产生无关调用，可能找不到该 URL；强制依赖 Search 违反直接 Fetch 的目的。

#### Interface / Protocol

##### Stable Requests, Intentional Behavior Expansion

- Description: CLI 保持 `url-fetch URL [FOCUS]`；MCP 保持 `url_fetch(url, focus=null)`；NDJSON 请求仍为 `{"type":"url_fetch","url":"...","focus":null}`。成功响应仍为原正文、Focus Summary 或既有 unavailable 文本；失败仍走原错误边界。MCP 工具描述及公共文档改为无需先 Search。
- Rational: 既有调用不必新增参数、修改配置或迁移协议。
- Trade-offs: 依赖 `url_not_admitted` 作为拒绝或控制流条件的客户端会观察到新行为；不能声称完全行为兼容。
- Rejected Alternatives:
  - 立即删除 `ErrorCode.URL_NOT_ADMITTED` 或 MCP 对应错误映射：没有必要；保留旧错误码及映射作为兼容处理，新 daemon 的正常 Fetch 不再主动产生该错误。
  - 新版本协议或新请求类型：相同的请求结构足以表达统一 Fetch。

#### State Management

##### Optional Store Metadata, Strict Search Boundary

- Description: URLRecord 仍为 immutable 五字段 snapshot。内部 `abstract` 类型仍为 str；空串表示尚无 Search admission metadata，不是摘要内容，也不是正文处理状态。Store 新增同步 `get_or_create(url: NormalizedURL) -> URLRecord`，只由 Fetch 在已有 per-URL serialization 内调用：存在返回已有记录，不存在提交默认 URLRecord。保留 `admit(url, abstract)` 非空校验；已有空 abstract 时仅 replace 当前记录的 abstract，其他字段保持原样；非空时保持首个值。放宽 Store `_validate` 的全局非空约束，仍保持六状态的正文约束。Store 空摘要使用空串，不把空白 Search 输入视为有效摘要。
- Rational: abstract 是 Search 元数据，Fetch 的 Judge/Clean/Safety/Focus 并不读取它；在 Store 边界处理补全，可不修改 Search Orchestrator、Paper Orchestrator 和 ResultWriter。
- Trade-offs: Store 记录存在不再证明此前曾 Search；不能用 `get(url) is not None` 断言 Search 已发现该 URL。Search result 的非空约束仍由既有 Search 校验、`admit` 和 Web result writer 保证。
- Rejected Alternatives:
  - URLRecord 增加来源标志或另一种状态：统一入口不需要区分来源；增加额外状态会传播至缓存和测试。
  - 用 URL、占位文本或正文截取填充 abstract：可能污染后续 Search 输出，并阻止首个真实非空摘要写入。
  - 独立摘要生成阶段：新增 LLM 费用和失败语义；不属于 Fetch 的职责。

##### Preserve the Six-State Body Lifecycle

- Description: `need_fetch`、`need_judge`、`need_clean`、`need_safety`、`ready`、`unavailable` 保持原含义和转换。直接初始化记录的 raw_content/content 为空、status=need_fetch。Fetch 继续复用缓存候选、Scheduler 和 LLM Stages。后续 Search 只在原规则允许时（NEED_FETCH 且自然候选非空）填入候选并进入 NEED_JUDGE；不会覆盖既有候选、READY、UNAVAILABLE 或其他中间正文状态。
- Rational: 一个目标只有一份可恢复正文状态和缓存；不会引入 direct 专用 Pipeline。
- Trade-offs: 直接 Fetch 可产生既有失败终态；后续 Search 发现 URL 也不会自动解除 UNAVAILABLE。无 TTL/刷新/重置是既有机制；扩大的是入口范围。
- Rejected Alternatives:
  - 只有成功后才创建记录：不能保留中间状态和不可用终态，也会改变现有故障恢复边界。
  - 直接 Fetch 缓存与 Search 缓存分离：同 URL 可能重复消耗额度或产生冲突的安全状态。

#### Storage / Persistence

##### Shared Daemon Memory

- Description: 继续按 NormalizedURL 保存单份 URLRecord；不新增持久化、来源索引、另一套缓存或锁池。重启 daemon 清空状态；此后 Fetch 可按同一入口重新初始化并抓取，而无需先 Search。
- Rational: 使用现有状态所有者和生命周期。
- Trade-offs: 任意不同的合法直接目标可增加内存记录数量，失败记录也按现有生命周期保留。
- Rejected Alternatives:
  - 引入本次专属淘汰、持久化或失败重置策略：超出需求，且会改变现有共享状态语义。

#### Provider Integration

##### Reuse Provider and LLM Pipelines

- Description: Fetch Scheduler、Provider Adapters、Credential Pool、LLM invocation/protocol adapters、rate/capacity gates、配置和 runtime wiring 全部保持不变；不区分目标来源。继续使用现有 sequential provider selection/fallback、候选 Cheap Check/Judge、必要时 Clean、最终 Safety、按请求 Focus Summary。
- Rational: 现有 Pipeline 已经针对实际抓取执行及正文验证分类，不依赖 abstract 或 Search 来源。
- Trade-offs: 不存在的 URL 可能得到执行失败、语义失败或 Provider 返回的其他候选；Judge/Safety 是内容判断而非真实性或网络安全保证。不得将 HTTP 状态或不可用结论绝对化。
- Rejected Alternatives:
  - 新建 direct Provider 或本地 HTTP 抓取器：扩大网络和配置边界，并重复已有调度。
  - 绕过 Judge/Safety 或强制每次 Clean：改变现有安全和处理语义。

#### Concurrency / Scheduling

##### Keep Singleflight and Serialization

- Description: 原 request Singleflight key 仍为 (normalized_url, normalized_focus)。同一 URL 同一 focus 合并请求；不同 focus 通过同一 Store per-URL lock 串行执行正文准备，按请求独立 Focus。get-or-create 必须位于该锁内部并重新读取记录。自然候选 admission 继续使用原 serialization 规则。Metadata-only `admit` 仍为同步、无 await 的更新；补摘要使用当前 snapshot 的 replace。所有 Fetch stage Store mutation 继续基于当前记录，不能用早先 snapshot 整体覆盖新摘要。
- Rational: 现有原子 metadata 更新和 per-URL body serialization 已经覆盖 Search/Fetch 交互；无需扩大锁粒度、改变 Singleflight key 或新增并发结构。
- Trade-offs: 不同 focus 的同 URL 请求仍有既有串行成本；缓存终态不会因 Search 并发而改变。
- Rejected Alternatives:
  - 在锁外初始化 URL 或持有全局锁：前者可能引入竞争或错误覆盖，后者降低不同 URL 的并发能力。
  - 对 Search 元数据新增跨网络等待：不必要，且会改变原 metadata-only admission 行为。

#### Security

##### Explicitly Preserve the Existing Network Boundary

- Description: 继续调用 normalize_url，拒绝现有规则判定的非法 URL；合法格式不等于可信网络目标。保持可信调用方模型、既有 MCP HTTP Host/Origin 防护、Provider 自身策略及正文 Safety。新增直接入口不实施 IP/DNS/redirect policy 或全链路 SSRF 防护；在 README 和 public-interface 中声明目标访问范围扩展、调用成本、网络侧限制由部署和 Provider 负责，正文 Safety 不替代 SSRF。
- Rational: 用户已确认本次限定准入改造，不将网络安全策略重构并入同一 issue；现有 Search admission 也不是 SSRF 保证。
- Trade-offs: 取消 gate 后任意通过既有格式检查的目标可能交给 Provider，含私网/localhost 等地址（实际能否访问取决于 Provider 与部署）；扩大攻击面和额度滥用面。不要把该能力暴露给不可信调用方；不声称所有恶意正文或错误目标都能被识别。
- Rejected Alternatives:
  - 新增不完整的域名或 IP 黑名单：不能覆盖 DNS、重定向、远端 Provider 的真实解析与网络边界，且超出已确认范围。
  - 以 Search 摘要证明目标安全：摘要不是网络安全校验。

#### Observability

##### Preserve Existing Diagnostics

- Description: 初始化与补全继续通过 URL Store 的现有 commit 日志边界；已有 Fetch singleflight、锁、Provider/LLM、状态和失败诊断保持原规则。删除 Fetch 新路径上不再可达的 url_not_admitted 日志分支，不新增日志 schema 或输出正文/凭证。
- Rational: 不需要为来源新增日志维度；内部状态更新仍可观察。
- Trade-offs: 新的直接请求会出现首次 URL 状态创建、后续 Search metadata 补全可能出现同状态提交事件；不保证诊断事件序列完全相同。
- Rejected Alternatives:
  - 增加来源追踪字段和专属事件：当前无实际业务需要，扩大状态和测试范围。

#### Future Migration

##### Compatibility and Documentation

- Description: 保持历史 spec 不重写；本 spec 记录需求演进。更新 README、docs/public-interface.md、docs/site/index.html、CHANGELOG 及 MCP 工具描述。明确 Paper PDF URL 仍不被 Paper Search 自动加入 Store，但如果被直接指定，可按普通 URL 尝试 Fetch；是否能获得正文由现有 Provider/Pipeline 决定。重启语义也按统一 Fetch 更新。
- Rational: 兼容原接口和常规 Search → Fetch，同时诚实记录旧拒绝契约被改变。
- Trade-offs: 既有测试和依赖旧错误的自动化需要调整；旧错误码保留不意味着新 Fetch 仍产生该错误。
- Rejected Alternatives:
  - 仅修改实现不更新公共契约：文档与 MCP tool discovery 会误导 Agent。

---

### 4. Component Catalog

| Component | Purpose | Key Responsibilities | Public Interfaces | Dependencies | Owns State? | Data-Flow Role |
|---|---|---|---|---|---|---|
| CLI / MCP adapter / Socket Protocol | 接收并转发请求 | 既有参数校验、协议编解码、响应呈现 | CLI url-fetch; MCP url_fetch; URLFetchRequest | Normalizer, daemon socket | 否 | Source / transport |
| Daemon / Runtime | 业务分派与组件生命周期 | 向现有 FetchOrchestrator 转发请求；共享一个 URL Store | Existing runtime and dispatch | Store, orchestrators, providers | Daemon lifecycle | Coordinator |
| FetchOrchestrator | 统一执行 Fetch | Normalize、Singleflight、per-URL lock、get-or-create、正文准备、安全和 Focus | url_fetch(url, focus=None) | Store, FetchScheduler, LLMStages | Request Singleflight | Coordinator |
| URLStore | 共享 URL 数据唯一所有者 | get-or-create、Search 摘要补全、候选及状态原子更新、状态约束、per-URL serialization | get_or_create(url); admit(url, abstract); admit_candidate(...); existing stage methods | URLRecord, URLStatus, PerKeyLockPool | 是；五字段 snapshots 与锁 | Store |
| SearchOrchestrator / Paper Search | 发现目标、保存元数据 | 保持有效摘要筛选、自然候选写入、Paper landing admission | Existing search entry points and store APIs | Search providers, Store, writer | 否 | Source / coordinator |
| ResultWriter | Search 输出 | 保持 Web JSONL 非空摘要和原 schema；Paper 输出规则不变 | write_results / existing paper writers | SearchRecord / PaperRecord | 结果文件 | Sink / validator |
| FetchScheduler | 实际抓取候选 | 现有 Provider/Credential fallback、Cheap Check/Judge、失败分类 | fetch_until_accepted(url) | Fetch providers, LLMStages, quotas | Existing scheduling state | Coordinator / validator |
| Provider Adapters / Credential Pool | 调用配置的 Provider | 现有请求、认证、限速、重试和 credential fallback | fetch, existing reservation APIs | Config, HTTP, quota gates | Existing provider state | Transformer |
| LLMStages | 正文处理与判断 | Judge、Clean、Safety、Focus；既有 LLM pool fallback | Existing stage APIs | LLM protocol adapters, pools | Existing selection state | Validator / transformer |

Provider 不依赖 URLStore，也不区分创建来源；Store 不调用 Provider 或 LLM；Search 不新增对 FetchOrchestrator 的依赖。

---

### 5. Data Flow

#### 5.1 Entry Point 1: CLI / MCP / Socket URL Fetch

~~~text
CLI url-fetch URL [FOCUS] / MCP url_fetch(url, focus=null):
    preserve existing input handling and request format
    invalid input -> existing input/protocol error
    send URLFetchRequest over daemon socket
    daemon unavailable / malformed response -> existing client error

Daemon dispatch:
    FetchOrchestrator.url_fetch(url, focus):
        normalized_url = normalize_url(url)  # INVALID_URL on failure; no Store mutation
        normalize focus using existing rules
        Singleflight.do((normalized_url, normalized_focus)):
            async with URLStore.serialization(normalized_url):
                snapshot = URLStore.get_or_create(normalized_url)
                # existing snapshot, or empty abstract/body and NEED_FETCH
                while snapshot.status not in {READY, UNAVAILABLE}:
                    if NEED_JUDGE:
                        cheap check + existing Judge
                        if rejected: clear candidate pair -> NEED_FETCH
                        elif execution fails: propagate existing LLM error; retain state
                        else: accept candidate -> NEED_CLEAN or NEED_SAFETY
                    elif NEED_FETCH:
                        if no fetch providers: existing NO_URL_FETCH_PROVIDERS; retain state
                        outcome = FetchScheduler.fetch_until_accepted(url)
                        if execution_failure: existing ALL_PROVIDERS_FAILED; retain NEED_FETCH
                        elif semantic_failure: mark UNAVAILABLE
                        else: accept candidate -> NEED_CLEAN or NEED_SAFETY
                    elif NEED_CLEAN:
                        clean via existing LLM stage
                        if failure or invalid output: existing LLM error; retain NEED_CLEAN
                        else: set cleaned content -> NEED_SAFETY
                    elif NEED_SAFETY:
                        safety via existing LLM stage
                        if failure: existing LLM error; retain NEED_SAFETY
                        elif rejected: mark UNAVAILABLE
                        else: mark READY
                if UNAVAILABLE: return existing UNAVAILABLE_MESSAGE
                if no focus: return READY content
                else:
                    Focus Summary using READY content
                    if failure: existing LLM error; retain READY
                    return summary (not cached)
        cancellation and exception propagation: existing behavior

CLI/MCP returns existing literal successful text or existing error representation.
~~~

CLI、MCP STDIO、MCP Streamable HTTP 和直接 socket client 共享 daemon 逻辑；不创建各自的缓存或分支 Pipeline。URL_NOT_ADMITTED 不再是正常 daemon Fetch 路径的结果。

#### 5.2 Entry Point 2: Keyword Search

~~~text
CLI/MCP keyword search -> existing daemon SearchOrchestrator
    existing provider selection/fan-out, normalization, filtering and staging
    if all provider pipelines fail: existing error; no result file
    for each kept result with non-empty abstract:
        if a natural body pair exists:
            URLStore.admit_candidate(url, abstract, raw_content, content):
                preserve existing terminal fast path / per-URL serialization
                current = URLStore.admit(url, abstract)
                if current NEED_FETCH and candidate non-empty: commit pair -> NEED_JUDGE
                else: retain body/status
        else:
            URLStore.admit(url, abstract)
        # Store admits new URL, fills first nonempty abstract, or retains existing abstract
    existing deduplication + _record_from_store + ResultWriter
    web output still requires nonempty abstract
    empty success / write failure / cancellation follow existing contract
~~~

#### 5.3 Entry Point 3: LLM Search / Agent Search

~~~text
CLI/MCP llm-search or agent-search -> existing daemon SearchOrchestrator
    existing scope selection, invocations, parsing and aggregation
    if web branch succeeds:
        only valid normalized URL and nonempty abstract results are kept
        URLStore.admit(url, abstract)  # fills missing metadata only, no new body work
        build web results from Store and preserve first-nonempty abstract
    if paper branch succeeds:
        use existing paper aggregation/enrichment and landing admission (see 5.4)
    return existing web/paper/mixed result file and schema
    branch failures, empty results, all-failed and write failures remain unchanged
~~~

#### 5.4 Entry Point 4: Paper Search

~~~text
CLI/MCP paper-search -> existing PaperSearchOrchestrator
    existing provider selection/fan-out and paper aggregation
    if all pipelines fail: existing error
    enrich valid aggregated papers using existing OA resolution and failure policy
    for each finalized paper:
        abstract = paper.abstract.strip() or paper.title.strip()
        URLStore.admit(paper.url, abstract)  # same metadata-only semantics as above
        paper.pdf_url remains output metadata, not automatic Store admission
    write existing paper result schema; paper output abstract rules remain unchanged
    empty success / write failure / cancellation follow existing contract
~~~

直接 Fetch paper landing 或 PDF URL 不需要以上流程先执行；不改变 Paper Search 的结果结构、聚合及自动 admission 范围。

---

### 6. Interfaces & Contracts

#### Request / Response Contract (public / migration-stable)

- CLI: `agent-search-gateway url-fetch URL [FOCUS]`，`asg` alias 保持相同。
- MCP: `url_fetch(url, focus=null)`，相同 argument schema、STDIO / Streamable HTTP transport 和 text/error contract。
- Socket (internal migration-stable): existing request fields exactly as before.

~~~json
{"type":"url_fetch","url":"https://example.com/page","focus":null}
~~~

- 不改变响应 JSON 结构、CLI stdout、MCP text contract 或配置。原已准入 URL 正常行为保持；合法未知 URL 进入 Fetch，不再因未 Search 抛出 URL_NOT_ADMITTED。保留旧错误码及客户端映射，不在新流程中产生该 admission error。

#### Domain Object Contract (internal)

首次直接 Fetch 初始化：

~~~json
{
  "url": "https://example.com/page",
  "raw_content": "",
  "content": "",
  "abstract": "",
  "status": "need_fetch"
}
~~~

URLRecord 仍为五字段 immutable snapshot。空 abstract 是合法 Store 状态（与 status 正交）。不新增 null 类型、source 字段或状态值。原 body/status 一致性验证保持。Search Web JSONL 仍只含 url、非空 abstract（mixed results 的既有 type discriminator 保持）；Paper Record/JSONL 的摘要和标题规则保持。

#### Store Contracts (internal)

- `get_or_create(url: NormalizedURL) -> URLRecord`: Fetch 持有现有 per-URL lock 后调用；返回已有 snapshot 或提交空 abstract/body、NEED_FETCH 的默认 snapshot；不覆盖任何已有字段。
- `admit(url: NormalizedURL, abstract: str) -> URLRecord`: 同步、保留 trim 与 non-empty input validation（包括已有记录），不存在创建 metadata record，已有空摘要仅补全摘要，已有非空摘要保持首个值；正文和状态原样保留。
- `admit_candidate`、`get`、所有现有 stage methods：保留签名、锁和状态转换规则。
- `_validate`: 允许 canonical empty abstract；不放宽 body/status invariants。所有状态更新经 Store 对当前 snapshot 原子提交。

#### Expected File Boundaries

| Category | Files | Expected changes |
|---|---|---|
| Core production | src/agent_search_gateway/url_store.py; src/agent_search_gateway/orchestrators/fetch.py | Store init/metadata completion and Fetch entry |
| Interface description | src/agent_search_gateway/mcp/server.py | Describe direct URL Fetch; keep tool schema |
| Compatibility | src/agent_search_gateway/errors.py; src/agent_search_gateway/mcp/adapter.py | Retain legacy code and mapping; no change required if already suitable |
| Regression coverage | Store unit tests; Fetch/Search orchestrator tests; CLI/MCP/acceptance tests asserting old admission gate | Replace obsolete denial assertions without losing Search filtering checks; add direct state/cache/concurrency coverage |
| Public documentation | README.md; docs/public-interface.md; docs/site/index.html; CHANGELOG.md | Record changed behavior, scope and trusted deployment boundary |

No changes expected to URLRecord field shape, URLStatus enum, CLI parser, socket protocol, config, runtime wiring, Search/Paper orchestrators, ResultWriter, Fetch Scheduler, Provider Adapters, LLM Stages, Credential Pool, Singleflight or PerKeyLockPool. If a regression demonstrates a necessary additional production change, document its rationale rather than expanding scope preemptively.
