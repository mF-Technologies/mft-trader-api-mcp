"""Print the local MCP definitions as stable JSON without connecting to an account."""

import argparse
import asyncio
import json
from pathlib import Path

from trader_api_mcp import __version__
from trader_api_mcp.config import Settings
from trader_api_mcp.server import create_server


async def build_catalog() -> dict[str, object]:
    server = create_server(
        Settings(
            environment="unverified",
            api_key="catalog-placeholder",
            username="catalog-placeholder",
            trade_key="catalog-placeholder",
            web_proxy_url="https://example.invalid/webproxy",
            fxserver_rest_url="https://example.invalid/fapi",
            fxserver_ws_url="wss://example.invalid/fx",
            price_agent_ws_url="wss://example.invalid/prices",
            chart_server_url="https://example.invalid/chart",
            enable_trading=False,
            require_confirmation=True,
        ),
    )
    # List registered definitions directly so the server lifespan never starts.
    tools = sorted(await server.list_tools(), key=lambda tool: tool.name)
    prompts = sorted(await server.list_prompts(), key=lambda prompt: prompt.name)
    resources = sorted(await server.list_resources(), key=lambda resource: str(resource.uri))
    return {
        "server": server.name,
        "version": __version__,
        "transport": "streamable-http",
        "tools": [tool.model_dump(mode="json", exclude_none=True) for tool in tools],
        "prompts": [prompt.model_dump(mode="json", exclude_none=True) for prompt in prompts],
        "resources": [
            resource.model_dump(mode="json", exclude_none=True) for resource in resources
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="Write the catalog to this file.")
    args = parser.parse_args()
    content = json.dumps(asyncio.run(build_catalog()), indent=2, sort_keys=True)
    if args.output is None:
        print(content)
    else:
        args.output.write_text(content + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
