"""Contracts for fixed-point tick snowgun feature scaling and dyadic moment boxes."""

from __future__ import annotations

from dataclasses import dataclass, field

SCALE_TICKS: int = 10**12
NOZZLE_AXES: tuple[str, ...] = ("wetbulb_c", "water_air_ratio", "nucleator_mm", "plume_throw_m")


@dataclass(slots=True)
class WetbulbPolicySpec:
    """Generation-bound sentinel markers and fallback center settings."""

    policy_gen: str
    missing_markers: tuple[float, ...]
    fallback_means: dict[str, float]


@dataclass(slots=True)
class AxisMomentBox:
    """Exact dyadic-integer moment container immune to huge offsets and extreme exponents."""

    axis_name: str
    policy_gen: str
    sample_n: int
    grid_exp2: int
    anchor_int: int
    delta_sum_int: int
    delta_sq_int: int
    flat_axis: bool

    def variance_float(self) -> float:
        """Return population variance as float when representable in IEEE-754 range."""
        if self.sample_n <= 0 or self.flat_axis:
            return 0.0
        var_num = self.sample_n * self.delta_sq_int - self.delta_sum_int * self.delta_sum_int
        if var_num <= 0:
            return 0.0
        den = self.sample_n * self.sample_n
        shift = var_num.bit_length() - den.bit_length()
        if shift > 0:
            mant = var_num / (den << shift)
        elif shift < 0:
            mant = (var_num << (-shift)) / den
        else:
            mant = var_num / den
        total_exp = shift + 2 * self.grid_exp2
        if total_exp > 1020:
            return float("inf")
        if total_exp < -1070:
            return 0.0
        import math

        return math.ldexp(mant, total_exp)


@dataclass(slots=True)
class ScaledNozzleVec:
    """Standardized snowgun candidate vector encoded in 10^12 fixed-point integer ticks."""

    gun_tag: str
    piste_zone: str
    policy_gen: str
    z_ticks: dict[str, int]
    z_floats: dict[str, float]
    raw_wetbulb_c: float | None
    freeze_risk: float
    snow_yield_label: float
    imputed_axes: list[str] = field(default_factory=list)
    operational: bool = True


@dataclass(slots=True)
class ScaledNozzleBatch:
    """Batch of fixed-point scaled nozzle vectors bound to a policy generation."""

    policy_gen: str
    chunk_label: str
    vectors: list[ScaledNozzleVec]
    moment_boxes: dict[str, AxisMomentBox] = field(default_factory=dict)
