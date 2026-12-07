from __future__ import annotations

import math
import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values, find_dotenv


class ConfigError(ValueError):
    """Raised when required local MCP configuration is missing or unsafe."""


def default_account_file() -> Path:
    return Path.home() / ".mft-trader-api" / ".env"


def discover_account_file() -> Path | None:
    profile = default_account_file()
    if profile.exists() or profile.is_symlink():
        return profile
    project_file = find_dotenv(usecwd=True)
    return Path(project_file) if project_file else None


@dataclass(frozen=True)
class Settings:
    environment: str
    api_key: str
    username: str
    trade_key: str
    web_proxy_url: str
    fxserver_rest_url: str
    fxserver_ws_url: str
    price_agent_ws_url: str
    chart_server_url: str
    enable_trading: bool
    require_confirmation: bool
    journal_path: str = "runtime/mcp-executions.json"
    quote_max_age_seconds: float = 30.0
    bar_grace_seconds: float = 30.0

    @classmethod
    def from_env(
        cls, *, env_file: Path | None = None, read_only: bool = False,
        journal_base: Path | None = None,
    ) -> Settings:
        project_fallback = False
        if env_file is None and not any(
            key.startswith("TRADER_API_") and key != "TRADER_API_ENVIRONMENT"
            for key in os.environ
        ):
            env_file = discover_account_file()
            if env_file is not None:
                project_fallback = env_file != default_account_file()
                # A bare launch must not inherit trading opt-in from the saved profile.
                read_only = read_only or not project_fallback
        if env_file is None:
            values: dict[str, str | None] = dict(os.environ)
        else:
            env_file = env_file.expanduser().resolve()
            if not env_file.is_file():
                raise ConfigError("The selected .env file does not exist or is not a file.")
            # The selected file owns account identity.
            values = dict(dotenv_values(env_file, interpolate=False, encoding="utf-8-sig"))
            if project_fallback:
                # Preserve runtime overrides and the obsolete-label guard for legacy scripts.
                values.update({
                    key: setting for key, setting in os.environ.items()
                    if key.startswith("TRADER_MCP_") or key == "TRADER_API_ENVIRONMENT"
                })

        def value(name: str, default: str = "") -> str:
            return (values.get(name, default) or "").strip()

        journal_path = value("TRADER_MCP_JOURNAL_PATH", "runtime/mcp-executions.json")
        # Legacy launches resolve relative execution journals from the working directory.
        if env_file is not None and not project_fallback:
            journal_path = str(((journal_base or env_file.parent) / journal_path).resolve())
        settings = cls(
            environment="unverified",
            api_key=value("TRADER_API_KEY"),
            username=value("TRADER_API_USERNAME"),
            trade_key=value("TRADER_API_TRADE_KEY"),
            web_proxy_url=value("TRADER_API_WEB_PROXY_URL"),
            fxserver_rest_url=value("TRADER_API_FXSERVER_REST_URL"),
            fxserver_ws_url=value("TRADER_API_FXSERVER_WS_URL"),
            price_agent_ws_url=value("TRADER_API_PRICE_AGENT_WS_URL"),
            chart_server_url=value("TRADER_API_CHART_SERVER_URL"),
            enable_trading=False if read_only else _boolean(
                "TRADER_MCP_ENABLE_TRADING", value("TRADER_MCP_ENABLE_TRADING", "false")
            ),
            require_confirmation=True if read_only else _boolean(
                "TRADER_MCP_REQUIRE_CONFIRMATION", value("TRADER_MCP_REQUIRE_CONFIRMATION", "true")
            ),
            journal_path=journal_path,
            quote_max_age_seconds=_seconds(
                "TRADER_MCP_QUOTE_MAX_AGE_SECONDS", value("TRADER_MCP_QUOTE_MAX_AGE_SECONDS", "30")
            ),
            bar_grace_seconds=_seconds(
                "TRADER_MCP_BAR_GRACE_SECONDS", value("TRADER_MCP_BAR_GRACE_SECONDS", "30")
            ),
        )
        if settings.enable_trading and value("TRADER_API_ENVIRONMENT"):
            raise ConfigError(
                "Remove the obsolete TRADER_API_ENVIRONMENT setting and independently "
                "confirm the intended account before enabling trading."
            )
        if settings.enable_trading and not _boolean(
            "TRADER_MCP_CONFIRM_UNVERIFIED_ACCOUNT",
            value("TRADER_MCP_CONFIRM_UNVERIFIED_ACCOUNT", "false"),
        ):
            raise ConfigError(
                "Trading requires TRADER_MCP_CONFIRM_UNVERIFIED_ACCOUNT=true after "
                "independently confirming the intended account."
            )
        settings.validate()
        return settings

    def validate(self) -> None:
        if not math.isfinite(self.quote_max_age_seconds) or self.quote_max_age_seconds <= 0:
            raise ConfigError("TRADER_MCP_QUOTE_MAX_AGE_SECONDS must be finite and positive.")
        if not math.isfinite(self.bar_grace_seconds) or self.bar_grace_seconds < 0:
            raise ConfigError("TRADER_MCP_BAR_GRACE_SECONDS must be finite and non-negative.")
        if self.environment not in {"demo", "live", "unverified"}:
            raise ConfigError("Unsupported account environment state.")
        required = {
            "TRADER_API_KEY": self.api_key,
            "TRADER_API_USERNAME": self.username,
            "TRADER_API_TRADE_KEY": self.trade_key,
            "TRADER_API_WEB_PROXY_URL": self.web_proxy_url,
            "TRADER_API_FXSERVER_REST_URL": self.fxserver_rest_url,
            "TRADER_API_FXSERVER_WS_URL": self.fxserver_ws_url,
            "TRADER_API_PRICE_AGENT_WS_URL": self.price_agent_ws_url,
            "TRADER_API_CHART_SERVER_URL": self.chart_server_url,
        }
        missing = [name for name, value in required.items() if not value]
        if missing:
            raise ConfigError("Missing required settings: " + ", ".join(missing))
        if self.enable_trading and not self.require_confirmation:
            raise ConfigError("Trading tools require TRADER_MCP_REQUIRE_CONFIRMATION=true.")


def _boolean(name: str, value: str) -> bool:
    value = value.lower()
    if value not in {"true", "false"}:
        raise ConfigError(f"{name} must be true or false.")
    return value == "true"


def _seconds(name: str, value: str) -> float:
    try:
        return float(value)
    except ValueError as error:
        raise ConfigError(f"{name} must be a number of seconds.") from error
