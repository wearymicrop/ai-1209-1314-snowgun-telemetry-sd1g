"""Fixed-point integer tick gradient accumulator with weight decay and generation isolation."""

from __future__ import annotations

from typing import Iterable

from snowgun_opt.nozzle_reduce.contracts import NozzleReductionOutput
from snowgun_opt.resort_store.contracts import PolicyGeneration, WeightSnapshot
from snowgun_opt.wetbulb_scale.contracts import (
    NOZZLE_AXES,
    SCALE_TICKS,
    ScaledNozzleBatch,
    ScaledNozzleVec,
)

from .contracts import (
    PolicyEpochError,
    SprayCoeffState,
    StepOutcome,
)


def _quantize_float(val: float) -> int:
    return int(round(val * SCALE_TICKS))


def _tick_product(lhs: int, rhs: int) -> int:
    prod = lhs * rhs
    if prod >= 0:
        return (prod + SCALE_TICKS // 2) // SCALE_TICKS
    return -((-prod + SCALE_TICKS // 2) // SCALE_TICKS)


def _tick_divide(num: int, denom: int) -> int:
    if denom == 0:
        return 0
    if num >= 0:
        return (num + denom // 2) // denom
    return -((-num + denom // 2) // denom)


class SprayGradientAccumulator:
    """Accumulates fixed-point nozzle gradients across micro-batches with generation guarding."""

    def __init__(
        self,
        policy_gen: str,
        initial_coeffs: dict[str, float],
        learn_step: float = 0.05,
        decay_lambda: float = 0.01,
        epoch_seq: int = 0,
    ) -> None:
        self._policy_gen = policy_gen
        self._epoch_seq = epoch_seq
        self._learn_step = float(learn_step)
        self._decay_lambda = float(decay_lambda)
        self._coeff_ticks: dict[str, int] = {
            axis: _quantize_float(float(initial_coeffs.get(axis, 0.0)))
            for axis in NOZZLE_AXES
        }
        self._pending_grad_ticks: dict[str, int] = {axis: 0 for axis in NOZZLE_AXES}
        self._pending_guns: int = 0
        self._skipped_idle: int = 0
        self._seen_guns: set[tuple[str, str]] = set()

    @classmethod
    def from_generation(cls, generation: PolicyGeneration, epoch_seq: int = 0) -> SprayGradientAccumulator:
        return cls(
            policy_gen=generation.policy_gen,
            initial_coeffs=generation.coeffs_map,
            learn_step=float(generation.settings_map.get("learn_step", 0.05)),
            decay_lambda=float(generation.settings_map.get("decay_lambda", 0.01)),
            epoch_seq=epoch_seq,
        )

    @property
    def policy_gen(self) -> str:
        return self._policy_gen

    @property
    def epoch_seq(self) -> int:
        return self._epoch_seq

    @property
    def buffered_guns(self) -> int:
        return self._pending_guns

    def state_view(self) -> SprayCoeffState:
        return SprayCoeffState(
            policy_gen=self._policy_gen,
            epoch_seq=self._epoch_seq,
            coeff_ticks=dict(self._coeff_ticks),
            learn_step=self._learn_step,
            decay_lambda=self._decay_lambda,
        )

    def reset_buffer(self) -> None:
        """Clear uncommitted gradient ticks and sample counters cleanly."""
        self._pending_grad_ticks = {axis: 0 for axis in NOZZLE_AXES}
        self._pending_guns = 0
        self._skipped_idle = 0
        self._seen_guns.clear()

    def transition_generation(
        self,
        next_gen: str,
        next_coeffs: dict[str, float],
        learn_step: float | None = None,
        decay_lambda: float | None = None,
        epoch_seq: int = 0,
    ) -> None:
        """Switch to a new policy generation and wipe any stale buffered gradients."""
        self._policy_gen = next_gen
        self._epoch_seq = epoch_seq
        if learn_step is not None:
            self._learn_step = float(learn_step)
        if decay_lambda is not None:
            self._decay_lambda = float(decay_lambda)
        self._coeff_ticks = {
            axis: _quantize_float(float(next_coeffs.get(axis, 0.0)))
            for axis in NOZZLE_AXES
        }
        self.reset_buffer()

    def ingest_batch(
        self,
        batch: ScaledNozzleBatch,
        zone_scales: dict[str, float] | None = None,
    ) -> int:
        """Accumulate integer-tick gradients from one scaled snowgun micro-batch."""
        if batch.policy_gen != self._policy_gen:
            raise PolicyEpochError(
                f"Stale or cross-generation batch '{batch.policy_gen}' rejected by '{self._policy_gen}'"
            )
        added = 0
        for vec in batch.vectors:
            if not vec.operational:
                self._skipped_idle += 1
                continue
            ident = (vec.piste_zone, vec.gun_tag)
            if ident in self._seen_guns:
                continue
            self._seen_guns.add(ident)

            scale_f = float(zone_scales.get(vec.piste_zone, 1.0)) if zone_scales else 1.0
            scale_ticks = _quantize_float(scale_f)
            if scale_ticks <= 0:
                self._skipped_idle += 1
                continue

            score_ticks = self._dot_ticks(vec)
            label_ticks = _quantize_float(vec.snow_yield_label)
            residual_ticks = score_ticks - label_ticks
            weighted_res = _tick_product(residual_ticks, scale_ticks)
            for axis in NOZZLE_AXES:
                self._pending_grad_ticks[axis] += _tick_product(weighted_res, vec.z_ticks.get(axis, 0))
            self._pending_guns += 1
            added += 1
        return added

    def ingest_batches(
        self,
        batches: Iterable[ScaledNozzleBatch],
        zone_scales: dict[str, float] | None = None,
    ) -> int:
        count = 0
        for batch in batches:
            count += self.ingest_batch(batch, zone_scales=zone_scales)
        return count

    def ingest_reduction(
        self,
        reduction: NozzleReductionOutput,
        zone_scales: dict[str, float] | None = None,
    ) -> int:
        """Accumulate pre-reduced per-zone fixed-point gradient totals directly."""
        if reduction.policy_gen != self._policy_gen:
            raise PolicyEpochError(
                f"Reduction generation '{reduction.policy_gen}' mismatches '{self._policy_gen}'"
            )
        added = 0
        for zone, shard in sorted(reduction.zone_shards.items()):
            scale_f = float(zone_scales.get(zone, 1.0)) if zone_scales else 1.0
            scale_ticks = _quantize_float(scale_f)
            if scale_ticks <= 0 or shard.active_guns == 0:
                continue
            for axis in NOZZLE_AXES:
                self._pending_grad_ticks[axis] += _tick_product(shard.grad_ticks_sum.get(axis, 0), scale_ticks)
            self._pending_guns += shard.active_guns
            added += shard.active_guns
        self._skipped_idle += reduction.idle_skipped
        return added

    def apply_decay_step(self) -> StepOutcome:
        """Apply batch-invariant fixed-point gradient update with weight decay and clear buffer."""
        prev_epoch = self._epoch_seq
        if self._pending_guns == 0:
            outcome = StepOutcome(
                policy_gen=self._policy_gen,
                prev_epoch=prev_epoch,
                new_epoch=prev_epoch,
                applied_guns=0,
                skipped_idle=self._skipped_idle,
                mean_grad_ticks={axis: 0 for axis in NOZZLE_AXES},
                updated_ticks=dict(self._coeff_ticks),
                updated_floats={axis: self._coeff_ticks[axis] / SCALE_TICKS for axis in NOZZLE_AXES},
            )
            self.reset_buffer()
            return outcome

        lr_ticks = _quantize_float(self._learn_step)
        decay_ticks = _quantize_float(self._decay_lambda)
        mean_grads: dict[str, int] = {}

        for axis in NOZZLE_AXES:
            g_mean = _tick_divide(self._pending_grad_ticks[axis], self._pending_guns)
            mean_grads[axis] = g_mean
            decay_term = _tick_product(decay_ticks, self._coeff_ticks[axis])
            step_delta = _tick_product(lr_ticks, g_mean + decay_term)
            self._coeff_ticks[axis] -= step_delta

        self._epoch_seq += 1
        outcome = StepOutcome(
            policy_gen=self._policy_gen,
            prev_epoch=prev_epoch,
            new_epoch=self._epoch_seq,
            applied_guns=self._pending_guns,
            skipped_idle=self._skipped_idle,
            mean_grad_ticks=mean_grads,
            updated_ticks=dict(self._coeff_ticks),
            updated_floats={axis: self._coeff_ticks[axis] / SCALE_TICKS for axis in NOZZLE_AXES},
        )
        self.reset_buffer()
        return outcome

    def export_snapshot(self, snap_key: str, sample_total: int) -> WeightSnapshot:
        return WeightSnapshot(
            snap_key=snap_key,
            policy_gen=self._policy_gen,
            epoch_seq=self._epoch_seq,
            sample_total=sample_total,
            coeff_ticks=dict(self._coeff_ticks),
            coeff_floats={axis: self._coeff_ticks[axis] / SCALE_TICKS for axis in NOZZLE_AXES},
            state_label="ACTIVE",
        )

    def load_snapshot(self, snap: WeightSnapshot) -> None:
        """Restore committed tick weights and purge any dirty pending gradient buffer."""
        if snap.policy_gen != self._policy_gen:
            raise PolicyEpochError(
                f"Snapshot generation '{snap.policy_gen}' conflicts with active '{self._policy_gen}'"
            )
        self._epoch_seq = snap.epoch_seq
        self._coeff_ticks = {axis: int(snap.coeff_ticks.get(axis, 0)) for axis in NOZZLE_AXES}
        self.reset_buffer()

    def _dot_ticks(self, vec: ScaledNozzleVec) -> int:
        raw_24 = sum(self._coeff_ticks[axis] * vec.z_ticks.get(axis, 0) for axis in NOZZLE_AXES)
        if raw_24 >= 0:
            return (raw_24 + SCALE_TICKS // 2) // SCALE_TICKS
        return -((-raw_24 + SCALE_TICKS // 2) // SCALE_TICKS)
