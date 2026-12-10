"""Contracts for freeze-clogging slope screening and marginal wet-bulb shielding."""

from __future__ import annotations

from dataclasses import dataclass, field

from snowgun_opt.resort_store.contracts import FrozenZoneAlert


@dataclass(slots=True)
class IceGuardThresholds:
    """Generation-bound freeze risk limits and marginal wet-bulb preservation band."""

    policy_gen: str
    warn_freeze_mean: float = 0.40
    block_freeze_mean: float = 0.65
    dampen_scale: float = 0.30
    marginal_wb_low: float = -2.5
    marginal_wb_high: float = -0.5
    max_marginal_freeze: float = 0.22


@dataclass(slots=True)
class ZoneFreezeDecision:
    """Per-piste freeze-clog screening decision and effective gradient scale."""

    piste_zone: str
    policy_gen: str
    action: str  # PASS | DAMPENED | BLOCKED
    zone_scale: float
    avg_freeze_risk: float
    alert_tag: str
    shielded_guns: list[str] = field(default_factory=list)


@dataclass(slots=True)
class GuardedNozzleEntry:
    """Nozzle candidate after ice-guard dampening and marginal wet-bulb protection."""

    gun_tag: str
    piste_zone: str
    policy_gen: str
    raw_score_ticks: int
    effective_ticks: int
    effective_score: float
    scale_used: float
    tag_status: str  # PASS | DAMPENED | MARGINAL_SHIELDED | BLOCKED
    raw_wetbulb_c: float | None
    freeze_risk: float
    final_rank: int = 0


@dataclass(slots=True)
class GuardedConfigResult:
    """Complete ice-guard screening output with alerts ready for store archival."""

    policy_gen: str
    zone_decisions: dict[str, ZoneFreezeDecision]
    zone_scales: dict[str, float]
    ranked_configs: list[GuardedNozzleEntry]
    alerts: list[FrozenZoneAlert]
    marginal_shielded_total: int
