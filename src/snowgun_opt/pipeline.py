"""Top-level snowgun optimization orchestration connecting store, intake, scaling, reduction, and guard."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any, Sequence

from snowgun_opt.config_reconcile import ConfigReconciler
from snowgun_opt.ice_guard import IceGuardScreen
from snowgun_opt.nozzle_reduce import FixedPointNozzleReducer
from snowgun_opt.resort_store import (
    OptimisticVersionMismatch,
    PolicyGeneration,
    ResortStateStore,
)
from snowgun_opt.slope_intake import SlopeTelemetryIntake
from snowgun_opt.spray_accum import SprayGradientAccumulator
from snowgun_opt.wetbulb_scale import (
    ExtremeValueGovernor,
    WetbulbFeatureScaler,
)


def _assets_root() -> Path:
    return Path(__file__).resolve().parents[2] / "data"


class SnowgunOptimizationEngine:
    """Orchestrates versioned fixed-point snowgun ranking, gradient steps, and rollback recovery."""

    def __init__(
        self,
        store_path: str | Path = ":memory:",
        policy_file: str | Path | None = None,
    ) -> None:
        self._store = ResortStateStore(store_path)
        self._policy_file = Path(policy_file) if policy_file else _assets_root() / "snowgun_policy.json"
        self._active_gen: PolicyGeneration = self._seed_generations()
        self._accum = SprayGradientAccumulator.from_generation(self._active_gen)

    def _seed_generations(self) -> PolicyGeneration:
        cfg = json.loads(self._policy_file.read_text(encoding="utf-8"))
        default_name = str(cfg["default_gen"])
        selected: PolicyGeneration | None = None
        for gen_name, spec in sorted(cfg["generations"].items()):
            found = self._store.load_policy(gen_name)
            if found is None:
                found = self._store.upsert_policy(
                    policy_gen=gen_name,
                    window_end_ts=int(spec["window_end_ts"]),
                    coeffs_map=dict(spec["initial_coeffs"]),
                    settings_map=dict(spec),
                    make_active=(gen_name == default_name),
                )
            if gen_name == default_name:
                selected = found
        if selected is None:
            raise RuntimeError(f"Missing default policy generation '{default_name}'")
        return selected

    @property
    def store(self) -> ResortStateStore:
        return self._store

    @property
    def active_generation(self) -> PolicyGeneration:
        return self._active_gen

    def shutdown(self) -> None:
        self._store.shutdown()

    def load_fixture_telemetry(self, fixture_path: str | Path | None = None) -> list[dict[str, Any]]:
        src = Path(fixture_path) if fixture_path else _assets_root() / "snowgun_batches.json"
        doc = json.loads(src.read_text(encoding="utf-8"))
        return list(doc.get("telemetry", []))

    def activate_generation(self, policy_gen: str) -> dict[str, Any]:
        """Switch active policy generation and wipe any buffered gradients from prior epoch."""
        target = self._store.load_policy(policy_gen)
        if target is None:
            raise KeyError(f"Policy generation not found: {policy_gen}")
        self._active_gen = target
        latest_snap = self._store.current_snapshot(policy_gen)
        self._accum.transition_generation(
            next_gen=target.policy_gen,
            next_coeffs=latest_snap.coeff_floats if latest_snap else target.coeffs_map,
            learn_step=float(target.settings_map.get("learn_step", 0.05)),
            decay_lambda=float(target.settings_map.get("decay_lambda", 0.01)),
            epoch_seq=latest_snap.epoch_seq if latest_snap else 0,
        )
        return {
            "policy_gen": target.policy_gen,
            "epoch_seq": self._accum.epoch_seq,
            "coeffs": self._accum.state_view().to_float_dict(),
        }

    def optimize_stream(
        self,
        telemetry_items: Sequence[dict[str, Any]],
        batch_span: int = 3,
        idem_key: str | None = None,
        expected_epoch: int | None = None,
    ) -> dict[str, Any]:
        """Run full M1..M7 fixed-point nozzle optimization and commit idempotent snapshot."""
        gen = self._active_gen
        intake = SlopeTelemetryIntake.from_generation(gen)
        scaler = WetbulbFeatureScaler.from_generation(gen)
        governor = ExtremeValueGovernor.from_generation(gen)
        reducer = FixedPointNozzleReducer.from_ticks(gen.policy_gen, self._accum.state_view().coeff_ticks)
        guard = IceGuardScreen.from_generation(gen)
        reconciler = ConfigReconciler(gen)

        # Canonicalize exactly once: newest valid retest wins and the canonical stream is
        # then sliced into micro-batches. Hashing the same canonical rows keeps the idempotency
        # key bound to the effective input and makes span/order partitioning irrelevant.
        whole = intake.normalize_stream(telemetry_items, chunk_label="hash-view")
        stream_hash = intake.stream_digest(whole)
        chunks = intake.partition_chunk(whole, batch_span=batch_span, tag_prefix="opt")
        key = idem_key or f"{gen.policy_gen}:{stream_hash[:16]}"

        # Extreme-reading trade-off: retain every gun, winsorize policy-envelope breaches
        # on the canonical rows before moment estimation. Deterministic per generation
        # constants => identical governed features for any batch span or arrival order.
        governance = governor.govern_chunks(chunks)

        moments = scaler.fit_stream_moments(chunks)
        imputation = scaler.imputation_summary(moments)
        scaled_batches = [scaler.scale_chunk(ch, moments) for ch in chunks]
        feature_index: dict[tuple[str, str], Any] = {}
        for batch in scaled_batches:
            for vec in batch.vectors:
                if vec.operational:
                    feature_index[(vec.piste_zone, vec.gun_tag)] = vec
        governed_by_gun = governance.governed_axes_by_gun
        reduced = reducer.reduce_stream(scaled_batches)
        guarded = guard.screen_reduction(reduced, self._accum.state_view())

        prior_snap = self._store.current_snapshot(gen.policy_gen)
        self._accum.reset_buffer()
        self._accum.ingest_batches(scaled_batches, zone_scales=guarded.zone_scales)
        step = self._accum.apply_decay_step()
        snap_key = f"snap-{gen.policy_gen}-ep{step.new_epoch}-{stream_hash[:8]}"
        snap = self._accum.export_snapshot(snap_key, sample_total=reduced.active_total)

        try:
            receipt = self._store.save_snapshot(
                idem_key=key,
                snap=snap,
                stream_hash=stream_hash,
                expected_epoch=expected_epoch,
            )
        except OptimisticVersionMismatch:
            # Roll back in-memory accumulator to last committed snapshot so dirty weights never leak
            if prior_snap is not None:
                self._accum.load_snapshot(prior_snap)
            else:
                self._accum.transition_generation(gen.policy_gen, gen.coeffs_map, epoch_seq=0)
            raise

        if receipt.was_cached and prior_snap is not None:
            self._accum.load_snapshot(prior_snap)
            committed_floats = prior_snap.coeff_floats
        else:
            for alert in guarded.alerts:
                self._store.record_frozen_zone(alert)
            if governance.adjusted_total > 0:
                self._store.record_event(
                    gen.policy_gen,
                    "EXTREME_VALUE_GOVERNED",
                    governance.event_summary(),
                )
            committed_floats = step.updated_floats

        recon = reconciler.reconcile_guard_step(reduced, guarded)
        fallback_by_axis = imputation.get("fallback_values", {})
        fallback_axes = {
            axis
            for axis, detail in imputation.get("axes", {}).items()
            if detail.get("status") == "policy_fallback"
        }
        top_configs: list[dict[str, Any]] = []
        for item in guarded.ranked_configs:
            vec = feature_index.get((item.piste_zone, item.gun_tag))
            imputed_axes = list(vec.imputed_axes) if vec is not None else []
            imputed_values = {
                axis: float(fallback_by_axis[axis])
                for axis in imputed_axes
                if axis in fallback_axes and axis in fallback_by_axis
            }
            top_configs.append(
                {
                    "rank": item.final_rank,
                    "gun_tag": item.gun_tag,
                    "piste_zone": item.piste_zone,
                    "effective_score": round(item.effective_score, 8),
                    "tag_status": item.tag_status,
                    "wetbulb_c": item.raw_wetbulb_c,
                    "imputed_axes": imputed_axes,
                    "imputed_values": imputed_values,
                    "governed_axes": governed_by_gun.get((item.piste_zone, item.gun_tag), []),
                }
            )
        return {
            "policy_gen": gen.policy_gen,
            "idem_key": receipt.idem_key,
            "snap_key": receipt.snap_key,
            "was_cached": receipt.was_cached,
            "active_guns": reduced.active_total,
            "idle_skipped": reduced.idle_skipped,
            "mean_score": round(reduced.mean_score_float, 8),
            "marginal_shielded": guarded.marginal_shielded_total,
            "imputation": imputation,
            "feature_governance": governance.to_dict(),
            "updated_coeffs": {k: round(v, 8) for k, v in committed_floats.items()},
            "reconciliation": asdict(recon),
            "top_configs": top_configs,
        }

    def rollback_epoch(self, target_epoch: int, reason_note: str = "operator_rewind") -> dict[str, Any]:
        """Rewind committed snapshots to target_epoch and cleanly synchronize memory state."""
        gen = self._active_gen
        restored, rb_rec = self._store.rewind_epoch(gen.policy_gen, target_epoch, reason_note)
        if restored is not None:
            self._accum.load_snapshot(restored)
        else:
            self._accum.transition_generation(gen.policy_gen, gen.coeffs_map, epoch_seq=0)
        return {
            "rollback_id": rb_rec.rollback_id,
            "from_epoch": rb_rec.from_epoch,
            "to_epoch": rb_rec.to_epoch,
            "active_epoch": self._accum.epoch_seq,
            "buffered_guns": self._accum.buffered_guns,
            "coeffs": self._accum.state_view().to_float_dict(),
        }

    def run_fault_replay(self, telemetry_items: Sequence[dict[str, Any]] | None = None) -> dict[str, Any]:
        """Replay five-mode invariance, extreme scales, optimistic lock rejection, and dirty rollback."""
        items = list(telemetry_items) if telemetry_items is not None else self.load_fixture_telemetry()
        reconciler = ConfigReconciler(self._active_gen)
        parity = reconciler.verify_five_modes(items, batch_span=3)
        extreme = reconciler.probe_extreme_numerics()

        base = self.optimize_stream(items, batch_span=3, idem_key="replay-ep1")
        ep1 = self._accum.epoch_seq
        ep1_coeffs = self._accum.state_view().coeff_ticks

        # Attempt conflicting optimistic write -> must fail AND leave memory untouched
        lock_rejected = False
        try:
            self.optimize_stream(items, batch_span=3, idem_key="replay-conflict", expected_epoch=999)
        except OptimisticVersionMismatch:
            lock_rejected = True
        no_dirty_bleed = self._accum.epoch_seq == ep1 and self._accum.state_view().coeff_ticks == ep1_coeffs

        # Advance to epoch 2, dirty pending buffer, then rewind to epoch 1
        self.optimize_stream(items, batch_span=2, idem_key="replay-ep2")
        rb = self.rollback_epoch(ep1, reason_note="fault_replay_rewind")
        rewind_clean = (
            rb["active_epoch"] == ep1
            and rb["buffered_guns"] == 0
            and self._accum.state_view().coeff_ticks == ep1_coeffs
        )

        return {
            "policy_gen": self._active_gen.policy_gen,
            "five_mode_parity": {
                "exact_match": parity.exact_match,
                "ranking_match": parity.ranking_match,
                "max_tick_delta": parity.max_tick_delta,
                "max_coeff_tick_delta": parity.max_coeff_tick_delta,
            },
            "extreme_numerics": extreme,
            "optimistic_lock_rejected": lock_rejected,
            "conflict_no_dirty_bleed": no_dirty_bleed,
            "rewind_clean": rewind_clean,
            "baseline_snap": base["snap_key"],
        }

    def state_overview(self) -> dict[str, Any]:
        gen = self._active_gen
        snap = self._store.current_snapshot(gen.policy_gen)
        return {
            "policy_gen": gen.policy_gen,
            "journal_mode": self._store.active_journal_mode(),
            "active_epoch": self._accum.epoch_seq,
            "snapshot": asdict(snap) if snap else None,
            "frozen_zone_alerts": len(self._store.fetch_frozen_zones(gen.policy_gen)),
            "rollback_count": len(self._store.fetch_rollbacks(gen.policy_gen)),
            "event_count": self._store.count_events(gen.policy_gen),
        }
