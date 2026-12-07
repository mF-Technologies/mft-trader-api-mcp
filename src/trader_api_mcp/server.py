from __future__ import annotations

import argparse
import asyncio
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

import anyio
from mcp.server.fastmcp import FastMCP

from . import __version__
from .account_tools import register_account_tools
from .backend import TraderBackend
from .chart_tools import register_chart_tools
from .chart_viewer import ChartViewer
from .config import ConfigError, Settings
from .endpoint_reads import register_endpoint_reads
from .execution_tools import register_execution_tools
from .human_approval import HumanApprovalGate
from .local_http import CONTROL_TOKEN_ENV, http_token, local_binding, run_http, trading_guard
from .market_tools import register_market_tools
from .mcp_contract import SERVER_INSTRUCTIONS, ToolPolicies
from .models import HistoricalBars
from .workflows import register_workflows


def create_server(settings: Settings | None = None, *,
                  validate_trading: Callable[[], None] | None = None) -> FastMCP:
    configured = settings or Settings.from_env()
    backend = TraderBackend(configured)
    backend.trading_guard = validate_trading

    async def read_chart_history(contract: str, period_type: int, count: int) -> HistoricalBars:
        return await backend.historical_bars(contract, period_type, count)

    chart_viewer = ChartViewer(read_chart_history)
    approval_gate = HumanApprovalGate(backend, validate_trading=validate_trading)
    started = False
    sessions = 0
    lifecycle_lock = asyncio.Lock()

    @asynccontextmanager
    async def lifespan(_server: FastMCP) -> AsyncIterator[dict[str, object]]:
        nonlocal started, sessions
        async with lifecycle_lock:
            if not started:
                await backend.start()
                started = True
            sessions += 1
        try:
            yield {}
        finally:
            with anyio.CancelScope(shield=True):
                async with lifecycle_lock:
                    sessions -= 1
                    if not sessions:
                        try:
                            await chart_viewer.close()
                        finally:
                            try:
                                await backend.close()
                            finally:
                                started = False

    policies = ToolPolicies()
    read_only = policies.read_only
    preparation = policies.preparation
    mutation = policies.mutation
    server = FastMCP("mft-trader-api", lifespan=lifespan, instructions=SERVER_INSTRUCTIONS)

    register_workflows(server, configured)

    async def ensure_started() -> None:
        nonlocal started
        async with lifecycle_lock:
            if not started:
                await backend.start()
                started = True

    register_chart_tools(server, chart_viewer, ensure_started, read_only)
    register_account_tools(server, backend, ensure_started, read_only)
    register_market_tools(server, backend, ensure_started, read_only)
    register_endpoint_reads(server, backend, ensure_started, read_only)

    register_execution_tools(
        server, backend, approval_gate, ensure_started, read_only, preparation, mutation,
    )

    return server


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run the local Trader API MCP.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--env-file", type=Path, help="Use only this .env file for account settings; "
        "defaults to the saved read-only profile when no account environment is set."
    )
    parser.add_argument(
        "--read-only", action="store_true", help="Disable trading regardless of .env."
    )
    parser.add_argument(
        "--journal-path", type=Path, help="Override the local execution journal path."
    )
    parser.add_argument("--transport", choices=("stdio", "http"), default="stdio",
                        help="Use stdio or authenticated local Streamable HTTP.")
    parser.add_argument("--http-port", type=int, default=8765,
                        help="Loopback HTTP port (default: 8765).")
    args = parser.parse_args(argv)
    try:
        if not 1 <= args.http_port <= 65535:
            raise ConfigError("HTTP port must be between 1 and 65535.")
        settings = Settings.from_env(env_file=args.env_file, read_only=args.read_only)
        token = http_token(trading=settings.enable_trading) if args.transport == "http" else None
    except (ConfigError, OSError) as exc:
        parser.exit(2, f"Configuration error: {exc}\n")
    if args.journal_path is not None:
        settings = replace(settings, journal_path=str(args.journal_path.expanduser().resolve()))
    guard = None
    if args.transport == "http" and settings.enable_trading:
        if args.env_file is None or token is None:
            parser.exit(2, "HTTP trading requires an account file with a private trading token.\n")
        guard = trading_guard(args.env_file.expanduser().absolute(), settings, token,
                              journal_override=args.journal_path.expanduser().resolve()
                              if args.journal_path is not None else None)
        try:
            guard()
        except PermissionError as exc:
            parser.exit(2, f"Configuration error: {exc}\n")
    server = create_server(settings, validate_trading=guard) if guard else create_server(settings)
    try:
        if token is None:
            server.run(transport="stdio")
        else:
            if guard is not None:
                run_http(server, args.http_port, token, local_binding(settings),
                         trading=settings.enable_trading,
                         control_token=os.environ.get(CONTROL_TOKEN_ENV), validate_trading=guard)
            else:
                run_http(server, args.http_port, token, local_binding(settings),
                         trading=settings.enable_trading,
                         control_token=os.environ.get(CONTROL_TOKEN_ENV))
    finally:
        # FastMCP owns the transport loop; backend cleanup is handled by the
        # process boundary during this first local pilot.
        pass


if __name__ == "__main__":
    main()
