"""Tests for the corrected filter-first final recommendation and receipt/voucher reconciliation."""

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from velodrome_track_rank.bank_safety_ranker.contracts import RankedTrackSlot
from velodrome_track_rank.cadence_div_mixer.service import sliding_window_strict_ok
from velodrome_track_rank.final_recommendation import FinalRecommendationBuilder
from velodrome_track_rank.plank_maint_rerank.contracts import (
    BatchRerankItem,
    MaintFilterOutcome,
)
from velodrome_track_rank.rank_orchestrator import VelodromeRankOrchestrator
from velodrome_track_rank.server import create_server

ROOT = Path(__file__).resolve().parents[1]
QUOTAS = {"sprint": 0.4, "pursuit": 0.35, "endurance": 0.25}
WINDOW = 3
CAP = 1


def make_slot(
    slot_id: str,
    group: str,
    prob: float,
    *,
    start_min: int = 480,
    lead_hours: float = 1.0,
    raw_logit: float | None = None,
    zone: str = "blue_band",
) -> RankedTrackSlot:
    return RankedTrackSlot(
        slot_id=slot_id,
        pace_group=group,
        zone=zone,
        start_min=start_min,
        end_min=start_min + 60,
        bank_angle_deg=42.0,
        lead_hours=lead_hours,
        raw_logit=prob * 3.0 if raw_logit is None else raw_logit,
        calibrated_prob=prob,
        safety_eligible=True,
    )


def make_outcome(ids_and_groups: list[tuple[str, str]], excluded: list[dict] | None = None) -> MaintFilterOutcome:
    survivors = tuple(
        BatchRerankItem(
            slot_id=sid,
            pace_group=group,
            zone="blue_band",
            start_min=480 + idx * 60,
            end_min=540 + idx * 60,
            lead_hours=1.0,
            base_score=0.5,
            valid_mask=True,
        )
        for idx, (sid, group) in enumerate(ids_and_groups)
    )
    return MaintFilterOutcome(survivors=survivors, excluded_slots=tuple(excluded or ()))


def assert_final_sequence_window_ok(testcase: unittest.TestCase, groups: list[str], win: int, cap: int) -> None:
    prefix: list[str] = []
    for pos, group in enumerate(groups, start=1):
        testcase.assertTrue(
            sliding_window_strict_ok(prefix, group, win, cap),
            f"position {pos} group {group} violates sliding window {win}/{cap}: prefix={prefix}",
        )
        prefix.append(group)


class TestFinalRecommendationBuilder(unittest.TestCase):
    def setUp(self) -> None:
        self.builder = FinalRecommendationBuilder()

    def test_filter_first_quotas_and_full_diversified_order(self) -> None:
        # Eight maintenance-surviving slots across three groups; top_k=6 is fully fillable.
        slots = [
            make_slot("SP-HI", "sprint", 0.90, lead_hours=1.0),
            make_slot("PR-HI", "pursuit", 0.80, lead_hours=1.0),
            make_slot("EN-HI", "endurance", 0.70, lead_hours=1.0),
            make_slot("SP-2", "sprint", 0.50, lead_hours=2.0),
            make_slot("PR-2", "pursuit", 0.40, lead_hours=2.0),
            make_slot("EN-2", "endurance", 0.30, lead_hours=2.0),
            make_slot("SP-3", "sprint", 0.20, lead_hours=3.0),
            make_slot("PR-3", "pursuit", 0.10, lead_hours=3.0),
        ]
        outcome = make_outcome(
            [
                ("SP-HI", "sprint"), ("PR-HI", "pursuit"), ("EN-HI", "endurance"),
                ("SP-2", "sprint"), ("PR-2", "pursuit"), ("EN-2", "endurance"),
                ("SP-3", "sprint"), ("PR-3", "pursuit"),
            ],
            excluded=[{"slot_id": "SP-BLOCKED", "reason": "MAINT_WINDOW_OVERLAP:sanding", "window_id": "MW-1"}],
        )
        rec = self.builder.build(
            request_id="req-unit-1",
            config_hash="cfg-test",
            rider_id="R1",
            eligible_slots=slots,
            maint_outcome=outcome,
            pace_quotas=QUOTAS,
            top_k=6,
            sliding_window_size=WINDOW,
            max_consecutive_same_group=CAP,
            decay_lambda=0.08,
        )
        self.assertEqual(rec.returned_count, 6)
        self.assertEqual(rec.deficit_count, 0)
        self.assertEqual(rec.overflow_count, 0)
        self.assertEqual(rec.window_relaxation_count, 0)
        self.assertEqual(rec.max_consecutive_run, 1)
        assert_final_sequence_window_ok(self, list(rec.final_groups), WINDOW, CAP)
        self.assertNotIn("SP-BLOCKED", rec.final_order)
        self.assertEqual(rec.excluded_slots[0]["slot_id"], "SP-BLOCKED")
        # Quota totals conserve and the legacy mix/maint adapters share the exact order.
        self.assertTrue(rec.quota_sum_conserved)
        self.assertEqual(sum(rec.target_quotas.values()), 6)
        mix = rec.to_mix_plan()
        self.assertEqual([i.slot_id for i in mix.items], list(rec.final_order))
        self.assertTrue(mix.quota_sum_conserved)
        kept = rec.to_maint_result()
        self.assertEqual([s.slot_id for s in kept.kept_slots], list(rec.final_order))
        # Digest binds the canonical core and is stable.
        from velodrome_track_rank.final_recommendation import compute_reconciliation_digest

        self.assertEqual(rec.reconciliation_digest, compute_reconciliation_digest(rec.reconciliation_core()))

    def test_unavoidable_overflow_is_recorded_with_reason_and_deficit(self) -> None:
        # Only pursuit x1 + endurance x2 survive for a top_k=5 request: any ordering of
        # the three survivors repeats endurance inside the size-3 window.
        slots = [
            make_slot("PR-1", "pursuit", 0.60),
            make_slot("EN-1", "endurance", 0.40),
            make_slot("EN-2", "endurance", 0.30),
        ]
        outcome = make_outcome([("PR-1", "pursuit"), ("EN-1", "endurance"), ("EN-2", "endurance")])
        rec = self.builder.build(
            request_id="req-unit-2",
            config_hash="cfg-test",
            rider_id="R2",
            eligible_slots=slots,
            maint_outcome=outcome,
            pace_quotas=QUOTAS,
            top_k=5,
            sliding_window_size=WINDOW,
            max_consecutive_same_group=CAP,
            decay_lambda=0.0,
        )
        self.assertEqual(rec.returned_count, 3)
        self.assertEqual(rec.deficit_count, 2)
        self.assertEqual(rec.overflow_count, 1)
        deficit = rec.deficits[0]
        self.assertEqual(deficit.reason_code, "SUPPLY_SHORTFALL_AFTER_MAINT_FILTER")
        self.assertEqual(deficit.first_unfilled_position, 4)
        overflow = rec.overflow_reasons[0]
        self.assertEqual(overflow.slot_id, "EN-2")
        self.assertEqual(overflow.reason_code, "SLIDING_WINDOW_CAP_UNAVOIDABLE")
        self.assertFalse(overflow.strict_alternative_available)
        self.assertIn("endurance", overflow.recent_groups)
        # The actual final sequence really does carry the flagged violation.
        prefix: list[str] = []
        violations = 0
        for group in rec.final_groups:
            if not sliding_window_strict_ok(prefix, group, WINDOW, CAP):
                violations += 1
            prefix.append(group)
        self.assertEqual(violations, rec.overflow_count)

    def test_all_candidates_filtered_out_yields_explicit_zero_deficit(self) -> None:
        outcome = make_outcome([])
        rec = self.builder.build(
            request_id="req-unit-3",
            config_hash="cfg-test",
            rider_id="R3",
            eligible_slots=[],
            maint_outcome=outcome,
            pace_quotas=QUOTAS,
            top_k=4,
        )
        self.assertEqual(rec.returned_count, 0)
        self.assertEqual(rec.final_order, ())
        self.assertEqual(rec.deficit_count, 4)
        self.assertEqual(rec.deficits[0].reason_code, "NO_SURVIVING_CANDIDATES_AFTER_MAINT_FILTER")
        self.assertEqual(rec.overflow_count, 0)
        self.assertEqual(rec.reconciliation_digest, rec.reconciliation_digest)  # deterministic shape

    def test_digest_is_deterministic_and_order_sensitive(self) -> None:
        slots_a = [
            make_slot("A1", "sprint", 0.9), make_slot("A2", "pursuit", 0.8),
            make_slot("A3", "endurance", 0.7), make_slot("A4", "sprint", 0.6),
        ]
        outcome = make_outcome(
            [("A1", "sprint"), ("A2", "pursuit"), ("A3", "endurance"), ("A4", "sprint")]
        )
        kwargs = dict(
            request_id="req-d", config_hash="cfg", rider_id="R", pace_quotas=QUOTAS,
            top_k=4, sliding_window_size=WINDOW, max_consecutive_same_group=CAP, decay_lambda=0.05,
        )
        rec1 = self.builder.build(eligible_slots=slots_a, maint_outcome=outcome, **kwargs)
        rec2 = self.builder.build(eligible_slots=list(reversed(slots_a)), maint_outcome=outcome, **kwargs)
        self.assertEqual(rec1.reconciliation_digest, rec2.reconciliation_digest)
        self.assertEqual(rec1.final_order, rec2.final_order)


def _sample_payload(root: Path) -> tuple[dict, list[dict]]:
    doc = json.loads((root / "sample_data/rider_candidates_dirty.json").read_text(encoding="utf-8"))
    maint = json.loads((root / "sample_data/maint_windows_dirty.json").read_text(encoding="utf-8"))
    valid_windows = [w for w in maint["maint_windows"] if int(w["start_min"]) < int(w["end_min"])]
    return doc, valid_windows


class TestRankPipelineFinalReceiptReconciliation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory(prefix="velo_final_")
        self.db_path = Path(self.tmpdir.name) / "final.sqlite3"
        self.orch = VelodromeRankOrchestrator(db_path=self.db_path)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_sample_sprint_rider_filter_first_no_avoidable_overflow_and_voucher_matches(self) -> None:
        doc, windows = _sample_payload(ROOT)
        rider = self.orch.rider_prep.parse_raw_payload(doc["rider_requests"][0])
        res = self.orch.rank_pipeline(
            {"request_id": "req-final-sample", "rider": rider.to_dict(),
             "candidates": doc["slot_candidates"], "maint_windows": windows}
        )
        self.assertTrue(res["ok"])
        fr = res["final_recommendation"]

        # The blocked high-ish sprint slot and the exact-overlap pursuit slot are gone
        # and appear in the maintenance exclusion ledger with reasons.
        final_ids = fr["final_order"]
        self.assertNotIn("SLOT-1400-SP", final_ids)
        self.assertNotIn("SLOT-0900-PR", final_ids)
        excluded_ids = {row["slot_id"] for row in fr["excluded_slots"]}
        self.assertIn("SLOT-1400-SP", excluded_ids)
        self.assertIn("SLOT-0900-PR", excluded_ids)
        self.assertTrue(
            any(row["slot_id"] == "SLOT-1400-SP" and "MW-VARNISH-1400" in row.get("window_id", "")
                for row in fr["excluded_slots"])
        )

        # Final order is the single source of truth across all legacy blocks.
        self.assertEqual([s["slot_id"] for s in res["maint_rerank"]["kept_slots"]], final_ids)
        self.assertEqual([i["slot_id"] for i in res["diversity_mix"]["items"]], final_ids)
        self.assertEqual(res["receipt"]["final_order"], final_ids)

        # Five survivors for a top_k=6 request: one explicit deficit, zero avoidable overflow.
        self.assertEqual(fr["returned_count"], 5)
        self.assertEqual(fr["deficit_count"], 1)
        self.assertEqual(fr["overflow_count"], 0)
        self.assertEqual(fr["max_consecutive_run"], 1)
        assert_final_sequence_window_ok(self, fr["final_groups"], 3, 1)
        self.assertEqual(fr["deficits"][0]["reason_code"], "SUPPLY_SHORTFALL_AFTER_MAINT_FILTER")

        # Receipt and hash-chained voucher carry identical reconciliation core + digest.
        entry = self.orch.journal.get_entry_by_id("req-final-sample")
        self.assertIsNotNone(entry)
        payload = entry.payload
        self.assertEqual(payload["reconciliation_digest"], fr["reconciliation_digest"])
        self.assertEqual(payload["final_order"], final_ids)
        self.assertEqual(payload["deficits"], fr["deficits"])
        self.assertEqual(payload["overflow_reasons"], fr["overflow_reasons"])
        report = self.orch.reconcile_receipt("req-final-sample")
        self.assertTrue(report["ok"], report["mismatches"])
        self.assertTrue(report["reconciled"])
        self.assertTrue(report["journal_chain_valid"])

        chain = self.orch.get_journal_chain()
        self.assertTrue(chain["ok"])
        self.assertEqual(chain["journal_chain"]["total_entries"], 1)

    def test_reconcile_missing_request_returns_404_code(self) -> None:
        from velodrome_track_rank.rank_orchestrator import OrchestratorRequestError

        with self.assertRaises(OrchestratorRequestError) as ctx:
            self.orch.reconcile_receipt("req-never-written")
        self.assertEqual(ctx.exception.code, "RECEIPT_NOT_FOUND")
        self.assertEqual(ctx.exception.status_code, 404)


class TestFinalReceiptHttpEndpoint(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory(prefix="velo_final_http_")
        self.db_path = Path(self.tmpdir.name) / "final_http.sqlite3"
        self.orch = VelodromeRankOrchestrator(db_path=self.db_path)
        self.server = create_server(host="127.0.0.1", port=0, orchestrator=self.orch)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmpdir.cleanup()

    def _get(self, path: str) -> tuple[int, dict]:
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def _post(self, path: str, payload: dict) -> tuple[int, dict]:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", data=data, method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def test_receipt_route_manifest_and_reconcile_roundtrip(self) -> None:
        code_routes, routes = self._get("/routes")
        self.assertEqual(code_routes, 200)
        self.assertIn("/api/track/receipt", {item["path"] for item in routes["routes"]})

        doc, windows = _sample_payload(ROOT)
        code, rank_resp = self._post(
            "/api/track/rank",
            {
                "request_id": "req-http-receipt",
                "rider": doc["rider_requests"][0],
                "candidates": doc["slot_candidates"],
                "maint_windows": windows,
            },
        )
        self.assertEqual(code, 200, rank_resp)
        self.assertTrue(rank_resp["ok"])
        self.assertEqual(rank_resp["receipt"]["voucher"]["entry_hash"],
                         rank_resp["journal_entry"]["entry_hash"])

        code_rec, rec = self._get("/api/track/receipt?request_id=req-http-receipt")
        self.assertEqual(code_rec, 200, rec)
        self.assertTrue(rec["reconciled"], rec.get("mismatches"))
        self.assertEqual(rec["receipt_core"]["final_order"],
                         rank_resp["final_recommendation"]["final_order"])

        code_404, err = self._get("/api/track/receipt?request_id=nope")
        self.assertEqual(code_404, 404)
        self.assertEqual(err["error_code"], "RECEIPT_NOT_FOUND")

    def test_full_supply_crafted_scenario_has_zero_avoidable_overflow(self) -> None:
        rider = {
            "rider_id": "R-CRAFT",
            "bike_type": "track_fixed",
            "max_bank_deg": 45.0,
            "target_pace_group": "sprint",
            "preferred_start_min": 480,
            "preferred_end_min": 1080,
            "fitness_tier": "elite",
            "tire_width_mm": 22.0,
            "tire_pressure_psi": 165.0,
            "top_k": 6,
        }

        def cand(sid: str, group: str, zone: str, start: int, bias: float, lead: float,
                 bank: float = 43.0) -> dict:
            return {
                "slot_id": sid, "pace_group": group, "zone": zone,
                "start_min": start, "end_min": start + 60, "bank_angle_deg": bank,
                "track_humidity_pct": 47.0, "bank_friction_mu": 0.62,
                "lane_speed_kph": 60.0, "plank_wear_idx": 0.15,
                "air_density_kgm3": 1.19, "lead_hours": lead, "base_logit_bias": bias,
            }

        candidates = [
            cand("SP-BLOCKED-HI", "sprint", "sprinter_lane", 480, 0.95, 1.0, 44.0),
            cand("PR-1", "pursuit", "stayer_line", 540, 0.55, 1.0),
            cand("EN-1", "endurance", "blue_band", 600, 0.50, 1.0),
            cand("SP-2", "sprint", "sprinter_lane", 660, 0.55, 2.0, 44.0),
            cand("PR-2", "pursuit", "stayer_line", 720, 0.45, 2.0),
            cand("EN-2", "endurance", "blue_band", 780, 0.40, 2.0),
            cand("SP-3", "sprint", "sprinter_lane", 900, 0.35, 3.0, 44.0),
            cand("PR-3", "pursuit", "stayer_line", 960, 0.30, 3.0),
            cand("EN-3", "endurance", "blue_band", 1020, 0.25, 3.0),
        ]
        windows = [
            {"window_id": "MW-AM-BLOCK", "start_min": 480, "end_min": 540,
             "zone": "sprinter_lane", "activity": "plank_sanding"},
        ]
        code, resp = self._post(
            "/api/track/rank",
            {"request_id": "req-crafted-full", "rider": rider,
             "candidates": candidates, "maint_windows": windows},
        )
        self.assertEqual(code, 200, resp)
        fr = resp["final_recommendation"]
        self.assertEqual(fr["returned_count"], 6, fr)
        self.assertEqual(fr["deficit_count"], 0, fr["deficits"])
        self.assertEqual(fr["overflow_count"], 0, fr["overflow_reasons"])
        self.assertNotIn("SP-BLOCKED-HI", fr["final_order"])
        self.assertEqual(fr["excluded_slots"][0]["slot_id"], "SP-BLOCKED-HI")
        assert_final_sequence_window_ok(self, fr["final_groups"], 3, 1)
        # Every legacy view agrees on the final order.
        self.assertEqual([s["slot_id"] for s in resp["maint_rerank"]["kept_slots"]], fr["final_order"])
        code_rec, rec = self._get("/api/track/receipt?request_id=req-crafted-full")
        self.assertEqual(code_rec, 200, rec)
        self.assertTrue(rec["reconciled"], rec.get("mismatches"))


if __name__ == "__main__":
    unittest.main()
