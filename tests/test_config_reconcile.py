"""Unit tests for M7 config_reconcile five-mode parity, reconciliation, and O(N) benchmark."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from snowgun_opt.config_reconcile import ConfigReconciler
from snowgun_opt.ice_guard import IceGuardScreen
from snowgun_opt.nozzle_reduce import FixedPointNozzleReducer
from snowgun_opt.resort_store import PolicyGeneration
from snowgun_opt.slope_intake import SlopeTelemetryIntake
from snowgun_opt.wetbulb_scale import WetbulbFeatureScaler


def _load_snowgun_data() -> tuple[PolicyGeneration, list[dict[str, object]]]:
    base = Path(__file__).resolve().parents[1] / "data"
    pol = json.loads((base / "snowgun_policy.json").read_text(encoding="utf-8"))
    spec = pol["generations"]["alpine-gen1"]
    gen = PolicyGeneration(
        policy_gen="alpine-gen1",
        gen_seq=1,
        window_end_ts=int(spec["window_end_ts"]),
        coeffs_map=dict(spec["initial_coeffs"]),
        settings_map=dict(spec),
    )
    items = json.loads((base / "snowgun_batches.json").read_text(encoding="utf-8"))["telemetry"]
    return gen, items


class TestConfigReconciler(unittest.TestCase):
    def setUp(self) -> None:
        self.gen, self.telemetry = _load_snowgun_data()
        self.reconciler = ConfigReconciler(self.gen, max_allowed_tick_drift=0)

    def test_five_mode_parity_exact_zero_tick_drift(self) -> None:
        summary = self.reconciler.verify_five_modes(self.telemetry, batch_span=3, shuffle_seed=1314)
        self.assertTrue(summary.exact_match)
        self.assertTrue(summary.ranking_match)
        self.assertEqual(summary.max_tick_delta, 0)
        self.assertEqual(summary.max_coeff_tick_delta, 0)
        self.assertEqual(len(summary.signatures), 5)

    def test_five_mode_parity_invariant_across_seeds_and_batch_spans(self) -> None:
        s1 = self.reconciler.verify_five_modes(self.telemetry, batch_span=2, shuffle_seed=17)
        s2 = self.reconciler.verify_five_modes(self.telemetry, batch_span=5, shuffle_seed=88)
        self.assertTrue(s1.exact_match)
        self.assertTrue(s2.exact_match)
        self.assertEqual(s1.signatures[0].ranking_tags, s2.signatures[0].ranking_tags)

    def test_extreme_offset_and_exponent_probe_passes(self) -> None:
        probe = self.reconciler.probe_extreme_numerics()
        self.assertTrue(probe["five_mode_exact"])
        self.assertEqual(probe["max_tick_delta"], 0)
        self.assertTrue(probe["all_finite"])
        self.assertTrue(probe["flat_axis_zeroed"])
        self.assertAlmostEqual(probe["offset_variance"], 2.0, places=12)

    def test_reconcile_guard_step_verifies_conservation_and_shielding(self) -> None:
        intake = SlopeTelemetryIntake.from_generation(self.gen)
        scaler = WetbulbFeatureScaler.from_generation(self.gen)
        reducer = FixedPointNozzleReducer(self.gen.policy_gen, self.gen.coeffs_map)
        guard = IceGuardScreen.from_generation(self.gen)

        chunk = intake.normalize_stream(self.telemetry)
        scaled = scaler.scale_chunk(chunk)
        reduced = reducer.reduce_batch(scaled)
        guarded = guard.screen_reduction(reduced)
        rep = self.reconciler.reconcile_guard_step(reduced, guarded)

        self.assertTrue(rep.tick_integrity_ok)
        self.assertEqual(rep.pre_guard_total, rep.post_guard_total)
        self.assertGreaterEqual(rep.marginal_shielded_total, 2)
        self.assertGreaterEqual(rep.blocked_total, 1)

    def test_throughput_benchmark_returns_valid_metrics(self) -> None:
        stats = self.reconciler.run_throughput_bench(item_count=120, chunk_count=6)
        self.assertEqual(stats.item_count, 120)
        self.assertGreater(stats.throughput_per_sec, 0.0)
        self.assertGreaterEqual(stats.p95_chunk_ms, 0.0)
        self.assertGreater(stats.peak_heap_kb, 0.0)

    def test_empty_telemetry_five_mode_check(self) -> None:
        summary = self.reconciler.verify_five_modes([], batch_span=2)
        self.assertTrue(summary.exact_match)
        self.assertEqual(summary.signatures[0].operational_total, 0)


if __name__ == "__main__":
    unittest.main()
