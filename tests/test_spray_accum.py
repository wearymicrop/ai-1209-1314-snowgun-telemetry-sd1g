"""Unit tests for M4 spray_accum fixed-point gradient accumulation and epoch isolation."""

from __future__ import annotations

import unittest

from snowgun_opt.resort_store import WeightSnapshot
from snowgun_opt.spray_accum import PolicyEpochError, SprayGradientAccumulator
from snowgun_opt.wetbulb_scale import SCALE_TICKS, ScaledNozzleBatch, ScaledNozzleVec


def _make_vec(
    tag: str,
    quad: tuple[int, int, int, int],
    label: float,
    gen: str = "alpine-gen1",
    operational: bool = True,
) -> ScaledNozzleVec:
    axes = ("wetbulb_c", "water_air_ratio", "nucleator_mm", "plume_throw_m")
    zt = {a: v * SCALE_TICKS // 2 for a, v in zip(axes, quad)}
    return ScaledNozzleVec(
        gun_tag=tag,
        piste_zone="ZONE-N",
        policy_gen=gen,
        z_ticks=zt,
        z_floats={a: t / SCALE_TICKS for a, t in zt.items()},
        raw_wetbulb_c=-4.0,
        freeze_risk=0.06,
        snow_yield_label=label,
        operational=operational,
    )


class TestSprayGradientAccumulator(unittest.TestCase):
    def setUp(self) -> None:
        self.init_c = {
            "wetbulb_c": -0.35,
            "water_air_ratio": 0.28,
            "nucleator_mm": 0.22,
            "plume_throw_m": 0.30,
        }

    def test_single_item_and_full_batch_give_identical_tick_updates(self) -> None:
        vecs = [
            _make_vec("G1", (-2, 1, 2, 3), 0.90),
            _make_vec("G2", (1, -2, 1, -1), 0.65),
            _make_vec("G3", (-3, 2, -1, 2), 0.85),
            _make_vec("G4", (2, 1, -2, 1), 0.72),
        ]
        acc_full = SprayGradientAccumulator("alpine-gen1", self.init_c, learn_step=0.05, decay_lambda=0.01)
        acc_full.ingest_batch(ScaledNozzleBatch("alpine-gen1", "full", vecs))
        out_full = acc_full.apply_decay_step()

        acc_seq = SprayGradientAccumulator("alpine-gen1", self.init_c, learn_step=0.05, decay_lambda=0.01)
        for idx, v in enumerate(reversed(vecs)):
            acc_seq.ingest_batch(ScaledNozzleBatch("alpine-gen1", f"s{idx}", [v]))
        out_seq = acc_seq.apply_decay_step()

        self.assertEqual(out_full.applied_guns, out_seq.applied_guns)
        self.assertEqual(out_full.updated_ticks, out_seq.updated_ticks)

    def test_cross_generation_batch_rejected_and_transition_wipes_buffer(self) -> None:
        acc = SprayGradientAccumulator("alpine-gen1", self.init_c)
        acc.ingest_batch(ScaledNozzleBatch("alpine-gen1", "b1", [_make_vec("G1", (-1, 2, 1, 1), 0.8)]))
        self.assertEqual(acc.buffered_guns, 1)

        with self.assertRaises(PolicyEpochError):
            acc.ingest_batch(ScaledNozzleBatch("alpine-gen2", "b2", [_make_vec("G2", (1, 1, 1, 1), 0.8, gen="alpine-gen2")]))

        acc.transition_generation("alpine-gen2", self.init_c)
        self.assertEqual(acc.policy_gen, "alpine-gen2")
        self.assertEqual(acc.buffered_guns, 0)

    def test_idle_slots_do_not_dilute_mean_gradient_ticks(self) -> None:
        active = _make_vec("G1", (-2, 2, 1, 2), 0.9, operational=True)
        idle = _make_vec("", (50, 50, 50, 50), 99.0, operational=False)

        a1 = SprayGradientAccumulator("alpine-gen1", self.init_c)
        a1.ingest_batch(ScaledNozzleBatch("alpine-gen1", "a", [active]))
        r1 = a1.apply_decay_step()

        a2 = SprayGradientAccumulator("alpine-gen1", self.init_c)
        a2.ingest_batch(ScaledNozzleBatch("alpine-gen1", "b", [active, idle]))
        r2 = a2.apply_decay_step()

        self.assertEqual(r2.skipped_idle, 1)
        self.assertEqual(r1.mean_grad_ticks, r2.mean_grad_ticks)
        self.assertEqual(r1.updated_ticks, r2.updated_ticks)

    def test_weight_decay_shrinks_coefficients_when_gradients_are_zero(self) -> None:
        zero_vec = _make_vec("G0", (0, 0, 0, 0), 0.0)
        acc = SprayGradientAccumulator("alpine-gen1", self.init_c, learn_step=0.1, decay_lambda=0.5)
        acc.ingest_batch(ScaledNozzleBatch("alpine-gen1", "z", [zero_vec]))
        out = acc.apply_decay_step()
        # Each coeff shrinks by factor (1 - 0.1 * 0.5) = 0.95
        for axis, init_v in self.init_c.items():
            self.assertAlmostEqual(out.updated_floats[axis], init_v * 0.95, places=10)

    def test_blocked_zone_scale_zero_omits_gradient_contribution(self) -> None:
        acc = SprayGradientAccumulator("alpine-gen1", self.init_c)
        added = acc.ingest_batch(
            ScaledNozzleBatch("alpine-gen1", "blk", [_make_vec("G1", (2, 2, 2, 2), 0.8)]),
            zone_scales={"ZONE-N": 0.0},
        )
        self.assertEqual(added, 0)
        out = acc.apply_decay_step()
        self.assertEqual(out.applied_guns, 0)

    def test_load_snapshot_clears_dirty_pending_buffer(self) -> None:
        acc = SprayGradientAccumulator("alpine-gen1", self.init_c)
        acc.ingest_batch(ScaledNozzleBatch("alpine-gen1", "b1", [_make_vec("G1", (-1, 1, 1, 2), 0.9)]))
        acc.apply_decay_step()
        snap = acc.export_snapshot("snap-1", sample_total=1)

        acc.ingest_batch(ScaledNozzleBatch("alpine-gen1", "dirty", [_make_vec("G2", (9, 9, 9, 9), 0.0)]))
        self.assertEqual(acc.buffered_guns, 1)
        acc.load_snapshot(snap)
        self.assertEqual(acc.buffered_guns, 0)
        self.assertEqual(acc.epoch_seq, snap.epoch_seq)

    def test_load_snapshot_rejects_wrong_generation(self) -> None:
        acc = SprayGradientAccumulator("alpine-gen1", self.init_c)
        bad_snap = WeightSnapshot("s-bad", "alpine-gen2", 1, 3, {}, {})
        with self.assertRaises(PolicyEpochError):
            acc.load_snapshot(bad_snap)


if __name__ == "__main__":
    unittest.main()
