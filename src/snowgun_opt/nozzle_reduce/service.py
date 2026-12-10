"""Fixed-point 10^12 integer accumulator for multi-piste nozzle ranking and gradient reduction."""

from __future__ import annotations

import math
from typing import Iterable

from snowgun_opt.wetbulb_scale.contracts import (
    NOZZLE_AXES,
    SCALE_TICKS,
    ScaledNozzleBatch,
    ScaledNozzleVec,
)

from .contracts import (
    NozzleRankItem,
    NozzleReductionOutput,
    PisteZoneShard,
)


def _float_to_ticks(val: float) -> int:
    if not math.isfinite(val):
        return 0
    return int(round(val * SCALE_TICKS))


def _mul_ticks(a_ticks: int, b_ticks: int) -> int:
    """Multiply two SCALE_TICKS fixed-point integers with symmetric half-up rounding."""
    prod = a_ticks * b_ticks
    if prod >= 0:
        return (prod + SCALE_TICKS // 2) // SCALE_TICKS
    return -((-prod + SCALE_TICKS // 2) // SCALE_TICKS)


class FixedPointNozzleReducer:
    """Reduces multi-piste snowgun batches with 10^12 integer accumulators and canonical merging."""

    def __init__(self, policy_gen: str, coeff_floats: dict[str, float]) -> None:
        self._policy_gen = policy_gen
        self._coeff_ticks: dict[str, int] = {
            axis: _float_to_ticks(float(coeff_floats.get(axis, 0.0)))
            for axis in NOZZLE_AXES
        }

    @classmethod
    def from_ticks(cls, policy_gen: str, coeff_ticks: dict[str, int]) -> FixedPointNozzleReducer:
        inst = cls(policy_gen, {})
        inst._coeff_ticks = {axis: int(coeff_ticks.get(axis, 0)) for axis in NOZZLE_AXES}
        return inst

    @property
    def policy_gen(self) -> str:
        return self._policy_gen

    @property
    def coeff_ticks(self) -> dict[str, int]:
        return dict(self._coeff_ticks)

    def evaluate_vector(self, vec: ScaledNozzleVec) -> tuple[NozzleRankItem | None, dict[str, int]]:
        """Score one scaled nozzle vector and return its fixed-point gradient contribution."""
        if not vec.operational:
            return None, {axis: 0 for axis in NOZZLE_AXES}
        if vec.policy_gen != self._policy_gen:
            raise ValueError(f"Vector generation {vec.policy_gen} != reducer {self._policy_gen}")

        # Exact dot product in 10^24 space, then quantized once to 10^12 ticks
        raw_dot_24 = 0
        for axis in NOZZLE_AXES:
            raw_dot_24 += self._coeff_ticks[axis] * vec.z_ticks.get(axis, 0)
        if raw_dot_24 >= 0:
            score_ticks = (raw_dot_24 + SCALE_TICKS // 2) // SCALE_TICKS
        else:
            score_ticks = -((-raw_dot_24 + SCALE_TICKS // 2) // SCALE_TICKS)

        label_ticks = _float_to_ticks(vec.snow_yield_label)
        residual_ticks = score_ticks - label_ticks
        grad_ticks = {
            axis: _mul_ticks(residual_ticks, vec.z_ticks.get(axis, 0))
            for axis in NOZZLE_AXES
        }
        item = NozzleRankItem(
            gun_tag=vec.gun_tag,
            piste_zone=vec.piste_zone,
            policy_gen=self._policy_gen,
            score_ticks=score_ticks,
            score_float=score_ticks / SCALE_TICKS,
            residual_ticks=residual_ticks,
            raw_wetbulb_c=vec.raw_wetbulb_c,
            freeze_risk=vec.freeze_risk,
            snow_yield_label=vec.snow_yield_label,
        )
        return item, grad_ticks

    def reduce_batch(self, batch: ScaledNozzleBatch) -> NozzleReductionOutput:
        """Reduce a single micro-batch into piste zone integer shards and ranked nozzles."""
        if batch.policy_gen != self._policy_gen:
            raise ValueError(f"Batch generation {batch.policy_gen} != reducer {self._policy_gen}")

        items: list[NozzleRankItem] = []
        idle_skipped = 0
        shards: dict[str, PisteZoneShard] = {}

        # Canonical sort before reduction guarantees identical execution regardless of input order
        ordered_vecs = sorted(
            batch.vectors,
            key=lambda v: (0 if v.operational else 1, v.piste_zone, v.gun_tag),
        )
        for vec in ordered_vecs:
            if not vec.operational:
                idle_skipped += 1
                continue
            item, grad_ticks = self.evaluate_vector(vec)
            if item is None:
                idle_skipped += 1
                continue
            items.append(item)
            zone = item.piste_zone
            shard = shards.get(zone)
            if shard is None:
                shard = PisteZoneShard(
                    piste_zone=zone,
                    policy_gen=self._policy_gen,
                    active_guns=0,
                    score_ticks_sum=0,
                    freeze_risk_ticks_sum=0,
                    grad_ticks_sum={axis: 0 for axis in NOZZLE_AXES},
                )
                shards[zone] = shard
            shard.active_guns += 1
            shard.score_ticks_sum += item.score_ticks
            shard.freeze_risk_ticks_sum += _float_to_ticks(item.freeze_risk)
            for axis in NOZZLE_AXES:
                shard.grad_ticks_sum[axis] += grad_ticks[axis]

        return self._finalize(items, shards, idle_skipped)

    def reduce_stream(self, batches: Iterable[ScaledNozzleBatch]) -> NozzleReductionOutput:
        """Associatively reduce an arbitrary sequence of micro-batches.

        Shard aggregates are folded with exact integer addition while per-gun items are
        collected and ranked exactly once at the end. Re-ranking the growing merged item
        list after every chunk would be O(N * C * log N) (and churn O(C) intermediate
        result objects); this fold is O(N log N) overall and is identical under any
        partition or order because every merge is integer-additive and the final ranking
        uses the canonical tiebreak.
        """
        merged_shards: dict[str, PisteZoneShard] = {}
        all_items: list[NozzleRankItem] = []
        idle_skipped = 0
        batch_seen = False

        for batch in batches:
            partial = self.reduce_batch(batch)
            batch_seen = True
            idle_skipped += partial.idle_skipped
            all_items.extend(partial.ordered_nozzles)
            for zone, shard in partial.zone_shards.items():
                existing = merged_shards.get(zone)
                if existing is None:
                    merged_shards[zone] = self._clone_shard(shard)
                else:
                    merged_shards[zone] = self.merge_zone_shards(existing, shard)

        if not batch_seen:
            return NozzleReductionOutput(
                policy_gen=self._policy_gen,
                active_total=0,
                idle_skipped=0,
                total_score_ticks=0,
                mean_score_float=0.0,
                grad_ticks_total={axis: 0 for axis in NOZZLE_AXES},
                ordered_nozzles=[],
                zone_shards={},
            )
        return self._finalize(all_items, merged_shards, idle_skipped)

    def merge_outputs(self, first: NozzleReductionOutput, second: NozzleReductionOutput) -> NozzleReductionOutput:
        """Merge two fixed-point reduction outputs via exact integer addition."""
        if first.policy_gen != second.policy_gen:
            raise ValueError(f"Generation conflict during merge: {first.policy_gen} vs {second.policy_gen}")

        merged_shards: dict[str, PisteZoneShard] = {}
        all_zones = sorted(set(first.zone_shards.keys()) | set(second.zone_shards.keys()))
        for zone in all_zones:
            s1 = first.zone_shards.get(zone)
            s2 = second.zone_shards.get(zone)
            if s1 is not None and s2 is not None:
                merged_shards[zone] = self.merge_zone_shards(s1, s2)
            elif s1 is not None:
                merged_shards[zone] = self._clone_shard(s1)
            elif s2 is not None:
                merged_shards[zone] = self._clone_shard(s2)

        merged_items = list(first.ordered_nozzles) + list(second.ordered_nozzles)
        return self._finalize(merged_items, merged_shards, first.idle_skipped + second.idle_skipped)

    @staticmethod
    def merge_zone_shards(a: PisteZoneShard, b: PisteZoneShard) -> PisteZoneShard:
        if a.piste_zone != b.piste_zone or a.policy_gen != b.policy_gen:
            raise ValueError("Zone or policy generation mismatch during shard merge")
        return PisteZoneShard(
            piste_zone=a.piste_zone,
            policy_gen=a.policy_gen,
            active_guns=a.active_guns + b.active_guns,
            score_ticks_sum=a.score_ticks_sum + b.score_ticks_sum,
            freeze_risk_ticks_sum=a.freeze_risk_ticks_sum + b.freeze_risk_ticks_sum,
            grad_ticks_sum={
                axis: a.grad_ticks_sum.get(axis, 0) + b.grad_ticks_sum.get(axis, 0)
                for axis in NOZZLE_AXES
            },
        )

    @staticmethod
    def _clone_shard(shard: PisteZoneShard) -> PisteZoneShard:
        return PisteZoneShard(
            piste_zone=shard.piste_zone,
            policy_gen=shard.policy_gen,
            active_guns=shard.active_guns,
            score_ticks_sum=shard.score_ticks_sum,
            freeze_risk_ticks_sum=shard.freeze_risk_ticks_sum,
            grad_ticks_sum=dict(shard.grad_ticks_sum),
        )

    def _finalize(
        self,
        items: list[NozzleRankItem],
        shards: dict[str, PisteZoneShard],
        idle_skipped: int,
    ) -> NozzleReductionOutput:
        # Canonical tiebreak: highest score_ticks, then piste_zone ASC, then gun_tag ASC
        sorted_items = sorted(items, key=lambda x: (-x.score_ticks, x.piste_zone, x.gun_tag))
        ranked: list[NozzleRankItem] = []
        for idx, item in enumerate(sorted_items, start=1):
            ranked.append(
                NozzleRankItem(
                    gun_tag=item.gun_tag,
                    piste_zone=item.piste_zone,
                    policy_gen=item.policy_gen,
                    score_ticks=item.score_ticks,
                    score_float=item.score_float,
                    residual_ticks=item.residual_ticks,
                    raw_wetbulb_c=item.raw_wetbulb_c,
                    freeze_risk=item.freeze_risk,
                    snow_yield_label=item.snow_yield_label,
                    rank_pos=idx,
                )
            )
        active_total = len(ranked)
        total_score_ticks = sum(x.score_ticks for x in ranked)
        mean_score = (total_score_ticks / active_total) / SCALE_TICKS if active_total > 0 else 0.0
        grad_total = {
            axis: sum(sh.grad_ticks_sum.get(axis, 0) for sh in shards.values())
            for axis in NOZZLE_AXES
        }
        return NozzleReductionOutput(
            policy_gen=self._policy_gen,
            active_total=active_total,
            idle_skipped=idle_skipped,
            total_score_ticks=total_score_ticks,
            mean_score_float=mean_score,
            grad_ticks_total=grad_total,
            ordered_nozzles=ranked,
            zone_shards=dict(sorted(shards.items())),
        )
