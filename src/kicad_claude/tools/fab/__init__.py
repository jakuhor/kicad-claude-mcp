"""`fab` tool set: manufacturing exports, project page, panelization."""

from kicad_claude.tools.fab import exports, panelization, project_page


def register(mcp) -> None:
    exports.register(mcp)
    panelization.register(mcp)
    project_page.register(mcp)
