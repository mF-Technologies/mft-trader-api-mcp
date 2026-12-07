"""Generate host configuration without copying credentials into it."""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Literal
from urllib.parse import unquote, urlsplit
from urllib.request import url2pathname

from . import __version__
from .local_http import ACCOUNT_HEADER, MODE_HEADER, TOKEN_ENV, TRADE_TOKEN_ENV, local_binding
from .onboarding import load_account_settings

Host = Literal[
    "codex", "claude-code", "cursor", "claude-desktop", "stdio", "claude", "openclaw", "hermes",
]
HOSTS = ("codex", "claude-code", "cursor", "claude-desktop", "stdio", "claude",
         "openclaw", "hermes")
HTTP_HOSTS: tuple[Host, ...] = ("codex", "cursor", "claude-code")
READ_ONLY_HOSTS = ("openclaw", "hermes")
SERVER_NAME = "mft-trader-api"
PACKAGE_NAME = "mft-trader-api-mcp"
PACKAGE_INDEX = "https://mf-technologies.github.io/Python-package-repositories/simple/"


def _require_persistent_path(path: Path, label: str) -> None:
    cache = os.environ.get("UV_CACHE_DIR")
    if cache:
        cache_path = Path(cache).expanduser()
    elif sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA")
        cache_path = (Path(local) if local else Path.home() / "AppData" / "Local") / "uv/cache"
    elif sys.platform == "darwin":
        cache_path = Path.home() / "Library/Caches/uv"
    else:
        xdg_cache = os.environ.get("XDG_CACHE_HOME")
        cache_path = (Path(xdg_cache) if xdg_cache else Path.home() / ".cache") / "uv"
    resolved = path.expanduser().resolve()
    if any(resolved.is_relative_to(root.resolve()) for root in (Path(sys.prefix), cache_path)):
        raise ValueError(f"Keep the {label} outside the uv cache/tool environment.")


def uvx_source(package_source: str | None = None) -> str:
    """Pin an installed index release or the original, retained candidate wheel."""
    if package_source is None:
        metadata = importlib.metadata.distribution(PACKAGE_NAME).read_text("direct_url.json")
        if metadata is None:
            return f"{PACKAGE_NAME}=={__version__}"
        direct = json.loads(metadata)
        if direct.get("dir_info") is not None or "archive_info" not in direct:
            raise ValueError("Source installs need --package-source pointing to a built wheel.")
        package_source = str(direct.get("url", ""))
        digest = direct["archive_info"].get("hashes", {}).get("sha256")
        if digest and not urlsplit(package_source).fragment:
            package_source += f"#sha256={digest}"
    if package_source.startswith(f"{PACKAGE_NAME} @ "):
        package_source = package_source.removeprefix(f"{PACKAGE_NAME} @ ")
    try:
        parsed = urlsplit(package_source)
    except ValueError as exc:
        raise ValueError("The package source is not a valid wheel path or URL.") from exc
    expected = f"mft_trader_api_mcp-{__version__}-"
    if parsed.scheme == "https":
        if (not parsed.hostname or parsed.username is not None or parsed.password is not None
                or parsed.query or not re.fullmatch(r"sha256=[a-fA-F0-9]{64}", parsed.fragment)
                or not unquote(parsed.path).split("/")[-1].startswith(expected)
                or not parsed.path.endswith(".whl")):
            raise ValueError("Use a version-matched HTTPS wheel URL with a SHA-256 fragment.")
        return f"{PACKAGE_NAME} @ {package_source}"
    if parsed.scheme == "file":
        if parsed.netloc:
            raise ValueError("Keep the candidate wheel in a local folder.")
        path = Path(url2pathname(parsed.path))
    else:
        path = Path(package_source)
    path = path.expanduser().resolve()
    if not path.is_file() or not path.name.startswith(expected) or path.suffix != ".whl":
        raise ValueError("Keep a version-matched candidate wheel outside its tool environment.")
    _require_persistent_path(path, "candidate wheel")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if parsed.scheme == "file" and parsed.fragment and parsed.fragment != f"sha256={digest}":
        raise ValueError("The candidate wheel does not match its recorded SHA-256.")
    # Explicit PEP 508 syntax keeps uv from treating a file-URL hash as part of the path.
    return f"{PACKAGE_NAME} @ {path.as_uri()}#sha256={digest}"


def validate_http_host(host: Host | None, *, allow_trading: bool = False) -> None:
    if host not in HTTP_HOSTS:
        raise ValueError(f"Choose a Local HTTP client: {', '.join(HTTP_HOSTS)}.")
    if host == "claude-code" and allow_trading:
        raise ValueError("Claude Code Local HTTP setup supports read-only access.")


def generate_config(
    host: Host, env_file: Path, *, allow_demo_trading: bool = False,
    launcher: Literal["python", "uvx"] = "python", package_source: str | None = None,
    account_draft: Path | None = None,
    transport: Literal["stdio", "http"] = "stdio", http_port: int = 8765,
) -> str:
    if transport == "http":
        validate_http_host(host, allow_trading=allow_demo_trading)
    if host in READ_ONLY_HOSTS and allow_demo_trading:
        raise ValueError(
            f"{host} configuration is read-only until its exact human approval path is verified."
        )
    env_file = env_file.expanduser().resolve()
    if not env_file.is_file():
        raise ValueError("Create and fill the selected .env file before generating host config.")
    _require_persistent_path(env_file, "account file")
    # Check draft contents against the permanent account and journal locations.
    settings = load_account_settings(account_draft or env_file, journal_base=env_file.parent)
    _require_persistent_path(Path(settings.journal_path), "execution journal")

    review_timeout = "tool_timeout_sec = 360\n" if allow_demo_trading else ""
    if transport == "http":
        if not 1 <= http_port <= 65535:
            raise ValueError("HTTP port must be between 1 and 65535.")
        binding = local_binding(settings)
        mode = "trading" if allow_demo_trading else "read-only"
        token_var = TRADE_TOKEN_ENV if allow_demo_trading else TOKEN_ENV
        url = f"http://127.0.0.1:{http_port}/mcp"
        if host == "codex":
            return (f"[mcp_servers.{SERVER_NAME}]\n"
                    f"url = {json.dumps(url)}\n"
                    f"bearer_token_env_var = {json.dumps(token_var)}\n"
                    f"http_headers = {{ {json.dumps(ACCOUNT_HEADER)} = {json.dumps(binding)}, "
                    f"{json.dumps(MODE_HEADER)} = {json.dumps(mode)} }}\n"
                    f"{review_timeout}")
        token_ref = f"${{{token_var}}}" if host == "claude-code" else f"${{env:{token_var}}}"
        http_entry: dict[str, object] = {
            "url": url, "headers": {"Authorization": f"Bearer {token_ref}",
                                    ACCOUNT_HEADER: binding, MODE_HEADER: mode},
        }
        if host == "claude-code":
            http_entry["type"] = "http"
        return json.dumps({"mcpServers": {SERVER_NAME: http_entry}}, indent=2) + "\n"
    # Resolving a venv's Python symlink would launch the base interpreter instead.
    command = str(Path(sys.executable).absolute())
    args = ["-m", "trader_api_mcp.server", "--env-file", str(env_file)]
    if launcher == "uvx":
        executable = shutil.which("uvx")
        if executable is None:
            raise ValueError("uvx is unavailable. Install/update uv, then open a new terminal.")
        command = str(Path(executable).absolute())
        args = [
            "--no-config", "--no-env-file", "--managed-python", "--python", "3.12",
            "--index", PACKAGE_INDEX, "--default-index", "https://pypi.org/simple",
            "--index-strategy", "first-index", "--from", uvx_source(package_source),
            "trader-api-mcp", "--env-file", str(env_file),
        ]
    if not allow_demo_trading:
        args.append("--read-only")
    if host == "openclaw":
        return json.dumps({"mcp": {"servers": {SERVER_NAME: {
            "command": command, "args": args, "transport": "stdio",
            "connectionTimeoutMs": 120_000, "requestTimeoutMs": 120_000,
        }}}}, indent=2, ensure_ascii=False) + "\n"
    if host == "hermes":
        # JSON is a YAML subset accepted by Hermes's config.yaml loader.
        return json.dumps({"mcp_servers": {SERVER_NAME: {
            "command": command, "args": args, "connect_timeout": 120, "timeout": 120,
            "trust": "untrusted",
        }}}, indent=2, ensure_ascii=False) + "\n"
    if host == "codex":
        startup = "startup_timeout_sec = 120\n" if launcher == "uvx" else ""
        return (
            f"[mcp_servers.{SERVER_NAME}]\n"
            f"command = {json.dumps(command, ensure_ascii=False)}\n"
            f"args = {json.dumps(args, ensure_ascii=False)}\n"
            f"{startup}"
            f"{review_timeout}"
        )
    if host in {"claude-code", "cursor", "claude-desktop", "claude", "stdio"}:
        entry: dict[str, object] = {"command": command, "args": args}
        if host in {"claude-code", "cursor"}:
            entry["type"] = "stdio"
        return json.dumps(
            entry if host == "stdio" else {"mcpServers": {SERVER_NAME: entry}},
            indent=2, ensure_ascii=False,
        ) + "\n"
    raise ValueError(f"Supported hosts: {', '.join(HOSTS)}.")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Generate Local HTTP client configuration.")
    parser.add_argument("--host", choices=HTTP_HOSTS, required=True)
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    # Preserve options from earlier explicit HTTP commands.
    parser.add_argument("--transport", choices=("http",), help=argparse.SUPPRESS)
    parser.add_argument("--launcher", choices=("python", "uvx"), help=argparse.SUPPRESS)
    parser.add_argument("--package-source", help=argparse.SUPPRESS)
    parser.add_argument("--http-port", type=int, default=8765)
    parser.add_argument(
        "--allow-trading", action="store_true",
        help="Allow explicitly enabled trading; server confirmation is still required.",
    )
    parser.add_argument("--allow-demo-trading", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.allow_demo_trading:
        parser.error(
            "--allow-demo-trading is obsolete; confirm the account and use --allow-trading."
        )
    try:
        print(generate_config(args.host, args.env_file, allow_demo_trading=args.allow_trading,
                              transport="http", http_port=args.http_port),
              end="")
    except ValueError as exc:
        parser.exit(2, f"Configuration error: {exc}\n")


if __name__ == "__main__":
    main()
