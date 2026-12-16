"""Trusted local skills and the standard read-only MCP tool."""

import asyncio
from pathlib import Path
import re
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def load_skill(root: Path, name: str, allowed: set[str]) -> str:
    if name not in allowed or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name):
        raise ValueError("Skill is not allowlisted")
    root = root.resolve()
    path = root / f"{name}.md"
    if path.is_symlink() or not path.is_file() or path.resolve().parent != root:
        raise ValueError("Invalid trusted skill path")
    with path.open(encoding="utf-8") as stream:
        content = stream.read(16_385)
    if len(content) > 16_384:
        raise ValueError("Skill exceeds the text budget")
    return content


async def read_store_hours():
    params = StdioServerParameters(command=sys.executable, args=["-m", "cartremedy.tools.hours_server"], env={})
    async with asyncio.timeout(10):
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                tools = (await session.list_tools()).tools
                if len(tools) != 1 or tools[0].name != "store_hours" or not (
                    tools[0].annotations and tools[0].annotations.readOnlyHint
                ):
                    raise RuntimeError("Unexpected local MCP tool advertisement")
                result = await session.call_tool("store_hours", arguments={})
    if result.isError or not isinstance(result.structuredContent, dict):
        raise RuntimeError("Local MCP tool returned an invalid result")
    return result.structuredContent
