# 历史版本迁移与实例配置发布操作手册

**开始条件**为[历史迁移计划](../designs/plans/20261227-release-history-migration.md)和[实例配置计划](../designs/plans/20261227-unified-instance-config.md)已由同一个 PR 合入受保护的 `main`，实际合并提交的 `verify` 已通过。本文供合并后的发布执行者使用。命令使用该 PR 合入的工具与工作流。文档提交、本地演练、PR 通过或合并均不代表已获发版权限、已发布或已清理。

[版本映射与范围](../designs/architectures/20261227-release-history-migration.md) · [异常及保护恢复](../designs/error-handlings/20261227-release-history-migration.md) · [逐行验收](../designs/testings/20261227-release-history-migration.md) · [实例回归](../designs/testings/20261227-unified-instance-config.md) · [常规发布](../../RELEASING.md) · [仓库设置](repository-settings.md)

| 顺序 | 操作与责任人 | 放行证据 |
|---|---|---|
| A–B | 执行者读取现场，维护者复核合并 SHA、独立备份与演练对象 | 原始 31 行、25 个新标签对象和 6 个原件可验证，当前无冲突 |
| C–D | 维护者、Actions 逐行投递，执行者独立验收 | 两端各 31 个目标、62 个文件，真实安装与基线回归通过。停止历史调度并回读 |
| E–F | 管理员处理旧 GitHub 对象、恢复保护，Owner 处理旧 PyPI 发行 | 限定 25 个旧 Release、25 个旧标签和 9 个旧 PyPI 版本清理完毕。默认安装 `0.28.0` |
| G | 维护者按核准的合并提交发布 `0.29.0` | 第 32 个版本、两端新文件、默认安装及配置迁移验收完成 |

## 使用和续跑

- 从官方仓库核实唯一 PR 的实际合并提交，记其完整 SHA 为 `CONTROL_SHA`。可能经过 squash 或 rebase，禁止使用工作分支 HEAD 代替。控制目录使用该提交的独立干净检出。若 `main` 已前进，暂停核对工作流和变更，禁止自动改用新 HEAD。
- 仅针对 #186 合并后、首次调度前发现的 `v0.1.0` 签名来源问题，维护者已授权单独复核修复。核对修复 PR 的直接父提交为 #186 的合并提交 `8a9c177198e79d88ffc42d3930df6b4dc95971cf`，发布工作流、目标清单和应用源码不变。确认先前没有打开发布入口、推送目标或投递，且修复通过审查、合并与 `verify` 后，才以该修复的实际合并提交作为本次唯一 `CONTROL_SHA`。保留原预检目录及凭据摘要，在独立目录重新执行 A–B。禁止跨控制提交复用放行记录。
- 在 LocalHost 为该项目保留两个不受 Git 跟踪的独立目录。`D` 为开发阶段已交接的演练目录，`M` 为本次真实执行的持久目录。首次使用新目录，续跑只用原目录。验证磁盘、访问权限及备份。清单字段见历史计划的“对象与证据约定”。不上传私有备份，不把临时文件、票据、登录数据或签名链接写入仓库。
- 每个检查点按服务和精确 ID 记录执行意图、输入指纹、时间、结果、回读和下一步。出现超时、身份冲突、并发发布或返回值不明，先停止相关写入。远端事实确认后才能判断缺件。不得因历史数据已清理而重新创建旧对象。
- **恢复优先。** 每次接手先查是否遗留标签权限例外，若有立即按 E 恢复和回读。随后核对发布阶段、待审批及在途任务，确认本次授权是否仍有效。历史收尾已封存时只读复核 A–F 已完成的证据并转 G，禁止重新开启历史入口。不要用第 32 个版本上线后的状态重写历史默认安装结论。

## A · 合并身份、权限与原始备份

- [ ] 使用单次命令范围的已授权身份，保留共享默认账号。请执行者核对实际登录账号、管理员权限、默认分支、合并记录与 `verify` 的提交。确认工作树与其他发布者无冲突。以下命令在控制目录逐条执行。所有参数应来自对应的已核准记录。

```bash
repo=Dingxingdi/agent-search-gateway
: "${CONTROL_SHA:?set reviewed main commit}"
: "${D:?set private rehearsal directory}"
: "${M:?set separate private migration directory}"
git rev-parse HEAD
git worktree list --porcelain
gh api user --jq .login
gh repo view "$repo" --json nameWithOwner,defaultBranchRef,viewerPermission
gh api "repos/$repo/commits/main" --jq .sha
gh run list --repo "$repo" --workflow ci.yml --commit "$CONTROL_SHA" --json databaseId,headSha,event,status,conclusion
gh workflow view release.yml --repo "$repo" --ref main --yaml
gh run list --repo "$repo" --workflow release.yml --json databaseId,event,headSha,status,conclusion
python -m scripts.release_migration resume --root "$M"
```

- [ ] 逐项回读合并提交的必需检查、工作流内容与 Actions 许可、当前生效的分支及标签保护、继承规则、例外、`pypi` 环境及审批。核对 Trusted Publisher 绑定 `Dingxingdi/agent-search-gateway`、`release.yml`、`pypi`。仅允许通过已受审查的 Actions 和 OIDC 上传。登录角色和网络能力需要现场复核。清理时才需要 Owner 本人登录。
- [ ] 核实两端完整目录，含分页、草稿、原标签和发行 ID。记录 PyPI 项目、旧版本、文件清单和审批人。确认无未知的 `ASG_RELEASE_TRANSITION` 值或可能重放的发布。列出确切对象，不能仅凭列表第一页、命令成功或先前会话推断。
- [ ] 首次固定保护前，以本次现场复核的生效规则为准。用 `python -c 'from scripts.release_migration.ledger import rules_fingerprint; print(rules_fingerprint())'` 取得指纹，审查完整快照后登记为 `RULES_SHA256`。只在本次私有目录尚未建立日志时运行下列登记命令。已有日志时保留原基线，按 A 的恢复顺序核实。

```bash
python -c 'from pathlib import Path; import sys; from scripts.release_migration.ledger import Ledger, read_live; Ledger(Path(sys.argv[1])).pin_rules(sys.argv[2], read_live)' "$M" "${RULES_SHA256:?review original protection}"
```

- [ ] 先确认正式封存仓库含原始引用，检查无浅克隆、部分克隆、外部对象库依赖。下面的 `SOURCE_TAG` 逐一取自映射。首次执行遇缺件时在独立副本按官方来源补全。已清理的来源用先前核实过的备份，禁止修改共享分支或清理 reflog。

```bash
git rev-parse --verify "refs/tags/$SOURCE_TAG^{commit}"
git rev-list --objects --missing=print --no-object-names "refs/tags/$SOURCE_TAG"
git fsck --full --no-reflogs "refs/tags/$SOURCE_TAG"
```

预期完整源提交与对照表相符，遍历无 `?` 缺件，完整性检查通过。以下从控制目录运行。首次先快照再试恢复，续跑保留已有证据并按 `resume` 确认缺项，不覆盖早期快照。

```bash
python -m scripts.release_migration snapshot --root "$M"
python -m scripts.release_migration restore-check --root "$M"
```

- [ ] 初次应得到 31 个原始附注标签、31 个 Release、62 个原附件，以及 PyPI 9 个旧版本的 18 个文件。比较实际内容、摘要和来源。恢复到无远端、无共享对象库的独立副本后重复 Git 检查并试读附件。源备份不完整时暂停相应写入及全部清理。

## B · 恢复审查过的目标并限定历史调度

- [ ] 在控制目录用已合并的 `scripts/release_migration/targets.json` 核对演练交接时留存的摘要，执行离线恢复。按逐行差异、唯一父、标签与提交身份复查。在本轮记录中登记恢复副本的只读位置及绑定的控制提交，避免把演练成功当成真实包通过。

```bash
sha256sum "$D/drill/targets.bundle"
python -m scripts.release_migration restore-check --root "$D" --drill
```

- [ ] 复核上面输出的 `phase=drill`、`rows=31` 及 `repository`。把本次成功恢复的原样绝对路径 `$D/drill/restore-<本次编号>/repo` 记为 `RESTORED_REPO`。保留同级 `result.json`、演练清单及 bundle。不要改用原工作树、演练制作仓库、A 的临时源恢复目录或其他恢复批次。

```bash
sha256sum "$D/drill/review.json" "$D/drill/targets.bundle"
```

- [ ] 在 `$M/history.json` 登记一个 JSON 对象。字段 `repository` 取 `RESTORED_REPO`，`control_commit` 取完整的 `CONTROL_SHA`，`review_sha256`、`bundle_sha256` 分别取上面两份文件核准的原始字节摘要。续跑时核对已有登记。不要覆盖旧证据，或把 `drill` 放进正式目录。

- [ ] 对 6 行原版核对原始标签、日期、Release ID 和附件，不重建、不推送。对 25 行在隔离副本中按任务 5 复查单父、版本、锁、历史测试、旧配置和各年代真实工作流。新版实例代码不得进入旧包。确认历史树自身不会因标签推送或删除触发投递。
- 复核 `v0.1.0` 的[原始运行](https://github.com/Dingxingdi/agent-search-gateway/actions/runs/33609939987/attempts/1)。第一次尝试构建并签名，第二次完成发布。源码对应标签提交 `8d03e3894049fa7c392f999d6345db534d5c8a36`，签名工作流对应 `main` 的 `f650a4599568f274b081a3f298df79d097e05b7e`，两棵树仅发布工作流有差异。对照快照核实原 Release ID、两个附件 ID、摘要及签名。其余五行仍按各自标签与提交验签。
- [ ] 按行从冻结清单读取 `TAG`、`target_oid` 和 `target_commit`，执行以下命令。`v0.18.0` 与 `v0.19.0` 对照安装测试固定提交，`v0.28.0` 的唯一父必须为 `19d01878b82f01f9b7b0af30f4222c50a4719970`。与控制提交和 `v0.29.0` 分开核对。

- [ ] 每行首次执行时从该恢复仓库在 `$M/history/$TAG/checkout` 新建独立的干净检出。设 `TARGET_OID`、`TARGET_COMMIT` 为本行核准值。已有检出时跳过创建，继续核对。不要使用软链接或更改控制检出。以下两个命令组分别执行，失败即停止。

```bash
: "${TAG:?select one reviewed target tag}"
: "${RESTORED_REPO:?use registered restored repository}"
CHECKOUT="$M/history/$TAG/checkout"
test ! -e "$CHECKOUT" && test ! -L "$CHECKOUT" &&
  git init --template= "$CHECKOUT" &&
  git -C "$CHECKOUT" fetch --no-tags "$RESTORED_REPO" "refs/tags/$TAG:refs/tags/$TAG" &&
  git -C "$CHECKOUT" checkout --detach "refs/tags/$TAG"
```

```bash
CHECKOUT="$M/history/${TAG:?select one reviewed target tag}/checkout"
test "$(git -C "$CHECKOUT" rev-parse --verify "refs/tags/$TAG")" = "${TARGET_OID:?review tag object}" &&
  test "$(git -C "$CHECKOUT" rev-parse --verify HEAD)" = "${TARGET_COMMIT:?review commit}" &&
  python -m scripts.release_migration history-check --root "$M" --tag "$TAG"
```

仅接受返回 `phase=history` 且 `tag` 与本行相符。保留检出供后续安装验收复读。

- [ ] 确认上述检查通过并且目标没有冲突。若备份无法恢复或 ID 漂移，停止并找回原对象，禁止按名称重新生成。由获授权维护者核实本次放行范围，在仓库 Actions 设置中将 `ASG_RELEASE_TRANSITION` 设为 `history:<CONTROL_SHA>`，使用真实完整 SHA 替换占位符并回读。该值只限制阶段，不授予权限。不得覆盖其他会话的设置。此阶段 `v0.29.0` 不可发布。

## C · 每个目标只投递已封存的字节

- [ ] 核实发布环境绑定和控制提交，选择一个已核准目标。保留行绝不推标签。重建行先确认服务端无冲突、当前规则允许合法创建、历史树的发布触发已受控，再由维护者只推这一条精确新引用，回读 tag OID 和剥离提交，确认没有意外发布运行。禁止强推或推送全部标签。
- [ ] 先根据历史运行、两端精确记录、同名草稿和清单判断能否复用。两端均已匹配时直接验收。仅在需要准备时用受保护 `main` 的 `release.yml` 处理该行。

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

- [ ] 每次 GitHub 写入前核对完整标签对象和剥离提交。新建 Release 后再核对一次并重新计算缺件。保留行跳过 GitHub 发布作业，另由 `Inspect retained release catalog` 用可见草稿的身份只读核对完整目录、原 Release ID、两个附件 ID 及摘要。审批 `pypi` 前由有权查看草稿的维护者再次排除同标签草稿和并发改动。审批期间有变化或查不清则拒绝审批，从头复核。PyPI 作业只有 OIDC 权限，审批后还会重新核对公开标签、剥离提交和两包，保留行任一原 ID 改变均停止。
- [ ] 若请求结果未知，先读取在途任务、草稿、两端实际字节及摘要。部分成功只补缺件。禁止直接重跑旧写作业。需要恢复时重新核对当前阶段和审批，从受保护 `main` 重新调度并绑定已核实的准备运行和原始摘要。暂存过期时优先从已验证的端点或保全原件恢复，不能取得相同字节就暂停并报告。不要重建覆盖、强移标签、上传未核实的私有副本或换用个人凭据。
- [ ] 每个新标签从 B 恢复的精确附注对象写入。只读回查时同时核对 `refs/tags/$TAG` 和剥离目标。已存在且相同的标签不得重新推送。首次出现的发布证明、运行 ID、两包摘要和双端状态均写入本次执行记录。

- [ ] 验收前逐行将经审查的真实投递回执登记至 `$M/target/$TAG/publication.json`。该 JSON 对象仅含下表字段。若两端已齐，须找回原投递记录并复核，不可仅凭文件存在补写审批或重新投递来获取回执。

| 字段 | 核准来源 |
|---|---|
| `tag`、`control_sha`、`manifest_sha256` | 本行 `TAG`、`CONTROL_SHA` 与已存档准备清单摘要，核对投递运行中 `Verified history` 步骤所列的标签、准备运行 ID 和摘要 |
| `publish_run_id`、`approval` | 成功的 `publish-history` 运行 ID 十进制字符串，与准备的 `RUN_ID` 不同。核对受保护 `main`、首次尝试、作业结果和真实环境审批后才登记 `approved` |
| `release_id`、`name`、`published_at`、`body_sha256` | GitHub 公开 Release 的数字 ID、原样标题、实际发布时间及说明正文的 UTF-8 字节 SHA-256，不额外补换行。保留行与 A 的原始快照完全相同。重建行应为新 ID、标题等于 `TAG`、正文非空、重发时间晚于原发行日期 |

### C.1 · 暂存过期且两端都缺件时恢复重建包

仅适用于已合并、已获授权的 `rebuild` 行。例如只传成 wheel，准备运行的两份 Actions 制品均已过期或不再列出，不能从任一端读回完整两包。保留行始终从原 Release 恢复。仍有可用制品时按 C 的正常路径处理。以下操作不得在本地演练阶段执行。

1. 再次排除待回查写入和草稿，确认两端现有文件均与原始清单相符。重跑 C 的只读 `archive-run` 验证已存档的原件、签名和原始清单摘要。到同一次成功准备运行的 `History receipt` 核实 `Verified pair` 的 ID 与摘要，`Recovery blobs` 的两个完整 Git 对象 ID 必须与下列只读计算结果逐个相同，顺序为 wheel、sdist。任一证据缺失、过期不可查或不一致就停止。

   ```bash
   git hash-object --no-filters -- \
     "$M/target/$TAG/dist/agent_search_gateway-${TAG#v}-py3-none-any.whl" \
     "$M/target/$TAG/dist/agent_search_gateway-${TAG#v}.tar.gz"
   ```

2. 仅在维护者明确批准这两个文件的原始字节可立即公开后，才可由获授权维护者单独使用官方仓库 `Dingxingdi/agent-search-gateway` 的 Git Blobs 接口逐件创建对应的无引用对象（`POST /repos/Dingxingdi/agent-search-gateway/git/blobs`）。只提交上一步逐个核实的两个发行文件的内容，核对返回的 `sha` 与回执一致。不得上传私有备份、目录、清单、签名、其他文件或凭据，不能创建树、提交或引用。无引用对象也可能长期公开，不能依赖自动清除。工作流不会代为写入。无法确认授权、对象可取性或原始字节时停止。
3. 只在 C 的同一次获准投递命令末尾附加 `-f recover_archive=true`，保留原 `RUN_ID`、`TAG`、`MANIFEST_SHA256` 和受保护的 `main`。这是一次新调度。只读作业从原回执取两个对象 ID，限定同仓库 GET，复算 Git ID、文件长度、SHA-256、包内元数据、签名来源和完整准备清单。检查通过后仍走 C 的双端核对、只补缺件和审批。无法取回匹配文件就暂停，不接受任意 URL、外部仓库或替代 ID。

## D · 清理前的真实安装与基线回归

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
- [ ] 在 `CONTROL_SHA` 的干净检出中确认已具备两个安装固定项所需的 Git 对象，并核实与真实远端标签一致。为 `git archive` 补全对象只能在独立检出执行。使用本次任务独占的空构建目录。重跑控制提交的门槛及**不带筛选**的联网安装。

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

```bash
ASG_RUN_INSTALLATION_SMOKE=1 WEB_SEARCH_RUN_INTEGRATION=0 uv run --locked --extra mcp pytest -v -rs tests/integration/test_installation_smoke.py --junitxml="$M/installation.xml"
```

- [ ] 逐项检查候选 wheel、sdist、checkout、基础和 MCP 安装、升级、卸载和配置保留。对 `v0.18.0` 与 `v0.19.0` 验证标签、实际提交、`direct_url.json`、模板来源及字节。确认旧格式确因预期格式错误被拒绝。网络失败、缺对象、错误内容或必需项跳过都阻断放行。
- [ ] 在真实 `v0.28.0` 的独立检出使用当版依赖和模板，重放[实例任务 0](../designs/plans/20261227-unified-instance-config.md)保存的旧行为观察和测试。与原提交、演练记录、候选配置逐项比较启用状态、用途、顺序、选项、引用和调用序列。新字段、版本标识、默认开关等预期差异单列。无法解释的差异阻止清理和正式发布。
- [ ] 每个平台必须有 31 个精确目标、62 个实际文件，共 62 对摘要一致，6 个保留对象未变。封存安装和回归记录。停止调度并核实没有待审批、排队或执行中的发布。维护者清除本轮 `history:<CONTROL_SHA>` 设置并回读，再核对没有遗留运行。入口默认关闭，不修改工作流。现场中断也要核实关闭情况，之后仅按仍需补件的精确目标恢复。
- [ ] 此时通知 PyPI Owner 本人登录[发行管理页](https://pypi.org/manage/project/agent-search-gateway/releases/)并完成网站要求的二次验证。若本会话没有可交互管理页，交给本人 F 的精确清单，逐项回读。不得收集口令、验证码、Cookie 或令牌。

### D.1 · 登记放行证据

- [ ] 在真实 `v0.28.0` 的独立检出中运行下列命令。将任务 0 在演练恢复检出中跑同一套用例时留存的 JUnit 文件另存为 `$M/drill.xml`。如当时没有保留 XML，在已核实的演练恢复检出中单独补跑，输出到 `$M/drill.xml`。两次均须使用独立空输出位置，不覆盖以前的记录。保存旧配置观察与逐项差异。

```bash
WEB_SEARCH_RUN_INTEGRATION=0 ASG_RUN_INSTALLATION_SMOKE=0 uv run --locked --extra mcp pytest -q tests/unit/test_instance_order.py tests/acceptance/test_unified_search.py tests/acceptance/test_instance_fetch.py tests/acceptance/test_llm_provider_failover.py tests/status --junitxml="$M/baseline.xml"
```

- [ ] 回到控制检出。以下记录由执行者逐项审查后以 JSON 对象存放在 `$M`，文件摘要用 `sha256sum` 取得。不要只填写成功标记。保留原始运行、差异记录和核准依据。执行者须复核报告产生时的身份及命令，工具会验证文件摘要、用例和目标绑定。

| 文件 | 审查后登记的字段 |
|---|---|
| `baseline.json` | `phase` 为 `target`，`control_sha` 为合并提交，`row` 是冻结清单中 `v0.28.0` 的完整行。用 `drill_sha256`、`live_sha256` 分别登记 `drill.xml` 和 `baseline.xml` 的摘要。将旧行为对比的 `order`、`options`、`references`、`search`、`fetch`、`processing`、`failover`、`status`、`candidate` 逐项写入 `comparisons` 对象。全部为 `passed` 且 `unexpected` 为空数组才通过 |
| `gate.json` | `phase` 为 `target`，`control_sha` 为合并提交，`verify_run_id` 为该提交上 `ci.yml` 的成功 push 运行 ID 字符串。质量门槛均通过后写 `quality` 为 `passed`。用 `installation_sha256` 和 `baseline_sha256` 登记 `installation.xml` 和 `baseline.json` 的摘要。`pins` 为安装测试实测的 `v0.18.0`、`v0.19.0` 到各自 `[附注标签 OID, 剥离提交]` 的映射 |
| `owner.json` | 仅本人确认后登记，`project` 为 `agent-search-gateway`，`role` 为 `Owner`，`control_sha` 为合并提交。`publisher` 为回读的 `["Dingxingdi/agent-search-gateway", "release.yml", "pypi"]`。`verified_at`、`expires_at` 分别为带时区的 ISO 8601 确认时间和本次有效期截止时间。提前失效立即停止，撤回本次确认并重新核实。文件只记录人工核实结果，不能用来登录 |

```bash
python -m scripts.release_migration gate --root "$M"
```

确认仓库变量 `ASG_RELEASE_TRANSITION` 已移除，排队、待审批和执行中的发布均为零。工具复查 A 的保护基线与备份、B 的登记和检出、C 的回执、D 的全部验收与本节文件。缺少本人确认或其他证据时返回 `blocked`，按 `next_step` 查明原因。只有 `status=verified` 才按 `next_step` 处理 `remaining` 中的精确清单，依次为 `release`、`git`、`pypi`。任一未知或并发变更均暂停。

## E · 旧 GitHub Release 与旧标签窗口

- [ ] **打开窗口之前。** 双方确认现场可操作，重新试读备份并验证独立恢复能力、保护范围可表达且无并发写入。再次运行 `python -m scripts.release_migration gate --root "$M"`，预期清理集合严格等于未完成白名单。先按 25 行旧 Release ID 和 tag 名逐一核实原提交、说明及附件，执行仅删除该 Release 的操作并逐次回读，保留原标签。任何失败或未知均停在此处。

  每次选择一个经复核的旧 `RELEASE_ID`，在控制目录打开 Python 交互会话（先导出本次 `M` 和 `RELEASE_ID`），执行下列代码。只有出现指定 ID 的提示后管理员才可在另一界面操作。工具先落盘意图，接收回车后按 ID 和标签回读。中止、失败、超时或状态不明都先重新运行 `gate`。不要重复删除或跳过待核项。

  ```python
  import os
  from pathlib import Path
  from scripts.release_migration.cleanup import issue_release
  from scripts.release_migration.snapshot import Remote

  def confirm(number):
      input(f"管理员仅处理 Release ID {number}，保留标签。操作完成后按回车回读。")

  issue_release(Path(os.environ["M"]), os.environ["RELEASE_ID"], confirm, remote=Remote())
  ```

- [ ] **进入窗口。** 再次获取最新规则指纹和有效范围，核对此时所有旧 Release 已处理、目标完整。安排独立值守的管理员或已验证的独立恢复服务持有原快照和精确逆变更，能发现执行者中断或失联。确认其已就绪后写入待恢复标记。仅临时允许管理员删除这 25 个旧标签中未完成的精确子集。保留所有创建、更新、分支和其他标签限制。若平台无法表达该范围，保留标签并报告。禁止停用整个规则集或放宽主体。
- [ ] **回读后再删除。** 比对实际生效规则，逐个复核原始 tag OID 和源提交，只删除本项。禁止批量匹配。第一处状态未知、并发变化、ID 不符、失败、超时或取消均停止。窗口里不做任何认证等待、构建、外部重试或 PyPI 操作。
- [ ] **立即恢复。** 最后一项完成或中断后第一件事是恢复原保护。主执行者意外退出由独立恢复者接管。回读原范围、操作限制、例外主体和启用状态。恢复超时先查实际状态，若已恢复就不重复写。保留其他维护者独立变化，遇到不能安全合并的冲突或无法证实恢复时立刻向管理员报告规则、最后步骤及剩余风险，暂停其他写入。
- [ ] **窗口结束后。** 记录恢复确认时间。核对 25 个旧标签消失、6 个原件及所有目标未变化，无意外重发、其他分支和标签未动。部分成功时按先前意图和回读核对剩余项，再按手册 A 的恢复步骤续跑。禁止把本地清单、退出码或请求已发送当成远端完成。

### E.1 · 受监督的标签操作与恢复

- [ ] 按[保护窗口与续跑](../designs/error-handlings/20261227-release-history-migration.md#32-最小权限窗口)执行。在窗口前核实管理员和独立恢复者的身份、权限及管理员角色 ID。由现场提供受审查的 `protection.Operator`、可独立启动的 `protection.Recovery` 和管理员单项回调。仓库不提供线上授权或删除客户端。缺任一项，或无法以版本条件限制授权、撤销及单项请求时，保留标签并暂停。
- [ ] 在经核准、具有进程启动保护的现场程序中调用 `cleanup.issue_tags(Path(M), operator, recovery, request, remote=Remote())`。其中 `M` 是正式目录绝对路径，`request(item, change)` 须在本次有效窗口内按原标签对象与剥离提交有条件地处理单项。拒绝超时、已关闭或保护不符的请求。仅确认本项受理时返回 `True`，不得自动重试。
- [ ] 在 `$M/rules/<run>/` 复核 `intent.json`、`ready.json`、`armed.json`、`effective.json` 和 `restored.json`。独立值守方监看 `alert.json`，出现告警立即接管。以 `events.jsonl` 绑定的 `<run>:<seal>` 对照本次方案。若恢复缺证，先由管理员恢复并回读。独立恢复者可在原方案和就绪记录完整时用 `protection.review_recovery(directory, seal, recovery)` 补核，其中 `directory` 为该窗口目录的 `Path`，此调用不执行撤销。
- [ ] 保护已经回读确认后，在控制目录持久化本次核对，再检查剩余集合。若同名原件仍在，只有管理员核实前次确实失败、无在途写入且原身份未变后，才可按[续跑规则](../designs/error-handlings/20261227-release-history-migration.md#33-续跑)逐项提供 `retry_idle` 并重新审批窗口。无依据的缺失和同名重建均暂停。

```bash
python -c 'from pathlib import Path; import sys; from scripts.release_migration.ledger import Ledger, read_live; Ledger(Path(sys.argv[1])).resume(read_live, record=True)' "$M"
python -m scripts.release_migration gate --root "$M"
```

## F · Owner 清理与历史版本验收

- [ ] 仅在保护恢复已证实、GitHub 旧对象清理完整、目标再核通过后，由 Owner 在 [项目发行管理页](https://pypi.org/manage/project/agent-search-gateway/releases/) 逐项核对项目、旧版本及原两包摘要，再删除单个旧发行。保留项目、名称、所有权、发布者与全部目标。不可逆删除没有重新上传同名文件的保证。
- [ ] 按 `gate` 返回的 `remaining.pypi` 第一项设 `VERSION`（无 `v` 前缀），每次只核对当前版本。先运行以下命令预写意图。仅在输出 `manual-review` 且 Owner 已核准本项时，才可由本人在管理页人工处理。命令不会发送删除请求。

```bash
: "${VERSION:?select the first remaining old PyPI version}"
python -m scripts.release_migration pypi-review --root "$M" --version "$VERSION"
```

- [ ] 仅当 Owner 在管理页回读同一版本确已消失时执行下列命令。预期公开索引也已移除，输出 `verified` 并留下 `$M/owner-$VERSION.json`。随后重跑 `gate` 再选择下一项。仅撤回用 `--owner-status yanked`，无法确定用 `--owner-status unknown`，均暂停。中断后按 D.1 核实本人确认有效。只有证实前次未执行、无在途请求且仍是原件时，才可改用 `--owner-status unchanged` 调出原清单。不得凭 `resume` 代替 Owner 的回读。

```bash
python -m scripts.release_migration pypi-review --root "$M" --version "$VERSION" --owner-status absent
```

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
- [ ] 在每个全新隔离环境分别验证无版本约束的基础版和 MCP 版。再以原备份的 `12.0.0` 创建隔离旧安装，在配置和结果中写测试标记，验证显式切换后标记仍在。`OLD_WHEEL` 来自已核验的旧备份。`HISTORY_028` 指向已核对剥离提交的 `v0.28.0` 独立检出，使用当版测试，禁止运行 `main` 的新实例模板检查旧包。每个命令组均沿用 D 的环境隔离要求。

```bash
uv tool install agent-search-gateway
agent-search-gateway --version
asg --version
asg --help
```

```bash
uv tool install 'agent-search-gateway[mcp]'
agent-search-gateway-mcp --help
"$UV_TOOL_DIR/agent-search-gateway/bin/python" "$HISTORY_028/tests/mcp/wheel_smoke.py" --mode mcp --bin-dir "$UV_TOOL_BIN_DIR"
```

```bash
uv tool install "$OLD_WHEEL"
uv tool install --force 'agent-search-gateway==0.28.0'
asg --version
```

- [ ] 预期两个 CLI 入口均为 `0.28.0`，MCP 能启动，运行时、README、版本匹配下载和配置模板均对应 `v0.28.0`。另用带 MCP 的旧安装验证 `uv tool install --force 'agent-search-gateway[mcp]==0.28.0'`。核实本地标记与结果文件保留。默认仍旧时查索引、镜像、缓存与约束，禁止扩大删除。
- [ ] 回到控制目录复核 D.1 的发布绑定和本人确认仍然有效。重跑 `gate`，确认三个剩余集合均为空且 `next_step=final`，再核对 `main` 的源码版本仍为 `0.29.0`，历史投递已关闭。对 31 个目标版本复查两端所有字节、证明、保护、旧项缺失和未影响对象，单列默认安装与旧基线回归记录。

```bash
python -m scripts.release_migration final --root "$M"
```

首次收尾会独立复测两种默认安装、从原备份显式切换及配置和结果标记。仅接受 `phase=final`、`status=verified`、`default=0.28.0`。演练的 `offline` 和证据不足的 `pending` 均不放行。复读已封存文件只核对历史结论。核实 `$M/final.json` 中的控制 SHA、规则恢复时间、31 行实测、受影响对象和待办。证据应在正式标签出现**之前**生成。不得通过提前发布 `0.29.0` 掩盖默认解析错误，也不需要修改主线或追加收尾 PR。

## G · 正式发布并独立验收 0.29.0

**进入条件**为 A–F 已核实、历史结果已封存、真实 `0.28.0` 旧行为回归通过、主线候选的功能和安装验证没有未解决的发布阻塞。有缺口则保留当前历史版本，暂缓打标签。

1. 核对 `CONTROL_SHA`、合并后的 `verify`、当前 `main`、两个版本声明、本项目锁条目、DBLP 标识、公开示例、变更说明及发布工作流。核实 `pypi` 保护与 OIDC、两端同名记录、草稿和运行状态。若已部分发布，直接进入恢复核对，不再创建标签。
2. 由获授权维护者把本次 `ASG_RELEASE_TRANSITION` 设置为 `release:<CONTROL_SHA>` 并回读。该值不允许任何历史投递。只在尚无同名对象、身份一致且已获发布授权时，按 `RELEASING.md` 为**已核准的控制提交**创建附注标签 `v0.29.0`，仅推送这一条引用。该推送走常规发布路径，不再并发手动调度。保留标签对象 ID、剥离提交、事件和运行 ID。
3. 复查 GitHub Release 的公开可见性、说明、来源证明和两个附件。独立下载 PyPI 精确版本的 wheel 与 sdist，逐个比对包内身份、字节数、SHA-256 和原构建清单。排除未结束的写任务，清除本轮放行并回读。关闭或发生中断时都要记录阶段、结果和遗留项。
4. 在四个全新环境中分别运行下列安装命令。每次按 D 的安装矩阵检查实际路径、两个 CLI 入口、帮助、MCP 基础入口或工具发现，并核对实际安装版本。另对新发的两个文件做独立隔离安装。

```bash
uv tool install 'agent-search-gateway==0.29.0'
uv tool install 'agent-search-gateway[mcp]==0.29.0'
uv tool install agent-search-gateway
uv tool install 'agent-search-gateway[mcp]'
```

5. 预期精确安装及默认安装均为 `0.29.0`。从匹配标签实际取得模板，二次运行保留用户修改。按实例计划任务 24 以隔离副本做手动迁移，尤其验证省略 `enabled` 的旧行。运行 `asg doctor`，核对守护进程、CLI 和两种 MCP 入口的 Status，验证旧安装与旧配置可以成对恢复。
6. 在控制检出核实本轮放行已移除，按[正式发布独立验收](../designs/error-handlings/20261227-release-history-migration.md#g-的独立验收)将实际运行、公开发行和配置迁移结果登记至 `$M/release-review.json`。保留原始依据。该 JSON 对象字段如下。

| 字段 | 审核依据 |
|---|---|
| `phase`、`tag`、`control_sha`、`tag_oid` | `release`、`v0.29.0`、实际合并 SHA、完整附注标签对象 ID |
| `publish_run_id`、`publisher` | 成功投递运行的十进制 ID 字符串与回读的 `["Dingxingdi/agent-search-gateway", "release.yml", "pypi"]`。核实正常推送或按下文从受保护 `main` 补发的首次尝试 |
| `release_id`、`body_sha256` | 公开 Release 数字 ID、说明原始 UTF-8 字节的 SHA-256，不补换行。核实发布时间晚于历史封存，标题等于正式标签 |
| `dist`、`final_sha256` | 从原构建清单取得两个文件名到各自 SHA-256 小写十六进制值的映射，另记 `sha256sum "$M/final.json"` 的摘要 |
| `checks` | G 的实测结果对象，逐项记录 `migration`、`omitted_enabled`、`doctor`、`daemon`、`cli`、`mcp_stdio`、`mcp_http`、`rollback`。全部为 `passed` 才能放行 |

```bash
python -m scripts.release_migration release --root "$M"
```

7. 首次验收独立复测精确版本、两个文件和两种默认安装，保存 `$M/release-*/` 下各次下载与证明。只有 `phase=release`、`status=verified`、`default=0.29.0` 才接受另行封存的 `$M/release.json`。若为 `pending`，按下文续跑，不改写 `final.json`。复查两端 32 个目标版本，原 31 行的标签与文件摘要保持不变。保存独立 `release` 记录。向所有者交付两次默认安装结果、31 行对照、正式发布的两个包及其摘要、运行和来源证明、保护恢复时间、开关关闭记录与剩余问题。仅清理本次明确创建的临时资源，长期备份和审计证据保留在 LocalHost。

**中断与续跑。** 遇到权限不足、SHA 不符、网络超时或部分成功时，停止新增写入，核对两端与在途运行，关闭本次放行并回读。恢复时先核对同一合并提交和已发布字节，重新授权对应阶段。限定路径不直接重跑旧写作业。若需补发 `0.29.0`，从受保护 `main` 针对已存在的精确标签发起新的常规调度，工作流先核对所有成功构建的回执是否一致，再从新到旧查找尚未过期的 `distributions`，按运行 ID 和产物 ID 取回。重新核对两个文件和原始清单摘要后才可补缺。候选产物申请保留 30 天，实际期限受仓库限制。已有成功构建但没有可用副本，或清单不完整、内容不一致时，暂停并报告。禁止移动标签、覆盖冲突资产、扩大清理或重复执行 E–F。
