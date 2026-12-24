# GitLab CI/CD 与串行合并队列部署指南

## 1. GitLab CI/CD Variables 配置

在 GitLab 项目 **Settings → CI/CD → Variables** 中配置（建议勾选 Masked）：

| 变量名 | 必填 | 说明 |
| :--- | :--- | :--- |
| `GITLAB_TOKEN` | 是 | Project Access Token（`api` 权限），用于 MR 评论与合并队列 |
| `AI_REVIEW_API_BASE` | 可选 | OpenAI 兼容评审网关地址（例如 LiteLLM Proxy） |
| `AI_REVIEW_API_KEY` | 可选 | 评审网关 API Key |
| `AI_REVIEW_PRIMARY_MODEL` | 可选 | 默认主评审模型（如 `gpt-4.1`） |
| `AI_REVIEW_SECONDARY_MODEL` | 可选 | 异构备选评审模型（如 `claude-sonnet-4`） |
| `MULTICA_URL` | 可选 | Multica 服务基址（覆盖 `.ai-devkit.yml`） |
| `MULTICA_WORKSPACE_ID` | 可选 | Multica Workspace UUID |
| `MULTICA_TOKEN` | 可选 | Multica API Token（用于 CI 状态同步） |

> 注意：`ai-autofix-generate` 阶段强制清空 `GITLAB_WRITE_TOKEN`，确保未验证补丁无法越权写入远端仓库。

## 2. 推荐 GitLab Labels

- `mq:ready`：将 MR 加入串行 Fast-Forward 合并队列
- `tier3:approved`：架构师对 Tier-3 单向门 MR 的显式签核标签
- `Tier-1` / `Tier-2` / `Tier-3`：显式风险分级标签（会与实际变更文件推导的等级取最大值）

## 3. 运行分级串行合并队列守护进程

参考 [examples/docker-compose.merge-queue.yml](../examples/docker-compose.merge-queue.yml) 启动常驻守护进程，或命令行单次演练：

```bash
# Dry-run 演练，不实际合并
ai-devkit ci merge-queue --auto-tier1 --dry-run

# 常驻 30 秒轮询运行
ai-devkit ci merge-queue --auto-tier1 --watch --poll-seconds 30
```

## 4. 每周北极星周报与 Entropy GC

可在 GitLab CI Scheduled Pipeline 或 Crontab 中每周执行一次：

```bash
ai-devkit ci northstar --days 7
ai-devkit ci entropy-gc
```

## 5. Loader CI 硬锁与通用 CI 工具

- **Loader CI 硬锁**：`ai-devkit init --with-loader` 可生成参数化 `tools/ci/_devkit_loader.py`（模板 `ai_devkit/templates/devkit_loader.py.tmpl`）。当 `CI`、`GITHUB_ACTIONS` 或 `GITLAB_CI` 为真值时，严禁设置 `AI_DEVKIT_ALLOW_DEV_VERSION=1/true/yes`，CLI 与 loader 均会 fail-closed 退出。
- **并行 pytest 分库分片**：

```bash
ai-devkit ci parallel-pytest tests/unit --workers 4 -- -k smoke
```

- **前端无头 Chromium 冒烟 QA**：

```bash
ai-devkit ci frontend-smoke-qa --forge gitlab --frontend-dir frontend --routes /,/health
```

## 6. 企业级自托管 GitLab L3-Full / L4 自治闭环

- **独立 Reviewer Bot 签名签核（最小权限 SoD）**：为评审机器人创建仅含 `Reporter` + `api` 权限的 Project/Group Access Token（写入 `AI_DEVKIT_REVIEWER_BOT_TOKEN` 或 `GITLAB_REVIEWER_BOT_TOKEN`，绝不复用普通 `GITLAB_TOKEN`），配合 `AI_DEVKIT_REVIEW_HMAC_SECRET` 与 `merge_queue.trusted_review_actors` 提交密码学签核：
  ```bash
  ai-devkit ci submit-bot-review --forge gitlab --mr "$CI_MERGE_REQUEST_IID" --project-id "$CI_PROJECT_ID"
  ```
- **多仓常驻 GitLab MR Radar + L4 子循环**：参考 [deploy/rancher/gitlab/gitlab-mr-radar.example.yaml](../deploy/rancher/gitlab/gitlab-mr-radar.example.yaml)，一条命令统一运行多项目合并队列、Multica 看板对账、异构派审、主干红灯 Draft Revert MR 与 Entropy GC：
  ```bash
  ai-devkit ci radar-daemon --forge gitlab --api-url https://<GITLAB_HOST>/api/v4 --repos "<GROUP>/<REPO_A>,<GROUP>/<REPO_B>"
  ```
- **无 Multica 编排兜底与周报 Issue 回写**：设置 `AI_DEVKIT_FIX_BACKEND=gitlab_pipeline` 启用 GitLab Pipeline/Trigger 兜底派单；每周 `ai-devkit ci northstar --forge gitlab --post-issue` 自动发周报与 3-Signal 风险降级建议 Issue。
- **无 TLS 内网初始化**：`ai-devkit init . --forge gitlab --gitlab-host <HOST>:<PORT> --gitlab-scheme http`。
