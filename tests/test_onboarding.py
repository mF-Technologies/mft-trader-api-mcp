import sys
from contextlib import asynccontextmanager, nullcontext
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from requests.exceptions import ConnectTimeout

from trader_api_mcp import account_files, health_check, onboarding
from trader_api_mcp.backend import TraderBackend
from trader_api_mcp.config import ConfigError
from trader_api_mcp.onboarding import (
    ACCOUNT_TEMPLATE,
    create_account_file,
    load_account_settings,
    main,
)
from trader_api_mcp.trader_client import ApiError


@pytest.fixture
def account_file(tmp_path):
    path = create_account_file(tmp_path / "account settings" / ".env")
    fields = {
        "KEY": "SECRET-CANARY", "USERNAME": "account-canary", "TRADE_KEY": "trade-canary",
        "WEB_PROXY_URL": "https://example.invalid/wp",
        "FXSERVER_REST_URL": "https://example.invalid/fapi",
        "FXSERVER_WS_URL": "wss://example.invalid/fx",
        "PRICE_AGENT_WS_URL": "wss://example.invalid/price",
        "CHART_SERVER_URL": "https://example.invalid/chart",
    }
    text = path.read_text(encoding="utf-8")
    for field, value in fields.items():
        text = text.replace(f"TRADER_API_{field}=\n", f"TRADER_API_{field}={value}\n")
    path.write_text(text, encoding="utf-8")
    return path


def test_template_is_account_only_and_existing_credentials_are_preserved(account_file, capsys):
    previous = account_file.read_bytes()
    with pytest.raises(SystemExit) as error:
        main(["--env-file", str(account_file)])
    assert error.value.code == 2
    assert account_file.read_bytes() == previous
    assert "SECRET-CANARY" not in capsys.readouterr().err
    assert "OPENAI_API_KEY" not in ACCOUNT_TEMPLATE
    assert "TELEGRAM_" not in ACCOUNT_TEMPLATE
    assert "ENABLE_TRADING=false" in ACCOUNT_TEMPLATE


def test_explicit_force_replaces_only_selected_file(account_file):
    other = account_file.parent / "other.env"
    other.write_text("preserve", encoding="utf-8")
    main(["--env-file", str(account_file), "--force"])
    assert account_file.read_text(encoding="utf-8") == ACCOUNT_TEMPLATE
    assert other.read_text(encoding="utf-8") == "preserve"


@pytest.mark.skipif(sys.platform != "win32", reason="Exercises Windows inherited ACLs")
def test_windows_drafts_and_rewrites_keep_credentials_private(tmp_path, monkeypatch):
    security = import_module("win32security")
    access = security.DACL_SECURITY_INFORMATION

    def acl(path):
        return security.GetNamedSecurityInfo(str(path), security.SE_FILE_OBJECT, access)

    def sddl(path):
        return security.ConvertSecurityDescriptorToStringSecurityDescriptor(
            acl(path), security.SDDL_REVISION_1, access,
        )

    parent_acl = acl(tmp_path).GetSecurityDescriptorDacl()
    everyone = security.ConvertStringSidToSid("S-1-1-0")
    parent_acl.AddAccessAllowedAceEx(
        security.ACL_REVISION_DS, security.OBJECT_INHERIT_ACE | security.CONTAINER_INHERIT_ACE,
        0x120089, everyone,
    )
    security.SetNamedSecurityInfo(
        str(tmp_path), security.SE_FILE_OBJECT, access, None, None, parent_acl, None,
    )
    assert ";;;WD)" in sddl(tmp_path)
    account = create_account_file(tmp_path / ".env")
    assert ";;;WD)" not in sddl(account)
    # Keep an extra explicit entry to distinguish preserving the ACL from replacing it.
    original_acl = acl(account).GetSecurityDescriptorDacl()
    original_acl.AddAccessAllowedAce(
        security.ACL_REVISION_DS, 0x120089, security.ConvertStringSidToSid("S-1-5-32-544"),
    )
    security.SetNamedSecurityInfo(
        str(account), security.SE_FILE_OBJECT, access, None, None, original_acl, None,
    )
    original_sddl = sddl(account)
    original_set_key = onboarding.set_key

    def checked_set_key(path, *args, **kwargs):
        assert ";;;WD)" not in sddl(path.parent)
        assert ";;;WD)" not in sddl(path)
        return original_set_key(path, *args, **kwargs)

    monkeypatch.setattr(onboarding, "set_key", checked_set_key)
    answers = iter([
        "1", "fixture", "https://example.invalid/wp", "https://example.invalid/fapi",
        "wss://example.invalid/fx", "wss://example.invalid/price", "https://example.invalid/chart",
    ])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    monkeypatch.setattr(onboarding, "getpass", lambda prompt: "synthetic-key")
    with onboarding.stage_account_settings(account) as draft:
        assert ";;;WD)" not in sddl(draft.path)
        assert onboarding.guide_account_settings(draft.path)
        assert ";;;WD)" not in sddl(draft.path)
        assert sddl(account) == original_sddl
        draft.save(draft.path.read_bytes())

    assert sddl(account) == original_sddl
    assert load_account_settings(account).api_key == "synthetic-key"
    assert not list(tmp_path.glob(".env.account-*"))


@pytest.mark.skipif(sys.platform != "win32", reason="Exercises Windows account recovery")
@pytest.mark.parametrize("failure", [
    "unchanged", "displaced", "target_recreated", "nested_target_recreated",
])
def test_windows_replace_failure_restores_or_retains_the_original(
    tmp_path, monkeypatch, failure,
):
    retained = failure.endswith("target_recreated")
    error_type = account_files.AccountRecoveryError if retained else ConfigError
    backup_paths = []

    def replacement_fails(source, target, backup):
        assert source.exists()
        assert backup.parent.parent == target.parent
        backup_paths.append(backup)
        if failure != "unchanged":
            target.rename(backup)
            if retained:
                target.write_bytes(b"concurrent-edit")
        raise OSError(1176 if failure == "unchanged" else 1177, "synthetic ReplaceFileW error")

    monkeypatch.setattr(account_files, "_replace_windows_file", replacement_fails)
    directory = (
        account_files.private_account_directory(tmp_path)
        if failure.startswith("nested_") else nullcontext(tmp_path)
    )
    with pytest.raises(error_type) as error, directory as parent:
        target = parent / ".env"
        account_files.create_private_account_file(target, b"synthetic-original")
        with onboarding.stage_account_settings(target) as draft:
            draft.path.write_bytes(b"synthetic-replacement")
            draft.save(draft.path.read_bytes())

    backup, = backup_paths
    assert "synthetic-original" not in str(error.value)
    if retained:
        assert target.read_bytes() == b"concurrent-edit"
        assert backup.read_bytes() == b"synthetic-original"
        assert str(backup) in str(error.value)
    else:
        assert target.read_bytes() == b"synthetic-original"
        assert not list(tmp_path.glob(".env.account-*"))


@pytest.mark.skipif(sys.platform != "win32", reason="Exercises native Windows sharing failure")
def test_windows_sharing_failure_keeps_original_and_cleans_up(tmp_path):
    win32file = import_module("win32file")
    win32con = import_module("win32con")
    target = tmp_path / ".env"
    account_files.create_private_account_file(target, b"synthetic-original")

    with onboarding.stage_account_settings(target) as draft:
        draft.path.write_bytes(b"synthetic-replacement")
        handle = win32file.CreateFile(
            str(target), win32con.GENERIC_READ, win32con.FILE_SHARE_READ, None,
            win32con.OPEN_EXISTING, win32con.FILE_ATTRIBUTE_NORMAL, None,
        )
        try:
            with pytest.raises(ConfigError, match="Could not replace"):
                draft.save(draft.path.read_bytes())
        finally:
            handle.Close()

    assert target.read_bytes() == b"synthetic-original"
    assert not list(tmp_path.glob(".env.account-*"))


def test_guided_entry_hides_keys_and_preserves_existing_values(tmp_path, monkeypatch, capsys):
    path = create_account_file(tmp_path / ".env")
    original = path.read_text(encoding="utf-8") + "# custom settings\nTRADER_CUSTOM_VALUE=keep\n"
    original = original.replace("TRADER_API_USERNAME=\n", "TRADER_API_USERNAME=existing\n")
    path.write_text(original, encoding="utf-8")
    secrets = iter(["key-canary-'\\x", "trade-canary"])
    entered = iter(["1", "https://example.invalid/wp", "https://example.invalid/fapi",
                    "wss://example.invalid/fx", "wss://example.invalid/price",
                    "https://example.invalid/chart"])
    monkeypatch.setattr(onboarding, "getpass", lambda prompt: next(secrets))
    monkeypatch.setattr("builtins.input", lambda prompt: next(entered))

    onboarding.guide_account_settings(path)

    settings = load_account_settings(path)
    assert settings.api_key == "key-canary-'\\x"
    assert settings.trade_key == "trade-canary"
    assert settings.username == "existing"
    assert "# custom settings\nTRADER_CUSTOM_VALUE=keep" in path.read_text(encoding="utf-8")
    assert "key-canary" not in capsys.readouterr().out


def test_cancelled_guided_entry_keeps_original_file(tmp_path, monkeypatch):
    path = create_account_file(tmp_path / ".env")
    original = path.read_bytes()
    monkeypatch.setattr("builtins.input", lambda prompt: "1")

    def cancel(prompt):
        raise KeyboardInterrupt

    monkeypatch.setattr(onboarding, "getpass", cancel)
    with pytest.raises(KeyboardInterrupt):
        onboarding.guide_account_settings(path)
    assert path.read_bytes() == original


def test_guided_entry_reprompts_only_the_invalid_url(tmp_path, monkeypatch, capsys):
    path = create_account_file(tmp_path / ".env")
    answers = iter([
        "1", "preview-user", "1234", "https://example.invalid/wp",
        "https://example.invalid/fapi", "https://example.invalid/fx",
        "wss://example.invalid/fx", "wss://example.invalid/price", "https://example.invalid/chart",
    ])
    key_prompts = []
    visible_prompts = []

    def read_visible(prompt):
        visible_prompts.append(prompt)
        return next(answers)

    def read_key(prompt):
        key_prompts.append(prompt)
        return "preview-key"

    monkeypatch.setattr(onboarding, "getpass", read_key)
    monkeypatch.setattr("builtins.input", read_visible)
    onboarding.guide_account_settings(path)

    settings = load_account_settings(path)
    assert settings.username == "preview-user"
    assert settings.web_proxy_url == "https://example.invalid/wp"
    assert settings.fxserver_ws_url == "wss://example.invalid/fx"
    assert len(key_prompts) == 2
    assert sum("WebProxy" in prompt for prompt in visible_prompts) == 2
    assert sum("FxServer WebSocket" in prompt for prompt in visible_prompts) == 2
    output = capsys.readouterr().out
    assert "issued https://" in output
    assert "issued wss://" in output
    assert "1234" not in output


def test_guided_entry_corrects_existing_invalid_fields(tmp_path, account_file, monkeypatch, capsys):
    path = tmp_path / ".env"
    original = account_file.read_text(encoding="utf-8")
    original = original.replace("https://example.invalid/wp", "invalid-url-canary")
    original = original.replace("SECRET-CANARY", "<placeholder>")
    original = original.replace("TRADER_API_TRADE_KEY=trade-canary", "TRADER_API_TRADE_KEY=")
    path.write_text(original, encoding="utf-8")
    prompts = []
    answers = iter(["1", "https://example.invalid/wp"])
    secrets = iter(["replacement-key-canary", "replacement-trade-key-canary"])

    def read_visible(prompt):
        prompts.append(prompt)
        return next(answers)

    monkeypatch.setattr("builtins.input", read_visible)
    monkeypatch.setattr(onboarding, "getpass", lambda prompt: next(secrets))
    onboarding.guide_account_settings(path)

    settings = load_account_settings(path)
    assert settings.api_key == "replacement-key-canary"
    assert settings.trade_key == "replacement-trade-key-canary"
    assert settings.username == "account-canary"
    assert settings.web_proxy_url == "https://example.invalid/wp"
    assert settings.fxserver_rest_url == "https://example.invalid/fapi"
    assert len(prompts) == 2
    assert "WebProxy" in prompts[1]
    output = capsys.readouterr().out
    assert "TRADER_API_WEB_PROXY_URL" in output
    assert "invalid-url-canary" not in output
    assert "replacement-key-canary" not in output


def test_manual_entry_can_resume_after_enter_on_an_empty_file(
    tmp_path, account_file, monkeypatch, capsys,
):
    path = create_account_file(tmp_path / ".env")
    attempts = 0

    def read_visible(prompt):
        nonlocal attempts
        if prompt.startswith("Choose"):
            return "2"
        attempts += 1
        if attempts == 2:
            path.write_bytes(account_file.read_bytes())
        assert attempts <= 2
        return ""

    monkeypatch.setattr("builtins.input", read_visible)
    onboarding.guide_account_settings(path)
    assert attempts == 2
    assert "Missing required settings" in capsys.readouterr().out
    assert path.read_bytes() == account_file.read_bytes()


def test_account_load_uses_selected_file_and_stable_journal(account_file, monkeypatch, tmp_path):
    monkeypatch.setenv("TRADER_API_KEY", "wrong-account")
    monkeypatch.setenv("OPENAI_API_KEY", "irrelevant-model-key")
    monkeypatch.chdir(tmp_path)
    settings = load_account_settings(account_file)
    assert settings.api_key == "SECRET-CANARY"
    assert not settings.enable_trading
    assert settings.require_confirmation
    assert Path(settings.journal_path) == account_file.parent / "runtime/mcp-executions.json"
    assert not Path(settings.journal_path).exists()


@pytest.mark.parametrize("value", [
    "http://example.invalid/SECRET-CANARY", "https://user:SECRET-CANARY@example.invalid",
    "https://example.invalid?token=SECRET-CANARY", "https://example.invalid:SECRET-CANARY",
    "https://<YOUR_HOST>", "SECRET-CANARY",
])
def test_malformed_endpoint_reports_field_without_value(account_file, value):
    text = account_file.read_text(encoding="utf-8")
    account_file.write_text(text.replace("https://example.invalid/wp", value), encoding="utf-8")
    with pytest.raises(ConfigError) as error:
        load_account_settings(account_file)
    assert "TRADER_API_WEB_PROXY_URL" in str(error.value)
    assert "SECRET-CANARY" not in str(error.value)


def test_missing_account_field_never_falls_back(account_file, monkeypatch):
    text = account_file.read_text(encoding="utf-8")
    account_file.write_text(text.replace("TRADER_API_KEY=SECRET-CANARY\n", ""), encoding="utf-8")
    monkeypatch.setenv("TRADER_API_KEY", "fallback-secret")
    with pytest.raises(ConfigError, match="TRADER_API_KEY"):
        load_account_settings(account_file)


@pytest.mark.parametrize(("message", "status", "category"), [
    ("HTTP 401 SECRET-CANARY stale quote", "error", "authentication"),
    ("HTTP 403 SECRET-CANARY", "error", "authentication"),
    ("HTTP 502 SECRET-CANARY no fresh quote", "error", "transport"),
    ("Client is not connected SECRET-CANARY", "error", "transport"),
    ("Trader API request failed: POST /api/tokens/auth SECRET-CANARY", "error", "transport"),
    ("Shared price stream stopped updating; restart the process.", "error", "transport"),
    ("Price update listener is unavailable; refusing cached quote.", "error", "transport"),
    ("Price Agent authentication or connection request failed. SECRET-CANARY",
     "error", "authentication_or_transport"),
    ("HTTP 401 Price Agent authentication or connection request failed.",
     "error", "authentication"),
    ("HTTP 502 Price Agent authentication or connection request failed.",
     "error", "transport"),
    ("No fresh quote SECRET-CANARY", "warning", "data_unavailable"),
    ("stale quote SECRET-CANARY", "warning", "data_unavailable"),
    ("HTTP 400 SECRET-CANARY", "error", "api"),
])
def test_health_errors_are_classified_without_backend_contents(message, status, category):
    actual_status, details = health_check._failure_details(
        RuntimeError(message), quote_warning_ok=True,
    )
    assert actual_status == status
    assert f"category={category}" in details
    assert "SECRET-CANARY" not in details


async def test_sdk_timeout_remains_ambiguous_after_backend_and_mcp_boundaries(account_file):
    backend = TraderBackend(load_account_settings(account_file))
    backend._price_session = AsyncMock()
    backend._price_session.get_quote.side_effect = ConnectTimeout("SECRET-CANARY")
    with pytest.raises(ApiError) as error:
        await backend.latest_quote("USDJPY")
    result = SimpleNamespace(
        isError=True, content=[SimpleNamespace(text=str(error.value))],
    )
    with pytest.raises(RuntimeError) as tool_error:
        health_check._payload(result)
    status, details = health_check._failure_details(tool_error.value, quote_warning_ok=True)
    assert status == "error"
    assert details == "category=authentication_or_transport"
    assert "SECRET-CANARY" not in details


def test_health_total_timeout_is_bounded_and_not_a_market_warning(monkeypatch, capsys):
    async def stuck(*args, **kwargs):
        import asyncio
        await asyncio.Event().wait()

    monkeypatch.setattr(health_check, "run", stuck)
    with pytest.raises(SystemExit) as error:
        health_check.main(["--contract", "USDJPY", "--timeout-seconds", "0.01"])
    assert error.value.code == 1
    assert "category=transport" in capsys.readouterr().err


def test_health_defaults_to_the_saved_account_file(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    profile = tmp_path / ".mft-trader-api" / ".env"
    profile.parent.mkdir()
    profile.touch()
    check = AsyncMock(return_value=0)
    monkeypatch.setattr(health_check, "run", check)
    with pytest.raises(SystemExit) as error:
        health_check.main([])
    assert error.value.code == 0
    check.assert_awaited_once_with(profile, contract=None, bar_count=50)


def test_interrupted_health_check_does_not_report_success(monkeypatch, capsys):
    def interrupted(coroutine):
        coroutine.close()
        raise KeyboardInterrupt

    monkeypatch.setattr(health_check.asyncio, "run", interrupted)
    with pytest.raises(SystemExit) as error:
        health_check.main(["--contract", "USDJPY"])
    assert error.value.code == 130
    output = capsys.readouterr()
    assert "no complete result" in output.err
    assert "status=ok" not in output.out + output.err


def test_unfilled_template_reports_config_error_without_connection(tmp_path, capsys, monkeypatch):
    selected = create_account_file(tmp_path / ".env")

    def forbidden(*args, **kwargs):
        raise AssertionError("Unfilled settings must fail before starting a server")

    monkeypatch.setattr(health_check, "stdio_client", forbidden)
    with pytest.raises(SystemExit) as error:
        health_check.main(["--contract", "USDJPY", "--env-file", str(selected)])
    assert error.value.code == 2
    assert "TRADER_API_KEY" in capsys.readouterr().err


@pytest.mark.parametrize(("message", "expected_exit", "category"), [
    ("HTTP 401 SECRET-CANARY stale quote", 1, "authentication"),
    ("HTTP 502 SECRET-CANARY no fresh quote", 1, "transport"),
    ("Price update listener is unavailable; refusing cached quote. SECRET-CANARY",
     1, "transport"),
    ("Price Agent authentication or connection request failed. SECRET-CANARY",
     1, "authentication_or_transport"),
    ("No fresh quote SECRET-CANARY", 0, "data_unavailable"),
])
async def test_health_flow_redacts_tool_errors_and_keeps_journal(
    account_file, monkeypatch, capsys, message, expected_exit, category,
):
    journal = account_file.parent / "runtime/mcp-executions.json"
    journal.parent.mkdir()
    journal.write_text("unresolved-journal-canary", encoding="utf-8")
    payloads = {
        "get_account_snapshot": {"positions": [], "orders": {}},
        "get_contract_settings": [{"market": "USDJPY"}],
        "get_latest_quote": {},
        "get_historical_bars": {"bars": [{"time_ms": 1}], "freshness": {"status": "FRESH"}},
        "get_trading_hours": [], "get_open_positions": [], "get_working_orders": {},
        "get_market_status": {},
    }

    class Session:
        async def initialize(self):
            return None

        async def list_tools(self):
            return SimpleNamespace(tools=[SimpleNamespace(name=name) for name in payloads])

        async def call_tool(self, name, arguments):
            assert not name.startswith(("prepare_", "execute_"))
            return SimpleNamespace(
                isError=name == "get_latest_quote", structuredContent=payloads[name],
                content=[SimpleNamespace(text=message)] if name == "get_latest_quote" else [],
            )

    @asynccontextmanager
    async def stdio(parameters):
        assert "--read-only" in parameters.args
        assert str(journal) not in parameters.args
        assert "OPENAI_API_KEY" not in parameters.env
        yield None, None

    @asynccontextmanager
    async def session(read, write):
        yield Session()

    monkeypatch.setenv("OPENAI_API_KEY", "model-secret-canary")
    monkeypatch.setattr(health_check, "stdio_client", stdio)
    monkeypatch.setattr(health_check, "ClientSession", session)
    assert await health_check.run(account_file, contract="USDJPY") == expected_exit
    output = capsys.readouterr()
    assert f"category={category}" in output.out
    assert "SECRET-CANARY" not in output.out + output.err
    assert "model-secret-canary" not in output.out + output.err
    assert "market_state=CLOSED" not in output.out
    assert journal.read_text(encoding="utf-8") == "unresolved-journal-canary"
