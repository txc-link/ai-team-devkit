---
name: gitlab-mr-delivery
description: Prepare, verify, and submit disciplined GitLab Merge Requests with small diff caps, Git trailers, machine-verifiable Proof of Work, Risk Tier grading, GitLab 19.7 native MCP tooling, and a strict 2-round CI self-repair ceiling.
---

# GitLab MR Delivery Contract

1. **Diff Discipline**: Keep `ai/*` MRs `<= 350` net business lines and `<= 8` business files; split larger initiatives into logical commits or stacked MRs.
2. **Mandatory Trailers**: Every commit must carry:
   - `AI-Author-Model: <claude|codex|gemini|human>`
   - `Work-Item: <issue-or-card-id>`
3. **Machine Proof of Work (PoW)**: Paste real command outputs for `ai-devkit gates --format agent`, `ai-devkit onboard --skip-gates`, and test suites. Never extrapolate unit tests to live database or browser runtime.
4. **GitLab 19.7 Native MCP Tools First (`/api/v4/mcp`, `mcp` scope)**:
   - **`validate_ci_file`**: Validate `.gitlab-ci.yml` or CI/CD Component inclusions (`include: component:`) before pushing or opening the MR.
   - **`apply_suggestion`**: When a reviewer or `ai-devkit ci mr-review` posts a deterministic localized ```` ```suggestion ```` block on an inline diff thread, prefer `apply_suggestion` over manual file rewrites so fixes land atomically and resolve cleanly.
   - **`save_merge_request_review`**: When acting as an independent reviewer, batch inline comments and native ```` ```suggestion ```` blocks into one structured MR review submission instead of noisy one-by-one notes.
   - **Work Items**: Prefer GitLab 19.7 Work Items tools (`get_work_item` / `create_work_item` / `update_work_item`) over legacy Issues APIs when linking work items and tracking subtasks.
   - **Expand-Contract Fallback**: On older self-hosted GitLab instances (`17.11`/`19.x` without `/api/v4/mcp`), fall back cleanly to `glab` CLI or GitLab REST API v4.
5. **Two-Team SoD, Discussion Resolution & Merge Policy**:
   - Populate `Independent-Reviewer` and `Review-Verdict` (`APPROVE | MINOR_REVISION | MAJOR_REVISION | REJECT`) from a cross-vendor reviewer (or let the Reporter-scoped Reviewer Bot submit HMAC-signed attestation via `ai-devkit ci submit-bot-review --forge gitlab`).
   - **`blocking_discussions_resolved` Gate**: The merge queue deterministically blocks MRs with unresolved resolvable discussion threads (`blocking_discussions_resolved=false` or unresolved `/discussions` threads). Always verify fixes and resolve every P1/review thread before re-enqueuing.
   - With `auto_tier2_two_team: true`, verified Tier-2 MRs may auto-enqueue; **Tier-3 One-Way Doors** always require human `tier3:approved`, explicit Rollback Plan, and 2–3 Reverse Self-Check Questions.
6. **Post-Review Hygiene & CI Repair Ceiling**: Cap automated CI repair iterations at **2 rounds**; record recurring defects via `ai-devkit evolution record` and clean merged worktrees via `ai-devkit worktree-gc`.
