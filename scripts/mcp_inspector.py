"""MCP Inspector entrypoint for the local package."""

from trader_api_mcp.server import create_server

server = create_server()
