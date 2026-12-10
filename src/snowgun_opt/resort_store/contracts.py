"""Contracts for resort snowmaking policy generations, weight snapshots, and rollbacks."""

from __future__ import annotations

from dataclasses import dataclass, field


class OptimisticVersionMismatch(RuntimeError):
    """Signaled when concurrent snapshot or policy writes collide on epoch sequence."""


@dataclass(slots=True)
class PolicyGeneration:
    """Versioned nozzle optimization generation persisted in resort_store."""

    policy_gen: str
    gen_seq: int
    window_end_ts: int
    coeffs_map: dict[str, float]
    settings_map: dict[str, object]
    active_flag: bool = True


@dataclass(slots=True)
class WeightSnapshot:
    """Persisted fixed-point tick weights and gradient step state for a policy generation."""

    snap_key: str
    policy_gen: str
    epoch_seq: int
    sample_total: int
    coeff_ticks: dict[str, int]
    coeff_floats: dict[str, float]
    state_label: str = "ACTIVE"


@dataclass(slots=True)
class ReplayReceipt:
    """Idempotency ledger item preventing duplicate gradient step replay."""

    idem_key: str
    snap_key: str
    policy_gen: str
    stream_hash: str
    was_cached: bool = False


@dataclass(slots=True)
class FrozenZoneAlert:
    """Recorded freeze-clogged ski zone alert with preserved marginal wet-bulb tags."""

    piste_zone: str
    policy_gen: str
    alert_tag: str
    avg_freeze_risk: float
    gun_total: int
    shielded_guns: list[str] = field(default_factory=list)


@dataclass(slots=True)
class RollbackRecord:
    """Audit entry capturing an optimistic-lock rollback to a clean prior epoch."""

    rollback_id: str
    policy_gen: str
    from_epoch: int
    to_epoch: int
    reason_note: str
