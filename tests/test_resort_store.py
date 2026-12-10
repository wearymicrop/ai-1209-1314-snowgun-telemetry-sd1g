"""Unit tests for M6 resort_store SQLite WAL persistence, optimistic locking, and epoch rewind."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from snowgun_opt.resort_store import (
    FrozenZoneAlert,
    OptimisticVersionMismatch,
    ResortStateStore,
    WeightSnapshot,
)


class TestResortStateStore(unittest.TestCase):
    def setUp(self) -> None:
        self.store = ResortStateStore(":memory:")
        self.gen = self.store.upsert_policy(
            policy_gen="alpine-gen1",
            window_end_ts=1765300000,
            coeffs_map={"wetbulb_c": -0.36, "water_air_ratio": 0.28, "nucleator_mm": 0.22, "plume_throw_m": 0.31},
            settings_map={"learn_step": 0.05, "decay_lambda": 0.01},
        )

    def tearDown(self) -> None:
        self.store.shutdown()

    def test_file_backed_store_enables_wal_journal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "resort.sqlite3"
            disk = ResortStateStore(path)
            try:
                self.assertEqual(disk.active_journal_mode(), "wal")
            finally:
                disk.shutdown()

    def test_policy_upsert_enforces_optimistic_sequence(self) -> None:
        self.assertEqual(self.gen.gen_seq, 1)
        bumped = self.store.upsert_policy(
            "alpine-gen1", 1765300500, self.gen.coeffs_map, self.gen.settings_map, expected_seq=1
        )
        self.assertEqual(bumped.gen_seq, 2)
        with self.assertRaises(OptimisticVersionMismatch):
            self.store.upsert_policy("alpine-gen1", 1765300900, {}, {}, expected_seq=1)

    def test_idempotent_snapshot_replay_caches_receipt(self) -> None:
        snap = WeightSnapshot("s1", "alpine-gen1", 1, 9, {"wetbulb_c": -350000000000}, {"wetbulb_c": -0.35})
        r1 = self.store.save_snapshot("idem-a", snap, "hash-a", expected_epoch=0)
        r2 = self.store.save_snapshot("idem-a", snap, "hash-a", expected_epoch=0)
        self.assertFalse(r1.was_cached)
        self.assertTrue(r2.was_cached)
        self.assertEqual(r1.snap_key, r2.snap_key)

    def test_snapshot_optimistic_epoch_conflict_raises(self) -> None:
        s1 = WeightSnapshot("s-ep1", "alpine-gen1", 1, 6, {"wetbulb_c": -35}, {"wetbulb_c": -0.35})
        self.store.save_snapshot("k1", s1, "h1", expected_epoch=0)
        s2 = WeightSnapshot("s-ep2", "alpine-gen1", 2, 6, {"wetbulb_c": -34}, {"wetbulb_c": -0.34})
        with self.assertRaises(OptimisticVersionMismatch):
            self.store.save_snapshot("k2", s2, "h2", expected_epoch=0)

    def test_rewind_epoch_marks_newer_snapshots_rewound_and_journals_rollback(self) -> None:
        s1 = WeightSnapshot("s-1", "alpine-gen1", 1, 8, {"wetbulb_c": -35}, {"wetbulb_c": -0.35})
        s2 = WeightSnapshot("s-2", "alpine-gen1", 2, 8, {"wetbulb_c": -32}, {"wetbulb_c": -0.32})
        self.store.save_snapshot("rk-1", s1, "h1")
        self.store.save_snapshot("rk-2", s2, "h2")

        restored, rb = self.store.rewind_epoch("alpine-gen1", target_epoch=1, reason_note="clog_spike")
        self.assertIsNotNone(restored)
        assert restored is not None
        self.assertEqual(restored.snap_key, "s-1")
        self.assertEqual(rb.from_epoch, 2)
        self.assertEqual(rb.to_epoch, 1)
        self.assertEqual(len(self.store.fetch_rollbacks("alpine-gen1")), 1)

    def test_frozen_zone_alert_persistence(self) -> None:
        alert = FrozenZoneAlert("ZONE-SOUTH", "alpine-gen1", "NOZZLE_ICE_BLOCKAGE", 0.72, 4, ["SG-S4-08"])
        self.store.record_frozen_zone(alert)
        loaded = self.store.fetch_frozen_zones("alpine-gen1")
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0].shielded_guns, ["SG-S4-08"])

    def test_event_log_tracks_mutations(self) -> None:
        self.assertGreaterEqual(self.store.count_events("alpine-gen1"), 1)
        s1 = WeightSnapshot("s-ev", "alpine-gen1", 1, 4, {"wetbulb_c": -35}, {"wetbulb_c": -0.35})
        self.store.save_snapshot("ev-k", s1, "h-ev")
        self.assertGreaterEqual(self.store.count_events("alpine-gen1"), 2)


if __name__ == "__main__":
    unittest.main()
