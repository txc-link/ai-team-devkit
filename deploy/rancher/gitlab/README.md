# Self-Hosted GitLab Enterprise L4 Templates (Rancher / K3s + Harbor + Multica)

Sanitized templates for running full L3/L4 AI engineering workflows against a self-hosted GitLab instance with **zero hardcoded private IPs, domains, or tokens**.

## Components

1. **`Dockerfile.gitlab-ci`**: Lightweight Python 3.12 CI base image pre-baking `ai-team-devkit` and `gitleaks` for offline/LAN GitLab Runner jobs (`<REGISTRY>/ci/gitlab-python-devkit:2.8.1`).
2. **`values-gitlab-runner.example.yaml`**: GitLab Runner Helm values (Kubernetes Executor) pinned to mirrored private registry images with per-job CPU/memory limits.
3. **`gitlab-mr-radar.example.yaml`**: Persistent multi-repo GitLab MR Radar, serial Fast-Forward Merge Queue, Multica board reconciler, and opt-in L4 (`review_loop`, `self_heal` Draft Revert MR, `entropy_loop`) daemon running `python3 -m ai_devkit ci radar-daemon --forge gitlab`.

## Quick Start

1. Mirror `gitlab-runner` and its revision-matched `gitlab-runner-helper` into `<REGISTRY>/ci/`, and build/push `gitlab-python-devkit`:
   ```bash
   docker build --build-arg AI_DEVKIT_VERSION=2.8.1 \
     -f deploy/rancher/gitlab/Dockerfile.gitlab-ci \
     -t <REGISTRY>/ci/gitlab-python-devkit:2.8.1 /opt/gitlab-runner/build
   docker push <REGISTRY>/ci/gitlab-python-devkit:2.8.1
   ```
2. Create an instance runner (`glrt-...`) in GitLab Admin and store it in Kubernetes:
   ```bash
   kubectl create namespace gitlab-runners
   kubectl create secret generic gitlab-runner-token -n gitlab-runners \
     --from-literal=runner-registration-token="" \
     --from-literal=runner-token="<GLRT_TOKEN>"
   ```
3. Install GitLab Runner via Helm (pin chart version matching your GitLab minor release):
   ```bash
   helm upgrade --install gitlab-runner gitlab/gitlab-runner \
     -n gitlab-runners -f deploy/rancher/gitlab/values-gitlab-runner.example.yaml
   ```
4. Configure least-privilege Bot Separation of Duties (SoD) per GitLab project:
   - **Reviewer Bot**: Project/Group Access Token (`Reporter` + `api` scope — can post HMAC-signed review notes via `ai-devkit ci submit-bot-review --forge gitlab`, cannot push or merge). Store in `AI_DEVKIT_REVIEWER_BOT_TOKEN` + `AI_DEVKIT_REVIEW_HMAC_SECRET`, and list the exact bot username (`project_<ID>_bot_<HASH>`) in `merge_queue.trusted_review_actors`.
   - **Merge Queue / Radar Bot**: Project/Group Access Token (`Maintainer` + `api` scope) mounted exclusively into `gitlab-mr-radar` at `/run/secrets/agent/gitlab_token`.
5. Optional off-site backup: configure GitLab CE's built-in **Push Mirroring** (`Settings -> Repository -> Mirroring repositories`) to replicate protected branches and tags to a read-only external mirror.
