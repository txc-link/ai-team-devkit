# Self-Hosted GitLab Enterprise L4 Templates (Rancher / K3s + Harbor + Multica)

Sanitized templates for running full L3/L4 AI engineering workflows against a self-hosted GitLab instance with **zero hardcoded private IPs, domains, or tokens**.

## Components

1. **`Dockerfile.gitlab-ci`**: Lightweight Python 3.12 CI base image pre-baking `ai-team-devkit` and `gitleaks` for offline/LAN GitLab Runner jobs (`<REGISTRY>/ci/gitlab-python-devkit:2.9.0`).
2. **`values-gitlab-runner.example.yaml`**: GitLab Runner Helm values (Kubernetes Executor) pinned to mirrored private registry images with per-job CPU/memory limits.
3. **`gitlab-mr-radar.example.yaml`**: Persistent multi-repo GitLab MR Radar, serial Fast-Forward Merge Queue, Multica board reconciler, and opt-in L4 (`review_loop`, `self_heal` Draft Revert MR, `entropy_loop`) daemon running `python3 -m ai_devkit ci radar-daemon --forge gitlab`.

## Quick Start

1. Mirror `gitlab-runner` and its revision-matched `gitlab-runner-helper` into `<REGISTRY>/ci/`, and build/push `gitlab-python-devkit`:
   ```bash
   docker build --build-arg AI_DEVKIT_VERSION=2.9.0 \
     -f deploy/rancher/gitlab/Dockerfile.gitlab-ci \
     -t <REGISTRY>/ci/gitlab-python-devkit:2.9.0 /opt/gitlab-runner/build
   docker push <REGISTRY>/ci/gitlab-python-devkit:2.9.0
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

## GitLab 19.7 EE Free + PostgreSQL 18.7 & Air-Gapped Runtime Baseline

- **Omnibus `gitlab.rb` Hygiene (`gitlab_rails['nginx'][*]`)**: GitLab 19.x deprecates top-level `nginx[*]` overrides. Migrate reverse-proxy/header settings (e.g. `listen_port`, `listen_https`, `proxy_set_headers`) to `gitlab_rails['nginx'][*]` before running `gitlab-ctl reconfigure`.
- **PostgreSQL 18.7 Baseline**: Pin the embedded or external PostgreSQL cluster for GitLab `19.7.0-ee` to PostgreSQL `18.7` and take a pre-upgrade `gitlab-backup` snapshot before minor/major bumps.
- **GitLab Runner 19.7 `request_concurrency`**: Set `request_concurrency = 2` (or tuned per runner pool) alongside global `concurrent: 8` in `values-gitlab-runner.example.yaml` to throttle concurrent `/api/v4/jobs/request` polls under burst load.
- **Native `/api/v4/mcp` (`mcp` scope & Fine-Grained PAT)**: Grant Agent MCP clients dedicated tokens with the minimal `mcp` scope (or Fine-Grained PAT restricted to MR review, suggestions, CI validation, and Work Items) pointing to `<GITLAB_URL>/api/v4/mcp`. Never reuse Maintainer merge-queue tokens for interactive agent MCP sessions.
- **CI `id_tokens` OIDC → Magpie Short-Lived Keys**: Register `<GITLAB_URL>` via `magpie gateway-key oidc add --issuer <GITLAB_URL> --aud <MAGPIE_OIDC_AUD>` and inject `id_tokens: MAGPIE_OIDC_TOKEN` on CI review jobs instead of storing static long-lived LLM API keys in CI Variables.
- **Air-Gapped `rtk` Baking (`Dockerfile.agent-runtime`)**: `deploy/rancher/multica/Dockerfile.agent-runtime` supports opt-in SHA256-verified installation of `rtk` via `--build-arg RTK_TARBALL_URL=<INTERNAL_MIRROR_URL>/rtk-<VER>-linux-x86_64.tar.gz --build-arg RTK_SHA256=<PINNED_SHA256>` (strictly no-op when unset; unpinned `curl | sh` is forbidden). Once baked into the runtime image, `magpie library rtk on` operates fully air-gapped with zero runtime internet fetches.
- **Standard Webhooks HMAC-SHA256 Wakeup**: Mount the GitLab `19.0+` `signing_token` (`whsec_<base64>`) at `/run/secrets/agent/gitlab_webhook_signing_token` and set `RADAR_WEBHOOK_LISTEN=0.0.0.0:8088` in `gitlab-mr-radar.example.yaml` (omitting `RADAR_POLL_SECONDS` to auto-enable the `300s` 5-minute reconciliation fallback).
