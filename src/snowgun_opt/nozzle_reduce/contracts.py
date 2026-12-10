"""Contracts for 10^12 fixed-point integer nozzle score reduction and piste zone shards."""

from __future__ import annotations

from dataclasses import dataclass, field

from snowgun_opt.wetbulb_scale.contracts import SCALE_TICKS


@dataclass(slots=True)
class NozzleRankItem:
    """Single operational snowgun configuration scored in fixed-point integer ticks."""

    gun_tag: str
    piste_zone: str
    policy_gen: str
    score_ticks: int
    score_float: float
    residual_ticks: int
    raw_wetbulb_c: float | None
    freeze_risk: float
    snow_yield_label: float
    rank_pos: int = 0


@dataclass(slots=True)
class PisteZoneShard:
    """Associative integer-tick aggregate for one alpine ski piste zone."""

    piste_zone: str
    policy_gen: str
    active_guns: int
    score_ticks_sum: int
    freeze_risk_ticks_sum: int
    grad_ticks_sum: dict[str, int] = field(default_factory=dict)

    @property
    def mean_score(self) -> float:
        if self.active_guns == 0:
            return 0.0
        return (self.score_ticks_sum / self.active_guns) / SCALE_TICKS

    @property
    def mean_freeze_risk(self) -> float:
        if self.active_guns == 0:
            return 0.0
        return (self.freeze_risk_ticks_sum / self.active_guns) / SCALE_TICKS


@dataclass(slots=True)
class NozzleReductionOutput:
    """Global merged fixed-point reduction result with canonical nozzle ranking."""

    policy_gen: str
    active_total: int
    idle_skipped: int
    total_score_ticks: int
    mean_score_float: float
    grad_ticks_total: dict[str, int]
    ordered_nozzles: list[NozzleRankItem]
    zone_shards: dict[str, PisteZoneShard]
