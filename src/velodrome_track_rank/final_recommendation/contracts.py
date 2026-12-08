"""Contracts for the corrected final recommendation list and receipt/voucher reconciliation."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Mapping

from velodrome_track_rank.cadence_div_mixer.contracts import CadenceMixPlan, MixedSlotItem
from velodrome_track_rank.plank_maint_rerank.contracts import (
    MaintRerankResult,
    RerankedTrackSlot,
)


class FinalRecommendationError(ValueError):
    """Raised when final recommendation assembly violates an invariant."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"[{code}] {message}")


@dataclass(frozen=True)
class FinalRecommendationItem:
    """One slot in the authoritative final recommendation order."""

    final_rank: int
    slot_id: str
    pace_group: str
    zone: str
    start_min: int
    end_min: int
    lead_hours: float
    base_score: float
    decay_weight: float
    final_score: float
    diversity_adjusted_score: float
    raw_logit: float = 0.0
    relaxed_window_constraint: bool = False
    selection_mode: str = "STRICT_WINDOW"

    def to_dict(self) -> dict[str, Any]:
        return {
            "final_rank": self.final_rank,
            "slot_id": self.slot_id,
            "pace_group": self.pace_group,
            "zone": self.zone,
            "start_min": self.start_min,
            "end_min": self.end_min,
            "lead_hours": self.lead_hours,
            "base_score": round(self.base_score, 8),
            "decay_weight": round(self.decay_weight, 8),
            "final_score": round(self.final_score, 8),
            "diversity_adjusted_score": round(self.diversity_adjusted_score, 8),
            "raw_logit": round(self.raw_logit, 8),
            "relaxed_window_constraint": self.relaxed_window_constraint,
            "selection_mode": self.selection_mode,
        }

    def to_mixed_item(self) -> MixedSlotItem:
        return MixedSlotItem(
            rank_pos=self.final_rank,
            slot_id=self.slot_id,
            pace_group=self.pace_group,
            zone=self.zone,
            start_min=self.start_min,
            end_min=self.end_min,
            lead_hours=self.lead_hours,
            raw_logit=self.raw_logit,
            calibrated_prob=self.base_score,
            diversity_adjusted_score=self.diversity_adjusted_score,
            relaxed_window_constraint=self.relaxed_window_constraint,
        )

    def to_reranked_slot(self) -> RerankedTrackSlot:
        return RerankedTrackSlot(
            final_rank=self.final_rank,
            slot_id=self.slot_id,
            pace_group=self.pace_group,
            zone=self.zone,
            start_min=self.start_min,
            end_min=self.end_min,
            lead_hours=self.lead_hours,
            base_score=self.base_score,
            decay_weight=self.decay_weight,
            final_score=self.final_score,
        )


@dataclass(frozen=True)
class DeficitRecord:
    """An unfilled recommendation slot with the root-cause reason and quota audit."""

    missing_count: int
    reason_code: str
    reason: str
    first_unfilled_position: int | None = None
    quota_shortfalls: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "missing_count": self.missing_count,
            "reason_code": self.reason_code,
            "reason": self.reason,
            "first_unfilled_position": self.first_unfilled_position,
            "quota_shortfalls": [dict(item) for item in self.quota_shortfalls],
        }


@dataclass(frozen=True)
class OverflowReasonRecord:
    """Audit record for an unavoidable sliding-window / consecutive-group overflow."""

    final_rank: int
    slot_id: str
    pace_group: str
    reason_code: str
    reason: str
    sliding_window_size: int
    max_consecutive_same_group: int
    recent_groups: tuple[str, ...]
    strict_alternative_available: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "final_rank": self.final_rank,
            "slot_id": self.slot_id,
            "pace_group": self.pace_group,
            "reason_code": self.reason_code,
            "reason": self.reason,
            "sliding_window_size": self.sliding_window_size,
            "max_consecutive_same_group": self.max_consecutive_same_group,
            "recent_groups": list(self.recent_groups),
            "strict_alternative_available": self.strict_alternative_available,
        }


def compute_reconciliation_digest(core: Mapping[str, Any]) -> str:
    """SHA-256 fingerprint of the canonical receipt/voucher reconciliation core."""
    encoded = json.dumps(dict(core), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class FinalRecommendation:
    """Authoritative final list plus deficits, overflow reasons, exclusions, and digest."""

    request_id: str
    config_hash: str
    rider_id: str
    requested_k: int
    final_slots: tuple[FinalRecommendationItem, ...]
    target_quotas: dict[str, int]
    realized_counts: dict[str, int]
    quota_sum_conserved: bool
    max_consecutive_run: int
    window_relaxation_count: int
    shortfall_notes: tuple[str, ...]
    supply_shortfalls: tuple[dict[str, Any], ...]
    deficits: tuple[DeficitRecord, ...]
    overflow_reasons: tuple[OverflowReasonRecord, ...]
    excluded_slots: tuple[dict[str, Any], ...]
    safety_blocked_slots: tuple[dict[str, Any], ...]
    sliding_window_size: int
    max_consecutive_same_group: int
    reconciliation_digest: str

    @property
    def returned_count(self) -> int:
        return len(self.final_slots)

    @property
    def final_order(self) -> tuple[str, ...]:
        return tuple(item.slot_id for item in self.final_slots)

    @property
    def final_groups(self) -> tuple[str, ...]:
        return tuple(item.pace_group for item in self.final_slots)

    @property
    def deficit_count(self) -> int:
        return sum(item.missing_count for item in self.deficits)

    @property
    def overflow_count(self) -> int:
        return len(self.overflow_reasons)

    def reconciliation_core(self) -> dict[str, Any]:
        """Plain-JSON canonical block that must be identical in receipt and journal voucher."""
        return {
            "request_id": self.request_id,
            "config_hash": self.config_hash,
            "rider_id": self.rider_id,
            "requested_k": self.requested_k,
            "returned_count": self.returned_count,
            "final_order": list(self.final_order),
            "final_groups": list(self.final_groups),
            "target_quotas": dict(self.target_quotas),
            "realized_counts": dict(self.realized_counts),
            "deficits": [item.to_dict() for item in self.deficits],
            "overflow_reasons": [item.to_dict() for item in self.overflow_reasons],
            "excluded_slot_ids": [str(row.get("slot_id", "")) for row in self.excluded_slots],
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "config_hash": self.config_hash,
            "rider_id": self.rider_id,
            "requested_k": self.requested_k,
            "returned_count": self.returned_count,
            "deficit_count": self.deficit_count,
            "overflow_count": self.overflow_count,
            "fully_filled": self.deficit_count == 0,
            "final_order": list(self.final_order),
            "final_groups": list(self.final_groups),
            "final_slots": [item.to_dict() for item in self.final_slots],
            "items": [item.to_dict() for item in self.final_slots],
            "target_quotas": dict(self.target_quotas),
            "realized_counts": dict(self.realized_counts),
            "quota_sum_conserved": self.quota_sum_conserved,
            "max_consecutive_run": self.max_consecutive_run,
            "window_relaxation_count": self.window_relaxation_count,
            "shortfall_notes": list(self.shortfall_notes),
            "supply_shortfalls": [dict(item) for item in self.supply_shortfalls],
            "deficits": [item.to_dict() for item in self.deficits],
            "shortfall": [item.to_dict() for item in self.deficits],
            "overflow_reasons": [item.to_dict() for item in self.overflow_reasons],
            "window_violations": [item.to_dict() for item in self.overflow_reasons],
            "excluded_slots": list(self.excluded_slots),
            "safety_blocked_slots": list(self.safety_blocked_slots),
            "window_policy": {
                "sliding_window_size": self.sliding_window_size,
                "max_consecutive_same_group": self.max_consecutive_same_group,
            },
            "reconciliation_digest": self.reconciliation_digest,
        }

    def to_receipt_dict(self, voucher: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Compact 回执 view; ``voucher`` carries journal chain coordinates after append."""
        receipt = {
            "request_id": self.request_id,
            "config_hash": self.config_hash,
            "rider_id": self.rider_id,
            "requested_k": self.requested_k,
            "returned_count": self.returned_count,
            "final_order": list(self.final_order),
            "final_groups": list(self.final_groups),
            "target_quotas": dict(self.target_quotas),
            "realized_counts": dict(self.realized_counts),
            "deficit_count": self.deficit_count,
            "fully_filled": self.deficit_count == 0,
            "deficits": [item.to_dict() for item in self.deficits],
            "shortfall": [item.to_dict() for item in self.deficits],
            "overflow_count": self.overflow_count,
            "overflow_reasons": [item.to_dict() for item in self.overflow_reasons],
            "window_overflow_reasons": [item.to_dict() for item in self.overflow_reasons],
            "excluded_slots": list(self.excluded_slots),
            "max_consecutive_run": self.max_consecutive_run,
            "window_relaxation_count": self.window_relaxation_count,
            "reconciliation_digest": self.reconciliation_digest,
        }
        if voucher is not None:
            receipt["voucher"] = dict(voucher)
        return receipt

    def to_mix_plan(self) -> CadenceMixPlan:
        """Adapt the authoritative final order to the legacy diversity-mix contract."""
        return CadenceMixPlan(
            requested_k=self.requested_k,
            effective_k=self.returned_count,
            target_quotas=dict(self.target_quotas),
            realized_counts=dict(self.realized_counts),
            quota_sum_conserved=self.quota_sum_conserved,
            max_consecutive_run=self.max_consecutive_run,
            window_relaxation_count=self.window_relaxation_count,
            shortfall_notes=self.shortfall_notes,
            items=tuple(item.to_mixed_item() for item in self.final_slots),
        )

    def to_maint_result(self) -> MaintRerankResult:
        """Adapt the authoritative final order to the maintenance-rerank result contract."""
        return MaintRerankResult(
            request_id=self.request_id,
            config_hash=self.config_hash,
            cache_hit=False,
            kept_slots=tuple(item.to_reranked_slot() for item in self.final_slots),
            excluded_slots=self.excluded_slots,
        )

    def to_journal_payload(
        self,
        *,
        rider_id: str,
        policy_version: int,
        ood_rejected: bool,
        free_energy: float,
    ) -> dict[str, Any]:
        """Build the hash-chained voucher payload sharing the receipt's reconciliation core."""
        core = self.reconciliation_core()
        return {
            "rider_id": rider_id,
            "policy_version": policy_version,
            "config_hash": self.config_hash,
            "request_id": self.request_id,
            "ood_rejected": ood_rejected,
            "free_energy": round(free_energy, 6),
            "final_order": list(self.final_order),
            "final_groups": list(self.final_groups),
            "final_slots": [item.to_dict() for item in self.final_slots],
            "target_quotas": dict(self.target_quotas),
            "realized_counts": dict(self.realized_counts),
            "quota_sum_conserved": self.quota_sum_conserved,
            "max_consecutive_run": self.max_consecutive_run,
            "window_relaxation_count": self.window_relaxation_count,
            "shortfall_notes": list(self.shortfall_notes),
            "supply_shortfalls": [dict(item) for item in self.supply_shortfalls],
            "deficits": [item.to_dict() for item in self.deficits],
            "overflow_reasons": [item.to_dict() for item in self.overflow_reasons],
            "excluded_slots": list(self.excluded_slots),
            "safety_blocked_count": len(self.safety_blocked_slots),
            "reconciliation": core,
            "reconciliation_digest": self.reconciliation_digest,
            # Legacy audit keys kept for older consumers of the journal payload.
            "kept_slot_ids": list(self.final_order),
            "excluded_count": len(self.excluded_slots),
            "final_count": self.returned_count,
            "deficit_count": self.deficit_count,
            "overflow_count": self.overflow_count,
        }
