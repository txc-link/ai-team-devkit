---
name: ai-autopilot
description: Always-on end-to-end engineering autopilot across T3 Code, Antigravity, Codex, Claude Code, Cursor, and Multica Sandbox. Automatically routes Mode A (local zero-manual-step branch -> implement -> gates -> <=2-round repair -> trailer commit -> GitLab MR) vs Mode B (async Multica cloud dispatch).
---

# AI Autopilot Protocol

## Step 1 — Auto-Route Mode A vs Mode B (1-Line Announcement)
- **Mode A (Default Local Autopilot)**: Interactive coding, bugfixes, features, Tier-3 one-way doors (migrations, auth, CI, gates), or cross-module refactors.
- **Mode B (Async Multica Cloud Dispatch)**: Bounded `Tier-1`/`Tier-2` (`<= 8` files, `<= 350` lines) background or parallel batch tasks when `MULTICA_TOKEN` is configured:
  ```bash
  ai-devkit dispatch create --title "<title>" --tier Tier-2 --scope "<dir>" --assign-sandbox
  ```

## Step 2 — Isolated Branch & WIP Board Mirroring
- Always work on an isolated branch or Git worktree (`ai/*`, `feat/*`, `fix/*`) based on `origin/main` (never commit directly to `main`).
- Optionally mirror active worktree to Multica `in_progress`: `ai-devkit wip-sync --current --quiet`.

## Step 3 — Implement & Mechanical Verification (<= 2 Repair Rounds)
1. Implement minimal, cohesive changes respecting `AGENTS.md` and configured module boundaries.
2. Run:
   ```bash
   ai-devkit gates --format agent
   ai-devkit onboard --skip-gates
   ```
   plus targeted unit/integration tests.
3. On failure, follow `[AGENT_REPAIR]` hints for at most **2 automated rounds**; if still red, escalate to human with exact diagnostics. Never inflate baselines or bypass gates.

## Step 4 — Trailer Commit & GitLab MR Delivery
- Commit with mandatory trailers:
  ```text
  AI-Author-Model: <claude|codex|gemini|human>
  Work-Item: <ID or ADHOC>
  ```
- Push branch and open a GitLab MR with Risk Tier, Machine Proof of Work, and (for Tier-3) Rollback Plan + 2–3 Reverse Self-Check Questions. Never auto-merge unless explicitly instructed by the user.
