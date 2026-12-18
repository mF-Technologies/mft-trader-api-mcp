"""Guide local account setup, read-only checks and AI client configuration."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import re
import shlex
import sys
import tomllib
from contextlib import ExitStack
from pathlib import Path
from shutil import which
from typing import Literal

from dotenv import dotenv_values, set_key

from . import health_check, local_service
from .codex_config import codex_config_path, merge_codex_config
from .config import ConfigError, Settings, default_account_file
from .host_config import HTTP_HOSTS, Host, generate_config, validate_http_host
from .local_http import TOKEN_ENV, TRADE_TOKEN_ENV
from .onboarding import (
    AccountDraft,
    create_account_file,
    guide_account_settings,
    load_account_settings,
    stage_account_settings,
)

_HOST_LOCATIONS = {
    "codex": "~/.codex/config.toml",
    "claude-code": ".mcp.json in the folder you open with Claude Code",
    "cursor": "~/.cursor/mcp.json",
    "claude-desktop": "Settings > Developer > Edit Config",
    "claude": "Settings > Developer > Edit Config",
    "stdio": "your client's local stdio server settings",
    "openclaw": "the active OpenClaw profile's openclaw.json under mcp.servers",
    "hermes": "the active Hermes profile's config.yaml under mcp_servers (JSON is valid YAML)",
}
_ACCOUNT_CHECK_PROMPT = (
    "Show my account balance, open positions and working orders. Do not place a trade."
)
_CHECK_TIMEOUT = 124


def http_service_command(env_file: Path, host: Host, *, package_source: str | None,
                         http_port: int, action: str, allow_trading: bool = False,
                         launcher: Literal["python", "uvx"] = "uvx") -> str:
    if launcher == "python":
        args = ["trader-api-mcp-http", action]
        if env_file != default_account_file():
            args.extend(["--env-file", str(env_file)])
        if http_port != 8765:
            args.extend(["--port", str(http_port)])
    else:
        stdio = generate_config(host, env_file, launcher="uvx", package_source=package_source)
        if host == "codex":
            entry = tomllib.loads(stdio)["mcp_servers"]["mft-trader-api"]
        else:
            entry = json.loads(stdio)["mcpServers"]["mft-trader-api"]
        uvx_args = entry["args"][:entry["args"].index("trader-api-mcp")]
        args = [entry["command"], *uvx_args, "trader-api-mcp-http", action,
                "--env-file", str(env_file), "--port", str(http_port)]
    if allow_trading:
        args.append("--allow-trading")
    if sys.platform == "win32" and launcher == "python":
        return " ".join(args[:2] + [
            arg if re.fullmatch(r"[A-Za-z0-9-]+", arg) else "'" + arg.replace("'", "''") + "'"
            for arg in args[2:]
        ])
    if sys.platform == "win32":
        return "& " + " ".join("'" + arg.replace("'", "''") + "'" for arg in args)
    return shlex.join(args)


def choose_host() -> Host:
    for number, host in enumerate(HTTP_HOSTS, 1):
        print(f"{number}. {host}")
    while True:
        answer = input(f"Choose your AI host [1-{len(HTTP_HOSTS)}]: ").strip()
        if answer in {str(number) for number in range(1, len(HTTP_HOSTS) + 1)}:
            return HTTP_HOSTS[int(answer) - 1]
        print(f"Enter a number from 1 to {len(HTTP_HOSTS)}.")


def choose_trading_opt_in(path: Path) -> bool:
    print("\nConfirm the intended account independently before enabling trading.")
    print("1. I confirmed the account; enable trading")
    print("2. Continue read-only")
    while True:
        answer = input("Choose 1 or 2 [2]: ").strip()
        if answer in {"", "2"}:
            return False
        if answer == "1":
            encoding = "utf-8-sig" if path.read_bytes().startswith(b"\xef\xbb\xbf") else "utf-8"
            for key in ("TRADER_MCP_ENABLE_TRADING", "TRADER_MCP_CONFIRM_UNVERIFIED_ACCOUNT"):
                set_key(path, key, "true", quote_mode="never", encoding=encoding)
            return True
        print("Enter 1 or 2.")


def offer_codex_config_update(config: str) -> bool:
    path = codex_config_path()
    print(f"\nConnect Codex ({path})")
    print("1. Update config.toml and back up the existing file")
    print("2. Add settings manually")
    while True:
        answer = input("Choose 1 or 2 [1]: ").strip() or "1"
        if answer == "2":
            return False
        if answer == "1":
            break
        print("Enter 1 or 2.")
    try:
        backup = merge_codex_config(path, config)
    except (ConfigError, OSError):
        print("Could not safely update the Codex configuration. Follow the manual steps.")
        return False
    print(f"Codex MCP entry ready in {path}")
    if backup is not None:
        print(f"Backup: {backup}")
    return True


def print_client_launch(launch: str, host: Host) -> None:
    name = {"codex": "codex", "cursor": "cursor", "claude-code": "claude"}[host]
    # Never suggest a launcher from the extracted installer or project directory.
    cwd = Path.cwd().resolve()
    paths = [p for p in os.get_exec_path() if Path(p).is_absolute() and Path(p) != cwd]
    executable = which(name, path=os.pathsep.join(paths))
    if (not executable or not Path(executable).is_absolute()
            or Path(executable).resolve().parent == cwd):
        print(f"   {launch} -- CLIENT")
        print(f"   Replace CLIENT with the full path to your client ({name} not found on PATH).")
        return
    if host == "codex":
        print("   For Codex CLI (for Desktop, use the app executable instead):")
    if host in ("cursor", "claude-code"):
        print("   Run from your project folder:")
    quoted = ("'" + executable.replace("'", "''") + "'"
              if sys.platform == "win32" else shlex.quote(executable))
    print(f"   {launch} -- {quoted}" + (" ." if host == "cursor" else ""))


def persist_host_token(token_name: str, token: str) -> bool:
    """Make the local token visible to newly started Windows desktop clients."""
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE,
        ) as key:
            winreg.SetValueEx(key, token_name, 0, winreg.REG_SZ, token)
    except (ImportError, OSError):
        return False
    return True


def finish_codex_setup(config: str, *, http_launch: str | None = None) -> None:
    updated = offer_codex_config_update(config)
    print("\nNext steps")
    step = 1
    if not updated:
        print(f"1. Open {codex_config_path()} in your editor.")
        print("   Add [mcp_servers.mft-trader-api] or update its launch settings.")
        print("   Keep existing tool approval and access settings.")
        step += 1
    if http_launch is None:
        print(f"{step}. Restart Codex after the configuration is saved.")
    else:
        print(f"{step}. Close all Codex processes, then start Codex using this command:")
        print_client_launch(http_launch, "codex")
        print("   Terminal: after Codex starts, you can close this setup terminal.")
    print(f'{step + 1}. Open a new Codex chat and ask: "{_ACCOUNT_CHECK_PROMPT}"')
    if not updated:
        while True:
            answer = input("\nType show for the TOML, or press Enter to finish: ").strip().lower()
            if not answer:
                break
            if answer == "show":
                print(f"\n{config.rstrip()}\n")
                if http_launch is None:
                    print("After saving config.toml, restart Codex and try the "
                          "account check above.")
                else:
                    print("After saving config.toml, use the launch command above.")
                break


async def configure(
    env_file: Path, host: Host, *, contract: str | None = None,
    package_source: str | None = None, timeout_seconds: float = 120,
    draft: AccountDraft | None = None,
    transport: Literal["stdio", "http"] = "stdio", http_port: int = 8765,
    allow_trading: bool = False, launcher: Literal["python", "uvx"] = "uvx",
) -> int:
    check_file = draft.path if draft is not None else env_file
    if draft is not None and check_file.is_symlink():
        raise ConfigError("The draft must be a regular account file.")
    if draft is not None and transport == "http":
        local_service.set_saved_port(draft.path, http_port)
    verified = check_file.read_bytes() if draft is not None else b""
    load_account_settings(check_file)
    if allow_trading:
        settings = Settings.from_env(env_file=check_file, journal_base=env_file.parent)
        if not settings.enable_trading:
            raise ConfigError("Trading is not enabled in the selected account settings.")
    config = generate_config(
        host, env_file, launcher=launcher, package_source=package_source,
        account_draft=draft.path if draft is not None else None,
        transport=transport, http_port=http_port, allow_demo_trading=allow_trading,
    )
    scope = "account and market data" if contract is not None else "account connection"
    print(f"Checking {scope} (read-only; no trades)...", flush=True)
    try:
        async with asyncio.timeout(timeout_seconds):
            status = await health_check.run(check_file, contract=contract)
    except TimeoutError:
        print("Connection check timed out. No account or AI host settings were updated.")
        return _CHECK_TIMEOUT
    if status:
        print("Connection check failed. No account or AI host settings were updated.")
        return status
    if draft is not None:
        draft.save(verified)
        print(f"Verified account settings saved in {env_file}")
    if transport == "http" and draft is None:
        local_service.set_saved_port(env_file, http_port)
    launch = None
    if transport == "http":
        launch = http_service_command(env_file, host, package_source=package_source,
                                      http_port=http_port, action="launch",
                                      allow_trading=allow_trading, launcher=launcher)
        settings = Settings.from_env(env_file=env_file, read_only=not allow_trading)
        while True:
            try:
                service_state = await asyncio.to_thread(
                    local_service.start, env_file, settings, http_port,
                )
                break
            except local_service.JournalInUse as exc:
                if not (sys.stdin.isatty() and sys.stdout.isatty()):
                    raise
                print(exc)
                print("1. Retry starting the shared server")
                print("2. Exit setup")
                while True:
                    answer = input("Choose 1 or 2 [2]: ").strip()
                    if answer in {"", "1", "2"}:
                        break
                    print("Enter 1 or 2.")
                if answer != "1":
                    raise ConfigError(
                        "Shared server was not started; rerun setup when ready."
                    ) from None
        mode = "trading" if allow_trading else "read-only"
        print(f"\nShared {mode} HTTP server {service_state}.")
        token_name = TRADE_TOKEN_ENV if allow_trading else TOKEN_ENV
        token = dotenv_values(env_file, interpolate=False, encoding="utf-8-sig").get(token_name)
        if isinstance(token, str) and token and persist_host_token(token_name, token):
            print(f"AI client: saved {token_name} for newly started desktop clients.")
    interactive_codex = host == "codex" and sys.stdin.isatty() and sys.stdout.isatty()
    if interactive_codex:
        finish_codex_setup(config, http_launch=launch)
        return 0
    print(f"\nMerge this server entry into {_HOST_LOCATIONS[host]}; keep other settings:")
    print(config, end="")
    if contract is None:
        print("Market data was not checked. Choose an exact account contract code, "
              "then rerun setup with --contract to check quotes and M1 bars.")
    if launch is None:
        print("MCP server: configuration is ready; restart the AI client after saving it.")
        print("Restart your AI host. Market-data warnings do not mean the quote is fresh.")
    else:
        print("Terminal: the local MCP server is running in the background.")
        print("Terminal: setup is complete; you can close this terminal.")
        print("AI client: close existing client processes, then launch the client with:")
        print_client_launch(launch, host)
    print(f'Then ask: "{_ACCOUNT_CHECK_PROMPT}"')
    return 0


def _retry_timed_out_check() -> bool:
    print("1. Retry the read-only connection check")
    print("2. Exit without saving unverified changes")
    while True:
        answer = input("Choose 1 or 2 [2]: ").strip()
        if answer in {"", "1", "2"}:
            return answer == "1"
        print("Enter 1 or 2.")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", choices=HTTP_HOSTS)
    parser.add_argument("--env-file", type=Path,
                        help="Account file; defaults to ~/.mft-trader-api/.env.")
    parser.add_argument("--contract", help="Optional exact API contract code for market checks.")
    # Accept explicit HTTP from earlier candidate installers.
    parser.add_argument("--transport", choices=("http",), help=argparse.SUPPRESS)
    parser.add_argument("--http-port", type=int)
    parser.add_argument("--allow-trading", action="store_true",
                        help="Use explicitly enabled trading settings for local HTTP.")
    parser.add_argument("--package-source", help="Retained wheel path or hashed HTTPS wheel URL.")
    parser.add_argument("--launcher", choices=("python", "uvx"),
                        help="Select uvx when running setup from a temporary uvx environment.")
    parser.add_argument("--timeout-seconds", type=float, default=120)
    args = parser.parse_args(argv)
    launcher: Literal["python", "uvx"] = "python"
    if args.launcher == "uvx" or (args.launcher is None and args.package_source):
        launcher = "uvx"
    if not math.isfinite(args.timeout_seconds) or not 0 < args.timeout_seconds <= 600:
        parser.error("timeout-seconds must be finite, positive and at most 600.")
    # Windows can report NUL input as a character device; redirected output is not a UI.
    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    try:
        host = args.host
        if host is None and interactive:
            host = choose_host()
        if host is not None:
            validate_http_host(host, allow_trading=args.allow_trading)
        try:
            selected = args.env_file or default_account_file()
            selected = selected.expanduser().absolute()
        except RuntimeError as exc:
            raise ConfigError("Cannot determine your home folder; provide --env-file.") from exc
        try:
            create_account_file(selected)
        except FileExistsError:
            print(f"Using existing account file: {selected}")
            needs_edit = False
            try:
                load_account_settings(selected)
            except ConfigError:
                if not interactive:
                    raise
                needs_edit = True
        else:
            print(f"Account template created: {selected}")
            needs_edit = True
        if needs_edit and not interactive:
            print(f"Fill the settings from API Key Management in {selected}.")
            load_account_settings(selected)
        if host is None:
            raise ConfigError(f"Select --host from: {', '.join(HTTP_HOSTS)}.")
        with ExitStack() as drafts:
            draft = None
            if needs_edit:
                draft = drafts.enter_context(stage_account_settings(selected))
                guide_account_settings(draft.path)
            http_port = local_service.select_setup_port(selected, args.http_port)
            if args.http_port is None and local_service.saved_port(selected) != http_port:
                print(f"MCP server: selected free local HTTP port {http_port}.")
            allow_trading = args.allow_trading
            if allow_trading:
                values = dotenv_values(draft.path if draft else selected,
                                       interpolate=False, encoding="utf-8-sig")
                enabled = all((values.get(key) or "").strip().lower() == "true" for key in (
                    "TRADER_MCP_ENABLE_TRADING", "TRADER_MCP_CONFIRM_UNVERIFIED_ACCOUNT",
                ))
                if not enabled and interactive:
                    if draft is None:
                        draft = drafts.enter_context(stage_account_settings(selected))
                    allow_trading = choose_trading_opt_in(draft.path)
            while True:
                code = asyncio.run(configure(
                    selected, host, contract=args.contract, package_source=args.package_source,
                    timeout_seconds=args.timeout_seconds, draft=draft,
                    transport="http", http_port=http_port,
                    allow_trading=allow_trading, launcher=launcher,
                ))
                if not code:
                    break
                if not interactive:
                    print(f"Review {selected}, fix the reported problem, and rerun setup.")
                    break
                if code == _CHECK_TIMEOUT:
                    if _retry_timed_out_check():
                        continue
                    break
                if draft is None:
                    draft = drafts.enter_context(stage_account_settings(selected))
                if not guide_account_settings(draft.path, repair=True):
                    break
    except (KeyboardInterrupt, EOFError):
        parser.exit(130, "Setup interrupted; unverified changes were not saved.\n")
    except (ConfigError, ValueError) as exc:
        parser.exit(2, f"Configuration error: {exc}\n")
    except OSError:
        parser.exit(2, "Cannot access setup files/programs; check location and permissions.\n")
    except Exception as exc:
        _, details = health_check._failure_details(exc)
        parser.exit(1, f"Setup incomplete: {details}; review account and client settings.\n")
    raise SystemExit(code)


if __name__ == "__main__":
    main()
