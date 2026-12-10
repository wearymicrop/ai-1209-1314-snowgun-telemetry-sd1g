"""Micro-batch snowgun telemetry intake with idle-gun masking and time-window clipping."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from typing import Any, Sequence

from snowgun_opt.resort_store.contracts import PolicyGeneration

from .contracts import (
    GunTelemetryRow,
    IntakeMetrics,
    MaskedSlopeChunk,
    SlopeCutoffConfig,
)


def _finite_or_none(raw: Any) -> float | None:
    if raw is None:
        return None
    try:
        parsed = float(raw)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _bounded_float(raw: Any, default_val: float = 0.0) -> float:
    val = _finite_or_none(raw)
    return default_val if val is None else val


@dataclass(slots=True)
class _CanonicalRecord:
    """One input record after masking classification, carrying its source position."""

    src_index: int
    row: GunTelemetryRow
    is_candidate: bool
    is_winner: bool = False


class SlopeTelemetryIntake:
    """Ingests multi-piste snowgun candidates, masks idle gun slots, and clips future samples."""

    def __init__(self, cfg: SlopeCutoffConfig) -> None:
        self._cfg = cfg

    @classmethod
    def from_generation(
        cls,
        generation: PolicyGeneration,
        disabled_zones: Sequence[str] = (),
        window_start_ts: int = 0,
    ) -> SlopeTelemetryIntake:
        return cls(
            SlopeCutoffConfig(
                policy_gen=generation.policy_gen,
                window_end_ts=generation.window_end_ts,
                window_start_ts=window_start_ts,
                disabled_zones=set(disabled_zones),
            )
        )

    @property
    def policy_gen(self) -> str:
        return self._cfg.policy_gen

    def normalize_stream(
        self,
        telemetry_items: Sequence[dict[str, Any]],
        chunk_label: str = "stream-0",
    ) -> MaskedSlopeChunk:
        """Canonicalize incoming telemetry records.

        Masking rules (idle/empty slot, disabled zone, cutoff window) are applied first.
        For repeated retests of the same ``(piste_zone, gun_tag)`` *inside the valid
        window*, the newest sample wins: the existing ranking entry must reflect the
        latest valid retest rather than the oldest arrival. The winner is selected by
        ``(sample_ts, canonical payload)`` so the choice is independent of arrival order
        and of how the stream is later partitioned into micro-batches. Losing retests
        are retained as ``DUPLICATE_GUN`` masked rows to keep one output row per input
        record and exact tally conservation.
        """
        records = telemetry_items
        parsed: list[_CanonicalRecord] = []

        for src_index, rec in enumerate(records):
            gun_tag = str(rec.get("gun_tag") or "").strip()
            piste_zone = str(rec.get("piste_zone") or "").strip()
            nozzle_ring = str(rec.get("nozzle_ring") or "std").strip()
            sample_ts = int(rec.get("sample_ts") or 0)
            is_idle = bool(rec.get("idle_gun_slot", False))

            if is_idle or not gun_tag or not piste_zone:
                parsed.append(
                    _CanonicalRecord(
                        src_index,
                        self._masked_row(gun_tag, piste_zone, nozzle_ring, sample_ts, "IDLE_SLOT"),
                        False,
                    )
                )
                continue

            if piste_zone in self._cfg.disabled_zones:
                parsed.append(
                    _CanonicalRecord(
                        src_index,
                        self._masked_row(gun_tag, piste_zone, nozzle_ring, sample_ts, "ZONE_DISABLED"),
                        False,
                    )
                )
                continue

            if sample_ts > self._cfg.window_end_ts or sample_ts < self._cfg.window_start_ts:
                parsed.append(
                    _CanonicalRecord(
                        src_index,
                        self._masked_row(gun_tag, piste_zone, nozzle_ring, sample_ts, "WINDOW_CLIPPED"),
                        False,
                    )
                )
                continue

            row = GunTelemetryRow(
                gun_tag=gun_tag,
                piste_zone=piste_zone,
                nozzle_ring=nozzle_ring,
                sample_ts=sample_ts,
                wetbulb_c=_finite_or_none(rec.get("wetbulb_c")),
                water_air_ratio=_finite_or_none(rec.get("water_air_ratio")),
                nucleator_mm=_finite_or_none(rec.get("nucleator_mm")),
                plume_throw_m=_finite_or_none(rec.get("plume_throw_m")),
                freeze_risk=max(0.0, _bounded_float(rec.get("freeze_risk"), 0.0)),
                snow_yield_label=_bounded_float(rec.get("snow_yield_label"), 0.0),
                operational=True,
                drop_code="",
            )
            parsed.append(_CanonicalRecord(src_index, row, True))

        self._mark_newest_retests(parsed)

        rows: list[GunTelemetryRow] = []
        for item in parsed:
            if item.is_candidate and not item.is_winner:
                old = item.row
                rows.append(
                    self._masked_row(
                        old.gun_tag,
                        old.piste_zone,
                        old.nozzle_ring,
                        old.sample_ts,
                        "DUPLICATE_GUN",
                    )
                )
            else:
                rows.append(item.row)

        # Fully canonical emission order: no dependence on the caller's input order.
        rows.sort(
            key=lambda r: (
                r.piste_zone,
                r.gun_tag,
                r.sample_ts,
                r.drop_code,
                r.nozzle_ring,
            )
        )

        metrics = IntakeMetrics(
            policy_gen=self._cfg.policy_gen,
            seen_total=len(rows),
            operational_total=sum(1 for r in rows if r.operational),
            idle_slot_total=sum(1 for r in rows if r.drop_code == "IDLE_SLOT"),
            future_clipped_total=sum(1 for r in rows if r.drop_code == "WINDOW_CLIPPED"),
            duplicate_total=sum(1 for r in rows if r.drop_code == "DUPLICATE_GUN"),
            disabled_zone_total=sum(1 for r in rows if r.drop_code == "ZONE_DISABLED"),
        )
        return MaskedSlopeChunk(
            policy_gen=self._cfg.policy_gen,
            chunk_label=chunk_label,
            rows=rows,
            metrics=metrics,
        )

    @staticmethod
    def _retest_tie_key(row: GunTelemetryRow) -> str:
        """Order-independent canonical payload key for equal-timestamp retests."""
        return json.dumps(
            [
                row.nozzle_ring,
                row.sample_ts,
                row.wetbulb_c,
                row.water_air_ratio,
                row.nucleator_mm,
                row.plume_throw_m,
                row.freeze_risk,
                row.snow_yield_label,
            ],
            separators=(",", ":"),
            sort_keys=True,
            default=repr,
            ensure_ascii=False,
        )

    def _mark_newest_retests(self, parsed: Sequence[_CanonicalRecord]) -> None:
        """Mark the effective (newest valid) retest of each gun identity in place.

        Selection uses timestamp first and a canonical payload tiebreak for equal
        timestamps, never the arrival position, so permuted input streams converge on
        the same winner. A single best-map pass keeps allocation overhead minimal for
        the common case where every gun appears once.
        """
        best: dict[tuple[str, str], _CanonicalRecord] = {}
        for item in parsed:
            if not item.is_candidate:
                continue
            ident = (item.row.piste_zone, item.row.gun_tag)
            current = best.get(ident)
            if current is None or self._retest_preferred(item.row, current.row):
                best[ident] = item
        for winner in best.values():
            winner.is_winner = True

    @classmethod
    def _retest_preferred(cls, candidate: GunTelemetryRow, incumbent: GunTelemetryRow) -> bool:
        """Return True when ``candidate`` is the more effective retest than ``incumbent``."""
        if candidate.sample_ts != incumbent.sample_ts:
            return candidate.sample_ts > incumbent.sample_ts
        return cls._retest_tie_key(candidate) > cls._retest_tie_key(incumbent)

    def partition_chunk(
        self,
        whole: MaskedSlopeChunk,
        batch_span: int,
        tag_prefix: str = "chunk",
    ) -> list[MaskedSlopeChunk]:
        """Slice an already canonicalized chunk into micro-batches by row offset."""
        if batch_span < 1:
            raise ValueError("batch_span must be >= 1")
        if not whole.rows:
            return [whole]
        output: list[MaskedSlopeChunk] = []
        for offset in range(0, len(whole.rows), batch_span):
            part = whole.rows[offset : offset + batch_span]
            metrics = IntakeMetrics(
                policy_gen=self._cfg.policy_gen,
                seen_total=len(part),
                operational_total=sum(1 for r in part if r.operational),
                idle_slot_total=sum(1 for r in part if r.drop_code == "IDLE_SLOT"),
                future_clipped_total=sum(1 for r in part if r.drop_code == "WINDOW_CLIPPED"),
                duplicate_total=sum(1 for r in part if r.drop_code == "DUPLICATE_GUN"),
                disabled_zone_total=sum(1 for r in part if r.drop_code == "ZONE_DISABLED"),
            )
            output.append(
                MaskedSlopeChunk(
                    policy_gen=self._cfg.policy_gen,
                    chunk_label=f"{tag_prefix}-{offset // batch_span}",
                    rows=part,
                    metrics=metrics,
                )
            )
        return output

    def split_chunks(
        self,
        telemetry_items: Sequence[dict[str, Any]],
        batch_span: int,
        tag_prefix: str = "chunk",
    ) -> list[MaskedSlopeChunk]:
        """Partition a telemetry stream into micro-batch chunks after global deduplication."""
        whole = self.normalize_stream(telemetry_items, chunk_label=f"{tag_prefix}-whole")
        return self.partition_chunk(whole, batch_span, tag_prefix=tag_prefix)

    @staticmethod
    def stream_digest(chunk: MaskedSlopeChunk) -> str:
        """Compute canonical SHA-256 hash over operational telemetry rows only."""
        active_payload = [
            [
                row.piste_zone,
                row.gun_tag,
                row.sample_ts,
                row.wetbulb_c,
                row.water_air_ratio,
                row.nucleator_mm,
                row.plume_throw_m,
                row.freeze_risk,
                row.snow_yield_label,
            ]
            for row in sorted(
                (r for r in chunk.rows if r.operational),
                key=lambda x: (x.piste_zone, x.gun_tag),
            )
        ]
        encoded = json.dumps({"gen": chunk.policy_gen, "rows": active_payload}, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    @staticmethod
    def _masked_row(
        gun_tag: str,
        piste_zone: str,
        nozzle_ring: str,
        sample_ts: int,
        drop_code: str,
    ) -> GunTelemetryRow:
        return GunTelemetryRow(
            gun_tag=gun_tag,
            piste_zone=piste_zone,
            nozzle_ring=nozzle_ring,
            sample_ts=sample_ts,
            wetbulb_c=None,
            water_air_ratio=None,
            nucleator_mm=None,
            plume_throw_m=None,
            freeze_risk=0.0,
            snow_yield_label=0.0,
            operational=False,
            drop_code=drop_code,
        )
