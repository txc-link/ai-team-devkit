"""Pluggable L3.5/L4 orchestration SPI (`devkit.task/v1` & `devkit.event/v1`)."""
from __future__ import annotations

from .contracts import DispatchResult, EventEnvelope, TaskSpec, sign_hmac_sha256, verify_hmac_sha256
from .dispatcher import (
    GitHubWorkflowAdapter,
    GitLabPipelineAdapter,
    MulticaAdapter,
    OrchestrationAdapter,
    WebhookAdapter,
    build_dispatcher,
)
from .multica_properties import (
    STRUCTURED_PROPERTY_KEYS,
    build_issue_properties,
    build_workflow_handoff,
    normalize_issue_properties,
    read_issue_properties,
)
from .policy import BotEntry, evaluate_review_round_budget, sanitize_steering_note, select_heterogeneous_reviewer
from .review_loop import PrReviewContext, dispatch_review_loop_step, plan_review_action

__all__ = [
    "BotEntry",
    "DispatchResult",
    "EventEnvelope",
    "GitHubWorkflowAdapter",
    "GitLabPipelineAdapter",
    "MulticaAdapter",
    "OrchestrationAdapter",
    "PrReviewContext",
    "STRUCTURED_PROPERTY_KEYS",
    "TaskSpec",
    "WebhookAdapter",
    "build_dispatcher",
    "build_issue_properties",
    "build_workflow_handoff",
    "dispatch_review_loop_step",
    "evaluate_review_round_budget",
    "normalize_issue_properties",
    "plan_review_action",
    "read_issue_properties",
    "sanitize_steering_note",
    "select_heterogeneous_reviewer",
    "sign_hmac_sha256",
    "verify_hmac_sha256",
]
