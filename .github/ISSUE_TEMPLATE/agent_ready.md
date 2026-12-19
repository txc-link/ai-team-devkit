---
name: 3-Minute Agent-Ready Task
about: 边界清晰的 Tier-1 / Tier-2 可派单任务契约
labels: agent-ready
---

# 3-Minute Agent-Ready Task Contract

## 1. 模块边界（Single-Module Scope）
- **允许修改目录 / 文件**：`<e.g., ai_devkit/ci/>`
- **目标 Diff 预算**：净业务代码 `<= 350` 行、`<= 8` 个文件

## 2. I/O 与行为契约（I/O Contract）
- **输入 / 触发路径**：`<CLI / function signature>`
- **期望输出 / 不变量**：`<pure stdlib, zero internal leaks, <=800L>`

## 3. 机器可验断言
- [ ] `python3 -m unittest discover -s tests -v`
- [ ] `python3 -m ai_devkit gates --format agent`

## 4. 风险分级（Risk Tier）
- [ ] `Tier-1`
- [ ] `Tier-2`
- [ ] `Tier-3`
