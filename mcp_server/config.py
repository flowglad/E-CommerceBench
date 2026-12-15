"""Server configuration loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class ServerConfig:
    host: str
    port: int
    public_base_url: str
    data_dir: Path
    npc_model: str
    max_tool_response_chars: int
    turn_burst_gap_seconds: float
    admin_api_key: str | None

    @classmethod
    def from_env(cls) -> "ServerConfig":
        host = os.getenv("ECBENCH_HOST", "0.0.0.0")
        port = int(os.getenv("PORT") or os.getenv("ECBENCH_PORT", "8000"))
        default_base = f"http://localhost:{port}"
        public_base_url = os.getenv("ECBENCH_PUBLIC_URL", default_base).rstrip("/")
        data_dir = Path(
            os.getenv("ECBENCH_DATA_DIR", str(REPO_ROOT / "runs_data"))
        ).resolve()
        npc_model = os.getenv("NPC_MODEL", "gpt-4o-mini-2024-07-18")
        max_tool_response_chars = int(
            os.getenv("ECBENCH_MAX_TOOL_RESPONSE_CHARS", str(64 * 1024))
        )
        turn_burst_gap_seconds = float(
            os.getenv("ECBENCH_TURN_BURST_GAP_SECONDS", "2.0")
        )
        admin_api_key = os.getenv("ECBENCH_API_KEY") or None
        return cls(
            host=host,
            port=port,
            public_base_url=public_base_url,
            data_dir=data_dir,
            npc_model=npc_model,
            max_tool_response_chars=max_tool_response_chars,
            turn_burst_gap_seconds=turn_burst_gap_seconds,
            admin_api_key=admin_api_key,
        )
