"""Public facade for half-open maintenance window filtering and batch-invariant reranking."""

from .contracts import (
    BatchRerankItem,
    MaintFilterError,
    MaintFilterOutcome,
    MaintRerankResult,
    MaintWindow,
    RerankedTrackSlot,
)
from .service import (
    MaintRerankCache,
    PlankMaintRerankService,
    intervals_overlap_half_open,
)

__all__ = [
    "BatchRerankItem",
    "MaintFilterError",
    "MaintFilterOutcome",
    "MaintRerankCache",
    "MaintRerankResult",
    "MaintWindow",
    "PlankMaintRerankService",
    "RerankedTrackSlot",
    "intervals_overlap_half_open",
]
