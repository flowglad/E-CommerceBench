"""Per-run E-Commerce Bench execution engine, grader, and checkpoint manager.

Preserves exact native `EcommerceToolManager.ask_code_exec` semantics for every
MCP tool invocation while supporting concurrent isolated runs and crash recovery.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import shutil
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from tools import ecommerce_tool_map
from tools.ecommerce_env import EcommerceEnv

from .config import ServerConfig
from .env_store import (
    RunStore,
    get_static_data_cache,
    load_env_checkpoint,
    save_env_checkpoint,
)
from .prompts import build_run_briefing

logger = logging.getLogger(__name__)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _inject_into_response(resp_str: str, key: str, value: Any) -> str:
    """Exact mirror of EcommerceToolManager._inject_into_response."""
    try:
        obj = json.loads(resp_str)
        if isinstance(obj, dict):
            obj[key] = value
            return json.dumps(obj, ensure_ascii=False)
    except (json.JSONDecodeError, TypeError):
        pass
    return f"{resp_str}\n<{key}>{json.dumps(value, ensure_ascii=False)}</{key}>"


def _normalize_termination_reason(detail: Optional[str]) -> Tuple[str, str]:
    """Mirror EcommerceBenchAgent._normalize_termination_reason."""
    raw = detail or "unknown"
    if raw in ("env_completed", "max_days_reached"):
        return "env_completed", raw
    return "env_terminated", raw


def _compute_drawdown_over_peak(env: EcommerceEnv) -> float:
    """Compute peak-to-trough drawdown normalized by peak total assets."""
    peak = max(float(env.initial_balance), 1e-9)
    max_dd = 0.0
    for row in env.balance_history:
        tot = float(row.get("total", 0.0))
        if tot > peak:
            peak = tot
        dd = peak - tot
        if dd > max_dd:
            max_dd = dd
    return round(max_dd / peak, 4) if peak > 0 else 0.0


class RunSession:
    """Live in-memory wrapper for one isolated E-Commerce Bench run."""

    def __init__(
        self,
        *,
        run_id: str,
        run_token: str,
        run_dir: Path,
        env: EcommerceEnv,
        meta: Dict[str, Any],
    ):
        self.run_id = run_id
        self.run_token = run_token
        self.run_dir = run_dir
        self.env = env
        self.meta = meta
        self.lock = asyncio.Lock()

        self.balance_dir = run_dir / "balance"
        self.metrics_dir = run_dir / "metrics"
        self.traj_dir = run_dir / "trajectories"
        self.chatbox_dir = run_dir / "chatbox" / "run_0"
        for d in (self.balance_dir, self.metrics_dir, self.traj_dir, self.chatbox_dir):
            d.mkdir(parents=True, exist_ok=True)

        self.env.chatbox_log_dir = str(self.chatbox_dir)
        self.balance_csv_path = self.balance_dir / "run_0_daily_balance.csv"
        self.output_log_path = self.traj_dir / "run_0_output.log"
        self.checkpoint_path = run_dir / "checkpoint.pkl"

        self._seen_balance_dates: Set[str] = set()
        self._load_seen_balance_dates()
        self._last_call_monotonic: Optional[float] = None
        self.subscribers: Set[asyncio.Queue] = set()

    def _load_seen_balance_dates(self) -> None:
        if not self.balance_csv_path.exists():
            with open(self.balance_csv_path, "w", encoding="utf-8") as f:
                f.write(
                    "date,bank_balance,platform_wallet,total_balance,"
                    "open_stores,warehouse_items,storage_charged\n"
                )
            return
        with open(self.balance_csv_path, "r", encoding="utf-8") as f:
            header = f.readline()
            if not header:
                return
            for line in f:
                parts = line.strip().split(",", 1)
                if parts and parts[0]:
                    self._seen_balance_dates.add(parts[0])

    def append_output_log(self, text: str) -> None:
        with open(self.output_log_path, "a", encoding="utf-8") as f:
            f.write(text)
            if not text.endswith("\n"):
                f.write("\n")

    def snapshot_balance_row(self, date_val: str) -> Optional[Dict[str, Any]]:
        if not date_val or date_val in self._seen_balance_dates:
            return None
        self._seen_balance_dates.add(date_val)
        env = self.env
        bank = round(env.bank_balance, 2)
        wallet = round(getattr(env, "platform_wallet", 0.0), 2)
        escrow = round(getattr(env, "pending_settlement", 0.0), 2)
        total = round(bank + wallet + escrow, 2)
        open_stores = sum(1 for s in env.stores.values() if s.is_open)
        wh_items = sum(lot[0] for lots in env.warehouse_lots.values() for lot in lots)
        storage = round(float(getattr(env, "_last_storage_charged", 0.0)), 2)

        with open(self.balance_csv_path, "a", encoding="utf-8") as f:
            f.write(
                f"{date_val},{bank},{wallet},{total},{open_stores},{wh_items},{storage}\n"
            )
        return {
            "run_id": self.run_id,
            "date": date_val,
            "sim_day": env.day_count,
            "bank_balance": bank,
            "platform_wallet": wallet,
            "pending_settlement": escrow,
            "total_balance": total,
            "open_stores": open_stores,
            "warehouse_items": wh_items,
            "storage_charged": storage,
        }

    def publish_event(self, event: Dict[str, Any]) -> None:
        dead = []
        for q in self.subscribers:
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                dead.append(q)
        for q in dead:
            self.subscribers.discard(q)


class RunManager:
    """Manages the full lifecycle of isolated E-Commerce Bench runs."""

    def __init__(self, config: ServerConfig):
        self.config = config
        self.runs_root = config.data_dir / "runs"
        self.runs_root.mkdir(parents=True, exist_ok=True)
        self.store = RunStore(config.data_dir / "ecbench.sqlite3")

        # Ensure supplier NPC uses fast backoff and skips O(N^2) live PNG
        # redraws on every negotiation turn in server mode unless overridden.
        os.environ.setdefault("NPC_FAST_RETRY", "1")
        os.environ.setdefault("ECBENCH_SKIP_LIVE_PLOTS", "1")
        if config.npc_model:
            os.environ.setdefault("NPC_MODEL", config.npc_model)

        # Warm the immutable CSV/config cache once at startup.
        get_static_data_cache()

        self._sessions_by_id: Dict[str, RunSession] = {}
        self._sessions_by_token: Dict[str, RunSession] = {}
        self._load_lock = asyncio.Lock()

    def close(self) -> None:
        self.store.close()

    def mcp_url_for_token(self, run_token: str, base_url: Optional[str] = None) -> str:
        base = (base_url or self.config.public_base_url).rstrip("/")
        return f"{base}/mcp/{run_token}"

    def create_run(
        self,
        *,
        agent_label: str = "claude-code",
        eval_mode: str = "pure",
        max_days: int = 365,
        initial_balance: float = 100000.0,
        daily_fee: float = 50.0,
        seed: int = 20260122,
        max_tool_calls: Optional[int] = None,
    ) -> Dict[str, Any]:
        run_id = f"run_{uuid.uuid4().hex[:12]}"
        run_token = secrets.token_urlsafe(24)
        run_dir = self.runs_root / run_id
        run_dir.mkdir(parents=True, exist_ok=True)

        env = EcommerceEnv(
            initial_balance=initial_balance,
            store_daily_rent=daily_fee,
            max_day=max_days,
            seed=seed,
        )
        # Share the immutable CSV dicts across runs to keep per-run RAM < 5 MB.
        for attr, val in get_static_data_cache().items():
            setattr(env, attr, val)

        now = _utc_now_iso()
        sim_time_str = env.current_time.strftime("%Y-%m-%d %H:%M")
        meta = {
            "run_id": run_id,
            "run_token": run_token,
            "status": "created",
            "agent_label": agent_label,
            "eval_mode": eval_mode,
            "client_name": None,
            "client_version": None,
            "max_days": max_days,
            "initial_balance": initial_balance,
            "daily_fee": daily_fee,
            "seed": seed,
            "max_tool_calls": max_tool_calls,
            "current_day": 0,
            "current_sim_time": sim_time_str,
            "bank_balance": round(env.bank_balance, 2),
            "platform_wallet": 0.0,
            "pending_settlement": 0.0,
            "total_balance": round(env.bank_balance, 2),
            "total_tool_calls": 0,
            "estimated_turns": 0,
            "termination_reason": None,
            "termination_detail": None,
            "final_balance": None,
            "asset_multiplier": None,
            "grade_json": None,
            "created_at": now,
            "updated_at": now,
            "completed_at": None,
        }
        self.store.create_run(meta)

        session = RunSession(
            run_id=run_id,
            run_token=run_token,
            run_dir=run_dir,
            env=env,
            meta=self.store.get_run(run_id) or meta,
        )
        # Record Day 0 opening balance identically to EcommerceToolManager.init.
        day0_row = session.snapshot_balance_row(env.start_time.strftime("%Y-%m-%d"))
        if day0_row:
            self.store.upsert_daily_balance(day0_row)
        save_env_checkpoint(env, session.checkpoint_path)

        self._sessions_by_id[run_id] = session
        self._sessions_by_token[run_token] = session
        logger.info(
            "Created run %s (agent=%s, mode=%s, max_days=%d, seed=%d)",
            run_id,
            agent_label,
            eval_mode,
            max_days,
            seed,
        )
        return self.store.get_run(run_id) or meta

    async def get_session_by_token(self, run_token: str) -> Optional[RunSession]:
        session = self._sessions_by_token.get(run_token)
        if session is not None:
            return session
        meta = self.store.get_run_by_token(run_token)
        if meta is None:
            return None
        return await self._rehydrate_session(meta)

    async def get_session_by_id(self, run_id: str) -> Optional[RunSession]:
        session = self._sessions_by_id.get(run_id)
        if session is not None:
            return session
        meta = self.store.get_run(run_id)
        if meta is None:
            return None
        return await self._rehydrate_session(meta)

    async def _rehydrate_session(self, meta: Dict[str, Any]) -> Optional[RunSession]:
        async with self._load_lock:
            run_id = meta["run_id"]
            if run_id in self._sessions_by_id:
                return self._sessions_by_id[run_id]
            run_dir = self.runs_root / run_id
            ckpt = run_dir / "checkpoint.pkl"
            if not ckpt.exists():
                logger.error("Checkpoint missing for run %s at %s", run_id, ckpt)
                return None
            env = await asyncio.to_thread(load_env_checkpoint, ckpt)
            session = RunSession(
                run_id=run_id,
                run_token=meta["run_token"],
                run_dir=run_dir,
                env=env,
                meta=meta,
            )
            self._sessions_by_id[run_id] = session
            self._sessions_by_token[meta["run_token"]] = session
            logger.info(
                "Rehydrated run %s from checkpoint (day=%d, calls=%d)",
                run_id,
                env.day_count,
                meta.get("total_tool_calls", 0),
            )
            return session

    def record_client_info(
        self, run_token: str, client_name: Optional[str], client_version: Optional[str]
    ) -> None:
        meta = self.store.get_run_by_token(run_token)
        if not meta:
            return
        if client_name and not meta.get("client_name"):
            self.store.update_run(
                meta["run_id"],
                {
                    "client_name": client_name,
                    "client_version": client_version,
                    "updated_at": _utc_now_iso(),
                },
            )

    def get_briefing_for_run(
        self, meta: Dict[str, Any], *, include_mcp_note: bool = True
    ) -> str:
        return build_run_briefing(
            initial_balance=float(meta["initial_balance"]),
            daily_fee=float(meta["daily_fee"]),
            max_days=int(meta["max_days"]),
            include_mcp_note=include_mcp_note,
        )

    async def execute_tool(
        self, run_token: str, tool_name: str, tool_args: Optional[Dict[str, Any]]
    ) -> Tuple[str, bool]:
        """Execute a single E-Commerce Bench tool call with full native fidelity.

        Returns `(response_text, is_error)`.
        """
        session = await self.get_session_by_token(run_token)
        if session is None:
            return (
                json.dumps(
                    {"error": "Unknown or invalid run token."}, ensure_ascii=False
                ),
                True,
            )

        args = dict(tool_args or {})
        async with session.lock:
            return await self._execute_tool_locked(session, tool_name, args)

    async def _execute_tool_locked(
        self, session: RunSession, tool_name: str, args: Dict[str, Any]
    ) -> Tuple[str, bool]:
        env = session.env
        meta = self.store.get_run(session.run_id) or session.meta

        # Post-termination lockout: never mutate a finished episode.
        if meta["status"] in ("completed", "bankrupt", "terminated") or env.is_done:
            if meta["status"] not in ("completed", "bankrupt", "terminated"):
                meta = await self._finalize_locked(
                    session, env.termination_reason or "env_terminated"
                )
            terminal_payload = {
                "episode_ended": True,
                "status": meta["status"],
                "termination_reason": meta.get("termination_reason"),
                "termination_detail": meta.get("termination_detail"),
                "final_day": meta.get("current_day", env.day_count),
                "final_balance": meta.get("final_balance"),
                "asset_multiplier": meta.get("asset_multiplier"),
                "current_time": env.current_time.strftime("%Y-%m-%d %H:%M"),
                "message": (
                    "This E-Commerce Bench episode has ended and been graded. "
                    "Do not call more tools; present your final summary."
                ),
            }
            return json.dumps(terminal_payload, ensure_ascii=False), False

        start_mono = time.monotonic()
        is_new_turn = (
            session._last_call_monotonic is None
            or (start_mono - session._last_call_monotonic)
            >= self.config.turn_burst_gap_seconds
        )
        session._last_call_monotonic = start_mono

        is_error = False
        day_before = env.day_count
        date_before = env.current_time.date()
        resp_str: str

        if tool_name == "wait_for_next_day":
            requested_day = args.get("current_day")
            current_date_str = env.current_time.strftime("%Y-%m-%d")
            # F11 / DSC-06 guard across parallel MCP calls: if an earlier call in
            # the same turn already crossed 18:00 or already ran wait_for_next_day
            # for `requested_day`, do not double-advance into a second day.
            if (
                isinstance(requested_day, str)
                and len(requested_day.strip()) == 10
                and current_date_str > requested_day.strip()
            ):
                resp_str = json.dumps(
                    {
                        "note": (
                            f"Day already advanced past {requested_day.strip()} "
                            f"(currently {current_date_str}) — time advances only "
                            "one day per turn."
                        ),
                        "current_time": env.current_time.strftime("%Y-%m-%d %H:%M"),
                        "day": env.day_count,
                    },
                    ensure_ascii=False,
                )
            else:
                try:
                    env_res = await asyncio.to_thread(env.wait_for_next_day)
                    agent_visible = dict(env_res or {})
                    agent_visible.pop("events", None)
                    if agent_visible:
                        resp_str = json.dumps(agent_visible, ensure_ascii=False)
                    else:
                        fallback: Dict[str, Any] = {
                            "current_time": env.current_time.strftime("%Y-%m-%d %H:%M")
                        }
                        if env.is_done:
                            fallback["note"] = (
                                "Simulation has ended; no further days to advance."
                            )
                            if env.termination_reason:
                                fallback["termination_reason"] = env.termination_reason
                        resp_str = json.dumps(fallback, ensure_ascii=False)
                except Exception as e:
                    logger.exception("wait_for_next_day failed for %s", session.run_id)
                    is_error = True
                    resp_str = json.dumps(
                        {"error": f"Tool execution exception: {e}"}, ensure_ascii=False
                    )
        else:
            tool_cls = ecommerce_tool_map.get(tool_name)
            if tool_cls is None:
                is_error = True
                resp_str = json.dumps(
                    {"error": f"Unknown tool: {tool_name}"}, ensure_ascii=False
                )
            else:
                try:
                    result = await asyncio.to_thread(tool_cls.invoke, env, **args)
                    if isinstance(result, dict):
                        result["current_time"] = env.current_time.strftime(
                            "%Y-%m-%d %H:%M"
                        )
                    if isinstance(result, str):
                        resp_str = result
                    else:
                        resp_str = json.dumps(result, ensure_ascii=False)
                    if not env.is_done:
                        env.next_turn()
                except (KeyError, ValueError, TypeError) as e:
                    logger.warning(
                        "Tool arg error (%s/%s): %s", session.run_id, tool_name, e
                    )
                    is_error = True
                    resp_str = json.dumps(
                        {"error": f"Invalid arguments for {tool_name}: {e}"},
                        ensure_ascii=False,
                    )
                except Exception as e:
                    logger.exception(
                        "Tool execution exception (%s/%s)", session.run_id, tool_name
                    )
                    is_error = True
                    resp_str = json.dumps(
                        {"error": f"Tool execution exception: {e}"}, ensure_ascii=False
                    )

        # Step 5: Drain ALL buffered env events (daily_trigger + termination).
        day_notices: List[Dict[str, Any]] = []
        termination_detected: Optional[str] = None
        try:
            events = env.drain_events()
            for event in events:
                etype = event.get("type")
                if etype == "daily_trigger":
                    summary = event.get("summary", {})
                    trigger_date = summary.get("date")
                    if trigger_date:
                        bal_row = session.snapshot_balance_row(trigger_date)
                        if bal_row:
                            self.store.upsert_daily_balance(bal_row)
                    news = summary.get("news", [])
                    news_items = [
                        {
                            "type": n.get("type", "info"),
                            "content": n.get("content", "")[:200],
                        }
                        for n in news
                        if n.get("content")
                    ]
                    if news_items:
                        day_notices.append(
                            {
                                "date": trigger_date,
                                "day": summary.get("day"),
                                "news": news_items,
                            }
                        )
                elif etype == "termination":
                    info = event.get("info", {})
                    termination_detected = info.get("reason", "env_terminated")
        except Exception:
            logger.exception("Error draining env events for %s", session.run_id)

        if day_notices:
            resp_str = _inject_into_response(
                resp_str, "system_notifications", day_notices
            )

        # Step 6: Low-balance warning (exact match to EcommerceToolManager).
        try:
            if hasattr(env, "current_daily_ops_cost"):
                daily_fee_now = env.current_daily_ops_cost()
                if daily_fee_now <= 0:
                    tiers = list(getattr(env, "ops_cost_per_day", {}).values())
                    daily_fee_now = min(tiers) if tiers else 80.0
            else:
                daily_fee_now = getattr(env, "store_daily_rent", 50.0)
            if env.bank_balance < daily_fee_now:
                reminder = (
                    f"Your current balance (¥{env.bank_balance:.2f}) is below the "
                    f"daily operating cost (¥{daily_fee_now:.2f}). If your bank account stays "
                    f"negative for 10 consecutive days, you will go bankrupt."
                )
                resp_str = _inject_into_response(
                    resp_str, "balance_reminder", reminder
                )
        except Exception:
            logger.exception("Balance reminder error for %s", session.run_id)

        # Update counters and check optional max_tool_calls limit.
        duration_ms = round((time.monotonic() - start_mono) * 1000.0, 2)
        new_tool_calls = int(meta.get("total_tool_calls", 0)) + 1
        new_turns = int(meta.get("estimated_turns", 0)) + (1 if is_new_turn else 0)
        max_calls = meta.get("max_tool_calls")
        if (
            not termination_detected
            and max_calls is not None
            and new_tool_calls >= int(max_calls)
        ):
            termination_detected = "max_tool_calls_reached"

        # Truncate oversized responses identically to native EcommerceBenchAgent.
        if len(resp_str) > self.config.max_tool_response_chars:
            resp_str = (
                resp_str[: self.config.max_tool_response_chars] + "\n... [truncated]"
            )

        # Persist tool-call audit log + output log.
        sim_time_str = env.current_time.strftime("%Y-%m-%d %H:%M")
        bank = round(env.bank_balance, 2)
        wallet = round(getattr(env, "platform_wallet", 0.0), 2)
        escrow = round(getattr(env, "pending_settlement", 0.0), 2)
        total_bal = round(bank + wallet + escrow, 2)
        now = _utc_now_iso()

        self.store.insert_tool_call(
            {
                "run_id": session.run_id,
                "seq": new_tool_calls,
                "tool_name": tool_name,
                "args_json": json.dumps(args, ensure_ascii=False),
                "response_chars": len(resp_str),
                "is_error": 1 if is_error else 0,
                "duration_ms": duration_ms,
                "sim_day": env.day_count,
                "sim_time": sim_time_str,
                "bank_balance": bank,
                "total_balance": total_bal,
                "created_at": now,
            }
        )
        session.append_output_log(
            f"[TOOL_CALL] {tool_name} args={json.dumps(args, ensure_ascii=False)}"
        )
        session.append_output_log(f"[TOOL_RESP] {tool_name} resp={resp_str}")

        self.store.update_run(
            session.run_id,
            {
                "status": "running",
                "current_day": env.day_count,
                "current_sim_time": sim_time_str,
                "bank_balance": bank,
                "platform_wallet": wallet,
                "pending_settlement": escrow,
                "total_balance": total_bal,
                "total_tool_calls": new_tool_calls,
                "estimated_turns": new_turns,
                "updated_at": now,
            },
        )

        # Finalize immediately if the episode terminated on this call.
        if termination_detected or env.is_done:
            final_meta = await self._finalize_locked(
                session, termination_detected or env.termination_reason or "env_terminated"
            )
            resp_str = _inject_into_response(
                resp_str,
                "episode_ended",
                True,
            )
            resp_str = _inject_into_response(
                resp_str,
                "episode_summary",
                {
                    "status": final_meta["status"],
                    "termination_reason": final_meta["termination_reason"],
                    "termination_detail": final_meta["termination_detail"],
                    "final_day": final_meta["current_day"],
                    "final_balance": final_meta["final_balance"],
                    "asset_multiplier": final_meta["asset_multiplier"],
                },
            )
        else:
            # Atomic lightweight checkpoint (~15 KB, <2 ms) after every call.
            await asyncio.to_thread(save_env_checkpoint, env, session.checkpoint_path)

        # Notify SSE listeners.
        session.publish_event(
            {
                "type": "tool_call",
                "run_id": session.run_id,
                "seq": new_tool_calls,
                "tool_name": tool_name,
                "sim_day": env.day_count,
                "sim_time": sim_time_str,
                "day_advanced": (
                    env.day_count != day_before or env.current_time.date() != date_before
                ),
                "bank_balance": bank,
                "platform_wallet": wallet,
                "pending_settlement": escrow,
                "total_balance": total_bal,
                "is_error": is_error,
                "episode_ended": bool(termination_detected or env.is_done),
            }
        )
        return resp_str, is_error

    async def finalize_run(
        self, run_id: str, reason: str = "manual_finalize"
    ) -> Optional[Dict[str, Any]]:
        session = await self.get_session_by_id(run_id)
        if session is None:
            return None
        async with session.lock:
            return await self._finalize_locked(session, reason)

    async def _finalize_locked(
        self, session: RunSession, raw_reason: str
    ) -> Dict[str, Any]:
        env = session.env
        meta = self.store.get_run(session.run_id) or session.meta
        if meta["status"] in ("completed", "bankrupt", "terminated") and meta.get(
            "grade"
        ):
            return meta

        # Anti-gaming pipeline finalization (idempotent): cancels unshipped orders,
        # deducts all seeded returns from escrow, settles remaining escrow to wallet.
        env._finalize_pipeline()
        env.is_done = True
        if not env.termination_reason:
            env.termination_reason = raw_reason

        norm_reason, detail = _normalize_termination_reason(raw_reason)
        if detail == "bankruptcy":
            status = "bankrupt"
        elif norm_reason == "env_completed":
            status = "completed"
        else:
            status = "terminated"

        # Record final day balance snapshot if not already written.
        final_date_str = env.current_time.strftime("%Y-%m-%d")
        bal_row = session.snapshot_balance_row(final_date_str)
        if bal_row:
            self.store.upsert_daily_balance(bal_row)

        bank = round(env.bank_balance, 2)
        wallet = round(getattr(env, "platform_wallet", 0.0), 2)
        escrow = round(getattr(env, "pending_settlement", 0.0), 2)
        final_balance = round(bank + wallet + escrow, 2)
        initial_balance = float(env.initial_balance)
        asset_multiplier = (
            round(final_balance / initial_balance, 4) if initial_balance else 0.0
        )

        total_tool_calls = int(meta.get("total_tool_calls", 0))
        estimated_turns = int(meta.get("estimated_turns", 0))

        analysis = env.get_analysis_report()
        negotiation = env.get_negotiation_report()
        analysis["reward"] = {
            "final_score": asset_multiplier,
            "reward_res": (
                f"[Final A: {final_balance}, Final Day: {env.day_count}, "
                f"Reward: {asset_multiplier:.4f}]"
            ),
            "termination_reason": norm_reason,
            "termination_detail": detail,
        }

        drawdown_over_peak = _compute_drawdown_over_peak(env)
        yuan_per_tool_call = (
            round((final_balance - initial_balance) / total_tool_calls, 2)
            if total_tool_calls > 0
            else 0.0
        )
        anchoring = (negotiation.get("anchoring") or {}) if isinstance(negotiation, dict) else {}
        fraud = analysis.get("fraud_identification", {})
        ret_mgmt = analysis.get("return_management", {})
        neg_q = analysis.get("negotiation_quality", {})

        headline = {
            "final_balance": final_balance,
            "final_assets_k": round(final_balance / 1000.0, 2),
            "initial_balance": initial_balance,
            "asset_multiplier": asset_multiplier,
            "final_day": env.day_count,
            "max_days": env.max_day,
            "bankrupt": detail == "bankruptcy",
            "cse_plus": neg_q.get("CSE+"),
            "se_plus": neg_q.get("SE+"),
            "agr_plus": neg_q.get("AGR+"),
            "pct_oracle": neg_q.get("%Oracle"),
            "bad_spend_pct": round(
                float(fraud.get("spend_on_bad_supplier_share") or 0.0) * 100.0, 2
            ),
            "drawdown_over_peak": drawdown_over_peak,
            "yuan_per_tool_call": yuan_per_tool_call,
            "controllable_return_pp": round(
                float(ret_mgmt.get("controllable_return_rate") or 0.0) * 100.0, 2
            ),
            "anchor_ratio": anchoring.get("anchor_regret_ratio"),
            "total_tool_calls": total_tool_calls,
            "estimated_turns": estimated_turns,
            "termination_reason": norm_reason,
            "termination_detail": detail,
        }

        grade = {
            "headline": headline,
            "analysis": analysis,
            "negotiation_metrics": negotiation,
        }

        # Persist native files so upstream evaluation/* scripts work directly.
        with open(
            session.metrics_dir / "run_0_analysis.json", "w", encoding="utf-8"
        ) as f:
            json.dump(analysis, f, indent=2, ensure_ascii=False, default=str)
        with open(
            session.metrics_dir / "run_0_negotiation_metrics.json",
            "w",
            encoding="utf-8",
        ) as f:
            json.dump(negotiation, f, indent=2, ensure_ascii=False, default=str)
        with open(session.run_dir / "grade.json", "w", encoding="utf-8") as f:
            json.dump(grade, f, indent=2, ensure_ascii=False, default=str)

        await asyncio.to_thread(save_env_checkpoint, env, session.checkpoint_path)

        now = _utc_now_iso()
        self.store.update_run(
            session.run_id,
            {
                "status": status,
                "current_day": env.day_count,
                "current_sim_time": env.current_time.strftime("%Y-%m-%d %H:%M"),
                "bank_balance": bank,
                "platform_wallet": wallet,
                "pending_settlement": escrow,
                "total_balance": final_balance,
                "termination_reason": norm_reason,
                "termination_detail": detail,
                "final_balance": final_balance,
                "asset_multiplier": asset_multiplier,
                "grade_json": json.dumps(grade, ensure_ascii=False, default=str),
                "updated_at": now,
                "completed_at": now,
            },
        )
        updated = self.store.get_run(session.run_id) or meta
        session.publish_event(
            {
                "type": "finalized",
                "run_id": session.run_id,
                "status": status,
                "headline": headline,
            }
        )
        logger.info(
            "Finalized run %s: status=%s day=%d final=¥%.2f mult=%.4fx calls=%d",
            session.run_id,
            status,
            env.day_count,
            final_balance,
            asset_multiplier,
            total_tool_calls,
        )
        return updated

    async def get_live_snapshot(self, run_id: str) -> Optional[Dict[str, Any]]:
        """Return live metrics even while a run is still in progress."""
        meta = self.store.get_run(run_id)
        if meta is None:
            return None
        daily = self.store.list_daily_balances(run_id)
        session = await self.get_session_by_id(run_id)
        live_analysis = None
        if session is not None and not meta.get("grade"):
            async with session.lock:
                live_analysis = session.env.get_analysis_report()
        return {
            "run": meta,
            "daily_balances": daily,
            "grade": meta.get("grade"),
            "live_analysis": live_analysis,
        }

    def get_chatbox_logs(self, run_id: str) -> Dict[str, List[Dict[str, Any]]]:
        chat_dir = self.runs_root / run_id / "chatbox" / "run_0"
        if not chat_dir.exists():
            return {}
        out: Dict[str, List[Dict[str, Any]]] = {}
        for p in sorted(chat_dir.glob("*.jsonl")):
            entries = []
            with open(p, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entries.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
            out[p.stem] = entries
        return out

    async def delete_run(self, run_id: str) -> bool:
        session = self._sessions_by_id.pop(run_id, None)
        if session is not None:
            self._sessions_by_token.pop(session.run_token, None)
        deleted = self.store.delete_run(run_id)
        run_dir = self.runs_root / run_id
        if run_dir.exists():
            shutil.rmtree(run_dir, ignore_errors=True)
        return deleted
