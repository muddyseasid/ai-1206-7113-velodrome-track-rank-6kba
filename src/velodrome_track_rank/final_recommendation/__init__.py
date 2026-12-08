"""Filter-first final recommendation assembly with receipt/voucher reconciliation."""

from .contracts import (
    DeficitRecord,
    FinalRecommendation,
    FinalRecommendationError,
    FinalRecommendationItem,
    OverflowReasonRecord,
    compute_reconciliation_digest,
)
from .service import FinalRecommendationBuilder

__all__ = [
    "DeficitRecord",
    "FinalRecommendation",
    "FinalRecommendationBuilder",
    "FinalRecommendationError",
    "FinalRecommendationItem",
    "OverflowReasonRecord",
    "compute_reconciliation_digest",
]
