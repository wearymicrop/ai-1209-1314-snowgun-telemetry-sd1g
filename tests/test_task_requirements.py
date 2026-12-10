"""Task acceptance tests for the snowgun-opt hardening pass.

Covers the four reported defects / requirements:

1. Newer *valid* retests of the same gun must drive the existing ranking entry, and
   the canonical winner must be invariant to arrival order and micro-batch span.
2. An axis missing for the whole batch is imputed with the *active policy generation*
   fallback; after a rollback (and generation switch) the restored configuration is
   what the next ranking uses.
3. Same input partitioned into micro-batches or run whole (and permuted) yields identical
   ranking tags, scores and accumulated weights.
4. Magnitude-disparate readings stay safe and fast; the system keeps every gun while
   deterministically winsorizing policy-envelope breaches and exposes the trade-off
   rationale. Plus a regression guard for the old O(N*C) re-ranking fold.
"""

from __future__ import annotations

import json
import random
import tempfile
import time
import unittest
from pathlib import Path

from snowgun_opt.config_reconcile import ConfigReconciler
from snowgun_opt.http_api import SnowgunRouter
from snowgun_opt.nozzle_reduce import FixedPointNozzleReducer
from snowgun_opt.pipeline import SnowgunOptimizationEngine
from snowgun_opt.resort_store import PolicyGeneration
from snowgun_opt.slope_intake import SlopeTelemetryIntake
from snowgun_opt.wetbulb_scale import (
    SCALE_TICKS,
    ExtremeValueGovernor,
    ScaledNozzleBatch,
    ScaledNozzleVec,
    WetbulbFeatureScaler,
)

DATA_DIR = Path(__file__).resolve().parents[1] / "data"


def _row(gun_tag: str, zone: str = "ZONE-NORTH", ts: int = 1765250000, **over) -> dict:
    rec = {
        "gun_tag": gun_tag,
        "piste_zone": zone,
        "nozzle_ring": "ring-4x12",
        "sample_ts": ts,
        "wetbulb_c": -5.0,
        "water_air_ratio": 0.65,
        "nucleator_mm": 1.4,
        "plume_throw_m": 28.0,
        "freeze_risk": 0.08,
        "snow_yield_label": 0.85,
        "idle_gun_slot": False,
    }
    rec.update(over)
    return rec


def _task_dataset() -> list[dict]:
    """Retest pair + extreme spike + real severe condition + fully-partial missing."""
    return [
        # Same gun: old poor reading vs newer valid retest (the new one must win).
        _row("SG-R1", "ZONE-A", 1765250000, wetbulb_c=-9.0, plume_throw_m=18.0,
             snow_yield_label=0.30, freeze_risk=0.30),
        _row("SG-R1", "ZONE-A", 1765260000, wetbulb_c=-6.0, plume_throw_m=34.0,
             snow_yield_label=0.95, freeze_risk=0.05),
        # Impossible magnitude spikes (numerical extremes / sensor faults).
        _row("SG-EXT", "ZONE-C", 1765251000, wetbulb_c=1e120, water_air_ratio=1e-120,
             nucleator_mm=1.2, plume_throw_m=25.0),
        # Real severe-but-plausible working condition inside the physical envelope.
        _row("SG-REAL", "ZONE-C", 1765251002, wetbulb_c=-38.0, water_air_ratio=0.55,
             nucleator_mm=1.3, plume_throw_m=60.0, freeze_risk=0.20),
        # One axis missing for this gun but observed for others (partial imputation).
        _row("SG-MISS", "ZONE-D", 1765251003, wetbulb_c=-888.0, water_air_ratio=None),
        _row("SG-OK", "ZONE-A", 1765255000, wetbulb_c=-5.5, plume_throw_m=30.0,
             snow_yield_label=0.88),
    ]


class TestNewestRetestCanonicalization(unittest.TestCase):
    def setUp(self) -> None:
        self.gen = PolicyGeneration("alpine-gen1", 1, 1765300000, {}, {})
        self.intake = SlopeTelemetryIntake.from_generation(self.gen)

    def test_newest_valid_retest_wins_and_loser_is_duplicate_mask(self) -> None:
        items = [
            _row("SG-DUP", ts=1765250001, wetbulb_c=-9.0),
            _row("SG-DUP", ts=1765260001, wetbulb_c=-2.0),
        ]
        chunk = self.intake.normalize_stream(items)
        operational = [r for r in chunk.rows if r.operational]
        self.assertEqual(len(operational), 1)
        winner = operational[0]
        self.assertEqual(winner.gun_tag, "SG-DUP")
        self.assertEqual(winner.sample_ts, 1765260001)
        self.assertEqual(winner.wetbulb_c, -2.0)
        self.assertEqual(chunk.metrics.duplicate_total, 1)
        losers = [r for r in chunk.rows if r.drop_code == "DUPLICATE_GUN"]
        self.assertEqual(len(losers), 1)
        self.assertEqual(losers[0].sample_ts, 1765250001)

    def test_winner_and_digest_invariant_to_arrival_order(self) -> None:
        old = _row("SG-DUP", ts=1765250001, wetbulb_c=-9.0, plume_throw_m=18.0)
        new = _row("SG-DUP", ts=1765260001, wetbulb_c=-2.0, plume_throw_m=36.0)
        other = _row("SG-OK", ts=1765255000)
        c_fwd = self.intake.normalize_stream([old, new, other])
        c_rev = self.intake.normalize_stream([other, new, old])
        w_fwd = [r for r in c_fwd.rows if r.operational and r.gun_tag == "SG-DUP"][0]
        w_rev = [r for r in c_rev.rows if r.operational and r.gun_tag == "SG-DUP"][0]
        self.assertEqual((w_fwd.sample_ts, w_fwd.wetbulb_c, w_fwd.plume_throw_m),
                         (w_rev.sample_ts, w_rev.wetbulb_c, w_rev.plume_throw_m))
        self.assertEqual(self.intake.stream_digest(c_fwd), self.intake.stream_digest(c_rev))

    def test_equal_timestamp_conflict_is_canonical_across_permutations(self) -> None:
        a = _row("SG-TIE", ts=1765250000, wetbulb_c=-3.0)
        b = _row("SG-TIE", ts=1765250000, wetbulb_c=-7.0)
        winners = set()
        for order in ([a, b], [b, a]):
            chunk = self.intake.normalize_stream(order)
            winner = [r for r in chunk.rows if r.operational and r.gun_tag == "SG-TIE"][0]
            winners.add(winner.wetbulb_c)
            self.assertEqual(chunk.metrics.duplicate_total, 1)
        self.assertEqual(len(winners), 1)

    def test_future_dated_retest_is_clipped_and_does_not_replace_valid_old(self) -> None:
        items = [
            _row("SG-OLD", ts=1765250000, wetbulb_c=-6.0),
            _row("SG-OLD", ts=1765355555, wetbulb_c=-12.0),  # past window_end
        ]
        chunk = self.intake.normalize_stream(items)
        operational = [r for r in chunk.rows if r.operational]
        self.assertEqual(len(operational), 1)
        self.assertEqual(operational[0].sample_ts, 1765250000)
        self.assertEqual(operational[0].wetbulb_c, -6.0)
        self.assertEqual(chunk.metrics.future_clipped_total, 1)
        self.assertEqual(chunk.metrics.duplicate_total, 0)

    def test_partition_spans_conserve_canonical_winners(self) -> None:
        items = [_row(f"SG-{i:02d}", ts=1765250000 + i) for i in range(10)]
        items += [_row("SG-03", ts=1765299999, wetbulb_c=-1.0)]  # newer retest of SG-03
        for span in (1, 3, 100):
            chunks = self.intake.split_chunks(items, batch_span=span)
            operational = [r for ch in chunks for r in ch.rows if r.operational]
            self.assertEqual(len(operational), 10)
            winner = [r for r in operational if r.gun_tag == "SG-03"][0]
            self.assertEqual(winner.sample_ts, 1765299999)
            self.assertEqual(winner.wetbulb_c, -1.0)


class TestEngineRetestRankingEntry(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = SnowgunOptimizationEngine(store_path=":memory:")

    def tearDown(self) -> None:
        self.engine.shutdown()

    def test_rank_entry_reflects_newer_retest_not_old_reading(self) -> None:
        items = [
            _row("SG-R1", "ZONE-A", 1765250000, wetbulb_c=-9.0, plume_throw_m=18.0,
                 snow_yield_label=0.30, freeze_risk=0.30),
            _row("SG-R1", "ZONE-A", 1765260000, wetbulb_c=-6.0, plume_throw_m=34.0,
                 snow_yield_label=0.95, freeze_risk=0.05),
            _row("SG-OK", "ZONE-A", 1765255000, wetbulb_c=-5.5, plume_throw_m=30.0,
                 snow_yield_label=0.88),
        ]
        result = self.engine.optimize_stream(items, batch_span=3, idem_key="retest-main")
        leader = result["top_configs"][0]
        self.assertEqual(leader["gun_tag"], "SG-R1")
        self.assertEqual(leader["wetbulb_c"], -6.0)
        # Newer strong readings produce the expected fixed-point score (~0.67).
        self.assertAlmostEqual(leader["effective_score"], 0.67, places=6)
        self.assertGreater(leader["effective_score"], result["top_configs"][1]["effective_score"])

        # Control: the stale old reading alone would only score ~0.05 for SG-R1, proving
        # the entry now actually consumes the newer retest.
        old_only = [items[0], items[2]]
        control = SnowgunOptimizationEngine(store_path=":memory:")
        try:
            ctrl = control.optimize_stream(old_only, batch_span=3, idem_key="retest-control")
            r1 = next(c for c in ctrl["top_configs"] if c["gun_tag"] == "SG-R1")
            self.assertLess(r1["effective_score"], 0.1)
        finally:
            control.shutdown()

    def test_span_and_permutation_invariance_of_rank_and_weights(self) -> None:
        dataset = _task_dataset()
        signatures = []
        for span in (1, 2, 3, 7, 64):
            eng = SnowgunOptimizationEngine(store_path=":memory:")
            try:
                out = eng.optimize_stream(dataset, batch_span=span, idem_key=f"inv-span-{span}")
                signatures.append((
                    [c["gun_tag"] for c in out["top_configs"]],
                    [c["effective_score"] for c in out["top_configs"]],
                    out["updated_coeffs"],
                    out["feature_governance"]["adjusted_total"],
                    {c["gun_tag"]: c["governed_axes"] for c in out["top_configs"]},
                ))
            finally:
                eng.shutdown()

        permuted = list(dataset)
        random.Random(20261210).shuffle(permuted)
        eng = SnowgunOptimizationEngine(store_path=":memory:")
        try:
            out = eng.optimize_stream(permuted, batch_span=2, idem_key="inv-perm")
            signatures.append((
                [c["gun_tag"] for c in out["top_configs"]],
                [c["effective_score"] for c in out["top_configs"]],
                out["updated_coeffs"],
                out["feature_governance"]["adjusted_total"],
                {c["gun_tag"]: c["governed_axes"] for c in out["top_configs"]},
            ))
        finally:
            eng.shutdown()

        reference = signatures[0]
        for sig in signatures[1:]:
            self.assertEqual(sig[0], reference[0])
            self.assertEqual(sig[1], reference[1])
            self.assertEqual(sig[2], reference[2])
            self.assertEqual(sig[3], reference[3])
            self.assertEqual(sig[4], reference[4])


class TestAllMissingFallbackAndRollback(unittest.TestCase):
    def test_scaler_imputes_whole_missing_axis_with_generation_fallback(self) -> None:
        gen = PolicyGeneration(
            "alpine-gen1", 1, 1765300000, {},
            {
                "missing_markers": [-888.0, -777.0],
                "fallback_means": {"wetbulb_c": -4.0, "water_air_ratio": 0.65,
                                    "nucleator_mm": 1.4, "plume_throw_m": 28.0},
            },
        )
        intake = SlopeTelemetryIntake.from_generation(gen)
        scaler = WetbulbFeatureScaler.from_generation(gen)
        items = [
            _row("G1", wetbulb_c=-888.0),
            _row("G2", wetbulb_c=-777.0),
            _row("G3", wetbulb_c=None),
        ]
        chunk = intake.normalize_stream(items)
        boxes = scaler.fit_chunk_moments(chunk)
        self.assertEqual(boxes["wetbulb_c"].sample_n, 0)
        scaled = scaler.scale_chunk(chunk, boxes)
        for vec in scaled.vectors:
            self.assertIn("wetbulb_c", vec.imputed_axes)
            self.assertEqual(vec.z_ticks["wetbulb_c"], 0)
            self.assertEqual(vec.raw_wetbulb_c, -4.0)
        summary = scaler.imputation_summary(boxes)
        self.assertEqual(summary["fully_missing_axes"], ["wetbulb_c"])
        self.assertEqual(summary["axes"]["wetbulb_c"]["fallback_mean"], -4.0)

    def test_engine_uses_active_gen1_fallback_for_all_missing_metric(self) -> None:
        engine = SnowgunOptimizationEngine(store_path=":memory:")
        try:
            items = [
                _row("SG-M1", "ZONE-A", 1765250001, wetbulb_c=-888.0, plume_throw_m=26.0),
                _row("SG-M2", "ZONE-A", 1765250002, wetbulb_c=-777.0, plume_throw_m=30.0),
                _row("SG-M3", "ZONE-B", 1765250003, wetbulb_c=None, plume_throw_m=32.0),
            ]
            out = engine.optimize_stream(items, batch_span=2, idem_key="fallback-g1")
            self.assertEqual(out["imputation"]["fully_missing_axes"], ["wetbulb_c"])
            self.assertEqual(out["imputation"]["fallback_values"]["wetbulb_c"], -4.5)
            self.assertTrue(all(c["wetbulb_c"] == -4.5 for c in out["top_configs"]))
            for cfg in out["top_configs"]:
                self.assertIn("wetbulb_c", cfg["imputed_axes"])
                self.assertEqual(cfg["imputed_values"]["wetbulb_c"], -4.5)
        finally:
            engine.shutdown()

    def test_policy_switch_uses_gen2_fallback(self) -> None:
        engine = SnowgunOptimizationEngine(store_path=":memory:")
        try:
            engine.activate_generation("alpine-gen2")
            items = [_row("SG-M1", wetbulb_c=-888.0), _row("SG-M2", wetbulb_c=None)]
            out = engine.optimize_stream(items, batch_span=2, idem_key="fallback-g2")
            self.assertEqual(out["policy_gen"], "alpine-gen2")
            self.assertEqual(out["imputation"]["fallback_values"]["wetbulb_c"], -3.2)
            self.assertTrue(all(c["wetbulb_c"] == -3.2 for c in out["top_configs"]))
        finally:
            engine.shutdown()

    def test_rollback_then_rerun_uses_restored_config_without_key_collision(self) -> None:
        engine = SnowgunOptimizationEngine(store_path=":memory:")
        try:
            items = [
                _row("SG-M1", "ZONE-A", 1765250001, wetbulb_c=-888.0, plume_throw_m=26.0),
                _row("SG-M2", "ZONE-A", 1765250002, wetbulb_c=-777.0, plume_throw_m=30.0),
                _row("SG-M3", "ZONE-B", 1765250003, wetbulb_c=None, plume_throw_m=32.0),
            ]
            engine.optimize_stream(items, batch_span=2, idem_key="rb-run-1")
            engine.optimize_stream(items, batch_span=2, idem_key="rb-run-2")
            rb = engine.rollback_epoch(1, reason_note="task-test-rewind")
            self.assertEqual(rb["active_epoch"], 1)
            self.assertEqual(rb["buffered_guns"], 0)
            self.assertEqual(engine.state_overview()["active_epoch"], 1)

            # Re-running the same canonical stream after rewind must succeed and compute
            # with the restored gen1 configuration/fallback (previously a snap_key clash).
            out = engine.optimize_stream(items, batch_span=2, idem_key="rb-run-3")
            self.assertFalse(out["was_cached"])
            self.assertEqual(out["imputation"]["fallback_values"]["wetbulb_c"], -4.5)
            self.assertTrue(all(c["wetbulb_c"] == -4.5 for c in out["top_configs"]))
            self.assertIn("rewind", out["snap_key"])
            self.assertEqual(engine.state_overview()["active_epoch"], 2)
        finally:
            engine.shutdown()

    def test_gen2_rollback_to_zero_then_rerun_uses_restored_gen2_config(self) -> None:
        engine = SnowgunOptimizationEngine(store_path=":memory:")
        try:
            engine.activate_generation("alpine-gen2")
            items = [_row("SG-M1", wetbulb_c=-888.0), _row("SG-M2", wetbulb_c=None)]
            engine.optimize_stream(items, batch_span=2, idem_key="g2-rb-1")
            rb = engine.rollback_epoch(0, reason_note="g2-full-rewind")
            self.assertEqual(rb["active_epoch"], 0)
            out = engine.optimize_stream(items, batch_span=2, idem_key="g2-rb-2")
            self.assertEqual(out["policy_gen"], "alpine-gen2")
            self.assertTrue(all(c["wetbulb_c"] == -3.2 for c in out["top_configs"]))
        finally:
            engine.shutdown()


class TestExtremeGovernanceTradeoff(unittest.TestCase):
    def test_spikes_are_retained_and_winsorized_with_reason(self) -> None:
        engine = SnowgunOptimizationEngine(store_path=":memory:")
        try:
            out = engine.optimize_stream(_task_dataset(), batch_span=3, idem_key="gov-main")
            gov = out["feature_governance"]
            self.assertTrue(gov["enabled"])
            self.assertEqual(gov["decision"], "RETAIN_ALL_GUNS_WINSORIZE_EXTREMES")
            self.assertEqual(gov["dropped_guns"], 0)
            self.assertEqual(gov["retained_guns"], out["active_guns"])
            self.assertGreaterEqual(gov["adjusted_total"], 2)
            self.assertIn("保留", gov["rationale"])
            self.assertTrue(("缩尾" in gov["rationale"]) or ("包络" in gov["rationale"]))
            self.assertGreaterEqual(gov["axes"]["wetbulb_c"]["adjusted_n"], 1)
            self.assertGreaterEqual(gov["axes"]["water_air_ratio"]["adjusted_n"], 1)

            tags = {c["gun_tag"]: c for c in out["top_configs"]}
            # The extreme gun is NOT dropped: it still appears in the ranking.
            self.assertIn("SG-EXT", tags)
            self.assertIn("wetbulb_c", tags["SG-EXT"]["governed_axes"])
            self.assertIn("water_air_ratio", tags["SG-EXT"]["governed_axes"])
            # Audit sample carries before/after values and reasons.
            sample = gov["adjustments"]
            self.assertTrue(sample)
            ext_wb = next(a for a in sample if a["gun_tag"] == "SG-EXT" and a["axis"] == "wetbulb_c")
            self.assertEqual(ext_wb["raw_value"], 1e120)
            self.assertEqual(ext_wb["governed_value"], 6.0)
            self.assertIn("ENVELOPE", ext_wb["reason"])

            kinds = [r["event_kind"] for r in engine.store._db.execute(
                "SELECT event_kind FROM opt_event_log WHERE policy_gen='alpine-gen1'"
            ).fetchall()]
            self.assertIn("EXTREME_VALUE_GOVERNED", kinds)
        finally:
            engine.shutdown()

    def test_real_extreme_condition_within_envelope_is_accepted_raw(self) -> None:
        engine = SnowgunOptimizationEngine(store_path=":memory:")
        try:
            items = [
                _row("SG-REAL", "ZONE-C", 1765251002, wetbulb_c=-38.0, plume_throw_m=60.0,
                     freeze_risk=0.20),
                _row("SG-ONE", "ZONE-C", 1765251003, wetbulb_c=-6.0, plume_throw_m=30.0),
            ]
            out = engine.optimize_stream(items, batch_span=2, idem_key="gov-real")
            gov = out["feature_governance"]
            self.assertEqual(gov["adjusted_total"], 0)
            real = next(c for c in out["top_configs"] if c["gun_tag"] == "SG-REAL")
            self.assertEqual(real["governed_axes"], [])
            # Raw severe condition survives into the ranking report (no data loss).
            self.assertEqual(real["wetbulb_c"], -38.0)
        finally:
            engine.shutdown()

    def test_governor_can_be_disabled_by_policy(self) -> None:
        policy_doc = json.loads((DATA_DIR / "snowgun_policy.json").read_text(encoding="utf-8"))
        policy_doc["generations"]["alpine-gen1"]["extreme_governance"]["enabled"] = False
        with tempfile.TemporaryDirectory() as tmp:
            policy_path = Path(tmp) / "policy.json"
            policy_path.write_text(json.dumps(policy_doc), encoding="utf-8")
            engine = SnowgunOptimizationEngine(store_path=":memory:", policy_file=policy_path)
            try:
                items = [
                    _row("SG-EXT", wetbulb_c=1e120, water_air_ratio=1e-120),
                    _row("SG-OK", wetbulb_c=-5.0),
                ]
                out = engine.optimize_stream(items, batch_span=2, idem_key="gov-off")
                self.assertFalse(out["feature_governance"]["enabled"])
                self.assertEqual(out["feature_governance"]["adjusted_total"], 0)
                ext = next(c for c in out["top_configs"] if c["gun_tag"] == "SG-EXT")
                self.assertEqual(ext["wetbulb_c"], 1e120)
            finally:
                engine.shutdown()

    def test_governance_report_is_partition_invariant(self) -> None:
        dataset = _task_dataset()
        reports = []
        for span in (1, 3, 50):
            eng = SnowgunOptimizationEngine(store_path=":memory:")
            try:
                out = eng.optimize_stream(dataset, batch_span=span, idem_key=f"gov-inv-{span}")
                reports.append((
                    out["feature_governance"]["adjusted_total"],
                    {a: s["adjusted_n"] for a, s in out["feature_governance"]["axes"].items()},
                    {c["gun_tag"]: c["governed_axes"] for c in out["top_configs"]},
                ))
            finally:
                eng.shutdown()
        self.assertEqual(reports[0], reports[1])
        self.assertEqual(reports[0], reports[2])


class TestParityAndPerformanceGuards(unittest.TestCase):
    def test_five_mode_parity_on_task_dataset_has_zero_drift(self) -> None:
        engine = SnowgunOptimizationEngine(store_path=":memory:")
        try:
            summary = ConfigReconciler(engine.active_generation).verify_five_modes(
                _task_dataset(), batch_span=2, shuffle_seed=20261210
            )
            self.assertTrue(summary.exact_match)
            self.assertTrue(summary.ranking_match)
            self.assertEqual(summary.max_tick_delta, 0)
            self.assertEqual(summary.max_coeff_tick_delta, 0)
        finally:
            engine.shutdown()

    def test_reduce_stream_many_single_batches_is_fast_and_exact(self) -> None:
        axes = ("wetbulb_c", "water_air_ratio", "nucleator_mm", "plume_throw_m")

        def vec(i: int) -> ScaledNozzleVec:
            quad = (-i % 5, i % 7, (i * 2) % 3 - 1, (i % 11) - 5)
            zt = {a: v * SCALE_TICKS // 2 for a, v in zip(axes, quad)}
            return ScaledNozzleVec(
                gun_tag=f"SG-{i:05d}", piste_zone=f"Z-{i % 9}", policy_gen="alpine-gen1",
                z_ticks=zt, z_floats={a: t / SCALE_TICKS for a, t in zt.items()},
                raw_wetbulb_c=-4.0, freeze_risk=0.08, snow_yield_label=0.8, operational=True,
            )

        n = 1200
        vecs = [vec(i) for i in range(n)]
        reducer = FixedPointNozzleReducer(
            "alpine-gen1",
            {"wetbulb_c": -0.36, "water_air_ratio": 0.28,
             "nucleator_mm": 0.22, "plume_throw_m": 0.31},
        )
        full = reducer.reduce_batch(ScaledNozzleBatch("alpine-gen1", "full", vecs))
        singles = [ScaledNozzleBatch("alpine-gen1", f"s{i}", [v]) for i, v in enumerate(vecs)]
        t0 = time.perf_counter()
        merged = reducer.reduce_stream(singles)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(elapsed_ms, 2000.0)
        self.assertEqual([x.gun_tag for x in merged.ordered_nozzles],
                         [x.gun_tag for x in full.ordered_nozzles])
        self.assertEqual(merged.total_score_ticks, full.total_score_ticks)
        self.assertEqual(merged.grad_ticks_total, full.grad_ticks_total)

    def test_throughput_benchmark_remains_healthy(self) -> None:
        engine = SnowgunOptimizationEngine(store_path=":memory:")
        try:
            stats = ConfigReconciler(engine.active_generation).run_throughput_bench(
                item_count=300, chunk_count=6
            )
            self.assertEqual(stats.item_count, 300)
            self.assertGreater(stats.throughput_per_sec, 0.0)
            self.assertLess(stats.wall_ms, 5000.0)
            self.assertGreater(stats.peak_heap_kb, 0.0)
        finally:
            engine.shutdown()


class TestHttpEntryTaskBehavior(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = SnowgunOptimizationEngine(store_path=":memory:")
        self.router = SnowgunRouter(self.engine)

    def tearDown(self) -> None:
        self.engine.shutdown()

    def test_rank_endpoint_reports_new_retest_and_governance(self) -> None:
        body = json.dumps({"telemetry": _task_dataset(), "batch_span": 2,
                           "idem_key": "http-task-accept"}).encode("utf-8")
        code, obj = self.router.dispatch("POST", "/api/nozzle/rank", body)
        self.assertEqual(code, 200)
        self.assertEqual(obj["top_configs"][0]["gun_tag"], "SG-REAL")
        self.assertIn("feature_governance", obj)
        self.assertIn("imputation", obj)

        code_p, parity = self.router.dispatch(
            "POST", "/api/nozzle/parity",
            json.dumps({"telemetry": _task_dataset(), "batch_span": 2}).encode("utf-8"),
        )
        self.assertEqual(code_p, 200)
        self.assertTrue(parity["exact_match"])
        self.assertEqual(parity["max_tick_delta"], 0)


if __name__ == "__main__":
    unittest.main()
