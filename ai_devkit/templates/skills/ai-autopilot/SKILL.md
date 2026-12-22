---
name: ai-autopilot
description: Always-on end-to-end engineering autopilot across T3 Code, Antigravity, Codex, Claude Code, Cursor, and Multica Sandbox. Automatically routes Mode A (local zero-manual-step branch -> implement -> gates -> <=2-round repair -> trailer commit -> GitHub PR / GitLab MR) vs Mode B (async Multica cloud dispatch).
---

# AI Autopilot Protocol

## Step 1 — Auto-Route Mode A vs Mode B (1-Line Announcement)
- **Mode A (Default Local Autopilot)**: Interactive coding, bugfixes, features, Tier-3 one-way doors (migrations, auth, CI, gates), or cross-module refactors.
- **Mode B (Async Multica Cloud Dispatch)**: Bounded `Tier-1`/`Tier-2` (`<= 8` files, `<= 350` lines) background or parallel batch tasks when `MULTICA_TOKEN` is configured:
  ```bash
  ai-devkit dispatch create --title "<title>" --tier Tier-2 --scope "<dir>" --assign-sandbox
  ```

## Step 2 — Isolated Branch & Multi-Harness WIP Board Mirroring
- Always work on an isolated branch or Git worktree (`ai/*`, `feat/*`, `fix/*`) based on `origin/main` (never commit directly to `main`).
- Mirror active worktree (T3 Code / Codex / Antigravity / Orca) to Multica `in_progress`: `ai-devkit wip-sync --current --quiet` (or install shared Git hooks once with `ai-devkit hooks`).
- Before touching shared hotspots, check overlaps: `ai-devkit radar overlaps`.

## Step 3 — Implement & Mechanical Verification (<= 2 Repair Rounds)
1. Implement minimal, cohesive changes respecting `AGENTS.md` and configured module boundaries.
2. Run:
   ```bash
   ai-devkit gates --format agent
   ai-devkit onboard --skip-gates
   ```
   plus targeted unit/integration tests.
3. On failure, follow `[AGENT_REPAIR]` hints for at most **2 automated rounds**; if still red, escalate to human with exact diagnostics. Never inflate baselines or bypass gates.

## Step 4 — Trailer Commit, Three-Tier PR Cadence & T3 Code Sync
- **Three-Tier PR Cadence (deliver by semantic slice, not per session)**:
  - **Tier A (Reuse Open PR)**: If the current branch already has an open PR/MR, `commit + push` directly onto it; never open duplicate PRs for the same feature or milestone.
  - **Tier B (Batch Micro-Edits)**: For exploratory tweaks or intermediate WIP, verify locally and commit on the branch (or keep a single `gh pr create --draft` PR so heavy CI and AI review stay muted until `gh pr ready`), opening/marking Ready once a coherent slice (`<= 350` net lines) is complete.
  - **Tier C (Open PR Immediately)**: Independent bugfixes, accepted milestones, Tier-3 one-way doors, Mode B cloud dispatches, or explicit user PR requests open a Ready PR + `link_pull_request`.
- Commit with mandatory trailers:
  ```text
  AI-Author-Model: <claude|codex|gemini|human>
  Work-Item: <ID or ADHOC>
  ```
- Push branch and open a GitHub PR (`gh pr create`; use `--draft` for WIP until `gh pr ready`) or GitLab MR (`glab mr create`) with Risk Tier, Machine Proof of Work, and (for Tier-3) Rollback Plan + 2–3 Reverse Self-Check Questions.
- For L3 cross-vendor independent review, follow [.agents/skills/two-team-delivery/SKILL.md](../two-team-delivery/SKILL.md) to dispatch a different-family Team-A reviewer, populate `Independent-Reviewer` / `Review-Verdict` on the PR/MR body, record high-signal intercepted defects via `ai-devkit evolution record`, and clean merged local worktrees with `ai-devkit worktree-gc`.
- In T3 Code, immediately invoke `link_pull_request` after creating/pushing a PR/MR (and `watch_pull_request` when monitoring CI/reviews). Always query live forge API (`gh pr view` / `glab mr view`) before reporting merge status.
- Never auto-merge unless explicitly instructed by the user.
