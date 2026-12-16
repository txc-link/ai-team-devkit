# ai-team-devkit

> **Multica + T3 Code / Claude / Codex / Cursor + GitLab CI + MetaMCP + 机械门禁 + 确定性蓝图** — 可复用的团队 AI 工程协作工作流脚手架与自动化工具集（纯 Python >= 3.11 标准库，零三方依赖）。

```mermaid
flowchart LR
    DEV[工程师 / AI Harness<br/>T3 Code · Claude · Codex · Cursor] -->|Mode A 本地隔离 Worktree| WIP[Git Hooks 自动镜像<br/>Multica in_progress WIP]
    DEV -->|Mode B 异步派单| MC[Multica 看板 & 云端沙盒]
    DEV -->|MetaMCP 只读/受限网关| MCP[MetaMCP Gateway]
    DEV -->|ai-devkit gates / blueprint| MR[GitLab MR<br/>Trailers + Machine PoW]
    MC -->|Sandbox 自动提 MR| MR
    MR --> CI[GitLab CI Pipeline<br/>机械门禁 · 异构 AI 评审 · 零写权限自愈]
    CI -->|原地升格 WIP -> MR 卡| MC
    CI -->|Tier-1/2/3 分级审核| MQ[串行 Fast-Forward 合并队列]
    MQ --> MAIN[(main / dev)]
    MAIN -->|周报 & 熵减| OPS[North-Star KPI + Entropy GC]
```

## 核心能力一览

1. **一键接入任意新/老仓库（`ai-devkit init`）**
   - 自动生成 `.ai-devkit.yml`、`AGENTS.md`（<=120 行工程契约）、4 个 AAIF 标准通用 Skill（`.agents/skills/`）、`.gitlab/` Agent-Ready Issue & MR 模板、`.gitlab-ci.yml`、`tools/evolution/ledger.jsonl` 与初始化的 shrink-only 门禁基线。
2. **Mode A / Mode B 自动路由 + T3 Code <-> Multica WIP 双向联动（`ai-devkit dispatch` / `wip-sync` / `hooks`）**
   - 本地多 Worktree（尤其是 T3 Code `.t3/worktrees/*`）通过非阻塞 Git `post-checkout` / `post-commit` Hook 实时镜像到 Multica `in_progress` 看板（**未指派沙盒，绝不抢占本地开发**）；提交 MR 后由 CI 原地升格为 `[MR !XX]`，合并进 `main` 后自动流转 `done`。
   - 内置 `project.slug` 强隔离守卫，防止多项目并行时跨仓误派发。
3. **统一 Skill 镜像与 MetaMCP 客户端同步（`ai-devkit onboard` / `sync`）**
   - `.agents/skills/` 作为唯一真源，自动镜像到 `.gitignore` 忽略的 `.claude/skills/` 与 `.cursor/skills/`，可选拉取团队共享 Skill Git 仓并同步至 Multica Workspace Skills。
   - 自动写入**零明文密钥**（环境变量引用）的 Cursor / Codex MetaMCP 配置；绝不篡改 T3 Code `settings.json`，输出 `t3_mcp_server_update` 接入指引。
4. **8 项可插拔 Shrink-Only 机械门禁引擎（`ai-devkit gates --format agent`）**
   - 支持输出结构化 `[AGENT_REPAIR]` 自修指令，涵盖：文件行数上限、仓库卫生（大文件/脏目录/SQLite 产物）、Python AST 未定义符号 & `import *` 私有符号遗漏、Tarjan SCC 模块循环依赖、可配置分层架构边界、`AGENTS.md` 与演进账本同步、防作弊护栏（禁止膨胀 baselines / 绕过门禁注释 / `ai/*` 改门禁）、MR 模板与 Git Trailers / Diff 上限校验。
5. **GitLab CI 全自动闭环（`ai-devkit ci ...`）**
   - `mr-review`：异构跨模型（作者模型 != 评审模型）P1-Only 评审 + 30 秒人工评审驾驶舱 + Tier-3 反向自检题。
   - `multica-notify`：CI -> Multica 看板自动状态流转与未指派 MR 镜像。
   - `merge-queue`：面向 GitLab CE 的分级串行 Fast-Forward 合并队列（Tier-1 零触碰 / Tier-2 点赞或 `mq:ready` / Tier-3 强制 `tier3:approved` 架构师签核）。
   - `autofix`：零写权限 Token 的 Stage-1 最小 unified diff 生成与 `git apply --check` 预检。
   - `entropy-gc` & `northstar`：周度单债务熵减规划（<=200 行且基线严格下降）+ 5 项北极星效率周报。
6. **确定性蓝图执行引擎（`ai-devkit blueprint`）**
   - 内置 `bugfix` / `feature` / `incident-evolution` / `entropy-gc` 蓝图，自动建隔离 Worktree、持久化 `.agent-state/handoff.json`、2 轮自修封顶并输出 Machine PoW。

---

## 3 分钟快速上手

### 1. 安装（纯标准库，零外部依赖）
```bash
pip install -e .
# 验证安装
ai-devkit --version
```

### 2. 在目标仓库一键初始化
```bash
cd /path/to/your-repo
ai-devkit init \
  --name my-service \
  --slug my-org/my-service \
  --prefix SVC \
  --gitlab-host gitlab.example.com \
  --gitlab-project-id 42 \
  --multica-url http://multica.example.local:18300 \
  --multica-workspace-id <your-workspace-uuid> \
  --metamcp-url http://metamcp.example.local:18315
```

### 3. 新成员入职一键同步 & 安装 T3 Code WIP Hook
```bash
# 镜像 .agents/skills -> .claude/.cursor 并配置 Cursor/Codex MetaMCP（仅引用 $METAMCP_API_KEY）
ai-devkit sync --sync-mcp

# 安装非阻塞 Git post-checkout / post-commit Hook，自动将活跃分支同步至 Multica in_progress
ai-devkit hooks

# 运行本地入职体检 + 全量机械门禁
ai-devkit onboard
```

### 4. 日常高频命令
```bash
# 机械门禁（人类可读 / Agent 结构化自修 / JSON）
ai-devkit gates --format agent

# 自动判断走 Mode A 本地还是 Mode B Multica 云端沙盒
ai-devkit dispatch route --title "补充单测" --tier Tier-1 --background

# 派发 Mode B 卡片到云端沙盒（加 --dry-run 可先预览）
ai-devkit dispatch create --title "补充单测" --tier Tier-1 --scope "tests/" --assign-sandbox

# 同步当前所有本地 / T3 Code Worktree 到 Multica in_progress
ai-devkit wip-sync

# 运行确定性蓝图流水线（支持断点续跑 --resume）
ai-devkit blueprint bugfix --work-item SVC-101 --goal "修复分页边界条件" --auto-worktree

# GitLab CI 子命令
ai-devkit ci mr-review --mr-iid 12 --post
ai-devkit ci multica-notify
ai-devkit ci merge-queue --auto-tier1 --dry-run
ai-devkit ci entropy-gc
ai-devkit ci northstar --days 7
```

---

## 环境变量约定（绝不把密钥写入 `.ai-devkit.yml`）

| 环境变量 | 用途 |
| :--- | :--- |
| `GITLAB_TOKEN` / `GITLAB_REVIEW_TOKEN` | GitLab API 读写/评审评论 Token |
| `MULTICA_TOKEN` / `<ENV_PREFIX>_MULTICA_TOKEN` | Multica REST API Token（支持项目前缀防多项目串台） |
| `MULTICA_WORKSPACE_ID` / `<ENV_PREFIX>_MULTICA_WORKSPACE_ID` | Multica Workspace UUID |
| `METAMCP_API_KEY` | 个人 MetaMCP 网关 API Key |
| `AI_REVIEW_API_BASE` / `AI_REVIEW_API_KEY` | 异构跨模型评审兼容 OpenAI API 地址与密钥 |
| `AI_REVIEW_PRIMARY_MODEL` / `AI_REVIEW_SECONDARY_MODEL` | 主/备评审模型（自动保证与作者模型异构） |

---

## 文档目录

- [架构全景设计](docs/ARCHITECTURE.md)
- [T3 Code + Multica 协作与 WIP 镜像指南](docs/MULTICA_T3_GUIDE.md)
- [GitLab CI、合并队列与 MetaMCP 部署指南](docs/GITLAB_CI_SETUP.md)
- [合并队列守护进程 Docker Compose 示例](examples/docker-compose.merge-queue.yml)
