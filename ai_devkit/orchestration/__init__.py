"""Pluggable L3.5/L4 orchestration SPI (`devkit.task/v1` & `devkit.event/v1`)."""
from __future__ import annotations

from .contracts import DispatchResult, EventEnvelope, TaskSpec, sign_hmac_sha256, verify_hmac_sha256
from .dispatcher import GitHubWorkflowAdapter, MulticaAdapter, OrchestrationAdapter, WebhookAdapter, build_dispatcher
from .policy import BotEntry, evaluate_review_round_budget, sanitize_steering_note, select_heterogeneous_reviewer
from .review_loop import PrReviewContext, dispatch_review_loop_step, plan_review_action

__all__ = [
    "BotEntry",
    "DispatchResult",
    "EventEnvelope",
    "GitHubWorkflowAdapter",
    "MulticaAdapter",
    "OrchestrationAdapter",
    "PrReviewContext",
    "TaskSpec",
    "WebhookAdapter",
    "build_dispatcher",
    "dispatch_review_loop_step",
    "evaluate_review_round_budget",
    "plan_review_action",
    "sanitize_steering_note",
    "select_heterogeneous_reviewer",
    "sign_hmac_sha256",
    "verify_hmac_sha256",
]
