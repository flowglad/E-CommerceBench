"""Entrypoint for running the E-Commerce Bench MCP Server (`python -m mcp_server`)."""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import uvicorn

# Ensure repo root is on sys.path when invoked as `python -m mcp_server.main`.
_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from mcp_server.app import create_app
from mcp_server.config import ServerConfig


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    cfg = ServerConfig.from_env()
    app = create_app(cfg)
    uvicorn.run(
        app,
        host=cfg.host,
        port=cfg.port,
        log_level="info",
        proxy_headers=True,
        forwarded_allow_ips="*",
    )


if __name__ == "__main__":
    main()
