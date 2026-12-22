# ai-team-devkit

> A zero-dependency, pure-stdlib control plane for trustworthy AI-assisted team engineering across **GitHub Actions** and **GitLab CI**.

[![Release](https://img.shields.io/badge/release-v2.5.1-blue.svg)](https://github.com/txc-link/ai-team-devkit/releases)
[![Python](https://img.shields.io/badge/python-%3E%3D3.11-3776AB.svg)](https://www.python.org/)
[![Dependencies](https://img.shields.io/badge/dependencies-0%20third--party%20%28pure%20stdlib%29-brightgreen.svg)](pyproject.toml)
[![Forges](https://img.shields.io/badge/forges-GitHub%20Actions%20%7C%20GitLab%20CI-181717.svg)](#core-capabilities-v251)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

**English** | [简体中文](README.zh-CN.md) · [Roadmap](ROADMAP.md) · [Architecture](docs/ARCHITECTURE.md) · [Releases](https://github.com/txc-link/ai-team-devkit/releases)

---

## Why AI Team DevKit?

AI coding agents accelerate throughput dramatically—until their PRs hit shared repositories. Four failure modes show up in nearly every team:

- **Reward hacking & test weakening**: agents deleting assertions, adding `@skip` markers, or inflating baselines to turn CI green.
- **Self-approval & rubber-stamping**: the same model vendor or PR author approving its own diff without cryptographic commit binding.
- **Merge queue bottlenecks & rebase churn**: redundant CI reruns, silent merge conflicts, and unguarded default-branch regressions.
- **Toolchain fragmentation**: diverging skills, prompts, worktrees, and CI workflows across GitHub, GitLab, Claude Code, Codex, Cursor, T3 Code, and cloud sandboxes.

> **Core Iron Law:** Orchestrators coordinate execution; **only Forge-signed, deterministic evidence** grants merge eligibility.

**Design invariants:**
- **Pure Python >= 3.11 standard library** (`dependencies = []` in [pyproject.toml](pyproject.toml)).
- **No vendor lock-in**: runs standalone on GitHub Actions or GitLab CI—Multica and Rancher IaC are strictly optional.
- **Fail-closed by default**: missing base SHAs, shallow clones, invalid trailers, or tampered baselines always block rather than pass silently.
- **Zero internal hardcoding**: every repo slug, runner, domain contract, and mirror lives in `.ai-devkit.yml` and environment variables.

---

## Architecture at a Glance

```text
┌────────────────────────────────────────────────────────────────────────────┐
│ Layer 1 · Immutable Judge & Source of Truth (ai-team-devkit · Git / CI)    │
│  • Shrink-only gates: anti_cheat, test_integrity, diff_coverage,           │
│    allowed_paths, two_team_sod, file_sizes, py_cycles,                     │
│    py_undefined_symbols, module_boundaries, evolution_sync, repo_hygiene   │
│  • Risk-Tier SSOT (tier_policy) + Serial Merge Queue (mq_policy/mq_safety) │
│  • Review Cockpit v2 + North-Star 7d Escape Rate + radar_daemon            │
└────────────────────────────────────┬───────────────────────────────────────┘
                                     │ devkit.event/v1 & devkit.task/v1 (JSON)
                                     ▼
┌────────────────────────────────────────────────────────────────────────────┐
│ Layer 2 · Multi-Harness DX & Pluggable Orchestration                       │
│  • Local Flight Radar, AAIF Skills mirror (.agents/skills/), MetaMCP sync  │
│  • Deterministic Blueprints + Evolution Ledger (AGENTS.md <-> ledger.jsonl)│
│  • Upcoming (v2.6.0): orchestration/ SPI (Multica / GH Workflows / Webhook)│
└────────────────────────────────────┬───────────────────────────────────────┘
                                     │ REST / Slash commands / Git Ref CAS
                                     ▼
┌────────────────────────────────────────────────────────────────────────────┐
│ Layer 3 · Execution & Human Cockpit (Optional)                             │
│  • Developer harnesses: T3 Code, Codex, Claude Code, Cursor, Orca, AGY     │
│  • CI runners: GitHub Actions, GitLab CI, self-hosted ARC ScaleSets        │
│  • Optional Multica control plane + sanitized Rancher IaC (deploy/rancher/)│
└────────────────────────────────────────────────────────────────────────────┘
```

---

## Progressive Adoption Profiles (`L2` → `L4`)

Adopt incrementally with `ai-devkit init --profile <level>` and validate readiness with `ai-devkit onboard --target-level <level>`.

| Profile | Stage | What It Enables |
| :--- | :--- | :--- |
| `l2` | **Baseline Guardrails** | Shrink-only mechanical gates, risk-tier SSOT, PR/MR templates, AAIF skills, manual merge queue enqueue (`--profile l2`). |
| `l3-lite` | **Verified Two-Team Review** | Adds `require_two_team_review`, `require_reviewed_sha`, pinned CI loader (`tools/ci/_devkit_loader.py`), and lightweight `pr-hygiene.yml` (`--profile l3-lite`). |
| `l3-full` *(alias `--l3`)* | **Autonomous Tier-2 L3** | Adds `strict_reviewer_identity`, `auto_tier2_two_team`, `require_test_integrity`, and `two-team-review.yml` with independent Reviewer Bot HMAC attestation (`--profile l3-full`). |
| `l4-multica` | **Autonomous Factory Preview** | Adds `require_allowed_paths`, Multica control-plane readiness checks, and `multica-triage-relay.yml` (`--profile l4-multica`). |

---

## Core Capabilities (`v2.5.1`)

### 1. Shrink-Only Mechanical Gates (`ai-devkit gates`)
- **9 built-in gates** (8 enabled by default: `file_sizes`, `repo_hygiene`, `py_undefined_symbols`, `py_cycles`, `module_boundaries`, `evolution_sync`, `anti_cheat`, `mr_hygiene`; opt-in `filenames`) plus `gates.custom_gates` subprocess plugins.
- **Parallel execution & agent-friendly output**: `ThreadPoolExecutor` concurrency (`--workers`) and structured `[AGENT_REPAIR]` repair guidance (`--format agent`).
- **Anti-Cheat & Test-Integrity Ratchet**: rejects baseline inflation, `--ours` baseline rollbacks, shallow-clone base-SHA omissions, unauthorized edits to gates/CI workflows/config on `ai/*` branches, unreasoned `@skip` markers or net assertion drops, and optional pure-stdlib diff-scoped line coverage (`min_diff_coverage_pct`).
- **`Allowed-Paths` Scope Guard**: enforces declared file/directory boundaries parsed from the PR/MR body or `.agent-state/handoff.json`.
- **CI Loader Hard-Lock**: `loader_guard.py` fails closed if `AI_DEVKIT_ALLOW_DEV_VERSION` is enabled in `CI`, `GITHUB_ACTIONS`, or `GITLAB_CI`.

### 2. Native Cross-Vendor Two-Team SoD & Independent Reviewer Bot
- **Cross-vendor model family exclusivity**: verifies reviewer vendor family differs from Git `AI-Author-Model:` commit trailers across `anthropic`, `openai`, `google`, `deepseek`, `qwen`, `glm`, `meta`, `mistral`, and `human`.
- **Cryptographic commit binding**: binds approvals to `Reviewed-SHA`, or rebase-preserving `Reviewed-Patch-ID` (`git patch-id --stable`).
- **Independent Reviewer Bot kit**: `ai-devkit github reviewer-app-manifest` generates least-privilege App manifests; `ai-devkit ci submit-bot-review` submits independent approvals with optional HMAC-SHA256 attestation so authors cannot self-approve.

### 3. Dual-Forge Tiered Serial Merge Queue & Safety Controls
- **Unified GitHub Actions + GitLab CI kernel** (`ai_devkit/forge/`) with shared risk-tier SSOT (`ai_devkit/tier_policy.py`):
  - **Tier-1** (docs/tests/templates): auto-enqueues when CI is green, zero unresolved threads, and AI review reports `0 P1`.
  - **Tier-2** (standard runtime code): manual enqueue by default, or autonomous serial rebase-merge under `auto_tier2_two_team: true` with verified cross-vendor `APPROVE`.
  - **Tier-3** (migrations, auth/OIDC/session, CI workflows, gates, release config): **always hard-blocked** without explicit Maintainer `tier3:approved` (`/approve-tier3`), rollback plan, and reverse self-check questions.
- **Safety & flow controls**: default-branch red CI freeze (`mq_freeze_on_main_red`), emergency stop (`AI_DEVKIT_MQ_PAUSE=1`), `ci:hotfix`/`revert` bypass, non-bot role checks, and GitHub PR slash commands (`/enqueue`, `/rebase`, `/approve-tier3`, `/fix-review`, `/fix-conflict`).
- **Fast preflight & tamper-proof reuse**: `<3s` `conflict-fast-fail` (`git merge-tree --write-tree`) and `rebase-reuse` backed by `git patch-id --stable` and trusted CI artifacts.

### 4. Review Cockpit v2, North-Star Telemetry & CI Utilities
- **Two-stage heterogeneous `mr-review`**: compact delta-first Cockpit v2 output, full-source context injection for small/medium PRs, configurable `review.domain_contracts`, and inline P1 comments.
- **`northstar` weekly digest**: tracks 5 North-Star KPIs, **7-day auto-merge escape rate**, median lead time, and optional 3-signal downgrade advisory GitHub Issues.
- **Integrated CI automation**: `diagnose` (scrubbed repair summaries), `overlap-notify` (cross-PR/MR hotspot collision warnings), bounded `fix-dispatch` (24h circuit breaker & round caps), `parallel-pytest` (PostgreSQL-isolated shards), `frontend-smoke-qa` (headless Chromium), `dep-cache` (lockfile SHA-256 Node/Python cache), and `entropy-gc` (atomic `<= 200L` strict-shrink planner).

### 5. Multi-Harness DX, Evolution Ledger & Optional Cluster IaC
- **AAIF Skills SSOT**: keeps `.agents/skills/` as the repository authority, mirrored to `.claude/skills/` and `.cursor/skills/` via `ai-devkit sync`, with env-var-only MetaMCP client sync (zero plaintext tokens; never modifies T3 Code `settings.json`).
- **Local Flight Radar & Safe Worktree GC**: `ai-devkit radar status|enqueue|rebase|overlaps|banner` for 4-section multi-worktree tracking and `ai-devkit worktree-gc` (dry-run default; never deletes dirty or open-PR worktrees).
- **Deterministic Blueprints & Evolution Ledger**: `blueprint` (`bugfix`, `feature`, `incident-evolution`, `entropy-gc`) with resumable `.agent-state/handoff.json`, plus `evolution record|list` syncing defect classes into `tools/evolution/ledger.jsonl` and `AGENTS.md`.
- **Short-lived GitHub App auth & optional Multica / Rancher IaC**: `github mint-token` / `git-credential`, `hooks`, `wip-sync`, `kb-sync`, `ci radar-daemon`, `ci multica-reconcile`, and sanitized Kubernetes/ARC/Multica templates under [deploy/rancher/](deploy/rancher/README.md).

---

## 3-Minute Quick Start

**Prerequisites:** Python `>= 3.11` and Git (optional: `gh` CLI for GitHub, `glab` CLI for GitLab).

### Install

```bash
# Install directly from the latest GitHub release tag (pure stdlib, 0 third-party deps)
pip install "git+https://github.com/txc-link/ai-team-devkit.git@v2.5.1"

# Or clone for local development
git clone https://github.com/txc-link/ai-team-devkit.git
cd ai-team-devkit
pip install -e .
```

Pre-built wheels, sdists, and `SHA256SUMS.txt` are published on [GitHub Releases](https://github.com/txc-link/ai-team-devkit/releases).

### Bootstrap & Verify a Repository

```bash
ai-devkit --version

# 1. Initialize a GitHub, GitLab, or Dual-Forge repository (l2 | l3-lite | l3-full | l4-multica)
ai-devkit init --name my-service --slug owner/my-service --forge github --profile l3-lite

# 2. (GitHub) Preview and apply declarative labels + safe repo defaults
ai-devkit github bootstrap --dry-run
ai-devkit github bootstrap --apply --configure-repo

# 3. Run concurrent mechanical gates and verify profile readiness
ai-devkit gates --format agent
ai-devkit onboard --target-level l3-lite

# 4. Mirror AAIF skills to local harnesses and inspect multi-worktree status
ai-devkit sync
ai-devkit radar status
```

---

## CLI Command Overview

| Command | Purpose |
| :--- | :--- |
| `ai-devkit init` | Bootstrap `.ai-devkit.yml`, `AGENTS.md`, skills, PR/MR templates, CI workflows, ledger, and baselines (`--profile`, `--forge`, `--stack`, `--with-loader`). |
| `ai-devkit gates` | Run built-in and `custom_gates` in parallel with `human`, `agent` (`[AGENT_REPAIR]`), or `json` output. |
| `ai-devkit onboard` | Check toolchain, SSOT contracts, optional infra probes (`--check-infra`), and profile readiness (`--target-level`). |
| `ai-devkit sync` | Mirror `.agents/skills/` to local harnesses, sync env-var-only MetaMCP config (`--sync-mcp`), or push skills to Multica. |
| `ai-devkit radar` | Multi-worktree Flight Radar (`status`, `enqueue`, `rebase`, `overlaps`, `gc`, `gc-worktrees`, `banner`). |
| `ai-devkit worktree-gc` | Safely preview or remove clean, merged/remote-gone local Git worktrees (dry-run by default). |
| `ai-devkit github` | Declarative labels/repo defaults (`bootstrap`), runner switching (`runner-setup`), App manifests, and short-lived token helpers. |
| `ai-devkit evolution` | Deduplicate and append review-intercepted defect invariants to `tools/evolution/ledger.jsonl` and `AGENTS.md`. |
| `ai-devkit blueprint` | Execute deterministic 5-stage pipelines (`bugfix`, `feature`, `incident-evolution`, `entropy-gc`) with resumable handoff. |
| `ai-devkit dispatch` / `wip-sync` / `hooks` / `kb-sync` | Mode A/B task routing, non-blocking WIP branch mirroring, Git hooks, and one-way Git → Multica KB sync. |
| `ai-devkit ci <cmd>` | CI automation suite: `mr-review`, `submit-bot-review`, `merge-queue`, `conflict-fast-fail`, `health-radar`, `overlap-notify`, `rebase-reuse`, `diagnose`, `fix-dispatch`, `dep-cache`, `autofix`, `entropy-gc`, `northstar`, `radar-daemon`, `multica-reconcile`, `parallel-pytest`, `frontend-smoke-qa`, `multica-notify`. |

---

## Roadmap (Highlights)

| Milestone | Status | Focus |
| :--- | :--- | :--- |
| **`v2.0 – v2.3`** | ✅ Shipped | Dual-Forge core, shrink-only mechanical gates, tiered serial merge queue, two-stage review, Flight Radar, Rancher IaC. |
| **`v2.4.0 – v2.4.1`** | ✅ Shipped | Native cross-vendor Two-Team SoD, Evolution Ledger CLI, `worktree-gc`, module splitting ([#21](https://github.com/txc-link/ai-team-devkit/issues/21)), Red-Team P0.5 hardening ([#33](https://github.com/txc-link/ai-team-devkit/issues/33)). |
| **`v2.5.0 – v2.5.1`** | ✅ Shipped *(Current)* | Test-Integrity Ratchet & diff coverage ([#28](https://github.com/txc-link/ai-team-devkit/issues/28)), Independent Reviewer Bot + HMAC attestation ([#29](https://github.com/txc-link/ai-team-devkit/issues/29)), 7d escape rate & `Allowed-Paths` ([#30](https://github.com/txc-link/ai-team-devkit/issues/30)), 4-tier `--profile` & Cockpit v2 ([#34](https://github.com/txc-link/ai-team-devkit/issues/34)), L3-full autonomous bot SoD alignment ([#49](https://github.com/txc-link/ai-team-devkit/pull/49)). |
| **`v2.6.0`** | 🚧 Next | **L3.5 Multi-Stack & Pluggable Orchestration**: TypeScript/Go/Rust/Java stacks & generic `web_smoke_qa` ([#31](https://github.com/txc-link/ai-team-devkit/issues/31)), Pluggable Orchestration SPI (`multica` / `github_workflow` / `webhook`) ([#32](https://github.com/txc-link/ai-team-devkit/issues/32)), automated heterogeneous review dispatch loop + Skill fingerprinting + Magpie role-sliced runtime ([#35](https://github.com/txc-link/ai-team-devkit/issues/35)). |
| **`v2.7.0`** | 🧭 Planned | **L4 Out-of-Repo Acceptance & Autonomous Factory**: Out-of-repo read-only Holdout Scenarios & lightweight Diff Mutation (`<= 12` mutants / `<= 120s`) ([#36](https://github.com/txc-link/ai-team-devkit/issues/36)), Spec-First DAG planner + `GitRefLeaseStore` path leases + main-branch self-heal triage + persistent Entropy GC loop ([#37](https://github.com/txc-link/ai-team-devkit/issues/37)). |
| **`v3.0.0`** | 🎯 Target GA | **Contract Cleanup & L4 GA**: Expand-Contract compatibility cleanup, 5 language stacks GA, 7-day auto-merge escape rate **`< 2%`**. |

See the full blueprint, exit criteria, and anti-overengineering non-goals in **[ROADMAP.md](ROADMAP.md)** ([简体中文](ROADMAP.zh-CN.md)) and tracking issue **[#38](https://github.com/txc-link/ai-team-devkit/issues/38)**.

---

## Documentation

- [Roadmap (English)](ROADMAP.md) · [路线图 (简体中文)](ROADMAP.zh-CN.md)
- [Architecture Overview](docs/ARCHITECTURE.md) *(zh-CN)*
- [GitHub Actions Setup Guide](docs/GITHUB_SETUP.md) *(zh-CN)*
- [GitLab CI & Merge Queue Guide](docs/GITLAB_CI_SETUP.md) *(zh-CN)*
- [Multica + T3 Code Collaboration Guide](docs/MULTICA_T3_GUIDE.md) *(zh-CN)*
- [Rancher / K3s + ARC + Multica IaC Templates](deploy/rancher/README.md)
- [Engineering Operating Contract (`AGENTS.md`)](AGENTS.md)

---

## Contributing

Contributions are welcome! Please read [AGENTS.md](AGENTS.md) and open or pick up an item in [Issues](https://github.com/txc-link/ai-team-devkit/issues).

### Verification

```bash
python3 -m unittest discover -s tests -v   # 203 unit tests
python3 -m ai_devkit gates --format agent  # 8 default mechanical gates
```

### Key Contributor Rules

- Keep runtime **pure Python >= 3.11 standard library** (`dependencies = []`).
- Keep every Python module **`<= 800` lines**, with zero circular imports and zero undefined symbols.
- Zero hardcoded internal IPs, private organization slugs, private home paths, or real tokens.
- Include Git trailers on every commit and PR: `AI-Author-Model: <claude|codex|gemini|human>` and `Work-Item: <ID>`.
- Use **Expand-Contract** for breaking CLI flags, config keys, or public Python APIs.
- Never inflate shrink-only baselines or bypass mechanical gates.

---

## License

Released under the [MIT License](LICENSE).
