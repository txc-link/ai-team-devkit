# Rancher / K3s + Harbor + GitHub + Multica IaC Templates

These sanitized templates capture the reproducible GitHub + Rancher CI/CD and multi-bot automation architecture with **zero hardcoded secrets, private IPs, or personal domains**.

## Architecture

1. **ARC Runner ScaleSets (`arc/`)**: Ephemeral GitHub Actions runners (`minRunners: 0..1`, `maxRunners: 4`) with pre-baked `ai-team-devkit` wheel, `gitleaks`, `gh`, Python 3.11/3.12, Node 22, optional DinD sidecar, and private Harbor image preload.
2. **Multica Control Plane (`multica/values-multica.example.yaml`)**: Self-hosted Multica Helm values template (`postgres`, `backend`, `frontend`).
3. **Multica Agent Runtime (`multica/Dockerfile.agent-runtime`, `multica/multica-agent-runtime.example.yaml`)**: Single pod pairing **Magpie Hub** (loopback gateway `127.0.0.1:3425`, Basic-Auth Web UI `0.0.0.0:3430`) with **Multica Daemon** running `claude`, `codex`, and `pi` CLIs.
4. **Multi-Repo GitHub PR Radar (`multica/github-pr-radar.example.yaml`)**: Lightweight pod polling `RADAR_REPOS` (comma-separated `owner/repo` list) every 60 seconds, with heartbeat file `/tmp/radar/heartbeat` and K8s `livenessProbe`.

## Quick Start

1. Replace all `<PLACEHOLDER>` tokens and create Kubernetes Secrets out-of-band (`arc-github-pat`, `multica-agent-secrets`). Never commit real tokens or private hostnames.
2. Build & push the parameterized images to your private registry:
   ```bash
   docker build --build-arg RUNNER_VERSION=2.339.1 --build-arg AI_DEVKIT_VERSION=2.2.1 \
     -f deploy/rancher/arc/Dockerfile.arc-runner -t <REGISTRY>/ci/arc-runner:2.339.1-devkit2.2.1 .
   docker push <REGISTRY>/ci/arc-runner:2.339.1-devkit2.2.1

   docker build --build-arg AI_DEVKIT_VERSION=2.2.1 \
     -f deploy/rancher/multica/Dockerfile.agent-runtime -t <REGISTRY>/ci/multica-agent-runtime:v1 .
   docker push <REGISTRY>/ci/multica-agent-runtime:v1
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

## Upgrading `ai-team-devkit`

When cutting a new release tag (e.g. `v2.2.1`):
1. GitHub Actions `.github/workflows/release.yml` validates gates/tests, builds the wheel & sdist, and publishes the GitHub Release.
2. Download `ai_team_devkit-<VER>-py3-none-any.whl`, rebuild & push both images with the updated `AI_DEVKIT_VERSION`, and run `helm upgrade` / `kubectl rollout restart`.
