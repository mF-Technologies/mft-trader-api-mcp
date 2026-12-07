import os
from pathlib import Path

import pytest

from trader_api_mcp.config import ConfigError, Settings


@pytest.mark.parametrize("source", ["saved", "explicit", "environment", "project", "partial"])
def test_account_selection_keeps_identity_in_one_source(tmp_path, monkeypatch, source):
    for key in os.environ:
        if key.startswith(("TRADER_API_", "TRADER_MCP_")):
            monkeypatch.delenv(key)
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.chdir(tmp_path)
    account = {
        "TRADER_API_KEY": "key", "TRADER_API_TRADE_KEY": "trade-key",
        **{f"TRADER_API_{name}": "https://example.invalid" for name in (
            "WEB_PROXY_URL", "FXSERVER_REST_URL", "FXSERVER_WS_URL", "PRICE_AGENT_WS_URL",
            "CHART_SERVER_URL",
        )},
    }

    def write_account(path, username):
        path.write_text("\n".join(f"{k}={v}" for k, v in {
            **account, "TRADER_API_USERNAME": username, "TRADER_MCP_ENABLE_TRADING": "true",
            "TRADER_MCP_CONFIRM_UNVERIFIED_ACCOUNT": "true",
        }.items()), encoding="utf-8")

    saved = home / ".mft-trader-api" / ".env"
    if source != "project":
        saved.parent.mkdir(parents=True)
        write_account(saved, "saved")
    write_account(tmp_path / ".env", "project")
    explicit = tmp_path / "explicit.env"
    write_account(explicit, "explicit")
    if source in {"environment", "explicit"}:
        for key, value in account.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setenv("TRADER_API_USERNAME", "environment")
    if source == "partial":
        monkeypatch.setenv("TRADER_API_USERNAME", "partial")
        with pytest.raises(ConfigError, match="Missing required settings"):
            Settings.from_env()
        return
    selected = Settings.from_env(env_file=explicit if source == "explicit" else None)
    assert selected.username == source
    assert selected.enable_trading is (source in {"explicit", "project"})
    if source == "saved":
        assert selected.journal_path == str(saved.parent / "runtime" / "mcp-executions.json")


@pytest.mark.parametrize("journal_override", [None, "carry-forward.json"])
def test_project_fallback_preserves_legacy_runtime_controls(
    tmp_path, monkeypatch, journal_override,
):
    for key in os.environ:
        if key.startswith(("TRADER_API_", "TRADER_MCP_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path / "unused-profile"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "unused-profile"))
    project = tmp_path / "project"
    working = project / "subdir"
    working.mkdir(parents=True)
    monkeypatch.chdir(working)
    account = project / ".env"
    account.write_text(
        "TRADER_API_KEY=key\n"
        "TRADER_API_USERNAME=project-user\n"
        "TRADER_API_TRADE_KEY=trade-key\n"
        "TRADER_API_WEB_PROXY_URL=https://example.invalid\n"
        "TRADER_API_FXSERVER_REST_URL=https://example.invalid\n"
        "TRADER_API_FXSERVER_WS_URL=wss://example.invalid\n"
        "TRADER_API_PRICE_AGENT_WS_URL=wss://example.invalid\n"
        "TRADER_API_CHART_SERVER_URL=https://example.invalid\n"
        "TRADER_MCP_ENABLE_TRADING=true\n"
        "TRADER_MCP_CONFIRM_UNVERIFIED_ACCOUNT=true\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("TRADER_MCP_ENABLE_TRADING", "false")
    monkeypatch.setenv("TRADER_MCP_QUOTE_MAX_AGE_SECONDS", "60")
    if journal_override is not None:
        monkeypatch.setenv("TRADER_MCP_JOURNAL_PATH", journal_override)

    fallback = Settings.from_env()
    assert fallback.username == "project-user"
    assert not fallback.enable_trading
    assert fallback.quote_max_age_seconds == 60
    assert Path(fallback.journal_path).resolve() == working / (
        journal_override or "runtime/mcp-executions.json"
    )
    explicit = Settings.from_env(env_file=account)
    assert explicit.enable_trading
    assert explicit.quote_max_age_seconds == 30
    assert Path(explicit.journal_path) == project / "runtime/mcp-executions.json"


def settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "environment": "demo",
        "api_key": "key",
        "username": "user",
        "trade_key": "trade",
        "web_proxy_url": "https://webproxy",
        "fxserver_rest_url": "https://fxserver",
        "fxserver_ws_url": "wss://fxserver/websocket",
        "price_agent_ws_url": "wss://price/websocket",
        "chart_server_url": "https://chart",
        "enable_trading": False,
        "require_confirmation": True,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize("label", ["demo", "live", "unverified"])
def test_trading_opt_in_does_not_depend_on_environment_label(label: str) -> None:
    settings(environment=label, enable_trading=True).validate()


def test_old_environment_config_cannot_claim_account_type(tmp_path) -> None:
    selected = tmp_path / ".env"
    selected.write_text("\n".join([
        "TRADER_API_ENVIRONMENT=demo", "TRADER_API_KEY=key", "TRADER_API_USERNAME=user",
        "TRADER_API_TRADE_KEY=trade", "TRADER_API_WEB_PROXY_URL=https://example.invalid",
        "TRADER_API_FXSERVER_REST_URL=https://example.invalid",
        "TRADER_API_FXSERVER_WS_URL=wss://example.invalid",
        "TRADER_API_PRICE_AGENT_WS_URL=wss://example.invalid",
        "TRADER_API_CHART_SERVER_URL=https://example.invalid",
    ]))
    config = Settings.from_env(env_file=selected)
    assert config.environment == "unverified"
    assert config.enable_trading is False
    assert config.require_confirmation is True


@pytest.mark.parametrize("legacy_label", [None, "demo"])
def test_legacy_trading_requires_new_account_type_opt_in(tmp_path, legacy_label) -> None:
    selected = tmp_path / "account.env"
    values = {
        "TRADER_API_KEY": "key", "TRADER_API_USERNAME": "user",
        "TRADER_API_TRADE_KEY": "trade", "TRADER_MCP_ENABLE_TRADING": "true",
        **{f"TRADER_API_{name}": "https://example.invalid" for name in (
            "WEB_PROXY_URL", "FXSERVER_REST_URL", "FXSERVER_WS_URL", "PRICE_AGENT_WS_URL",
            "CHART_SERVER_URL",
        )},
    }
    if legacy_label:
        values["TRADER_API_ENVIRONMENT"] = legacy_label

    def save() -> None:
        selected.write_text("\n".join(f"{key}={value}" for key, value in values.items()))

    save()
    with pytest.raises(ConfigError):
        Settings.from_env(env_file=selected)
    assert Settings.from_env(env_file=selected, read_only=True).enable_trading is False
    values.pop("TRADER_API_ENVIRONMENT", None)
    save()
    with pytest.raises(ConfigError, match="CONFIRM_UNVERIFIED_ACCOUNT"):
        Settings.from_env(env_file=selected)
    values["TRADER_MCP_CONFIRM_UNVERIFIED_ACCOUNT"] = "true"
    save()
    assert Settings.from_env(env_file=selected).enable_trading is True


@pytest.mark.parametrize("confirmation", ["false", "invalid"])
def test_trading_rejects_missing_or_invalid_account_confirmation(tmp_path, confirmation) -> None:
    selected = tmp_path / "account.env"
    selected.write_text("\n".join([
        "TRADER_MCP_ENABLE_TRADING=true",
        f"TRADER_MCP_CONFIRM_UNVERIFIED_ACCOUNT={confirmation}",
        "TRADER_API_KEY=key", "TRADER_API_USERNAME=user", "TRADER_API_TRADE_KEY=trade",
        *[f"TRADER_API_{name}=https://example.invalid" for name in (
            "WEB_PROXY_URL", "FXSERVER_REST_URL", "FXSERVER_WS_URL", "PRICE_AGENT_WS_URL",
            "CHART_SERVER_URL",
        )],
    ]))
    with pytest.raises(ConfigError, match="CONFIRM_UNVERIFIED_ACCOUNT"):
        Settings.from_env(env_file=selected)


def test_trading_requires_confirmation() -> None:
    with pytest.raises(ConfigError, match="REQUIRE_CONFIRMATION"):
        settings(enable_trading=True, require_confirmation=False).validate()


def test_read_only_demo_settings_are_valid() -> None:
    settings().validate()


@pytest.mark.parametrize("age", [0, -1, float("nan"), float("inf")])
def test_quote_age_policy_requires_finite_positive_limit(age: float) -> None:
    with pytest.raises(ConfigError, match="QUOTE_MAX_AGE"):
        settings(quote_max_age_seconds=age).validate()


@pytest.mark.parametrize("grace", [-1, float("nan"), float("inf")])
def test_bar_grace_requires_finite_nonnegative_limit(grace: float) -> None:
    with pytest.raises(ConfigError, match="BAR_GRACE"):
        settings(bar_grace_seconds=grace).validate()


def test_freshness_policy_is_read_from_selected_env(tmp_path) -> None:
    values = {
        "TRADER_API_KEY": "test-key", "TRADER_API_USERNAME": "test-user",
        "TRADER_API_TRADE_KEY": "test-trade",
        **{f"TRADER_API_{name}": "https://example.invalid" for name in (
            "WEB_PROXY_URL", "FXSERVER_REST_URL", "FXSERVER_WS_URL", "PRICE_AGENT_WS_URL",
            "CHART_SERVER_URL",
        )},
        "TRADER_MCP_QUOTE_MAX_AGE_SECONDS": "10",
        "TRADER_MCP_BAR_GRACE_SECONDS": "0",
    }
    selected = tmp_path / ".env"
    selected.write_text("\n".join(f"{key}={value}" for key, value in values.items()))
    config = Settings.from_env(env_file=selected)
    assert config.quote_max_age_seconds == 10
    assert config.bar_grace_seconds == 0
