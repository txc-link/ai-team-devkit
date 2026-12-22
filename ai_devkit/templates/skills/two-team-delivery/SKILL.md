---
name: two-team-delivery
description: Universal L3 heterogeneous two-team delivery protocol with cross-vendor Separation of Duties (SoD), bounded review convergence, PR/MR metadata verification, autonomous Tier-2 merge queue, strict Tier-3 human gates, evolution ledger capture, and safe worktree cleanup.
---

# Two-Team Delivery Protocol (L3)

Use this protocol on any repository bootstrapped with `ai-team-devkit` to deliver changes with independent cross-vendor verification and mechanical gates.

## 1. Roles & Vendor Separation of Duties (SoD)
- **Team-B (Implementer)**:
  - Works on an isolated branch or Git worktree rebased onto fresh `origin/main`.
  - Runs `ai-devkit gates --format agent`, `ai-devkit onboard --skip-gates`, and relevant tests.
  - Commits with authoritative Git trailers:
    ```text
    AI-Author-Model: <claude|codex|gemini|deepseek|glm|human>
    Work-Item: <ID or ADHOC>
    ```
  - Opens a PR/MR (keeping Draft while WIP, Ready once a coherent slice `<=350` net business lines is verified).
- **Team-A (Independent Reviewer)**:
  - **MUST** belong to a different model vendor family than Team-B (e.g., `anthropic` vs `google` vs `openai` vs `deepseek` vs `glm`).
  - Reviews the actual diff, edge cases, security boundaries, and real Proof of Work inside an isolated context (separate review agent / session / `delegate_task`).
  - Never rubber-stamps without checking diff and verification outputs.

## 2. Bounded Convergence & PR/MR Metadata
- Team-A emits one of `APPROVE | MINOR_REVISION | MAJOR_REVISION | REJECT`.
- Allow at most **2–3 revision rounds** before escalating to a human reviewer with clear diagnostics.
- Record single non-placeholder lines in the PR/MR description (never duplicate lines or spoof `AI-Author-Model`):
  ```markdown
  - **Independent-Reviewer**: `<vendor model / reviewer id>`
  - **Review-Verdict**: `<APPROVE | MINOR_REVISION | MAJOR_REVISION | REJECT>`
  - **Reviewed-SHA**: `<HEAD SHA verified by Team-A>`
  ```
- Bind approvals to the exact reviewed commit via `Reviewed-SHA` (or `Reviewed-Patch-ID` to reuse approval across pure rebases). Enable `strict_reviewer_identity: true` (and optional `trusted_review_actors`) so merge queues verify an independent non-author PR Review / structured comment matching HEAD.
- Updating the PR body automatically triggers lightweight `PR Hygiene` (`pull_request: [edited]`) and immediate merge-queue re-evaluation.
- Emergency controls: set `AI_DEVKIT_MQ_PAUSE=1` (or `<ENV_PREFIX>_MQ_PAUSE=1`) to halt the merge queue immediately. Default-branch red CI automatically freezes non-hotfix merges (`ci:hotfix` / `revert` labels bypass freeze).

## 3. Risk-Tier Merge Rules
- **Tier-1** (docs/tests/templates): Auto-enqueues when non-Draft, CI green, zero unresolved threads, and AI review reports `0 P1`.
- **Tier-2** (standard modules/tools):
  - Default (manual enqueue): `/enqueue`, `mq:ready`, Approve, or 👍.
  - L3 autonomous (`auto_tier2_two_team: true`): Auto-enqueues for serial rebase-merge when non-Draft + CI green + zero unresolved threads + AI review `0 P1` + native two-team SoD `Review-Verdict: APPROVE` matching commit trailers.
- **Tier-3** (migrations, auth/OIDC/session, CI workflows, gates, release config):
  - **ALWAYS hard-blocked** from autonomous merge. Requires explicit human Maintainer/Owner `tier3:approved` (`/approve-tier3`), Rollback Plan, and 2–3 Reverse Self-Check Questions.

## 4. Post-Review Evolution & Worktree Cleanup
- Record recurring or high-signal defects caught in review so future PRs fail mechanically:
  ```bash
  ai-devkit evolution record --defect-class <slug> --summary "<invariant>" --level E2 --gate-path <path> --pr "#<N>" --work-item <ID>
  ```
- Periodically clean merged or remote-deleted local worktrees (dry-run first, never forces dirty/open-PR worktrees):
  ```bash
  ai-devkit worktree-gc
  ai-devkit worktree-gc --apply
  ```
