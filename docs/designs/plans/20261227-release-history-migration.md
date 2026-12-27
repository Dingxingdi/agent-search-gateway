# 0.x Release History Migration Implementation Plan

**Goal:** 在合并前完成 31 行迁移工具、受控发布工作流及隔离演练，把冻结的历史对象和测试依据交给实例配置计划，由同一个 PR 交付两份计划的代码。

**Architecture:** [docs/designs/architectures/20261227-release-history-migration.md](../architectures/20261227-release-history-migration.md)

**Error handling:** [docs/designs/error-handlings/20261227-release-history-migration.md](../error-handlings/20261227-release-history-migration.md)

**Testing:** [docs/designs/testings/20261227-release-history-migration.md](../testings/20261227-release-history-migration.md)

---

## 两份计划中的第一份

本计划执行到本地验收和交接为止。在 `design-release-migration-instances-20261227` 保留分步提交，接着执行[实例配置计划](20261227-unified-instance-config.md)，两份完成后再提交一个 PR。主线版本由第二份计划从 `12.0.0` 直接改到 `0.29.0`，`0.28.0` 仅出现在历史对象和相应说明中。

**执行边界**为本地开发和演练。下表的线上事项只用于交接。真实迁移、两端验收、清理和正式发布统一见[合并后发布操作手册](../../maintainers/20261227-release-and-instance-rollout.md)。执行本计划时不推送引用、不发起发布、不修改线上变量、保护或发行记录。

### Task 0: 核对本地基点并交接发布责任

**Files:**

- Read: `docs/designs/architectures/20261227-release-history-migration.md` 的交接说明和 §1.1
- Read: `docs/designs/error-handlings/20261227-release-history-migration.md` §1
- Read: `docs/designs/testings/20261227-release-history-migration.md` §1
- Read: `docs/maintainers/20261227-release-and-instance-rollout.md` A–G
- Read: `RELEASING.md:1-77`、`docs/maintainers/repository-settings.md:65-103`、`.github/workflows/release.yml:1-18`

| 时机 | 责任人 | 核对及留证 | 不满足时可以继续的工作 |
|---|---|---|---|
| 本地接手 | 执行者 | 核对工作树、基点、锁文件、未提交改动和并发工作。保留本地引用及源快照，记录演练目录及最后成功项 | 缺远端权限可开发。若发现实际发布中断或遗留权限，通知维护者按手册先恢复，不在开发中接管线上写入 |
| 合并后预检 | 发布执行者 | 查保护、身份、实际合并 SHA、`verify`、工作流、环境、两端目录和并发运行。先处理遗留临时权限 | 不符时只读核对与恢复，禁止发布 |
| 合并后预检 | 执行者和 PyPI Owner | 本人已确认 Owner 角色。核对清理前可交互的操作途径，本会话无管理页时给本人 9 项清单并逐项回查 | 登录只在清理前要求，角色确认不能当成已登录 |
| 构建与发布前 | 维护者和 GitHub Actions | 逐项确认 PyPI 现有项目、发布者绑定 Dingxingdi / agent-search-gateway / release.yml / pypi、环境保护与审批、OIDC、运行 ID。上传权和 GitHub 管理权均不能替代 PyPI 网页删除权 | 缺审批或授权时保全已验证字节，修复绑定后回查原运行。禁止换个人上传凭据 |
| 31 行全部验收后、任何清理前 | 执行者和 Owner | 复读清单、验收凭据和恢复演练。此时通知本人在 [PyPI 发行管理页](https://pypi.org/manage/project/agent-search-gateway/releases/) 登录并完成网站要求的二次验证。只记验证时间、项目、角色和操作途径 | 登录失败或本人无法接手，保留全部旧对象。会话过期保留剩余项，在保护窗口外重新验证 |
| 清理期间 | GitHub 管理员和 Owner | 旧 Release、旧标签、恢复回读、旧 PyPI 发行分段记录。临时例外只为管理员删除核准标签。保存前后有效规则与独立恢复记录 | 一旦异常或取消立即恢复并读回。无法确认时通知管理员、停止其他写入。窗口内不等待、不重试、不做 PyPI 操作 |
| 历史验收后 | 维护者 | 核对历史入口关闭、保护恢复、默认安装 `0.28.0`、真实配置基线与合并 SHA，按手册 G 验证 `0.29.0` | 证据缺失则保留候选，禁止提前打正式标签 |

- [ ] **交接时先告知所有者。** “上传由 GitHub Actions 完成。31 个目标版本逐项验收之后，我会通知你在 PyPI 完成身份验证。若本会话没有可用的管理页，我会给你 9 个旧版本的精确清单并逐项回查。现在不用登录或删除。”
- [ ] **记录本地状态。** 使用 LocalHost 变更检查核对当前工作树，确认两个计划对应同一分支。逐条运行以下只读命令，记录基点、31 个源标签及其完整对象。不要索取或记录凭据、验证码或会话内容。

```bash
git branch --show-current
git worktree list --porcelain
git rev-parse HEAD
git for-each-ref --sort=version:refname --format='%(refname) %(objectname) %(*objectname)' refs/tags
git rev-parse --is-shallow-repository
git rev-list --objects --missing=print --no-object-names --tags
git fsck --full --strict --no-dangling
```

- [ ] 预期工作树正确、源标签与 A §1.1 对应、非浅克隆、遍历无 `?` 缺件、完整性检查通过。2026-12-27 的对象补全和 GC 已完成。仍按实际引用复核，禁止在共享仓库清理 reflog、重置或改写标签。发现缺件时先查独立副本并暂停依赖实物的演练。

## 执行顺序与文件分工

路径相对工作树根。代码行号锚定 `301851fb711075135227ae8649a5afb38a743431`，规格按当前章节复核。A、E、T 分别指页首三份规格。先设置 `export WEB_SEARCH_RUN_INTEGRATION=0 ASG_RUN_INSTALLATION_SMOKE=0`，运行 `uv sync --locked --all-groups --extra mcp`、`uv run --locked --extra mcp pytest -q`，记录原有失败及跳过。默认关闭真实上游和联网安装。

每个任务从一条命名测试开始。多行参数或附加故障按列出的顺序逐例重复五步，每次只让一个行为变红。先确认业务断言失败，导入、收集、拼写、缺环境都不算红灯。新增模块先用可观察的现有入口或明确的输出断言。已有行为直接保留为回归，若已通过就不修改生产代码来制造失败。只在绿灯后整理并按任务精确暂存，保留无关改动。

任务 1–14 用临时仓库、合成发行包和模拟服务实现工具与工作流。任务 15 更新历史版本策略与文档，随后在独立本地仓库演练并封存目标，任务 16 固定安装测试，任务 17 验证发布阶段切换。所有写入类故障测试限定在模拟环境。发布时必须区分只读准备和实际投递，职责见手册 C。

| 输入或路径 | 所有者与输出 |
|---|---|
| A §1.1 的 31 行 | `scripts/release_migration/targets.json` 保存版本对照、原标签对象与提交、目标对象与提交、模式和清理标识。PR 审查完整值，发布时逐项复核。动态进度和原始实物独立保存 |
| `scripts/release_migration/manifest.py`、`scripts/release_migration/ledger.py`、`scripts/release_migration/snapshot.py`（同一新包） | 校验精确映射，按行记账，导出固定引用、发行说明、来源证明和原附件。读服务与文件校验分开 |
| `scripts/release_migration/history.py`、`scripts/verify_release_version.py` | 按源提交识别年代，检查唯一父提交与允许的改动，输出可复核差异和历史测试记录 |
| `scripts/verify_pypi_distributions.py`、`.github/workflows/release.yml` | 沿用标准库校验器及其逐字内嵌副本。读端生成逐平台缺件，低权限任务保全字节，独立证明及发布任务只接受封存清单 |
| `scripts/release_migration/acceptance.py`、`scripts/release_migration/cleanup.py`、`scripts/release_migration/protection.py`（同一新包） | 分别验证精确版本、判断旧对象是否可处理、验证保护范围与恢复。生产操作在受权管理员或 Owner 会话内执行，离线测试仅使用隔离仓库及模拟服务 |
| `scripts/release_migration/__main__.py` | 只提供下文的核对、快照、验证、报告命令。无批量删除入口。历史工作树、测试环境和备份都不进入发行包 |
| 历史文档与安装测试 | 维护历史对照、旧标签链接、版本策略和两个安装提交。保留原运行行为。第二份计划负责当前版本元数据、模板和公开安装入口 |
| `.github/workflows/ci.yml`、`tests/docs/test_installation_contract.py`、`tests/docs/test_open_source_contract.py` | 保持 `verify` 的质量、测试、文档、wheel 和秘密扫描。检查默认关闭、发布阶段、候选安装和真实标签安装的边界 |

### 对象与证据约定

在 LocalHost 为本项目选用 Git 跟踪范围外的持久目录，核对空间、权限和跨会话可用性。开发用 `D` 指向独立演练目录，真实执行用 `M` 指向另一空目录（续跑沿用原目录）。二者均为绝对路径。单一写入者，快照按运行 ID 新建。下表中 `drill/` 对象相对 `$D`，其余线上记录相对 `$M`。

| 实体 | 必填字段和依据 |
|---|---|
| `Row` | `source_tag, source_oid, source_commit, target_tag, target_oid, target_commit, mode, old_pypi`。OID 为完整附注标签对象，commit 为剥离后完整提交。模式为 `retain` 或 `rebuild`。仅制作中允许目标 ID 为空，交付与投递须全部固定 |
| `drill/targets.bundle`、`drill/targets.bundle.sha256`、`drill/review.json` | 31 个本地目标引用及可达对象。记录逐行差异、环境、命令、当版测试和恢复结果。保留源对象的独立备份。清单列出准确 ID，bundle 和执行记录不提交 |
| `source/refs.bundle`、`source/<source_tag>/release.json`、`source/<source_tag>/dist/`、`source/<source_tag>/pypi/` | 源 Git 对象、Release ID、标题、说明、日期、可见性、附件 ID 和来源证明记录。每个 `File` 保存 `filename, size, sha256, name, version, kind` 与原始字节位置 |
| `target/<target_tag>/manifest.json` 和同级 `dist/` | 已核准源/目标身份、目标两包、控制提交、构建和证明运行 ID、artifact ID 与内容摘要。原件记录旧证明，重建保留真实构建来源。GitHub 与 PyPI 下载分别存放，不能复用另一端下载作为证据 |
| `events.jsonl`、`rules/<run>/`、`report.json` | 按 `phase + service + exact_id` 追加预写意图、时间、前置指纹、最后成功步骤、回读、脱敏原因、下一步。区分未开始、结果待回查、已验证完成。保存原规则、计划增量、独立恢复状态、实际回读及确认时间 |
| `Evidence` | 按目标标签索引。记录剥离提交、Release ID、PyPI 精确版本、两端实测文件、运行与证明、历史测试、每种安装模式的环境和结果。`source`、`drill`、`target`、`final`、`release` 分别表示来源、演练、真实行、历史收尾和新版本。缺失或未知不能升级为通过 |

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
- Docs: `docs/designs/architectures/20261227-release-history-migration.md` §1.1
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
声明阶段允许本地未完成行。冻结校验要求完整源和目标 ID，六行身份完全相同，另 25 行目标身份各自唯一
常规 CI 只对 Git 跟踪的清单、映射表和测试仓库运行断言，不向远端索取目标标签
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
- Docs: `docs/designs/error-handlings/20261227-release-history-migration.md` §2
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
演练在隔离仓库打包精确目标引用，不借用外部对象。真实 snapshot 另存源 bundle、Release ID、元数据、证明、下载字节和 18 个旧 PyPI 文件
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
- Modify: `scripts/release_migration/manifest.py`、`scripts/release_migration/snapshot.py`
- Test: `tests/scripts/test_migration_snapshot.py`
- Read: `scripts/verify_release_version.py:38-96`
- Docs: `RELEASING.md:5-30`
- Test: `tests/scripts/test_verify_release_version.py`
- Create: `tests/scripts/test_migration_history.py`
- Test: `tests/scripts/test_migration_history.py`

- [ ] **Step 1: Write the failing test**

在 `test_rebuild_rejects_dependency_edit_inside_allowed_lockfile` 中，用最小历史仓库创建单父迁移提交，在合法的本项目版本修改旁改变一个依赖约束。断言指出该差异并拒绝产出可发布记录。

首例绿灯后，单独重复以下五步。在 `test_drill_restore_requires_every_frozen_tag_object` 中让一枚本地附注标签指向相同提交但拥有不同对象 ID，要求恢复时拒绝该行。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/scripts/test_migration_history.py::test_rebuild_rejects_dependency_edit_inside_allowed_lockfile
```

预期首例失败于按文件名放行会漏掉依赖变化。第二例另运行下面命令，预期失败于只检验剥离提交、未核对附注标签身份。

```bash
uv run --locked --extra mcp pytest -q tests/scripts/test_migration_snapshot.py::test_drill_restore_requires_every_frozen_tag_object
```

- [ ] **Step 3: Describe the minimal implementation**

```text
history-check 按 Row 定位原树，枚举文件和历史 CI 命令，保留原有 Python、锁文件、配置和入口能力
retain 要求目标对象和源对象相同；rebuild 要求独立新提交、唯一父为 source_commit、隔离的当行检出与 target_commit 一致
逐片段核对两个静态版本、本项目锁条目、安装引用、当版标识、说明和必要的发布控制与断言
对依赖、实现、新配置语义、整树复制与未说明差异拒绝；按同期可执行命令对照基线和迁移结果
记录每条命令、环境、通过、失败、跳过、不适用及依据；待核实的必需项阻止该行
第二例按 31 条显式目标引用执行 freeze --root DIR，仅在演练目录生成独立 bundle、SHA-256 及清单草案
restore-check --root DIR --drill 在新空仓库离线恢复，逐行对照 targets.json 的标签 ID、剥离提交和唯一父
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/scripts/test_migration_history.py::test_rebuild_rejects_dependency_edit_inside_allowed_lockfile
uv run --locked --extra mcp pytest -q tests/scripts/test_migration_snapshot.py::test_drill_restore_requires_every_frozen_tag_object
uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。附测错误父提交、复用原提交、非预期功能、空测试、旧版本无 MCP、原始基线已有失败。

- [ ] **Step 5: Refactor (keep tests green)**

将年代差异写入每行检查档案。`history-check --root DIR --tag TAG` 读取在该目录登记的隔离仓库，只读核验当行。复用任务 3 的空仓库恢复和身份比较，区分演练与正式目录。再测漏掉一行、错误父链或重打同名标签均无法通过。

```bash
uv run --locked --extra mcp pytest -q tests/scripts/test_migration_snapshot.py::test_drill_restore_requires_every_frozen_tag_object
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
保留按目标 tag 的同一 concurrency group，cancel-in-progress=false。每次执行前重读目标。历史与 v0.29.0 放行条件默认拒绝，任务 17 单独验证切换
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
- Docs: `docs/designs/testings/20261227-release-history-migration.md` §§3–4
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
联结源备份、试恢复、真实固定标签安装、0.28.0 基线、已关闭的历史入口、管理员与 Owner 途径、当前保护、并发和未知对象
仅接受与合并 SHA 和目标对象匹配的真实记录，缺项时按原因拒绝。输出按服务的精确剩余集合
Release 只按旧 ID，保留 tag；每项预写后回读，同名不同 ID、超时或失败即阻止下一项和临时窗口
只有先前意图及身份明确且回读确认缺失的对象才能记完成；断点恢复先查规则再查对象，绝不重建已清理来源
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/scripts/test_migration_cleanup.py::test_one_missing_install_blocks_every_cleanup_write && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。逐例移除一行、复制另一行、换一个摘要、用演练替代、遗漏真实回归、保留在途调度、注入草稿及 Owner 失效。成功时仅给出 25/25/9 三个集合。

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
- Docs: `docs/designs/error-handlings/20261227-release-history-migration.md` §3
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
- Docs: `docs/designs/error-handlings/20261227-release-history-migration.md` §4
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
final 复查 31 行、目录、规则、发布绑定和在途操作。分别确认 0.28.0 默认安装与 main 上的 0.29.0 候选
把历史结果封存到 final，release 另存第 32 个版本结果。候选失败不修改历史结论、不触发清理
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/scripts/test_migration_cleanup.py::test_yanked_version_is_still_pending_and_stops_following_deletes && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。再测清理中断、Owner 超时、模板覆盖、镜像安装旧版本、目标缺件、清单外版本。用 `main=0.29.0` 与默认安装 `0.28.0` 的正例证明历史收尾可达。提前发布候选、默认仍旧、用主线模板验证历史安装均应失败。

- [ ] **Step 5: Refactor (keep tests green)**

`final --root DIR` 区分离线、真实和待验证结果。固定九项且无删除项目、重传旧文件或自动化网页删除功能。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 15: 统一历史对照和版本策略，保留主线版本到第二份计划

**Files:**

- Modify: `tests/docs/test_open_source_contract.py:64-80`
- Modify: `tests/docs/test_installation_contract.py:76-95`、`tests/docs/test_installation_contract.py:491-502`
- Modify: `tests/docs/test_documented_config.py` 的历史版本断言
- Docs: `README.md:8-37` 的历史迁移提示及版本边界
- Docs: `CHANGELOG.md:5-302`、`docs/public-interface.md:743-753`、`docs/site/index.html` 的历史内容
- Docs: `RELEASING.md:3-30`、`docs/maintainers/20261227-release-and-instance-rollout.md`
- Test: `tests/docs/test_installation_contract.py`

- [ ] **Step 1: Write the failing test**

在 `test_zero_series_release_surfaces_share_the_mapping` 中，从 A §1.1 独立取历史版本和边界。验证 `12.0.0 → 0.28.0` 的历史说明、迁移链接和旧版本提示。当前源码版本只跟随项目声明，不断言主线必须是历史最高版本。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/docs/test_installation_contract.py::test_zero_series_release_surfaces_share_the_mapping
```

预期失败于旧的历史标题、链接或破坏性改动升主版本的策略。

- [ ] **Step 3: Describe the minimal implementation**

```text
按映射更正历史安装门槛、旧指南入口、发行说明标题、锚点和测试。保留功能事实与原日期，线上另记重发时间
核对 7.0.0→0.18.0、8.0.0→0.21.0、9.0.0→0.22.0、10.0.0→0.23.0、10.1.0→0.24.0、11.2.0→0.27.0、12.0.0→0.28.0
保留 Unreleased。说明 0.x 功能与破坏性修改升次版本、修复升修订号。提示旧高版本用户显式切换并保留配置
把历史编号与已上线状态分开。合并后查询已验证发行，避免指引用户请求尚不存在的标签
不在本任务改主线包版本、锁中项目版本、DBLP 标识或实例语法。当前安装文件名和入口由实例任务 28 一次同步
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/docs/test_installation_contract.py::test_zero_series_release_surfaces_share_the_mapping && uv run --locked --extra mcp pytest -q tests/docs tests/unit/test_package_metadata.py && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。保留无关依赖版本、历史设计、原始 PR、已发生的日期、预发行解析用例和纯合成包示例。核对文档下载脚本仍做精确模板检查。

- [ ] **Step 5: Refactor (keep tests green)**

历史锚点沿用当版语义，避免与实例任务 24 的升级说明冲突。更新 `RELEASING.md`，指向手册并明确发布前提，保留普通发布禁止移动标签的规则。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

## 本地演练 · 任务 15 之后，任务 16 之前

**Files:**

- Modify: `scripts/release_migration/targets.json`
- Read: `scripts/release_migration/history.py`、`scripts/release_migration/snapshot.py`
- Local only: `$D/drill/targets.bundle`、`$D/drill/targets.bundle.sha256`、`$D/drill/review.json`

- [ ] 用任务 0 核实的源对象建立无共享对象库、无推送目标的隔离仓库。逐项核对 31 个源标签的完整对象 ID 和剥离提交。6 行保留原附注标签和原提交，不生成新包替代原件。
- [ ] 其余 25 行按 A §1.1 顺序在隔离仓库演练。每行只以对应源提交为父，按该年代实际存在的文件执行。较晚版本若引用更早目标，只用已经固定的提交。不要把这 25 个提交合进工作分支。

| 当版位置 | 变更限度与验证 |
|---|---|
| `pyproject.toml`、`src/agent_search_gateway/__init__.py`、`uv.lock` | 先让当版 `tests/unit/test_package_metadata.py` 的版本断言变红，只改本项目版本。比较依赖约束、锁内其他包和入口点 |
| `README.md`、`CHANGELOG.md`、`docs/public-interface.md`、`docs/site/index.html`、`config.example.toml`、`RELEASING.md` | 逐条识别安装版本、指向已映射版本的链接、说明、DBLP 标识等。保留业务、原日期和发布事实，额外的实际重发日期由 Release 记录 |
| `.github/workflows/release.yml`、`scripts/verify_release_version.py`、`scripts/verify_pypi_distributions.py` | 只做必要版本验证和发布控制，阻断该树自身自动投递。查看当版所有工作流的触发与权限，确认不会经旁路发布。缺失脚本由受审查的控制端检查 |
| `tests/docs/test_documented_config.py`、`tests/docs/test_open_source_contract.py`、`tests/docs/test_installation_contract.py`、`tests/docs/test_installation_template.py`、`tests/support/installation_smoke.py`、`tests/integration/test_installation_smoke.py` | 仅在当版存在时修正对应版本、链接、已确定的更早迁移提交及自动发布保护断言。保留功能测试和负例，不套用当前测试集 |

- [ ] 按当版 `pyproject.toml`、CI 与发布说明记录环境及可执行命令。在相同条件下对比源和目标。例如支持默认开发组的旧版执行 `uv sync --locked`、`uv run --locked pytest -q`，在空输出目录试构建 `uv build`。支持 MCP 的后期版本另跑当版锁定检查、文档与基础及 MCP 安装测试。历史代码无发布权限、真实凭据或用户配置。保留每条差异、跳过和原因。本地试包不上传。
- [ ] 核实每行唯一父、允许的差异和当版测试。只在隔离历史仓库为尚未创建的目标执行一次 `git tag -a "$TAG" "$TARGET_COMMIT" -m "agent-search-gateway $TAG"`。`TAG` 与 `TARGET_COMMIT` 分别来自当前行和已审阅的迁移提交。已存在时仅核对。登记完整附注对象、剥离提交和隔离路径，逐行从控制工作树运行下列命令。

```bash
: "${D:?set private rehearsal directory}"
: "${TAG:?select one target row}"
python -m scripts.release_migration history-check --root "$D" --tag "$TAG"
```

- [ ] 31 行全部完成后运行 `python -m scripts.release_migration freeze --root "$D"`。把经核对的清单草案中固定字段写入 `scripts/release_migration/targets.json`。核对文件中没有私有路径、凭据、变化中的执行记录或线上成功标记。单独交接清单与 bundle 摘要，在新空目录试恢复。

```bash
python -m scripts.release_migration restore-check --root "$D" --drill
uv run --locked --extra mcp pytest -q tests/scripts/test_migration_manifest.py tests/scripts/test_migration_history.py tests/scripts/test_migration_snapshot.py
```

预期 6 行原对象相同，25 个新提交各有正确的唯一父，全部对象可独立恢复。禁止通过重建同名标签修补身份冲突。常规 PR CI 只需清单及模拟仓库，实物试恢复由本地执行者留证。

### Task 16: 固定历史安装提交并拆分候选测试和正式标签测试

**Files:**

- Modify: `tests/support/installation_smoke.py:22-25`
- Modify: `tests/support/installation_smoke.py:131-163`
- Modify: `tests/integration/test_installation_smoke.py:78-122`
- Read: `tests/docs/test_installation_template.py:22-34`
- Docs: `tests/integration/README.md:90-106`
- Test: `tests/docs/test_installation_contract.py`

- [ ] **Step 1: Write the failing test**

在 `test_official_installation_pins_use_migrated_commits` 中，对照已冻结清单检查 `0.18.0` 和 `0.19.0` 及对应完整提交。移除本地历史引用并禁止网络后，静态身份和模拟下载断言仍应可执行。另换成源提交或空值，要求准确指出不符的行。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/docs/test_installation_contract.py::test_official_installation_pins_use_migrated_commits
```

预期失败于目前 _COMMITS 和所有调用点仍指向 7.0.0、7.1.0。

- [ ] **Step 3: Describe the minimal implementation**

```text
从两条冻结记录的 target_commit 更新 _COMMITS 和调用点，用独立的固定值对照清单。检查完整标签对象和剥离目标
保留 install_tag、check_tag、tag_template 的 ls-remote、direct_url.json 与 git archive 真实断言
test_candidate_ 只使用当前 dist、检出或合成的本地模板响应。test_official_ 单独负责在线标签、实际升级、卸载与真实旧模板
离线覆盖假下载、错误提交与模板。真实安装先证实下载和身份，再要求准确 ValueError("Obsolete provider settings")
缺少对象、网络异常、错包、意外配置变化均失败。收集时无网络操作，禁止抹掉或自动跳过正式用例
```

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/docs/test_installation_contract.py::test_official_installation_pins_use_migrated_commits && uv run --locked --extra mcp pytest -q tests/docs/test_installation_template.py tests/unit/test_package_metadata.py && uv run --locked --extra mcp pytest -q
```

预期定向断言和离线全套通过。离线断言与实际网络验收分开。不能把原始 `000e144c5dbc42eb74841758aede99bec900de72`、`0474d8907898eac3ae765a790ee1cac22478927e` 或未确定的 SHA 留在新固定项。

- [ ] **Step 5: Refactor (keep tests green)**

在 `tests/integration/README.md` 记录候选筛选和完整套件两条命令，和实例任务 25 共用名称。此处仅运行收集和离线验证。真实标签套件交给手册 D。

```bash
ASG_RUN_INSTALLATION_SMOKE=0 uv run --locked --extra mcp pytest --collect-only -q tests/integration/test_installation_smoke.py
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

### Task 17: 验证历史投递关闭后才能发布实例候选

**Files:**

- Modify: `.github/workflows/release.yml` 的事件校验、准备与发布依赖
- Modify: `scripts/release_migration/manifest.py`、`scripts/release_migration/cleanup.py`
- Read: `.github/workflows/ci.yml:14-198`、`.github/workflows/pages.yml:3-8`
- Test: `tests/docs/test_open_source_contract.py`、`tests/scripts/test_migration_cleanup.py`
- Docs: `docs/maintainers/repository-settings.md:85-103`、`RELEASING.md:32-77`

- [ ] **Step 1: Write the failing test**

在 `test_release_transition_starts_closed_and_separates_history_from_candidate` 中调用实际事件校验脚本。先用空的 `ASG_RELEASE_TRANSITION` 和合法的 `v0.29.0` 推送，断言没有进入写作业。下一轮再逐个加入放行、错 SHA、事件重放、历史标签走普通发布等场景。

- [ ] **Step 2: Run test to verify it fails**

```bash
uv run --locked --extra mcp pytest -q tests/docs/test_open_source_contract.py::test_release_transition_starts_closed_and_separates_history_from_candidate
```

预期失败于普通标签路径尚未绑定历史收尾后的放行状态，或无法区分同名历史调度与候选。

- [ ] **Step 3: Describe the minimal implementation**

```text
使用仓库 Actions 变量 ASG_RELEASE_TRANSITION，独立于调用者输入，按完整字符串和 40 位控制 SHA 判断
未设、错误或不匹配 → 拒绝历史 prepare/publish 和精确 v0.29.0 的 normal，删除事件始终拒绝
history:<SHA> → 只允许保护 main 上同一控制 SHA 针对 31 行执行任务 7–9。禁止 v0.29.0
关闭后 → 31 行仍不可通过普通路径发布或重放。确认无在途运行，gate 才允许评估清理
release:<SHA> → 仅 v0.29.0 的 normal 检出与该 SHA 相符时可继续。历史入口关闭
对限定路径校验受信任的调度 ref 和检查出的对象，写作业依赖已验证身份及所需的证明、审批与双端校验
其他版本保留常规校验、预发行与恢复逻辑。发布作业无仓库变量管理权限
```

维护者在手册 B、D、G 核实证据后管理变量。关闭时先停止新调度并排除待审批、排队和运行中的投递。两类限定发布在入口和每个写作业分别要求 `github.run_attempt == 1`，防止重跑旧作业复用之前的放行结果。恢复时从受保护 `main` 重新调度并复核当前阶段。历史行复用核准的 `prepare_run_id` 和摘要。候选按常规路径复核已有原件与清单，仅允许字节相同的补发。其他版本沿用常规恢复策略。

- [ ] **Step 4: Run test to verify it passes (and full suite)**

```bash
uv run --locked --extra mcp pytest -q tests/docs/test_open_source_contract.py::test_release_transition_starts_closed_and_separates_history_from_candidate
uv run --locked --extra mcp pytest -q tests/docs/test_open_source_contract.py tests/scripts/test_migration_cleanup.py tests/docs/test_installation_contract.py
uv run --locked --extra mcp pytest -q
```

预期完整状态矩阵通过。再测 `main` 推送零发布、PR 零写权限、旧工作流重试、关闭后旧目标重新调度、无效值、错误提交、部分成功、合法普通版本。断言权限和原有 `verify` 依赖未放宽。所有切换在测试中模拟。

- [ ] **Step 5: Refactor (keep tests green)**

复用现有精确匹配逻辑。删除为收尾再次编辑工作流的依赖。把版本号、运行结果与放行授权分别校验，检查说明与手册中的变量取值一致。

```bash
uv run --locked --extra mcp pytest -q
```

预期无新增失败或跳过。

## 本地验收与下一份计划

- [ ] 核实 `targets.json` 31 行完整，记录演练清单和 bundle 摘要、恢复路径、逐行测试和未验证项。检查 6 个原件、25 个单父对象、9 项旧 PyPI 白名单及两个安装固定项。
- [ ] 运行下列本地检查。对比基线失败，未解释的回归先修复。普通 CI 和本地候选检查不得依赖 `$D`、`$M`、管理员凭据或新远端标签。

```bash
uv lock --check
uv run --extra mcp ruff format --check src tests scripts
uv run --extra mcp ruff check .
uv run --extra mcp mypy src tests scripts
uv run --locked --extra mcp pytest -q
uv run --group docs --extra mcp python scripts/build_docs.py
```

- [ ] 本地提交工具、测试、工作流、冻结清单和说明。确保本项目版本仍为 `12.0.0`，旧模板与运行行为完整。此时直接在原工作树执行[实例配置计划任务 0](20261227-unified-instance-config.md)。不提中间 PR，不停下来等发布或 Owner 登录。
- [ ] 两份计划完成后，按第二份计划的联合验收结果提交一个 PR。真正的合并 SHA 在合并后取得，不能预填为工作分支 HEAD。历史标签推送、双端验证、清理以及 `0.29.0` 发布由[操作手册](../../maintainers/20261227-release-and-instance-rollout.md)统一安排。

## 覆盖复核

| 规格 | 合并前任务 | 真实证据 |
|---|---|---|
| A 交接、§1、E §1、T §§1–2.1 | 0–5、15 后的隔离演练 | 手册 A–B |
| A §§2–4、§5.1、E §2、T §2.2 | 3–10、16–17 | 手册 B–D |
| A §§5.2–6、E §§3–5、T §§3–5 | 10–17、实例任务 0、25、28 | 手册 D–G |

`Row` 的标签带 v，包版本不带 v。`gate` 只判断历史清理，`final` 封存历史结果。后续正式发布独立记录。所有实施、真实发布和清理结果均待执行。
