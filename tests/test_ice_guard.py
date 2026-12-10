"""Unit tests for M5 ice_guard freeze-clog interception and marginal wet-bulb shielding."""

from __future__ import annotations

import unittest

from snowgun_opt.ice_guard import IceGuardScreen, IceGuardThresholds
from snowgun_opt.nozzle_reduce import (
    NozzleRankItem,
    NozzleReductionOutput,
    PisteZoneShard,
)
from snowgun_opt.wetbulb_scale import SCALE_TICKS


def _make_reduction(
    items: list[NozzleRankItem],
    shards: dict[str, PisteZoneShard],
    gen: str = "alpine-gen1",
) -> NozzleReductionOutput:
    total = sum(x.score_ticks for x in items)
    return NozzleReductionOutput(
        policy_gen=gen,
        active_total=len(items),
        idle_skipped=0,
        total_score_ticks=total,
        mean_score_float=(total / max(1, len(items))) / SCALE_TICKS,
        grad_ticks_total={},
        ordered_nozzles=items,
        zone_shards=shards,
    )


class TestIceGuardScreen(unittest.TestCase):
    def setUp(self) -> None:
        self.limits = IceGuardThresholds(
            policy_gen="alpine-gen1",
            warn_freeze_mean=0.40,
            block_freeze_mean=0.65,
            dampen_scale=0.30,
            marginal_wb_low=-2.5,
            marginal_wb_high=-0.5,
            max_marginal_freeze=0.22,
        )
        self.screen = IceGuardScreen(self.limits)

    def test_nominal_zone_passes_with_unit_scale(self) -> None:
        it = NozzleRankItem("G1", "Z-OK", "alpine-gen1", 2 * SCALE_TICKS, 2.0, 0, -6.0, 0.08, 0.9, 1)
        sh = PisteZoneShard("Z-OK", "alpine-gen1", 1, 2 * SCALE_TICKS, int(0.08 * SCALE_TICKS), {})
        res = self.screen.screen_reduction(_make_reduction([it], {"Z-OK": sh}))
        self.assertEqual(res.zone_decisions["Z-OK"].action, "PASS")
        self.assertEqual(res.zone_scales["Z-OK"], 1.0)
        self.assertEqual(len(res.alerts), 0)

    def test_elevated_freeze_zone_is_dampened(self) -> None:
        it = NozzleRankItem("G1", "Z-WARN", "alpine-gen1", 2 * SCALE_TICKS, 2.0, 0, -8.0, 0.45, 0.5, 1)
        sh = PisteZoneShard("Z-WARN", "alpine-gen1", 1, 2 * SCALE_TICKS, int(0.45 * SCALE_TICKS), {})
        res = self.screen.screen_reduction(_make_reduction([it], {"Z-WARN": sh}))
        self.assertEqual(res.zone_decisions["Z-WARN"].action, "DAMPENED")
        self.assertAlmostEqual(res.ranked_configs[0].effective_score, 0.6, places=11)

    def test_blocked_freeze_zone_shields_marginal_wetbulb_config(self) -> None:
        clogged = NozzleRankItem("G-CLOG", "Z-ICE", "alpine-gen1", 1 * SCALE_TICKS, 1.0, 0, -9.5, 0.85, 0.1, 2)
        marginal = NozzleRankItem("G-MARG", "Z-ICE", "alpine-gen1", 3 * SCALE_TICKS, 3.0, 0, -1.2, 0.14, 0.82, 1)
        # Zone mean freeze risk = 0.70 -> BLOCKED
        sh = PisteZoneShard("Z-ICE", "alpine-gen1", 2, 4 * SCALE_TICKS, int(1.40 * SCALE_TICKS), {})
        res = self.screen.screen_reduction(_make_reduction([marginal, clogged], {"Z-ICE": sh}))

        self.assertEqual(res.zone_decisions["Z-ICE"].action, "BLOCKED")
        self.assertEqual(res.marginal_shielded_total, 1)
        self.assertEqual(res.ranked_configs[0].gun_tag, "G-MARG")
        self.assertEqual(res.ranked_configs[0].tag_status, "MARGINAL_SHIELDED")
        self.assertEqual(res.ranked_configs[0].scale_used, 1.0)
        self.assertEqual(res.ranked_configs[1].tag_status, "BLOCKED")
        self.assertEqual(res.ranked_configs[1].effective_ticks, 0)

    def test_marginal_wetbulb_with_high_freeze_risk_not_shielded(self) -> None:
        bad_marg = NozzleRankItem("G-BAD", "Z-ICE", "alpine-gen1", SCALE_TICKS, 1.0, 0, -1.5, 0.55, 0.3, 1)
        self.assertFalse(self.screen.qualifies_marginal_shield(bad_marg))

    def test_missing_wetbulb_not_eligible_for_marginal_shield(self) -> None:
        no_wb = NozzleRankItem("G-NONE", "Z-ICE", "alpine-gen1", SCALE_TICKS, 1.0, 0, None, 0.05, 0.8, 1)
        self.assertFalse(self.screen.qualifies_marginal_shield(no_wb))

    def test_alert_records_shielded_gun_tags(self) -> None:
        marginal = NozzleRankItem("G-M9", "Z-ICE", "alpine-gen1", 2 * SCALE_TICKS, 2.0, 0, -1.8, 0.10, 0.85, 1)
        sh = PisteZoneShard("Z-ICE", "alpine-gen1", 1, 2 * SCALE_TICKS, int(0.75 * SCALE_TICKS), {})
        res = self.screen.screen_reduction(_make_reduction([marginal], {"Z-ICE": sh}))
        self.assertEqual(len(res.alerts), 1)
        self.assertEqual(res.alerts[0].shielded_guns, ["G-M9"])

    def test_rejects_mismatched_policy_generation(self) -> None:
        with self.assertRaises(ValueError):
            self.screen.screen_reduction(_make_reduction([], {}, gen="alpine-gen2"))


if __name__ == "__main__":
    unittest.main()
