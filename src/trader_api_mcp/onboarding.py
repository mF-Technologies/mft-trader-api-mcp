"""Create a local account template and validate issued connection settings."""

from __future__ import annotations

import argparse
import json
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from getpass import GetPassWarning, getpass
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values, set_key

from .account_files import (
    AccountRecoveryError,
    create_private_account_file,
    private_account_directory,
    replace_account_file,
)
from .config import ConfigError, Settings

ACCOUNT_TEMPLATE = """# Fill every empty field using your issued API Key Management settings.
# Keep this file local. Your AI host supplies its own model; no model key is needed.
TRADER_API_KEY=
TRADER_API_USERNAME=
TRADER_API_TRADE_KEY=
TRADER_API_WEB_PROXY_URL=
TRADER_API_FXSERVER_REST_URL=
TRADER_API_FXSERVER_WS_URL=
TRADER_API_PRICE_AGENT_WS_URL=
TRADER_API_CHART_SERVER_URL=

TRADER_MCP_ENABLE_TRADING=false
TRADER_MCP_CONFIRM_UNVERIFIED_ACCOUNT=false
TRADER_MCP_REQUIRE_CONFIRMATION=true
TRADER_MCP_JOURNAL_PATH=runtime/mcp-executions.json
TRADER_MCP_QUOTE_MAX_AGE_SECONDS=30
TRADER_MCP_BAR_GRACE_SECONDS=30
"""

_ACCOUNT_FIELDS = (
    ("TRADER_API_KEY", "API key with Read permission", True),
    ("TRADER_API_USERNAME", "Account username (username)", False),
    ("TRADER_API_TRADE_KEY", "Trade key (trade_key)", True),
    ("TRADER_API_WEB_PROXY_URL", "WebProxy REST URL (webproxy_endpoint)", False),
    ("TRADER_API_FXSERVER_REST_URL", "FxServer REST URL", False),
    ("TRADER_API_FXSERVER_WS_URL", "FxServer WebSocket URL (endpoint)", False),
    ("TRADER_API_PRICE_AGENT_WS_URL", "Price Agent WebSocket URL (price_agent_endpoint)", False),
    ("TRADER_API_CHART_SERVER_URL", "ChartServer REST URL", False),
)

_ENDPOINT_SCHEMES = {
    "TRADER_API_WEB_PROXY_URL": "https",
    "TRADER_API_FXSERVER_REST_URL": "https",
    "TRADER_API_FXSERVER_WS_URL": "wss",
    "TRADER_API_PRICE_AGENT_WS_URL": "wss",
    "TRADER_API_CHART_SERVER_URL": "https",
}


def _validate_endpoint(field: str, value: str) -> None:
    scheme = _ENDPOINT_SCHEMES[field]
    try:
        parsed = urlsplit(value)
        valid = (
            parsed.scheme == scheme and bool(parsed.hostname)
            and parsed.username is None and parsed.password is None
            and not parsed.query and not parsed.fragment
            and not any(character.isspace() or character in "<>" for character in value)
        )
        port = parsed.port
        valid = valid and (port is None or port > 0)
    except ValueError:
        valid = False
    if not valid:
        raise ConfigError(
            f"{field} must be an issued {scheme}:// URL without credentials or query."
        )


def create_account_file(path: Path, *, force: bool = False) -> Path:
    target = path.expanduser().absolute()
    if target.is_symlink():
        raise ConfigError("Refusing to overwrite a symbolic link.")
    target.parent.mkdir(parents=True, exist_ok=True)
    contents = ACCOUNT_TEMPLATE.encode("utf-8")
    if not force or not target.exists():
        create_private_account_file(target, contents)
    else:
        with private_account_directory(target.parent) as directory:
            temporary = directory / ".env"
            temporary.write_bytes(contents)
            replace_account_file(temporary, target)
    return target


def _validate_account_field(name: str, value: str) -> None:
    if name in _ENDPOINT_SCHEMES:
        _validate_endpoint(name, value)
    elif not value or not value.isprintable() or "<" in value or ">" in value:
        raise ConfigError(f"{name} must contain the value issued for your account.")


@dataclass(frozen=True)
class AccountDraft:
    path: Path
    target: Path
    original: bytes = field(repr=False)

    def save(self, verified: bytes) -> None:
        if self.target.is_symlink() or self.target.read_bytes() != self.original:
            raise ConfigError("The account file changed during setup. Review it and rerun setup.")
        if self.path.is_symlink() or self.path.read_bytes() != verified:
            raise ConfigError("The draft changed during the connection check. Review it and rerun.")
        replace_account_file(self.path, self.target)


@contextmanager
def stage_account_settings(path: Path) -> Iterator[AccountDraft]:
    if path.is_symlink():
        raise ConfigError("Choose a regular account file before editing settings in setup.")
    original = path.read_bytes()
    with private_account_directory(path.parent) as directory:
        draft = directory / ".env"
        draft.write_bytes(original)
        yield AccountDraft(draft, path, original)


def _fill_account_fields(path: Path, *, replace: str | None = None) -> None:
    if path.is_symlink():
        raise ConfigError("Open the linked account file in your editor to change its settings.")
    original = path.read_bytes()
    existing = dotenv_values(path, interpolate=False, encoding="utf-8-sig")
    updates: dict[str, str] = {}
    for name, label, secret in _ACCOUNT_FIELDS:
        current = (existing.get(name) or "").strip()
        if current and name != replace:
            try:
                _validate_account_field(name, current)
            except ConfigError as exc:
                print(exc)
            else:
                continue
        read = getpass if secret else input
        while True:
            value = read(f"{label}: ").strip()
            try:
                _validate_account_field(name, value)
            except ConfigError as exc:
                print(exc)
                continue
            updates[name] = value
            break
    if not updates:
        load_account_settings(path)
        return

    with private_account_directory(path.parent) as directory:
        temporary = directory / ".env"
        temporary.write_bytes(original)
        encoding = "utf-8-sig" if original.startswith(b"\xef\xbb\xbf") else "utf-8"
        for name, value in updates.items():
            # Use JSON's double-quoted escapes for values read literally by dotenv.
            set_key(temporary, name, json.dumps(value, ensure_ascii=False),
                    quote_mode="never", encoding=encoding)
        load_account_settings(temporary)
        if path.is_symlink() or path.read_bytes() != original:
            raise ConfigError("The account file changed during setup. Reopen it to review.")
        replace_account_file(temporary, path)


def _choose_account_field() -> str:
    for number, (_, label, _) in enumerate(_ACCOUNT_FIELDS, 1):
        print(f"{number}. {label}")
    while True:
        answer = input(f"Choose the field to update [1-{len(_ACCOUNT_FIELDS)}]: ").strip()
        for number, (name, _, _) in enumerate(_ACCOUNT_FIELDS, 1):
            if answer == str(number):
                return name
        print(f"Enter a number from 1 to {len(_ACCOUNT_FIELDS)}.")


def guide_account_settings(path: Path, *, repair: bool = False) -> bool:
    print("\nTrader account setup")
    print("Open API Key Management in your trading platform. Create a key with Read permission.")
    print("Keep the username, trade key and connection URLs from the same account.")
    if repair:
        print("1. Update one account field in this terminal")
        print("2. Edit the account file manually")
        print("3. Exit and discard unverified changes")
        default = "3"
        choices = "1, 2 or 3"
    else:
        print("1. Enter or correct settings in this terminal (API key and trade key are hidden)")
        print("2. Edit the account file manually")
        default = "1"
        choices = "1 or 2"
    while True:
        choice = input(f"Choose {choices} [{default}]: ").strip() or default
        if choice in {"1", "2"} or (repair and choice == "3"):
            break
        print(f"Enter {choices}.")
    if choice == "3":
        return False
    if choice != "2":
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", GetPassWarning)
                replace = _choose_account_field() if repair else None
                _fill_account_fields(path, replace=replace)
        except GetPassWarning:
            print("Hidden input is unavailable here. Enter your settings in your editor.")
        except AccountRecoveryError:
            raise
        except ConfigError as exc:
            print(f"Review your account settings. {exc}")
        else:
            print("Account settings ready to check.")
            return True
    print(f"Open {path} in your editor.")
    for name, label, _ in _ACCOUNT_FIELDS:
        print(f"  {name}  {label}")
    while True:
        input("Press Enter after saving the account settings (Ctrl+C to cancel): ")
        try:
            load_account_settings(path)
        except ConfigError as exc:
            print(f"Review your account settings. {exc}")
        else:
            return True


def load_account_settings(path: Path, *, journal_base: Path | None = None) -> Settings:
    settings = Settings.from_env(env_file=path, read_only=True, journal_base=journal_base)
    account_fields = {
        "TRADER_API_KEY": settings.api_key,
        "TRADER_API_USERNAME": settings.username,
        "TRADER_API_TRADE_KEY": settings.trade_key,
        "TRADER_API_WEB_PROXY_URL": settings.web_proxy_url,
        "TRADER_API_FXSERVER_REST_URL": settings.fxserver_rest_url,
        "TRADER_API_FXSERVER_WS_URL": settings.fxserver_ws_url,
        "TRADER_API_PRICE_AGENT_WS_URL": settings.price_agent_ws_url,
        "TRADER_API_CHART_SERVER_URL": settings.chart_server_url,
    }
    for name, value in account_fields.items():
        _validate_account_field(name, value)
    return settings


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Create a local read-only account template.")
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--force", action="store_true", help="Explicitly replace an existing file.")
    args = parser.parse_args(argv)
    try:
        create_account_file(args.env_file, force=args.force)
    except FileExistsError:
        parser.exit(2, "Configuration file exists; kept unchanged. Use --force to replace it.\n")
    except ConfigError as exc:
        parser.exit(2, f"Configuration error: {exc}\n")
    except OSError:
        parser.exit(2, "Cannot write the selected configuration file; check its location/access.\n")
    print("Account template created. Fill the empty fields using your issued settings.")


if __name__ == "__main__":
    main()
