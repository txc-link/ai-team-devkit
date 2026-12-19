# ai-team-devkit (v2.0.0)

> **Dual-Forge（GitHub Actions + GitLab CI）+ Multica + T3 Code / Codex / Antigravity / Orca / Claude / Cursor + MetaMCP + Shrink-Only Mechanical Gates + Deterministic Blueprints**
> 纯 Python >= 3.11 标准库，**零三方运行时依赖、零内网/公司硬编码**。

## v2.0 核心能力总览

1. **一键初始化任意仓库（`ai-devkit init --forge {gitlab,github,dual}`）**
   - 自动生成 `.ai-devkit.yml`（Schema v2）、`AGENTS.md`（<=120L）、AAIF 标准 Skills（`.agents/skills/`）、`.github/`（Workflows、标签 SSOT、CODEOWNERS、PR/Issue 模板）与/或 `.gitlab/`（`GIT_DEPTH: "0"`、表格图例 MR 模板）。
2. **双 Forge 抽象与统一风险分级 SSOT（`ai_devkit/forge/` + `ai_devkit/tier_policy.py`）**
   - 自动识别 GitHub Actions / GitLab CI 环境与 `origin` 远端。
   - 风险定级防模板占位符/未勾选复选框误触发 Tier-3 自毒。
3. **并发加固机械门禁引擎（`ai-devkit gates --format agent`）**
   - 多线程并发执行（`gates.workers`）+ 可配置 `gates.custom_gates` 插件钩子。
   - `anti_cheat` 与 `mr_hygiene` 支持双 Forge 浅克隆 fail-closed、拓扑排除已合入 `origin/main` 祖先、防 `--ours` 回退基线、`ai/*` 严格缩减基线放行。
4. **双轨分级合并队列、冲突哨兵与热点重叠预警（`ai-devkit ci ...`）**
   - `merge-queue --forge auto`：GitLab CE 与 GitHub PR 串行合并队列（非 Bot 角色 SoD 校验、空成员 fail-closed、`merge_method` 自动识别、预变基防队头阻塞、GitHub Slash 命令 `/enqueue` `/rebase` `/approve-tier3` `/fix-review` `/fix-conflict`）。
   - `conflict-fast-fail`：Stage-1 `<3s` `git merge-tree --write-tree` 冲突短路。
   - `health-radar`：冲突诊断、叠层目标分支防漏出预警、6 态 Multica 同步。
   - `overlap-notify`：跨 PR/MR 双向热点文件重叠预警与 `mr:overlap` 自动贴标。
5. **两段式 AI 评审、防篡改复用、故障诊断与增量依赖缓存**
   - `mr-review`：两段式大上下文风险分诊、小/中 PR 动态无截断全量源码上下文注入、配置驱动 `review.domain_contracts`、双 Forge 行内 P1 评论与 Artifact 输出。
   - `rebase-reuse`：基于 `git patch-id --stable` 与可信 CI Artifact 的跨变基/跨领域零重叠复用。
   - `fix-dispatch` & `diagnose`：`ai:fix-*` 派单器（含 24h 熔断器、人类分支伴随 Draft 保护、Multica/Issue 回退）与日志脱敏中文排障。
   - `dep-cache`：镜像感知、Lockfile SHA-256 增量 Node（`symlink` / `hardlink`）与 Python venv 缓存。
   - `northstar`：双 Forge 北极星周报 + 真实 KPI #3（AI 评审采纳率 / 误报热点）+ 可选 GitHub Issue 自动沉淀。
6. **本地飞行雷达、GitHub 运维与 Multica 知识库镜像**
   - `radar`（`status` / `enqueue` / `rebase` / `overlaps` / `gc` / `banner`）：4 分区多 Worktree 雷达与 60s 共享缓存横幅。
   - `github`（`bootstrap` / `runner-setup`）：声明式标签初始化、安全仓设置、Runner 巡检与 `AI_DEVKIT_CI_RUNNER` 一键切换。
   - `kb-sync`（`sync-git` / `publish-report`）：配置驱动 Git -> Multica 知识库单向镜像。
   - `blueprint` / `dispatch` / `wip-sync` / `hooks`：双 Forge 确定性蓝图流水线与多 Harness WIP 镜像。

## 3 分钟快速上手

```bash
pip install -e .
ai-devkit --version          # 2.0.0

# 初始化 GitHub 或双轨仓库
ai-devkit init --name my-service --slug org/my-service --forge dual

# 运行并发机械门禁与入职体检
ai-devkit gates --format agent
ai-devkit onboard --skip-gates

# 本地多 Worktree 飞行雷达
ai-devkit radar status
ai-devkit radar overlaps
```

更多文档：[架构设计](docs/ARCHITECTURE.md) · [GitHub 平台配置](docs/GITHUB_SETUP.md) · [GitLab CI 配置](docs/GITLAB_CI_SETUP.md) · [Multica + T3 Code 指南](docs/MULTICA_T3_GUIDE.md)
