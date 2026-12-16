---
name: verify-repo
description: Run the full mechanical verification baseline before committing or opening a GitLab Merge Request.
---

# Mechanical Verification Baseline

Run before every commit and MR:

```bash
ai-devkit gates --format agent
ai-devkit onboard --skip-gates
ai-devkit sync --dry-run
python -m pytest -q
```

All shrink-only gate baselines under `tools/gates/baselines/` must never grow.
