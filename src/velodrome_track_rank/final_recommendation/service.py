"""Filter-first final recommendation builder.

Corrected end-to-end ordering for ``POST /api/track/rank``:

1. Every safety-eligible candidate is first filtered through the strict half-open
   maintenance window (done by ``PlankMaintRerankService.filter_items_by_maint``).
2. Available pace-group quotas are computed from the *surviving* supply via Hamilton
   largest-remainder allocation with supply-capacity reconciliation.
3. Proximity decay is applied to the precision score, and the final order is produced by
   a sliding-window-aware greedy selector that always prefers a constraint-strict pick
   across **all** groups with remaining supply (including spare capacity / unquoted
   groups). A window overflow is emitted only when no strict-feasible candidate exists,
   and every deficit / overflow reason is retained for receipt-voucher reconciliation.
"""

from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

from velodrome_track_rank.bank_safety_ranker.contracts import RankedTrackSlot
from velodrome_track_rank.cadence_div_mixer.service import (
    hamilton_largest_remainder_quotas,
    reconcile_supply_capacities,
    sliding_window_strict_ok,
)
from velodrome_track_rank.plank_maint_rerank.contracts import MaintFilterOutcome

from .contracts import (
    DeficitRecord,
    FinalRecommendation,
    FinalRecommendationError,
    FinalRecommendationItem,
    OverflowReasonRecord,
    compute_reconciliation_digest,
)


def _max_consecutive_run(groups: Sequence[str]) -> int:
    if not groups:
        return 0
    best = 1
    current = 1
    for idx in range(1, len(groups)):
        if groups[idx] == groups[idx - 1]:
            current += 1
            best = max(best, current)
        else:
            current = 1
    return best


class FinalRecommendationBuilder:
    """Assemble the authoritative final list with quotas, decay, and audit reasons."""

    def build(
        self,
        *,
        request_id: str,
        config_hash: str,
        rider_id: str,
        eligible_slots: Sequence[RankedTrackSlot],
        maint_outcome: MaintFilterOutcome,
        pace_quotas: Mapping[str, float],
        top_k: int,
        sliding_window_size: int = 3,
        max_consecutive_same_group: int = 1,
        decay_lambda: float = 0.08,
        safety_blocked_slots: Sequence[Mapping[str, Any]] = (),
    ) -> FinalRecommendation:
        if top_k < 1:
            raise FinalRecommendationError("INVALID_TOP_K", f"top_k must be >= 1, got {top_k}")
        if sliding_window_size < 1:
            raise FinalRecommendationError(
                "INVALID_WINDOW_SIZE", "sliding_window_size must be >= 1"
            )
        if max_consecutive_same_group < 1:
            raise FinalRecommendationError(
                "INVALID_CONSECUTIVE_CAP", "max_consecutive_same_group must be >= 1"
            )
        if not math.isfinite(decay_lambda) or decay_lambda < 0.0:
            raise FinalRecommendationError(
                "INVALID_DECAY_LAMBDA", f"decay_lambda must be >= 0, got {decay_lambda}"
            )
        if not pace_quotas:
            raise FinalRecommendationError(
                "EMPTY_QUOTA_PROPORTIONS", "pace_quotas mapping cannot be empty"
            )

        survivors_by_id = {item.slot_id: item for item in maint_outcome.survivors}
        eligible_by_id = {slot.slot_id: slot for slot in eligible_slots}
        surviving_slots: list[RankedTrackSlot] = []
        for slot_id in maint_outcome.survivor_ids:
            original = eligible_by_id.get(slot_id)
            if original is None:
                # Defensive path: the pre-filter items were built from eligible slots, so
                # this only happens for hand-crafted direct calls. Reconstruct a minimal
                # ranked slot from the BatchRerankItem record.
                batch = survivors_by_id[slot_id]
                original = RankedTrackSlot(
                    slot_id=batch.slot_id,
                    pace_group=batch.pace_group,
                    zone=batch.zone,
                    start_min=batch.start_min,
                    end_min=batch.end_min,
                    bank_angle_deg=42.0,
                    lead_hours=batch.lead_hours,
                    raw_logit=batch.base_score * 3.0,
                    calibrated_prob=max(0.0, min(1.0, batch.base_score)),
                    safety_eligible=True,
                )
            surviving_slots.append(original)

        decay_info: dict[str, tuple[float, float, float]] = {}
        for slot in surviving_slots:
            lead_clamped = max(0.0, float(slot.lead_hours))
            decay_weight = math.exp(-decay_lambda * lead_clamped)
            base_score = float(slot.calibrated_prob)
            final_score = base_score * decay_weight
            decay_info[slot.slot_id] = (base_score, decay_weight, final_score)

        # Group surviving supply; each pool is score-sorted so its head is the best
        # remaining candidate of that group after proximity decay.
        by_group: dict[str, list[RankedTrackSlot]] = {}
        for slot in surviving_slots:
            by_group.setdefault(slot.pace_group, []).append(slot)
        for group, pool in by_group.items():
            pool.sort(
                key=lambda item: (
                    -decay_info[item.slot_id][2],
                    -float(item.raw_logit),
                    item.slot_id,
                )
            )

        total_supply = len(surviving_slots)
        plan_k = min(top_k, total_supply)
        base_quotas = hamilton_largest_remainder_quotas(pace_quotas, plan_k) if plan_k > 0 else {
            group: 0 for group in pace_quotas
        }
        supply_by_group = {
            group: len(pool) for group, pool in by_group.items() if group in pace_quotas
        }
        target_quotas, quota_notes, supply_shortfalls = reconcile_supply_capacities(
            base_quotas=base_quotas,
            supply_by_group=supply_by_group,
            effective_k=plan_k,
            proportions=pace_quotas,
        )
        shortfall_notes = tuple(quota_notes)

        cursors: dict[str, int] = {group: 0 for group in by_group}
        realized: dict[str, int] = {group: 0 for group in pace_quotas}
        for group in by_group:
            realized.setdefault(group, 0)
        chosen_groups: list[str] = []
        picked: list[tuple[RankedTrackSlot, float, bool]] = []
        overflow_records: list[OverflowReasonRecord] = []

        for _position in range(1, top_k + 1):
            quota_strict: list[tuple[float, RankedTrackSlot]] = []
            quota_relaxed: list[tuple[float, RankedTrackSlot]] = []
            spare_strict: list[tuple[float, RankedTrackSlot]] = []
            spare_relaxed: list[tuple[float, RankedTrackSlot]] = []
            unquoted_strict: list[tuple[float, RankedTrackSlot]] = []
            unquoted_relaxed: list[tuple[float, RankedTrackSlot]] = []
            prefix_groups = tuple(chosen_groups)

            for group, pool in by_group.items():
                cursor = cursors[group]
                if cursor >= len(pool):
                    continue
                candidate = pool[cursor]
                score = decay_info[candidate.slot_id][2]
                strict_ok = sliding_window_strict_ok(
                    prefix_groups,
                    group,
                    sliding_window_size,
                    max_consecutive_same_group,
                )
                bucket_entry = (score, candidate)
                if group in target_quotas:
                    if realized[group] < int(target_quotas[group]):
                        if strict_ok:
                            quota_strict.append(bucket_entry)
                        else:
                            quota_relaxed.append(bucket_entry)
                    elif strict_ok:
                        spare_strict.append(bucket_entry)
                    else:
                        spare_relaxed.append(bucket_entry)
                elif strict_ok:
                    unquoted_strict.append(bucket_entry)
                else:
                    unquoted_relaxed.append(bucket_entry)

            chosen_entry: tuple[float, RankedTrackSlot] | None = None
            relaxed = False
            # Priority 1-2: any constraint-strict pick, quota group first then spare /
            # unquoted groups. This is what makes the final order free of *avoidable*
            # sliding-window overflow whenever another group can fill the position.
            for bucket in (quota_strict, spare_strict, unquoted_strict):
                if bucket:
                    bucket.sort(key=lambda pair: (-pair[0], -float(pair[1].raw_logit), pair[1].slot_id))
                    chosen_entry = bucket[0]
                    break

            # Priority 3-4: every remaining head violates the window; filling wins over
            # leaving a hole, but the unavoidable overflow is recorded with its reason.
            if chosen_entry is None:
                for bucket in (quota_relaxed, spare_relaxed, unquoted_relaxed):
                    if bucket:
                        bucket.sort(key=lambda pair: (-pair[0], -float(pair[1].raw_logit), pair[1].slot_id))
                        chosen_entry = bucket[0]
                        relaxed = True
                        break

            if chosen_entry is None:
                break

            selection_score, chosen_slot = chosen_entry
            group = chosen_slot.pace_group
            cursors[group] += 1
            realized[group] = realized.get(group, 0) + 1
            chosen_groups.append(group)
            picked.append((chosen_slot, selection_score, relaxed))

            if relaxed:
                recent = tuple(
                    prefix_groups[-(sliding_window_size - 1):]
                    if sliding_window_size > 1
                    else ()
                )
                overflow_records.append(
                    OverflowReasonRecord(
                        final_rank=len(picked),
                        slot_id=chosen_slot.slot_id,
                        pace_group=group,
                        reason_code="SLIDING_WINDOW_CAP_UNAVOIDABLE",
                        reason=(
                            "No remaining candidate from any pace group satisfies "
                            f"sliding_window_size={sliding_window_size} / "
                            f"max_consecutive_same_group={max_consecutive_same_group}; "
                            "list was filled with the highest decayed-score candidate and "
                            "the overflow is recorded for audit."
                        ),
                        sliding_window_size=sliding_window_size,
                        max_consecutive_same_group=max_consecutive_same_group,
                        recent_groups=recent,
                        strict_alternative_available=False,
                    )
                )

        final_items: list[FinalRecommendationItem] = []
        for rank_pos, (slot, selection_score, relaxed) in enumerate(picked, start=1):
            base_score, decay_weight, final_score = decay_info[slot.slot_id]
            final_items.append(
                FinalRecommendationItem(
                    final_rank=rank_pos,
                    slot_id=slot.slot_id,
                    pace_group=slot.pace_group,
                    zone=slot.zone,
                    start_min=slot.start_min,
                    end_min=slot.end_min,
                    lead_hours=float(slot.lead_hours),
                    base_score=base_score,
                    decay_weight=decay_weight,
                    final_score=final_score,
                    diversity_adjusted_score=selection_score,
                    raw_logit=float(slot.raw_logit),
                    relaxed_window_constraint=relaxed,
                    selection_mode="RELAXED_WINDOW" if relaxed else "STRICT_WINDOW",
                )
            )

        returned = len(final_items)
        missing_count = max(0, top_k - returned)
        deficits: list[DeficitRecord] = []
        if missing_count > 0:
            quota_shortfall_records = tuple(dict(item) for item in supply_shortfalls)
            if total_supply == 0:
                code = "NO_SURVIVING_CANDIDATES_AFTER_MAINT_FILTER"
                reason = (
                    f"Requested top_k={top_k} but every candidate was removed by the "
                    "half-open maintenance filter or safety guard; the recommendation "
                    "list is intentionally left short rather than emitting blocked slots."
                )
            elif supply_shortfalls:
                code = "SUPPLY_SHORTFALL_AFTER_MAINT_FILTER"
                details = "; ".join(
                    f"{row['pace_group']} supply {row['available_supply']} < quota {row['target_quota']}"
                    for row in supply_shortfalls
                )
                reason = (
                    f"Requested top_k={top_k} but only {total_supply} candidate(s) survived "
                    f"maintenance filtering; available quotas could not be fully filled ({details})."
                )
            else:
                code = "FINAL_CAPACITY_BOUND"
                reason = (
                    f"Requested top_k={top_k} but only {total_supply} candidate(s) remain "
                    "after filtering and diversity selection."
                )
            deficits.append(
                DeficitRecord(
                    missing_count=missing_count,
                    reason_code=code,
                    reason=reason,
                    first_unfilled_position=returned + 1,
                    quota_shortfalls=quota_shortfall_records,
                )
            )

        max_consecutive_run = _max_consecutive_run(chosen_groups)
        quota_sum_conserved = (
            sum(int(v) for v in target_quotas.values()) == returned
            and sum(realized.values()) == returned
        )

        # Build the canonical core first so the digest binds exactly what the receipt and
        # the journal voucher will carry.
        core = {
            "request_id": request_id,
            "config_hash": config_hash,
            "rider_id": rider_id,
            "requested_k": top_k,
            "returned_count": returned,
            "final_order": [item.slot_id for item in final_items],
            "final_groups": [item.pace_group for item in final_items],
            "target_quotas": dict(target_quotas),
            "realized_counts": dict(realized),
            "deficits": [record.to_dict() for record in deficits],
            "overflow_reasons": [record.to_dict() for record in overflow_records],
            "excluded_slot_ids": [str(row.get("slot_id", "")) for row in maint_outcome.excluded_slots],
        }
        digest = compute_reconciliation_digest(core)

        return FinalRecommendation(
            request_id=request_id,
            config_hash=config_hash,
            rider_id=rider_id,
            requested_k=top_k,
            final_slots=tuple(final_items),
            target_quotas=dict(target_quotas),
            realized_counts=dict(realized),
            quota_sum_conserved=quota_sum_conserved,
            max_consecutive_run=max_consecutive_run,
            window_relaxation_count=len(overflow_records),
            shortfall_notes=shortfall_notes,
            supply_shortfalls=tuple(dict(row) for row in supply_shortfalls),
            deficits=tuple(deficits),
            overflow_reasons=tuple(overflow_records),
            excluded_slots=tuple(dict(row) for row in maint_outcome.excluded_slots),
            safety_blocked_slots=tuple(dict(row) for row in safety_blocked_slots),
            sliding_window_size=sliding_window_size,
            max_consecutive_same_group=max_consecutive_same_group,
            reconciliation_digest=digest,
        )
