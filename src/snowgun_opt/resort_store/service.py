"""SQLite WAL state store handling policy epochs, idempotent replays, and snapshot rollbacks."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .contracts import (
    FrozenZoneAlert,
    OptimisticVersionMismatch,
    PolicyGeneration,
    ReplayReceipt,
    RollbackRecord,
    WeightSnapshot,
)

DDL_SCRIPT = """
CREATE TABLE IF NOT EXISTS opt_policy_catalog (
    policy_gen TEXT PRIMARY KEY,
    gen_seq INTEGER NOT NULL,
    window_end_ts INTEGER NOT NULL,
    coeffs_blob TEXT NOT NULL,
    settings_blob TEXT NOT NULL,
    active_flag INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS opt_weight_snapshots (
    snap_key TEXT PRIMARY KEY,
    policy_gen TEXT NOT NULL,
    epoch_seq INTEGER NOT NULL,
    sample_total INTEGER NOT NULL,
    ticks_blob TEXT NOT NULL,
    floats_blob TEXT NOT NULL,
    state_label TEXT NOT NULL,
    FOREIGN KEY (policy_gen) REFERENCES opt_policy_catalog(policy_gen)
);
CREATE TABLE IF NOT EXISTS opt_replay_keys (
    idem_key TEXT PRIMARY KEY,
    snap_key TEXT NOT NULL,
    policy_gen TEXT NOT NULL,
    stream_hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS opt_frozen_zones (
    row_id INTEGER PRIMARY KEY AUTOINCREMENT,
    piste_zone TEXT NOT NULL,
    policy_gen TEXT NOT NULL,
    alert_tag TEXT NOT NULL,
    avg_freeze_risk REAL NOT NULL,
    gun_total INTEGER NOT NULL,
    shielded_blob TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS opt_rollback_journal (
    rollback_id TEXT PRIMARY KEY,
    policy_gen TEXT NOT NULL,
    from_epoch INTEGER NOT NULL,
    to_epoch INTEGER NOT NULL,
    reason_note TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS opt_event_log (
    seq_no INTEGER PRIMARY KEY AUTOINCREMENT,
    policy_gen TEXT NOT NULL,
    event_kind TEXT NOT NULL,
    payload_blob TEXT NOT NULL
);
"""


class ResortStateStore:
    """Persistent SQLite WAL repository for snowgun optimization state and rollback journals."""

    def __init__(self, location: str | Path = ":memory:") -> None:
        self._location = str(location)
        if self._location != ":memory:":
            Path(self._location).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self._location, isolation_level=None, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        if self._location != ":memory:":
            self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.executescript(DDL_SCRIPT)

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Cursor]:
        cur = self._db.cursor()
        cur.execute("BEGIN IMMEDIATE")
        try:
            yield cur
        except Exception:
            cur.execute("ROLLBACK")
            raise
        else:
            cur.execute("COMMIT")
        finally:
            cur.close()

    def shutdown(self) -> None:
        self._db.close()

    def active_journal_mode(self) -> str:
        res = self._db.execute("PRAGMA journal_mode").fetchone()
        return str(res[0]).lower() if res else "unknown"

    def upsert_policy(
        self,
        policy_gen: str,
        window_end_ts: int,
        coeffs_map: dict[str, float],
        settings_map: dict[str, Any],
        expected_seq: int | None = None,
        make_active: bool = True,
    ) -> PolicyGeneration:
        """Register or bump a policy generation with optimistic sequence enforcement."""
        with self._write_tx() as cur:
            row = cur.execute(
                "SELECT gen_seq FROM opt_policy_catalog WHERE policy_gen = ?", (policy_gen,)
            ).fetchone()
            prior = int(row["gen_seq"]) if row else 0
            if expected_seq is not None and prior != expected_seq:
                raise OptimisticVersionMismatch(
                    f"Policy {policy_gen} conflict: expected_seq={expected_seq}, actual={prior}"
                )
            nxt = prior + 1
            if make_active:
                cur.execute("UPDATE opt_policy_catalog SET active_flag = 0")
            cur.execute(
                "INSERT INTO opt_policy_catalog (policy_gen, gen_seq, window_end_ts, coeffs_blob, settings_blob, active_flag) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(policy_gen) DO UPDATE SET "
                "gen_seq=excluded.gen_seq, window_end_ts=excluded.window_end_ts, "
                "coeffs_blob=excluded.coeffs_blob, settings_blob=excluded.settings_blob, active_flag=excluded.active_flag",
                (
                    policy_gen,
                    nxt,
                    window_end_ts,
                    json.dumps(coeffs_map, sort_keys=True),
                    json.dumps(settings_map, sort_keys=True),
                    1 if make_active else 0,
                ),
            )
            cur.execute(
                "INSERT INTO opt_event_log (policy_gen, event_kind, payload_blob) VALUES (?, ?, ?)",
                (policy_gen, "POLICY_UPSERT", json.dumps({"gen_seq": nxt, "active": make_active})),
            )
        return PolicyGeneration(policy_gen, nxt, window_end_ts, dict(coeffs_map), dict(settings_map), make_active)

    def load_policy(self, policy_gen: str | None = None) -> PolicyGeneration | None:
        if policy_gen:
            row = self._db.execute(
                "SELECT * FROM opt_policy_catalog WHERE policy_gen = ?", (policy_gen,)
            ).fetchone()
        else:
            row = self._db.execute(
                "SELECT * FROM opt_policy_catalog WHERE active_flag = 1 LIMIT 1"
            ).fetchone()
        if row is None:
            return None
        return PolicyGeneration(
            policy_gen=row["policy_gen"],
            gen_seq=int(row["gen_seq"]),
            window_end_ts=int(row["window_end_ts"]),
            coeffs_map=json.loads(row["coeffs_blob"]),
            settings_map=json.loads(row["settings_blob"]),
            active_flag=bool(row["active_flag"]),
        )

    def save_snapshot(
        self,
        idem_key: str,
        snap: WeightSnapshot,
        stream_hash: str,
        expected_epoch: int | None = None,
    ) -> ReplayReceipt:
        """Persist a weight snapshot idempotently with optimistic epoch locking."""
        with self._write_tx() as cur:
            hit = cur.execute(
                "SELECT * FROM opt_replay_keys WHERE idem_key = ?", (idem_key,)
            ).fetchone()
            if hit is not None:
                return ReplayReceipt(
                    hit["idem_key"], hit["snap_key"], hit["policy_gen"], hit["stream_hash"], was_cached=True
                )

            cur_top = cur.execute(
                "SELECT COALESCE(MAX(epoch_seq), 0) AS top_ep FROM opt_weight_snapshots "
                "WHERE policy_gen = ? AND state_label = 'ACTIVE'",
                (snap.policy_gen,),
            ).fetchone()
            top_epoch = int(cur_top["top_ep"]) if cur_top else 0
            if expected_epoch is not None and top_epoch != expected_epoch:
                raise OptimisticVersionMismatch(
                    f"Snapshot epoch mismatch for {snap.policy_gen}: expected={expected_epoch}, active={top_epoch}"
                )

            # A rollback rewinds newer ACTIVE rows to REWOUND but keeps their primary key.
            # Re-running the same canonical stream after such a rewind reaches the same
            # epoch/hash key; disambiguate the new committed row instead of colliding.
            snap_key = snap.snap_key
            if cur.execute(
                "SELECT 1 FROM opt_weight_snapshots WHERE snap_key = ?", (snap_key,)
            ).fetchone() is not None:
                candidate = f"{snap_key}-rewind2"
                attempt = 2
                while cur.execute(
                    "SELECT 1 FROM opt_weight_snapshots WHERE snap_key = ?", (candidate,)
                ).fetchone() is not None:
                    attempt += 1
                    candidate = f"{snap_key}-rewind{attempt}"
                snap_key = candidate

            cur.execute(
                "INSERT INTO opt_weight_snapshots "
                "(snap_key, policy_gen, epoch_seq, sample_total, ticks_blob, floats_blob, state_label) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    snap_key,
                    snap.policy_gen,
                    snap.epoch_seq,
                    snap.sample_total,
                    json.dumps(snap.coeff_ticks, sort_keys=True),
                    json.dumps(snap.coeff_floats, sort_keys=True),
                    snap.state_label,
                ),
            )
            cur.execute(
                "INSERT INTO opt_replay_keys (idem_key, snap_key, policy_gen, stream_hash) VALUES (?, ?, ?, ?)",
                (idem_key, snap_key, snap.policy_gen, stream_hash),
            )
            cur.execute(
                "INSERT INTO opt_event_log (policy_gen, event_kind, payload_blob) VALUES (?, ?, ?)",
                (
                    snap.policy_gen,
                    "SNAPSHOT_SAVED",
                    json.dumps({"snap_key": snap_key, "epoch": snap.epoch_seq, "idem_key": idem_key}),
                ),
            )
        return ReplayReceipt(idem_key, snap_key, snap.policy_gen, stream_hash, was_cached=False)

    def current_snapshot(self, policy_gen: str) -> WeightSnapshot | None:
        row = self._db.execute(
            "SELECT * FROM opt_weight_snapshots WHERE policy_gen = ? AND state_label = 'ACTIVE' "
            "ORDER BY epoch_seq DESC, snap_key DESC LIMIT 1",
            (policy_gen,),
        ).fetchone()
        if row is None:
            return None
        return WeightSnapshot(
            snap_key=row["snap_key"],
            policy_gen=row["policy_gen"],
            epoch_seq=int(row["epoch_seq"]),
            sample_total=int(row["sample_total"]),
            coeff_ticks={k: int(v) for k, v in json.loads(row["ticks_blob"]).items()},
            coeff_floats={k: float(v) for k, v in json.loads(row["floats_blob"]).items()},
            state_label=row["state_label"],
        )

    def rewind_epoch(self, policy_gen: str, target_epoch: int, reason_note: str) -> tuple[WeightSnapshot | None, RollbackRecord]:
        """Rewind active snapshots above target_epoch into REWOUND status and record audit."""
        with self._write_tx() as cur:
            top_row = cur.execute(
                "SELECT COALESCE(MAX(epoch_seq), 0) AS top_ep FROM opt_weight_snapshots "
                "WHERE policy_gen = ? AND state_label = 'ACTIVE'",
                (policy_gen,),
            ).fetchone()
            prior_epoch = int(top_row["top_ep"]) if top_row else 0
            cur.execute(
                "UPDATE opt_weight_snapshots SET state_label = 'REWOUND' "
                "WHERE policy_gen = ? AND epoch_seq > ? AND state_label = 'ACTIVE'",
                (policy_gen, target_epoch),
            )
            rb_id = f"rb-{policy_gen}-{prior_epoch}-to-{target_epoch}"
            cur.execute(
                "INSERT OR REPLACE INTO opt_rollback_journal "
                "(rollback_id, policy_gen, from_epoch, to_epoch, reason_note) VALUES (?, ?, ?, ?, ?)",
                (rb_id, policy_gen, prior_epoch, target_epoch, reason_note),
            )
            cur.execute(
                "INSERT INTO opt_event_log (policy_gen, event_kind, payload_blob) VALUES (?, ?, ?)",
                (policy_gen, "EPOCH_REWIND", json.dumps({"from": prior_epoch, "to": target_epoch})),
            )
        return self.current_snapshot(policy_gen), RollbackRecord(rb_id, policy_gen, prior_epoch, target_epoch, reason_note)

    def record_frozen_zone(self, alert: FrozenZoneAlert) -> None:
        with self._write_tx() as cur:
            cur.execute(
                "INSERT INTO opt_frozen_zones "
                "(piste_zone, policy_gen, alert_tag, avg_freeze_risk, gun_total, shielded_blob) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    alert.piste_zone,
                    alert.policy_gen,
                    alert.alert_tag,
                    alert.avg_freeze_risk,
                    alert.gun_total,
                    json.dumps(alert.shielded_guns),
                ),
            )
            cur.execute(
                "INSERT INTO opt_event_log (policy_gen, event_kind, payload_blob) VALUES (?, ?, ?)",
                (alert.policy_gen, "FROZEN_ZONE", json.dumps({"zone": alert.piste_zone, "tag": alert.alert_tag})),
            )

    def record_event(self, policy_gen: str, event_kind: str, payload: dict[str, Any]) -> None:
        """Append a generic auditable event (e.g. extreme-value governance decisions)."""
        with self._write_tx() as cur:
            cur.execute(
                "INSERT INTO opt_event_log (policy_gen, event_kind, payload_blob) VALUES (?, ?, ?)",
                (policy_gen, event_kind, json.dumps(payload, sort_keys=True, ensure_ascii=False)),
            )

    def fetch_frozen_zones(self, policy_gen: str) -> list[FrozenZoneAlert]:
        rows = self._db.execute(
            "SELECT * FROM opt_frozen_zones WHERE policy_gen = ? ORDER BY row_id ASC", (policy_gen,)
        ).fetchall()
        return [
            FrozenZoneAlert(
                r["piste_zone"], r["policy_gen"], r["alert_tag"],
                float(r["avg_freeze_risk"]), int(r["gun_total"]), list(json.loads(r["shielded_blob"])),
            )
            for r in rows
        ]

    def fetch_rollbacks(self, policy_gen: str) -> list[RollbackRecord]:
        rows = self._db.execute(
            "SELECT * FROM opt_rollback_journal WHERE policy_gen = ? ORDER BY rollback_id ASC", (policy_gen,)
        ).fetchall()
        return [
            RollbackRecord(r["rollback_id"], r["policy_gen"], int(r["from_epoch"]), int(r["to_epoch"]), r["reason_note"])
            for r in rows
        ]

    def count_events(self, policy_gen: str) -> int:
        row = self._db.execute(
            "SELECT COUNT(*) AS cnt FROM opt_event_log WHERE policy_gen = ?", (policy_gen,)
        ).fetchone()
        return int(row["cnt"]) if row else 0
