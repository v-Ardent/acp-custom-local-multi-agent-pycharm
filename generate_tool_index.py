"""Fetch name + short description of every PyCharm MCP tool and save them to tools_index.json.
Run with router-only mode DISABLED so list_tools returns everything:
    python generate_tools_index.py
"""
import asyncio
import json

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from config import PYCHARM_MCP_URL, TOOLS_INDEX_PATH


def short(text: str | None, limit: int = 120) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


async def main() -> None:
    async with streamable_http_client(PYCHARM_MCP_URL) as streams:
        async with ClientSession(streams[0], streams[1]) as mcp:
            await mcp.initialize()
            tools = (await mcp.list_tools()).tools

    index = {t.name: short(t.description) for t in sorted(tools, key=lambda t: t.name)}
    TOOLS_INDEX_PATH.write_text(json.dumps(index, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Wrote {len(index)} tools to {TOOLS_INDEX_PATH}")


if __name__ == "__main__":
    asyncio.run(main())