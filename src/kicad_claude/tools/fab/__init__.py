"""`fab` tool set: manufacturing exports, project page, fit model, panelization."""

from kicad_claude.tools.fab import exports, fit_model, panelization, project_page


def register(mcp) -> None:
    exports.register(mcp)
    panelization.register(mcp)
    project_page.register(mcp)
    fit_model.register(mcp)
