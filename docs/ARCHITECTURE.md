# 架构设计：AI-Native 双 Forge 团队协作底座 (v2.0)

## 核心原则

1. **配置驱动与零硬编码**：所有仓库标识、Forge 类型（`github` / `gitlab` / `dual`）、风险规则、自定义门禁、评审领域契约、复用域、缓存镜像与知识库镜像均收敛在 `.ai-devkit.yml` 与环境变量，零内网 IP、零公司 slug、零三方运行时依赖。
2. **双 Forge 统一内核（`ai_devkit/forge/`）**：`env.py` 自动识别 GitHub Actions / GitLab CI / `origin` 远端，`github.py`（REST + GraphQL + `gh` CLI 回退）与 `gitlab.py`（分页 + Artifact）为上层队列、评审、诊断与雷达提供一致抽象。
3. **单一风险定级真源（`ai_devkit/tier_policy.py`）**：CI、合并队列与派单器共享同一套分级策略，显式忽略模板占位符与未勾选复选框，杜绝 Tier-3 自毒。
4. **不可篡改并发裁判（`ai_devkit/gates/`）**：8 道内置 Shrink-Only 棘轮门禁支持 `ThreadPoolExecutor` 并发及 `custom_gates` 子进程插件；浅克隆缺 Base SHA 一律 fail-closed；拓扑感知已合入 `origin/main` 祖先并防止 `--ours` 回退基线。
5. **防篡改跨变基复用**：`review_reuse.py` 与 `rebase_reuse.py` 仅信任 `git patch-id --stable` + 历史 CI Job Artifact，且在基础分支变更触及对应任务域时自动 fail-closed 重跑。
6. **三级安全边界与职责分离（SoD）**：Tier-1（0 P1 + 绿灯 + 无未解决线程可自动入队）、Tier-2（人类非 Bot Approve / 👍 / `/enqueue`）、Tier-3（强制 Maintainer `tier3:approved` / `/approve-tier3` + 回滚方案 + 反向自检题）。
