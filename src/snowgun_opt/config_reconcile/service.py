"""Pre/post guard nozzle reconciliation, five-mode fixed-point invariance, and O(N) benchmark."""

from __future__ import annotations

import math
import random
import time
import tracemalloc
from typing import Any, Sequence

from snowgun_opt.ice_guard.contracts import GuardedConfigResult
from snowgun_opt.ice_guard.service import IceGuardScreen
from snowgun_opt.nozzle_reduce.contracts import NozzleReductionOutput
from snowgun_opt.nozzle_reduce.service import FixedPointNozzleReducer
from snowgun_opt.resort_store.contracts import PolicyGeneration
from snowgun_opt.slope_intake.service import SlopeTelemetryIntake
from snowgun_opt.spray_accum.service import SprayGradientAccumulator
from snowgun_opt.wetbulb_scale.contracts import SCALE_TICKS
from snowgun_opt.wetbulb_scale.service import WetbulbFeatureScaler

from .contracts import (
    ModeSignature,
    NozzleBenchmarkStats,
    ParityAuditSummary,
    RankingReconcileReport,
)


class ConfigReconciler:
    """Audits nozzle ranking integrity, five-way fixed-point equivalence, and O(N) scaling."""

    def __init__(self, generation: PolicyGeneration, max_allowed_tick_drift: int = 0) -> None:
        self._generation = generation
        self._max_tick_drift = int(max_allowed_tick_drift)

    def reconcile_guard_step(
        self,
        reduction: NozzleReductionOutput,
        guarded: GuardedConfigResult,
    ) -> RankingReconcileReport:
        """Verify nozzle set conservation and integer-tick scaling consistency."""
        before_ids = {(x.piste_zone, x.gun_tag) for x in reduction.ordered_nozzles}
        after_ids = {(x.piste_zone, x.gun_tag) for x in guarded.ranked_configs}
        blocked_cnt = sum(1 for c in guarded.ranked_configs if c.tag_status == "BLOCKED")
        leader = guarded.ranked_configs[0].gun_tag if guarded.ranked_configs else ""

        tick_ok = before_ids == after_ids
        if tick_ok:
            for cfg in guarded.ranked_configs:
                expected_f = (cfg.raw_score_ticks / SCALE_TICKS) * cfg.scale_used
                if not math.isclose(cfg.effective_score, expected_f, rel_tol=1e-9, abs_tol=1e-11):
                    tick_ok = False
                    break

        return RankingReconcileReport(
            policy_gen=self._generation.policy_gen,
            pre_guard_total=len(before_ids),
            post_guard_total=len(after_ids),
            blocked_total=blocked_cnt,
            marginal_shielded_total=guarded.marginal_shielded_total,
            leader_gun_tag=leader,
            tick_integrity_ok=tick_ok,
        )

    def verify_five_modes(
        self,
        telemetry_items: Sequence[dict[str, Any]],
        batch_span: int = 3,
        shuffle_seed: int = 1314,
    ) -> ParityAuditSummary:
        """Execute single, micro-batch, full-batch, permuted, and idle-padded modes."""
        base_list = list(telemetry_items)
        rng = random.Random(shuffle_seed)
        permuted = list(base_list)
        rng.shuffle(permuted)

        idle_padded = list(base_list) + [
            {
                "gun_tag": "",
                "piste_zone": "ZONE-IDLE",
                "nozzle_ring": "parked",
                "sample_ts": self._generation.window_end_ts - 60,
                "wetbulb_c": 250.0,
                "water_air_ratio": -90.0,
                "nucleator_mm": 0.0,
                "plume_throw_m": 0.0,
                "freeze_risk": 1.0,
                "snow_yield_label": 50.0,
                "idle_gun_slot": True,
            },
            {
                "gun_tag": "SG-PARKED-X",
                "piste_zone": "",
                "nozzle_ring": "parked",
                "sample_ts": self._generation.window_end_ts - 30,
                "wetbulb_c": -888.0,
                "water_air_ratio": -888.0,
                "nucleator_mm": -888.0,
                "plume_throw_m": -888.0,
                "freeze_risk": 0.0,
                "snow_yield_label": 0.0,
                "idle_gun_slot": True,
            },
        ]

        plan = (
            ("single", base_list, 1),
            ("micro", base_list, max(1, batch_span)),
            ("full", base_list, max(1, len(base_list))),
            ("permuted", permuted, max(1, batch_span)),
            ("idle_padded", idle_padded, max(1, batch_span)),
        )
        sigs = [self._run_single_mode(tag, data, span) for tag, data, span in plan]
        ref = sigs[0]
        rank_match = True
        max_score_dt = 0
        max_coeff_dt = 0

        for sig in sigs[1:]:
            if sig.ranking_tags != ref.ranking_tags or sig.operational_total != ref.operational_total:
                rank_match = False
            dt = abs(sig.total_score_ticks - ref.total_score_ticks)
            if dt > max_score_dt:
                max_score_dt = dt
            for axis, ref_t in ref.updated_ticks.items():
                cdt = abs(sig.updated_ticks.get(axis, 0) - ref_t)
                if cdt > max_coeff_dt:
                    max_coeff_dt = cdt

        exact = rank_match and max_score_dt <= self._max_tick_drift and max_coeff_dt <= self._max_tick_drift
        return ParityAuditSummary(
            policy_gen=self._generation.policy_gen,
            exact_match=exact,
            ranking_match=rank_match,
            max_tick_delta=max_score_dt,
            max_coeff_tick_delta=max_coeff_dt,
            signatures=sigs,
        )

    def probe_extreme_numerics(self) -> dict[str, Any]:
        """Validate stability at 1e9+delta offset, 1e120/1e-120 scale, and zero-variance axis."""
        probes = [
            {
                "gun_tag": f"SG-EXT-{k}",
                "piste_zone": "ZONE-EXTREME",
                "nozzle_ring": "ring-ext",
                "sample_ts": self._generation.window_end_ts - 500 + k,
                "wetbulb_c": 1e9 + float(k + 1),
                "water_air_ratio": 1e120 * float(k + 1),
                "nucleator_mm": 1e-120 * float(k + 1),
                "plume_throw_m": 25.0,  # flat constant axis
                "freeze_risk": 0.08,
                "snow_yield_label": 0.75 + 0.04 * k,
                "idle_gun_slot": False,
            }
            for k in range(5)
        ]
        audit = self.verify_five_modes(probes, batch_span=2, shuffle_seed=99)
        intake = SlopeTelemetryIntake.from_generation(self._generation)
        scaler = WetbulbFeatureScaler.from_generation(self._generation)
        chunk = intake.normalize_stream(probes, chunk_label="probe")
        boxes = scaler.fit_chunk_moments(chunk)
        scaled = scaler.scale_chunk(chunk, boxes)

        finite_ok = all(
            all(math.isfinite(v) for v in vec.z_floats.values())
            for vec in scaled.vectors
            if vec.operational
        )
        flat_ok = boxes["plume_throw_m"].flat_axis and all(
            vec.z_ticks["plume_throw_m"] == 0 for vec in scaled.vectors if vec.operational
        )
        return {
            "policy_gen": self._generation.policy_gen,
            "five_mode_exact": audit.exact_match,
            "max_tick_delta": audit.max_tick_delta,
            "all_finite": finite_ok,
            "flat_axis_zeroed": flat_ok,
            "offset_variance": boxes["wetbulb_c"].variance_float(),
        }

    def run_throughput_bench(self, item_count: int = 400, chunk_count: int = 8) -> NozzleBenchmarkStats:
        """Measure O(N) fixed-point pipeline throughput, P95 chunk latency, and peak heap KB."""
        n_chunks = max(1, chunk_count)
        n_items = max(n_chunks, item_count)
        synth = [
            {
                "gun_tag": f"SG-B-{i:05d}",
                "piste_zone": f"ZONE-{i % 5}",
                "nozzle_ring": "ring-4x12",
                "sample_ts": self._generation.window_end_ts - (i % 1000) - 1,
                "wetbulb_c": -8.0 + (i % 13) * 0.45,
                "water_air_ratio": 0.50 + (i % 9) * 0.03,
                "nucleator_mm": 1.10 + (i % 7) * 0.08,
                "plume_throw_m": 24.0 + (i % 11) * 1.1,
                "freeze_risk": 0.05 + (i % 4) * 0.04,
                "snow_yield_label": 0.70 + (i % 6) * 0.04,
                "idle_gun_slot": False,
            }
            for i in range(n_items)
        ]
        span = max(1, (n_items + n_chunks - 1) // n_chunks)
        intake = SlopeTelemetryIntake.from_generation(self._generation)
        scaler = WetbulbFeatureScaler.from_generation(self._generation)
        reducer = FixedPointNozzleReducer(self._generation.policy_gen, self._generation.coeffs_map)
        accum = SprayGradientAccumulator.from_generation(self._generation)

        tracemalloc.start()
        t0 = time.perf_counter()
        chunks = intake.split_chunks(synth, batch_span=span, tag_prefix="bench")
        moments = scaler.fit_stream_moments(chunks)
        latencies: list[float] = []
        for ch in chunks:
            c0 = time.perf_counter()
            scaled = scaler.scale_chunk(ch, moments)
            reducer.reduce_batch(scaled)
            accum.ingest_batch(scaled)
            latencies.append((time.perf_counter() - c0) * 1000.0)
        accum.apply_decay_step()
        wall_ms = (time.perf_counter() - t0) * 1000.0
        _, peak_b = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        latencies.sort()
        p95_pos = min(len(latencies) - 1, int(math.ceil(0.95 * len(latencies))) - 1)
        rate = n_items / max(wall_ms / 1000.0, 1e-6)
        return NozzleBenchmarkStats(
            policy_gen=self._generation.policy_gen,
            item_count=n_items,
            chunk_count=len(chunks),
            wall_ms=round(wall_ms, 3),
            throughput_per_sec=round(rate, 1),
            p95_chunk_ms=round(latencies[p95_pos], 3),
            peak_heap_kb=round(peak_b / 1024.0, 2),
        )

    def _run_single_mode(
        self,
        mode_tag: str,
        items: Sequence[dict[str, Any]],
        batch_span: int,
    ) -> ModeSignature:
        intake = SlopeTelemetryIntake.from_generation(self._generation)
        scaler = WetbulbFeatureScaler.from_generation(self._generation)
        reducer = FixedPointNozzleReducer(self._generation.policy_gen, self._generation.coeffs_map)
        guard = IceGuardScreen.from_generation(self._generation)
        accum = SprayGradientAccumulator.from_generation(self._generation)

        chunks = intake.split_chunks(items, batch_span=batch_span, tag_prefix=mode_tag)
        moments = scaler.fit_stream_moments(chunks)
        scaled_list = [scaler.scale_chunk(ch, moments) for ch in chunks]
        reduced = reducer.reduce_stream(scaled_list)
        guarded = guard.screen_reduction(reduced, accum.state_view())
        accum.ingest_batches(scaled_list, zone_scales=guarded.zone_scales)
        step = accum.apply_decay_step()

        return ModeSignature(
            mode_tag=mode_tag,
            operational_total=reduced.active_total,
            ranking_tags=[c.gun_tag for c in guarded.ranked_configs],
            total_score_ticks=reduced.total_score_ticks,
            updated_ticks=step.updated_ticks,
        )
