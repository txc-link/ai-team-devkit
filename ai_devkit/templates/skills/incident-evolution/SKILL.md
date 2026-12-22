---
name: incident-evolution
description: Post-incident 5-layer RCA, sibling-defect sweep, E1-E3 structural gate upgrade, and evolution ledger synchronization. Activate only after real runtime failures, CI escapes, or repeated review findings.
---

# Post-Incident Evolution Loop

1. **5-Layer RCA**: Reconstruct symptom -> trigger -> missing invariant -> missed sibling surfaces -> weak enforcement level (`E5` prose -> upgrade to `E1-E3` mechanical gate).
2. **Sibling Sweep**: Grep the entire repository for the same defect class and fix all live siblings in one cohesive change.
3. **Structural Gate Escalation**: Add or tighten a mechanical gate check and regression test so the defect class cannot recur silently.
4. **Ledger Sync**: Record the defect and sync `AGENTS.md` in one command, then verify with `ai-devkit gates --only evolution_sync`:
   ```bash
   ai-devkit evolution record --defect-class <slug> --summary "<invariant>" --level E2 --gate-path <path> --pr "#<N>"
   ```
