"""Policy-driven extreme-reading governance for snowgun feature axes.

Trade-off decision (see docs/DESIGN.md §5):

* Dropping extreme rows would remove real severe working conditions (a genuine deep
  cold snap, a long plume, ...) and silently shrink the candidate set.
* Accepting every magnitude raw lets a single sensor spike (``1e120`` / ``1e-120`` /
  sentinel-scale values) dominate batch moments and make rankings swing between
  retests or partitions.

The system therefore **retains every operational gun** (no candidate is ever removed)
and deterministically *winsorizes* axis values that breach the active policy's physical
envelope to the nearest bound. Capped guns keep their direction and their rank
membership; only the statistical leverage of impossible magnitudes is bounded. The
governance is a pure function of generation-bound constants and the canonical whole
stream, so it is invariant to ``batch_span`` and arrival order.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Any, Sequence

from snowgun_opt.resort_store.contracts import PolicyGeneration
from snowgun_opt.slope_intake.contracts import MaskedSlopeChunk
from snowgun_opt.wetbulb_scale.contracts import NOZZLE_AXES

# Conservative physical operating envelopes for alpine snowmaking sensors. These are
# only the default when a policy generation does not supply an explicit block; the
# active generation's ``extreme_governance.bounds`` always wins (including after a
# rollback that restores a generation configuration).
DEFAULT_BOUNDS: dict[str, tuple[float, float]] = {
    "wetbulb_c": (-45.0, 6.0),        # °C: realistic alpine wet-bulb span
    "water_air_ratio": (0.02, 2.5),   # dimensionless atomization ratio
    "nucleator_mm": (0.4, 4.5),       # nucleator nozzle aperture mm
    "plume_throw_m": (4.0, 90.0),     # atomized plume throw metres
}

DEFAULT_RATIONALE = (
    "取舍策略：保留全部有效造雪枪（不丢极端读数对应的真实工况），"
    "仅将超出当前生效策略物理包络的量级尖峰确定性缩尾到包络边界，"
    "以限制单点对批内标准化矩的杠杆、抑制新复测与分批导致的排序波动；"
    "被缩尾的枪仍参与排位并保持极端方向。裁决仅依赖策略代次常量与规范整批流，"
    "与 batch_span 和记录到达顺序无关。"
)

REASON_LOWER_BREACH = "PHYSICAL_ENVELOPE_LOWER"
REASON_UPPER_BREACH = "PHYSICAL_ENVELOPE_UPPER"

#: Maximum per-adjustment audit records embedded in API/CLI payloads; exact counts and
#: per-axis tallies are always reported, and the store event keeps a compact sample.
DETAIL_LIMIT = 100


def _value_is_missing(value: Any, markers: Sequence[float]) -> bool:
    if value is None:
        return True
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return True
    if not math.isfinite(parsed):
        return True
    return any(math.isclose(parsed, mk, rel_tol=0.0, abs_tol=1e-9) for mk in markers)


@dataclass(slots=True)
class GovernanceAdjustment:
    """One governed axis value with full before/after audit trail."""

    gun_tag: str
    piste_zone: str
    axis: str
    raw_value: float
    governed_value: float
    reason: str
    bound_lower: float | None
    bound_upper: float | None


@dataclass(slots=True)
class AxisGovernanceStat:
    """Per-axis observation and adjustment tallies."""

    axis: str
    observed_n: int = 0
    adjusted_n: int = 0
    lower: float | None = None
    upper: float | None = None


@dataclass(slots=True)
class GovernanceReport:
    """Auditable outcome of the extreme-reading trade-off for one ranking run."""

    policy_gen: str
    enabled: bool
    strategy: str
    decision: str
    rationale: str
    adjusted_total: int = 0
    retained_guns: int = 0
    dropped_guns: int = 0
    axes: dict[str, AxisGovernanceStat] = field(default_factory=dict)
    #: Bounded audit sample (at most DETAIL_LIMIT records); exact counts live in axes/total.
    adjustments: list[GovernanceAdjustment] = field(default_factory=list)
    #: Full per-gun map of governed axes used to enrich ranking entries (not serialized).
    governed_axes_by_gun: dict[tuple[str, str], list[str]] = field(default_factory=dict)

    def to_dict(self, include_details: bool = True) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "policy_gen": self.policy_gen,
            "enabled": self.enabled,
            "strategy": self.strategy,
            "decision": self.decision,
            "rationale": self.rationale,
            "adjusted_total": self.adjusted_total,
            "retained_guns": self.retained_guns,
            "dropped_guns": self.dropped_guns,
            "axes": {axis: asdict(stat) for axis, stat in sorted(self.axes.items())},
        }
        if include_details:
            details = [asdict(adj) for adj in self.adjustments]
            payload["adjustments"] = details
            payload["adjustments_returned"] = len(details)
            payload["adjustments_truncated"] = self.adjusted_total > len(details)
        return payload

    def event_summary(self) -> dict[str, Any]:
        """Compact payload suitable for the SQLite event log."""
        return {
            "policy_gen": self.policy_gen,
            "strategy": self.strategy,
            "decision": self.decision,
            "adjusted_total": self.adjusted_total,
            "retained_guns": self.retained_guns,
            "axes": {
                axis: {"observed_n": st.observed_n, "adjusted_n": st.adjusted_n}
                for axis, st in sorted(self.axes.items())
            },
            "sample_adjustments": [asdict(adj) for adj in self.adjustments[:50]],
        }


class ExtremeValueGovernor:
    """Apply generation-bound physical-envelope winsorization to canonical chunks."""

    def __init__(
        self,
        policy_gen: str,
        bounds: dict[str, tuple[float, float | None]],
        markers: Sequence[float],
        enabled: bool = True,
        strategy: str = "retain_and_winsorize_physical_envelope",
        rationale: str = DEFAULT_RATIONALE,
    ) -> None:
        self._policy_gen = policy_gen
        self._bounds = bounds
        self._markers = tuple(markers)
        self._enabled = enabled
        self._strategy = strategy
        self._rationale = rationale

    @classmethod
    def from_generation(cls, generation: PolicyGeneration) -> ExtremeValueGovernor:
        cfg = generation.settings_map.get("extreme_governance", {})
        if not isinstance(cfg, dict):
            cfg = {}

        enabled = bool(cfg.get("enabled", True))
        raw_bounds = cfg.get("bounds", None)
        bounds: dict[str, tuple[float, float | None]] = {}
        if isinstance(raw_bounds, dict):
            for axis in NOZZLE_AXES:
                pair = raw_bounds.get(axis)
                if isinstance(pair, (list, tuple)) and len(pair) == 2:
                    bounds[axis] = (float(pair[0]), float(pair[1]))
        if not bounds:
            bounds = {axis: (lo, hi) for axis, (lo, hi) in DEFAULT_BOUNDS.items()}

        markers = tuple(
            float(m)
            for m in generation.settings_map.get("missing_markers", (-888.0, -777.0))
        )
        strategy = str(cfg.get("strategy", "retain_and_winsorize_physical_envelope"))
        rationale = str(cfg.get("rationale", DEFAULT_RATIONALE))
        return cls(
            policy_gen=generation.policy_gen,
            bounds=bounds,
            markers=markers,
            enabled=enabled,
            strategy=strategy,
            rationale=rationale,
        )

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def rationale(self) -> str:
        return self._rationale

    def disabled_report(self) -> GovernanceReport:
        return GovernanceReport(
            policy_gen=self._policy_gen,
            enabled=False,
            strategy=self._strategy,
            decision="GOVERNANCE_DISABLED",
            rationale=self._rationale,
            axes={
                axis: AxisGovernanceStat(
                    axis=axis,
                    lower=self._bounds.get(axis, (None, None))[0],
                    upper=self._bounds.get(axis, (None, None))[1],
                )
                for axis in NOZZLE_AXES
            },
        )

    def govern_chunks(self, chunks: Sequence[MaskedSlopeChunk]) -> GovernanceReport:
        """Mutate operational rows in place, capping envelope breaches, and audit them."""
        if not self._enabled:
            return self.disabled_report()

        stats = {
            axis: AxisGovernanceStat(
                axis=axis,
                lower=self._bounds.get(axis, (None, None))[0],
                upper=self._bounds.get(axis, (None, None))[1],
            )
            for axis in NOZZLE_AXES
        }
        sample: list[GovernanceAdjustment] = []
        governed_by_gun: dict[tuple[str, str], list[str]] = {}
        adjusted_total = 0
        retained_guns = 0

        for chunk in chunks:
            if chunk.policy_gen != self._policy_gen:
                raise ValueError(
                    f"Chunk generation {chunk.policy_gen} != governor {self._policy_gen}"
                )
            for row in chunk.rows:
                if not row.operational:
                    continue
                retained_guns += 1
                for axis in NOZZLE_AXES:
                    stat = stats[axis]
                    raw_val = getattr(row, axis)
                    if _value_is_missing(raw_val, self._markers):
                        continue
                    value = float(raw_val)
                    stat.observed_n += 1
                    lower, upper = self._bounds.get(axis, (None, None))
                    governed = value
                    reason = ""
                    if lower is not None and value < lower:
                        governed = lower
                        reason = REASON_LOWER_BREACH
                    elif upper is not None and value > upper:
                        governed = upper
                        reason = REASON_UPPER_BREACH
                    if reason:
                        setattr(row, axis, governed)
                        stat.adjusted_n += 1
                        adjusted_total += 1
                        ident = (row.piste_zone, row.gun_tag)
                        governed_by_gun.setdefault(ident, []).append(axis)
                        if len(sample) < DETAIL_LIMIT:
                            sample.append(
                                GovernanceAdjustment(
                                    gun_tag=row.gun_tag,
                                    piste_zone=row.piste_zone,
                                    axis=axis,
                                    raw_value=value,
                                    governed_value=governed,
                                    reason=reason,
                                    bound_lower=lower,
                                    bound_upper=upper,
                                )
                            )

        return GovernanceReport(
            policy_gen=self._policy_gen,
            enabled=True,
            strategy=self._strategy,
            decision="RETAIN_ALL_GUNS_WINSORIZE_EXTREMES",
            rationale=self._rationale,
            adjusted_total=adjusted_total,
            retained_guns=retained_guns,
            dropped_guns=0,
            axes=stats,
            adjustments=sample,
            governed_axes_by_gun=governed_by_gun,
        )
