"""FastAPI Control Plane + mounted per-run Streamable HTTP MCP Server."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field

from .baselines import PAPER_BASELINES
from .config import ServerConfig
from .mcp_handler import EcommerceMCPApp
from .run_manager import RunManager

logger = logging.getLogger(__name__)


class CreateRunRequest(BaseModel):
    agent_label: str = Field(
        default="claude-code",
        description="Human-readable label for the agent/model under test.",
    )
    eval_mode: str = Field(
        default="pure",
        pattern="^(pure|harness)$",
        description=(
            "'pure' = agent restricted strictly to the 18 E-Commerce Bench MCP tools; "
            "'harness' = agent allowed extra coding/filesystem tools."
        ),
    )
    max_days: int = Field(default=365, ge=1, le=365)
    initial_balance: float = Field(default=100000.0, gt=0)
    daily_fee: float = Field(default=50.0, ge=0)
    seed: int = Field(default=20260122)
    max_tool_calls: Optional[int] = Field(
        default=None,
        ge=1,
        description="Optional hard cap on MCP tool calls before terminating and grading.",
    )


class FinalizeRunRequest(BaseModel):
    reason: str = Field(default="manual_finalize")


def create_app(config: Optional[ServerConfig] = None) -> FastAPI:
    cfg = config or ServerConfig.from_env()
    run_manager = RunManager(cfg)
    mcp_app = EcommerceMCPApp(run_manager)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        async with mcp_app.session_manager.run():
            logger.info(
                "E-Commerce Bench MCP Server started (data_dir=%s, public_url=%s)",
                cfg.data_dir,
                cfg.public_base_url,
            )
            yield
        run_manager.close()

    app = FastAPI(
        title="E-Commerce Bench MCP Server",
        version="1.0.0",
        description=(
            "Hosted E-Commerce Bench control plane and per-run Streamable HTTP MCP server. "
            "Each run gets a dedicated `/mcp/{run_token}` endpoint exposing ONLY the exact "
            "18 benchmark tools."
        ),
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Expose state for tests and programmatic callers.
    app.state.config = cfg
    app.state.run_manager = run_manager
    app.state.mcp_app = mcp_app

    def _require_admin(authorization: Optional[str] = Header(default=None)) -> None:
        if not cfg.admin_api_key:
            return
        expected = f"Bearer {cfg.admin_api_key}"
        if authorization != expected:
            raise HTTPException(status_code=401, detail="Invalid or missing API key.")

    def _resolve_base_url(request: Request) -> str:
        # Respect ECBENCH_PUBLIC_URL if explicitly set, otherwise respect TLS
        # reverse-proxy headers (Fly.io, Railway) and fall back to request.base_url.
        if os.getenv("ECBENCH_PUBLIC_URL"):
            return cfg.public_base_url
        fwd_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip()
        fwd_host = (
            (request.headers.get("x-forwarded-host") or "").split(",")[0].strip()
            or (request.headers.get("host") or "").strip()
        )
        if fwd_proto and fwd_host:
            return f"{fwd_proto}://{fwd_host}".rstrip("/")
        return str(request.base_url).rstrip("/")

    def _build_run_payload(meta: Dict[str, Any], base_url: str) -> Dict[str, Any]:
        mcp_url = run_manager.mcp_url_for_token(meta["run_token"], base_url=base_url)
        mcp_config = {
            "mcpServers": {
                "ecommerce-bench": {
                    "type": "http",
                    "url": mcp_url,
                }
            }
        }
        return {
            **meta,
            "mcp_url": mcp_url,
            "mcp_config": mcp_config,
            "claude_code_commands": {
                "add_mcp": f"claude mcp add --transport http ecommerce-bench {mcp_url}",
                "pure_headless_script": (
                    f"./scripts/run_claude_code.sh --server {base_url} --run-id {meta['run_id']}"
                ),
            },
        }

    # ------------------------------------------------------------------
    # Health & Info
    # ------------------------------------------------------------------
    @app.get("/health")
    async def health() -> Dict[str, Any]:
        npc_key_set = bool(os.getenv("GPT_API_KEY") or os.getenv("OPENAI_API_KEY"))
        return {
            "status": "ok",
            "npc_key_configured": npc_key_set,
            "npc_model": os.getenv("NPC_MODEL", cfg.npc_model),
            "tools_count": 18,
        }

    # ------------------------------------------------------------------
    # Control Plane: Runs CRUD & Execution Metadata
    # ------------------------------------------------------------------
    @app.post("/api/runs", dependencies=[Depends(_require_admin)])
    async def create_run(
        req: CreateRunRequest, request: Request
    ) -> Dict[str, Any]:
        meta = run_manager.create_run(
            agent_label=req.agent_label,
            eval_mode=req.eval_mode,
            max_days=req.max_days,
            initial_balance=req.initial_balance,
            daily_fee=req.daily_fee,
            seed=req.seed,
            max_tool_calls=req.max_tool_calls,
        )
        base_url = _resolve_base_url(request)
        payload = _build_run_payload(meta, base_url)
        payload["prompt"] = run_manager.get_briefing_for_run(meta)
        return payload

    @app.get("/api/runs", dependencies=[Depends(_require_admin)])
    async def list_runs(
        request: Request,
        status: Optional[str] = Query(default=None),
        eval_mode: Optional[str] = Query(default=None),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> Dict[str, Any]:
        runs = run_manager.store.list_runs(
            status=status, eval_mode=eval_mode, limit=limit
        )
        base_url = _resolve_base_url(request)
        return {
            "runs": [_build_run_payload(r, base_url) for r in runs],
            "count": len(runs),
        }

    @app.get("/api/runs/{run_id}", dependencies=[Depends(_require_admin)])
    async def get_run(run_id: str, request: Request) -> Dict[str, Any]:
        meta = run_manager.store.get_run(run_id)
        if meta is None:
            raise HTTPException(status_code=404, detail="Run not found.")
        return _build_run_payload(meta, _resolve_base_url(request))

    @app.get("/api/runs/{run_id}/status")
    async def get_run_status(run_id: str) -> Dict[str, Any]:
        """Lightweight status endpoint (used by Claude Code Stop hook and pollers)."""
        meta = run_manager.store.get_run(run_id)
        if meta is None:
            raise HTTPException(status_code=404, detail="Run not found.")
        is_done = meta["status"] in ("completed", "bankrupt", "terminated")
        return {
            "run_id": run_id,
            "status": meta["status"],
            "is_done": is_done,
            "current_day": meta["current_day"],
            "max_days": meta["max_days"],
            "current_sim_time": meta["current_sim_time"],
            "bank_balance": meta["bank_balance"],
            "total_balance": meta["total_balance"],
            "total_tool_calls": meta["total_tool_calls"],
            "termination_reason": meta.get("termination_reason"),
            "termination_detail": meta.get("termination_detail"),
        }

    @app.get("/api/runs/{run_id}/mcp-config", dependencies=[Depends(_require_admin)])
    async def get_mcp_config(run_id: str, request: Request) -> Dict[str, Any]:
        meta = run_manager.store.get_run(run_id)
        if meta is None:
            raise HTTPException(status_code=404, detail="Run not found.")
        mcp_url = run_manager.mcp_url_for_token(
            meta["run_token"], base_url=_resolve_base_url(request)
        )
        return {
            "mcpServers": {
                "ecommerce-bench": {
                    "type": "http",
                    "url": mcp_url,
                }
            }
        }

    @app.get("/api/runs/{run_id}/prompt", dependencies=[Depends(_require_admin)])
    async def get_run_prompt(run_id: str) -> PlainTextResponse:
        meta = run_manager.store.get_run(run_id)
        if meta is None:
            raise HTTPException(status_code=404, detail="Run not found.")
        return PlainTextResponse(run_manager.get_briefing_for_run(meta))

    @app.post("/api/runs/{run_id}/finalize", dependencies=[Depends(_require_admin)])
    async def finalize_run(
        run_id: str,
        request: Request,
        body: Optional[FinalizeRunRequest] = None,
    ) -> Dict[str, Any]:
        reason = body.reason if body else "manual_finalize"
        updated = await run_manager.finalize_run(run_id, reason=reason)
        if updated is None:
            raise HTTPException(status_code=404, detail="Run not found.")
        return _build_run_payload(updated, _resolve_base_url(request))

    @app.delete("/api/runs/{run_id}", dependencies=[Depends(_require_admin)])
    async def delete_run(run_id: str) -> Dict[str, Any]:
        deleted = await run_manager.delete_run(run_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Run not found.")
        return {"deleted": True, "run_id": run_id}

    # ------------------------------------------------------------------
    # Results, Telemetry, Plots & Leaderboard
    # ------------------------------------------------------------------
    @app.get("/api/runs/{run_id}/results", dependencies=[Depends(_require_admin)])
    async def get_run_results(run_id: str) -> Dict[str, Any]:
        snap = await run_manager.get_live_snapshot(run_id)
        if snap is None:
            raise HTTPException(status_code=404, detail="Run not found.")
        return snap

    @app.get("/api/runs/{run_id}/tool-calls", dependencies=[Depends(_require_admin)])
    async def get_run_tool_calls(
        run_id: str,
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=200, ge=1, le=2000),
    ) -> Dict[str, Any]:
        meta = run_manager.store.get_run(run_id)
        if meta is None:
            raise HTTPException(status_code=404, detail="Run not found.")
        calls = run_manager.store.list_tool_calls(run_id, offset=offset, limit=limit)
        return {
            "run_id": run_id,
            "total": meta["total_tool_calls"],
            "offset": offset,
            "limit": limit,
            "tool_calls": calls,
        }

    @app.get("/api/runs/{run_id}/chatbox", dependencies=[Depends(_require_admin)])
    async def get_run_chatbox(run_id: str) -> Dict[str, Any]:
        meta = run_manager.store.get_run(run_id)
        if meta is None:
            raise HTTPException(status_code=404, detail="Run not found.")
        return {
            "run_id": run_id,
            "suppliers": run_manager.get_chatbox_logs(run_id),
        }

    @app.get("/api/runs/{run_id}/plot.png", dependencies=[Depends(_require_admin)])
    async def get_run_plot_png(run_id: str) -> FileResponse:
        meta = run_manager.store.get_run(run_id)
        if meta is None:
            raise HTTPException(status_code=404, detail="Run not found.")
        csv_path = run_manager.runs_root / run_id / "balance" / "run_0_daily_balance.csv"
        if not csv_path.exists():
            raise HTTPException(status_code=404, detail="No balance CSV recorded yet.")
        import matplotlib

        matplotlib.use("Agg")
        from evaluation.plot_daily_balance import plot_csv

        out_dir = run_manager.runs_root / run_id / "plots"
        await asyncio.to_thread(plot_csv, csv_path, out_dir)
        png_path = out_dir / "run_0_daily_balance.png"
        if not png_path.exists():
            raise HTTPException(status_code=500, detail="Failed to render plot PNG.")
        return FileResponse(png_path, media_type="image/png")

    @app.get("/api/runs/{run_id}/stream", dependencies=[Depends(_require_admin)])
    async def stream_run(run_id: str, request: Request) -> StreamingResponse:
        session = await run_manager.get_session_by_id(run_id)
        if session is None:
            raise HTTPException(status_code=404, detail="Run not found.")
        queue: asyncio.Queue = asyncio.Queue(maxsize=256)
        session.subscribers.add(queue)

        async def _event_gen():
            try:
                meta = run_manager.store.get_run(run_id)
                yield f"data: {json.dumps({'type': 'snapshot', 'run': meta}, default=str)}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        evt = await asyncio.wait_for(queue.get(), timeout=15.0)
                        yield f"data: {json.dumps(evt, default=str)}\n\n"
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                session.subscribers.discard(queue)

        return StreamingResponse(_event_gen(), media_type="text/event-stream")

    @app.get("/api/leaderboard", dependencies=[Depends(_require_admin)])
    async def get_leaderboard(
        eval_mode: Optional[str] = Query(default=None),
        include_baselines: bool = Query(default=True),
    ) -> Dict[str, Any]:
        runs = run_manager.store.list_runs(eval_mode=eval_mode, limit=500)
        run_entries = []
        for r in runs:
            grade = r.get("grade") or {}
            headline = grade.get("headline") or {}
            run_entries.append(
                {
                    "run_id": r["run_id"],
                    "agent_label": r["agent_label"],
                    "eval_mode": r["eval_mode"],
                    "status": r["status"],
                    "max_days": r["max_days"],
                    "final_day": r["current_day"],
                    "final_balance": r.get("final_balance") or r["total_balance"],
                    "final_assets_k": round(
                        (r.get("final_balance") or r["total_balance"]) / 1000.0, 2
                    ),
                    "asset_multiplier": r.get("asset_multiplier"),
                    "cse_plus": headline.get("cse_plus"),
                    "bad_spend_pct": headline.get("bad_spend_pct"),
                    "drawdown_over_peak": headline.get("drawdown_over_peak"),
                    "yuan_per_tool_call": headline.get("yuan_per_tool_call"),
                    "controllable_return_pp": headline.get("controllable_return_pp"),
                    "anchor_ratio": headline.get("anchor_ratio"),
                    "total_tool_calls": r["total_tool_calls"],
                    "estimated_turns": r["estimated_turns"],
                    "bankrupt": r["status"] == "bankrupt",
                    "created_at": r["created_at"],
                    "completed_at": r["completed_at"],
                }
            )
        run_entries.sort(key=lambda x: x["final_balance"] or 0.0, reverse=True)
        return {
            "runs": run_entries,
            "paper_baselines": PAPER_BASELINES if include_baselines else [],
        }

    # ------------------------------------------------------------------
    # Data Plane: Dedicated Per-Run Streamable HTTP MCP Endpoint
    # ------------------------------------------------------------------
    app.mount("/mcp", mcp_app.handle_asgi)

    return app
