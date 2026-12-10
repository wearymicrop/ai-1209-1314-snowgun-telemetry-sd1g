"""Freeze-clogged slope shard interception with marginal wet-bulb configuration shielding."""

from .contracts import (
    GuardedConfigResult,
    GuardedNozzleEntry,
    IceGuardThresholds,
    ZoneFreezeDecision,
)
from .service import IceGuardScreen

__all__ = [
    "GuardedConfigResult",
    "GuardedNozzleEntry",
    "IceGuardScreen",
    "IceGuardThresholds",
    "ZoneFreezeDecision",
]
