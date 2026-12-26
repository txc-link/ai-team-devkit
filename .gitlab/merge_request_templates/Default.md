## Summary

- **Work-Item**: `<DEVKIT-xxx 或 ADHOC>`
- **AI-Author-Model**: `<claude | codex | gemini | human>`
- **Risk Tier**: `<Tier-1 | Tier-2 | Tier-3>`
- **Independent-Reviewer**: `<跨厂商独立审阅模型/审阅人，未审保留占位>`
- **Review-Verdict**: `<APPROVE | MINOR_REVISION | MAJOR_REVISION | REJECT>`
- **Reviewed-SHA**: `<HEAD SHA verified by Team-A>`

### 变更内容与原因
- 

## Machine Proof of Work (PoW)

- [ ] `python3 -m ai_devkit gates --format agent`（PASS）
- [ ] `python3 -m ai_devkit onboard --skip-gates`（PASS）
- [ ] `python3 -m unittest discover -s tests -v`（PASS）

## 合入队列分级说明

| 分级 | 范围 | 合入方式 |
| :--- | :--- | :--- |
| `Tier-1` | 纯文档 / 测试 / 模板 | CI 全绿 + AI 评审 `0 P1` 后可自动入队 |
| `Tier-2` | 常规模块 / 工具代码 | CI 全绿 + 独立审阅通过后可入队 |
| `Tier-3` | CI / 门禁 / `.ai-devkit.yml` / 发布配置 | 必须人工评审贴 `tier3:approved` + 回滚预案 |

## 不可逆变更补充（CI / 门禁 / 配置变更必填）

- **Rollback Plan（回滚方案）**：`<git revert steps>`
- **Reverse Self-Check Questions（给人工评审者的 2–3 个反向自检问题）**：
  1. 
  2. 
