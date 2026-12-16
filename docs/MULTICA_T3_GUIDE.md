# T3 Code + Multica 双向协作与 WIP 镜像指南

## 1. 为什么需要本地 Worktree -> Multica WIP 镜像？

当团队同时使用 **T3 Code（本地多 Worktree 并行开发）** 和 **Multica（团队任务看板与云端沙盒）** 时，容易出现“本地开了 4 个功能分支，但看板上看不见进度、开了 MR 又新建重复卡片”的断层。

`ai-team-devkit` 通过三步实现无缝闭环：

1. **安装非阻塞 Git Hook**：
   ```bash
   ai-devkit hooks
   ```
   在 `.git/hooks/` 安装 `post-checkout` 与 `post-commit`（所有 Worktree 自动共享 common gitdir），切换或提交到任意非保护分支（如 `feat/*`、`fix/*`、`ai/*`）时，后台静默执行 `ai-devkit wip-sync --current --quiet`。
2. **创建未指派的 `[WIP]` 看板卡**：
   - 卡片带有隐藏锚点 `<!-- gitlab-branch-mirror:<project_id>:<branch> -->` 与 `<!-- source:local-worktree -->`。
   - 卡片状态为 `in_progress`，**不设置 `assignee_id`**，绝不会唤醒云端沙盒抢代码。
   - 自动识别 `.t3/worktrees` 路径标记为 `t3-code` Harness，实时展示领先 `origin/main` 的提交数与未提交改动数。
3. **提 MR 后原地升格（In-Place Promotion）**：
   - 推送分支并打开 GitLab MR 后，CI 中的 `ai-devkit ci multica-notify` 会通过相同的 `gitlab-branch-mirror` 锚点找到该 `[WIP]` 卡片，原地将标题升级为 `[MR !XX] ...`，状态切换为 `in_review`（Draft MR 保持 `in_progress`）；合入 `main` 且主干流水线通过后自动置为 `done`。

## 2. 防跨项目串台守卫（Multi-Repo Isolation）

如果在同一台电脑上同时开发多个项目，建议在每个项目的 `.ai-devkit.yml` 中配置：
- `project.slug`（例如 `my-org/my-service`）
- `project.env_prefix`（例如 `MY_SVC`），并设置 `MY_SVC_MULTICA_TOKEN` / `MY_SVC_MULTICA_WORKSPACE_ID`

执行 `dispatch create` 或 `wip-sync` 时，工具会先校验当前仓库 `git remote get-url origin` 与 `project.slug` 是否匹配，不匹配立即 fail-closed 拒绝写入。

## 3. T3 Code MetaMCP 接入注意

`ai-devkit sync --sync-mcp` 会自动更新 `.cursor/mcp.json` 与 `~/.codex/config.toml`，但**刻意绝不修改 T3 Code 的 `settings.json`**。在 T3 Code 中请直接让 Agent 调用内置 `t3_mcp_server_update` 注册 `.ai-devkit.yml` 中声明的 `metamcp.server_name` 与 `/mcp/<namespace>` 端点。
