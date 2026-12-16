# 架构设计：AI-Native 团队协作工作流

## 设计哲学

1. **配置与业务彻底解耦**：所有项目标识、分支名、GitLab/Multica/MetaMCP 地址、分层边界与风险规则收敛到单文件 `.ai-devkit.yml` + 环境变量，工具本身零硬编码、零三方依赖。
2. **双模执行（Mode A + Mode B）**：
   - **Mode A（本地交互式 Autopilot）**：T3 Code / Antigravity / Claude Code / Codex / Cursor 在本地独立 Git Worktree 中执行核心业务开发、跨模块重构与 Tier-3 单向门变更，同时通过 WIP Hook 自动向 Multica 看板汇报开发态。
   - **Mode B（Multica 云端沙盒异步委派）**：有界 `Tier-1`/`Tier-2`（<=8 文件 / <=350 行）单模块任务、文档、测试、Entropy GC 债务清理由 `ai-devkit dispatch create --assign-sandbox` 派发给后台沙盒代理异步执行并产出 Draft MR。
3. **不可篡改裁判（Immutable Mechanical Judge）**：
   - 机械门禁一律采用 **Shrink-Only Ratchet（只降不升棘轮）**，老项目可先 `ai-devkit gates --write-baselines` 冻结历史债务基线，后续 PR 严禁新增违规或膨胀基线（`anti_cheat` 门禁强拦截）。
   - 失败时输出机器可解析的 `[AGENT_REPAIR]` 块，驱动 Agent 在 2 轮封顶内自动修复，超过上限立刻升级人工。
4. **三级风险边界与 SoD（职责分离）**：
   - **Tier-1**：文档/测试/技能资产，允许在 CI 全绿 + AI 异构评审 `0 P1` 后零触碰自动进入串行合并队列。
   - **Tier-2**：常规业务/运行时代码，需至少 1 位工程师点 👍 或打 `mq:ready` 标签入队。
   - **Tier-3**：数据库迁移、鉴权/OIDC/会话、CI 流水线、门禁策略等单向门，强制人工架构师显式打 `tier3:approved` 标签并提供回滚方案与 2–3 条反向自检问题。
5. **单源技能与统一 MCP 治理**：
   - `.agents/skills/` 是仓库内唯一 Skill 真源；`.claude/skills/` 与 `.cursor/skills/` 由 `ai-devkit sync` 自动镜像并写入 `.gitignore`。
   - MetaMCP 按最小权限拆分只读/后端/CI 命名空间；本地客户端配置文件仅引用 `${env:METAMCP_API_KEY}`，杜绝明文凭证落盘。
