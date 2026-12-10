"""Exact dyadic-integer scaling and 10^12 tick quantization for snowgun nozzle telemetry."""

from __future__ import annotations

import math
from typing import Any, Iterable

from snowgun_opt.resort_store.contracts import PolicyGeneration
from snowgun_opt.slope_intake.contracts import GunTelemetryRow, MaskedSlopeChunk

from .contracts import (
    NOZZLE_AXES,
    SCALE_TICKS,
    AxisMomentBox,
    ScaledNozzleBatch,
    ScaledNozzleVec,
    WetbulbPolicySpec,
)


def _float_to_dyadic(value: float) -> tuple[int, int]:
    """Decompose finite float into exact (mantissa_int, exp2) such that value = mantissa * 2**exp2."""
    if value == 0.0:
        return 0, 0
    mant, exp = math.frexp(value)
    return int(math.ldexp(mant, 53)), exp - 53


def _isqrt_round_ratio(numerator_int: int, var_scaled_int: int) -> int:
    """Compute round(numerator_int * SCALE_TICKS / sqrt(var_scaled_int)) using pure integer arithmetic."""
    if numerator_int == 0 or var_scaled_int <= 0:
        return 0
    sign = -1 if numerator_int < 0 else 1
    abs_num = abs(numerator_int)
    # Compute floor(sqrt(abs_num^2 * SCALE_TICKS^2 / var_scaled_int)) with half-up rounding
    target_sq = abs_num * abs_num * (SCALE_TICKS * SCALE_TICKS)
    q = target_sq // var_scaled_int
    root = math.isqrt(q)
    # Check whether root+1 is closer: (2*root + 1)^2 * var_scaled_int <= 4 * target_sq
    if (2 * root + 1) * (2 * root + 1) * var_scaled_int <= 4 * target_sq:
        root += 1
    return sign * root


class WetbulbFeatureScaler:
    """Computes associative dyadic-integer moments and emits fixed-point tick vectors."""

    def __init__(self, spec: WetbulbPolicySpec) -> None:
        self._spec = spec

    @classmethod
    def from_generation(cls, generation: PolicyGeneration) -> WetbulbFeatureScaler:
        markers = tuple(float(m) for m in generation.settings_map.get("missing_markers", (-888.0, -777.0)))
        fallbacks = {
            axis: float(generation.settings_map.get("fallback_means", {}).get(axis, 0.0))
            for axis in NOZZLE_AXES
        }
        return cls(WetbulbPolicySpec(generation.policy_gen, markers, fallbacks))

    @property
    def policy_gen(self) -> str:
        return self._spec.policy_gen

    def is_missing_marker(self, value: float | None) -> bool:
        if value is None or not math.isfinite(value):
            return True
        return any(math.isclose(value, mk, rel_tol=0.0, abs_tol=1e-9) for mk in self._spec.missing_markers)

    def fit_chunk_moments(self, chunk: MaskedSlopeChunk) -> dict[str, AxisMomentBox]:
        """Compute exact dyadic-integer moments for operational non-sentinel values in one chunk."""
        if chunk.policy_gen != self._spec.policy_gen:
            raise ValueError(f"Chunk generation {chunk.policy_gen} != scaler {self._spec.policy_gen}")
        collected: dict[str, list[tuple[int, int]]] = {axis: [] for axis in NOZZLE_AXES}
        for row in chunk.rows:
            if not row.operational:
                continue
            for axis in NOZZLE_AXES:
                raw_val = getattr(row, axis)
                if not self.is_missing_marker(raw_val):
                    collected[axis].append(_float_to_dyadic(float(raw_val)))

        boxes: dict[str, AxisMomentBox] = {}
        for axis in NOZZLE_AXES:
            items = collected[axis]
            if not items:
                boxes[axis] = self._empty_box(axis)
                continue
            grid_exp = min(exp for _, exp in items)
            aligned = [mant << (exp - grid_exp) for mant, exp in items]
            anchor = min(aligned)
            d_sum = 0
            d_sq = 0
            for val_int in aligned:
                diff = val_int - anchor
                d_sum += diff
                d_sq += diff * diff
            n = len(aligned)
            flat = (n * d_sq - d_sum * d_sum) <= 0
            boxes[axis] = AxisMomentBox(
                axis_name=axis,
                policy_gen=self._spec.policy_gen,
                sample_n=n,
                grid_exp2=grid_exp,
                anchor_int=anchor,
                delta_sum_int=d_sum,
                delta_sq_int=d_sq,
                flat_axis=flat,
            )
        return boxes

    def merge_boxes(self, left: AxisMomentBox, right: AxisMomentBox) -> AxisMomentBox:
        """Combine two dyadic moment boxes associatively and commutatively with zero rounding."""
        if left.axis_name != right.axis_name or left.policy_gen != right.policy_gen:
            raise ValueError("Axis or generation mismatch while merging moment boxes")
        if left.sample_n == 0:
            return right
        if right.sample_n == 0:
            return left

        common_exp = min(left.grid_exp2, right.grid_exp2)
        l_shift = left.grid_exp2 - common_exp
        r_shift = right.grid_exp2 - common_exp

        l_anchor = left.anchor_int << l_shift
        l_sum = left.delta_sum_int << l_shift
        l_sq = left.delta_sq_int << (2 * l_shift)

        r_anchor = right.anchor_int << r_shift
        r_sum = right.delta_sum_int << r_shift
        r_sq = right.delta_sq_int << (2 * r_shift)

        new_anchor = min(l_anchor, r_anchor)
        l_off = l_anchor - new_anchor
        r_off = r_anchor - new_anchor

        l_sum_s = l_sum + left.sample_n * l_off
        l_sq_s = l_sq + 2 * l_off * l_sum + left.sample_n * l_off * l_off

        r_sum_s = r_sum + right.sample_n * r_off
        r_sq_s = r_sq + 2 * r_off * r_sum + right.sample_n * r_off * r_off

        total_n = left.sample_n + right.sample_n
        total_sum = l_sum_s + r_sum_s
        total_sq = l_sq_s + r_sq_s
        flat = (total_n * total_sq - total_sum * total_sum) <= 0
        return AxisMomentBox(
            axis_name=left.axis_name,
            policy_gen=left.policy_gen,
            sample_n=total_n,
            grid_exp2=common_exp,
            anchor_int=new_anchor,
            delta_sum_int=total_sum,
            delta_sq_int=total_sq,
            flat_axis=flat,
        )

    def fit_stream_moments(self, chunks: Iterable[MaskedSlopeChunk]) -> dict[str, AxisMomentBox]:
        """Fold moment boxes across any partition of micro-batch chunks."""
        box_list = [self.fit_chunk_moments(c) for c in chunks]
        if not box_list:
            return {axis: self._empty_box(axis) for axis in NOZZLE_AXES}
        merged = box_list[0]
        for nxt in box_list[1:]:
            merged = {axis: self.merge_boxes(merged[axis], nxt[axis]) for axis in NOZZLE_AXES}
        return merged

    def scale_chunk(
        self,
        chunk: MaskedSlopeChunk,
        moment_boxes: dict[str, AxisMomentBox] | None = None,
    ) -> ScaledNozzleBatch:
        """Transform a slope chunk into 10^12 fixed-point tick vectors."""
        if chunk.policy_gen != self._spec.policy_gen:
            raise ValueError(f"Chunk generation {chunk.policy_gen} != scaler {self._spec.policy_gen}")
        boxes = moment_boxes if moment_boxes is not None else self.fit_chunk_moments(chunk)
        vectors: list[ScaledNozzleVec] = []
        # An axis is "fully missing for the batch" only when no operational row has a
        # valid observation in the moment box. Constant-but-observed axes (flat_axis with
        # sample_n > 0) keep their zero-variance zero-tick treatment and are NOT imputed.
        fully_missing_axes = {axis for axis in NOZZLE_AXES if boxes[axis].sample_n == 0}

        for row in chunk.rows:
            if not row.operational:
                vectors.append(self._zero_vec(row))
                continue
            z_ticks: dict[str, int] = {}
            z_floats: dict[str, float] = {}
            imputed: list[str] = []

            for axis in NOZZLE_AXES:
                raw_val = getattr(row, axis)
                box = boxes[axis]
                if self.is_missing_marker(raw_val):
                    imputed.append(axis)
                    # Whole-batch absence is resolved with the active policy fallback by
                    # the engine-facing imputation summary; in z-space the policy center
                    # is the neutral point (no batch variance), hence zero ticks.
                    z_ticks[axis] = 0
                    z_floats[axis] = 0.0
                    continue
                if box.flat_axis or box.sample_n == 0:
                    z_ticks[axis] = 0
                    z_floats[axis] = 0.0
                    continue
                ticks = self._compute_z_ticks(float(raw_val), box)
                z_ticks[axis] = ticks
                z_floats[axis] = ticks / SCALE_TICKS

            if self.is_missing_marker(row.wetbulb_c):
                if "wetbulb_c" in fully_missing_axes:
                    wb_clean: float | None = float(self._spec.fallback_means.get("wetbulb_c", 0.0))
                else:
                    wb_clean = None
            else:
                wb_clean = float(row.wetbulb_c)  # type: ignore[arg-type]
            vectors.append(
                ScaledNozzleVec(
                    gun_tag=row.gun_tag,
                    piste_zone=row.piste_zone,
                    policy_gen=self._spec.policy_gen,
                    z_ticks=z_ticks,
                    z_floats=z_floats,
                    raw_wetbulb_c=wb_clean,
                    freeze_risk=row.freeze_risk,
                    snow_yield_label=row.snow_yield_label,
                    imputed_axes=imputed,
                    operational=True,
                )
            )
        return ScaledNozzleBatch(
            policy_gen=self._spec.policy_gen,
            chunk_label=chunk.chunk_label,
            vectors=vectors,
            moment_boxes=boxes,
        )

    def imputation_summary(self, moment_boxes: dict[str, AxisMomentBox]) -> dict[str, Any]:
        """Describe whole-batch missing axes and the effective policy fallback used."""
        axes: dict[str, dict[str, Any]] = {}
        fully_missing: list[str] = []
        for axis in NOZZLE_AXES:
            box = moment_boxes[axis]
            fallback = float(self._spec.fallback_means.get(axis, 0.0))
            if box.sample_n == 0:
                fully_missing.append(axis)
                axes[axis] = {
                    "status": "policy_fallback",
                    "observed_n": 0,
                    "fallback_mean": fallback,
                }
            else:
                axes[axis] = {
                    "status": "observed",
                    "observed_n": box.sample_n,
                    "fallback_mean": fallback,
                }
        return {
            "policy_gen": self._spec.policy_gen,
            "strategy": "active_policy_fallback",
            "fully_missing_axes": fully_missing,
            "fallback_values": {axis: float(self._spec.fallback_means.get(axis, 0.0)) for axis in NOZZLE_AXES},
            "axes": axes,
        }

    @staticmethod
    def _compute_z_ticks(raw_val: float, box: AxisMomentBox) -> int:
        mant, exp = _float_to_dyadic(raw_val)
        common = min(exp, box.grid_exp2)
        val_aligned = mant << (exp - common)
        b_shift = box.grid_exp2 - common
        anchor_a = box.anchor_int << b_shift
        sum_a = box.delta_sum_int << b_shift
        sq_a = box.delta_sq_int << (2 * b_shift)
        diff = val_aligned - anchor_a
        numerator = box.sample_n * diff - sum_a
        var_scaled = box.sample_n * sq_a - sum_a * sum_a
        return _isqrt_round_ratio(numerator, var_scaled)

    def _empty_box(self, axis: str) -> AxisMomentBox:
        mant, exp = _float_to_dyadic(self._spec.fallback_means.get(axis, 0.0))
        return AxisMomentBox(
            axis_name=axis,
            policy_gen=self._spec.policy_gen,
            sample_n=0,
            grid_exp2=exp,
            anchor_int=mant,
            delta_sum_int=0,
            delta_sq_int=0,
            flat_axis=True,
        )

    def _zero_vec(self, row: GunTelemetryRow) -> ScaledNozzleVec:
        return ScaledNozzleVec(
            gun_tag=row.gun_tag,
            piste_zone=row.piste_zone,
            policy_gen=self._spec.policy_gen,
            z_ticks={axis: 0 for axis in NOZZLE_AXES},
            z_floats={axis: 0.0 for axis in NOZZLE_AXES},
            raw_wetbulb_c=None,
            freeze_risk=0.0,
            snow_yield_label=0.0,
            imputed_axes=[],
            operational=False,
        )
