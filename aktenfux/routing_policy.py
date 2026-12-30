"""Shared, evidence-only routing decisions for approval and reconciliation."""
from __future__ import annotations

from enum import Enum

from aktenfux.schema import DocumentIntegrity


class RoutingDecision(str, Enum):
    SPLIT_REQUIRED = "split_required"
    MANUAL_REVIEW_REQUIRED = "manual_review_required"
    ARCHIVE_ELIGIBLE = "archive_eligible"


def assess_routing(integrity: DocumentIntegrity) -> RoutingDecision:
    """Assess explicit integrity signals without inferring from confidence."""
    if integrity.possible_multi_document_scan or integrity.recommended_action == "run_split_detection":
        return RoutingDecision.SPLIT_REQUIRED
    if integrity.recommended_action == "manual_review":
        return RoutingDecision.MANUAL_REVIEW_REQUIRED
    return RoutingDecision.ARCHIVE_ELIGIBLE
