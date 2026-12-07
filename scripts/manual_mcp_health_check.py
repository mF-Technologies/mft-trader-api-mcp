"""Maintainer entry point for the packaged read-only health check."""

import os
import sys

from trader_api_mcp.health_check import main

if __name__ == "__main__":
    arguments = sys.argv[1:]
    if not any(arg == "--contract" or arg.startswith("--contract=") for arg in arguments) \
            and os.getenv("MCP_HEALTH_CONTRACT"):
        arguments.extend(["--contract", os.environ["MCP_HEALTH_CONTRACT"]])
    if not any(arg == "--bar-count" or arg.startswith("--bar-count=") for arg in arguments) \
            and os.getenv("MCP_HEALTH_BAR_COUNT"):
        arguments.extend(["--bar-count", os.environ["MCP_HEALTH_BAR_COUNT"]])
    main(arguments)
