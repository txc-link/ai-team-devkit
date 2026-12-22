# Roadmap (`ai-team-devkit`)

**English** | [简体中文](ROADMAP.zh-CN.md) · [← Back to README](README.md) · [Tracking Issue #38](https://github.com/txc-link/ai-team-devkit/issues/38)

This roadmap charts the evolution of `ai-team-devkit` from **`v2.0.0`** through **`v3.0.0`**, helping teams progress safely across four maturity stages:

> **L2** (Mechanical Guardrails) → **L3** (Verified Heterogeneous Two-Team Autonomy) → **L3.5** (Multi-Stack & Pluggable Orchestration) → **L4** (Spec-First Autonomous Engineering Factory)

---

## North-Star Vision & Engineering Invariants

Every milestone in this roadmap preserves four non-negotiable invariants:

1. **Pure Python >= 3.11 standard library** (`dependencies = []` in [pyproject.toml](pyproject.toml)). Zero third-party runtime dependencies.
2. **Small, acyclic modules**: every Python module strictly `<= 800` lines, zero circular imports, zero undefined symbols.
3. **Expand-Contract evolution**: breaking CLI flags, config keys, or public APIs always ship backward-compatibly first, migrate downstream GitOps and consumer repos, and remove deprecated shims only in a later major release.
4. **Trust Boundary Iron Law**: orchestrators coordinate execution state only; **only Forge-signed, deterministic evidence** grants merge eligibility.

One-way release order: **`ai-team-devkit` → GitOps repo → consumer repos**.

---

## Three-Layer Architecture & Trust Boundaries

```text
Layer 1: Immutable Judge & Source of Truth (ai-team-devkit · Git / CI · pure stdlib)
  gates/ (anti_cheat + test_integrity + diff_coverage + external_ratchet + allowed_paths + two_team_sod)
  acceptance/holdout_runner (out-of-repo read-only black-box checks) + ci/diff_mutation (bounded AST mutation)
  mq_policy + mq_safety (default-branch red freeze / pause) + northstar (7d escape rate) + radar_daemon
  Iron Law: orchestrator status never overrides Forge-signed deterministic evidence.
        │
        │ devkit.event/v1 & devkit.task/v1 (JSON)
        ▼
Layer 2: Pluggable Orchestration Protocol (ai_devkit/orchestration/)
  contracts.py + dispatcher.py (submit / observe / steer / cancel)
  ├── multica_adapter.py          [First-class full L4 backend]
  ├── github_workflow_adapter.py  [Zero external platform L3 fallback]
  └── webhook_adapter.py          [HMAC replay-safe custom scheduler SPI]
  Closed loops: review_loop / planner + leases / self_heal / entropy_loop
        │
        │ REST / Webhook / Git Ref CAS
        ▼
Layer 3: Execution & Human Cockpit (Optional)
  Kanban / Spec-Approved / Mid-run Steering / KB mirror + isolated Reviewer / Fixer / Planner / GC pods
  Magpie Hub: /mcp/<role> role-sliced tool allowlists (<= 15 tools) + hard runtime budgets
```

---

## Milestone Overview Matrix

| Milestone | Focus | Status | Tracking Issues | Release Order | Quantifiable Exit Criteria |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`v2.0 – v2.3`** | Dual-Forge Core, Gates & Merge Queue | ✅ Shipped | — | `devkit` → GitOps repo → consumer repos | Dual-Forge CI, shrink-only gates, serial MQ, two-stage review, Flight Radar, Rancher IaC live. |
| **`v2.4.0 – v2.4.1`** | Two-Team SoD, Split & Red-Team Hardening | ✅ Shipped | [#21](https://github.com/txc-link/ai-team-devkit/issues/21), [#33](https://github.com/txc-link/ai-team-devkit/issues/33) | `devkit` only | Cross-vendor SoD & Evolution CLI live; top-4 modules split (`0` SCC, compatible APIs); 6 red-team bypass regressions blocked. |
| **`v2.5.0 – v2.5.1`** | Trusted Autonomous L3 & Cockpit v2 | ✅ Shipped *(Current)* | [#28](https://github.com/txc-link/ai-team-devkit/issues/28), [#29](https://github.com/txc-link/ai-team-devkit/issues/29), [#30](https://github.com/txc-link/ai-team-devkit/issues/30), [#34](https://github.com/txc-link/ai-team-devkit/issues/34), [#49](https://github.com/txc-link/ai-team-devkit/pull/49) | `devkit` → GitOps repo → consumer repos | Test-integrity + stdlib diff-coverage; independent Reviewer Bot HMAC attestation; 7d escape rate + `Allowed-Paths`; 4-tier `--profile` + compact Cockpit v2. |
| **`v2.6.0`** | L3.5 Multi-Stack & Pluggable Orchestration | 🚧 Next | [#31](https://github.com/txc-link/ai-team-devkit/issues/31), [#32](https://github.com/txc-link/ai-team-devkit/issues/32), [#35](https://github.com/txc-link/ai-team-devkit/issues/35) | `devkit` + role/stack images → GitOps repo → consumer repos | TS/Go/Rust sample `init --profile l3-lite` to visual PoW PR `<= 10m`; Multica-free autofix loop green; unattended `PR Ready → Review → Attest → Enqueue` loop; Skill hash invalidates stale sessions 100%. |
| **`v2.7.0`** | L4 Out-of-Repo Acceptance & Factory Loop | 🧭 Planned | [#36](https://github.com/txc-link/ai-team-devkit/issues/36), [#37](https://github.com/txc-link/ai-team-devkit/issues/37) | `devkit` → GitOps repo (secrets/CronJob) → consumer repos | Holdout isolates malicious `conftest.py` & fails closed; diff mutation `<= 12` mutants / `<= 120s`; overlapping DAG cards serialize while disjoint cards parallelize; main-red auto-freezes + opens Draft Revert PR. |
| **`v3.0.0`** | Contract Cleanup & L4 GA | 🎯 Target GA | Opened after `v2.7.x` migration | `devkit v3.0.0` → GitOps repo → consumer repos | `>= 300L` net cleanup of deprecated shims; all 5 language stacks GA; 7-day auto-merge escape rate **`< 2%`**. |

---

## Detailed Milestone Breakdown

### Shipped: `v2.0.0 – v2.5.1`

- **`v2.0.0 – v2.3.1` (Foundation)**: Dual-Forge GitHub/GitLab abstraction, shrink-only mechanical gate engine, tiered serial merge queue with Slash commands, `<3s` `conflict-fast-fail`, `patch-id` `rebase-reuse`, two-stage P1-only review, `dep-cache`, `parallel-pytest`, `frontend-smoke-qa`, Flight Radar, and sanitized Rancher/ARC/Multica IaC templates.
- **`v2.4.0 – v2.4.1` (Two-Team SoD & Hardening)**: Native cross-vendor Two-Team SoD gate, `evolution record|list` ledger CLI, safe `worktree-gc`, zero-breaking split of the top-4 oversized modules ([#21](https://github.com/txc-link/ai-team-devkit/issues/21)), and Red-Team P0.5 hardening sealing 6 bypass vectors ([#33](https://github.com/txc-link/ai-team-devkit/issues/33)).
- **`v2.5.0 – v2.5.1` (Trusted L3 & Cockpit v2)**:
  - **Test-Integrity Ratchet & Diff Coverage** ([#28](https://github.com/txc-link/ai-team-devkit/issues/28)): blocks unreasoned skips/assertion drops and evaluates diff-scoped coverage from standard JSON/XML reports with zero code execution.
  - **Independent Reviewer Bot Kit** ([#29](https://github.com/txc-link/ai-team-devkit/issues/29)): `reviewer-app-manifest`, `submit-bot-review`, and HMAC-SHA256 attestation preventing author self-approval.
  - **7-Day Auto-Merge Escape Rate & `Allowed-Paths`** ([#30](https://github.com/txc-link/ai-team-devkit/issues/30)): tracks post-merge reverts/hotfixes with 3-signal downgrade advisory Issues and enforces declared edit scopes.
  - **4-Tier `--profile` & Cockpit v2** ([#34](https://github.com/txc-link/ai-team-devkit/issues/34)): progressive `l2` / `l3-lite` / `l3-full` / `l4-multica` scaffolding and readiness checks, Schema v2.5, and delta-first Cockpit v2.
  - **L3-Full Autonomous Bot Alignment** ([#49](https://github.com/txc-link/ai-team-devkit/pull/49)): aligned reviewer App scope, HMAC model granularity, and autonomous bot SoD validation.

### Next: `v2.6.0` — L3.5 Multi-Stack & Pluggable Orchestration

- **First-Class Multi-Language Stacks & Generic `web_smoke_qa`** ([#31](https://github.com/txc-link/ai-team-devkit/issues/31)):
  - Expand `project.stacks` and `ci.{test,lint,build}_command` beyond Python to TypeScript/Node, Go, Rust, and Java with shrink-only `external_ratchet` wrappers (`tsc --noEmit`, `eslint`/`biome`, `go vet`, `cargo clippy`).
  - Generalize `frontend_smoke_qa.py` into configurable `web_smoke_qa` (`start_cmd`, `health_url`, `routes`) while keeping Next.js compatibility.
- **Pluggable Orchestration SPI (`ai_devkit/orchestration/`)** ([#32](https://github.com/txc-link/ai-team-devkit/issues/32)):
  - Decouple task dispatch (`submit`, `observe`, `steer`, `cancel`) into three built-in adapters: `multica` (full L4 backend), `github_workflow` (zero-external-platform autofix loop via `agent-autofix.yml`), and HMAC-signed `webhook` for custom schedulers.
  - Preserve existing 24h circuit breaker, per-PR caps, and Round-2 escalation.
- **Automated Heterogeneous Review Loop, Skill Fingerprinting & Role Isolation** ([#35](https://github.com/txc-link/ai-team-devkit/issues/35)):
  - `review_loop.py` automatically selects a strictly cross-vendor Reviewer Bot when a PR becomes Ready and green, dispatches review, and routes rejections back to an orthogonal Fix Bot under a unified `max_repair_rounds=2` cap (escalating Tier-3 or exhausted loops to `HUMAN_REQUIRED`).
  - Mid-run Steering accepts sanitized, rate-limited guidance from trusted members without allowing changes to budget, round caps, or SoD rules.
  - Content-hashed `skill_fingerprint` enables idempotent skill upserts (eliminating silent HTTP 409 skips) and invalidates stale agent sessions whenever skill content changes.
  - Parameterized Magpie Hub role slices (`/mcp/reviewer`, `/mcp/fixer`, `/mcp/planner`, `/mcp/gc`, `<= 15` tools/role) and per-role pod/PVC isolation templates.

### Planned: `v2.7.0` — L4 Out-of-Repo Acceptance & Autonomous Factory Loop

- **Out-of-Repo Read-Only Holdout Scenarios & Lightweight Diff Mutation** ([#36](https://github.com/txc-link/ai-team-devkit/issues/36)):
  - `ai-devkit acceptance holdout` checks out an external read-only holdout repository inside a protected CI job (inaccessible to coding-agent sandboxes), runs tests isolated from untrusted repository `conftest.py`/plugins, and fails closed on any checkout or execution error.
  - Opt-in AST `diff_mutation.py` mutates only changed functions with strict caps (**`<= 12` mutants, `<= 120s` timeout**), emitting `[AGENT_REPAIR]` when kill rate falls below `60%`.
- **L4 First Half — Spec-First DAG & Pre-Dispatch Path Leases** ([#37](https://github.com/txc-link/ai-team-devkit/issues/37)):
  - Backward-compatible `<!-- devkit-contract:v1 {...} -->` card metadata (`allowed_paths`, `depends_on`, `spec_id`, `skill_fingerprint`).
  - `planner.py` validates acyclic, bounded Epic Spec DAGs before creating `blocked` sub-cards after human `Spec-Approved` sign-off.
  - `leases.py` (`GitRefLeaseStore` via atomic Git/GitHub ref CAS, with local lock fallback) serializes overlapping paths, dispatches disjoint work in parallel, and auto-unlocks downstream cards on merge.
- **L4 Second Half — Main-Branch Self-Heal Triage & Persistent Entropy GC** ([#37](https://github.com/txc-link/ai-team-devkit/issues/37)):
  - Upgrade triage relay to emit HMAC-signed `devkit.event/v1` payloads.
  - `self_heal.py` triage tree: auto-freeze non-hotfix merges → retry infra flakes at most once → open a `draft=True` Revert PR for human approval on deterministic regressions → dispatch bounded `ci:hotfix` fixes (`<= 2` rounds) only for pre-authorized low-risk paths → escalate Tier-3 or unknown failures directly to humans.
  - `entropy_loop.py` periodically picks the highest-ROI disjoint debt item (`<= 200L`), enforces `verify_strict_shrink()`, respects weekly quotas/pause switches, and logs human rejections/escapes back to `evolution` and Multica KB.

### Target GA: `v3.0.0` — Contract Cleanup & L4 GA

- Complete the **Contract** phase by removing deprecated Expand-Contract compatibility shims (`>= 300L` net deletion).
- Promote all 5 language stacks (`python`, `typescript`, `go`, `rust`, `java`) to GA.
- Sustain a **7-day auto-merge escape rate `< 2%`**.

---

## Explicit Non-Goals (Anti-Overengineering Guardrails)

These four items are intentionally **out of scope**:

1. **No whole-repo or unbounded mutation testing**: only opt-in, diff-scoped function checks capped at `<= 12` mutants and `<= 120s`.
2. **Agents never relax gate thresholds, inflate baselines, or auto-merge reverts**: auto-freezing merges and opening Draft Revert PRs are safe to automate; loosening guardrails or merging reverts always requires human sign-off.
3. **No "LLM judge committee voting / self-learned reward models"**: deterministic evidence (cryptographic signatures, `patch-id`, coverage reports, holdout contracts) always outranks multi-LLM scoring.
4. **No heavy Digital Twin Universe for standard services**: out-of-repo read-only Holdout Scenarios plus lightweight container contract tests deliver the high-ROI safeguards first.

---

## How to Follow or Contribute

- Track overall progress in **[Issue #38](https://github.com/txc-link/ai-team-devkit/issues/38)** and milestone issues listed above.
- Propose adjustments or claim a scoped slice via [GitHub Issues](https://github.com/txc-link/ai-team-devkit/issues).
- Follow the contributor invariants and verification commands in [AGENTS.md](AGENTS.md).
