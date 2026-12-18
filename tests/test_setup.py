import tomllib
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from trader_api_mcp import host_config, onboarding, setup
from trader_api_mcp.config import Settings
from trader_api_mcp.health_check import select_contract
from trader_api_mcp.local_http import local_binding
from trader_api_mcp.onboarding import ACCOUNT_TEMPLATE


@pytest.mark.parametrize("host,name", [
    ("codex", "codex"), ("cursor", "cursor"), ("claude-code", "claude"),
])
def test_launch_uses_selected_client(tmp_path, monkeypatch, capsys, host, name):
    executable = tmp_path / "User's Apps" / name

    def find(command, *, path):
        assert command == name
        assert str(Path.cwd()) not in path.split(setup.os.pathsep)
        return str(executable)

    monkeypatch.setattr(setup, "which", find)
    command = "trader-api-mcp-http launch --port 9876"
    setup.print_client_launch(command, host)
    line = capsys.readouterr().out.splitlines()[-1].strip()
    if setup.sys.platform == "win32":
        quoted = "'" + str(executable).replace("'", "''") + "'"
        assert line == f"{command} -- {quoted}" + (" ." if host == "cursor" else "")
    else:
        assert setup.shlex.split(line) == [
            *command.split(), "--", str(executable), *(["."] if host == "cursor" else []),
        ]


def test_missing_client_keeps_manual_launch(monkeypatch, capsys):
    monkeypatch.setattr(setup, "which", lambda *a, **kw: None)
    setup.print_client_launch("launch", "cursor")
    assert "launch -- CLIENT" in capsys.readouterr().out


@pytest.fixture
def selected(tmp_path):
    path = tmp_path / "account settings" / ".env"
    path.parent.mkdir()
    text = ACCOUNT_TEMPLATE
    for field, value in {
        "KEY": "SECRET-CANARY", "USERNAME": "username-canary", "TRADE_KEY": "trade-canary",
        "WEB_PROXY_URL": "https://example.invalid/wp",
        "FXSERVER_REST_URL": "https://example.invalid/fapi",
        "FXSERVER_WS_URL": "wss://example.invalid/fx",
        "PRICE_AGENT_WS_URL": "wss://example.invalid/price",
        "CHART_SERVER_URL": "https://example.invalid/chart",
    }.items():
        text = text.replace(f"TRADER_API_{field}=\n", f"TRADER_API_{field}={value}\n")
    path.write_text(text, encoding="utf-8")
    return path


def test_noninteractive_first_setup_creates_template_without_claiming_success(tmp_path, capsys):
    selected = tmp_path / ".env"
    with pytest.raises(SystemExit) as error:
        setup.main(["--host", "codex", "--env-file", str(selected)])
    assert error.value.code == 2
    assert selected.read_text(encoding="utf-8") == ACCOUNT_TEMPLATE
    output = capsys.readouterr()
    assert "Missing required settings" in output.err
    assert "Restart your AI host" not in output.out


def test_explicit_account_path_does_not_require_home_directory(tmp_path, monkeypatch):
    from pathlib import Path

    def missing_home():
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(Path, "home", missing_home)
    selected = tmp_path / ".env"
    with pytest.raises(SystemExit) as error:
        setup.main(["--host", "codex", "--env-file", str(selected)])
    assert error.value.code == 2
    assert selected.is_file()


@pytest.mark.parametrize("health_status", [0, 1])
def test_repeat_setup_preserves_account_and_unresolved_journal(
    selected, monkeypatch, capsys, health_status,
):
    journal = selected.parent / "runtime" / "mcp-executions.json"
    journal.parent.mkdir()
    journal.write_text('{"unresolved": "synthetic-intent"}', encoding="utf-8")
    before = selected.read_bytes(), journal.read_bytes()
    monkeypatch.setattr(setup.local_service, "start", lambda *args: "started")
    check = AsyncMock(return_value=health_status)
    monkeypatch.setattr(setup.health_check, "run", check)
    for _ in range(2):
        with pytest.raises(SystemExit) as error:
            setup.main(["--host", "cursor", "--env-file", str(selected)])
        assert error.value.code == health_status
    expected_account = before[0]
    if health_status == 0:
        newline = b"\r\n" if b"\r\n" in before[0] else b"\n"
        expected_account = expected_account + (
            f"TRADER_MCP_HTTP_PORT={setup.local_service.saved_port(selected)}"
        ).encode() + newline
    assert (selected.read_bytes(), journal.read_bytes()) == (expected_account, before[1])
    assert check.call_count == 2
    assert check.call_args.kwargs["contract"] is None
    output = capsys.readouterr()
    assert "SECRET-CANARY" not in output.out + output.err
    assert ("Shared read-only HTTP server started" in output.out) == (health_status == 0)


async def test_setup_timeout_sanitizes_error_and_does_not_print_host_config(
    selected, monkeypatch, capsys,
):
    import asyncio

    async def slow_check(*args, **kwargs):
        await asyncio.sleep(1)
        return 0

    monkeypatch.setattr(setup, "generate_config", lambda *args, **kwargs: "HOST-CONFIG")
    monkeypatch.setattr(setup.health_check, "run", slow_check)
    assert await setup.configure(selected, "codex", timeout_seconds=0.001) == 124
    output = capsys.readouterr().out
    assert "Connection check timed out" in output
    assert "HOST-CONFIG" not in output


@pytest.mark.parametrize("host", ["codex", "cursor"])
async def test_http_setup_starts_server_and_prints_managed_client_command(
    selected, monkeypatch, capsys, host,
):
    monkeypatch.setattr(host_config.shutil, "which", lambda _: "uvx")
    monkeypatch.setattr(host_config, "uvx_source", lambda _: "fixture-wheel")
    monkeypatch.setattr(setup.health_check, "run", AsyncMock(return_value=0))
    monkeypatch.setattr(setup.local_service, "start", lambda *args: "started")
    monkeypatch.setattr(setup.sys.stdin, "isatty", lambda: False)
    assert await setup.configure(selected, host, transport="http", http_port=8766) == 0
    output = capsys.readouterr().out
    assert "fixture-wheel" in output and "trader-api-mcp-http" in output
    assert "launch" in output and "8766" in output
    assert "SECRET-CANARY" not in output and "trade-canary" not in output


def test_installed_http_launch_command_uses_saved_profile_and_keeps_overrides(
    selected, monkeypatch,
):
    monkeypatch.setattr(setup, "default_account_file", lambda: selected)
    assert setup.http_service_command(
        selected, "codex", package_source=None, http_port=8765, action="launch", launcher="python",
    ) == "trader-api-mcp-http launch"
    alternate = selected.with_name("alternate account.env")
    command = setup.http_service_command(
        alternate, "cursor", package_source=None, http_port=8766, action="launch",
        launcher="python", allow_trading=True,
    )
    assert str(alternate) in command
    assert "--env-file" in command and "--port 8766 --allow-trading" in command


async def test_http_trading_setup_requires_explicit_settings_and_uses_trading_mode(
    selected, monkeypatch, capsys,
):
    monkeypatch.setattr(host_config.shutil, "which", lambda _: "uvx")
    monkeypatch.setattr(host_config, "uvx_source", lambda _: "fixture-wheel")
    check = AsyncMock(return_value=0)
    monkeypatch.setattr(setup.health_check, "run", check)
    monkeypatch.setattr(setup.sys.stdin, "isatty", lambda: False)
    started = []
    monkeypatch.setattr(setup.local_service, "start",
                        lambda *args: started.append(args) or "started")
    with pytest.raises(setup.ConfigError, match="not enabled"):
        await setup.configure(selected, "cursor", transport="http", allow_trading=True)
    check.assert_not_awaited()
    assert not started
    text = selected.read_text(encoding="utf-8")
    text = text.replace("TRADER_MCP_ENABLE_TRADING=false", "TRADER_MCP_ENABLE_TRADING=true")
    text = text.replace("TRADER_MCP_CONFIRM_UNVERIFIED_ACCOUNT=false",
                        "TRADER_MCP_CONFIRM_UNVERIFIED_ACCOUNT=true")
    selected.write_text(text, encoding="utf-8")
    assert await setup.configure(selected, "cursor", transport="http", allow_trading=True) == 0
    assert started[0][1].enable_trading
    output = capsys.readouterr().out
    assert "Shared trading HTTP server started" in output
    assert "TRADER_MCP_LOCAL_HTTP_TRADE_TOKEN" in output and "--allow-trading" in output
    assert "SECRET-CANARY" not in output and "trade-canary" not in output


@pytest.mark.parametrize("answer,enabled", [("1", True), ("", False)])
def test_first_http_trading_setup_confirms_or_keeps_read_only(
    tmp_path, selected, monkeypatch, capsys, answer, enabled,
):
    target = tmp_path / "new" / ".env"
    monkeypatch.setattr(setup.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(setup.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(host_config.shutil, "which", lambda _: "uvx")
    monkeypatch.setattr(host_config, "uvx_source", lambda _: "fixture-wheel")
    monkeypatch.setattr(setup.health_check, "run", AsyncMock(return_value=0))
    monkeypatch.setattr(setup, "guide_account_settings",
                        lambda path: path.write_bytes(selected.read_bytes()))
    started = []
    monkeypatch.setattr(setup.local_service, "start",
                        lambda *args: started.append(args) or "started")
    monkeypatch.setattr("builtins.input", lambda _: answer)
    with pytest.raises(SystemExit) as result:
        setup.main(["--host", "cursor", "--transport", "http", "--allow-trading",
                    "--env-file", str(target)])
    assert result.value.code == 0
    assert Settings.from_env(env_file=target).enable_trading is enabled
    assert started[0][1].enable_trading is enabled
    output = capsys.readouterr().out
    assert "Confirm the intended account independently" in output
    assert "SECRET-CANARY" not in output and "trade-canary" not in output


@pytest.mark.parametrize("answer", ["1", "2", ""])
async def test_http_setup_handles_existing_journal_session(selected, monkeypatch, capsys, answer):
    monkeypatch.setattr(host_config.shutil, "which", lambda _: "uvx")
    monkeypatch.setattr(host_config, "uvx_source", lambda _: "fixture-wheel")
    monkeypatch.setattr(setup.health_check, "run", AsyncMock(return_value=0))
    monkeypatch.setattr(setup.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(setup.sys.stdout, "isatty", lambda: True)
    calls = []

    def start(*args):
        calls.append(args)
        if len(calls) == 1:
            raise setup.local_service.JournalInUse("Run stop on the original port.")
        return "started"

    monkeypatch.setattr(setup.local_service, "start", start)
    monkeypatch.setattr("builtins.input", lambda _: answer)
    if answer == "1":
        assert await setup.configure(selected, "cursor", transport="http") == 0
        assert len(calls) == 2
    else:
        with pytest.raises(setup.ConfigError, match="not started"):
            await setup.configure(selected, "cursor", transport="http")
        assert len(calls) == 1
    output = capsys.readouterr().out
    assert "Run stop on the original port." in output
    if answer == "1":
        assert "Shared read-only HTTP server started" in output


async def test_http_setup_noninteractive_journal_conflict_reports_action(selected, monkeypatch):
    monkeypatch.setattr(host_config.shutil, "which", lambda _: "uvx")
    monkeypatch.setattr(host_config, "uvx_source", lambda _: "fixture-wheel")
    monkeypatch.setattr(setup.health_check, "run", AsyncMock(return_value=0))
    monkeypatch.setattr(setup.sys.stdin, "isatty", lambda: False)

    def start(*args):
        raise setup.local_service.JournalInUse("Close the other MCP session and retry")

    monkeypatch.setattr(setup.local_service, "start", start)
    with pytest.raises(setup.local_service.JournalInUse, match="Close the other MCP session"):
        await setup.configure(selected, "cursor", transport="http")


async def test_http_setup_uses_saved_account_after_draft_is_moved(selected, monkeypatch, capsys):
    monkeypatch.setattr(host_config.shutil, "which", lambda _: "uvx")
    monkeypatch.setattr(host_config, "uvx_source", lambda _: "fixture-wheel")
    monkeypatch.setattr(setup.health_check, "run", AsyncMock(return_value=0))
    monkeypatch.setattr(setup.local_service, "start", lambda *args: "started")
    monkeypatch.setattr(setup.sys.stdin, "isatty", lambda: False)
    generated = []

    def capture(host, path, **kwargs):
        config = host_config.generate_config(host, path, **kwargs)
        if kwargs.get("transport") == "http":
            generated.append(config)
        return config

    monkeypatch.setattr(setup, "generate_config", capture)
    with onboarding.stage_account_settings(selected) as draft:
        draft.path.write_text(draft.path.read_text(encoding="utf-8") + "\n# verified\n",
                              encoding="utf-8")
        assert await setup.configure(selected, "codex", transport="http", draft=draft) == 0
    assert "# verified" in selected.read_text(encoding="utf-8")
    assert "fixture-wheel" in capsys.readouterr().out
    expected = local_binding(Settings.from_env(env_file=selected, read_only=True))
    assert expected in generated[0]


def test_interactive_setup_selects_host_and_waits_for_local_settings(
    tmp_path, selected, monkeypatch, capsys,
):
    target = tmp_path / "new-account.env"
    monkeypatch.setattr(setup.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(setup.sys.stdout, "isatty", lambda: True)
    answers = iter(["invalid", "2", "2", ""])

    def answer(prompt):
        value = next(answers)
        if "saving" in prompt:
            assert value == ""
            draft, = target.parent.glob(".env.account-*/.env")
            assert target.read_text(encoding="utf-8") == ACCOUNT_TEMPLATE
            draft.write_bytes(selected.read_bytes())
        elif prompt.startswith("Choose your"):
            assert not target.exists()
        return value

    monkeypatch.setattr("builtins.input", answer)
    configure = AsyncMock(return_value=0)
    monkeypatch.setattr(setup, "configure", configure)
    with pytest.raises(SystemExit) as error:
        setup.main(["--env-file", str(target)])
    assert error.value.code == 0
    assert configure.call_args.args == (target, "cursor")
    assert configure.call_args.kwargs["transport"] == "http"
    assert "Enter a number" in capsys.readouterr().out


def test_http_setup_only_offers_supported_clients(selected, monkeypatch, capsys):
    monkeypatch.setattr(setup.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(setup.sys.stdout, "isatty", lambda: True)
    answers = iter(["4", "3"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    configure = AsyncMock(return_value=0)
    monkeypatch.setattr(setup, "configure", configure)

    with pytest.raises(SystemExit) as error:
        setup.main(["--env-file", str(selected)])

    assert error.value.code == 0
    assert configure.call_args.args == (selected, "claude-code")
    output = capsys.readouterr().out
    assert "1. codex" in output and "2. cursor" in output
    assert "3. claude-code" in output and "Enter a number from 1 to 3." in output


@pytest.mark.parametrize("options", [("--transport", "stdio"), ("--host", "openclaw")])
def test_setup_rejects_legacy_options_before_creating_account(tmp_path, options):
    account = tmp_path / ".env"
    with pytest.raises(SystemExit) as error:
        setup.main([*options, "--env-file", str(account)])
    assert error.value.code == 2
    assert not account.exists()


def test_claude_code_http_rejects_trading_before_creating_a_profile(tmp_path, capsys):
    account = tmp_path / ".env"
    with pytest.raises(SystemExit) as error:
        setup.main(["--transport", "http", "--host", "claude-code",
                    "--env-file", str(account), "--allow-trading"])
    assert error.value.code == 2
    assert "Claude Code Local HTTP setup supports read-only access." in capsys.readouterr().err
    assert not account.exists()


def test_redirected_setup_does_not_prompt_when_windows_reports_tty_input(tmp_path, monkeypatch):
    monkeypatch.setattr(setup.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(setup.sys.stdout, "isatty", lambda: False)

    def unexpected_prompt(prompt):
        raise AssertionError("Non-interactive setup must not wait for input.")

    monkeypatch.setattr("builtins.input", unexpected_prompt)
    with pytest.raises(SystemExit) as error:
        setup.main(["--host", "codex", "--env-file", str(tmp_path / ".env")])
    assert error.value.code == 2


def test_interactive_setup_resumes_existing_incomplete_template(selected, tmp_path, monkeypatch):
    target = tmp_path / ".env"
    target.write_text(ACCOUNT_TEMPLATE, encoding="utf-8")
    monkeypatch.setattr(setup.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(setup.sys.stdout, "isatty", lambda: True)

    def save_settings(prompt):
        if prompt.startswith("Choose"):
            return "2"
        assert "saving" in prompt
        assert target.read_text(encoding="utf-8") == ACCOUNT_TEMPLATE
        draft, = target.parent.glob(".env.account-*/.env")
        draft.write_bytes(selected.read_bytes())
        return ""

    monkeypatch.setattr("builtins.input", save_settings)
    configure = AsyncMock(return_value=0)
    monkeypatch.setattr(setup, "configure", configure)
    with pytest.raises(SystemExit) as error:
        setup.main(["--host", "codex", "--env-file", str(target)])
    assert error.value.code == 0
    configure.assert_awaited_once()


def test_interactive_setup_recovers_rejected_key_before_updating_codex(
    tmp_path, monkeypatch, capsys,
):
    account = tmp_path / ".env"
    codex = tmp_path / "config.toml"
    monkeypatch.setattr(setup.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(setup.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(setup, "codex_config_path", lambda: codex)
    wheel = tmp_path / f"mft_trader_api_mcp-{host_config.__version__}-py3-none-any.whl"
    wheel.write_bytes(b"synthetic wheel")
    monkeypatch.setattr(host_config.shutil, "which", lambda name: "uvx")
    answers = iter([
        "1", "1", "synthetic-user", "https://example.invalid/wp",
        "https://example.invalid/fapi", "wss://example.invalid/fx",
        "wss://example.invalid/price", "https://example.invalid/chart",
        "1", "1", "1",
    ])
    secrets = iter(["rejected-key-canary", "trade-key-canary", "corrected-key-canary"])
    monkeypatch.setattr(onboarding, "getpass", lambda prompt: next(secrets))
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    tested_keys = []

    async def check(path, *, contract):
        assert not codex.exists()
        assert path != account
        assert account.read_text(encoding="utf-8") == ACCOUNT_TEMPLATE
        settings = onboarding.load_account_settings(path)
        assert settings.username == "synthetic-user"
        assert settings.trade_key == "trade-key-canary"
        assert settings.web_proxy_url == "https://example.invalid/wp"
        assert not settings.enable_trading
        tested_keys.append(settings.api_key)
        return int(settings.api_key == "rejected-key-canary")

    monkeypatch.setattr(setup.health_check, "run", check)
    monkeypatch.setattr(setup.local_service, "start", lambda *args: "started")
    with pytest.raises(SystemExit) as error:
        setup.main(["--env-file", str(account), "--package-source", str(wheel)])

    assert error.value.code == 0
    assert tested_keys == ["rejected-key-canary", "corrected-key-canary"]
    config = tomllib.loads(codex.read_text(encoding="utf-8"))["mcp_servers"]["mft-trader-api"]
    assert config["url"] == (
        f"http://127.0.0.1:{setup.local_service.saved_port(account)}/mcp"
    )
    assert "command" not in config and "args" not in config
    assert onboarding.load_account_settings(account).api_key == "corrected-key-canary"
    assert not list(tmp_path.glob(".env.account-*"))
    output = capsys.readouterr()
    assert "Connection check failed" in output.out
    assert "Shared read-only HTTP server started" in output.out
    assert "key-canary" not in output.out + output.err


def test_interactive_repair_defaults_to_exit_without_retry(
    selected, monkeypatch, capsys,
):
    original = selected.read_bytes()
    monkeypatch.setattr(setup.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(setup.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    configure = AsyncMock(return_value=1)
    monkeypatch.setattr(setup, "configure", configure)

    with pytest.raises(SystemExit) as error:
        setup.main(["--host", "codex", "--env-file", str(selected)])

    assert error.value.code == 1
    configure.assert_awaited_once()
    assert selected.read_bytes() == original
    assert "Exit and discard unverified changes" in capsys.readouterr().out


@pytest.mark.parametrize("outcome", ["failed", "timeout", "draft_changed", "target_changed"])
def test_unverified_repair_keeps_existing_account_and_host_config(
    outcome, selected, tmp_path, monkeypatch,
):
    original = selected.read_bytes()
    codex = tmp_path / "config.toml"
    codex.write_text("model = 'example'", encoding="utf-8")
    monkeypatch.setattr(setup, "codex_config_path", lambda: codex)
    monkeypatch.setattr(setup.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(setup.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(setup, "generate_config", lambda *args, **kwargs: "unused")
    answers = iter(["1", "1", ""])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    monkeypatch.setattr(onboarding, "getpass", lambda prompt: "replacement-key-canary")
    observed = []

    async def check(path, *, contract):
        observed.append(onboarding.load_account_settings(path).api_key)
        assert selected.read_bytes() == original
        if path == selected or outcome == "failed":
            return 1
        if outcome == "timeout":
            raise TimeoutError
        changed = path if outcome == "draft_changed" else selected
        with changed.open("ab") as edited:
            edited.write(b"\n# external edit\n")
        return 0

    monkeypatch.setattr(setup.health_check, "run", check)
    with pytest.raises(SystemExit) as error:
        setup.main(["--host", "codex", "--env-file", str(selected)])

    assert error.value.code == {"failed": 1, "timeout": 124}.get(outcome, 2)
    assert observed == ["SECRET-CANARY", "replacement-key-canary"]
    expected = original + b"\n# external edit\n" if outcome == "target_changed" else original
    assert selected.read_bytes() == expected
    assert codex.read_text(encoding="utf-8") == "model = 'example'"
    assert not list(selected.parent.glob(".env.account-*"))


def test_interactive_timeout_can_retry_same_settings_without_edit(
    selected, monkeypatch, capsys,
):
    original = selected.read_bytes()
    monkeypatch.setattr(setup.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(setup.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(setup, "generate_config", lambda *args, **kwargs: "{}")
    check = AsyncMock(side_effect=[TimeoutError, 0])
    monkeypatch.setattr(setup.health_check, "run", check)
    monkeypatch.setattr(setup.local_service, "start", lambda *args: "started")
    answers = iter(["1"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))

    with pytest.raises(SystemExit) as error:
        setup.main(["--host", "cursor", "--env-file", str(selected)])

    assert error.value.code == 0
    assert [call.args for call in check.await_args_list] == [(selected,), (selected,)]
    newline = b"\r\n" if b"\r\n" in original else b"\n"
    assert selected.read_bytes() == original + (
        f"TRADER_MCP_HTTP_PORT={setup.local_service.saved_port(selected)}"
    ).encode() + newline
    output = capsys.readouterr()
    assert "Retry the read-only connection check" in output.out
    assert "Cannot access setup files" not in output.err


@pytest.mark.parametrize(("interactive", "health_status"), [(True, 0), (True, 1), (False, 0)])
async def test_setup_only_offers_config_update_on_interactive_success(
    selected, tmp_path, monkeypatch, capsys, interactive, health_status,
):
    path = tmp_path / "config.toml"
    monkeypatch.setattr(setup, "codex_config_path", lambda: path)
    monkeypatch.setattr(setup.sys.stdin, "isatty", lambda: interactive)
    monkeypatch.setattr(setup.sys.stdout, "isatty", lambda: interactive)
    config = '[mcp_servers.mft-trader-api]\ncommand = "uvx"\n'
    monkeypatch.setattr(setup, "generate_config", lambda *args, **kwargs: config)
    monkeypatch.setattr(setup.health_check, "run", AsyncMock(return_value=health_status))
    answers = iter(["1"] if interactive and not health_status else [])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))

    assert await setup.configure(selected, "codex") == health_status
    applied = interactive and health_status == 0
    assert path.exists() is applied
    if applied:
        output = capsys.readouterr().out
        assert "Codex MCP entry ready" in output
        assert "Restart Codex" in output
        assert "Open a new Codex chat" in output
        assert config.strip() not in output


@pytest.mark.parametrize("host", ["openclaw", "hermes"])
async def test_setup_prints_native_config_without_writing_host_files(
    selected, tmp_path, monkeypatch, capsys, host,
):
    wheel = tmp_path / f"mft_trader_api_mcp-{host_config.__version__}-py3-none-any.whl"
    wheel.write_bytes(b"synthetic wheel")
    monkeypatch.setattr(host_config.shutil, "which", lambda name: "uvx.exe")
    monkeypatch.setattr(setup.health_check, "run", AsyncMock(return_value=0))
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    assert await setup.configure(selected, host, package_source=str(wheel)) == 0
    output = capsys.readouterr().out
    assert "--read-only" in output
    assert "openclaw.json" in output if host == "openclaw" else "config.yaml" in output
    assert "SECRET-CANARY" not in output
    assert {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()} == before


@pytest.mark.parametrize(("records", "requested", "expected"), [
    ([{"market": " USDJPY "}], None, None),
    ([{"market": "unsafe secret!"}, {"market": "EUR", "enabled": False},
      {"market": "NZD", "tradable": False}, {"market": "USDJPY"}], None, None),
    ([{"market": "EUR", "enabled": False}], None, None),
    ([], None, None),
    ([{"market": "EUR"}, {"market": "USDJPY"}], "USDJPY", "USDJPY"),
    ([{"market": "EUR"}], "EURUSD", None),
])
def test_health_contract_requires_an_explicit_account_code(records, requested, expected):
    assert select_contract(records, requested) == expected


@pytest.mark.parametrize(("contract", "failed_tool", "expected_status"), [
    (None, "get_historical_bars", 0),
    ("TESTFX", "get_historical_bars", 1),
    ("TESTFX", None, 0),
    (None, "get_account_snapshot", 1),
    (None, "get_contract_settings", 1),
    (None, "get_open_positions", 1),
    (None, "get_working_orders", 1),
])
async def test_setup_checks_account_before_user_selects_market_data(
    selected, tmp_path, monkeypatch, capsys, contract, failed_tool, expected_status,
):
    wheel = tmp_path / f"mft_trader_api_mcp-{host_config.__version__}-py3-none-any.whl"
    wheel.write_bytes(b"synthetic wheel")
    monkeypatch.setattr(host_config.shutil, "which", lambda name: "uvx.exe")
    journal = selected.parent / "runtime/mcp-executions.json"
    journal.parent.mkdir()
    journal.write_text('{"unresolved":"synthetic-intent"}', encoding="utf-8")
    before = selected.read_bytes(), journal.read_bytes()
    payloads = {
        "get_account_snapshot": {"positions": [], "orders": {}},
        "get_contract_settings": [{"market": "USDHKD"}, {"market": "TESTFX"}],
        "get_latest_quote": {
            "contract": "TESTFX", "bid": 1.0, "ask": 1.1, "price_tag_present": True,
            "freshness": {"status": "FRESH"},
        },
        "get_historical_bars": {"bars": [{"time_ms": 1}], "freshness": {"status": "FRESH"}},
        "get_trading_hours": [], "get_open_positions": [], "get_working_orders": {},
        "get_market_status": {},
    }
    calls = []

    class Session:
        async def initialize(self):
            return None

        async def list_tools(self):
            return SimpleNamespace(tools=[SimpleNamespace(name=name) for name in payloads])

        async def call_tool(self, name, arguments):
            calls.append(name)
            if name in {"get_latest_quote", "get_historical_bars", "get_trading_hours"}:
                assert arguments["contract"] == "TESTFX"
            return SimpleNamespace(
                isError=name == failed_tool, structuredContent=payloads[name],
                content=[SimpleNamespace(text="HTTP 404 SECRET-CANARY")],
            )

    @asynccontextmanager
    async def stdio(parameters):
        assert "--read-only" in parameters.args
        assert str(journal) not in parameters.args
        yield None, None

    @asynccontextmanager
    async def session(read, write):
        yield Session()

    monkeypatch.setattr(setup.health_check, "stdio_client", stdio)
    monkeypatch.setattr(setup.health_check, "ClientSession", session)
    assert await setup.configure(
        selected, "codex", contract=contract, package_source=str(wheel),
    ) == expected_status
    output = capsys.readouterr().out
    assert ("[mcp_servers." in output) == (expected_status == 0)
    assert ("startup_timeout_sec = 120" in output) == (expected_status == 0)
    assert "SECRET-CANARY" not in output
    assert (selected.read_bytes(), journal.read_bytes()) == before
    if contract is None:
        assert not {"get_latest_quote", "get_historical_bars", "get_trading_hours"} & set(calls)
        if expected_status == 0:
            assert "scope=account" in output
            assert "Market data was not checked" in output
    else:
        assert "scope=account_and_market_data" in output


@pytest.mark.parametrize("launcher", ["python", "uvx"])
@pytest.mark.parametrize("transport", ["stdio", "http"])
async def test_setup_rejects_cache_journal_before_health_check(
    selected, tmp_path, monkeypatch, capsys, launcher, transport,
):
    cache = tmp_path / "uv-cache"
    cache.mkdir()
    journal = cache / "journal.json"
    journal.write_text('{"unresolved":"synthetic-intent"}', encoding="utf-8")
    selected.write_text(selected.read_text(encoding="utf-8").replace(
        "TRADER_MCP_JOURNAL_PATH=runtime/mcp-executions.json",
        f"TRADER_MCP_JOURNAL_PATH={journal.as_posix()}",
    ), encoding="utf-8")
    before = selected.read_bytes(), journal.read_bytes()
    monkeypatch.setenv("UV_CACHE_DIR", str(cache))
    monkeypatch.setattr(host_config.shutil, "which", lambda name: "uvx.exe")
    check = AsyncMock(return_value=0)
    monkeypatch.setattr(setup.health_check, "run", check)
    with pytest.raises(ValueError, match="execution journal outside the uv cache"):
        await setup.configure(selected, "codex", launcher=launcher, transport=transport)
    check.assert_not_awaited()
    assert (selected.read_bytes(), journal.read_bytes()) == before
    assert "[mcp_servers." not in capsys.readouterr().out


@pytest.mark.parametrize("launcher", ["python", "uvx"])
async def test_draft_journal_path_is_checked_relative_to_the_final_account_file(
    selected, tmp_path, monkeypatch, launcher,
):
    cache = selected.parent / "uv-cache"
    monkeypatch.setenv("UV_CACHE_DIR", str(cache))
    monkeypatch.setattr(host_config.shutil, "which", lambda name: "uvx.exe")
    check = AsyncMock(return_value=0)
    monkeypatch.setattr(setup.health_check, "run", check)
    original = selected.read_bytes()
    with onboarding.stage_account_settings(selected) as draft:
        draft.path.write_bytes(original.replace(
            b"TRADER_MCP_JOURNAL_PATH=runtime/mcp-executions.json",
            b"TRADER_MCP_JOURNAL_PATH=uv-cache/journal.json",
        ))
        assert draft.path.parent != selected.parent
        with pytest.raises(ValueError, match="execution journal outside the uv cache"):
            await setup.configure(selected, "codex", draft=draft, launcher=launcher)

    check.assert_not_awaited()
    assert selected.read_bytes() == original
    assert not list(tmp_path.rglob(".env.account-*"))
