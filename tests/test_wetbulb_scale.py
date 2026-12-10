"""Unit tests for M2 wetbulb_scale dyadic-integer scaling and extreme numerical safety."""

from __future__ import annotations

import math
import unittest

from snowgun_opt.resort_store import PolicyGeneration
from snowgun_opt.slope_intake import SlopeTelemetryIntake
from snowgun_opt.wetbulb_scale import SCALE_TICKS, WetbulbFeatureScaler


class TestWetbulbFeatureScaler(unittest.TestCase):
    def setUp(self) -> None:
        self.gen = PolicyGeneration(
            "alpine-gen1",
            1,
            1765300000,
            {},
            {
                "missing_markers": [-888.0, -777.0],
                "fallback_means": {"wetbulb_c": -4.0, "water_air_ratio": 0.65, "nucleator_mm": 1.4, "plume_throw_m": 28.0},
            },
        )
        self.intake = SlopeTelemetryIntake.from_generation(self.gen)
        self.scaler = WetbulbFeatureScaler.from_generation(self.gen)

    def test_huge_offset_preserves_exact_variance_and_zero_sum_z(self) -> None:
        rows = [
            {
                "gun_tag": f"SG-{i}",
                "piste_zone": "Z1",
                "sample_ts": 1765250000 + i,
                "wetbulb_c": 1e9 + float(i + 1),
                "water_air_ratio": 0.6 + 0.05 * i,
                "nucleator_mm": 1.2 + 0.1 * i,
                "plume_throw_m": 25.0 + i,
                "freeze_risk": 0.05,
                "snow_yield_label": 0.8,
            }
            for i in range(4)
        ]
        chunk = self.intake.normalize_stream(rows)
        boxes = self.scaler.fit_chunk_moments(chunk)
        self.assertAlmostEqual(boxes["wetbulb_c"].variance_float(), 1.25, places=12)
        scaled = self.scaler.scale_chunk(chunk, boxes)
        ticks_sum = sum(v.z_ticks["wetbulb_c"] for v in scaled.vectors)
        self.assertEqual(ticks_sum, 0)

    def test_extreme_scales_1e120_and_1e_minus_120_produce_identical_ticks(self) -> None:
        rows = [
            {
                "gun_tag": f"EXT-{i}",
                "piste_zone": "Z-EXT",
                "sample_ts": 1765250000 + i,
                "wetbulb_c": 1e120 * float(i + 1),
                "water_air_ratio": 1e-120 * float(i + 1),
                "nucleator_mm": 1.0 + i,
                "plume_throw_m": 20.0 + i,
                "freeze_risk": 0.05,
                "snow_yield_label": 0.8,
            }
            for i in range(3)
        ]
        chunk = self.intake.normalize_stream(rows)
        boxes = self.scaler.fit_chunk_moments(chunk)
        scaled = self.scaler.scale_chunk(chunk, boxes)
        self.assertFalse(boxes["wetbulb_c"].flat_axis)
        self.assertFalse(boxes["water_air_ratio"].flat_axis)
        hi_ticks = [v.z_ticks["wetbulb_c"] for v in scaled.vectors]
        lo_ticks = [v.z_ticks["water_air_ratio"] for v in scaled.vectors]
        self.assertEqual(hi_ticks, lo_ticks)
        self.assertTrue(all(math.isfinite(v.z_floats["wetbulb_c"]) for v in scaled.vectors))

    def test_constant_zero_variance_axis_outputs_zero_ticks(self) -> None:
        rows = [
            {
                "gun_tag": f"FLAT-{i}",
                "piste_zone": "Z-F",
                "sample_ts": 1765250000 + i,
                "wetbulb_c": -5.0,
                "water_air_ratio": 0.65,
                "nucleator_mm": 1.4,
                "plume_throw_m": 30.0,
                "freeze_risk": 0.05,
                "snow_yield_label": 0.8,
            }
            for i in range(4)
        ]
        chunk = self.intake.normalize_stream(rows)
        boxes = self.scaler.fit_chunk_moments(chunk)
        self.assertTrue(boxes["wetbulb_c"].flat_axis)
        scaled = self.scaler.scale_chunk(chunk, boxes)
        self.assertTrue(all(v.z_ticks["wetbulb_c"] == 0 for v in scaled.vectors))

    def test_missing_marker_excluded_from_moments_and_imputed_at_zero(self) -> None:
        rows = [
            {"gun_tag": "G1", "piste_zone": "Z1", "sample_ts": 1765250001, "wetbulb_c": -6.0, "water_air_ratio": 0.6, "nucleator_mm": 1.2, "plume_throw_m": 28.0, "freeze_risk": 0.05, "snow_yield_label": 0.8},
            {"gun_tag": "G2", "piste_zone": "Z1", "sample_ts": 1765250002, "wetbulb_c": -2.0, "water_air_ratio": 0.8, "nucleator_mm": 1.6, "plume_throw_m": 32.0, "freeze_risk": 0.05, "snow_yield_label": 0.8},
            {"gun_tag": "G3", "piste_zone": "Z1", "sample_ts": 1765250003, "wetbulb_c": -888.0, "water_air_ratio": 0.7, "nucleator_mm": 1.4, "plume_throw_m": 30.0, "freeze_risk": 0.05, "snow_yield_label": 0.8},
        ]
        chunk = self.intake.normalize_stream(rows)
        boxes = self.scaler.fit_chunk_moments(chunk)
        self.assertEqual(boxes["wetbulb_c"].sample_n, 2)
        scaled = self.scaler.scale_chunk(chunk, boxes)
        g3 = next(v for v in scaled.vectors if v.gun_tag == "G3")
        self.assertIn("wetbulb_c", g3.imputed_axes)
        self.assertEqual(g3.z_ticks["wetbulb_c"], 0)
        g1 = next(v for v in scaled.vectors if v.gun_tag == "G1")
        self.assertEqual(g1.z_ticks["wetbulb_c"], -SCALE_TICKS)

    def test_idle_slot_contributes_zero_to_moments_and_emits_zero_vector(self) -> None:
        rows = [
            {"gun_tag": "G1", "piste_zone": "Z1", "sample_ts": 1765250001, "wetbulb_c": -6.0, "water_air_ratio": 0.6, "nucleator_mm": 1.2, "plume_throw_m": 28.0, "freeze_risk": 0.05, "snow_yield_label": 0.8},
            {"gun_tag": "G2", "piste_zone": "Z1", "sample_ts": 1765250002, "wetbulb_c": -2.0, "water_air_ratio": 0.8, "nucleator_mm": 1.6, "plume_throw_m": 32.0, "freeze_risk": 0.05, "snow_yield_label": 0.8},
            {"gun_tag": "", "piste_zone": "Z1", "sample_ts": 1765250003, "wetbulb_c": 500.0, "water_air_ratio": 99.0, "nucleator_mm": 99.0, "plume_throw_m": 999.0, "freeze_risk": 0.0, "snow_yield_label": 0.0, "idle_gun_slot": True},
        ]
        chunk = self.intake.normalize_stream(rows)
        boxes = self.scaler.fit_chunk_moments(chunk)
        self.assertEqual(boxes["wetbulb_c"].sample_n, 2)
        scaled = self.scaler.scale_chunk(chunk, boxes)
        idle_vecs = [v for v in scaled.vectors if not v.operational]
        self.assertEqual(len(idle_vecs), 1)
        self.assertTrue(all(t == 0 for t in idle_vecs[0].z_ticks.values()))

    def test_associative_moment_box_merge_is_bit_exact(self) -> None:
        rows = [
            {"gun_tag": f"M-{i}", "piste_zone": "Z1", "sample_ts": 1765250000 + i, "wetbulb_c": -7.5 + i * 0.9, "water_air_ratio": 0.55 + i * 0.04, "nucleator_mm": 1.15 + i * 0.07, "plume_throw_m": 25.0 + i * 1.4, "freeze_risk": 0.06, "snow_yield_label": 0.82}
            for i in range(6)
        ]
        full_chunk = self.intake.normalize_stream(rows)
        chunks = self.intake.split_chunks(rows, batch_span=2)
        b_full = self.scaler.fit_stream_moments([full_chunk])
        b_micro = self.scaler.fit_stream_moments(chunks)
        b_rev = self.scaler.fit_stream_moments(list(reversed(chunks)))
        s_full = self.scaler.scale_chunk(full_chunk, b_full)
        s_micro = self.scaler.scale_chunk(full_chunk, b_micro)
        s_rev = self.scaler.scale_chunk(full_chunk, b_rev)
        self.assertEqual([v.z_ticks for v in s_full.vectors], [v.z_ticks for v in s_micro.vectors])
        self.assertEqual([v.z_ticks for v in s_full.vectors], [v.z_ticks for v in s_rev.vectors])

    def test_mismatched_policy_generation_raises(self) -> None:
        other = PolicyGeneration("alpine-gen2", 1, 1765300000, {}, {})
        chunk = SlopeTelemetryIntake.from_generation(other).normalize_stream([])
        with self.assertRaises(ValueError):
            self.scaler.scale_chunk(chunk)


if __name__ == "__main__":
    unittest.main()
