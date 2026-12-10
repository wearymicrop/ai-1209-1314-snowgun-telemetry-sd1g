"""Contracts for alpine snowmaking telemetry records, idle-gun masks, and slope chunks."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(slots=True)
class SlopeCutoffConfig:
    """Policy-bound time window and blocked-zone intake specification."""

    policy_gen: str
    window_end_ts: int
    window_start_ts: int = 0
    disabled_zones: set[str] = field(default_factory=set)


@dataclass(slots=True)
class GunTelemetryRow:
    """Single snowgun nozzle configuration observation with operational mask flag."""

    gun_tag: str
    piste_zone: str
    nozzle_ring: str
    sample_ts: int
    wetbulb_c: float | None
    water_air_ratio: float | None
    nucleator_mm: float | None
    plume_throw_m: float | None
    freeze_risk: float
    snow_yield_label: float
    operational: bool = True
    drop_code: str = ""


@dataclass(slots=True)
class IntakeMetrics:
    """Tallies of operational guns, idle slots, future-clipped events, and duplicates."""

    policy_gen: str
    seen_total: int
    operational_total: int
    idle_slot_total: int
    future_clipped_total: int
    duplicate_total: int
    disabled_zone_total: int


@dataclass(slots=True)
class MaskedSlopeChunk:
    """Canonical micro-batch chunk preserving operational and masked gun slots."""

    policy_gen: str
    chunk_label: str
    rows: list[GunTelemetryRow]
    metrics: IntakeMetrics
