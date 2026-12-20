# Engineering Operating Contract (`ai-team-devkit`)

- Pure Python >= 3.11 standard library (`dependencies = []` in `pyproject.toml`). Zero third-party runtime dependencies.
- Zero hardcoded internal IPs, company slugs, private home paths, or real tokens anywhere in the repository.
- Keep every Python module strictly `<= 800` lines, zero circular imports, and zero undefined symbols.
- All commits and PRs include Git trailers: `AI-Author-Model: <claude|codex|gemini|human>` and `Work-Item: <ID>`.
- Never inflate shrink-only baselines or bypass mechanical gates. Never auto-merge without explicit user approval.
- Follow Three-Tier PR Cadence (**Tier A** reuse open PR, **Tier B** batch micro-edits or keep `--draft` until ready, **Tier C** immediate Ready PR for bugfixes/milestones/Tier-3) and Upstream-First: universal workflow, template, and SDK changes land in `ai-team-devkit` first.

## Verification Commands

```bash
python3 -m unittest discover -s tests -v
python3 -m ai_devkit gates --format agent
```

## Rule-to-Enforcement Table

Keep synchronized with `tools/evolution/ledger.jsonl`.

| Defect Class | Invariant / Rule | Enforced By | Level |
| :--- | :--- | :--- | :--- |
| `architecture-cycle-and-bloat` | No files > 800 lines, no Python SCC cycles, no undefined symbols, no baseline inflation. | `.ai-devkit.yml`, `ai_devkit/gates/` | `E3` |
| `internal-reference-leak` | Zero hardcoded private IPs, org slugs, or secrets in tracked files. | `tests/test_onboard_and_skills.py` | `E2` |
