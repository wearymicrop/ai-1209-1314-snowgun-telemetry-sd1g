"""Contracts for nozzle config reconciliation, five-mode invariance audit, and O(N) benchmarks."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(slots=True)
class ModeSignature:
    """Captured fixed-point output signature for a single execution partitioning mode."""

    mode_tag: str
    operational_total: int
    ranking_tags: list[str]
    total_score_ticks: int
    updated_ticks: dict[str, int]


@dataclass(slots=True)
class ParityAuditSummary:
    """Aggregated five-way numerical invariance verification across execution modes."""

    policy_gen: str
    exact_match: bool
    ranking_match: bool
    max_tick_delta: int
    max_coeff_tick_delta: int
    signatures: list[ModeSignature] = field(default_factory=list)


@dataclass(slots=True)
class RankingReconcileReport:
    """Pre-guard vs post-guard nozzle accounting and tick conservation report."""

    policy_gen: str
    pre_guard_total: int
    post_guard_total: int
    blocked_total: int
    marginal_shielded_total: int
    leader_gun_tag: str
    tick_integrity_ok: bool


@dataclass(slots=True)
class NozzleBenchmarkStats:
    """O(N) throughput, P95 chunk latency, and tracemalloc peak heap usage."""

    policy_gen: str
    item_count: int
    chunk_count: int
    wall_ms: float
    throughput_per_sec: float
    p95_chunk_ms: float
    peak_heap_kb: float
