"""Freeze-clogging ski zone downweighting/blocking with marginal wet-bulb config preservation."""

from __future__ import annotations

from snowgun_opt.nozzle_reduce.contracts import (
    NozzleRankItem,
    NozzleReductionOutput,
    PisteZoneShard,
)
from snowgun_opt.resort_store.contracts import FrozenZoneAlert, PolicyGeneration
from snowgun_opt.spray_accum.contracts import SprayCoeffState
from snowgun_opt.wetbulb_scale.contracts import SCALE_TICKS

from .contracts import (
    GuardedConfigResult,
    GuardedNozzleEntry,
    IceGuardThresholds,
    ZoneFreezeDecision,
)


def _scale_ticks(raw_ticks: int, factor: float) -> int:
    mult_ticks = int(round(factor * SCALE_TICKS))
    prod = raw_ticks * mult_ticks
    if prod >= 0:
        return (prod + SCALE_TICKS // 2) // SCALE_TICKS
    return -((-prod + SCALE_TICKS // 2) // SCALE_TICKS)


class IceGuardScreen:
    """Downweights or blocks freeze-clogged piste shards while shielding marginal wet-bulb runs."""

    def __init__(self, limits: IceGuardThresholds) -> None:
        self._limits = limits

    @classmethod
    def from_generation(cls, generation: PolicyGeneration) -> IceGuardScreen:
        cfg = generation.settings_map.get("guard_rules", {})
        if not isinstance(cfg, dict):
            cfg = {}
        limits = IceGuardThresholds(
            policy_gen=generation.policy_gen,
            warn_freeze_mean=float(cfg.get("warn_freeze_mean", 0.40)),
            block_freeze_mean=float(cfg.get("block_freeze_mean", 0.65)),
            dampen_scale=float(cfg.get("dampen_scale", 0.30)),
            marginal_wb_low=float(cfg.get("marginal_wb_low", -2.5)),
            marginal_wb_high=float(cfg.get("marginal_wb_high", -0.5)),
            max_marginal_freeze=float(cfg.get("max_marginal_freeze", 0.22)),
        )
        return cls(limits)

    @property
    def thresholds(self) -> IceGuardThresholds:
        return self._limits

    def qualifies_marginal_shield(self, item: NozzleRankItem) -> bool:
        """Return True if nozzle operates cleanly inside the critical warm wet-bulb margin."""
        if item.raw_wetbulb_c is None:
            return False
        in_band = self._limits.marginal_wb_low <= item.raw_wetbulb_c <= self._limits.marginal_wb_high
        return in_band and item.freeze_risk <= self._limits.max_marginal_freeze

    def screen_reduction(
        self,
        reduction: NozzleReductionOutput,
        coeff_state: SprayCoeffState | None = None,
    ) -> GuardedConfigResult:
        """Apply zone-level freeze screening and nozzle-level marginal wet-bulb shielding."""
        if reduction.policy_gen != self._limits.policy_gen:
            raise ValueError(
                f"Reduction generation '{reduction.policy_gen}' != guard '{self._limits.policy_gen}'"
            )
        if coeff_state is not None and coeff_state.policy_gen != self._limits.policy_gen:
            raise ValueError(
                f"Coeff state generation '{coeff_state.policy_gen}' != guard '{self._limits.policy_gen}'"
            )

        shielded_by_zone: dict[str, list[str]] = {}
        for item in reduction.ordered_nozzles:
            if self.qualifies_marginal_shield(item):
                shielded_by_zone.setdefault(item.piste_zone, []).append(item.gun_tag)

        decisions: dict[str, ZoneFreezeDecision] = {}
        zone_scales: dict[str, float] = {}
        alerts: list[FrozenZoneAlert] = []

        for zone, shard in sorted(reduction.zone_shards.items()):
            shielded = sorted(shielded_by_zone.get(zone, []))
            decision = self._classify_zone(shard, shielded)
            decisions[zone] = decision
            zone_scales[zone] = decision.zone_scale
            if decision.action in {"DAMPENED", "BLOCKED"}:
                alerts.append(
                    FrozenZoneAlert(
                        piste_zone=zone,
                        policy_gen=self._limits.policy_gen,
                        alert_tag=decision.alert_tag,
                        avg_freeze_risk=decision.avg_freeze_risk,
                        gun_total=shard.active_guns,
                        shielded_guns=shielded,
                    )
                )

        entries: list[GuardedNozzleEntry] = []
        marginal_cnt = 0
        for item in reduction.ordered_nozzles:
            dec = decisions.get(item.piste_zone)
            z_scale = dec.zone_scale if dec else 1.0
            z_action = dec.action if dec else "PASS"

            if self.qualifies_marginal_shield(item):
                used_scale = 1.0
                status = "MARGINAL_SHIELDED"
                marginal_cnt += 1
            elif item.freeze_risk >= self._limits.block_freeze_mean:
                used_scale = 0.0
                status = "BLOCKED"
            else:
                used_scale = z_scale
                status = z_action

            eff_ticks = _scale_ticks(item.score_ticks, used_scale)
            entries.append(
                GuardedNozzleEntry(
                    gun_tag=item.gun_tag,
                    piste_zone=item.piste_zone,
                    policy_gen=self._limits.policy_gen,
                    raw_score_ticks=item.score_ticks,
                    effective_ticks=eff_ticks,
                    effective_score=eff_ticks / SCALE_TICKS,
                    scale_used=used_scale,
                    tag_status=status,
                    raw_wetbulb_c=item.raw_wetbulb_c,
                    freeze_risk=item.freeze_risk,
                )
            )

        ordered = sorted(
            entries,
            key=lambda e: (
                1 if e.tag_status == "BLOCKED" else 0,
                -e.effective_ticks,
                e.piste_zone,
                e.gun_tag,
            ),
        )
        for pos, entry in enumerate(ordered, start=1):
            entry.final_rank = pos

        return GuardedConfigResult(
            policy_gen=self._limits.policy_gen,
            zone_decisions=decisions,
            zone_scales=zone_scales,
            ranked_configs=ordered,
            alerts=alerts,
            marginal_shielded_total=marginal_cnt,
        )

    def _classify_zone(self, shard: PisteZoneShard, shielded: list[str]) -> ZoneFreezeDecision:
        avg_risk = shard.mean_freeze_risk
        if avg_risk >= self._limits.block_freeze_mean:
            return ZoneFreezeDecision(
                piste_zone=shard.piste_zone,
                policy_gen=self._limits.policy_gen,
                action="BLOCKED",
                zone_scale=0.0,
                avg_freeze_risk=avg_risk,
                alert_tag="NOZZLE_ICE_BLOCKAGE",
                shielded_guns=shielded,
            )
        if avg_risk >= self._limits.warn_freeze_mean:
            return ZoneFreezeDecision(
                piste_zone=shard.piste_zone,
                policy_gen=self._limits.policy_gen,
                action="DAMPENED",
                zone_scale=self._limits.dampen_scale,
                avg_freeze_risk=avg_risk,
                alert_tag="ELEVATED_FREEZE_RISK",
                shielded_guns=shielded,
            )
        return ZoneFreezeDecision(
            piste_zone=shard.piste_zone,
            policy_gen=self._limits.policy_gen,
            action="PASS",
            zone_scale=1.0,
            avg_freeze_risk=avg_risk,
            alert_tag="NOMINAL_SLOPE",
            shielded_guns=shielded,
        )
