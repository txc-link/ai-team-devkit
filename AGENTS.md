# Engineering Operating Contract (`ai-team-devkit`)

- Pure Python >= 3.11 standard library (`dependencies = []` in `pyproject.toml`). Zero third-party runtime dependencies.
- Zero hardcoded internal IPs, company slugs, private home paths, or real tokens anywhere in the repository.
- Keep every Python module strictly `<= 800` lines, zero circular imports, and zero undefined symbols.
- All commits and PRs include Git trailers: `AI-Author-Model: <claude|codex|gemini|human>` and `Work-Item: <ID>`.
- Never inflate shrink-only baselines or bypass mechanical gates. Never auto-merge without explicit user approval.
- Follow Three-Tier PR Cadence (**Tier A** reuse open PR, **Tier B** batch micro-edits or keep `--draft` until ready, **Tier C** immediate Ready PR for bugfixes/milestones/Tier-3) and Upstream-First: universal workflow, template, and SDK changes land in `ai-team-devkit` first.

## Three-Repo Boundary & One-Way Evolution Contract

- **Three-Layer Ownership**:
  1. `ai-team-devkit` (Upstream Engine): pure-stdlib CLI/CI/gates, reusable templates, and parameterized image recipes (`deploy/rancher/`). Zero private IPs, secrets, or business-repo hardcoding.
  2. `ailink-gitops` (Declarative GitOps Manifests): cluster YAML/Helm values, pinned image tags, and secret/env wiring only; never fork or inline reusable DevKit Python loops (invoke `python3 -m ai_devkit ci radar-daemon`).
  3. Consumer Host Repos (Thin Business Shells): `.ai-devkit.yml`, thin workflow callers, and domain-specific tests/hooks only.
- **Upstream-First**: universal CLI commands, CI workflows, templates, and image recipes land in `ai-team-devkit` first; never patch cluster ConfigMaps or consumer copies as the primary source of truth.
- **Expand-Contract for Breaking Interfaces**: breaking CLI flags, config keys, or public Python APIs must ship in two steps — **Expand** (introduce the new surface with backward-compatible aliases/fallbacks) → migrate GitOps and consumer repos → **Contract** (remove deprecated surface in a later release).
- **Release & PR Order (`devkit → gitops → consumer`)**: merge & tag `ai-team-devkit` (`vX.Y.Z`) → run `release.yml` and `build-rancher-images.yml` → merge the GitOps image/manifest bump PR → update consumer host repos.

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
| `two-team-sod-enforcement` | PR/MR two-team metadata enforces cross-vendor reviewer exclusivity, verdict validity, and commit trailer consistency. | `ai_devkit/gates/two_team_sod.py`, `ai_devkit/gates/mr_hygiene.py` | `E3` |
