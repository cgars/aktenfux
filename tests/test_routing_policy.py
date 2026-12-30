"""The routing decision depends only on explicit integrity signals."""
import pytest

from aktenfux.routing_policy import RoutingDecision, assess_routing
from aktenfux.schema import DocumentIntegrity, default_document_integrity


@pytest.mark.parametrize(
    ("multi", "action", "expected"),
    [
        (True, "manual_review", RoutingDecision.SPLIT_REQUIRED),
        (True, "none", RoutingDecision.SPLIT_REQUIRED),
        (True, "run_split_detection", RoutingDecision.SPLIT_REQUIRED),
        (False, "run_split_detection", RoutingDecision.SPLIT_REQUIRED),
        (False, "manual_review", RoutingDecision.MANUAL_REVIEW_REQUIRED),
        (False, "none", RoutingDecision.ARCHIVE_ELIGIBLE),
    ],
)
@pytest.mark.parametrize("confidence", [0.0, 0.4, 1.0])
def test_explicit_signals_take_precedence_at_any_confidence(multi, action, expected, confidence):
    integrity = DocumentIntegrity(
        possible_multi_document_scan=multi,
        suspected_document_count=2 if multi else 1,
        confidence=confidence,
        reason="Synthetic",
        recommended_action=action,
    )
    assert assess_routing(integrity) is expected


def test_default_assessment_is_not_positive_split_evidence():
    assert assess_routing(default_document_integrity()) is RoutingDecision.ARCHIVE_ELIGIBLE
