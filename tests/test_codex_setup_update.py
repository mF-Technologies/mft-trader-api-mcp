import tomllib

import pytest

from trader_api_mcp import setup
from trader_api_mcp.codex_config import merge_codex_config
from trader_api_mcp.config import ConfigError

ENTRY = """[mcp_servers.mft-trader-api]
command = "uvx"
args = ["trader-api-mcp", "--read-only"]
startup_timeout_sec = 120
"""

EXISTING = """# Settings kept by setup.
model = "test-model"

[mcp_servers.other]
command = "other"

[mcp_servers.mft-trader-api]
url = "https://previous.invalid/mcp"

[projects."/work"]
trust_level = "trusted"
"""


@pytest.mark.parametrize("original", [
    EXISTING,
    'mcp_servers = { other = { command = "other" } }\n',
    'mcp_servers.other.command = "other"\n',
])
def test_merge_preserves_other_settings_and_backs_up_original(tmp_path, original):
    path = tmp_path / "config.toml"
    path.write_bytes(original.encode())
    backup = merge_codex_config(path, ENTRY)

    expected = tomllib.loads(original)
    entry = tomllib.loads(ENTRY)["mcp_servers"]["mft-trader-api"]
    expected["mcp_servers"]["mft-trader-api"] = entry
    assert tomllib.loads(path.read_text(encoding="utf-8")) == expected
    if original == EXISTING:
        assert path.read_text().startswith("# Settings kept by setup.\n")
    assert backup is not None
    assert backup.read_bytes() == original.encode()
    assert merge_codex_config(path, ENTRY) is None
    assert list(tmp_path.glob("*.bak")) == [backup]


def test_merge_creates_new_config(tmp_path):
    path = tmp_path / "new-dir" / "config.toml"
    assert merge_codex_config(path, ENTRY) is None
    assert tomllib.loads(path.read_text()) == tomllib.loads(ENTRY)


def test_switch_to_http_removes_stdio_settings_and_keeps_policy(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(ENTRY + 'enabled_tools = ["get_account_snapshot"]\n', encoding="utf-8")
    http_entry = ('[mcp_servers.mft-trader-api]\n'
                  'url = "http://127.0.0.1:8765/mcp"\n'
                  'bearer_token_env_var = "TRADER_MCP_LOCAL_HTTP_TOKEN"\n')
    merge_codex_config(path, http_entry)
    entry = tomllib.loads(path.read_text(encoding="utf-8"))["mcp_servers"]["mft-trader-api"]
    assert entry["url"] == "http://127.0.0.1:8765/mcp"
    assert entry["enabled_tools"] == ["get_account_snapshot"]
    assert "command" not in entry and "args" not in entry


@pytest.mark.parametrize("original", [
    """[mcp_servers.mft-trader-api]
command = "old"
enabled_tools = ["get_account_snapshot"]
disabled_tools = ["get_working_orders"]
default_tools_approval_mode = "prompt"
[mcp_servers.mft-trader-api.tools.get_account_snapshot]
approval_mode = "approve"
""",
    'mcp_servers = { mft-trader-api = { command = "old", enabled = false } }\n',
    'mcp_servers.mft-trader-api.command = "old"\n'
    'mcp_servers.mft-trader-api.enabled = false\n',
    """[mcp_servers.mft-trader-api]
url = "https://previous.invalid/mcp"
bearer_token_env_var = "TEST_REMOTE_TOKEN"
enabled_tools = ["get_account_snapshot"]
""",
])
def test_merge_preserves_policy_and_updates_launch_settings(tmp_path, original):
    path = tmp_path / "config.toml"
    path.write_text(original, encoding="utf-8")
    before = tomllib.loads(original)["mcp_servers"]["mft-trader-api"]
    expected = {
        **{key: value for key, value in before.items()
           if key not in {"url", "bearer_token_env_var"}},
        **tomllib.loads(ENTRY)["mcp_servers"]["mft-trader-api"],
    }

    merge_codex_config(path, ENTRY)

    merged = tomllib.loads(path.read_text(encoding="utf-8"))
    assert merged["mcp_servers"]["mft-trader-api"] == expected
    assert merge_codex_config(path, ENTRY) is None


@pytest.mark.parametrize("original", ['broken = [', 'mcp_servers = "wrong type"'])
def test_invalid_config_is_preserved(tmp_path, original):
    path = tmp_path / "config.toml"
    path.write_bytes(original.encode())
    with pytest.raises(ConfigError):
        merge_codex_config(path, ENTRY)
    assert path.read_bytes() == original.encode()
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize(("answer", "writes"), [("", True), ("2", False), ("1", True)])
def test_codex_prompt_requires_update_choice(tmp_path, monkeypatch, capsys, answer, writes):
    path = tmp_path / "config.toml"
    path.write_bytes(EXISTING.encode())
    monkeypatch.setattr(setup, "codex_config_path", lambda: path)

    def respond(prompt):
        assert "[1]" in prompt
        assert path.read_bytes() == EXISTING.encode()
        return answer

    monkeypatch.setattr("builtins.input", respond)
    assert setup.offer_codex_config_update(ENTRY) is writes
    assert (path.read_bytes() != EXISTING.encode()) is writes
    assert ("Backup:" in capsys.readouterr().out) is writes


@pytest.mark.parametrize("reveal", ["", "show"])
def test_manual_codex_setup_shows_steps_before_optional_toml(
    tmp_path, monkeypatch, capsys, reveal,
):
    path = tmp_path / "config.toml"
    path.write_bytes(EXISTING.encode())
    monkeypatch.setattr(setup, "codex_config_path", lambda: path)
    visible_before_reveal = []

    def respond(prompt):
        if prompt.startswith("Choose"):
            return "2"
        visible_before_reveal.append(capsys.readouterr().out)
        return reveal

    monkeypatch.setattr("builtins.input", respond)
    setup.finish_codex_setup(ENTRY)

    assert len(visible_before_reveal) == 1
    before = visible_before_reveal[0]
    assert f"Open {path}" in before
    assert "Restart Codex" in before
    assert "Open a new Codex chat" in before
    assert ENTRY.strip() not in before
    assert (ENTRY.strip() in capsys.readouterr().out) is bool(reveal)
    assert path.read_bytes() == EXISTING.encode()


def test_http_codex_setup_finishes_with_launcher_not_generic_restart(monkeypatch, capsys):
    monkeypatch.setattr(setup, "offer_codex_config_update", lambda _: True)
    setup.finish_codex_setup(ENTRY, http_launch="fixture-http launch")
    output = capsys.readouterr().out
    assert "fixture-http launch -- " in output
    assert "Restart Codex" not in output
    assert "Close all Codex processes" in output
    assert "you can close this setup terminal" in output
