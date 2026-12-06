"""Main MCP Hub entry point running over stdio transport on Windows 11."""

from __future__ import annotations

from pathlib import Path

from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP

# Load .env anchored to project root before importing divisions
PROJECT_ROOT = Path(__file__).resolve().parent
load_dotenv(dotenv_path=PROJECT_ROOT / ".env", override=False)

from divisions.assistant import register_assistant_tools  # noqa: E402
from divisions.dev_tools import register_dev_tools  # noqa: E402
from divisions.media_brain import register_media_brain_tools  # noqa: E402
from divisions.memory import register_memory_tools  # noqa: E402
from divisions.security import get_allowed_dirs, log_stderr  # noqa: E402
from divisions.sys_iot import register_sys_iot_tools  # noqa: E402

mcp = FastMCP("my-local-agent")
register_dev_tools(mcp)
register_memory_tools(mcp)
register_assistant_tools(mcp)
register_sys_iot_tools(mcp)
register_media_brain_tools(mcp)


if __name__ == "__main__":
    allowed = ", ".join(str(p) for p in get_allowed_dirs())
    log_stderr(f"Starting my-local-agent MCP server (stdio). ALLOWED_DIRS={allowed}")
    mcp.run(transport="stdio")
