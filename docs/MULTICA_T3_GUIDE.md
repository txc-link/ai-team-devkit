# T3 Code + Multica 双向协作、WIP 镜像与知识库同步指南 (v2.0)

## 1. 多 Harness WIP 看板镜像

`ai-devkit hooks` 会在 common gitdir 安装非阻塞 `post-checkout` / `post-commit` Hook。所有 linked worktree 自动识别 Harness 类型（`t3-code`、`codex`、`antigravity`、`orca`、`cursor`、`claude`、`local-git`），并在 Multica 创建未指派的 `[WIP]` 卡片（`in_progress`，绝不抢占本地开发）；打开 PR/MR 后原地升格为 `[MR !XX]`，合入默认分支后自动置为 `done`。

## 2. 防跨项目串台守卫

在 `.ai-devkit.yml` 中设置 `project.slug` 与 `project.env_prefix`，`dispatch` 与 `wip-sync` 会先校验当前 `origin` 远端与 `project.slug` 一致，不匹配立即 fail-closed 拦截。

## 3. 配置驱动单向知识库镜像（`ai-devkit kb-sync`）

在 `.ai-devkit.yml` 配置 `multica.kb_root_folder_id` 与 `multica.kb_mirrors` 后即可执行单向同步：
```bash
ai-devkit kb-sync sync-git --dry-run
ai-devkit kb-sync sync-git
ai-devkit kb-sync publish-report --title "周报" --file report.md
```
Git 始终保持唯一权威源，同步仅更新带有镜像锚点的只读文档，绝不覆盖团队成员创建的人工活文档。

## 4. T3 Code MetaMCP 接入注意

`ai-devkit sync --sync-mcp` 自动配置 `.cursor/mcp.json` 与 `~/.codex/config.toml`（纯环境变量引用，零明文密钥），绝不篡改 T3 Code 的 `settings.json`。T3 Code 内请调用 `t3_mcp_server_update` 注册对应端点。
