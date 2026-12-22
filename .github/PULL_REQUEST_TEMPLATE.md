## 变更摘要

- **关联工单（Work-Item）**：`<DEVKIT-xxx 或 ADHOC>`
- **作者模型（AI-Author-Model）**：`<claude | codex | gemini | human>`
- **风险分级（Risk Tier）**：`<Tier-1 | Tier-2 | Tier-3>`
- **独立审阅（Independent-Reviewer）**：`<跨厂商独立审阅模型/审阅人，未审保留占位>`
- **审阅结论（Review-Verdict）**：`<APPROVE | MINOR_REVISION | MAJOR_REVISION | REJECT>`
- **审阅基线（Reviewed-SHA）**：`<审阅通过时的 HEAD SHA，未审保留占位>`

### 改了什么 & 为什么改
- 

## 机器可验交付证据（Proof of Work）

- [ ] `python3 -m unittest discover -s tests -v`（PASS）
- [ ] `python3 -m ai_devkit gates --format agent`（PASS）

## 不可逆变更补充（CI / 门禁变更必填）

- **回滚方案（Rollback Plan）**：`<git revert steps>`
- **反向自检问题（2–3 个）**：
  1. 
  2. 
