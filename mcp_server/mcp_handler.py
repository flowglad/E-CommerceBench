"""MCP Streamable HTTP handler exposing ONLY the exact 18 E-Commerce Bench tools.

Each run is addressed by its unique URL `/mcp/{run_token}`. No admin, grading,
or meta-tools are exposed on the MCP surface so the eval cannot be compromised.
"""

from __future__ import annotations

import contextvars
import logging
from typing import Any, Dict, List

from mcp.server.lowlevel.server import Server, ServerRequestContext
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import (
    CallToolRequestParams,
    CallToolResult,
    GetPromptRequestParams,
    GetPromptResult,
    ListPromptsResult,
    ListToolsResult,
    PaginatedRequestParams,
    Prompt,
    PromptMessage,
    TextContent,
    Tool,
)
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from tools import ECOMMERCE_TOOL_SCHEMAS

from .prompts import build_run_briefing
from .run_manager import RunManager

logger = logging.getLogger(__name__)

_CURRENT_RUN_TOKEN: contextvars.ContextVar[str] = contextvars.ContextVar(
    "ecbench_run_token", default=""
)


def _build_mcp_tools() -> List[Tool]:
    """Convert native ECOMMERCE_TOOL_SCHEMAS verbatim into MCP Tool objects."""
    mcp_tools: List[Tool] = []
    for schema in ECOMMERCE_TOOL_SCHEMAS:
        mcp_tools.append(
            Tool(
                name=schema["name"],
                description=schema.get("description", ""),
                inputSchema=schema["parameters"],
            )
        )
    return mcp_tools


class EcommerceMCPApp:
    """Stateless Streamable HTTP MCP server routed per `/mcp/{run_token}`."""

    def __init__(self, run_manager: RunManager):
        self.run_manager = run_manager
        self._mcp_tools = _build_mcp_tools()

        default_instructions = build_run_briefing(
            initial_balance=100000.0,
            daily_fee=50.0,
            max_days=365,
            include_mcp_note=True,
        )

        self.server = Server(
            name="ecommerce-bench",
            version="1.0.0",
            instructions=default_instructions,
            on_list_tools=self._on_list_tools,
            on_call_tool=self._on_call_tool,
            on_list_prompts=self._on_list_prompts,
            on_get_prompt=self._on_get_prompt,
        )

        # Stateless Streamable HTTP with JSON responses:
        # - Survives server restarts, container redeploys, and Claude Code --resume
        # - Works behind any HTTP proxy (Railway, Fly.io, Docker localhost)
        # - Run state lives durably in RunManager keyed by `run_token` in URL path
        self.session_manager = StreamableHTTPSessionManager(
            app=self.server,
            json_response=True,
            stateless=True,
            security_settings=TransportSecuritySettings(
                enable_dns_rebinding_protection=False,
            ),
        )

    async def _on_list_tools(
        self,
        ctx: ServerRequestContext[Any],
        params: PaginatedRequestParams | None,
    ) -> ListToolsResult:
        return ListToolsResult(tools=self._mcp_tools)

    async def _on_call_tool(
        self,
        ctx: ServerRequestContext[Any],
        params: CallToolRequestParams,
    ) -> CallToolResult:
        run_token = _CURRENT_RUN_TOKEN.get()
        if not run_token:
            return CallToolResult(
                content=[
                    TextContent(type="text", text='{"error": "Missing run token in MCP URL."}')
                ],
                isError=True,
            )

        resp_text, is_error = await self.run_manager.execute_tool(
            run_token,
            params.name,
            dict(params.arguments or {}),
        )
        return CallToolResult(
            content=[TextContent(type="text", text=resp_text)],
            isError=is_error,
        )

    async def _on_list_prompts(
        self,
        ctx: ServerRequestContext[Any],
        params: PaginatedRequestParams | None,
    ) -> ListPromptsResult:
        return ListPromptsResult(
            prompts=[
                Prompt(
                    name="ecommerce_bench_briefing",
                    description=(
                        "Exact E-Commerce Bench task briefing (Wang Wang merchant rules, "
                        "financials, negotiation syntax, and episode parameters for this run)."
                    ),
                )
            ]
        )

    async def _on_get_prompt(
        self,
        ctx: ServerRequestContext[Any],
        params: GetPromptRequestParams,
    ) -> GetPromptResult:
        run_token = _CURRENT_RUN_TOKEN.get()
        meta = self.run_manager.store.get_run_by_token(run_token) if run_token else None
        if meta:
            briefing = self.run_manager.get_briefing_for_run(meta)
        else:
            briefing = build_run_briefing()
        return GetPromptResult(
            description="E-Commerce Bench episode briefing",
            messages=[
                PromptMessage(
                    role="user",
                    content=TextContent(type="text", text=briefing),
                )
            ],
        )

    async def handle_asgi(self, scope: Scope, receive: Receive, send: Send) -> None:
        """ASGI handler for `/mcp/{run_token}`."""
        path: str = scope.get("path", "")
        # Extract run_token from `/mcp/{run_token}` or `/{run_token}` (when mounted at `/mcp`).
        parts = [p for p in path.strip("/").split("/") if p]
        if len(parts) == 2 and parts[0] == "mcp":
            run_token = parts[1]
        elif len(parts) == 1:
            run_token = parts[0]
        else:
            resp = JSONResponse(
                {"error": "Invalid MCP path. Expected /mcp/<run_token>."},
                status_code=404,
            )
            await resp(scope, receive, send)
            return

        meta = self.run_manager.store.get_run_by_token(run_token)
        if meta is None:
            resp = JSONResponse(
                {"error": "Unknown run token."},
                status_code=404,
            )
            await resp(scope, receive, send)
            return

        # Capture client info on initialize calls when available via body/headers.
        token_ctx = _CURRENT_RUN_TOKEN.set(run_token)
        try:
            await self.session_manager.handle_request(scope, receive, send)
        finally:
            _CURRENT_RUN_TOKEN.reset(token_ctx)
