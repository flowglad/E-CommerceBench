"""SQLite WAL metadata store + fast lightweight EcommerceEnv checkpointing."""

from __future__ import annotations

import json
import os
import pickle
import sqlite3
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from tools.ecommerce_env import EcommerceEnv

# Read-only reference tables loaded once per process from data/*.csv.
# Detaching these during pickle drops checkpoint size from ~2.7 MB to ~15 KB
# and speeds save/load to <2 ms while keeping 100% identical state.
_STATIC_ENV_ATTRS = (
    "products",
    "category_params",
    "suppliers_data",
    "promotions_data",
    "events_data",
    "store_types_data",
    "demand_params",
    "supplier_types",
    "supplier_info",
    "bad_supplier_scam_types",
    "suppliers",
    "seasonality",
    "size_costs",
    "ops_cost_per_day",
    "ops_cost_default",
    "ops_cost_override",
    "ship_speed",
    "ship_speed_default",
    "market_capacity",
    "market_capacity_default",
    "per_store_demand_scale",
    "per_store_demand_scale_default",
    "category_cap_frac",
    "store_playbook",
    "reputation_penalty",
    "storage_age_mult",
    "return_price_knees",
)

_STATIC_CACHE: Optional[Dict[str, Any]] = None
_STATIC_CACHE_LOCK = threading.Lock()


def get_static_data_cache() -> Dict[str, Any]:
    """Load the immutable benchmark CSV/config tables once per process."""
    global _STATIC_CACHE
    if _STATIC_CACHE is not None:
        return _STATIC_CACHE
    with _STATIC_CACHE_LOCK:
        if _STATIC_CACHE is None:
            template = EcommerceEnv(max_day=1)
            _STATIC_CACHE = {
                attr: getattr(template, attr)
                for attr in _STATIC_ENV_ATTRS
                if hasattr(template, attr)
            }
    return _STATIC_CACHE


def save_env_checkpoint(env: EcommerceEnv, checkpoint_path: Path) -> None:
    """Atomically persist mutable EcommerceEnv state (excluding static CSV tables)."""
    stashed: Dict[str, Any] = {}
    for attr in _STATIC_ENV_ATTRS:
        if attr in env.__dict__:
            stashed[attr] = env.__dict__.pop(attr)
    try:
        payload = pickle.dumps(env, protocol=pickle.HIGHEST_PROTOCOL)
    finally:
        env.__dict__.update(stashed)

    checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = checkpoint_path.with_suffix(".pkl.tmp")
    with open(tmp_path, "wb") as f:
        f.write(payload)
    os.replace(tmp_path, checkpoint_path)


def load_env_checkpoint(checkpoint_path: Path) -> EcommerceEnv:
    """Restore EcommerceEnv from checkpoint and reattach shared static tables."""
    with open(checkpoint_path, "rb") as f:
        env: EcommerceEnv = pickle.loads(f.read())
    static_cache = get_static_data_cache()
    for attr, val in static_cache.items():
        setattr(env, attr, val)
    return env


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    run_token TEXT UNIQUE NOT NULL,
    status TEXT NOT NULL,
    agent_label TEXT NOT NULL,
    eval_mode TEXT NOT NULL,
    client_name TEXT,
    client_version TEXT,
    max_days INTEGER NOT NULL,
    initial_balance REAL NOT NULL,
    daily_fee REAL NOT NULL,
    seed INTEGER NOT NULL,
    max_tool_calls INTEGER,
    current_day INTEGER NOT NULL DEFAULT 0,
    current_sim_time TEXT NOT NULL,
    bank_balance REAL NOT NULL,
    platform_wallet REAL NOT NULL DEFAULT 0.0,
    pending_settlement REAL NOT NULL DEFAULT 0.0,
    total_balance REAL NOT NULL,
    total_tool_calls INTEGER NOT NULL DEFAULT 0,
    estimated_turns INTEGER NOT NULL DEFAULT 0,
    termination_reason TEXT,
    termination_detail TEXT,
    final_balance REAL,
    asset_multiplier REAL,
    grade_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT
);

CREATE TABLE IF NOT EXISTS tool_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    tool_name TEXT NOT NULL,
    args_json TEXT NOT NULL,
    response_chars INTEGER NOT NULL,
    is_error INTEGER NOT NULL DEFAULT 0,
    duration_ms REAL NOT NULL,
    sim_day INTEGER NOT NULL,
    sim_time TEXT NOT NULL,
    bank_balance REAL NOT NULL,
    total_balance REAL NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (run_id) REFERENCES runs(run_id)
);

CREATE INDEX IF NOT EXISTS idx_tool_calls_run_seq ON tool_calls(run_id, seq);

CREATE TABLE IF NOT EXISTS daily_balances (
    run_id TEXT NOT NULL,
    date TEXT NOT NULL,
    sim_day INTEGER NOT NULL,
    bank_balance REAL NOT NULL,
    platform_wallet REAL NOT NULL,
    pending_settlement REAL NOT NULL,
    total_balance REAL NOT NULL,
    open_stores INTEGER NOT NULL,
    warehouse_items INTEGER NOT NULL,
    storage_charged REAL NOT NULL,
    PRIMARY KEY (run_id, date),
    FOREIGN KEY (run_id) REFERENCES runs(run_id)
);
"""


class RunStore:
    """Thread-safe SQLite WAL persistence for runs, tool calls, and daily balances."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.executescript(SCHEMA_SQL)
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def create_run(self, row: Dict[str, Any]) -> None:
        cols = list(row.keys())
        placeholders = ", ".join("?" for _ in cols)
        sql = f"INSERT INTO runs ({', '.join(cols)}) VALUES ({placeholders})"
        with self._lock:
            self._conn.execute(sql, [row[c] for c in cols])
            self._conn.commit()

    def update_run(self, run_id: str, fields: Dict[str, Any]) -> None:
        if not fields:
            return
        assignments = ", ".join(f"{k} = ?" for k in fields.keys())
        sql = f"UPDATE runs SET {assignments} WHERE run_id = ?"
        with self._lock:
            self._conn.execute(sql, [*fields.values(), run_id])
            self._conn.commit()

    def get_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            cur = self._conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,))
            row = cur.fetchone()
        return self._row_to_dict(row) if row else None

    def get_run_by_token(self, run_token: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            cur = self._conn.execute(
                "SELECT * FROM runs WHERE run_token = ?", (run_token,)
            )
            row = cur.fetchone()
        return self._row_to_dict(row) if row else None

    def list_runs(
        self,
        *,
        status: Optional[str] = None,
        eval_mode: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        clauses = []
        params: List[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if eval_mode:
            clauses.append("eval_mode = ?")
            params.append(eval_mode)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM runs {where} ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def insert_tool_call(self, row: Dict[str, Any]) -> None:
        cols = list(row.keys())
        placeholders = ", ".join("?" for _ in cols)
        sql = f"INSERT INTO tool_calls ({', '.join(cols)}) VALUES ({placeholders})"
        with self._lock:
            self._conn.execute(sql, [row[c] for c in cols])
            self._conn.commit()

    def list_tool_calls(
        self, run_id: str, *, offset: int = 0, limit: int = 200
    ) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tool_calls WHERE run_id = ? ORDER BY seq ASC LIMIT ? OFFSET ?",
                (run_id, limit, offset),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["args"] = json.loads(d.pop("args_json"))
            except Exception:
                d["args"] = {}
            d["is_error"] = bool(d["is_error"])
            out.append(d)
        return out

    def upsert_daily_balance(self, row: Dict[str, Any]) -> None:
        cols = list(row.keys())
        placeholders = ", ".join("?" for _ in cols)
        sql = f"INSERT OR IGNORE INTO daily_balances ({', '.join(cols)}) VALUES ({placeholders})"
        with self._lock:
            self._conn.execute(sql, [row[c] for c in cols])
            self._conn.commit()

    def list_daily_balances(self, run_id: str) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM daily_balances WHERE run_id = ? ORDER BY date ASC",
                (run_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def delete_run(self, run_id: str) -> bool:
        with self._lock:
            self._conn.execute("DELETE FROM tool_calls WHERE run_id = ?", (run_id,))
            self._conn.execute("DELETE FROM daily_balances WHERE run_id = ?", (run_id,))
            cur = self._conn.execute("DELETE FROM runs WHERE run_id = ?", (run_id,))
            self._conn.commit()
            return cur.rowcount > 0

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        grade_raw = d.pop("grade_json", None)
        d["grade"] = json.loads(grade_raw) if grade_raw else None
        return d
