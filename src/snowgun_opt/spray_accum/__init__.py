"""Micro-batch fixed-point gradient accumulation, weight-decay step, and epoch verification."""

from .contracts import (
    PolicyEpochError,
    SprayCoeffState,
    StepOutcome,
)
from .service import SprayGradientAccumulator

__all__ = [
    "PolicyEpochError",
    "SprayCoeffState",
    "SprayGradientAccumulator",
    "StepOutcome",
]
