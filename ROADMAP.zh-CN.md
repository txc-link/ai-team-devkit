# 演进路线图（`ai-team-devkit`）

[English](ROADMAP.md) | **简体中文** · [← 返回 README](README.zh-CN.md) · [总追踪 Issue #38](https://github.com/txc-link/ai-team-devkit/issues/38)

本路线图记录 `ai-team-devkit` 从 **`v2.0.0`** 到 **`v3.0.0`** 的完整演进蓝图，帮助团队稳步跨过四个成熟度阶段：

> **L2**（机械护栏） → **L3**（可信异构双团队自治） → **L3.5**（多语言栈与可插拔编排） → **L4**（Spec-First 自治工程工厂）

---

## 北极星愿景与工程不变量

路线图中的每个里程碑都严格守住四条不可妥协的不变量：

1. **纯 Python >= 3.11 标准库**（[pyproject.toml](pyproject.toml) 中 `dependencies = []`），零三方运行时依赖。
2. **小模块、无环依赖**：每个 Python 模块严格 `<= 800` 行，零循环依赖、零未定义符号。
3. **Expand-Contract 演进**：破坏性 CLI 参数、配置项或公共 API 必须先向后兼容扩展，待下游 GitOps 仓与业务消费仓完成迁移后，再于后续主版本清理旧垫片。
4. **信任边界铁律**：编排器只负责调度状态，**合入资格永远只认 Forge 侧签名且可复验的确定性证据**。

单向发布顺序：**`ai-team-devkit` → GitOps 仓 → 业务消费仓**。

---

## 三层架构与信任边界

```text
Layer 1: 不可篡改裁判与事实源（ai-team-devkit · Git / CI · 纯 stdlib）
  gates/ (anti_cheat + test_integrity + diff_coverage + external_ratchet + allowed_paths + two_team_sod)
  acceptance/holdout_runner (仓外只读黑盒验收) + ci/diff_mutation (有界 AST 变异)
  mq_policy + mq_safety (主干红灯冻结 / 急停) + northstar (7d 逃逸率) + radar_daemon
  铁律：编排器状态绝不覆盖 Forge 签名证据。
        │
        │ devkit.event/v1 & devkit.task/v1 (JSON)
        ▼
Layer 2: 可插拔编排协议层（ai_devkit/orchestration/）
  contracts.py + dispatcher.py (submit / observe / steer / cancel)
  ├── multica_adapter.py          [First-Class 满血 L4 后端]
  ├── github_workflow_adapter.py  [零外部依赖 L3 轻量兜底]
  └── webhook_adapter.py          [HMAC 防重放自建调度器接口]
  闭环状态机: review_loop / planner + leases / self_heal / entropy_loop
        │
        │ REST / Webhook / Git Ref CAS
        ▼
Layer 3: 执行与人类驾驶舱（可选）
  看板 / Spec-Approved / Mid-run Steering / KB 镜像 + Reviewer / Fixer / Planner / GC 分 Pod 隔离
  Magpie Hub: /mcp/<role> 按角色切片工具白名单 (<= 15 个) + 运行时预算硬截断
```

---

## 分版本里程碑总览

| 里程碑 | 定位 | 状态 | 关联 Issue | 发布顺序 | 可量化通关标准（Exit Criteria） |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`v2.0 – v2.3`** | 双 Forge 内核、门禁与合并队列 | ✅ 已发布 | — | `devkit` → GitOps 仓 → 消费仓 | 双 Forge CI、只缩不涨门禁、串行合并队列、两段式评审、飞行雷达与 Rancher IaC 落地。 |
| **`v2.4.0 – v2.4.1`** | 双团队 SoD、拆分与红队加固 | ✅ 已发布 | [#21](https://github.com/txc-link/ai-team-devkit/issues/21)、[#33](https://github.com/txc-link/ai-team-devkit/issues/33) | 仅 `devkit` | 跨厂商 SoD 与演化账本 CLI 落地；Top-4 模块零破坏拆分（`0` SCC、导入契约兼容）；6 组红队绕过回归全部拦截。 |
| **`v2.5.0 – v2.5.1`** | 满血可信 L3 与驾驶舱 v2 | ✅ 已发布 *（当前）* | [#28](https://github.com/txc-link/ai-team-devkit/issues/28)、[#29](https://github.com/txc-link/ai-team-devkit/issues/29)、[#30](https://github.com/txc-link/ai-team-devkit/issues/30)、[#34](https://github.com/txc-link/ai-team-devkit/issues/34)、[#49](https://github.com/txc-link/ai-team-devkit/pull/49) | `devkit` → GitOps 仓 → 消费仓 | 测试完整性 + 纯标准库 diff 覆盖率；独立 Reviewer Bot HMAC 验签；7 日逃逸率 + `Allowed-Paths`；4 档 `--profile` + 紧凑驾驶舱 v2。 |
| **`v2.6.0`** | L3.5 多语言栈与可插拔编排 | 🚧 下一版本 | [#31](https://github.com/txc-link/ai-team-devkit/issues/31)、[#32](https://github.com/txc-link/ai-team-devkit/issues/32)、[#35](https://github.com/txc-link/ai-team-devkit/issues/35) | `devkit` + 多栈/角色镜像 → GitOps 仓 → 消费仓 | TS/Go/Rust 样板仓 `init --profile l3-lite` 到首个视觉 PoW PR `<= 10m`；无 Multica 自动修复闭环全绿；“PR Ready → 派审 → 签名回写 → 自动入队”无人闭环；Skill 指纹更新 100% 失效旧会话。 |
| **`v2.7.0`** | L4 仓外验收与自治工厂闭环 | 🧭 规划中 | [#36](https://github.com/txc-link/ai-team-devkit/issues/36)、[#37](https://github.com/txc-link/ai-team-devkit/issues/37) | `devkit` → GitOps 仓（密钥/CronJob）→ 消费仓 | Holdout 隔离恶意 `conftest.py` 且 fail-closed；变异检查 `<= 12` mutants / `<= 120s`；重叠子卡串行/不重叠并行；主干红灯自动冻结并建 Draft Revert PR。 |
| **`v3.0.0`** | Contract 收口与 L4 GA | 🎯 GA 目标 | 随 `v2.7.x` 迁移完成后开启 | `devkit v3.0.0` → GitOps 仓 → 消费仓 | 兼容垫片净删 `>= 300L`；5 大语言栈 GA；7 日自动合入逃逸率 **`< 2%`**。 |

---

## 里程碑详细拆解

### 已发布：`v2.0.0 – v2.5.1`

- **`v2.0.0 – v2.3.1`（基础底座）**：双 Forge GitHub/GitLab 抽象、只缩不涨机械门禁引擎、支持 Slash 命令的分级串行合并队列、`<3s` `conflict-fast-fail`、基于 `patch-id` 的 `rebase-reuse`、两段式 P1 评审、`dep-cache`、`parallel-pytest`、`frontend-smoke-qa`、本地飞行雷达及脱敏 Rancher/ARC/Multica IaC 模板。
- **`v2.4.0 – v2.4.1`（双团队 SoD 与安全加固）**：原生跨厂商双团队 SoD 门禁、`evolution record|list` 演化账本 CLI、安全 `worktree-gc`、Top-4 临界超长模块零破坏拆分（[#21](https://github.com/txc-link/ai-team-devkit/issues/21)），以及封堵 6 处绕过点的红队 P0.5 安全加固（[#33](https://github.com/txc-link/ai-team-devkit/issues/33)）。
- **`v2.5.0 – v2.5.1`（可信 L3 与驾驶舱 v2）**：
  - **测试完整性棘轮与 diff 覆盖率**（[#28](https://github.com/txc-link/ai-team-devkit/issues/28)）：拦截无理由 skip / 净断言减少，并以零代码执行方式解析覆盖率报告。
  - **独立 Reviewer Bot 标准件**（[#29](https://github.com/txc-link/ai-team-devkit/issues/29)）：提供 `reviewer-app-manifest`、`submit-bot-review` 与 HMAC-SHA256 验签，堵死作者自批。
  - **7 日自动合入逃逸率与 `Allowed-Paths`**（[#30](https://github.com/txc-link/ai-team-devkit/issues/30)）：追踪合入后 Revert/Hotfix 并输出 3 信号风险建议 Issue，同时校验改动路径边界。
  - **4 档 `--profile` 与驾驶舱 v2**（[#34](https://github.com/txc-link/ai-team-devkit/issues/34)）：提供 `l2` / `l3-lite` / `l3-full` / `l4-multica` 渐进式脚手架与体检、Schema v2.5 及 Delta 优先驾驶舱 v2。
  - **L3-Full 自治 Bot 对齐**（[#49](https://github.com/txc-link/ai-team-devkit/pull/49)）：对齐 Reviewer App 权限域、HMAC 模型粒度与自治 Bot SoD 校验逻辑。

### 下一版本：`v2.6.0` — L3.5 多语言栈与可插拔编排

- **非 Python 多语言栈一等公民与通用 `web_smoke_qa`**（[#31](https://github.com/txc-link/ai-team-devkit/issues/31)）：
  - 扩展 `project.stacks` 与 `ci.{test,lint,build}_command`，覆盖 TypeScript/Node、Go、Rust、Java，并提供只缩不涨 `external_ratchet` 包装器（`tsc --noEmit`、`eslint`/`biome`、`go vet`、`cargo clippy`）。
  - 将 `frontend_smoke_qa.py` 泛化为可配置 `start_cmd`、`health_url`、`routes` 的通用 `web_smoke_qa`，同时保留 Next.js 兼容路径。
- **可插拔编排 SPI（`ai_devkit/orchestration/`）**（[#32](https://github.com/txc-link/ai-team-devkit/issues/32)）：
  - 将派单抽象为 `submit`、`observe`、`steer`、`cancel` 接口，内置三种后端：`multica`（满血 L4）、`github_workflow`（零外部平台 `agent-autofix.yml` 自动修复兜底）与 HMAC 签名 `webhook`。
  - 完整保留 24h 熔断器、单 PR 上限与 Round-2 升级逻辑。
- **自动异构双团队派审闭环、Skill 指纹与角色隔离**（[#35](https://github.com/txc-link/ai-team-devkit/issues/35)）：
  - `review_loop.py` 在 PR 转为 Ready 且全绿后硬约束反选异构厂商 Reviewer Bot 自动派审，驳回则转交异构 Fix Bot，并统一受 `max_repair_rounds=2` 硬封顶约束（超限或 Tier-3 转人工卡 `HUMAN_REQUIRED`）。
  - 支持 Mid-run Steering：信任成员可在卡片评论区注入脱敏、限频纠偏指令，严禁篡改预算、轮次或 SoD 红线。
  - 基于内容哈希的 `skill_fingerprint` 实现幂等 Skill 更新（根治 HTTP 409 静默跳过），并在内容变化时强制新建会话。
  - 提供参数化 Magpie Hub 角色切片配方（`/mcp/reviewer`、`/mcp/fixer`、`/mcp/planner`、`/mcp/gc`，每角色 `<= 15` 个工具）与分 Pod/PVC 隔离模板。

### 规划中：`v2.7.0` — L4 仓外验收与自治工厂闭环

- **仓外只读 Holdout Scenarios 与轻量 Diff Mutation**（[#36](https://github.com/txc-link/ai-team-devkit/issues/36)）：
  - `ai-devkit acceptance holdout` 仅在受保护 CI job 中通过只读短令牌检出外部 Holdout 仓库（Coding Agent 沙盒无凭据且不可见），隔离被测仓 `conftest.py`/插件，检出或执行失败一律 fail-closed。
  - 可选开启（opt-in）纯 AST `diff_mutation.py`，仅对 diff 修改函数变异，严格限流（**`<= 12` mutants、`<= 120s` 超时**），killed 率 `< 60%` 时输出 `[AGENT_REPAIR]` 要求补强断言。
- **L4 上半场 — Spec-First DAG 与派单前路径租约锁**（[#37](https://github.com/txc-link/ai-team-devkit/issues/37)）：
  - 向后兼容扩展卡片尾部 `<!-- devkit-contract:v1 {...} -->`（含 `allowed_paths`、`depends_on`、`spec_id`、`skill_fingerprint`）。
  - `planner.py` 校验无环、有界的 Epic Spec DAG，经人工 `Spec-Approved` 签核后创建 `blocked` 子卡。
  - `leases.py`（默认基于 Git/GitHub ref 原子 CAS 的 `GitRefLeaseStore`，本地文件锁兜底）在派单前检查路径冲突：重叠串行排队、不重叠并行派发，前序 PR 合入后自动释放租约并解锁后继卡。
- **L4 下半场 — 主干自愈分诊树与常驻 Entropy GC**（[#37](https://github.com/txc-link/ai-team-devkit/issues/37)）：
  - 升级 triage relay 输出 HMAC 签名 `devkit.event/v1` 事件。
  - `self_heal.py` 主干红灯分诊树：自动冻结非 hotfix 合并 → 基础设施抖动最多重跑 1 次 → 确定性回归建 `draft=True` Revert PR 交人审批 → 仅对预授权低风险路径派发有界 `ci:hotfix`（`<= 2` 轮）→ Tier-3 或未知故障直接升级人工值班卡。
  - `entropy_loop.py` 周期选取最高 ROI 且无路径冲突的债务（`<= 200L`），强制通过 `verify_strict_shrink()` 并受每周配额与急停开关保护；人类否决、逃逸或回滚事件自动去重写入演化账本并联动 Multica KB 发布。

### GA 目标：`v3.0.0` — Contract 收口与 L4 GA

- 进入 **Contract** 阶段，清理已弃用的 Expand-Contract 兼容垫片（净删 `>= 300L`）。
- 五大语言栈（`python`、`typescript`、`go`、`rust`、`java`）全部达到 GA。
- 持续保持 **7 日自动合入逃逸率 `< 2%`**。

---

## 明确不做清单（反过度工程化禁令）

以下四项为明确的非目标：

1. **不做全仓或无界变异测试**：仅保留 opt-in 的改动函数级检查，硬上限 `<= 12` mutants / `<= 120s`。
2. **绝不让 Agent 自动放松门禁阈值、膨胀基线或自动合入 Revert**：止血冻结与建 Draft Revert PR 可自动化，放宽护栏或合入回滚必须人工确认。
3. **不做“LLM 评审团互相打分 + 自学习奖励模型”**：确定性证据（密码学签名、`patch-id`、覆盖率报告、Holdout 契约）永远高于多模型互评。
4. **不为常规服务重造全套 Digital Twin Universe**：优先通过仓外只读 Holdout Scenarios 与轻量容器契约测试获取绝大部分收益。

---

## 如何追踪与参与

- 在总追踪 **[Issue #38](https://github.com/txc-link/ai-team-devkit/issues/38)** 及上方各里程碑 Issue 中关注最新进展。
- 欢迎通过 [GitHub Issues](https://github.com/txc-link/ai-team-devkit/issues) 提出建议或认领边界清晰的子任务。
- 贡献前请查阅 [AGENTS.md](AGENTS.md) 中的工程不变量与验证命令。
