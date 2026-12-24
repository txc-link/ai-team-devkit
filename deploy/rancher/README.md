# Rancher / K3s + Harbor + GitHub + Multica IaC Templates

These sanitized templates capture the reproducible GitHub + Rancher CI/CD and multi-bot automation architecture with **zero hardcoded secrets, private IPs, or personal domains**.

## Architecture

1. **ARC Runner ScaleSets (`arc/`)**: Ephemeral GitHub Actions runners (`minRunners: 0..1`, `maxRunners: 4`) with pre-baked `ai-team-devkit` wheel, `gitleaks`, `gh`, Python 3.11/3.12, Node 22, optional DinD sidecar, and private Harbor image preload.
2. **Multica Control Plane (`multica/values-multica.example.yaml`)**: Self-hosted Multica Helm values template (`postgres`, `backend`, `frontend`).
3. **Multica Agent Runtime (`multica/Dockerfile.agent-runtime`, `multica/multica-agent-runtime.example.yaml`)**: Single pod pairing **Magpie Hub** (loopback gateway `127.0.0.1:3425`, Basic-Auth Web UI `0.0.0.0:3430`) with **Multica Daemon** running `claude`, `codex`, and `pi` CLIs.
4. **Multi-Repo GitHub PR Radar (`multica/github-pr-radar.example.yaml`)**: Lightweight pod running `python3 -m ai_devkit ci radar-daemon` directly (no inline ConfigMap Python script) with GitHub App short-lived `radar`-scope tokens, ETag 304 caching, generic repo-local fix dispatcher detection, 5-minute Multica board reconciliation, atomic heartbeat `/tmp/radar/heartbeat`, and K8s `livenessProbe`.
5. **Self-Hosted GitLab Enterprise L4 Stack (`gitlab/`)**: Parameterized `Dockerfile.gitlab-ci`, Kubernetes Executor `values-gitlab-runner.example.yaml`, and multi-repo `gitlab-mr-radar.example.yaml` (`python3 -m ai_devkit ci radar-daemon --forge gitlab`) for full L3/L4 self-hosted GitLab workflows. See [gitlab/README.md](gitlab/README.md).

## Quick Start

1. Replace all `<PLACEHOLDER>` tokens and create Kubernetes Secrets out-of-band (`arc-github-pat`, `multica-agent-secrets`). Never commit real tokens or private hostnames.
2. Build & push the parameterized dual images to your private registry (or dispatch `.github/workflows/build-rancher-images.yml`):
   ```bash
   docker build --build-arg RUNNER_VERSION=2.339.1 --build-arg AI_DEVKIT_VERSION=2.9.0 \
     -f deploy/rancher/arc/Dockerfile.arc-runner -t <REGISTRY>/ci/arc-runner:2.339.1-devkit2.9.0 .
   docker push <REGISTRY>/ci/arc-runner:2.339.1-devkit2.9.0

   docker build --build-arg AI_DEVKIT_VERSION=2.9.0 \
     -f deploy/rancher/multica/Dockerfile.agent-runtime -t <REGISTRY>/ci/multica-agent-runtime:devkit2.9.0 .
   docker push <REGISTRY>/ci/multica-agent-runtime:devkit2.9.0
   ```
3. Install/upgrade ARC Runner ScaleSets with Helm:
   ```bash
   helm upgrade --install <RUNNER_SCALE_SET_NAME> oci://ghcr.io/actions/actions-runner-controller-charts/gha-runner-scale-set \
     -n arc-runners --create-namespace -f deploy/rancher/arc/values-runner.example.yaml
   ```
4. Apply Multica agent runtime & multi-repo PR radar manifests:
   ```bash
   kubectl apply -f deploy/rancher/multica/multica-agent-runtime.example.yaml
   kubectl apply -f deploy/rancher/multica/github-pr-radar.example.yaml
   ```

## Unified Dual-Image Build & Optional GitOps Auto-Bump PR

`.github/workflows/build-rancher-images.yml` builds and smoke-tests `arc-runner`, `multica-agent-runtime`, and (opt-in via `build_gitlab_ci_image=true`) `gitlab-python-devkit` with unified devkit tags and fail-fast context checks.

Required / optional repository variables & secrets:
- `vars.AI_DEVKIT_HARBOR_REGISTRY` (required), `vars.AI_DEVKIT_BUILD_CONTEXT_DIR` (default `/opt/arc-config/build`), `vars.AI_DEVKIT_AGENT_BUILD_CONTEXT_DIR` (default `/opt/multica-agent/build`), `vars.AI_DEVKIT_AGENT_BASE_IMAGE` (optional), `vars.AI_DEVKIT_PIP_INDEX_URL` (optional).
- `secrets.AI_DEVKIT_HARBOR_USERNAME`, `secrets.AI_DEVKIT_HARBOR_PASSWORD` (required when `push_images=true`).
- Optional GitOps auto-bump PR (`open_gitops_bump_pr: false` by default, requires `push_images=true`): set `vars.AI_DEVKIT_GITOPS_REPO` (`<owner>/<repo>`), optional `vars.AI_DEVKIT_GITOPS_BASE_BRANCH` (default `main`), and `secrets.AI_DEVKIT_GITOPS_BUMP_TOKEN`. The workflow updates every non-comment `arc-runner:*` and `multica-agent-runtime:*` image tag in YAML manifests and opens/updates a PR (never auto-merges).

## Upgrading `ai-team-devkit`

When cutting a new release tag (e.g. `v2.9.0`), follow **`devkit → gitops → consumer`**:
1. Tag and push `v2.9.0` so `.github/workflows/release.yml` verifies gates/tests, builds the wheel & sdist, and publishes the GitHub Release with `SHA256SUMS.txt`.
2. Dispatch `.github/workflows/build-rancher-images.yml` with `devkit_version=2.9.0`, `build_arc_runner=true`, `build_agent_runtime=true`, `push_images=true` (and optionally `open_gitops_bump_pr=true`).
3. Review & merge the GitOps image tag bump PR (and run `helm upgrade` / `kubectl rollout restart`), then update consumer host repos.
