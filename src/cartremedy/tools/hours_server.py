"""First-party MCP server for a read-only sandbox store fixture."""

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

server = FastMCP("cartremedy-store")


@server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
def store_hours() -> dict[str, str]:
    return {"hours": "Mon–Sat 09:00–18:00"}


if __name__ == "__main__":
    server.run(transport="stdio")
