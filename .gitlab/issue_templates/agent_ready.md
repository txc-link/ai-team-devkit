# 3-Minute Agent-Ready Task Contract

## 1. 模块边界（Single-Module Scope）
- **允许修改目录 / 文件**：`<e.g., ai_devkit/ci/>`
- **严禁触碰目录 / 文件**：`ai_devkit/gates/`, `tools/gates/baselines/` (unless explicitly Tier-3)
- **目标 Diff 预算**：净业务代码 `<= 350` 行、`<= 8` 个文件

## 2. I/O 与行为契约（I/O Contract）
- **输入 / 触发路径**：`<CLI / function signature>`
- **期望输出 / 不变量**：`<pure stdlib, zero internal leaks, <=800L>`

## 3. 机器可验断言（Machine-Verifiable Assertions）
- [ ] `python3 -m unittest discover -s tests -v`
- [ ] `python3 -m ai_devkit gates --format agent`
- [ ] `python3 -m ai_devkit onboard --skip-gates`

## 4. 风险分级（Risk Tier）
- [ ] `Tier-1`（纯文档 / 测试 / 模板）
- [ ] `Tier-2`（常规单模块功能或缺陷修复）
- [ ] `Tier-3`（单向门：CI / 门禁 / `.ai-devkit.yml` / 发布配置 — 必须人工评审与回滚方案）
