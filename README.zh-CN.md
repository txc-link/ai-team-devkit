# ai-team-devkit

> 零三方依赖、纯 Python 标准库的可信 AI 研发协作控制面，原生支持 **GitHub Actions** 与 **GitLab CI**。

[![Release](https://img.shields.io/badge/release-v2.5.1-blue.svg)](https://github.com/txc-link/ai-team-devkit/releases)
[![Python](https://img.shields.io/badge/python-%3E%3D3.11-3776AB.svg)](https://www.python.org/)
[![Dependencies](https://img.shields.io/badge/dependencies-0%20third--party%20%28pure%20stdlib%29-brightgreen.svg)](pyproject.toml)
[![Forges](https://img.shields.io/badge/forges-GitHub%20Actions%20%7C%20GitLab%20CI-181717.svg)](#核心能力v251)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

[English](README.md) | **简体中文** · [路线图](ROADMAP.zh-CN.md) · [架构设计](docs/ARCHITECTURE.md) · [版本发布](https://github.com/txc-link/ai-team-devkit/releases)

---

## 为什么需要 AI Team DevKit？

AI 编程 Agent 能大幅提升代码产出速度，但合入共享仓库时，团队几乎都会遇到四类典型风险：

- **作弊过检与测试弱化（Reward Hacking）**：Agent 为让 CI 变绿，删除断言、添加 `@skip` 标记或膨胀只缩不涨基线。
- **自批自合与橡皮图章**：同厂商模型或 PR 作者在没有提交级密码学绑定的情况下自行批准变更。
- **合并队列阻塞与变基空耗**：重复跑全量 CI、冲突滞后暴露、默认分支红灯后仍持续合入。
- **工具链碎片化**：GitHub、GitLab、Claude Code、Codex、Cursor、T3 Code 与云端沙盒之间的 Skills、模板、Worktree 和 CI 工作流各行其是。

> **核心铁律：** 编排器只负责调度执行，**只有 Forge 侧签名且可复验的确定性证据**才决定合入资格。

**核心设计不变量：**
- **纯 Python >= 3.11 标准库**（[pyproject.toml](pyproject.toml) 中 `dependencies = []`，零三方运行时依赖）。
- **无厂商绑定**：可独立运行在 GitHub Actions 或 GitLab CI 上，Multica 与 Rancher IaC 均为可选增强。
- **默认 Fail-Closed**：缺少 Base SHA、浅克隆、非法 Trailer 或基线篡改一律阻断，绝不静默放行。
- **零内部硬编码**：仓库标识、Runner、领域契约与镜像规则全部收敛在 `.ai-devkit.yml` 与环境变量中。

---

## 架构总览

```text
┌────────────────────────────────────────────────────────────────────────────┐
│ Layer 1 · 不可篡改裁判与事实源 (ai-team-devkit · Git / CI · 纯标准库)      │
│  • 只缩不涨门禁: anti_cheat, test_integrity, diff_coverage, allowed_paths, │
│    two_team_sod, file_sizes, py_cycles, py_undefined_symbols,              │
│    module_boundaries, evolution_sync, repo_hygiene                         │
│  • 风险分级 SSOT (tier_policy) + 串行合并队列 (mq_policy / mq_safety)      │
│  • 评审驾驶舱 v2 + 北极星 7 日逃逸率 + radar_daemon                        │
└────────────────────────────────────┬───────────────────────────────────────┘
                                     │ devkit.event/v1 & devkit.task/v1 (JSON)
                                     ▼
┌────────────────────────────────────────────────────────────────────────────┐
│ Layer 2 · 多 Harness 开发体验与可插拔编排协议层                            │
│  • 本地飞行雷达、AAIF Skills 镜像 (.agents/skills/)、MetaMCP 环境变量同步   │
│  • 确定性蓝图流水线 + 演化账本 (AGENTS.md <-> ledger.jsonl)                │
│  • 下一阶段 (v2.6.0): orchestration/ SPI (Multica / GH Workflows / Webhook)│
└────────────────────────────────────┬───────────────────────────────────────┘
                                     │ REST / Slash 命令 / Git Ref CAS
                                     ▼
┌────────────────────────────────────────────────────────────────────────────┐
│ Layer 3 · 执行环境与人类驾驶舱（可选）                                     │
│  • 本地 Harness: T3 Code, Codex, Claude Code, Cursor, Orca, AGY            │
│  • CI Runner: GitHub Actions, GitLab CI, 自建 ARC ScaleSets                │
│  • 可选 Multica 控制面 + 脱敏 Rancher IaC 模板 (deploy/rancher/)           │
└────────────────────────────────────────────────────────────────────────────┘
```

---

## 渐进式接入档位（`L2` → `L4`）

通过 `ai-devkit init --profile <level>` 按需启用，并用 `ai-devkit onboard --target-level <level>` 校验达标状态。

| 档位 | 定位 | 默认启用能力 |
| :--- | :--- | :--- |
| `l2` | **基础机械护栏** | 只缩不涨机械门禁、风险分级 SSOT、PR/MR 模板、AAIF Skills 与手动合并队列入队（`--profile l2`）。 |
| `l3-lite` | **可信双团队审阅** | 启用 `require_two_team_review`、`require_reviewed_sha`、锁版 CI loader（`tools/ci/_devkit_loader.py`）与轻量 `pr-hygiene.yml`（`--profile l3-lite`）。 |
| `l3-full` *（别名 `--l3`）* | **自治 Tier-2 L3** | 启用 `strict_reviewer_identity`、`auto_tier2_two_team`、`require_test_integrity`、`two-team-review.yml` 与独立 Reviewer Bot HMAC 验签（`--profile l3-full`）。 |
| `l4-multica` | **自治工厂预览版** | 启用 `require_allowed_paths`、Multica 控制面就绪检查与 `multica-triage-relay.yml`（`--profile l4-multica`）。 |

---

## 核心能力（`v2.5.1`）

### 1. 只缩不涨机械门禁（`ai-devkit gates`）
- **9 道内置门禁**（默认启用 8 道：`file_sizes`、`repo_hygiene`、`py_undefined_symbols`、`py_cycles`、`module_boundaries`、`evolution_sync`、`anti_cheat`、`mr_hygiene`；可选 `filenames`）及 `gates.custom_gates` 子进程插件。
- **并发执行与 Agent 可修复输出**：基于 `ThreadPoolExecutor` 并发运行（`--workers`），通过 `--format agent` 输出结构化 `[AGENT_REPAIR]` 修复提示。
- **防作弊与测试完整性棘轮**：拦截基线膨胀、`--ours` 冲突解算回退基线、浅克隆缺 Base SHA、`ai/*` 分支越权改门禁/CI/配置、无理由 `@skip` 或净断言减少，并支持纯标准库 diff 级行覆盖率阈值（`min_diff_coverage_pct`）。
- **`Allowed-Paths` 越界护栏**：校验 PR/MR 正文或 `.agent-state/handoff.json` 声明的改动路径边界。
- **CI Loader 硬锁**：`loader_guard.py` 在 `CI`、`GITHUB_ACTIONS` 或 `GITLAB_CI` 环境下严禁 `AI_DEVKIT_ALLOW_DEV_VERSION` 绕过。

### 2. 原生异构双团队职责分离（SoD）与独立 Reviewer Bot
- **跨厂商模型家族互斥**：对比 Git 提交 Trailer `AI-Author-Model:` 与审阅者家族（覆盖 `anthropic`、`openai`、`google`、`deepseek`、`qwen`、`glm`、`meta`、`mistral`、`human`）。
- **提交级密码学绑定**：通过 `Reviewed-SHA` 或变基不变的 `Reviewed-Patch-ID`（`git patch-id --stable`）锁定审批证据。
- **独立 Reviewer Bot 标准套件**：`ai-devkit github reviewer-app-manifest` 输出最小权限 App 清单，`ai-devkit ci submit-bot-review` 支持以独立身份及可选 HMAC-SHA256 签名提交审批，杜绝自批逃逸。

### 3. 双 Forge 分级串行合并队列与熔断保护
- **统一 GitHub Actions + GitLab CI 抽象**（`ai_devkit/forge/`）与单一风险分级真源（`ai_devkit/tier_policy.py`）：
  - **Tier-1**（文档/测试/模板）：CI 绿灯、无未解决线程且 AI 评审 `0 P1` 自动入队。
  - **Tier-2**（常规业务/运行时变更）：默认人工入队；开启 `auto_tier2_two_team: true` 后，满足跨厂商 `APPROVE` 与全绿条件可自动串行变基合入。
  - **Tier-3**（数据库迁移、认证/OIDC/Session、CI 工作流、门禁、发布配置）：**始终硬阻断**自动合入，强制要求 Maintainer `tier3:approved`（`/approve-tier3`）、回滚方案与反向自检题。
- **安全与流控**：默认分支红灯冻结（`mq_freeze_on_main_red`）、全局急停（`AI_DEVKIT_MQ_PAUSE=1`）、`ci:hotfix`/`revert` 逃生通道、非 Bot 角色校验，以及 GitHub PR Slash 命令（`/enqueue`、`/rebase`、`/approve-tier3`、`/fix-review`、`/fix-conflict`）。
- **快速冲突短路与防篡改复用**：`<3s` `conflict-fast-fail`（`git merge-tree --write-tree`）与基于 `git patch-id --stable` + 可信 CI Artifact 的 `rebase-reuse`。

### 4. 评审驾驶舱 v2、北极星度量与 CI 工具链
- **两段式异构 `mr-review`**：紧凑 Delta 优先的驾驶舱 v2 视图、中小 PR 全量源码上下文注入、可配置 `review.domain_contracts` 与行内 P1 评论。
- **`northstar` 北极星周报**：输出 5 项核心 KPI、**7 日自动合入逃逸率**、中位交付耗时，并支持 3 信号风险降级建议 GitHub Issue 自动沉淀。
- **配套 CI 自动化**：`diagnose`（脱敏排障评论）、`overlap-notify`（跨 PR/MR 热点重叠预警）、受熔断约束的 `fix-dispatch`（24h 熔断与轮次封顶）、`parallel-pytest`（PG 隔离分片）、`frontend-smoke-qa`（无头 Chromium）、`dep-cache`（Lockfile SHA-256 增量缓存）与 `entropy-gc`（`<= 200L` 严格缩减规划）。

### 5. 多 Harness 体验、演化账本与可选集群 IaC
- **AAIF Skills 单一真源**：以 `.agents/skills/` 为权威源，通过 `ai-devkit sync` 镜像至 `.claude/skills/` 与 `.cursor/skills/`，并支持纯环境变量引用同步 MetaMCP 客户端（零明文密钥，绝不篡改 T3 Code `settings.json`）。
- **本地飞行雷达与安全 Worktree GC**：`ai-devkit radar status|enqueue|rebase|overlaps|banner` 提供 4 分区多 Worktree 视图；`ai-devkit worktree-gc` 默认 dry-run，绝不误删脏目录或关联开放 PR 的 Worktree。
- **确定性蓝图与演化账本**：`blueprint`（`bugfix`、`feature`、`incident-evolution`、`entropy-gc`）支持断点续跑 `.agent-state/handoff.json`；`evolution record|list` 自动去重写入 `tools/evolution/ledger.jsonl` 并同步至 `AGENTS.md`。
- **短期 GitHub App 鉴权与可选 Multica / Rancher IaC**：提供 `github mint-token` / `git-credential`、`hooks`、`wip-sync`、`kb-sync`、`ci radar-daemon`、`ci multica-reconcile`，以及脱敏的 Rancher/ARC/Multica 部署模板（[deploy/rancher/](deploy/rancher/README.md)）。

---

## 3 分钟快速上手

**前置依赖：** Python `>= 3.11` 与 Git（可选：`gh` CLI 用于 GitHub，`glab` CLI 用于 GitLab）。

### 安装

```bash
# 直接从最新 GitHub Release Tag 安装（纯标准库，0 三方依赖）
pip install "git+https://github.com/txc-link/ai-team-devkit.git@v2.5.1"

# 或克隆仓库进行本地开发安装
git clone https://github.com/txc-link/ai-team-devkit.git
cd ai-team-devkit
pip install -e .
```

预构建 wheel、sdist 与 `SHA256SUMS.txt` 发布于 [GitHub Releases](https://github.com/txc-link/ai-team-devkit/releases)。

### 初始化并体检仓库

```bash
ai-devkit --version

# 1. 初始化 GitHub、GitLab 或双轨仓库（可选 l2 | l3-lite | l3-full | l4-multica）
ai-devkit init --name my-service --slug owner/my-service --forge github --profile l3-lite

# 2. （GitHub）预览并应用声明式标签与安全默认仓设置
ai-devkit github bootstrap --dry-run
ai-devkit github bootstrap --apply --configure-repo

# 3. 运行并发机械门禁并校验档位达标状态
ai-devkit gates --format agent
ai-devkit onboard --target-level l3-lite

# 4. 镜像 AAIF Skills 至本地 Harness 并查看多 Worktree 雷达
ai-devkit sync
ai-devkit radar status
```

---

## CLI 命令总览

| 命令 | 用途 |
| :--- | :--- |
| `ai-devkit init` | 初始化 `.ai-devkit.yml`、`AGENTS.md`、Skills、PR/MR 模板、CI 工作流、账本与基线（支持 `--profile`、`--forge`、`--stack`、`--with-loader`）。 |
| `ai-devkit gates` | 并发运行内置与 `custom_gates` 插件门禁，支持 `human`、`agent`（`[AGENT_REPAIR]`）或 `json` 输出。 |
| `ai-devkit onboard` | 校验本地工具链、SSOT 契约、可选基础设施探活（`--check-infra`）及档位达标情况（`--target-level`）。 |
| `ai-devkit sync` | 将 `.agents/skills/` 镜像至本地 Harness，同步纯环境变量 MetaMCP 配置（`--sync-mcp`），或推送 Skills 至 Multica。 |
| `ai-devkit radar` | 多 Worktree 本地飞行雷达（`status`、`enqueue`、`rebase`、`overlaps`、`gc`、`gc-worktrees`、`banner`）。 |
| `ai-devkit worktree-gc` | 安全预览或清理干净且已合入/远端已删的本地 Worktree（默认 dry-run）。 |
| `ai-devkit github` | 声明式标签与安全仓配置（`bootstrap`）、Runner 切换（`runner-setup`）、App 清单与短期令牌辅助命令。 |
| `ai-devkit evolution` | 去重记录评审拦截缺陷至 `tools/evolution/ledger.jsonl` 并同步至 `AGENTS.md`。 |
| `ai-devkit blueprint` | 运行确定性 5 阶段蓝图流水线（`bugfix`、`feature`、`incident-evolution`、`entropy-gc`），支持断点续跑。 |
| `ai-devkit dispatch` / `wip-sync` / `hooks` / `kb-sync` | Mode A/B 派单路由、非阻塞 WIP 分支镜像、Git Hooks 与 Git → Multica 单向知识库同步。 |
| `ai-devkit ci <cmd>` | CI 自动化工具集：`mr-review`、`submit-bot-review`、`merge-queue`、`conflict-fast-fail`、`health-radar`、`overlap-notify`、`rebase-reuse`、`diagnose`、`fix-dispatch`、`dep-cache`、`autofix`、`entropy-gc`、`northstar`、`radar-daemon`、`multica-reconcile`、`parallel-pytest`、`frontend-smoke-qa`、`multica-notify`。 |

---

## 路线图摘要

| 里程碑 | 状态 | 核心目标 |
| :--- | :--- | :--- |
| **`v2.0 – v2.3`** | ✅ 已发布 | 双 Forge 内核、只缩不涨机械门禁、分级串行合并队列、两段式评审、飞行雷达与 Rancher IaC。 |
| **`v2.4.0 – v2.4.1`** | ✅ 已发布 | 原生跨厂商双团队 SoD、演化账本 CLI、`worktree-gc`、超长模块零破坏拆分（[#21](https://github.com/txc-link/ai-team-devkit/issues/21)）、红队 P0.5 安全加固（[#33](https://github.com/txc-link/ai-team-devkit/issues/33)）。 |
| **`v2.5.0 – v2.5.1`** | ✅ 已发布 *（当前）* | 测试完整性棘轮与 diff 覆盖率（[#28](https://github.com/txc-link/ai-team-devkit/issues/28)）、独立 Reviewer Bot 与 HMAC 验签（[#29](https://github.com/txc-link/ai-team-devkit/issues/29)）、7 日逃逸率与 `Allowed-Paths`（[#30](https://github.com/txc-link/ai-team-devkit/issues/30)）、4 档 `--profile` 与驾驶舱 v2（[#34](https://github.com/txc-link/ai-team-devkit/issues/34)）、L3-full 自治 Bot SoD 对齐（[#49](https://github.com/txc-link/ai-team-devkit/pull/49)）。 |
| **`v2.6.0`** | 🚧 下一版本 | **L3.5 多语言栈与可插拔编排**：TypeScript/Go/Rust/Java 多栈支持与通用 `web_smoke_qa`（[#31](https://github.com/txc-link/ai-team-devkit/issues/31)）、可插拔编排 SPI（`multica` / `github_workflow` / `webhook`）（[#32](https://github.com/txc-link/ai-team-devkit/issues/32)）、自动异构派审闭环 + Skill 指纹 + Magpie 角色隔离运行时（[#35](https://github.com/txc-link/ai-team-devkit/issues/35)）。 |
| **`v2.7.0`** | 🧭 规划中 | **L4 仓外验收与自治工厂闭环**：仓外只读 Holdout Scenarios 与轻量 Diff Mutation（`<= 12` mutants / `<= 120s`）（[#36](https://github.com/txc-link/ai-team-devkit/issues/36)）、Spec-First DAG 规划器 + `GitRefLeaseStore` 路径租约锁 + 主干自愈分诊 + 常驻 Entropy GC（[#37](https://github.com/txc-link/ai-team-devkit/issues/37)）。 |
| **`v3.0.0`** | 🎯 GA 目标 | **Contract 收口与 L4 GA**：Expand-Contract 兼容垫片清理、5 大语言栈 GA、7 日自动合入逃逸率 **`< 2%`**。 |

完整里程碑、量化通关标准与反过度工程化禁令请参阅 **[ROADMAP.zh-CN.md](ROADMAP.zh-CN.md)**（[English](ROADMAP.md)）与总追踪 Issue **[#38](https://github.com/txc-link/ai-team-devkit/issues/38)**。

---

## 文档索引

- [路线图（简体中文）](ROADMAP.zh-CN.md) · [Roadmap (English)](ROADMAP.md)
- [架构设计](docs/ARCHITECTURE.md)
- [GitHub Actions 接入指南](docs/GITHUB_SETUP.md)
- [GitLab CI 与合并队列指南](docs/GITLAB_CI_SETUP.md)
- [Multica + T3 Code 协作指南](docs/MULTICA_T3_GUIDE.md)
- [Rancher / K3s + ARC + Multica IaC 模板](deploy/rancher/README.md)
- [工程协作契约（`AGENTS.md`）](AGENTS.md)

---

## 参与贡献

欢迎提交 Issue 或 PR！贡献前请先阅读 [AGENTS.md](AGENTS.md) 并浏览 [Issues](https://github.com/txc-link/ai-team-devkit/issues)。

### 验证命令

```bash
python3 -m unittest discover -s tests -v   # 203 个单元测试
python3 -m ai_devkit gates --format agent  # 8 道默认机械门禁
```

### 核心贡献规范

- 运行时严格保持**纯 Python >= 3.11 标准库**（`dependencies = []`）。
- 每个 Python 模块严格 **`<= 800` 行**，零循环依赖、零未定义符号。
- 严禁硬编码内网 IP、私有组织名、个人主目录路径或真实令牌。
- 所有提交和 PR 必须包含 Git Trailer：`AI-Author-Model: <claude|codex|gemini|human>` 与 `Work-Item: <ID>`。
- 破坏性 CLI 参数、配置项或公共 Python API 必须遵循 **Expand-Contract** 两步演进。
- 严禁膨胀只缩不涨基线或绕过机械门禁。

---

## 许可证

基于 [MIT License](LICENSE) 开源。
