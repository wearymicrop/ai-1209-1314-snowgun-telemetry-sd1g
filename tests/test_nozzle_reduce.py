"""Unit tests for M3 nozzle_reduce 10^12 integer tick scoring and canonical shard merging."""

from __future__ import annotations

import unittest

from snowgun_opt.nozzle_reduce import FixedPointNozzleReducer
from snowgun_opt.wetbulb_scale import SCALE_TICKS, ScaledNozzleBatch, ScaledNozzleVec


def _svec(
    gun: str,
    zone: str,
    ticks_quad: tuple[int, int, int, int],
    freeze: float = 0.08,
    operational: bool = True,
) -> ScaledNozzleVec:
    axes = ("wetbulb_c", "water_air_ratio", "nucleator_mm", "plume_throw_m")
    zt = {a: v * SCALE_TICKS // 2 for a, v in zip(axes, ticks_quad)}
    return ScaledNozzleVec(
        gun_tag=gun,
        piste_zone=zone,
        policy_gen="alpine-gen1",
        z_ticks=zt,
        z_floats={a: t / SCALE_TICKS for a, t in zt.items()},
        raw_wetbulb_c=-4.5,
        freeze_risk=freeze,
        snow_yield_label=0.8,
        operational=operational,
    )


class TestFixedPointNozzleReducer(unittest.TestCase):
    def setUp(self) -> None:
        self.coeffs = {
            "wetbulb_c": -0.5,
            "water_air_ratio": 0.25,
            "nucleator_mm": 0.25,
            "plume_throw_m": 0.5,
        }
        self.reducer = FixedPointNozzleReducer("alpine-gen1", self.coeffs)

    def test_exact_fixed_point_dot_product_ticks(self) -> None:
        # z = [-1.0, 2.0, 1.0, 1.0] -> score = (-0.5)(-1) + 0.25(2) + 0.25(1) + 0.5(1) = 1.75
        vec = _svec("SG-1", "Z-A", (-2, 4, 2, 2))
        item, _ = self.reducer.evaluate_vector(vec)
        self.assertIsNotNone(item)
        assert item is not None
        self.assertEqual(item.score_ticks, int(1.75 * SCALE_TICKS))

    def test_canonical_tiebreak_independent_of_input_order(self) -> None:
        vecs = [
            _svec("SG-B", "ZONE-2", (0, 2, 2, 0)),
            _svec("SG-A", "ZONE-2", (0, 2, 2, 0)),
            _svec("SG-Z", "ZONE-1", (0, 2, 2, 0)),
        ]
        r_fwd = self.reducer.reduce_batch(ScaledNozzleBatch("alpine-gen1", "f", vecs))
        r_rev = self.reducer.reduce_batch(ScaledNozzleBatch("alpine-gen1", "r", list(reversed(vecs))))
        expected = ["SG-Z", "SG-A", "SG-B"]
        self.assertEqual([x.gun_tag for x in r_fwd.ordered_nozzles], expected)
        self.assertEqual([x.gun_tag for x in r_rev.ordered_nozzles], expected)

    def test_idle_slots_contribute_zero_ticks(self) -> None:
        active = _svec("SG-OK", "Z-A", (0, 2, 0, 2), operational=True)
        idle = _svec("", "Z-A", (99, 99, 99, 99), operational=False)
        r_clean = self.reducer.reduce_batch(ScaledNozzleBatch("alpine-gen1", "c", [active]))
        r_pad = self.reducer.reduce_batch(ScaledNozzleBatch("alpine-gen1", "p", [active, idle]))
        self.assertEqual(r_clean.active_total, 1)
        self.assertEqual(r_pad.active_total, 1)
        self.assertEqual(r_pad.idle_skipped, 1)
        self.assertEqual(r_clean.total_score_ticks, r_pad.total_score_ticks)
        self.assertEqual(r_clean.grad_ticks_total, r_pad.grad_ticks_total)

    def test_associative_and_commutative_stream_reduction(self) -> None:
        vecs = [_svec(f"SG-{i}", f"Z-{i % 2}", (-i, i + 1, 2, i - 1)) for i in range(6)]
        full = self.reducer.reduce_batch(ScaledNozzleBatch("alpine-gen1", "full", vecs))
        singles = [ScaledNozzleBatch("alpine-gen1", f"s{i}", [v]) for i, v in enumerate(vecs)]
        merged_fwd = self.reducer.reduce_stream(singles)
        merged_rev = self.reducer.reduce_stream(list(reversed(singles)))
        self.assertEqual(full.total_score_ticks, merged_fwd.total_score_ticks)
        self.assertEqual(full.total_score_ticks, merged_rev.total_score_ticks)
        self.assertEqual(full.grad_ticks_total, merged_rev.grad_ticks_total)

    def test_zone_shard_merge_accumulates_freeze_risk_and_active_guns(self) -> None:
        v1 = _svec("G1", "Z-X", (0, 2, 0, 2), freeze=0.10)
        v2 = _svec("G2", "Z-X", (0, 2, 0, 2), freeze=0.50)
        res = self.reducer.reduce_stream([
            ScaledNozzleBatch("alpine-gen1", "b1", [v1]),
            ScaledNozzleBatch("alpine-gen1", "b2", [v2]),
        ])
        shard = res.zone_shards["Z-X"]
        self.assertEqual(shard.active_guns, 2)
        self.assertAlmostEqual(shard.mean_freeze_risk, 0.30, places=11)

    def test_from_ticks_factory_matches_float_init(self) -> None:
        r2 = FixedPointNozzleReducer.from_ticks("alpine-gen1", self.reducer.coeff_ticks)
        self.assertEqual(r2.coeff_ticks, self.reducer.coeff_ticks)

    def test_rejects_mismatched_policy_generation(self) -> None:
        with self.assertRaises(ValueError):
            self.reducer.reduce_batch(ScaledNozzleBatch("alpine-gen2", "bad", []))


if __name__ == "__main__":
    unittest.main()
