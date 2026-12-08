"""Run inside the clean installed environment, with synthetic account settings."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.metadata
import importlib.util
import io
import json
import os
import socket
import subprocess
import sys
import tomllib
from importlib.resources import files
from pathlib import Path

import httpx
import uvicorn
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client

import trader_api_mcp
from trader_api_mcp import health_check
from trader_api_mcp.config import Settings
from trader_api_mcp.host_config import HOSTS, HTTP_HOSTS, generate_config
from trader_api_mcp.local_http import ACCOUNT_HEADER, MODE_HEADER, LocalHttpAuth, local_binding
from trader_api_mcp.local_service import load_token
from trader_api_mcp.server import create_server


async def probe_http(selected: Path) -> None:
    settings = Settings.from_env(env_file=selected, read_only=True)
    fingerprint = local_binding(settings)
    token = "P" * 43
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    port = sock.getsockname()[1]
    app = LocalHttpAuth(create_server(settings).streamable_http_app(), token, port, fingerprint)
    service = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
    task = asyncio.create_task(service.serve(sockets=[sock]))
    try:
        async with asyncio.timeout(10):
            while not service.started:
                if task.done():
                    await task
                    raise RuntimeError("Installed HTTP server did not start.")
                await asyncio.sleep(0.01)
        url = f"http://127.0.0.1:{port}/mcp"
        headers = {"Authorization": f"Bearer {token}", ACCOUNT_HEADER: fingerprint,
                   MODE_HEADER: "read-only"}
        async with httpx.AsyncClient(headers=headers, trust_env=False) as http:
            wrong = await http.post(url, headers={ACCOUNT_HEADER: "wrong"}, json={})
            if wrong.status_code != 403:
                raise RuntimeError("Installed HTTP server accepted a different account.")
            async with streamable_http_client(
                url, http_client=http,
            ) as (read, write, _), ClientSession(read, write) as session:
                await session.initialize()
                policy = await session.read_resource("trader://policy/execution")
                if json.loads(policy.contents[0].text)["execution_allowed_by_local_policy"]:
                    raise RuntimeError("Installed HTTP server unexpectedly allows trading.")
                tools = await session.list_tools()
                if "get_account_snapshot" not in {tool.name for tool in tools.tools}:
                    raise RuntimeError("Installed HTTP server did not expose account tools.")
    finally:
        service.should_exit = True
        await task
        sock.close()


async def probe() -> dict[str, object]:
    if not Path(trader_api_mcp.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()):
        raise RuntimeError("MCP was not imported from the clean installed environment.")
    version = importlib.metadata.version("mft-trader-api-mcp")
    for name in (
        "index.html", "viewer.js", "viewer.css", "lightweight-charts.js", "refresh-cw.svg",
        "LICENSE.lightweight-charts", "NOTICE.lightweight-charts", "LICENSE.lucide",
    ):
        if not files("trader_api_mcp").joinpath("chart_assets", name).read_bytes():
            raise RuntimeError("Installed chart assets or third-party notices are missing.")
    if trader_api_mcp.__version__ != version:
        raise RuntimeError("Installed metadata and module versions differ.")
    scripts = Path(sys.executable).parent
    suffix = ".exe" if os.name == "nt" else ""
    server_command = scripts / f"trader-api-mcp{suffix}"
    config_command = scripts / f"trader-api-mcp-config{suffix}"
    init_command = scripts / f"trader-api-mcp-init{suffix}"
    health_command = scripts / f"trader-api-mcp-health{suffix}"
    http_command = scripts / f"trader-api-mcp-http{suffix}"
    reported_version = subprocess.check_output([str(server_command), "--version"], text=True)
    if version not in reported_version:
        raise RuntimeError("Installed server command did not report its version.")
    selected = Path.cwd() / "synthetic account \u6e2c\u8a66" / ".env"
    subprocess.run([str(init_command), "--env-file", str(selected)],
                   check=True, capture_output=True, text=True)
    template = selected.read_bytes()
    if b"OPENAI_API_KEY" in template or b"TELEGRAM_" in template:
        raise RuntimeError("Account template includes optional demo/model settings.")
    existing = subprocess.run([str(init_command), "--env-file", str(selected)],
                              capture_output=True, text=True)
    if existing.returncode != 2 or selected.read_bytes() != template:
        raise RuntimeError("Installed init command overwrote an existing account file.")
    unfilled = subprocess.run([
        str(health_command), "--env-file", str(selected), "--contract", "USDJPY",
    ], capture_output=True, text=True, timeout=30)
    if unfilled.returncode != 2 or "TRADER_API_KEY" not in unfilled.stderr:
        raise RuntimeError("Installed health command did not report an unfilled account.")
    selected.write_text(
        "TRADER_API_KEY=package-probe-placeholder\n"
        "TRADER_API_USERNAME=package-probe-user\n"
        "TRADER_API_TRADE_KEY=package-probe-placeholder\n"
        "TRADER_API_WEB_PROXY_URL=https://example.invalid/wp\n"
        "TRADER_API_FXSERVER_REST_URL=https://example.invalid/fapi\n"
        "TRADER_API_FXSERVER_WS_URL=wss://example.invalid/fx\n"
        "TRADER_API_PRICE_AGENT_WS_URL=wss://example.invalid/price\n"
        "TRADER_API_CHART_SERVER_URL=https://example.invalid/chart\n"
        "TRADER_MCP_ENABLE_TRADING=true\n"
        "TRADER_MCP_REQUIRE_CONFIRMATION=false\n",
        encoding="utf-8",
    )
    for host in HTTP_HOSTS:
        generated = subprocess.check_output([
            str(config_command), "--host", host, "--env-file", str(selected),
        ], text=True, encoding="utf-8", env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        entry = (tomllib.loads(generated)["mcp_servers"] if host == "codex"
                 else json.loads(generated)["mcpServers"])["mft-trader-api"]
        headers = entry["http_headers" if host == "codex" else "headers"]
        if (entry.get("url") != "http://127.0.0.1:8765/mcp" or "command" in entry
                or headers.get(MODE_HEADER) != "read-only"):
            raise RuntimeError("Installed config command did not default to read-only HTTP.")
        if "package-probe-placeholder" in generated or "package-probe-user" in generated:
            raise RuntimeError("Generated configuration contains account values.")
    connected: list[str] = []
    for host in HOSTS:
        generated = generate_config(host, selected)
        if "package-probe-placeholder" in generated or "package-probe-user" in generated:
            raise RuntimeError("Generated configuration contains account values.")
        if host == "stdio":
            entry = json.loads(generated)
        elif host == "openclaw":
            entry = json.loads(generated)["mcp"]["servers"]["mft-trader-api"]
        elif host == "hermes":
            entry = json.loads(generated)["mcp_servers"]["mft-trader-api"]
        else:
            entry = (tomllib.loads(generated)["mcp_servers"] if host == "codex"
                     else json.loads(generated)["mcpServers"])["mft-trader-api"]
        if "--read-only" not in entry["args"]:
            raise RuntimeError("Generated configuration is not read-only.")
        server = StdioServerParameters(command=entry["command"], args=entry["args"],
                                       cwd=Path.cwd(), env=dict(os.environ))
        async with stdio_client(server) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            if not {"get_latest_quote", "analyze_indicators", "estimate_trade_risk",
                    "get_account_review", "review_activity", "open_candle_chart"} <= {
                tool.name for tool in tools.tools
            }:
                raise RuntimeError("Installed stdio server did not expose market tools.")
            prompts = await session.list_prompts()
            resources = await session.list_resources()
            if len(prompts.prompts) != 4 or len(resources.resources) != 1:
                raise RuntimeError("Installed workflow prompts/resources are missing.")
            policy = await session.read_resource("trader://policy/execution")
            if json.loads(policy.contents[0].text)["execution_allowed_by_local_policy"]:
                raise RuntimeError("Installed server policy unexpectedly allows trading.")
            result = await session.call_tool("execute_market_order", {
                "intent_id": "synthetic-missing-intent", "confirmation_token": "placeholder",
                "approved": True,
            })
            if not result.isError or "Trading tools are disabled" not in str(result.content):
                raise RuntimeError("Read-only installed server did not block execution.")
        connected.append(host)
    await probe_http(selected)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = str(sock.getsockname()[1])
    arguments = ["--env-file", str(selected), "--port", port]
    started = False
    try:
        result = subprocess.run([str(http_command), "start", *arguments],
                                capture_output=True, text=True, timeout=30)
        if result.returncode or "started" not in result.stdout:
            raise RuntimeError("Installed HTTP service did not start.")
        started = True
        settings = Settings.from_env(env_file=selected, read_only=True)
        headers = {"Authorization": f"Bearer {load_token(selected)}",
                   ACCOUNT_HEADER: local_binding(settings), MODE_HEADER: "read-only"}
        async with httpx.AsyncClient(headers=headers, trust_env=False) as http:
            url = f"http://127.0.0.1:{port}/mcp"
            async with streamable_http_client(
                url, http_client=http,
            ) as (read, write, _), ClientSession(read, write) as session:
                await session.initialize()
                policy = await session.read_resource("trader://policy/execution")
                if json.loads(policy.contents[0].text)["execution_allowed_by_local_policy"]:
                    raise RuntimeError("Managed HTTP server unexpectedly allows trading.")
                tools = await session.list_tools()
                if "get_account_snapshot" not in {tool.name for tool in tools.tools}:
                    raise RuntimeError("Managed HTTP server did not expose account tools.")
        status = subprocess.run([str(http_command), "status", *arguments],
                                capture_output=True, text=True, timeout=10)
        if status.returncode or "read-only" not in status.stdout:
            raise RuntimeError("Installed HTTP service status failed.")
    finally:
        if started:
            stopped = subprocess.run([str(http_command), "stop", *arguments],
                                     capture_output=True, text=True, timeout=30)
            if stopped.returncode:
                raise RuntimeError("Installed synthetic HTTP service did not stop.")
    runtime = selected.parent / "runtime"
    journal_lock = runtime / "mcp-executions.json.lock"
    if set(runtime.iterdir()) != {journal_lock} or journal_lock.read_bytes():
        raise RuntimeError("Read-only package probe created an execution journal.")
    original_stdio = health_check.stdio_client

    @contextlib.asynccontextmanager
    async def fixture_stdio(parameters):
        env_index = parameters.args.index("--env-file") + 1
        journal_index = parameters.args.index("--journal-path") + 1
        fixture = StdioServerParameters(
            command=sys.executable,
            args=[str(Path(__file__).with_name("package_health_fixture.py")),
                  "--env-file", parameters.args[env_index], "--read-only",
                  "--journal-path", parameters.args[journal_index]],
            cwd=parameters.cwd, env=parameters.env,
        )
        async with stdio_client(fixture) as streams:
            yield streams

    # Exercise packaged health logic through synthetic MCP responses; never contact an account.
    health_check.stdio_client = fixture_stdio
    try:
        with contextlib.redirect_stdout(io.StringIO()) as health_output:
            health_status = await health_check.run(selected, contract="USDJPY")
    finally:
        health_check.stdio_client = original_stdio
    if health_status != 0 or "SUMMARY status=ok" not in health_output.getvalue():
        raise RuntimeError("Installed health logic did not complete the synthetic stdio flow.")
    if "package-probe-placeholder" in health_output.getvalue():
        raise RuntimeError("Installed health output contains credentials.")
    if set(runtime.iterdir()) != {journal_lock} or journal_lock.read_bytes():
        raise RuntimeError("Installed health check created an account execution journal.")
    dependencies = {name: importlib.metadata.version(name) for name in (
        "mcp", "fxserverclientpython", "talipp",
    )}
    if importlib.util.find_spec("trader_api_examples") is not None:
        raise RuntimeError("The clean MCP installation includes the Starter Kit package.")
    # Read installed metadata: older pip reports omit modern license-expression fields.
    license_metadata = {
        distribution.metadata["Name"]: {
            "license_expression": distribution.metadata.get("License-Expression"),
            "license": distribution.metadata.get("License"),
            "classifier": distribution.metadata.get_all("Classifier", []),
            "license_files": distribution.metadata.get_all("License-File", []),
        }
        for distribution in importlib.metadata.distributions()
    }
    return {"version": version, "dependencies": dependencies,
            "generated_http_configs": list(HTTP_HOSTS), "generated_stdio_configs": connected,
            "execution_blocked": True,
            "account_template": "preserved-on-repeat", "health_fixture": "synthetic-stdio",
            "http_fixture": "synthetic-read-only", "http_service": "started-and-stopped",
            "license_metadata": license_metadata}


if __name__ == "__main__":
    print(json.dumps(asyncio.run(probe())))
