# 0.x Release History Migration Implementation Plan

**Goal:** 保留 main 历史、PyPI 项目和六个原版，将 31 个历史发行逐一迁到 0.x，逐行验收后仅清理核准的旧对象，最终验证默认安装 0.28.0。

**Architecture:** [docs/designs/architectures/20261227-release-history-migration.md](../architectures/20261227-release-history-migration.md)

**Error handling:** [docs/designs/error-handlings/20261227-release-history-migration.md](../error-handlings/20261227-release-history-migration.md)

**Testing:** [docs/designs/testings/20261227-release-history-migration.md](../testings/20261227-release-history-migration.md)

---

### Task 0: 先交接进度、权限和所有者到场时间

**Files:**

- Read: `docs/designs/architectures/20261227-release-history-migration.md:5-32`
- Read: `docs/designs/error-handlings/20261227-release-history-migration.md:5-18`
- Read: `docs/designs/testings/20261227-release-history-migration.md:5-16`
- Read: `RELEASING.md:1-77`、`docs/maintainers/repository-settings.md:65-103`、`.github/workflows/release.yml:1-18`

| 时机 | 责任人 | 核对及留证 | 不满足时可以继续的工作 |
|---|---|---|---|
| 每次接手 | 执行者 | 读三份规格、本计划、发布指南与上次按对象记录。先查临时权限、独立恢复执行者和最近回读时间。记录当前阶段、最后成功项、未知项和下一步 | 计划阶段只编写计划。执行阶段若有例外遗留，先恢复、回读、告警，暂停其他写入 |
| 首次预检 | 执行者 | 只读核对仓库全名、实际 GitHub 身份和管理员能力，保存 main 保护、标签有效规则、发布工作流、pypi 环境、并发运行、工作树、两端版本目录的时间戳与标识 | 身份、权限或目标不符，限本地核对与准备。与其他发布者冲突时先协调 |
| 首次预检 | 执行者和 PyPI Owner | Owner 身份已由本人确认。记录本会话是否有本人可交互的浏览器，约定清理前再验身份。没有可交互浏览器时，约定由本人在自己的管理页逐项操作，执行者提供九项清单和复核结果 | 可以准备、发布及精确安装，当前不要求保持登录。不能把角色确认记成已登录 |
| 构建与发布前 | 维护者和 GitHub Actions | 逐项确认 PyPI 现有项目、发布者绑定 Dingxingdi / agent-search-gateway / release.yml / pypi、环境保护与审批、OIDC、运行 ID。上传权和 GitHub 管理权均不能替代 PyPI 网页删除权 | 缺审批或授权时保全已验证字节，修复绑定后回查原运行。禁止换个人上传凭据 |
| 31 行全部验收后、任何清理前 | 执行者和 Owner | 复读清单、验收凭据和恢复演练。此时通知本人在 [PyPI 发行管理页](https://pypi.org/manage/project/agent-search-gateway/releases/) 登录并完成网站要求的二次验证。只记验证时间、项目、角色和操作途径 | 登录失败或本人无法接手，保留全部旧对象。会话过期保留剩余项，在保护窗口外重新验证 |
| 清理期间 | GitHub 管理员和 Owner | 旧 Release、旧标签、恢复回读、旧 PyPI 发行分段记录。临时例外只为管理员删除核准标签。保存前后有效规则与独立恢复记录 | 一旦异常或取消立即恢复并读回。无法确认时通知管理员、停止其他写入。窗口内不等待、不重试、不做 PyPI 操作 |

- [ ] **交接时先告知所有者。** “上传由 GitHub Actions 完成。31 个目标版本逐项验收之后，我会通知你在 PyPI 完成身份验证。若本会话没有可用的管理页，我会给你 9 个旧版本的精确清单并逐项回查。现在不用登录或删除。”
- [ ] **核实当前会话。** 在 LocalHost 指定工作树操作。使用已授权的单次命令身份，保留共享默认账号。不要索要、记录或传递密码、验证码、恢复码、Cookie、令牌、签名链接或整个环境。本人在其他浏览器登录也需确认实际操作途径。
- [ ] **只读预检。** 以下命令仅供迁移执行者使用。复查规则详情和继承来源，记录当前发布者绑定的核验人及时间。不要将历史清单的勾选状态当作在线事实。

```bash
git branch --show-current
git worktree list --porcelain
git rev-parse HEAD
git tag --list --sort=version:refname
gh api user --jq .login
gh repo view Dingxingdi/agent-search-gateway --json nameWithOwner,defaultBranchRef,viewerPermission
gh workflow view release.yml --repo Dingxingdi/agent-search-gateway --ref main --yaml
gh run list --repo Dingxingdi/agent-search-gateway --workflow release.yml --json databaseId,event,headSha,status,conclusion
```

在管理页查有效规则、`main` 的保护、`pypi` 环境授权和审批，记录全量标签及公开或草稿发行的精确 ID。后续命令用 `repo=Dingxingdi/agent-search-gateway`。对照 [PyPI 公开发行目录](https://pypi.org/pypi/agent-search-gateway/json) 中的 `releases` 键及精确版本记录。预期能识别实际权限、运行中的任务、同名草稿和目录差异。另从仓库规则页面或按规则 ID 取详情，含分支和标签的创建、更新、删除限制与例外主体。用 LocalHost 的变更检查核对未提交内容。网络、分页、权限异常记未知。先查遗留例外，恢复流程见下文“旧标签窗口”。本计划不会发起上述远端操作。

## 执行顺序与文件分工

以下路径相对工作树根，行号锚定 `301851fb711075135227ae8649a5afb38a743431`，后续按符号复核。A、E、T 分别指页首三份规格。所有复选框均为待执行事项。先设置 `export WEB_SEARCH_RUN_INTEGRATION=0 ASG_RUN_INSTALLATION_SMOKE=0` 并运行 `uv sync --locked --all-groups --extra mcp`、`uv run --locked --extra mcp pytest -q`，记录原有失败及跳过。后续命令沿用此环境，联网验收只对单次命令打开相应开关。

每个任务从一条命名测试开始。多行参数或附加故障按列出的顺序逐例重复五步，每次只让一个行为变红。先确认业务断言失败，导入、收集、拼写、缺环境都不算红灯。新增模块先用可观察的现有入口或明确的输出断言。已有行为直接保留为回归，若已通过就不修改生产代码来制造失败。只在绿灯后整理并按任务精确暂存，保留无关改动。

先完成离线工具和演练，再按文末执行清单用于真实对象。受控发布入口选择受保护 `main` 的 `release.yml` 手动调度。准备与投递分两次调度，只有投递有发布权限，以便把同一批字节保全到 LocalHost 后再写入。一般版本的正常发布保留。`0.29.0` 留给[实例配置重构](20261227-unified-instance-config.md)，历史源码和迁移期间的主线均保留旧配置语义。

| 输入或路径 | 所有者与输出 |
|---|---|
| A §1.1 的 31 行 | 审查后冻结为 `scripts/release_migration/targets.json` 的来源列。附核准的标签对象、目标提交、来源模式和历史检查档案。控制清单通过正常 PR 审查，实际运行状态独立保存 |
| `scripts/release_migration/manifest.py`、`scripts/release_migration/ledger.py`、`scripts/release_migration/snapshot.py`（同一新包） | 校验精确映射，按行记账，导出固定引用、发行说明、来源证明和原附件。读服务与文件校验分开 |
| `scripts/release_migration/history.py`、`scripts/verify_release_version.py` | 按源提交识别年代，检查唯一父提交与允许的改动，输出可复核差异和历史测试记录 |
| `scripts/verify_pypi_distributions.py`、`.github/workflows/release.yml` | 沿用标准库校验器及其逐字内嵌副本。读端生成逐平台缺件，低权限任务保全字节，独立证明及发布任务只接受封存清单 |
| `scripts/release_migration/acceptance.py`、`scripts/release_migration/cleanup.py`、`scripts/release_migration/protection.py`（同一新包） | 分别验证精确版本、判断旧对象是否可处理、验证保护范围与恢复。生产操作在受权管理员或 Owner 会话内执行，离线测试仅使用隔离仓库及模拟服务 |
| `scripts/release_migration/__main__.py` | 只提供下文的核对、快照、验证、报告命令。无批量删除入口。历史工作树、测试环境和备份都不进入发行包 |
| 主线元数据、安装测试和面向用户的文档 | 在新标签可读后，用独立发布准备 PR 同步到 `0.28.0`。与历史行的迁移提交分开，保留 main 全部原始父链 |

### 对象与证据约定

执行者在 LocalHost 项目专属、仓库跟踪范围外的持久目录设置 `M` 为绝对路径。建议用同一项目下已排除跟踪的独立目录，先核实权限、可用空间、备份及会话结束后可访问性，禁用共享临时缓存。单一写入者，快照按运行 ID 新建，禁止覆盖。以下文件均相对 `$M`。

| 实体 | 必填字段和依据 |
|---|---|
| `Row` | `source_tag, source_oid, source_commit, target_tag, target_oid, target_commit, mode, old_pypi`。OID 为完整标签对象，commit 为剥离后完整提交。未生成目标时两个目标 ID 可空，此时不可发布。`mode` 为 `retain` 或 `rebuild` |
| `source/refs.bundle`、`source/<source_tag>/release.json`、`source/<source_tag>/dist/`、`source/<source_tag>/pypi/` | 源 Git 对象、Release ID、标题、说明、日期、可见性、附件 ID 和来源证明记录。每个 `File` 保存 `filename, size, sha256, name, version, kind` 与原始字节位置 |
| `target/<target_tag>/manifest.json` 和同级 `dist/` | 已核准源/目标身份、目标两包、控制提交、构建和证明运行 ID、artifact ID 与内容摘要。原件记录旧证明，重建保留真实构建来源。GitHub 与 PyPI 下载分别存放，不能复用另一端下载作为证据 |
| `events.jsonl`、`rules/<run>/`、`report.json` | 按 `phase + service + exact_id` 追加预写意图、时间、前置指纹、最后成功步骤、回读、脱敏原因、下一步。区分未开始、结果待回查、已验证完成。保存原规则、计划增量、独立恢复状态、实际回读及确认时间 |
| `Evidence` | 按目标标签索引。记录剥离提交、Release ID、PyPI 精确版本、两端实测文件、运行与证明、历史测试、每种安装模式的环境和结果。`source`、`drill`、`target`、`final` 分域，缺失或未知不能升级为通过 |

### 版本分组与本地对照

规划基点的 31 个本地附注标签解引用均与 A §1.1 相符。下表仅供逐项定位。完整源提交必须取 A 表，下面的缩写不能用来执行删除。运行时独立重取远端、备份和当前对象，审查新提交后再填写重建行的目标 ID。

| 原标签 | 目标标签 | 本地标签对象前缀 | 本地源提交前缀 | 路径 | 旧 PyPI 清理项 |
|---|---|---|---|---|---|
| `v0.1.0` | `v0.1.0` | `9454718cb5` | `8d03e38940` | 保留原件 | — |
| `v0.2.0` | `v0.2.0` | `d3a54721dc` | `d3961b554e` | 保留原件 | — |
| `v0.2.1` | `v0.2.1` | `a8372fbf12` | `d0ff1bc640` | 保留原件 | — |
| `v0.2.2` | `v0.2.2` | `0a3d797de8` | `eeeff829ac` | 保留原件 | — |
| `v0.3.0` | `v0.3.0` | `9f73f908c7` | `08bdd2f8f2` | 保留原件 | — |
| `v0.4.0` | `v0.4.0` | `7d446822a4` | `edcc6273b8` | 保留原件 | — |
| `v1.0.0` | `v0.5.0` | `1006a5ab48` | `e712f10bdb` | 按原提交重建 | — |
| `v1.1.0` | `v0.6.0` | `a667db5d93` | `582bfcbdf6` | 按原提交重建 | — |
| `v1.2.0` | `v0.7.0` | `81481ee481` | `bffb793059` | 按原提交重建 | — |
| `v2.0.0` | `v0.8.0` | `170a7b9476` | `8da7aeb518` | 按原提交重建 | — |
| `v3.0.0` | `v0.9.0` | `aee8927eed` | `dabfbbc360` | 按原提交重建 | — |
| `v3.1.0` | `v0.10.0` | `95b5b97336` | `5f70c12e18` | 按原提交重建 | — |
| `v3.2.0` | `v0.11.0` | `cce139517d` | `26c7fa7682` | 按原提交重建 | — |
| `v3.3.0` | `v0.12.0` | `2df379b799` | `5c3e29028c` | 按原提交重建 | — |
| `v4.0.0` | `v0.13.0` | `5d264ec957` | `909a797178` | 按原提交重建 | — |
| `v4.1.0` | `v0.14.0` | `09064f4e5c` | `61a52abd7b` | 按原提交重建 | — |
| `v5.0.0` | `v0.15.0` | `c7ee1831f9` | `72b0cec194` | 按原提交重建 | — |
| `v5.1.0` | `v0.16.0` | `602630c4d1` | `634c16c13a` | 按原提交重建 | — |
| `v6.0.0` | `v0.17.0` | `34a19f7f48` | `897dece42f` | 按原提交重建 | — |
| `v6.0.1` | `v0.17.1` | `cffa759b15` | `b14ff0a3d3` | 按原提交重建 | — |
| `v7.0.0` | `v0.18.0` | `72d215c5e8` | `000e144c5d` | 按原提交重建 | — |
| `v7.1.0` | `v0.19.0` | `f2339e9236` | `0474d89078` | 按原提交重建 | — |
| `v7.2.0` | `v0.20.0` | `38667d4105` | `621b1c30fc` | 按原提交重建 | `7.2.0` |
| `v8.0.0` | `v0.21.0` | `fb0a20eacf` | `6fae8bd258` | 按原提交重建 | `8.0.0` |
| `v9.0.0` | `v0.22.0` | `e9ec8554c6` | `877ccce425` | 按原提交重建 | `9.0.0` |
| `v10.0.0` | `v0.23.0` | `f89bcd37e4` | `a630a16e9b` | 按原提交重建 | `10.0.0` |
| `v10.1.0` | `v0.24.0` | `8190b16e56` | `485c866469` | 按原提交重建 | `10.1.0` |
| `v11.0.0` | `v0.25.0` | `29493809db` | `0382b698d5` | 按原提交重建 | `11.0.0` |
| `v11.1.0` | `v0.26.0` | `2acf0bde3e` | `d71f1c2e8f` | 按原提交重建 | `11.1.0` |
| `v11.2.0` | `v0.27.0` | `329856fbc7` | `c2816c43c5` | 按原提交重建 | `11.2.0` |
| `v12.0.0` | `v0.28.0` | `bc2594a04c` | `19d01878b8` | 按原提交重建 | `12.0.0` |

本地历史 `.github/workflows/release.yml` 有四组 blob。`v0.1.0` 为 `338e9670`，`v0.2.0` 至 `v3.0.0` 为 `a9e84876`，`v3.1.0` 至 `v7.1.0` 为 `69bd997e`，`v7.2.0` 至 `v12.0.0` 为 `c6a144e3`。每组先读真实触发条件、权限和测试，逐行再复核。不能套用当前工作流。

### Task 1: 锁定映射和精确匹配边界

**Files:**

- Create: `scripts/release_migration/__init__.py`
- Create: `scripts/release_migration/manifest.py`
- Create: `scripts/release_migration/targets.json`
- Read: `scripts/verify_release_version.py:22-57`
- Read: `scripts/verify_pypi_distributions.py:29-38`
- Test: `tests/scripts/test_verify_release_version.py`
- Docs: `docs/designs/architectures/20261227-release-history-migration.md:30-68`
- Create: `tests/scripts/test_migration_manifest.py`
- Test: `tests/scripts/test_migration_manifest.py`

- [ ] **Step 1: Write the failing test**

在 `test_mapping_preserves_patch_and_excludes_future_release` 中，独立读取 A 表，用临时副本把 `v6.0.1` 映成 `v0.18.0`，断言指出具体冲突行。正例比较 31 个三元组与两套版本解析结果。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/scripts/test_migration_manifest.py::test_mapping_preserves_patch_and_excludes_future_release
```

预期失败于没有完整映射或错误接受补丁行错位。

- [ ] **Step 3: Describe the minimal implementation**

```text
提取 A 表中原标签、目标标签、40 位源提交及旧 PyPI 标记，逐字段对照冻结文件
要求源与目标各 31 个唯一值，比较整数三元组严格递增，逐项调用 expected_package_version 与 package_version
相同标签恰为前六行且保留同一对象；差集恰为 25 行；旧 PyPI 精确集合等于 E §4 九项
拒绝重复、漏行、值漂移、前缀冒名、额外行、v0.29.0 及未核准版本
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/scripts/test_migration_manifest.py::test_mapping_preserves_patch_and_excludes_future_release && uv run --locked --extra mcp pytest -q tests/scripts/test_verify_release_version.py tests/scripts/test_verify_pypi_distributions.py && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。再分别测试 `0.4.0`、`1.0.0 → 0.5.0`、`6.0.1 → 0.17.1`、`7.2.0 → 0.20.0`、`12.0.0 → 0.28.0`。

- [ ] **Step 5: Refactor (keep tests green)**

复用现有两套解析函数，删除任何依赖网络排序或字符串排序的推导。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 2: 让每次接手先恢复保护、再判定待回查项

**Files:**

- Create: `scripts/release_migration/ledger.py`
- Create: `scripts/release_migration/__main__.py`
- Read: `scripts/release_migration/manifest.py`
- Docs: `docs/designs/error-handlings/20261227-release-history-migration.md:20-35`
- Create: `tests/scripts/test_migration_ledger.py`
- Test: `tests/scripts/test_migration_ledger.py`

- [ ] **Step 1: Write the failing test**

在 `test_resume_prioritizes_unrestored_rule_over_pending_upload` 中，在临时目录记录上传意图和未回读的临时规则，模拟崩溃后重启。断言第一项是核实或恢复保护，远端报告已上传时不再上传。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/scripts/test_migration_ledger.py::test_resume_prioritizes_unrestored_rule_over_pending_upload
```

预期失败于重启直接重发或把恢复请求当成恢复成功。

- [ ] **Step 3: Describe the minimal implementation**

```text
写操作前持久化意图并刷盘，结果未知仍保持待回查；未能落盘就不发出操作
resume 先核对有效保护；不一致只允许本轮恢复，确认后再按对象读取 Git、Release、PyPI 与运行状态
只有同身份且远端事实与预期一致才追加完成事件；无意图的缺失、异名、重建或变化进入冲突
相同行排他，其他行可独立准备；对外只输出阶段、对象、分类、时间与安全的下一步
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/scripts/test_migration_ledger.py::test_resume_prioritizes_unrestored_rule_over_pending_upload && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。再测只读账号、环境审批缺失、Owner 不可用、并发写者、截断日志、恢复请求超时和签名 URL 标记。

- [ ] **Step 5: Refactor (keep tests green)**

把本地意图、在线结果和可重试决定分开，统一 `resume --root DIR` 的只读输出。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 3: 备份 31 个来源并从独立副本试恢复

**Files:**

- Create: `scripts/release_migration/snapshot.py`
- Modify: `scripts/release_migration/__main__.py`
- Read: `scripts/release_migration/ledger.py`
- Read: `scripts/verify_release_version.py:38-57`
- Test: `tests/scripts/test_verify_release_version.py`
- Create: `tests/scripts/test_migration_snapshot.py`
- Test: `tests/scripts/test_migration_snapshot.py`

- [ ] **Step 1: Write the failing test**

在 `test_restore_detects_recreated_annotated_tag_at_same_commit` 中，用临时 Git 仓库建立同名分支与附注标签，备份后在隔离远端将标签重建到相同提交。用本地服务提供两种包，验证同提交不同标签对象仍阻断。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/scripts/test_migration_snapshot.py::test_restore_detects_recreated_annotated_tag_at_same_commit
```

预期失败于仅比对提交会接受同名重建。

- [ ] **Step 3: Describe the minimal implementation**

```text
对每个完整 refs/tags/<source_tag> 取对象、^{commit}、远端直接与 peeled 值；比对 A、冻结清单及本地记录
按精确引用封存 Git bundle，保存 Release ID、元数据、证明、下载字节；九个旧 PyPI 发行另取 18 文件
按版本隔离目录，逐个核对包内身份、文件名、长度与 SHA-256，既有目标另存，核对同名草稿和异常对象
在空仓库验证 bundle 并恢复对象，逐个重读引用、原提交树、说明和文件；禁止推送
已清理行必须能从旧快照、可信意图、回读和完整目标证据联结，不创建替代旧快照
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/scripts/test_migration_snapshot.py::test_restore_detects_recreated_annotated_tag_at_same_commit && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。再测移动标签、按需取回对象的部分克隆断网、备份缺件、同名分支、目标被占用、查询限流、只恢复 61 个附件，清理仍关闭。

- [ ] **Step 5: Refactor (keep tests green)**

把网络读取和本地试恢复分离。提供 `snapshot --root DIR` 与 `restore-check --root DIR`，第二次读取不覆盖旧证据。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 4: 区分原件与重建包并验证两个归档的真实身份

**Files:**

- Modify: `scripts/verify_pypi_distributions.py:39-110`
- Modify: `.github/workflows/release.yml:23-437`
- Modify: `scripts/release_migration/snapshot.py`
- Read: `scripts/release_migration/manifest.py`
- Read: `scripts/verify_release_version.py:59-96`
- Test: `tests/scripts/test_verify_pypi_distributions.py`

- [ ] **Step 1: Write the failing test**

在 `test_retained_pair_rejects_repacked_archive_with_same_metadata` 中，扩展现有 `wheel`、`sdist` 小包样例，在保持 METADATA 和 PKG-INFO 不变时重打同名包，验证保留行仍要求原始字节、长度和摘要。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/scripts/test_verify_pypi_distributions.py::test_retained_pair_rejects_repacked_archive_with_same_metadata
```

预期失败于只有包名与版本相同，原始内容指纹未被锁定。

- [ ] **Step 3: Describe the minimal implementation**

```text
复用 inspect_distributions 和原始字节摘要；每个 dist 只允许预期的一个 wheel 和一个 tar.gz
检查唯一的 .dist-info/METADATA、根目录 PKG-INFO、项目名、版本、格式及文件名，拒绝链接、损坏、额外条目和重复元数据
retain 比较原始两文件、Release ID、标签和来源；任一异常禁用重建回退
rebuild 同时核对项目、模块、目标 tag、实际 HEAD 和包内版本；只改名的包拒绝
仅在需要通用校验变化时修改独立脚本，同步工作流字面量；迁移特有的原件约束放在 snapshot
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/scripts/test_verify_pypi_distributions.py::test_retained_pair_rejects_repacked_archive_with_same_metadata && uv run --locked --extra mcp pytest -q tests/scripts/test_verify_pypi_distributions.py tests/scripts/test_verify_release_version.py && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。覆盖同名异哈希、伪造更名、错误包名、缺 sdist、换包竞态，原有逐字嵌入测试仍通过。

- [ ] **Step 5: Refactor (keep tests green)**

保持独立校验器仅用标准库，分离原件证据和目标证据。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 5: 逐年代准备迁移提交并拒绝业务或依赖漂移

**Files:**

- Create: `scripts/release_migration/history.py`
- Modify: `scripts/release_migration/__main__.py`
- Read: `scripts/verify_release_version.py:38-96`
- Docs: `RELEASING.md:5-30`
- Test: `tests/scripts/test_verify_release_version.py`
- Create: `tests/scripts/test_migration_history.py`
- Test: `tests/scripts/test_migration_history.py`

- [ ] **Step 1: Write the failing test**

在 `test_rebuild_rejects_dependency_edit_inside_allowed_lockfile` 中，用最小历史仓库创建单父迁移提交，在合法的本项目版本修改旁改变一个依赖约束。断言指出该差异并拒绝产出可发布记录。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/scripts/test_migration_history.py::test_rebuild_rejects_dependency_edit_inside_allowed_lockfile
```

预期失败于按文件名放行会漏掉依赖变化。

- [ ] **Step 3: Describe the minimal implementation**

```text
history-check 按 Row 定位原树，枚举文件和历史 CI 命令，保留原有 Python、锁文件、配置和入口能力
retain 要求目标对象和源对象相同；rebuild 要求独立新提交、唯一父为 source_commit、HEAD 与 target_commit 一致
逐片段核对两个静态版本、本项目锁条目、安装引用、当版标识、说明和必要的发布控制与断言
对依赖、实现、新配置语义、整树复制与未说明差异拒绝；按同期可执行命令对照基线和迁移结果
记录每条命令、环境、通过、失败、跳过、不适用及依据；待核实的必需项阻止该行
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/scripts/test_migration_history.py::test_rebuild_rejects_dependency_edit_inside_allowed_lockfile && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。附测错误父提交、复用原提交、非预期功能、空测试、旧版本无 MCP、原始基线已有失败。

- [ ] **Step 5: Refactor (keep tests green)**

将年代差异写入每行的检查档案，避免靠版本号猜功能。将 `history-check --root DIR --tag TAG` 保持为只读核验。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 6: 按平台单独计算缺件与未知状态

**Files:**

- Modify: `scripts/verify_pypi_distributions.py:207-242`
- Modify: `scripts/verify_pypi_distributions.py:287-409`
- Modify: `.github/workflows/release.yml:23-437`
- Test: `tests/scripts/test_verify_release_version.py`
- Test: `tests/scripts/test_verify_pypi_distributions.py`

- [ ] **Step 1: Write the failing test**

在 `test_github_stage_keeps_matching_wheel_and_only_returns_missing_sdist` 中，用现有假发行和本地应答让 GitHub 仅缺 sdist、PyPI 仅缺 wheel。核对两个暂存目录的文件集合和字节。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/scripts/test_verify_pypi_distributions.py::test_github_stage_keeps_matching_wheel_and_only_returns_missing_sdist
```

预期失败于当前 stage 只计算 PyPI 缺件，GitHub 不能得到独立的差集。

- [ ] **Step 3: Describe the minimal implementation**

```text
保留 preflight、stage、verify 原有 PyPI 契约，新增 stage-github 和 verify-github
每次校验 tag、expected-version、两包和 manifest；两端各自调用 missing_distributions；匹配者跳过
复用 stage_missing 到独占空目录，仅写目标端缺件；verify-github 要求该端精确完整
区分已证实缺失、匹配、冲突和未知；无权限、草稿、歧义 404、截断、超时、限流、重定向或异常分页不得判成缺失
保留工作流内嵌副本的逐字一致；新增命令不得跳过构建身份检查
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/scripts/test_verify_pypi_distributions.py::test_github_stage_keeps_matching_wheel_and_only_returns_missing_sdist && uv run --locked --extra mcp pytest -q tests/scripts/test_verify_pypi_distributions.py tests/docs/test_open_source_contract.py && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。两端全空、均齐、单边成功、额外文件、摘要变化和延迟均有独立断言。冲突及未知时两端写入次数为零。

- [ ] **Step 5: Refactor (keep tests green)**

共用文件名和摘要比较原语，保留现有网络错误脱敏测试。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 7: 为迁移行限定唯一发布入口

**Files:**

- Modify: `.github/workflows/release.yml:3-18`
- Modify: `.github/workflows/release.yml:438-492`
- Modify: `scripts/release_migration/manifest.py`
- Docs: `docs/maintainers/repository-settings.md:79-103`
- Docs: `RELEASING.md:32-66`
- Test: `tests/docs/test_open_source_contract.py`

- [ ] **Step 1: Write the failing test**

在 `test_migration_tags_publish_only_from_controlled_main_dispatch` 中，复用现有事件脚本测试，用临时 refs 模拟相同标签被 push、普通手动调度、迁移调度或删除。断言只有受保护 main、核准行和正确目标可进入投递。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/docs/test_open_source_contract.py::test_migration_tags_publish_only_from_controlled_main_dispatch
```

预期失败于当前 push 与 dispatch 均可激活同一行，且无明确删除防护。

- [ ] **Step 3: Describe the minimal implementation**

```text
保留 tag_name，增加 operation = normal | prepare-history | publish-history 和投递时的 prepare_run_id、manifest_sha256
工作流入口先拒绝 github.event.deleted 和删除型 push，分支、标签及完整引用对应；保留普通版本的合法触发和 checkout 校验
受保护 main 上读取经审查 targets，准确匹配来源/目标。核准历史行禁止 normal 和 push 发布，历史调度拒绝外部 ref 与未知号
保留按目标 tag 的同一 concurrency group，cancel-in-progress=false；重复排队在执行前重读进度和远端
新建 25 个标签所指的历史树须各自禁用该树的 push 发布路径，只保留必需校验。既有 6 个标签不得改写或重推
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/docs/test_open_source_contract.py::test_migration_tags_publish_only_from_controlled_main_dispatch && uv run --locked --extra mcp pytest -q tests/docs/test_open_source_contract.py && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。检查四种历史触发器、相同名称的分支、普通 rc/pre、未核准输入、重复事件、删除时零构建投递。

- [ ] **Step 5: Refactor (keep tests green)**

共用精确 tag 校验，工作流文本测试与隔离运行事件脚本互证。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 8: 把原件补发、单次构建与持久化交接分开

**Files:**

- Modify: `.github/workflows/release.yml:438-558`
- Modify: `scripts/release_migration/manifest.py`
- Modify: `scripts/release_migration/__main__.py`
- Docs: `RELEASING.md:43-66`
- Test: `tests/scripts/test_migration_history.py`
- Test: `tests/docs/test_open_source_contract.py`

- [ ] **Step 1: Write the failing test**

在 `test_history_prepare_cannot_publish_or_rebuild_retained_files` 中，用六行原件和一行重建事件样本检查作业依赖，断言原件执行零次构建，重建只在只读作业构建一次，准备成功也无法直接进两端写任务。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/docs/test_open_source_contract.py::test_history_prepare_cannot_publish_or_rebuild_retained_files
```

预期失败于当前手动入口无条件检出、执行所选标签并构建上传。

- [ ] **Step 3: Describe the minimal implementation**

```text
prepare-history 在干净只读任务用冻结来源和目标 SHA 选择 retain 下载原件或 rebuild 检出精确目标执行同期测试与一次构建
历史树与控制 checkout 分开，不持久化凭据。将两包交给全新只读 runner 运行 main 固定校验，拒收历史脚本或任意输出指令
记录目标 tag 对象、提交、控制 SHA、版本、文件名、长度和 SHA-256，打包两份发行文件与独立清单；按不可混淆的运行及 artifact ID 定位
重建由独立 provenance 作业仅证明实际构建的文件，记录源提交与工作流 SHA 的区别。保留行复核原来源，不伪造新构建证明
archive-run 从精确成功运行下载至本地，复算清单、存盘、试读，确认后才允许受权者用同一运行 ID 和清单哈希发起投递
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/docs/test_open_source_contract.py::test_history_prepare_cannot_publish_or_rebuild_retained_files && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。覆盖同名 artifact 替换、未完成运行、错误工作流、错误 SHA、无审批、丢失文件、取消和日缓存过期。

- [ ] **Step 5: Refactor (keep tests green)**

分开原件来源与新构建证明，拒绝依赖仅保留一天的 Actions 缓存。明确 `archive-run --root DIR --tag TAG --run ID` 只读远端。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 9: 让两端只消费同一批已验证的字节

**Files:**

- Modify: `.github/workflows/release.yml:540-637`
- Modify: `scripts/verify_pypi_distributions.py:349-409`
- Docs: `RELEASING.md:45-77`
- Test: `tests/scripts/test_verify_pypi_distributions.py`
- Test: `tests/docs/test_open_source_contract.py`

- [ ] **Step 1: Write the failing test**

在 `test_history_publish_rechecks_identity_and_never_clobbers` 中，在测试仓库和本地模拟端演练已上传 wheel 后响应丢失，再用同一 ID 续跑。断言保持原资产 ID，只补另一件，发布任务不能重建或执行历史代码。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/docs/test_open_source_contract.py::test_history_publish_rechecks_identity_and_never_clobbers
```

预期失败于当前 GitHub 作业明确要求 `--clobber`，一次失败的查看可能被当成发行不存在。

- [ ] **Step 3: Describe the minimal implementation**

```text
publish-history 在只读作业验证同仓库、受控 main、已审查工作流与控制 SHA、成功 prepare 运行、artifact ID、清单哈希和当前目标对象
拒绝草稿歧义和过期未核证输入；恢复原字节时重新走只读核验，禁止从调用者输入的任意 URL 取包
将完全匹配的两包交给隔离消费者，核实已满足的来源证明；保留行跳过 GitHub 写任务，检查 GitHub 原 ID 与字节未变
GitHub 仅 contents:write，用固定校验器 stage-github，再按确证缺失创建 --verify-tag 或精确补件。去掉 --clobber，最后 verify-github
PyPI 仅 id-token:write，environment=pypi。沿用 stage → 非空才由固定 SHA 的官方动作上传 → verify，不启用 skip-existing
两端分别记结果；一端超时先回查两端和在途运行，不盲目重放。普通发布仍验证原有依赖、版本、预发行标记和来源证明
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/docs/test_open_source_contract.py::test_history_publish_rechecks_identity_and_never_clobbers && uv run --locked --extra mcp pytest -q tests/scripts/test_verify_pypi_distributions.py tests/docs/test_open_source_contract.py && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。检查 permissions 默认空、动作完整 SHA、无高权 checkout/历史执行、控制校验器逐字一致、未审批零上传和正常发布路径。

- [ ] **Step 5: Refactor (keep tests green)**

调整现有精确作业/顺序断言，逐个证明新任务的最小权限和成功依赖，禁止放宽为字符串存在性检查。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 10: 建立每行双端实测和安装矩阵

**Files:**

- Create: `scripts/release_migration/acceptance.py`
- Modify: `scripts/release_migration/__main__.py`
- Read: `tests/support/installation_smoke.py:48-169`
- Read: `tests/mcp/wheel_smoke.py`
- Read: `scripts/verify_pypi_distributions.py:81-110`
- Create: `tests/scripts/test_migration_acceptance.py`
- Test: `tests/scripts/test_migration_acceptance.py`

- [ ] **Step 1: Write the failing test**

在 `test_row_requires_independent_downloads_and_all_applicable_installs` 中，让模拟索引和 Release 都声称正确，实际 PyPI sdist 内容不同。断言该行不能通过。再逐次漏掉一种安装、换用 PATH 中的旧 CLI 或返回空 MCP 工具清单。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/scripts/test_migration_acceptance.py::test_row_requires_independent_downloads_and_all_applicable_installs
```

预期失败于只看页面摘要或一份安装就会误判。

- [ ] **Step 3: Describe the minimal implementation**

```text
accept 按精确 tag、commit、Release ID、标题、说明、可见性和来源核对；分别从两端下载并复算两个包的 File
按文件名逐一 join 目标清单与两份实测值，要求均相等；保留行另比对原始附件、标签和 Release ID
依据当版 pyproject、README、entry_points 与帮助建立能力集合，wheel、sdist、精确 PyPI 各自用全新环境安装
每种来源检查基础版和当版声明的 [mcp]，按能力验证路径、元数据、CLI、模板重跑、初始化及 tools/list
记录必测、通过、失败、跳过、未执行和有来源依据的不适用。任一必需证据无效均不通过
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/scripts/test_migration_acceptance.py::test_row_requires_independent_downloads_and_all_applicable_installs && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。证据绑定版本、运行和下载来源，区分网络、索引、依赖、入口与功能错误。

- [ ] **Step 5: Refactor (keep tests green)**

提取单次安装的环境工厂，保留当前与早期版本不同的入口断言。提供 `accept --root DIR --tag TAG`。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 11: 阻断不完整验收和部分清理误续跑

**Files:**

- Create: `scripts/release_migration/cleanup.py`
- Modify: `scripts/release_migration/acceptance.py`
- Modify: `scripts/release_migration/__main__.py`
- Read: `scripts/release_migration/ledger.py`
- Docs: `docs/designs/testings/20261227-release-history-migration.md:40-67`
- Create: `tests/scripts/test_migration_cleanup.py`
- Test: `tests/scripts/test_migration_cleanup.py`

- [ ] **Step 1: Write the failing test**

在 `test_one_missing_install_blocks_every_cleanup_write` 中，生成 31 个独立的合成目标证据，移除最后一行的精确安装。给模拟服务接入可观察事件，断言旧发行、规则、标签和 PyPI 删除计数全零。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/scripts/test_migration_cleanup.py::test_one_missing_install_blocks_every_cleanup_write
```

预期失败于计数达标仍可能缺少某一目标的关键证据。

- [ ] **Step 3: Describe the minimal implementation**

```text
gate 重新比对目标精确集合、冻结 ID、每端 62 个实际文件和 62 对摘要、证明及适用安装，不接受原始预检或演练代替
联结源备份和试恢复、管理员与 Owner 途径、当前保护、并发和未知对象；输出按服务的精确剩余集合
Release 只按旧 ID，保留 tag；每项预写后回读，同名不同 ID、超时或失败即阻止下一项和临时窗口
只有先前意图及身份明确且回读确认缺失的对象才能记完成；断点恢复先查规则再查对象，绝不重建已清理来源
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/scripts/test_migration_cleanup.py::test_one_missing_install_blocks_every_cleanup_write && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。逐例移除一行、复制另一行、换一个摘要、替换为预检、置最后一行失败、注入草稿和 Owner 失效。成功时仅给出 25/25/9 三个集合。

- [ ] **Step 5: Refactor (keep tests green)**

`gate --root DIR` 输出可定位缺项与下一允许阶段。保留默认无约束安装为清理后检查，避免循环前置条件。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 12: 核准最小标签权限差异并准备独立恢复

**Files:**

- Create: `scripts/release_migration/protection.py`
- Modify: `scripts/release_migration/cleanup.py`
- Read: `scripts/release_migration/ledger.py`
- Docs: `docs/maintainers/repository-settings.md:65-103`
- Create: `tests/scripts/test_migration_protection.py`
- Test: `tests/scripts/test_migration_protection.py`

- [ ] **Step 1: Write the failing test**

在 `test_effective_delta_only_allows_admin_delete_on_remaining_tags` 中，构造含继承规则、创建更新限制和例外主体的快照，让候选变化额外允许更新一个标签。断言回读发现权限扩大时零标签删除，下一操作是恢复。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/scripts/test_migration_protection.py::test_effective_delta_only_allows_admin_delete_on_remaining_tags
```

预期失败于只核对规则名或启用标志无法发现额外权限。

- [ ] **Step 3: Describe the minimal implementation**

```text
比较原始规则与计划的完整有效差集，逐项核准主体、操作、精确 refs/tags 名称、继承、包含/排除和启用状态
仅允许管理员删除未完成的那组旧标签；禁止通配扩大、全局旁路、停用规则集、改变创建或更新权限
预演独立于主进程的恢复者读取持久意图、规则指纹和本轮逆变更，能在主执行者退出、失联或窗口到期时接手
快照漂移、表达能力不足、无法部署独立恢复或无法回读则不调整；变更结果未知立即进入恢复路径
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/scripts/test_migration_protection.py::test_effective_delta_only_allows_admin_delete_on_remaining_tags && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。另测前缀近似、误选保留或新标签、管理员全局例外、只读身份、变更失败和生效回读超时。

- [ ] **Step 5: Refactor (keep tests green)**

将比较函数保持为纯函数。生产恢复者由独立值守管理员或已验证的独立执行服务承担，不能仅依赖本进程 finally。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 13: 演练标签窗口的每条中断路径

**Files:**

- Modify: `scripts/release_migration/protection.py`
- Modify: `scripts/release_migration/ledger.py`
- Modify: `scripts/release_migration/cleanup.py`
- Docs: `docs/designs/error-handlings/20261227-release-history-migration.md:37-55`
- Test: `tests/scripts/test_migration_protection.py`

- [ ] **Step 1: Write the failing test**

在 `test_abort_restores_before_retry_or_any_other_action` 中，对第 1、13、25 项分别注入取消或超时。用隔离子进程退出模拟硬中断，独立观察者必须先恢复，重启不得重复删除。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/scripts/test_migration_protection.py::test_abort_restores_before_retry_or_any_other_action
```

预期失败于中断后存在继续删除、等待或仅凭退出码宣布恢复的路径。

- [ ] **Step 3: Describe the minimal implementation**

```text
未恢复标记先落盘；恢复者就绪且原指纹复核通过才允许开启窗口；回读核准后每次检查完整 tag 对象与 peeled commit
任一异常停止；最后操作后立即进入共用恢复过程。主进程失效由独立执行者接管，同一恢复意图允许幂等核对
先读当前保护，已恢复不再写；仍有本轮例外则只撤本轮差异，保留可分离的并发变更。再读有效限制、范围和主体
恢复请求超时先查现状，冲突不可合并或结果不明立刻告警，冻结其他写入；恢复后才核对待回查对象
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/scripts/test_migration_protection.py::test_abort_restores_before_retry_or_any_other_action && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。检查操作序列中没有登录、等网络重试、发包或 PyPI；每个失败样本重跑一次，确认无重复开窗和删除。

- [ ] **Step 5: Refactor (keep tests green)**

区分对规则的权威回读和对删除结果的后续核实。只在本地模拟服务制造故障。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 14: 限定 PyPI 逐项删除并给出最终结论

**Files:**

- Modify: `scripts/release_migration/cleanup.py`
- Modify: `scripts/release_migration/acceptance.py`
- Modify: `scripts/release_migration/__main__.py`
- Docs: `docs/designs/error-handlings/20261227-release-history-migration.md:56-70`
- Test: `tests/scripts/test_migration_cleanup.py`

- [ ] **Step 1: Write the failing test**

在 `test_yanked_version_is_still_pending_and_stops_following_deletes` 中，模拟已恢复保护、GitHub 旧对象已完结，PyPI 管理页面显示撤回但索引仍列旧文件。断言当前项待核实且不进入下一项。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/scripts/test_migration_cleanup.py::test_yanked_version_is_still_pending_and_stops_following_deletes
```

预期失败于把撤回或一次点击视为已删除。

- [ ] **Step 3: Describe the minimal implementation**

```text
核对保护已回读、25 个旧 Release 及 25 个旧标签已完成、目标仍完整、Owner 会话可用
从九项白名单交集取下一项，绑定项目、精确版本、原始两文件摘要和先前意图，只展示人工核对清单
管理页与公开索引一致才确认；失效、撤回、延迟、未知均暂停。保留项目、所有权、发布绑定和所有目标
final 重新检查 31 行、目录额外项、规则、意外任务、main 及无约束安装，输出按对象报告和剩余项
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/scripts/test_migration_cleanup.py::test_yanked_version_is_still_pending_and_stops_following_deletes && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。再测清理中断、Owner 超时、模板覆盖、镜像安装旧版本、目标缺件及清单外版本。默认安装仍旧时不扩大删除。

- [ ] **Step 5: Refactor (keep tests green)**

`final --root DIR` 区分离线、真实和待验证结果。固定九项且无删除项目、重传旧文件或自动化网页删除功能。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 15: 同步 0.x 版本策略、主线元数据和用户入口

**Files:**

- Modify: `pyproject.toml:5-9`
- Modify: `src/agent_search_gateway/__init__.py:3`
- Modify: `uv.lock:12-13`
- Modify: `config.example.toml:687`
- Modify: `tests/unit/test_package_metadata.py:7-8`
- Modify: `tests/docs/test_documented_config.py:180-206`
- Modify: `tests/docs/test_documented_config.py:856-856`
- Modify: `tests/docs/test_documented_config.py:1544-1544`
- Modify: `tests/docs/test_documented_config.py:1743-1743`
- Modify: `tests/docs/test_installation_template.py:44-158`
- Modify: `tests/docs/test_open_source_contract.py:64-80`
- Docs: `README.md:8-37`
- Docs: `CHANGELOG.md:9-302`
- Docs: `docs/site/index.html:156-173`
- Docs: `docs/public-interface.md:5-7`
- Docs: `docs/public-interface.md:743-753`
- Docs: `RELEASING.md:3-30`
- Test: `tests/docs/test_installation_contract.py`

- [ ] **Step 1: Write the failing test**

在 `test_zero_series_release_surfaces_share_the_mapping` 中，从 A 表独立取 `12.0.0 → 0.28.0` 及旧链接目标。对照 Python 包、锁文件、README 下载、站点和变更记录，断言首个偏差。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/docs/test_installation_contract.py::test_zero_series_release_surfaces_share_the_mapping
```

预期失败于现在仍声明 12.0.0、旧标签链接和破坏性改动升主版本。

- [ ] **Step 3: Describe the minimal implementation**

```text
单独准备主线改动，暂不合并。两个版本声明和锁中本项目改 0.28.0，核实依赖无变化
DBLP 标识及 README 学术样例改 agent-search-gateway_0.28.0，保留当前 search_publ 数组，模板语义不变
按映射更新用户安装命令、版本边界、历史指南链接、发行说明标题、锚点和测试，保留原始日期、功能事实和另列的实际重发时间
核对 7.0.0→0.18.0、9.0.0→0.22.0、10.0.0→0.23.0、10.1.0→0.24.0 对应的章节断言；保留 Unreleased
说明 0.x 新功能及破坏性修改升次版本，修复升修订号，稳定后另定 1.0。补充显式切换、保留配置和原使用者回退步骤
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/docs/test_installation_contract.py::test_zero_series_release_surfaces_share_the_mapping && uv run --locked --extra mcp pytest -q tests/docs tests/unit/test_package_metadata.py && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。保留无关依赖版本、历史设计、原始 PR、已发生的日期、预发行解析用例和纯合成包示例。核对文档下载脚本仍做精确模板检查。

- [ ] **Step 5: Refactor (keep tests green)**

将指南的可用性声明与实际验证结果对应，保留普通发布禁止移动标签的规则。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 16: 让维护中的安装测试固定在新提交

**Files:**

- Modify: `tests/support/installation_smoke.py:22-25`
- Modify: `tests/support/installation_smoke.py:131-163`
- Modify: `tests/integration/test_installation_smoke.py:78-122`
- Read: `tests/docs/test_installation_template.py:22-34`
- Docs: `tests/integration/README.md:90-106`
- Test: `tests/docs/test_installation_contract.py`

- [ ] **Step 1: Write the failing test**

在 `test_official_installation_pins_use_migrated_commits` 中，在 `0.18.0`、`0.19.0` 的本地目标提交已固定后检查两个安装版本、完整提交和旧模板检查流程。用错误源提交代替目标时要求明确拒绝。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/docs/test_installation_contract.py::test_official_installation_pins_use_migrated_commits
```

预期失败于目前 _COMMITS 和所有调用点仍指向 7.0.0、7.1.0。

- [ ] **Step 3: Describe the minimal implementation**

```text
分别从两行已审查迁移记录取得新提交，修改 _COMMITS、install_tag、check_tag、tag_template 及升级、卸载调用
保留 ls-remote 的完整 peeled ref、direct_url.json 与本地 git archive 对照，确保检出环境拥有对应目标对象
先证明目标标签、pyproject 与模板下载成功且内容对应；仅明确的 ValueError("Obsolete provider settings") 满足旧配置负例
隔离测试网络故障、错误提交和错误模板均失败，已有配置和结果在升级、重跑及卸载后仍原样存在
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/docs/test_installation_contract.py::test_official_installation_pins_use_migrated_commits && uv run --locked --extra mcp pytest -q tests/docs/test_installation_template.py tests/unit/test_package_metadata.py && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。离线断言与实际网络验收分开。不能把原始 `000e144c5dbc42eb74841758aede99bec900de72`、`0474d8907898eac3ae765a790ee1cac22478927e` 或未确定的 SHA 留在新固定项。

- [ ] **Step 5: Refactor (keep tests green)**

维护测试用已确定的不可变提交作为独立期望，避免从被测远端自动接受任意提交。完成后再走联网安装。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

## 真实执行清单

这些是未来执行迁移的操作检查点，不在 TDD 中对生产系统做故障注入。任务 1–14 先在临时仓库与模拟服务完成。任务 15–16 的主线差异在本地目标提交固定后完成，单独评审。下列 `python -m scripts.release_migration` 均为上述任务将建立的命令，从受审查的控制工作树根运行。每个迁移命令拒绝非白名单行，非零时先保留记录，按 E 恢复。`M`、`TAG`、`RUN_ID` 分别从任务 0 的持久目录、已复核的单行目标标签、对应的精确准备运行读取。下文不提供一键删除命令。

### 检查点 A · 完成原始取证与离线试恢复

**本地预检提示（2026-12-27）。** 在计划提交 `2675850` 上，Git 配置含 `remote.upstream.promisor=true`。只读对象遍历在当前树和 25 个待重建的源标签快照中均未报缺。六个保留版本 `v0.1.0`、`v0.2.0`、`v0.2.1`、`v0.2.2`、`v0.3.0`、`v0.4.0` 的快照分别报告 36、21、19、40、39、34 个本地缺失对象，快照间可能重叠。沿提交历史遍历时共报告 243 个缺失对象。另有后台 repack 失败的警告。这里记录的是本地对象可用性，远端是否完整仍需独立验证。不要在共享仓库清理 reflog、运行修复或改动其他分支。

- [ ] 迁移执行时先重新核对对象可用性。若有缺件，在 LocalHost 独立的迁移目录从已确认的官方来源完整取回指定引用及其可达对象，禁用浅克隆、对象过滤和本地对象借用。逐个核对冻结的标签对象和剥离提交。已清理的行只能使用此前验证的独立备份。禁止将按需下载或外部对象库当成离线恢复能力。
- [ ] 对准备封存的仓库和从 bundle 恢复的新仓库各做一次独立检查。下例的 `SOURCE_TAG` 来自已核准的单行来源，按 31 行分别执行。在无远端、无共享对象库、无法联网的恢复副本中重复检查和试读。

```bash
git rev-parse --verify "refs/tags/$SOURCE_TAG^{commit}"
git rev-list --objects --missing=print --no-object-names "refs/tags/$SOURCE_TAG"
git fsck --full --no-reflogs "refs/tags/$SOURCE_TAG"
```

预期完整提交相符，遍历成功且没有以问号开头的缺失对象，完整性检查无缺件或损坏。仅看到旧标签名称或能在线检出不足以通过。失败时暂停相关写入和全部清理，保留已核实的原件。

- [ ] 按任务 0 确认进度。先处理保护遗留，再对照工作树、远端身份、规则、并发运行、预期目录和先前意图。首次执行建立独立目录，续跑指向原目录。`resume` 只输出下一步，执行者负责落实必要恢复。
- [ ] 核准 `targets.json` 来源列，核对两端已有记录。先下载并封存再编制清理清单。保留已有证据，不把发布后目标下载和源文件混放。

```bash
: "${M:?set private migration directory}"
python -m scripts.release_migration resume --root "$M"
python -m scripts.release_migration snapshot --root "$M"
python -m scripts.release_migration restore-check --root "$M"
```

初次预期 31 个原标签和剥离提交、31 个 Release、62 份原附件、PyPI 9 个旧版本和 18 个同摘要文件，试恢复能读回源码及附注标签。续跑按可信旧记录解释已经清理的项。来源证据有缺口就暂停相应写入和全部清理。

### 检查点 B · 按行准备历史源码

- [ ] 保留六个 0.x 原标签、Release、日期、附件 ID 和原始字节。只检查实际存在的历史能力。不得重新构建覆盖。
- [ ] 对另 25 行按表顺序逐个做以下循环。以备份中的对应完整源提交为唯一父，在 LocalHost 独立的临时仓库中准备，保留共享工作树、默认分支和已有标签。先记录实际存在的文件，再逐项调整。下表路径均相对当版根。

| 当版位置 | 变更限度与验证 |
|---|---|
| `pyproject.toml`、`src/agent_search_gateway/__init__.py`、`uv.lock` | 先让当版 `tests/unit/test_package_metadata.py` 的版本断言变红，只改本项目版本。比较依赖约束、锁内其他包和入口点 |
| `README.md`、`CHANGELOG.md`、`docs/public-interface.md`、`docs/site/index.html`、`config.example.toml`、`RELEASING.md` | 逐条识别安装版本、指向已映射版本的链接、说明、DBLP 标识等。保留业务、原日期和发布事实，额外的实际重发日期由 Release 记录 |
| `.github/workflows/release.yml`、`scripts/verify_release_version.py`、`scripts/verify_pypi_distributions.py` | 只做必要版本验证和发布控制，阻断该树自身自动投递。查看当版所有工作流的触发与权限，确认不会经旁路发布。缺失脚本由受审查的控制端检查 |
| `tests/docs/test_documented_config.py`、`tests/docs/test_open_source_contract.py`、`tests/docs/test_installation_contract.py`、`tests/docs/test_installation_template.py`、`tests/support/installation_smoke.py`、`tests/integration/test_installation_smoke.py` | 仅在当版存在时修正对应版本、链接、已确定的更早迁移提交及自动发布保护断言。保留功能测试和负例，不套用当前测试集 |

- [ ] 每行先从 `pyproject.toml`、`.github/workflows/ci.yml` 和当版发布说明记录可运行命令及环境。在相同隔离条件对原提交和目标提交执行同一组。具有 dev、MCP 和当前发布门槛的版本用下文全套，早期按实际依赖分组执行，例如在支持默认开发组的版本执行 `uv sync --locked`、`uv run --locked pytest -q`，另在空目录试构建 `uv build`。本地试包不投递。历史脚本用无发布权限、无真实用户配置及凭据的隔离环境。
- [ ] 做差异审阅，固定 `target_commit` 后按 `git tag -a "$TAG" "$TARGET_COMMIT" -m "agent-search-gateway $TAG"` 在隔离仓库为全新且未占用的目标生成一次附注标签，记录完整对象 ID。已有对象只核对。`TARGET_COMMIT` 来自该行已核准新提交。以临时仓库的只读路径登记供 `history-check` 使用。

```bash
: "${TAG:?select one target row}"
python -m scripts.release_migration history-check --root "$M" --tag "$TAG"
```

预期每个重建目标唯一、源父匹配、无业务差异、当版测试通过。保留行无迁移提交。若非必需能力不适用，保存依据。累计 6 行保留 + 25 个独立迁移提交。先把任务 1–14 的控制端、冻结目标与工作流通过正常审查合入 main，核验 `verify`，再写新标签。任务 15–16 已准备的主线发布改动保持独立，避免过早改变公开安装指引。

### 检查点 C · 单行准备、归档和受控投递

- [ ] 核实发布环境绑定和控制提交，选择一个已核准目标。保留行绝不推标签。重建行先确认服务端无冲突、当前规则允许合法创建、历史树的发布触发已受控，再由维护者只推这一条精确新引用，回读 tag OID 和剥离提交，确认没有意外发布运行。禁止强推或推送全部标签。
- [ ] 用受保护 main 的 `release.yml` 准备该行。对既有、部分成功或超时的行，先根据历史运行、精确两个端点、同名草稿及清单判定能否复用。两端均已匹配时直接进入验收。

```bash
gh workflow run release.yml --repo "$repo" --ref main -f operation=prepare-history -f tag_name="$TAG"
```

- [ ] 按目标、事件、工作流、控制 SHA 和发起时间核对本次运行，不能直接取最新一条。准备成功后执行以下命令，预期本地两份文件与运行 ID 绑定，摘要与原清单一致。六个保留行以原始 GitHub 字节为准。

```bash
: "${RUN_ID:?select the verified preparation run}"
gh run view "$RUN_ID" --repo "$repo" --json databaseId,headSha,event,workflowName,status,conclusion
python -m scripts.release_migration archive-run --root "$M" --tag "$TAG" --run "$RUN_ID"
sha256sum "$M/target/$TAG/manifest.json"
```

- [ ] `MANIFEST_SHA256` 取上一步通过试读的清单文件原始字节摘要。复核当前无同目标运行，控制提交和来源仍一致，才允许单行投递。缺件为空时跳过。记录第二个运行 ID、环境审批结论和各端结果。

```bash
: "${MANIFEST_SHA256:?use archived manifest digest}"
gh workflow run release.yml --repo "$repo" --ref main -f operation=publish-history -f tag_name="$TAG" -f prepare_run_id="$RUN_ID" -f manifest_sha256="$MANIFEST_SHA256"
```

- [ ] 若一个请求结果未知，记录“待回查”，先读两端、在途运行与附件摘要。部分成功只补缺件。优先在原运行重试失败作业。暂存过期时从已核验的一端恢复原字节，或在受控准备任务中按封存摘要逐件恢复。仅有本地备份时先试受控重建并逐字节比对，不能重现的行保留备份并阻断，待受审查的原件传递途径可用后再继续。不得把备份提交进仓库或用个人发布凭据绕行。

### 检查点 D · 清理前的 31 行真实验收

- [ ] 每行重新下载两端文件，使用维护中的控制工具检查实际字节与身份，并执行安装矩阵。

```bash
python -m scripts.release_migration accept --root "$M" --tag "$TAG"
```

| 模式 | 具体执行与预期 |
|---|---|
| 安装隔离 | 每种来源、每种 extra 使用新的临时 HOME、`UV_TOOL_DIR`、`UV_TOOL_BIN_DIR`、`UV_CACHE_DIR`、XDG 配置、缓存及运行目录，把新 bin 放在 PATH 最前，切到空目录。验证实际可执行路径与安装元数据，禁止误用全局 CLI |
| 两份实物 | 各在独立环境执行 `uv tool install "$WHEEL"`、`uv tool install "$SDIST"`。变量均为该行已验收绝对文件名。若有 MCP，另用 `uv tool install "agent-search-gateway[mcp] @ $FILE_URI"` 分别装两件，URI 由已验证绝对路径产生 |
| 精确版本 | 设 `VERSION=${TAG#v}`，使用官方索引、无镜像与隐含约束的干净环境。分别执行 `uv tool install "agent-search-gateway==$VERSION"` 和适用的 `uv tool install "agent-search-gateway[mcp]==$VERSION"` |
| 行为 | 依当版声明验证 `agent-search-gateway --version`、`agent-search-gateway --help`、适用的 `asg --version` 和 `asg --help`。核对模板来自对应提交，修改测试文件后重跑保持不变。对 MCP 扩展启动受控服务，验证 initialize、initialized 和 tools/list 的实际工具集合。只用合成输入，不批量调用计费上游 |

- [ ] 按目标行收集结果。任一安装失败、旧日期和重发时间混淆、证明缺失、附件错误或额外对象，保留旧记录并给出原因。没有 MCP 等能力时附当版依据。普通安装在旧高版本存在时尚无判定价值。
- [ ] 两个固定目标标签已能下载后，完成任务 15–16 的主线改动，受审查 PR 运行下面门槛和联网安装。目标 `0.28.0` 的标签仍指向历史重建提交，main 单独前进，不挪标签。核对新主线保留原提交祖先、正常工作流、正确版本和兼容配置。不得夹带实例重构。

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

```bash
ASG_RUN_INSTALLATION_SMOKE=1 uv run --locked --extra mcp pytest -v -rs tests/integration/test_installation_smoke.py
python -m scripts.release_migration gate --root "$M"
```

预期升级、卸载、模板保留与旧格式精确拒绝均通过。清理前复核每个平台的 31 个目标和 62 个目标文件，得出 62 对逐文件相等的证据，6 个保留对象不变。`gate` 在缺少 Owner 登录前只能报告目标齐全及待身份核实。此时通知 Owner，确认管理页面可用后再复核清理条件。任一项不明均不进入清理。

### 检查点 E · 旧 GitHub Release 与旧标签窗口

- [ ] **打开窗口之前。** 双方确认现场可操作，重新试读备份并验证独立恢复能力、保护范围可表达且无并发写入。再次运行 `python -m scripts.release_migration gate --root "$M"`，预期清理集合严格等于未完成白名单。先按 25 行旧 Release ID 和 tag 名逐一核实原提交、说明及附件，执行仅删除该 Release 的操作并逐次回读，保留原标签。任何失败或未知均停在此处。
- [ ] **进入窗口。** 再次获取最新规则指纹和有效范围，核对此时所有旧 Release 已处理、目标完整。安排独立值守的管理员或已验证的独立恢复服务持有原快照和精确逆变更，能发现执行者中断或失联。确认其已就绪后写入待恢复标记。仅临时允许管理员删除这 25 个旧标签中未完成的精确子集。保留所有创建、更新、分支和其他标签限制。若平台无法表达该范围，保留标签并报告。禁止停用整个规则集或放宽主体。
- [ ] **回读后再删除。** 比对实际生效规则，逐个复核原始 tag OID 和源提交，只删除本项。禁止批量匹配。第一处状态未知、并发变化、ID 不符、失败、超时或取消均停止。窗口里不做任何认证等待、构建、外部重试或 PyPI 操作。
- [ ] **立即恢复。** 最后一项完成或中断后第一件事是恢复原保护。主执行者意外退出由独立恢复者接管。回读原范围、操作限制、例外主体和启用状态。恢复超时先查实际状态，若已恢复就不重复写。保留其他维护者独立变化，遇到不能安全合并的冲突或无法证实恢复时立刻向管理员报告规则、最后步骤及剩余风险，暂停其他写入。
- [ ] **窗口结束后。** 记录恢复确认时间。核对 25 个旧标签消失、6 个原件及所有目标未变化，无意外重发、其他分支和标签未动。部分成功时按先前意图和回读核对剩余项，再从任务 0 续跑。禁止把本地清单、退出码或请求已发送当成远端完成。

### 检查点 F · Owner 清理与最终验收

- [ ] 仅在保护恢复已证实、GitHub 旧对象清理完整、目标再核通过后，由 Owner 在 [项目发行管理页](https://pypi.org/manage/project/agent-search-gateway/releases/) 逐项核对项目、旧版本及原两包摘要，再删除单个旧发行。保留项目、名称、所有权、发布者与全部目标。不可逆删除没有重新上传同名文件的保证。
- [ ] 白名单逐项记录，绝不按版本范围或网页顺序扩展。

  - [ ] `7.2.0` 删除后核实管理页和公开索引一致，`0.20.0` 两份目标文件仍可访问。
  - [ ] `8.0.0` 删除后核实管理页和公开索引一致，`0.21.0` 两份目标文件仍可访问。
  - [ ] `9.0.0` 删除后核实管理页和公开索引一致，`0.22.0` 两份目标文件仍可访问。
  - [ ] `10.0.0` 删除后核实管理页和公开索引一致，`0.23.0` 两份目标文件仍可访问。
  - [ ] `10.1.0` 删除后核实管理页和公开索引一致，`0.24.0` 两份目标文件仍可访问。
  - [ ] `11.0.0` 删除后核实管理页和公开索引一致，`0.25.0` 两份目标文件仍可访问。
  - [ ] `11.1.0` 删除后核实管理页和公开索引一致，`0.26.0` 两份目标文件仍可访问。
  - [ ] `11.2.0` 删除后核实管理页和公开索引一致，`0.27.0` 两份目标文件仍可访问。
  - [ ] `12.0.0` 删除后核实管理页和公开索引一致，`0.28.0` 两份目标文件仍可访问。

- [ ] 认证失效、页面与索引不一致、仅撤回或结果未知时暂停，先回查再决定剩余操作，不重复点击。本人在独立浏览器操作时由执行者逐项复核公开结果。
- [ ] 在每个全新隔离环境分别验证无版本约束的基础版和 MCP 版。再以原备份的 `12.0.0` 创建隔离旧安装，在配置和结果中写测试标记，验证显式切换后标记仍在。下列示例中 `OLD_WHEEL` 来自已核验的旧备份。

```bash
uv tool install agent-search-gateway
agent-search-gateway --version
asg --version
asg --help
```

```bash
uv tool install 'agent-search-gateway[mcp]'
agent-search-gateway-mcp --help
"$UV_TOOL_DIR/agent-search-gateway/bin/python" tests/mcp/wheel_smoke.py --mode mcp --bin-dir "$UV_TOOL_BIN_DIR"
```

```bash
uv tool install "$OLD_WHEEL"
uv tool install --force 'agent-search-gateway==0.28.0'
asg --version
python -m scripts.release_migration final --root "$M"
```

- [ ] 预期两个入口均为 `0.28.0`，MCP 能启动，README、模板、CHANGELOG 和 main 版本相符。另对保留 MCP 的旧用户验证 `uv tool install --force 'agent-search-gateway[mcp]==0.28.0'`。既有环境需主动切换。解析异常分别排查官方索引、镜像、缓存和约束，禁止继续删其他版本。
- [ ] 验证两端目标版本集合、全部摘要、旧对象缺失、原保护回读、最高和默认版本、发布绑定及未影响对象。先在 `tests/docs/test_open_source_contract.py` 增加历史调度关闭断言并运行 `uv run --locked --extra mcp pytest -q tests/docs/test_open_source_contract.py` 确认失败。通过审查移除 `.github/workflows/release.yml` 的一次性历史投递入口，保留这批目标的防重发、删除事件防护和普通发布校验。重跑该命令和检查点 D 全套，预期通过，确认无意外工作流。仅回收本次创建的临时资源，保留长期备份与审计记录。
- [ ] 提交验收报告给所有者。按源和目标列出完整提交、标签对象、两端记录、两包摘要、安装模式与测试结果，单列保护恢复时间、默认安装、已删除及未知项、临时资源、下一步。分清演练和真实结果，任何未核实的必需项均标未完成。实例重构另行交付。

## 覆盖复核

| 规格 | 落点 |
|---|---|
| A 交接与 §1、E §1、T §§1–2.1 | 任务 0–5，检查点 A–B |
| A §§2–4、§5.1、E §2、T §2.2 | 任务 3–10，检查点 B–D |
| A §§5.2–6、E §§3–5、T §§3–5 | 任务 10–16，检查点 D–F |

`Row` 使用带 v 的标签，PyPI 和版本元数据使用不带 v 的精确版本。原件与目标清单不能互换。`gate` 依据实测目标，`final` 才要求无约束安装。当前检查仅覆盖计划、基线引用和接口衔接，所有真实发布与清理证据留待执行。
