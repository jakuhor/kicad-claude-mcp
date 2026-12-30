"""KiCAD-Claude MCP server entry point.

Starts with the `core` tool set; the model loads the others with
`load_toolset` (see `kicad_claude/toolsets.py`). `KICAD_MCP_TOOLSETS` picks
the startup sets (`all` to register everything); `KICAD_MCP_PROJECT` names the
project to open instead of the last one used in this directory.
"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP

# A plugin option left blank arrives as "" (or as an unsubstituted
# placeholder); unset it so .env can still supply the value.
for _name, _value in list(os.environ.items()):
    if _value == "" or _value.startswith("${user_config."):
        del os.environ[_name]

# Load .env early so adapters can read API credentials at import/use time.
load_dotenv(Path(__file__).parent / ".env")

from kicad_claude.utils.tls import drop_keylog  # noqa: E402

_keylog = drop_keylog()   # before anything opens a TLS connection

from kicad_claude import toolsets  # noqa: E402
from kicad_claude.strict_args import install as install_strict_args  # noqa: E402
from kicad_claude.utils.logging import setup_logging  # noqa: E402

logger = setup_logging()
if _keylog:
    logger.info("removed SSLKEYLOGFILE=%s (OpenSSL can abort the process on it)", _keylog)

mcp = FastMCP("kicad-claude", instructions=(
    "Start with core; add tool groups with load_toolset. "
    + toolsets.SELECT_BY_NAME
    + " help(tool) gives the full docs of any tool."))


@mcp.tool()
def ping() -> str:
    """Health check. Returns 'pong' if the server is reachable."""
    logger.info("ping called")
    return "pong"


toolset_manager = toolsets.install(mcp)

# The active project survives a restart (`/mcp` reconnect), per working dir.
from kicad_claude import state  # noqa: E402
from kicad_claude.utils.kicad_paths import cache_dir  # noqa: E402

state.enable_session(cache_dir() / "session.json")
if _project := os.environ.get("KICAD_MCP_PROJECT"):
    # Named on purpose: a wrong path must not fall back to the last project.
    from kicad_claude.tools.core.project import _resolve_project_dir_and_name  # noqa: E402
    try:
        state.set_active(*_resolve_project_dir_and_name(_project))
    except (OSError, ValueError) as e:
        logger.error("KICAD_MCP_PROJECT not opened, no active project: %s", e)
elif (restored := state.restore()) is not None:
    logger.info("restored active project %s (read-only until set_project)", restored.name)

# Unknown keyword arguments must fail loudly, not be dropped (defect 2).
install_strict_args(mcp)


if __name__ == "__main__":
    logger.info("starting kicad-claude MCP server (stdio)")
    mcp.run()
