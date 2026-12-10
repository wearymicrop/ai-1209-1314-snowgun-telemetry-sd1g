"""Unit tests for M1 slope_intake idle-gun masking, cutoff clipping, and chunk partitioning."""

from __future__ import annotations

import unittest

from snowgun_opt.resort_store import PolicyGeneration
from snowgun_opt.slope_intake import SlopeCutoffConfig, SlopeTelemetryIntake


def _row(
    gun_tag: str,
    zone: str = "ZONE-NORTH",
    ts: int = 1765250000,
    idle: bool = False,
) -> dict[str, object]:
    return {
        "gun_tag": gun_tag,
        "piste_zone": zone,
        "nozzle_ring": "ring-4x12",
        "sample_ts": ts,
        "wetbulb_c": -5.5,
        "water_air_ratio": 0.68,
        "nucleator_mm": 1.45,
        "plume_throw_m": 31.0,
        "freeze_risk": 0.08,
        "snow_yield_label": 0.88,
        "idle_gun_slot": idle,
    }


class TestSlopeTelemetryIntake(unittest.TestCase):
    def setUp(self) -> None:
        self.gen = PolicyGeneration("alpine-gen1", 1, 1765300000, {}, {})
        self.intake = SlopeTelemetryIntake.from_generation(self.gen)

    def test_masks_idle_and_empty_gun_slots(self) -> None:
        items = [_row("SG-01"), _row("", idle=False), _row("SG-PARK", idle=True)]
        chunk = self.intake.normalize_stream(items)
        self.assertEqual(chunk.metrics.operational_total, 1)
        self.assertEqual(chunk.metrics.idle_slot_total, 2)
        dropped = [r for r in chunk.rows if not r.operational]
        self.assertTrue(all(r.drop_code == "IDLE_SLOT" for r in dropped))

    def test_clips_future_telemetry_past_window_end(self) -> None:
        items = [_row("SG-ON-TIME", ts=1765300000), _row("SG-FUTURE", ts=1765300005)]
        chunk = self.intake.normalize_stream(items)
        self.assertEqual(chunk.metrics.operational_total, 1)
        self.assertEqual(chunk.metrics.future_clipped_total, 1)
        self.assertEqual([r.gun_tag for r in chunk.rows if r.operational], ["SG-ON-TIME"])

    def test_canonical_dedup_invariant_to_arrival_order(self) -> None:
        a = _row("SG-DUP", ts=1765250001)
        b = _row("SG-DUP", ts=1765250001)
        c = _row("SG-OK", ts=1765250002)
        c1 = self.intake.normalize_stream([a, b, c])
        c2 = self.intake.normalize_stream([c, b, a])
        self.assertEqual(c1.metrics.duplicate_total, 1)
        self.assertEqual(self.intake.stream_digest(c1), self.intake.stream_digest(c2))

    def test_disabled_zone_rows_masked(self) -> None:
        intake = SlopeTelemetryIntake(
            SlopeCutoffConfig("alpine-gen1", 1765300000, disabled_zones={"ZONE-CLOSED"})
        )
        chunk = intake.normalize_stream([_row("SG-1", "ZONE-OPEN"), _row("SG-2", "ZONE-CLOSED")])
        self.assertEqual(chunk.metrics.operational_total, 1)
        self.assertEqual(chunk.metrics.disabled_zone_total, 1)

    def test_split_chunks_conserves_operational_counts(self) -> None:
        items = [_row(f"SG-{i:02d}") for i in range(8)]
        chunks = self.intake.split_chunks(items, batch_span=3)
        self.assertEqual(len(chunks), 3)
        self.assertEqual(sum(c.metrics.operational_total for c in chunks), 8)

    def test_non_finite_sensor_values_converted_to_none(self) -> None:
        bad = _row("SG-NAN")
        bad["wetbulb_c"] = float("nan")
        bad["plume_throw_m"] = float("-inf")
        chunk = self.intake.normalize_stream([bad])
        row = chunk.rows[0]
        self.assertTrue(row.operational)
        self.assertIsNone(row.wetbulb_c)
        self.assertIsNone(row.plume_throw_m)

    def test_non_positive_batch_span_raises(self) -> None:
        with self.assertRaises(ValueError):
            self.intake.split_chunks([_row("SG-1")], batch_span=0)


if __name__ == "__main__":
    unittest.main()
