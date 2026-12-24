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

## 7. GitLab 19.7 EE Free + PostgreSQL 18.7 专项能力（Wave C / `v2.9.0`）

- **CI/CD Components Catalog（`spec:inputs`）**：参考 `deploy/gitlab-components/README.md` 将 4 个标准组件发布到自托管 `<GROUP>/devkit-ci-components`，消费仓可将 ~150 行 `.gitlab-ci.yml` 收敛为 ~25 行 `include: component:` 薄壳（Expand-Contract：既有 `17.11`/`19.x` 复制式 `.gitlab-ci.yml` 保持完全兼容）。
- **原生 `/api/v4/mcp` 与细粒度 PAT**：为 Agent 配置仅含 `mcp` scope（或最小权限 Fine-Grained PAT）的 Token 连接 `<GITLAB_URL>/api/v4/mcp`，优先调用 `validate_ci_file`、`apply_suggestion`、`save_merge_request_review` 与 Work Items 工具；配合 `ai-devkit ci mr-review` 输出的原生 ```` ```suggestion ```` 块与 `blocking_discussions_resolved` 合并队列门禁形成零粘贴闭环。
- **Standard Webhooks HMAC-SHA256 秒级唤醒**：在 GitLab 19.0+ 项目/组 Webhook 中启用 `signing_token`（`whsec_<base64>`），于 `gitlab-mr-radar` 配置 `RADAR_WEBHOOK_LISTEN=0.0.0.0:8088` 与 `RADAR_WEBHOOK_SIGNING_TOKEN_FILE=/run/secrets/agent/gitlab_webhook_signing_token`，实现 MR/Pipeline/Review 事件秒级唤醒与 5 分钟（`300s`）自动轮询兜底（明文 `X-Gitlab-Token` 在启用签名监听时按 fail-closed 拒绝）。
- **GitLab CI `id_tokens` OIDC → Magpie 短命 Key 配方（消除静态 LLM API Key）**：
  1. 在 Magpie 网关登记自托管 GitLab OIDC Issuer：
     ```bash
     magpie gateway-key oidc add \
       --issuer "<GITLAB_URL>" \
       --aud "<MAGPIE_OIDC_AUD>" \
       --namespace "<PROJECT_NAMESPACE>" \
       --ttl 15m
     ```
  2. 在 CI Review Job 中声明 `id_tokens:` 并换取短命 Key（无需在 CI Variables 长期存放明文 `AI_REVIEW_API_KEY`）：
     ```yaml
     mr-ai-review:
       id_tokens:
         MAGPIE_OIDC_TOKEN:
           aud: "<MAGPIE_OIDC_AUD>"
       before_script:
         - export AI_REVIEW_API_KEY="$(magpie gateway-key oidc exchange --jwt "$MAGPIE_OIDC_TOKEN" --url "$MAGPIE_URL")"
     ```
- **Multica `0.17.3` 结构化属性与 Workflow Handoff**：`MulticaAdapter` 与 `multica-notify` 默认以 Expand-Contract 方式同步 5 项强类型属性（`risk_tier`、`mr_iid`、`work_item`、`allowed_paths`、`ci_status`）及 `workflow` 状态交接，同时保留 Markdown 卡片解析兜底与 HTTP 400/422 自动降级（可通过 `AI_DEVKIT_MULTICA_TYPED_PROPERTIES=0` 显式关闭）。
- **Omnibus `gitlab.rb` & PostgreSQL 18.7 基线**：升级至 GitLab 19.7 + PostgreSQL 18.7 时，将已废弃的 `nginx[*]` 键迁移至 `gitlab_rails['nginx'][*]`，并在 GitLab Runner 19.7 配置中结合 `concurrent` 调优 `request_concurrency`（参见 [deploy/rancher/gitlab/README.md](../deploy/rancher/gitlab/README.md)）。
