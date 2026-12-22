---
name: github-pr-delivery
description: >-
  Prepare, verify, and submit disciplined Pull Requests to GitHub using gh CLI
  with small diff caps, Git trailers, machine-verifiable Proof of Work,
  Tier-1/2/3 risk grading, slash-command merge queue integration, and a strict
  2-round CI autofix ceiling.
---

# GitHub PR Delivery Contract

Prefer `gh` CLI for routine GitHub operations to keep context lean.

## Pre-Flight Hygiene
- Branch from fresh `origin/main` (`ai/<work-item>-<slug>`, `feat/<slug>`, or `fix/<slug>`). Never push directly to `main`.
- Keep AI-authored PRs bounded (`<=350` net business lines, `<=8` files, `<=3` concurrent pending PRs).
- Check cross-worktree collisions first: `ai-devkit radar overlaps`.
- In T3 Code, call `link_pull_request` right after creating or pushing a PR, and verify live state with `gh pr view <num> --json url,state,mergeStateStatus,statusCheckRollup` before reporting status.

## Mandatory Commit Trailers
```text
AI-Author-Model: <claude|codex|gemini|human>
Work-Item: <issue-or-card-id>
```

## Two-Team SoD & Merge Queue Policy
- Include single non-placeholder lines for `Independent-Reviewer` and `Review-Verdict` (`APPROVE | MINOR_REVISION | MAJOR_REVISION | REJECT`) in the PR body once reviewed by a different model vendor family; editing the PR body triggers the lightweight `PR Hygiene` (`edited`) check.
- When `auto_tier2_two_team: true`, non-Draft Tier-2 PRs with green CI, zero unresolved threads, AI review `0 P1`, and verified two-team `APPROVE` enter the serial rebase queue automatically. Tier-3 PRs remain hard-blocked on human `tier3:approved`.

## Slash Commands & Labels
- `/enqueue` (or `mq:ready` / Approve / 👍) — Enter serial rebase merge queue.
- `/rebase` — Trigger server-side branch update.
- `/approve-tier3` (or `tier3:approved`, Maintainer/Admin only) — Sign off Tier-3 one-way doors.
- `/fix-review` (or `ai:fix-review`) / `/fix-conflict` (or `ai:fix-conflict`) — Dispatch remediation task.

## Post-Review Hygiene & CI Self-Repair Ceiling
- Allow at most **2 automated repair iterations** per PR on CI failure; escalate to a human reviewer with diagnostics if still failing.
- Record intercepted defects with `ai-devkit evolution record --defect-class <slug> --summary "<rule>" --level E2 --gate-path <path> --pr "#<N>"`.
- Clean merged/remote-deleted local worktrees via `ai-devkit worktree-gc` (dry-run) then `ai-devkit worktree-gc --apply`.
