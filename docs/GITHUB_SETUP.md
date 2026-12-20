# GitHub 协作流水线接入指南 (v2.0)

## 1. 3 步快速启用

```bash
# 1) 登录 GitHub CLI
gh auth login

# 2) 初始化仓库（纯 GitHub 或双轨）
ai-devkit init --name my-service --slug owner/my-service --forge github

# 3) 同步声明式标签并开启安全默认设置（合并删源分支 + rebase merge）
ai-devkit github bootstrap --dry-run
ai-devkit github bootstrap --apply --configure-repo
```

## 2. 常用 PR Slash 命令

| 命令 | 权限要求 | 效果 |
| :--- | :--- | :--- |
| `/enqueue` | 协作者（非 Bot，write+） | 贴 `mq:ready` 进入串行合并队列 |
| `/rebase` | 协作者（非 Bot，write+） | 触发 GitHub 服务端 `update-branch` |
| `/approve-tier3` | Maintainer / Admin | 贴 `tier3:approved` 放行单向门 |
| `/fix-review` / `/fix-conflict` | 协作者（非 Bot，write+） | 派发评审核查或解冲突工单（Multica 或 `agent-ready` Issue） |

## 3. Runner 切换（自建 `self-hosted` vs 官方 `ubuntu-latest`）

全部生成的 Workflow 默认使用 `${{ vars.AI_DEVKIT_CI_RUNNER || '<default>' }}`：
```bash
ai-devkit github runner-setup --status
ai-devkit github runner-setup --print-install --os linux --arch x64
ai-devkit github runner-setup --set-runner self-hosted
ai-devkit github runner-setup --set-runner ubuntu-latest
```
私有仓若官方托管分钟数/预算受限，推荐切至自建 `self-hosted` Runner 并配合 `ai-devkit ci dep-cache` 加速依赖挂载。

## 4. Loader CI 硬锁与通用 CI 工具

- **Loader CI 硬锁**：CI 模板与 `ai-devkit` 启动入口均在 `CI` / `GITHUB_ACTIONS` / `GITLAB_CI` 为真值时 fail-closed 禁止 `AI_DEVKIT_ALLOW_DEV_VERSION=1/true/yes`。如需在业务仓使用离线/缓存 loader，请运行 `ai-devkit init --with-loader` 生成 `tools/ci/_devkit_loader.py`。
- **并行 pytest 分库分片**：`ai-devkit ci parallel-pytest tests/unit --workers 4 -- -k smoke`（有 PG + `psycopg` 时自动按 shard 克隆隔离库；离线自动将 DB 用例收敛至串行 `shard-db`）。
- **前端无头 Chromium 冒烟 QA**：`ai-devkit ci frontend-smoke-qa --forge github --frontend-dir frontend --routes /,/health`。
