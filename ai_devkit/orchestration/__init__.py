"""Pluggable L3.5/L4 orchestration SPI (`devkit.task/v1` & `devkit.event/v1`)."""
from __future__ import annotations

from .contracts import DispatchResult, EventEnvelope, TaskSpec, sign_hmac_sha256, verify_hmac_sha256
from .dispatcher import GitHubWorkflowAdapter, MulticaAdapter, OrchestrationAdapter, WebhookAdapter, build_dispatcher

__all__ = [
    "DispatchResult",
    "EventEnvelope",
    "GitHubWorkflowAdapter",
    "MulticaAdapter",
    "OrchestrationAdapter",
    "TaskSpec",
    "WebhookAdapter",
    "build_dispatcher",
    "sign_hmac_sha256",
    "verify_hmac_sha256",
]
