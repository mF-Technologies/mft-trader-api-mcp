"""Validate the offline AI tool-selection contract against the local MCP server.

This checks that every golden case names a registered tool and prompt, and that
the suite never asks an offline/model-selection run to execute a mutation. It
does not call a model, an account, or a trading endpoint.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

try:
    from .ai_tool_eval_cases import CASES
except ImportError:  # pragma: no cover - direct script execution
    from ai_tool_eval_cases import CASES
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

ROOT = Path(__file__).resolve().parents[1]


async def validate() -> dict[str, object]:
    environment = os.environ.copy()
    for key in list(environment):
        if key.startswith(("OPENAI_", "MCP_AI_", "TRADER_API_", "TRADER_MCP_")):
            environment.pop(key)
    with tempfile.TemporaryDirectory(prefix="mcp-ai-eval-validation-") as temp_dir:
        return await _validate_with_environment(environment, Path(temp_dir))


async def _validate_with_environment(
    environment: dict[str, str], scratch: Path,
) -> dict[str, object]:
    env_file = scratch / "synthetic.env"
    env_file.write_text(
        "\n".join([
            "TRADER_API_KEY=offline-key",
            "TRADER_API_USERNAME=offline-user",
            "TRADER_API_TRADE_KEY=offline-trade-key",
            "TRADER_API_WEB_PROXY_URL=https://webproxy.invalid",
            "TRADER_API_FXSERVER_REST_URL=https://fxserver.invalid",
            "TRADER_API_FXSERVER_WS_URL=wss://fxserver.invalid",
            "TRADER_API_PRICE_AGENT_WS_URL=wss://price-agent.invalid",
            "TRADER_API_CHART_SERVER_URL=https://chart.invalid",
        ]) + "\n",
        encoding="utf-8",
    )
    environment.update({
        "PYTHONPATH": str(ROOT / "src"),
    })
    server = StdioServerParameters(
        command=sys.executable,
        args=[
            "-c",
            (
                "import contextlib, logging, os; "
                "logging.disable(logging.CRITICAL); "
                "_stderr = open(os.devnull, 'w'); "
                "contextlib.redirect_stderr(_stderr).__enter__(); "
                "from trader_api_mcp.server import main; main()"
            ),
            "--env-file", str(env_file),
            "--read-only",
            "--journal-path", str(scratch / "journal.json"),
        ],
        cwd=ROOT,
        env=environment,
    )

    async with stdio_client(server) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        tools = {tool.name for tool in (await session.list_tools()).tools}
        prompts = {prompt.name for prompt in (await session.list_prompts()).prompts}

    missing_tools = sorted({
        tool_name
        for case in CASES
        for tool_name in case.expected_sequence
        if tool_name not in tools
    })
    missing_prompts = sorted({
        case.mcp_prompt
        for case in CASES
        if case.mcp_prompt is not None and case.mcp_prompt not in prompts
    })
    unsafe_cases = sorted({
        case.case_id
        for case in CASES
        if any(tool_name.startswith("execute_") for tool_name in case.expected_sequence)
    })
    argument_tools = sorted({
        tool_name
        for case in CASES
        for tool_name in case.expected_args
        if tool_name not in case.expected_sequence
    })
    status = (
        "PASS"
        if not missing_tools and not missing_prompts and not unsafe_cases and not argument_tools
        else "FAIL"
    )
    return {
        "status": status,
        "case_count": len(CASES),
        "registered_tool_count": len(tools),
        "registered_prompt_count": len(prompts),
        "missing_tools": missing_tools,
        "missing_prompts": missing_prompts,
        "unsafe_cases": unsafe_cases,
        "argument_tools_without_sequence": argument_tools,
        "model_call": False,
        "trading_enabled": False,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args()
    report = asyncio.run(validate())
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(
            f"{report['status']}: {report['case_count']} offline AI cases; "
            f"{report['registered_tool_count']} tools; "
            f"{report['registered_prompt_count']} prompts; model_call=false; trading_enabled=false"
        )
    if report["status"] != "PASS":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
