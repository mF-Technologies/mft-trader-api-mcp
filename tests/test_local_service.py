"""Loopback lifecycle checks use synthetic account files only."""

import hashlib
import os
import socket
import sys
import time
from dataclasses import replace

import httpx
import pytest

from trader_api_mcp import local_service
from trader_api_mcp.account_files import create_private_account_file
from trader_api_mcp.config import ConfigError, Settings
from trader_api_mcp.execution.state import ExecutionJournal
from trader_api_mcp.local_http import (
    ACCOUNT_HEADER,
    CONTROL_LEASE_ENV,
    CONTROL_TOKEN_ENV,
    MODE_HEADER,
    TOKEN_ENV,
    build_identity,
    local_binding,
    server_lease,
)


@pytest.fixture
def account(tmp_path):
    path = tmp_path / ".env"
    create_private_account_file(path, "\n".join([
        "TRADER_API_KEY=synthetic-secret", "TRADER_API_USERNAME=synthetic-user",
        "TRADER_API_TRADE_KEY=synthetic-trade", "TRADER_API_WEB_PROXY_URL=https://example.invalid",
        "TRADER_API_FXSERVER_REST_URL=https://example.invalid",
        "TRADER_API_FXSERVER_WS_URL=wss://example.invalid",
        "TRADER_API_PRICE_AGENT_WS_URL=wss://example.invalid",
        "TRADER_API_CHART_SERVER_URL=https://example.invalid",
    ]).encode("utf-8"))
    return path


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_cli_recovers_service_using_saved_profile_from_another_directory(
    account, tmp_path, monkeypatch, capsys,
):
    profile = tmp_path / "home"
    saved = profile / ".mft-trader-api" / ".env"
    saved.parent.mkdir(parents=True)
    create_private_account_file(saved, account.read_bytes())
    monkeypatch.setenv("HOME", str(profile))
    monkeypatch.setenv("USERPROFILE", str(profile))
    monkeypatch.setenv("TRADER_API_USERNAME", "ambient-user")
    other = tmp_path / "work"
    other.mkdir()
    monkeypatch.chdir(other)
    port_args = ["--port", str(free_port())]
    for _ in range(2):
        local_service.main(["start", *port_args])
        try:
            local_service.main(["status", *port_args])
            assert "server is running (read-only)" in capsys.readouterr().out
        finally:
            local_service.main(["stop", *port_args])
        assert "server stopped" in capsys.readouterr().out


@pytest.mark.skipif(sys.platform != "linux", reason="Exercises Linux TCP TIME_WAIT")
def test_control_probe_accepts_a_closed_reusable_listener():
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        address = listener.getsockname()
        listener.listen(1)
        with socket.create_connection(address, timeout=1) as client:
            connection, _ = listener.accept()
            with connection:
                connection.settimeout(1)
                connection.shutdown(socket.SHUT_WR)
                assert client.recv(1) == b""
                client.shutdown(socket.SHUT_WR)
                assert connection.recv(1) == b""
    assert local_service._control(address[1], "a" * 43, "GET") is None


def test_service_starts_reuses_rejects_other_account_and_stops(account, capsys, monkeypatch):
    port = free_port()
    settings = Settings.from_env(env_file=account, read_only=True)
    started = False
    try:
        assert local_service.start(account, settings, port) == "started"
        started = True
        assert local_service.start(account, settings, port) == "already running"
        with monkeypatch.context() as changed_build:
            changed_build.setattr(local_service, "build_identity", lambda: "new-build")
            with pytest.raises(ConfigError, match="older or different"):
                local_service.start(account, settings, port)
        with pytest.raises(RuntimeError, match="already in use"):
            ExecutionJournal(settings.journal_path).acquire()
        token = local_service.load_token(account)
        assert token not in capsys.readouterr().out
        if os.name != "nt":
            assert account.stat().st_mode & 0o077 == 0
        other = account.parent / "other.env"
        create_private_account_file(other, account.read_bytes().replace(
            b"synthetic-user", b"another-user",
        ))
        other_settings = Settings.from_env(env_file=other, read_only=True)
        with pytest.raises(ConfigError, match="No management credential"):
            local_service.stop(other, port)
        with pytest.raises(ConfigError, match="another or unmanaged service"):
            local_service.start(other, other_settings, port)
        with pytest.raises(ConfigError, match="another or unmanaged service"):
            local_service.stop(other, port)
        assert local_service._request(other_settings, port, token, "POST", "/_mft/stop") == 403
        assert local_service._request(settings, port, token, "POST", "/_mft/stop") == 403
        assert local_service._request(settings, port, token, "GET", "/_mft/health") == 200
    finally:
        if started:
            control = local_service.load_control(account, port)
            local_service._control(port, control, "POST")
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if local_service._control(port, control, "GET") is None:
                    break
                time.sleep(0.1)
            else:
                pytest.fail("Owned synthetic HTTP server did not stop")


def test_managed_trading_is_explicit_and_uses_a_separate_token(account, capsys):
    with account.open("a", encoding="utf-8") as stream:
        stream.write("\nTRADER_MCP_ENABLE_TRADING=true\n"
                     "TRADER_MCP_CONFIRM_UNVERIFIED_ACCOUNT=true\n")
    port = free_port()
    read_settings = Settings.from_env(env_file=account, read_only=True)
    trading_settings = Settings.from_env(env_file=account)
    read_token = local_service.load_token(account, create=True)
    started = False
    try:
        assert local_service.start(account, trading_settings, port) == "started"
        started = True
        trade_token = local_service.load_token(account, trading=True)
        assert trade_token != read_token
        with pytest.raises(ConfigError, match="settings changed"):
            local_service.start(account, read_settings, port)
        headers = {"Authorization": f"Bearer {read_token}",
                   ACCOUNT_HEADER: local_binding(trading_settings), MODE_HEADER: "trading"}
        url = f"http://127.0.0.1:{port}/_mft/health"
        with httpx.Client(trust_env=False) as client:
            assert client.get(url, headers=headers).status_code == 401
            headers["Authorization"] = f"Bearer {trade_token}"
            assert client.get(url, headers=headers).status_code == 200
        local_service.main(["status", "--allow-trading", "--env-file", str(account),
                            "--port", str(port)])
        assert "(trading)" in capsys.readouterr().out
    finally:
        if started:
            local_service.stop(account, port)


def test_managed_trading_requires_enabled_account_settings(account, capsys):
    with pytest.raises(SystemExit) as result:
        local_service.main(["start", "--allow-trading", "--env-file", str(account),
                            "--port", str(free_port())])
    assert result.value.code == 2
    assert "Trading is not enabled" in capsys.readouterr().err


@pytest.mark.parametrize("change", ["disable", "token", "confirm", "delete"])
def test_managed_trading_revocation_blocks_existing_client(account, change):
    with account.open("a", encoding="utf-8") as stream:
        stream.write("\nTRADER_MCP_ENABLE_TRADING=true\n"
                     "TRADER_MCP_CONFIRM_UNVERIFIED_ACCOUNT=true\n")
    port = free_port()
    settings = Settings.from_env(env_file=account)
    started = False
    try:
        assert local_service.start(account, settings, port) == "started"
        started = True
        token = local_service.load_token(account, trading=True)
        headers = {"Authorization": f"Bearer {token}",
                   ACCOUNT_HEADER: local_binding(settings), MODE_HEADER: "trading"}
        url = f"http://127.0.0.1:{port}/_mft/health"
        with httpx.Client(trust_env=False) as client:
            assert client.get(url, headers=headers).status_code == 200
            if change == "delete":
                account.unlink()
            else:
                content = account.read_text(encoding="utf-8")
                if change == "disable":
                    content = content.replace("TRADER_MCP_ENABLE_TRADING=true",
                                              "TRADER_MCP_ENABLE_TRADING=false")
                elif change == "confirm":
                    content = content.replace("TRADER_MCP_CONFIRM_UNVERIFIED_ACCOUNT=true",
                                              "TRADER_MCP_CONFIRM_UNVERIFIED_ACCOUNT=false")
                else:
                    content = content.replace(token, "A" * 43)
                account.write_text(content, encoding="utf-8")
            assert client.get(url, headers=headers).status_code == 403
    finally:
        if started:
            local_service.stop(account, port)


def test_launch_passes_token_without_printing_it(account, monkeypatch, capsys):
    port = free_port()
    token = local_service.load_token(account, create=True)
    local_service.load_control(account, port, create=True)
    settings = Settings.from_env(env_file=account, read_only=True)
    monkeypatch.setattr(local_service, "_control", lambda *args: {
        "account": local_binding(settings), "mode": "read-only", "build": build_identity(),
        "client": hashlib.sha256(token.encode("ascii")).hexdigest(),
    })
    monkeypatch.setenv(CONTROL_TOKEN_ENV, "fixture-management-token")
    monkeypatch.setenv(CONTROL_LEASE_ENV, "fixture-management-lease")
    called = {}

    def run(command, *, env):
        called.update(command=command, token=env[TOKEN_ENV])
        assert CONTROL_TOKEN_ENV not in env and CONTROL_LEASE_ENV not in env
        return 0

    monkeypatch.setattr(local_service.subprocess, "call", run)
    with pytest.raises(SystemExit) as result:
        local_service.main(["launch", "--env-file", str(account), "--port", str(port),
                            "--", "fixture-client", "--flag"])
    assert result.value.code == 0
    assert called == {"command": ["fixture-client", "--flag"], "token": token}
    assert token not in capsys.readouterr().out


def test_concurrent_token_creation_does_not_overwrite_account(account):
    before = account.read_bytes()
    with local_service._token_creation_lock(account):
        with pytest.raises(ConfigError, match="already running"):
            local_service.load_token(account, create=True)
        assert account.read_bytes() == before
    token = local_service.load_token(account, create=True)
    assert local_service.load_token(account, create=True) == token


def test_token_creation_preserves_original_account_bytes(account):
    before = account.read_bytes()
    local_service.load_token(account, create=True)
    assert account.read_bytes().startswith(before + b"\n")


def test_service_refuses_an_existing_journal_owner(account):
    settings = Settings.from_env(env_file=account, read_only=True)
    journal = ExecutionJournal(settings.journal_path)
    journal.acquire()
    try:
        with pytest.raises(local_service.JournalInUse, match="stop the Local HTTP server"):
            local_service.start(account, settings, free_port())
    finally:
        journal.release()


@pytest.mark.parametrize("change", [
    {"quote_max_age_seconds": 5.0}, {"bar_grace_seconds": 0.0},
])
def test_running_server_rejects_changed_freshness_settings(account, change):
    port = free_port()
    settings = Settings.from_env(env_file=account, read_only=True)
    started = False
    try:
        assert local_service.start(account, settings, port) == "started"
        started = True
        changed = replace(settings, **change)
        with pytest.raises(ConfigError, match="settings changed"):
            local_service.start(account, changed, port)
        token = local_service.load_token(account)
        assert local_service._request(changed, port, token, "GET", "/_mft/health") == 403
        assert local_service._request(settings, port, token, "GET", "/_mft/health") == 200
    finally:
        if started:
            local_service.stop(account, port)


def test_start_waits_for_owned_server_to_become_ready(account, monkeypatch):
    settings = Settings.from_env(env_file=account, read_only=True)
    token = "a" * 43
    info = {"account": local_binding(settings), "mode": "read-only", "build": "test-build",
            "client": hashlib.sha256(token.encode("ascii")).hexdigest()}
    responses = iter([None, local_service.PortUnavailable("starting"),
                      local_service.ServiceNotResponding("starting"), info])

    def control(*args):
        response = next(responses)
        if isinstance(response, Exception):
            raise response
        return response

    class Process:
        def poll(self):
            return None

    monkeypatch.setattr(local_service, "load_token", lambda *args, **kwargs: token)
    monkeypatch.setattr(local_service, "load_control", lambda *args, **kwargs: "b" * 43)
    monkeypatch.setattr(local_service, "_control", control)
    monkeypatch.setattr(local_service, "build_identity", lambda: "test-build")
    monkeypatch.setattr(local_service.subprocess, "Popen", lambda *args, **kwargs: Process())
    monkeypatch.setattr(local_service.time, "sleep", lambda _: None)
    assert local_service.start(account, settings, free_port()) == "started"


def test_changed_account_can_stop_server_with_separate_control(account, capsys):
    port = free_port()
    settings = Settings.from_env(env_file=account, read_only=True)
    control = None
    try:
        assert local_service.start(account, settings, port) == "started"
        control = local_service.load_control(account, port)
        before = account.read_bytes()
        account.write_bytes(before.replace(b"synthetic-user", b"different-user"))
        changed = Settings.from_env(env_file=account, read_only=True)
        info = local_service._control(port, control, "GET")
        assert info is not None
        with pytest.raises(ConfigError, match="another service or account"):
            local_service._matches(info, changed, local_service.load_token(account))
        account.unlink()
        local_service.main(["stop", "--env-file", str(account), "--port", str(port)])
        assert "server stopped" in capsys.readouterr().out
        contender = ExecutionJournal(settings.journal_path)
        contender.acquire()
        contender.release()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and local_service._control(port, control, "GET"):
            time.sleep(0.1)
        assert local_service._control(port, control, "GET") is None
        control = None
    finally:
        if control is not None:
            local_service._control(port, control, "POST")


def test_legacy_shared_control_is_not_reused(account, monkeypatch):
    port = 8765
    legacy = account.parent / ".mft-local-http" / str(port) / ".env"
    legacy.parent.mkdir(parents=True)
    token = "a" * 43
    legacy_contents = f"{CONTROL_TOKEN_ENV}={token}\n".encode("ascii")
    create_private_account_file(legacy, legacy_contents)

    def unexpected_request(*args):
        pytest.fail("A legacy shared control credential must not be sent to the service")

    monkeypatch.setattr(local_service, "_control", unexpected_request)
    with pytest.raises(ConfigError, match="installed version"):
        local_service.stop(account, port)
    assert local_service.load_control(account, port, create=True) != token
    assert legacy.read_bytes() == legacy_contents


def test_old_build_is_not_reused(account):
    settings = Settings.from_env(env_file=account, read_only=True)
    info = {"account": local_binding(settings), "mode": "read-only", "build": "old-build",
            "client": "fixture"}
    with pytest.raises(ConfigError, match="older or different"):
        local_service._matches(info, settings, "a" * 43)


def test_changed_client_token_is_not_reused(account):
    settings = Settings.from_env(env_file=account, read_only=True)
    info = {"account": local_binding(settings), "mode": "read-only", "build": build_identity(),
            "client": hashlib.sha256(b"a" * 43).hexdigest()}
    with pytest.raises(ConfigError, match="different client token"):
        local_service._matches(info, settings, "b" * 43)


def test_stop_reports_timeout_without_forcing_server(account, monkeypatch):
    port = free_port()
    local_service.load_control(account, port, create=True)
    times = iter([0, 16])
    monkeypatch.setattr(local_service.time, "monotonic", lambda: next(times))
    monkeypatch.setattr(local_service, "_control", lambda *args: {})
    with pytest.raises(ConfigError, match="still shutting down"):
        local_service.stop(account, port)


def test_stop_waits_for_server_lease_after_listener_closes(account, monkeypatch):
    port = free_port()
    local_service.load_control(account, port, create=True)
    lease = local_service.control_path(account, port).parent / ".server.lock"
    times = iter([0, 1, 16])
    monkeypatch.setattr(local_service.time, "monotonic", lambda: next(times))
    monkeypatch.setattr(local_service.time, "sleep", lambda _: None)
    monkeypatch.setattr(local_service, "_control", lambda *args: {})
    with server_lease(lease), pytest.raises(ConfigError, match="still shutting down"):
        local_service.stop(account, port)


def test_rejects_symlink_token_file(tmp_path):
    target = tmp_path / "target"
    target.write_text("x" * 43, encoding="utf-8")
    link = tmp_path / "link"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("Creating symlinks is unavailable")
    with pytest.raises(ConfigError, match="symbolic link"):
        local_service.load_token(link, create=True)


def test_start_command_does_not_resolve_account_symlink(account, capsys):
    link = account.parent / "linked.env"
    try:
        link.symlink_to(account)
    except OSError:
        pytest.skip("Creating symlinks is unavailable")
    before = account.read_bytes()
    with pytest.raises(SystemExit) as result:
        local_service.main(["start", "--env-file", str(link), "--port", str(free_port())])
    assert result.value.code == 2
    assert "symbolic link" in capsys.readouterr().err
    assert account.read_bytes() == before
