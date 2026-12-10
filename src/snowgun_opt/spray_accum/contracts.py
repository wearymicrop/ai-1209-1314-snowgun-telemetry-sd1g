"""Contracts for snowgun fixed-point gradient accumulation and generation mismatch errors."""

from __future__ import annotations

from dataclasses import dataclass

from snowgun_opt.wetbulb_scale.contracts import SCALE_TICKS


class PolicyEpochError(ValueError):
    """Raised when incoming batch or snapshot policy generation mismatches accumulator epoch."""


@dataclass(slots=True)
class SprayCoeffState:
    """Fixed-point tick and float view of current nozzle ranking coefficients."""

    policy_gen: str
    epoch_seq: int
    coeff_ticks: dict[str, int]
    learn_step: float
    decay_lambda: float

    def to_float_dict(self) -> dict[str, float]:
        return {k: v / SCALE_TICKS for k, v in sorted(self.coeff_ticks.items())}


@dataclass(slots=True)
class StepOutcome:
    """Result emitted when flushing accumulated fixed-point integer gradients."""

    policy_gen: str
    prev_epoch: int
    new_epoch: int
    applied_guns: int
    skipped_idle: int
    mean_grad_ticks: dict[str, int]
    updated_ticks: dict[str, int]
    updated_floats: dict[str, float]
