"""Alpine slope telemetry micro-batch intake, idle-gun slot masking, and time-window clipping."""

from .contracts import (
    GunTelemetryRow,
    IntakeMetrics,
    MaskedSlopeChunk,
    SlopeCutoffConfig,
)
from .service import SlopeTelemetryIntake

__all__ = [
    "GunTelemetryRow",
    "IntakeMetrics",
    "MaskedSlopeChunk",
    "SlopeCutoffConfig",
    "SlopeTelemetryIntake",
]
