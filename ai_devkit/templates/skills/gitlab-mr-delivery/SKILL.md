---
name: gitlab-mr-delivery
description: Prepare, verify, and submit disciplined GitLab Merge Requests with small diff caps, Git trailers, machine-verifiable Proof of Work, Risk Tier grading, and a strict 2-round CI self-repair ceiling.
---

# GitLab MR Delivery Contract

1. **Diff Discipline**: Keep `ai/*` MRs `<= 350` net business lines and `<= 8` business files; split larger initiatives into logical commits or stacked MRs.
2. **Mandatory Trailers**: Every commit must carry:
   - `AI-Author-Model: <claude|codex|gemini|human>`
   - `Work-Item: <issue-or-card-id>`
3. **Machine Proof of Work (PoW)**: Paste real command outputs for `ai-devkit gates --format agent`, `ai-devkit onboard --skip-gates`, and test suites. Never extrapolate unit tests to live database or browser runtime.
4. **Two-Team SoD & Merge Policy**: Populate `Independent-Reviewer` and `Review-Verdict` (`APPROVE | MINOR_REVISION | MAJOR_REVISION | REJECT`) from a cross-vendor reviewer. With `auto_tier2_two_team: true`, verified Tier-2 MRs may auto-enqueue; **Tier-3 One-Way Doors** always require human `tier3:approved`, explicit Rollback Plan, and 2–3 Reverse Self-Check Questions.
5. **Post-Review Hygiene & CI Repair Ceiling**: Cap automated CI repair iterations at **2 rounds**; record recurring defects via `ai-devkit evolution record` and clean merged worktrees via `ai-devkit worktree-gc`.
