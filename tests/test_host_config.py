import hashlib
import json
import sys
import tomllib
from pathlib import Path

import pytest

from trader_api_mcp import host_config
from trader_api_mcp.config import ConfigError, Settings
from trader_api_mcp.host_config import HOSTS, HTTP_HOSTS, READ_ONLY_HOSTS, generate_config, main


def server_entry(host, generated):
    if host == "codex":
        return tomllib.loads(generated)["mcp_servers"]["mft-trader-api"]
    value = json.loads(generated)
    if host == "stdio":
        return value
    if host == "openclaw":
        return value["mcp"]["servers"]["mft-trader-api"]
    return value["mcp_servers" if host == "hermes" else "mcpServers"]["mft-trader-api"]


@pytest.fixture
def env_file(tmp_path):
    selected = tmp_path / "account config" / ".env"
    selected.parent.mkdir()
    selected.write_text(
        "TRADER_API_KEY=synthetic-secret-$test\n"
        "TRADER_API_USERNAME=selected-account\n"
        "TRADER_API_TRADE_KEY=synthetic-trade-key\n"
        "TRADER_API_WEB_PROXY_URL=https://example.invalid/wp\n"
        "TRADER_API_FXSERVER_REST_URL=https://example.invalid/fapi\n"
        "TRADER_API_FXSERVER_WS_URL=wss://example.invalid/fx\n"
        "TRADER_API_PRICE_AGENT_WS_URL=wss://example.invalid/price\n"
        "TRADER_API_CHART_SERVER_URL=https://example.invalid/chart\n"
        "TRADER_MCP_ENABLE_TRADING=true\n"
        "TRADER_MCP_CONFIRM_UNVERIFIED_ACCOUNT=true\n"
        "TRADER_MCP_REQUIRE_CONFIRMATION=true\n",
        encoding="utf-8",
    )
    return selected


@pytest.mark.parametrize("host", HOSTS)
def test_generated_config_is_parseable_absolute_and_secret_free(host, env_file, monkeypatch):
    # Exercise Windows backslashes, spaces, Unicode, and quotes in TOML/JSON strings.
    monkeypatch.setattr(sys, "executable", 'C:\\Python tools\\測試 "venv"\\python.exe')
    generated = generate_config(host, env_file)
    entry = server_entry(host, generated)
    assert entry["command"] == str(Path(sys.executable).absolute())
    assert entry["args"] == [
        "-m", "trader_api_mcp.server", "--env-file", str(env_file.resolve()), "--read-only",
    ]
    assert "synthetic-secret" not in generated
    assert "synthetic-trade-key" not in generated
    assert "selected-account" not in generated
    assert "env" not in entry
    assert "startup_timeout_sec" not in entry
    if host in {"claude-code", "cursor"}:
        assert entry["type"] == "stdio"
    else:
        assert "type" not in entry


def test_claude_alias_preserves_desktop_config(env_file):
    assert generate_config("claude", env_file) == generate_config("claude-desktop", env_file)


@pytest.mark.parametrize("host", ["codex", "cursor", "claude-code"])
def test_http_config_uses_loopback_and_token_environment(host, env_file):
    generated = generate_config(host, env_file, transport="http", http_port=8766)
    entry = server_entry(host, generated)
    assert entry["url"] == "http://127.0.0.1:8766/mcp"
    assert "TRADER_MCP_LOCAL_HTTP_TOKEN" in generated
    assert "synthetic-secret" not in generated
    assert "command" not in entry and "args" not in entry
    if host == "claude-code":
        assert entry["type"] == "http"
        assert entry["headers"]["Authorization"] == "Bearer ${TRADER_MCP_LOCAL_HTTP_TOKEN}"
        assert entry["headers"]["X-MFT-Access-Mode"] == "read-only"


@pytest.mark.parametrize("host", ["codex", "cursor"])
def test_http_config_binds_account_and_permission_mode(host, env_file, tmp_path):
    other = tmp_path / "other.env"
    shared_journal = tmp_path / "shared-journal.json"
    original = env_file.read_text(encoding="utf-8") + f"TRADER_MCP_JOURNAL_PATH={shared_journal}\n"
    env_file.write_text(original, encoding="utf-8")
    other.write_text(original.replace("selected-account", "different-account"), encoding="utf-8")
    readonly = server_entry(host, generate_config(host, env_file, transport="http"))
    other_account = server_entry(host, generate_config(host, other, transport="http"))
    trading = server_entry(host, generate_config(
        host, env_file, transport="http", allow_demo_trading=True,
    ))
    key = "http_headers" if host == "codex" else "headers"
    assert readonly[key]["X-MFT-Context-Binding"] != other_account[key]["X-MFT-Context-Binding"]
    assert readonly[key]["X-MFT-Access-Mode"] == "read-only"
    assert trading[key]["X-MFT-Access-Mode"] == "trading"
    if host == "codex":
        assert readonly["bearer_token_env_var"] != trading["bearer_token_env_var"]
        assert "tool_timeout_sec" not in readonly
        assert trading["tool_timeout_sec"] == 360
    else:
        assert readonly[key]["Authorization"] != trading[key]["Authorization"]


def test_http_config_rejects_a_different_journal_context(env_file):
    original = generate_config("codex", env_file, transport="http")
    env_file.write_text(
        env_file.read_text(encoding="utf-8") + "TRADER_MCP_JOURNAL_PATH=another-journal.json\n",
        encoding="utf-8",
    )
    changed = generate_config("codex", env_file, transport="http")
    assert server_entry("codex", original)["http_headers"]["X-MFT-Context-Binding"] != (
        server_entry("codex", changed)["http_headers"]["X-MFT-Context-Binding"]
    )


def test_unverified_http_host_is_not_generated(env_file):
    with pytest.raises(ValueError, match="Choose a Local HTTP client"):
        generate_config("openclaw", env_file, transport="http")


@pytest.mark.parametrize("host", ["codex", "cursor"])
def test_cli_selector_and_explicit_trading_opt_in(host, env_file, capsys):
    main(["--host", host, "--env-file", str(env_file), "--allow-trading"])
    generated = capsys.readouterr().out
    assert generated == generate_config(host, env_file, transport="http", allow_demo_trading=True)
    assert "--read-only" not in generated
    if host == "codex":
        entry = tomllib.loads(generated)["mcp_servers"]["mft-trader-api"]
        assert entry["tool_timeout_sec"] == 360


def test_legacy_demo_opt_in_requires_explicit_migration(env_file, capsys):
    with pytest.raises(SystemExit) as error:
        main(["--host", "codex", "--env-file", str(env_file), "--allow-demo-trading"])
    assert error.value.code == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert "obsolete" in output.err and "--allow-trading" in output.err


def test_explicit_env_file_owns_identity_and_relative_journal(env_file, monkeypatch, tmp_path):
    monkeypatch.setenv("TRADER_API_KEY", "wrong-host-key")
    monkeypatch.setenv("TRADER_API_USERNAME", "wrong-host-account")
    monkeypatch.setenv("TRADER_MCP_JOURNAL_PATH", "wrong-host.json")
    monkeypatch.chdir(tmp_path)
    configured = Settings.from_env(env_file=env_file, read_only=True)
    assert configured.api_key == "synthetic-secret-$test"
    assert configured.username == "selected-account"
    assert configured.enable_trading is False
    assert configured.require_confirmation is True
    assert Path(configured.journal_path) == env_file.parent / "runtime" / "mcp-executions.json"
    assert not Path(configured.journal_path).exists()


def test_explicit_env_does_not_fill_missing_account_from_host(env_file, monkeypatch):
    text = env_file.read_text(encoding="utf-8")
    env_file.write_text(
        text.replace("TRADER_API_USERNAME=selected-account\n", ""), encoding="utf-8"
    )
    monkeypatch.setenv("TRADER_API_USERNAME", "wrong-host-account")
    with pytest.raises(ConfigError, match="TRADER_API_USERNAME"):
        Settings.from_env(env_file=env_file)


def test_explicit_env_does_not_interpolate_host_secrets(env_file, monkeypatch):
    text = env_file.read_text(encoding="utf-8")
    env_file.write_text(text.replace("synthetic-secret-$test", "${OTHER_ACCOUNT_KEY}"),
                        encoding="utf-8")
    monkeypatch.setenv("OTHER_ACCOUNT_KEY", "wrong-account-key")
    assert Settings.from_env(env_file=env_file).api_key == "${OTHER_ACCOUNT_KEY}"


def test_trading_opt_in_rejects_legacy_environment_label(env_file):
    generated = generate_config("claude", env_file, allow_demo_trading=True)
    assert "--read-only" not in json.loads(generated)["mcpServers"]["mft-trader-api"]["args"]
    assert Settings.from_env(env_file=env_file).enable_trading is True
    text = env_file.read_text(encoding="utf-8")
    env_file.write_text("TRADER_API_ENVIRONMENT=live\n" + text, encoding="utf-8")
    with pytest.raises(ConfigError, match="obsolete TRADER_API_ENVIRONMENT"):
        Settings.from_env(env_file=env_file)
    assert Settings.from_env(env_file=env_file, read_only=True).environment == "unverified"


@pytest.mark.parametrize("host", HTTP_HOSTS)
def test_config_cli_defaults_to_read_only_http(host, env_file, monkeypatch, capsys):
    def forbidden_write(*args, **kwargs):
        raise AssertionError("Generator must not write configuration files")

    monkeypatch.setattr(Path, "write_text", forbidden_write)
    main(["--host", host, "--env-file", str(env_file)])
    generated = capsys.readouterr().out
    entry = server_entry(host, generated)
    assert entry["url"] == "http://127.0.0.1:8765/mcp"
    headers = entry["http_headers" if host == "codex" else "headers"]
    assert headers["X-MFT-Access-Mode"] == "read-only"
    assert "command" not in entry
    assert "synthetic-secret" not in generated


@pytest.mark.parametrize("options", [("--transport", "stdio"), ("--host", "stdio")])
def test_config_cli_rejects_stdio(env_file, capsys, options):
    host = ["--host", "codex"] if options[0] == "--transport" else []
    with pytest.raises(SystemExit) as error:
        main([*host, *options, "--env-file", str(env_file)])
    assert error.value.code == 2
    assert capsys.readouterr().out == ""


def test_missing_env_file_fails_without_emitting_config(tmp_path, capsys):
    with pytest.raises(SystemExit) as error:
        main(["--host", "codex", "--env-file", str(tmp_path / "missing.env")])
    assert error.value.code == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert "Create and fill" in output.err


def test_bom_encoded_file_rejects_legacy_environment_for_trading(env_file):
    text = env_file.read_text(encoding="utf-8")
    env_file.write_text("TRADER_API_ENVIRONMENT=demo\n" + text, encoding="utf-8-sig")
    with pytest.raises(ConfigError, match="obsolete TRADER_API_ENVIRONMENT"):
        Settings.from_env(env_file=env_file)


def test_demo_trading_still_requires_confirmation(env_file):
    text = env_file.read_text(encoding="utf-8")
    env_file.write_text(text.replace("CONFIRMATION=true", "CONFIRMATION=false"), encoding="utf-8")
    with pytest.raises(ConfigError, match="REQUIRE_CONFIRMATION"):
        Settings.from_env(env_file=env_file)
    assert Settings.from_env(env_file=env_file, read_only=True).enable_trading is False


def test_generator_preserves_virtualenv_interpreter_symlink(env_file, tmp_path, monkeypatch):
    interpreter = tmp_path / "venv" / "python"
    interpreter.parent.mkdir()
    try:
        interpreter.symlink_to(sys.executable)
    except OSError:
        pytest.skip("This environment does not allow creating symbolic links.")
    monkeypatch.setattr(sys, "executable", str(interpreter))
    entry = json.loads(generate_config("claude", env_file))["mcpServers"]["mft-trader-api"]
    assert entry["command"] == str(interpreter)
    assert entry["command"] != str(interpreter.resolve())


@pytest.mark.parametrize("host", HOSTS)
def test_uvx_configs_launch_outside_python_cache(host, env_file, tmp_path, monkeypatch):
    executable = tmp_path / "uv tools" / "uvx.exe"
    wheel = tmp_path / f"mft_trader_api_mcp-{host_config.__version__}-py3-none-any.whl"
    wheel.write_bytes(b"synthetic wheel")
    monkeypatch.setattr(host_config.shutil, "which", lambda name: str(executable))
    generated = generate_config(host, env_file, launcher="uvx", package_source=str(wheel))
    entry = server_entry(host, generated)
    assert entry["command"] == str(executable)
    if host == "codex":
        assert entry["startup_timeout_sec"] == 120
    else:
        assert "startup_timeout_sec" not in entry
    args = entry["args"]
    assert args[args.index("--from") + 1] == (
        "mft-trader-api-mcp @ " + wheel.as_uri() + "#sha256="
        + hashlib.sha256(wheel.read_bytes()).hexdigest()
    )
    assert "--no-env-file" in args and "--no-config" in args
    assert args[args.index("--python") + 1] == "3.12"
    assert args[args.index("--index-strategy") + 1] == "first-index"
    assert args[-3:] == ["--env-file", str(env_file.resolve()), "--read-only"]
    assert "synthetic-secret" not in generated


@pytest.mark.parametrize("host", READ_ONLY_HOSTS)
def test_unverified_hosts_reject_trading_config_without_reading_files(host, monkeypatch, capsys):
    def forbidden(*args, **kwargs):
        raise AssertionError("Do not access account files for an unsupported opt-in.")

    monkeypatch.setattr(Path, "is_file", forbidden)
    with pytest.raises(SystemExit) as error:
        main(["--host", host, "--allow-trading"])
    assert error.value.code == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert "invalid choice" in output.err


def test_native_host_shapes_and_timeout_units(env_file):
    openclaw = server_entry("openclaw", generate_config("openclaw", env_file))
    assert openclaw["transport"] == "stdio"
    assert openclaw["connectionTimeoutMs"] == 120_000
    assert openclaw["requestTimeoutMs"] == 120_000
    assert "mcpServers" not in json.loads(generate_config("openclaw", env_file))
    hermes = server_entry("hermes", generate_config("hermes", env_file))
    assert hermes["connect_timeout"] == 120
    assert hermes["timeout"] == 120
    assert hermes["trust"] == "untrusted"
    assert "env" not in openclaw and "env" not in hermes


def test_uvx_source_recovers_original_wheel_and_checks_hash(tmp_path, monkeypatch):
    from types import SimpleNamespace

    wheel = tmp_path / f"mft_trader_api_mcp-{host_config.__version__}-py3-none-any.whl"
    wheel.write_bytes(b"synthetic")
    metadata = json.dumps({"url": wheel.as_uri(), "archive_info": {}})
    monkeypatch.setattr(host_config.importlib.metadata, "distribution",
                        lambda name: SimpleNamespace(read_text=lambda filename: metadata))
    source = host_config.uvx_source()
    assert source.startswith("mft-trader-api-mcp @ " + wheel.as_uri() + "#sha256=")
    wheel.write_bytes(b"changed")
    with pytest.raises(ValueError, match="recorded SHA-256"):
        host_config.uvx_source(source)


def test_uvx_missing_program_and_cache_account_are_rejected(env_file, monkeypatch):
    monkeypatch.setattr(host_config.shutil, "which", lambda name: None)
    with pytest.raises(ValueError, match="uvx is unavailable"):
        generate_config("codex", env_file, launcher="uvx")
    monkeypatch.setattr(host_config.shutil, "which", lambda name: "uvx.exe")
    monkeypatch.setenv("UV_CACHE_DIR", str(env_file.parent))
    with pytest.raises(ValueError, match="outside the uv cache"):
        generate_config("codex", env_file, launcher="uvx")


def test_installed_launcher_rejects_an_account_file_in_its_environment(
    env_file, monkeypatch,
):
    monkeypatch.setattr(sys, "prefix", str(env_file.parent))
    with pytest.raises(ValueError, match="account file outside the uv cache/tool environment"):
        generate_config("codex", env_file, launcher="python")


@pytest.mark.parametrize("source", [
    "https://user:secret@example.invalid/"
    f"mft_trader_api_mcp-{host_config.__version__}-py3-none-any.whl",
    f"https://example.invalid/mft_trader_api_mcp-{host_config.__version__}-py3-none-any.whl",
    "https://example.invalid/mft_trader_api_mcp-9.0.0-py3-none-any.whl#sha256=" + "a" * 64,
])
def test_uvx_rejects_unpinned_or_credential_sources(source):
    with pytest.raises(ValueError, match="version-matched HTTPS") as error:
        host_config.uvx_source(source)
    assert "secret" not in str(error.value)


@pytest.mark.parametrize("location", ["custom-cache", "default-cache", "tool-env"])
@pytest.mark.parametrize("relative", [False, True])
def test_uvx_cli_rejects_actual_journal_in_disposable_locations(
    env_file, tmp_path, monkeypatch, capsys, location, relative,
):
    monkeypatch.setattr(host_config.shutil, "which", lambda name: "uvx.exe")
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "cache"))
    root = tmp_path / "cache"
    if location == "default-cache":
        monkeypatch.delenv("UV_CACHE_DIR")
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
        root = tmp_path / "local/uv/cache"
    elif location == "tool-env":
        root = tmp_path / "tool-env"
        monkeypatch.setattr(sys, "prefix", str(root))
    journal = root / "journal.json"
    journal.parent.mkdir(parents=True)
    journal.write_text('{"unresolved":"synthetic-intent"}', encoding="utf-8")
    value = journal.relative_to(env_file.parent, walk_up=True) if relative else journal
    with env_file.open("a", encoding="utf-8") as account:
        account.write(f"TRADER_MCP_JOURNAL_PATH={value.as_posix()}\n")
    before = env_file.read_bytes(), journal.read_bytes()
    with pytest.raises(SystemExit) as error:
        main(["--host", "codex", "--env-file", str(env_file), "--launcher", "uvx",
              "--allow-trading"])
    assert error.value.code == 2
    output = capsys.readouterr()
    assert "execution journal outside the uv cache/tool environment" in output.err
    assert output.out == ""
    assert "synthetic-secret" not in output.err
    assert (env_file.read_bytes(), journal.read_bytes()) == before


def test_uvx_rejects_candidate_wheel_in_cache(tmp_path, monkeypatch):
    cache = tmp_path / "uv-cache"
    cache.mkdir()
    monkeypatch.setenv("UV_CACHE_DIR", str(cache))
    wheel = cache / f"mft_trader_api_mcp-{host_config.__version__}-py3-none-any.whl"
    wheel.write_bytes(b"synthetic wheel")
    with pytest.raises(ValueError, match="candidate wheel outside the uv cache"):
        host_config.uvx_source(str(wheel))
    assert wheel.read_bytes() == b"synthetic wheel"
